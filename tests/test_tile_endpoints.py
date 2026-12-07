"""OpenCoreHop: offline map tiles served from GeoPackage files."""

import sqlite3

import cherrypy
import pytest

from repeater.web.tile_endpoints import TileAPIEndpoints, _Layer

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
WORLD = 20037508.342789244


def _make_gpkg(path, srs=3857, world=WORLD):
    c = sqlite3.connect(path)
    c.executescript(
        """
        CREATE TABLE gpkg_contents (table_name TEXT, data_type TEXT, min_x REAL, min_y REAL,
                                    max_x REAL, max_y REAL, srs_id INTEGER);
        CREATE TABLE gpkg_tile_matrix_set (table_name TEXT, srs_id INTEGER, min_x REAL, min_y REAL,
                                           max_x REAL, max_y REAL);
        CREATE TABLE gpkg_tile_matrix (table_name TEXT, zoom_level INTEGER, matrix_width INTEGER,
                                       matrix_height INTEGER, tile_width INTEGER, tile_height INTEGER);
        CREATE TABLE tuiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB);
        """
    )
    c.execute(
        "INSERT INTO gpkg_contents VALUES ('tuiles', 'tiles', -7700000, 6000000, -7100000, 6400000, ?)",
        (srs,),
    )
    c.execute(
        "INSERT INTO gpkg_tile_matrix_set VALUES ('tuiles', ?, ?, ?, ?, ?)",
        (srs, -world, -world, world, world),
    )
    for z in (8, 9):
        c.execute(
            "INSERT INTO gpkg_tile_matrix VALUES ('tuiles', ?, ?, ?, 256, 256)", (z, 2**z, 2**z)
        )
    c.execute("INSERT INTO tuiles VALUES (9, 156, 175, ?)", (PNG,))
    c.commit()
    c.close()


@pytest.fixture
def tiles(tmp_path):
    _make_gpkg(tmp_path / "OpenTopoMap.gpkg")
    _make_gpkg(tmp_path / "bad-srs.gpkg", srs=4326)
    return TileAPIEndpoints({"maps": {"tiles_dir": str(tmp_path)}})


def test_layers_list_only_valid_web_mercator_tile_sets(tiles):
    result = tiles.index()
    assert result["success"] is True
    assert [layer["id"] for layer in result["layers"]] == ["OpenTopoMap"]
    layer = result["layers"][0]
    assert (layer["minzoom"], layer["maxzoom"]) == (8, 9)
    assert layer["url"] == "/api/tiles/OpenTopoMap/{z}/{x}/{y}"
    west, south, east, north = layer["bounds"]
    assert -70 < west < east < -63 and 47 < south < north < 50


def test_tile_is_served_with_its_content_type(tiles):
    data = tiles.default("OpenTopoMap", "9", "156", "175.png")
    assert data == PNG
    assert cherrypy.response.headers["Content-Type"] == "image/png"


@pytest.mark.parametrize(
    "args",
    [
        ("OpenTopoMap", "9", "1", "1"),  # missing tile
        ("OpenTopoMap", "12", "156", "175"),  # zoom outside the tile set
        ("nope", "9", "156", "175"),  # unknown layer
        ("../etc", "9", "156", "175"),  # path-like name
        ("OpenTopoMap", "x", "156", "175"),  # not a number
    ],
)
def test_missing_or_invalid_tiles_are_404(tiles, args):
    with pytest.raises(cherrypy.NotFound):
        tiles.default(*args)


def _rename_tile_table(path, name):
    c = sqlite3.connect(path)
    for table in ("gpkg_contents", "gpkg_tile_matrix_set", "gpkg_tile_matrix"):
        c.execute(f"UPDATE {table} SET table_name = ?", (name,))
    c.commit()
    c.close()


def test_a_table_name_from_the_map_file_is_never_pasted_into_a_query(tmp_path):
    """The tile table's name is read from the map file: a crafted one must not become SQL."""
    crafted = tmp_path / "crafted.gpkg"
    _make_gpkg(crafted)
    _rename_tile_table(crafted, 'tuiles" UNION SELECT sql FROM sqlite_master --')
    with pytest.raises(ValueError):
        _Layer(crafted)


def test_a_tile_table_with_a_quote_in_its_name_is_still_served(tmp_path):
    odd = tmp_path / "odd.gpkg"
    _make_gpkg(odd)
    c = sqlite3.connect(odd)
    c.execute('ALTER TABLE tuiles RENAME TO "my ""tiles"""')
    c.commit()
    c.close()
    _rename_tile_table(odd, 'my "tiles"')
    assert _Layer(odd).tile(9, 156, 175) == PNG
