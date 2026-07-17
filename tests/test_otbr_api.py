import json
from pathlib import Path

import pytest

from thread_dashboard.config import Config
from thread_dashboard.model import StateStore, merge_node
from thread_dashboard.sources.otbr_api import OtbrSource

FIXTURES = Path(__file__).parent / "fixtures"


def load(name):
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def source():
    return OtbrSource(Config(), StateStore())


def test_ingest_devices_roles(source):
    source.ingest_devices(load("devices.json"))
    nodes = source.store.nodes
    assert len(nodes) == 36
    roles = [n["thread"].get("role") for n in nodes.values()]
    assert roles.count("router") == 19
    assert roles.count("child") == 17
    brs = [n for n in nodes.values() if n["thread"].get("isBorderRouter")]
    assert len(brs) == 1


def test_ingest_diag_children_and_neighbors(source):
    diag_payload = load("diagnostics.json")
    item = diag_payload["data"][0]
    source.ingest_diag(item)

    ext = item["attributes"]["extAddress"]
    node = source.store.nodes[ext]
    assert node["diag"]["rloc16"] == "0x2400"
    assert node["diag"]["routerId"] == 9
    assert not node["diag"]["stale"]

    # Children became nodes with a parent edge carrying RSSI.
    children = item["attributes"]["children"]
    assert children
    for ch in children:
        cext = ch["extAddress"]
        assert source.store.nodes[cext]["child"]["parent"] == ext
        edge = source.store.edges[tuple(sorted((ext, cext)))]
        assert edge["kind"] == "child"
        assert edge["averageRssi"] == ch["averageRssi"]

    # Router neighbors produced RSSI-annotated router edges.
    nb = item["attributes"]["routerNeighbors"][0]
    edge = source.store.edges[tuple(sorted((ext, nb["extAddress"])))]
    assert edge["kind"] == "router"
    assert edge["averageRssi"] == nb["averageRssi"]


def test_route_edges_use_router_id_map(source):
    payload = load("diagnostics.json")
    item = payload["data"][0]
    # Pretend we already know the ext addr of router id 2 (rpi).
    source.store.set_node_section("f2530a32de90996d", "diag", {"routerId": 2})
    source.ingest_diag(item)
    edge = source.store.edges[
        tuple(sorted((item["attributes"]["extAddress"], "f2530a32de90996d")))
    ]
    assert edge["lqIn"] == 3 and edge["lqOut"] == 3


def test_merge_node_roles(source):
    source.ingest_devices(load("devices.json"))
    source.ingest_diag(load("diagnostics.json")["data"][0])

    snap = source.store.snapshot()
    router = snap["nodes"]["2e53c0244ab91df7"]
    assert router["role"] == "router"
    assert router["online"] is True

    # A sleepy child (rx-off MTD).
    child_ext = load("diagnostics.json")["data"][0]["attributes"]["children"][0][
        "extAddress"
    ]
    child = snap["nodes"][child_ext]
    assert child["role"] == "sleepy-end-device"
    assert child["online"] is True


def test_merge_handles_leader_flags():
    merged = merge_node("aa", {"diag": {"isLeader": True, "isBorderRouter": True}})
    assert merged["role"] == "leader"
    assert merged["borderRouter"] is True
