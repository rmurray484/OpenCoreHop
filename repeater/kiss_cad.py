"""Hardware channel activity detection on a KISS modem (OpenCoreHop).

Our KISS firmware, from vendor build 2, can listen for a LoRa preamble before
each transmission (CAD) instead of only knowing that it is already receiving a
packet. Two commands: 0x22 sets it, 0x23 reads it. Both answer with the state
read back and the number of transmissions the modem has held back because the
channel was busy, since it started.

A modem that does not know the commands (stock firmware, an older build) is
simply reported as not having CAD: nothing is sent to it twice.
"""

import logging
import struct
from typing import Optional

logger = logging.getLogger("KissCad")

HW_CMD_SET_CAD = 0x22
HW_CMD_GET_CAD = 0x23
HW_RESP_SET_CAD = 0xA2
HW_RESP_GET_CAD = 0xA3
HW_CAP_CAD = 1 << 4
TIMEOUT = 1.5


def has_cad(radio) -> bool:
    """True when the modem announced the capability at connection."""
    try:
        return bool(int(getattr(radio, "modem_capabilities", 0) or 0) & HW_CAP_CAD)
    except (TypeError, ValueError):
        return False


def _parse(resp, expected: int) -> Optional[dict]:
    if not resp or resp[0] != expected or len(resp[1]) < 5:
        return None
    data = bytes(resp[1][:5])
    return {"enabled": data[0] != 0, "held_back": struct.unpack("<I", data[1:5])[0]}


def read_cad(radio, timeout: float = TIMEOUT) -> Optional[dict]:
    """{"enabled", "held_back"}, or None when the modem has no CAD or gave no answer."""
    sender = getattr(radio, "_send_command", None)
    if not callable(sender) or not has_cad(radio):
        return None
    try:
        return _parse(sender(HW_CMD_GET_CAD, timeout=timeout), HW_RESP_GET_CAD)
    except Exception as exc:  # noqa: BLE001 - a modem being restarted
        logger.debug("CAD state not read: %s", exc)
        return None


def set_cad(radio, enabled: bool, timeout: float = TIMEOUT) -> Optional[dict]:
    """Turn CAD on or off; returns the state read back, None when it did not take.

    The modem refuses while a packet is on the air: the caller may try again.
    """
    sender = getattr(radio, "_send_command", None)
    if not callable(sender) or not has_cad(radio):
        return None
    try:
        resp = sender(HW_CMD_SET_CAD, bytes([1 if enabled else 0]), timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        logger.debug("CAD not set: %s", exc)
        return None
    state = _parse(resp, HW_RESP_SET_CAD)
    if state is None:
        logger.warning("Modem did not accept CAD %s", "on" if enabled else "off")
    return state


def wanted(config: dict) -> bool:
    """kiss.cad in the configuration; off unless asked for."""
    kiss = config.get("kiss") if isinstance(config, dict) else None
    return bool(kiss.get("cad")) if isinstance(kiss, dict) else False


def apply_from_config(radio, config: dict, attempts: int = 3, sleep=None) -> Optional[dict]:
    """At start-up: put the modem in the state the configuration asks for."""
    import time as _time

    if not has_cad(radio):
        if wanted(config):
            logger.warning("kiss.cad is on, but this modem's firmware has no CAD (needs build 2)")
        return None
    want = wanted(config)
    for attempt in range(attempts):
        state = set_cad(radio, want)
        if state is not None:
            logger.info(
                "Modem CAD %s",
                "on: it listens before each transmission" if state["enabled"] else "off",
            )
            return state
        (sleep or _time.sleep)(0.5)  # busy sending: try again shortly
    return None
