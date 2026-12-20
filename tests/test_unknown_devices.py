import asyncio
import json
from pathlib import Path

from thread_dashboard.config import Config
from thread_dashboard.model import StateStore
from thread_dashboard.sources.ha import HaAuth, HaSource, parse_matter_node_id
from thread_dashboard.sources.matter import MatterSource
from thread_dashboard.sources.mdns import (
    GOOGLECAST_SERVICE,
    MESHCOP_SERVICE,
    MdnsSource,
    parse_service_record,
)
from thread_dashboard.sources.otbr_api import OtbrSource
from test_esphome import fake_ha_ws

FIXTURES = Path(__file__).parent / "fixtures"


def test_matter_telink_nodes_use_fe80_iid_instead_of_mismatched_hw_addr():
    """Zemismart MT01 (Telink IEEE802154_b91) reports a non-mesh address in
    GeneralDiagnostics field 4; field 6's fe80:: link-local IID^0x02 matches OTBR.
    """
    store = StateStore()
    source = MatterSource(Config(), store)
    nodes = json.loads((FIXTURES / "matter_nodes.json").read_text())["result"]
    for n in nodes:
        if n["node_id"] in (7, 8, 9):
            source.ingest_node(n)

    # All 3 land on their true OTBR Thread extAddresses, not field 4's bogus hex.
    assert set(store.nodes.keys()) == {
        "26fee62c24860790",
        "5293959ff8e7dd8c",
        "66f71b7e9d227877",
    }
    assert store.nodes["5293959ff8e7dd8c"]["matter"]["nodeId"] == 8
    assert store.nodes["66f71b7e9d227877"]["matter"]["nodeId"] == 9


def test_meshcop_and_googlecast_identify_third_party_border_routers():
    store = StateStore()
    store.set_summary(extPanId="91c996d5bbccc50e", networkName="home-assistant")
    # Three routers in the mesh: rpi OTBR + two Google Border Routers.
    store.set_node_section(
        "f2530a32de90996d",
        "thread",
        {"role": "router", "isBorderRouter": True, "hostName": "rpi"},
    )
    store.set_node_section("4a1dcc31c076aa86", "thread", {"role": "router"})
    store.set_node_section("e662dd260a5afa1b", "thread", {"role": "router"})

    mdns = MdnsSource(Config(), store)

    hub_mc = f"Google Inc. Google Nest Hub Max #AA86.{MESHCOP_SERVICE}"
    mdns.services[hub_mc] = parse_service_record(
        MESHCOP_SERVICE,
        hub_mc,
        [],
        {
            b"xa": bytes.fromhex("4a1dcc31c076aa86"),
            b"xp": bytes.fromhex("91c996d5bbccc50e"),
            b"vn": b"Google Inc.",
            b"mn": b"Google Nest Hub Max",
            b"tv": b"1.4.0",
            b"nn": b"home-assistant",
            b"vcd": b"04BFA99392581D32029D6957C08DAF34",
        },
        server="fuchsia-ac67-8490-361c.local.",
        ipv4_addresses=["192.168.90.220"],
    )
    hub_cast = f"Google-Nest-Hub-Max-66e4.{GOOGLECAST_SERVICE}"
    mdns.services[hub_cast] = parse_service_record(
        GOOGLECAST_SERVICE,
        hub_cast,
        [],
        {
            b"id": b"66e434110367189cc23d2703e7cd670d",
            b"cd": b"04BFA99392581D32029D6957C08DAF34",
            b"md": b"Google Nest Hub Max",
            b"fn": b"Q Room display",
        },
        server="fuchsia-ac67-8490-361c.local.",
        ipv4_addresses=["192.168.90.220"],
    )

    # Speaker groups on the same IP must be ignored so they don't overwrite the device name.
    grp_cast = f"Google-Cast-Group-all.{GOOGLECAST_SERVICE}"
    assert (
        parse_service_record(
            GOOGLECAST_SERVICE,
            grp_cast,
            [],
            {b"md": b"Google Cast Group", b"fn": b"All speakers"},
            ipv4_addresses=["192.168.90.220"],
        )
        is None
    )

    # A border router from a neighbor's different Thread network (xp mismatch) is ignored.
    foreign_mc = f"Foreign BR.{MESHCOP_SERVICE}"
    mdns.services[foreign_mc] = parse_service_record(
        MESHCOP_SERVICE,
        foreign_mc,
        [],
        {
            b"xa": bytes.fromhex("e662dd260a5afa1b"),
            b"xp": bytes.fromhex("deadbeefcafebabe"),
            b"vn": b"Apple",
            b"mn": b"AppleTV",
        },
    )

    otbr_mc = f"OpenThread BorderRouter #996D.{MESHCOP_SERVICE}"
    mdns.services[otbr_mc] = parse_service_record(
        MESHCOP_SERVICE,
        otbr_mc,
        [],
        {
            b"xa": bytes.fromhex("f2530a32de90996d"),
            b"xp": bytes.fromhex("91c996d5bbccc50e"),
            b"vn": b"OpenThread",
            b"mn": b"BorderRouter",
            b"tv": b"1.4.0",
        },
        server="otf2530a32de90996d.local.",
        ipv4_addresses=["192.168.90.237"],
    )

    mdns._apply()
    snap = store.snapshot()

    hub = snap["nodes"]["4a1dcc31c076aa86"]
    assert hub["name"] == "Q Room display"
    assert hub["role"] == "border-router"
    assert hub["borderRouter"] is True
    assert hub["online"] is True
    assert hub["br"]["castId"] == "66e434110367189cc23d2703e7cd670d"
    assert hub["br"]["host"] == "192.168.90.220"

    # rpi keeps its concise hostName ("rpi") rather than "OpenThread BorderRouter",
    # and picks up online=True + Thread version from MeshCoP.
    rpi = snap["nodes"]["f2530a32de90996d"]
    assert rpi["name"] == "rpi"
    assert rpi["online"] is True
    assert rpi["br"]["threadVersion"] == "1.4.0"

    # Foreign xp did not attach to e662dd260a5afa1b.
    assert snap["nodes"]["e662dd260a5afa1b"]["br"] == {}
    assert snap["nodes"]["e662dd260a5afa1b"]["borderRouter"] is False


def test_otbr_stale_device_marked_offline():
    store = StateStore()
    otbr = OtbrSource(Config(), store)
    otbr.ingest_devices({
        "data": [
            {
                "id": "b226bce652e33eb3",
                "type": "threadDevice",
                "attributes": {
                    "extAddress": "b226bce652e33eb3",
                    "role": "child",
                    "mode": {"fullThreadDevice": True, "rxOnWhenIdle": True},
                    "created": "2026-12-20T01:21:32+00:00",
                    "updated": "2026-12-20T06:15:16+00:00",
                },
            },
            {
                "id": "26fee62c24860790",
                "type": "threadDevice",
                "attributes": {
                    "extAddress": "26fee62c24860790",
                    "role": "child",
                    "mode": {"fullThreadDevice": True, "rxOnWhenIdle": False},
                    "created": "2026-12-13T10:21:39+00:00",
                    "updated": "2026-12-20T01:28:02+00:00",
                },
            },
        ]
    })

    snap = store.snapshot()
    assert not snap["nodes"]["b226bce652e33eb3"]["thread"].get("stale")
    assert snap["nodes"]["b226bce652e33eb3"]["online"] is None

    retired = snap["nodes"]["26fee62c24860790"]
    assert retired["thread"]["stale"] is True
    assert retired["online"] is False


async def test_ha_links_matter_by_node_id_and_cast_border_router_without_wifi_ghosts(tmp_path):
    assert (
        parse_matter_node_id(
            [["matter", "deviceid_4312907CEE9331BD-0000000000000008-MatterNodeDevice"]]
        )
        == 8
    )

    (tmp_path / "ha_token.json").write_text(json.dumps({"refresh_token": "ref"}))
    store = StateStore()

    # Matter Node 8 (Telink curtain) on its true Thread extAddress.
    store.set_node_section("5293959ff8e7dd8c", "thread", {"role": "child"})
    store.set_node_section(
        "5293959ff8e7dd8c", "matter", {"nodeId": 8, "available": True}
    )
    # Google Nest Hub Max Border Router.
    store.set_node_section("4a1dcc31c076aa86", "thread", {"role": "router"})
    store.set_node_section(
        "4a1dcc31c076aa86",
        "br",
        {
            "name": "Q Room display",
            "vendor": "Google Inc.",
            "model": "Google Nest Hub Max",
            "castId": "66e434110367189cc23d2703e7cd670d",
            "online": True,
        },
    )

    areas = [{"area_id": "bedroom", "name": "Bedroom"}, {"area_id": "q_room", "name": "Q Room"}]
    devices = [
        {
            "id": "dev_sheer_curtain",
            "name": "Zemismart MT01",
            "name_by_user": "卧室纱帘",
            "area_id": "bedroom",
            "manufacturer": "Zemismart",
            "model": "MT01",
            "sw_version": "1.0",
            "identifiers": [
                ["matter", "deviceid_4312907CEE9331BD-0000000000000008-MatterNodeDevice"]
            ],
            "connections": [],
        },
        # Wi-Fi Matter bulb (Node 54, not in store.nodes because MatterSource routed it
        # to summary.otherMatter) — must NOT create a phantom node in store.nodes!
        {
            "id": "dev_wifi_bulb",
            "name": "Bedroom dressing 2",
            "name_by_user": None,
            "area_id": "bedroom",
            "manufacturer": "Leedarson",
            "model": "Smart RGBTW Bulb",
            "sw_version": "3.00.00",
            "identifiers": [
                ["matter", "deviceid_4312907CEE9331BD-0000000000000036-MatterNodeDevice"]
            ],
            "connections": [],
        },
        {
            "id": "dev_nest_hub",
            "name": "Q Room display",
            "name_by_user": "Nest Hub Max",
            "area_id": "q_room",
            "manufacturer": "Google Inc.",
            "model": "Google Nest Hub Max",
            "sw_version": None,
            "identifiers": [["cast", "66e434110367189cc23d2703e7cd670d"]],
            "connections": [],
        },
    ]
    entities = [
        {
            "entity_id": "cover.wo_shi_sha_lian",
            "device_id": "dev_sheer_curtain",
            "platform": "matter",
            "disabled_by": None,
        },
        {
            "entity_id": "media_player.q_room_display",
            "device_id": "dev_nest_hub",
            "platform": "cast",
            "disabled_by": None,
        },
    ]
    states = [
        {
            "entity_id": "cover.wo_shi_sha_lian",
            "state": "closed",
            "attributes": {"friendly_name": "卧室纱帘"},
        },
        # Even if HA's Chromecast entity is unavailable across VLANs, a live
        # _meshcop._udp Border Router stays online=True on the Thread map.
        {
            "entity_id": "media_player.q_room_display",
            "state": "unavailable",
            "attributes": {"friendly_name": "Nest Hub Max"},
        },
    ]

    async with fake_ha_ws(devices, entities, areas, [], states) as ha_url:
        cfg = Config(ha_url=ha_url, data_dir=tmp_path)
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
    # Only the 2 real Thread nodes exist; no Wi-Fi Matter ghost or split Telink ghost.
    assert set(snap["nodes"].keys()) == {"5293959ff8e7dd8c", "4a1dcc31c076aa86"}

    sheer = snap["nodes"]["5293959ff8e7dd8c"]
    assert sheer["name"] == "卧室纱帘"
    assert sheer["area"] == "Bedroom"

    hub = snap["nodes"]["4a1dcc31c076aa86"]
    assert hub["name"] == "Nest Hub Max"
    assert hub["area"] == "Q Room"
    assert hub["borderRouter"] is True
    assert hub["online"] is True
