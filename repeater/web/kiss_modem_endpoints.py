"""KISS modem inventory (OpenCoreHop).

    GET  /api/kiss_modem/status   the modem in service and the serial ports that could hold one
    POST /api/kiss_modem/flash    flash the modem in service; body {"confirm": true, "build": N}

The status reports what the running modem says about itself (board, firmware
version, public key) and which USB serial adapters are plugged in, so the console can
show which board is in service and which one could replace it. Flashing only ever
touches the modem in service, with a build shipped in the program for that exact board,
and only on an explicit, confirmed request (see repeater/kiss_flash.py).
"""

import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import cherrypy

from repeater import kiss_cad, kiss_flash, kiss_identity, kiss_scan
from repeater.config import resolve_storage_dir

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

    def forget(self) -> None:
        with self._lock:
            self._key, self._facts, self._at = None, None, 0.0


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


# -- how the modem is doing ------------------------------------------------------
#
# A handful of one-millisecond questions (temperature of the chip, supply
# voltage, counters, power), asked at most once every VITALS_TTL seconds however
# many screens are open, each with a short wait. The first one left unanswered
# ends the round: a modem that is busy or restarting is not asked five more things.

VITALS_TTL = 10.0
VITALS_TIMEOUT = 1.0
_HW_GET_MCU_TEMP = 0x14
_HW_RESP_MCU_TEMP = 0x94
_HW_RESP_ERROR = 0xF1
# What a lithium cell or a USB-fed battery input can plausibly read; outside
# this the pin is floating (no battery fitted) and the figure means nothing.
_SUPPLY_MV_RANGE = (2500, 6000)
# The figures a round may lack and the last good reading may stand in for.
_KEPT_FIGURES = ("temperature_c", "supply_mv")


# OpenCoreHop: what the last supply reading was like, so that the journal says once
# why an app shows no voltage (and once that it is back), not at every round.
_supply_state: Optional[str] = None


def _note_supply(supply) -> None:
    """Say in the journal, when it changes, whether the modem's supply reading can be used."""
    global _supply_state
    if isinstance(supply, bool) or not isinstance(supply, int):
        state, said = "unanswered", "the modem gave no answer"
    elif _SUPPLY_MV_RANGE[0] <= supply <= _SUPPLY_MV_RANGE[1]:
        state, said = "usable", ""
    else:
        state = "out of range"
        said = "%d mV is outside %d to %d mV (nothing on the battery input?)" % (
            supply,
            _SUPPLY_MV_RANGE[0],
            _SUPPLY_MV_RANGE[1],
        )
    if state == _supply_state:
        return
    if state == "usable":
        if _supply_state is not None:
            logger.info("Modem supply reading is usable again: %d mV", supply)
    else:
        logger.info("Modem supply reading cannot be used: %s", said)
    _supply_state = state


class _Unanswered(Exception):
    """The modem did not answer; stop asking for this round."""


def _mcu_temperature(radio) -> Optional[float]:
    sender = getattr(radio, "_send_command", None)
    if not callable(sender):
        return None
    resp = sender(_HW_GET_MCU_TEMP, timeout=VITALS_TIMEOUT)
    if not resp:
        raise _Unanswered()
    if resp[0] == _HW_RESP_MCU_TEMP and len(resp[1]) >= 2:
        tenths = int.from_bytes(bytes(resp[1][:2]), "little", signed=True)
        # ESP32 reports nonsense until its sensor has settled.
        return tenths / 10.0 if -40 <= tenths / 10.0 <= 125 else None
    return None  # an error reply: this board has no such sensor


def _asked(radio, name: str):
    reader = getattr(radio, name, None)
    if not callable(reader):
        return None
    value = reader(timeout=VITALS_TIMEOUT)
    if value is None:
        raise _Unanswered()
    return value


def read_vitals(radio, clock: Callable[[], float] = time.time) -> Optional[dict]:
    """What the running KISS modem says about itself; None when there is none."""
    if radio is None or not callable(getattr(radio, "get_device_name", None)):
        return None
    vitals: Dict[str, Any] = {
        "connected": bool(getattr(radio, "is_connected", False)),
        "read_at": clock(),
        "complete": False,
        "temperature_c": None,
        "supply_mv": None,
        "tx_power_dbm": None,
        "noise_floor_dbm": None,
        "received": None,
        "sent": None,
        "receive_errors": None,
        # {"enabled", "held_back"} when the modem can listen before sending, else None.
        "cad": None,
    }
    applied = getattr(radio, "applied_hardware_config", None)
    applied = applied if isinstance(applied, dict) else {}
    vitals["settings"] = {
        "rx_boosted_gain": applied.get("rx_boosted_gain"),
        "fem_rx_gain": applied.get("fem_rx_gain"),
        "fem_tx_gain": applied.get("fem_tx_gain"),
        "agc_reset_interval_seconds": applied.get("agc_reset_interval_seconds"),
    }
    if not vitals["connected"]:
        return vitals
    try:
        stats = _asked(radio, "get_modem_stats")
        if isinstance(stats, dict):
            vitals["received"] = stats.get("rx")
            vitals["sent"] = stats.get("tx")
            vitals["receive_errors"] = stats.get("errors")
        vitals["temperature_c"] = _mcu_temperature(radio)
        vitals["tx_power_dbm"] = _asked(radio, "get_tx_power")
        # A noise floor can be missing while the modem answers well: the modem
        # gives none until it has sampled one, and OpenCoreHop's LNA guard holds
        # it back for a minute and a half after it has noted the LNA state, every
        # start included (see fem_gain). Taken for a question left unanswered, it
        # ended the round here, before the supply voltage was asked: an app
        # showed 0 V for that minute and a half after each start (found
        # 23 December 2026). It is one figure not known yet, no more; a modem
        # gone silent has already stopped the round at the questions above.
        floor_reader = getattr(radio, "get_noise_floor", None)
        if callable(floor_reader):
            vitals["noise_floor_dbm"] = floor_reader(timeout=VITALS_TIMEOUT)
        vitals["complete"] = True
        vitals["cad"] = kiss_cad.read_cad(radio, timeout=VITALS_TIMEOUT)
        # Last, and optional: a board without a battery input answers with an
        # error, which the library reports the same way as no answer at all.
        reader = getattr(radio, "get_battery", None)
        supply = reader(timeout=VITALS_TIMEOUT) if callable(reader) else None
        if isinstance(supply, int) and _SUPPLY_MV_RANGE[0] <= supply <= _SUPPLY_MV_RANGE[1]:
            vitals["supply_mv"] = supply
        if callable(reader):
            _note_supply(supply)
    except _Unanswered:
        logger.debug("Modem left a question unanswered; vitals round ended early")
    except Exception as exc:  # noqa: BLE001 - a modem being restarted or flashed
        logger.debug("Modem vitals unavailable: %s", exc)
    return vitals


class _VitalsCache:
    def __init__(self, ttl: float = VITALS_TTL, clock: Callable[[], float] = time.monotonic):
        self._ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._at = None
        self._key = None
        self._value: Optional[dict] = None
        # OpenCoreHop: the last usable temperature and supply, each with the time
        # of the round that gave it: {name: (value, read_at)}.
        self._good: Dict[str, tuple] = {}

    def get(self, radio, reader: Callable[[Any], Optional[dict]] = read_vitals) -> Optional[dict]:
        # One reader at a time: screens that ask together share one round.
        with self._lock:
            now = self._clock()
            if self._key == id(radio) and self._at is not None and now - self._at < self._ttl:
                return self._value
            if self._key != id(radio):
                self._good = {}  # another radio: its figures are not this one's
            self._value = reader(radio)
            self._key = id(radio)
            self._at = self._clock()
            self._remember_good(self._value)
            return self._value

    def _remember_good(self, vitals) -> None:
        if not isinstance(vitals, dict):
            return
        read_at = vitals.get("read_at")
        if isinstance(read_at, bool) or not isinstance(read_at, (int, float)):
            return
        for name in _KEPT_FIGURES:
            value = vitals.get(name)
            if not isinstance(value, bool) and isinstance(value, (int, float)):
                self._good[name] = (value, read_at)

    def last_good(self, name: str) -> Optional[tuple]:
        """(value, read_at) of the last round that gave this figure, or None."""
        with self._lock:
            return self._good.get(name)

    def forget(self) -> None:
        with self._lock:
            self._at = None
            self._good = {}  # the modem was flashed or changed: start again

    def peek(self) -> Optional[dict]:
        """The last round kept, however old, without asking the modem anything."""
        with self._lock:
            return dict(self._value) if isinstance(self._value, dict) else None


_vitals = _VitalsCache()

# How old a round may be and still be told to the mesh as the modem's present state.
# The recorder asks every RECORD_EVERY seconds; three missed rounds and it is history.
LAST_VITALS_MAX_AGE = 900.0


def last_vitals(
    max_age: float = LAST_VITALS_MAX_AGE,
    cache: Optional["_VitalsCache"] = None,
    clock: Callable[[], float] = time.time,
) -> Optional[dict]:
    """What the modem last said about itself, for whoever must answer at once.

    OpenCoreHop. The repeater, the rooms and the companions a node hosts all live
    on this one board: asked for their telemetry over the mesh, they answer with
    its real temperature and supply voltage, as a device running MeshCore's
    firmware answers with its own. This never talks to the modem (a mesh request
    is answered from the event loop, and a serial round trip there would hold up
    every packet): it hands back the last round the recorder or a screen got,
    or None when there is none, the modem is away, or the round is too old.
    """
    kept = cache if cache is not None else _vitals
    vitals = kept.peek()
    if not vitals or not vitals.get("connected"):
        return None
    read_at = vitals.get("read_at")
    if not isinstance(read_at, (int, float)) or not 0 <= clock() - read_at <= max_age:
        return None
    # A round can come back without one figure: the modem did not answer that
    # question in time. Told as it is, an app showed 0 V, and a flat battery,
    # until the next round five minutes later (seen 13 December 2026). The last
    # reading that had the figure stands in, while it is itself recent enough to
    # be told; it is a measurement, only an older one. Never made up otherwise.
    for name in _KEPT_FIGURES:
        if vitals.get(name) is None:
            good = kept.last_good(name)
            if good is not None and 0 <= clock() - good[1] <= max_age:
                vitals[name] = good[0]
    return vitals


# The last band sweep, kept in memory for whoever opens the page next.
SCAN_MIN_INTERVAL = 20.0
_scan_lock = threading.Lock()
_last_scan: Optional[dict] = None


class VitalsRecorder:
    """Keeps a day of the modem's temperature and damaged-packet count, in memory.

    One vitals round every RECORD_EVERY seconds, whether or not a screen is
    open, so that the picture of the day exists when someone looks. Nothing is
    written to disk; a restart starts the day again.

    Right after a start the rounds come every RETRY_EVERY seconds instead, until
    the modem has given each figure a contact is told (see last_vitals), and for
    QUICK_ROUNDS rounds at most.
    """

    RECORD_EVERY = 300.0
    KEEP = 288  # a day at one point every five minutes
    # Let the radio finish starting before the first round.
    FIRST_ROUND_AFTER = 45.0
    RETRY_EVERY = 15.0
    # Three minutes of them: a board with nothing on its battery input never
    # gives a supply voltage, and must not be asked every few seconds for ever.
    QUICK_ROUNDS = 12

    def __init__(
        self,
        radio_getter: Callable[[], Any],
        cache: _VitalsCache = _vitals,
        busy: Optional[Callable[[], bool]] = None,
        clock: Callable[[], float] = time.time,
    ):
        self._radio_getter = radio_getter
        self._cache = cache
        self._busy = busy or (lambda: _flash_state.snapshot()["state"] != "idle")
        self._clock = clock
        self._lock = threading.Lock()
        self._points: List[list] = []
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _ask(self) -> Optional[dict]:
        """One round asked of the modem, or None while it cannot be asked."""
        if self._busy():
            return None
        try:
            return self._cache.get(self._radio_getter())
        except Exception as exc:  # noqa: BLE001 - no radio yet, or one being restarted
            logger.debug("Vitals not recorded: %s", exc)
            return None

    def record_once(self) -> bool:
        return self._record(self._ask())

    def _record(self, vitals: Optional[dict]) -> bool:
        if not vitals or not vitals.get("complete"):
            return False
        cad = vitals.get("cad") or {}
        point = [
            round(self._clock()),
            vitals.get("temperature_c"),
            vitals.get("receive_errors"),
            vitals.get("received"),
            cad.get("held_back"),
        ]
        with self._lock:
            self._points.append(point)
            del self._points[: -self.KEEP]
        return True

    def history(self) -> List[list]:
        with self._lock:
            return [list(p) for p in self._points]

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="modem-vitals", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _missing_figures(self, vitals: Optional[dict]) -> List[str]:
        """The figures a contact is told that the modem has not given once yet.

        None of them when this round found no KISS modem to ask (another kind of
        radio, or a modem being flashed): there is nothing to ask again.
        """
        reader = getattr(self._cache, "last_good", None)
        if not isinstance(vitals, dict) or not callable(reader):
            return []
        return [name for name in _KEPT_FIGURES if reader(name) is None]

    def _run(self) -> None:
        if self._stop.wait(self.FIRST_ROUND_AFTER):
            return
        # A round can come back without the supply voltage or the temperature:
        # the modem did not answer that question in time. Later in the day the
        # last reading that had the figure covers for it (see last_vitals). Right
        # after a start there is no such reading: waiting RECORD_EVERY for the
        # next round left an app showing 0 V, and an empty battery, for five
        # minutes (seen 22 December 2026). So the first rounds are asked again
        # soon, until every figure has come once.
        quick_left = self.QUICK_ROUNDS
        asked_again = 0
        recorded = False
        soon = False
        while not self._stop.is_set():
            vitals = self._ask()
            # A round asked again soon is for the figures: the day's picture
            # keeps one point per usual round, not one every few seconds.
            if not (soon and recorded):
                recorded = self._record(vitals) or recorded
            if quick_left > 0:
                missing = self._missing_figures(vitals)
                soon = bool(missing)
                if soon:
                    quick_left -= 1
                    asked_again += 1
                    if quick_left == 0:
                        logger.info(
                            "Modem has not given %s in %d rounds since the start; "
                            "asking every %d s from now on",
                            " or ".join(missing),
                            asked_again,
                            self.RECORD_EVERY,
                        )
                else:
                    quick_left = 0
                    if asked_again:
                        logger.info(
                            "Modem gave every figure %d s after the first round",
                            asked_again * self.RETRY_EVERY,
                        )
            else:
                soon = False
            self._stop.wait(self.RETRY_EVERY if soon else self.RECORD_EVERY)


_flash_state = kiss_flash.FlashState()


def firmware_summary(modem: Optional[dict], state: Optional[kiss_flash.FlashState] = None) -> dict:
    """Builds the program ships for the board in service, and whether one is newer."""
    tool = kiss_flash.find_esptool()
    board = modem.get("board") if modem else None
    builds = kiss_flash.builds_for_board(board, kiss_flash.load_catalogue()) if board else []
    running = modem.get("vendor_build") if modem else None
    latest = builds[0]["build"] if builds else None
    return {
        "tool_available": tool is not None,
        "tool_reason": None if tool else kiss_flash.esptool_missing_reason(),
        "builds": [kiss_flash.public_build(b) for b in builds],
        "latest_build": latest,
        # Stock firmware (0) and an older OpenCoreHop build both have something newer on offer.
        "update_available": latest is not None and running is not None and running < latest,
        "job": (state or _flash_state).snapshot(),
    }


class KissModemAPIEndpoints:
    def __init__(self, config_manager=None, config: Optional[dict] = None) -> None:
        self.config_manager = config_manager
        self.config = config if isinstance(config, dict) else {}
        self._flashing_modem: Optional[dict] = None
        self.recorder = VitalsRecorder(self._radio)

    def _radio(self):
        reader = getattr(self.config_manager, "default_physical_radio", None)
        try:
            return reader() if callable(reader) else None
        except Exception as exc:  # noqa: BLE001 - reported as no modem
            logger.debug("Default radio unavailable: %s", exc)
            return None

    def build_status(self) -> dict:
        busy = _flash_state.snapshot()["state"] != "idle"
        if busy:
            # The port belongs to esptool: do not talk to the modem. Report the board
            # as it was when the flash started, so a page opened meanwhile still
            # knows which board is being flashed.
            modem = dict(self._flashing_modem, connected=False) if self._flashing_modem else None
        else:
            modem = modem_summary(self._radio())
        ports = list_serial_ports()
        in_service = modem.get("port") if modem else None
        for port in ports:
            port["in_service"] = same_port(port["device"], in_service)
        firmware = firmware_summary(modem)
        firmware["flashing"] = busy
        radio_type = self.config.get("radio_type")
        return {
            "radio_type": str(radio_type).lower().strip() if radio_type is not None else None,
            "modem": modem,
            "ports": ports,
            "firmware": firmware,
            # The modem this node was set up with, and the one it refused at start, if any.
            "identity": {
                "expected": kiss_identity.expected_identity(self.config),
                "refused": kiss_identity.refused(),
            },
        }

    def start_flash(self, body: dict) -> Optional[str]:
        """Validate a flash request and start it. Returns an error text, or None once started."""
        if body.get("confirm") is not True:
            return 'Send {"confirm": true} to flash the modem.'
        radio = self._radio()
        modem = modem_summary(radio)
        if modem is None:
            return "This node does not use a KISS modem."
        if not modem["connected"] or not modem["board"]:
            return "The modem is not connected, so its board is unknown."
        tool = kiss_flash.find_esptool()
        if tool is None:
            return kiss_flash.esptool_missing_reason()
        builds = kiss_flash.builds_for_board(modem["board"], kiss_flash.load_catalogue())
        try:
            wanted = int(body.get("build"))
        except (TypeError, ValueError):
            return "Name the build to flash."
        build = next((b for b in builds if b["build"] == wanted), None)
        if build is None:
            return f"No build {wanted} is shipped for {modem['board']}."
        backup_dir = None
        if body.get("backup", True) is not False:
            backup_dir = resolve_storage_dir(self.config) / "kiss-backups"
        if not _flash_state.begin():
            return "A flash is already running."
        self._flashing_modem = modem
        logger.warning(
            "[KissFlash] Flashing build %s on %s (%s) from the web console",
            build["build"],
            modem["board"],
            modem["port"],
        )
        threading.Thread(
            target=kiss_flash.run_flash,
            args=(radio, build, tool, _flash_state),
            kwargs={"backup_dir": backup_dir, "read_build": self._fresh_build},
            daemon=True,
            name="kiss-flash",
        ).start()
        return None

    @staticmethod
    def _fresh_build(radio) -> Optional[int]:
        # The cache still holds what the previous firmware answered.
        _modem_facts.forget()
        return read_vendor_build(radio)

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def status(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "GET":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        return {"success": True, **self.build_status()}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def vitals(self, **kwargs):
        """Temperature, supply, counters and settings of the running modem."""
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "GET":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        if _flash_state.snapshot()["state"] != "idle":
            return {"success": True, "modem": None, "reason": "The modem is being flashed."}
        return {"success": True, "modem": _vitals.get(self._radio())}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def adopt(self, **kwargs):
        """POST {"confirm": true}: take the modem refused at start as this node's modem."""
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        body = getattr(cherrypy.request, "json", None)
        if not isinstance(body, dict) or body.get("confirm") is not True:
            cherrypy.response.status = 400
            return {"success": False, "error": 'Send {"confirm": true}.'}
        waiting = kiss_identity.refused()
        if not waiting:
            cherrypy.response.status = 409
            return {"success": False, "error": "No modem is waiting to be accepted."}
        found = kiss_identity.adopt(self.config)
        saved = False
        saver = getattr(self.config_manager, "save_to_file", None)
        if callable(saver):
            try:
                saved = bool(saver())
            except Exception as exc:  # noqa: BLE001
                logger.warning("Accepted modem not saved: %s", exc)
        if not saved:
            # Not kept: the next start would refuse it again. Say so rather than pretend.
            self.config.setdefault("kiss", {})["identity"] = waiting["expected"]
            cherrypy.response.status = 500
            return {
                "success": False,
                "error": "The configuration could not be saved; nothing was changed.",
            }
        kiss_identity.clear_refusal()
        return {
            "success": True,
            "identity": found,
            "message": "This modem is now the node's modem. Restart the service to use it.",
        }

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def cad(self, **kwargs):
        """GET: can the modem listen before sending, and does it. POST {"enabled": bool}: set it and keep it."""
        if cherrypy.request.method == "OPTIONS":
            return ""
        radio = self._radio()
        if cherrypy.request.method == "GET":
            return {
                "success": True,
                "supported": kiss_cad.has_cad(radio),
                "wanted": kiss_cad.wanted(self.config),
                "state": kiss_cad.read_cad(radio),
            }
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        body = getattr(cherrypy.request, "json", None)
        if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
            cherrypy.response.status = 400
            return {"success": False, "error": 'Send {"enabled": true} or {"enabled": false}.'}
        if not kiss_cad.has_cad(radio):
            cherrypy.response.status = 409
            return {
                "success": False,
                "error": "This modem's firmware cannot listen before sending (it needs OpenCoreHop build 2 or later).",
            }
        state = kiss_cad.set_cad(radio, body["enabled"])
        if state is None:
            cherrypy.response.status = 409
            return {
                "success": False,
                "error": "The modem did not take the change (it may be sending). Try again.",
            }
        # Kept, so that the modem is put back in this state at the next start.
        self.config.setdefault("kiss", {})["cad"] = state["enabled"]
        saved = False
        saver = getattr(self.config_manager, "save_to_file", None)
        if callable(saver):
            try:
                saved = bool(saver())
            except Exception as exc:  # noqa: BLE001
                logger.warning("CAD setting not saved: %s", exc)
        _vitals.forget()
        return {"success": True, "state": state, "saved": saved}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def scan(self, **kwargs):
        """GET: can this modem sweep the band, and the last sweep. POST: sweep now.

        POST {"confirm": true, "start_mhz": 902, "stop_mhz": 928, "step_khz": 100, "dwell_ms": 10}.
        The modem hears nothing on the node's channel while it sweeps.
        """
        global _last_scan
        if cherrypy.request.method == "OPTIONS":
            return ""
        radio = self._radio()
        node_hz = None
        try:
            node_hz = int((self.config.get("radio") or {}).get("frequency"))
        except (TypeError, ValueError):
            pass
        if cherrypy.request.method == "GET":
            return {
                "success": True,
                "supported": kiss_scan.has_scan(radio),
                "node_frequency_hz": node_hz,
                "last": _last_scan,
            }
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        body = getattr(cherrypy.request, "json", None)
        body = body if isinstance(body, dict) else {}
        if body.get("confirm") is not True:
            cherrypy.response.status = 400
            return {
                "success": False,
                "error": 'Send {"confirm": true}: the node hears nothing while its modem sweeps.',
            }
        if _flash_state.snapshot()["state"] != "idle":
            cherrypy.response.status = 409
            return {"success": False, "error": "The modem is being flashed."}
        try:
            start = float(body.get("start_mhz", 902)) * 1_000_000
            stop = float(body.get("stop_mhz", 928)) * 1_000_000
            step = float(body.get("step_khz", 100)) * 1000
            dwell = int(body.get("dwell_ms", 10))
            kiss_scan.plan(start, stop, step, dwell)
        except (TypeError, ValueError):
            cherrypy.response.status = 400
            return {"success": False, "error": "Range, step and listening time must be numbers."}
        except kiss_scan.ScanError as exc:
            cherrypy.response.status = 400
            return {"success": False, "error": str(exc)}
        if not _scan_lock.acquire(blocking=False):
            cherrypy.response.status = 409
            return {"success": False, "error": "A sweep is already under way."}
        try:
            if _last_scan and time.time() - _last_scan["at"] < SCAN_MIN_INTERVAL:
                cherrypy.response.status = 429
                return {
                    "success": False,
                    "error": "The band was swept a moment ago; the node needs to listen too. Try again shortly.",
                }
            try:
                result = kiss_scan.scan_band(radio, start, stop, step, dwell)
            except kiss_scan.ScanError as exc:
                cherrypy.response.status = 409
                return {"success": False, "error": str(exc)}
            logger.warning(
                "[BandScan] %d frequencies from %.3f MHz swept in %.1f s; nothing was received meanwhile",
                result["points"],
                result["start_hz"] / 1e6,
                result["took_seconds"],
            )
            _last_scan = result
            _vitals.forget()
            return {"success": True, "node_frequency_hz": node_hz, "last": result}
        finally:
            _scan_lock.release()

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def vitals_history(self, **kwargs):
        """A day of [time, chip temperature, damaged packets so far, received so far]."""
        if cherrypy.request.method == "OPTIONS":
            return ""
        return {
            "success": True,
            "every_seconds": VitalsRecorder.RECORD_EVERY,
            "points": self.recorder.history(),
        }

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def flash(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        body = getattr(cherrypy.request, "json", None)
        refused = self.start_flash(body if isinstance(body, dict) else {})
        if refused:
            cherrypy.response.status = 409 if "already running" in refused else 400
            return {"success": False, "error": refused}
        return {"success": True, "message": "Flashing the modem. Keep this page open."}
