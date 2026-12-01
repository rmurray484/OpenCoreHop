"""The node keeps to the modem it was set up with: its key, not its socket."""

import pytest

from repeater import kiss_identity as ki

A = "49" * 32
B = "31" * 32


class Modem:
    def __init__(self, identity):
        self.modem_identity = identity
        self.disconnected = False

    def disconnect(self):
        self.disconnected = True


@pytest.fixture(autouse=True)
def no_leftover_refusal():
    ki.clear_refusal()
    yield
    ki.clear_refusal()


def test_keys_are_read_from_bytes_or_text_and_rubbish_is_not_a_key():
    assert ki.normalise(bytes.fromhex(A)) == A
    assert ki.normalise("  " + A.upper() + " ") == A
    for bad in (None, "", "abc", A[:-2], A + "00", "zz" * 32, 12, b"\x01\x02"):
        assert ki.normalise(bad) is None


def test_the_expected_modem_is_accepted():
    ki.check(Modem(bytes.fromhex(A)), {"kiss": {"identity": A}})
    assert ki.refused() is None


def test_another_modem_is_refused_and_remembered_for_the_console():
    with pytest.raises(ki.WrongModemError) as error:
        ki.check(Modem(bytes.fromhex(B)), {"kiss": {"identity": A}}, port="/dev/ttyUSB0")
    assert A[:16] in str(error.value) and B[:16] in str(error.value)
    assert ki.refused() == {"expected": A, "found": B, "port": "/dev/ttyUSB0"}
    # the right modem comes back: nothing is waiting any more
    ki.check(Modem(bytes.fromhex(A)), {"kiss": {"identity": A}})
    assert ki.refused() is None


def test_nothing_to_compare_is_not_a_refusal():
    ki.check(Modem(bytes.fromhex(B)), {"kiss": {}})  # no key remembered yet
    ki.check(Modem(None), {"kiss": {"identity": A}})  # a modem that gives no key
    ki.check(Modem(bytes.fromhex(B)), {"kiss": {"identity": "not a key"}})
    ki.check(Modem(bytes.fromhex(B)), {})
    assert ki.refused() is None


def test_the_first_modem_is_learnt_once():
    config = {"kiss": {"port": "/dev/ttyUSB0"}}
    assert ki.learn(Modem(bytes.fromhex(A)), config) == A
    assert config["kiss"]["identity"] == A
    assert ki.learn(Modem(bytes.fromhex(B)), config) is None  # never silently replaced
    assert config["kiss"]["identity"] == A
    assert ki.learn(Modem(None), {"kiss": {}}) is None
    assert ki.learn(Modem(bytes.fromhex(A)), {}) is None  # not a KISS node


def test_accepting_takes_the_refused_modem_and_only_that():
    config = {"kiss": {"identity": A}}
    assert ki.adopt(config) is None  # nothing was refused
    with pytest.raises(ki.WrongModemError):
        ki.check(Modem(bytes.fromhex(B)), config)
    assert ki.adopt(config) == B
    assert config["kiss"]["identity"] == B


def test_the_radio_builder_lets_go_of_a_wrong_modem(monkeypatch):
    import sys
    import types

    from repeater import config as cfg

    made = []

    class FakeWrapper(Modem):
        def __init__(self, **kwargs):
            super().__init__(bytes.fromhex(B))
            made.append(self)

        def begin(self):
            pass

    module = types.ModuleType("openhop_core.hardware.kiss_modem_wrapper")
    module.KissModemWrapper = FakeWrapper
    monkeypatch.setitem(sys.modules, "openhop_core.hardware.kiss_modem_wrapper", module)
    board = {"radio_type": "kiss", "kiss": {"port": "/dev/ttyUSB9", "identity": A}, "radio": {}}
    with pytest.raises(ki.WrongModemError):
        cfg.get_radio_for_board(board)
    assert made and made[0].disconnected is True
    assert ki.refused()["found"] == B

    board["kiss"]["identity"] = B
    radio = cfg.get_radio_for_board(board)
    assert radio.disconnected is False and ki.refused() is None
