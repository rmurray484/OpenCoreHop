"""A hosted room is its own device: its console never reaches the node.

Whoever holds a ROOM's admin password administers that room, as on a real room
server, which only ever changes itself. The node's settings, the radio every
identity shares and the service belong to the node's own console.
"""

import asyncio
import copy
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openhop_core import LocalIdentity
from openhop_core.protocol import Identity
from openhop_core.protocol.packet_builder import PacketBuilder

from repeater.data_acquisition.sqlite_handler import SQLiteHandler
from repeater.handler_helpers.acl import PERM_ACL_ADMIN
from repeater.handler_helpers.login import LoginHelper
from repeater.handler_helpers.mesh_cli import MeshCLI
from repeater.handler_helpers.text import TextHelper

TXT_TYPE_CLI_DATA = 1
REFUSED = MeshCLI.HOSTED_ROOM_REFUSAL


def _config():
    return {
        "repeater": {
            "node_name": "NODE",
            "name": "NODE",
            "mode": "forward",
            "latitude": 49.0,
            "longitude": -66.9,
            "owner_info": "node owner",
            "airtime_factor": 1.0,
            "max_flood_hops": 64,
            "advert_interval_minutes": 120,
            "send_advert_interval_hours": 10,
            "security": {
                "admin_password": "NODE-ADMIN",
                "guest_password": "NODE-GUEST",
                "allow_read_only": False,
            },
        },
        "radio": {
            "frequency": 910525000,
            "bandwidth": 62500,
            "spreading_factor": 7,
            "coding_rate": 5,
            "tx_power": 22,
        },
        "mesh": {"path_hash_mode": 0, "loop_detect": "off"},
        "delays": {"rx_delay_base": 0.0, "tx_delay_factor": 1.0, "direct_tx_delay_factor": 0.5},
        "identities": {
            "room_servers": [
                {
                    "name": "room-a",
                    "type": "room_server",
                    "settings": {
                        "node_name": "Room A",
                        "latitude": 48.5,
                        "longitude": -67.5,
                        "admin_password": "ROOM-A-ADMIN",
                        "guest_password": "ROOM-A-GUEST",
                    },
                },
                {
                    "name": "room-b",
                    "type": "room_server",
                    "settings": {
                        "node_name": "Room B",
                        "admin_password": "ROOM-B-ADMIN",
                        "guest_password": "ROOM-B-GUEST",
                    },
                },
            ]
        },
    }


def _manager(save_ok=True):
    return SimpleNamespace(
        save_to_file=MagicMock(return_value=save_ok),
        live_update_daemon=MagicMock(),
        daemon=None,
    )


def _room_cli(config=None, manager=None, name="room-a", acl=None):
    config = config if config is not None else _config()
    manager = manager or _manager()
    cli = MeshCLI(
        "/tmp/cfg.yaml",
        config,
        manager,
        identity_type="room_server",
        enable_regions=False,
        acl=acl,
        identity_name=name,
    )
    return cli, config, manager


def _node_part(config):
    """Everything a room must never change."""
    return copy.deepcopy(
        {key: value for key, value in config.items() if key != "identities"}
    ), copy.deepcopy(config["identities"]["room_servers"][1])


NODE_COMMANDS = [
    "reboot",
    "http stop",
    "http start",
    "start ota",
    "region load x",
    "neighbor.remove all",
    "discover.scopes",
    "tempradio 915 250 11 5 10",
    "log start",
    "gps on",
    "set radio 915 250 11 5",
    "set radio 915.0,250,11,5",
    "set freq 915",
    "set tx 2",
    "set af 9",
    "set dutycycle 10",
    "set flood.max 1",
    "set path.hash.mode 2",
    "set loop.detect strict",
    "set rxdelay 20",
    "set txdelay 2",
    "set direct.txdelay 2",
    "set multi.acks 1",
    "set int.thresh -50",
    "set agc.reset.interval 0",
    "set radio.fem.rxgain on",
    "set radio.fem.txgain on",
    "set radio.rxgain off",
    "get flood.max",
    "get rxdelay",
    "get txdelay",
    "get path.hash.mode",
    "get loop.detect",
    "get multi.acks",
]


# What a real room server answers for itself, and a hosted room answers the same
# without touching the node: a room relays nothing and keeps no neighbours.
ANSWERED_AS_A_REAL_ROOM = [
    ("neighbors", "not supported"),
    ("discover.neighbors", "Unknown command"),
    ("get repeat", "> off"),
    ("set repeat off", "OK - repeat is now OFF"),
    ("set repeat on", "ERR - repeat now deprecated"),
    ("set repeat maybe", "ERR - repeat now deprecated"),
    ("powersaving", "off"),
    ("sensor list", "no custom var"),
    ("get bridge.type", "> none"),
    ("set prv.key " + "5A" * 64, "Error: unsupported"),
    # The radio it transmits with: read, as a real room reads its own; never written.
    ("get af", "> 15.666667"),
    # MeshCore 1.19 (openHop): a room restarts its own status counters. This room,
    # built without the text helper, has none to restart.
    ("clear stats", "Error: stats unavailable"),
    ("get dutycycle", "> 6.0%"),
    ("get int.thresh", "> 0"),
    ("get radio.fem.rxgain", "??: radio.fem.rxgain"),
    ("get radio.rxgain", "Error: unsupported"),
    ("get agc.reset.interval", "Error: unsupported"),
]


@pytest.mark.parametrize(
    "command, expected",
    [(command, REFUSED) for command in NODE_COMMANDS] + ANSWERED_AS_A_REAL_ROOM,
)
def test_a_room_never_touches_what_belongs_to_the_node(command, expected):
    cli, config, manager = _room_cli()
    before = copy.deepcopy(config)
    with (
        patch("repeater.service_utils.restart_service") as restart,
        patch("repeater.service_utils.stop_http_server") as stop_http,
        patch("repeater.service_utils.start_http_server") as start_http,
    ):
        reply = cli.handle_command(b"k" * 32, command, is_admin=True)
    assert reply == expected, reply
    assert config == before  # the node, the other room, and this room too
    assert not restart.called and not stop_http.called and not start_http.called
    manager.save_to_file.assert_not_called()
    manager.live_update_daemon.assert_not_called()


def test_password_changes_the_room_and_never_the_node():
    acl = MagicMock()
    acl.max_clients = 50
    cli, config, manager = _room_cli(acl=acl)
    before = _node_part(config)

    assert cli.handle_command(b"k" * 32, "password NEW-ROOM", is_admin=True) == (
        "password now: NEW-ROOM"
    )

    assert config["identities"]["room_servers"][0]["settings"]["admin_password"] == "NEW-ROOM"
    assert _node_part(config) == before  # the repeater's password, and room-b, as they were
    manager.save_to_file.assert_called_once()
    manager.live_update_daemon.assert_not_called()  # nothing of the node is re-applied
    acl.update_settings.assert_called_once_with(50, "NEW-ROOM", "ROOM-A-GUEST", False)
    # As on the node's console, "password" with nothing after it is no command.
    assert cli.handle_command(b"k" * 32, "password   ", is_admin=True) == "Unknown command"
    assert config["identities"]["room_servers"][0]["settings"]["admin_password"] == "NEW-ROOM"


def test_a_room_reads_its_own_settings_not_the_repeaters():
    cli, config, _ = _room_cli()
    ask = lambda text: cli.handle_command(b"k" * 32, text, is_admin=True)  # noqa: E731

    assert ask("get name") == "> Room A"
    assert ask("get lat") == "> 48.5"
    assert ask("get lon") == "> -67.5"
    assert ask("get guest.password") == "> ROOM-A-GUEST"
    assert ask("get allow.read.only") == "> off"  # guests are let in when the operator says so
    assert ask("get owner.info") == "> "
    assert ask("get advert.interval") == "> 0"
    assert ask("get flood.advert.interval") == "> 0"
    assert ask("get role") == "> room_server"
    assert ask("get repeat") == "> off"  # a room relays nothing
    assert ask("get public.key") == "Error: Identity not available"  # no identity in this bench
    # The radio is shared: a room reports it and cannot change it.
    assert ask("get radio") == "> 910.525,62.5,7,5"
    assert ask("get freq") == "> 910.525"
    assert ask("get tx") == "> 22"
    assert ask("get nope") == "??: nope"
    assert ask("nonsense") == "Unknown command"
    assert "NODE" not in " ".join(ask(f"get {p}") for p in ("name", "guest.password", "owner.info"))


def test_a_room_writes_its_own_settings_only():
    acl = MagicMock()
    acl.max_clients = 50
    cli, config, manager = _room_cli(acl=acl)
    before = _node_part(config)
    ask = lambda text: cli.handle_command(b"k" * 32, text, is_admin=True)  # noqa: E731
    room = config["identities"]["room_servers"][0]["settings"]

    assert ask("set name Renamed Room") == "OK"
    assert ask("set lat 49.25") == "OK"
    assert ask("set lon -66.5") == "OK"
    assert ask("set guest.password G2") == "OK"
    assert ask("set allow.read.only off") == "OK"
    assert ask("set owner.info line one|line two") == "OK"
    assert ask("set advert.interval 120") == "OK"
    assert ask("set flood.advert.interval 12") == "OK"

    assert room == {
        "node_name": "Renamed Room",
        "latitude": 49.25,
        "longitude": -66.5,
        "admin_password": "ROOM-A-ADMIN",
        "guest_password": "G2",
        "allow_read_only": False,
        "owner_info": "line one\nline two",
        "direct_advert_interval_hours": 2,
        "flood_advert_interval_hours": 12,
    }
    assert ask("get name") == "> Renamed Room"
    assert ask("get advert.interval") == "> 120"
    assert _node_part(config) == before
    manager.live_update_daemon.assert_not_called()
    assert acl.update_settings.call_args.args == (50, "ROOM-A-ADMIN", "G2", False)


@pytest.mark.parametrize(
    "command, reply",
    [
        ("set lat 91", "Error: lat must be -90 to 90"),
        ("set lon -181", "Error: lon must be -180 to 180"),
        ("set lat north", "Error: lat must be -90 to 90"),
        ("set lon 180.1", "Error: lon must be -180 to 180"),
        ("set advert.interval 30", "Error: interval range is 60-240 minutes"),
        ("set advert.interval abc", "Error: interval range is 60-240 minutes"),
        ("set advert.interval 90", "Error: whole hours only on a hosted room (60, 120, 180, 240)"),
        ("set flood.advert.interval 2", "Error: interval range is 3-168 hours"),
        ("set flood.advert.interval abc", "Error: interval range is 3-168 hours"),
        # As a real room: no value at all is an unknown setting, and comes back whole.
        ("set name", "unknown config: name"),
        ("set unknown.thing 1", "unknown config: unknown.thing"),
        ("set name Room:A", "Error, bad chars"),
        ("set name ", "Error: name cannot be empty"),
        ("set name " + "x" * 32, "Error: name too long (max 31 bytes)"),
    ],
)
def test_a_bad_value_changes_nothing(command, reply):
    cli, config, manager = _room_cli()
    before = copy.deepcopy(config)
    answer = cli.handle_command(b"k" * 32, command, is_admin=True)
    assert answer == reply
    assert "could not convert" not in answer and "invalid literal" not in answer
    assert config == before
    manager.save_to_file.assert_not_called()


def test_a_room_takes_firmwares_looser_forms():
    """On when the value starts with "on"; an empty value clears the guest password."""
    acl = MagicMock()
    acl.max_clients = 50
    cli, config, _ = _room_cli(acl=acl)
    ask = lambda text: cli.handle_command(b"k" * 32, text, is_admin=True)  # noqa: E731
    room = config["identities"]["room_servers"][0]["settings"]

    assert ask("set allow.read.only maybe") == "OK"
    assert room["allow_read_only"] is False
    assert ask("set allow.read.only onx") == "OK"
    assert room["allow_read_only"] is True

    assert ask("set guest.password") == "unknown config: guest.password"
    assert room["guest_password"] == "ROOM-A-GUEST"
    assert ask("set guest.password ") == "OK"
    assert room["guest_password"] == ""
    assert ask("get guest.password") == "> "
    # The room's logins are told: no guest password any more.
    assert acl.update_settings.call_args.args == (50, "ROOM-A-ADMIN", None, True)

    assert ask("set owner.info Somebody|Somewhere") == "OK"
    assert ask("get owner.info") == "> Somebody|Somewhere"
    assert ask("set owner.info ") == "OK"
    assert ask("get owner.info") == "> "


def test_a_failed_save_leaves_the_room_as_it_was():
    acl = MagicMock()
    cli, config, _ = _room_cli(manager=_manager(save_ok=False), acl=acl)
    before = copy.deepcopy(config)
    ask = lambda text: cli.handle_command(b"k" * 32, text, is_admin=True)  # noqa: E731

    assert ask("password NEW") == "Error: Failed to save config"
    assert ask("set owner.info somebody") == "Error: Failed to save config"
    assert ask("set name X") == "Error: Failed to save config"
    assert config == before
    acl.update_settings.assert_not_called()


def test_a_room_whose_entry_is_gone_changes_nothing():
    cli, config, manager = _room_cli(name="no-such-room")
    before = copy.deepcopy(config)
    ask = lambda text: cli.handle_command(b"k" * 32, text, is_admin=True)  # noqa: E731

    assert ask("password NEW") == "Error: room settings unavailable"
    assert ask("set name X") == "Error: room settings unavailable"
    assert ask("get guest.password") == "Error: room settings unavailable"
    assert ask("get role") == "> room_server"
    assert ask("reboot") == REFUSED
    assert config == before
    manager.save_to_file.assert_not_called()


def test_the_node_console_is_unchanged():
    """The repeater's own console still administers the node."""
    config = _config()
    manager = _manager()
    cli = MeshCLI("/tmp/cfg.yaml", config, manager)

    assert cli.handle_command(b"k" * 32, "password NODE-2", is_admin=True) == (
        "password now: NODE-2"
    )
    assert config["repeater"]["security"]["admin_password"] == "NODE-2"
    assert cli.handle_command(b"k" * 32, "set repeat off", is_admin=True).startswith("OK")
    assert config["repeater"]["mode"] == "monitor"
    assert cli.handle_command(b"k" * 32, "get name", is_admin=True) == "> NODE"
    manager.live_update_daemon.assert_called()


def test_room_help_fits_one_packet_and_names_no_node_command():
    cli, _, _ = _room_cli()
    air = cli.handle_command(b"k" * 32, "help", is_admin=True)
    assert len(air.encode("utf-8")) <= MeshCLI.AIR_REPLY_BYTES
    assert "reboot" not in air and "radio" not in air and "repeat" not in air
    assert "belong to the node" in cli.handle_command(b"k" * 32, "help", is_admin=True, local=True)


@pytest.mark.parametrize(
    "command, reply, logged",
    [
        ("password hunter2", "password now: hunter2", ("password ***", "password now: ***")),
        (
            "07|password hunter2",
            "07|password now: hunter2",
            ("07|password ***", "07|password now: ***"),
        ),
        ("set guest.password hunter2", "OK", ("set guest.password ***", "OK")),
        ("get guest.password", "> hunter2", ("get guest.password", "> ***")),
        ("set name Room", "OK", ("set name Room", "OK")),
        ("get name", "> Room", ("get name", "> Room")),
        # What a room is told is not for the journal either.
        ("room.post hunter2 is the word", "OK", ("room.post (19 chars)", "OK")),
        ("set prv.key hunter2", "Error: unsupported", ("set prv.key ***", "Error: unsupported")),
    ],
)
def test_no_password_reaches_the_log(command, reply, logged):
    assert MeshCLI.for_log(command, reply) == logged
    assert "hunter2" not in " ".join(MeshCLI.for_log(command, reply))


# --------------------------------------------------------------------------
# By the real path: a command received over the air by a hosted room.
# --------------------------------------------------------------------------


class _Dest:
    def __init__(self, pubkey: bytes):
        self.public_key = pubkey.hex()
        self.out_path = []
        self.out_path_len = -1


def _distinct(n):
    found, seen = [], set()
    while len(found) < n:
        identity = LocalIdentity()
        first = identity.get_public_key()[0]
        if first not in seen:
            seen.add(first)
            found.append(identity)
    return found


def _login(acl, room_entry, room, who, password, stamp):
    return acl.authenticate_client(
        client_identity=Identity(who.get_public_key()),
        shared_secret=Identity(who.get_public_key()).calc_shared_secret(room.get_private_key()),
        password=password,
        timestamp=stamp,
        target_identity_hash=room.get_public_key()[0],
        target_identity_name="room-a",
        target_identity_config={**room_entry, "type": "room_server"},
    )


@pytest.mark.asyncio
async def test_over_the_air_a_room_admin_changes_the_room_and_nothing_else(tmp_path, caplog):
    room, admin, newcomer = _distinct(3)
    config = _config()
    room_entry = config["identities"]["room_servers"][0]
    manager = _manager()
    db = SQLiteHandler(tmp_path)
    injector = AsyncMock(return_value=True)

    login = LoginHelper(identity_manager=MagicMock(), packet_injector=injector, sqlite_handler=db)
    login.register_identity("room-a", room, identity_type="room_server", config=room_entry)
    acl = login.acls[room.get_public_key()[0]]

    stamp = int(time.time())
    ok, permissions = _login(acl, room_entry, room, admin, "ROOM-A-ADMIN", stamp)
    assert ok and permissions & 0x03 == PERM_ACL_ADMIN

    text = TextHelper(
        identity_manager=MagicMock(),
        packet_injector=injector,
        acl_dict=login.acls,
        config_path=str(tmp_path / "config.yaml"),
        config=config,
        config_manager=manager,
        sqlite_handler=db,
    )
    text.register_identity("room-a", room, identity_type="room_server", radio_config=room_entry)
    served = text.room_servers[room.get_public_key()[0]]
    assert served.cli is not None and served.cli.identity_name == "room-a"

    before = _node_part(config)
    sent = [
        "password TAKEN",
        "set name PIRATE",
        "set repeat off",
        "set radio 915 250 11 5",
        "set tx 2",
        "http stop",
        "reboot",
        "get guest.password",
    ]
    with (
        patch("repeater.service_utils.restart_service") as restart,
        patch("repeater.service_utils.stop_http_server") as stop_http,
        caplog.at_level("INFO"),
    ):
        for offset, command in enumerate(sent, start=1):
            packet, _crc = PacketBuilder.create_text_message(
                _Dest(room.get_public_key()),
                admin,
                command,
                0,
                "direct",
                None,
                TXT_TYPE_CLI_DATA,
                stamp + offset,
            )
            await text.process_text_packet(packet)
        await asyncio.sleep(0.05)

    # The node: untouched. Its password, its name, its relay, its radio, its service.
    assert _node_part(config) == before
    assert config["repeater"]["security"]["admin_password"] == "NODE-ADMIN"
    assert config["repeater"]["node_name"] == "NODE" and config["repeater"]["mode"] == "forward"
    assert config["radio"]["frequency"] == 910525000 and config["radio"]["tx_power"] == 22
    assert not restart.called and not stop_http.called
    manager.live_update_daemon.assert_not_called()

    # The room: its own password and its own name changed.
    assert room_entry["settings"]["admin_password"] == "TAKEN"
    assert room_entry["settings"]["node_name"] == "PIRATE"

    # And the change is live: the new password logs in as admin, the old one does not.
    ok, permissions = _login(acl, room_entry, room, newcomer, "TAKEN", stamp + 50)
    assert ok and permissions & 0x03 == PERM_ACL_ADMIN
    ok, _ = _login(acl, room_entry, room, _distinct(1)[0], "ROOM-A-ADMIN", stamp + 60)
    assert not ok

    # Nothing secret in the journal.
    journal = caplog.text
    assert "TAKEN" not in journal and "ROOM-A-GUEST" not in journal
    assert "password ***" in journal
    assert "PIRATE" in journal  # a command that carries no secret is still traced


# --------------------------------------------------------------------------
# As a real room server answers: read off MeshCore's room server 1.18.0 on a
# Heltec V3 (serial port) and checked in firmware's source.
# --------------------------------------------------------------------------

# (command sent over the air, what a real room server answers)
LIKE_A_REAL_ROOM = [
    ("get role", "> room_server"),
    ("01|get role", "01|> room_server"),
    ("get repeat", "> off"),
    ("set repeat on", "ERR - repeat now deprecated"),
    ("set repeat off", "OK - repeat is now OFF"),
    ("room.post", "ERR empty message"),
    ("room.post ", "ERR empty message"),
    ("room.post The gate closes at nine", "OK"),
    ("get acl", "??: acl"),
    ("neighbors", "not supported"),
    ("discover.neighbors x", "Unknown command"),
    ("nonsense", "Unknown command"),
    ("get nope", "??: nope"),
    ("set nope 12", "unknown config: nope"),
    ("set name", "unknown config: name"),
    ("set name Room:x", "Error, bad chars"),
    ("set name Room B", "OK"),
    ("get name", "> Room B"),
    ("set guest.password", "unknown config: guest.password"),
    ("set guest.password ", "OK"),
    ("get guest.password", "> "),
    ("set allow.read.only onx", "OK"),
    ("get allow.read.only", "> on"),
    ("set owner.info a|b", "OK"),
    ("get owner.info", "> a|b"),
    ("set owner.info ", "OK"),
    ("get owner.info", "> "),
    ("set lat 48.5", "OK"),
    ("get lat", "> 48.5"),
    ("set advert.interval 30", "Error: interval range is 60-240 minutes"),
    ("set flood.advert.interval 2", "Error: interval range is 3-168 hours"),
    ("get bridge.type", "> none"),
    ("get bootloader.ver", "Error: unsupported"),
    ("get pwrmgt.support", "> unsupported"),
    ("powersaving", "off"),
    ("sensor list", "no custom var"),
    ("sensor get x", "null"),
    ("setperm abc", "Err - bad params"),
]


@pytest.mark.asyncio
async def test_over_the_air_a_hosted_room_answers_as_a_real_room_server(tmp_path, monkeypatch):
    room, admin = _distinct(2)
    config = _config()
    room_entry = config["identities"]["room_servers"][0]
    before = _node_part(config)
    manager = _manager()
    db = SQLiteHandler(tmp_path)
    injector = AsyncMock(return_value=True)

    replies = []
    build = PacketBuilder.create_datagram

    def recording(*args, **kwargs):
        # Reply plaintext: 4 bytes of timestamp, 1 of flags, then the text.
        replies.append(kwargs["plaintext"][5:].decode("utf-8"))
        return build(*args, **kwargs)

    monkeypatch.setattr(PacketBuilder, "create_datagram", staticmethod(recording))
    real_sleep = asyncio.sleep

    async def no_wait(_seconds):  # a reply leaves 600 ms after its command; not here
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", no_wait)

    login = LoginHelper(identity_manager=MagicMock(), packet_injector=injector, sqlite_handler=db)
    login.register_identity("room-a", room, identity_type="room_server", config=room_entry)
    acl = login.acls[room.get_public_key()[0]]
    stamp = int(time.time())
    ok, _ = _login(acl, room_entry, room, admin, "ROOM-A-ADMIN", stamp)
    assert ok

    text = TextHelper(
        identity_manager=MagicMock(),
        packet_injector=injector,
        acl_dict=login.acls,
        config_path=str(tmp_path / "config.yaml"),
        config=config,
        config_manager=manager,
        sqlite_handler=db,
    )
    text.register_identity("room-a", room, identity_type="room_server", radio_config=room_entry)
    served = text.room_servers[room.get_public_key()[0]]

    async def ask(command):
        nonlocal stamp
        stamp += 1
        seen = len(replies)
        packet, _crc = PacketBuilder.create_text_message(
            _Dest(room.get_public_key()),
            admin,
            command,
            0,
            "direct",
            None,
            TXT_TYPE_CLI_DATA,
            stamp,
        )
        await text.process_text_packet(packet)
        assert len(replies) == seen + 1, f"no reply to {command!r}"
        return replies[-1]

    for command, real_reply in LIKE_A_REAL_ROOM:
        assert await ask(command) == real_reply, command
    # Capitals, as firmware's toHex.
    assert await ask("get public.key") == "> " + room.get_public_key().hex().upper()

    # room.post: one post, in the room's own name, for everyone in the room.
    posts = db.get_room_messages(f"0x{room.get_public_key()[0]:02X}", limit=10, offset=0)
    assert [post["message_text"] for post in posts] == ["The gate closes at nine"]
    assert posts[0]["author_pubkey"] == room.get_public_key().hex()
    assert served.num_posted == 1

    # The room changed as asked; the node and the other room did not move.
    settings = room_entry["settings"]
    assert settings["node_name"] == "Room B" and settings["guest_password"] == ""
    assert settings["allow_read_only"] is True and settings["latitude"] == 48.5
    assert _node_part(config) == before
    manager.live_update_daemon.assert_not_called()


@pytest.mark.asyncio
async def test_a_rooms_adverts_flood_or_stay_with_direct_neighbours(tmp_path):
    from repeater.handler_helpers.room_server import RoomServer

    room = LocalIdentity()
    config = _config()
    sent = []

    async def injector(packet, **kwargs):
        sent.append(packet)
        return True

    server = RoomServer(
        room.get_public_key()[0],
        "room-a",
        room,
        SQLiteHandler(tmp_path),
        injector,
        MagicMock(),
        config_path=str(tmp_path / "config.yaml"),
        config=config,
        config_manager=_manager(),
    )
    real_sleep = asyncio.sleep
    with patch("asyncio.sleep", new=AsyncMock()):
        reply_zero = await asyncio.to_thread(
            server.cli.handle_command, b"k" * 32, "advert.zerohop", True
        )
        reply_flood = await asyncio.to_thread(server.cli.handle_command, b"k" * 32, "advert", True)
        for _ in range(100):
            if len(sent) == 2:
                break
            await real_sleep(0.01)

    assert reply_zero == "OK - zerohop advert sent" and reply_flood == "OK - Advert sent"
    assert sorted(packet.is_route_flood() for packet in sent) == [False, True]


# --------------------------------------------------------------------------
# Guests are let in when the operator says so.
# --------------------------------------------------------------------------


def test_a_room_whose_settings_say_nothing_lets_no_blank_password_in(tmp_path):
    """As a repeater, and as firmware's room server starts: allow.read.only off."""
    room, stranger, reader = _distinct(3)
    config = _config()
    room_entry = config["identities"]["room_servers"][0]
    assert "allow_read_only" not in room_entry["settings"]
    login = LoginHelper(
        identity_manager=MagicMock(),
        packet_injector=AsyncMock(return_value=True),
        sqlite_handler=SQLiteHandler(tmp_path),
    )
    login.register_identity("room-a", room, identity_type="room_server", config=room_entry)
    acl = login.acls[room.get_public_key()[0]]
    stamp = int(time.time())

    assert acl.allow_read_only is False
    ok, _ = _login(acl, room_entry, room, stranger, "", stamp)
    assert not ok
    # Its own password still opens it, and the switch opens it to readers.
    ok, permissions = _login(acl, room_entry, room, stranger, "ROOM-A-GUEST", stamp + 1)
    assert ok and permissions & 0x03 == 2  # read and write
    acl.update_settings(acl.max_clients, "ROOM-A-ADMIN", "ROOM-A-GUEST", True)
    ok, permissions = _login(acl, room_entry, room, reader, "", stamp + 2)
    assert ok and permissions & 0x03 == 0  # a guest: read only
