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
"""

from repeater.web.kiss_modem_endpoints import (
    VitalsRecorder,
    _VitalsCache,
    last_vitals,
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
