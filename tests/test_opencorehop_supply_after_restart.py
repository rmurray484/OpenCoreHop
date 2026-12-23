"""OpenCoreHop: after a restart, the modem's supply voltage is asked again within seconds.

Seen on a node in service on 22 December 2026. The service restarted, the first
vitals round 45 seconds later came back without the supply voltage, and nothing
asked again for five minutes. Meanwhile the app connected to the hosted
companion showed 0.00 V and an empty battery, for a board that was fine. A round
that misses a figure used to be covered by the last reading that had it; right
after a restart there is no such reading yet.

The recorder now asks again every few seconds until the modem has given each
figure a contact is told, and gives up after a bounded number of tries: a board
with nothing on its battery input never answers that question.

Why that first round came back short, found the day after on the same node: the
modem was answering well. OpenCoreHop's own LNA guard holds the noise floor back
for a minute and a half after it has noted the LNA state, every start included,
and a round took a noise floor held back for a modem gone silent: it stopped
there, before asking the supply voltage. A noise floor not known yet is now one
figure missing from the round, no more.
"""

import time

from repeater import fem_gain
from repeater.web.kiss_modem_endpoints import (
    VitalsRecorder,
    _VitalsCache,
    last_vitals,
    read_vitals,
)

NOW = 1_800_000_000.0


def _round(supply=None, temperature=None, complete=True):
    return {
        "connected": True,
        "read_at": NOW,
        "complete": complete,
        "temperature_c": temperature,
        "supply_mv": supply,
        "receive_errors": 0,
        "received": 5,
        "cad": None,
    }


class _Modem(_VitalsCache):
    """The real cache, fed with the rounds a modem would give, one per question."""

    def __init__(self, rounds):
        super().__init__(ttl=0.0)
        self._rounds = list(rounds)
        self.asked = 0

    def get(self, radio):
        def reader(_radio):
            self.asked += 1
            given = self._rounds.pop(0) if len(self._rounds) > 1 else self._rounds[0]
            return dict(given) if given is not None else None

        return super().get(radio, reader)


class _Clockwork:
    """Stands in for the recorder's stop event: notes each pause, stops after a few."""

    def __init__(self, pauses):
        self._left = pauses
        self.waits = []

    def is_set(self):
        return self._left <= 0

    def wait(self, seconds):
        self.waits.append(seconds)
        self._left -= 1
        return self._left <= 0


def _run(modem, pauses):
    recorder = VitalsRecorder(lambda: object(), cache=modem, busy=lambda: False, clock=lambda: NOW)
    recorder._stop = _Clockwork(pauses)
    recorder._run()
    return recorder, recorder._stop.waits


def _told(modem):
    vitals = last_vitals(cache=modem, clock=lambda: NOW)
    return vitals.get("supply_mv") if vitals else None


def test_a_first_round_without_the_supply_is_asked_again_within_seconds(caplog):
    caplog.set_level("INFO", logger="KissModem")
    modem = _Modem(
        [
            _round(complete=False),  # the modem left a question unanswered
            _round(temperature=41.0),  # every counter, but no supply yet
            _round(supply=4279, temperature=41.0),
        ]
    )
    recorder, waits = _run(modem, pauses=4)

    assert waits == [45.0, 15.0, 15.0, 300.0]
    assert _told(modem) == 4279
    # The day's picture got one point from these rounds, not one every few seconds.
    assert len(recorder.history()) == 1
    # The journal says how long it took, for whoever reads it after a restart.
    assert "Modem gave every figure 30 s after the first round" in caplog.text


def test_a_modem_that_answers_at_once_keeps_its_usual_pace(caplog):
    caplog.set_level("INFO", logger="KissModem")
    modem = _Modem([_round(supply=4279, temperature=41.0)])
    recorder, waits = _run(modem, pauses=3)

    assert waits == [45.0, 300.0, 300.0]
    assert modem.asked == 2
    assert len(recorder.history()) == 2
    assert caplog.text == ""  # nothing to say when nothing was late


def test_a_board_that_never_gives_its_supply_is_not_asked_forever(caplog):
    caplog.set_level("INFO", logger="KissModem")
    modem = _Modem([_round(temperature=41.0)])
    recorder, waits = _run(modem, pauses=1 + VitalsRecorder.QUICK_ROUNDS + 2)

    assert waits == [45.0] + [15.0] * VitalsRecorder.QUICK_ROUNDS + [300.0, 300.0]
    assert _told(modem) is None  # nothing is made up
    assert caplog.text.count("Modem has not given supply_mv in 12 rounds since the start") == 1
    # One point while it was asking quickly, then one per usual round.
    assert len(recorder.history()) == 2


def test_a_node_whose_radio_is_no_kiss_modem_is_left_at_the_usual_pace(caplog):
    caplog.set_level("INFO", logger="KissModem")
    modem = _Modem([None])  # what a round gives for an SX1262 on the board's pins
    recorder, waits = _run(modem, pauses=3)

    assert waits == [45.0, 300.0, 300.0]
    assert recorder.history() == []
    assert caplog.text == ""


def test_nothing_is_asked_again_while_the_modem_is_being_flashed(caplog):
    caplog.set_level("INFO", logger="KissModem")
    modem = _Modem([_round(temperature=41.0)])
    recorder = VitalsRecorder(lambda: object(), cache=modem, busy=lambda: True, clock=lambda: NOW)
    recorder._stop = _Clockwork(3)
    recorder._run()

    assert modem.asked == 0
    assert recorder._stop.waits == [45.0, 300.0, 300.0]
    assert caplog.text == ""


# -- the noise floor held back by the LNA guard is not a modem gone silent -------


class _Board:
    """A KISS modem that answers every question; the LNA guard is put on top of it."""

    is_connected = True

    def __init__(self):
        self.applied_hardware_config = {}
        self.stats = {"last_rssi": -999, "noise_floor": None}
        self.asked = []

    def _record_fem_state(self, payload):
        return {"rx_gain": bool(payload[1] & 1) if payload[0] & 1 else None, "tx_gain": None}

    def _dispatch_rx_callback(self, data, rssi, snr):
        pass

    def get_last_rssi(self):
        return -999

    def get_current_rssi(self, timeout=None):
        return -110

    def get_stats(self):
        return dict(self.stats)

    def _sync_get_status(self, timeout=None):
        return {"last_rssi": -999, "last_signal_rssi": -999, "last_snr": 0.0}

    def get_device_name(self):
        return "Heltec V4.3 OLED"

    def get_modem_stats(self, timeout=None):
        self.asked.append("stats")
        return {"rx": 11, "tx": 379, "errors": 0}

    def get_tx_power(self, timeout=None):
        self.asked.append("tx_power")
        return 22

    def get_noise_floor(self, timeout=None):
        self.asked.append("noise_floor")
        return -113

    def get_battery(self, timeout=None):
        self.asked.append("battery")
        return 4279

    def _send_command(self, sub_cmd, data=b"", timeout=5.0):
        assert sub_cmd == 0x14  # the MCU temperature
        self.asked.append("temperature")
        return (0x94, (412).to_bytes(2, "little", signed=True))


def _started_node(monkeypatch):
    """The radio as a start leaves it: the modem has just said its LNA is off."""
    now = [5000.0]
    monkeypatch.setattr(fem_gain, "_now", lambda: now[0])
    radio = fem_gain.corrected_class(_Board, gain=22.0)()
    radio._record_fem_state(bytes([1, 0]))
    return radio, now


def test_the_supply_is_read_while_the_lna_guard_holds_the_noise_floor_back(monkeypatch):
    radio, now = _started_node(monkeypatch)
    assert radio.get_noise_floor() is None  # the guard at work, as after every start

    round_ = read_vitals(radio, clock=lambda: NOW)
    assert round_["noise_floor_dbm"] is None
    assert round_["supply_mv"] == 4279 and round_["temperature_c"] == 41.2
    assert round_["complete"] is True
    assert radio.asked[-1] == "battery"

    now[0] += fem_gain.DEFAULT_SETTLE_SECONDS + 1
    assert read_vitals(radio, clock=lambda: NOW)["noise_floor_dbm"] == -113


def test_after_a_start_the_first_round_already_tells_the_supply(monkeypatch, caplog):
    caplog.set_level("INFO", logger="KissModem")
    radio, _now = _started_node(monkeypatch)
    cache = _VitalsCache(ttl=0.0)
    recorder = VitalsRecorder(lambda: radio, cache=cache, busy=lambda: False)
    recorder._stop = _Clockwork(2)
    recorder._run()

    assert recorder._stop.waits == [45.0, 300.0]  # nothing to ask again
    told = last_vitals(cache=cache, clock=time.time)
    assert told is not None and told["supply_mv"] == 4279
    assert len(recorder.history()) == 1
    assert "Modem gave every figure" not in caplog.text


def test_a_modem_gone_silent_still_ends_the_round_early():
    class Silent(_Board):
        def get_tx_power(self, timeout=None):
            self.asked.append("tx_power")
            return None

    radio = Silent()
    round_ = read_vitals(radio, clock=lambda: NOW)
    assert round_["complete"] is False and round_["supply_mv"] is None
    assert radio.asked == ["stats", "temperature", "tx_power"]
