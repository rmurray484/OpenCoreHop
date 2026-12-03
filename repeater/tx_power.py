"""What transmit power a radio can really be given (OpenCoreHop).

The figure in ``radio.tx_power`` is the power of the radio chip, in dBm, not
what leaves the antenna: a board with an amplifier after the chip (a Heltec V4
gives about 22 dBm for a setting of 10) puts out more than the setting says.

A chip only takes what it was built for. An SX126x holds -9 to 22; asked for
more, its driver refuses and the chip keeps the power it had. MeshCore's own
command line accepts -9 to 30 for every board, and a KISS modem answers "OK"
whatever it is asked: on 3 December 2026 a repeater set to 28 said 28
everywhere and went on sending exactly as before. So the node holds the line
itself: it does not store, show or send a power its radio would refuse.
"""

from typing import Any, Mapping, Optional

CHIP_MIN_DBM = -9
# What MeshCore's own command line accepts, for a radio that says nothing of itself.
PROTOCOL_MAX_DBM = 30
# The chip behind the boards a KISS modem runs on. `kiss.max_tx_power` says otherwise.
KISS_MAX_DBM = 22

_KISS_TYPES = ("kiss", "kiss-modem")
# Radios driven directly, whose chip is in their name.
_SX126X_TYPES = ("sx1262", "sx1262_ch341")
SX126X_MAX_DBM = 22


def _declared(radio: Any) -> Optional[int]:
    """The limit a radio backend states for itself, or None."""
    getter = getattr(radio, "get_max_tx_power_dbm", None)
    value = None
    if callable(getter):
        try:
            value = getter()
        except Exception:
            value = None
    if value is None:
        value = getattr(radio, "max_tx_power_dbm", None)
    if isinstance(value, bool):
        return None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def limit_dbm(config: Optional[Mapping[str, Any]], radio: Any = None) -> int:
    """The highest chip power this node's radio takes."""
    declared = _declared(radio)
    if declared is not None:
        return declared
    config = config if isinstance(config, Mapping) else {}
    radio_type = str(config.get("radio_type") or "").strip().lower()
    if radio_type in _KISS_TYPES:
        kiss = config.get("kiss")
        override = kiss.get("max_tx_power") if isinstance(kiss, Mapping) else None
        if override is not None and not isinstance(override, bool):
            try:
                return int(override)
            except (TypeError, ValueError):
                pass
        return KISS_MAX_DBM
    if radio_type in _SX126X_TYPES:
        return SX126X_MAX_DBM
    return PROTOCOL_MAX_DBM


def refusal(value: Any, config: Optional[Mapping[str, Any]], radio: Any = None) -> Optional[str]:
    """Why this power cannot be given to the radio, in words for whoever asked; None if it can."""
    if isinstance(value, bool):
        return "TX power must be a whole number of dBm"
    try:
        power = int(str(value).strip())
    except (TypeError, ValueError):
        return "TX power must be a whole number of dBm"
    top = limit_dbm(config, radio)
    if power < CHIP_MIN_DBM or power > top:
        return (
            f"this radio takes {CHIP_MIN_DBM} to {top} dBm "
            "(power of the radio chip, before any amplifier)"
        )
    return None


def applied_dbm(asked: Any, config: Optional[Mapping[str, Any]], radio: Any = None) -> int:
    """The power to hand the radio for a configured one: the same, kept within what it takes."""
    try:
        power = int(asked)
    except (TypeError, ValueError):
        power = limit_dbm(config, radio)
    return max(CHIP_MIN_DBM, min(limit_dbm(config, radio), power))
