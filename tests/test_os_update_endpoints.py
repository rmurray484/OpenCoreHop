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


APT_LIST = """Listing...
libc6/stable 2.41-12+deb13u5 arm64 [upgradable from: 2.41-12+deb13u4]
rpi-eeprom/stable 28.39-1 all [upgradable from: 28.38-1]
N: There is 1 additional version. Please use the '-a' switch to see it
"""


def test_the_lists_on_disk_are_read_without_the_helper():
    assert osu.parse_apt_list(APT_LIST) == [
        {"name": "libc6", "installed": "2.41-12+deb13u4", "candidate": "2.41-12+deb13u5"},
        {"name": "rpi-eeprom", "installed": "28.38-1", "candidate": "28.39-1"},
    ]
    assert osu.parse_apt_list("Listing...\n") == []


def test_a_peek_fills_the_summary_and_is_not_repeated_too_soon():
    state = osu._OsUpdateState()
    assert state.summary()["known"] is False
    now = time.time()
    assert state.peek_due(now) is True
    assert state.peek_due(now) is False  # one at a time
    state.peeked([{"name": "libc6", "installed": "1", "candidate": "2"}], True)
    summary = state.summary()
    assert (summary["pending"], summary["reboot_required"], summary["known"]) == (1, True, True)
    assert state.peek_due(now + 60) is False
    assert state.peek_due(now + osu.PEEK_INTERVAL_S + 60) is True


def test_a_peek_that_failed_keeps_what_was_known_and_is_tried_again():
    state = osu._OsUpdateState()
    state.peek_due(time.time())
    state.peeked([{"name": "a", "installed": "1", "candidate": "2"}], False)
    state.last_peek -= osu.PEEK_INTERVAL_S + 1
    assert state.peek_due(time.time()) is True
    state.peeked(None, False)
    assert state.summary()["pending"] == 1
    assert state.peeking is False


def test_a_peek_never_overwrites_a_running_check_or_install():
    state = osu._OsUpdateState()
    state.peek_due(time.time())
    assert state.begin("installing") is True
    state.peeked([{"name": "old", "installed": "1", "candidate": "2"}], False)
    assert state.packages == []
    assert state.peek_due(time.time()) is False  # not while the helper works


def test_the_sudo_audit_remark_is_not_shown_to_the_operator(tmp_path, monkeypatch):
    helper = _fake_helper(
        tmp_path,
        'echo "sudo: unable to send audit message: Operation not permitted"\n'
        'echo "Reading package lists..."\n'
        'printf "REBOOT\\tno\\nDONE\\tcheck\\n"\n',
    )
    monkeypatch.setattr(osu, "_command", lambda action: [helper, action])
    monkeypatch.setattr(osu, "_state", osu._OsUpdateState())
    assert osu._start("check", "checking", 30)
    _wait_idle(osu._state)
    log = osu._state.snapshot()["log"]
    assert "Reading package lists..." in log
    assert not any("audit message" in line for line in log)
    assert osu.is_noise("sudo: unable to send audit message: Operation not permitted\n")
    assert not osu.is_noise("E: Unable to fetch some archives\n")
