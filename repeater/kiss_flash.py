"""Flash the KISS modem in service from the console (OpenCoreHop).

The firmware images ship inside the program (repeater/firmware/kiss), so a node with no
Internet access can update its modem. Only the modem in service is flashed, and only
with a build made for the board it says it is: that board already runs MeshCore, so the
application image at its usual offset is enough and the identity key in flash is kept.

The service is not stopped. The program lets go of the serial port, runs esptool, then
connects again and checks which build answers. Nothing here runs unless the operator
asks for it and confirms.
"""

import hashlib
import importlib.util
import json
import logging
import os
import shutil
import subprocess  # nosec B404 - runs esptool, with a list of arguments and no shell
import sys
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

logger = logging.getLogger("KissFlash")

CATALOGUE_DIR = Path(__file__).resolve().parent / "firmware" / "kiss"
ESPTOOL_FALLBACKS = ("/opt/esptool/bin/esptool.py",)
# 921600 is what esptool suggests, but on a Raspberry Pi 3 with a CP2102 bridge
# a read at that speed stops after two seconds with "Corrupt data" (seen
# 2026-12-01). 460800 reads and writes the whole 8 MB without fault there.
# Another host may not hold 460800 with the same bridge: a Mac reading a Heltec V3
# got "Corrupt data" at once, and a clean read at 230400 (seen 2026-12-07). So a step
# that fails is tried again at the next speed, and the time it is given grows as the
# speed drops.
FLASH_BAUDS = (460800, 230400, 115200)
# What esptool starts at before it changes speed; used to wake the board up.
WAKE_BAUD = 115200
BACKUP_TIMEOUT_S = 900
WRITE_TIMEOUT_S = 300
RECONNECT_ATTEMPTS = 6
RECONNECT_PAUSE_S = 3.0
BACKUPS_KEPT = 2
MAX_LOG_LINES = 200
REQUIRED_KEYS = ("board", "chip", "build", "file", "offset", "sha256")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_catalogue(directory: Path = CATALOGUE_DIR) -> List[dict]:
    """Builds shipped with the program whose image file is really there."""
    try:
        raw = json.loads((directory / "builds.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("KISS firmware catalogue unreadable: %s", exc)
        return []
    builds = []
    root = directory.resolve()
    for entry in raw.get("builds", []) if isinstance(raw, dict) else []:
        if not isinstance(entry, dict) or any(key not in entry for key in REQUIRED_KEYS):
            continue
        try:
            build = int(entry["build"])
            offset = int(str(entry["offset"]), 0)
        except (TypeError, ValueError):
            continue
        path = (directory / str(entry["file"])).resolve()
        if root not in path.parents or not path.is_file() or build < 1 or offset < 0x1000:
            continue
        builds.append(
            {
                "board": str(entry["board"]),
                "chip": str(entry["chip"]),
                "build": build,
                "kiss_version": entry.get("kiss_version"),
                "meshcore_commit": entry.get("meshcore_commit"),
                # The MeshCore release this build follows ("1.19.0"), when it follows one.
                "meshcore": entry.get("meshcore")
                if isinstance(entry.get("meshcore"), str)
                else None,
                # What this build adds, in a sentence, for whoever decides to flash it.
                "changes": entry.get("changes") if isinstance(entry.get("changes"), str) else None,
                "offset": offset,
                "sha256": str(entry["sha256"]).lower(),
                "size": path.stat().st_size,
                "path": path,
            }
        )
    return builds


def _same_board(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a) and bool(b) and str(a).strip().lower() == str(b).strip().lower()


def builds_for_board(board: Optional[str], catalogue: List[dict]) -> List[dict]:
    """Builds made for this exact board name, newest first."""
    matching = [b for b in catalogue if _same_board(b["board"], board)]
    return sorted(matching, key=lambda b: b["build"], reverse=True)


def public_build(build: dict) -> dict:
    return {key: value for key, value in build.items() if key != "path"}


def find_esptool() -> Optional[List[str]]:
    """Command that runs esptool, or None when it is not installed."""
    try:
        if importlib.util.find_spec("esptool") is not None:
            return [sys.executable, "-m", "esptool"]
    except (ImportError, ValueError):
        pass
    for name in ("esptool.py", "esptool"):
        found = shutil.which(name)
        if found:
            return [found]
    for path in ESPTOOL_FALLBACKS:
        if os.access(path, os.X_OK):
            return [path]
    return None


def esptool_missing_reason() -> str:
    pip = os.path.join(os.path.dirname(sys.executable), "pip")
    return (
        "The flashing tool (esptool) is not installed. Run manage.sh upgrade to add it, "
        f"or: sudo {pip} install esptool"
    )


class FlashState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.state = "idle"  # idle | preparing | backing_up | flashing | reconnecting
        self.error: Optional[str] = None
        self.log: List[str] = []
        self.progress: Optional[str] = None
        self.last_result: Optional[dict] = None

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "state": self.state,
                "error": self.error,
                "progress": self.progress,
                "log": list(self.log[-60:]),
                "last_result": dict(self.last_result) if self.last_result else None,
            }

    def begin(self) -> bool:
        with self._lock:
            if self.state != "idle":
                return False
            self.state = "preparing"
            self.error = None
            self.progress = None
            self.log = []
            return True

    def step(self, state: str) -> None:
        with self._lock:
            self.state = state
            self.progress = None

    def note(self, line: str, progress: bool = False) -> None:
        line = line.strip()[:300]
        if not line:
            return
        with self._lock:
            if progress:
                self.progress = line
                return
            self.log.append(line)
            del self.log[:-MAX_LOG_LINES]

    def finish(self, error: Optional[str], result: Optional[dict]) -> None:
        with self._lock:
            self.state = "idle"
            self.progress = None
            self.error = error
            if result is not None:
                self.last_result = result


def _run_tool(command: List[str], timeout: int, state: FlashState) -> int:
    """Run esptool, feeding its output to the job log; progress lines replace each other."""
    proc = subprocess.Popen(  # nosec B603 - esptool, a list of arguments, no shell
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        # esptool reads ./esptool.cfg and stops if the current folder is not readable.
        cwd="/",
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "PYTHONUNBUFFERED": "1"},
    )
    deadline = time.monotonic() + timeout
    killer = threading.Timer(timeout, proc.kill)
    killer.daemon = True
    killer.start()
    try:
        if proc.stdout is None:  # not possible with stdout=PIPE
            raise RuntimeError("esptool started without an output pipe")
        pending = b""
        while True:
            chunk = proc.stdout.read1(4096)
            if not chunk:
                break
            pending += chunk
            while True:
                cut = min(
                    (i for i in (pending.find(b"\r"), pending.find(b"\n")) if i >= 0), default=-1
                )
                if cut < 0:
                    break
                text = pending[:cut].decode("utf-8", "replace")
                pending = pending[cut + 1 :]
                state.note(text, progress="%" in text)
        state.note(pending.decode("utf-8", "replace"))
        code = proc.wait(timeout=30)
    finally:
        killer.cancel()
    if time.monotonic() > deadline and code != 0:
        state.note(f"Stopped after {timeout} s without finishing.")
    return code


def _prune_backups(directory: Path, keep: int = BACKUPS_KEPT) -> None:
    files = sorted(directory.glob("modem-*.bin"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


def backup_path(directory: Path, now: Optional[float] = None) -> Path:
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    return directory / f"modem-{stamp}.bin"


def _time_allowed(seconds: int, baud: int) -> int:
    """The time a step gets at this speed: what it gets at full speed, stretched."""
    return int(seconds * FLASH_BAUDS[0] / baud)


def run_flash(
    radio,
    build: dict,
    tool: List[str],
    state: FlashState,
    *,
    backup_dir: Optional[Path] = None,
    read_build: Optional[Callable[[object], Optional[int]]] = None,
    runner: Callable[[List[str], int, FlashState], int] = _run_tool,
    pause: Callable[[float], None] = time.sleep,
) -> None:
    """Flash ``build`` onto the modem ``radio`` drives, then bring the link back."""
    error: Optional[str] = None
    result: Optional[dict] = None
    released = False
    backup_file: Optional[Path] = None
    try:
        if sha256_file(build["path"]) != build["sha256"]:
            raise RuntimeError(
                "The firmware image does not match its SHA-256; nothing was written."
            )
        port = getattr(radio, "port", None)
        if not port:
            raise RuntimeError("The modem's serial port is unknown.")
        # Speeds still to try, fastest first. One that failed is not used again: the
        # write starts at the speed the backup was read at.
        speeds = list(FLASH_BAUDS)

        def esptool(baud: int) -> List[str]:
            return tool + ["--chip", build["chip"], "--port", str(port), "--baud", str(baud)]

        state.note(f"Releasing {port}")
        radio.disconnect()
        released = True
        pause(1.0)

        if backup_dir is not None:
            state.step("backing_up")
            backup_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(backup_dir, 0o700)
            backup_file = backup_path(backup_dir)
            # The image holds the modem's private key: readable by the service only.
            os.close(os.open(backup_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
            state.note(f"Saving the whole board to {backup_file}")
            while True:
                baud = speeds[0]
                code = runner(
                    esptool(baud) + ["read_flash", "0", "ALL", str(backup_file)],
                    _time_allowed(BACKUP_TIMEOUT_S, baud),
                    state,
                )
                if code == 0 and backup_file.stat().st_size >= build["offset"] + build["size"]:
                    break
                speeds.pop(0)
                if not speeds:
                    try:
                        backup_file.unlink()
                    except OSError:
                        pass
                    backup_file = None
                    raise RuntimeError("The backup failed; nothing was written to the board.")
                state.note(
                    f"The board could not be read at {baud} baud; reading it again at {speeds[0]} "
                    f"baud, which takes about {FLASH_BAUDS[0] // speeds[0]} times as long as usual."
                )
            _prune_backups(backup_dir)

        state.step("flashing")
        state.note(f"Writing build {build['build']} for {build['board']}")
        while True:
            baud = speeds[0]
            code = runner(
                esptool(baud) + ["write_flash", hex(build["offset"]), str(build["path"])],
                _time_allowed(WRITE_TIMEOUT_S, baud),
                state,
            )
            if code == 0:
                break
            speeds.pop(0)
            if not speeds:
                raise RuntimeError(
                    f"esptool stopped with status {code}. The board may need to be flashed again."
                )
            state.note(f"Writing at {baud} baud failed; writing again at {speeds[0]} baud.")
    except Exception as exc:  # noqa: BLE001 - reported to the operator
        error = str(exc) or type(exc).__name__
        # With what esptool last said, so that the cause is in the journal and not
        # only on a page that may be closed.
        said = [line for line in state.snapshot().get("log", []) if line][-3:]
        logger.error("[KissFlash] %s%s", error, f" (esptool: {' | '.join(said)})" if said else "")
    finally:
        if released and error is not None:
            # esptool leaves the board in its programming mode when it stops on an
            # error: the modem then answers nothing until it is powered again. Put it
            # back in its own program. This reads the MAC address and writes nothing.
            try:
                state.note("Putting the board back in its own program")
                runner(
                    tool
                    + [
                        "--chip",
                        build["chip"],
                        "--port",
                        str(getattr(radio, "port", "")),
                        "--baud",
                        str(WAKE_BAUD),
                    ]
                    + ["--after", "hard_reset", "read_mac"],
                    60,
                    state,
                )
            except Exception as exc:  # noqa: BLE001 - the reconnection below says how it ended
                state.note(f"The board could not be restarted: {exc}")
        if released:
            state.step("reconnecting")
            connected = False
            for attempt in range(RECONNECT_ATTEMPTS):
                pause(RECONNECT_PAUSE_S)
                try:
                    if radio.connect():
                        connected = True
                        break
                except Exception as exc:  # noqa: BLE001 - retried, then reported
                    state.note(f"Reconnect attempt {attempt + 1} failed: {exc}")
            if not connected:
                error = error or "The modem did not answer after the flash. Restart the service."
            elif error is None:
                running = read_build(radio) if read_build else None
                result = {
                    "board": build["board"],
                    "build": build["build"],
                    "running_build": running,
                    "at": time.time(),
                    "backup": str(backup_file) if backup_file else None,
                }
                if running != build["build"]:
                    error = (
                        f"The modem answers build {running} instead of {build['build']}."
                        if running is not None
                        else "The modem is back but does not report its build."
                    )
                else:
                    state.note(f"The modem is back and reports build {running}.")
        state.finish(error, result)
        if error:
            state.note(f"[OpenCoreHop] {error}")
