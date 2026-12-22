"""The login guard and the access log over the web API.

The operator sees, per hosted device, who logged in, who was refused and who is held
off, lifts a block, bans a key. The state the endpoints show is made by real login
packets, as in test_login_guard.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from openhop_core import LocalIdentity
from openhop_core.protocol.packet_builder import PacketBuilder

from repeater.web.api_endpoints import APIEndpoints
from tests.test_acl_api import _api, _Daemon, _post, db, request_ctx  # noqa: F401
from tests.test_login_guard import _Dest

STAMP = [1_800_000_000]


async def _login(daemon, sender, password, device=None):
    """One real login request to a device of the daemon."""
    device = device or daemon.local_identity
    STAMP[0] += 1
    dest = _Dest(device, room=device is not daemon.local_identity)
    with patch.object(PacketBuilder, "_get_timestamp", return_value=STAMP[0]):
        packet = PacketBuilder.create_login_packet(dest, sender, password)
    assert await daemon.login_helper.process_login_packet(packet) is True
    with patch("asyncio.sleep", AsyncMock()):
        await asyncio.gather(*list(daemon.login_helper._pending_tasks))
    acl = daemon.login_helper.get_acl_by_name(
        "repeater" if device is daemon.local_identity else "room"
    )
    return acl.get_client(sender.get_public_key()) is not None


def _room():
    return LocalIdentity()


@pytest.mark.asyncio
async def test_the_console_shows_who_a_device_holds_off_and_why(db, request_ctx):  # noqa: F811
    daemon = _Daemon(db, [])
    api = _api(daemon)
    stranger = LocalIdentity()
    for _ in range(5):
        await _login(daemon, stranger, "a guess")
    await _login(daemon, stranger, "adminpw")  # ignored

    result = api.access_guard()
    assert result["success"] is True
    (device,) = result["data"]["devices"]
    assert (device["identity_name"], device["identity_type"], device["enabled"]) == (
        "repeater",
        "repeater",
        True,
    )
    (held,) = device["held"]
    assert held["client_pubkey"] == stranger.get_public_key().hex()
    assert (held["kind"], held["reason"], held["ignored"]) == (
        "blocked",
        "5 wrong passwords in 10 min",
        1,
    )
    assert held["client_name"] is None  # never heard advertising
    assert round(held["until"] - held["since"]) == 900
    assert device["brake"]["active"] is False
    assert device["settings"]["max_failures"] == 5


@pytest.mark.asyncio
async def test_the_access_log_is_read_newest_first_a_page_at_a_time(db, request_ctx):  # noqa: F811
    daemon = _Daemon(db, [])
    api = _api(daemon)
    admin, stranger = LocalIdentity(), LocalIdentity()
    await _login(daemon, admin, "adminpw")
    for _ in range(5):
        await _login(daemon, stranger, "a guess")

    first = api.access_log(identity_name="repeater", limit="3")["data"]
    assert [entry["event"] for entry in first["entries"]] == [
        "blocked",
        "login_refused",
        "login_refused",
    ]
    assert first["has_more"] is True
    assert first["entries"][1]["detail"] == "bad_password"
    assert first["entries"][1]["client_pubkey"] == stranger.get_public_key().hex()

    rest = api.access_log(
        identity_name="repeater", limit="10", before_id=str(first["entries"][-1]["id"])
    )["data"]
    assert [entry["event"] for entry in rest["entries"]] == ["login_refused"] * 3 + ["login"]
    assert rest["has_more"] is False
    assert rest["entries"][-1]["role"] == "admin"
    assert rest["entries"][-1]["client_pubkey"] == admin.get_public_key().hex()


@pytest.mark.asyncio
async def test_an_operator_lifts_a_block_from_the_console(db, request_ctx):  # noqa: F811
    daemon = _Daemon(db, [])
    api = _api(daemon)
    request_ctx.user = {"username": "admin"}
    stranger = LocalIdentity()
    for _ in range(5):
        await _login(daemon, stranger, "a guess")
    assert await _login(daemon, stranger, "adminpw") is False

    body = {"identity_name": "repeater", "client_pubkey": stranger.get_public_key().hex()}
    assert _post(request_ctx, api.access_unblock, body)["success"] is True
    again = _post(request_ctx, api.access_unblock, body)
    assert again == {
        "success": False,
        "error": "That key is neither blocked nor banned on 'repeater'",
    }

    assert await _login(daemon, stranger, "adminpw") is True
    request_ctx.method = "GET"
    entries = api.access_log(identity_name="repeater", limit="2")["data"]["entries"]
    assert [(e["event"], e["via"], e["actor"]) for e in entries] == [
        ("login", "radio", None),
        ("unblocked", "web", "admin"),
    ]


@pytest.mark.asyncio
async def test_a_ban_ends_a_session_and_each_device_has_its_own(db, request_ctx):  # noqa: F811
    room = _room()
    daemon = _Daemon(db, [("room", room)])
    api = _api(daemon)
    request_ctx.user = {"username": "admin"}
    member = LocalIdentity()
    assert await _login(daemon, member, "roomadmin", device=room) is True
    assert await _login(daemon, member, "adminpw") is True

    body = {
        "identity_name": "room",
        "client_pubkey": member.get_public_key().hex(),
        "reason": "wiped the room twice",
    }
    result = _post(request_ctx, api.access_ban, body)
    assert result["success"] is True and result["data"]["session_error"] is None

    # Its admin entry on the room is gone, stored copy included; the repeater is another device.
    assert daemon.login_helper.get_acl_by_name("room").get_client(member.get_public_key()) is None
    assert db.load_acl_entries(room.get_public_key().hex()) == []
    assert daemon.login_helper.get_acl_by_name("repeater").get_client(member.get_public_key())
    assert await _login(daemon, member, "roomadmin", device=room) is False

    request_ctx.method = "GET"
    by_name = {d["identity_name"]: d for d in api.access_guard()["data"]["devices"]}
    assert by_name["repeater"]["held"] == []
    (held,) = by_name["room"]["held"]
    assert (held["kind"], held["reason"], held["by"], held["until"], held["ignored"]) == (
        "banned",
        "wiped the room twice",
        "admin",
        None,
        1,
    )
    only_room = api.access_guard(identity_name="room")["data"]["devices"]
    assert [d["identity_name"] for d in only_room] == ["room"]

    assert _post(request_ctx, api.access_unblock, body)["success"] is True
    assert await _login(daemon, member, "roomadmin", device=room) is True


@pytest.mark.asyncio
async def test_a_slowed_down_device_is_released_from_the_console(db, request_ctx):  # noqa: F811
    daemon = _Daemon(db, [])
    api = _api(daemon)
    request_ctx.user = {"username": "admin"}
    for _ in range(10):
        await _login(daemon, LocalIdentity(), "a guess")
    newcomer = LocalIdentity()
    assert await _login(daemon, newcomer, "adminpw") is False
    assert api.access_guard()["data"]["devices"][0]["brake"]["active"] is True

    assert _post(request_ctx, api.access_release_brake, {"identity_name": "repeater"})["success"]
    assert _post(request_ctx, api.access_release_brake, {"identity_name": "repeater"}) == {
        "success": False,
        "error": "'repeater' is not slowed down",
    }
    assert await _login(daemon, newcomer, "adminpw") is True


@pytest.mark.asyncio
async def test_a_device_hosted_here_is_named_though_no_radio_ever_heard_it(db, request_ctx):  # noqa: F811
    """A hosted companion logs in to the repeater next to it: no advert names it, the node does."""
    daemon = _Daemon(db, [])
    hosted, stranger = LocalIdentity(), LocalIdentity()
    rooms = daemon.identity_manager.get_identities_by_type
    daemon.identity_manager.get_identities_by_type = lambda kind: (
        [("my-phone", hosted, {"settings": {"node_name": "My Phone"}})]
        if kind == "companion"
        else rooms(kind)
    )
    api = _api(daemon)
    await _login(daemon, hosted, "adminpw")
    await _login(daemon, stranger, "adminpw")

    stranger_line, hosted_line = api.access_log(identity_name="repeater")["data"]["entries"]
    assert hosted_line["client_name"] == "My Phone"
    assert stranger_line["client_name"] is None

    request_ctx.user = {"username": "admin"}
    body = {"identity_name": "repeater", "client_pubkey": hosted.get_public_key().hex()}
    assert _post(request_ctx, api.access_ban, body)["success"] is True
    request_ctx.method = "GET"
    assert api.access_guard()["data"]["devices"][0]["held"][0]["client_name"] == "My Phone"


def test_what_the_operator_does_from_the_console_is_written_too(db, request_ctx, monkeypatch):  # noqa: F811
    # The admin password is changed below: openHop keeps that to the owner's own session.
    monkeypatch.setattr("repeater.web.api_endpoints.is_owner_session", lambda: True)
    # ... and checks again, under the write lock, that this session's token still stands.
    import cherrypy

    monkeypatch.setitem(
        cherrypy.config,
        "jwt_handler",
        type("Handler", (), {"verify_jwt": staticmethod(lambda token: {"sub": "admin"})})(),
    )
    request_ctx.headers = {"Authorization": "Bearer a-token-that-stands"}
    """A key given a role or removed from the list, a command typed in the terminal:
    the device's log says it was the console, and who."""
    from types import SimpleNamespace

    room = _room()
    daemon = _Daemon(db, [("room", room)])
    daemon.text_helper = SimpleNamespace(
        cli=SimpleNamespace(
            handle_command=lambda **kw: (
                "password now: s3cret-new" if kw["command"].startswith("password") else "> NODE"
            )
        )
    )
    api = _api(daemon)
    request_ctx.user = {"username": "admin"}
    key = LocalIdentity().get_public_key().hex()  # a real key: the list refuses any other

    assert _post(
        request_ctx,
        api.acl_set_permissions,
        {"identity_name": "room", "client_pubkey": key, "permissions": 3},
    )["success"]
    assert _post(
        request_ctx, api.acl_remove_client, {"identity_name": "room", "client_pubkey": key}
    )["success"]
    # The terminal's endpoint checks the session itself; here the check is not what is tried.
    terminal = lambda: APIEndpoints.cli.__wrapped__(api)  # noqa: E731
    assert _post(request_ctx, terminal, {"command": "get name"})["data"]["reply"] == "> NODE"
    assert _post(request_ctx, terminal, {"command": "password s3cret-new"})["success"]

    request_ctx.method = "GET"
    removed, granted = api.access_log(identity_name="room")["data"]["entries"]
    assert (granted["event"], granted["via"], granted["actor"], granted["role"]) == (
        "access_granted",
        "web",
        "admin",
        "admin",
    )
    assert granted["client_pubkey"] == key
    assert (removed["event"], removed["actor"], removed["client_pubkey"]) == (
        "access_removed",
        "admin",
        key,
    )

    masked, typed = api.access_log(identity_name="repeater")["data"]["entries"]
    assert (typed["event"], typed["via"], typed["actor"], typed["detail"]) == (
        "command",
        "web",
        "admin",
        "get name => > NODE",
    )
    assert masked["detail"] == "password *** => password now: ***"
    assert "s3cret" not in str(db.get_access_log(daemon.local_identity.get_public_key().hex()))


def test_the_log_says_from_where_the_operator_acted(db, request_ctx):  # noqa: F811
    """A timer running the node's command-line tool every hour is not somebody at the console."""
    from types import SimpleNamespace

    daemon = _Daemon(db, [])
    daemon.text_helper = SimpleNamespace(cli=SimpleNamespace(handle_command=lambda **kw: "OK"))
    api = _api(daemon)
    terminal = lambda: APIEndpoints.cli.__wrapped__(api)  # noqa: E731

    for user in (
        {"username": "admin", "client_id": "a-browser-tab", "auth_type": "jwt"},
        {"username": "admin", "client_id": "pymc-cli", "auth_type": "jwt"},
        {"username": "api_token", "token_name": "home-automation", "auth_type": "api_token"},
    ):
        request_ctx.user = user
        assert _post(request_ctx, terminal, {"command": "set radio.fem.rxgain on"})["success"]

    request_ctx.method = "GET"
    entries = api.access_log(identity_name="repeater")["data"]["entries"]
    assert [(e["via"], e["actor"]) for e in reversed(entries)] == [
        ("web", "admin"),
        ("cli", "admin"),
        ("api", "home-automation"),
    ]


@pytest.mark.asyncio
async def test_the_api_gives_the_count_of_each_refusal(db, request_ctx):  # noqa: F811
    daemon = _Daemon(db, [])
    api = _api(daemon)
    stranger = LocalIdentity()
    for _ in range(3):
        await _login(daemon, stranger, "a guess")
    entries = api.access_log(identity_name="repeater")["data"]["entries"]
    assert [e["failures"] for e in entries] == [3, 2, 1]


def test_requests_that_name_nothing_are_refused_with_the_reason(db, request_ctx):  # noqa: F811
    daemon = _Daemon(db, [])
    api = _api(daemon)
    key = "ab" * 32

    assert api.access_log(identity_name="nope")["error"] == "Identity 'nope' not found"
    assert api.access_log()["error"] == "Missing required field: identity_name"
    assert api.access_guard(identity_name="nope")["error"] == "Identity 'nope' not found"
    for method in (api.access_unblock, api.access_ban):
        assert _post(request_ctx, method, {"identity_name": "repeater"})["error"] == (
            "Missing required field: client_pubkey"
        )
        assert (
            _post(request_ctx, method, {"identity_name": "repeater", "client_pubkey": "abcd"})[
                "error"
            ]
            == "client_pubkey must be a full public key (64 hex characters)"
        )
        assert (
            _post(request_ctx, method, {"identity_name": "repeater", "client_pubkey": "zz" * 32})[
                "error"
            ]
            == "Invalid client_pubkey format (must be hex string)"
        )
        assert (
            _post(request_ctx, method, {"identity_name": "x", "client_pubkey": key})["error"]
            == "Identity 'x' not found"
        )
