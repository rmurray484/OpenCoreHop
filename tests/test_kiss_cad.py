"""CAD on a KISS modem: asked only of a modem that announced it, state always read back."""

from repeater import kiss_cad


class Modem:
    def __init__(self, caps=kiss_cad.HW_CAP_CAD | 0x09, replies=None):
        self.modem_capabilities = caps
        self.sent = []
        self.replies = list(replies or [])

    def _send_command(self, sub_cmd, data=b"", timeout=5.0):
        self.sent.append((sub_cmd, bytes(data), timeout))
        return self.replies.pop(0) if self.replies else None


def state(enabled, held):
    return bytes([1 if enabled else 0]) + held.to_bytes(4, "little")


def test_a_modem_without_the_capability_is_never_asked():
    for caps in (0x09, 0, None, "x"):
        modem = Modem(caps=caps)
        assert kiss_cad.read_cad(modem) is None
        assert kiss_cad.set_cad(modem, True) is None
        assert modem.sent == []
    assert kiss_cad.read_cad(object()) is None


def test_reading_gives_the_state_and_the_held_back_count():
    modem = Modem(replies=[(0xA3, state(True, 7))])
    assert kiss_cad.read_cad(modem) == {"enabled": True, "held_back": 7}
    assert modem.sent == [(0x23, b"", kiss_cad.TIMEOUT)]


def test_setting_returns_what_the_modem_read_back():
    modem = Modem(replies=[(0xA2, state(True, 0)), (0xA2, state(False, 3))])
    assert kiss_cad.set_cad(modem, True) == {"enabled": True, "held_back": 0}
    assert kiss_cad.set_cad(modem, False) == {"enabled": False, "held_back": 3}
    assert [(c, d) for c, d, _ in modem.sent] == [(0x22, b"\x01"), (0x22, b"\x00")]


def test_a_refusal_or_silence_is_reported_as_not_taken():
    assert kiss_cad.set_cad(Modem(replies=[(0xF1, b"\x08")]), True) is None  # unsupported
    assert kiss_cad.set_cad(Modem(replies=[(0xF1, b"\x07")]), True) is None  # busy sending
    assert kiss_cad.set_cad(Modem(), True) is None  # no answer
    assert kiss_cad.read_cad(Modem(replies=[(0xA3, b"\x01")])) is None  # too short

    class Broken(Modem):
        def _send_command(self, *a, **k):
            raise OSError("port closed")

    assert kiss_cad.read_cad(Broken()) is None and kiss_cad.set_cad(Broken(), True) is None


def test_the_configuration_decides_and_off_is_the_default():
    assert kiss_cad.wanted({}) is False
    assert kiss_cad.wanted({"kiss": None}) is False
    assert kiss_cad.wanted({"kiss": {"cad": True}}) is True
    assert kiss_cad.wanted({"kiss": {"cad": 0}}) is False


def test_start_up_applies_the_configuration_and_retries_a_busy_modem():
    naps = []
    modem = Modem(replies=[(0xF1, b"\x07"), (0xA2, state(True, 0))])
    result = kiss_cad.apply_from_config(modem, {"kiss": {"cad": True}}, sleep=naps.append)
    assert result == {"enabled": True, "held_back": 0}
    assert len(modem.sent) == 2 and len(naps) == 1

    off = Modem(replies=[(0xA2, state(False, 0))])
    assert kiss_cad.apply_from_config(off, {}) == {"enabled": False, "held_back": 0}
    assert off.sent[0][1] == b"\x00"

    old = Modem(caps=0x09)
    assert kiss_cad.apply_from_config(old, {"kiss": {"cad": True}}) is None and old.sent == []
