"""mDNS source: names for HomeKit-over-Thread accessories.

The OTBR SRP advertising proxy republishes Thread SRP registrations as mDNS on
the infrastructure link, including `_hap._udp` HomeKit services whose instance
name is the accessory's human name and whose AAAA records are the node's OMR
addresses. Requires the container to run with host networking so multicast on
the IoT-VLAN interface is receivable.
"""

import asyncio
import logging
from typing import Any

from zeroconf import IPVersion, ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

from ..config import Config
from ..model import StateStore

log = logging.getLogger(__name__)

HAP_SERVICE = "_hap._udp.local."


class MdnsSource:
    def __init__(self, cfg: Config, store: StateStore) -> None:
        self.cfg = cfg
        self.store = store
        # instance name -> {"name": ..., "addresses": [...]}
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
            zeroconf: Zeroconf, service_type: str, name: str, state_change: ServiceStateChange
        ) -> None:
            if state_change is ServiceStateChange.Removed:
                self.services.pop(name, None)
                return
            task = asyncio.ensure_future(self._resolve(aiozc, service_type, name))
            pending.add(task)
            task.add_done_callback(pending.discard)

        browser = AsyncServiceBrowser(aiozc.zeroconf, [HAP_SERVICE], handlers=[on_change])
        self.store.source_status("mdns", True)
        try:
            while True:
                await asyncio.sleep(60)
                self._apply()
        finally:
            await browser.async_cancel()
            await aiozc.async_close()

    async def _resolve(self, aiozc: AsyncZeroconf, service_type: str, name: str) -> None:
        info = AsyncServiceInfo(service_type, name)
        if not await info.async_request(aiozc.zeroconf, 5000):
            return
        instance = name.removesuffix("." + service_type)
        pairing_id = (info.properties or {}).get(b"id")
        self.services[name] = {
            "name": instance,
            "pairingId": pairing_id.decode().lower() if pairing_id else None,
            "addresses": [a.lower() for a in info.parsed_addresses(IPVersion.V6Only)],
        }
        self._apply()

    def _apply(self) -> None:
        """Attach discovered names to store nodes by IPv6 address match."""
        by_addr: dict[str, dict[str, Any]] = {}
        for svc in self.services.values():
            for addr in svc["addresses"]:
                by_addr[addr] = svc

        for ext, node in self.store.nodes.items():
            addrs = set()
            omr = (node.get("thread") or {}).get("omrIpv6Address")
            if omr:
                addrs.add(omr.lower())
            for a in (node.get("diag") or {}).get("ipv6Addresses") or []:
                addrs.add(a.lower())
            svc = next((by_addr[a] for a in addrs if a in by_addr), None)
            if svc is None:
                continue
            section = {"name": svc["name"], "pairingId": svc["pairingId"]}
            if node.get("mdns") != section:
                self.store.set_node_section(ext, "mdns", section)
