"""The wired bridge port: the firmware's RS232 bridge frames, never the same packet twice."""

import asyncio
import hashlib
import socket

from repeater import bridge_port
from repeater.bridge_port import BridgePort, FrameReader, fletcher16, frame


class Packet:
    def __init__(self, raw):
        self.raw = raw

    def write_to(self):
        return self.raw


def key(raw):
    # Like a repeater: the path (here, the first byte) is not part of what a packet is.
    return hashlib.sha256(raw[1:]).hexdigest() if len(raw) > 1 else None


def a_free_port():
    # Never the default port: on a node in service, the real bridge port holds it.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def make(config=None, clock=None):
    got = []
    port = BridgePort(
        config if config is not None else {"bridge_port": {"enabled": True, "port": a_free_port()}},
        deliver=got.append,
        packet_hash=key,
        **({"clock": clock} if clock else {}),
    )
    return port, got


def test_it_is_off_unless_turned_on_and_stays_on_the_loopback_by_default():
    assert bridge_port.settings({}) == {"enabled": False, "host": "127.0.0.1", "port": 5058}
    assert (
        bridge_port.settings({"bridge_port": {"enabled": "yes", "port": "x", "host": ""}})[
            "enabled"
        ]
        is False
    )
    assert bridge_port.settings({"bridge_port": {"enabled": True, "port": 99999}})["port"] == 5058
    assert bridge_port.settings(
        {"bridge_port": {"enabled": True, "port": 6000, "host": "::1"}}
    ) == {"enabled": True, "host": "::1", "port": 6000}


def test_the_frames_are_the_firmware_s():
    # Fletcher-16 as in MeshCore's BridgeBase: "abcde" -> 0xC8F0.
    assert fletcher16(b"abcde") == 0xC8F0
    assert frame(b"abcde") == b"\xc0\x3e\x00\x05abcde\xc8\xf0"


def test_a_stream_is_cut_into_frames_whatever_the_reads_and_bad_frames_are_skipped():
    good, other = frame(b"\x15\x00hello"), frame(b"\x15\x00world")
    bad = bytearray(frame(b"\x15\x00broken"))
    bad[-1] ^= 0xFF
    too_long = b"\xc0\x3e\xff\xff"
    stream = b"\x00\xc0" + good + bytes(bad) + too_long + other
    reader, out = FrameReader(), []
    for i in range(0, len(stream), 3):
        out += list(reader.feed(stream[i : i + 3]))
    assert out == [b"\x15\x00hello", b"\x15\x00world"]


def test_what_this_node_sends_goes_down_the_wire_once_and_what_comes_up_is_heard_once():
    async def scenario():
        port, heard = make()
        assert await port.start() is True
        where = port._server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", where)
        await asyncio.sleep(0.05)

        port.on_packet_sent(Packet(b"\x01payload-a"))
        port.on_packet_sent(Packet(b"\x02payload-a"))  # the same packet, with a longer path
        port.on_packet_sent(Packet(b"\x01payload-b"))
        got = await asyncio.wait_for(reader.readexactly(len(frame(b"\x01payload-a")) * 2), 2)
        assert list(FrameReader().feed(got)) == [b"\x01payload-a", b"\x01payload-b"]

        writer.write(
            frame(b"\x01from-the-wire") + frame(b"\x03from-the-wire") + frame(b"\x01payload-a")
        )
        await writer.drain()
        await asyncio.sleep(0.1)
        # Heard once; and what this node sent does not come back to it.
        assert heard == [b"\x01from-the-wire"]
        # What came up the wire is not sent back down when the node repeats it.
        port.on_packet_sent(Packet(b"\x09from-the-wire"))
        await asyncio.sleep(0.05)
        assert (
            port.status()["sent"] == 2
            and port.status()["received"] == 1
            and port.status()["dropped"] == 2
        )
        assert port.status()["connected"] == 1
        writer.close()
        await asyncio.sleep(0.05)
        assert port.status()["connected"] == 0
        await port.stop()

    asyncio.run(asyncio.wait_for(scenario(), 10))


class Heard:
    def __init__(self, ingress=None):
        self._rx_radio_id = ingress


def test_the_wire_is_told_at_once_what_this_node_hears_on_a_radio():
    async def scenario():
        port, _ = make()
        await port.start()
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", port._server.sockets[0].getsockname()[1]
        )
        await asyncio.sleep(0.05)
        raw = b"\x01heard-on-the-air"
        port.on_packet_heard(Heard("radio0"), raw, {})
        port.on_packet_heard(
            Heard("radio0"), b"\x02heard-on-the-air", {}
        )  # another copy of the same flood
        port.on_packet_heard(
            Heard(bridge_port.INGRESS_ID), b"\x01from-the-wire", {}
        )  # the wire knows
        port.on_packet_heard(Heard(), b"\x01", {})  # not a packet
        port.on_packet_heard(None, None, None)
        got = await asyncio.wait_for(reader.readexactly(10), 2)
        assert got == b"\xc0\x3d" + bytes.fromhex(key(raw))[:8]
        # The packet itself still goes down when the node repeats it: the notice is not the packet.
        port.on_packet_sent(Packet(b"\x03heard-on-the-air"))
        assert await asyncio.wait_for(
            reader.readexactly(len(frame(b"\x03heard-on-the-air"))), 2
        ) == frame(b"\x03heard-on-the-air")
        # A frame reader takes a notice for noise between two frames.
        assert list(FrameReader().feed(got + frame(b"abc"))) == [b"abc"]
        writer.close()
        await port.stop()

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_nothing_is_kept_for_a_wire_nobody_holds_and_the_bridge_never_breaks_a_send():
    port, heard = make()
    port.on_packet_sent(Packet(b"\x01nobody-listens"))
    assert port.status()["sent"] == 0 and port._seen == {}
    port._clients.add(object())  # a writer that fails
    port.on_packet_sent(Packet(b"\x01x"))
    port.on_packet_sent(None)
    port.on_packet_sent(Packet(b"\x01" + bytes(300)))
    assert heard == []


def test_turned_off_it_opens_nothing():
    async def scenario():
        port, _ = make(config={})
        assert await port.start() is False and port.status()["open"] is False
        await port.stop()

    asyncio.run(scenario())


def test_a_packet_is_forgotten_after_a_while_and_the_memory_stays_bounded(monkeypatch):
    t = [0.0]
    port, heard = make(clock=lambda: t[0])
    port._from_wire(b"\x01again")
    port._from_wire(b"\x01again")
    t[0] = bridge_port.SEEN_SECONDS + 1
    port._from_wire(b"\x01again")
    assert heard == [b"\x01again", b"\x01again"]
    monkeypatch.setattr(bridge_port, "SEEN_MAX", 50)
    for i in range(400):
        port._from_wire(b"\x01" + str(i).encode())
    assert len(port._seen) <= 50


def test_the_library_still_has_the_two_doors_the_bridge_uses():
    """The bridge hooks the dispatcher by name: a library update that renames them must fail here."""
    import inspect

    from openhop_core.node.dispatcher import Dispatcher

    assert callable(getattr(Dispatcher, "set_packet_sent_callback", None))
    entry = getattr(Dispatcher, "_process_received_packet", None)
    assert callable(entry)
    assert {"data", "rssi", "snr", "rx_radio_id"} <= set(inspect.signature(entry).parameters)
    assert callable(getattr(Dispatcher, "add_raw_packet_subscriber", None))
