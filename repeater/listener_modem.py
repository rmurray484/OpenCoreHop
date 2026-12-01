"""A second modem that only listens (OpenCoreHop).

The node's modem cannot look across the band without leaving its channel. A
second KISS modem can: it relays nothing, never transmits, and spends its time
sweeping the band so that the node knows what else is on the air around it,
continuously, while its own modem keeps working undisturbed.

Chosen by the operator on the KISS Modem page and remembered by its public key
(`listener.identity`), not by its socket: if it is moved to another socket it is
found again by asking the other USB serial devices for their key, never by
configuring them. Everything it learns stays in memory.

    listener:
      identity: <64 hex characters>
      port: /dev/serial/by-path/...     # where it was last seen
      sweep_every_seconds: 60           # 0: only when asked
      start_mhz: 902
      stop_mhz: 928
      step_khz: 100
      dwell_ms: 10
"""

import glob
import logging
import os
import threading
import time
from collections import deque
from typing import Callable, List, Optional

from repeater import kiss_identity, kiss_scan

logger = logging.getLogger("ListenerModem")

DEFAULTS = {"sweep_every_seconds": 60, "start_mhz": 902.0, "stop_mhz": 928.0, "step_khz": 100.0, "dwell_ms": 10}
KEEP_SWEEPS = 120
RETRY_SECONDS = 30.0
FEND, FESC, TFEND, TFESC = 0xC0, 0xDB, 0xDC, 0xDD
CMD_SETHARDWARE = 0x06
HW_GET_IDENTITY, HW_GET_VERSION, HW_GET_CAPABILITIES = 0x01, 0x11, 0x1B


def settings_of(config: dict) -> dict:
    raw = config.get("listener") if isinstance(config, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    out = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        out[key] = type(default)(value)
    out["sweep_every_seconds"] = 0 if out["sweep_every_seconds"] <= 0 else max(15, min(3600, out["sweep_every_seconds"]))
    out["identity"] = kiss_identity.normalise(raw.get("identity"))
    out["port"] = raw.get("port") if isinstance(raw.get("port"), str) and raw.get("port") else None
    return out


def service_port(config: dict) -> Optional[str]:
    kiss = config.get("kiss") if isinstance(config, dict) else None
    port = kiss.get("port") if isinstance(kiss, dict) else None
    return port if isinstance(port, str) and port else None


def same_device(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    try:
        return os.path.realpath(a) == os.path.realpath(b)
    except OSError:
        return a == b


def usb_serial_ports() -> List[str]:
    """USB serial devices by the socket they are in, stable across restarts."""
    return sorted(p for p in glob.glob("/dev/serial/by-path/*") if "usbv2" not in os.path.basename(p))


def _frame(sub_cmd: int) -> bytes:
    return bytes([FEND, CMD_SETHARDWARE, sub_cmd, FEND])


def _replies(raw: bytes) -> dict:
    out = {}
    for part in raw.split(bytes([FEND])):
        if len(part) >= 2 and part[0] == CMD_SETHARDWARE:
            body = part[2:].replace(bytes([FESC, TFEND]), bytes([FEND])).replace(bytes([FESC, TFESC]), bytes([FESC]))
            out.setdefault(part[1], body)
    return out


def probe(port: str, opener: Optional[Callable] = None, settle: float = 2.5, wait: float = 0.6) -> Optional[dict]:
    """Ask a serial device who it is, and nothing else.

    Three read-only questions (key, version, capabilities). No radio setting is
    sent, so a device that is not ours is left exactly as it was. None when it
    does not answer as a KISS modem.
    """
    try:
        if opener is None:
            import serial

            def opener(path):
                return serial.Serial(path, 115200, timeout=0.05)

        link = opener(port)
    except Exception as exc:  # noqa: BLE001 - busy, gone, or not a serial device
        logger.debug("Could not open %s: %s", port, exc)
        return None
    try:
        time.sleep(settle)  # opening the port restarts most boards
        link.reset_input_buffer()
        found = {}
        for sub_cmd in (HW_GET_IDENTITY, HW_GET_VERSION, HW_GET_CAPABILITIES):
            link.write(_frame(sub_cmd))
            link.flush()
            deadline = time.time() + wait
            raw = b""
            while time.time() < deadline:
                raw += link.read(200)
                if (sub_cmd | 0x80) in _replies(raw) or 0xF1 in _replies(raw):
                    break
            found.update(_replies(raw))
        identity = kiss_identity.normalise(found.get(HW_GET_IDENTITY | 0x80))
        if identity is None:
            return None
        version = found.get(HW_GET_VERSION | 0x80, b"")
        caps = found.get(HW_GET_CAPABILITIES | 0x80, b"")
        capabilities = int.from_bytes(caps[:4], "little") if len(caps) >= 4 else 0
        return {
            "port": port,
            "identity": identity,
            "kiss_version": version[0] if len(version) >= 1 else None,
            "build": version[1] if len(version) >= 2 else None,
            "can_sweep": bool(capabilities & kiss_scan.HW_CAP_BAND_SCAN),
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("Probe of %s failed: %s", port, exc)
        return None
    finally:
        try:
            link.close()
        except Exception:  # noqa: BLE001
            pass


def default_radio_factory(port: str, node_config: dict):
    """The library's own modem object, set to the node's frequency at the lowest power.

    It is never asked to send anything; the power only matters if that ever changed.
    """
    from openhop_core.hardware.kiss_modem_wrapper import KissModemWrapper

    radio_cfg = (node_config.get("radio") or {}) if isinstance(node_config, dict) else {}
    radio = KissModemWrapper(
        port=port,
        baudrate=115200,
        radio_config={
            "frequency": int(radio_cfg.get("frequency", 910525000)),
            "bandwidth": int(radio_cfg.get("bandwidth", 62500)),
            "spreading_factor": int(radio_cfg.get("spreading_factor", 7)),
            "coding_rate": int(radio_cfg.get("coding_rate", 5)),
            "tx_power": 2,
            "preamble_length": int(radio_cfg.get("preamble_length", 32)),
        },
        auto_configure=True,
    )
    radio.begin()
    return radio


class ListenerModem:
    def __init__(
        self,
        config_getter: Callable[[], dict],
        radio_factory: Callable = default_radio_factory,
        prober: Callable = probe,
        ports: Callable[[], List[str]] = usb_serial_ports,
        save: Optional[Callable[[], bool]] = None,
        clock: Callable[[], float] = time.time,
    ):
        self._config = config_getter
        self._radio_factory = radio_factory
        self._probe = prober
        self._ports = ports
        self._save = save
        self._clock = clock
        self._lock = threading.RLock()
        # One connection attempt or sweep at a time. Kept apart from _lock so that
        # the console can read the state while a sweep (five seconds) is under way.
        self._op = threading.RLock()
        self._radio = None
        self._port: Optional[str] = None
        self._error: Optional[str] = None
        self._last: Optional[dict] = None
        self._history: deque = deque(maxlen=KEEP_SWEEPS)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._next_try = 0.0
        # Devices already asked that are not the listening modem: left alone until they are
        # unplugged and plugged again, so that a board plugged in for something else is asked
        # once, not every half minute.
        self._not_ours: set = set()

    # -- which devices may be asked --------------------------------------------

    def candidates(self) -> List[str]:
        """USB serial devices other than the node's own modem."""
        service = service_port(self._config())
        return [p for p in self._ports() if not same_device(p, service)]

    def look(self) -> List[dict]:
        """Who is on the other sockets (the operator asked). Read-only questions."""
        with self._lock:
            held = self._port if self._radio is not None else None
        found = []
        for port in self.candidates():
            if same_device(port, held):
                continue  # ours, and open: asking it again would cut it off
            answer = self._probe(port)
            if answer:
                found.append(answer)
        self._not_ours.clear()  # the operator looked: what was set aside may be asked again
        return found

    # -- connection -----------------------------------------------------------

    @staticmethod
    def _plugging(port: str):
        """Changes when a device is unplugged and plugged again, even into the same socket."""
        try:
            real = os.path.realpath(port)
            return (real, os.stat(real).st_ctime_ns)
        except OSError:
            return (port, None)

    def _locate(self, settings: dict) -> Optional[str]:
        """The socket where the modem with the remembered key is now."""
        wanted = settings["identity"]
        present = {self._plugging(p): p for p in self.candidates()}
        self._not_ours &= set(present)  # forget what is no longer plugged in
        ordered = sorted(present, key=lambda k: not same_device(present[k], settings["port"]))
        for key in ordered:
            if key in self._not_ours:
                continue
            answer = self._probe(present[key])
            if answer and answer["identity"] == wanted:
                return present[key]
            self._not_ours.add(key)
        return None

    def connect(self) -> bool:
        with self._op:
            if self._radio is not None:
                return True
            settings = settings_of(self._config())
            if not settings["identity"]:
                self._error = None
                return False
            port = self._locate(settings)
            if port is None:
                self._error = "The listening modem is not plugged in (no USB device answers with its key)."
                return False
            try:
                radio = self._radio_factory(port, self._config())
            except Exception as exc:  # noqa: BLE001
                self._error = f"The listening modem did not start: {type(exc).__name__}."
                logger.warning("[Listener] %s on %s: %s", self._error, port, exc)
                return False
            found = kiss_identity.normalise(getattr(radio, "modem_identity", None))
            if found != settings["identity"]:
                self._close(radio)
                self._error = "The device on that socket changed while it was being opened."
                return False
            if not kiss_scan.has_scan(radio):
                self._close(radio)
                self._error = "The listening modem's firmware cannot sweep the band (it needs OpenCoreHop build 3 or later)."
                return False
            self._radio, self._port, self._error = radio, port, None
            if not same_device(port, settings["port"]):
                self._remember_port(port)
            logger.info("[Listener] listening modem %s… connected on %s", found[:16], port)
            return True

    def _remember_port(self, port: str) -> None:
        config = self._config()
        if isinstance(config, dict) and isinstance(config.get("listener"), dict):
            config["listener"]["port"] = port
            if callable(self._save):
                try:
                    self._save()
                except Exception as exc:  # noqa: BLE001 - found again next time anyway
                    logger.debug("Listener socket not saved: %s", exc)

    @staticmethod
    def _close(radio) -> None:
        try:
            radio.disconnect()
        except Exception:  # noqa: BLE001
            pass

    def disconnect(self) -> None:
        with self._lock:
            radio, self._radio, self._port = self._radio, None, None
        if radio is not None:
            self._close(radio)

    # -- sweeping -------------------------------------------------------------

    def sweep(self) -> dict:
        """Sweep now. Raises kiss_scan.ScanError with a message for the operator."""
        with self._op:
            if self._radio is None and not self.connect():
                raise kiss_scan.ScanError(self._error or "No listening modem is set up.")
            settings = settings_of(self._config())
            radio = self._radio
            try:
                result = kiss_scan.scan_band(
                    radio,
                    settings["start_mhz"] * 1_000_000,
                    settings["stop_mhz"] * 1_000_000,
                    settings["step_khz"] * 1000,
                    settings["dwell_ms"],
                    clock=self._clock,
                )
            except kiss_scan.ScanError as exc:
                self._error = str(exc)
                if not getattr(radio, "is_connected", True):
                    self.disconnect()  # unplugged: look for it again later
                raise
            self._error = None
            self._last = result
            self._history.append({"at": result["at"], "peak": list(result["peak"])})
            return result

    # -- the watch ------------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="listener-modem", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self.disconnect()

    def poke(self) -> None:
        """Settings changed: do not wait for the next round."""
        self._next_try = 0.0
        self._wake.set()

    def _run(self) -> None:
        # Let the node's own modem finish starting before touching any other device.
        if self._stop.wait(60.0):
            return
        while not self._stop.is_set():
            self._wake.clear()
            pause = RETRY_SECONDS
            try:
                settings = settings_of(self._config())
                if not settings["identity"]:
                    self.disconnect()
                elif settings["sweep_every_seconds"] > 0:
                    pause = settings["sweep_every_seconds"]
                    try:
                        self.sweep()
                    except kiss_scan.ScanError:
                        pause = RETRY_SECONDS
                else:
                    self.connect()
            except Exception as exc:  # noqa: BLE001 - the watch must outlive any failure
                logger.warning("[Listener] round failed: %s", type(exc).__name__)
            self._wake.wait(pause)

    # -- what the console shows ----------------------------------------------

    def status(self) -> dict:
        settings = settings_of(self._config())
        with self._lock:
            connected = self._radio is not None
            history = list(self._history)
            last = self._last
            return {
                "configured": bool(settings["identity"]),
                "identity": settings["identity"],
                "port": self._port if connected else settings["port"],
                "connected": connected,
                "error": self._error,
                "sweep_every_seconds": settings["sweep_every_seconds"],
                "range": {k: settings[k] for k in ("start_mhz", "stop_mhz", "step_khz", "dwell_ms")},
                "last": last,
                "history": {
                    "start_hz": last["start_hz"] if last else None,
                    "step_hz": last["step_hz"] if last else None,
                    "rows": [row for row in history if last and len(row["peak"]) == len(last["peak"])],
                },
            }
