"""Periodic statistics are batched in memory to spare flash storage (OpenCoreHop)."""

import sqlite3

from repeater.data_acquisition.network_usage import NetworkUsageCollector
from repeater.data_acquisition.sqlite_handler import SQLiteHandler
from repeater.data_acquisition.storage_collector import read_write_batch_seconds


def _count(tmp_path, table):
    with sqlite3.connect(tmp_path / "repeater.db") as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # nosec B608


def test_setting_defaults_and_bounds():
    assert read_write_batch_seconds({}) == 300
    assert read_write_batch_seconds({"storage": None}) == 300
    assert read_write_batch_seconds({"storage": {"write_batch_seconds": 0}}) == 0
    assert read_write_batch_seconds({"storage": {"write_batch_seconds": "60"}}) == 60
    assert read_write_batch_seconds({"storage": {"write_batch_seconds": -5}}) == 0
    assert read_write_batch_seconds({"storage": {"write_batch_seconds": 99999}}) == 3600
    assert read_write_batch_seconds({"storage": {"write_batch_seconds": "soon"}}) == 300
    assert read_write_batch_seconds({"storage": {"write_batch_seconds": True}}) == 300
    assert read_write_batch_seconds({"storage": {"write_batch_seconds": float("nan")}}) == 300


def test_noise_floor_written_at_once_by_default(tmp_path):
    db = SQLiteHandler(tmp_path)
    db.store_noise_floor({"timestamp": 1000.0, "noise_floor_dbm": -110.0})
    assert _count(tmp_path, "noise_floor") == 1


def test_noise_floor_batched_then_flushed(tmp_path):
    db = SQLiteHandler(tmp_path)
    db.noise_batch_seconds = 300
    for i in range(5):
        db.store_noise_floor({"timestamp": 1000.0 + i, "noise_floor_dbm": -110.0 - i})
    assert _count(tmp_path, "noise_floor") == 0
    db.flush_noise_floor()
    assert _count(tmp_path, "noise_floor") == 5
    db.flush_noise_floor()
    assert _count(tmp_path, "noise_floor") == 5


def test_noise_floor_batch_written_when_due(tmp_path, monkeypatch):
    import repeater.data_acquisition.sqlite_handler as module

    now = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: now[0])
    db = SQLiteHandler(tmp_path)
    db.noise_batch_seconds = 300
    db.store_noise_floor({"timestamp": 1.0, "noise_floor_dbm": -100.0})
    now[0] = 399.0
    db.store_noise_floor({"timestamp": 2.0, "noise_floor_dbm": -101.0})
    assert _count(tmp_path, "noise_floor") == 0
    now[0] = 400.0
    db.store_noise_floor({"timestamp": 3.0, "noise_floor_dbm": -102.0})
    assert _count(tmp_path, "noise_floor") == 3


def test_noise_floor_batch_is_bounded(tmp_path):
    db = SQLiteHandler(tmp_path)
    db.noise_batch_seconds = 3600
    for i in range(db.NOISE_BATCH_MAX_ROWS):
        db.store_noise_floor({"timestamp": float(i), "noise_floor_dbm": -100.0})
    assert _count(tmp_path, "noise_floor") == db.NOISE_BATCH_MAX_ROWS


def test_noise_floor_readers_see_pending_samples(tmp_path):
    import time

    db = SQLiteHandler(tmp_path)
    db.noise_batch_seconds = 300
    db.store_noise_floor({"timestamp": time.time(), "noise_floor_dbm": -108.0})
    assert _count(tmp_path, "noise_floor") == 0
    stats = db.get_noise_floor_stats(hours=1)
    assert _count(tmp_path, "noise_floor") == 1
    assert stats

    db.store_noise_floor({"timestamp": time.time(), "noise_floor_dbm": -107.0})
    history = db.get_noise_floor_history(hours=1)
    assert _count(tmp_path, "noise_floor") == 2
    assert history


def _collector(tmp_path, clock, interval):
    return NetworkUsageCollector(
        SQLiteHandler(tmp_path), clock=lambda: clock[0], counters=dict, flush_interval=interval
    )


def _one_pass(collector):
    """One turn of the worker loop, without the thread."""
    collector.sample()
    collector.flush_if_due()


def test_usage_flush_interval_spaces_out_commits(tmp_path):
    clock = [600000.0]
    collector = _collector(tmp_path, clock, 300)
    for _ in range(31):  # 0 s .. 300 s, one sample every 10 s
        collector.record_mqtt("mqtt:test", "Test", "abc")
        _one_pass(collector)
        clock[0] += 10
    # First pass writes, then one write when 300 s have gone by.
    assert _count(tmp_path, "network_usage_batches") == 2


def test_usage_without_interval_commits_every_sample(tmp_path):
    clock = [600000.0]
    collector = _collector(tmp_path, clock, 0)
    for _ in range(5):
        _one_pass(collector)
        clock[0] += 10
    assert _count(tmp_path, "network_usage_batches") == 5


def test_usage_snapshot_reads_what_is_still_in_memory(tmp_path):
    clock = [600000.0]
    collector = _collector(tmp_path, clock, 300)
    _one_pass(collector)
    clock[0] += 10
    collector.record_mqtt("mqtt:test", "Test", "abcd")
    _one_pass(collector)
    assert collector.database.get_usage_totals(0, 9999999999) == [] or not any(
        r["kind"] == "mqtt" for r in collector.database.get_usage_totals(0, 9999999999)
    )
    clock[0] += 120
    report = collector.snapshot(hours=1)
    assert report["mqtt"]["messages"] == 1
    assert report["mqtt"]["upload_bytes"] == 4


def test_usage_clock_going_backwards_still_flushes(tmp_path):
    clock = [600000.0]
    collector = _collector(tmp_path, clock, 300)
    _one_pass(collector)
    clock[0] -= 5000  # clock corrected by NTP after a boot without RTC
    _one_pass(collector)
    assert _count(tmp_path, "network_usage_batches") == 2


def test_usage_shutdown_flushes(tmp_path):
    collector = NetworkUsageCollector(SQLiteHandler(tmp_path), counters=dict, flush_interval=300)
    collector.start()
    collector.record_mqtt("mqtt:test", "Test", "abc")
    collector.stop()
    assert collector.database.get_usage_totals(0, 9999999999)[0]["messages"] == 1
