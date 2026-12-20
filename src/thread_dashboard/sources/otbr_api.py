"""OTBR REST API source (ot-br-posix main branch, action-style /api).

Known quirks of the current upstream implementation (verified 2026-07-17):
- TLV names follow src/rest/diagnostic_types.hpp, not the OpenAPI spec
  ("route", not "route64").
- getNetworkDiagnosticTask destinations must be deviceIds already present in
  /api/devices; rloc/mleid destinations complete without storing results.
- updateDeviceCollectionTask requires maxAge/maxRetries/deviceCount/timeout
  explicitly.
"""

import asyncio
from datetime import datetime
import logging
from typing import Any

import aiohttp

from ..config import Config
from ..model import StateStore

log = logging.getLogger(__name__)

JSONAPI = "application/vnd.api+json"

DIAG_TLVS = [
    "extAddress", "rloc16", "mode", "connectivity", "route", "leaderData",
    "ipv6Addresses", "macCounters", "children", "childIpv6Addresses",
    "routerNeighbors", "version", "vendorName", "vendorModel", "mleCounters",
]

TERMINAL = {"completed", "stopped", "failed"}


def _parse_iso(value: Any) -> float | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


class OtbrSource:
    def __init__(self, cfg: Config, store: StateStore) -> None:
        self.cfg = cfg
        self.store = store
        self.base = cfg.otbr_base.rstrip("/")
        self.refresh_requested = asyncio.Event()
        self._session: aiohttp.ClientSession | None = None

    async def run(self) -> None:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15)
        ) as session:
            self._session = session
            await asyncio.gather(
                self._node_loop(),
                self._diag_loop(),
            )

    # -- lightweight /node poll ----------------------------------------------

    async def _node_loop(self) -> None:
        while True:
            try:
                node = await self._get_json("/node")
                self.store.set_summary(
                    networkName=node.get("networkName"),
                    extPanId=node.get("extPanId"),
                    leaderData=node.get("leaderData"),
                    routerCount=node.get("routerCount"),
                    brState=node.get("state"),
                    brExtAddress=(node.get("extAddress") or "").lower(),
                )
                # The BR's own device entry in /api/devices is mostly empty;
                # /node is authoritative for it.
                self.store.set_node_section(
                    node["extAddress"], "thread",
                    {
                        "role": node.get("state"),
                        "isBorderRouter": True,
                        "hostName": "rpi",
                        "rloc16": node.get("rloc16"),
                    },
                )
                if self.store.summary.get("channel") is None:
                    dataset = await self._get_json("/node/dataset/active")
                    self.store.set_summary(
                        channel=dataset.get("channel"),
                        panId=dataset.get("panId"),
                    )
                self.store.source_status("otbr", True)
            except Exception as e:
                log.warning("/node poll failed: %s", e)
                self.store.source_status("otbr", False, str(e))
            await asyncio.sleep(self.cfg.node_poll_interval)

    # -- discovery + per-router diagnostics -----------------------------------

    async def _diag_loop(self) -> None:
        last_discovery = 0.0
        while True:
            try:
                loop_t = asyncio.get_event_loop().time()
                if loop_t - last_discovery >= self.cfg.discovery_interval or not self._known_routers():
                    await self._discover()
                    last_discovery = asyncio.get_event_loop().time()

                for device_id in self._known_routers():
                    await self._diagnose(device_id)
                    await asyncio.sleep(2)  # stagger mesh queries

                self.store.source_status("otbr-diag", True)
            except Exception as e:
                log.warning("diag round failed: %s", e)
                self.store.source_status("otbr-diag", False, str(e))

            self.refresh_requested.clear()
            try:
                await asyncio.wait_for(
                    self.refresh_requested.wait(), self.cfg.diag_round_interval
                )
            except TimeoutError:
                pass

    def _known_routers(self) -> list[str]:
        return sorted(
            ext for ext, n in self.store.nodes.items()
            if (n.get("thread") or {}).get("role") == "router"
            or (n.get("diag") or {}).get("routerId") is not None
        )

    async def _discover(self) -> None:
        action = await self._run_action(
            "updateDeviceCollectionTask",
            {"maxAge": 30, "maxRetries": 3, "deviceCount": 60, "timeout": 60},
            timeout=75,
        )
        if action["attributes"]["status"] != "completed":
            log.warning("discovery task ended as %s", action["attributes"]["status"])
        devices = await self._get_json("/api/devices")
        self.ingest_devices(devices)

    def ingest_devices(self, devices: dict[str, Any]) -> None:
        items = devices.get("data", [])
        updated_ts: dict[str, float] = {}
        for item in items:
            attrs = item.get("attributes", {})
            ext = (attrs.get("extAddress") or item.get("id") or "").lower()
            if ext and (ts := _parse_iso(attrs.get("updated"))) is not None:
                updated_ts[ext] = ts
        newest = max(updated_ts.values(), default=None)

        for item in items:
            attrs = item.get("attributes", {})
            ext = (attrs.get("extAddress") or item.get("id") or "").lower()
            if not ext:
                continue
            ts = updated_ts.get(ext)
            # ot-br-posix retains vanished devices in /api/devices with a frozen
            # `updated` timestamp while active mesh members advance together on
            # every discovery task. Flag entries >10 min behind the latest sweep.
            stale = bool(newest is not None and ts is not None and (newest - ts) > 600)
            section: dict[str, Any] = {
                "role": attrs.get("role"),
                "mode": attrs.get("mode"),
                "mlEidIid": attrs.get("mlEidIid"),
                "omrIpv6Address": attrs.get("omrIpv6Address"),
                "hostName": attrs.get("hostName") or attrs.get("hostname") or None,
            }
            if attrs.get("created"):
                section["created"] = attrs["created"]
            if attrs.get("updated"):
                section["updated"] = attrs["updated"]
            if stale:
                section["stale"] = True
            if item.get("type") == "threadBorderRouter":
                section["isBorderRouter"] = True
                # Keep authoritative /node fields if we already have them.
                section = {**section, **self.store.node_section(ext, "thread")}
            self.store.set_node_section(ext, "thread", section)

    async def _diagnose(self, device_id: str) -> None:
        try:
            action = await self._run_action(
                "getNetworkDiagnosticTask",
                {"destination": device_id, "types": DIAG_TLVS, "timeout": 30},
                timeout=45,
            )
        except Exception as e:
            log.debug("diag action for %s failed: %s", device_id, e)
            return
        status = action["attributes"]["status"]
        result_id = (
            action.get("relationships", {})
            .get("result", {})
            .get("data", {})
            .get("id")
        )
        if status != "completed" or not result_id:
            # Unreachable right now — note the failure but keep old data.
            sec = self.store.node_section(device_id, "diag")
            if sec:
                sec["stale"] = True
                self.store.mark_dirty()
            return

        for rid in result_id.split(","):
            try:
                item = await self._get_json(f"/api/diagnostics/{rid}")
            except Exception as e:
                log.debug("fetch diagnostic %s failed: %s", rid, e)
                continue
            self.ingest_diag(item.get("data", {}))
            await self._delete(f"/api/diagnostics/{rid}")
        await self._delete(f"/api/actions/{action['id']}")

    def ingest_diag(self, data: dict[str, Any]) -> None:
        attrs = data.get("attributes", {})
        ext = (attrs.get("extAddress") or "").lower()
        if not ext:
            return

        diag = {k: v for k, v in attrs.items() if k not in ("children", "created")}
        diag["stale"] = False
        self.store.set_node_section(ext, "diag", diag)

        self.store.clear_edges_from(ext)

        # Router-to-router links from the route TLV (direct links only).
        own_router_id = attrs.get("routerId")
        rloc_by_router_id = self._rloc_router_map()
        for entry in (attrs.get("route") or {}).get("routeData", []):
            rid = entry.get("routeId")
            lq_in, lq_out = entry.get("linkQualityIn", 0), entry.get("linkQualityOut", 0)
            if rid == own_router_id or (lq_in == 0 and lq_out == 0):
                continue
            peer = rloc_by_router_id.get(rid)
            if peer:
                self.store.set_edge(
                    ext, peer, kind="router", lqIn=lq_in, lqOut=lq_out,
                    routeCost=entry.get("routeCost"),
                )

        # Per-neighbor RSSI enriches the edges.
        for nb in attrs.get("routerNeighbors") or []:
            peer = (nb.get("extAddress") or "").lower()
            if peer:
                self.store.set_edge(
                    ext, peer, kind="router",
                    averageRssi=nb.get("averageRssi"), lastRssi=nb.get("lastRssi"),
                    linkMargin=nb.get("linkMargin"),
                    frameErrorRate=nb.get("frameErrorRate"),
                )

        # Children: attach as nodes + parent edges.
        for ch in attrs.get("children") or []:
            cext = (ch.get("extAddress") or "").lower()
            if not cext:
                continue
            child = {k: v for k, v in ch.items() if k != "extAddress"}
            child["parent"] = ext
            self.store.set_node_section(cext, "child", child)
            self.store.set_edge(
                ext, cext, kind="child",
                averageRssi=ch.get("averageRssi"), lastRssi=ch.get("lastRssi"),
                linkMargin=ch.get("linkMargin"),
                frameErrorRate=ch.get("frameErrorRate"),
            )

    def _rloc_router_map(self) -> dict[int, str]:
        """router id -> ext-addr, from diagnostics gathered so far."""
        out: dict[int, str] = {}
        for ext, n in self.store.nodes.items():
            rid = (n.get("diag") or {}).get("routerId")
            if rid is not None:
                out[rid] = ext
        return out

    # -- REST helpers ----------------------------------------------------------

    async def _run_action(
        self, type_: str, attributes: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        assert self._session is not None
        body = {"data": [{"type": type_, "attributes": attributes}]}
        async with self._session.post(
            f"{self.base}/api/actions", json=body, headers={"Content-Type": JSONAPI}
        ) as resp:
            resp.raise_for_status()
            posted = await resp.json(content_type=None)
        action_id = posted["data"][0]["id"]

        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            item = (await self._get_json(f"/api/actions/{action_id}"))["data"]
            if item["attributes"]["status"] in TERMINAL:
                return item
            if asyncio.get_event_loop().time() > deadline:
                return item
            await asyncio.sleep(2)

    async def _get_json(self, path: str) -> dict[str, Any]:
        assert self._session is not None
        async with self._session.get(f"{self.base}{path}") as resp:
            resp.raise_for_status()
            return await resp.json(content_type=None)

    async def _delete(self, path: str) -> None:
        assert self._session is not None
        try:
            async with self._session.delete(f"{self.base}{path}") as resp:
                await resp.read()
        except Exception as e:
            log.debug("DELETE %s failed: %s", path, e)
