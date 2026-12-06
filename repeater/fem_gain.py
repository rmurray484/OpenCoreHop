"""OpenCoreHop: signal readings that stay comparable when a board's LNA is on.

A KISS modem reports RSSI and noise floor as its radio chip measures them, behind
the board's front-end module. Switching that module's LNA on lifts both by the
LNA's gain (about 22 dB on a Heltec V4.3) although nothing changed at the
antenna: every neighbour looks 22 dB closer, the noise floor looks 22 dB worse,
and the readings stored before the switch can no longer be compared with the ones
stored after it. SNR is a ratio and is left alone.

While the LNA is on, the radio built here takes its gain back out of every RSSI
and noise floor the modem hands over, so a reading means the same thing in both
states. It also:

- keeps a journal of the LNA's state (``fem_state.jsonl`` in the storage
  directory, one line per change), so any stored reading can be matched to the
  state it was taken in;
- withholds the noise floor after a switch until the modem has measured it
  again. A modem averages its floor over many samples: the first figures after a
  switch still belong, in part or in whole, to the other state.

``kiss.fem_rx_gain_db`` sets the gain taken out (default 22). ``0`` leaves the
modem's figures exactly as it reports them.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("FemGain")

DEFAULT_GAIN_DB = 22.0
MAX_GAIN_DB = 40.0
STATE_FILE = "fem_state.jsonl"

# The wrapper's "no reading" for an RSSI, and the two values that are not a
# measurement for a noise floor or a packet (0 = none / local origin).
NO_RSSI = -999

# Time the modem is given to measure its floor again when its AGC reset interval
# is not known: the floor is rebuilt from scratch after each reset.
DEFAULT_SETTLE_SECONDS = 90.0
MIN_SETTLE_SECONDS = 60.0
# After a switch the raw floor must have moved by this share of the gain before
# it is believed: a modem that never re-measures would otherwise have its old
# floor "corrected" into a figure nobody measured.
EVIDENCE_SHARE = 0.6
STUCK_WARNING_SECONDS = 600.0

# What the correction relies on in the KISS wrapper.
_WRAPPER_METHODS = (
    "_record_fem_state",
    "_dispatch_rx_callback",
    "get_noise_floor",
    "get_last_rssi",
    "get_current_rssi",
    "get_stats",
    "_sync_get_status",
)

_now = time.monotonic  # replaced in tests


def gain_db(section: Any) -> float:
    """``fem_rx_gain_db`` of one radio's front-end section, or the default.

    A value that is not a number from 0 to ``MAX_GAIN_DB`` is ignored with a
    warning: front-end tuning must never stop the radio from being built.
    """
    value = section.get("fem_rx_gain_db") if isinstance(section, dict) else None
    if value is None:
        return DEFAULT_GAIN_DB
    try:
        if isinstance(value, bool):
            raise ValueError
        number = float(value)
    except (TypeError, ValueError):
        number = -1.0
    if not 0.0 <= number <= MAX_GAIN_DB:
        logger.warning(
            "Ignoring fem_rx_gain_db %r (expected 0 to %g): %g dB is used",
            value,
            MAX_GAIN_DB,
            DEFAULT_GAIN_DB,
        )
        return DEFAULT_GAIN_DB
    return number


def journal_path(board_config: Any) -> Optional[Path]:
    """Where the LNA state journal goes, or None when no storage directory is set."""
    storage = board_config.get("storage") if isinstance(board_config, dict) else None
    directory = storage.get("storage_dir") if isinstance(storage, dict) else None
    return Path(str(directory)) / STATE_FILE if directory else None


def _lowered(value: Any, offset: float) -> Any:
    """``value`` with ``offset`` dB taken out; markers that are not readings pass."""
    if not offset or value is None or isinstance(value, bool):
        return value
    if not isinstance(value, (int, float)) or value == 0 or value <= NO_RSSI:
        return value
    lowered = value - offset
    return round(lowered) if isinstance(value, int) else lowered


def corrected_class(
    base: type,
    gain: float = DEFAULT_GAIN_DB,
    journal: Optional[Path] = None,
    label: Optional[str] = None,
) -> type:
    """A subclass of the KISS wrapper ``base`` whose readings ignore the LNA's gain.

    ``gain`` of 0 returns ``base`` itself: the radio then behaves exactly as the
    wrapper does. The settings live on the class so they are already there if
    the wrapper talks to the modem from its constructor.
    """
    if not gain:
        return base
    missing = [name for name in _WRAPPER_METHODS if not callable(getattr(base, name, None))]
    if missing:
        # An older wrapper without LNA control has nothing to correct. A newer one
        # that renamed a method is left alone rather than half-corrected.
        if "_record_fem_state" not in missing:
            logger.warning(
                "LNA gain correction is off: the KISS wrapper has no %s", ", ".join(missing)
            )
        return base

    class FemCorrectedRadio(base):  # type: ignore[misc, valid-type]
        _fem_gain_db = float(gain)
        _fem_journal = journal
        _fem_label = label
        _fem_lock = threading.Lock()
        _fem_rx_on: Optional[bool] = None  # None until the modem has said
        _fem_changed_at: Optional[float] = None  # set while the floor is withheld
        _fem_floor_before: Optional[float] = None  # raw floor in the previous state
        _fem_last_raw_floor: Optional[float] = None
        _fem_stuck_warned = False

        # -- state ---------------------------------------------------------

        def _record_fem_state(self, payload):
            state = super()._record_fem_state(payload)
            try:
                self._fem_note(state.get("rx_gain"))
            except Exception as exc:  # noqa: BLE001 - never break the modem's own reply
                logger.warning("Could not note the LNA state: %s", exc)
            return state

        def _fem_note(self, rx_on: Optional[bool]) -> None:
            if rx_on is None:
                return
            rx_on = bool(rx_on)
            with self._fem_lock:
                if rx_on == self._fem_rx_on:
                    return
                self._fem_rx_on = rx_on
                self._fem_changed_at = _now()
                self._fem_floor_before = self._fem_last_raw_floor
                self._fem_last_raw_floor = None
                self._fem_stuck_warned = False
            if rx_on:
                logger.info(
                    "External LNA is on: RSSI and noise floor are lowered by %g dB "
                    "so they stay comparable with LNA-off readings",
                    self._fem_gain_db,
                )
            else:
                logger.info("External LNA is off: RSSI and noise floor are as the modem reports")
            self._fem_write_journal(rx_on)

        def _fem_write_journal(self, rx_on: bool) -> None:
            path = self._fem_journal
            if path is None:
                return
            record = {"time": round(time.time(), 3), "rx_gain": rx_on, "gain_db": self._fem_gain_db}
            if self._fem_label:
                record["radio"] = self._fem_label
            try:
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record) + "\n")
            except OSError as exc:
                logger.warning("Could not write %s: %s", path, exc)

        def fem_rx_correction_db(self) -> float:
            """dB currently taken out of RSSI and noise floor (0 when the LNA is off)."""
            return self._fem_gain_db if self._fem_rx_on else 0.0

        # -- noise floor ---------------------------------------------------

        def _fem_settle_seconds(self) -> float:
            applied = getattr(self, "applied_hardware_config", None)
            interval = None
            if isinstance(applied, dict):
                interval = applied.get("agc_reset_interval_seconds")
            try:
                interval = float(interval) if interval else 0.0
            except (TypeError, ValueError):
                interval = 0.0
            if interval <= 0:
                return DEFAULT_SETTLE_SECONDS
            return max(MIN_SETTLE_SECONDS, 2.0 * interval + 15.0)

        def _fem_floor_withheld(self, raw: float) -> bool:
            """True while ``raw`` may still belong to the state before the switch."""
            with self._fem_lock:
                changed_at = self._fem_changed_at
                if changed_at is None:
                    return False
                elapsed = _now() - changed_at
                if elapsed < self._fem_settle_seconds():
                    return True
                before = self._fem_floor_before
                if before is not None:
                    moved = (raw - before) if self._fem_rx_on else (before - raw)
                    if moved < EVIDENCE_SHARE * self._fem_gain_db:
                        if elapsed >= STUCK_WARNING_SECONDS and not self._fem_stuck_warned:
                            self._fem_stuck_warned = True
                            logger.warning(
                                "The modem's noise floor has not followed the LNA switch "
                                "(%s dBm before, %s dBm now): it is not recorded until it "
                                "does. Check the AGC reset interval and fem_rx_gain_db.",
                                before,
                                raw,
                            )
                        return True
                self._fem_changed_at = None
                self._fem_floor_before = None
                return False

        def get_noise_floor(self, timeout=None):
            raw = super().get_noise_floor(timeout)
            if raw is None or raw == 0 or self._fem_rx_on is None:
                return raw
            if self._fem_floor_withheld(raw):
                return None
            with self._fem_lock:
                self._fem_last_raw_floor = raw
            return _lowered(raw, self.fem_rx_correction_db())

        # -- RSSI ----------------------------------------------------------

        def _dispatch_rx_callback(self, data, rssi, snr):
            return super()._dispatch_rx_callback(
                data, _lowered(rssi, self.fem_rx_correction_db()), snr
            )

        def get_last_rssi(self):
            return _lowered(super().get_last_rssi(), self.fem_rx_correction_db())

        def get_current_rssi(self, timeout=None):
            return _lowered(super().get_current_rssi(timeout), self.fem_rx_correction_db())

        def get_stats(self):
            stats = super().get_stats()
            offset = self.fem_rx_correction_db()
            if offset and isinstance(stats, dict):
                for key in ("last_rssi", "noise_floor"):
                    if key in stats:
                        stats[key] = _lowered(stats[key], offset)
            return stats

        def _sync_get_status(self, timeout=None):
            status = super()._sync_get_status(timeout)
            offset = self.fem_rx_correction_db()
            if offset and isinstance(status, dict):
                for key in ("last_rssi", "last_signal_rssi"):
                    if key in status:
                        status[key] = _lowered(status[key], offset)
            return status

    FemCorrectedRadio.__name__ = base.__name__
    FemCorrectedRadio.__qualname__ = base.__qualname__
    return FemCorrectedRadio
