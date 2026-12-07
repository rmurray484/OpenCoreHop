"""What is new for this node, for the console's bell (OpenCoreHop).

    GET /api/news/summary   the modem's firmware build against the builds shipped here, and the
                            latest MeshCore release against the one those builds follow

Two questions the bell could not answer. Is a newer build of my modem's firmware shipped with
this program: read from the modem and from the catalogue, with no network. Has MeshCore
published a release newer than the one that firmware follows: asked of GitHub's public API at
most twice a day, off the request, and kept across restarts. `news.meshcore_releases: false`
in the configuration turns that question off; a node without Internet says it does not know.
"""

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path

import cherrypy

from repeater import kiss_flash
from repeater.config import resolve_storage_dir

logger = logging.getLogger("News")

MESHCORE_LATEST_URL = "https://api.github.com/repos/meshcore-dev/MeshCore/releases/latest"
CHECK_EVERY_S = 12 * 3600
RETRY_AFTER_ERROR_S = 3600
STATE_FILE = "news_state.json"


def release_version(tag: str | None) -> tuple[int, ...] | None:
    """(1, 19, 0) from "companion-v1.19.0", "repeater-v1.19.0" or "1.19.0"; None when it is not a release."""
    found = re.search(r"(?:^|[-_v])(\d+)\.(\d+)(?:\.(\d+))?$", str(tag or "").strip())
    if not found:
        return None
    return tuple(int(part) for part in found.groups("0"))


def release_text(version: tuple[int, ...] | None) -> str | None:
    return ".".join(str(part) for part in version) if version else None


def _fetch_latest_release() -> dict:
    """{"tag": ..., "published": "YYYY-MM-DD"} from GitHub. Raises on any failure."""
    from repeater.web.update_endpoints import _fetch_url

    body = json.loads(_fetch_url(MESHCORE_LATEST_URL, timeout=10))
    return {
        "tag": body.get("tag_name"),
        "published": str(body.get("published_at") or "")[:10] or None,
    }


class MeshCoreReleases:
    """The latest MeshCore release, asked rarely, never on the request that wants the answer."""

    def __init__(
        self,
        state_path: Path | None,
        fetch: Callable[[], dict] = _fetch_latest_release,
        clock: Callable[[], float] = time.time,
    ):
        self._path = state_path
        self._fetch = fetch
        self._clock = clock
        self._lock = threading.Lock()
        self._checking = False
        self._state = {
            "latest": None,
            "published": None,
            "checked_at": None,
            "error": None,
            "tried_at": None,
        }
        self._load()

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._state, checking=self._checking)

    def due(self) -> bool:
        with self._lock:
            if self._checking:
                return False
            now = self._clock()
            if self._state["error"] and self._state["tried_at"]:
                return now - self._state["tried_at"] >= RETRY_AFTER_ERROR_S
            return not self._state["checked_at"] or now - self._state["checked_at"] >= CHECK_EVERY_S

    def refresh_if_due(self, background: bool = True) -> bool:
        """Start a check when one is due. True when a check was started."""
        if not self.due():
            return False
        with self._lock:
            if self._checking:
                return False
            self._checking = True
        if background:
            threading.Thread(target=self._check, daemon=True, name="news-meshcore").start()
        else:
            self._check()
        return True

    def _check(self) -> None:
        now = self._clock()
        try:
            found = self._fetch()
            version = release_version(found.get("tag"))
            if version is None:
                raise ValueError(f"unexpected release tag {found.get('tag')!r}")
            update = {
                "latest": release_text(version),
                "published": found.get("published"),
                "checked_at": now,
                "error": None,
                "tried_at": now,
            }
        except Exception as exc:  # noqa: BLE001 - said to the console, tried again later
            logger.info("MeshCore release check failed: %s", exc)
            update = {"error": str(exc)[:200], "tried_at": now}
        with self._lock:
            self._state.update(update)
            self._checking = False
        if not update.get("error"):
            self._save()

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            kept = json.loads(self._path.read_text(encoding="utf-8")).get("meshcore") or {}
        except (OSError, ValueError, AttributeError):
            return
        if release_version(kept.get("latest")) and isinstance(kept.get("checked_at"), (int, float)):
            self._state.update(
                latest=release_text(release_version(kept["latest"])),
                published=kept.get("published") if isinstance(kept.get("published"), str) else None,
                checked_at=float(kept["checked_at"]),
            )

    def _save(self) -> None:
        if self._path is None:
            return
        with self._lock:
            kept = {k: self._state[k] for k in ("latest", "published", "checked_at")}
        try:
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"meshcore": kept}), encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            logger.debug("News state not written: %s", exc)


def modem_news(modem: dict | None, catalogue: list) -> dict | None:
    """The modem's build beside what this program ships for its board. None without a KISS modem."""
    if not modem:
        return None
    board, running = modem.get("board"), modem.get("vendor_build")
    builds = kiss_flash.builds_for_board(board, catalogue) if board else []
    latest = builds[0] if builds else None
    current = next((b for b in builds if b["build"] == running), None)
    return {
        "connected": bool(modem.get("connected")),
        "board": board,
        # 0 = MeshCore's own firmware, 1 and up = a build shipped by this program, None = not known.
        "running_build": running,
        "latest_build": latest["build"] if latest else None,
        "update_available": bool(latest) and running is not None and running < latest["build"],
        # The MeshCore release the running build follows, and the one the newest build follows.
        "follows_meshcore": (current or {}).get("meshcore"),
        "latest_follows_meshcore": (latest or {}).get("meshcore"),
    }


def shipped_release(catalogue: list) -> str | None:
    """The newest MeshCore release any modem build shipped with this program follows ("1.19.0")."""
    followed = [v for v in (release_version(b.get("meshcore")) for b in catalogue) if v]
    return release_text(max(followed)) if followed else None


def meshcore_news(releases: dict, shipped: str | None, enabled: bool) -> dict:
    """The latest MeshCore release, and whether the modem firmware shipped here is behind it.

    The comparison is with what this program ships, not with the board in service: a node whose
    board has no build in the catalogue is told about a new release all the same.
    """
    news = {
        "enabled": enabled,
        "latest": releases.get("latest") if enabled else None,
        "published": releases.get("published") if enabled else None,
        "checked_at": int(releases["checked_at"])
        if enabled and releases.get("checked_at")
        else None,
        "checking": bool(releases.get("checking")) if enabled else False,
        "error": releases.get("error") if enabled else None,
        "shipped_follows": shipped,
        "newer_than_shipped": None,
    }
    latest = release_version(news["latest"])
    if latest and release_version(shipped):
        news["newer_than_shipped"] = latest > release_version(shipped)
    return news


class NewsAPIEndpoints:
    def __init__(
        self, kiss_modem=None, config: dict | None = None, releases: MeshCoreReleases | None = None
    ):
        self.kiss_modem = kiss_modem
        self.config = config if isinstance(config, dict) else {}
        if releases is None:
            try:
                path: Path | None = Path(resolve_storage_dir(self.config)) / STATE_FILE
            except Exception as exc:  # noqa: BLE001 - the news then lives in memory only
                logger.debug("No storage folder for the news state: %s", exc)
                path = None
            releases = MeshCoreReleases(path)
        self.releases = releases

    def _enabled(self) -> bool:
        return (self.config.get("news") or {}).get("meshcore_releases", True) is not False

    def build_summary(self) -> dict:
        modem = None
        catalogue = kiss_flash.load_catalogue()
        reader = getattr(self.kiss_modem, "_radio", None)
        if callable(reader):
            from repeater.web.kiss_modem_endpoints import modem_summary

            try:
                modem = modem_news(modem_summary(reader()), catalogue)
            except Exception as exc:  # noqa: BLE001 - the bell then says nothing about the modem
                logger.debug("Modem news unavailable: %s", exc)
        enabled = self._enabled()
        if enabled:
            self.releases.refresh_if_due()
        return {
            "modem": modem,
            "meshcore": meshcore_news(
                self.releases.snapshot(), shipped_release(catalogue), enabled
            ),
        }

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def summary(self, **kwargs):
        """GET /api/news/summary — what the bell shows beside the program, the system and the plugins."""
        if cherrypy.request.method == "OPTIONS":
            return ""
        return {"success": True, **self.build_summary()}
