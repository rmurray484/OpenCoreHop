"""A look across the band with the node's own modem (OpenCoreHop).

Our KISS firmware, from vendor build 3, can tune its receiver across a range of
frequencies, note the strongest and the average level heard on each, and come
back to its channel. It is a level meter stepped across the band: it shows what
is occupied and how strongly, not what the signal is.

The modem hears nothing on the node's own channel while it sweeps (about five
seconds for the whole 902-928 MHz band), so a sweep is something an operator
asks for, never something left running. The modem refuses while a packet waits
to go out.
"""

import logging
import struct
import time

logger = logging.getLogger("KissScan")

HW_CMD_SCAN_BAND = 0x24
HW_RESP_SCAN_BAND = 0xA4
HW_RESP_ERROR = 0xF1
HW_ERR_TX_BUSY = 0x07
HW_CAP_BAND_SCAN = 1 << 5
POINTS_PER_REQUEST = 200
MAX_POINTS = 600
MAX_DWELL_MS = 50
# What the radio chip can tune to; the band of interest is far inside it.
LOWEST_HZ = 150_000_000
HIGHEST_HZ = 960_000_000


class ScanError(Exception):
    """A message for the operator."""


def has_scan(radio) -> bool:
    try:
        return bool(int(getattr(radio, "modem_capabilities", 0) or 0) & HW_CAP_BAND_SCAN)
    except (TypeError, ValueError):
        return False


def plan(start_hz, stop_hz, step_hz, dwell_ms) -> dict:
    """Check a request and say what it will cost. Raises ScanError with the reason."""
    try:
        start_hz, stop_hz, step_hz, dwell_ms = (
            int(start_hz),
            int(stop_hz),
            int(step_hz),
            int(dwell_ms),
        )
    except (TypeError, ValueError):
        raise ScanError("Frequencies, step and listening time must be numbers.") from None
    if not LOWEST_HZ <= start_hz < stop_hz <= HIGHEST_HZ:
        raise ScanError("The range must lie between 150 and 960 MHz, start below end.")
    if step_hz < 1000:
        raise ScanError("The step must be at least 1 kHz.")
    if not 1 <= dwell_ms <= MAX_DWELL_MS:
        raise ScanError(f"The listening time per frequency must be 1 to {MAX_DWELL_MS} ms.")
    points = (stop_hz - start_hz) // step_hz + 1
    if points > MAX_POINTS:
        raise ScanError(
            f"That is {points} frequencies; {MAX_POINTS} at most. Use a larger step or a narrower range."
        )
    return {
        "start_hz": start_hz,
        "step_hz": step_hz,
        "points": points,
        "dwell_ms": dwell_ms,
        # tuning and settling cost a few milliseconds on top of the listening time
        "seconds": round(points * (dwell_ms + 6) / 1000.0, 1),
    }


def scan_band(radio, start_hz, stop_hz, step_hz, dwell_ms, clock=time.time) -> dict:
    """Sweep and return {"start_hz", "step_hz", "peak": [...], "mean": [...], ...}."""
    request = plan(start_hz, stop_hz, step_hz, dwell_ms)
    sender = getattr(radio, "_send_command", None)
    if not callable(sender) or not has_scan(radio):
        raise ScanError(
            "This modem's firmware cannot sweep the band (it needs OpenCoreHop build 3 or later)."
        )
    peak: list = []
    mean: list = []
    began = clock()
    done = 0
    while done < request["points"]:
        count = min(POINTS_PER_REQUEST, request["points"] - done)
        payload = struct.pack(
            "<IIHB",
            request["start_hz"] + done * request["step_hz"],
            request["step_hz"],
            count,
            request["dwell_ms"],
        )
        try:
            resp = sender(
                HW_CMD_SCAN_BAND, payload, timeout=count * (request["dwell_ms"] + 6) / 1000.0 + 3.0
            )
        except Exception as exc:  # noqa: BLE001 - a modem being restarted
            raise ScanError(f"The modem could not be reached: {type(exc).__name__}.") from None
        if not resp:
            raise ScanError("The modem did not answer.")
        if resp[0] == HW_RESP_ERROR:
            code = resp[1][0] if resp[1] else None
            if code == HW_ERR_TX_BUSY:
                raise ScanError("The modem has a packet to send; try again in a moment.")
            raise ScanError("The modem refused the sweep.")
        data = bytes(resp[1])
        if resp[0] != HW_RESP_SCAN_BAND or len(data) < 10:
            raise ScanError("The modem's answer was not a sweep.")
        measured = struct.unpack("<H", data[8:10])[0]
        if measured == 0 or len(data) < 10 + 2 * measured:
            raise ScanError("The radio refused these frequencies.")
        values = struct.unpack(f"{2 * measured}b", data[10 : 10 + 2 * measured])
        peak.extend(values[:measured])
        mean.extend(values[measured:])
        done += measured
        if measured < count:
            break  # the radio stopped at a frequency it cannot tune to
    return {
        "start_hz": request["start_hz"],
        "step_hz": request["step_hz"],
        "dwell_ms": request["dwell_ms"],
        "points": len(peak),
        "asked_points": request["points"],
        "peak": peak,
        "mean": mean,
        "at": began,
        "took_seconds": round(clock() - began, 1),
    }
