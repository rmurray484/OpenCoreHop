"""KISS modem inventory (OpenCoreHop).

    GET /api/kiss_modem/status   the modem in service and the serial ports that could hold one

Read-only. It reports what the running modem says about itself (board, firmware
version, public key) and which USB serial adapters are plugged in, so the console can
show which board is in service and which one could replace it. Nothing here writes to
a modem: flashing and firmware updates are a separate, explicit step.
"""

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import cherrypy

logger = logging.getLogger("KissModem")

# USB bridge -> what it usually is. A bridge chip never proves the board behind it,
# so these are worded as hints.
USB_HINTS = {
    (0x10C4, 0xEA60): "CP210x bridge (Heltec V3, Heltec Wireless Stick, many ESP32 boards)",
    (0x303A, 0x1001): "ESP32-S3 native USB (Heltec V4 and other ESP32-S3 boards)",
    (0x1A86, 0x55D4): "CH9102 bridge (LilyGo and other ESP32 boards)",
    (0x1A86, 0x7523): "CH340 bridge (various boards)",
    (0x239A, 0x8029): "nRF52840 native USB (RAK4631)",
}

CAPABILITY_NAMES = (
    (1 << 0, "agc_reset"),
    (1 << 1, "fem_rx_gain"),
    (1 << 2, "fem_tx_gain"),
    (1 << 3, "rx_boosted_gain"),
)

DEVICE_NAME_TTL_S = 300.0
_BY_ID_DIR = "/dev/serial/by-id"


def usb_hint(vid: Optional[int], pid: Optional[int]) -> Optional[str]:
    if vid is None or pid is None:
        return None
    return USB_HINTS.get((int(vid), int(pid)))


def capability_names(mask: Any) -> List[str]:
    try:
        value = int(mask or 0)
    except (TypeError, ValueError):
        return []
    return [name for bit, name in CAPABILITY_NAMES if value & bit]


def _by_id_links(directory: str = _BY_ID_DIR) -> Dict[str, str]:
    """Map real device path -> stable /dev/serial/by-id path."""
    links: Dict[str, str] = {}
    try:
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            links.setdefault(os.path.realpath(path), path)
    except OSError:
        pass
    return links


def list_serial_ports(comports: Optional[Callable[[], list]] = None, by_id=None) -> List[dict]:
    """USB serial adapters present on the machine; on-board UARTs are left out."""
    if comports is None:
        try:
            from serial.tools import list_ports
        except ImportError:
            return []
        comports = list_ports.comports
    links = _by_id_links() if by_id is None else by_id
    ports = []
    try:
        found = list(comports())
    except Exception as exc:  # noqa: BLE001 - an inventory must never break the console
        logger.warning("Serial port listing failed: %s", exc)
        return []
    for port in found:
        vid, pid = getattr(port, "vid", None), getattr(port, "pid", None)
        if vid is None or pid is None:
            continue
        ports.append(
            {
                "device": port.device,
                "stable_path": links.get(os.path.realpath(port.device)),
                "usb_id": f"{int(vid):04x}:{int(pid):04x}",
                "product": getattr(port, "product", None),
                "manufacturer": getattr(port, "manufacturer", None),
                "serial_number": getattr(port, "serial_number", None),
                "hint": usb_hint(vid, pid),
            }
        )
    return sorted(ports, key=lambda p: p["device"])


def same_port(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except OSError:
        return a == b


HW_CMD_GET_VERSION = 0x11
HW_RESP_VERSION = 0x91


def read_vendor_build(radio) -> Optional[int]:
    """Second byte of the modem's GetVersion reply.

    Stock MeshCore firmware always answers 0 there. OpenCoreHop firmware builds number
    their releases in that byte, which is how the console tells one build from another.
    """
    sender = getattr(radio, "_send_command", None)
    if not callable(sender):
        return None
    try:
        reply = sender(HW_CMD_GET_VERSION)
    except Exception as exc:  # noqa: BLE001 - reported as unknown
        logger.debug("Modem version unavailable: %s", exc)
        return None
    if not reply or reply[0] != HW_RESP_VERSION or len(reply[1]) < 2:
        return None
    return int(reply[1][1])


def read_device_name(radio) -> Optional[str]:
    reader = getattr(radio, "get_device_name", None)
    if not callable(reader):
        return None
    try:
        return reader()
    except Exception as exc:  # noqa: BLE001 - reported as unknown
        logger.debug("Modem device name unavailable: %s", exc)
        return None


class _ModemFactsCache:
    """Board name and build cost serial round trips; ask once per connection, not per page."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key: Optional[tuple] = None
        self._facts: Optional[dict] = None
        self._at = 0.0

    def get(self, radio) -> dict:
        identity = getattr(radio, "modem_identity", None)
        key = (id(radio), bytes(identity) if identity else None, getattr(radio, "port", None))
        now = time.monotonic()
        with self._lock:
            fresh = now - self._at < DEVICE_NAME_TTL_S
            if key == self._key and self._facts and self._facts.get("board") and fresh:
                return dict(self._facts)
        facts = {"board": read_device_name(radio), "vendor_build": read_vendor_build(radio)}
        with self._lock:
            self._key, self._facts, self._at = key, facts, now
        return dict(facts)


_modem_facts = _ModemFactsCache()


def modem_summary(radio, facts_cache: _ModemFactsCache = _modem_facts) -> Optional[dict]:
    """What the running KISS modem reports; None when the radio is not a KISS modem."""
    if radio is None or not callable(getattr(radio, "get_device_name", None)):
        return None
    connected = bool(getattr(radio, "is_connected", False))
    identity = getattr(radio, "modem_identity", None)
    facts = facts_cache.get(radio) if connected else {}
    return {
        "connected": connected,
        "port": getattr(radio, "port", None),
        "baud_rate": getattr(radio, "baudrate", None),
        "board": facts.get("board"),
        "firmware_version": getattr(radio, "modem_version", None),
        # 0 = stock MeshCore firmware, 1 and up = an OpenCoreHop build, None = unknown.
        "vendor_build": facts.get("vendor_build"),
        "public_key": bytes(identity).hex() if identity else None,
        "capabilities": capability_names(getattr(radio, "modem_capabilities", None)),
    }


class KissModemAPIEndpoints:
    def __init__(self, config_manager=None, config: Optional[dict] = None) -> None:
        self.config_manager = config_manager
        self.config = config if isinstance(config, dict) else {}

    def _radio(self):
        reader = getattr(self.config_manager, "default_physical_radio", None)
        try:
            return reader() if callable(reader) else None
        except Exception as exc:  # noqa: BLE001 - reported as no modem
            logger.debug("Default radio unavailable: %s", exc)
            return None

    def build_status(self) -> dict:
        modem = modem_summary(self._radio())
        ports = list_serial_ports()
        in_service = modem.get("port") if modem else None
        for port in ports:
            port["in_service"] = same_port(port["device"], in_service)
        radio_type = self.config.get("radio_type")
        return {
            "radio_type": str(radio_type).lower().strip() if radio_type is not None else None,
            "modem": modem,
            "ports": ports,
        }

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def status(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "GET":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        return {"success": True, **self.build_status()}
