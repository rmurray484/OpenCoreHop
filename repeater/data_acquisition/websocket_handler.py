"""
WebSocket handler for real-time packet updates - simple ws4py implementation

What the node sends to browsers (packets, statistics, the heartbeat, the answer to a ping)
is put in a queue, and one thread writes it. The threads that have something to say never
touch a connection: the thread that stores and publishes packets does not wait for a
browser, and a connection is written to by one thread at a time (see guarded_websocket
for why that matters).
"""

import json
import logging
import queue
import threading
import time
from urllib.parse import parse_qs

import cherrypy
from ws4py.server.cherrypyserver import WebSocketPlugin, WebSocketTool

from .guarded_websocket import GuardedWebSocket

from repeater.web.auth.live import LiveAuthorization

logger = logging.getLogger("WebSocket")

# Suppress noisy ws4py error logs for normal disconnections (ConnectionResetError, etc.)
logging.getLogger("ws4py").setLevel(logging.CRITICAL)

# Global set of connected clients
_connected_clients = set()

# Heartbeat configuration
PING_INTERVAL = 30  # seconds
_heartbeat_thread = None
_heartbeat_running = False
_websocket_plugin = None

# Messages waiting to be written, all browsers together. Statistics go out every few
# seconds and packets as they come, so the queue is normally empty. If it fills, the
# writer is held by a browser that takes nothing: what does not fit is dropped, the
# node does not wait.
OUTBOX_LIMIT = 2000
_DROP_REPORT_INTERVAL = 60.0  # seconds between two lines about dropped messages


class _Outbox:
    """The one thread that writes to browsers."""

    def __init__(self, limit: int = OUTBOX_LIMIT):
        self._limit = limit
        self._queue: queue.Queue = queue.Queue(maxsize=limit)
        self._thread = None
        self._lock = threading.Lock()
        self._dropped = 0
        self._last_drop_report = 0.0

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            # A queue of its own for each writer: one that is still finishing a write
            # when the server restarts never takes the messages of the next.
            self._queue = queue.Queue(maxsize=self._limit)
            self._thread = threading.Thread(
                target=self._run, args=(self._queue,), daemon=True, name="WebSocketWriter"
            )
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        with self._lock:
            thread, self._thread = self._thread, None
            pending = self._queue
        if thread is None:
            return
        while True:
            try:
                pending.put_nowait(None)
                break
            except queue.Full:
                # Make room for the stop marker: these messages had no reader left anyway.
                try:
                    pending.get_nowait()
                except queue.Empty:
                    continue
        thread.join(timeout=timeout)

    def put(self, client, message: str) -> bool:
        """Queue a message for one browser. Never waits; False if there was no room."""
        try:
            self._queue.put_nowait((client, message))
            return True
        except queue.Full:
            self._note_dropped()
            return False

    def _note_dropped(self) -> None:
        self._dropped += 1
        now = time.monotonic()
        if now - self._last_drop_report >= _DROP_REPORT_INTERVAL:
            self._last_drop_report = now
            logger.warning(
                "WebSocket queue full: %d message(s) for browsers dropped so far", self._dropped
            )

    def _run(self, pending: queue.Queue) -> None:
        while True:
            item = pending.get()
            if item is None:
                return
            try:
                self._write_one(*item)
            except Exception as exc:
                # Whatever one message does, the writer goes on: without it no browser hears anything.
                logger.error("WebSocket writer: %s", exc, exc_info=True)

    @staticmethod
    def _write_one(client, message: str) -> None:
        if client not in _connected_clients:
            return
        try:
            # openHop: a credential revoked since the connection opened (password
            # changed, token removed) ends it. Checked here, by the one thread that writes.
            if not client._authorized():
                return
            with client.io_lock:
                client.send(message)
        except Exception as exc:
            _lose(client, exc)


_outbox = _Outbox()


def _lose(client, why) -> None:
    """A browser that cannot be written to gets nothing more, and its connection is ended."""
    if client not in _connected_clients:
        return
    _connected_clients.discard(client)
    logger.info(
        "WebSocket client lost (user: %s): %s. Total clients: %d",
        getattr(client, "user", "unknown"),
        why,
        len(_connected_clients),
    )
    try:
        client.drop()
    except Exception as exc:
        logger.debug("WebSocket drop failed: %s", exc)


def _to_all(message: str) -> None:
    for client in list(_connected_clients):
        _outbox.put(client, message)


class PacketWebSocket(GuardedWebSocket):
    def opened(self):
        """Called when a WebSocket connection is established"""
        jwt_handler = cherrypy.config.get("jwt_handler")
        token_manager = cherrypy.config.get("token_manager")

        qs = ""
        if hasattr(self, "environ"):
            qs = self.environ.get("QUERY_STRING", "")

        params = parse_qs(qs)
        token = params.get("token", [None])[0]
        client_id = params.get("client_id", [None])[0]

        api_key = self.environ.get("HTTP_X_API_KEY", "") if hasattr(self, "environ") else ""

        if not jwt_handler:
            logger.warning("WebSocket connection rejected: no JWT handler configured")
            self.close(code=1011, reason="server configuration error")
            return

        if not token and not api_key:
            logger.warning("WebSocket connection rejected: missing token")
            self.close(code=1008, reason="unauthorized")
            return

        if token:
            try:
                payload = jwt_handler.verify_jwt(token)
                if payload:
                    if (
                        client_id
                        and payload.get("client_id")
                        and payload.get("client_id") != client_id
                    ):
                        logger.warning("WebSocket connection rejected: client_id mismatch")
                        self.close(code=1008, reason="unauthorized")
                        return
                    self.user = payload.get("sub")
                    self._authorization = LiveAuthorization("jwt", token)
                    _connected_clients.add(self)
                    logger.info(
                        f"WebSocket connected ({self.user or 'unknown user'}). Total clients: {len(_connected_clients)}"
                    )
                    return
            except Exception as e:
                logger.warning(f"WebSocket JWT auth error: {e}")

        api_token = api_key or token
        if api_token and token_manager:
            try:
                token_info = token_manager.verify_token(api_token)
                if token_info:
                    self.user = f"api_token:{token_info.get('name', 'unknown')}"
                    self._authorization = LiveAuthorization("api_token", api_token)
                    _connected_clients.add(self)
                    logger.info(
                        f"WebSocket connected (API token: {token_info.get('name', 'unknown')}). Total clients: {len(_connected_clients)}"
                    )
                    return
            except Exception as e:
                logger.warning(f"WebSocket API key auth error: {e}")

        logger.warning("WebSocket connection rejected: no valid authentication")
        self.close(code=1008, reason="unauthorized")

    def closed(self, code, reason=None):
        """Called when a WebSocket connection is closed"""
        _connected_clients.discard(self)
        user = getattr(self, "user", "unknown")
        logger.info(
            f"WebSocket disconnected (user: {user}, code: {code}, reason: {reason}). Total clients: {len(_connected_clients)}"
        )

    def received_message(self, message):
        """Handle messages from client"""
        if not self._authorized():
            return
        try:
            data = json.loads(str(message))
            if data.get("type") == "ping":
                # Through the queue like everything else: the thread that reads does not write.
                _outbox.put(self, json.dumps({"type": "pong"}))
            elif data.get("type") == "pong":
                # Client responded to our ping
                pass
        except Exception as exc:
            logger.debug(f"Ignoring malformed WebSocket message: {exc}")

    def _authorized(self):
        authorization = getattr(self, "_authorization", None)
        if authorization is not None and authorization.valid():
            return True
        _connected_clients.discard(self)
        self.close(code=1008, reason="unauthorized")
        return False


def broadcast_packet(packet_data: dict):

    if not _connected_clients:
        return

    _to_all(json.dumps({"type": "packet", "data": packet_data}))


def broadcast_stats(stats_data: dict):

    if not _connected_clients:
        return

    _to_all(json.dumps({"type": "stats", "data": stats_data}))


def has_connected_clients() -> bool:
    """Return True when at least one authenticated websocket client is connected."""
    return bool(_connected_clients)


def _heartbeat_loop():
    """Background thread to send periodic pings to all connected clients"""
    global _heartbeat_running

    while _heartbeat_running:
        time.sleep(PING_INTERVAL)

        if not _connected_clients:
            continue

        _to_all(json.dumps({"type": "ping"}))


def init_websocket():
    """Initialize WebSocket plugin and start heartbeat"""
    global _heartbeat_thread, _heartbeat_running, _websocket_plugin

    # Re-initialize plugin safely across CherryPy stop/start cycles.
    # ws4py's manager thread cannot be started twice, so always tear down
    # any previously subscribed plugin instance before creating a new one.
    if _websocket_plugin is not None:
        try:
            _websocket_plugin.unsubscribe()
        except Exception as e:
            logger.debug(f"WebSocket plugin unsubscribe during init failed: {e}")
        _websocket_plugin = None

    _websocket_plugin = WebSocketPlugin(cherrypy.engine)
    _websocket_plugin.subscribe()
    cherrypy.tools.websocket = WebSocketTool()

    _outbox.start()

    # Start heartbeat thread
    if not _heartbeat_running:
        _heartbeat_running = True
        _heartbeat_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
        _heartbeat_thread.start()
        logger.info(f"WebSocket initialized with {PING_INTERVAL}s heartbeat")
    else:
        logger.info("WebSocket initialized")


def shutdown_websocket():
    """Stop websocket heartbeat and unsubscribe plugin for clean restart."""
    global _heartbeat_running, _heartbeat_thread, _websocket_plugin

    _heartbeat_running = False
    _heartbeat_thread = None
    _connected_clients.clear()
    _outbox.stop()

    if _websocket_plugin is not None:
        try:
            _websocket_plugin.unsubscribe()
        except Exception as e:
            logger.debug(f"WebSocket plugin unsubscribe failed: {e}")
        _websocket_plugin = None
