"""A new or changed password must fit in the 15 bytes MeshCore carries by radio.

Firmware keeps a password in ``char[16]`` and a client sends at most 15 bytes:
a longer one would look stronger than it is. The web console refuses it when it
is set, with openHop's own wording (their pull request 659). A long password
already in the configuration is kept: by radio it is its first 15 bytes
(tests/test_radio_password_is_its_first_15_bytes.py), and the journal says so.
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import cherrypy
import pytest
import yaml

from repeater.handler_helpers import login as login_module
from repeater.passwords import PASSWORD_MAX_BYTES, password_matches, validate_password
from repeater.web.auth_endpoints import AuthEndpoints
from tests.test_auth_endpoints import _jwt_handler, _token_mgr, cp_ctx  # noqa: F401
from tests.test_setup_authorization_hardening import api_env, make_config  # noqa: F401

FIFTEEN = "exactly-15bytes"
SIXTEEN = "exactly-16-bytes"
TOO_LONG = "must fit within 15 UTF-8 bytes and contain no NUL; previous settings remain active"


def test_the_limit_is_15_bytes_not_15_characters():
    assert PASSWORD_MAX_BYTES == 15 and len(FIFTEEN) == 15 and len(SIXTEEN) == 16
    validate_password(FIFTEEN)
    validate_password("")
    validate_password(None)
    with pytest.raises(ValueError):
        validate_password(SIXTEEN)
    with pytest.raises(ValueError):
        validate_password("é" * 8)  # 8 characters, 16 bytes
    validate_password("é" * 7 + "a")  # 8 characters, 15 bytes
    with pytest.raises(ValueError):
        validate_password("with\0nul")
    with pytest.raises(ValueError):
        validate_password(12345678)


def _wizard(api, path, password):
    # A node still to set up: the published default password, in memory and on disk.
    api.config.update(make_config(password="admin123"))
    path.write_text(yaml.safe_dump(api.config))
    cherrypy.request.json = {
        "node_name": "mesh-repeater-01",
        "hardware_key": "kiss",
        "admin_password": password,
        "radio_preset": {"frequency": 869.618, "bandwidth": 62.5},
    }
    return api.setup_wizard()


def test_the_setup_wizard_refuses_a_longer_admin_password(api_env):  # noqa: F811
    api, path = api_env
    result = _wizard(api, path, SIXTEEN)

    assert result == {"success": False, "error": "Admin password " + TOO_LONG}
    assert yaml.safe_load(path.read_text())["repeater"]["security"]["admin_password"] == "admin123"


def test_the_setup_wizard_takes_a_password_of_15_bytes(api_env):  # noqa: F811
    api, path = api_env
    assert _wizard(api, path, FIFTEEN)["success"] is True
    # openHop: a node set up by the wizard keeps its passwords hashed (Argon2id).
    stored = yaml.safe_load(path.read_text())["repeater"]["security"]["admin_password"]
    assert password_matches(FIFTEEN, stored) and not password_matches(SIXTEEN, stored)


def _change_password(cp_ctx, new_password):  # noqa: F811
    config = {"repeater": {"security": {"admin_password": "the-old-one"}}}
    manager = SimpleNamespace(save_to_file=MagicMock(return_value=True))
    auth = AuthEndpoints(
        config=config,
        jwt_handler=_jwt_handler(ok=True),
        token_manager=_token_mgr(),
        config_manager=manager,
    )
    body = json.dumps({"current_password": "the-old-one", "new_password": new_password})
    _req, _resp, cfg = cp_ctx(
        method="POST", headers={"Authorization": "Bearer ok"}, body=body.encode()
    )
    cfg["jwt_handler"] = _jwt_handler(ok=True)
    cfg["token_manager"] = _token_mgr()
    return json.loads(auth.change_password().decode()), config, manager


def test_changing_the_admin_password_refuses_a_longer_one(cp_ctx):  # noqa: F811
    out, config, manager = _change_password(cp_ctx, SIXTEEN)

    assert out == {"success": False, "error": "Password " + TOO_LONG}
    assert cherrypy.response.status == 400
    assert config["repeater"]["security"]["admin_password"] == "the-old-one"
    manager.save_to_file.assert_not_called()


def test_changing_the_admin_password_refuses_15_characters_of_16_bytes(cp_ctx):  # noqa: F811
    out, config, _manager = _change_password(cp_ctx, "motdepasse-été!")  # 15 characters, 17 bytes
    assert out["success"] is False and out["error"] == "Password " + TOO_LONG
    assert config["repeater"]["security"]["admin_password"] == "the-old-one"


def test_a_kept_long_password_is_named_in_the_journal_without_its_value(caplog):
    with caplog.at_level(logging.WARNING, logger="LoginHelper"):
        login_module._warn_of_long_passwords(
            "Room One", admin="a-long-admin-password-kept", guest=FIFTEEN
        )

    assert len(caplog.records) == 1
    said = caplog.records[0].getMessage()
    assert "admin password of 'Room One'" in said and "first 15 bytes" in said
    assert "a-long-admin-password-kept" not in said


ROOM_ERROR = "Room password " + TOO_LONG


def _room_api(api_env, settings):  # noqa: F811
    api, path = api_env
    room = {"name": "Room One", "identity_key": "ab" * 32, "settings": dict(settings)}
    api.config["identities"] = {"room_servers": [room]}
    path.write_text(yaml.safe_dump(api.config))
    return api


@pytest.mark.parametrize("field", ["admin_password", "guest_password"])
def test_a_new_room_refuses_a_longer_password(api_env, field):  # noqa: F811
    api, _path = api_env
    cherrypy.request.json = {"name": "x", "type": "room_server", "settings": {field: SIXTEEN}}
    assert api.create_identity() == {"success": False, "error": ROOM_ERROR}


@pytest.mark.parametrize("field", ["admin_password", "guest_password"])
def test_changing_a_room_password_refuses_a_longer_one(api_env, field):  # noqa: F811
    api = _room_api(api_env, {"admin_password": "room-admin", "guest_password": "room-guest"})
    cherrypy.request.method = "PUT"
    cherrypy.request.json = {
        "name": "Room One",
        "type": "room_server",
        "settings": {field: SIXTEEN},
    }

    assert api.update_identity() == {"success": False, "error": ROOM_ERROR}
    assert api.config["identities"]["room_servers"][0]["settings"][field].startswith("room-")


def test_a_long_room_password_already_there_does_not_block_other_changes(api_env):  # noqa: F811
    kept = "a-long-admin-password-kept"
    api = _room_api(api_env, {"admin_password": kept, "guest_password": "room-guest"})
    cherrypy.request.method = "PUT"
    # The console sends the whole form back: the long password, unchanged, with the new guest one.
    cherrypy.request.json = {
        "name": "Room One",
        "type": "room_server",
        "settings": {"admin_password": kept, "guest_password": "new-guest"},
    }

    result = api.update_identity()

    assert result.get("error") != ROOM_ERROR
    assert api.config["identities"]["room_servers"][0]["settings"]["admin_password"] == kept


# --- the node's command line, by radio or from the console's terminal ------------------
# openHop's rule and sentence (their pull request 659): a new password of more than 15
# bytes is refused there too, and what was set before stays. The node used to keep the
# whole value, which is how a password longer than the radio carries could end up stored.

REFUSED = (
    "Error: password must fit within 15 UTF-8 bytes and contain no NUL; "
    "previous settings remain active"
)


def _command_line():
    from tests.test_handler_helpers_mesh_cli import _base_config, _cfg_mgr

    from repeater.handler_helpers.mesh_cli import MeshCLI

    cfg = _base_config()
    return MeshCLI("/tmp/cfg.yaml", cfg, _cfg_mgr(save_ok=True)), cfg


def test_the_password_command_refuses_16_bytes_and_takes_15():
    cli, cfg = _command_line()
    assert cli._cmd_password("password " + FIFTEEN) == "password now: " + FIFTEEN
    assert cli._cmd_password("password " + SIXTEEN) == REFUSED
    assert cfg["repeater"]["security"]["admin_password"] == FIFTEEN


def test_set_guest_password_refuses_16_bytes_and_keeps_the_one_before():
    cli, cfg = _command_line()
    assert cli._cmd_set("guest.password " + FIFTEEN) == "OK"
    assert cli._cmd_set("guest.password " + SIXTEEN) == REFUSED
    assert cli._cmd_set("guest.password " + "é" * 8) == REFUSED  # 8 letters, 16 bytes
    assert cli._cmd_get("guest.password") == "> " + FIFTEEN
    assert cfg["repeater"]["security"]["guest_password"] == FIFTEEN


def test_set_ro_password_refuses_16_bytes():
    cli, cfg = _command_line()
    assert cli._cmd_set("ro.password " + SIXTEEN) == REFUSED
    assert not cfg["repeater"]["security"].get("ro_password")
    assert cli._cmd_set("ro.password") == "OK"  # blank still clears it
