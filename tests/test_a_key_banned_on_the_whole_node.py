"""A key banned on the whole node gets nothing from it (OpenCoreHop).

A ban was given per device: the repeater's, a room's. Whoever comes to make
trouble is then met again on the next device, and the node went on relaying the
adverts that make it known to everyone downstream.

An operator can now ban a key on the whole node at once. From then on:
- no device hosted here examines its logins, and its entry in each access list goes;
- the companions hosted here hand none of its messages to their app and answer
  none of its requests;
- the packets that name it as their sender in the clear (adverts, anonymous
  requests) are neither handled nor relayed.

What cannot be done is not pretended: a packet that names its sender by one byte
only (a message to another node, a channel message) cannot be told apart from
those of 255 other keys, and is relayed as before.

The logins are real ANON_REQ packets through LoginHelper and the web API; the
relaying is decided by the real engine in front of a radio that records what is
sent on the air; the companions are real bridges behind the real router.
"""

import asyncio
import functools
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from openhop_core import LocalIdentity
from openhop_core.companion import CompanionBridge, Contact
from openhop_core.companion.constants import TELEM_MODE_ALLOW_ALL
from openhop_core.protocol.packet_builder import PacketBuilder

from repeater.companion.bridge import RepeaterCompanionBridge
from repeater.engine import DropReason
from repeater.handler_helpers.login import LoginHelper
from repeater.handler_helpers.login_guard import NODE_DEVICE, LoginGuard
from repeater.packet_router import PacketRouter
from tests.test_access_api import _login
from tests.test_acl_api import _api, _Daemon, _post, db, request_ctx  # noqa: F401
from tests.test_first_copy_only import COMPANION, RealNode, a_bridge, heard
from tests.test_login_guard import _Dest


def ban(api, request, key, **more):
    body = {"identity_name": NODE_DEVICE, "client_pubkey": key.get_public_key().hex(), **more}
    return _post(request, api.access_ban, body)


def lift(api, request, key):
    body = {"identity_name": NODE_DEVICE, "client_pubkey": key.get_public_key().hex()}
    return _post(request, api.access_unblock, body)


# -- every device hosted here, at once ---------------------------------------------------


@pytest.mark.asyncio
async def test_no_device_examines_its_logins_any_more(db, request_ctx):  # noqa: F811
    room = LocalIdentity()
    daemon = _Daemon(db, [("room", room)])
    api = _api(daemon)
    request_ctx.user = {"username": "admin"}
    troll = LocalIdentity()
    assert await _login(daemon, troll, "roomguest", device=room) is True  # it had a session

    done = ban(api, request_ctx, troll, reason="floods the public channel")
    assert done["success"] is True, done
    assert done["data"]["removed_from"] == ["room"]  # what it was allowed before is over

    # The right passwords, and nobody answers: neither device examines them.
    assert await _login(daemon, troll, "adminpw") is False
    assert await _login(daemon, troll, "roomguest", device=room) is False
    assert await _login(daemon, troll, "roomadmin", device=room) is False

    node = api.access_guard()["data"]["node"]
    (held,) = node["held"]
    assert held["client_pubkey"] == troll.get_public_key().hex()
    assert (held["kind"], held["reason"], held["by"], held["ignored"]) == (
        "banned",
        "floods the public channel",
        "admin",
        3,
    )
    # No device lists it as its own: the ban is the node's.
    assert all(device["held"] == [] for device in api.access_guard()["data"]["devices"])

    log = api.access_log(identity_name=NODE_DEVICE)["data"]
    assert [(entry["event"], entry["detail"]) for entry in log["entries"]] == [
        ("banned", "floods the public channel")
    ]
    assert log["entries"][0]["actor"] == "admin"

    # Someone else is met as before.
    assert await _login(daemon, LocalIdentity(), "adminpw") is True


@pytest.mark.asyncio
async def test_lifted_the_key_is_examined_again(db, request_ctx):  # noqa: F811
    daemon = _Daemon(db, [])
    api = _api(daemon)
    request_ctx.user = {"username": "admin"}
    troll = LocalIdentity()
    assert ban(api, request_ctx, troll)["success"] is True
    assert await _login(daemon, troll, "adminpw") is False

    assert lift(api, request_ctx, troll)["success"] is True
    assert api.access_guard()["data"]["node"]["held"] == []
    assert await _login(daemon, troll, "adminpw") is True
    log = api.access_log(identity_name=NODE_DEVICE)["data"]["entries"]
    assert (log[0]["event"], log[0]["detail"]) == (
        "unblocked",
        "ban lifted; 1 packet ignored meanwhile",
    )

    again = lift(api, request_ctx, troll)
    assert again["success"] is False and "not banned" in again["error"]


@pytest.mark.asyncio
async def test_the_ban_holds_across_a_restart(db, request_ctx):  # noqa: F811
    daemon = _Daemon(db, [])
    request_ctx.user = {"username": "admin"}
    troll = LocalIdentity()
    assert ban(_api(daemon), request_ctx, troll, reason="kept")["success"] is True

    restarted = _Daemon(db, [])  # the same database, everything else made again
    restarted.local_identity = daemon.local_identity
    restarted.login_helper = LoginHelper(
        identity_manager=MagicMock(), packet_injector=AsyncMock(), sqlite_handler=db
    )
    restarted.login_helper.register_identity(
        "repeater",
        daemon.local_identity,
        identity_type="repeater",
        config={"repeater": {"security": {"admin_password": "adminpw"}}},
    )
    assert restarted.login_helper.guard.banned_everywhere(troll.get_public_key()) is True
    assert await _login(restarted, troll, "adminpw") is False
    (held,) = _api(restarted).access_guard()["data"]["node"]["held"]
    assert held["reason"] == "kept"


@pytest.mark.asyncio
async def test_a_device_hosted_here_cannot_be_banned_from_its_own_node(db, request_ctx):  # noqa: F811
    room = LocalIdentity()
    daemon = _Daemon(db, [("room", room)])
    api = _api(daemon)
    request_ctx.user = {"username": "admin"}

    for hosted, name in ((daemon.local_identity, "repeater"), (room, "room")):
        refused = ban(api, request_ctx, hosted)
        assert refused["success"] is False
        assert f"'{name}'" in refused["error"] and "hosts" in refused["error"]
    assert api.access_guard()["data"]["node"]["held"] == []


@pytest.mark.asyncio
async def test_a_key_that_holds_admin_rights_is_banned_only_when_the_operator_insists(
    db,  # noqa: F811
    request_ctx,  # noqa: F811
):
    daemon = _Daemon(db, [])
    api = _api(daemon)
    request_ctx.user = {"username": "admin"}
    admin = LocalIdentity()
    assert await _login(daemon, admin, "adminpw") is True

    refused = ban(api, request_ctx, admin)
    assert refused["success"] is False
    assert "admin rights on 'repeater'" in refused["error"] and "force" in refused["error"]
    assert await _login(daemon, admin, "adminpw") is True  # nothing was done

    done = ban(api, request_ctx, admin, force=True)
    assert done["success"] is True and done["data"]["removed_from"] == ["repeater"]
    assert await _login(daemon, admin, "adminpw") is False


@pytest.mark.asyncio
async def test_a_ban_given_on_one_device_is_another_decision_and_stays(db, request_ctx):  # noqa: F811
    daemon = _Daemon(db, [])
    api = _api(daemon)
    request_ctx.user = {"username": "admin"}
    troll = LocalIdentity()
    key = troll.get_public_key().hex()
    assert _post(request_ctx, api.access_ban, {"identity_name": "repeater", "client_pubkey": key})[
        "success"
    ]
    assert ban(api, request_ctx, troll)["success"] is True
    assert lift(api, request_ctx, troll)["success"] is True

    (device,) = api.access_guard()["data"]["devices"]
    assert [entry["kind"] for entry in device["held"]] == ["banned"]
    assert await _login(daemon, troll, "adminpw") is False


def test_a_bad_key_is_refused_before_anything_is_done(db, request_ctx):  # noqa: F811
    api = _api(_Daemon(db, []))
    for body in ({}, {"client_pubkey": "zz"}, {"client_pubkey": "ab" * 8}):
        result = _post(request_ctx, api.access_ban, {"identity_name": NODE_DEVICE, **body})
        assert result["success"] is False
    assert api.access_guard()["data"]["node"]["held"] == []


# -- what names its sender by key goes no further ----------------------------------------


def a_guarded_node(bridges=None):
    """The real engine and router, a recording radio, a guard, and helpers that note what they get."""
    node = RealNode(bridges or {})
    guard = LoginGuard()
    login_helper = LoginHelper(identity_manager=MagicMock(), packet_injector=AsyncMock())
    login_helper.guard = guard
    node.router.daemon.login_helper = login_helper
    node.adverts = AsyncMock()
    node.router.daemon.advert_helper = SimpleNamespace(process_advert_packet=node.adverts)
    return node, guard


def an_advert(identity, name="someone"):
    return heard(PacketBuilder.create_advert(identity, name))


def a_login_elsewhere(sender):
    """An anonymous request to a node that is not this one, passing through."""
    return heard(PacketBuilder.create_login_packet(_Dest(LocalIdentity()), sender, "x"))


@pytest.mark.asyncio
async def test_its_adverts_are_neither_handled_nor_relayed():
    companion = a_bridge()
    node, guard = a_guarded_node({COMPANION: companion})
    troll, neighbour = LocalIdentity(), LocalIdentity()
    guard.ban_everywhere(troll.get_public_key(), "trouble", "admin")

    await node.router._route_packet(an_advert(troll, "troll"))
    await node.settle(frames=0)  # nothing on the air
    node.adverts.assert_not_awaited()  # not a neighbour, not in the list of nodes heard
    companion.process_received_packet.assert_not_awaited()  # never a contact of a companion
    assert node.stored()[-1]["drop_reason"] == DropReason.SENDER_BANNED
    assert guard.node_status()["held"][0]["ignored"] == 1

    # A neighbour's advert goes on as before.
    await node.router._route_packet(an_advert(neighbour, "neighbour"))
    await node.settle(frames=1)
    node.adverts.assert_awaited_once()
    companion.process_received_packet.assert_awaited_once()


@pytest.mark.asyncio
async def test_its_requests_to_other_nodes_do_not_pass_through_this_one():
    node, guard = a_guarded_node()
    troll, traveller = LocalIdentity(), LocalIdentity()
    guard.ban_everywhere(troll.get_public_key(), "trouble", "admin")

    await node.router._route_packet(a_login_elsewhere(troll))
    await node.settle(frames=0)
    assert node.stored()[-1]["drop_reason"] == DropReason.SENDER_BANNED

    await node.router._route_packet(a_login_elsewhere(traveller))
    await node.settle(frames=1)  # someone else's is relayed, as before


@pytest.mark.asyncio
async def test_lifted_its_adverts_are_relayed_again():
    node, guard = a_guarded_node()
    troll = LocalIdentity()
    guard.ban_everywhere(troll.get_public_key(), "trouble", "admin")
    await node.router._route_packet(an_advert(troll))
    await node.settle(frames=0)

    assert guard.lift_everywhere(troll.get_public_key(), "admin") is True
    await node.router._route_packet(an_advert(troll, "later"))  # a new advert, not a copy
    await node.settle(frames=1)
    node.adverts.assert_awaited_once()


@pytest.mark.asyncio
async def test_what_the_node_sends_itself_is_never_taken_for_a_banned_key():
    node, guard = a_guarded_node()
    ours = LocalIdentity()
    guard.ban_everywhere(ours.get_public_key(), "a mistake", "admin")  # not through the API

    assert await node.router.inject_packet(PacketBuilder.create_advert(ours, "us")) is True
    await node.router._route_packet(node.router.queue.get_nowait())
    await node.settle(frames=1)  # our own advert still goes out


@pytest.mark.asyncio
async def test_a_packet_too_short_to_name_anyone_is_left_to_the_usual_rules():
    node, guard = a_guarded_node()
    guard.ban_everywhere(bytes(32), "zeros", "admin")
    advert = an_advert(LocalIdentity())
    advert.payload = advert.payload[:20]
    advert.payload_len = 20
    await node.router._route_packet(advert)  # must not raise
    assert node.stored()[-1]["drop_reason"] != DropReason.SENDER_BANNED


# -- the companions hosted here ----------------------------------------------------------


def a_plain_node():
    daemon = MagicMock()
    daemon.repeater_handler = AsyncMock(return_value=True)
    daemon.repeater_handler.record_packet_only = MagicMock()
    daemon.repeater_handler.local_hash_bytes = bytes.fromhex("0abcaf")
    daemon.repeater_handler.policy_engine = None
    for name in (
        "trace_helper",
        "discovery_helper",
        "advert_helper",
        "login_helper",
        "text_helper",
        "path_helper",
        "protocol_request_helper",
    ):
        setattr(daemon, name, None)
    daemon.dispatcher = MagicMock()
    daemon.dispatcher._register_ack_received = AsyncMock()
    daemon._on_raw_rx_for_companions = None
    return daemon


class TwoCompanions:
    """A companion elsewhere and one hosted here, each the other's contact, behind the router."""

    def __init__(self, asker_banned=False):
        self.asker_id, self.hosted_id = LocalIdentity(), LocalIdentity()
        while self.hosted_id.get_public_key()[0] == self.asker_id.get_public_key()[0]:
            self.hosted_id = LocalIdentity()
        asker_hash = self.asker_id.get_public_key()[0]
        hosted_hash = self.hosted_id.get_public_key()[0]
        daemon = a_plain_node()
        self.router = PacketRouter(daemon)

        def injector(origin):
            return functools.partial(self.router.inject_packet, origin_hash=f"0x{origin:02x}")

        self.asker = CompanionBridge(self.asker_id, injector(asker_hash), node_name="asker")
        self.hosted = RepeaterCompanionBridge(
            self.hosted_id, injector(hosted_hash), node_name="hosted"
        )
        # The node's bans, as the daemon hands them to a companion.
        self.counted = []
        banned = {self.asker_id.get_public_key()} if asker_banned else set()

        def key_banned(key, count=True):
            if key in banned and count:
                self.counted.append(key)
            return key in banned

        self.hosted.key_banned = key_banned
        self.hosted.modem_vitals = lambda: {"temperature_c": 41.5, "supply_mv": 4180}
        self.hosted.prefs.telemetry_mode_base = TELEM_MODE_ALLOW_ALL
        daemon.companion_bridges = {asker_hash: self.asker, hosted_hash: self.hosted}
        direct = dict(adv_type=1, out_path_len=0, out_path=b"")
        self.asker.add_update_contact(
            Contact(public_key=self.hosted_id.get_public_key(), name="hosted", **direct)
        )
        self.hosted.add_update_contact(
            Contact(public_key=self.asker_id.get_public_key(), name="asker", **direct)
        )
        self.received = []
        self.hosted.on_message_event(self.received.append)

    async def says(self, text):
        """The asker sends a message; back when the hosted companion has dealt with it."""
        await self.router.start()
        try:
            await self.asker.send_text_message(
                self.hosted_id.get_public_key(), text, wait_for_ack=False
            )
            # Dealt with: handed to the app, or counted against the ban. A loaded
            # machine (the Pi, under a full test run) takes its time.
            deadline = time.monotonic() + 10.0
            while not (self.received or self.counted):
                assert time.monotonic() < deadline, "the message never reached the companion"
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.2)  # and nothing more follows
        finally:
            await self.router.stop()

    async def asks_for_telemetry(self, timeout):
        await self.router.start()
        try:
            return await self.asker.send_telemetry_request(
                self.hosted_id.get_public_key(), timeout=timeout
            )
        finally:
            await self.router.stop()


def test_a_message_reaches_the_app_of_a_companion_hosted_here():
    pair = TwoCompanions()
    asyncio.run(pair.says("hello"))
    assert [event.text for event in pair.received] == ["hello"]
    assert pair.hosted.message_queue.count == 1


def test_a_banned_keys_message_does_not():
    pair = TwoCompanions(asker_banned=True)
    asyncio.run(pair.says("you will read this"))
    assert pair.received == []
    assert pair.hosted.message_queue.count == 0  # nothing waits for the app
    assert pair.counted == [pair.asker_id.get_public_key()]  # and the ban counted it


def test_a_banned_keys_request_for_telemetry_is_left_unanswered():
    assert asyncio.run(TwoCompanions().asks_for_telemetry(timeout=10.0)).get("success") is True

    pair = TwoCompanions(asker_banned=True)
    assert asyncio.run(pair.asks_for_telemetry(timeout=1.5)).get("success") is not True
    assert pair.counted == []  # looking a contact up is not a packet dropped


def test_a_banned_keys_advert_never_makes_it_a_contact():
    troll, neighbour = LocalIdentity(), LocalIdentity()
    hosted = RepeaterCompanionBridge(LocalIdentity(), AsyncMock(), node_name="hosted")
    hosted.key_banned = lambda key, count=True: key == troll.get_public_key()
    discovered = []
    hosted.on_node_discovered(discovered.append)

    async def hears():
        await hosted.process_received_packet(an_advert(troll, "troll"))
        await hosted.process_received_packet(an_advert(neighbour, "neighbour"))
        await asyncio.sleep(0.05)

    asyncio.run(hears())
    assert [contact.name for contact in discovered] == ["neighbour"]
    assert hosted.contacts.get_by_key(troll.get_public_key()) is None


def test_the_daemon_gives_every_companion_the_nodes_bans():
    from repeater.main import RepeaterDaemon

    daemon = RepeaterDaemon(
        {"repeater": {"node_name": "n", "identity_key": b"\x10" * 32}, "logging": {}, "radio": {}},
        radio=object(),
    )
    key = LocalIdentity().get_public_key()
    assert daemon._key_banned_everywhere(key) is False  # no guard yet: nobody is banned

    guard = LoginGuard()
    daemon.login_helper = SimpleNamespace(guard=guard)
    guard.ban_everywhere(key, "trouble", "admin")
    assert daemon._key_banned_everywhere(key, count=False) is True
    assert guard.node_status()["held"][0]["ignored"] == 0
    assert daemon._key_banned_everywhere(key) is True
    assert guard.node_status()["held"][0]["ignored"] == 1
