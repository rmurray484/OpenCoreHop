"""OpenCoreHop: packets that originate on this node do not wait the relay's random delay."""

from unittest.mock import MagicMock

from repeater.engine import RepeaterHandler


def _handler(delay_ms):
    h = RepeaterHandler.__new__(RepeaterHandler)
    h.local_tx_delay_ms = delay_ms
    h._calculate_tx_delay = MagicMock(return_value=2.4)
    return h


def test_default_is_a_short_fixed_delay():
    assert RepeaterHandler._read_local_tx_delay_ms({}) == 200.0
    h = _handler(200.0)
    assert h._local_tx_delay(MagicMock()) == 0.2
    h._calculate_tx_delay.assert_not_called()


def test_negative_value_keeps_the_relay_delay():
    h = _handler(RepeaterHandler._read_local_tx_delay_ms({"delays": {"local_tx_delay_ms": -1}}))
    assert h._local_tx_delay(MagicMock(), 3.0) == 2.4
    h._calculate_tx_delay.assert_called_once()


def test_zero_sends_at_once_and_bad_values_fall_back():
    assert _handler(0.0)._local_tx_delay(MagicMock()) == 0.0
    assert (
        RepeaterHandler._read_local_tx_delay_ms({"delays": {"local_tx_delay_ms": "soon"}}) == 200.0
    )
    assert (
        RepeaterHandler._read_local_tx_delay_ms({"delays": {"local_tx_delay_ms": 99999}}) == 5000.0
    )
