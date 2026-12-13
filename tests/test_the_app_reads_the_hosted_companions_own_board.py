"""The app connected to a hosted companion reads the modem board's figures (OpenCoreHop).

An app shows the battery and the temperature of the device it is connected to.
It asks for them three ways: the battery-and-storage command, the core stats,
and the 'self' form of the telemetry request (three reserved bytes, no key).
MeshCore's companion firmware answers the last one with its supply voltage,
then its processor temperature (companion_radio, MyMesh.cpp).

Until 13 December 2026 a companion hosted here answered 0 V and no temperature
on a node without a battery sensor plug-in, while a contact asking that same
companion over the mesh was given the modem's supply and temperature.

The companions are built by the daemon itself, on both of its paths (loaded
from the configuration, added while running), and asked through the frame
server's command registry, as an app's frame arrives. The modem's figures sit
where the daemon reads them: the last round kept in memory.
"""

import struct
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openhop_core.companion.constants import (
    CMD_GET_BATT_AND_STORAGE,
    CMD_GET_STATS,
    CMD_SEND_TELEMETRY_REQ,
    PUSH_CODE_TELEMETRY_RESPONSE,
    RESP_CODE_BATT_AND_STORAGE,
    STATS_TYPE_CORE,
)
from openhop_core.protocol.cayenne_lpp import TELEM_CHANNEL_SELF, encode_temperature, encode_voltage

from repeater.companion.frame_server import CompanionFrameServer
from repeater.identity_manager import IdentityManager
from repeater.main import RepeaterDaemon
from repeater.packet_router import PacketRouter
from repeater.web import kiss_modem_endpoints as modem

LOADED_KEY = "11" * 32
HOT_ADDED_KEY = "22" * 32

VOLTAGE = encode_voltage(TELEM_CHANNEL_SELF, 4.18)
NO_VOLTAGE = encode_voltage(TELEM_CHANNEL_SELF, 0.0)
TEMPERATURE = encode_temperature(TELEM_CHANNEL_SELF, 41.5)
SELF_TELEMETRY = bytes([CMD_SEND_TELEMETRY_REQ, 0, 0, 0])


def a_round(**figures):
    """A round of the modem's vitals as the recorder keeps it, read just now."""
    kept = {
        "connected": True,
        "read_at": time.time(),
        "complete": True,
        "temperature_c": 41.5,
        "supply_mv": 4180,
    }
    kept.update(figures)
    return kept


@pytest.fixture
def modem_said(monkeypatch):
    """Put a round in the place the daemon reads the modem's last figures from."""

    def put(kept):
        cache = modem._VitalsCache()
        if kept is not None:
            cache.get(object(), reader=lambda radio: kept)
        monkeypatch.setattr(modem, "_vitals", cache)

    put(None)
    return put


async def the_servers(sensor_readings=None):
    """Two companions built by the daemon, one on each of its paths; their frame servers."""
    config = {
        "repeater": {"node_name": "n", "identity_key": b"\x10" * 32},
        "logging": {},
        "radio": {},
        "identities": {
            "companions": [{"name": "loaded", "identity_key": LOADED_KEY}],
            "room_servers": [],
        },
    }
    daemon = RepeaterDaemon(config, radio=object())
    daemon.identity_manager = IdentityManager({})
    daemon.router = PacketRouter(daemon)
    if sensor_readings is not None:
        daemon.sensor_manager = SimpleNamespace(get_summary=lambda: {"readings": sensor_readings})
    with patch.object(CompanionFrameServer, "start", AsyncMock()):
        await daemon._load_companion_identities()
        await daemon.add_companion_from_config(
            {"name": "hot", "identity_key": HOT_ADDED_KEY, "settings": {"tcp_port": 5001}}
        )
    assert len(daemon.companion_frame_servers) == 2
    return daemon, daemon.companion_frame_servers


async def answer(server, command: bytes) -> bytes:
    """The one frame the app is written in answer to this command."""
    server._write_frame = MagicMock()
    await server._handle_cmd(command)
    assert server._write_frame.call_count == 1, server._write_frame.call_args_list
    return server._write_frame.call_args.args[0]


def own_telemetry(server, frame: bytes) -> bytes:
    """The CayenneLPP of a telemetry push that names the companion itself."""
    assert frame[:2] == bytes([PUSH_CODE_TELEMETRY_RESPONSE, 0])
    assert frame[2:8] == server.bridge.get_public_key()[:6]
    return frame[8:]


@pytest.mark.asyncio
async def test_its_own_telemetry_is_the_boards_supply_then_its_temperature(modem_said):
    modem_said(a_round())
    _, servers = await the_servers()
    for server in servers:
        frame = await answer(server, SELF_TELEMETRY)
        assert own_telemetry(server, frame) == VOLTAGE + TEMPERATURE


@pytest.mark.asyncio
async def test_the_battery_command_gives_the_boards_supply(modem_said):
    modem_said(a_round())
    _, servers = await the_servers()
    for server in servers:
        frame = await answer(server, bytes([CMD_GET_BATT_AND_STORAGE]))
        code, millivolts = struct.unpack_from("<BH", frame)
        assert (code, millivolts) == (RESP_CODE_BATT_AND_STORAGE, 4180)


@pytest.mark.asyncio
async def test_the_core_stats_give_the_boards_supply(modem_said):
    modem_said(a_round())
    daemon, servers = await the_servers()
    daemon.repeater_handler = MagicMock()
    daemon.repeater_handler.start_time = time.time() - 60
    daemon.repeater_handler.airtime_stats = lambda: {}
    for server in servers:
        frame = await answer(server, bytes([CMD_GET_STATS, STATS_TYPE_CORE]))
        # RESP_CODE_STATS, the stats type, then battery_mv as an unsigned 16-bit.
        assert struct.unpack_from("<H", frame, 2)[0] == 4180


@pytest.mark.asyncio
async def test_a_battery_sensor_still_comes_first_for_the_voltage(modem_said):
    modem_said(a_round())
    sensor = {"name": "ups", "type": "ups", "ok": True, "data": {"battery_voltage_mv": 3700}}
    _, servers = await the_servers(sensor_readings=[sensor])
    frame = await answer(servers[0], SELF_TELEMETRY)
    assert own_telemetry(servers[0], frame) == encode_voltage(TELEM_CHANNEL_SELF, 3.7) + TEMPERATURE
    frame = await answer(servers[0], bytes([CMD_GET_BATT_AND_STORAGE]))
    assert struct.unpack_from("<BH", frame)[1] == 3700


@pytest.mark.asyncio
async def test_a_board_without_a_battery_input_still_gives_its_temperature(modem_said):
    modem_said(a_round(supply_mv=None))
    _, servers = await the_servers()
    frame = await answer(servers[0], SELF_TELEMETRY)
    assert own_telemetry(servers[0], frame) == NO_VOLTAGE + TEMPERATURE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kept",
    [
        None,  # the modem was never read: another radio, or a node just started
        a_round(connected=False),  # the modem is away
        a_round(read_at=time.time() - modem.LAST_VITALS_MAX_AGE - 60),  # too old to be told
        a_round(temperature_c=None, supply_mv=None),  # a round the modem left unanswered
        a_round(temperature_c="hot", supply_mv=True),  # nonsense
        a_round(supply_mv=70000, temperature_c=None),  # does not fit the frame's 16 bits
    ],
)
async def test_figures_that_are_not_known_are_never_made_up(modem_said, kept):
    modem_said(kept)
    _, servers = await the_servers()
    frame = await answer(servers[0], SELF_TELEMETRY)
    assert own_telemetry(servers[0], frame) == NO_VOLTAGE
    frame = await answer(servers[0], bytes([CMD_GET_BATT_AND_STORAGE]))
    assert struct.unpack_from("<BH", frame)[1] == 0


# -- a round of the modem that comes back without one figure -----------------------------
#
# Seen on 13 December 2026: the round kept in memory had the temperature and no
# supply, and the app showed 0 V, a flat battery, until the next round five
# minutes later, while the rounds before and after it read 4.28 V.


def rounds_kept(monkeypatch, *rounds, radios=None):
    """Put these rounds, one after the other, where the daemon reads the modem's figures."""
    cache = modem._VitalsCache(ttl=0)
    radio = object()
    for index, kept in enumerate(rounds):
        asked = radios[index] if radios else radio
        cache.get(asked, reader=lambda _radio, kept=kept: kept)
    monkeypatch.setattr(modem, "_vitals", cache)
    return cache


@pytest.mark.asyncio
async def test_a_round_without_the_supply_does_not_empty_the_battery(monkeypatch):
    five_minutes_ago = time.time() - 300
    rounds_kept(
        monkeypatch,
        a_round(read_at=five_minutes_ago, supply_mv=4180, temperature_c=40.0),
        a_round(supply_mv=None, temperature_c=41.5),
    )
    _, servers = await the_servers()
    frame = await answer(servers[0], SELF_TELEMETRY)
    # The supply read five minutes ago, the temperature of the round just made.
    assert own_telemetry(servers[0], frame) == VOLTAGE + TEMPERATURE
    frame = await answer(servers[0], bytes([CMD_GET_BATT_AND_STORAGE]))
    assert struct.unpack_from("<BH", frame)[1] == 4180


@pytest.mark.asyncio
async def test_a_round_without_the_temperature_keeps_the_last_one_too(monkeypatch):
    rounds_kept(
        monkeypatch,
        a_round(read_at=time.time() - 300, supply_mv=4100, temperature_c=41.5),
        a_round(supply_mv=4180, temperature_c=None),
    )
    _, servers = await the_servers()
    frame = await answer(servers[0], SELF_TELEMETRY)
    assert own_telemetry(servers[0], frame) == VOLTAGE + TEMPERATURE


@pytest.mark.asyncio
async def test_a_figure_last_read_too_long_ago_is_not_told_as_the_present(monkeypatch):
    long_ago = time.time() - modem.LAST_VITALS_MAX_AGE - 60
    rounds_kept(
        monkeypatch,
        a_round(read_at=long_ago, supply_mv=4180, temperature_c=41.5),
        a_round(supply_mv=None, temperature_c=None),
    )
    _, servers = await the_servers()
    frame = await answer(servers[0], SELF_TELEMETRY)
    assert own_telemetry(servers[0], frame) == NO_VOLTAGE


@pytest.mark.asyncio
async def test_another_modem_does_not_inherit_the_figures_of_the_one_before(monkeypatch):
    first, second = object(), object()
    rounds_kept(
        monkeypatch,
        a_round(supply_mv=4180, temperature_c=41.5),
        a_round(supply_mv=None, temperature_c=None),
        radios=[first, second],
    )
    _, servers = await the_servers()
    frame = await answer(servers[0], SELF_TELEMETRY)
    assert own_telemetry(servers[0], frame) == NO_VOLTAGE


@pytest.mark.asyncio
async def test_a_modem_just_flashed_starts_again_from_nothing(monkeypatch):
    cache = rounds_kept(monkeypatch, a_round(supply_mv=4180, temperature_c=41.5))
    cache.forget()
    cache.get(object(), reader=lambda _radio: a_round(supply_mv=None, temperature_c=None))
    _, servers = await the_servers()
    frame = await answer(servers[0], SELF_TELEMETRY)
    assert own_telemetry(servers[0], frame) == NO_VOLTAGE


def test_the_journal_says_once_why_there_is_no_supply_and_once_that_it_is_back(monkeypatch, caplog):
    monkeypatch.setattr(modem, "_supply_state", None)
    said = []
    with caplog.at_level("INFO", logger=modem.logger.name):
        for supply in (4279, None, None, 310, 310, 4279, 4280):
            caplog.clear()
            modem._note_supply(supply)
            said.append([record.getMessage() for record in caplog.records])
    assert said == [
        [],  # usable from the start: nothing to say
        ["Modem supply reading cannot be used: the modem gave no answer"],
        [],
        [
            "Modem supply reading cannot be used: 310 mV is outside 2500 to 6000 mV "
            "(nothing on the battery input?)"
        ],
        [],
        ["Modem supply reading is usable again: 4279 mV"],
        [],
    ]
