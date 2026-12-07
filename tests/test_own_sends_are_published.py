"""The adverts this node sends to its neighbours reach the brokers, as sent (OpenCoreHop).

A node that hosts the repeater, the rooms and the companions is the only one that
can report them: an observer hears its neighbours, never itself. Since own sends
stopped being published as fake receptions (0 dBm, 0 dB), such a node told the
brokers nothing about its own identities: on a map fed by MQTT its rooms went
"silent" though they advertised every four hours (seen on 2 December 2026).

Only those adverts are reported as sent, as MeshCore's observer firmware does for
itself: over a week, the repeater this node replaced published 39 zero-hop adverts
and 3 floods as "tx", and nothing else.
"""

from unittest.mock import MagicMock, patch

from repeater.data_acquisition.storage_collector import StorageCollector
from repeater.bridge_port import WIRE_RSSI, WIRE_SNR
from repeater.data_acquisition.storage_utils import PacketRecord

ADVERT, TEXT, CONTROL = 4, 2, 11
FLOOD, DIRECT = 1, 2
RECEPTION_KEYS = {
    "origin",
    "origin_id",
    "timestamp",
    "type",
    "direction",
    "time",
    "date",
    "len",
    "packet_type",
    "route",
    "payload_len",
    "raw",
    "SNR",
    "RSSI",
    "score",
    "duration",
    "hash",
}


def a_collector(tmp_path) -> StorageCollector:
    config = {"storage": {"storage_dir": str(tmp_path)}, "repeater": {"node_name": "test-node"}}
    with (
        patch("repeater.data_acquisition.storage_collector.SQLiteHandler"),
        patch("repeater.data_acquisition.storage_collector.RRDToolHandler"),
        patch("repeater.data_acquisition.hardware_stats.HardwareStatsCollector"),
    ):
        collector = StorageCollector(config=config)
    collector._stats_stop_event.set()
    if collector._stats_thread is not None:
        collector._stats_thread.join(timeout=1)
    collector.mqtt_handler = MagicMock()
    collector.mqtt_handler.public_key = "AB" * 32
    collector._publish_to_glass = MagicMock()
    collector.websocket_broadcast_packet = MagicMock()
    collector.websocket_available = True
    return collector


def heard(**overrides) -> dict:
    record = {
        "timestamp": 1700000000.0,
        "type": ADVERT,
        "route": FLOOD,
        "rssi": -90,
        "snr": 7.5,
        "score": 0.5,
        "payload_length": 32,
        "packet_hash": "DEADBEEF" + "00" * 4,
        "raw_packet": bytes(range(40)).hex(),
        "airtime_ms": 123.0,
        "transmitted": False,
    }
    record.update(overrides)
    return record


def sent(**overrides) -> dict:
    """The record the engine keeps for an advert this node sent to its direct neighbours."""
    record = heard(
        rssi=None,
        snr=None,
        score=None,
        local_origin=True,
        local_transmission=True,
        transmitted=True,
        route=DIRECT,
    )
    record.update(overrides)
    return record


def published(collector) -> dict:
    collector.mqtt_handler.publish_packet.assert_called_once()
    return collector.mqtt_handler.publish_packet.call_args.args[0]


def test_an_advert_sent_to_the_neighbours_is_published_as_sent_at_the_level_of_a_link_with_no_radio(
    tmp_path,
):
    collector = a_collector(tmp_path)
    collector._publish_packet_sync(sent(), skip_mqtt=False)
    message = published(collector)
    assert message["direction"] == "tx" and message["type"] == "PACKET" and message["route"] == "D"
    assert message["raw"] == bytes(range(40)).hex() and message["len"] == "40"
    assert message["duration"] == "123" and message["packet_type"] == str(ADVERT)
    # No radio measured a send. It carries the one level every link that does not go
    # through a radio is reported at, the bridge port's, never zeros and never a guess.
    assert (message["SNR"], message["RSSI"]) == (str(WIRE_SNR), str(WIRE_RSSI)) == ("10.0", "-60")
    assert set(message) | {"timestamp"} == RECEPTION_KEYS - {"score"}
    assert "score" not in message


def test_a_reception_is_published_exactly_as_before(tmp_path):
    collector = a_collector(tmp_path)
    collector._publish_packet_sync(heard(), skip_mqtt=False)
    message = published(collector)
    assert message["direction"] == "rx"
    assert (message["SNR"], message["RSSI"], message["score"]) == ("7.5", "-90", "500")
    assert set(message) | {"timestamp"} == RECEPTION_KEYS


def test_a_relayed_packet_stays_a_reception(tmp_path):
    # Heard, then repeated: it is reported once, as heard.
    collector = a_collector(tmp_path)
    collector._publish_packet_sync(heard(transmitted=True), skip_mqtt=False)
    message = published(collector)
    assert message["direction"] == "rx" and message["RSSI"] == "-90"


def test_a_send_that_never_left_is_not_published(tmp_path):
    collector = a_collector(tmp_path)
    collector._publish_packet_sync(
        sent(transmitted=False, drop_reason="TX failed"), skip_mqtt=False
    )
    collector.mqtt_handler.publish_packet.assert_not_called()


def test_a_copy_handed_to_an_identity_hosted_here_is_not_published(tmp_path):
    # "Delivered locally": neither heard on a radio nor sent by it.
    collector = a_collector(tmp_path)
    record = heard(rssi=None, snr=None, score=None, drop_reason="Delivered locally")
    collector._publish_packet_sync(record, skip_mqtt=False)
    collector.mqtt_handler.publish_packet.assert_not_called()


def test_an_invalid_packet_is_still_withheld_whoever_made_it(tmp_path):
    collector = a_collector(tmp_path)
    collector._publish_packet_sync(sent(), skip_mqtt=True)
    collector.mqtt_handler.publish_packet.assert_not_called()


def test_a_flood_made_here_is_left_to_come_back_with_its_real_signal(tmp_path):
    # A neighbour repeats it and it is then reported as heard. Reported as sent first, a
    # broker that keeps one observation per packet and observer would drop the real one.
    collector = a_collector(tmp_path)
    collector._publish_packet_sync(sent(route=FLOOD), skip_mqtt=False)
    collector.mqtt_handler.publish_packet.assert_not_called()


def test_nothing_else_this_node_sends_is_published_as_sent(tmp_path):
    for kind in (TEXT, CONTROL, 0, 1, 3, 8):  # messages, requests, acknowledgements, paths
        collector = a_collector(tmp_path)
        collector._publish_packet_sync(sent(type=kind), skip_mqtt=False)
        collector.mqtt_handler.publish_packet.assert_not_called()


def test_only_an_advert_sent_from_here_to_the_neighbours_counts():
    assert PacketRecord.is_own_send(sent()) is True
    assert PacketRecord.is_own_send(sent(route=3)) is True  # direct, with transport codes
    assert (
        PacketRecord.is_own_send(sent(local_transmission=False)) is True
    )  # local_origin is enough
    assert PacketRecord.is_own_send(sent(route=FLOOD)) is False
    assert PacketRecord.is_own_send(sent(type=TEXT)) is False
    assert PacketRecord.is_own_send(heard()) is False
    assert PacketRecord.is_own_send(heard(transmitted=True)) is False  # a relay
    assert PacketRecord.is_own_send(sent(transmitted=False)) is False
    assert PacketRecord.is_own_send(sent(rssi=-80)) is False  # a signal level means it was heard
    assert (
        PacketRecord.is_own_send(
            {"transmitted": True, "rssi": None, "snr": None, "type": ADVERT, "route": DIRECT}
        )
        is False
    )
