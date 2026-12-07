"""HTTPS of the console: what is in place, and the authority certificate to trust (OpenCoreHop).

GET /api/tls/status   is HTTPS on, on which port, for which names, until when
GET /api/tls/ca       the node's authority certificate (public), to import on a device
"""

import os

import cherrypy

from .tls_setup import describe, https_settings


class TlsAPIEndpoints:
    def __init__(self, api=None):
        self._api = api

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def status(self, **kwargs):
        if cherrypy.request.method == "OPTIONS":
            return ""
        settings = https_settings(getattr(self._api, "config", None) or {})
        port = cherrypy.config.get("opencorehop.https_port")
        directory = cherrypy.config.get("opencorehop.tls_dir")
        return {
            "success": True,
            "enabled": settings["enabled"],
            "running": bool(port),
            "port": port,
            "redirect": settings["redirect"],
            "own_certificate": bool(settings["certificate"] and settings["private_key"]),
            "this_request": cherrypy.request.scheme,
            "certificate": describe(directory) if directory else None,
        }

    @cherrypy.expose
    def ca(self, **kwargs):
        directory = cherrypy.config.get("opencorehop.tls_dir")
        path = os.path.join(directory, "ca.crt") if directory else None
        if not path or not os.path.isfile(path):
            raise cherrypy.HTTPError(404, "This node has no authority certificate of its own.")
        with open(path, "rb") as f:
            data = f.read()
        cherrypy.response.headers["Content-Type"] = "application/x-x509-ca-cert"
        cherrypy.response.headers["Content-Disposition"] = (
            'attachment; filename="opencorehop-authority.crt"'
        )
        return data
