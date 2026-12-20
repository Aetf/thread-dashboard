"""Unified network model merged from all sources.

Nodes are keyed by Thread extended address (lowercase hex, 16 chars) — the
deviceId used by the OTBR REST device collection. Each source writes into its
own section of a node record; the merged view is computed on serialization so
sources never clobber each other.
"""

import asyncio
import time
from typing import Any, Callable


def rloc16_to_router_id(rloc16: int) -> int:
    return rloc16 >> 10


def is_router_rloc(rloc16: int) -> bool:
    return (rloc16 & 0x3FF) == 0


class StateStore:
    """Holds per-source data and pushes debounced snapshots to subscribers."""

    DEBOUNCE = 1.0

    def __init__(self) -> None:
        # ext-addr -> {"thread": {...}, "diag": {...}, "matter": {...}, "ha": {...}}
        self.nodes: dict[str, dict[str, Any]] = {}
        self.summary: dict[str, Any] = {}
        # (a, b) sorted ext-addr pair -> edge info
        self.edges: dict[tuple[str, str], dict[str, Any]] = {}
        self.sources: dict[str, dict[str, Any]] = {}
        self.version = 0
        self._subscribers: set[asyncio.Queue] = set()
        self._dirty = asyncio.Event()
        self._notify_task: asyncio.Task | None = None

    # -- write API used by sources ------------------------------------------

    def node_section(self, ext_addr: str, section: str) -> dict[str, Any]:
        node = self.nodes.setdefault(ext_addr.lower(), {})
        return node.setdefault(section, {})

    def set_node_section(self, ext_addr: str, section: str, data: dict[str, Any]) -> None:
        self.nodes.setdefault(ext_addr.lower(), {})[section] = data
        self.mark_dirty()

    def set_edge(self, a: str, b: str, **info: Any) -> None:
        key = tuple(sorted((a.lower(), b.lower())))
        self.edges.setdefault(key, {}).update(info)
        self.mark_dirty()

    def clear_edges_from(self, ext_addr: str) -> None:
        ext_addr = ext_addr.lower()
        for key in [k for k in self.edges if ext_addr in k]:
            del self.edges[key]

    def set_summary(self, **kv: Any) -> None:
        self.summary.update(kv)
        self.mark_dirty()

    def source_status(self, name: str, ok: bool, detail: str = "") -> None:
        prev = self.sources.get(name)
        self.sources[name] = {"ok": ok, "detail": detail, "updated": time.time()}
        if prev is None or prev["ok"] != ok or prev["detail"] != detail:
            self.mark_dirty()

    def mark_dirty(self) -> None:
        self.version += 1
        self._dirty.set()

    # -- read/subscribe API --------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "generated": time.time(),
            "summary": self.summary,
            "sources": self.sources,
            "nodes": {ext: merge_node(ext, n) for ext, n in self.nodes.items()},
            "edges": [
                {"a": a, "b": b, **info} for (a, b), info in self.edges.items()
            ],
        }

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=4)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    async def run_notifier(self) -> None:
        while True:
            await self._dirty.wait()
            await asyncio.sleep(self.DEBOUNCE)
            self._dirty.clear()
            snap = self.snapshot()
            for q in list(self._subscribers):
                if q.full():
                    # Slow consumer: drop the stale snapshot, it only needs the latest.
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(snap)


def merge_node(ext_addr: str, sections: dict[str, Any]) -> dict[str, Any]:
    thread = sections.get("thread", {})
    diag = sections.get("diag", {})
    child = sections.get("child", {})
    br = sections.get("br", {})
    matter = sections.get("matter", {})
    esphome = sections.get("esphome", {})
    ha = sections.get("ha", {})
    mdns = sections.get("mdns", {})

    role = _role(thread, diag, child, matter, br)
    br_model = " ".join(v for v in (br.get("vendor"), br.get("model")) if v) or None
    name = (
        ha.get("name")
        or matter.get("nodeLabel")
        or esphome.get("friendlyName")
        or esphome.get("name")
        or br.get("name")
        or mdns.get("name")
        or matter.get("productName")
        or thread.get("hostName")
        or br_model
        or " ".join(v for v in (diag.get("vendorName"), diag.get("vendorModel")) if v)
        or None
    )

    rloc16 = diag.get("rloc16") or child.get("rloc16") or matter.get("rloc16")

    # Online: prefer live mesh evidence, fall back to Matter/HA/ESPHome/BR
    # availability, then OTBR discovery staleness.
    online: bool | None = None
    if child:
        online = True  # currently listed in a parent's child table
    if diag:
        online = True  # answered a diagnostic query
    if online is None and br.get("online"):
        online = True  # actively advertising _meshcop._udp Border Agent
    if online is None and matter.get("available") is not None:
        online = matter["available"]
    if online is None and ha.get("available") is not None:
        online = ha["available"]
    if online is None and esphome.get("online") is not None:
        online = esphome["online"]
    if online is None and br.get("online") is not None:
        online = br["online"]
    if online is None and thread.get("stale"):
        online = False

    return {
        "extAddress": ext_addr,
        "name": name,
        "area": ha.get("area"),
        "role": role,
        "borderRouter": bool(diag.get("isBorderRouter") or thread.get("isBorderRouter") or br),
        "rloc16": rloc16,
        "online": online,
        "thread": thread,
        "diag": diag,
        "child": child,
        "br": br,
        "matter": matter,
        "esphome": esphome,
        "ha": ha,
        "mdns": mdns,
    }


def _role(
    thread: dict, diag: dict, child: dict, matter: dict, br: dict | None = None
) -> str:
    if diag.get("isLeader"):
        return "leader"
    if diag.get("isBorderRouter") or thread.get("isBorderRouter") or br:
        return "border-router"
    role = thread.get("role") or ""
    if role == "router" or diag.get("routerId") is not None:
        return "router"
    if child or role == "child":
        mode = child.get("mode") or thread.get("mode") or {}
        if mode.get("rxOnWhenIdle") is False or child.get("rxOnWhenIdle") is False:
            return "sleepy-end-device"
        return "end-device"
    # Matter routingRole enum: 2=SED 3=ED 4=REED 5=Router 6=Leader
    mrole = matter.get("routingRole")
    if mrole is not None:
        return {2: "sleepy-end-device", 3: "end-device", 4: "reed",
                5: "router", 6: "leader"}.get(mrole, "unknown")
    return "unknown"
