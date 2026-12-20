# thread-dashboard

Thread 网络实时监控面板。聚合三路信息源,经 WebSocket 推送动态拓扑:

- **OTBR REST**(rpi:8081,ot-br-posix main 的 action 式 `/api`):全网发现、
  逐路由器网络诊断(路由表链路质量、子节点 RSSI/误帧率、路由器间 RSSI)
- **Matter Server WS**(haos:5580):每 Matter 节点的厂商/产品、电池、
  设备视角邻居表、在线状态,订阅推送实时更新
- **Home Assistant WS**(haos:8123):设备名称/区域、实体状态与可用性;
  认证走 HA 原生 OAuth2 流程,首次在页面上点登录授权,refresh token 存 `/data`

节点主键为 Thread ext-addr;Matter 节点优先经 GeneralDiagnostics 链路本地 `fe80::`
EUI-64(回退至 hardwareAddress)关联,HA Matter 设备按 `node_id` 关联;HomeKit 与
ESPHome OpenThread 节点经 OTBR SRP 代理广播的 mDNS(`_hap._udp` / `_esphomelib._tcp`)
OMR IPv6 地址关联到 Thread 节点,再分别通过配对 ID / 硬件 MAC 匹配 HA 设备;第三方
Thread 边界路由器经 `_meshcop._udp`(及同主机 `_googlecast._tcp` / HA `cast` 设备)
识别并标注 BR。

## 运行

```sh
uv sync && uv run pytest          # 单测(解析器 fixture 来自实测抓包)
DATA_DIR=./data uv run python -m thread_dashboard.main   # 开发运行 :8480
```

容器(rootless podman + quadlet,单元文件由部署方管理,本仓库同时是
[vfox 插件](https://mise.jdx.dev/dev-tools/backends/vfox.html),host 用 mise
按 commit pin 安装源码后从固定路径构建):

```sh
# 开发迭代(从工作树直接构建)
podman build -t thread-dashboard .
systemctl --user restart thread-dashboard

# 正式发布 = commit + push,然后在 host 的 mise 配置里更新 pin 并
# mise install && mise run projects:sync
```

环境变量见 `src/thread_dashboard/config.py`(OTBR_BASE / MATTER_WS / HA_URL /
HA_PUBLIC_URL / BASE_URL / DATA_DIR / PORT)。

## 上游注意事项

OTBR 的 `/api` 在上游仍活跃开发,已知怪癖(重建 rpi 镜像时留意):TLV 键名
以 `src/rest/diagnostic_types.hpp` 为准(`route` 而非 `route64`);诊断目标
必须是 devices collection 中的 deviceId;`rloc`/`mleid` 目标结果不入库;
`updateDeviceCollectionTask` 必须显式给 maxAge/maxRetries/deviceCount/timeout。

Matter Server addon 需在 Network 配置暴露 5580 端口(matter.js 版 run 脚本
读到端口映射后才放开 listen-address 限制)。该 WS 无认证,仅限内网使用。
