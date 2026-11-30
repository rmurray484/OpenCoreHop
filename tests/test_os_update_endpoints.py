"""Operating system updates (OpenCoreHop): helper output parsing and task state."""

import os
import stat
import time

from repeater.web import os_update_endpoints as osu


def _fake_helper(tmp_path, body):
    path = tmp_path / "helper.sh"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _wait_idle(state, seconds=10):
    end = time.time() + seconds
    while time.time() < end and state.state != "idle":
        time.sleep(0.05)
    assert state.state == "idle"


def test_parse_helper_lines():
    pkgs = []
    assert osu.parse_helper_line("PKG\tbash\t5.2.15-2\t5.2.37-2\n", pkgs) is None
    assert pkgs == [{"name": "bash", "installed": "5.2.15-2", "candidate": "5.2.37-2"}]
    assert osu.parse_helper_line("REBOOT\tyes\n", pkgs) == ("reboot", True)
    assert osu.parse_helper_line("REBOOT\tno\n", pkgs) == ("reboot", False)
    assert osu.parse_helper_line("ERROR\tno Internet\n", pkgs) == ("error", "no Internet")
    assert osu.parse_helper_line("Get:1 http://deb.debian.org stable InRelease\n", pkgs) is None


def test_check_lists_packages_and_reboot(tmp_path, monkeypatch):
    helper = _fake_helper(
        tmp_path,
        'echo "Reading package lists..."\n'
        'printf "PKG\\tbash\\t1\\t2\\nPKG\\tlibc6\\t3\\t4\\nREBOOT\\tyes\\nDONE\\tcheck\\n"\n',
    )
    monkeypatch.setattr(osu, "_command", lambda action: [helper, action])
    state = osu._OsUpdateState()
    monkeypatch.setattr(osu, "_state", state)
    assert osu._start("check", "checking", 30) is True
    _wait_idle(state)
    snap = state.snapshot()
    assert snap["pending"] == 2 and snap["reboot_required"] is True
    assert snap["error"] is None and snap["last_check"] is not None
    assert "Reading package lists..." in snap["log"]
    assert not any(line.startswith("PKG") for line in snap["log"])


def test_only_one_task_at_a_time(tmp_path, monkeypatch):
    helper = _fake_helper(tmp_path, "sleep 1\nprintf 'REBOOT\\tno\\nDONE\\tcheck\\n'\n")
    monkeypatch.setattr(osu, "_command", lambda action: [helper, action])
    state = osu._OsUpdateState()
    monkeypatch.setattr(osu, "_state", state)
    assert osu._start("check", "checking", 30) is True
    assert osu._start("install", "installing", 30) is False
    _wait_idle(state)


def test_failed_run_keeps_previous_list_and_reports(tmp_path, monkeypatch):
    helper = _fake_helper(tmp_path, "printf 'ERROR\\tno Internet\\n'\nexit 4\n")
    monkeypatch.setattr(osu, "_command", lambda action: [helper, action])
    state = osu._OsUpdateState()
    state.packages = [{"name": "bash", "installed": "1", "candidate": "2"}]
    monkeypatch.setattr(osu, "_state", state)
    assert osu._start("check", "checking", 30) is True
    _wait_idle(state)
    snap = state.snapshot()
    assert snap["error"] == "no Internet"
    assert snap["pending"] == 1 and snap["last_check"] is None


def test_missing_helper_is_reported_as_not_installed(monkeypatch):
    monkeypatch.setattr(osu, "HELPER", "/nonexistent/opencorehop-os-update")
    monkeypatch.setattr(osu, "is_buildroot", lambda: False)
    assert osu.helper_available() is False
    assert "not installed" in osu.unavailable_reason()


def test_command_uses_sudo_only_when_not_root(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert osu._command("check") == [osu.SUDO, "-n", osu.HELPER, "check"]
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert osu._command("check") == [osu.HELPER, "check"]
