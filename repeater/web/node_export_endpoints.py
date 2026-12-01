"""Whole-node export from the web console (OpenCoreHop).

    GET  /api/node_export/status      where exports are saved, and the ones already there
    POST /api/node_export/download    {"passphrase": "..."}: the encrypted export, as a file
    POST /api/node_export/save        {"passphrase": "..."}: written to the export folder
    POST /api/node_export/directory   {"directory": "/mnt/..."}: choose the export folder

The export is always encrypted with the passphrase given; the passphrase is used once and
never stored, logged or echoed. Restoring is done from the command line, service stopped:
see repeater/node_export.py.
"""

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
_lock = threading.Lock()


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
        raise node_export.ExportError("That folder does not exist on this machine (or is not mounted).")
    if not os.access(directory, os.W_OK | os.X_OK):
        raise node_export.ExportError("The repeater service is not allowed to write in that folder.")
    return directory


class NodeExportAPIEndpoints:
    def __init__(self, api=None):
        self._api = api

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
                "directory_usable": bool(directory) and os.path.isdir(directory) and os.access(directory, os.W_OK),
                "keep": int(settings.get("keep") or KEEP_DEFAULT),
                "exports": list_exports(directory)[:20],
                "min_passphrase": node_export.MIN_PASSPHRASE,
            }
        )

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
        logger.warning("[NodeExport] node exported to %s (%d bytes)", os.path.join(directory, name), len(sealed))
        return self._ok({"name": name, "size": len(sealed), "removed": removed, "exports": list_exports(directory)[:20]})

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
