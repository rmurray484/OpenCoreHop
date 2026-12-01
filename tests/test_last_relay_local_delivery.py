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
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_DIRECT, US, hash_size=3), US) is not None
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_DIRECT, b"\x0a\xbc\x00", hash_size=3), US) is None


def test_other_cases_are_left_to_the_ordinary_handling():
    # No hop left: the plain local delivery. Another relay first, or after us: not ours yet.
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_DIRECT, b""), US) is None
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_DIRECT, b"\x91"), US) is None
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_DIRECT, b"\x0a\x91"), US) is None
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_FLOOD, US[:1]), US) is None
    assert _as_delivered_by_our_own_relay(FakePacket(ROUTE_TYPE_DIRECT, US[:1]), None) is None
