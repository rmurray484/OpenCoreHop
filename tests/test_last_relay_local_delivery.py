"""A direct packet whose last relay is this repeater reaches an identity hosted here (OpenCoreHop)."""

from openhop_core.protocol.constants import PH_ROUTE_MASK, ROUTE_TYPE_DIRECT, ROUTE_TYPE_FLOOD
from openhop_core.protocol.packet_utils import PathUtils

from repeater.packet_router import _as_delivered_by_our_own_relay

US = bytes.fromhex("0abcaf")


class FakePacket:
    def __init__(self, route, path, hash_size=1):
        self.header = route & PH_ROUTE_MASK
        self.path = bytearray(path)
        self._hash_size = hash_size
        self.path_len = PathUtils.encode_path_len(hash_size, len(path) // hash_size)
        self.payload = b"\xbf\x8e" + b"x" * 16

    def get_path_hash_size(self):
        return self._hash_size


def test_our_hash_as_the_only_hop_left_arrives_with_the_path_consumed():
    packet = FakePacket(ROUTE_TYPE_DIRECT, US[:1])
    arrived = _as_delivered_by_our_own_relay(packet, US)
    assert arrived is not None and arrived is not packet
    assert bytes(arrived.path) == b"" and arrived.payload == packet.payload
    assert arrived.path_len == PathUtils.encode_path_len(1, 0)
    assert bytes(packet.path) == US[:1]  # the received packet is left as it came


def test_the_hash_size_of_the_packet_is_respected():
    assert (
        _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_DIRECT, US, hash_size=3), US)
        is not None
    )
    assert (
        _as_delivered_by_our_own_relay(
            FakePacket(ROUTE_TYPE_DIRECT, b"\x0a\xbc\x00", hash_size=3), US
        )
        is None
    )


def test_other_cases_are_left_to_the_ordinary_handling():
    # No hop left: the plain local delivery. Another relay first, or after us: not ours yet.
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_DIRECT, b""), US) is None
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_DIRECT, b"\x91"), US) is None
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_DIRECT, b"\x0a\x91"), US) is None
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_FLOOD, US[:1]), US) is None
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_DIRECT, US[:1]), None) is None


# --- In the router: the packet really reaches the identity hosted here ----------------------
#
# On 2 December 2026 a message between two companions hosted on the same node took three
# attempts and 25 seconds: the sender still held the path "through repeater 0ABCAF", learnt
# when that identity ran on a separate device. The helper above was right, but the router
# never reached it for a packet with a hop left. These tests go through the router.

import asyncio  # noqa: E402
from contextlib import nullcontext  # noqa: E402
from unittest.mock import AsyncMock, MagicMock  # noqa: E402

from openhop_core.node.handlers.protocol_request import ProtocolRequestHandler  # noqa: E402
from openhop_core.node.handlers.result import HandlerResult  # noqa: E402
from openhop_core.node.handlers.text import TextMessageHandler  # noqa: E402
from openhop_core.protocol import Packet  # noqa: E402
from openhop_core.protocol.constants import PH_TYPE_SHIFT  # noqa: E402

from repeater.packet_router import PacketRouter  # noqa: E402


def a_node(bridges=None, **helpers):
    daemon = MagicMock()
    daemon.repeater_handler = AsyncMock(return_value=True)  # the forwarding engine
    # The engine's own memory of first copies (openHop): every packet here is a first one.
    daemon.repeater_handler.claim_packet = MagicMock(
        side_effect=lambda pkt: nullcontext(pkt.calculate_packet_hash().hex())
    )
    daemon.repeater_handler.mark_seen = MagicMock()
    daemon.repeater_handler.record_packet_only = MagicMock()
    daemon.repeater_handler.local_hash_bytes = US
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
        setattr(daemon, name, helpers.get(name))
    daemon.companion_bridges = bridges or {}
    daemon.dispatcher = MagicMock()
    daemon.dispatcher._register_ack_received = AsyncMock()
    return daemon


def a_bridge(result):
    bridge = MagicMock()
    bridge.process_received_packet = AsyncMock(return_value=result)
    return bridge


def a_direct_packet(path, hash_size=1, dest=0xBF, src=0x37, payload_type=None):
    packet = Packet()
    kind = TextMessageHandler.payload_type() if payload_type is None else payload_type
    packet.header = (kind << PH_TYPE_SHIFT) | ROUTE_TYPE_DIRECT
    packet.path = bytearray(path)
    packet.path_len = PathUtils.encode_path_len(hash_size, len(path) // hash_size)
    packet.payload = bytearray(bytes([dest, src]) + b"x" * 18)
    packet.payload_len = len(packet.payload)
    return packet


def route(daemon, packet):
    asyncio.run(PacketRouter(daemon)._route_packet(packet))


def test_a_message_heard_on_a_radio_reaches_the_companion_hosted_here_and_is_not_relayed():
    companion = a_bridge(HandlerResult.consumed())
    daemon = a_node({0xBF: companion})
    packet = a_direct_packet(US[:1])
    route(daemon, packet)
    companion.process_received_packet.assert_awaited_once()
    arrived = companion.process_received_packet.await_args.args[0]
    assert bytes(arrived.path) == b"" and bytes(arrived.payload) == bytes(packet.payload)
    assert bytes(packet.path) == US[:1]  # the packet itself is left as it came
    daemon.repeater_handler.assert_not_awaited()  # it has arrived: nothing is left to relay
    daemon.repeater_handler.record_packet_only.assert_called_once()


def test_three_byte_hashes_are_handled_the_same_way():
    companion = a_bridge(HandlerResult.consumed())
    daemon = a_node({0xBF: companion})
    route(daemon, a_direct_packet(US, hash_size=3))
    assert bytes(companion.process_received_packet.await_args.args[0].path) == b""
    daemon.repeater_handler.assert_not_awaited()


def test_a_remote_node_that_only_shares_the_hash_still_gets_its_packet_relayed():
    companion = a_bridge(HandlerResult.not_for_us())  # same one-byte hash, another key
    daemon = a_node({0xBF: companion})
    packet = a_direct_packet(US[:1])
    route(daemon, packet)
    companion.process_received_packet.assert_awaited_once()
    daemon.repeater_handler.assert_awaited_once()
    assert daemon.repeater_handler.await_args.args[0] is packet and bytes(packet.path) == US[:1]


def test_another_relay_or_a_destination_that_is_not_ours_changes_nothing():
    for path, hosted in ((b"\x91", 0xBF), (US[:1] + b"\x91", 0xBF), (US[:1], 0x44)):
        companion = a_bridge(HandlerResult.consumed())
        text_helper = MagicMock()
        text_helper.handlers = {}
        text_helper.process_text_packet = AsyncMock(return_value=True)
        daemon = a_node({hosted: companion}, text_helper=text_helper)
        route(daemon, a_direct_packet(path))
        companion.process_received_packet.assert_not_awaited()
        text_helper.process_text_packet.assert_not_awaited()
        daemon.repeater_handler.assert_awaited_once()


def test_a_message_from_one_companion_hosted_here_to_another_arrives_at_the_first_attempt():
    sender, receiver = a_bridge(HandlerResult.consumed()), a_bridge(HandlerResult.consumed())
    daemon = a_node({0x37: sender, 0xBF: receiver})
    packet = a_direct_packet(US, hash_size=3)  # "through repeater 0ABCAF", which is this very node
    packet._injected_for_tx = True  # already transmitted by its sender, as it was
    packet._injected_origin_hash = "0x37"  # the text form the node tags a companion's packets with
    route(daemon, packet)
    receiver.process_received_packet.assert_awaited_once()
    assert bytes(receiver.process_received_packet.await_args.args[0].path) == b""
    sender.process_received_packet.assert_not_awaited()  # a node never hears its own transmission
    daemon.repeater_handler.assert_not_awaited()  # and it is not sent a second time


def test_a_room_hosted_here_is_offered_the_packet_as_well():
    text_helper = MagicMock()
    text_helper.handlers = {0xBF: MagicMock()}
    text_helper.process_text_packet = AsyncMock(return_value=True)
    daemon = a_node(text_helper=text_helper)
    route(daemon, a_direct_packet(US[:1]))
    text_helper.process_text_packet.assert_awaited_once()
    assert bytes(text_helper.process_text_packet.await_args.args[0].path) == b""
    daemon.repeater_handler.assert_not_awaited()


def test_a_request_follows_the_same_rule():
    companion = a_bridge(HandlerResult.consumed())
    daemon = a_node({0xBF: companion})
    route(daemon, a_direct_packet(US[:1], payload_type=ProtocolRequestHandler.payload_type()))
    assert bytes(companion.process_received_packet.await_args.args[0].path) == b""
    daemon.repeater_handler.assert_not_awaited()


def test_two_real_companions_of_the_same_node_with_the_old_path_talk_at_the_first_attempt():
    """Real keys and real encryption, through the router, as on the node of 2 December 2026."""
    import functools

    from openhop_core.companion import CompanionBridge, Contact
    from openhop_core.protocol import LocalIdentity

    async def scenario():
        sender_id, receiver_id = LocalIdentity(), LocalIdentity()
        while receiver_id.get_public_key()[0] == sender_id.get_public_key()[0]:
            receiver_id = LocalIdentity()
        sender_hash, receiver_hash = sender_id.get_public_key()[0], receiver_id.get_public_key()[0]
        daemon = a_node()
        daemon._on_raw_rx_for_companions = None
        router = PacketRouter(daemon)

        def injector(origin):
            return functools.partial(router.inject_packet, origin_hash=f"0x{origin:02x}")

        sender = CompanionBridge(sender_id, injector(sender_hash), node_name="sender")
        receiver = CompanionBridge(receiver_id, injector(receiver_hash), node_name="receiver")
        daemon.companion_bridges = {sender_hash: sender, receiver_hash: receiver}
        # Each holds the path learnt while the repeater was a separate device: one hop, through it.
        old_path = dict(adv_type=1, out_path_len=1, out_path=US[:1])
        sender.add_update_contact(
            Contact(public_key=receiver_id.get_public_key(), name="receiver", **old_path)
        )
        receiver.add_update_contact(
            Contact(public_key=sender_id.get_public_key(), name="sender", **old_path)
        )
        confirmed = []
        sender.on_send_confirmed(lambda *args: confirmed.append(args))

        await router.start()
        try:
            sent = await sender.send_text_message(
                receiver_id.get_public_key(), "hello", wait_for_ack=False
            )
            assert sent.success and not sent.is_flood
            message = None
            for _ in range(150):
                await asyncio.sleep(0.02)
                message = message or receiver.sync_next_message()
                if message and confirmed:
                    break
        finally:
            await router.stop()
        assert message is not None and message.text == "hello"  # arrived, at the first attempt
        assert confirmed  # and its sender was told so
        on_air = [call.args[0] for call in daemon.repeater_handler.await_args_list]
        assert bytes(on_air[0].path) == US[:1]  # what went on the air is left as the sender made it
        assert all(
            call.kwargs.get("local_transmission")
            for call in daemon.repeater_handler.await_args_list
        )

    asyncio.run(scenario())
