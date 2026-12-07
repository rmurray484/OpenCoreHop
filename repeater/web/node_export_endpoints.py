"""Whole-node export from the web console (OpenCoreHop).

    GET  /api/node_export/status      where exports are saved, and the ones already there
    POST /api/node_export/download    {"passphrase": "..."}: the encrypted export, as a file
    POST /api/node_export/save        {"passphrase": "..."}: written to the export folder
    POST /api/node_export/directory   {"directory": "/mnt/..."}: choose the export folder

The export is always encrypted with the passphrase given; the passphrase is used once and
never stored, logged or echoed. Restoring is done from the command line, service stopped:
see repeater/node_export.py.
"""

import json
import logging
import os
import re
import threading
import time
from typing import List, Optional

import cherrypy

from repeater import node_export

logger = logging.getLogger("NodeExport")

SUFFIX = ".opencorehop"
KEEP_DEFAULT = 7
STATE_FILE = "node_export_state.json"
CHECK_EVERY_S = 600
_lock = threading.Lock()


def automatic_due(now: float, hour, last_ok: Optional[float]) -> bool:
    """Is the nightly export due? Once per day, from the chosen hour (local time) on."""
    if not isinstance(hour, int) or isinstance(hour, bool) or not 0 <= hour <= 23:
        return False
    today = time.localtime(now)
    if today.tm_hour < hour:
        return False
    start = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, hour, 0, 0, 0, 0, -1))
    return last_ok is None or last_ok < start


def read_state(storage_dir: str) -> dict:
    try:
        with open(os.path.join(storage_dir, STATE_FILE), encoding="utf-8") as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(storage_dir: str, state: dict) -> None:
    try:
        node_export.write_private(
            os.path.join(storage_dir, STATE_FILE), json.dumps(state).encode(), 0o644
        )
    except OSError as exc:
        logger.debug("[NodeExport] state not written: %s", exc)


def export_file_name(node_name: str, when: Optional[float] = None) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", node_name or "node").strip("-") or "node"
    return f"{safe[:60]}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(when))}{SUFFIX}"


def list_exports(directory: Optional[str]) -> List[dict]:
    if not directory or not os.path.isdir(directory):
        return []
    found = []
    try:
        for name in os.listdir(directory):
            path = os.path.join(directory, name)
            if name.endswith(SUFFIX) and os.path.isfile(path):
                info = os.stat(path)
                found.append({"name": name, "size": info.st_size, "saved_at": info.st_mtime})
    except OSError:
        return []
    return sorted(found, key=lambda item: item["saved_at"], reverse=True)


def prune(directory: str, keep: int) -> List[str]:
    """Remove the oldest exports beyond ``keep``. Returns the names removed."""
    removed = []
    for item in list_exports(directory)[max(1, keep) :]:
        try:
            os.unlink(os.path.join(directory, item["name"]))
            removed.append(item["name"])
        except OSError:
            pass
    return removed


def check_directory(directory) -> str:
    """An existing folder this service can write to, or ExportError."""
    if not isinstance(directory, str) or not os.path.isabs(directory.strip()):
        raise node_export.ExportError("Give the full path of a folder, starting with /.")
    directory = os.path.normpath(directory.strip())
    if not os.path.isdir(directory):
        raise node_export.ExportError(
            "That folder does not exist on this machine (or is not mounted)."
        )
    if not os.access(directory, os.W_OK | os.X_OK):
        raise node_export.ExportError(
            "The repeater service is not allowed to write in that folder."
        )
    return directory


class NodeExportAPIEndpoints:
    def __init__(self, api=None, start_scheduler: bool = True):
        self._api = api
        if start_scheduler and api is not None:
            threading.Thread(target=self._scheduler, daemon=True, name="node-export").start()

    def _scheduler(self) -> None:
        """The nightly export. Never in the way: a missing share or a failure is noted and retried."""
        time.sleep(120)  # let the node start first
        while True:
            try:
                self.run_automatic()
            except Exception as exc:  # noqa: BLE001 - the scheduler must outlive any failure
                logger.warning("[NodeExport] automatic export failed: %s", type(exc).__name__)
            time.sleep(CHECK_EVERY_S)

    def run_automatic(self, now: Optional[float] = None) -> Optional[str]:
        """Do the nightly export when it is due. Returns the file name written, or None."""
        settings = self._settings()
        _config_path, storage = self._paths()
        state = read_state(storage)
        now = time.time() if now is None else now
        if not settings.get("padlock") or not automatic_due(
            now, settings.get("hour"), state.get("last_ok")
        ):
            return None
        # After a failure, wait an hour before trying again: a share that is down stays down a while.
        if state.get("last_try") and now - state["last_try"] < 3600 and state.get("last_error"):
            return None
        state["last_try"] = now
        try:
            directory = check_directory(settings.get("directory"))
            name = self._save_with_padlock(directory, settings)
        except (node_export.ExportError, OSError) as exc:
            state["last_error"] = str(exc)[:200]
            write_state(storage, state)
            logger.warning("[NodeExport] automatic export not done: %s", exc)
            return None
        state.update(last_ok=now, last_name=name, last_error=None)
        write_state(storage, state)
        return name

    def _save_with_padlock(self, directory: str, settings: dict) -> str:
        config = getattr(self._api, "config", None) or {}
        node_name = (config.get("repeater") or {}).get("node_name") or ""
        config_path, storage = self._paths()
        with _lock:
            sealed = node_export.export_node_with_padlock(
                config_path, storage, settings["padlock"], node_name
            )
            name = export_file_name(node_name)
            node_export.write_private(os.path.join(directory, name), sealed)
        prune(directory, int(settings.get("keep") or KEEP_DEFAULT))
        logger.warning(
            "[NodeExport] node exported to %s (%d bytes, padlock)",
            os.path.join(directory, name),
            len(sealed),
        )
        return name

    @staticmethod
    def _ok(data: dict) -> dict:
        return {"success": True, **data}

    @staticmethod
    def _err(msg: str, status: int = 400) -> dict:
        cherrypy.response.status = status
        logger.warning("[NodeExport] refused: %s", msg)
        return {"success": False, "error": str(msg)}

    def _settings(self) -> dict:
        config = getattr(self._api, "config", None) or {}
        settings = config.get("node_export")
        return settings if isinstance(settings, dict) else {}

    def _paths(self) -> tuple:
        config = getattr(self._api, "config", None) or {}
        storage = (config.get("storage") or {}).get("storage_dir") or "/var/lib/openhop_repeater"
        config_path = getattr(getattr(self._api, "config_manager", None), "config_path", None)
        return config_path or "/etc/openhop_repeater/config.yaml", storage

    def _build(self, passphrase) -> tuple:
        config = getattr(self._api, "config", None) or {}
        node_name = (config.get("repeater") or {}).get("node_name") or ""
        try:
            from repeater import __version__ as version
        except Exception:  # noqa: BLE001
            version = ""
        config_path, storage = self._paths()
        sealed = node_export.export_node(config_path, storage, passphrase, node_name, str(version))
        return sealed, export_file_name(node_name)

    def _body(self) -> dict:
        return getattr(cherrypy.request, "json", None) or {}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def status(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        settings = self._settings()
        directory = settings.get("directory") or None
        return self._ok(
            {
                "directory": directory,
                "directory_usable": bool(directory)
                and os.path.isdir(directory)
                and os.access(directory, os.W_OK),
                "keep": int(settings.get("keep") or KEEP_DEFAULT),
                "exports": list_exports(directory)[:20],
                "min_passphrase": node_export.MIN_PASSPHRASE,
                "padlock": bool(settings.get("padlock")),
                "hour": settings.get("hour") if isinstance(settings.get("hour"), int) else None,
                "automatic": {
                    k: read_state(self._paths()[1]).get(k)
                    for k in ("last_ok", "last_name", "last_error")
                },
            }
        )

    def _store(self, change) -> Optional[dict]:
        """Apply ``change`` to the export settings and save; an error answer when not saved."""
        config = self._api.config
        previous = config.get("node_export")
        settings = dict(previous) if isinstance(previous, dict) else {}
        change(settings)
        config["node_export"] = settings
        if not self._api.config_manager.save_to_file():
            if previous is None:
                config.pop("node_export", None)
            else:
                config["node_export"] = previous
            return self._err("The configuration could not be saved; nothing was changed.", 500)
        return None

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def padlock(self, **kwargs):
        """POST {"passphrase": "..."} sets the padlock; {"remove": true} removes it."""
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        body = self._body()
        if body.get("remove") is True:
            failed = self._store(lambda s: (s.pop("padlock", None), s.pop("hour", None)))
            return failed or self.status()
        try:
            padlock = node_export.make_padlock(body.get("passphrase"))
        except node_export.ExportError as exc:
            return self._err(str(exc), 400)
        failed = self._store(lambda s: s.__setitem__("padlock", padlock))
        if failed:
            return failed
        logger.warning("[NodeExport] padlock set: exports can be closed without a passphrase")
        return self.status()

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def schedule(self, **kwargs):
        """POST {"hour": 0-23} exports every night from that hour; {"hour": null} turns it off."""
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        hour = self._body().get("hour")
        if hour is not None and (
            not isinstance(hour, int) or isinstance(hour, bool) or not 0 <= hour <= 23
        ):
            return self._err("hour must be a whole number from 0 to 23, or null", 400)
        if hour is not None and not self._settings().get("padlock"):
            return self._err("Set the padlock first: automatic exports need it.", 409)
        failed = self._store(
            lambda s: s.pop("hour", None) if hour is None else s.__setitem__("hour", hour)
        )
        return failed or self.status()

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def check(self, **kwargs):
        """POST {"name": "...", "passphrase": "..."}: open a saved export and say what it holds."""
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        body = self._body()
        directory = self._settings().get("directory")
        name = body.get("name")
        known = [item["name"] for item in list_exports(directory)]
        if name not in known:
            return self._err("Choose one of the exports listed.", 400)
        try:
            with open(os.path.join(directory, name), "rb") as f:
                sealed = f.read(node_export.MAX_ARCHIVE_BYTES + 1)
            return self._ok(
                {
                    "name": name,
                    "opens": True,
                    **node_export.describe(sealed, body.get("passphrase") or ""),
                }
            )
        except node_export.ExportError as exc:
            return self._err(str(exc), 400)
        except OSError as exc:
            return self._err(f"The export could not be read: {exc}", 500)

    @cherrypy.expose
    @cherrypy.tools.json_in(force=False)
    def download(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        if not _lock.acquire(blocking=False):
            raise cherrypy.HTTPError(409, "An export is already being made.")
        try:
            sealed, name = self._build(self._body().get("passphrase"))
        except node_export.ExportError as exc:
            logger.warning("[NodeExport] refused: %s", exc)
            raise cherrypy.HTTPError(400, str(exc))
        finally:
            _lock.release()
        logger.warning("[NodeExport] node exported for download (%d bytes)", len(sealed))
        cherrypy.response.headers["Content-Type"] = "application/octet-stream"
        cherrypy.response.headers["Content-Disposition"] = f'attachment; filename="{name}"'
        cherrypy.response.headers["Cache-Control"] = "no-store"
        return sealed

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def save(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        settings = self._settings()
        try:
            directory = check_directory(settings.get("directory"))
        except node_export.ExportError as exc:
            return self._err(f"No usable export folder: {exc}", 409)
        # Without a passphrase the node's padlock closes the export, when there is one.
        if not self._body().get("passphrase") and settings.get("padlock"):
            try:
                name = self._save_with_padlock(directory, settings)
            except (node_export.ExportError, OSError) as exc:
                return self._err(str(exc), 500)
            # An export asked for by hand is an export all the same: what watches
            # "when was the node last exported" must see it.
            try:
                _config_path, storage = self._paths()
                state = read_state(storage)
                state.update(last_ok=time.time(), last_name=name, last_error=None)
                write_state(storage, state)
            except Exception as exc:  # noqa: BLE001 - the export itself succeeded
                logger.warning(
                    "[NodeExport] export done, state not recorded: %s", type(exc).__name__
                )
            return self._ok(
                {"name": name, "padlock": True, "exports": list_exports(directory)[:20]}
            )
        if not _lock.acquire(blocking=False):
            return self._err("An export is already being made.", 409)
        try:
            sealed, name = self._build(self._body().get("passphrase"))
            node_export.write_private(os.path.join(directory, name), sealed)
        except node_export.ExportError as exc:
            return self._err(str(exc), 400)
        except OSError as exc:
            return self._err(f"The export could not be written: {exc}", 500)
        finally:
            _lock.release()
        removed = prune(directory, int(settings.get("keep") or KEEP_DEFAULT))
        logger.warning(
            "[NodeExport] node exported to %s (%d bytes)",
            os.path.join(directory, name),
            len(sealed),
        )
        return self._ok(
            {
                "name": name,
                "size": len(sealed),
                "removed": removed,
                "exports": list_exports(directory)[:20],
            }
        )

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def directory(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        wanted = self._body().get("directory")
        config = self._api.config
        previous = config.get("node_export")
        if wanted in (None, ""):
            config.pop("node_export", None)
        else:
            try:
                directory = check_directory(wanted)
            except node_export.ExportError as exc:
                return self._err(str(exc), 400)
            settings = dict(previous) if isinstance(previous, dict) else {}
            settings["directory"] = directory
            config["node_export"] = settings
        if not self._api.config_manager.save_to_file():
            if previous is None:
                config.pop("node_export", None)
            else:
                config["node_export"] = previous
            return self._err("The configuration could not be saved; nothing was changed.", 500)
        return self.status()
