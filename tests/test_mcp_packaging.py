"""Optional MCP distribution contract; never start installers or a real radio."""

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from setuptools.config.pyprojecttoml import read_configuration

ROOT = Path(__file__).resolve().parents[1]


def manifest():
    return read_configuration(str(ROOT / "pyproject.toml"), expand=False)


def test_optional_mcp_extra_is_explicit_and_base_remains_sdk_free():
    project = manifest()["project"]
    assert project["requires-python"] == ">=3.10"
    assert project["optional-dependencies"].get("mcp") == ["mcp==2.3.0", "uvicorn==0.54.0"]
    assert not any(
        re.match(r"(?:mcp|uvicorn|fastmcp)(?:\[|[=<>!~ @])", dep.lower())
        for dep in project["dependencies"]
    )


# OpenCoreHop: the native install leaves the MCP SDK out unless asked for it
# (openHop: installed unless OPENHOP_INSTALL_MCP=0).
@pytest.mark.parametrize("switch,extras", [(None, ""), ("0", ""), ("1", "hardware,mcp")])
@pytest.mark.parametrize("source", ["/private/checkout", "git+https://example.test/repo.git@dev"])
def test_native_requirement_builder_leaves_mcp_out_by_default(switch, extras, source):
    script = (ROOT / "manage.sh").read_text()
    functions = re.findall(r"^build_package_requirement\(\) \{\n.*?^\}", script, re.M | re.S)
    assert len(functions) == 1
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONPATH", "OPENHOP_INSTALL_MCP"}
    }
    if switch is not None:
        environment["OPENHOP_INSTALL_MCP"] = switch
    result = subprocess.run(
        [
            "bash",
            "-euc",
            "PACKAGE_DIST_NAME=openhop_repeater\n"
            + functions[0]
            + '\nbuild_package_requirement "$1"',
            "probe",
            source,
        ],
        capture_output=True,
        text=True,
        env=environment,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    suffix = f"[{extras}]" if extras else ""
    expected = (
        f"openhop_repeater{suffix} @ {source}" if source.startswith("git+") else f"{source}{suffix}"
    )
    assert result.stdout.strip() == expected


@pytest.mark.parametrize(
    "switch,expected", [(None, ".[rrd,mcp]"), ("0", ".[rrd]"), ("1", ".[rrd,mcp]")]
)
def test_docker_install_includes_mcp_by_default_with_sdk_free_variant(switch, expected):
    dockerfile = (ROOT / "dockerfile").read_text()
    assert "ARG INSTALL_MCP=1" in dockerfile
    steps = re.findall(r"^RUN ((?:[^\n]*\\\n)*[^\n]*)", dockerfile, re.M)
    install = [step for step in steps if "pip install --no-cache-dir" in step]
    assert len(install) == 1
    # Execute the actual shell block with only pip replaced; no Docker/host install.
    probe = 'pip() { printf "%s\\n" "$@"; }; export -f pip;\n' + install[0]
    result = subprocess.run(
        ["bash", "-euc", probe],
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], "INSTALL_MCP": "1" if switch is None else switch},
        timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["install", "--no-cache-dir", expected]


def test_docker_exposes_webui_and_optional_mcp_tcp_ports():
    from repeater.mcp.config import MCPSettings

    dockerfile = (ROOT / "dockerfile").read_text()
    exposed = {
        port.removesuffix("/tcp")
        for instruction in re.findall(r"^EXPOSE (.*)$", dockerfile, re.M)
        for port in instruction.split()
    }
    assert {"8000", str(MCPSettings().port)} <= exposed


def test_updater_and_both_helper_templates_bring_no_mcp_sdk_unasked():
    # OpenCoreHop: an upgrade never brings the MCP SDK to a node that does not have
    # it. The helper templates ask for [hardware], and the console's updater adds
    # the mcp extra only where the SDK is already installed. (openHop asks for
    # [hardware,mcp] in all three.)
    # Inspect requirement expressions only: never run a root installer.
    helpers = re.findall(
        r"<<'UPGRADEEOF'\n(.*?)\nUPGRADEEOF", (ROOT / "manage.sh").read_text(), re.S
    )
    assert len(helpers) == 2
    for helper in helpers:
        requirements = re.findall(r'"(openhop_repeater\[[^\]]+\] @ git\+[^"\n]+)"', helper)
        assert len(requirements) == 1
        assert requirements[0].startswith("openhop_repeater[hardware] @ git+https://github.com/")
    updater = (ROOT / "repeater/web/update_endpoints.py").read_text()
    tree = ast.parse(updater)
    selections = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "install_spec" for target in node.targets
        )
    ]
    assert len(selections) == 1
    assert isinstance(selections[0], ast.JoinedStr)
    assert 'extras = "hardware,mcp" if _mcp_sdk_installed() else "hardware"' in updater
    assert "openhop_repeater[{extras}] @ git+https://github.com/" in updater


def test_disabled_cold_import_and_service_start_without_optional_sdk(tmp_path):
    probe = """
import asyncio, importlib.abc, pathlib, sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
class RejectOptional(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'mcp', 'uvicorn', 'starlette'}:
            raise AssertionError('optional SDK imported while disabled')
sys.meta_path.insert(0, RejectOptional())
import repeater.main
import repeater.web.api_endpoints
from repeater.mcp import OptionalMCPService
async def check():
    service = OptionalMCPService(SimpleNamespace(config={'mcp': {'enabled': False}}))
    await service.start()
    assert service.health() == {'state': 'disabled', 'reason': 'disabled'}
    await service.stop()
asyncio.run(check())
assert not list(pathlib.Path('.').iterdir())
"""
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, "-B", "-c", probe, str(ROOT)],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_ci_installs_selected_sdk_and_retains_a_no_extra_lane():
    workflow = yaml.safe_load((ROOT / ".github/workflows/pr-checks.yml").read_text())
    for job in ("pre-commit", "python-310"):
        runs = "\n".join(step.get("run", "") for step in workflow["jobs"][job]["steps"])
        assert ".[dev,mcp]" in runs
        assert "test_mcp_dependency_contract.py" in runs
    disabled = workflow["jobs"]["mcp-disabled"]
    runs = "\n".join(step.get("run", "") for step in disabled["steps"])
    assert ".[dev]" in runs and ".[dev,mcp]" not in runs
    assert "find_spec" in runs and "test_mcp_disabled.py" in runs
    assert "test_mcp_config.py" in runs


def test_ci_wheel_resources_are_checked_outside_the_source_checkout():
    workflow = yaml.safe_load((ROOT / ".github/workflows/pr-checks.yml").read_text())
    checks = [
        step["run"]
        for step in workflow["jobs"]["package-smoke"]["steps"]
        if step.get("name") == "Verify installed package"
    ]
    assert len(checks) == 1
    assert checks[0].lstrip().startswith('cd "$RUNNER_TEMP"')
    assert "mcp/templates/consent.html" not in checks[0]
    assert "mcp/grants.py" not in checks[0]


def test_docker_source_is_writable_for_unprivileged_scm_version_generation():
    dockerfile = (ROOT / "dockerfile").read_text()
    assert "COPY --chown=${USER}:${GROUP} repeater ./repeater" in dockerfile


def test_default_compose_publishes_the_manually_enabled_mcp_listener():
    from repeater.mcp.config import MCPSettings

    defaults = MCPSettings()
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    ports = compose["services"]["openhop-repeater"]["ports"]
    assert f"{defaults.port}:{defaults.port}" in ports
    # Publishing the socket must not opt the application into MCP.
    assert defaults.enabled is False
