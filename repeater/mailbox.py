"""Private messages kept for a node that is away (OpenCoreHop).

A private message for a node that is out of range is lost: the sender tries a
few times, then gives up, and nothing takes it up again. This repeater keeps
such messages and sends them again when it hears the destination.

It works on the packets themselves, so it covers every private message this
repeater sends or relays, whoever wrote it. The repeater cannot read them (they
are encrypted end to end) and does not need to: it keeps the packet as it went
out and puts it on the air again, unchanged. The destination answers the sender
exactly as it would have the first time.

What it can know without reading:

* who it is for and who it is from, as one-byte hashes at the head of the packet;
* that the destination looked away: in the minutes after the message nothing
  was heard from it, and no acknowledgement or returned path went by. Having
  heard it a moment before proves nothing: a node that has just been switched
  off is exactly the case this is for;
* that the destination is back: a packet from it is heard.

What is never kept: a message to or from a repeater, a room server or a sensor
(that is remote administration: a command must not run again days later), and a
message for one of this node's own identities (it has been delivered here).

Off unless turned on, because it transmits.
"""

import asyncio
import json
import logging
import os
import random
import time
from pathlib import Path
from typing import Awaitable, Callable, Iterable, Optional

logger = logging.getLogger("Mailbox")

CONFIG_KEY = "mailbox"
FILE_NAME = "mailbox.json"

PAYLOAD_TXT_MSG = 2
PAYLOAD_ACK = 3
PAYLOAD_PATH = 8
ROUTES_FLOOD = (0, 1)  # transport flood, flood
ROUTES_DIRECT = (2, 3)  # direct, transport direct

DEFAULT_KEEP_DAYS = 7
MIN_KEEP_DAYS = 1
MAX_KEEP_DAYS = 30
MAX_HELD = 200
MAX_HELD_PER_DESTINATION = 20
MAX_ATTEMPTS = 6

# After a message, how long a sign of delivery is waited for before it is kept.
SETTLE_SECONDS = 180.0
# Two messages of the same length between the same nodes this close together
# are one message and its retries: only the last is kept.
RETRY_GAP_SECONDS = 120.0
# After sending a kept message again, how long its acknowledgement is waited for.
ACK_WAIT_SECONDS = 45.0
# Not sent again to the same destination sooner than this.
RETRY_AFTER_SECONDS = 600.0
# Between two kept messages sent in a row.
SPACING_SECONDS = 6.0
# A message written on this node and the packet that carries it are told to the
# box separately, a moment apart: they are paired when this close together.
PAIRING_SECONDS = 10.0
# Several repeaters may keep the same message. Each waits a random moment before
# sending it again, so that the first to send is heard by the others, which then
# stand back and wait for the acknowledgement with it.
STAGGER_SECONDS = 15.0
TICK_SECONDS = 5.0

STATE_WAITING = "waiting"
STATE_SENT = "sent"  # sent again, acknowledgement awaited
STATE_DELIVERED = "delivered"
STATE_EXPIRED = "expired"


def settings(config: Optional[dict]) -> dict:
    block = (config or {}).get(CONFIG_KEY)
    block = block if isinstance(block, dict) else {}
    try:
        days = int(block.get("keep_days", DEFAULT_KEEP_DAYS))
    except (TypeError, ValueError):
        days = DEFAULT_KEEP_DAYS
    days = max(MIN_KEEP_DAYS, min(days, MAX_KEEP_DAYS))
    return {"enabled": block.get("enabled") is True, "keep_days": days}


def _hash(value) -> Optional[str]:
    """A node hash as the packet records spell it: two upper-case hex digits."""
    if isinstance(value, str) and value.strip():
        return value.strip().upper()[:2]
    return None


def prepare_for_replay(packet, local_hash_bytes: bytes, encode_path_len: Callable[[int, int], int]) -> bool:
    """Give a packet kept as it was received the path it had when this node relayed it.

    A flood gets this node's hash at the end of its path; a direct packet loses
    its first hop, which is this node. Returns False when the packet cannot be
    relayed that way (it was not for this node to relay).
    """
    size = packet.get_path_hash_size()
    ours = bytes(local_hash_bytes[:size])
    path = bytes(packet.path or b"")
    hops = len(path) // size if size else 0
    if packet.is_route_flood():
        if hops >= 63:
            return False
        packet.path = bytearray(path + ours)
        packet.path_len = encode_path_len(size, hops + 1)
        return True
    if packet.is_route_direct():
        if hops < 1 or path[:size] != ours:
            return False
        packet.path = bytearray(path[size:])
        packet.path_len = encode_path_len(size, hops - 1)
        return True
    return False


class Mailbox:
    """Keeps the private messages whose destination looked away, and sends them again on its return."""

    def __init__(
        self,
        config: dict,
        storage_dir,
        send: Callable[[dict], Awaitable[bool]],
        *,
        infrastructure_hashes: Optional[Callable[[], Iterable[str]]] = None,
        local_hashes: Optional[Callable[[], Iterable[str]]] = None,
        clock: Callable[[], float] = time.time,
    ):
        self.config = config
        self.path = Path(storage_dir) / FILE_NAME if storage_dir else None
        self._send = send
        self._infrastructure = infrastructure_hashes or (lambda: ())
        self._local = local_hashes or (lambda: ())
        self._clock = clock
        self._heard: dict = {}  # hash -> when a packet from it was last heard
        self._pending: list = []  # messages still inside their settle window
        self._held: list = []  # messages kept
        self._next_id = 1
        # Packet hashes this box has kept: the same packet heard or sent again is not a new message.
        self._known: dict = {}
        # Messages written on this node: (src, dst) -> (when, the acknowledgement it expects).
        self._expected: dict = {}
        self._dirty = False
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self.delivered_count = 0
        self.expired_count = 0
        self._load()

    # -- persistence ---------------------------------------------------------

    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            logger.warning("Kept messages not read: %s", exc)
            return
        rows = data.get("held") if isinstance(data, dict) else None
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or not all(k in row for k in ("t", "src", "dst", "raw")):
                continue
            row.setdefault("attempts", 0)
            row.setdefault("last_try", 0.0)
            row["state"] = STATE_WAITING  # a restart forgets an awaited acknowledgement
            row["id"] = self._next_id
            self._next_id += 1
            self._held.append(row)
            if row.get("hash"):
                self._known[row["hash"]] = row["t"]
        if isinstance(data, dict):
            self.delivered_count = int(data.get("delivered", 0) or 0)
            self.expired_count = int(data.get("expired", 0) or 0)

    def _body(self) -> Optional[dict]:
        """What goes in the file, taken on the event loop; None when nothing changed."""
        if not self.path or not self._dirty:
            return None
        self._dirty = False
        return {
            "held": [
                {k: row.get(k) for k in ("t", "src", "dst", "raw", "hash", "ack", "length", "received", "attempts", "last_try")}
                for row in self._held
            ],
            "delivered": self.delivered_count,
            "expired": self.expired_count,
        }

    def _write(self, body: dict) -> None:
        """Write the file. May run off the event loop: it only touches `body`."""
        try:
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(body, handle, separators=(",", ":"))
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except OSError as exc:
            logger.warning("Kept messages not written: %s", exc)
            self._dirty = True

    def save(self) -> None:
        body = self._body()
        if body is not None:
            self._write(body)

    # -- what a request sees -------------------------------------------------

    def status(self) -> dict:
        now = self._clock()
        return {
            **settings(self.config),
            "settling": len(self._pending),
            "held": [
                {
                    "id": row["id"],
                    "since": row["t"],
                    "from": row["src"],
                    "to": row["dst"],
                    "attempts": row["attempts"],
                    "last_try": row["last_try"] or None,
                    "state": row["state"],
                    "to_last_heard": self._heard.get(row["dst"]),
                    "age_seconds": int(now - row["t"]),
                }
                for row in self._held
            ],
            "delivered": self.delivered_count,
            "expired": self.expired_count,
        }

    def forget(self, message_id: int) -> bool:
        """Drop one kept message, by hand."""
        before = len(self._held)
        self._held = [row for row in self._held if row["id"] != message_id]
        if len(self._held) != before:
            self._dirty = True
            return True
        return False

    # -- messages written on this node ----------------------------------------

    def note_sent(self, sender_key, recipient_key, expected_ack) -> None:
        """A companion of this node sent a private message: here is the acknowledgement it expects.

        For these messages delivery is then known exactly, instead of guessed
        from an acknowledgement that names nobody. Never raises.
        """
        try:
            src = _hash(bytes(sender_key)[:1].hex())
            dst = _hash(bytes(recipient_key)[:1].hex())
            if isinstance(expected_ack, (bytes, bytearray)):
                ack = bytes(expected_ack)[:4].hex()
            else:
                ack = (int(expected_ack) & 0xFFFFFFFF).to_bytes(4, "little").hex()
        except (TypeError, ValueError):
            return
        if not src or not dst or ack == "00000000":
            return
        now = self._clock()
        self._expected = {k: v for k, v in self._expected.items() if now - v[0] <= PAIRING_SECONDS}
        self._expected[(src, dst)] = (now, ack)
        for row in self._pending:
            if row["src"] == src and row["dst"] == dst and not row["received"] and now - row["t"] <= PAIRING_SECONDS:
                row["ack"] = ack

    # -- every packet the repeater records passes here ------------------------

    def observe(self, record: dict) -> None:
        """Take note of one packet record. Cheap, and never raises."""
        try:
            self._observe(record)
        except Exception as exc:  # noqa: BLE001 - the recorder must not suffer from this
            logger.debug("Packet not examined: %s", exc)

    def _observe(self, record: dict) -> None:
        if not settings(self.config)["enabled"] or not isinstance(record, dict):
            return
        now = self._clock()
        kind = record.get("type")
        src = _hash(record.get("src_hash"))
        dst = _hash(record.get("dst_hash"))
        received = record.get("rssi") is not None

        if received and src:
            self._heard[src] = now
            self._back(src)

        if kind == PAYLOAD_PATH and received and src and dst:
            # The destination returning its path to the sender: it got the message.
            self._delivered(lambda row: row["dst"] == src and row["src"] == dst, "its path came back")
        elif kind == PAYLOAD_ACK and received:
            code = str(record.get("payload") or "")[:8].lower()
            exact = len(code) == 8 and any(row.get("ack") == code for row in self._pending + self._held)
            if exact:
                # The acknowledgement of a message written on this node: known for certain.
                self._delivered(lambda row: row.get("ack") == code, "its own acknowledgement came back", sure=True)
            else:
                # An acknowledgement names nobody: it is credited to what was just sent,
                # but never to a message whose own acknowledgement is known.
                self._delivered(
                    lambda row: not row.get("ack")
                    and (
                        now - row.get("last_try", row["t"]) <= ACK_WAIT_SECONDS
                        if row.get("state") == STATE_SENT
                        else now - row["t"] <= ACK_WAIT_SECONDS
                    ),
                    "an acknowledgement went by",
                )
        elif kind == PAYLOAD_TXT_MSG:
            self._message(record, now, src, dst, received)

    def _message(self, record: dict, now: float, src, dst, received: bool) -> None:
        if not src or not dst or record.get("is_duplicate") or not record.get("transmitted"):
            return
        raw = record.get("raw_packet")
        if not isinstance(raw, str) or not raw:
            return
        infrastructure = {h.upper()[:2] for h in self._infrastructure() if isinstance(h, str)}
        local = {h.upper()[:2] for h in self._local() if isinstance(h, str)}
        if src in infrastructure or dst in infrastructure or dst in local:
            return
        packet_hash = record.get("packet_hash") or raw
        if packet_hash in self._known:
            # A message this box keeps or kept, on the air again. Heard from
            # another repeater that keeps it too: that one has just sent it, so
            # this box does not, and waits for the acknowledgement with it.
            if received:
                for row in self._held:
                    if row.get("hash") == packet_hash and row["state"] == STATE_WAITING:
                        row["state"] = STATE_SENT
                        row["last_try"] = now
                        row.pop("go_at", None)
                        logger.info(
                            "Kept message from %s to %s sent again by another repeater: standing back",
                            row["src"],
                            row["dst"],
                        )
            return
        length = record.get("length") or len(raw) // 2
        # A retry of the message before: it replaces it.
        self._pending = [
            row
            for row in self._pending
            if not (
                row["src"] == src
                and row["dst"] == dst
                and row["length"] == length
                and now - row["t"] <= RETRY_GAP_SECONDS
            )
        ]
        row = {"t": now, "src": src, "dst": dst, "raw": raw, "hash": packet_hash, "length": length, "received": received}
        noted = self._expected.get((src, dst))
        if not received and noted and now - noted[0] <= PAIRING_SECONDS:
            row["ack"] = noted[1]
        self._pending.append(row)

    def _back(self, who: str) -> None:
        """A packet from `who` was heard: what waits for it may go, and nothing new is kept for it."""
        self._pending = [row for row in self._pending if row["dst"] != who]

    def _delivered(self, matches: Callable[[dict], bool], why: str, sure: bool = False) -> None:
        self._pending = [row for row in self._pending if not matches(row)]
        kept = []
        for row in self._held:
            if (sure or row["state"] == STATE_SENT) and matches(row):
                self.delivered_count += 1
                self._dirty = True
                logger.info(
                    "Kept message from %s to %s delivered after %d min (%s)",
                    row["src"],
                    row["dst"],
                    int((self._clock() - row["t"]) / 60),
                    why,
                )
            else:
                kept.append(row)
        self._held = kept

    # -- the clock -----------------------------------------------------------

    def _settle(self, now: float) -> None:
        """Messages past their settle window with no sign of delivery are kept."""
        still = []
        for row in self._pending:
            if now - row["t"] < SETTLE_SECONDS:
                still.append(row)
                continue
            for_same = [held for held in self._held if held["dst"] == row["dst"]]
            if len(self._held) >= MAX_HELD or len(for_same) >= MAX_HELD_PER_DESTINATION:
                logger.warning("Message from %s to %s not kept: the box is full", row["src"], row["dst"])
                continue
            held = {**row, "id": self._next_id, "attempts": 0, "last_try": 0.0, "state": STATE_WAITING}
            self._next_id += 1
            self._held.append(held)
            self._known[row["hash"]] = now
            self._dirty = True
            logger.info("Message from %s to %s kept: %s looks away", row["src"], row["dst"], row["dst"])
        self._pending = still

    def _expire(self, now: float) -> None:
        limit = settings(self.config)["keep_days"] * 86400
        self._known = {h: t for h, t in self._known.items() if now - t <= limit + 86400}
        kept = []
        for row in self._held:
            if row["state"] == STATE_SENT and now - row["last_try"] > ACK_WAIT_SECONDS:
                row["state"] = STATE_WAITING  # no acknowledgement: it waits for the next occasion
                row.pop("go_at", None)
            if now - row["t"] > limit or row["attempts"] >= MAX_ATTEMPTS:
                self.expired_count += 1
                self._dirty = True
                logger.info("Kept message from %s to %s given up", row["src"], row["dst"])
                continue
            kept.append(row)
        self._held = kept

    def due(self, now: float) -> list:
        """The kept messages to send again now, oldest first: their destination has just been heard."""
        out = []
        for row in self._held:
            if row["state"] != STATE_WAITING:
                continue
            last = self._heard.get(row["dst"])
            if last is None or last <= row["t"] or last <= row["last_try"]:
                continue  # not heard since the message, or since the last try
            if row["last_try"] and now - row["last_try"] < RETRY_AFTER_SECONDS:
                continue
            # Not at once: a random moment first, in case another repeater sends it.
            if "go_at" not in row:
                row["go_at"] = now + random.uniform(0.0, STAGGER_SECONDS)
            if now < row["go_at"]:
                continue
            out.append(row)
        return sorted(out, key=lambda row: row["t"])

    async def step(self) -> int:
        """One turn of the clock. Returns how many kept messages were sent again."""
        if not settings(self.config)["enabled"]:
            return 0
        now = self._clock()
        self._settle(now)
        self._expire(now)
        sent = 0
        for row in self.due(now):
            if row not in self._held:
                continue
            ok = False
            try:
                ok = bool(await self._send(row))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a radio that is being restarted
                logger.warning("Kept message not sent again: %s", exc)
            row["attempts"] += 1
            row.pop("go_at", None)
            row["last_try"] = self._clock()
            self._dirty = True
            if ok:
                row["state"] = STATE_SENT
                sent += 1
                logger.info(
                    "Kept message from %s to %s sent again (try %d): %s is back",
                    row["src"],
                    row["dst"],
                    row["attempts"],
                    row["dst"],
                )
                await asyncio.sleep(SPACING_SECONDS)
        return sent

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._running = True
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._running = False
        task, self._task = self._task, None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self.save()

    async def _run(self) -> None:
        while self._running:
            try:
                await self.step()
                body = self._body()
                if body is not None:
                    await asyncio.to_thread(self._write, body)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error("Mailbox: %s", exc, exc_info=True)
            await asyncio.sleep(TICK_SECONDS)
