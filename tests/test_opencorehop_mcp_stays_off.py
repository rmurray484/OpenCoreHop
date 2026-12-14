"""OpenCoreHop: the MCP listener that came with openHop is off until the operator turns it on.

openHop's own tests prove that a disabled or absent ``mcp`` section imports no SDK,
opens no socket and writes no state (test_mcp_disabled.py, test_mcp_packaging.py).
These are about what OpenCoreHop ships and installs.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import yaml

from repeater.mcp import OptionalMCPService
from repeater.mcp.config import parse_settings
from repeater.mcp.defaults import mcp_defaults, sync_missing_mcp_defaults

ROOT = Path(__file__).resolve().parents[1]


def test_the_shipped_configuration_leaves_mcp_off():
    example = yaml.safe_load((ROOT / "config.yaml.example").read_text(encoding="utf-8"))
    assert example["mcp"]["enabled"] is False
    assert parse_settings(example).enabled is False


def test_a_node_that_never_heard_of_mcp_stays_off_after_the_upgrade(tmp_path):
    # What a node installed before this version has: no mcp section at all.
    path = tmp_path / "config.yaml"
    before = {"repeater": {"node_name": "NODE01"}, "http": {"port": 8000}}
    path.write_text(yaml.safe_dump(before), encoding="utf-8")
    config = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert parse_settings(config).enabled is False
    assert mcp_defaults()["enabled"] is False
    # The first start writes the missing defaults: they must not turn it on.
    sync_missing_mcp_defaults(str(path), config)
    after = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert after["repeater"] == before["repeater"]
    assert (after.get("mcp") or {}).get("enabled", False) is False
    assert parse_settings(after).enabled is False


def test_the_service_does_not_start_without_being_asked():
    for config in ({}, {"mcp": {}}, {"mcp": {"enabled": False}}, {"mcp": None}):
        service = OptionalMCPService(SimpleNamespace(config=config))
        asyncio.run(service.start())
        assert service.service is None, config
        assert service.health()["state"] in ("disabled", "failed"), config
        assert service.health(details=True)["enabled"] is False, config


def test_only_a_true_boolean_turns_it_on():
    # "yes", 1 or "true" in the file must not be read as the operator's consent.
    for value in ("true", "yes", 1, "on"):
        service = OptionalMCPService(SimpleNamespace(config={"mcp": {"enabled": value}}))
        asyncio.run(service.start())
        assert service.service is None, value
        assert service.health(details=True)["enabled"] is False, value


def test_the_install_does_not_bring_the_mcp_sdk_unasked():
    script = (ROOT / "manage.sh").read_text(encoding="utf-8")
    assert '"${OPENHOP_INSTALL_MCP:-0}" == "1"' in script
    assert "[hardware,mcp] @ git+" not in script  # the two upgrade helpers ask for [hardware]
