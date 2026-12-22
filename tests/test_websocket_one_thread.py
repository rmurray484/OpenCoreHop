"""One thread at a time on a browser's connection, and one thread that writes to browsers.

Over HTTPS a browser tab is a TLS connection. The node read it from one thread and wrote
to it from three others, with nothing between them: the encrypted stream broke, healthy
browsers were disconnected, and under load the node ended with a segmentation fault
(2026-12-07). These tests hold what was changed.
"""

import json
import logging
import os
import select
import socket
import ssl
import struct
import threading
import time

import pytest
from ws4py.websocket import WebSocket

from repeater.data_acquisition import guarded_websocket as guarded
from repeater.data_acquisition import websocket_handler as handler
from repeater.data_acquisition.guarded_websocket import GuardedWebSocket

# ── helpers ──────────────────────────────────────────────────────────────────────────


def client_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    """A frame as a browser sends it: masked."""
    mask = os.urandom(4)
    head = bytes([0x80 | opcode, 0x80 | len(payload)])
    assert len(payload) < 126
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


PING = client_frame(json.dumps({"type": "ping"}).encode())


def server_frames(data: bytes):
    """The text payloads of unmasked server frames, and what is left over."""
    out = []
    while len(data) >= 2:
        length, at = data[1] & 0x7F, 2
        if length == 126:
            if len(data) < 4:
                break
            length, at = struct.unpack(">H", data[2:4])[0], 4
        elif length == 127:
            if len(data) < 10:
                break
            length, at = struct.unpack(">Q", data[2:10])[0], 10
        if len(data) < at + length:
            break
        if data[0] & 0x0F == 0x1:
            out.append(data[at : at + length])
        data = data[at + length :]
    return out, data


class Watched:
    """A socket that notices two threads inside it at once."""

    def __init__(self, incoming: bytes = b""):
        self.incoming = bytearray(incoming)
        self.overlaps = 0
        self.sent = 0
        self.writers = set()
        self.closed = 0
        self._inside = 0
        self._guard = threading.Lock()

    def _use(self):
        with self._guard:
            self._inside += 1
            if self._inside > 1:
                self.overlaps += 1
        time.sleep(0.0004)
        with self._guard:
            self._inside -= 1

    def recv(self, size):
        self._use()
        chunk = bytes(self.incoming[:size])
        del self.incoming[:size]
        return chunk

    def sendall(self, data):
        self._use()
        self.sent += 1
        self.writers.add(threading.current_thread().name)

    def pending(self):
        return 0

    def shutdown(self, how):
        self._use()

    def close(self):
        self._use()
        self.closed += 1

    def settimeout(self, value):
        pass

    def fileno(self):
        return 99


class Browser:
    """What the writer needs of a client: a lock, a send, a drop."""

    def __init__(self, user="admin", fails_with=None):
        self.user = user
        self.io_lock = threading.RLock()
        self.fails_with = fails_with
        self.got = []
        self.threads = set()
        self.dropped = 0

    def send(self, message):
        self.threads.add(threading.current_thread().name)
        if self.fails_with is not None:
            raise self.fails_with
        self.got.append(message)

    def drop(self):
        self.dropped += 1

    def _authorized(self):
        # Its credential still stands (openHop revalidates it before each write).
        return True


class Admitted:
    """A credential that still stands, for a PacketWebSocket put in the set by hand."""

    def valid(self):
        return True


def wait_for(condition, seconds=3.0):
    end = time.time() + seconds
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


@pytest.fixture
def writer(monkeypatch):
    """A writer of its own for the test, and an empty set of browsers."""
    outbox = handler._Outbox()
    monkeypatch.setattr(handler, "_outbox", outbox)
    monkeypatch.setattr(handler, "_connected_clients", set())
    outbox.start()
    yield outbox
    outbox.stop()


@pytest.fixture
def tls_pair(tmp_path):
    """A real TLS connection on this machine: (the node's end, the browser's end)."""
    pytest.importorskip("cryptography")
    from repeater.web import tls_setup

    directory = str(tmp_path / "tls")
    os.makedirs(directory)
    tls_setup._make_authority(directory)
    tls_setup._make_server(directory, ["localhost"], ["127.0.0.1"])
    node_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    node_context.load_cert_chain(
        os.path.join(directory, "server.crt"), os.path.join(directory, "server.key")
    )
    browser_context = ssl.create_default_context(cafile=os.path.join(directory, "ca.crt"))

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    raw_browser = socket.create_connection(listener.getsockname())
    raw_node, _ = listener.accept()
    listener.close()
    made = {}
    thread = threading.Thread(
        target=lambda: made.update(node=node_context.wrap_socket(raw_node, server_side=True))
    )
    thread.start()
    browser = browser_context.wrap_socket(raw_browser, server_hostname="localhost")
    thread.join(5)
    yield made["node"], browser
    for end in (browser, made["node"]):
        try:
            end.close()
        except OSError:
            pass


def readable(sock, seconds=2.0) -> bool:
    return bool(select.select([sock], [], [], seconds)[0])


# ── one thread at a time ─────────────────────────────────────────────────────────────


def _hammer(ws, sock, seconds=0.25):
    """Three threads write and one reads, as the node's threads do."""
    stop = time.time() + seconds

    def write():
        while time.time() < stop:
            try:
                ws.send("x")
            except (OSError, RuntimeError, AttributeError):
                return  # the connection was closed under the writer: its work is done

    def read():
        while time.time() < stop and sock.incoming:
            if not ws.once():
                return

    threads = [threading.Thread(target=write) for _ in range(3)] + [threading.Thread(target=read)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def test_the_connection_is_used_by_one_thread_at_a_time():
    # Without the lock the same threads do meet inside the socket: the watch works.
    unguarded = Watched(PING * 400)
    _hammer(WebSocket(unguarded), unguarded)
    assert unguarded.overlaps > 0

    sock = Watched(PING * 400)
    ws = GuardedWebSocket(sock)
    _hammer(ws, sock)
    assert sock.sent > 0 and len(sock.incoming) < len(PING) * 400  # it wrote, and it read
    assert sock.overlaps == 0


def test_closing_waits_for_the_write_in_progress():
    sock = Watched()
    ws = GuardedWebSocket(sock)
    stop = time.time() + 0.15

    def write():
        while time.time() < stop:
            try:
                ws.send("x")
            except (OSError, RuntimeError, AttributeError):
                return  # the connection was closed under the writer: its work is done

    threads = [threading.Thread(target=write) for _ in range(3)]
    for thread in threads:
        thread.start()
    time.sleep(0.05)
    ws.close_connection()
    for thread in threads:
        thread.join()
    assert sock.closed == 1 and sock.overlaps == 0
    assert ws.sock is None


def test_a_connection_is_closed_even_when_its_peer_is_already_gone():
    class Gone(Watched):
        def shutdown(self, how):
            raise OSError(107, "Transport endpoint is not connected")

    sock = Gone()
    ws = GuardedWebSocket(sock)
    ws.close_connection()
    assert sock.closed == 1 and ws.sock is None
    ws.close_connection()  # a second time changes nothing
    assert sock.closed == 1


def test_reading_gives_up_when_tls_says_closed_while_it_still_counts_bytes():
    class Stuck(Watched):
        _sslobj = object()  # ws4py takes the socket for a TLS one

        def pending(self):
            return 5

        def recv(self, size):
            return b""

    ws = GuardedWebSocket(Stuck())
    result = {}
    thread = threading.Thread(target=lambda: result.update(alive=ws.once()), daemon=True)
    thread.start()
    thread.join(2)
    assert not thread.is_alive(), "the read loop never came back"
    assert result["alive"] is False


def test_a_browser_gets_ten_seconds_not_the_web_servers_minute():
    class Timed(Watched):
        timeout = 65

        def settimeout(self, value):
            self.timeout = value

    sock = Timed()
    GuardedWebSocket(sock)
    assert sock.timeout == guarded.SOCKET_TIMEOUT_S == 10.0


def test_an_instance_built_without_init_still_has_its_lock():
    ws = object.__new__(GuardedWebSocket)
    assert ws.io_lock is ws.io_lock
    with ws.io_lock, ws.io_lock:  # the same thread may take it again
        pass


# ── over real TLS ────────────────────────────────────────────────────────────────────


def test_over_tls_a_message_is_handled_when_it_arrives_not_when_the_next_does(tls_pair, writer):
    node, browser = tls_pair
    ws = handler.PacketWebSocket(node)
    ws._authorization = Admitted()
    handler._connected_clients.add(ws)

    browser.sendall(PING)
    assert readable(node)
    assert ws.once() is True  # one event from the network, as the reading thread gets it

    browser.settimeout(3)
    frames, _ = server_frames(browser.recv(4096))
    assert [json.loads(frame) for frame in frames] == [{"type": "pong"}]


def test_over_tls_several_messages_in_one_read_are_all_handled(tls_pair, writer):
    node, browser = tls_pair
    ws = handler.PacketWebSocket(node)
    ws._authorization = Admitted()
    handler._connected_clients.add(ws)

    browser.sendall(PING * 5)  # one TLS record, five frames
    assert readable(node)
    assert ws.once() is True

    browser.settimeout(3)
    seen, rest = [], b""
    while len(seen) < 5:
        frames, rest = server_frames(rest + browser.recv(4096))
        seen += frames
    assert [json.loads(frame) for frame in seen] == [{"type": "pong"}] * 5


def test_over_tls_many_threads_broadcast_while_the_browser_talks_and_the_stream_stays_whole(
    tls_pair, writer
):
    node, browser = tls_pair
    ws = handler.PacketWebSocket(node)
    ws._authorization = Admitted()
    handler._connected_clients.add(ws)
    stop = time.time() + 1.0
    broken = []

    def broadcast(kind):
        while time.time() < stop:
            if kind == "packet":
                handler.broadcast_packet({"n": 1, "pad": "p" * 300})
            else:
                handler.broadcast_stats({"n": 2, "pad": "s" * 300})
            time.sleep(0.0005)

    def read_node():
        while time.time() < stop:
            if readable(node, 0.05) and not ws.once():
                broken.append("the node ended a healthy connection")
                return

    seen, rest = {"pong": 0, "packet": 0, "stats": 0}, b""

    def talk():
        nonlocal rest
        browser.settimeout(0.01)
        while time.time() < stop:
            try:
                browser.sendall(PING)
                frames, rest = server_frames(rest + browser.recv(65536))
            except TimeoutError:
                continue
            except OSError as exc:
                broken.append(f"browser: {type(exc).__name__}: {exc}")
                return
            for frame in frames:
                seen[json.loads(frame)["type"]] += 1  # a broken stream does not parse

    threads = [
        threading.Thread(target=broadcast, args=(kind,))
        for kind in ("packet", "stats", "packet", "stats")
    ]
    threads += [threading.Thread(target=read_node), threading.Thread(target=talk)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert broken == []
    assert seen["pong"] > 0 and seen["packet"] > 0 and seen["stats"] > 0
    assert ws in handler._connected_clients


def test_over_tls_a_dropped_browser_is_ended_by_the_reading_thread(tls_pair):
    node, browser = tls_pair
    ws = GuardedWebSocket(node)

    ws.drop()

    assert ws.sock is node  # dropping leaves the closing, and the tables, to the reading thread
    assert readable(node)
    assert ws.once() is False
    ws.close_connection()
    assert ws.sock is None and node.fileno() == -1
    browser.settimeout(3)
    try:
        assert browser.recv(16) == b""
    except OSError:
        pass  # a reset is an end too


def test_without_tls_a_message_is_still_handled(writer):
    node, browser = socket.socketpair()
    try:
        ws = handler.PacketWebSocket(node)
        ws._authorization = Admitted()
        handler._connected_clients.add(ws)
        browser.sendall(PING)
        while readable(node, 0.2):  # the reading thread is called as long as bytes wait
            assert ws.once() is True
        browser.settimeout(3)
        frames, _ = server_frames(browser.recv(4096))
        assert [json.loads(frame) for frame in frames] == [{"type": "pong"}]
    finally:
        node.close()
        browser.close()


# ── one thread that writes ───────────────────────────────────────────────────────────


def test_nothing_is_written_by_the_thread_that_has_something_to_say(writer):
    browser = Browser()
    handler._connected_clients.add(browser)

    handler.broadcast_packet({"n": 1})
    handler.broadcast_stats({"n": 2})
    handler._to_all(json.dumps({"type": "ping"}))  # what the heartbeat does

    assert wait_for(lambda: len(browser.got) == 3)
    assert [json.loads(message)["type"] for message in browser.got] == ["packet", "stats", "ping"]
    assert browser.threads == {"WebSocketWriter"}


def test_the_answer_to_a_ping_goes_through_the_queue(writer):
    sock = Watched()
    ws = handler.PacketWebSocket(sock)
    ws._authorization = Admitted()
    handler._connected_clients.add(ws)

    ws.received_message(json.dumps({"type": "ping"}))
    assert wait_for(lambda: sock.sent == 1)
    assert sock.writers == {"WebSocketWriter"}  # not the thread that read the ping

    ws.received_message(json.dumps({"type": "pong"}))  # an answer to our ping: nothing to say back
    ws.received_message("not json")
    time.sleep(0.05)
    assert sock.sent == 1


def test_a_browser_that_cannot_be_written_to_is_lost_and_the_others_get_theirs(writer, caplog):
    gone = Browser(user="gone", fails_with=BrokenPipeError(32, "Broken pipe"))
    here = Browser(user="here")
    handler._connected_clients.update({gone, here})

    with caplog.at_level(logging.INFO, logger="WebSocket"):
        handler.broadcast_stats({"n": 1})
        handler.broadcast_stats({"n": 2})
        assert wait_for(lambda: len(here.got) == 2)

    assert gone not in handler._connected_clients and here in handler._connected_clients
    assert gone.dropped == 1  # once, though two messages were waiting for it
    lost = [record for record in caplog.records if "client lost" in record.getMessage()]
    assert len(lost) == 1 and lost[0].levelno == logging.INFO
    assert "gone" in lost[0].getMessage() and "Broken pipe" in lost[0].getMessage()


def test_a_message_for_a_browser_that_left_is_not_written(writer):
    browser = Browser()
    handler._connected_clients.add(browser)
    handler.broadcast_stats({"n": 1})
    assert wait_for(lambda: len(browser.got) == 1)

    handler._connected_clients.discard(browser)  # what closed() does
    writer.put(browser, "late")
    marker = Browser()
    handler._connected_clients.add(marker)
    writer.put(marker, "after")
    assert wait_for(lambda: marker.got == ["after"])
    assert browser.got == [browser.got[0]]


def test_a_full_queue_drops_the_message_and_never_makes_the_caller_wait(caplog):
    outbox = handler._Outbox(limit=2)  # not started: nothing takes the messages out
    browser = Browser()
    with caplog.at_level(logging.WARNING, logger="WebSocket"):
        began = time.monotonic()
        results = [outbox.put(browser, f"m{i}") for i in range(5)]
        took = time.monotonic() - began
    assert results == [True, True, False, False, False]
    assert took < 0.5
    warnings = [record for record in caplog.records if "queue full" in record.getMessage()]
    assert len(warnings) == 1  # said once, not once per message


def test_a_writer_held_by_one_browser_does_not_hold_the_node(writer):
    held = threading.Event()

    class Slow(Browser):
        def send(self, message):
            held.wait(5)
            super().send(message)

    slow, quick = Slow(user="slow"), Browser(user="quick")
    handler._connected_clients.update({slow, quick})
    try:
        began = time.monotonic()
        for n in range(50):
            handler.broadcast_packet(
                {"n": n}
            )  # the thread that stores packets: it must come back at once
        assert time.monotonic() - began < 0.5
    finally:
        held.set()
    assert wait_for(lambda: len(quick.got) == 50 and len(slow.got) == 50)


def test_the_writer_outlives_a_client_it_cannot_even_look_at(writer, caplog):
    class Broken:
        user = "broken"

        @property
        def io_lock(self):
            raise RuntimeError("no lock")

        def drop(self):
            raise RuntimeError("no drop either")

    here = Browser(user="here")
    handler._connected_clients.update({Broken(), here})
    with caplog.at_level(logging.DEBUG, logger="WebSocket"):
        handler.broadcast_stats({"n": 1})
        handler.broadcast_stats({"n": 2})
        assert wait_for(lambda: len(here.got) == 2)
    assert here.threads == {"WebSocketWriter"}


def test_a_restarted_writer_has_a_queue_of_its_own(monkeypatch):
    outbox = handler._Outbox()
    monkeypatch.setattr(handler, "_outbox", outbox)
    monkeypatch.setattr(handler, "_connected_clients", set())
    browser = Browser()
    handler._connected_clients.add(browser)
    try:
        outbox.start()
        first = outbox._queue
        outbox.stop()
        outbox.put(browser, "between")  # no writer: this one is never sent
        outbox.start()
        assert outbox._queue is not first
        outbox.put(browser, "after")
        assert wait_for(lambda: browser.got == ["after"])
        time.sleep(0.05)
        assert browser.got == ["after"]
        assert (
            sum(
                thread.name == "WebSocketWriter" and thread.is_alive()
                for thread in threading.enumerate()
            )
            == 1
        )
    finally:
        outbox.stop()


def test_both_websocket_endpoints_take_turns_on_their_connection():
    from repeater.web.companion_ws_proxy import CompanionFrameWebSocket

    assert issubclass(handler.PacketWebSocket, GuardedWebSocket)
    assert issubclass(CompanionFrameWebSocket, GuardedWebSocket)
