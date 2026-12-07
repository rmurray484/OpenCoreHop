"""A room is found by the name it shows on the mesh as well as by its identity name (OpenCoreHop)."""

from types import SimpleNamespace

import pytest

from repeater.web.api_endpoints import APIEndpoints


class _Identity:
    def __init__(self, first_byte):
        self._key = bytes([first_byte]) + bytes(31)

    def get_public_key(self):
        return self._key


def _endpoints():
    rooms = [
        ("RoomServer", _Identity(0x39), {"settings": {"node_name": "BBS"}}),
        ("BBS", _Identity(0x30), {"settings": {"node_name": "Autre"}}),
        ("SansReglages", _Identity(0x31), {}),
    ]
    text_helper = SimpleNamespace(
        identity_manager=SimpleNamespace(get_identities_by_type=lambda kind: rooms),
        room_servers={0x39: "room-39", 0x30: "room-30", 0x31: "room-31"},
    )
    ep = APIEndpoints.__new__(APIEndpoints)
    ep.daemon_instance = SimpleNamespace(text_helper=text_helper)
    return ep


def test_the_identity_name_wins():
    assert (
        _endpoints()._get_room_server_by_name_or_hash(room_name="BBS")["room_server"] == "room-30"
    )


def test_the_shown_name_is_found_when_no_identity_has_that_name():
    found = _endpoints()._get_room_server_by_name_or_hash(room_name="Autre")
    assert (found["room_server"], found["name"]) == ("room-30", "BBS")


def test_a_room_without_settings_is_still_found_by_its_identity_name():
    found = _endpoints()._get_room_server_by_name_or_hash(room_name="SansReglages")
    assert found["room_server"] == "room-31"


def test_an_unknown_name_is_refused():
    with pytest.raises(Exception, match="not found"):
        _endpoints()._get_room_server_by_name_or_hash(room_name="Inconnu")
