"""mDNS source: discovery for HomeKit and ESPHome Thread devices.

The OTBR SRP advertising proxy republishes Thread SRP registrations as mDNS on
the infrastructure link:
- `_hap._udp`: HomeKit accessories whose instance name is the accessory's human
  name and whose TXT `id` matches HA's `homekit_controller` pairing id.
- `_esphomelib._tcp`: ESPHome OpenThread nodes (`network=thread`) carrying the
  node's name, `friendly_name`, board/platform, ESPHome version, and factory MAC
  (which matches HA's `esphome` device registry connection).

In both cases the service's AAAA records hold the node's Thread OMR IPv6
address, linking the mDNS announcement to the OTBR node keyed by random Thread
extended address. Requires host networking so multicast on the IoT-VLAN
interface is receivable.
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
) -> dict[str, Any] | None:
    """Convert a resolved mDNS service into an internal record, or None to skip."""
    v6_addrs = [c for a in addresses if (c := canon_ipv6(a)) is not None]
    instance = name.removesuffix("." + service_type)
    props = _decode_props(properties)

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
        mac_raw = props.get("mac") or ""
        mac = "".join(c for c in mac_raw.lower() if c in "0123456789abcdef")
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
            "server": (server or "").rstrip(".") or None,
            "addresses": v6_addrs,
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
                if svc and svc.get("kind") == "esphome":
                    svc["online"] = False
                    self._apply()
                else:
                    self.services.pop(name, None)
                return
            task = asyncio.ensure_future(self._resolve(aiozc, service_type, name))
            pending.add(task)
            task.add_done_callback(pending.discard)

        browser = AsyncServiceBrowser(
            aiozc.zeroconf, [HAP_SERVICE, ESPHOME_SERVICE], handlers=[on_change]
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
            info.server,
        )
        if rec is None:
            self.services.pop(name, None)
            return
        self.services[name] = rec
        self._apply()

    def _apply(self) -> None:
        """Attach discovered metadata to store nodes by IPv6 address (or SRP host)."""
        hap_by_addr: dict[str, dict[str, Any]] = {}
        esp_by_addr: dict[str, dict[str, Any]] = {}
        esp_by_name: dict[str, dict[str, Any]] = {}

        # Sort online=True last so live announcements win over removed ones.
        for svc in sorted(self.services.values(), key=lambda s: bool(s.get("online"))):
            if svc.get("kind") == "esphome":
                if svc.get("name"):
                    esp_by_name[svc["name"].lower()] = svc
                for addr in svc["addresses"]:
                    esp_by_addr[addr] = svc
            else:
                for addr in svc["addresses"]:
                    hap_by_addr[addr] = svc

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
