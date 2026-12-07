"""The dashboard counts what the radio heard, not what the node says itself.

A row of ``packets`` is a packet the radio received or one the node made: its
adverts, its replies, what the rooms and companions it hosts send. Both were
counted as received ("RX Packets") and, once sent, as relayed ("Forward"). On a
quiet node in December 2026 the dashboard said 380 received and 188 relayed in a
day where the radio had heard 105 packets and the node had relayed 2.
"""

import time

import pytest

from repeater.data_acquisition import sqlite_handler
from repeater.data_acquisition.sqlite_handler import NOT_A_LOSS, SQLiteHandler

RADIO = [
    {
        "radio_id": "radio0",
        "frequency_hz": 910525000,
        "bandwidth_hz": 62500,
        "spreading_factor": 7,
        "coding_rate": 5,
        "preamble_length": 17,
    }
]
BRIDGE = RADIO + [dict(RADIO[0], radio_id="radio1", frequency_hz=910100000)]

ADVERT, TEXT, CONTROL = 4, 2, 11
FLOOD, DIRECT = 1, 2


def _store(handler, **fields):
    record = {
        "timestamp": time.time() - 60,
        "type": TEXT,
        "route": FLOOD,
        "length": 40,
        "transmitted": False,
        "is_duplicate": False,
        "rssi": -90,
        "snr": 5.0,
    }
    record.update(fields)
    handler.store_packet(record)


def _own(handler, **fields):
    """Made by the node: on the air or not, the radio never received it."""
    _store(handler, rssi=None, snr=None, **fields)


@pytest.fixture
def a_day(tmp_path):
    """The mix of a quiet node: mostly its own voice."""
    handler = SQLiteHandler(tmp_path)
    # Its own adverts and discovery requests, sent.
    for _ in range(6):
        _own(handler, type=ADVERT, route=DIRECT, transmitted=True)
    for _ in range(4):
        _own(handler, type=CONTROL, route=DIRECT, transmitted=True)
    # What its rooms and companions hand each other without a radio.
    for _ in range(3):
        _own(handler, type=TEXT, route=DIRECT, drop_reason="Delivered locally")
    # Heard and relayed.
    _store(handler, type=TEXT, route=FLOOD, rssi=-80, snr=8.0, transmitted=True)
    _store(handler, type=ADVERT, route=FLOOD, rssi=-100, snr=-4.0, transmitted=True)
    # Heard, not relayed, and no loss.
    _store(handler, type=TEXT, route=DIRECT, drop_reason="Delivered locally")
    _store(handler, type=ADVERT, route=DIRECT, drop_reason="Zero-hop or last hop")
    _store(handler, type=ADVERT, route=FLOOD, drop_reason="Duplicate", is_duplicate=True)
    _store(handler, type=9, route=DIRECT, drop_reason="trace_received")
    _store(handler, type=ADVERT, route=DIRECT, drop_reason="Marked do not retransmit")
    _store(handler, type=TEXT, route=DIRECT, drop_reason="Direct: not for us")
    _store(handler, type=TEXT, route=FLOOD)  # an older row with no reason
    # Heard, and refused by a rule of this node.
    _store(handler, type=TEXT, route=FLOOD, drop_reason="FLOOD loop detected (minimal)")
    _store(handler, type=TEXT, route=FLOOD, drop_reason="Max flood hops limit reached (16/16)")
    return handler


def test_received_is_what_the_radio_heard_and_forwarded_what_it_relayed(a_day):
    stats = a_day.get_packet_stats(hours=24)

    assert stats["total_packets"] == 11  # not the 24 rows of the table
    assert stats["forwarded_packets"] == 2  # not the 12 packets sent
    assert stats["own_packets"] == 10
    assert stats["transmitted_packets"] == 12  # all of it on the air: relayed and own
    assert stats["dropped_packets"] == 2
    assert stats["duplicate_packets"] == 1
    assert stats["delivered_local_packets"] == 7
    # Every heard packet is in exactly one of the three.
    assert (
        stats["forwarded_packets"] + stats["dropped_packets"] + stats["delivered_local_packets"]
        == stats["total_packets"]
    )


def test_signal_averages_are_those_of_heard_packets(a_day):
    stats = a_day.get_packet_stats(hours=24)
    assert stats["avg_rssi"] == round((-80 - 100 - 90 * 9) / 11, 1)
    assert stats["avg_snr"] == round((8.0 - 4.0 + 5.0 * 9) / 11, 1)


def test_the_mix_of_types_and_reasons_is_that_of_heard_packets(a_day):
    stats = a_day.get_packet_stats(hours=24)
    types = {row["type"]: row["count"] for row in stats["packet_types"]}
    assert types == {TEXT: 6, ADVERT: 4, 9: 1}  # no CONTROL: all of those were the node's own
    reasons = {row["reason"]: row["count"] for row in stats["drop_reasons"]}
    assert reasons["Delivered locally"] == 1  # the three handed over inside the node are not heard

    by_type = a_day.get_packet_type_stats(hours=24)
    assert by_type["total_packets"] == 11
    assert by_type["packet_type_totals"]["Node Advertisement (ADVERT)"] == 4
    assert "Control (CONTROL)" not in by_type["packet_type_totals"]
    assert by_type["originated"] == {
        "packet_type_totals": {"Node Advertisement (ADVERT)": 6, "Control (CONTROL)": 4},
        "total_packets": 10,
    }

    by_route = a_day.get_route_stats(hours=24)
    assert by_route["total_packets"] == 11
    assert by_route["route_totals"] == {"Flood": 6, "Direct": 5}
    assert by_route["originated"] == {"route_totals": {"Direct": 10}, "total_packets": 10}


def test_the_reasons_marked_as_losses_add_up_to_the_dropped_count(a_day):
    """A screen listing "causes of dropped packets" under that count needs no list of its own."""
    reasons = a_day.get_packet_stats(hours=24)["drop_reasons"]

    assert {row["reason"] for row in reasons if row["loss"]} == {
        "FLOOD loop detected (minimal)",
        "Max flood hops limit reached (16/16)",
    }
    assert sum(row["count"] for row in reasons if row["loss"]) == 2  # dropped_packets
    assert {row["reason"] for row in reasons if not row["loss"]} == set(NOT_A_LOSS)


def test_the_charts_count_the_same_way(a_day):
    now = int(time.time())
    out = a_day.get_metrics_data(start_time=now - 600, end_time=now)
    metrics = out["metrics"]
    assert sum(metrics["rx_count"]) == 11
    assert sum(metrics["tx_count"]) == 12
    assert sum(metrics["drop_count"]) == 2
    assert sum(sum(values) for values in out["packet_types"].values()) == 11


def test_a_node_with_several_radios_gets_the_same_totals(a_day):
    one = a_day.get_packet_stats(hours=24)
    a_day._packet_stats_cache.clear()
    several = a_day.get_packet_stats(hours=24, radio_profiles=BRIDGE)
    for key in (
        "total_packets",
        "forwarded_packets",
        "own_packets",
        "transmitted_packets",
        "dropped_packets",
        "duplicate_packets",
        "delivered_local_packets",
        "avg_rssi",
        "avg_snr",
    ):
        assert several[key] == one[key], key


def test_a_packet_stored_with_a_level_of_zero_was_not_heard(tmp_path):
    """Older versions stored the node's own sends with 0 dBm: no radio reads 0."""
    handler = SQLiteHandler(tmp_path)
    _store(handler, rssi=0, snr=0.0, transmitted=True)
    _store(handler, rssi=-70, snr=9.0, transmitted=True)
    stats = handler.get_packet_stats(hours=24)
    assert (stats["total_packets"], stats["forwarded_packets"], stats["own_packets"]) == (1, 1, 1)
    assert stats["avg_rssi"] == -70.0


def test_an_empty_window_counts_nothing(tmp_path):
    stats = SQLiteHandler(tmp_path).get_packet_stats(hours=24)
    assert stats["total_packets"] == 0
    assert stats["forwarded_packets"] == 0 and stats["own_packets"] == 0
    assert stats["duplicate_packets"] == 0


def test_every_query_knows_the_same_reasons_that_are_no_loss():
    """The list is written out in each query, which stay fixed text: keep them level."""
    import inspect

    source = inspect.getsource(sqlite_handler)
    written = "', '".join(NOT_A_LOSS[:3]) + "',"
    assert source.count(f"'{written}") >= 5, "a query lost the list of reasons"
    for reason in NOT_A_LOSS:
        assert source.count(f"'{reason}'") >= 5, reason
