"""The listening modem on the console (OpenCoreHop).

    GET  /api/listener/status    is one set up, is it there, the last sweep and the last two hours
    POST /api/listener/look      who is on the other USB sockets (read-only questions)
    POST /api/listener/choose    {"port": ..., "confirm": true}   take that modem as the listening modem
    POST /api/listener/remove    {"confirm": true}                stop using it
    POST /api/listener/settings  {"sweep_every_seconds": 60}
    POST /api/listener/sweep     sweep now
"""

import logging

import cherrypy

from repeater import kiss_scan
from repeater.listener_modem import ListenerModem, same_device, settings_of

logger = logging.getLogger("ListenerModem")


class ListenerAPIEndpoints:
    def __init__(self, api=None, listener: ListenerModem = None):
        self._api = api
        self.listener = listener or ListenerModem(self._config, save=self._save)

    def _config(self) -> dict:
        config = getattr(self._api, "config", None)
        return config if isinstance(config, dict) else {}

    def _save(self) -> bool:
        saver = getattr(getattr(self._api, "config_manager", None), "save_to_file", None)
        return bool(saver()) if callable(saver) else False

    @staticmethod
    def _body() -> dict:
        body = getattr(cherrypy.request, "json", None)
        return body if isinstance(body, dict) else {}

    @staticmethod
    def _refuse(message: str, status: int = 400) -> dict:
        cherrypy.response.status = status
        return {"success": False, "error": message}

    def _post_only(self):
        if cherrypy.request.method == "OPTIONS":
            return ""
        if cherrypy.request.method != "POST":
            raise cherrypy.HTTPError(405, "Method Not Allowed")
        return None

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def status(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        node_hz = None
        try:
            node_hz = int((self._config().get("radio") or {}).get("frequency"))
        except (TypeError, ValueError):
            pass
        return {"success": True, "node_frequency_hz": node_hz, **self.listener.status()}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def look(self, **kwargs):
        early = self._post_only()
        if early is not None:
            return early
        return {"success": True, "found": self.listener.look(), "asked": len(self.listener.candidates())}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def choose(self, **kwargs):
        early = self._post_only()
        if early is not None:
            return early
        body = self._body()
        port = body.get("port")
        if body.get("confirm") is not True or not isinstance(port, str) or not port:
            return self._refuse('Send {"port": "...", "confirm": true}.')
        if not any(same_device(port, candidate) for candidate in self.listener.candidates()):
            return self._refuse("That is not a USB serial device this node can use as a listening modem.")
        self.listener.disconnect()
        answer = self.listener._probe(port)
        if not answer:
            return self._refuse("That device does not answer as a KISS modem.", 409)
        if not answer["can_sweep"]:
            return self._refuse(
                "That modem's firmware cannot sweep the band; flash it with OpenCoreHop build 3 or later first.", 409
            )
        config = self._config()
        previous = config.get("listener")
        kept = dict(previous) if isinstance(previous, dict) else {}
        kept.update(identity=answer["identity"], port=answer["port"])
        config["listener"] = kept
        if not self._save():
            if previous is None:
                config.pop("listener", None)
            else:
                config["listener"] = previous
            return self._refuse("The configuration could not be saved; nothing was changed.", 500)
        logger.warning("[Listener] modem %s… chosen as the listening modem", answer["identity"][:16])
        self.listener.poke()
        return {"success": True, "identity": answer["identity"], "port": answer["port"]}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def remove(self, **kwargs):
        early = self._post_only()
        if early is not None:
            return early
        if self._body().get("confirm") is not True:
            return self._refuse('Send {"confirm": true}.')
        config = self._config()
        previous = config.pop("listener", None)
        if not self._save():
            if previous is not None:
                config["listener"] = previous
            return self._refuse("The configuration could not be saved; nothing was changed.", 500)
        self.listener.disconnect()
        return {"success": True}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def settings(self, **kwargs):
        early = self._post_only()
        if early is not None:
            return early
        every = self._body().get("sweep_every_seconds")
        if isinstance(every, bool) or not isinstance(every, (int, float)) or not (every == 0 or 15 <= every <= 3600):
            return self._refuse("sweep_every_seconds must be 0 (only when asked) or 15 to 3600.")
        config = self._config()
        if not isinstance(config.get("listener"), dict):
            return self._refuse("No listening modem is set up.", 409)
        before = config["listener"].get("sweep_every_seconds")
        config["listener"]["sweep_every_seconds"] = int(every)
        if not self._save():
            if before is None:
                config["listener"].pop("sweep_every_seconds", None)
            else:
                config["listener"]["sweep_every_seconds"] = before
            return self._refuse("The configuration could not be saved; nothing was changed.", 500)
        self.listener.poke()
        return {"success": True, "sweep_every_seconds": settings_of(config)["sweep_every_seconds"]}

    @cherrypy.expose
    @cherrypy.tools.json_out()
    @cherrypy.tools.json_in(force=False)
    def sweep(self, **kwargs):
        early = self._post_only()
        if early is not None:
            return early
        try:
            self.listener.sweep()
        except kiss_scan.ScanError as exc:
            return self._refuse(str(exc), 409)
        return self.status()
