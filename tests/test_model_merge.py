import json
from pathlib import Path

import pytest

from thread_dashboard.config import Config
from thread_dashboard.model import StateStore, merge_node
from thread_dashboard.sources.matter import MatterSource

FIXTURES = Path(__file__).parent / "fixtures"


def test_mdns_name_in_merge_chain():
    merged = merge_node("aa", {"mdns": {"name": "Miu Indoor"}, "thread": {"role": "child"}})
    assert merged["name"] == "Miu Indoor"
    # HA name still wins over mdns.
    merged = merge_node("aa", {"mdns": {"name": "Miu Indoor"}, "ha": {"name": "书房温度计"}})
    assert merged["name"] == "书房温度计"


def test_area_exposed():
    merged = merge_node("aa", {"ha": {"area": "Office"}})
    assert merged["area"] == "Office"


def test_non_thread_matter_listed_separately():
    source = MatterSource(Config(), StateStore())
    nodes = json.loads((FIXTURES / "matter_nodes.json").read_text())["result"]
    for n in nodes:
        source.ingest_node(n)
    others = source.store.summary.get("otherMatter", [])
    thread_count = sum(
        1 for n in nodes if source._thread_ext_addr(n["attributes"]) is not None
    )
    assert len(others) == len(nodes) - thread_count > 0
    assert all(o["network"] != "thread" for o in others)
    assert all("nodeId" in o for o in others)
