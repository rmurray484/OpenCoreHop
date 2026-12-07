"""Asked over the mesh, whatever a node hosts answers with its modem's real figures (OpenCoreHop).

The repeater, the rooms and the companions of a node all live on one board. A
device running MeshCore's firmware answers a telemetry request with its board's
supply voltage and, last, its processor's temperature (simple_repeater and
simple_room_server, handleRequest); a status request carries the same voltage.
Until 3 December 2026 a node answered 0 V and no temperature, though it already
read both from its modem for its own console.

The figures come from the last round the modem answered: a mesh request is
answered from the event loop and must never wait on the serial port.
"""

import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from openhop_core.protocol.cayenne_lpp import (
    TELEM_CHANNEL_SELF,
    encode_temperature,
    encode_voltage,
)

from repeater.handler_helpers.protocol_request import ProtocolRequestHelper
from repeater.web import kiss_modem_endpoints as modem

ADMIN = SimpleNamespace(is_guest=lambda: False)
GUEST = SimpleNamespace(is_guest=lambda: True)


class Sensors:
    def __init__(self, *readings):
        self._readings = list(readings)

    def get_summary(self):
        return {"readings": self._readings}


def a_helper(vitals=None, sensors=None) -> ProtocolRequestHelper:
    return ProtocolRequestHelper(
        identity_manager=MagicMock(),
        packet_injector=AsyncMock(),
        sensor_manager=sensors,
        modem_vitals=(lambda: vitals) if vitals is not None else None,
    )


def status_millivolts(helper) -> int:
    return struct.unpack_from("<H", helper._handle_get_status(None, 0, b""))[0]


def test_telemetry_carries_the_boards_supply_then_its_temperature():
    helper = a_helper({"temperature_c": 41.5, "supply_mv": 4180})
    assert helper._handle_get_telemetry(ADMIN, 0, b"\x00") == (
        encode_voltage(TELEM_CHANNEL_SELF, 4.18) + encode_temperature(TELEM_CHANNEL_SELF, 41.5)
    )


def test_a_guest_gets_them_too_as_from_the_firmware():
    # The firmware adds the board's temperature whatever the permissions.
    helper = a_helper({"temperature_c": 41.5, "supply_mv": 4180})
    assert helper._handle_get_telemetry(GUEST, 0, b"\x00") == (
        encode_voltage(TELEM_CHANNEL_SELF, 4.18) + encode_temperature(TELEM_CHANNEL_SELF, 41.5)
    )


def test_the_temperature_comes_last_after_the_sensors():
    ups = {"name": "ups", "type": "ina219", "ok": True, "data": {"bus_voltage_v": 12.6}}
    helper = a_helper({"temperature_c": 30.0, "supply_mv": 4180}, Sensors(ups))
    lpp = helper._handle_get_telemetry(ADMIN, 0, b"\x00")
    # A configured supply sensor says more about the node than the board's input: it wins.
    assert lpp == (
        encode_voltage(TELEM_CHANNEL_SELF, 12.6)
        + encode_voltage(TELEM_CHANNEL_SELF + 1, 12.6)
        + encode_temperature(TELEM_CHANNEL_SELF, 30.0)
    )


def test_status_carries_the_boards_supply():
    assert status_millivolts(a_helper({"temperature_c": 41.5, "supply_mv": 4180})) == 4180


def test_a_configured_supply_sensor_wins_in_status_too():
    ups = {"name": "ups", "type": "ina219", "ok": True, "data": {"bus_voltage_v": 12.6}}
    assert status_millivolts(a_helper({"supply_mv": 4180}, Sensors(ups))) == 12600


def test_with_no_modem_figures_the_answer_is_what_it_was():
    for helper in (a_helper(), a_helper({}), a_helper({"temperature_c": None, "supply_mv": None})):
        assert helper._handle_get_telemetry(ADMIN, 0, b"\x00") == encode_voltage(
            TELEM_CHANNEL_SELF, 0.0
        )
        assert status_millivolts(helper) == 0


def test_a_figure_that_is_not_a_number_is_left_out():
    helper = a_helper({"temperature_c": "hot", "supply_mv": True})
    assert helper._handle_get_telemetry(ADMIN, 0, b"\x00") == encode_voltage(
        TELEM_CHANNEL_SELF, 0.0
    )
    assert status_millivolts(helper) == 0


def test_a_getter_that_fails_never_breaks_the_answer():
    def broken():
        raise RuntimeError("modem being flashed")

    helper = ProtocolRequestHelper(
        identity_manager=MagicMock(), packet_injector=AsyncMock(), modem_vitals=broken
    )
    assert helper._handle_get_telemetry(ADMIN, 0, b"\x00") == encode_voltage(
        TELEM_CHANNEL_SELF, 0.0
    )
    assert status_millivolts(helper) == 0


# -- the last round the modem answered, never a question put to it ---------------


class Modem:
    """A modem that counts every question put to it."""

    is_connected = True

    def __init__(self):
        self.asked = 0

    def get_device_name(self):
        return "Heltec V4"


def a_cache_holding(vitals):
    cache = modem._VitalsCache()
    radio = Modem()
    cache.get(radio, reader=lambda _radio: vitals)
    return cache, radio


def test_last_vitals_hands_back_the_last_round_without_asking_the_modem():
    kept = {"connected": True, "read_at": 1000.0, "temperature_c": 41.5, "supply_mv": 4180}
    cache, radio = a_cache_holding(kept)
    assert modem.last_vitals(cache=cache, clock=lambda: 1200.0) == kept
    assert radio.asked == 0


def test_last_vitals_is_none_before_any_round():
    assert modem.last_vitals(cache=modem._VitalsCache(), clock=lambda: 1200.0) is None


def test_a_round_that_is_too_old_is_history_not_the_present():
    cache, _ = a_cache_holding({"connected": True, "read_at": 1000.0, "temperature_c": 41.5})
    limit = modem.LAST_VITALS_MAX_AGE
    assert modem.last_vitals(cache=cache, clock=lambda: 1000.0 + limit) is not None
    assert modem.last_vitals(cache=cache, clock=lambda: 1000.0 + limit + 1) is None
    # A clock set back (no Internet at start, then NTP) must not make it look fresh for ever.
    assert modem.last_vitals(cache=cache, clock=lambda: 900.0) is None


def test_a_modem_that_is_away_gives_nothing():
    cache, _ = a_cache_holding({"connected": False, "read_at": 1000.0, "temperature_c": 41.5})
    assert modem.last_vitals(cache=cache, clock=lambda: 1001.0) is None


def test_what_is_handed_back_is_a_copy():
    cache, _ = a_cache_holding({"connected": True, "read_at": 1000.0, "temperature_c": 41.5})
    modem.last_vitals(cache=cache, clock=lambda: 1001.0)["temperature_c"] = -1
    assert modem.last_vitals(cache=cache, clock=lambda: 1001.0)["temperature_c"] == 41.5
