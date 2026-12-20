"""Matter Server WebSocket source (python-matter-server compatible JSON API,
served by the matter.js addon).

Attribute values arrive keyed "endpoint/cluster/attribute" with struct fields
serialized under numeric-string keys and octet strings as base64.
"""

import asyncio
import base64
import contextlib
import ipaddress
import logging
import re
from typing import Any

import aiohttp

from ..config import Config
from ..model import StateStore

log = logging.getLogger(__name__)

THREAD_IFACE_TYPE = 4  # GeneralDiagnostics InterfaceTypeEnum.kThread

ROUTING_ROLES = {
    0: "unspecified", 1: "unassigned", 2: "sleepy-end-device",
    3: "end-device", 4: "reed", 5: "router", 6: "leader",
}

# AccessControl cluster enums (per Matter spec).
ACL_PRIVILEGES = {1: "view", 2: "proxy-view", 3: "operate", 4: "manage", 5: "administer"}
ACL_AUTH_MODES = {1: "pase", 2: "case", 3: "group"}


def b64_to_hex(value: str) -> str:
    return base64.b64decode(value).hex()


def u64_to_hex(value: int) -> str:
    return f"{value:016x}"


class MatterSource:
    def __init__(self, cfg: Config, store: StateStore) -> None:
        self.cfg = cfg
        self.store = store
        # node_id -> node dict (attributes mutated in place on updates)
        self.nodes: dict[int, dict[str, Any]] = {}
        # node_id -> ext addr, so updates can find the store record
        self._ext_by_node: dict[int, str] = {}

    async def run(self) -> None:
        while True:
            try:
                await self._connect_and_listen()
            except Exception as e:
                log.warning("matter ws disconnected: %s", e)
                self.store.source_status("matter", False, str(e))
            await asyncio.sleep(10)

    async def _connect_and_listen(self) -> None:
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(self.cfg.matter_ws, heartbeat=30) as ws:
                info = await ws.receive_json()  # server info banner
                log.info("matter server: %s", info.get("sdk_version"))
                await ws.send_json({"message_id": "start", "command": "start_listening"})
                async for msg in ws:
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        break
                    data = msg.json()
                    if data.get("message_id") == "start" and "result" in data:
                        self.nodes = {n["node_id"]: n for n in data["result"]}
                        for node in self.nodes.values():
                            self.ingest_node(node)
                        self.store.source_status("matter", True)
                    elif "event" in data:
                        self._handle_event(data["event"], data.get("data"))

    def _handle_event(self, event: str, data: Any) -> None:
        if event in ("node_added", "node_updated") and isinstance(data, dict):
            self.nodes[data["node_id"]] = data
            self.ingest_node(data)
        elif event == "attribute_updated" and isinstance(data, list) and len(data) == 3:
            node_id, path, value = data
            node = self.nodes.get(node_id)
            if node is not None:
                node["attributes"][path] = value
                self.ingest_node(node)
        elif event == "node_removed":
            node_id = data if isinstance(data, int) else None
            ext = self._ext_by_node.pop(node_id, None)
            self.nodes.pop(node_id, None)
            if ext:
                self.store.set_node_section(ext, "matter", {})

    # -- parsing ---------------------------------------------------------------

    def ingest_node(self, node: dict[str, Any]) -> None:
        attrs = node.get("attributes", {})
        ext = self._thread_ext_addr(attrs)
        if ext is None:
            # Not a Thread device — list separately so wifi/ethernet Matter
            # nodes are visible but clearly distinct from the mesh.
            self._ingest_other(node, attrs)
            return

        section: dict[str, Any] = {
            "nodeId": node.get("node_id"),
            "available": node.get("available"),
            "vendorName": attrs.get("0/40/1"),
            "productName": attrs.get("0/40/3"),
            "nodeLabel": attrs.get("0/40/5") or None,
            "serialNumber": attrs.get("0/40/15"),
            "softwareVersion": attrs.get("0/40/10"),
            "uptime": attrs.get("0/51/2"),
            "rebootCount": attrs.get("0/51/1"),
            "routingRole": attrs.get("0/53/1"),
            "routingRoleName": ROUTING_ROLES.get(attrs.get("0/53/1")),
            "channel": attrs.get("0/53/0"),
            "networkName": attrs.get("0/53/2"),
            "partitionId": attrs.get("0/53/9"),
        }

        battery = self._battery(attrs)
        if battery is not None:
            section["batteryPercent"] = battery

        neighbors = []
        for nb in attrs.get("0/53/7") or []:
            try:
                neighbors.append({
                    "extAddress": u64_to_hex(nb["0"]),
                    "rloc16": nb.get("2"),
                    "lqi": nb.get("5"),
                    "averageRssi": nb.get("6"),
                    "lastRssi": nb.get("7"),
                    "frameErrorRate": nb.get("8"),
                    "messageErrorRate": nb.get("9"),
                    "isChild": nb.get("13"),
                })
            except (KeyError, TypeError):
                continue
        section["neighbors"] = neighbors

        bindings = self._bindings(attrs)
        if bindings:
            section["bindings"] = bindings

        groups = self._groups(attrs)
        if groups:
            section["groups"] = groups

        acl = self._acl(attrs)
        if acl:
            section["acl"] = acl

        prev_ext = self._ext_by_node.get(node["node_id"])
        if prev_ext and prev_ext != ext:
            self.store.set_node_section(prev_ext, "matter", {})
        self._ext_by_node[node["node_id"]] = ext
        self.store.set_node_section(ext, "matter", section)

    IFACE_TYPES = {1: "wifi", 2: "ethernet", 3: "cellular", 4: "thread"}

    def _ingest_other(self, node: dict[str, Any], attrs: dict[str, Any]) -> None:
        iface_types = {
            self.IFACE_TYPES.get(i.get("7"))
            for i in attrs.get("0/51/0") or []
            if isinstance(i, dict)
        } - {None}
        entry = {
            "nodeId": node.get("node_id"),
            "available": node.get("available"),
            "vendorName": attrs.get("0/40/1"),
            "productName": attrs.get("0/40/3"),
            "nodeLabel": attrs.get("0/40/5") or None,
            "network": "/".join(sorted(iface_types)) or "unknown",
        }
        others = {o["nodeId"]: o for o in self.store.summary.get("otherMatter", [])}
        others[entry["nodeId"]] = entry
        self.store.set_summary(otherMatter=sorted(others.values(), key=lambda o: o["nodeId"]))

    @staticmethod
    def _bindings(attrs: dict[str, Any]) -> list[dict[str, Any]]:
        # Binding cluster (30) attribute 0 on any endpoint. Struct fields:
        # 1=node, 2=group, 3=endpoint, 4=cluster; cluster absent means the
        # whole target endpoint is bound.
        bindings = []
        for key, value in attrs.items():
            m = re.match(r"^(\d+)/30/0$", key)
            if not m or not isinstance(value, list):
                continue
            for b in value:
                if not isinstance(b, dict):
                    continue
                bindings.append({
                    "endpoint": int(m.group(1)),
                    "targetNodeId": b.get("1"),
                    "group": b.get("2"),
                    "targetEndpoint": b.get("3"),
                    "cluster": b.get("4"),
                })
        return bindings

    @staticmethod
    def _groups(attrs: dict[str, Any]) -> list[dict[str, Any]]:
        # Group membership from GroupKeyManagement (cluster 63): GroupKeyMap
        # (0/63/0) says which groups this node holds a key for; GroupTable
        # (0/63/1) carries the name + endpoints for groups it is actually in.
        # A switch that groupcasts holds the key but has an empty GroupTable —
        # marked member=False so it isn't drawn as a group member.
        table: dict[int, dict[str, Any]] = {}
        for t in attrs.get("0/63/1") or []:
            if isinstance(t, dict) and t.get("1") is not None:
                table[t["1"]] = t
        out: list[dict[str, Any]] = []
        seen: set[int] = set()
        for m in attrs.get("0/63/0") or []:
            if not isinstance(m, dict) or m.get("1") is None:
                continue
            gid = m["1"]
            if gid in seen:
                continue
            seen.add(gid)
            t = table.get(gid)
            out.append({
                "groupId": gid,
                "keySetId": m.get("2"),
                "name": (t.get("3") if t else None) or None,
                "member": t is not None,
                "endpoints": t.get("2") if t else None,
            })
        for gid, t in table.items():
            if gid not in seen:
                out.append({"groupId": gid, "keySetId": None,
                            "name": t.get("3") or None, "member": True,
                            "endpoints": t.get("2")})
        return sorted(out, key=lambda g: g["groupId"])

    @staticmethod
    def _acl(attrs: dict[str, Any]) -> list[dict[str, Any]]:
        # AccessControl cluster (31) attribute 0: list of entries. Struct fields
        # Privilege(1) AuthMode(2) Subjects(3) Targets(4) FabricIndex(254);
        # a Target is Cluster(0) Endpoint(1) DeviceType(2).
        out: list[dict[str, Any]] = []
        for e in attrs.get("0/31/0") or []:
            if not isinstance(e, dict):
                continue
            targets = []
            for t in e.get("4") or []:
                if isinstance(t, dict):
                    targets.append({"cluster": t.get("0"), "endpoint": t.get("1"),
                                    "deviceType": t.get("2")})
            out.append({
                "privilege": e.get("1"),
                "privilegeName": ACL_PRIVILEGES.get(e.get("1")),
                "authMode": e.get("2"),
                "authModeName": ACL_AUTH_MODES.get(e.get("2")),
                "subjects": e.get("3") or [],
                "targets": targets,
                "fabricIndex": e.get("254"),
            })
        return out

    def _thread_ext_addr(self, attrs: dict[str, Any]) -> str | None:
        for iface in attrs.get("0/51/0") or []:
            if not isinstance(iface, dict) or iface.get("7") != THREAD_IFACE_TYPE:
                continue
            # Prefer the Thread fe80::/64 link-local IID (RFC 4291 modified
            # EUI-64: byte 0 XOR 0x02) over HardwareAddress (field 4): some
            # Thread stacks (Telink IEEE802154_b91 on Zemismart MT01) report a
            # non-mesh address in field 4 while field 6 holds the active mesh
            # link-local address matching OTBR's extAddress.
            ll_ext = self._ext_from_link_local(iface.get("6") or [])
            if ll_ext:
                return ll_ext
            with contextlib.suppress(KeyError, TypeError, ValueError):
                if iface.get("4"):
                    return b64_to_hex(iface["4"])
        return None

    @staticmethod
    def _ext_from_link_local(ipv6_b64_list: list[Any]) -> str | None:
        for raw_b64 in ipv6_b64_list:
            with contextlib.suppress(TypeError, ValueError):
                packed = base64.b64decode(raw_b64)
                if len(packed) != 16:
                    continue
                ip = ipaddress.IPv6Address(packed)
                if (
                    ip.is_link_local
                    and packed[8:16] != b"\x00" * 8
                    and packed[8:14] != b"\x00\x00\x00\xff\xfe\x00"
                ):
                    iid = bytearray(packed[8:16])
                    iid[0] ^= 0x02
                    return bytes(iid).hex()
        return None

    @staticmethod
    def _battery(attrs: dict[str, Any]) -> float | None:
        # BatPercentRemaining lives on whichever endpoint has PowerSource;
        # value is in half-percent units.
        for key, value in attrs.items():
            if re.match(r"^\d+/47/12$", key) and value is not None:
                return value / 2
        return None
