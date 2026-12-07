"""Taking over a MeshCore repeater or room server plugged in by USB (OpenCoreHop)."""

import os
from types import SimpleNamespace

import cherrypy
import pytest

from repeater.companion.identity_resolve import derive_companion_public_key_hex
from repeater.keygen import generate_meshcore_keypair
from repeater.web import meshcore_import_endpoints as mi


def _keys():
    public, private = generate_meshcore_keypair()
    return bytes(public).hex(), bytes(private).hex()


class FakeNode:
    """The serial console of a MeshCore node: echoes what is typed, answers "  -> > value"."""

    def __init__(self, answers):
        self.answers = answers
        self.asked = []
        self._out = b""
        self.closed = False

    def reset_input_buffer(self):
        self._out = b""

    def write(self, data):
        command = data.decode().rstrip("\r")
        self.asked.append(command)
        reply = self.answers.get(command)
        self._out = data + b"\n"  # the echo
        if reply is not None:
            self._out += b"  -> " + reply.encode() + b"\r\n"

    def flush(self):
        pass

    def read(self, size):
        chunk, self._out = self._out[:size], self._out[size:]
        return chunk

    def boot(self, banner):
        self._out = banner.encode()
        return self

    def close(self):
        self.closed = True


def _room(public, private, **changes):
    answers = {
        "get role": "> room_server",
        "get prv.key": "> " + private,
        "get public.key": "> " + public,
        "get name": "> YYY-Room-Essai",
        "ver": "v1.18.0 (Build: 2026)",
        "board": "Heltec V3",
        "get lat": "> 49.008",
        "get lon": "> -66.958",
        "get guest.password": "> invite",
        "get allow.read.only": "> on",
        "get radio": "> 910.525,62.5,7,5",
        "get flood.advert.interval": "> 47",
        "get advert.interval": "> 240",
    }
    answers.update(changes)
    return FakeNode({k: v for k, v in answers.items() if v is not None})


def _read(node):
    return mi.read_node("/dev/ttyUSB9", open_port=lambda path: node, boot_wait=0)


def test_a_reply_is_read_past_the_echo():
    assert mi.clean_reply("get name\r\n  -> > YYY-Room\r\n") == "YYY-Room"
    assert mi.clean_reply("ver\n  -> v1.18.0\n") == "v1.18.0"
    assert mi.clean_reply("get name\r\n") is None


def test_a_room_is_read_with_its_identity_and_settings():
    public, private = _keys()
    fake = _room(public, private)
    node = _read(fake)
    assert (node["role"], node["name"]) == ("room_server", "YYY-Room-Essai")
    assert node["public_key"] == public and node["_private_key"] == private
    assert (node["latitude"], node["longitude"]) == (49.008, -66.958)
    assert node["guest_password"] == "invite" and node["allow_read_only"] is True
    assert fake.closed


def test_the_browser_never_sees_the_key_or_the_guest_password():
    public, private = _keys()
    node = _read(_room(public, private))
    node.update(port="/dev/ttyUSB9", read_at=1.0)
    shown = mi.public_view(node, True)
    text = repr(shown)
    assert private not in text and "invite" not in text
    assert shown["has_guest_password"] is True and shown["public_key"] == public


def test_a_silent_port_or_another_kind_of_node_is_refused():
    public, private = _keys()
    with pytest.raises(ValueError, match="Nothing answered"):
        _read(FakeNode({}))
    with pytest.raises(ValueError, match="only a repeater or a room server"):
        _read(_room(public, private, **{"get role": "> sensor"}))


def test_a_key_that_does_not_match_the_node_is_refused():
    public, private = _keys()
    _other_public, other_private = _keys()
    with pytest.raises(ValueError, match="does not match"):
        _read(_room(public, other_private))
    with pytest.raises(ValueError, match="usable private key"):
        _read(_room(public, private, **{"get prv.key": "> ERROR"}))


def test_the_modem_in_service_is_found_from_the_open_files(tmp_path):
    (tmp_path / "3").symlink_to("/dev/ttyUSB0")
    (tmp_path / "4").symlink_to("/etc/hostname")
    assert mi.devices_held_open(str(tmp_path)) == {os.path.realpath("/dev/ttyUSB0")}
    assert mi.devices_held_open(str(tmp_path / "absent")) == set()


def _endpoints(monkeypatch, tmp_path, node, plugged):
    saved = []
    api = SimpleNamespace(
        config={
            "repeater": {
                "identity_key": b"\x01" * 32,
                "node_name": "Ancien",
                "latitude": 1.0,
                "longitude": 2.0,
            },
            "storage": {"storage_dir": str(tmp_path)},
        },
        config_manager=SimpleNamespace(save_to_file=lambda: saved.append(1) or True),
        _other_identity_pubkeys=lambda index: set(),
        created=[],
    )

    def create_identity():
        api.created.append(dict(cherrypy.request.json))
        return {"success": True}

    api.create_identity = create_identity
    ep = mi.MeshcoreImportAPIEndpoints(api)
    monkeypatch.setattr(ep, "_plugged", lambda device: plugged["yes"])
    node.update(port="/dev/ttyUSB9", read_at=__import__("time").time())
    monkeypatch.setattr(mi, "_pending", node)
    cherrypy.request.method = "POST"
    return ep, api, saved


def test_a_node_still_plugged_in_is_not_taken_over(monkeypatch, tmp_path):
    public, private = _keys()
    ep, api, saved = _endpoints(monkeypatch, tmp_path, _read(_room(public, private)), {"yes": True})
    cherrypy.request.json = {"confirm": True, "admin_password": "secret"}
    answer = (
        mi.MeshcoreImportAPIEndpoints.apply.__wrapped__(ep)
        if hasattr(mi.MeshcoreImportAPIEndpoints.apply, "__wrapped__")
        else ep.apply()
    )
    assert answer["success"] is False and "Unplug" in answer["error"]
    assert api.created == [] and saved == []


def test_a_room_is_created_with_its_own_key_once_unplugged(monkeypatch, tmp_path):
    public, private = _keys()
    ep, api, _saved = _endpoints(
        monkeypatch, tmp_path, _read(_room(public, private)), {"yes": False}
    )
    cherrypy.request.json = {"confirm": True, "admin_password": "secret"}
    answer = ep.apply()
    assert answer["success"] is True and answer["taken_over_as"] == "room_server"
    (created,) = api.created
    assert created["identity_key"] == private and created["type"] == "room_server"
    assert derive_companion_public_key_hex(created["identity_key"]) == public
    assert created["settings"]["admin_password"] == "secret"
    assert created["settings"]["guest_password"] == "invite"
    assert mi._pending is None  # the key is forgotten once used


def test_a_room_needs_a_password_and_a_confirmation(monkeypatch, tmp_path):
    public, private = _keys()
    node = _read(_room(public, private, **{"get guest.password": "> "}))
    ep, api, _saved = _endpoints(monkeypatch, tmp_path, node, {"yes": False})
    cherrypy.request.json = {"admin_password": "secret"}
    assert "confirm" in ep.apply()["error"]
    cherrypy.request.json = {"confirm": True}
    assert "admin password" in ep.apply()["error"]
    assert api.created == []


def test_the_repeater_takes_the_node_identity_and_the_old_key_is_set_aside(monkeypatch, tmp_path):
    public, private = _keys()
    node = _read(
        _room(public, private, **{"get role": "> repeater", "get name": "> YYY-RPT-Essai"})
    )
    ep, api, saved = _endpoints(monkeypatch, tmp_path, node, {"yes": False})
    cherrypy.request.json = {"confirm": True}
    answer = ep.apply()
    assert answer == {
        "success": True,
        "taken_over_as": "repeater",
        "name": "YYY-RPT-Essai",
        "restart_required": True,
    }
    repeater = api.config["repeater"]
    assert (
        repeater["identity_key"] == bytes.fromhex(private)
        and repeater["node_name"] == "YYY-RPT-Essai"
    )
    assert (repeater["latitude"], repeater["longitude"]) == (49.008, -66.958)
    assert saved == [1]
    (backup,) = list((tmp_path / "identity-backups").iterdir())
    assert backup.read_text().strip() == (b"\x01" * 32).hex()
    assert oct(backup.stat().st_mode)[-3:] == "600"


def test_older_firmware_without_get_role_is_told_apart_by_its_start_banner():
    public, private = _keys()
    fake = _room(public, private, **{"get role": "Unknown command"}).boot(
        "ESP-ROM\r\nRoom ID: 6EB4AC9E\r\n"
    )
    assert _read(fake)["role"] == "room_server"
    fake = _room(public, private, **{"get role": "Unknown command"}).boot(
        "Repeater ID: 0ABCAFFB\r\n"
    )
    assert _read(fake)["role"] == "repeater"


def test_without_role_or_banner_the_operator_chooses():
    public, private = _keys()
    fake = _room(public, private, **{"get role": "Unknown command"})
    with pytest.raises(ValueError, match="Choose its kind"):
        _read(fake)
    fake = _room(public, private, **{"get role": "Unknown command"})
    node = mi.read_node(
        "/dev/ttyUSB9", open_port=lambda path: fake, boot_wait=0, role_hint="repeater"
    )
    assert node["role"] == "repeater"


def test_a_refusal_is_written_to_the_journal_without_any_secret(monkeypatch, tmp_path, caplog):
    public, private = _keys()
    ep, _api, _saved = _endpoints(
        monkeypatch, tmp_path, _read(_room(public, private)), {"yes": True}
    )
    cherrypy.request.json = {"confirm": True, "admin_password": "motdepasse-secret"}
    with caplog.at_level("WARNING", logger="MeshcoreImport"):
        answer = ep.apply()
    assert answer["success"] is False
    text = caplog.text
    assert "take-over refused" in text and "Unplug the node first" in text
    assert private not in text and "motdepasse-secret" not in text and "invite" not in text


def test_the_advert_intervals_follow_the_node_in_hours():
    assert mi.advert_hours("47", "240") == {
        "flood_advert_interval_hours": 47,
        "direct_advert_interval_hours": 4,
    }
    assert mi.advert_hours("0", "0") == {
        "flood_advert_interval_hours": 0,
        "direct_advert_interval_hours": 0,
    }
    # Rounded up, never down to "never"; a reply that is not a number is left to the default.
    assert mi.advert_hours("12", "90") == {
        "flood_advert_interval_hours": 12,
        "direct_advert_interval_hours": 2,
    }
    assert mi.advert_hours("12", "2")["direct_advert_interval_hours"] == 1
    assert mi.advert_hours("Unknown command", None) == {}


def test_a_room_taken_over_keeps_adverting(monkeypatch, tmp_path):
    public, private = _keys()
    node = _read(_room(public, private))
    assert node["adverts"] == {"flood_advert_interval_hours": 47, "direct_advert_interval_hours": 4}
    ep, api, _saved = _endpoints(monkeypatch, tmp_path, node, {"yes": False})
    cherrypy.request.json = {"confirm": True, "admin_password": "secret"}
    assert ep.apply()["success"] is True
    settings = api.created[0]["settings"]
    assert (settings["flood_advert_interval_hours"], settings["direct_advert_interval_hours"]) == (
        47,
        4,
    )
