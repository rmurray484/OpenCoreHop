"""KISS modem inventory (OpenCoreHop): read-only report of the modem and serial ports."""

from types import SimpleNamespace

from repeater.web import kiss_modem_endpoints as km


class _Radio:
    def __init__(self, name="Heltec V3", connected=True):
        self.is_connected = connected
        self.port = "/dev/ttyUSB0"
        self.baudrate = 115200
        self.modem_version = 2
        self.modem_identity = bytes(range(32))
        self.modem_capabilities = 0b011
        self.calls = 0
        self._name = name
        self.build = 1

    def get_device_name(self):
        self.calls += 1
        return self._name

    def _send_command(self, command):
        assert command == 0x11
        return (0x91, bytes([2, self.build]))


def _port(device, vid, pid, **extra):
    return SimpleNamespace(
        device=device,
        vid=vid,
        pid=pid,
        product=extra.get("product"),
        manufacturer=extra.get("manufacturer"),
        serial_number=extra.get("serial_number"),
    )


def test_usb_hints_and_capabilities():
    assert "Heltec V3" in km.usb_hint(0x10C4, 0xEA60)
    assert "Heltec V4" in km.usb_hint(0x303A, 0x1001)
    assert km.usb_hint(0x1234, 0x5678) is None
    assert km.usb_hint(None, None) is None
    assert km.capability_names(0b101) == ["agc_reset", "fem_tx_gain"]
    assert km.capability_names(0x09) == ["agc_reset", "rx_boosted_gain"]
    assert km.capability_names(None) == []
    assert km.capability_names("x") == []


def test_ports_skip_onboard_uarts_and_carry_stable_path():
    found = [
        _port("/dev/ttyS0", None, None),
        _port("/dev/ttyUSB0", 0x10C4, 0xEA60, product="CP2102", serial_number="0001"),
    ]
    ports = km.list_serial_ports(
        lambda: found, by_id={"/dev/ttyUSB0": "/dev/serial/by-id/usb-Silicon_Labs_0001"}
    )
    assert len(ports) == 1
    assert ports[0]["device"] == "/dev/ttyUSB0"
    assert ports[0]["usb_id"] == "10c4:ea60"
    assert ports[0]["stable_path"] == "/dev/serial/by-id/usb-Silicon_Labs_0001"
    assert "Heltec V3" in ports[0]["hint"]


def test_port_listing_failure_is_an_empty_list():
    def broken():
        raise OSError("no udev")

    assert km.list_serial_ports(broken, by_id={}) == []


def test_modem_summary_reports_what_the_modem_says():
    radio = _Radio()
    summary = km.modem_summary(radio, km._ModemFactsCache())
    assert summary == {
        "connected": True,
        "port": "/dev/ttyUSB0",
        "baud_rate": 115200,
        "board": "Heltec V3",
        "firmware_version": 2,
        "vendor_build": 1,
        "public_key": bytes(range(32)).hex(),
        "capabilities": ["agc_reset", "fem_rx_gain"],
    }


def test_modem_summary_is_none_without_a_kiss_modem():
    assert km.modem_summary(None) is None
    assert km.modem_summary(SimpleNamespace(is_connected=True)) is None


def test_disconnected_modem_is_not_queried():
    radio = _Radio(connected=False)
    summary = km.modem_summary(radio, km._ModemFactsCache())
    assert summary["connected"] is False
    assert summary["board"] is None
    assert radio.calls == 0


def test_board_name_is_asked_once_per_connection():
    cache = km._ModemFactsCache()
    radio = _Radio()
    for _ in range(5):
        km.modem_summary(radio, cache)
    assert radio.calls == 1
    radio.modem_identity = bytes(32)  # another board was plugged in
    radio._name = "Heltec V4"
    assert km.modem_summary(radio, cache)["board"] == "Heltec V4"
    assert radio.calls == 2


def test_board_name_error_reads_as_unknown():
    radio = _Radio()
    radio.get_device_name = lambda: (_ for _ in ()).throw(RuntimeError("serial gone"))
    assert km.modem_summary(radio, km._ModemFactsCache())["board"] is None


def test_status_marks_the_port_in_service(monkeypatch):
    radio = _Radio()
    manager = SimpleNamespace(default_physical_radio=lambda: radio)
    api = km.KissModemAPIEndpoints(manager, {"radio_type": "KISS "})
    monkeypatch.setattr(
        km,
        "list_serial_ports",
        lambda: [
            {"device": "/dev/ttyUSB0", "hint": None},
            {"device": "/dev/ttyACM0", "hint": None},
        ],
    )
    status = api.build_status()
    assert status["radio_type"] == "kiss"
    assert status["modem"]["board"] == "Heltec V3"
    assert [p["in_service"] for p in status["ports"]] == [True, False]


def test_status_without_modem_or_manager(monkeypatch):
    monkeypatch.setattr(km, "list_serial_ports", lambda: [])
    status = km.KissModemAPIEndpoints(None, None).build_status()
    assert (status["radio_type"], status["modem"], status["ports"]) == (None, None, [])
    assert status["firmware"]["builds"] == []
    assert status["firmware"]["update_available"] is False


def test_vendor_build_reads_the_second_version_byte():
    radio = _Radio()
    radio.build = 7
    assert km.read_vendor_build(radio) == 7
    radio.build = 0  # stock MeshCore firmware
    assert km.read_vendor_build(radio) == 0


def test_vendor_build_unknown_on_short_or_wrong_reply():
    assert km.read_vendor_build(SimpleNamespace()) is None
    assert km.read_vendor_build(SimpleNamespace(_send_command=lambda c: None)) is None
    assert km.read_vendor_build(SimpleNamespace(_send_command=lambda c: (0x91, b"\x02"))) is None
    assert km.read_vendor_build(SimpleNamespace(_send_command=lambda c: (0xF1, b"\x05\x00"))) is None

    def broken(command):
        raise RuntimeError("serial gone")

    assert km.read_vendor_build(SimpleNamespace(_send_command=broken)) is None
