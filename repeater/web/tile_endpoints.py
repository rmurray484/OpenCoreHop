"""Offline map tiles served by the repeater itself (OpenCoreHop).

Every GeoPackage (.gpkg) raster tile set found in the tiles directory becomes a
layer, named after its file. Only Web Mercator (EPSG:3857) tile sets on the
standard world grid are served, so GeoPackage rows and columns are the usual
web map z/x/y with no conversion.

    GET /api/tiles/                     -> {"success": true, "layers": [...]}
    GET /api/tiles/<layer>/<z>/<x>/<y>  -> the tile image, or 404

The endpoint is public like any base map: tiles hold no secrets, and a browser
map cannot attach a token to each tile request. Files are opened read-only.
"""

import logging
import math
import re
import sqlite3
import threading
from pathlib import Path
from typing import Dict, Optional

import cherrypy

logger = logging.getLogger("TileAPI")

DEFAULT_TILES_DIR = "/var/lib/openhop_repeater/tiles"
_LAYER_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
_WORLD = 20037508.342789244


def _mercator_to_lonlat(x: float, y: float):
    lon = x / _WORLD * 180.0
    lat = math.degrees(2 * math.atan(math.exp(y / _WORLD * math.pi)) - math.pi / 2)
    return lon, lat


def _quoted_table(conn: sqlite3.Connection, name) -> str:
    """The tile table's name as an SQL identifier, once it is known to be a table of this file.

    The name is read from the map file itself (gpkg_contents): it is never pasted into a
    query as it comes.
    """
    if not isinstance(name, str) or not name or "\x00" in name:
        raise ValueError("invalid tile table name")
    found = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?", (name,)
    ).fetchone()
    if not found:
        raise ValueError("the tile table named by the file is not in the file")
    return '"' + name.replace('"', '""') + '"'


class _Layer:
    def __init__(self, path: Path):
        self.path = path
        self.id = path.stem
        self._local = threading.local()
        conn = self._conn()
        row = conn.execute(
            "SELECT table_name, min_x, min_y, max_x, max_y, srs_id FROM gpkg_contents "
            "WHERE data_type = 'tiles' LIMIT 1"
        ).fetchone()
        if not row:
            raise ValueError("no tile table")
        self.table, min_x, min_y, max_x, max_y, srs = row
        if int(srs) != 3857:
            raise ValueError(f"unsupported SRS {srs}")
        self._table_sql = _quoted_table(conn, self.table)
        matrix = conn.execute(
            "SELECT min_x, max_x FROM gpkg_tile_matrix_set WHERE table_name = ?", (self.table,)
        ).fetchone()
        if not matrix or abs(matrix[0] + _WORLD) > 1 or abs(matrix[1] - _WORLD) > 1:
            raise ValueError("tile matrix is not the standard world grid")
        zooms = conn.execute(
            "SELECT MIN(zoom_level), MAX(zoom_level) FROM gpkg_tile_matrix WHERE table_name = ?",
            (self.table,),
        ).fetchone()
        self.minzoom, self.maxzoom = int(zooms[0]), int(zooms[1])
        west, south = _mercator_to_lonlat(min_x, min_y)
        east, north = _mercator_to_lonlat(max_x, max_y)
        self.bounds = [round(west, 5), round(south, 5), round(east, 5), round(north, 5)]
        sample = conn.execute(
            f"SELECT tile_data FROM {self._table_sql} LIMIT 1"  # nosec B608 - checked and quoted by _quoted_table
        ).fetchone()
        head = bytes(sample[0][:4]) if sample else b""
        self.content_type = (
            "image/png"
            if head.startswith(b"\x89PNG")
            else "image/webp"
            if head.startswith(b"RIFF")
            else "image/jpeg"
        )

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
            self._local.conn = conn
        return conn

    def tile(self, z: int, x: int, y: int) -> Optional[bytes]:
        row = (
            self._conn()
            .execute(
                f"SELECT tile_data FROM {self._table_sql} "  # nosec B608 - checked and quoted by _quoted_table
                "WHERE zoom_level = ? AND tile_column = ? AND tile_row = ?",
                (z, x, y),
            )
            .fetchone()
        )
        return bytes(row[0]) if row else None

    def describe(self) -> dict:
        return {
            "id": self.id,
            "name": self.id.replace("-", " "),
            "minzoom": self.minzoom,
            "maxzoom": self.maxzoom,
            "bounds": self.bounds,
            "url": f"/api/tiles/{self.id}/{{z}}/{{x}}/{{y}}",
        }


class TileAPIEndpoints:
    """CherryPy nested app for /api/tiles/*."""

    def __init__(self, config: Optional[dict] = None):
        self.config = config or {}
        self._layers: Dict[str, _Layer] = {}
        self._scanned: Dict[str, float] = {}
        self._lock = threading.Lock()

    def _tiles_dir(self) -> Path:
        maps = self.config.get("maps") or {}
        return Path(maps.get("tiles_dir") or DEFAULT_TILES_DIR)

    def _refresh(self) -> Dict[str, _Layer]:
        with self._lock:
            directory = self._tiles_dir()
            seen = {}
            for path in sorted(directory.glob("*.gpkg")) if directory.is_dir() else []:
                mtime = path.stat().st_mtime
                if path.stem in self._layers and self._scanned.get(path.stem) == mtime:
                    seen[path.stem] = self._layers[path.stem]
                    continue
                try:
                    seen[path.stem] = _Layer(path)
                    self._scanned[path.stem] = mtime
                except Exception as e:
                    logger.warning("Skipping map tiles %s: %s", path.name, e)
            self._layers = seen
            return seen

    @cherrypy.expose
    @cherrypy.tools.json_out()
    def index(self):
        return {"success": True, "layers": [layer.describe() for layer in self._refresh().values()]}

    @cherrypy.expose
    def default(self, layer_id=None, z=None, x=None, y=None, *rest, **kwargs):
        if rest or not layer_id or not _LAYER_RE.match(layer_id):
            raise cherrypy.NotFound()
        try:
            zi, xi = int(z), int(x)
            yi = int(str(y).split(".")[0])
        except (TypeError, ValueError):
            raise cherrypy.NotFound()
        layer = self._layers.get(layer_id) or self._refresh().get(layer_id)
        if layer is None or not (layer.minzoom <= zi <= layer.maxzoom):
            raise cherrypy.NotFound()
        data = layer.tile(zi, xi, yi)
        if data is None:
            raise cherrypy.NotFound()
        cherrypy.response.headers["Content-Type"] = layer.content_type
        cherrypy.response.headers["Cache-Control"] = "public, max-age=604800"
        return data
