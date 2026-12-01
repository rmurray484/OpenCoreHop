"""The node works with its own modem, not with whatever is plugged in (OpenCoreHop).

A serial port says very little about what is behind it: USB bridges of the same
make often share one serial number, and a port fixed by its position on the hub
follows the socket, not the board. A KISS modem does have something of its own:
its public key. The node remembers the key of the modem it was set up with
(`kiss.identity`) and, at start, refuses to work with a modem that answers with
another one. It then starts without a radio, says so, and waits for the right
modem or for the operator to accept the new one.

Within one run the library already refuses a different modem on reconnection;
this covers the other case, a restart or a boot with something else in the socket.
"""

import logging
import threading
from typing import Optional

logger = logging.getLogger("KissIdentity")

_lock = threading.Lock()
# The last modem refused at start: {"expected", "found", "port"}; None when none was.
_refused: Optional[dict] = None


class WrongModemError(RuntimeError):
    def __init__(self, expected: str, found: str, port: Optional[str] = None):
        self.expected = expected
        self.found = found
        self.port = port
        super().__init__(
            f"This is not the modem this node was set up with (expected {expected[:16]}…, "
            f"found {found[:16]}…). Plug the right modem back, or accept this one on the KISS Modem page"
        )


def normalise(value) -> Optional[str]:
    """A public key as 64 lowercase hex characters, or None when it is not one."""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).hex()
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if len(text) != 64 or any(c not in "0123456789abcdef" for c in text):
        return None
    return text


def expected_identity(config: dict) -> Optional[str]:
    kiss = config.get("kiss") if isinstance(config, dict) else None
    return normalise(kiss.get("identity")) if isinstance(kiss, dict) else None


def refused() -> Optional[dict]:
    with _lock:
        return dict(_refused) if _refused else None


def clear_refusal() -> None:
    global _refused
    with _lock:
        _refused = None


def check(radio, config: dict, port: Optional[str] = None) -> None:
    """Raise WrongModemError when the connected modem is not the expected one.

    Nothing to compare (no key remembered yet, or a modem that gives none) is
    not a refusal: the key cannot contradict what is not known.
    """
    global _refused
    expected = expected_identity(config)
    found = normalise(getattr(radio, "modem_identity", None))
    if expected is None or found is None or expected == found:
        with _lock:
            _refused = None
        return
    with _lock:
        _refused = {"expected": expected, "found": found, "port": port}
    raise WrongModemError(expected, found, port)


def learn(radio, config: dict) -> Optional[str]:
    """First start with a modem: remember its key. Returns it when it was just learnt."""
    if not isinstance(config, dict) or not isinstance(config.get("kiss"), dict):
        return None
    if expected_identity(config) is not None:
        return None
    found = normalise(getattr(radio, "modem_identity", None))
    if found is None:
        return None
    config["kiss"]["identity"] = found
    logger.info("Modem %s… remembered as this node's modem", found[:16])
    return found


def adopt(config: dict) -> Optional[str]:
    """Accept the modem that was refused at start as this node's modem."""
    waiting = refused()
    if not waiting or not isinstance(config, dict):
        return None
    config.setdefault("kiss", {})["identity"] = waiting["found"]
    logger.warning(
        "Modem %s… accepted in place of %s…; it is used from the next start",
        waiting["found"][:16],
        waiting["expected"][:16],
    )
    return waiting["found"]
