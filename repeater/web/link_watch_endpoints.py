"""The links to the neighbouring repeaters, over time (OpenCoreHop).

    GET  /api/link_watch                  settings, schedule and the kept measurements
    POST /api/link_watch/settings         {"enabled": bool, "interval_minutes": int}
    POST /api/link_watch/measure          take one measurement now

See repeater/link_watch.py for what a measurement is.
"""

import asyncio
import logging
import time

import cherrypy

from repeater import link_watch

logger = logging.getLogger("LinkWatch")


class LinkWatchAPIEndpoints:
    def __init__(self, api=None):
        self._api = api

    def _watch(self):
        return getattr(getattr(self._api, "daemon_instance", None), "link_watch", None)

    def _config(self) -> dict:
        config = getattr(self._api, "config", None)
        return config if isinstance(config, dict) else {}

    def _names(self) -> dict:
        """Public key -> name, from the neighbour table."""
        daemon = getattr(self._api, "daemon_instance", None)
        storage = getattr(getattr(daemon, "repeater_handler", None), "storage", None)
        reader = getattr(storage, "get_neighbors", None)
        try:
            table = reader() if callable(reader) else {}
        except Exception as exc:  # noqa: BLE001
            logger.debug("Neighbour names not read: %s", exc)
            table = {}
        names = {}
        for key, info in (table or {}).items():
            name = (info or {}).get("node_name") if isinstance(info, dict) else None
            if name:
                names[str(key).lower()] = name
        return names

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def index(self, since=None, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        config = self._config()
        watch = self._watch()
        if watch is None:
            return {
                "success": True,
                "available": False,
                **link_watch.settings(config),
                "measurements": [],
                "names": {},
            }
        try:
            after = float(since) if since not in (None, "") else 0.0
        except (TypeError, ValueError):
            after = 0.0
        if after != after:  # NaN
            after = 0.0
        rows = watch.history(after)
        seen = {node["key"] for row in rows for node in row.get("nodes", [])}
        names = {key: name for key, name in self._names().items() if key in seen}
        radio = config.get("radio") if isinstance(config.get("radio"), dict) else {}
        return {
            "success": True,
            **watch.status(),
            "now": int(time.time()),
            "limit_snr_db": link_watch.snr_limit_db(radio.get("spreading_factor")),
            "min_interval_minutes": link_watch.MIN_INTERVAL_MINUTES,
            "max_interval_minutes": link_watch.MAX_INTERVAL_MINUTES,
            "measurements": rows,
            "names": names,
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
            return {
                "success": False,
                "error": 'Send {"enabled": true or false, "interval_minutes": 60}.',
            }
        config = self._config()
        minutes = body.get("interval_minutes", link_watch.settings(config)["interval_minutes"])
        if (
            isinstance(minutes, bool)
            or not isinstance(minutes, int)
            or not link_watch.MIN_INTERVAL_MINUTES <= minutes <= link_watch.MAX_INTERVAL_MINUTES
        ):
            cherrypy.response.status = 400
            return {
                "success": False,
                "error": f"interval_minutes must be a whole number between "
                f"{link_watch.MIN_INTERVAL_MINUTES} and {link_watch.MAX_INTERVAL_MINUTES}.",
            }
        before = config.get(link_watch.CONFIG_KEY)
        config[link_watch.CONFIG_KEY] = {"enabled": body["enabled"], "interval_minutes": minutes}
        saved = False
        saver = getattr(getattr(self._api, "config_manager", None), "save_to_file", None)
        if callable(saver):
            try:
                saved = bool(saver())
            except Exception as exc:  # noqa: BLE001
                logger.warning("Link watch setting not saved: %s", exc)
        if not saved:
            if before is None:
                config.pop(link_watch.CONFIG_KEY, None)
            else:
                config[link_watch.CONFIG_KEY] = before
            cherrypy.response.status = 500
            return {
                "success": False,
                "error": "The configuration could not be saved; nothing was changed.",
            }
        watch = self._watch()
        return {"success": True, **(watch.status() if watch else link_watch.settings(config))}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def measure(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        watch = self._watch()
        loop = getattr(self._api, "event_loop", None)
        if watch is None or loop is None:
            cherrypy.response.status = 409
            return {"success": False, "error": "This node cannot measure its links right now."}
        refusal = watch.may_measure_now()
        if refusal:
            cherrypy.response.status = 409
            return {"success": False, "error": refusal}
        asyncio.run_coroutine_threadsafe(watch.measure(), loop)
        return {"success": True, "listen_seconds": watch.listen_seconds}
