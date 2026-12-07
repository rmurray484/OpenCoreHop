"""The live signal sampler: only while watched, never insisting on a silent modem."""

import threading
import time

from repeater.web.signal_endpoints import NO_READING, SignalAPIEndpoints, SignalMonitor


class FakeRadio:
    def __init__(self, values):
        self.values = list(values)
        self.calls = 0
        self.timeouts = []

    def get_current_rssi(self, timeout=None):
        self.calls += 1
        self.timeouts.append(timeout)
        return self.values[(self.calls - 1) % len(self.values)]


def wait_until(condition, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


def test_nothing_is_sampled_until_someone_watches():
    radio = FakeRadio([-110])
    monitor = SignalMonitor(lambda: radio, rate=20)
    time.sleep(0.15)
    assert radio.calls == 0
    assert monitor.since() == []
    assert monitor.state()["running"] is False


def test_watching_collects_samples_and_since_returns_only_the_new_ones():
    radio = FakeRadio([-118, -117, -64])
    monitor = SignalMonitor(lambda: radio, rate=20)
    monitor.watch()
    assert wait_until(lambda: len(monitor.since()) >= 4)
    samples = monitor.since()
    assert [v for _, v in samples[:3]] == [-118, -117, -64]
    assert all(samples[i][0] <= samples[i + 1][0] for i in range(len(samples) - 1))
    cut = samples[1][0]
    assert all(t > cut for t, _ in monitor.since(cut))
    # A short timeout: a reading must never hold the modem for seconds.
    assert all(t is not None and t <= 0.5 for t in radio.timeouts)


def test_the_sampler_stops_by_itself_when_nobody_asks_any_more():
    radio = FakeRadio([-110])
    monitor = SignalMonitor(lambda: radio, rate=20, idle_stop_seconds=0.2)
    monitor.watch()
    assert wait_until(lambda: monitor.state()["running"])
    assert wait_until(lambda: not monitor.state()["running"])
    calls = radio.calls
    time.sleep(0.2)
    assert radio.calls == calls
    monitor.watch()
    assert wait_until(lambda: radio.calls > calls)


def test_a_silent_modem_is_not_asked_again_and_again():
    radio = FakeRadio([NO_READING])
    naps = []
    release = threading.Event()

    def sleep(seconds):
        naps.append(seconds)
        release.wait(0.05)

    monitor = SignalMonitor(lambda: radio, rate=20, idle_stop_seconds=0.3, sleep=sleep)
    monitor.watch()
    assert wait_until(lambda: not monitor.state()["running"])
    assert monitor.since() == []
    assert naps and all(n >= 3.0 for n in naps)
    assert monitor.state()["missed"] == radio.calls


def test_readings_that_are_not_a_level_are_dropped():
    for bad in (None, "x", True, 50, -200, float("nan")):
        radio = FakeRadio([bad])
        assert SignalMonitor(lambda: radio).read_once() is None
    assert SignalMonitor(lambda: FakeRadio([-97.6])).read_once() == -98


def test_a_radio_being_restarted_does_not_break_the_sampler():
    class Broken:
        def get_current_rssi(self, timeout=None):
            raise OSError("port closed")

    assert SignalMonitor(lambda: Broken()).read_once() is None

    def no_radio():
        raise RuntimeError("no radio yet")

    monitor = SignalMonitor(no_radio)
    assert monitor.read_once() is None
    assert monitor.supported() is False


def test_endpoint_reports_a_radio_without_live_signal_and_does_not_sample():
    class Api:
        config_manager = type("M", (), {"default_physical_radio": staticmethod(lambda: object())})()
        daemon_instance = None

    endpoints = SignalAPIEndpoints(Api())
    body = endpoints.live()
    assert body["supported"] is False and body["samples"] == []
    assert endpoints.monitor.state()["running"] is False


def test_endpoint_returns_samples_noise_floor_and_survives_a_bad_since():
    radio = FakeRadio([-119, -118])

    class Handler:
        @staticmethod
        def get_cached_noise_floor():
            return -119.0

    class Api:
        config_manager = type("M", (), {"default_physical_radio": staticmethod(lambda: radio)})()
        daemon_instance = type("D", (), {"repeater_handler": Handler()})()

    endpoints = SignalAPIEndpoints(Api(), SignalMonitor(lambda: radio, rate=20))
    first = endpoints.live(since="pas un nombre")
    assert first["supported"] is True and first["noise_floor_dbm"] == -119.0
    assert wait_until(lambda: len(endpoints.live()["samples"]) >= 3)
    body = endpoints.live(since="nan")
    assert body["samples"] and body["running"] is True
    newest = body["samples"][-1][0]
    assert all(t > newest for t, _ in endpoints.live(since=str(newest))["samples"])


def test_live_answers_carry_two_minutes_at_most_and_the_hour_is_kept():
    now = [10_000.0]
    monitor = SignalMonitor(lambda: None, rate=5, clock=lambda: now[0])
    for i in range(3000):  # ten minutes of readings, 5 a second
        monitor._samples.append((round(9_400.0 + i * 0.2, 3), -119))
    live = monitor.since()
    assert len(live) == 599 and live[0][0] == 9880.2  # only what is newer than 120 s
    assert monitor.since(9_999.5) == [[9999.6, -119], [9999.8, -119]]
    assert monitor.hour()["readings"] == 3000


def test_the_hour_keeps_the_strongest_reading_of_each_second_and_counts_levels():
    now = [7_200.0 + 59 * 60 + 30]  # minute 59 of the window is the current one
    monitor = SignalMonitor(lambda: None, rate=5, clock=lambda: now[0])
    base = (int(now[0] // 60)) * 60
    monitor._samples.extend(
        [(base + 3.0, -119), (base + 3.2, -64), (base + 3.4, -118), (base + 10.0, -120)]
    )
    monitor._samples.append((base - 60 * 5 + 1.0, -100))  # five minutes earlier
    monitor._samples.appendleft((base - 3600 * 2, -50))  # older than the hour: ignored
    hour = monitor.hour()
    assert len(hour["minutes"]) == 60 and all(len(row) == 60 for row in hour["minutes"])
    assert hour["minutes"][59][3] == -64 and hour["minutes"][59][10] == -120
    assert hour["minutes"][59][4] is None
    assert hour["minutes"][54][1] == -100
    assert hour["first_minute"] == base - 59 * 60
    assert hour["levels"] == [[-120, 1], [-119, 1], [-118, 1], [-100, 1], [-64, 1]]
    assert hour["readings"] == 5 and hour["watched_seconds"] == 1


def test_asking_for_the_hour_does_not_start_the_sampler():
    radio = FakeRadio([-110])

    class Api:
        config_manager = type("M", (), {"default_physical_radio": staticmethod(lambda: radio)})()
        daemon_instance = None

    endpoints = SignalAPIEndpoints(Api(), SignalMonitor(lambda: radio, rate=20))
    body = endpoints.hour()
    assert body["supported"] is True and body["readings"] == 0
    time.sleep(0.15)
    assert radio.calls == 0 and endpoints.monitor.state()["running"] is False
