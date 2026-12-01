"""The listening modem: found by its key, never the node's own modem, never insisted upon."""

import struct

import pytest

from repeater import kiss_scan
from repeater.listener_modem import ListenerModem, _replies, probe, settings_of

KEY = "31" * 32
OTHER = "49" * 32
SERVICE = "/dev/serial/by-path/service"
A = "/dev/serial/by-path/a"
B = "/dev/serial/by-path/b"


class Radio:
    is_connected = True

    def __init__(self, identity=KEY, caps=kiss_scan.HW_CAP_BAND_SCAN):
        self.modem_identity = bytes.fromhex(identity)
        self.modem_capabilities = caps
        self.disconnected = False
        self.sweeps = 0
        self.refuse = None

    def disconnect(self):
        self.disconnected = True

    def _send_command(self, sub_cmd, data=b"", timeout=5.0):
        assert sub_cmd == 0x24
        if self.refuse:
            return self.refuse
        self.sweeps += 1
        start, step, count, dwell = struct.unpack("<IIHB", data)
        return (0xA4, struct.pack("<IIH", start, step, count) + struct.pack(f"{2 * count}b", *([-95] * count), *([-102] * count)))


def make(config, where, radios=None, asked=None, saved=None):
    """where: {port: identity or None}. Returns the listener."""
    asked = asked if asked is not None else []
    made = radios if radios is not None else []

    def prober(port):
        asked.append(port)
        identity = where.get(port)
        return {"port": port, "identity": identity, "kiss_version": 2, "build": 3, "can_sweep": True} if identity else None

    def factory(port, node_config):
        radio = Radio(where[port])
        radio.port = port
        made.append(radio)
        return radio

    def save():
        if saved is not None:
            saved.append(dict(config.get("listener") or {}))
        return True

    return ListenerModem(lambda: config, radio_factory=factory, prober=prober, ports=lambda: [SERVICE] + sorted(where), save=save)


def config(**listener):
    return {"kiss": {"port": SERVICE}, "radio": {"frequency": 910525000}, "listener": listener}


def test_settings_have_safe_defaults_and_bounds():
    s = settings_of({})
    assert s["identity"] is None and s["sweep_every_seconds"] == 60 and (s["start_mhz"], s["stop_mhz"]) == (902.0, 928.0)
    assert settings_of({"listener": {"sweep_every_seconds": 2}})["sweep_every_seconds"] == 15
    assert settings_of({"listener": {"sweep_every_seconds": 0}})["sweep_every_seconds"] == 0
    assert settings_of({"listener": {"sweep_every_seconds": True, "identity": "x"}}) == {**s}
    assert settings_of({"listener": {"identity": KEY.upper()}})["identity"] == KEY


def test_the_nodes_own_modem_is_never_a_candidate_and_never_asked():
    asked = []
    listener = make(config(identity=KEY, port=A), {A: KEY, B: OTHER}, asked=asked)
    assert SERVICE not in listener.candidates()
    assert listener.connect() is True
    listener.look()
    assert SERVICE not in asked


def test_it_is_found_by_its_key_when_it_has_changed_socket_and_the_socket_is_remembered():
    cfg = config(identity=KEY, port=A)
    saved, radios = [], []
    listener = make(cfg, {A: OTHER, B: KEY}, radios=radios, saved=saved)
    assert listener.connect() is True
    assert radios[0].port == B and cfg["listener"]["port"] == B and saved[-1]["port"] == B
    assert listener.status()["connected"] is True and listener.status()["port"] == B


def test_no_modem_with_that_key_means_no_connection_and_nothing_is_configured():
    radios = []
    listener = make(config(identity=KEY, port=A), {A: OTHER, B: None}, radios=radios)
    assert listener.connect() is False
    assert radios == [] and "not plugged in" in listener.status()["error"]


def test_devices_that_are_not_ours_are_asked_once_not_every_round(monkeypatch):
    asked = []
    listener = make(config(identity=KEY, port=A), {A: OTHER, B: None}, asked=asked)
    monkeypatch.setattr(ListenerModem, "_plugging", staticmethod(lambda port: (port, 1)))
    listener.connect()
    listener.connect()
    listener.connect()
    assert sorted(asked) == [A, B]  # each once
    # the operator looks: they may be asked again
    listener.look()
    asked.clear()
    listener.connect()
    assert sorted(asked) == [A, B]


def test_a_device_plugged_in_again_is_asked_again(monkeypatch):
    asked, generation = [], {"n": 1}
    where = {A: OTHER}
    listener = make(config(identity=KEY, port=A), where, asked=asked)
    monkeypatch.setattr(ListenerModem, "_plugging", staticmethod(lambda port: (port, generation["n"])))
    assert listener.connect() is False
    where[A] = KEY  # the right modem is now in that socket
    assert listener.connect() is False and asked == [A]  # same plugging: not asked again
    generation["n"] = 2
    assert listener.connect() is True


def test_a_modem_that_cannot_sweep_is_let_go():
    radios = []
    listener = make(config(identity=KEY, port=A), {A: KEY}, radios=radios)
    listener._radio_factory = lambda port, node: radios.append(Radio(KEY, caps=0x19)) or radios[-1]
    assert listener.connect() is False
    assert radios[0].disconnected is True and "build 3" in listener.status()["error"]


def test_sweeps_are_kept_for_the_picture_of_the_band_over_time():
    listener = make(config(identity=KEY, port=A, step_khz=1000), {A: KEY})
    first = listener.sweep()
    listener.sweep()
    assert first["points"] == 27
    status = listener.status()
    assert status["last"]["points"] == 27 and len(status["history"]["rows"]) == 2
    assert status["history"]["start_hz"] == 902_000_000 and status["history"]["step_hz"] == 1_000_000
    assert len(status["history"]["rows"][0]["peak"]) == 27


def test_a_refused_sweep_is_reported_and_an_unplugged_modem_is_dropped():
    radios = []
    listener = make(config(identity=KEY, port=A), {A: KEY}, radios=radios)
    listener.connect()
    radios[0].refuse = (0xF1, b"\x07")
    with pytest.raises(kiss_scan.ScanError):
        listener.sweep()
    assert listener.status()["connected"] is True and "packet to send" in listener.status()["error"]
    radios[0].refuse = None
    radios[0]._send_command = lambda *a, **k: None
    radios[0].is_connected = False
    with pytest.raises(kiss_scan.ScanError):
        listener.sweep()
    assert listener.status()["connected"] is False and radios[0].disconnected is True


def test_without_a_listening_modem_nothing_is_touched():
    asked = []
    listener = make({"kiss": {"port": SERVICE}}, {A: KEY}, asked=asked)
    assert listener.connect() is False and asked == []
    assert listener.status()["configured"] is False and listener.status()["error"] is None
    with pytest.raises(kiss_scan.ScanError):
        listener.sweep()


class Link:
    """A serial device that answers the three read-only questions."""

    def __init__(self, answers):
        self.answers = answers
        self.written = []
        self.pending = b""
        self.closed = False

    def reset_input_buffer(self):
        self.pending = b""

    def write(self, data):
        self.written.append(bytes(data))
        sub = data[2]
        if sub in self.answers:
            self.pending += bytes([0xC0, 0x06, sub | 0x80]) + self.answers[sub] + bytes([0xC0])

    def flush(self):
        pass

    def read(self, n):
        out, self.pending = self.pending, b""
        return out

    def close(self):
        self.closed = True


def test_probing_asks_three_read_only_questions_and_sets_nothing():
    link = Link({0x01: bytes.fromhex(KEY), 0x11: b"\x02\x03", 0x1B: (0x39).to_bytes(4, "little")})
    answer = probe("/dev/x", opener=lambda path: link, settle=0, wait=0.05)
    assert answer == {"port": "/dev/x", "identity": KEY, "kiss_version": 2, "build": 3, "can_sweep": True}
    assert [w[2] for w in link.written] == [0x01, 0x11, 0x1B] and all(len(w) == 4 for w in link.written)
    assert link.closed is True


def test_probing_a_device_that_is_not_a_kiss_modem_gives_nothing():
    silent = Link({})
    assert probe("/dev/x", opener=lambda path: silent, settle=0, wait=0.05) is None and silent.closed is True

    def cannot_open(path):
        raise OSError("busy")

    assert probe("/dev/x", opener=cannot_open, settle=0, wait=0.05) is None
    old = Link({0x01: bytes.fromhex(KEY), 0x11: b"\x02\x01"})  # no capabilities answer
    assert probe("/dev/x", opener=lambda path: old, settle=0, wait=0.05)["can_sweep"] is False


def test_escaped_bytes_in_a_reply_are_put_back():
    raw = bytes([0xC0, 0x06, 0x81, 0xDB, 0xDC, 0x01, 0xDB, 0xDD, 0xC0])
    assert _replies(raw) == {0x81: bytes([0xC0, 0x01, 0xDB])}
