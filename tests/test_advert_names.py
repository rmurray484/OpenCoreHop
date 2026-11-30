"""Names of heard nodes, for conversations with a node the companion has no contact for."""

import sqlite3

from repeater.data_acquisition.sqlite_handler import SQLiteHandler


def _advert(tmp_path, pubkey, name, last_seen):
    with sqlite3.connect(tmp_path / "repeater.db") as conn:
        conn.execute(
            "INSERT INTO adverts (timestamp, pubkey, node_name, is_repeater, first_seen, last_seen,"
            " is_new_neighbor) VALUES (?, ?, ?, 0, ?, ?, 0)",
            (last_seen, pubkey, name, last_seen, last_seen),
        )


def test_names_are_keyed_by_lowercase_public_key(tmp_path):
    db = SQLiteHandler(tmp_path)
    _advert(tmp_path, "CB47" + "00" * 30, "Field radio", 100.0)
    _advert(tmp_path, "aa" * 32, "", 200.0)  # an advert without a name names nobody
    assert db.get_advert_names() == {"cb47" + "00" * 30: "Field radio"}


def test_most_recent_name_wins_and_the_list_is_capped(tmp_path):
    db = SQLiteHandler(tmp_path)
    _advert(tmp_path, "11" * 32, "Old name", 100.0)
    _advert(tmp_path, "22" * 32, "Other", 150.0)
    names = db.get_advert_names(limit=1)
    assert names == {"22" * 32: "Other"}


def test_no_adverts_is_an_empty_map(tmp_path):
    assert SQLiteHandler(tmp_path).get_advert_names() == {}
