"""Flashing the KISS modem in service (OpenCoreHop): catalogue, safety checks, job flow."""

import hashlib
import json
import os
import stat
from types import SimpleNamespace

import pytest

from repeater import kiss_flash as kf
from repeater.web import kiss_modem_endpoints as km

IMAGE = b"\xe9" + bytes(4095)
_load_catalogue = kf.load_catalogue  # the fixture below replaces the module attribute


def _catalogue(tmp_path, **override):
    (tmp_path / "builds").mkdir(exist_ok=True)
    (tmp_path / "builds" / "v3-b1.bin").write_bytes(IMAGE)
    entry = {
        "board": "Heltec V3",
        "chip": "esp32s3",
        "kiss_version": 2,
        "build": 1,
        "file": "builds/v3-b1.bin",
        "offset": "0x10000",
        "sha256": hashlib.sha256(IMAGE).hexdigest(),
    }
    entry.update(override)
    (tmp_path / "builds.json").write_text(json.dumps({"format": 1, "builds": [entry]}))
    return _load_catalogue(tmp_path)


class _Radio:
    def __init__(self, connect_results=(True,)):
        self.port = "/dev/ttyUSB0"
        self.events = []
        self._connect = list(connect_results)

    def disconnect(self):
        self.events.append("disconnect")

    def connect(self):
        self.events.append("connect")
        return self._connect.pop(0) if self._connect else True


def _runner(codes=(0, 0), fill=None):
    calls = []

    def run(command, timeout, state):
        calls.append(command)
        if "read_flash" in command and fill is not None:
            with open(command[-1], "wb") as handle:
                handle.write(fill)
        return codes[len(calls) - 1] if len(calls) <= len(codes) else 0

    run.calls = calls
    return run


def _speed(command):
    return int(command[command.index("--baud") + 1])


def _link(reads_from=460800, writes_from=460800, fill=None):
    """A serial link that only holds some speeds: faster ones fail, as esptool reports it."""
    calls, timeouts = [], []

    def run(command, timeout, state):
        calls.append(command)
        timeouts.append(timeout)
        if "read_flash" in command:
            if _speed(command) > reads_from:
                return 2
            with open(command[-1], "wb") as handle:
                handle.write(fill)
            return 0
        if "write_flash" in command:
            return 2 if _speed(command) > writes_from else 0
        return 0

    run.calls, run.timeouts = calls, timeouts
    return run


def test_shipped_catalogue_matches_its_images():
    builds = kf.load_catalogue()
    assert builds, "the program ships at least one KISS build"
    for build in builds:
        assert kf.sha256_file(build["path"]) == build["sha256"]
        assert build["size"] == build["path"].stat().st_size
        assert build["offset"] == 0x10000


def test_catalogue_skips_bad_entries(tmp_path):
    assert len(_catalogue(tmp_path)) == 1
    assert _catalogue(tmp_path, file="builds/absent.bin") == []
    assert _catalogue(tmp_path, file="../outside.bin") == []
    assert _catalogue(tmp_path, build=0) == []
    assert _catalogue(tmp_path, offset="0x0") == []  # would overwrite the bootloader
    assert _catalogue(tmp_path, offset="soon") == []
    (tmp_path / "builds.json").write_text("not json")
    assert kf.load_catalogue(tmp_path) == []


def test_builds_only_for_the_exact_board(tmp_path):
    catalogue = _catalogue(tmp_path)
    assert [b["build"] for b in kf.builds_for_board("heltec v3 ", catalogue)] == [1]
    assert kf.builds_for_board("Heltec V4", catalogue) == []
    assert kf.builds_for_board(None, catalogue) == []
    assert "path" not in kf.public_build(catalogue[0])


def test_flash_releases_port_backs_up_writes_and_reconnects(tmp_path):
    build = _catalogue(tmp_path)[0]
    radio, state = _Radio(), kf.FlashState()
    runner = _runner(fill=bytes(0x10000 + len(IMAGE)))
    backups = tmp_path / "backups"
    assert state.begin()
    kf.run_flash(
        radio,
        build,
        ["esptool"],
        state,
        backup_dir=backups,
        read_build=lambda r: 1,
        runner=runner,
        pause=lambda s: None,
    )
    assert radio.events == ["disconnect", "connect"]
    read, write = runner.calls
    assert read[:7] == [
        "esptool",
        "--chip",
        "esp32s3",
        "--port",
        "/dev/ttyUSB0",
        "--baud",
        "460800",
    ]
    assert read[7:10] == ["read_flash", "0", "ALL"]
    assert write[7:] == ["write_flash", "0x10000", str(build["path"])]
    saved = list(backups.glob("modem-*.bin"))
    assert len(saved) == 1
    assert stat.S_IMODE(saved[0].stat().st_mode) == 0o600
    assert stat.S_IMODE(backups.stat().st_mode) == 0o700
    snap = state.snapshot()
    assert snap["state"] == "idle" and snap["error"] is None
    assert snap["last_result"]["running_build"] == 1
    assert snap["last_result"]["backup"] == str(saved[0])


def test_failed_backup_writes_nothing_and_reconnects(tmp_path):
    build = _catalogue(tmp_path)[0]
    radio, state = _Radio(), kf.FlashState()
    runner = _runner(codes=(2, 2, 2))
    state.begin()
    kf.run_flash(
        radio,
        build,
        ["esptool"],
        state,
        backup_dir=tmp_path / "b",
        runner=runner,
        pause=lambda s: None,
    )
    assert not any("write_flash" in call for call in runner.calls)
    # Every speed was tried for the backup, fastest first, before giving up.
    assert [_speed(call) for call in runner.calls[:3]] == [460800, 230400, 115200]
    assert all("read_flash" in call for call in runner.calls[:3])
    # esptool leaves the board in its programming mode after an error: it is woken up,
    # by a command that writes nothing, before the service talks to it again.
    assert len(runner.calls) == 4
    assert runner.calls[3][-3:] == ["--after", "hard_reset", "read_mac"]
    assert _speed(runner.calls[3]) == 115200
    assert radio.events == ["disconnect", "connect"]
    assert "backup failed" in state.snapshot()["error"]
    assert list((tmp_path / "b").glob("*.bin")) == []


def test_truncated_backup_counts_as_failed(tmp_path):
    build = _catalogue(tmp_path)[0]
    radio, state = _Radio(), kf.FlashState()
    runner = _runner(fill=b"short")
    state.begin()
    kf.run_flash(
        radio,
        build,
        ["esptool"],
        state,
        backup_dir=tmp_path / "b",
        runner=runner,
        pause=lambda s: None,
    )
    assert not any("write_flash" in call for call in runner.calls)
    assert runner.calls[-1][-1] == "read_mac"
    assert "backup failed" in state.snapshot()["error"]


def test_corrupt_image_never_touches_the_port(tmp_path):
    build = _catalogue(tmp_path)[0]
    build["path"].write_bytes(b"tampered")
    radio, state = _Radio(), kf.FlashState()
    runner = _runner()
    state.begin()
    kf.run_flash(radio, build, ["esptool"], state, runner=runner, pause=lambda s: None)
    assert radio.events == [] and runner.calls == []
    assert "SHA-256" in state.snapshot()["error"]
    assert state.snapshot()["state"] == "idle"


def test_write_failure_is_reported_and_link_restored(tmp_path):
    build = _catalogue(tmp_path)[0]
    radio, state = _Radio(), kf.FlashState()
    state.begin()
    runner = _runner(codes=(1, 1, 1))
    kf.run_flash(radio, build, ["esptool"], state, runner=runner, pause=lambda s: None)
    assert radio.events == ["disconnect", "connect"]
    assert "status 1" in state.snapshot()["error"]
    assert [_speed(call) for call in runner.calls[:3]] == [460800, 230400, 115200]
    assert all("write_flash" in call for call in runner.calls[:3])
    assert len(runner.calls) == 4
    assert runner.calls[-1][-3:] == ["--after", "hard_reset", "read_mac"]


def test_a_board_that_cannot_be_read_fast_is_saved_slower(tmp_path):
    # Seen on a Mac with a Heltec V3: "Corrupt data" at 460800, a clean read at 230400.
    # Without the slower try the only way through was to give up the backup.
    build = _catalogue(tmp_path)[0]
    radio, state = _Radio(), kf.FlashState()
    runner = _link(reads_from=230400, fill=bytes(0x10000 + len(IMAGE)))
    backups = tmp_path / "backups"
    state.begin()
    kf.run_flash(
        radio,
        build,
        ["esptool"],
        state,
        backup_dir=backups,
        read_build=lambda r: 1,
        runner=runner,
        pause=lambda s: None,
    )
    assert [("read_flash" in call, _speed(call)) for call in runner.calls] == [
        (True, 460800),
        (True, 230400),
        (False, 230400),  # the write does not go back to a speed that just failed
    ]
    assert "write_flash" in runner.calls[2]
    snap = state.snapshot()
    assert snap["error"] is None
    assert snap["last_result"]["running_build"] == 1
    saved = list(backups.glob("modem-*.bin"))
    assert len(saved) == 1 and saved[0].stat().st_size == 0x10000 + len(IMAGE)
    assert stat.S_IMODE(saved[0].stat().st_mode) == 0o600
    assert any(
        "could not be read at 460800 baud" in line and "230400" in line for line in snap["log"]
    )
    # The operator is told how much longer the slower read is.
    assert any("about 2 times as long as usual" in line for line in snap["log"])


def test_a_write_that_fails_is_done_again_slower(tmp_path):
    # A write that stops half way leaves the board without a program: the same thing a
    # person would do next is done at once, rather than leaving the modem dead.
    build = _catalogue(tmp_path)[0]
    radio, state = _Radio(), kf.FlashState()
    runner = _link(writes_from=115200)
    state.begin()
    kf.run_flash(
        radio,
        build,
        ["esptool"],
        state,
        read_build=lambda r: 1,
        runner=runner,
        pause=lambda s: None,
    )
    assert [_speed(call) for call in runner.calls] == [460800, 230400, 115200]
    # No wake-up call at the end: the last write succeeded.
    assert all("write_flash" in call for call in runner.calls)
    snap = state.snapshot()
    assert snap["error"] is None and snap["last_result"]["running_build"] == 1
    assert sum("writing again at" in line for line in snap["log"]) == 2


def test_a_slower_try_is_given_more_time(tmp_path):
    build = _catalogue(tmp_path)[0]
    radio, state = _Radio(), kf.FlashState()
    runner = _link(reads_from=115200, fill=bytes(0x10000 + len(IMAGE)))
    state.begin()
    kf.run_flash(
        radio,
        build,
        ["esptool"],
        state,
        backup_dir=tmp_path / "b",
        read_build=lambda r: 1,
        runner=runner,
        pause=lambda s: None,
    )
    assert runner.timeouts == [
        kf.BACKUP_TIMEOUT_S,
        kf.BACKUP_TIMEOUT_S * 2,
        kf.BACKUP_TIMEOUT_S * 4,
        kf.WRITE_TIMEOUT_S * 4,
    ]
    assert state.snapshot()["error"] is None


def test_full_speed_changes_nothing(tmp_path):
    # Where 460800 holds, the commands and the time they get are what they always were.
    build = _catalogue(tmp_path)[0]
    radio, state = _Radio(), kf.FlashState()
    runner = _link(fill=bytes(0x10000 + len(IMAGE)))
    state.begin()
    kf.run_flash(
        radio,
        build,
        ["esptool"],
        state,
        backup_dir=tmp_path / "b",
        read_build=lambda r: 1,
        runner=runner,
        pause=lambda s: None,
    )
    assert [_speed(call) for call in runner.calls] == [460800, 460800]
    assert runner.timeouts == [kf.BACKUP_TIMEOUT_S, kf.WRITE_TIMEOUT_S]
    assert not any("again" in line for line in state.snapshot()["log"])


def test_a_successful_flash_needs_no_wake_up(tmp_path):
    build = _catalogue(tmp_path)[0]
    radio, state = _Radio(), kf.FlashState()
    runner = _runner()
    state.begin()
    kf.run_flash(
        radio,
        build,
        ["esptool"],
        state,
        read_build=lambda r: 1,
        runner=runner,
        pause=lambda s: None,
    )
    assert [call[-1] for call in runner.calls if call[-1] == "read_mac"] == []
    assert state.snapshot()["error"] is None


def test_reconnect_is_retried_then_reported(tmp_path):
    build = _catalogue(tmp_path)[0]
    radio, state = _Radio(connect_results=[False, False, True]), kf.FlashState()
    state.begin()
    kf.run_flash(
        radio,
        build,
        ["esptool"],
        state,
        read_build=lambda r: 1,
        runner=_runner(),
        pause=lambda s: None,
    )
    assert radio.events.count("connect") == 3
    assert state.snapshot()["error"] is None

    dead, state = _Radio(connect_results=[False] * 10), kf.FlashState()
    state.begin()
    kf.run_flash(dead, build, ["esptool"], state, runner=_runner(), pause=lambda s: None)
    assert dead.events.count("connect") == kf.RECONNECT_ATTEMPTS
    assert "did not answer" in state.snapshot()["error"]


def test_wrong_build_after_flash_is_an_error(tmp_path):
    build = _catalogue(tmp_path)[0]
    radio, state = _Radio(), kf.FlashState()
    state.begin()
    kf.run_flash(
        radio,
        build,
        ["esptool"],
        state,
        read_build=lambda r: 0,
        runner=_runner(),
        pause=lambda s: None,
    )
    assert "build 0 instead of 1" in state.snapshot()["error"]


def test_only_one_flash_at_a_time():
    state = kf.FlashState()
    assert state.begin() is True
    assert state.begin() is False
    state.finish(None, None)
    assert state.begin() is True


def test_old_backups_are_pruned(tmp_path):
    for i in range(4):
        path = tmp_path / f"modem-2026010{i}-000000.bin"
        path.write_bytes(b"x")
        os.utime(path, (1000 + i, 1000 + i))
    kf._prune_backups(tmp_path)
    assert sorted(p.name for p in tmp_path.glob("*.bin")) == [
        "modem-20260102-000000.bin",
        "modem-20260103-000000.bin",
    ]


def test_run_tool_separates_progress_from_log(tmp_path):
    script = tmp_path / "tool.sh"
    script.write_text(
        '#!/bin/sh\nprintf "Connecting\\nWriting at 0x1 (10 %%)\\rWriting at 0x2 (100 %%)\\nDone\\n"\nexit 3\n'
    )
    script.chmod(0o755)
    state = kf.FlashState()
    assert kf._run_tool([str(script)], 20, state) == 3
    snap = state.snapshot()
    assert snap["log"] == ["Connecting", "Done"]
    assert "100 %" in snap["progress"]


# --- request validation -------------------------------------------------------------


class _Modem:
    is_connected = True
    port = "/dev/ttyUSB0"
    baudrate = 115200
    modem_version = 2
    modem_identity = bytes(32)
    modem_capabilities = 0

    def __init__(self, board="Heltec V3"):
        self._board = board

    def get_device_name(self):
        return self._board

    def _send_command(self, command):
        return (0x91, bytes([2, 0]))


@pytest.fixture
def api(monkeypatch, tmp_path):
    def make(radio, tool=("esptool",)):
        km._modem_facts.forget()
        monkeypatch.setattr(km, "_flash_state", kf.FlashState())
        monkeypatch.setattr(kf, "find_esptool", lambda: list(tool) if tool else None)
        catalogue = _catalogue(tmp_path)
        monkeypatch.setattr(kf, "load_catalogue", lambda: catalogue)
        started = []
        monkeypatch.setattr(kf, "run_flash", lambda *a, **k: started.append((a, k)))
        manager = SimpleNamespace(default_physical_radio=lambda: radio)
        endpoint = km.KissModemAPIEndpoints(manager, {"storage": {"storage_dir": str(tmp_path)}})
        endpoint.started = started
        return endpoint

    return make


def test_flash_needs_explicit_confirmation(api):
    endpoint = api(_Modem())
    assert "confirm" in endpoint.start_flash({"build": 1})
    assert "confirm" in endpoint.start_flash({"build": 1, "confirm": "yes"})
    assert endpoint.started == []


def test_flash_refused_without_modem_tool_or_matching_build(api):
    assert "does not use a KISS modem" in api(None).start_flash({"confirm": True, "build": 1})
    assert "esptool" in api(_Modem(), tool=None).start_flash({"confirm": True, "build": 1})
    assert "No build 1 is shipped for Heltec V4" in api(_Modem("Heltec V4")).start_flash(
        {"confirm": True, "build": 1}
    )
    assert "No build 9" in api(_Modem()).start_flash({"confirm": True, "build": 9})
    assert "Name the build" in api(_Modem()).start_flash({"confirm": True})
    off = _Modem()
    off.is_connected = False
    assert "not connected" in api(off).start_flash({"confirm": True, "build": 1})


def test_flash_starts_once_with_backup_by_default(api, tmp_path):
    import time

    endpoint = api(_Modem())
    assert endpoint.start_flash({"confirm": True, "build": 1}) is None
    assert "already running" in endpoint.start_flash({"confirm": True, "build": 1})
    for _ in range(100):
        if endpoint.started:
            break
        time.sleep(0.02)
    args, kwargs = endpoint.started[0]
    assert args[1]["build"] == 1
    assert kwargs["backup_dir"] == tmp_path / "kiss-backups"


def test_flash_without_backup_when_asked(api):
    import time

    endpoint = api(_Modem())
    assert endpoint.start_flash({"confirm": True, "build": 1, "backup": False}) is None
    for _ in range(100):
        if endpoint.started:
            break
        time.sleep(0.02)
    assert endpoint.started[0][1]["backup_dir"] is None


def test_status_offers_the_update_and_goes_quiet_while_flashing(api, monkeypatch):
    endpoint = api(_Modem())
    monkeypatch.setattr(km, "list_serial_ports", lambda: [])
    status = endpoint.build_status()
    assert status["firmware"]["latest_build"] == 1
    assert status["firmware"]["update_available"] is True  # stock firmware answers build 0
    assert status["firmware"]["tool_available"] is True
    assert "path" not in status["firmware"]["builds"][0]
    assert status["firmware"]["flashing"] is False
    assert endpoint.start_flash({"confirm": True, "build": 1}) is None
    radio_calls = []
    endpoint._radio = lambda: radio_calls.append(1)  # the port belongs to esptool
    busy = endpoint.build_status()
    assert radio_calls == []
    # A page opened during the flash still knows which board is being flashed.
    assert busy["modem"]["board"] == "Heltec V3"
    assert busy["modem"]["connected"] is False
    assert busy["firmware"]["flashing"] is True
    assert busy["firmware"]["job"]["state"] == "preparing"
    assert busy["firmware"]["builds"][0]["build"] == 1


def test_run_tool_does_not_depend_on_the_current_folder(tmp_path, monkeypatch):
    script = tmp_path / "tool.sh"
    script.write_text("#!/bin/sh\npwd\n")
    script.chmod(0o755)
    locked = tmp_path / "locked"
    locked.mkdir()
    monkeypatch.chdir(locked)
    state = kf.FlashState()
    assert kf._run_tool([str(script)], 20, state) == 0
    assert state.snapshot()["log"] == ["/"]
