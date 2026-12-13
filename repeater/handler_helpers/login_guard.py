"""OpenCoreHop: a limit on login attempts by radio, and a record of who came in.

MeshCore has no such limit. A wrong password gets no reply, and a client may send as
many as the air carries: a repeater or a room is as safe as its password is long.
This guard stands in front of the access list of every device the node hosts (the
repeater's and each room's, each one apart, as real devices would be):

- a key that gives ``max_failures`` wrong passwords within ``window_seconds`` is
  ignored for ``block_seconds``: its requests are not examined, right password or not;
- a new key costs nothing to make, so wrong passwords also count for the device as a
  whole: after ``brake_failures`` of them the device examines one password per
  ``brake_interval_seconds`` for ``brake_seconds``, whatever key sends it;
- a request without a password never counts, and is never slowed down: it is let in
  or not by the device's settings, and guesses nothing;
- a key that already holds admin rights on the device is never slowed or blocked:
  nobody else can send from it, and its owner needs no password;
- an operator can ban a key for good, and lift any block;
- an operator can ban a key on the whole node at once (``ban_everywhere``): every
  device hosted here ignores it, and so does the node itself for every packet that
  names its sender by key (see ``PacketRouter``).

Every login, refusal, block and command goes to an access log kept per device, and so
does what an operator does to the device's access from the web console. A request the
guard ignores leaves no line of its own (whoever sends them would fill the log): the
block or the brake that ignored it says how many there were.
"""

import contextvars
import logging
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Callable, Optional

from .acl import REFUSED_BAD_PASSWORD, REFUSED_DEFAULT_PASSWORD

logger = logging.getLogger("LoginGuard")

EVENT_LOGIN = "login"
EVENT_REFUSED = "login_refused"
EVENT_BLOCKED = "blocked"
EVENT_BLOCK_ENDED = "block_ended"
EVENT_BRAKE_ON = "brake_on"
EVENT_BRAKE_OFF = "brake_off"
EVENT_BANNED = "banned"
EVENT_UNBLOCKED = "unblocked"
EVENT_COMMAND = "command"
EVENT_COMMAND_REFUSED = "command_refused"
EVENT_ACCESS_GRANTED = "access_granted"
EVENT_ACCESS_REMOVED = "access_removed"

# How an event reached the device: by radio, from the web console in a browser, from
# the node's own command-line tool, or from a program holding an API token.
VIA_RADIO = "radio"
VIA_WEB = "web"
VIA_CLI = "cli"
VIA_API = "api"

# What admit() answers when a request is not to be examined.
IGNORED_BANNED = "banned"
IGNORED_BLOCKED = "blocked"
IGNORED_BRAKED = "braked"
IGNORED_COPY = "copy"

# A refusal that counts against the sender: a password that was tried and was wrong.
# Asking in without a password where guests are not let in guesses nothing: people may
# do it as often as they like, they just do not get in. A replayed request, a full
# table or a room without passwords say nothing of what the sender knows either.
COUNTED_REFUSALS = frozenset({REFUSED_BAD_PASSWORD, REFUSED_DEFAULT_PASSWORD})

# Keys remembered per device. The brake keeps the real number far below this: once
# it is on, at most a few new keys a minute get as far as being remembered.
MAX_TRACKED_KEYS = 512

# OpenCoreHop: the name under which bans that hold on the whole node, and the log
# of them, are stored, where a device has its public key, and the name the web API
# takes for "every device": no key can be this, and no device is named so.
NODE_DEVICE = "*"
NODE_LABEL = "Whole node"


@dataclass(frozen=True)
class GuardSettings:
    enabled: bool = True
    max_failures: int = 5
    window_seconds: int = 600
    block_seconds: int = 900
    brake_failures: int = 10
    brake_seconds: int = 900
    brake_interval_seconds: int = 20

    @classmethod
    def from_config(cls, config) -> "GuardSettings":
        """``repeater.security.login_guard``; a value that is not a positive whole number keeps the default."""
        section = {}
        if isinstance(config, dict):
            security = (config.get("repeater") or {}).get("security") or {}
            section = security.get("login_guard") or {}
        if not isinstance(section, dict):
            section = {}
        values = {}
        for name in (
            "max_failures",
            "window_seconds",
            "block_seconds",
            "brake_failures",
            "brake_seconds",
            "brake_interval_seconds",
        ):
            value = section.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                values[name] = value
            elif value is not None:
                logger.warning(
                    "Ignoring repeater.security.login_guard.%s=%r: not a positive whole number",
                    name,
                    value,
                )
        return cls(enabled=section.get("enabled", True) is not False, **values)


@dataclass(frozen=True)
class Heard:
    """How a request arrived, for the access log. None where nothing was measured."""

    rssi: Optional[int] = None
    snr: Optional[float] = None
    hops: Optional[int] = None
    route: Optional[str] = None


def heard_from_packet(packet) -> Heard:
    """The signal and the route of a received packet. A level of 0 is no measure."""
    try:
        rssi = getattr(packet, "rssi", None)
        measured = isinstance(rssi, (int, float)) and not isinstance(rssi, bool) and rssi < 0
        snr = getattr(packet, "snr", None) if measured else None
        return Heard(
            rssi=int(rssi) if measured else None,
            snr=round(float(snr), 2) if isinstance(snr, (int, float)) else None,
            hops=int(packet.get_path_hash_count()),
            route="flood" if packet.is_route_flood() else "direct",
        )
    except Exception:
        return Heard()


# The packet a login or a command came in, for the code that examines it further
# down the call: the core's handlers pass the credentials on, not the packet.
current_packet: contextvars.ContextVar = contextvars.ContextVar("login_guard_packet", default=None)


class _Hold:
    """A key the device ignores: blocked for a while, or banned until lifted."""

    __slots__ = ("since", "until", "reason", "by", "ignored", "last_attempt")

    def __init__(self, since: float, until: Optional[float], reason: str, by: Optional[str] = None):
        self.since = since  # wall clock, for display
        self.until = until  # guard clock; None for a ban
        self.reason = reason
        self.by = by
        self.ignored = 0
        self.last_attempt: Optional[float] = None  # wall clock


class _Device:
    def __init__(self, key_hex: str, label: str, device_type: str):
        self.key_hex = key_hex
        self.label = label
        self.device_type = device_type
        # Guard-clock times of each key's counted failures, oldest first.
        self.failures: "OrderedDict[bytes, deque]" = OrderedDict()
        # The newest sender timestamp examined for each key. A request that is not
        # newer is a copy (another path, a retransmission) or a replay, and neither
        # is a new attempt: nobody can make a key fail by sending again the wrong
        # passwords its owner once typed.
        self.examined: "OrderedDict[bytes, int]" = OrderedDict()
        self.blocks: dict = {}
        self.bans: dict = {}
        # Counted failures of keys without admin rights, all keys together.
        self.recent_failures: deque = deque()
        self.brake_until = 0.0
        self.brake_since = 0.0  # wall clock
        self.brake_last_examined: Optional[float] = None
        self.brake_ignored = 0


class LoginGuard:
    def __init__(
        self,
        store=None,
        settings: Optional[GuardSettings] = None,
        clock: Optional[Callable[[], float]] = None,
        wall_clock: Optional[Callable[[], float]] = None,
    ):
        self._store = store
        self.settings = settings or GuardSettings()
        # Delays run on a clock that never jumps: a node without a battery clock
        # starts in the past and leaps forward when it gets the time.
        self._clock = clock or time.monotonic
        self._wall = wall_clock or time.time
        self._lock = threading.RLock()
        self._devices: dict = {}
        # Keys banned on the whole node: {client key: _Hold}. Loaded here, so they
        # hold from the first packet after a restart.
        self._node = _Device(NODE_DEVICE, NODE_LABEL, "node")
        if store is not None:
            try:
                for row in store.load_access_bans(NODE_DEVICE):
                    hold = _Hold(
                        row["created_at"], None, row.get("reason") or "", row.get("created_by")
                    )
                    self._node.bans[bytes.fromhex(row["client_pubkey"])] = hold
            except Exception as e:
                logger.error("Could not load the bans that hold on the whole node: %s", e)

    # ------------------------------------------------------------------
    # Devices
    # ------------------------------------------------------------------

    def register_device(self, key_hex: str, label: str, device_type: str) -> None:
        """Start guarding a device, or rename one already guarded. Its stored bans are loaded."""
        key_hex = key_hex.lower()
        with self._lock:
            device = self._devices.get(key_hex)
            if device is not None:
                device.label = label
                device.device_type = device_type
                return
            device = _Device(key_hex, label, device_type)
            self._devices[key_hex] = device
            if self._store is None:
                return
            try:
                for row in self._store.load_access_bans(key_hex):
                    hold = _Hold(
                        row["created_at"], None, row.get("reason") or "", row.get("created_by")
                    )
                    device.bans[bytes.fromhex(row["client_pubkey"])] = hold
            except Exception as e:
                logger.error("Could not load the bans of '%s': %s", label, e)

    def forget_device(self, key_hex: str, delete_bans: bool = False) -> None:
        """Stop guarding a device; with ``delete_bans``, it was deleted and its bans go with it."""
        key_hex = key_hex.lower()
        with self._lock:
            self._devices.pop(key_hex, None)
        if delete_bans and self._store is not None:
            try:
                self._store.delete_access_bans(key_hex)
            except Exception as e:
                logger.error("Could not delete the bans of a removed device: %s", e)

    def move_device(self, old_key_hex: str, new_key_hex: str, label: str) -> None:
        """A device was given a new key or a new name: its log and its bans follow it."""
        old_key_hex, new_key_hex = old_key_hex.lower(), new_key_hex.lower()
        with self._lock:
            device = self._devices.pop(old_key_hex, None)
            if device is not None:
                device.key_hex = new_key_hex
                device.label = label
                self._devices[new_key_hex] = device
        if self._store is not None:
            try:
                self._store.move_access_identity(old_key_hex, new_key_hex, label)
            except Exception as e:
                logger.error("Could not move the access log of '%s': %s", label, e)

    # ------------------------------------------------------------------
    # Logins
    # ------------------------------------------------------------------

    def admit(
        self,
        device_key_hex: str,
        client_key: bytes,
        sender_timestamp: int,
        holds_admin: bool,
        has_password: bool = True,
    ) -> Optional[str]:
        """None when the request is to be examined, else why it is ignored (``IGNORED_*``)."""
        device_key_hex = device_key_hex.lower()
        client_key = bytes(client_key)
        with self._lock:
            # Banned on the whole node: whatever the device, guarded or not.
            everywhere = self._node.bans.get(client_key)
            if everywhere is not None:
                self._count_ignored(everywhere)
                return IGNORED_BANNED
            device = self._devices.get(device_key_hex)
            if device is None:
                return None
            now = self._clock()
            # A ban is the operator's word: it holds even with the limit switched off.
            ban = device.bans.get(client_key)
            if ban is not None:
                self._count_ignored(ban)
                return IGNORED_BANNED
            newest = device.examined.get(client_key)
            if newest is not None and sender_timestamp <= newest:
                return IGNORED_COPY
            if self.settings.enabled and not holds_admin:
                block = device.blocks.get(client_key)
                if block is not None:
                    if now < block.until:
                        self._count_ignored(block)
                        return IGNORED_BLOCKED
                    self._end_block(device, client_key, block)
                # The slow-down rations passwords: a request that carries none is
                # not one of them, and does not take a password's turn.
                if has_password and self._brake_is_on(device, now):
                    last = device.brake_last_examined
                    if last is not None and now - last < self.settings.brake_interval_seconds:
                        device.brake_ignored += 1
                        return IGNORED_BRAKED
                    device.brake_last_examined = now
            self._remember(device.examined, client_key, sender_timestamp)
            return None

    def record_login(
        self,
        device_key_hex: str,
        client_key: bytes,
        success: bool,
        refusal: Optional[str],
        role: Optional[str],
        holds_admin: bool,
        heard: Optional[Heard] = None,
    ) -> None:
        """Write the outcome of an examined request, and count it if it was a failure."""
        device_key_hex = device_key_hex.lower()
        client_key = bytes(client_key)
        with self._lock:
            device = self._devices.get(device_key_hex)
            if device is None:
                return
            if success:
                device.failures.pop(client_key, None)
                self._log(device, EVENT_LOGIN, client_key=client_key, role=role, heard=heard)
                return
            if not self.settings.enabled or holds_admin or refusal not in COUNTED_REFUSALS:
                # Written, not counted (0, where an older line that says nothing has
                # NULL). The role says why when the key holds admin rights.
                self._log(
                    device,
                    EVENT_REFUSED,
                    client_key=client_key,
                    role="admin" if holds_admin else role,
                    detail=refusal or "",
                    heard=heard,
                    failures=0,
                )
                return
            now = self._clock()
            window_start = now - self.settings.window_seconds
            # Before this failure is counted: a brake that has run out ends here,
            # and the count starts again.
            brake_was_on = self._brake_is_on(device, now)

            times = device.failures.get(client_key)
            if times is None:
                times = deque()
                self._remember(device.failures, client_key, times)
            times.append(now)
            while times and times[0] < window_start:
                times.popleft()
            # The line says where the key stands: "failure 3 of 5".
            self._log(
                device,
                EVENT_REFUSED,
                client_key=client_key,
                role=role,
                detail=refusal or "",
                heard=heard,
                failures=len(times),
            )
            if len(times) >= self.settings.max_failures:
                device.failures.pop(client_key, None)
                reason = (
                    f"{self.settings.max_failures} wrong passwords in "
                    f"{_minutes(self.settings.window_seconds)}"
                )
                device.blocks[client_key] = _Hold(
                    self._wall(), now + self.settings.block_seconds, reason
                )
                self._log(
                    device,
                    EVENT_BLOCKED,
                    client_key=client_key,
                    detail=f"{reason}: ignored for {_minutes(self.settings.block_seconds)}",
                )
                logger.warning(
                    "Login guard: %s blocked on '%s' for %s (%s)",
                    client_key[:6].hex(),
                    device.label,
                    _minutes(self.settings.block_seconds),
                    reason,
                )

            device.recent_failures.append(now)
            while device.recent_failures and device.recent_failures[0] < window_start:
                device.recent_failures.popleft()
            if len(device.recent_failures) >= self.settings.brake_failures:
                device.brake_until = now + self.settings.brake_seconds
                if not brake_was_on:
                    device.brake_since = self._wall()
                    device.brake_last_examined = now
                    device.brake_ignored = 0
                    detail = (
                        f"{len(device.recent_failures)} wrong passwords in "
                        f"{_minutes(self.settings.window_seconds)}, all keys together: one "
                        f"password examined per {self.settings.brake_interval_seconds} s for "
                        f"{_minutes(self.settings.brake_seconds)}"
                    )
                    self._log(device, EVENT_BRAKE_ON, detail=detail)
                    logger.warning("Login guard: '%s' slowed down: %s", device.label, detail)

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    def record_command(
        self,
        device_key_hex: str,
        client_key: bytes,
        command: str,
        reply: str = "",
        refused: bool = False,
        role: Optional[str] = None,
        heard: Optional[Heard] = None,
    ) -> None:
        """Write a console command sent by radio. ``command`` and ``reply`` come already masked."""
        with self._lock:
            device = self._devices.get(device_key_hex.lower())
            if device is None:
                return
            detail = command if not reply else f"{command} => {reply}"
            self._log(
                device,
                EVENT_COMMAND_REFUSED if refused else EVENT_COMMAND,
                client_key=bytes(client_key),
                role=role,
                detail=detail[:300],
                heard=heard,
            )

    # ------------------------------------------------------------------
    # The operator
    # ------------------------------------------------------------------

    def record_console(
        self,
        device_key_hex: str,
        event: str,
        actor: str,
        client_key: Optional[bytes] = None,
        role: Optional[str] = None,
        detail: str = "",
        via: str = VIA_WEB,
    ) -> None:
        """Write what an operator did to a device without the radio: a key given a role
        or removed from its access list, a command typed in the terminal. ``via`` says
        from where: the web console, the node's command line, a program with a token."""
        with self._lock:
            device = self._devices.get(device_key_hex.lower())
            if device is None:
                return
            self._log(
                device,
                event,
                client_key=bytes(client_key) if client_key is not None else None,
                actor=actor,
                via=via,
                role=role,
                detail=detail[:300],
            )

    def status(self, device_key_hex: str) -> Optional[dict]:
        """Who the device ignores now, and whether it is slowed down. None for an unknown device."""
        with self._lock:
            device = self._devices.get(device_key_hex.lower())
            if device is None:
                return None
            now = self._clock()
            wall = self._wall()
            for client_key, block in list(device.blocks.items()):
                if now >= block.until:
                    self._end_block(device, client_key, block)
            brake_on = self._brake_is_on(device, now)
            held = []
            for kind, holds in (("banned", device.bans), ("blocked", device.blocks)):
                for client_key, hold in holds.items():
                    held.append(
                        {
                            "client_pubkey": client_key.hex(),
                            "kind": kind,
                            "reason": hold.reason,
                            "by": hold.by,
                            "since": hold.since,
                            "until": None if hold.until is None else wall + (hold.until - now),
                            "ignored": hold.ignored,
                            "last_attempt": hold.last_attempt,
                        }
                    )
            held.sort(key=lambda entry: entry["since"], reverse=True)
            return {
                "enabled": self.settings.enabled,
                "held": held,
                "brake": {
                    "active": brake_on,
                    "since": device.brake_since if brake_on else None,
                    "until": wall + (device.brake_until - now) if brake_on else None,
                    "ignored": device.brake_ignored if brake_on else 0,
                    "interval_seconds": self.settings.brake_interval_seconds,
                },
                "settings": {
                    "max_failures": self.settings.max_failures,
                    "window_seconds": self.settings.window_seconds,
                    "block_seconds": self.settings.block_seconds,
                    "brake_failures": self.settings.brake_failures,
                    "brake_seconds": self.settings.brake_seconds,
                    "brake_interval_seconds": self.settings.brake_interval_seconds,
                },
            }

    def ban(
        self, device_key_hex: str, client_key: bytes, reason: str, by: str, via: str = VIA_WEB
    ) -> bool:
        """Ignore a key on a device until an operator lifts it. Raises if it cannot be stored."""
        client_key = bytes(client_key)
        with self._lock:
            device = self._devices.get(device_key_hex.lower())
            if device is None:
                return False
            hold = _Hold(self._wall(), None, reason, by)
            if self._store is not None:
                # Stored first: a ban that a restart would lift is not one.
                self._store.upsert_access_ban(
                    device.key_hex, client_key.hex(), reason, hold.since, by
                )
            previous = device.blocks.pop(client_key, None)
            if previous is not None:
                hold.ignored = previous.ignored
                hold.last_attempt = previous.last_attempt
            device.bans[client_key] = hold
            device.failures.pop(client_key, None)
            self._log(device, EVENT_BANNED, client_key=client_key, actor=by, via=via, detail=reason)
            return True

    def unblock(self, device_key_hex: str, client_key: bytes, by: str, via: str = VIA_WEB) -> bool:
        """Lift a block or a ban. False when the key was held by neither."""
        client_key = bytes(client_key)
        with self._lock:
            device = self._devices.get(device_key_hex.lower())
            if device is None:
                return False
            if client_key in device.bans and self._store is not None:
                self._store.delete_access_ban(device.key_hex, client_key.hex())
            hold = device.bans.pop(client_key, None)
            kind = "ban"
            if hold is None:
                hold = device.blocks.pop(client_key, None)
                kind = "block"
            if hold is None:
                return False
            device.failures.pop(client_key, None)
            detail = f"{kind} lifted" + (
                f"; {_requests(hold.ignored)} ignored meanwhile" if hold.ignored else ""
            )
            self._log(
                device, EVENT_UNBLOCKED, client_key=client_key, actor=by, via=via, detail=detail
            )
            return True

    # ------------------------------------------------------------------
    # The whole node
    # ------------------------------------------------------------------

    def banned_everywhere(self, client_key: bytes) -> bool:
        """Whether an operator banned this key on the whole node."""
        with self._lock:
            return bytes(client_key) in self._node.bans

    def ignore_if_banned_everywhere(self, client_key: bytes) -> bool:
        """True, and one more packet counted against the ban, when the key is banned everywhere.

        For what the node drops outside a login: an advert, a request that names
        its sender, a message to a companion hosted here.
        """
        with self._lock:
            hold = self._node.bans.get(bytes(client_key))
            if hold is None:
                return False
            self._count_ignored(hold)
            return True

    def ban_everywhere(self, client_key: bytes, reason: str, by: str, via: str = VIA_WEB) -> None:
        """Ban a key on the whole node until an operator lifts it. Raises if it cannot be stored."""
        client_key = bytes(client_key)
        with self._lock:
            hold = _Hold(self._wall(), None, reason, by)
            if self._store is not None:
                # Stored first: a ban that a restart would lift is not one.
                self._store.upsert_access_ban(NODE_DEVICE, client_key.hex(), reason, hold.since, by)
            previous = self._node.bans.get(client_key)
            if previous is not None:
                hold.ignored = previous.ignored
                hold.last_attempt = previous.last_attempt
            self._node.bans[client_key] = hold
            for device in self._devices.values():
                # The ban covers them all: a block that would end by itself says less.
                device.blocks.pop(client_key, None)
                device.failures.pop(client_key, None)
            self._log(
                self._node, EVENT_BANNED, client_key=client_key, actor=by, via=via, detail=reason
            )

    def lift_everywhere(self, client_key: bytes, by: str, via: str = VIA_WEB) -> bool:
        """Lift a ban that held on the whole node. False when the key was not banned there.

        A ban on one device, given apart, stays: it was another decision.
        """
        client_key = bytes(client_key)
        with self._lock:
            if client_key not in self._node.bans:
                return False
            if self._store is not None:
                self._store.delete_access_ban(NODE_DEVICE, client_key.hex())
            hold = self._node.bans.pop(client_key)
            detail = "ban lifted" + (
                f"; {_packets(hold.ignored)} ignored meanwhile" if hold.ignored else ""
            )
            self._log(
                self._node, EVENT_UNBLOCKED, client_key=client_key, actor=by, via=via, detail=detail
            )
            return True

    def node_status(self) -> dict:
        """The keys banned on the whole node, newest first."""
        with self._lock:
            held = [
                {
                    "client_pubkey": client_key.hex(),
                    "kind": "banned",
                    "reason": hold.reason,
                    "by": hold.by,
                    "since": hold.since,
                    "until": None,
                    "ignored": hold.ignored,
                    "last_attempt": hold.last_attempt,
                }
                for client_key, hold in self._node.bans.items()
            ]
        held.sort(key=lambda entry: entry["since"], reverse=True)
        return {"held": held}

    def release_brake(self, device_key_hex: str, by: str, via: str = VIA_WEB) -> bool:
        """Let a slowed-down device examine every request again. False when it was not slowed."""
        with self._lock:
            device = self._devices.get(device_key_hex.lower())
            if device is None or not self._brake_is_on(device, self._clock()):
                return False
            self._end_brake(device, actor=by, via=via)
            return True

    # ------------------------------------------------------------------
    # Internals (all under the lock)
    # ------------------------------------------------------------------

    def _count_ignored(self, hold: _Hold) -> None:
        hold.ignored += 1
        hold.last_attempt = self._wall()

    def _end_block(self, device: _Device, client_key: bytes, block: _Hold) -> None:
        device.blocks.pop(client_key, None)
        if block.ignored:
            self._log(
                device,
                EVENT_BLOCK_ENDED,
                client_key=client_key,
                detail=f"{_requests(block.ignored)} ignored during the block",
            )

    def _brake_is_on(self, device: _Device, now: float) -> bool:
        """True while the device is slowed down; ends a brake that has run out."""
        if not device.brake_until:
            return False
        if now < device.brake_until:
            return True
        self._end_brake(device)
        return False

    def _end_brake(
        self, device: _Device, actor: Optional[str] = None, via: str = VIA_RADIO
    ) -> None:
        detail = f"{_requests(device.brake_ignored)} ignored while slowed down"
        device.brake_until = 0.0
        device.brake_last_examined = None
        device.brake_ignored = 0
        device.recent_failures.clear()
        self._log(device, EVENT_BRAKE_OFF, actor=actor, via=via, detail=detail)

    @staticmethod
    def _remember(table: OrderedDict, key: bytes, value) -> None:
        table[key] = value
        table.move_to_end(key)
        while len(table) > MAX_TRACKED_KEYS:
            table.popitem(last=False)

    def _log(
        self,
        device: _Device,
        event: str,
        client_key: Optional[bytes] = None,
        actor: Optional[str] = None,
        via: str = VIA_RADIO,
        role: Optional[str] = None,
        detail: str = "",
        heard: Optional[Heard] = None,
        failures: Optional[int] = None,
    ) -> None:
        """Write one line of the access log. A log that cannot be written never stops a login."""
        if self._store is None:
            return
        heard = heard or Heard()
        try:
            self._store.add_access_event(
                timestamp=self._wall(),
                identity_pubkey=device.key_hex,
                identity_label=device.label,
                event=event,
                via=via,
                client_pubkey=client_key.hex() if client_key is not None else None,
                actor=actor,
                role=role,
                detail=detail,
                rssi=heard.rssi,
                snr=heard.snr,
                hops=heard.hops,
                route=heard.route,
                failures=failures,
            )
        except Exception as e:
            logger.error("Could not write the access log of '%s': %s", device.label, e)


def _requests(count: int) -> str:
    return "1 request" if count == 1 else f"{count} requests"


def _packets(count: int) -> str:
    return "1 packet" if count == 1 else f"{count} packets"


def _minutes(seconds: int) -> str:
    if seconds % 60:
        return f"{seconds} s"
    return f"{seconds // 60} min"
