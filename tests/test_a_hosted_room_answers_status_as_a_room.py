"""A room hosted by the node answers a status request in a room's layout (OpenCoreHop).

MeshCore's room server ends its status reply with the posts it stored and the
pushes it sent (ServerStats, 52 bytes); a repeater ends its own with its receive
airtime and receive errors (RepeaterStats, 56 bytes). The first 48 bytes are the
same. Until 3 December 2026 a room hosted here answered in the repeater's layout:
whoever read it as a room's found the node's receive airtime in place of the
post counters.
"""

import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from openhop_core.node.handlers.protocol_request import REQ_TYPE_GET_STATUS

from repeater.handler_helpers.protocol_request import ProtocolRequestHelper

ROOM, REPEATER = 0x30, 0x0A
SERVER_STATS = "<HHhhIIIIIIIIHhHHHH"
REPEATER_STATS = "<HHhhIIIIIIIIHhHHII"


def an_engine():
    return SimpleNamespace(
        start_time=0,
        rx_count=7,
        forwarded_count=3,
        sent_flood_count=1,
        sent_direct_count=2,
        recv_flood_count=4,
        recv_direct_count=5,
        direct_dup_count=6,
        flood_dup_count=8,
        airtime_stats=lambda: {"total_airtime_ms": 9000, "total_rx_airtime_ms": 123456000},
        get_crc_error_count=lambda: 11,
    )


def a_helper(counters=None) -> ProtocolRequestHelper:
    """A helper whose rooms are found the way the node finds them: by hash byte.

    ``counters(room_hash)`` gives (posts stored, pushes sent) or None for no room there.
    """

    def room_for(room_hash):
        counts = counters(room_hash) if counters else None
        if counts is None:
            return None
        return SimpleNamespace(num_posted=counts[0], num_post_pushes=counts[1])

    return ProtocolRequestHelper(
        identity_manager=MagicMock(),
        packet_injector=AsyncMock(),
        engine=an_engine(),
        room_server_lookup=room_for,
    )


def status_of(helper, hash_byte, kind) -> bytes:
    return helper._handle_get_status(None, 0, b"", hash_byte=hash_byte, room=kind == "room_server")


def test_a_room_answers_52_bytes_ending_with_its_posts_and_pushes():
    helper = a_helper(lambda room_hash: (12, 34) if room_hash == ROOM else None)
    reply = status_of(helper, ROOM, "room_server")
    assert len(reply) == struct.calcsize(SERVER_STATS) == 52
    fields = struct.unpack(SERVER_STATS, reply)
    assert fields[-2:] == (12, 34)
    # What it shares with a repeater is the same, byte for byte.
    assert reply[:48] == status_of(helper, REPEATER, "repeater")[:48]


def test_the_repeater_still_answers_its_own_56_bytes():
    helper = a_helper(lambda room_hash: (12, 34))
    reply = status_of(helper, REPEATER, "repeater")
    assert len(reply) == struct.calcsize(REPEATER_STATS) == 56
    assert struct.unpack(REPEATER_STATS, reply)[-2:] == (123456, 11)


def test_the_receive_airtime_never_shows_where_a_rooms_counters_belong():
    reply = status_of(a_helper(lambda room_hash: (0, 0)), ROOM, "room_server")
    assert struct.unpack(SERVER_STATS, reply)[-2:] == (0, 0)


def test_counters_are_kept_to_what_the_field_can_hold():
    reply = status_of(a_helper(lambda room_hash: (70000, 65536)), ROOM, "room_server")
    assert struct.unpack(SERVER_STATS, reply)[-2:] == (70000 & 0xFFFF, 0)


def test_a_room_with_no_counters_to_hand_answers_zeros_not_an_error():
    def broken(room_hash):
        raise RuntimeError("room being swapped")

    for counters in (None, lambda room_hash: None, broken):
        reply = status_of(a_helper(counters), ROOM, "room_server")
        assert len(reply) == 52 and struct.unpack(SERVER_STATS, reply)[-2:] == (0, 0)


def test_registering_a_room_gives_it_the_rooms_handler_and_a_repeater_the_repeaters():
    captured = {}

    class Handler:
        def __init__(self, **kwargs):
            captured[kwargs["local_identity"].name] = kwargs["request_handlers"]

    import repeater.handler_helpers.protocol_request as module

    helper = a_helper(lambda room_hash: (5, 6))
    original = module.ProtocolRequestHandler
    module.ProtocolRequestHandler = Handler
    try:
        for name, first, kind in (("room", ROOM, "room_server"), ("rpt", REPEATER, "repeater")):
            identity = SimpleNamespace(
                name=name, get_public_key=lambda first=first: bytes([first]) * 32
            )
            helper.acl_dict[first] = MagicMock()
            helper.register_identity(name, identity, kind)
    finally:
        module.ProtocolRequestHandler = original
    assert len(captured["room"][REQ_TYPE_GET_STATUS](None, 0, b"")) == 52
    assert len(captured["rpt"][REQ_TYPE_GET_STATUS](None, 0, b"")) == 56


# -- the counters themselves, kept by the room as the firmware keeps them ------------

import pytest  # noqa: E402
from unittest.mock import patch  # noqa: E402

from tests.test_handler_helpers_room_server import (  # noqa: E402
    _FakeClient,
    _FakeDB,
    _make_room_server,
)

POST = {"author_pubkey": (b"F" * 32).hex(), "message_text": "payload", "post_timestamp": 1234.5}


async def pushed(room, client):
    packet = SimpleNamespace(path=bytearray(), path_len=0)
    with (
        patch(
            "repeater.handler_helpers.room_server.CryptoUtils.sha256",
            return_value=b"\x01\x02\x03\x04abcd",
        ),
        patch(
            "repeater.handler_helpers.room_server.PacketBuilder.create_datagram",
            return_value=packet,
        ),
    ):
        return await room.push_post_to_client(client, dict(POST))


def a_room(db=None, injector=None):
    room = _make_room_server(db=db, injector=injector)
    room.global_limiter = SimpleNamespace(acquire=AsyncMock(), release=MagicMock())
    room._handle_ack_received = AsyncMock()
    room._handle_ack_timeout = AsyncMock()
    return room


@pytest.mark.asyncio
async def test_a_room_starts_at_zero_and_counts_each_post_it_stores():
    room = a_room()
    assert (room.num_posted, room.num_post_pushes) == (0, 0)
    assert await room.add_post(b"A" * 32, "one", sender_timestamp=1) is True
    assert await room.add_post(b"B" * 32, "two", sender_timestamp=2) is True
    assert (room.num_posted, room.num_post_pushes) == (2, 0)


@pytest.mark.asyncio
async def test_a_post_that_was_not_stored_is_not_counted():
    db = _FakeDB()
    db.insert_room_message.return_value = 0
    room = a_room(db=db)
    assert await room.add_post(b"A" * 32, "lost", sender_timestamp=1) is False
    assert room.num_posted == 0


@pytest.mark.asyncio
async def test_a_push_is_counted_once_sent_acknowledged_or_not():
    # The firmware counts a push when it hands it to the radio, not when it is acknowledged.
    for acknowledged in (True, False):
        room = a_room(injector=AsyncMock(return_value=acknowledged))
        assert await pushed(room, _FakeClient(b"E" * 32)) is acknowledged
        assert room.num_post_pushes == 1


@pytest.mark.asyncio
async def test_a_push_the_radio_fails_to_send_is_counted_all_the_same():
    # Handed to the radio, which fails: counted, as the firmware counts a push when
    # it hands it over (openHop's reading, taken with the MeshCore 1.19 status).
    room = a_room(injector=AsyncMock(side_effect=RuntimeError("radio away")))
    assert await pushed(room, _FakeClient(b"E" * 32)) is False
    assert room.num_post_pushes == 1
