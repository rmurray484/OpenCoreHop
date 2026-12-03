"""The node does not store, show or send a transmit power its radio would refuse (OpenCoreHop).

On 3 December 2026 `set tx 28` was sent to a repeater whose modem is a Heltec V4.
It answered "OK", restarted and said 28 dBm in its journal. The chip, an SX1262,
takes -9 to 22: its driver refused 28 and it went on at the power it had, while
the KISS modem answered "OK" to the node. MeshCore's own command line accepts up
to 30 for every board. The figure is the chip's power, not the antenna's.
"""

from unittest.mock import MagicMock

from repeater import tx_power
from repeater.handler_helpers.mesh_cli import MeshCLI

KISS = {"radio_type": "kiss", "radio": {"tx_power": 22}, "kiss": {"port": "/dev/ttyACM0"}}


def a_cli(config):
    cli = MeshCLI("/nonexistent/config.yaml", config, MagicMock(), identity_type="repeater")
    cli._save_config_and_apply = MagicMock(return_value=True)
    return cli


def asked(cli, command):
    return cli.handle_command(sender_pubkey=b"\x01" * 32, command=command, is_admin=True)


def test_a_kiss_modem_takes_what_an_sx126x_takes():
    assert tx_power.limit_dbm(KISS) == 22
    assert tx_power.limit_dbm({"radio_type": "kiss-modem"}) == 22
    assert tx_power.limit_dbm({"radio_type": "sx1262"}) == 22
    assert tx_power.limit_dbm({"radio_type": "sx1262_ch341"}) == 22


def test_a_board_that_takes_more_can_say_so():
    assert tx_power.limit_dbm({"radio_type": "kiss", "kiss": {"max_tx_power": 30}}) == 30
    # A setting that is not a number changes nothing.
    assert tx_power.limit_dbm({"radio_type": "kiss", "kiss": {"max_tx_power": "lots"}}) == 22
    assert tx_power.limit_dbm({"radio_type": "kiss", "kiss": {"max_tx_power": True}}) == 22


def test_a_radio_that_states_its_own_limit_is_believed_first():
    class Radio:
        max_tx_power_dbm = 20

    class Asked:
        def get_max_tx_power_dbm(self):
            return 17

    assert tx_power.limit_dbm(KISS, Radio()) == 20
    assert tx_power.limit_dbm(KISS, Asked()) == 17


def test_a_radio_that_says_nothing_keeps_the_protocols_range():
    assert tx_power.limit_dbm({"radio_type": "modem_tcp"}) == 30
    assert tx_power.limit_dbm(None) == 30


def test_set_tx_28_is_refused_and_nothing_is_stored():
    config = {"radio_type": "kiss", "radio": {"tx_power": 22}, "kiss": {}}
    cli = a_cli(config)
    reply = asked(cli, "set tx 28")
    assert reply.startswith("Error:") and "-9 to 22" in reply and "chip" in reply
    assert config["radio"]["tx_power"] == 22
    cli._save_config_and_apply.assert_not_called()
    for value in ("30", "23", "-10", "lots", "22.5", ""):
        assert asked(cli, f"set tx {value}").startswith("Error"), value
    assert config["radio"]["tx_power"] == 22
    cli._save_config_and_apply.assert_not_called()


def test_a_power_the_radio_takes_is_stored_as_before():
    config = {"radio_type": "kiss", "radio": {"tx_power": 22}, "kiss": {}}
    cli = a_cli(config)
    for value in (22, 10, -9, 0):
        assert asked(cli, f"set tx {value}") == "OK - restart repeater to apply"
        assert config["radio"]["tx_power"] == value
    assert asked(cli, "get tx") == "> 0"


def test_the_reason_fits_one_reply_over_the_mesh():
    reply = asked(a_cli({"radio_type": "kiss", "radio": {}, "kiss": {}}), "set tx 28")
    assert len(reply.encode("utf-8")) <= MeshCLI.AIR_REPLY_BYTES


def test_a_configured_power_is_kept_within_what_the_radio_takes():
    # A node already set to 28 (or restored from an old backup) hands its modem 22.
    assert tx_power.applied_dbm(28, KISS) == 22
    assert tx_power.applied_dbm(30, KISS) == 22
    assert tx_power.applied_dbm(22, KISS) == 22
    assert tx_power.applied_dbm(10, KISS) == 10
    assert tx_power.applied_dbm(-20, KISS) == -9
    assert tx_power.applied_dbm("oops", KISS) == 22
    assert tx_power.applied_dbm(28, {"radio_type": "modem_tcp"}) == 28
