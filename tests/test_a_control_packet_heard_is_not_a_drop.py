"""A control packet that was heard and used is not shown as dropped (OpenCoreHop).

MeshCore never relays control packets: neighbour discovery lives among direct
neighbours. The router marked each one "do not retransmit" and the engine then
filed it under that reason, which the console shows as "Dropped", in red. On
3 December 2026 every answer to the hourly link check looked lost though it had
been heard and used. Never relayed is not dropped: it now carries the reason
kept for packets that stop here by nature.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from openhop_core.protocol import Packet
from openhop_core.protocol.constants import PH_TYPE_SHIFT, ROUTE_TYPE_DIRECT

from repeater.engine import DropReason
from repeater.packet_router import PacketRouter

CONTROL = 11


def a_node(discovery=None):
    daemon = MagicMock()
    daemon.repeater_handler = AsyncMock(return_value=True)
    daemon.repeater_handler.record_packet_only = MagicMock()
    daemon.repeater_handler.local_hash_bytes = bytes.fromhex("0abcaf")
    daemon.repeater_handler.policy_engine = None
    for name in (
        "trace_helper",
        "advert_helper",
        "login_helper",
        "text_helper",
        "path_helper",
        "protocol_request_helper",
    ):
        setattr(daemon, name, None)
    daemon.discovery_helper = discovery
    daemon.deliver_control_data = AsyncMock()
    daemon.companion_bridges = {}
    daemon.dispatcher = MagicMock()
    daemon.dispatcher._register_ack_received = AsyncMock()
    return daemon


def a_discovery_answer():
    packet = Packet()
    packet.header = (CONTROL << PH_TYPE_SHIFT) | ROUTE_TYPE_DIRECT
    packet.path = bytearray()
    packet.path_len = 0
    packet.payload = bytearray(b"\x92" + b"\x2c" + bytes(36))  # a neighbour's answer, 38 bytes
    packet.payload_len = len(packet.payload)
    return packet


def routed(daemon, packet):
    asyncio.run(PacketRouter(daemon)._route_packet(packet))
    return packet


def test_a_discovery_answer_is_kept_from_the_air_and_not_called_a_drop():
    discovery = MagicMock()
    discovery.control_handler = AsyncMock()
    packet = routed(a_node(discovery), a_discovery_answer())
    discovery.control_handler.assert_awaited_once()  # heard and used
    assert packet.is_marked_do_not_retransmit()  # and never relayed
    assert packet.drop_reason == DropReason.ZERO_HOP
    assert packet.drop_reason != DropReason.MARKED_DO_NOT_RETRANSMIT


def test_it_holds_with_discovery_turned_off_too():
    packet = routed(a_node(None), a_discovery_answer())
    assert packet.is_marked_do_not_retransmit()
    assert packet.drop_reason == DropReason.ZERO_HOP


def test_a_reason_already_given_is_left_alone():
    packet = a_discovery_answer()
    packet.drop_reason = "Duplicate"
    assert routed(a_node(None), packet).drop_reason == "Duplicate"


def test_the_reason_is_one_the_statistics_do_not_count_as_a_drop():
    # sqlite_handler and the console both leave these two out of the drops.
    assert DropReason.ZERO_HOP == "Zero-hop or last hop"
