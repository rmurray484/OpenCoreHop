"""What this node sends itself reaches the brokers, as sent (OpenCoreHop).

A node that hosts the repeater, the rooms and the companions is the only one that
can report them: an observer hears its neighbours, never itself. Since own sends
stopped being published as fake receptions (0 dBm, 0 dB), such a node told the
brokers nothing about its own identities: on a map fed by MQTT its rooms went
"silent" though they advertised every four hours (seen on 2 December 2026).
"""

from unittest.mock import MagicMock, patch

from repeater.data_acquisition.storage_collector import StorageCollector
from repeater.data_acquisition.storage_utils import PacketRecord

ADVERT = 4
RECEPTION_KEYS = {
    "origin", "origin_id", "timestamp", "type", "direction", "time", "date", "len", "packet_type",
    "route", "payload_len", "raw", "SNR", "RSSI", "score", "duration", "hash",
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
        "timestamp": 1700000000.0, "type": ADVERT, "route": 1, "rssi": -90, "snr": 7.5, "score": 0.5,
        "payload_length": 32, "packet_hash": "DEADBEEF" + "00" * 4, "raw_packet": bytes(range(40)).hex(),
        "airtime_ms": 123.0, "transmitted": False,
    }
    record.update(overrides)
    return record


def sent(**overrides) -> dict:
    """The record the engine keeps for a packet this node originated and transmitted."""
    record = heard(rssi=None, snr=None, score=None, local_origin=True, local_transmission=True,
                   transmitted=True)
    record.update(overrides)
    return record


def published(collector) -> dict:
    collector.mqtt_handler.publish_packet.assert_called_once()
    return collector.mqtt_handler.publish_packet.call_args.args[0]


def test_what_this_node_sent_is_published_as_sent_with_no_signal_level(tmp_path):
    collector = a_collector(tmp_path)
    collector._publish_packet_sync(sent(), skip_mqtt=False)
    message = published(collector)
    assert message["direction"] == "tx" and message["type"] == "PACKET"
    assert message["raw"] == bytes(range(40)).hex() and message["len"] == "40"
    assert message["duration"] == "123" and message["packet_type"] == str(ADVERT)
    # A send has no signal level: the keys are left out, not filled with zeros.
    assert set(message) | {"timestamp"} == RECEPTION_KEYS - {"SNR", "RSSI", "score"}
    assert "SNR" not in message and "RSSI" not in message and "score" not in message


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
    collector._publish_packet_sync(sent(transmitted=False, drop_reason="TX failed"), skip_mqtt=False)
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


def test_only_a_packet_made_here_and_really_sent_counts_as_an_own_send():
    assert PacketRecord.is_own_send(sent()) is True
    assert PacketRecord.is_own_send(sent(local_transmission=False)) is True  # local_origin is enough
    assert PacketRecord.is_own_send(heard()) is False
    assert PacketRecord.is_own_send(heard(transmitted=True)) is False  # a relay
    assert PacketRecord.is_own_send(sent(transmitted=False)) is False
    assert PacketRecord.is_own_send(sent(rssi=-80)) is False  # a signal level means it was heard
    assert PacketRecord.is_own_send({"transmitted": True, "rssi": None, "snr": None}) is False
