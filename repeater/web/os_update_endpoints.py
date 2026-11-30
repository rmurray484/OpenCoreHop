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
import subprocess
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


class _OsUpdateState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.state = "idle"  # idle | checking | installing | rebooting
        self.packages: List[dict] = []
        self.reboot_required = False
        self.last_check: Optional[float] = None
        self.last_install: Optional[float] = None
        self.error: Optional[str] = None
        self.log: List[str] = []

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


def _run(action: str, timeout: int) -> None:
    packages: List[dict] = []
    reboot: Optional[bool] = None
    error: Optional[str] = None
    try:
        proc = subprocess.Popen(
            _command(action),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"},
        )
        deadline = time.monotonic() + timeout
        assert proc.stdout is not None
        for line in proc.stdout:
            found = parse_helper_line(line, packages)
            if found and found[0] == "reboot":
                reboot = found[1]
            elif found and found[0] == "error":
                error = found[1]
            elif not line.startswith(("PKG\t", "DONE\t")):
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
        return self._ok(_state.snapshot())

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
