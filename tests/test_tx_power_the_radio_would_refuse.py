"""The node does not store, show or send a transmit power its radio would refuse (OpenCoreHop).

On 3 December 2026 `set tx 28` was sent to a repeater whose modem is a Heltec V4.
It answered "OK", restarted and said 28 dBm in its journal. The chip, an SX1262,
takes -9 to 22: its driver refused 28 and it went on at the power it had, while
the KISS modem answered "OK" to the node. MeshCore's own command line accepts up
to 30 for every board. The figure is the chip's power, not the antenna's.
"""

from types import SimpleNamespace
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
        assert asked(cli, f"set tx {value}") == "OK - reboot to apply"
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


# --------------------------------------------------------------------------
# The web console and the radio while it runs: the same rule.
#
# The radio's own console refused 28; the web console's terminal and its radio
# settings still stored it, and a change made while the node ran sent it to the
# modem as it was.
# --------------------------------------------------------------------------


def _web_console(monkeypatch, config, asked):
    import cherrypy

    from repeater.web.api_endpoints import APIEndpoints

    request = SimpleNamespace(method="POST", params={}, json=asked)
    response = SimpleNamespace(headers={}, status=200)
    monkeypatch.setattr(cherrypy, "request", request, raising=False)
    monkeypatch.setattr(cherrypy, "response", response, raising=False)
    api = APIEndpoints.__new__(APIEndpoints)
    api.config = config
    api.daemon_instance = None
    api.config_manager = MagicMock()
    api.config_manager.update_and_save.return_value = {"saved": True, "live_updated": True}
    return api


def _kiss_node(power=22):
    return {
        "radio_type": "kiss",
        "kiss": {"port": "/dev/ttyACM0"},
        "radio": {"tx_power": power},
        "repeater": {},
        "delays": {},
    }


def test_the_web_console_refuses_a_power_the_chip_refuses(monkeypatch):
    for asked in (28, 23, 30, -10, "lots", 22.5, True):
        config = _kiss_node()
        api = _web_console(monkeypatch, config, {"tx_power": asked})

        answer = api.update_radio_config()

        assert answer["success"] is False, asked
        assert "TX power" in answer["error"]
        assert config["radio"]["tx_power"] == 22
        api.config_manager.update_and_save.assert_not_called()

    answer = _web_console(monkeypatch, _kiss_node(), {"tx_power": 28}).update_radio_config()
    assert "-9 to 22" in answer["error"] and "chip" in answer["error"]


def test_the_web_console_stores_a_power_the_radio_takes(monkeypatch):
    # The whole of what the chip takes, as on the radio's own console: -9 to 22.
    for asked in (22, 10, 0, -9, "17"):
        config = _kiss_node()
        api = _web_console(monkeypatch, config, {"tx_power": asked})

        assert api.update_radio_config()["success"] is True, asked
        assert config["radio"]["tx_power"] == int(asked)
        api.config_manager.update_and_save.assert_called_once()

    # A radio that takes more is given more.
    config = {"radio_type": "modem_tcp", "radio": {"tx_power": 22}, "repeater": {}, "delays": {}}
    assert _web_console(monkeypatch, config, {"tx_power": 28}).update_radio_config()["success"]
    assert config["radio"]["tx_power"] == 28
    config = _kiss_node()
    config["kiss"]["max_tx_power"] = 30
    assert _web_console(monkeypatch, config, {"tx_power": 28}).update_radio_config()["success"]


def test_each_radio_of_a_node_with_several_keeps_its_own_limit(monkeypatch):
    config = {
        "radio_type": "modem_tcp",
        "radio": {"tx_power": 22},
        "radios": [
            {"id": "long", "radio": {"tx_power": 22}},
            {"id": "local", "radio_type": "kiss", "kiss": {"port": "/dev/ttyACM0"}, "radio": {}},
        ],
        "fabric": {"default_radio": "long"},
        "repeater": {},
        "delays": {},
    }
    refused = _web_console(monkeypatch, config, {"radio_id": "local", "tx_power": 28})
    assert refused.update_radio_config()["success"] is False
    assert "tx_power" not in config["radios"][1]["radio"]

    taken = _web_console(monkeypatch, config, {"radio_id": "long", "tx_power": 28})
    assert taken.update_radio_config()["success"] is True
    assert config["radios"][0]["radio"]["tx_power"] == 28


def test_a_power_stored_before_is_not_sent_to_the_radio_while_it_runs(caplog):
    """A node set to 28 before, or restored from an old backup: the modem is handed 22."""
    from repeater.config_manager import ConfigManager

    class Radio:
        def __init__(self):
            self.radio_config = {}
            self.handed = []

        def configure_radio(self, **air):
            self.handed.append(dict(self.radio_config))
            return True

    config = _kiss_node(power=28)
    config["radio"].update(frequency=910525000, bandwidth=62500, spreading_factor=7, coding_rate=5)
    radio = Radio()
    manager = ConfigManager(
        "/nonexistent/config.yaml", config, SimpleNamespace(radio=radio, config=config)
    )

    with caplog.at_level("WARNING"):
        assert manager._apply_live_radio_config() is True

    assert radio.handed and radio.handed[-1]["tx_power"] == 22
    assert radio.radio_config["tx_power"] == 22
    assert "28 dBm" in caplog.text and "22 dBm is applied" in caplog.text
    # What the operator wrote stays as written: the next start says the same.
    assert config["radio"]["tx_power"] == 28
