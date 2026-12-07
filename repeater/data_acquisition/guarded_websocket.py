"""
A WebSocket whose connection is used by one thread at a time.

Several threads of the node have something to do with one browser tab: the thread that
reads what the browser sends, and the ones that send it packets, statistics and the
heartbeat. Over HTTPS the tab is one TLS connection, and a TLS connection is not made for
two threads at once. Seen on 2026-12-07, with Python 3.13.5 and OpenSSL 3.5:

- two threads writing at the same moment break the encrypted stream (the browser drops
  the connection), and hand the TLS library bad addresses: under load the whole node
  ended with a segmentation fault;
- a read during a write fails with "Resource temporarily unavailable", and a healthy
  browser is disconnected;
- a write or a read still running while another thread closes the connection lands on
  whatever connection is given the same descriptor next.

So every read, write and close of the connection goes through one lock. Three more
things are set right here, each seen on the same day:

- over TLS, ws4py reads two bytes of a frame and leaves the rest decrypted but unread
  until more bytes arrive: every message from the browser was handled one message late;
- its loop that empties what TLS holds decrypted has no way out when the connection
  reports itself closed while it still counts bytes: that loop is bounded;
- it gives up closing a connection whose peer is already gone, and the descriptor stays
  open until the garbage collector passes: the connection is always closed.
"""

import logging
import socket
import threading

from ws4py.websocket import WebSocket

logger = logging.getLogger("WebSocket")

# The web server gives its connections about a minute. A browser that stops in the middle
# of a frame, or that no longer takes what it is sent, would hold a thread of the node
# that long: ten seconds is far more than a frame needs on a slow link.
SOCKET_TIMEOUT_S = 10.0


class GuardedWebSocket(WebSocket):
    """A ws4py WebSocket: one thread at a time on its connection."""

    def __init__(self, *args, **kwargs):
        self._io_lock = threading.RLock()
        super().__init__(*args, **kwargs)
        try:
            self.sock.settimeout(SOCKET_TIMEOUT_S)
        except (AttributeError, OSError, ValueError) as exc:
            logger.debug("WebSocket timeout left as the web server set it: %s", exc)

    @property
    def io_lock(self):
        """The lock of this connection. Made on first use for an instance built without __init__."""
        lock = self.__dict__.get("_io_lock")
        if lock is None:
            lock = self.__dict__.setdefault("_io_lock", threading.RLock())
        return lock

    # -- reading -----------------------------------------------------------------------

    def once(self):
        """Read what has arrived, and handle every frame that is complete."""
        with self.io_lock:
            alive = super().once()
            while alive and self._has_unread():
                alive = super().once()
            return alive

    def _has_unread(self) -> bool:
        """Bytes already taken off the network that no frame has been made of yet."""
        if self.terminated or self.sock is None:
            return False
        if self.buf:
            return True
        if not self._is_secure:
            return False
        try:
            return self.sock.pending() > 0
        except (AttributeError, OSError, ValueError):
            return False

    def _get_from_pending(self):
        """What TLS holds decrypted. Stops if the connection says it is closed."""
        data = b""
        pending = self.sock.pending()
        while pending:
            chunk = self.sock.recv(pending)
            if not chunk:
                break
            data += chunk
            pending = self.sock.pending()
        return data

    # -- writing -----------------------------------------------------------------------

    def _write(self, b):
        with self.io_lock:
            super()._write(b)

    # -- closing -----------------------------------------------------------------------

    def close_connection(self):
        """Close the connection, also when the other end is already gone."""
        with self.io_lock:
            sock, self.sock = self.sock, None
            if sock is None:
                return
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except (OSError, ValueError) as exc:
                # The peer left first: nothing to shut down, and the close below still has to be done.
                logger.debug("WebSocket shutdown: %s", exc)
            try:
                sock.close()
            except (OSError, ValueError) as exc:
                logger.debug("WebSocket close: %s", exc)

    def drop(self):
        """Have the reading thread end this connection.

        For a browser that no longer takes what it is sent. Only the TCP connection is
        shut down here: the reading thread then sees its end, and removes the connection
        from its own tables, which no other thread may touch.
        """
        with self.io_lock:
            sock = self.sock
            if sock is None:
                return
            try:
                if isinstance(sock, socket.socket):
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
                else:
                    sock.shutdown(socket.SHUT_RDWR)
            except (OSError, ValueError) as exc:
                logger.debug("WebSocket drop: %s", exc)
