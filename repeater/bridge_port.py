"""A wired bridge between repeaters (OpenCoreHop).

MeshCore repeaters can be joined by a wire as well as by radio: the firmware has
a bridge (RS232, ESP-NOW) that hands every packet the repeater sends to the
other end of the wire, and treats every packet coming up the wire as heard.
Two repeaters joined that way behave as two neighbours.

This is the same bridge for an OpenCoreHop node, with a local TCP socket as the
wire. It is separate from the radios: a node with one antenna or with several
has its bridge port besides them.

Frames are those of the firmware's RS232 bridge, byte for byte:

    0xC0 0x3E | length (2 bytes, big-endian) | packet | Fletcher-16 (2 bytes, big-endian)

Like the firmware's, the bridge never sends the same packet twice, and never
sends back what came from the wire.

One addition, towards the wire only: when this node hears a packet on a radio,
it says so at once, before it has decided to repeat it:

    0xC0 0x3D | the packet's hash (8 bytes)

The other end can then hold back its own copy of that packet instead of sending
it up for nothing. A firmware bridge at the other end takes these bytes for
noise between two frames and skips them.

    bridge_port:
      enabled: true
      host: 127.0.0.1     # the loopback address: whatever is at the other end runs on this machine
      port: 5058

Off unless turned on.
"""

import asyncio
import logging
import struct
import time
from typing import Callable, Dict, Optional, Set

logger = logging.getLogger("BridgePort")

CONFIG_KEY = "bridge_port"
MAGIC = b"\xc0\x3e"
HEARD_MAGIC = b"\xc0\x3d"
HEARD_SECONDS = 30.0
# MAX_TRANS_UNIT + 1 in the firmware.
MAX_PACKET = 256
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5058
MAX_CLIENTS = 4
SEEN_SECONDS = 600.0
SEEN_MAX = 4000
# The label a packet from the bridge carries where a packet from a radio carries the radio's id.
INGRESS_ID = "bridge"
# A packet from the wire has no signal level. These stand for "heard well".
# OpenCoreHop: one convention for every link that does not go through a radio, the
# wire of this port and the inside of the node alike (an advert an identity hosted
# here sends is reported to the brokers at this level, see PacketRecord).
WIRE_RSSI = -60
WIRE_SNR = 10.0


def settings(config: Optional[dict]) -> dict:
    block = (config or {}).get(CONFIG_KEY)
    block = block if isinstance(block, dict) else {}
    try:
        port = int(block.get("port", DEFAULT_PORT))
    except (TypeError, ValueError):
        port = DEFAULT_PORT
    if not 1 <= port <= 65535:
        port = DEFAULT_PORT
    host = block.get("host")
    return {
        "enabled": block.get("enabled") is True,
        "host": host if isinstance(host, str) and host else DEFAULT_HOST,
        "port": port,
    }


def fletcher16(data: bytes) -> int:
    sum1 = sum2 = 0
    for byte in data:
        sum1 = (sum1 + byte) % 255
        sum2 = (sum2 + sum1) % 255
    return (sum2 << 8) | sum1


def heard_notice(key: str) -> bytes:
    return HEARD_MAGIC + bytes.fromhex(key)[:8].ljust(8, b"\0")


def frame(packet: bytes) -> bytes:
    return MAGIC + struct.pack(">H", len(packet)) + packet + struct.pack(">H", fletcher16(packet))


class FrameReader:
    """Cuts a byte stream into bridge frames, as the firmware does: a bad frame is skipped."""

    def __init__(self):
        self._buffer = bytearray()

    def feed(self, data: bytes):
        self._buffer += data
        while True:
            start = self._buffer.find(MAGIC)
            if start < 0:
                # Keep a trailing 0xC0: its 0x3E may be in the next read.
                del self._buffer[: max(0, len(self._buffer) - 1)]
                return
            if start:
                del self._buffer[:start]
            if len(self._buffer) < 4:
                return
            (length,) = struct.unpack(">H", self._buffer[2:4])
            if length > MAX_PACKET:
                del self._buffer[:2]
                continue
            total = 4 + length + 2
            if len(self._buffer) < total:
                return
            packet = bytes(self._buffer[4 : 4 + length])
            (checksum,) = struct.unpack(">H", self._buffer[4 + length : total])
            if checksum != fletcher16(packet):
                del self._buffer[:2]
                continue
            del self._buffer[:total]
            yield packet


class BridgePort:
    def __init__(
        self,
        config: dict,
        *,
        deliver: Callable[[bytes], None],
        packet_hash: Callable[[bytes], Optional[str]],
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self._deliver = deliver
        self._packet_hash = packet_hash
        self._clock = clock
        self._clients: Set[asyncio.StreamWriter] = set()
        self._seen: Dict[str, float] = {}
        self._noticed: Dict[str, float] = {}
        self._server: Optional[asyncio.AbstractServer] = None
        self.sent = 0  # packets handed to the wire
        self.received = 0  # packets taken from the wire
        self.dropped = 0  # duplicates and unreadable frames

    # -- duplicates ----------------------------------------------------------

    def _first_time(self, key: str) -> bool:
        now = self._clock()
        last = self._seen.get(key)
        if last is not None and now - last <= SEEN_SECONDS:
            return False
        if len(self._seen) >= SEEN_MAX:
            limit = now - SEEN_SECONDS
            self._seen = {k: t for k, t in self._seen.items() if t >= limit}
            if len(self._seen) >= SEEN_MAX:
                for old in sorted(self._seen, key=self._seen.get)[: SEEN_MAX // 10]:
                    del self._seen[old]
        self._seen[key] = now
        return True

    # -- towards the wire ----------------------------------------------------

    def on_packet_sent(self, packet) -> None:
        """Called for every packet this node sends. Never raises."""
        try:
            if not self._clients:
                return
            raw = bytes(packet.write_to())
            if len(raw) > MAX_PACKET:
                return
            key = self._packet_hash(raw)
            if key is None or not self._first_time(key):
                return  # it came from the wire, or it has already gone down it
            data = frame(raw)
            for writer in list(self._clients):
                try:
                    if writer.transport.get_write_buffer_size() > 256 * 1024:
                        continue  # the other end has stopped reading
                    writer.write(data)
                except (ConnectionError, RuntimeError, AttributeError):
                    self._clients.discard(writer)
            self.sent += 1
        except Exception as exc:  # noqa: BLE001 - sending goes on whatever the bridge does
            logger.debug("Packet not handed to the bridge: %s", exc)

    def on_packet_heard(self, packet, data: bytes = b"", analysis=None) -> None:
        """Called for every packet this node receives, before duplicates are dropped. Never raises."""
        try:
            if not self._clients or getattr(packet, "_rx_radio_id", None) == INGRESS_ID:
                return  # nobody on the wire, or the wire is where it came from
            key = self._packet_hash(bytes(data) if data else bytes(packet.write_to()))
            if key is None:
                return
            now = self._clock()
            last = self._noticed.get(key)
            if last is not None and now - last <= HEARD_SECONDS:
                return  # each copy of a flood is heard: one notice is enough
            if len(self._noticed) > 2000:
                self._noticed = {k: t for k, t in self._noticed.items() if now - t <= HEARD_SECONDS}
            self._noticed[key] = now
            data_out = heard_notice(key)
            for writer in list(self._clients):
                try:
                    writer.write(data_out)
                except (ConnectionError, RuntimeError, AttributeError):
                    self._clients.discard(writer)
        except Exception as exc:  # noqa: BLE001 - reception goes on whatever the bridge does
            logger.debug("Heard notice not sent: %s", exc)

    # -- from the wire -------------------------------------------------------

    def _from_wire(self, raw: bytes) -> None:
        key = self._packet_hash(raw)
        if key is None or not self._first_time(key):
            self.dropped += 1
            return
        self.received += 1
        self._deliver(raw)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        if len(self._clients) >= MAX_CLIENTS:
            logger.warning(
                "Bridge port: %s refused, %d already connected", peer, len(self._clients)
            )
            writer.close()
            return
        self._clients.add(writer)
        logger.info("Bridge port: %s connected", peer)
        frames = FrameReader()
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                for raw in frames.feed(data):
                    self._from_wire(raw)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._clients.discard(writer)
            writer.close()
            logger.info("Bridge port: %s disconnected", peer)

    # -- life ----------------------------------------------------------------

    async def start(self) -> bool:
        current = settings(self.config)
        if not current["enabled"] or self._server is not None:
            return False
        if current["host"] not in ("127.0.0.1", "::1", "localhost"):
            logger.warning(
                "Bridge port listens on %s: anything that reaches it can put packets on the air",
                current["host"],
            )
        self._server = await asyncio.start_server(self._serve, current["host"], current["port"])
        logger.info("Bridge port open on %s:%d", current["host"], current["port"])
        return True

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for writer in list(self._clients):
            writer.close()
        self._clients.clear()

    def status(self) -> dict:
        return {
            **settings(self.config),
            "open": self._server is not None,
            "connected": len(self._clients),
            "sent": self.sent,
            "received": self.received,
            "dropped": self.dropped,
        }
