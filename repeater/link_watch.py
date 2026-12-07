"""How the links to the neighbouring repeaters hold up over time (OpenCoreHop).

A zero-hop discovery request makes every repeater in range answer once, and each
answer carries both directions of the link: how well it heard our request, and
how well we heard its answer. Sent once an hour, those few packets say what a
single look at the neighbour table cannot: whether a distant link is there all
day, or only on a good evening.

One line is written per measurement, in a small text file beside the database:

    {"t": 1796170800, "sent": true, "nodes": [{"key": "589a…", "they": 6.2, "we": 0.8, "rssi": -112}]}

`they` is the SNR of our request at their end, `we` the SNR of their answer at
ours. A repeater that answered before and is missing from a line did not answer
that time: the gap is the information. Off unless turned on, because it
transmits.
"""

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger("LinkWatch")

CONFIG_KEY = "link_watch"
FILE_NAME = "link_watch.jsonl"

DEFAULT_INTERVAL_MINUTES = 60
MIN_INTERVAL_MINUTES = 10
MAX_INTERVAL_MINUTES = 1440
# How long the answers are waited for. A repeater answers within a few seconds.
LISTEN_SECONDS = 10.0
KEEP_DAYS = 90
# Nothing is sent in the first minutes after a start: the radio settles first.
STARTUP_GRACE_SECONDS = 300.0
# A measurement asked for by hand is refused this soon after the last one.
MANUAL_MIN_GAP_SECONDS = 60.0
TICK_SECONDS = 20.0
REPEATERS_ONLY = 1 << 2


def settings(config: Optional[dict]) -> dict:
    """{"enabled", "interval_minutes"} from the configuration, always within bounds."""
    block = (config or {}).get(CONFIG_KEY)
    block = block if isinstance(block, dict) else {}
    try:
        minutes = int(block.get("interval_minutes", DEFAULT_INTERVAL_MINUTES))
    except (TypeError, ValueError):
        minutes = DEFAULT_INTERVAL_MINUTES
    minutes = max(MIN_INTERVAL_MINUTES, min(minutes, MAX_INTERVAL_MINUTES))
    return {"enabled": block.get("enabled") is True, "interval_minutes": minutes}


def snr_limit_db(spreading_factor) -> Optional[float]:
    """The SNR under which a LoRa receiver no longer decodes: -7.5 dB at SF7, 2.5 dB lower per step."""
    try:
        sf = int(spreading_factor)
    except (TypeError, ValueError):
        return None
    if not 5 <= sf <= 12:
        return None
    return -2.5 * (sf - 4)


def _number(value, digits: int = 1) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value:  # NaN
        return None
    return round(float(value), digits)


class LinkWatch:
    """Asks the neighbouring repeaters to answer, on a schedule, and keeps what came back."""

    def __init__(
        self,
        config: dict,
        discovery_helper,
        storage_dir,
        *,
        local_pubkey: Optional[Callable[[], str]] = None,
        clock: Callable[[], float] = time.time,
        listen_seconds: float = LISTEN_SECONDS,
        startup_grace_seconds: float = STARTUP_GRACE_SECONDS,
    ):
        self.config = config
        self.discovery_helper = discovery_helper
        self.path = Path(storage_dir) / FILE_NAME if storage_dir else None
        self._local_pubkey = local_pubkey
        self._clock = clock
        self.listen_seconds = listen_seconds
        self._not_before = clock() + startup_grace_seconds
        self._task: Optional[asyncio.Task] = None
        self._busy = False
        self._running = False
        self._history: list = []
        self._load()

    # -- what was kept -------------------------------------------------------

    def _load(self) -> None:
        if not self.path or not self.path.exists():
            return
        floor = self._clock() - KEEP_DAYS * 86400
        kept, dropped = [], 0
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        dropped += 1
                        continue
                    if not isinstance(row, dict) or not isinstance(row.get("t"), (int, float)):
                        dropped += 1
                    elif row["t"] < floor:
                        dropped += 1
                    else:
                        kept.append(row)
        except OSError as exc:
            logger.warning("Link history not read: %s", exc)
            return
        self._history = kept
        if dropped:
            # Old or unreadable lines: the file is rewritten without them, once, at start.
            try:
                tmp = self.path.with_suffix(".tmp")
                with open(tmp, "w", encoding="utf-8") as handle:
                    for row in kept:
                        handle.write(json.dumps(row, separators=(",", ":")) + "\n")
                os.replace(tmp, self.path)
            except OSError as exc:
                logger.warning("Link history not trimmed: %s", exc)

    def _keep(self, row: dict) -> None:
        self._history.append(row)
        if not self.path:
            return
        try:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, separators=(",", ":")) + "\n")
        except OSError as exc:
            logger.warning("Link measurement not written: %s", exc)

    def history(self, since: float = 0.0) -> list:
        return [row for row in self._history if row["t"] > since]

    def last_time(self) -> Optional[float]:
        return self._history[-1]["t"] if self._history else None

    # -- the schedule --------------------------------------------------------

    def next_time(self) -> Optional[float]:
        """When the next measurement is due, None while turned off or unable to send."""
        current = settings(self.config)
        if not current["enabled"] or self.discovery_helper is None:
            return None
        last = self.last_time()
        due = (last + current["interval_minutes"] * 60) if last else self._clock()
        return max(due, self._not_before)

    def status(self) -> dict:
        return {
            **settings(self.config),
            "available": self.discovery_helper is not None,
            "measuring": self._busy,
            "last": self.last_time(),
            "next": self.next_time(),
            "measurements": len(self._history),
        }

    def may_measure_now(self) -> Optional[str]:
        """None when a measurement may be started by hand, else why not."""
        if self.discovery_helper is None:
            return "This node does not send discovery requests (repeater.allow_discovery is off)."
        if self._busy:
            return "A measurement is already running."
        last = self.last_time()
        if last and self._clock() - last < MANUAL_MIN_GAP_SECONDS:
            return "A measurement was taken less than a minute ago."
        return None

    # -- one measurement -----------------------------------------------------

    async def measure(self) -> Optional[dict]:
        """Send one discovery request, wait for the answers, keep the line. None when not sent at all."""
        if self.discovery_helper is None or self._busy:
            return None
        self._busy = True
        answers: dict = {}
        local = ""
        try:
            local = (self._local_pubkey() or "").lower() if self._local_pubkey else ""
        except Exception:  # noqa: BLE001
            local = ""

        def collect(result: dict) -> dict:
            key = str(result.get("pub_key") or "").strip().lower()
            if key and key != local:
                answers[key] = {
                    "key": key,
                    "they": _number(result.get("inbound_snr")),
                    "we": _number(result.get("response_snr", result.get("snr"))),
                    "rssi": _number(result.get("rssi"), 0),
                }
            return result

        started = int(self._clock())
        try:
            self.discovery_helper.cleanup_sessions()
            session = self.discovery_helper.create_session(
                timeout=self.listen_seconds,
                filter_mask=REPEATERS_ONLY,
                since=0,
                prefix_only=False,
                result_enricher=collect,
            )
            await self.discovery_helper.execute_session(session["session_id"])
            snapshot = self.discovery_helper.get_session_snapshot(session["session_id"]) or {}
            sent = snapshot.get("status") == "completed"
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a radio that is being restarted
            logger.warning("Link measurement failed: %s", exc)
            sent = False
        finally:
            self._busy = False
        row = {
            "t": started,
            "sent": sent,
            "nodes": sorted(answers.values(), key=lambda n: n["key"]),
        }
        self._keep(row)
        if sent:
            logger.info("Link measurement: %d repeater(s) answered", len(answers))
        else:
            logger.info("Link measurement: the request could not be sent")
        return row

    # -- the loop ------------------------------------------------------------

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

    async def _run(self) -> None:
        while self._running:
            try:
                due = self.next_time()
                if due is not None and self._clock() >= due:
                    await self.measure()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error("Link watch: %s", exc, exc_info=True)
            await asyncio.sleep(TICK_SECONDS)
