"""The repeater's console answers as a real MeshCore repeater does.

The replies below were read off a real repeater (firmware 1.18.0 on a Heltec V3)
over its serial port, and checked in firmware's source (CommonCLI.cpp,
CommonRadioPrefs.cpp, simple_repeater/MyMesh.cpp). An app or an operator that
knows a real repeater must find the same one here.

Where this node deliberately differs, the test says so: it refuses a mistyped
number that firmware stores as 0, and it never answers "OK" for a setting that
nothing on the node acts on.
"""

import asyncio
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openhop_core import LocalIdentity
from openhop_core.protocol import Identity
from openhop_core.protocol.packet_builder import PacketBuilder

from repeater.airtime import AirtimeBudgets
from repeater.config_manager import ConfigManager
from repeater.data_acquisition.sqlite_handler import SQLiteHandler
from repeater.handler_helpers.login import LoginHelper
from repeater.handler_helpers.mesh_cli import MeshCLI
from repeater.handler_helpers.text import TextHelper

TXT_TYPE_CLI_DATA = 1


def _config():
    return {
        "repeater": {
            "node_name": "NODE",
            "name": "NODE",
            "mode": "forward",
            "latitude": 0.0,
            "longitude": 0.0,
            "owner_info": "",
            "max_flood_hops": 64,
            "advert_interval_minutes": 0,
            "send_advert_interval_hours": 47,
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
        "duty_cycle": {"max_airtime_per_minute": 30000, "enforcement_enabled": True},
        "mesh": {"path_hash_mode": 0, "loop_detect": "minimal"},
        "delays": {"rx_delay_base": 0.0, "tx_delay_factor": 0.5, "direct_tx_delay_factor": 0.3},
    }


def _manager(save_ok=True):
    return SimpleNamespace(
        save_to_file=MagicMock(return_value=save_ok), live_update_daemon=MagicMock()
    )


def _cli(config=None, manager=None, **kwargs):
    config = config if config is not None else _config()
    manager = manager if manager is not None else _manager()
    return MeshCLI("/tmp/cfg.yaml", config, manager, **kwargs), config, manager


# --------------------------------------------------------------------------
# By the real path: commands received over the air, replies as they are sent.
# --------------------------------------------------------------------------


class _Dest:
    def __init__(self, pubkey: bytes):
        self.public_key = pubkey.hex()
        self.out_path = []
        self.out_path_len = -1


class _Air:
    """A repeater that takes commands as packets and shows the replies it sends."""

    def __init__(self, tmp_path, monkeypatch):
        while True:
            self.node, self.admin = LocalIdentity(), LocalIdentity()
            if self.node.get_public_key()[0] != self.admin.get_public_key()[0]:
                break
        self.config = _config()
        self.manager = _manager()
        self.replies = []
        self.stamp = int(time.time())

        # A reply leaves 600 ms after its command, as on a real repeater. Not here.
        real_sleep = asyncio.sleep

        async def no_wait(_seconds):
            await real_sleep(0)

        monkeypatch.setattr(asyncio, "sleep", no_wait)

        build = PacketBuilder.create_datagram

        def recording(*args, **kwargs):
            # Reply plaintext: 4 bytes of timestamp, 1 of flags, then the text.
            self.replies.append(kwargs["plaintext"][5:].decode("utf-8"))
            return build(*args, **kwargs)

        monkeypatch.setattr(PacketBuilder, "create_datagram", staticmethod(recording))

        login = LoginHelper(identity_manager=MagicMock(), packet_injector=AsyncMock())
        login.register_identity("repeater", self.node, identity_type="repeater", config=self.config)
        self.acl = login.acls[self.node.get_public_key()[0]]
        ok, _ = self.acl.authenticate_client(
            client_identity=Identity(self.admin.get_public_key()),
            shared_secret=Identity(self.admin.get_public_key()).calc_shared_secret(
                self.node.get_private_key()
            ),
            password="NODE-ADMIN",
            timestamp=1,
            target_identity_hash=self.node.get_public_key()[0],
            target_identity_name="repeater",
            target_identity_config={**self.config, "type": "repeater"},
        )
        assert ok
        self.text = TextHelper(
            identity_manager=MagicMock(),
            packet_injector=AsyncMock(return_value=True),
            acl_dict=login.acls,
            config_path=str(tmp_path / "config.yaml"),
            config=self.config,
            config_manager=self.manager,
            sqlite_handler=SQLiteHandler(tmp_path),
        )
        self.text.register_identity(
            "repeater", self.node, identity_type="repeater", radio_config=self.config
        )

    async def ask(self, command: str) -> str:
        self.stamp += 1
        before = len(self.replies)
        packet, _crc = PacketBuilder.create_text_message(
            _Dest(self.node.get_public_key()),
            self.admin,
            command,
            0,
            "direct",
            None,
            TXT_TYPE_CLI_DATA,
            self.stamp,
        )
        await self.text.process_text_packet(packet)
        assert len(self.replies) == before + 1, f"no reply to {command!r}"
        return self.replies[-1]


# (command sent over the air, what a real repeater 1.18.0 answers)
LIKE_A_REAL_REPEATER = [
    ("get role", "> repeater"),
    ("get role ", "> repeater"),
    (" get role", "> repeater"),
    ("01|get role", "01|> repeater"),
    ("get nope", "??: nope"),
    ("nonsense", "Unknown command"),
    # Listed on the serial port only: over the mesh, "acl" is not a setting.
    ("get acl", "??: acl"),
    # Taken on the serial port only.
    ("set freq 915.0", "unknown config: freq"),
    # An unknown setting comes back whole, value included.
    ("set nope 12", "unknown config: nope"),
    ("set name", "unknown config: name"),
    ("set name a:b", "Error, bad chars"),
    # Off when the value starts with "off"; on for anything else.
    ("set repeat maybe", "OK - repeat is now ON"),
    ("get repeat", "> on"),
    ("set repeat off", "OK - repeat is now OFF"),
    ("get repeat", "> off"),
    ("set af abc", "ERROR: af must be 0-9"),
    ("set af 10", "ERROR: af must be 0-9"),
    ("set af -1", "ERROR: af must be 0-9"),
    ("set af 1", "OK"),
    ("get af", "> 1.0"),
    ("get dutycycle", "> 50.0%"),
    ("set dutycycle 0", "ERROR: dutycycle must be 1-100"),
    ("set dutycycle abc", "ERROR: dutycycle must be 1-100"),
    ("set dutycycle 50", "OK - 50.0%"),
    ("set flood.max 65", "Error, max 64"),
    ("set flood.max -1", "Error, max 64"),
    ("get flood.max", "> 64"),
    ("set path.hash.mode 5", "Error, must be 0,1, or 2"),
    ("get path.hash.mode", "> 0"),
    ("set loop.detect x", "Error, must be: off, minimal, moderate, or strict"),
    ("get loop.detect", "> minimal"),
    ("set rxdelay 25", "Error, must be 0-20"),
    ("get rxdelay", "> 0.0"),
    ("set txdelay 5", "Error, must be 0-2"),
    ("get txdelay", "> 0.5"),
    ("set direct.txdelay 5", "Error, must be 0-2"),
    ("get direct.txdelay", "> 0.3"),
    ("set advert.interval 30", "Error: interval range is 60-240 minutes"),
    ("set advert.interval 61", "OK"),
    ("get advert.interval", "> 60"),
    ("set flood.advert.interval 2", "Error: interval range is 3-168 hours"),
    ("get flood.advert.interval", "> 47"),
    # Firmware's own form has commas, as "get radio" prints it.
    ("set radio 910.525,62.5,7", "Error, invalid radio params"),
    ("set radio 910.525,62.5,7,5", "OK - reboot to apply"),
    ("set owner.info a|b", "OK"),
    ("get owner.info", "> a|b"),
    ("set owner.info ", "OK"),
    ("get owner.info", "> "),
    # No value at all is an unknown setting; a trailing space clears the password.
    ("set guest.password", "unknown config: guest.password"),
    ("get guest.password", "> NODE-GUEST"),
    ("set guest.password ", "OK"),
    ("get guest.password", "> "),
    ("set allow.read.only onx", "OK"),
    ("get allow.read.only", "> on"),
    ("set lat 48.5", "OK"),
    ("get lat", "> 48.5"),
    ("get lon", "> 0.0"),
    ("get int.thresh", "> 0"),
    ("get multi.acks", "> 0"),
    # A board without the amplifier does not know its settings.
    ("get radio.fem.rxgain", "??: radio.fem.rxgain"),
    ("set radio.fem.rxgain on", "unknown config: radio.fem.rxgain"),
    ("get radio.fem.txgain", "??: radio.fem.txgain"),
    # What a real repeater says of hardware it does not have.
    ("get bridge.type", "> none"),
    ("get bootloader.ver", "Error: unsupported"),
    ("get adc.multiplier", "Error: unsupported"),
    ("get pwrmgt.support", "> unsupported"),
    ("get pwrmgt.source", "ERROR: Power management not supported"),
    ("get pwrmgt.bootmv", "ERROR: Power management not supported"),
    ("powersaving", "off"),
    ("sensor list", "no custom var"),
    ("sensor get x", "null"),
    ("sensor set a b", "can't find custom var"),
    # Answered on the serial port only.
    ("stats-core", "Unknown command"),
    ("stats-radio", "Unknown command"),
    ("stats-packets", "Unknown command"),
    ("neighbors", "-none-"),
    ("region", "*^ F"),
    ("region home", " home is *"),
    ("region default", " default scope is <null>"),
    ("region list allowed", "*"),
    ("region list denied", "-none-"),
    ("region get *", " * F"),
    ("region get nope", "Err - unknown region"),
    ("region bogus", "Err - ??"),
    ("setperm abc", "Err - bad params"),
    ("discover.neighbors x", "Err - discover.neighbors has no options"),
]


@pytest.mark.asyncio
async def test_over_the_air_the_node_answers_as_a_real_repeater(tmp_path, monkeypatch):
    air = _Air(tmp_path, monkeypatch)

    for command, real_reply in LIKE_A_REAL_REPEATER:
        assert await air.ask(command) == real_reply, command

    # Capitals, as firmware's toHex.
    key = air.node.get_public_key().hex().upper()
    assert await air.ask("get public.key") == f"> {key}"
    # "clock" and anything that starts with it show the time.
    for command in ("clock", "clock foo"):
        assert re.fullmatch(r"\d\d:\d\d - \d{1,2}/\d{1,2}/\d{4} UTC", await air.ask(command))
    # The frequency is the true one: a real repeater shows its 32-bit rounding
    # ("910.5250244"). The bandwidth has no needless ".0", as on a real one.
    assert await air.ask("get radio") == "> 910.525,62.5,7,5"
    assert await air.ask("get freq") == "> 910.525"

    # What was accepted is in the config, and nothing else moved.
    repeater = air.config["repeater"]
    assert repeater["mode"] == "monitor"
    assert repeater["security"]["guest_password"] == ""
    assert repeater["security"]["allow_read_only"] is True
    assert repeater["owner_info"] == ""
    assert repeater["advert_interval_minutes"] == 60
    assert repeater["latitude"] == 48.5
    assert repeater["node_name"] == "NODE" and repeater["max_flood_hops"] == 64
    assert air.config["radio"]["frequency"] == 910525000
    assert air.config["duty_cycle"] == {
        "max_airtime_per_minute": 30000,
        "enforcement_enabled": True,
    }


@pytest.mark.asyncio
async def test_over_the_air_a_cleared_guest_password_opens_guest_logins_as_on_a_real_repeater(
    tmp_path, monkeypatch
):
    """The trailing space reaches the console, and the change reaches the logins."""
    air = _Air(tmp_path, monkeypatch)
    air.manager.live_update_daemon.side_effect = lambda sections: air.acl.update_settings(
        air.acl.max_clients,
        air.config["repeater"]["security"].get("admin_password"),
        air.config["repeater"]["security"].get("guest_password"),
        air.config["repeater"]["security"].get("allow_read_only", False),
    )
    stranger = LocalIdentity()

    def blank_login(stamp):
        return air.acl.authenticate_client(
            client_identity=Identity(stranger.get_public_key()),
            shared_secret=Identity(stranger.get_public_key()).calc_shared_secret(
                air.node.get_private_key()
            ),
            password="",
            timestamp=stamp,
            target_identity_hash=air.node.get_public_key()[0],
            target_identity_name="repeater",
            target_identity_config={**air.config, "type": "repeater"},
        )

    assert blank_login(10)[0] is False
    assert await air.ask("set guest.password ") == "OK"
    assert blank_login(20)[0] is True


# --------------------------------------------------------------------------
# Airtime: `af` and `dutycycle` are the limit the node enforces.
# --------------------------------------------------------------------------


def test_af_sets_the_limit_the_node_really_enforces(tmp_path):
    """Not a figure in a file: the budget the engine checks before each send."""
    import yaml

    config = _config()
    config["duty_cycle"] = {"max_airtime_per_minute": 3600, "enforcement_enabled": True}
    budgets = AirtimeBudgets(config)
    daemon = SimpleNamespace(
        config=config,
        repeater_handler=SimpleNamespace(airtime_budgets=budgets, airtime_mgr=budgets.default),
    )
    path = tmp_path / "config.yaml"
    manager = ConfigManager(config_path=str(path), config=config, daemon_instance=daemon)
    cli = MeshCLI(str(path), config, manager)

    assert budgets.default.can_transmit(5000.0)[0] is False  # 6 % of a minute is 3.6 s

    assert cli.handle_command(b"", "set af 9", True) == "OK"  # 10 %: 6 s a minute
    assert budgets.default.max_airtime_per_minute == 6000
    assert budgets.default.can_transmit(5000.0)[0] is True
    assert budgets.default.can_transmit(7000.0)[0] is False
    assert cli.handle_command(b"", "get af", True) == "> 9.0"
    assert cli.handle_command(b"", "get dutycycle", True) == "> 10.0%"

    assert cli.handle_command(b"", "set dutycycle 25", True) == "OK - 25.0%"
    assert budgets.default.max_airtime_per_minute == 15000
    assert cli.handle_command(b"", "get af", True) == "> 3.0"

    saved = yaml.safe_load(path.read_text())
    assert saved["duty_cycle"] == {"max_airtime_per_minute": 15000, "enforcement_enabled": True}
    assert "airtime_factor" not in saved["repeater"]


def test_af_and_dutycycle_read_the_limit_in_force():
    cli, config, _ = _cli()
    config["duty_cycle"] = {"max_airtime_per_minute": 3600, "enforcement_enabled": True}
    config["repeater"]["airtime_factor"] = 1.0  # the old figure nothing reads
    assert cli._cmd_get("dutycycle") == "> 6.0%"
    assert cli._cmd_get("af") == "> 15.666667"

    # No limit enforced: all of the time, no silence owed.
    config["duty_cycle"]["enforcement_enabled"] = False
    assert cli._cmd_get("dutycycle") == "> 100.0%"
    assert cli._cmd_get("af") == "> 0.0"

    # Asking for a limit puts enforcement back on.
    assert cli._cmd_set("af 4") == "OK"
    assert config["duty_cycle"] == {"max_airtime_per_minute": 12000, "enforcement_enabled": True}

    # A node set up before the section existed.
    del config["duty_cycle"]
    assert cli._cmd_get("dutycycle") == "> 6.0%"
    assert cli._cmd_set("af 0") == "OK"
    assert config["duty_cycle"] == {"max_airtime_per_minute": 60000}  # on unless switched off
    assert cli._cmd_get("af") == "> 0.0"


def test_a_failed_save_leaves_the_limit_as_it_was():
    cli, config, manager = _cli(manager=_manager(save_ok=False))
    before = dict(config["duty_cycle"])
    assert cli._cmd_set("af 9") == "Error: Failed to save config"
    assert cli._cmd_set("dutycycle 10") == "Error: Failed to save config"
    assert config["duty_cycle"] == before
    manager.live_update_daemon.assert_not_called()

    del config["duty_cycle"]
    assert cli._cmd_set("af 9") == "Error: Failed to save config"
    assert config["duty_cycle"] == {}


def test_af_goes_live_through_the_duty_cycle_section():
    cli, _, manager = _cli()
    assert cli._cmd_set("af 2") == "OK"
    manager.live_update_daemon.assert_called_once_with(["duty_cycle"])


# --------------------------------------------------------------------------
# Settings that would take the node off the air, or hand it over.
# --------------------------------------------------------------------------


def test_set_freq_is_taken_on_the_local_console_only():
    cli, config, manager = _cli()

    assert cli.handle_command(b"", "set freq 433.0", True) == "unknown config: freq"
    assert config["radio"]["frequency"] == 910525000
    manager.save_to_file.assert_not_called()

    # The operator's own console: taken, but not any figure.
    for bad in ("9105.25", "0", "abc", "-915"):
        reply = cli.handle_command(b"", f"set freq {bad}", True, local=True)
        assert reply == "Error, invalid radio params", bad
    assert config["radio"]["frequency"] == 910525000
    manager.save_to_file.assert_not_called()

    assert cli.handle_command(b"", "set freq 915.125", True, local=True) == "OK - reboot to apply"
    assert config["radio"]["frequency"] == 915125000
    manager.live_update_daemon.assert_not_called()  # staged: applied at the next start


def test_get_acl_is_listed_on_the_local_console_only():
    acl = SimpleNamespace(format_acl_lines=lambda: ["03 " + "AB" * 32])
    cli, _, _ = _cli(acl=acl)
    assert cli.handle_command(b"", "get acl", True) == "??: acl"
    assert cli.handle_command(b"", "get acl", True, local=True) == "ACL:\n03 " + "AB" * 32


def test_a_private_key_sent_to_the_console_is_refused_and_never_written_down():
    cli, config, manager = _cli()
    secret = "5A" * 64
    before = repr(config)

    reply = cli.handle_command(b"", f"set prv.key {secret}", True)

    assert reply == "Error: unsupported"
    assert secret not in reply
    assert repr(config) == before
    manager.save_to_file.assert_not_called()
    logged, _ = MeshCLI.for_log(f"set prv.key {secret}", reply)
    assert secret not in logged and logged == "set prv.key ***"
    assert secret not in MeshCLI.for_log(f"07|set prv.key {secret}", reply)[0]


def test_the_debug_journal_never_holds_a_password(caplog):
    cli, _, _ = _cli()
    with caplog.at_level("DEBUG"):
        cli.handle_command(b"", "password hunter2-NEW", True)
        cli.handle_command(b"", "set guest.password hunter2-GUEST", True)
    assert "hunter2" not in caplog.text


def test_flood_max_zero_is_refused_because_it_means_the_opposite_here():
    """Firmware's 0 relays no flood at all; this node's 0 is "no limit"."""
    cli, config, manager = _cli()

    reply = cli._cmd_set("flood.max 0")
    assert reply.startswith("Error: 0 is 'no limit' on this node")
    assert len(reply.encode()) <= MeshCLI.AIR_REPLY_BYTES
    assert config["repeater"]["max_flood_hops"] == 64
    manager.save_to_file.assert_not_called()

    assert cli._cmd_set("flood.max 8") == "OK"
    assert config["repeater"]["max_flood_hops"] == 8
    assert cli._cmd_get("flood.max") == "> 8"

    # A config that already holds 0 relays without limit: 64, in firmware's terms.
    config["repeater"]["max_flood_hops"] = 0
    assert cli._cmd_get("flood.max") == "> 64"


def test_set_repeat_off_keeps_a_node_that_does_not_transmit_as_it_is():
    cli, config, _ = _cli()
    config["repeater"]["mode"] = "no_tx"
    assert cli._cmd_set("repeat off") == "OK - repeat is now OFF"
    assert config["repeater"]["mode"] == "no_tx"
    assert cli._cmd_set("repeat on") == "OK - repeat is now ON"
    assert config["repeater"]["mode"] == "forward"
    # Capitals mean what they say here (a real repeater reads "OFF" as on).
    assert cli._cmd_set("repeat OFF") == "OK - repeat is now OFF"
    assert config["repeater"]["mode"] == "monitor"


# --------------------------------------------------------------------------
# Names, numbers and what is refused.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("char", list("[]\\:,?*"))
def test_a_name_holds_none_of_the_characters_firmware_forbids(char):
    cli, config, manager = _cli()
    assert cli._cmd_set(f"name ab{char}cd") == "Error, bad chars"
    assert config["repeater"]["node_name"] == "NODE"
    manager.save_to_file.assert_not_called()


def test_a_name_is_neither_empty_nor_longer_than_an_advert_carries():
    cli, config, manager = _cli()
    assert cli.handle_command(b"", "set name ", True) == "Error: name cannot be empty"
    assert cli._cmd_set("name " + "x" * 32) == "Error: name too long (max 31 bytes)"
    assert cli._cmd_set("name " + "é" * 16) == "Error: name too long (max 31 bytes)"
    assert config["repeater"]["node_name"] == "NODE"
    manager.save_to_file.assert_not_called()

    assert cli._cmd_set("name " + "x" * 31) == "OK"
    assert cli._cmd_set("name Relais du Phare côté mer") == "OK"
    assert config["repeater"]["node_name"] == "Relais du Phare côté mer"
    assert config["repeater"]["name"] == "Relais du Phare côté mer"


# (command, this node's refusal). A real repeater answers "OK" to each and
# stores 0: the advert timer stopped, the position at 0,0, the power at 0 dBm.
MISTYPED = [
    ("advert.interval abc", "Error: interval range is 60-240 minutes"),
    ("advert.interval -60", "Error: interval range is 60-240 minutes"),
    ("flood.advert.interval abc", "Error: interval range is 3-168 hours"),
    ("flood.max abc", "Error, max 64"),
    ("path.hash.mode abc", "Error, must be 0,1, or 2"),
    ("rxdelay abc", "Error, must be 0-20"),
    ("rxdelay nan", "Error, must be 0-20"),
    ("txdelay abc", "Error, must be 0-2"),
    ("txdelay inf", "Error, must be 0-2"),
    ("direct.txdelay abc", "Error, must be 0-2"),
    ("lat abc", "Error: lat must be -90 to 90"),
    ("lat 91", "Error: lat must be -90 to 90"),
    ("lon abc", "Error: lon must be -180 to 180"),
    ("lon -180.5", "Error: lon must be -180 to 180"),
    ("tx abc", "Error: TX power must be a whole number of dBm"),
    ("multi.acks abc", "Error: must be 0 or 1"),
    ("int.thresh 14", "Error: unsupported"),
    ("int.thresh abc", "Error: unsupported"),
    ("adc.multiplier 1.5", "Error: unsupported"),
]


@pytest.mark.parametrize("command, refusal", MISTYPED)
def test_a_mistyped_value_is_refused_and_nothing_is_stored(command, refusal):
    cli, config, manager = _cli()
    before = repr(config)

    reply = cli._cmd_set(command)

    assert reply == refusal
    assert "could not convert" not in reply and "invalid literal" not in reply
    assert repr(config) == before
    manager.save_to_file.assert_not_called()
    manager.live_update_daemon.assert_not_called()


def test_an_interference_threshold_of_zero_is_the_only_true_one():
    cli, config, manager = _cli()
    config["repeater"][
        "interference_threshold"
    ] = -120  # written by older versions, read by nothing
    assert cli._cmd_get("int.thresh") == "> 0"
    assert cli._cmd_set("int.thresh 0") == "OK"
    manager.save_to_file.assert_not_called()


def test_numbers_are_printed_as_firmware_prints_them():
    assert MeshCLI._decimal(1) == "1.0"
    assert MeshCLI._decimal(0.5) == "0.5"
    assert MeshCLI._decimal(0) == "0.0"
    assert MeshCLI._decimal(48.123456) == "48.123456"
    assert MeshCLI._decimal(-91.25) == "-91.25"
    assert MeshCLI._decimal(910.525) == "910.525"
    assert MeshCLI._decimal3(125.0) == "125"
    assert MeshCLI._decimal3(62.5) == "62.5"
    assert MeshCLI._decimal3(7.8125) == "7.813"

    cli, config, _ = _cli()
    config["radio"].update(frequency=915000000, bandwidth=125000)
    config["repeater"].update(latitude=48, longitude=-67)
    config["delays"]["rx_delay_base"] = 0
    assert cli._cmd_get("radio") == "> 915.0,125,7,5"
    assert cli._cmd_get("freq") == "> 915.0"
    assert cli._cmd_get("lat") == "> 48.0"
    assert cli._cmd_get("lon") == "> -67.0"
    assert cli._cmd_get("rxdelay") == "> 0.0"


def test_set_radio_takes_firmwares_commas_and_the_spaces_it_took_before():
    cli, config, manager = _cli()

    assert cli._cmd_set("radio 915.0,125,10,5") == "OK - reboot to apply"
    assert config["radio"]["frequency"] == 915000000
    assert config["radio"]["bandwidth"] == 125000
    assert config["radio"]["spreading_factor"] == 10

    assert cli._cmd_set("radio 869.525 250 11 8") == "OK - reboot to apply"
    assert config["radio"]["frequency"] == 869525000
    assert config["radio"]["coding_rate"] == 8

    for bad in (
        "910.525",
        "abc,62.5,7,5",
        "910.525,62.5,7.5,5",
        "100,62.5,7,5",
        "910.525,62.5,13,5",
    ):
        assert cli._cmd_set(f"radio {bad}") == "Error, invalid radio params", bad
    assert config["radio"]["frequency"] == 869525000
    manager.live_update_daemon.assert_not_called()  # staged: applied at the next start


def test_loop_detect_reads_the_first_letters_as_firmware():
    cli, config, _ = _cli()
    assert cli._cmd_set("loop.detect strictly") == "OK"
    assert config["mesh"]["loop_detect"] == "strict"
    assert cli._cmd_set("loop.detect OFF") == "OK"
    assert config["mesh"]["loop_detect"] == "off"


def test_owner_info_keeps_its_line_breaks_and_its_length():
    cli, config, _ = _cli()
    assert cli._cmd_set("owner.info Opérateur|Club radio|Été seulement") == "OK"
    assert config["repeater"]["owner_info"] == "Opérateur\nClub radio\nÉté seulement"
    assert cli._cmd_get("owner.info") == "> Opérateur|Club radio|Été seulement"
    assert cli._cmd_set("owner.info " + "x" * 300) == "OK"
    assert len(config["repeater"]["owner_info"]) == 119  # firmware's owner_info[120]


# --------------------------------------------------------------------------
# Neighbours, adverts.
# --------------------------------------------------------------------------


def test_neighbors_are_listed_as_firmware_lists_them(monkeypatch):
    cli, _, _ = _cli()
    heard = {
        "aa11bb22" + "00" * 28: {
            "is_repeater": True,
            "zero_hop": True,
            "last_seen": 900,
            "snr": 9.75,
        },
        "cc33dd44" + "00" * 28: {
            "is_repeater": True,
            "zero_hop": True,
            "last_seen": 990,
            "snr": -7.5,
        },
        "ee55ff66" + "00" * 28: {
            "is_repeater": True,
            "zero_hop": True,
            "last_seen": 950,
            "snr": None,
        },
        # Not neighbours for MeshCore: a companion, and a repeater heard through another.
        "11111111" + "00" * 28: {
            "is_repeater": False,
            "zero_hop": True,
            "last_seen": 999,
            "snr": 5,
        },
        "22222222" + "00" * 28: {
            "is_repeater": True,
            "zero_hop": False,
            "last_seen": 999,
            "snr": 5,
        },
    }
    cli.storage_handler = SimpleNamespace(get_neighbors=lambda: heard)
    monkeypatch.setattr(time, "time", lambda: 1000.0)

    # Newest first; four bytes of the key in capitals; seconds; SNR in quarter dB.
    assert cli._cmd_neighbors() == "CC33DD44:10:-30\nEE55FF66:50:0\nAA11BB22:100:39"


def test_a_long_neighbour_list_stops_where_firmwares_reply_does(monkeypatch):
    cli, _, _ = _cli()
    heard = {
        f"{n:08x}" + "00" * 28: {
            "is_repeater": True,
            "zero_hop": True,
            "last_seen": 1000 - n,
            "snr": 10,
        }
        for n in range(1, 40)
    }
    cli.storage_handler = SimpleNamespace(get_neighbors=lambda: heard)
    monkeypatch.setattr(time, "time", lambda: 1000.0)

    reply = cli._cmd_neighbors()

    assert len(reply.encode()) <= MeshCLI.AIR_REPLY_BYTES
    lines = reply.split("\n")
    assert lines[0] == "00000001:1:40"
    assert 5 < len(lines) < 39  # as many as fit, never cut in the middle of one
    assert all(re.fullmatch(r"[0-9A-F]{8}:\d+:-?\d+", line) for line in lines)


@pytest.mark.asyncio
async def test_advert_zerohop_sends_the_advert_no_repeater_relays(monkeypatch):
    sent = []

    async def send_advert(kind="flood"):
        sent.append(kind)
        return True

    async def no_wait(_seconds):
        return None

    cli, _, _ = _cli(send_advert_callback=send_advert)
    cli._event_loop = asyncio.get_running_loop()
    real_sleep = asyncio.sleep
    monkeypatch.setattr("asyncio.sleep", no_wait)

    assert cli.handle_command(b"", "advert.zerohop", True) == "OK - zerohop advert sent"
    assert cli.handle_command(b"", "advert", True) == "OK - Advert sent"
    for _ in range(50):
        if len(sent) == 2:
            break
        await real_sleep(0.01)

    assert sorted(sent) == ["direct", "flood"]


# --------------------------------------------------------------------------
# The command as it was typed.
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "typed, routed",
    [
        ("get name", "get name"),
        ("  get name  ", "get name"),
        ("get name\r\n", "get name"),
        ("set guest.password ", "set guest.password "),
        ("set guest.password   ", "set guest.password "),
        ("set guest.password", "set guest.password"),
        # A line end is not the space that separates a key from its value.
        ("set guest.password\n", "set guest.password"),
        ("set name  abc  ", "set name  abc"),
        ("set owner.info a b ", "set owner.info a b"),
    ],
)
def test_only_the_space_that_separates_an_empty_value_is_kept(typed, routed):
    assert MeshCLI._tidy(typed) == routed


# --------------------------------------------------------------------------
# A repeater is never its own neighbour.
# --------------------------------------------------------------------------


def _advert(handler, pubkey, is_repeater=True, zero_hop=True):
    handler.store_advert(
        {
            "pubkey": pubkey,
            "node_name": pubkey[:4],
            "is_repeater": is_repeater,
            "route_type": 1,
            "contact_type": "repeater" if is_repeater else "companion",
            "zero_hop": zero_hop,
            "rssi": -50,
            "snr": 5.0,
        }
    )


def test_a_node_forgets_its_own_advert_when_it_starts(tmp_path):
    """A row kept from the days another device carried this identity."""
    from repeater.data_acquisition.sqlite_handler import SQLiteHandler
    from repeater.handler_helpers.advert import AdvertHelper

    handler = SQLiteHandler(tmp_path)
    node = LocalIdentity()
    own = node.get_public_key().hex()
    other = "ab" * 32
    _advert(handler, own)
    _advert(handler, other)
    _advert(handler, "cd" * 32, is_repeater=False)
    assert own in handler.get_neighbors()

    AdvertHelper(local_identity=node, storage=handler, config={"repeater": {}})

    assert set(handler.get_neighbors()) == {other, "cd" * 32}
    # Nothing to forget the next time, and no storage is no error.
    AdvertHelper(local_identity=node, storage=handler, config={"repeater": {}})
    AdvertHelper(local_identity=node, storage=None, config={"repeater": {}})
    assert set(handler.get_neighbors()) == {other, "cd" * 32}


def test_neighbors_never_lists_the_node_itself(monkeypatch):
    node = LocalIdentity()
    own = node.get_public_key().hex()
    cli, _, _ = _cli(identity=node)
    heard = {
        own: {"is_repeater": True, "zero_hop": True, "last_seen": 990, "snr": 12.0},
        "aa11bb22" + "00" * 28: {"is_repeater": True, "zero_hop": True, "last_seen": 900, "snr": 8},
    }
    cli.storage_handler = SimpleNamespace(get_neighbors=lambda: heard)
    monkeypatch.setattr(time, "time", lambda: 1000.0)

    assert cli._cmd_neighbors() == "AA11BB22:100:32"

    cli.storage_handler = SimpleNamespace(get_neighbors=lambda: {own: heard[own]})
    assert cli._cmd_neighbors() == "-none-"


def test_asked_for_its_neighbours_a_repeater_never_names_itself():
    from repeater.handler_helpers.protocol_request import ProtocolRequestHelper

    node = LocalIdentity()
    own = node.get_public_key().hex()
    heard = {
        own: {"is_repeater": True, "zero_hop": True, "last_seen": time.time() - 5, "snr": 12.0},
        "aa" * 32: {"is_repeater": True, "zero_hop": True, "last_seen": time.time() - 9, "snr": 8},
    }
    helper = ProtocolRequestHelper(
        identity_manager=MagicMock(),
        packet_injector=AsyncMock(),
        neighbor_tracker=SimpleNamespace(storage=SimpleNamespace(get_neighbors=lambda: heard)),
    )
    # version 0, up to 10 entries, offset 0, newest first, 4-byte key prefixes
    request = bytes([0, 10]) + (0).to_bytes(2, "little") + bytes([0, 4]) + b"\x00" * 4

    reply = helper._make_handle_get_neighbours(node)(None, 0, request)

    total, listed = int.from_bytes(reply[:2], "little"), int.from_bytes(reply[2:4], "little")
    assert (total, listed) == (1, 1)
    assert reply[4:8] == bytes.fromhex("aa" * 4)


def test_a_hosted_room_answers_only_the_requests_a_real_room_server_knows():
    """Firmware's room server has no neighbour list and no owner request. A room
    hosted here answered both with the node's neighbours, name and owner."""
    from openhop_core.node.handlers.protocol_request import (
        REQ_TYPE_GET_ACCESS_LIST,
        REQ_TYPE_GET_STATUS,
        REQ_TYPE_GET_TELEMETRY_DATA,
    )

    from repeater.handler_helpers import protocol_request
    from repeater.handler_helpers.protocol_request import ProtocolRequestHelper

    node, room = LocalIdentity(), LocalIdentity()
    while room.get_public_key()[0] == node.get_public_key()[0]:
        room = LocalIdentity()
    acls = {node.get_public_key()[0]: MagicMock(), room.get_public_key()[0]: MagicMock()}
    helper = ProtocolRequestHelper(
        identity_manager=MagicMock(), packet_injector=AsyncMock(), acl_dict=acls
    )
    seen = {}
    real = protocol_request.ProtocolRequestHandler

    def recording(**kwargs):
        seen[kwargs["local_identity"]] = set(kwargs["request_handlers"])
        return real(**kwargs)

    with patch.object(protocol_request, "ProtocolRequestHandler", side_effect=recording):
        helper.register_identity("repeater", node, identity_type="repeater")
        helper.register_identity("room-a", room, identity_type="room_server")

    # Status, keep-alive (openHop, as firmware's room server), telemetry, access list.
    room_requests = {
        REQ_TYPE_GET_STATUS,
        0x02,
        REQ_TYPE_GET_TELEMETRY_DATA,
        REQ_TYPE_GET_ACCESS_LIST,
    }
    assert seen[room] == room_requests
    # The repeater: all of these but the room's keep-alive, plus neighbours, owner
    # info and MeshCore 1.19's telemetry subscriptions.
    assert seen[node] > room_requests - {0x02} and 0x02 not in seen[node]
    assert len(seen[node]) == 7
