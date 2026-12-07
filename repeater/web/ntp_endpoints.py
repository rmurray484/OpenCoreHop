"""NTP servers of the machine, from the web console (OpenCoreHop).

    GET  /api/ntp/status   time service in use, servers chosen here, is the clock synchronized
    POST /api/ntp/set      {"servers": ["10.0.0.1", ...]}; an empty list goes back to the
                           system's own servers (the public pools the distribution ships with)

The service is unprivileged: it writes the list to /etc/openhop_repeater/ntp-servers and a
root-owned helper, /usr/local/bin/opencorehop-time, that manage.sh installs with a sudoers
rule limited to that file and its one action, checks every line again and applies it to
chrony or systemd-timesyncd, whichever the machine runs.
"""

import logging
import os
import re
import subprocess  # nosec B404 - fixed system commands, no shell
import tempfile
import threading
from typing import List, Optional

import cherrypy

from repeater.service_utils import is_buildroot, is_container

logger = logging.getLogger("Ntp")

HELPER = "/usr/local/bin/opencorehop-time"
SUDO = "/usr/bin/sudo"
SERVER_LIST = "/etc/openhop_repeater/ntp-servers"
MAX_SERVERS = 4
APPLY_TIMEOUT_S = 60
# The same rule as the helper: a host name, an IPv4 or an IPv6 address.
_SERVER = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.:-]*[A-Za-z0-9])?$")
_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
_apply_lock = threading.Lock()


def unavailable_reason() -> Optional[str]:
    if is_buildroot():
        return "This system image keeps its own time settings."
    if is_container():
        return "A container takes its clock from its host."
    if not os.path.isfile(HELPER):
        return (
            "The time settings helper is not installed. "
            "Run manage.sh upgrade (or install) to add it."
        )
    return None


def validate_servers(value) -> List[str]:
    """The servers as a clean list, or ValueError with a message for the operator."""
    if not isinstance(value, list):
        raise ValueError("servers must be a list")
    servers: List[str] = []
    for entry in value:
        if not isinstance(entry, str):
            raise ValueError("each server is a host name or an address")
        name = entry.strip()
        if not name:
            continue
        if len(name) > 253 or not _SERVER.match(name):
            raise ValueError(f"not a server name or address: {name[:60]}")
        if name not in servers:
            servers.append(name)
    if len(servers) > MAX_SERVERS:
        raise ValueError(f"at most {MAX_SERVERS} servers")
    return servers


def read_servers(path: str = SERVER_LIST) -> List[str]:
    try:
        with open(path, encoding="utf-8") as f:
            lines = [line.strip() for line in f]
    except OSError:
        return []
    return [line for line in lines if line and _SERVER.match(line)][:MAX_SERVERS]


def write_servers(servers: List[str], path: str = SERVER_LIST) -> None:
    """Replace the list in one step, readable by the helper, writable by the service only."""
    directory = os.path.dirname(path)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, prefix=".ntp-", delete=False
    ) as f:
        f.write("".join(f"{server}\n" for server in servers))
        temporary = f.name
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)


def _run(command: List[str], timeout: int = 10) -> str:
    try:
        result = subprocess.run(  # nosec B603 - fixed commands, no shell
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            env=_ENV,
            check=False,
        )
        return result.stdout if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _active(unit: str) -> bool:
    try:
        return (
            subprocess.run(  # nosec B603
                ["/usr/bin/systemctl", "is-active", "--quiet", unit],
                timeout=10,
                env=_ENV,
                check=False,
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


def parse_show(text: str) -> dict:
    """``Key=value`` lines, as timedatectl show prints them."""
    return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def parse_chrony_tracking(text: str) -> Optional[str]:
    """The server chrony follows, from ``chronyc -n tracking``: "Reference ID : C0000201 (192.0.2.1)"."""
    for line in text.splitlines():
        if line.startswith("Reference ID"):
            match = re.search(r"\(([^)]*)\)", line)
            return (match.group(1) or None) if match else None
    return None


def snapshot() -> dict:
    daemon = None
    source = None
    if _active("chrony") or _active("chronyd"):
        daemon = "chrony"
        source = parse_chrony_tracking(_run(["/usr/bin/chronyc", "-n", "tracking"]))
    elif _active("systemd-timesyncd"):
        daemon = "systemd-timesyncd"
        shown = parse_show(_run(["/usr/bin/timedatectl", "show-timesync"]))
        source = shown.get("ServerName") or shown.get("ServerAddress") or None
    synchronized = parse_show(_run(["/usr/bin/timedatectl", "show"])).get("NTPSynchronized")
    servers = read_servers()
    return {
        "available": unavailable_reason() is None,
        "unavailable_reason": unavailable_reason(),
        "daemon": daemon,
        "servers": servers,
        "system_default": not servers,
        "synchronized": synchronized == "yes" if synchronized is not None else None,
        "source": source,
        "max_servers": MAX_SERVERS,
    }


def apply() -> Optional[str]:
    """Run the helper. Returns an error message, or None when the servers were applied."""
    command = [HELPER, "apply"] if os.geteuid() == 0 else [SUDO, "-n", HELPER, "apply"]
    try:
        result = subprocess.run(  # nosec B603 - fixed command, no shell
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=APPLY_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            env=_ENV,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"Stopped after {APPLY_TIMEOUT_S} s without finishing."
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if parts[0] == "ERROR" and len(parts) >= 2:
            return parts[1]
    if result.returncode != 0:
        return (
            "The helper is not allowed to run (sudo rule missing)."
            if result.returncode == 1
            else f"The helper stopped with status {result.returncode}."
        )
    return None


class NtpAPIEndpoints:
    @staticmethod
    def _ok(data: dict) -> dict:
        return {"success": True, **data}

    @staticmethod
    def _err(msg: str, status: int = 400) -> dict:
        cherrypy.response.status = status
        return {"success": False, "error": str(msg)}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def status(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        return self._ok(snapshot())

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def set(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        reason = unavailable_reason()
        if reason:
            return self._err(reason, 409)
        body = getattr(cherrypy.request, "json", None) or {}
        try:
            servers = validate_servers(body.get("servers"))
        except ValueError as exc:
            return self._err(str(exc), 400)
        if not _apply_lock.acquire(blocking=False):
            return self._err("The time settings are already being changed.", 409)
        try:
            previous = read_servers()
            try:
                write_servers(servers)
            except OSError as exc:
                return self._err(f"The list could not be saved: {exc}", 500)
            error = apply()
            if error:
                # Leave the list as the machine really is.
                try:
                    write_servers(previous)
                except OSError:
                    pass
                logger.error("[Ntp] servers not applied: %s", error)
                return self._err(error, 500)
            logger.warning(
                "[Ntp] NTP servers set from the web console: %s",
                ", ".join(servers) if servers else "system default",
            )
            return self._ok(snapshot())
        finally:
            _apply_lock.release()
