"""Private messages kept for a node that is away (OpenCoreHop).

    GET  /api/mailbox                 settings and what is kept (who for, who from, since when)
    POST /api/mailbox/settings        {"enabled": bool, "keep_days": int}
    POST /api/mailbox/forget          {"id": int}   drop one kept message

See repeater/mailbox.py. The messages themselves are encrypted end to end and
are never shown: this node cannot read them.
"""

import logging

import cherrypy

from repeater import mailbox

logger = logging.getLogger("Mailbox")


class MailboxAPIEndpoints:
    def __init__(self, api=None):
        self._api = api

    def _box(self):
        return getattr(getattr(self._api, "daemon_instance", None), "mailbox", None)

    def _config(self) -> dict:
        config = getattr(self._api, "config", None)
        return config if isinstance(config, dict) else {}

    def _names(self) -> dict:
        """One-byte hash -> the names of the known nodes that carry it."""
        daemon = getattr(self._api, "daemon_instance", None)
        storage = getattr(getattr(daemon, "repeater_handler", None), "storage", None)
        reader = getattr(storage, "get_neighbors", None)
        try:
            table = reader() if callable(reader) else {}
        except Exception as exc:  # noqa: BLE001
            logger.debug("Node names not read: %s", exc)
            table = {}
        names: dict = {}
        for key, info in (table or {}).items():
            name = (info or {}).get("node_name") if isinstance(info, dict) else None
            if name:
                names.setdefault(str(key)[:2].upper(), []).append(name)
        manager = getattr(daemon, "identity_manager", None)
        try:
            for entry in manager.list_identities() if manager else []:
                names.setdefault(str(entry.get("hash", ""))[2:4].upper(), []).append(entry.get("name"))
        except Exception:  # noqa: BLE001
            pass
        return names

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def index(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        box = self._box()
        if box is None:
            return {"success": True, "available": False, **mailbox.settings(self._config()), "held": []}
        status = box.status()
        hashes = {row["from"] for row in status["held"]} | {row["to"] for row in status["held"]}
        names = {h: n for h, n in self._names().items() if h in hashes}
        return {
            "success": True,
            "available": True,
            **status,
            "names": names,
            "min_keep_days": mailbox.MIN_KEEP_DAYS,
            "max_keep_days": mailbox.MAX_KEEP_DAYS,
        }

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def settings(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        body = getattr(cherrypy.request, "json", None)
        if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
            cherrypy.response.status = 400
            return {"success": False, "error": 'Send {"enabled": true or false, "keep_days": 7}.'}
        config = self._config()
        days = body.get("keep_days", mailbox.settings(config)["keep_days"])
        if (
            isinstance(days, bool)
            or not isinstance(days, int)
            or not mailbox.MIN_KEEP_DAYS <= days <= mailbox.MAX_KEEP_DAYS
        ):
            cherrypy.response.status = 400
            return {
                "success": False,
                "error": f"keep_days must be a whole number between {mailbox.MIN_KEEP_DAYS} and {mailbox.MAX_KEEP_DAYS}.",
            }
        before = config.get(mailbox.CONFIG_KEY)
        config[mailbox.CONFIG_KEY] = {"enabled": body["enabled"], "keep_days": days}
        saved = False
        saver = getattr(getattr(self._api, "config_manager", None), "save_to_file", None)
        if callable(saver):
            try:
                saved = bool(saver())
            except Exception as exc:  # noqa: BLE001
                logger.warning("Mailbox setting not saved: %s", exc)
        if not saved:
            if before is None:
                config.pop(mailbox.CONFIG_KEY, None)
            else:
                config[mailbox.CONFIG_KEY] = before
            cherrypy.response.status = 500
            return {"success": False, "error": "The configuration could not be saved; nothing was changed."}
        return {"success": True, **mailbox.settings(config)}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def forget(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        body = getattr(cherrypy.request, "json", None)
        box = self._box()
        if box is None or not isinstance(body, dict) or isinstance(body.get("id"), bool) or not isinstance(body.get("id"), int):
            cherrypy.response.status = 400
            return {"success": False, "error": 'Send {"id": <number of the kept message>}.'}
        if not box.forget(body["id"]):
            cherrypy.response.status = 404
            return {"success": False, "error": "No kept message has that number."}
        return {"success": True}
