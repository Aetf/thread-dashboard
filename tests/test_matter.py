import json
from pathlib import Path

import pytest

from thread_dashboard.config import Config
from thread_dashboard.model import StateStore
from thread_dashboard.sources.matter import MatterSource, b64_to_hex, u64_to_hex

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def source():
    return MatterSource(Config(), StateStore())


@pytest.fixture
def nodes():
    return json.loads((FIXTURES / "matter_nodes.json").read_text())["result"]


def test_hex_helpers():
    assert b64_to_hex("qjeNmDhjVgU=") == "aa378d9838635605"
    assert u64_to_hex(17461311393844205933) == "f2530a32de90996d"


def test_ingest_thread_nodes(source, nodes):
    for n in nodes:
        source.ingest_node(n)
    # Only thread-capable nodes land in the store.
    thread_count = sum(
        1 for n in nodes if source._thread_ext_addr(n["attributes"]) is not None
    )
    assert len(source.store.nodes) == thread_count > 0

    # Known device: node 3 is a Nanoleaf router.
    node3 = next(n for n in nodes if n["node_id"] == 3)
    ext = source._thread_ext_addr(node3["attributes"])
    matter = source.store.nodes[ext]["matter"]
    assert matter["vendorName"] == "Nanoleaf"
    assert matter["routingRoleName"] == "router"
    assert matter["networkName"] == "home-assistant"
    assert matter["neighbors"], "neighbor table parsed"
    assert all(len(nb["extAddress"]) == 16 for nb in matter["neighbors"])


def test_battery_parsed(source, nodes):
    for n in nodes:
        source.ingest_node(n)
    battery_values = [
        n.get("matter", {}).get("batteryPercent")
        for n in source.store.nodes.values()
        if n.get("matter", {}).get("batteryPercent") is not None
    ]
    assert battery_values  # Eve Motion (95%) and SmartWings (100%)
    assert all(0 <= v <= 100 for v in battery_values)


def test_bindings_parsed(source, nodes):
    # Node 35 (Inovelli VTM31-SN) binds endpoint 2 to node 54 ep 1, OnOff+Level.
    node35 = next(n for n in nodes if n["node_id"] == 35)
    source.ingest_node(node35)
    ext = source._thread_ext_addr(node35["attributes"])
    binds = source.store.nodes[ext]["matter"]["bindings"]
    assert {"endpoint": 2, "targetNodeId": 54, "group": None,
            "targetEndpoint": 1, "cluster": 6} in binds
    assert {b["cluster"] for b in binds} == {6, 8}

    # Nodes without a binding table get no bindings key at all.
    node3 = next(n for n in nodes if n["node_id"] == 3)
    source.ingest_node(node3)
    ext3 = source._thread_ext_addr(node3["attributes"])
    assert "bindings" not in source.store.nodes[ext3]["matter"]


def test_group_binding_parsed(source):
    # A switch's group binding carries only Group(2) + fabricIndex — no target
    # node, no cluster (means "all commands to the group").
    binds = MatterSource._bindings({"2/30/0": [{"2": 1, "254": 2}]})
    assert binds == [{"endpoint": 2, "targetNodeId": None, "group": 1,
                      "targetEndpoint": None, "cluster": None}]


def test_groups_parsed():
    # A light: holds the key (GroupKeyMap) and is a named member (GroupTable).
    light = MatterSource._groups({
        "0/63/0": [{"1": 1, "2": 1, "254": 2}],
        "0/63/1": [{"1": 1, "2": [1], "3": "MIU", "254": 2}],
    })
    assert light == [{"groupId": 1, "keySetId": 1, "name": "MIU",
                      "member": True, "endpoints": [1]}]
    # A switch: holds the key but its GroupTable is empty → key holder, not member.
    switch = MatterSource._groups({
        "0/63/0": [{"1": 1, "2": 1, "254": 2}],
        "0/63/1": [],
    })
    assert switch == [{"groupId": 1, "keySetId": 1, "name": None,
                       "member": False, "endpoints": None}]
    assert MatterSource._groups({}) == []


def test_acl_parsed():
    acl = MatterSource._acl({"0/31/0": [
        {"1": 5, "2": 2, "3": [112233], "4": None, "254": 2},
        {"1": 5, "2": 2, "3": [39], "4": [{"0": 6, "1": 1, "2": None}], "254": 2},
        {"1": 3, "2": 3, "3": [2], "4": None, "254": 2},
    ]})
    assert acl[0] == {"privilege": 5, "privilegeName": "administer",
                      "authMode": 2, "authModeName": "case", "subjects": [112233],
                      "targets": [], "fabricIndex": 2}
    assert acl[1]["targets"] == [{"cluster": 6, "endpoint": 1, "deviceType": None}]
    # Group auth-mode entry: subject is a group id.
    assert acl[2]["authModeName"] == "group" and acl[2]["subjects"] == [2]


def test_attribute_update_event(source, nodes):
    node3 = next(n for n in nodes if n["node_id"] == 3)
    source.nodes[3] = node3
    source.ingest_node(node3)
    ext = source._thread_ext_addr(node3["attributes"])

    source._handle_event("attribute_updated", [3, "0/40/5", "Living Room Bulb"])
    assert source.store.nodes[ext]["matter"]["nodeLabel"] == "Living Room Bulb"
