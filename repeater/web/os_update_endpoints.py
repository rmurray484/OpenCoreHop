"""Operating system updates (OpenCoreHop).

    GET  /api/os_update/status   what is known: pending packages, reboot needed, last check, log
    POST /api/os_update/check    refresh the package lists (apt-get update) and list the upgrades
    POST /api/os_update/install  install the pending upgrades (apt-get upgrade)
    POST /api/os_update/reboot   reboot the machine; body {"confirm": true}

The service runs unprivileged. The work is done by a small root-owned helper,
/usr/local/bin/opencorehop-os-update, that manage.sh installs with a sudoers rule limited
to that one file. Without the helper the feature reports itself as not installed and does
nothing: it is an option, never a requirement.
"""

import logging
import os
import subprocess  # nosec B404 - fixed system commands, no shell
import threading
import time
from typing import List, Optional

import cherrypy

from repeater.service_utils import is_buildroot

logger = logging.getLogger("OsUpdate")

HELPER = "/usr/local/bin/opencorehop-os-update"
SUDO = "/usr/bin/sudo"
MAX_LOG_LINES = 400
CHECK_TIMEOUT_S = 300
INSTALL_TIMEOUT_S = 3600
# What is pending is read from the package lists already on disk, without root
# and without the network, so the menu can show it before anyone asks for a check.
PEEK_INTERVAL_S = 6 * 3600
PEEK_TIMEOUT_S = 120
REBOOT_FLAGS = ("/run/reboot-required", "/run/opencorehop-reboot-suggested")


class _OsUpdateState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.state = "idle"  # idle | checking | installing | rebooting
        self.packages: List[dict] = []
        self.reboot_required = False
        self.last_check: Optional[float] = None
        self.last_install: Optional[float] = None
        self.last_peek: Optional[float] = None
        self.peeking = False
        self.error: Optional[str] = None
        self.log: List[str] = []

    def summary(self) -> dict:
        with self._lock:
            return {
                "available": helper_available(),
                "state": self.state,
                "pending": len(self.packages),
                "reboot_required": self.reboot_required,
                "known": self.last_peek is not None or self.last_check is not None,
            }

    def peek_due(self, now: float) -> bool:
        """Claim the next look at the lists on disk, when one is due."""
        with self._lock:
            if self.peeking or self.state != "idle":
                return False
            latest = max(self.last_peek or 0, self.last_check or 0)
            if latest and now - latest < PEEK_INTERVAL_S:
                return False
            self.peeking = True
            return True

    def peeked(self, packages: Optional[List[dict]], reboot: bool) -> None:
        with self._lock:
            self.peeking = False
            # A check or an install started meanwhile knows better.
            if self.state == "idle" and packages is not None:
                self.packages = packages
                self.reboot_required = reboot
                self.last_peek = time.time()

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "available": helper_available(),
                "unavailable_reason": unavailable_reason(),
                "state": self.state,
                "packages": list(self.packages),
                "pending": len(self.packages),
                "reboot_required": self.reboot_required,
                "last_check": self.last_check,
                "last_install": self.last_install,
                "last_peek": self.last_peek,
                "error": self.error,
                "log": list(self.log[-80:]),
            }

    def begin(self, state: str) -> bool:
        with self._lock:
            if self.state != "idle":
                return False
            self.state = state
            self.error = None
            self.log = []
            return True

    def append(self, line: str) -> None:
        with self._lock:
            self.log.append(line[:300])
            del self.log[:-MAX_LOG_LINES]

    def finish(
        self,
        action: str,
        packages: Optional[List[dict]],
        reboot: Optional[bool],
        error: Optional[str],
    ) -> None:
        with self._lock:
            if packages is not None:
                self.packages = packages
            if reboot is not None:
                self.reboot_required = reboot
            self.error = error
            now = time.time()
            if error is None and action == "check":
                self.last_check = now
            if error is None and action == "install":
                self.last_install = now
                self.last_check = now
            self.state = "rebooting" if (action == "reboot" and error is None) else "idle"


_state = _OsUpdateState()


def unavailable_reason() -> Optional[str]:
    if is_buildroot():
        return "This system image is updated as a whole, not package by package."
    if not os.path.isfile(HELPER):
        return (
            "The operating system update helper is not installed. "
            "Run manage.sh upgrade (or install) to add it."
        )
    return None


def helper_available() -> bool:
    return unavailable_reason() is None


def _command(action: str) -> List[str]:
    if os.geteuid() == 0:
        return [HELPER, action]
    return [SUDO, "-n", HELPER, action]


def parse_helper_line(line: str, packages: List[dict]) -> Optional[tuple]:
    """Read one helper line. Returns ("reboot", bool), ("error", text), or None."""
    parts = line.rstrip("\n").split("\t")
    tag = parts[0]
    if tag == "PKG" and len(parts) >= 4:
        packages.append({"name": parts[1], "installed": parts[2], "candidate": parts[3]})
        return None
    if tag == "REBOOT" and len(parts) >= 2:
        return ("reboot", parts[1] == "yes")
    if tag == "ERROR" and len(parts) >= 2:
        return ("error", parts[1])
    return None


# Lines that worry for nothing. sudo, started from a service with few capabilities,
# cannot write to the kernel audit log and says so, then does its work all the same.
NOISE = ("sudo: unable to send audit message",)


def is_noise(line: str) -> bool:
    return line.strip().startswith(NOISE)


def _run(action: str, timeout: int) -> None:
    packages: List[dict] = []
    reboot: Optional[bool] = None
    error: Optional[str] = None
    try:
        proc = subprocess.Popen(  # nosec B603 - a fixed command chosen from a table, no shell
            _command(action),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
        )
        deadline = time.monotonic() + timeout
        if proc.stdout is None:  # not possible with stdout=PIPE
            raise RuntimeError("the command started without an output pipe")
        for line in proc.stdout:
            found = parse_helper_line(line, packages)
            if found and found[0] == "reboot":
                reboot = found[1]
            elif found and found[0] == "error":
                error = found[1]
            elif not line.startswith(("PKG\t", "DONE\t")) and not is_noise(line):
                _state.append(line.rstrip("\n"))
            if time.monotonic() > deadline:
                proc.kill()
                error = f"Stopped after {timeout} s without finishing."
                break
        rc = proc.wait(timeout=30)
        if rc != 0 and error is None:
            error = (
                "The helper is not allowed to run (sudo rule missing)."
                if rc == 1 and not packages and reboot is None
                else f"The helper stopped with status {rc}."
            )
    except Exception as exc:  # noqa: BLE001 - reported to the operator
        error = f"{type(exc).__name__}: {exc}"
        logger.error("[OsUpdate] %s failed: %s", action, exc)
    if action == "reboot":
        _state.finish(action, None, None, error)
    else:
        # After a failed run keep the previous list rather than showing "nothing to do".
        _state.finish(action, packages if (error is None or packages) else None, reboot, error)
    if error:
        _state.append(f"[OpenCoreHop] {error}")


def parse_apt_list(text: str) -> List[dict]:
    """Read ``apt list --upgradable``: "name/suite version arch [upgradable from: old]"."""
    packages: List[dict] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or "/" not in parts[0] or "upgradable from:" not in line:
            continue
        packages.append(
            {
                "name": parts[0].split("/", 1)[0],
                "installed": parts[-1].rstrip("]"),
                "candidate": parts[1],
            }
        )
    return packages


def _peek() -> None:
    packages: Optional[List[dict]] = None
    try:
        result = subprocess.run(  # nosec B603 - fixed command, no shell
            ["/usr/bin/apt", "list", "--upgradable"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=PEEK_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
            check=False,
        )
        if result.returncode == 0:
            packages = parse_apt_list(result.stdout)
    except Exception as exc:  # noqa: BLE001 - the menu simply shows nothing
        logger.debug("[OsUpdate] could not read the package lists: %s", exc)
    _state.peeked(packages, any(os.path.exists(flag) for flag in REBOOT_FLAGS))


def peek_if_due() -> None:
    """Look at the package lists on disk in the background, a few times a day at most."""
    if not helper_available() or not _state.peek_due(time.time()):
        return
    threading.Thread(target=_peek, daemon=True, name="os-update-peek").start()


def _start(action: str, state: str, timeout: int) -> bool:
    if not _state.begin(state):
        return False
    threading.Thread(
        target=_run, args=(action, timeout), daemon=True, name=f"os-update-{action}"
    ).start()
    return True


class OsUpdateAPIEndpoints:
    @staticmethod
    def _ok(data: dict) -> dict:
        return {"success": True, **data}

    @staticmethod
    def _err(msg: str, status: int = 400) -> dict:
        cherrypy.response.status = status
        return {"success": False, "error": str(msg)}

    def _post_only(self) -> Optional[dict]:
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        reason = unavailable_reason()
        return self._err(reason, 409) if reason else None

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def status(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        peek_if_due()
        return self._ok(_state.snapshot())

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def summary(self, **kwargs):
        """GET /api/os_update/summary — how many upgrades wait, for the menu badge."""
        if cherrypy.request.method == "OPTIONS":
            return ""
        peek_if_due()
        return self._ok(_state.summary())

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def check(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        refused = self._post_only()
        if refused:
            return refused
        if not _start("check", "checking", CHECK_TIMEOUT_S):
            return self._err("Another operating system task is already running.", 409)
        return self._ok({"message": "Checking for operating system updates."})

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def install(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        refused = self._post_only()
        if refused:
            return refused
        if not _start("install", "installing", INSTALL_TIMEOUT_S):
            return self._err("Another operating system task is already running.", 409)
        logger.warning("[OsUpdate] Operating system upgrade started from the web console")
        return self._ok({"message": "Installing operating system updates."})

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def reboot(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        refused = self._post_only()
        if refused:
            return refused
        body = getattr(cherrypy.request, "json", None) or {}
        if body.get("confirm") is not True:
            return self._err('Send {"confirm": true} to reboot the machine.', 400)
        if not _start("reboot", "rebooting", 60):
            return self._err("Another operating system task is already running.", 409)
        logger.warning("[OsUpdate] Reboot requested from the web console")
        return self._ok({"message": "The machine reboots in a few seconds."})
