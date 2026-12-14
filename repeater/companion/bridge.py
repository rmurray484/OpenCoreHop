"""
Repeater CompanionBridge with SQLite-backed preference persistence.

Persists full NodePrefs as a JSON blob so companion settings (including
auto-add config) survive repeater restarts. Merge-on-load supports
schema evolution when NodePrefs gains or loses fields.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Mapping
from enum import Enum
from typing import Any, Callable, Optional

from openhop_core.companion import CompanionBridge
from openhop_core.companion.constants import (
    ADV_TYPE_REPEATER,
    ADV_TYPE_SENSOR,
    TELEM_MODE_ALLOW_ALL,
    TELEM_MODE_ALLOW_FLAGS,
    TXT_TYPE_CLI_COMMAND,
    TXT_TYPE_CLI_DATA,
)
from openhop_core.companion.models import MessageEvent
from openhop_core.node.handlers.protocol_request import (
    REQ_TYPE_GET_TELEMETRY_DATA,
    SERVER_RESPONSE_DELAY_MS,
    ProtocolRequestHandler,
)
from openhop_core.protocol.cayenne_lpp import TELEM_CHANNEL_SELF, encode_temperature, encode_voltage
from openhop_core.protocol.constants import (
    PAYLOAD_TYPE_REQ,
    TELEM_PERM_BASE,
    TELEM_PERM_ENVIRONMENT,
    TELEM_PERM_LOCATION,
)

from repeater import __version__ as repeater_version

logger = logging.getLogger("RepeaterCompanionBridge")

# How long stop() lets queued history rows be written: inside the daemon's 5 s
# shutdown step.
_HISTORY_FLUSH_TIMEOUT_SEC = 3.0


def _prefs_bytes_from_json(value: Any) -> bytes:
    """Restore a ``bytes`` NodePrefs field from JSON (hex string from :func:`_to_json_safe`)."""
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return b""
        try:
            return bytes.fromhex(s)
        except ValueError:
            logger.debug("Invalid hex for prefs bytes field (prefix %r)", s[:32])
            return b""
    return b""


def _to_json_safe(value: Any) -> Any:
    """Convert a value to a JSON-serializable form (avoids TypeError from enums, bytes, etc.)."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, (list, tuple)):
        return [_to_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {k: _to_json_safe(v) for k, v in value.items()}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _to_json_safe(getattr(value, f.name)) for f in dataclasses.fields(value)}
    return value


class _Requester:
    """A contact of the companion, as the request handler needs to see one.

    Path and flags are read from the contact as it is now; the replay watermark
    (``last_timestamp``) is kept here, for as long as the companion runs.
    """

    def __init__(self, contact) -> None:
        self.contact = contact
        self.last_timestamp = 0

    @property
    def public_key(self) -> bytes:
        return self.contact.public_key_bytes

    @property
    def flags(self) -> int:
        return int(getattr(self.contact, "flags", 0) or 0)

    @property
    def out_path(self) -> bytes:
        return bytes(getattr(self.contact, "out_path", b"") or b"")

    @property
    def out_path_len(self) -> int:
        return getattr(self.contact, "out_path_len", -1)


class _CompanionRequestHandler(ProtocolRequestHandler):
    """A companion answers a telemetry request and nothing else (firmware onContactRequest)."""

    async def _handle_request(
        self, client, timestamp: int, req_type: int, req_data: bytes, packet=None
    ):
        handler = self.request_handlers.get(req_type)
        payload = handler(client, timestamp, req_data) if handler else None
        if payload is None:
            return None
        return timestamp.to_bytes(4, "little") + bytes(payload)


class RepeaterCompanionBridge(CompanionBridge):
    """CompanionBridge that persists and loads prefs (full NodePrefs) via SQLite JSON blob."""

    # OpenCoreHop: a callable handing back what the node's modem last said about
    # itself (temperature_c, supply_mv), or None. Set by the daemon. It must not block.
    modem_vitals: Optional[Callable[[], Optional[Mapping[str, Any]]]] = None

    # OpenCoreHop: a callable saying whether an operator banned a key on the whole
    # node: (key, count) -> bool, where count says a packet of that key was just
    # dropped, for the ban to show how many. Set by the daemon. Without it, nobody
    # is banned.
    key_banned: Optional[Callable[[bytes, bool], bool]] = None

    def __init__(
        self,
        identity,
        packet_injector: Callable[..., Any],
        node_name: str = "pyMC",
        adv_type: int = 1,
        max_contacts: int = 1000,
        max_channels: int = 40,
        offline_queue_size: int = 512,
        radio_config: Optional[dict] = None,
        authenticate_callback: Optional[Callable[..., tuple[bool, int]]] = None,
        initial_contacts: Optional[Any] = None,
        *,
        radio_settings_getter: Optional[Callable[[], Mapping[str, Any]]] = None,
        max_tx_power_getter: Optional[Callable[[], Optional[int]]] = None,
        sqlite_handler=None,
        companion_hash: str = "",
        on_prefs_saved: Optional[Callable[[str], None]] = None,
        message_history: bool = False,
    ) -> None:
        self._sqlite_handler = sqlite_handler
        self._companion_hash = companion_hash
        self._on_prefs_saved = on_prefs_saved
        self.message_history = bool(message_history and sqlite_handler)
        # History rows wait here while another connection holds SQLite's write lock
        # (a VACUUM, a purge): as many as the offline queue holds by default.
        self._history_queue: asyncio.Queue = asyncio.Queue(maxsize=512)
        self._history_writer: Optional[asyncio.Task] = None
        # Set by retire(): the companion was deleted, so nothing more is recorded.
        self._retired = False
        super().__init__(
            identity=identity,
            packet_injector=packet_injector,
            node_name=node_name,
            adv_type=adv_type,
            max_contacts=max_contacts,
            max_channels=max_channels,
            offline_queue_size=offline_queue_size,
            radio_config=radio_config,
            authenticate_callback=authenticate_callback,
            initial_contacts=initial_contacts,
            radio_settings_getter=radio_settings_getter,
            max_tx_power_getter=max_tx_power_getter,
        )
        self._install_request_handler(identity)
        # The companion CLI's `ver` names the openHop software; add the repeater
        # ahead of the core. An older core has no companion CLI to tell.
        add_version = getattr(getattr(self, "cli", None), "add_software_version", None)
        if callable(add_version):
            try:
                add_version("repeater", repeater_version)
            except Exception as e:
                # Cosmetic: never let it stop the companion loading.
                logger.warning("Could not register the repeater version with the CLI: %s", e)
        if self.message_history:
            # Subscribed here rather than in the frame server's persistence hook:
            # core calls that only for a message the offline queue kept, and the
            # queue keeps none at offline_queue_size 0 or when full of direct ones.
            self.on_message_event(self._record_history)
            self.on_channel_message_event(self._record_history)
            self.on_channel_data_event(self._record_history)
            # What every client sends. An older core does not report it.
            on_message_sent = getattr(self, "on_message_sent", None)
            if callable(on_message_sent):
                on_message_sent(self._record_sent)
            # OpenCoreHop: when a sent message is confirmed, so the console can
            # show it as delivered.
            on_send_confirmed = getattr(self, "on_send_confirmed", None)
            if callable(on_send_confirmed):
                on_send_confirmed(self._record_ack)

    # -- what a companion hosted here is not ---------------------------------------------
    #
    # OpenCoreHop, compared with MeshCore's companion firmware 1.18.0 on a real board.

    def get_custom_vars(self) -> dict[str, str]:
        """No custom variable: they are a board's sensor settings, and there is no board."""
        return {}

    def set_custom_var(self, name: str, value: str) -> bool:
        """Refuse every custom variable, as firmware refuses one it does not know.

        Firmware's companion takes only what its sensors expose (``gps`` on a
        board that has one) and answers ERR_CODE_ILLEGAL_ARG for any other name.
        Whatever name came was kept and listed here: an app then showed settings
        for hardware that is not there.
        """
        return False

    async def send_logout(self, pub_key: bytes) -> bool:
        """Nothing goes on the air at a logout.

        Firmware's companion frees its own connection slot (stopConnection) and
        sends nothing; the frame server has already done the same. The core went
        on to build a "logout" text for the server, which no MeshCore server
        knows, and failed on the way with an error in the journal at every logout.
        """
        return True

    # -- a key banned on the whole node --------------------------------------------------
    #
    # OpenCoreHop. A companion hosted here is one of the node's devices: what an
    # operator banned on the whole node gets nothing from it either. Its messages are
    # not handed to the app, its remote commands are not run, its requests are not
    # answered, and its adverts never make it a contact. The contact the owner may
    # already have stays in the app: taking it out is the owner's to decide.

    def _is_banned(self, key, count: bool = True) -> bool:
        check = self.key_banned
        if not callable(check) or not key:
            return False
        try:
            return check(bytes(key), count) is True
        except Exception as exc:
            logger.debug("Ban check failed: %s", exc)
            return False

    @staticmethod
    def _key_from_hex(value) -> bytes:
        try:
            return bytes.fromhex(value) if isinstance(value, str) else bytes(value or b"")
        except (ValueError, TypeError):
            return b""

    async def _handle_new_message(self, data: dict) -> None:
        if self._is_banned(self._key_from_hex(data.get("contact_pubkey", ""))):
            logger.debug("Message of a key banned on the whole node: not delivered")
            return
        await super()._handle_new_message(data)

    async def _handle_node_discovered(self, data: dict) -> None:
        if self._is_banned(self._key_from_hex(data.get("public_key", ""))):
            return
        await super()._handle_node_discovered(data)

    # -- a contact asks this companion for its telemetry ---------------------------------
    #
    # OpenCoreHop. The core hands a companion its messages, adverts, paths and
    # responses, but had no one to answer a request: a companion hosted here stayed
    # silent where a device running MeshCore's companion firmware answers, when its
    # owner allows it (companion_radio MyMesh::onContactRequest).

    def _install_request_handler(self, identity) -> None:
        self._requesters: dict[bytes, _Requester] = {}
        self._replies: set = set()
        handler = _CompanionRequestHandler(
            local_identity=identity,
            contacts=None,
            get_clients_fn=self._requesters_with_hash,
            request_handlers={REQ_TYPE_GET_TELEMETRY_DATA: self._answer_telemetry},
            log_fn=logger.debug,
        )

        async def on_request(packet):
            result = await handler(packet)
            response = getattr(result, "response", None)
            if response is not None and not self._retired:
                # Sent a moment later, as a server's reply is, without holding up
                # the router that handed us the request.
                task = asyncio.get_running_loop().create_task(self._send_reply(response))
                self._replies.add(task)
                task.add_done_callback(self._replies.discard)
            return result

        self._handlers[PAYLOAD_TYPE_REQ] = on_request

    def _requesters_with_hash(self, src_hash: int) -> list:
        """The contacts whose key starts with this byte: only a contact is answered."""
        found = []
        for contact in self.contacts.get_all():
            key = contact.public_key_bytes
            if not key or key[0] != src_hash:
                continue
            if self._is_banned(key, count=False):
                continue  # banned on the whole node: as if it were no contact at all
            requester = self._requesters.get(key)
            if requester is None:
                requester = self._requesters[key] = _Requester(contact)
            requester.contact = contact
            found.append(requester)
        return found

    def _telemetry_permissions(self, requester, req_data: bytes) -> int:
        """What this contact may be told, as the firmware works it out.

        Each of base, location and environment is denied, allowed to all, or
        allowed to the contacts flagged for it (the flags sit one bit up, the
        lowest being "favourite"). The request then narrows it with its own
        inverse mask.
        """
        allowed_by_flags = requester.flags >> 1
        permissions = 0
        for mode, bit in (
            (getattr(self.prefs, "telemetry_mode_base", 0), TELEM_PERM_BASE),
            (getattr(self.prefs, "telemetry_mode_location", 0), TELEM_PERM_LOCATION),
            (getattr(self.prefs, "telemetry_mode_environment", 0), TELEM_PERM_ENVIRONMENT),
        ):
            if mode == TELEM_MODE_ALLOW_ALL:
                permissions |= bit
            elif mode == TELEM_MODE_ALLOW_FLAGS:
                permissions |= allowed_by_flags & bit
        inverse_mask = req_data[0] if req_data else 0
        return permissions & ~inverse_mask & 0xFF

    def _modem_figure(self, key: str) -> Optional[float]:
        getter = self.modem_vitals
        if not callable(getter):
            return None
        try:
            vitals = getter()
        except Exception as exc:
            logger.debug("Could not read modem vitals: %s", exc)
            return None
        value = vitals.get(key) if isinstance(vitals, Mapping) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    def _answer_telemetry(self, requester, timestamp: int, req_data: bytes) -> Optional[bytes]:
        """CayenneLPP for a contact allowed the base telemetry; None, and silence, otherwise.

        The companion lives on the node's modem board: its supply voltage, then
        that board's processor temperature, as the firmware gives its own.
        """
        if not self._telemetry_permissions(requester, req_data) & TELEM_PERM_BASE:
            return None
        millivolts = self._modem_figure("supply_mv")
        lpp = bytearray(
            encode_voltage(
                TELEM_CHANNEL_SELF, millivolts / 1000.0 if millivolts and millivolts > 0 else 0.0
            )
        )
        lpp.extend(self.board_temperature_lpp())
        return bytes(lpp)

    def board_temperature_lpp(self) -> bytes:
        """The modem board's processor temperature as CayenneLPP; nothing when it is not known.

        What follows the voltage in the firmware's telemetry, whether a contact
        asks over the mesh or the app connected to the companion asks for the
        companion's own.
        """
        temperature = self._modem_figure("temperature_c")
        if temperature is None:
            return b""
        return encode_temperature(TELEM_CHANNEL_SELF, temperature)

    async def _send_reply(self, response) -> None:
        try:
            await asyncio.sleep(SERVER_RESPONSE_DELAY_MS / 1000.0)
            if not self._retired:
                await self._send_packet(response, wait_for_ack=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Telemetry reply not sent: %s", exc)

    def _record_history(self, event) -> None:
        """Record a received MessageEvent, ChannelMessageEvent or ChannelDataEvent.

        A field the event type lacks takes the value the frame queue stores for it.
        """
        # CLI traffic is remote administration, not conversation, and a reply can
        # echo a secret: MeshCore's CommonCLI answers "password <new>" with
        # "password now: <new>". Core does not report the CLI commands sent.
        if getattr(event, "txt_type", 0) in (TXT_TYPE_CLI_DATA, TXT_TYPE_CLI_COMMAND):
            return
        if isinstance(event, MessageEvent) and self._is_admin_only_peer(
            getattr(event, "sender_key", b"")
        ):
            return
        msg = {
            "sender_key": getattr(event, "sender_key", b""),
            "txt_type": getattr(event, "txt_type", 0),
            "timestamp": getattr(event, "timestamp", 0),
            "text": getattr(event, "text", ""),
            "is_channel": not isinstance(event, MessageEvent),
            "channel_idx": getattr(event, "channel_idx", 0),
            "path_len": event.path_len,
            "sender_prefix": getattr(event, "sender_prefix", b""),
            "snr": event.snr,
            "rssi": event.rssi,
            "channel_data_type": getattr(event, "data_type", 0),
            "channel_data_payload": getattr(event, "payload", b""),
            "packet_hash": event.packet_hash,
        }
        self._queue_history(msg)

    def _record_sent(self, event) -> None:
        """Record a SentMessageEvent, whose sender is this companion."""
        if event.channel_idx is None and self._is_admin_only_peer(event.recipient_key):
            return
        msg = {
            "sender_key": self.get_public_key(),
            "recipient_key": event.recipient_key or b"",
            "txt_type": event.txt_type,
            "timestamp": event.timestamp,
            "text": event.text,
            "is_channel": event.channel_idx is not None,
            "channel_idx": event.channel_idx or 0,
            "expected_ack": event.expected_ack,
        }
        self._queue_history(msg)

    def _record_ack(self, crc, trip_ms=0, *_args, **_kwargs) -> None:
        """Queue the ACK of a sent message behind the row it confirms.

        Through the same queue as the rows, so an ACK that arrives before its
        message is written still finds it.
        """
        if isinstance(crc, (bytes, bytearray)):
            crc = int.from_bytes(crc, "little")
        try:
            self._queue_history({"_ack": int(crc), "_trip_ms": int(trip_ms or 0)})
        except (TypeError, ValueError):
            logger.debug("Companion %s: unreadable ACK %r", self._companion_hash, crc)

    def _is_admin_only_peer(self, public_key) -> bool:
        """True for a repeater or sensor contact: every direct text with one is CLI.

        MeshCore's repeater and sensor still run a TXT_TYPE_PLAIN message as a
        CLI command (legacy CLI), so "password <new>" or "set ro.password <new>"
        can arrive as plain text, and neither node holds a conversation.
        """
        if not public_key:
            return False
        try:
            contact = self.contacts.get_by_key(bytes(public_key))
        except Exception:
            return False
        return getattr(contact, "adv_type", None) in (ADV_TYPE_REPEATER, ADV_TYPE_SENSOR)

    def _queue_history(self, msg: dict) -> None:
        """Queue a row for the history writer.

        Synchronous so that core, which awaits each callback in turn, sends the
        packet and runs later callbacks without waiting for SQLite. The row
        carries the purge generation it was queued under, so a purge that
        overtakes it in the queue is not undone by its write.
        """
        if self._retired:
            return
        if self._history_writer is None:
            self._history_writer = asyncio.create_task(self._write_history())
        try:
            self._history_queue.put_nowait(
                (self.get_public_key(), msg, self._sqlite_handler.history_generation)
            )
        except asyncio.QueueFull:
            logger.warning(
                "Companion %s: message history queue full (%d), dropping a message",
                self._companion_hash,
                self._history_queue.maxsize,
            )

    async def _write_history(self) -> None:
        """Write queued rows in order."""
        while True:
            public_key, msg, generation = await self._history_queue.get()
            if "_ack" in msg:
                await asyncio.to_thread(
                    self._sqlite_handler.companion_record_ack,
                    public_key,
                    msg["_ack"],
                    msg["_trip_ms"],
                )
            else:
                await asyncio.to_thread(
                    self._sqlite_handler.companion_record_history, public_key, msg, generation
                )
            self._history_queue.task_done()

    async def stop(self) -> None:
        """Stop, then give queued history rows _HISTORY_FLUSH_TIMEOUT_SEC to be written.

        The writer is left running: the router still delivers messages while it
        drains, after the bridges stop, and asyncio.run() ends the writer with the loop.
        """
        await super().stop()
        if self._history_writer is None:
            return
        try:
            await asyncio.wait_for(self._history_queue.join(), _HISTORY_FLUSH_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            logger.warning(
                "Companion %s: %d message(s) not written to the history before stopping",
                self._companion_hash,
                # The writer holds the row it is trying to write.
                self._history_queue.qsize() + 1,
            )

    async def retire(self) -> None:
        """Stop for good, as when the companion is deleted.

        stop() leaves the history writer running for the router's drain at
        shutdown. A deleted companion gets no more messages, so after the same
        flush its writer is ended, and an event that still arrives starts none.
        """
        await self.stop()
        self._retired = True
        writer, self._history_writer = self._history_writer, None
        if writer is not None:
            writer.cancel()
            try:
                await writer
            except asyncio.CancelledError:
                pass

    def _save_prefs(self) -> None:
        """Persist full NodePrefs as JSON to SQLite."""
        if not self._sqlite_handler or not self._companion_hash:
            return
        try:
            prefs_dict = dataclasses.asdict(self.prefs)
            prefs_safe = _to_json_safe(prefs_dict)
            self._sqlite_handler.companion_save_prefs(str(self._companion_hash), prefs_safe)
            if self._on_prefs_saved:
                try:
                    self._on_prefs_saved(self.prefs.node_name)
                except Exception as e:
                    logger.warning("Failed to sync node_name to config: %s", e)
        except Exception as e:
            logger.warning("Failed to persist companion prefs: %s", e)

    def _load_prefs(self) -> None:
        """Load prefs from SQLite JSON and merge into self.prefs (only known keys)."""
        if not self._sqlite_handler or not self._companion_hash:
            return
        try:
            stored = self._sqlite_handler.companion_load_prefs(self._companion_hash)
            if not stored or not isinstance(stored, dict):
                return
            for key, value in stored.items():
                if not hasattr(self.prefs, key):
                    continue
                current = getattr(self.prefs, key)
                try:
                    if value is None:
                        continue
                    if isinstance(current, bytes):
                        setattr(self.prefs, key, _prefs_bytes_from_json(value))
                        continue
                    if isinstance(current, bool):
                        setattr(self.prefs, key, bool(value))
                    elif isinstance(current, int):
                        setattr(self.prefs, key, int(value))
                    elif isinstance(current, float):
                        setattr(self.prefs, key, float(value))
                    elif isinstance(current, str):
                        setattr(self.prefs, key, str(value))
                    else:
                        setattr(self.prefs, key, value)
                except (TypeError, ValueError) as e:
                    logger.debug("Skip prefs key %r: %s", key, e)
        except Exception as e:
            logger.warning("Failed to load companion prefs: %s", e)
