"""LNA gain correction: readings mean the same thing with the LNA on or off."""

import json

import pytest

from repeater import fem_gain


class FakeWrapper:
    """The slice of the KISS wrapper the correction builds on."""

    def __init__(self):
        self.applied_hardware_config = {"agc_reset_interval_seconds": 32}
        self.stats = {"last_rssi": -999, "noise_floor": None, "rx": 0}
        self.raw_floor = -113
        self.raw_current = -110
        self.delivered = []

    def _record_fem_state(self, payload):
        cap, value = payload[0], payload[1]
        state = {"rx_gain": bool(value & 1) if cap & 1 else None, "tx_gain": None}
        if state["rx_gain"] is not None:
            self.applied_hardware_config["fem_rx_gain"] = state["rx_gain"]
        return state

    def _dispatch_rx_callback(self, data, rssi, snr):
        self.delivered.append((data, rssi, snr))

    def get_noise_floor(self, timeout=None):
        self.stats["noise_floor"] = self.raw_floor
        return self.raw_floor

    def get_last_rssi(self):
        return self.stats.get("last_rssi", -999)

    def get_current_rssi(self, timeout=None):
        return self.raw_current

    def get_stats(self):
        return self.stats.copy()

    def _sync_get_status(self, timeout=None):
        rssi = self.stats.get("last_rssi", -999)
        return {"last_rssi": rssi, "last_signal_rssi": rssi, "last_snr": 4.5}


LNA_ON = bytes([1, 1])
LNA_OFF = bytes([1, 0])
NO_LNA = bytes([0, 0])


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(fem_gain, "_now", lambda: now[0])
    return now


def _radio(tmp_path=None, gain=22.0):
    journal = tmp_path / fem_gain.STATE_FILE if tmp_path else None
    return fem_gain.corrected_class(FakeWrapper, gain=gain, journal=journal, label="/dev/ttyACM0")()


def test_lna_off_leaves_every_reading_alone(clock):
    radio = _radio()
    radio._record_fem_state(LNA_OFF)
    clock[0] += 120
    radio.stats["last_rssi"] = -97
    radio._dispatch_rx_callback(b"x", -97, 6.25)
    assert radio.delivered == [(b"x", -97, 6.25)]
    assert radio.get_noise_floor() == -113
    assert radio.get_last_rssi() == -97
    assert radio.get_current_rssi() == -110
    assert radio.fem_rx_correction_db() == 0.0


def test_lna_on_takes_its_gain_out_of_rssi_and_floor_but_not_snr(clock):
    radio = _radio()
    radio._record_fem_state(LNA_OFF)
    clock[0] += 120
    assert radio.get_noise_floor() == -113

    radio._record_fem_state(LNA_ON)
    radio.raw_floor = -91
    radio.raw_current = -89
    radio.stats["last_rssi"] = -75
    radio._dispatch_rx_callback(b"x", -75, 6.25)
    assert radio.delivered == [(b"x", -97, 6.25)]
    assert radio.get_last_rssi() == -97
    assert radio.get_current_rssi() == -111
    assert radio.get_stats()["last_rssi"] == -97
    status = radio._sync_get_status()
    assert status["last_rssi"] == -97 and status["last_signal_rssi"] == -97
    assert status["last_snr"] == 4.5
    clock[0] += 120
    assert radio.get_noise_floor() == -113
    assert radio.get_stats()["noise_floor"] == -113
    assert isinstance(radio.get_noise_floor(), int)


def test_markers_that_are_not_readings_pass_through(clock):
    radio = _radio()
    radio._record_fem_state(LNA_ON)
    clock[0] += 120
    radio._dispatch_rx_callback(b"x", -999, -999.0)
    radio._dispatch_rx_callback(b"y", 0, 0.0)
    assert radio.delivered == [(b"x", -999, -999.0), (b"y", 0, 0.0)]
    assert radio.get_last_rssi() == -999
    radio.raw_floor = 0
    assert radio.get_noise_floor() == 0
    radio.raw_floor = None
    assert radio.get_noise_floor() is None


def test_floor_is_withheld_while_the_modem_measures_again(clock):
    radio = _radio()
    radio._record_fem_state(LNA_OFF)
    clock[0] += 120
    assert radio.get_noise_floor() == -113

    radio._record_fem_state(LNA_ON)
    radio.raw_floor = -102  # samples of both states averaged together
    clock[0] += 10
    assert radio.get_noise_floor() is None
    radio.raw_floor = -91
    clock[0] += 60  # 70 s: under 2 x 32 + 15
    assert radio.get_noise_floor() is None
    clock[0] += 10  # 80 s
    assert radio.get_noise_floor() == -113

    radio._record_fem_state(LNA_OFF)
    clock[0] += 5
    assert radio.get_noise_floor() is None  # still -91 raw: the LNA-on floor
    radio.raw_floor = -114
    clock[0] += 80
    assert radio.get_noise_floor() == -114


def test_floor_that_never_follows_the_switch_is_never_recorded(clock, caplog):
    radio = _radio()
    radio._record_fem_state(LNA_OFF)
    clock[0] += 120
    assert radio.get_noise_floor() == -113

    radio._record_fem_state(LNA_ON)  # the modem keeps reporting its old floor
    clock[0] += 300
    assert radio.get_noise_floor() is None
    clock[0] += 400
    with caplog.at_level("WARNING", logger="FemGain"):
        assert radio.get_noise_floor() is None
        assert radio.get_noise_floor() is None
    assert sum("has not followed the LNA switch" in r.message for r in caplog.records) == 1

    radio.raw_floor = -92  # it finally measured again
    assert radio.get_noise_floor() == -114


def test_settle_time_follows_the_agc_reset_interval(clock):
    radio = _radio()
    assert radio._fem_settle_seconds() == 79.0
    radio.applied_hardware_config["agc_reset_interval_seconds"] = 8
    assert radio._fem_settle_seconds() == fem_gain.MIN_SETTLE_SECONDS
    radio.applied_hardware_config["agc_reset_interval_seconds"] = 0
    assert radio._fem_settle_seconds() == fem_gain.DEFAULT_SETTLE_SECONDS
    radio.applied_hardware_config = None
    assert radio._fem_settle_seconds() == fem_gain.DEFAULT_SETTLE_SECONDS


def test_each_change_of_state_is_journalled_once(clock, tmp_path):
    radio = _radio(tmp_path)
    for payload in (LNA_OFF, LNA_OFF, LNA_ON, LNA_ON, LNA_OFF, NO_LNA):
        radio._record_fem_state(payload)
    lines = [json.loads(line) for line in (tmp_path / fem_gain.STATE_FILE).read_text().splitlines()]
    assert [line["rx_gain"] for line in lines] == [False, True, False]
    assert all(line["gain_db"] == 22.0 and line["radio"] == "/dev/ttyACM0" for line in lines)
    assert all(isinstance(line["time"], float) for line in lines)


def test_a_journal_that_cannot_be_written_does_not_break_the_modem_reply(clock, tmp_path):
    radio = fem_gain.corrected_class(FakeWrapper, journal=tmp_path / "absent" / "f.jsonl")()
    assert radio._record_fem_state(LNA_ON) == {"rx_gain": True, "tx_gain": None}
    assert radio.fem_rx_correction_db() == 22.0


def test_board_without_lna_control_is_never_corrected(clock):
    radio = _radio()
    radio._record_fem_state(NO_LNA)
    radio.raw_floor = -105
    assert radio.get_noise_floor() == -105
    radio._dispatch_rx_callback(b"x", -80, 3.0)
    assert radio.delivered == [(b"x", -80, 3.0)]


def test_zero_gain_or_an_older_wrapper_gets_the_wrapper_itself():
    assert fem_gain.corrected_class(FakeWrapper, gain=0) is FakeWrapper

    class Older:
        def get_noise_floor(self, timeout=None):
            return -100

    assert fem_gain.corrected_class(Older) is Older


def test_a_wrapper_that_lost_a_method_is_left_alone_with_a_warning(caplog):
    class Renamed(FakeWrapper):
        get_current_rssi = None

    with caplog.at_level("WARNING", logger="FemGain"):
        assert fem_gain.corrected_class(Renamed) is Renamed
    assert "get_current_rssi" in caplog.text


@pytest.mark.parametrize(
    "section, expected",
    [
        ({}, 22.0),
        (None, 22.0),
        ({"fem_rx_gain_db": 21}, 21.0),
        ({"fem_rx_gain_db": "23.5"}, 23.5),
        ({"fem_rx_gain_db": 0}, 0.0),
        ({"fem_rx_gain_db": -3}, 22.0),
        ({"fem_rx_gain_db": 80}, 22.0),
        ({"fem_rx_gain_db": True}, 22.0),
        ({"fem_rx_gain_db": "strong"}, 22.0),
    ],
)
def test_gain_setting(section, expected):
    assert fem_gain.gain_db(section) == expected


def test_journal_path_needs_a_storage_directory(tmp_path):
    assert fem_gain.journal_path({}) is None
    assert fem_gain.journal_path({"storage": {}}) is None
    path = fem_gain.journal_path({"storage": {"storage_dir": str(tmp_path)}})
    assert path == tmp_path / "fem_state.jsonl"


def test_the_real_kiss_wrapper_still_has_what_the_correction_builds_on(clock, tmp_path):
    """Guards against the wrapper changing under us: built on the real class."""
    wrapper = pytest.importorskip("openhop_core.hardware.kiss_modem_wrapper")
    cls = fem_gain.corrected_class(wrapper.KissModemWrapper, journal=tmp_path / "f.jsonl")
    assert cls is not wrapper.KissModemWrapper
    assert issubclass(cls, wrapper.KissModemWrapper)

    radio = cls(port="/dev/null", radio_config={}, auto_configure=False)
    seen = []
    radio.set_rx_callback(lambda data, rssi, snr: seen.append((data, rssi, snr)))
    state = radio._record_fem_state(bytes([wrapper.HW_FEM_RX_GAIN, wrapper.HW_FEM_RX_GAIN]))
    assert state["rx_gain"] is True
    radio.stats["last_rssi"] = -75
    radio._dispatch_rx_callback(b"abc", -75, 6.25)
    assert seen == [(b"abc", -97, 6.25)]
    assert radio.get_last_rssi() == -97
    assert radio.get_stats()["last_rssi"] == -97


def _builder_with(monkeypatch, wrapper_class):
    import sys
    import types

    from repeater import config as cfg
    from repeater import kiss_identity

    module = types.ModuleType("openhop_core.hardware.kiss_modem_wrapper")
    module.KissModemWrapper = wrapper_class
    monkeypatch.setitem(sys.modules, "openhop_core.hardware.kiss_modem_wrapper", module)
    monkeypatch.setattr(kiss_identity, "check", lambda *args, **kwargs: None)
    return cfg.get_radio_for_board


class BuiltWrapper(FakeWrapper):
    """What the radio builder hands its settings to."""

    def __init__(self, **kwargs):
        super().__init__()
        self.kwargs = kwargs

    def begin(self):
        # the wrapper applies the configured LNA state while it connects
        wanted = self.kwargs["radio_config"].get("fem_rx_gain")
        if wanted is not None:
            self._record_fem_state(LNA_ON if wanted else LNA_OFF)


def test_the_radio_builder_hands_out_a_corrected_kiss_radio(monkeypatch, clock, tmp_path):
    build = _builder_with(monkeypatch, BuiltWrapper)
    board = {
        "radio_type": "kiss",
        "kiss": {"port": "/dev/ttyACM0", "fem_rx_gain": True},
        "radio": {},
        "storage": {"storage_dir": str(tmp_path)},
    }
    radio = build(board)
    assert isinstance(radio, BuiltWrapper) and type(radio) is not BuiltWrapper
    assert radio.fem_rx_correction_db() == 22.0
    radio._dispatch_rx_callback(b"x", -75, 6.25)
    assert radio.delivered == [(b"x", -97, 6.25)]
    journal = [json.loads(line) for line in (tmp_path / "fem_state.jsonl").read_text().splitlines()]
    assert [(line["rx_gain"], line["radio"]) for line in journal] == [(True, "/dev/ttyACM0")]


def test_the_radio_builder_follows_the_gain_setting(monkeypatch, clock):
    build = _builder_with(monkeypatch, BuiltWrapper)
    board = {"radio_type": "kiss", "radio": {}}

    board["kiss"] = {"port": "/dev/ttyACM0", "fem_rx_gain": True, "fem_rx_gain_db": 21}
    radio = build(board)
    radio._dispatch_rx_callback(b"x", -75, 6.25)
    assert radio.delivered == [(b"x", -96, 6.25)]

    board["kiss"] = {"port": "/dev/ttyACM0", "fem_rx_gain": True, "fem_rx_gain_db": 0}
    radio = build(board)
    assert type(radio) is BuiltWrapper  # the wrapper itself, figures as the modem reports
    radio._dispatch_rx_callback(b"x", -75, 6.25)
    assert radio.delivered == [(b"x", -75, 6.25)]

    board["kiss"] = {"port": "/dev/ttyACM0"}  # LNA never asked for: nothing changes
    radio = build(board)
    radio._dispatch_rx_callback(b"x", -75, 6.25)
    assert radio.delivered == [(b"x", -75, 6.25)]
