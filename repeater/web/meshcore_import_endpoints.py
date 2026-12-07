"""Take over a MeshCore repeater or room server that is plugged in by USB (OpenCoreHop).

    GET  /api/meshcore_import/status   USB serial ports that can be read, and the node read so far
    POST /api/meshcore_import/read     {"port": "/dev/ttyUSB1"}: ask the node who it is
    POST /api/meshcore_import/apply    {"as": "room_server"|"repeater", "confirm": true, ...}
    POST /api/meshcore_import/forget   drop what was read

A MeshCore repeater or room server gives its private key on its USB serial console only
(`get prv.key`), never over the radio. Read here, the node keeps its public key in
OpenCoreHop: everybody's contacts stay valid.

The private key stays in this process: it is never sent to the browser, never logged, and
is forgotten after a while. A node is only taken over once it is unplugged, so that the same
identity never transmits from two radios at once.
"""

import logging
import os
import re
import threading
import time
from typing import Callable, List, Optional

import cherrypy

from repeater.companion.identity_resolve import derive_companion_public_key_hex

from .kiss_modem_endpoints import list_serial_ports, modem_summary, same_port

logger = logging.getLogger("MeshcoreImport")

BAUD_RATE = 115200
BOOT_WAIT_S = 4.0  # opening the port resets most boards; the node needs to start
REPLY_TIMEOUT_S = 3.0
PENDING_TTL_S = 900
REPLY_MARK = "  -> "
ROLES = {"repeater": "repeater", "room_server": "room_server"}
_HEX = re.compile(r"^[0-9a-fA-F]+$")
_lock = threading.Lock()
_pending: Optional[dict] = None


def devices_held_open(fd_dir: str = "/proc/self/fd") -> set:
    """Serial devices this process holds open right now: the modem in service.

    Asked from the open files rather than from the configured path: identical boards
    share one /dev/serial/by-id name (same USB serial number), and that name moves to
    the board plugged in last. The device actually held open cannot be mistaken.
    """
    held = set()
    try:
        entries = os.listdir(fd_dir)
    except OSError:
        return held
    for entry in entries:
        try:
            target = os.readlink(os.path.join(fd_dir, entry))
        except OSError:
            continue
        if target.startswith(("/dev/ttyUSB", "/dev/ttyACM", "/dev/ttyAMA", "/dev/ttyS")):
            held.add(os.path.realpath(target))
    return held


def clean_reply(text: str) -> Optional[str]:
    """The value of a MeshCore CLI reply: "  -> > value" gives "value"."""
    for line in text.replace("\r", "\n").split("\n"):
        if REPLY_MARK in line:
            value = line.split(REPLY_MARK, 1)[1].strip()
            if value.startswith(">"):
                value = value[1:].strip()
            return value
    return None


def ask(port, command: str, timeout: float = REPLY_TIMEOUT_S) -> Optional[str]:
    """Send one console command and return its reply, or None when the node said nothing."""
    port.reset_input_buffer()
    port.write(command.encode("ascii") + b"\r")
    port.flush()
    deadline = time.monotonic() + timeout
    received = b""
    while time.monotonic() < deadline:
        chunk = port.read(256)
        if chunk:
            received += chunk
            text = received.decode("utf-8", "replace")
            # The reply line is complete once a line end follows the mark.
            mark = text.find(REPLY_MARK)
            if mark >= 0 and "\n" in text[mark:]:
                return clean_reply(text)
    return clean_reply(received.decode("utf-8", "replace"))


def _number(value: Optional[str]) -> Optional[float]:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def advert_hours(flood_reply: Optional[str], local_reply: Optional[str]) -> dict:
    """A node's advert intervals as OpenCoreHop counts them, in hours (0 = never).

    MeshCore keeps the flood interval in hours and the local (zero-hop) one in minutes.
    A reply that is not a number is left out: the caller then keeps its own default.
    """
    found = {}
    flood = _number(flood_reply)
    if flood is not None and 0 <= flood <= 168:
        found["flood_advert_interval_hours"] = int(round(flood))
    local = _number(local_reply)
    if local is not None and 0 <= local <= 240 * 60:
        # Rounded up: a node that adverts every 90 minutes must not become "never".
        found["direct_advert_interval_hours"] = 0 if local == 0 else max(1, int(-(-local // 60)))
    return found


def role_from_banner(banner: str) -> Optional[str]:
    """What a node prints when it starts tells its kind: "Room ID: ..." or "Repeater ID: ..."."""
    if "Room ID:" in banner:
        return "room_server"
    if "Repeater ID:" in banner:
        return "repeater"
    return None


def read_banner(port, seconds: float) -> str:
    """What the node prints while it starts (opening the port restarts most boards)."""
    deadline = time.monotonic() + seconds
    received = b""
    while True:
        chunk = port.read(512)
        if chunk:
            received += chunk
        if time.monotonic() >= deadline and not chunk:
            break
        if len(received) > 65536:
            break
    return received.decode("utf-8", "replace")


def read_node(
    port_path: str,
    open_port: Optional[Callable] = None,
    boot_wait: float = BOOT_WAIT_S,
    role_hint: Optional[str] = None,
) -> dict:
    """Ask a plugged-in MeshCore node for its identity and settings.

    Returns what was read, private key included under ``_private_key`` (hex).
    Raises ValueError with a message for the operator when the node cannot be taken over.
    """
    if open_port is None:
        import serial

        def open_port(path):  # noqa: E306
            return serial.Serial(path, BAUD_RATE, timeout=0.2, write_timeout=2)

    try:
        port = open_port(port_path)
    except Exception as exc:  # noqa: BLE001 - told to the operator
        raise ValueError(f"The port could not be opened: {exc}") from None
    try:
        banner = read_banner(port, boot_wait)
        role = None
        for _attempt in range(3):
            role = ask(port, "get role")
            if role:
                break
            time.sleep(1.0)
        if not role:
            raise ValueError(
                "Nothing answered on this port. Only a MeshCore repeater or room server "
                "has this console; a companion or a KISS modem does not."
            )
        if role.lower().startswith("unknown"):
            # Older firmware has no "get role": what it printed at start tells, or the operator does.
            role = role_from_banner(banner) or role_hint
            if role not in ROLES:
                raise ValueError(
                    "This node does not say whether it is a repeater or a room server. "
                    "Choose its kind and read it again."
                )
        if role not in ROLES:
            raise ValueError(
                f"This is a MeshCore '{role[:30]}': only a repeater or a room server can be taken over."
            )
        private_key = ask(port, "get prv.key") or ""
        public_key = (ask(port, "get public.key") or "").lower()
        node = {
            "role": role,
            "name": ask(port, "get name") or "",
            "firmware": ask(port, "ver") or "",
            "board": ask(port, "board") or "",
            "public_key": public_key,
            "latitude": _number(ask(port, "get lat")),
            "longitude": _number(ask(port, "get lon")),
            "guest_password": ask(port, "get guest.password") or "",
            "allow_read_only": (ask(port, "get allow.read.only") or "").lower() == "on",
            "radio": ask(port, "get radio") or "",
            "adverts": advert_hours(
                ask(port, "get flood.advert.interval"), ask(port, "get advert.interval")
            ),
            "_private_key": private_key.lower(),
        }
    finally:
        try:
            port.close()
        except Exception:  # noqa: BLE001  # nosec B110 - a port that is already gone
            pass

    key = node["_private_key"]
    if not _HEX.match(key) or len(key) not in (64, 128):
        raise ValueError("The node did not give a usable private key.")
    derived = derive_companion_public_key_hex(key)
    if not derived:
        raise ValueError("The private key the node gave is not a valid identity.")
    if public_key and _HEX.match(public_key) and derived != public_key:
        raise ValueError(
            "The key read does not match the node's public key: nothing was kept. Try reading again."
        )
    node["public_key"] = derived
    if not node["name"]:
        raise ValueError("The node did not give its name.")
    return node


def public_view(node: dict, plugged: bool) -> dict:
    """What the browser may see: everything but the private key and the guest password."""
    return {
        "role": node["role"],
        "name": node["name"],
        "firmware": node["firmware"],
        "board": node["board"],
        "public_key": node["public_key"],
        "latitude": node["latitude"],
        "longitude": node["longitude"],
        "has_guest_password": bool(node["guest_password"]),
        "allow_read_only": node["allow_read_only"],
        "radio": node["radio"],
        "adverts": node.get("adverts") or {},
        "port": node["port"],
        "read_at": node["read_at"],
        "still_plugged": plugged,
    }


def _take_pending() -> Optional[dict]:
    """The node read so far, unless it was read too long ago."""
    global _pending
    with _lock:
        if _pending and time.time() - _pending["read_at"] > PENDING_TTL_S:
            _pending = None
        return _pending


def _forget() -> None:
    global _pending
    with _lock:
        _pending = None


class MeshcoreImportAPIEndpoints:
    def __init__(self, api=None):
        # The main API object: identities are created by its own, already proven code.
        self._api = api

    @staticmethod
    def _ok(data: dict) -> dict:
        return {"success": True, **data}

    @staticmethod
    def _err(msg: str, status: int = 400) -> dict:
        cherrypy.response.status = status
        return {"success": False, "error": str(msg)}

    def _refused(self, step: str, msg: str, status: int = 400) -> dict:
        """A refusal the operator may ask about afterwards: said in the journal too.

        The messages are written for the screen and carry no key and no password.
        """
        logger.warning("[MeshcoreImport] %s refused: %s", step, msg)
        return self._err(msg, status)

    def _in_service_port(self) -> Optional[str]:
        daemon = getattr(self._api, "daemon_instance", None)
        try:
            modem = modem_summary(getattr(daemon, "radio", None))
        except Exception:  # noqa: BLE001 - no modem in service is a normal case
            modem = None
        return modem.get("port") if modem else None

    def _candidate_ports(self) -> List[dict]:
        in_service = self._in_service_port()
        held = devices_held_open()
        ports = []
        for port in list_serial_ports():
            # The modem this node talks through is never read.
            if os.path.realpath(port["device"]) in held:
                continue
            if not held and same_port(port["device"], in_service):
                continue
            ports.append(
                {k: port[k] for k in ("device", "usb_id", "product", "manufacturer", "hint")}
            )
        return ports

    def _plugged(self, device: str) -> bool:
        return any(same_port(port["device"], device) for port in list_serial_ports())

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def status(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        node = _take_pending()
        return self._ok(
            {
                "ports": self._candidate_ports(),
                "node": public_view(node, self._plugged(node["port"])) if node else None,
            }
        )

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def read(self, **kwargs):
        global _pending
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        body = getattr(cherrypy.request, "json", None) or {}
        wanted = body.get("port")
        known = [port["device"] for port in self._candidate_ports()]
        if wanted not in known:
            return self._refused("read", "Choose one of the listed USB ports.", 400)
        hint = body.get("role")
        if hint is not None and hint not in ROLES:
            return self._err("role must be repeater or room_server", 400)
        try:
            node = read_node(wanted, role_hint=hint)
        except ValueError as exc:
            return self._refused("read", str(exc), 422)
        except Exception as exc:  # noqa: BLE001 - never the key, only the kind of failure
            logger.error("[MeshcoreImport] read failed: %s", type(exc).__name__)
            return self._err("The node could not be read.", 500)
        node["port"] = wanted
        node["read_at"] = time.time()
        with _lock:
            _pending = node
        logger.warning(
            "[MeshcoreImport] read a MeshCore %s named '%s' on %s",
            node["role"],
            node["name"],
            wanted,
        )
        return self._ok({"node": public_view(node, True)})

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def forget(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        _forget()
        return self._ok({"node": None})

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def apply(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        body = getattr(cherrypy.request, "json", None) or {}
        node = _take_pending()
        if node is None:
            return self._refused(
                "take-over", "No node was read, or it was read too long ago. Read it again.", 409
            )
        if body.get("confirm") is not True:
            return self._refused("take-over", 'Send {"confirm": true} to take the node over.', 400)
        if self._plugged(node["port"]):
            return self._refused(
                "take-over",
                "Unplug the node first: the same identity must never transmit from two radios.",
                409,
            )
        target = body.get("as") or node["role"]
        if target == "room_server":
            result = self._apply_room(node, body)
        elif target == "repeater":
            result = self._apply_repeater(node)
        else:
            return self._err("as must be room_server or repeater", 400)
        if not result.get("success"):
            logger.warning("[MeshcoreImport] take-over refused: %s", result.get("error"))
        if result.get("success"):
            _forget()
            logger.warning(
                "[MeshcoreImport] MeshCore %s '%s' taken over as %s",
                node["role"],
                node["name"],
                target,
            )
        return result

    def _apply_room(self, node: dict, body: dict) -> dict:
        admin_password = body.get("admin_password") or ""
        guest_password = node["guest_password"]
        if not isinstance(admin_password, str):
            return self._err("admin_password must be text", 400)
        if not admin_password and not guest_password:
            return self._err(
                "Give the room's admin password: a MeshCore node never tells it, and a room "
                "without any password accepts no login.",
                400,
            )
        settings = {"node_name": node["name"], "allow_read_only": node["allow_read_only"]}
        if node["latitude"] is not None and node["longitude"] is not None:
            settings["latitude"] = node["latitude"]
            settings["longitude"] = node["longitude"]
        # Without these a room never adverts and slowly disappears from maps and contact lists.
        settings.update(node.get("adverts") or {})
        if admin_password:
            settings["admin_password"] = admin_password
        if guest_password:
            settings["guest_password"] = guest_password
        # The room's own creation code does the checks, the saving and the live registration.
        cherrypy.request.json = {
            "name": node["name"],
            "identity_key": node["_private_key"],
            "type": "room_server",
            "settings": settings,
        }
        created = self._api.create_identity()
        if isinstance(created, dict) and created.get("success"):
            return self._ok(
                {"taken_over_as": "room_server", "name": node["name"], "restart_required": False}
            )
        error = created.get("error") if isinstance(created, dict) else None
        return self._err(error or "The room could not be created.", 409)

    def _keep_previous_identity(self, previous: dict) -> None:
        """Set the repeater's current key aside, readable by the service only, before replacing it."""
        key = previous.get("identity_key")
        if not key:
            return
        storage = (self._api.config.get("storage") or {}).get(
            "storage_dir"
        ) or "/var/lib/openhop_repeater"
        directory = os.path.join(storage, "identity-backups")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", str(previous.get("node_name") or "repeater"))[:60]
        path = os.path.join(directory, f"{name}-{time.strftime('%Y%m%d-%H%M%S')}.key")
        text = key.hex() if isinstance(key, (bytes, bytearray)) else str(key)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="ascii") as f:
            f.write(text + "\n")

    def _apply_repeater(self, node: dict) -> dict:
        api = self._api
        config = getattr(api, "config", None)
        if not isinstance(config, dict) or "repeater" not in config:
            return self._err("The repeater configuration is not available.", 500)
        if node["public_key"] in api._other_identity_pubkeys(-1):
            return self._err("That key is already used by a room or a companion here.", 409)
        repeater = config["repeater"]
        if repeater.get("identity_file"):
            return self._err(
                "This repeater keeps its key in identity_file: replace that file by hand.", 409
            )
        previous = {
            k: repeater.get(k) for k in ("identity_key", "node_name", "latitude", "longitude")
        }
        try:
            self._keep_previous_identity(previous)
        except OSError as exc:
            return self._err(f"The current identity could not be set aside first: {exc}", 500)
        repeater["identity_key"] = bytes.fromhex(node["_private_key"])
        repeater["node_name"] = node["name"]
        if node["latitude"] is not None and node["longitude"] is not None:
            repeater["latitude"] = node["latitude"]
            repeater["longitude"] = node["longitude"]
        if not api.config_manager.save_to_file():
            repeater.update(previous)
            return self._err("The configuration could not be saved; nothing was changed.", 500)
        # The identity of the repeater itself is read at start: a restart makes it effective.
        return self._ok(
            {"taken_over_as": "repeater", "name": node["name"], "restart_required": True}
        )
