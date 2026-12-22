"""config.yaml holds private keys: what is written to it and who can read it (OpenCoreHop)."""

import base64
import os
import stat

import yaml

from repeater.config import config_for_disk, private_config_mode, save_config
from repeater.config_manager import ConfigManager

KEY = bytes(range(32))


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def _key_file(tmp_path, key=KEY):
    """An identity file as the loader reads it, holding ``key``."""
    path = tmp_path / "identity.key"
    path.write_bytes(base64.b64encode(key))
    return str(path)


def test_the_key_of_an_identity_file_is_not_written_back(tmp_path):
    config = {
        "repeater": {"identity_file": _key_file(tmp_path), "identity_key": KEY, "mode": "forward"}
    }
    written = config_for_disk(config)
    assert "identity_key" not in written["repeater"]
    assert written["repeater"]["mode"] == "forward"
    assert config["repeater"]["identity_key"] == KEY  # the running config keeps it


def test_a_key_the_identity_file_does_not_hold_stays_in_the_config(tmp_path):
    # openHop's rule, taken with the merge: config.yaml may be the only copy.
    for identity_file in ("/x/no-such-file", _key_file(tmp_path, bytes(32))):
        config = {"repeater": {"identity_file": identity_file, "identity_key": KEY}}
        assert config_for_disk(config)["repeater"]["identity_key"] == KEY
        assert config["repeater"]["identity_key"] == KEY


def test_a_key_kept_in_the_config_stays_there():
    for identity_file in (None, ""):
        config = {"repeater": {"identity_file": identity_file, "identity_key": KEY}}
        assert config_for_disk(config) is config
    assert config_for_disk({"repeater": {"identity_key": KEY}})["repeater"]["identity_key"] == KEY


def test_mode_new_files_are_owner_only_and_others_lose_access():
    assert private_config_mode(None) == 0o600
    assert private_config_mode(0o644) == 0o640
    assert private_config_mode(0o640) == 0o640
    assert private_config_mode(0o600) == 0o600
    assert private_config_mode(0o400) == 0o600


def test_save_config_closes_the_file_and_its_backup(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("repeater: {}\n")
    os.chmod(path, 0o644)
    assert save_config({"repeater": {"identity_key": KEY}}, str(path))
    assert _mode(path) == 0o640
    assert _mode(tmp_path / "config.yaml.backup") == 0o640
    assert yaml.safe_load(path.read_text())["repeater"]["identity_key"] == KEY


def test_save_config_creates_a_new_file_owner_only(tmp_path):
    path = tmp_path / "config.yaml"
    config = {"repeater": {"identity_file": _key_file(tmp_path), "identity_key": KEY}}
    assert save_config(config, str(path))
    assert _mode(path) == 0o600
    assert "identity_key" not in yaml.safe_load(path.read_text())["repeater"]


def test_the_dashboard_save_does_the_same(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("repeater: {}\n")
    os.chmod(path, 0o644)
    manager = ConfigManager.__new__(ConfigManager)
    manager.config_path = str(path)
    config = {"repeater": {"identity_file": _key_file(tmp_path), "identity_key": KEY}}
    manager.config = config  # where openHop's password diagnostics are kept
    assert manager._persist_config(config, normalize_modem=False)
    assert _mode(path) == 0o640
    assert "identity_key" not in yaml.safe_load(path.read_text())["repeater"]
    # _persist_config is handed a private candidate (save_to_file copies the running
    # configuration first): the key stays in the node's memory.
