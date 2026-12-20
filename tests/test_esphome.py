import asyncio
import json
from contextlib import asynccontextmanager

from aiohttp import web

from thread_dashboard.config import Config
from thread_dashboard.model import StateStore, merge_node
from thread_dashboard.sources.ha import HaAuth, HaSource
from thread_dashboard.sources.mdns import (
    ESPHOME_SERVICE,
    HAP_SERVICE,
    MdnsSource,
    parse_service_record,
)


def test_parse_esphome_thread_and_skip_wifi():
    wifi = parse_service_record(
        ESPHOME_SERVICE,
        f"ecp-rf-bridge.{ESPHOME_SERVICE}",
        [],
        {
            b"friendly_name": b"ECP RF Bridge",
            b"mac": b"404cca56d0c0",
            b"board": b"esp32-c6-devkitc-1",
            b"platform": b"ESP32",
            b"network": b"wifi",
            b"version": b"2026.12.1",
        },
        server="ecp-rf-bridge.local.",
    )
    assert wifi is None

    curtain = parse_service_record(
        ESPHOME_SERVICE,
        f"bedroom-curtain.{ESPHOME_SERVICE}",
        ["fe80::1", "fdc6:e68e:5f2a:0001:f278:9d61:c4aa:e1f7"],
        {
            b"friendly_name": b"Bedroom Curtain",
            b"version": b"2026.12.1",
            b"mac": b"98a3168e8d64",
            b"platform": b"ESP32",
            b"board": b"seeed_xiao_esp32c6",
            b"network": b"thread",
        },
        server="bedroom-curtain.local.",
    )
    assert curtain is not None
    assert curtain["kind"] == "esphome"
    assert curtain["name"] == "bedroom-curtain"
    assert curtain["friendlyName"] == "Bedroom Curtain"
    assert curtain["mac"] == "98a3168e8d64"
    assert curtain["board"] == "seeed_xiao_esp32c6"
    assert curtain["server"] == "bedroom-curtain.local"
    # Link-local stripped, OMR ULA compressed.
    assert curtain["addresses"] == ["fdc6:e68e:5f2a:1:f278:9d61:c4aa:e1f7"]


def test_mdns_attaches_esphome_and_hap_by_omr_ipv6():
    store = StateStore()
    store.set_node_section(
        "b226bce652e33eb3",
        "thread",
        {
            "role": "child",
            "omrIpv6Address": "fdc6:e68e:5f2a:0001:f278:9d61:c4aa:e1f7",
        },
    )
    store.set_node_section(
        "9a6c56cf4891baee",
        "thread",
        {
            "role": "child",
            "omrIpv6Address": "fdc6:e68e:5f2a:1:b2b3:4ee5:dd42:e54c",
        },
    )

    mdns = MdnsSource(Config(), store)
    curtain_key = f"bedroom-curtain.{ESPHOME_SERVICE}"
    hap_key = f"Qingping Temp.{HAP_SERVICE}"
    mdns.services[curtain_key] = parse_service_record(
        ESPHOME_SERVICE,
        curtain_key,
        ["fdc6:e68e:5f2a:1:f278:9d61:c4aa:e1f7"],
        {
            b"friendly_name": b"Bedroom Curtain",
            b"mac": b"98a3168e8d64",
            b"board": b"seeed_xiao_esp32c6",
            b"platform": b"ESP32",
            b"version": b"2026.12.1",
            b"network": b"thread",
        },
        server="bedroom-curtain.local.",
    )
    mdns.services[hap_key] = parse_service_record(
        HAP_SERVICE,
        hap_key,
        ["fdc6:e68e:5f2a:1:b2b3:4ee5:dd42:e54c"],
        {b"id": b"AA:BB:CC:DD:EE:FF"},
    )
    mdns._apply()

    snap = store.snapshot()
    esp_node = snap["nodes"]["b226bce652e33eb3"]
    assert esp_node["name"] == "Bedroom Curtain"
    assert esp_node["online"] is True
    assert esp_node["esphome"]["mac"] == "98a3168e8d64"
    assert esp_node["esphome"]["board"] == "seeed_xiao_esp32c6"

    hap_node = snap["nodes"]["9a6c56cf4891baee"]
    assert hap_node["name"] == "Qingping Temp"
    assert hap_node["mdns"]["pairingId"] == "aa:bb:cc:dd:ee:ff"

    # When mDNS withdraws the service, metadata stays so HA keeps linking, while
    # mDNS online flips False.
    mdns.services[curtain_key]["online"] = False
    mdns._apply()
    esp_after = store.snapshot()["nodes"]["b226bce652e33eb3"]
    assert esp_after["esphome"]["mac"] == "98a3168e8d64"
    assert esp_after["online"] is False


def test_merge_node_esphome_name_and_online_precedence():
    # Before HA links: friendlyName wins over slug name.
    m1 = merge_node(
        "8e30fcec5a30c4a1",
        {
            "thread": {"role": "child"},
            "esphome": {"name": "air-handler", "friendlyName": "Air Handler", "online": True},
        },
    )
    assert m1["name"] == "Air Handler"
    assert m1["online"] is True

    # Once HA links: user-assigned HA name and HA availability take precedence.
    m2 = merge_node(
        "b226bce652e33eb3",
        {
            "thread": {"role": "child"},
            "esphome": {"name": "bedroom-curtain", "friendlyName": "Bedroom Curtain", "online": True},
            "ha": {"name": "卧室窗帘", "area": "Bedroom", "available": False},
        },
    )
    assert m2["name"] == "卧室窗帘"
    assert m2["area"] == "Bedroom"
    assert m2["online"] is False


@asynccontextmanager
async def fake_ha_ws(devices, entities, areas, config_entries, states):
    app = web.Application()

    async def handle_token(_req: web.Request) -> web.Response:
        return web.json_response({"access_token": "tok", "expires_in": 1800})

    async def handle_ws(req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        await ws.send_json({"type": "auth_required"})
        await ws.receive_json()
        await ws.send_json({"type": "auth_ok"})
        async for msg in ws:
            cmd = msg.json()
            cid = cmd["id"]
            t = cmd["type"]
            if t == "config/device_registry/list":
                res = devices
            elif t == "config/entity_registry/list":
                res = entities
            elif t == "config/area_registry/list":
                res = areas
            elif t == "config_entries/get":
                res = config_entries
            elif t == "thread/list_datasets":
                res = {"datasets": []}
            elif t == "get_states":
                res = states
            else:
                res = None
            await ws.send_json({"id": cid, "type": "result", "success": True, "result": res})
        return ws

    app.router.add_post("/auth/token", handle_token)
    app.router.add_get("/api/websocket", handle_ws)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


async def test_ha_links_esphome_thread_devices_and_ignores_wifi_and_unifi_split(tmp_path):
    (tmp_path / "ha_token.json").write_text(json.dumps({"refresh_token": "ref"}))

    store = StateStore()
    # 1) Bedroom Curtain: discovered via OTBR + _esphomelib._tcp mDNS MAC.
    store.set_node_section(
        "b226bce652e33eb3",
        "thread",
        {"role": "child", "omrIpv6Address": "fdc6:e68e:5f2a:1:f278:9d61:c4aa:e1f7"},
    )
    store.set_node_section(
        "b226bce652e33eb3",
        "esphome",
        {
            "name": "bedroom-curtain",
            "friendlyName": "Bedroom Curtain",
            "mac": "98a3168e8d64",
            "board": "seeed_xiao_esp32c6",
            "online": True,
        },
    )
    # 2) Air Handler: no mDNS record yet, linked via openthread_info OMR IPv6 sensor state.
    store.set_node_section(
        "8e30fcec5a30c4a1",
        "thread",
        {"role": "child", "omrIpv6Address": "fdc6:e68e:5f2a:1:241c:bf1:f1d7:a074"},
    )

    areas = [
        {"area_id": "bedroom", "name": "Bedroom"},
        {"area_id": "entrance", "name": "Entrance"},
        {"area_id": "office", "name": "West Office"},
    ]
    config_entries = [
        {"entry_id": "entry_curtain", "domain": "esphome"},
        {"entry_id": "entry_air", "domain": "esphome"},
        {"entry_id": "entry_wifi_split", "domain": "esphome"},
    ]
    devices = [
        # Stale UniFi tracker sharing Air Handler's old Wi-Fi MAC — must NOT win over ESPHome.
        {
            "id": "dev_unifi_stale",
            "name": "air-handler-wifi",
            "name_by_user": None,
            "area_id": "entrance",
            "manufacturer": "Espressif",
            "model": None,
            "sw_version": None,
            "identifiers": [],
            "connections": [["mac", "40:4c:ca:57:14:0c"]],
            "config_entries": ["entry_unifi"],
        },
        {
            "id": "dev_curtain",
            "name": "Bedroom Curtain",
            "name_by_user": "卧室窗帘",
            "area_id": "bedroom",
            "manufacturer": "Espressif",
            "model": "seeed_xiao_esp32c6",
            "sw_version": "2026.12.1 (2026-12-19 17:05:36 -0800)",
            "identifiers": [],
            "connections": [["mac", "98:a3:16:8e:8d:64"]],
            "config_entries": ["entry_curtain"],
        },
        {
            "id": "dev_air",
            "name": "Air Handler",
            "name_by_user": None,
            "area_id": "entrance",
            "manufacturer": "Espressif",
            "model": "esp32-c6-devkitc-1",
            "sw_version": "2026.12.1 (2026-12-18 22:48:52 -0800)",
            "identifiers": [],
            "connections": [["mac", "40:4c:ca:57:14:0c"]],
            "config_entries": ["entry_air"],
        },
        # Pure Wi-Fi ESPHome device — must NOT create a phantom node in store.nodes.
        {
            "id": "dev_office_split",
            "name": "Office Mini Split",
            "name_by_user": None,
            "area_id": "office",
            "manufacturer": "Espressif",
            "model": "esp32dev",
            "sw_version": "2026.12.1",
            "identifiers": [],
            "connections": [["mac", "10:06:1c:f6:19:80"]],
            "config_entries": ["entry_wifi_split"],
        },
    ]
    entities = [
        {
            "entity_id": "cover.zemismart_mt01_slide_curtain",
            "device_id": "dev_curtain",
            "platform": "esphome",
            "unique_id": "98:A3:16:8E:8D:64/0/cover/",
            "disabled_by": None,
        },
        {
            "entity_id": "climate.air_handler",
            "device_id": "dev_air",
            "platform": "esphome",
            "unique_id": "40:4C:CA:57:14:0C/0/climate/virtual_hp",
            "disabled_by": None,
        },
        {
            "entity_id": "sensor.air_handler_omr_address",
            "device_id": "dev_air",
            "platform": "esphome",
            "unique_id": "40:4C:CA:57:14:0C/0/text_sensor/omr_address",
            "disabled_by": None,
        },
        {
            "entity_id": "climate.office_mini_split",
            "device_id": "dev_office_split",
            "platform": "esphome",
            "unique_id": "10:06:1C:F6:19:80/0/climate/virtual_hp",
            "disabled_by": None,
        },
    ]
    states = [
        {
            "entity_id": "cover.zemismart_mt01_slide_curtain",
            "state": "open",
            "attributes": {"friendly_name": "卧室窗帘"},
        },
        {
            "entity_id": "climate.air_handler",
            "state": "heat",
            "attributes": {"friendly_name": "Air Handler"},
        },
        {
            "entity_id": "sensor.air_handler_omr_address",
            "state": "fdc6:e68e:5f2a:1:241c:bf1:f1d7:a074",
            "attributes": {"friendly_name": "Air Handler OMR"},
        },
        {
            "entity_id": "climate.office_mini_split",
            "state": "cool",
            "attributes": {"friendly_name": "Office Mini Split"},
        },
    ]

    async with fake_ha_ws(devices, entities, areas, config_entries, states) as ha_url:
        cfg = Config(ha_url=ha_url, data_dir=tmp_path, ha_states_interval=30.0)
        auth = HaAuth(cfg)
        source = HaSource(cfg, store, auth)

        task = asyncio.create_task(source.run())
        try:
            for _ in range(50):
                if store.sources.get("ha", {}).get("ok"):
                    break
                await asyncio.sleep(0.02)
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    snap = store.snapshot()
    assert set(snap["nodes"].keys()) == {"b226bce652e33eb3", "8e30fcec5a30c4a1"}

    curtain = snap["nodes"]["b226bce652e33eb3"]
    assert curtain["name"] == "卧室窗帘"
    assert curtain["area"] == "Bedroom"
    assert curtain["online"] is True
    assert curtain["ha"]["model"] == "seeed_xiao_esp32c6"
    assert curtain["ha"]["swVersion"] == "2026.12.1 (2026-12-19 17:05:36 -0800)"
    assert curtain["ha"]["entities"][0]["state"] == "open"

    air = snap["nodes"]["8e30fcec5a30c4a1"]
    assert air["name"] == "Air Handler"
    assert air["area"] == "Entrance"
    assert air["online"] is True
    assert air["ha"]["model"] == "esp32-c6-devkitc-1"
