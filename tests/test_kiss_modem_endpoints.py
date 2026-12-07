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
    assert (
        km.read_vendor_build(SimpleNamespace(_send_command=lambda c: (0xF1, b"\x05\x00"))) is None
    )

    def broken(command):
        raise RuntimeError("serial gone")

    assert km.read_vendor_build(SimpleNamespace(_send_command=broken)) is None


# -- vitals: what the modem says about itself -----------------------------------


class _VitalsRadio:
    is_connected = True

    def __init__(self, answers=None, silent_after=None):
        self.answers = {
            "stats": {"rx": 12, "tx": 7, "errors": 1},
            "battery": 4130,
            "tx_power": 22,
            "noise_floor": -119,
            "temp": (0x94, (412).to_bytes(2, "little", signed=True)),
        }
        self.answers.update(answers or {})
        self.silent_after = silent_after
        self.asked = []
        self.applied_hardware_config = {"rx_boosted_gain": True, "agc_reset_interval_seconds": 32}

    def _answer(self, name, timeout):
        self.asked.append((name, timeout))
        if self.silent_after is not None and len(self.asked) > self.silent_after:
            return None
        return self.answers[name]

    def get_device_name(self):
        return "Heltec V3"

    def get_modem_stats(self, timeout=None):
        return self._answer("stats", timeout)

    def get_battery(self, timeout=None):
        return self._answer("battery", timeout)

    def get_tx_power(self, timeout=None):
        return self._answer("tx_power", timeout)

    def get_noise_floor(self, timeout=None):
        return self._answer("noise_floor", timeout)

    def _send_command(self, sub_cmd, data=b"", timeout=5.0):
        assert sub_cmd == 0x14
        return self._answer("temp", timeout)


def test_vitals_reads_everything_with_short_waits():
    from repeater.web.kiss_modem_endpoints import VITALS_TIMEOUT, read_vitals

    radio = _VitalsRadio()
    v = read_vitals(radio, clock=lambda: 1000.0)
    assert v["complete"] is True and v["connected"] is True and v["read_at"] == 1000.0
    assert (v["received"], v["sent"], v["receive_errors"]) == (12, 7, 1)
    assert v["temperature_c"] == 41.2 and v["supply_mv"] == 4130
    assert v["tx_power_dbm"] == 22 and v["noise_floor_dbm"] == -119
    assert v["settings"]["rx_boosted_gain"] is True and v["settings"]["fem_rx_gain"] is None
    assert len(radio.asked) == 5 and all(t == VITALS_TIMEOUT for _, t in radio.asked)


def test_vitals_stops_at_the_first_unanswered_question():
    from repeater.web.kiss_modem_endpoints import read_vitals

    radio = _VitalsRadio(silent_after=1)
    v = read_vitals(radio)
    assert v["complete"] is False
    assert v["received"] == 12 and v["temperature_c"] is None and v["tx_power_dbm"] is None
    assert len(radio.asked) == 2  # the one that went unanswered was the last


def test_vitals_without_a_battery_input_are_still_complete():
    from repeater.web.kiss_modem_endpoints import read_vitals

    v = read_vitals(_VitalsRadio({"battery": None}))
    assert v["complete"] is True and v["supply_mv"] is None and v["noise_floor_dbm"] == -119


def test_vitals_drops_figures_that_mean_nothing():
    from repeater.web.kiss_modem_endpoints import read_vitals

    floating = read_vitals(_VitalsRadio({"battery": 310}))
    assert floating["supply_mv"] is None and floating["complete"] is True
    no_sensor = read_vitals(_VitalsRadio({"temp": (0xF1, bytes([3]))}))
    assert no_sensor["temperature_c"] is None and no_sensor["complete"] is True
    absurd = read_vitals(_VitalsRadio({"temp": (0x94, (9000).to_bytes(2, "little", signed=True))}))
    assert absurd["temperature_c"] is None


def test_vitals_of_a_disconnected_or_absent_modem_asks_nothing():
    from repeater.web.kiss_modem_endpoints import read_vitals

    assert read_vitals(None) is None
    assert read_vitals(object()) is None
    radio = _VitalsRadio()
    radio.is_connected = False
    v = read_vitals(radio)
    assert v["connected"] is False and radio.asked == []


def test_vitals_are_shared_between_screens_for_a_few_seconds():
    from repeater.web.kiss_modem_endpoints import _VitalsCache

    now = [0.0]
    rounds = []

    def reader(radio):
        rounds.append(radio)
        return {"n": len(rounds)}

    cache = _VitalsCache(ttl=10.0, clock=lambda: now[0])
    radio = object()
    assert cache.get(radio, reader) == {"n": 1}
    now[0] = 9.0
    assert cache.get(radio, reader) == {"n": 1}
    now[0] = 10.5
    assert cache.get(radio, reader) == {"n": 2}
    assert cache.get(object(), reader) == {
        "n": 3
    }  # another modem is never served the old one's figures
    cache.forget()
    assert cache.get(radio, reader) == {"n": 4}
    cache.forget()
    assert cache.get(radio, reader) == {"n": 5}


def test_recorder_keeps_complete_rounds_only_and_a_day_at_most():
    from repeater.web.kiss_modem_endpoints import VitalsRecorder

    now = [1000.0]
    answers = [
        {"complete": True, "temperature_c": 40.5, "receive_errors": 2, "received": 30},
        {"complete": False, "temperature_c": None},
        None,
    ]

    class Cache:
        def get(self, radio):
            return (
                answers.pop(0)
                if answers
                else {"complete": True, "temperature_c": 41.0, "receive_errors": 3, "received": 31}
            )

    recorder = VitalsRecorder(
        lambda: object(), cache=Cache(), busy=lambda: False, clock=lambda: now[0]
    )
    assert recorder.record_once() is True
    assert recorder.record_once() is False and recorder.record_once() is False
    assert recorder.history() == [[1000, 40.5, 2, 30, None]]
    for i in range(400):
        now[0] += 300
        recorder.record_once()
    history = recorder.history()
    assert len(history) == VitalsRecorder.KEEP and history[-1] == [round(now[0]), 41.0, 3, 31, None]
    history[0][1] = "changed"
    assert recorder.history()[0][1] != "changed"


def test_recorder_asks_nothing_while_the_modem_is_being_flashed_or_absent():
    from repeater.web.kiss_modem_endpoints import VitalsRecorder

    asked = []

    class Cache:
        def get(self, radio):
            asked.append(radio)
            return {"complete": True}

    assert VitalsRecorder(lambda: object(), cache=Cache(), busy=lambda: True).record_once() is False
    assert asked == []

    def no_radio():
        raise RuntimeError("not started")

    assert VitalsRecorder(no_radio, cache=Cache(), busy=lambda: False).record_once() is False
