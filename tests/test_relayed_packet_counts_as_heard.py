"""One radio: a packet that was heard and relayed counts as heard too (OpenCoreHop).

Nothing named the ingress radio on a single-radio node, and the statistics took a
transmitted row without that name for one the node had originated. Seen on a real
repeater: a message from a handheld raised "sent" and left "heard" unchanged.
"""

import time

from repeater.data_acquisition.sqlite_handler import SQLiteHandler
from repeater.data_acquisition.storage_collector import StorageCollector

ONE_RADIO = [
    {
        "radio_id": "radio0",
        "spreading_factor": 7,
        "bandwidth_hz": 62500,
        "coding_rate": 5,
        "preamble_length": 16,
    }
]


def record(**over):
    base = {"timestamp": time.time(), "type": 5, "route": 1, "length": 35, "transmitted": False}
    base.update(over)
    return base


class Collector:
    """Just what _with_ingress_radio reads."""

    _with_ingress_radio = StorageCollector._with_ingress_radio

    def __init__(self, single):
        self._single_radio_id = single


def test_a_heard_packet_is_stored_with_its_radio_and_the_published_record_is_untouched():
    c = Collector("radio0")
    heard = record(transmitted=True, rssi=-65, snr=12.0)
    stored = c._with_ingress_radio(heard)
    assert stored["rx_radio_id"] == "radio0"
    assert "rx_radio_id" not in heard or heard.get("rx_radio_id") is None


def test_what_this_node_originated_keeps_no_ingress_radio():
    c = Collector("radio0")
    for own in (
        record(transmitted=True, rssi=None),
        record(transmitted=True, rssi=0),
        record(transmitted=True, rssi=-65, local_transmission=True),
        record(transmitted=True, rssi=True),
    ):
        assert c._with_ingress_radio(own).get("rx_radio_id") is None


def test_a_node_with_several_radios_is_left_alone_and_a_given_radio_is_kept():
    assert Collector(None)._with_ingress_radio(record(rssi=-65)).get("rx_radio_id") is None
    named = record(rssi=-65, rx_radio_id="link")
    assert Collector("radio0")._with_ingress_radio(named) is named


def test_relayed_packets_are_counted_heard_and_sent(tmp_path):
    db = SQLiteHandler(tmp_path)
    c = Collector("radio0")
    now = time.time()
    db.store_packet(
        c._with_ingress_radio(record(timestamp=now - 30, transmitted=True, rssi=-65, snr=12.0))
    )  # relayed
    db.store_packet(
        c._with_ingress_radio(record(timestamp=now - 20, transmitted=True, rssi=None))
    )  # our own
    db.store_packet(
        c._with_ingress_radio(record(timestamp=now - 10, transmitted=False, rssi=-90, snr=3.0))
    )  # heard only
    air = db.get_airtime_buckets(now - 3600, now + 1, 3600, radio_profiles=ONE_RADIO)
    assert (air["rx_total"], air["tx_total"]) == (2, 2)
    rates = db.get_radio_packet_rates(now - 3600, now + 1, 3600, radio_profiles=ONE_RADIO)
    assert (rates["radios"][0]["rx_total"], rates["radios"][0]["tx_total"]) == (2, 2)


def test_packets_stored_before_the_fix_are_repaired_once(tmp_path):
    db = SQLiteHandler(tmp_path)
    now = time.time()
    db.store_packet(
        record(timestamp=now - 30, transmitted=True, rssi=-65, snr=12.0)
    )  # relayed, old style
    db.store_packet(record(timestamp=now - 20, transmitted=True, rssi=None))  # our own
    db.store_packet(record(timestamp=now - 10, transmitted=False, rssi=-90))  # heard only
    before = db.get_airtime_buckets(now - 3600, now + 1, 3600, radio_profiles=ONE_RADIO)
    assert (before["rx_total"], before["tx_total"]) == (1, 2)  # the defect
    assert db.name_ingress_radio_of_heard_packets("radio0") == 1
    assert db.name_ingress_radio_of_heard_packets("radio0") == 0
    after = db.get_airtime_buckets(now - 3600, now + 1, 3600, radio_profiles=ONE_RADIO)
    assert (after["rx_total"], after["tx_total"]) == (2, 2)
