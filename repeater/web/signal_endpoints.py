"""The signal on the channel, as it is right now (OpenCoreHop).

    GET /api/signal/live?since=<unix seconds>   the samples taken after `since`
    GET /api/signal/hour                        the last hour, second by second, and how
                                                long the channel spent at each level

A KISS modem answers "what is the signal level at this instant" in a
millisecond. Asked a few times a second, the answers draw the channel like an
oscilloscope: the noise floor as a flat line, each packet as a bump, a jammer
as a wall.

Nothing is sampled unless someone is looking: the first request starts the
sampler, and it stops by itself a few seconds after the last one. Nothing is
written to disk. A modem that stops answering is left alone for a while rather
than asked again and again, so the readings never get in the way of traffic.
"""

import logging
import threading
import time
from collections import deque
from typing import Callable, Optional

import cherrypy

logger = logging.getLogger("SignalMonitor")

SAMPLES_PER_SECOND = 5.0
KEEP_SECONDS = 3600.0
# What one `live` answer may carry: a screen that just opened draws its minute,
# it does not download the hour.
LIVE_WINDOW_SECONDS = 120.0
IDLE_STOP_SECONDS = 12.0
READ_TIMEOUT_SECONDS = 0.4
BACKOFF_SECONDS = 3.0
# What the radio wrappers return when the modem gave no answer.
NO_READING = -999
# A SX126x reports between about -130 and 0 dBm; anything else is not a reading.
LOWEST_DBM = -135
HIGHEST_DBM = 10


class SignalMonitor:
    """Samples the radio's instantaneous signal level while someone is watching."""

    def __init__(
        self,
        radio_getter: Callable[[], object],
        *,
        rate: float = SAMPLES_PER_SECOND,
        keep_seconds: float = KEEP_SECONDS,
        idle_stop_seconds: float = IDLE_STOP_SECONDS,
        clock: Callable[[], float] = time.time,
        sleep: Optional[Callable[[float], None]] = None,
    ):
        self._radio_getter = radio_getter
        self.period = 1.0 / max(0.5, min(float(rate), 20.0))
        self.idle_stop_seconds = idle_stop_seconds
        self._clock = clock
        self._wake = threading.Event()
        self._sleep = sleep or self._wake.wait
        self._samples: deque = deque(maxlen=int(keep_seconds / self.period) + 1)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._last_asked = 0.0
        self._failures = 0
        self._round_trip_ms = 0.0

    # -- what a request sees -------------------------------------------------

    def supported(self) -> bool:
        return callable(getattr(self._radio(), "get_current_rssi", None))

    def watch(self) -> None:
        """Someone is looking: keep sampling, starting the sampler if it is not running."""
        with self._lock:
            self._last_asked = self._clock()
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(
                    target=self._run, name="signal-monitor", daemon=True
                )
                self._thread.start()

    def since(self, after: float = 0.0) -> list:
        with self._lock:
            floor = max(after, self._clock() - LIVE_WINDOW_SECONDS)
            out = []
            for t, v in reversed(self._samples):
                if t <= floor:
                    break
                out.append([t, v])
            out.reverse()
            return out

    def hour(self) -> dict:
        """The kept hour, for a picture rather than a trace.

        `minutes`: one row a minute, oldest first, each 60 levels (the strongest
        reading of each second, so a short packet is not averaged away; None
        where nothing was read, because nobody was watching).
        `levels`: how many readings fell on each dBm value.
        """
        with self._lock:
            samples = list(self._samples)
            now = self._clock()
        first_minute = int(now // 60) - 59
        rows = [[None] * 60 for _ in range(60)]
        levels: dict = {}
        used = 0
        for t, v in samples:
            row = int(t // 60) - first_minute
            if not 0 <= row < 60:
                continue
            second = int(t) % 60
            if rows[row][second] is None or v > rows[row][second]:
                rows[row][second] = v
            levels[v] = levels.get(v, 0) + 1
            used += 1
        return {
            "first_minute": first_minute * 60,
            "minutes": rows,
            "levels": [[level, levels[level]] for level in sorted(levels)],
            "readings": used,
            "watched_seconds": round(used * self.period),
        }

    def state(self) -> dict:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
            return {
                "running": running,
                "samples_per_second": round(1.0 / self.period, 1),
                "round_trip_ms": round(self._round_trip_ms, 1),
                "missed": self._failures,
            }

    # -- the sampler ---------------------------------------------------------

    def _radio(self):
        try:
            return self._radio_getter()
        except Exception as exc:  # noqa: BLE001 - no radio is an ordinary state here
            logger.debug("No radio to sample: %s", exc)
            return None

    def read_once(self) -> Optional[int]:
        """One reading in dBm, or None when the radio gave none."""
        reader = getattr(self._radio(), "get_current_rssi", None)
        if not callable(reader):
            return None
        started = time.monotonic()
        try:
            value = reader(READ_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - a radio that is being restarted
            logger.debug("Signal reading failed: %s", exc)
            return None
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        if value == NO_READING or not LOWEST_DBM <= value <= HIGHEST_DBM:
            return None
        elapsed_ms = (time.monotonic() - started) * 1000.0
        with self._lock:
            # Slow-moving average: says how long the modem takes to answer.
            self._round_trip_ms = (
                elapsed_ms
                if not self._round_trip_ms
                else self._round_trip_ms * 0.9 + elapsed_ms * 0.1
            )
        return int(round(value))

    def _run(self) -> None:
        logger.info("Signal sampling started (%.0f per second)", 1.0 / self.period)
        while True:
            with self._lock:
                idle = self._clock() - self._last_asked
            if idle > self.idle_stop_seconds:
                break
            value = self.read_once()
            if value is None:
                with self._lock:
                    self._failures += 1
                # The modem is busy, restarting or absent: do not insist.
                self._sleep(BACKOFF_SECONDS)
                continue
            with self._lock:
                # Rounded once, here: what a client sends back as `since` is then
                # exactly the stored value, and it never gets the same sample twice.
                self._samples.append((round(self._clock(), 3), value))
            self._sleep(self.period)
        logger.info("Signal sampling stopped: nobody is watching")


class SignalAPIEndpoints:
    def __init__(self, api=None, monitor: Optional[SignalMonitor] = None):
        self._api = api
        self.monitor = monitor or SignalMonitor(self._default_radio)

    def _default_radio(self):
        manager = getattr(self._api, "config_manager", None)
        reader = getattr(manager, "default_physical_radio", None)
        return reader() if callable(reader) else None

    def _noise_floor(self):
        daemon = getattr(self._api, "daemon_instance", None)
        handler = getattr(daemon, "repeater_handler", None)
        reader = getattr(handler, "get_cached_noise_floor", None)
        try:
            return reader() if callable(reader) else None
        except Exception:  # noqa: BLE001
            return None

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def live(self, since=None, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        try:
            after = float(since) if since not in (None, "") else 0.0
        except (TypeError, ValueError):
            after = 0.0
        if after != after:  # NaN
            after = 0.0
        if not self.monitor.supported():
            return {
                "success": True,
                "supported": False,
                "samples": [],
                "reason": "This radio does not report its instantaneous signal level.",
            }
        self.monitor.watch()
        return {
            "success": True,
            "supported": True,
            "now": round(time.time(), 3),
            "samples": self.monitor.since(after),
            "noise_floor_dbm": self._noise_floor(),
            **self.monitor.state(),
        }

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def hour(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if not self.monitor.supported():
            return {"success": True, "supported": False}
        # Reading the hour does not start the sampler: only the live trace does.
        return {
            "success": True,
            "supported": True,
            "noise_floor_dbm": self._noise_floor(),
            **self.monitor.hour(),
        }
