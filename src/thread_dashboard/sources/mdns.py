"""mDNS source: discovery for HomeKit, ESPHome Thread, and Border Routers.

On the infrastructure link:
- `_hap._udp`: HomeKit-over-Thread accessories (republished by OTBR's SRP
  advertising proxy) carrying accessory name and `id` pairing identifier.
- `_esphomelib._tcp`: ESPHome OpenThread nodes (`network=thread`, via OTBR SRP
  proxy) carrying node name, `friendly_name`, board/platform, version, and MAC.
- `_meshcop._udp`: Thread Border Routers (OpenThread OTBR, Google Nest/Home,
  Apple HomePod/Apple TV, etc.) carrying `xa` (Thread extended address), `xp`
  (Extended PAN ID), vendor/model, and Thread version.
- `_googlecast._tcp`: Google Cast metadata on the same LAN host as Google
  Border Routers (`cd` matching `_meshcop._udp`'s `vcd`), giving the user's
  room/speaker friendly name (`fn`) and HA `cast` identifier (`id`).

Requires host networking so multicast on the IoT-VLAN interface is receivable.
"""

import asyncio
import ipaddress
import logging
from typing import Any

from zeroconf import IPVersion, ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

from ..config import Config
from ..model import StateStore

log = logging.getLogger(__name__)

HAP_SERVICE = "_hap._udp.local."
ESPHOME_SERVICE = "_esphomelib._tcp.local."
MESHCOP_SERVICE = "_meshcop._udp.local."
GOOGLECAST_SERVICE = "_googlecast._tcp.local."


def canon_ipv6(addr: str) -> str | None:
    """Normalize a routable/ULA IPv6 address string; ignore link-local/special."""
    raw = addr.split("%", 1)[0].strip()
    try:
        ip = ipaddress.IPv6Address(raw)
    except ValueError:
        return None
    if ip.is_link_local or ip.is_loopback or ip.is_multicast or ip.is_unspecified:
        return None
    return ip.compressed


def _norm_hex(val: str) -> str:
    return "".join(c for c in val.lower() if c in "0123456789abcdef")


def _meshcop_hex(val: Any) -> str | None:
    """Decode a MeshCoP 8-byte binary (Thread 1.3+) or 16-char ASCII hex ID."""
    if val is None:
        return None
    if isinstance(val, (bytes, bytearray)):
        if len(val) == 8:
            return bytes(val).hex()
        try:
            s = bytes(val).decode("ascii").strip().lower()
        except UnicodeDecodeError:
            return None
    else:
        s = str(val).strip().lower()
    h = _norm_hex(s)
    return h if len(h) == 16 else None


def _decode_props(properties: dict[Any, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in (properties or {}).items():
        if not k or v is None:
            continue
        ks = k.decode(errors="replace") if isinstance(k, bytes) else str(k)
        vs = v.decode(errors="replace") if isinstance(v, bytes) else str(v)
        out[ks] = vs
    return out


def parse_service_record(
    service_type: str,
    name: str,
    addresses: list[str],
    properties: dict[Any, Any] | None,
    server: str | None = None,
    ipv4_addresses: list[str] | None = None,
) -> dict[str, Any] | None:
    """Convert a resolved mDNS service into an internal record, or None to skip."""
    v6_addrs = [c for a in addresses if (c := canon_ipv6(a)) is not None]
    v4_addrs = [a.strip() for a in (ipv4_addresses or []) if a and a.strip()]
    instance = name.removesuffix("." + service_type)
    raw_props = properties or {}
    props = _decode_props(properties)
    clean_server = (server or "").rstrip(".") or None

    if service_type == HAP_SERVICE:
        if not v6_addrs:
            return None
        pairing_id = props.get("id")
        return {
            "kind": "hap",
            "name": instance,
            "pairingId": pairing_id.lower() if pairing_id else None,
            "addresses": v6_addrs,
            "online": True,
        }

    if service_type == ESPHOME_SERVICE:
        network = (props.get("network") or "").strip().lower() or None
        # Wi-Fi / Ethernet ESPHome nodes also advertise on the IoT VLAN; skip them.
        if network and network != "thread":
            return None
        if not v6_addrs and network != "thread":
            return None
        mac = _norm_hex(props.get("mac") or "")
        return {
            "kind": "esphome",
            "name": instance,
            "friendlyName": props.get("friendly_name") or None,
            "mac": mac if len(mac) == 12 else None,
            "version": props.get("version") or None,
            "board": props.get("board") or None,
            "platform": props.get("platform") or None,
            "network": network or "thread",
            "projectName": props.get("project_name") or None,
            "projectVersion": props.get("project_version") or None,
            "server": clean_server,
            "addresses": v6_addrs,
            "online": True,
        }

    if service_type == MESHCOP_SERVICE:
        xa_raw = raw_props.get(b"xa") if b"xa" in raw_props else raw_props.get("xa")
        xp_raw = raw_props.get(b"xp") if b"xp" in raw_props else raw_props.get("xp")
        xa = _meshcop_hex(xa_raw)
        if not xa:
            return None
        return {
            "kind": "meshcop",
            "name": instance,
            "extAddress": xa,
            "extPanId": _meshcop_hex(xp_raw),
            "vendor": props.get("vn") or None,
            "model": props.get("mn") or None,
            "threadVersion": props.get("tv") or None,
            "networkName": props.get("nn") or None,
            "vcd": (props.get("vcd") or "").strip().lower() or None,
            "ipv4": v4_addrs,
            "addresses": v6_addrs,
            "server": clean_server,
            "online": True,
        }

    if service_type == GOOGLECAST_SERVICE:
        if props.get("md") == "Google Cast Group":
            return None
        cast_id = _norm_hex(props.get("id") or "") or None
        return {
            "kind": "googlecast",
            "name": instance,
            "friendlyName": props.get("fn") or None,
            "model": props.get("md") or None,
            "castId": cast_id,
            "cd": (props.get("cd") or "").strip().lower() or None,
            "ipv4": v4_addrs,
            "addresses": v6_addrs,
            "server": clean_server,
            "online": True,
        }

    return None


class MdnsSource:
    def __init__(self, cfg: Config, store: StateStore) -> None:
        self.cfg = cfg
        self.store = store
        # full service name -> parsed service dict
        self.services: dict[str, dict[str, Any]] = {}

    async def run(self) -> None:
        while True:
            try:
                await self._browse()
            except Exception as e:
                log.warning("mdns browse failed: %s", e)
                self.store.source_status("mdns", False, str(e))
                await asyncio.sleep(30)

    async def _browse(self) -> None:
        aiozc = AsyncZeroconf(ip_version=IPVersion.All)
        pending: set[asyncio.Task] = set()

        def on_change(
            zeroconf: Zeroconf,
            service_type: str,
            name: str,
            state_change: ServiceStateChange,
        ) -> None:
            if state_change is ServiceStateChange.Removed:
                svc = self.services.get(name)
                if svc and svc.get("kind") in ("esphome", "meshcop"):
                    svc["online"] = False
                    self._apply()
                else:
                    self.services.pop(name, None)
                return
            task = asyncio.ensure_future(self._resolve(aiozc, service_type, name))
            pending.add(task)
            task.add_done_callback(pending.discard)

        browser = AsyncServiceBrowser(
            aiozc.zeroconf,
            [HAP_SERVICE, ESPHOME_SERVICE, MESHCOP_SERVICE, GOOGLECAST_SERVICE],
            handlers=[on_change],
        )
        self.store.source_status("mdns", True)
        try:
            last_version = -1
            ticks = 0
            while True:
                await asyncio.sleep(5)
                ticks += 1
                if self.store.version != last_version or ticks >= 12:
                    self._apply()
                    last_version = self.store.version
                    ticks = 0
        finally:
            await browser.async_cancel()
            await aiozc.async_close()

    async def _resolve(self, aiozc: AsyncZeroconf, service_type: str, name: str) -> None:
        info = AsyncServiceInfo(service_type, name)
        if not await info.async_request(aiozc.zeroconf, 5000):
            return
        rec = parse_service_record(
            service_type,
            name,
            info.parsed_addresses(IPVersion.V6Only),
            info.properties,
            server=info.server,
            ipv4_addresses=info.parsed_addresses(IPVersion.V4Only),
        )
        if rec is None:
            self.services.pop(name, None)
            return
        self.services[name] = rec
        self._apply()

    def _apply(self) -> None:
        """Attach discovered metadata to store nodes by IPv6, extAddress, or SRP host."""
        hap_by_addr: dict[str, dict[str, Any]] = {}
        esp_by_addr: dict[str, dict[str, Any]] = {}
        esp_by_name: dict[str, dict[str, Any]] = {}
        meshcop_by_ext: dict[str, dict[str, Any]] = {}
        cast_by_cd: dict[str, dict[str, Any]] = {}
        cast_by_v4: dict[str, dict[str, Any]] = {}
        cast_by_server: dict[str, dict[str, Any]] = {}

        # Sort online=True last so live announcements win over removed ones.
        for svc in sorted(self.services.values(), key=lambda s: bool(s.get("online"))):
            kind = svc.get("kind")
            if kind == "esphome":
                if svc.get("name"):
                    esp_by_name[svc["name"].lower()] = svc
                for addr in svc["addresses"]:
                    esp_by_addr[addr] = svc
            elif kind == "meshcop":
                meshcop_by_ext[svc["extAddress"]] = svc
            elif kind == "googlecast":
                if svc.get("cd"):
                    cast_by_cd[svc["cd"]] = svc
                for ip4 in svc.get("ipv4") or []:
                    cast_by_v4[ip4] = svc
                if svc.get("server"):
                    cast_by_server[svc["server"].lower()] = svc
            else:
                for addr in svc["addresses"]:
                    hap_by_addr[addr] = svc

        target_xp = (self.store.summary.get("extPanId") or "").lower() or None

        for ext, node in self.store.nodes.items():
            addrs: set[str] = set()
            thread = node.get("thread") or {}
            omr = thread.get("omrIpv6Address")
            if omr and (c := canon_ipv6(omr)):
                addrs.add(c)
            for a in (node.get("diag") or {}).get("ipv6Addresses") or []:
                if c := canon_ipv6(a):
                    addrs.add(c)

            hap = next((hap_by_addr[a] for a in addrs if a in hap_by_addr), None)
            if hap is not None:
                section = {"name": hap["name"], "pairingId": hap["pairingId"]}
                if node.get("mdns") != section:
                    self.store.set_node_section(ext, "mdns", section)

            esp = next((esp_by_addr[a] for a in addrs if a in esp_by_addr), None)
            if esp is None and thread.get("hostName"):
                stem = str(thread["hostName"]).split(".", 1)[0].lower()
                esp = esp_by_name.get(stem)
            if esp is not None:
                esp_sec = {
                    k: esp[k]
                    for k in (
                        "name",
                        "friendlyName",
                        "mac",
                        "version",
                        "board",
                        "platform",
                        "network",
                        "projectName",
                        "projectVersion",
                        "server",
                        "online",
                    )
                    if esp.get(k) is not None
                }
                if node.get("esphome") != esp_sec:
                    self.store.set_node_section(ext, "esphome", esp_sec)

            mc = meshcop_by_ext.get(ext)
            if mc is not None and (
                not target_xp or not mc.get("extPanId") or mc["extPanId"] == target_xp
            ):
                cast = None
                if mc.get("vcd"):
                    cast = cast_by_cd.get(mc["vcd"])
                if cast is None:
                    for ip4 in mc.get("ipv4") or []:
                        if ip4 in cast_by_v4:
                            cast = cast_by_v4[ip4]
                            break
                if cast is None and mc.get("server"):
                    cast = cast_by_server.get(mc["server"].lower())

                br_sec = {
                    k: v
                    for k, v in {
                        "name": cast.get("friendlyName") if cast else None,
                        "vendor": mc.get("vendor"),
                        "model": (cast.get("model") if cast else None) or mc.get("model"),
                        "threadVersion": mc.get("threadVersion"),
                        "networkName": mc.get("networkName"),
                        "host": (mc.get("ipv4") or [None])[0],
                        "server": mc.get("server"),
                        "castId": cast.get("castId") if cast else None,
                        "online": mc.get("online", True),
                    }.items()
                    if v is not None
                }
                if node.get("br") != br_sec:
                    self.store.set_node_section(ext, "br", br_sec)
