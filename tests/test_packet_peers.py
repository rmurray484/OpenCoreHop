"""The whole keys of a packet's ends, found with this node's own private keys.

The case behind it, seen on a node on 2026-12-05: a companion and a repeater whose keys both
start with the same two bytes, so a packet naming that first byte could be either. A packet sent
to or from an identity hosted here opens only with the real peer's key.

A channel packet is named after its channel, and a channel text after its sender, when a
companion hosted here has the channel's key; the message itself is never kept.
"""

import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from openhop_core.protocol.crypto import CryptoUtils
from openhop_core.protocol.identity import Identity, LocalIdentity
from openhop_core.protocol.utils import derive_channel_hash, normalize_channel_secret

from repeater.data_acquisition.storage_collector import StorageCollector, without_local_only_fields
from repeater.engine import RepeaterHandler
from repeater.main import RepeaterDaemon
from repeater.packet_peers import LOCAL_FIELDS, NO_CHANNEL, NO_ENDS, PacketPeerResolver

REQUEST, RESPONSE, TEXT, ADVERT, ANON_REQ, PATH = 0x00, 0x01, 0x02, 0x04, 0x07, 0x08
CHANNEL_TEXT, CHANNEL_DATA = 0x05, 0x06


def _identity(label: str) -> LocalIdentity:
    return LocalIdentity(seed=hashlib.sha256(label.encode()).digest())


def _sharing_a_first_byte(count: int):
    """``count`` identities whose public keys start with the same byte (found by search)."""
    by_byte = {}
    i = 0
    while True:
        identity = _identity(f"peer-{i}")
        group = by_byte.setdefault(identity.get_public_key()[0], [])
        group.append(identity)
        if len(group) == count:
            return group
        i += 1


def _secret(sender: LocalIdentity, recipient_public: bytes) -> bytes:
    return Identity(recipient_public).calc_shared_secret(sender.get_private_key())


def _datagram(
    sender: LocalIdentity, recipient_public: bytes, plaintext=b"hello there....!"
) -> bytes:
    secret = _secret(sender, recipient_public)
    sealed = CryptoUtils.encrypt_then_mac(secret[:16], secret, plaintext)
    return bytes([recipient_public[0], sender.get_public_key()[0]]) + sealed


def _anon_req(sender: LocalIdentity, recipient_public: bytes) -> bytes:
    secret = _secret(sender, recipient_public)
    sealed = CryptoUtils.encrypt_then_mac(secret[:16], secret, b"\x01\x02\x03\x04password")
    return bytes([recipient_public[0]]) + sender.get_public_key() + sealed


def _hex(identity) -> str:
    return identity.get_public_key().hex().upper()


def _resolver(local, known):
    return PacketPeerResolver(
        local_identities=lambda: local,
        known_keys=lambda: [k.get_public_key().hex() for k in known],
    )


# The node: a companion hosted here, and two remote nodes sharing a first byte.
HOSTED = _identity("hosted companion")
REMOTE_A, REMOTE_B = _sharing_a_first_byte(2)


def test_a_packet_for_us_is_named_after_the_peer_whose_key_opens_it():
    resolver = _resolver([HOSTED], [REMOTE_A, REMOTE_B])
    for sender in (REMOTE_A, REMOTE_B):
        payload = _datagram(sender, HOSTED.get_public_key())
        assert resolver.resolve(RESPONSE, payload) == (_hex(sender), _hex(HOSTED))


def test_a_packet_sent_from_here_is_named_after_its_real_recipient():
    resolver = _resolver([HOSTED], [REMOTE_A, REMOTE_B])
    for recipient in (REMOTE_A, REMOTE_B):
        for kind in (REQUEST, TEXT, PATH):
            payload = _datagram(HOSTED, recipient.get_public_key())
            assert resolver.resolve(kind, payload) == (_hex(HOSTED), _hex(recipient))


def test_a_packet_between_two_other_nodes_is_left_unnamed():
    resolver = _resolver([HOSTED], [REMOTE_A, REMOTE_B])
    payload = _datagram(REMOTE_A, REMOTE_B.get_public_key())
    assert resolver.resolve(TEXT, payload) == NO_ENDS


def test_a_packet_from_a_node_never_heard_is_left_unnamed():
    stranger = _identity("never advertised")
    resolver = _resolver([HOSTED], [REMOTE_A])
    payload = _datagram(stranger, HOSTED.get_public_key())
    assert resolver.resolve(TEXT, payload) == NO_ENDS


def test_a_login_names_its_sender_and_which_local_identity_it_was_for():
    room = _identity("hosted room")
    resolver = _resolver([HOSTED, room], [REMOTE_A, REMOTE_B])
    payload = _anon_req(REMOTE_B, room.get_public_key())
    assert resolver.resolve(ANON_REQ, payload) == (_hex(REMOTE_B), _hex(room))


def test_a_login_sent_from_here_names_the_remote_node_it_was_for():
    resolver = _resolver([HOSTED], [REMOTE_A, REMOTE_B])
    payload = _anon_req(HOSTED, REMOTE_A.get_public_key())
    assert resolver.resolve(ANON_REQ, payload) == (_hex(HOSTED), _hex(REMOTE_A))


def test_a_login_between_other_nodes_names_its_sender_only():
    resolver = _resolver([HOSTED], [REMOTE_A, REMOTE_B])
    payload = _anon_req(REMOTE_A, REMOTE_B.get_public_key())
    assert resolver.resolve(ANON_REQ, payload) == (_hex(REMOTE_A), None)


def test_an_advert_names_its_sender_from_the_key_it_carries():
    resolver = _resolver([], [])
    payload = REMOTE_A.get_public_key() + b"\x00" * 70
    assert resolver.resolve(ADVERT, payload) == (_hex(REMOTE_A), None)


def test_an_identity_whose_key_stays_in_a_modem_is_skipped():
    modem_held = MagicMock()
    modem_held.get_public_key.return_value = REMOTE_B.get_public_key()
    modem_held.get_private_key.side_effect = RuntimeError("the key stays in the modem")
    resolver = _resolver([modem_held, HOSTED], [REMOTE_A])
    payload = _datagram(REMOTE_A, HOSTED.get_public_key())
    assert resolver.resolve(TEXT, payload) == (_hex(REMOTE_A), _hex(HOSTED))


def test_stored_packets_are_read_from_hex_and_bad_input_names_nothing():
    resolver = _resolver([HOSTED], [REMOTE_A, REMOTE_B])
    payload = _datagram(REMOTE_B, HOSTED.get_public_key())
    assert resolver.resolve_hex(RESPONSE, payload.hex()) == (_hex(REMOTE_B), _hex(HOSTED))
    assert resolver.resolve_hex(RESPONSE, "not hex") == NO_ENDS
    assert resolver.resolve_hex(None, payload.hex()) == NO_ENDS
    assert resolver.resolve(RESPONSE, b"\x01") == NO_ENDS
    assert resolver.resolve(0x05, payload) == NO_ENDS


def test_what_it_knows_is_read_again_only_after_a_while():
    calls = []

    def known():
        calls.append(1)
        return [REMOTE_A.get_public_key()]

    resolver = PacketPeerResolver(
        local_identities=lambda: [HOSTED], known_keys=known, refresh_seconds=60
    )
    payload = _datagram(REMOTE_A, HOSTED.get_public_key())
    for _ in range(5):
        assert resolver.resolve(TEXT, payload) == (_hex(REMOTE_A), _hex(HOSTED))
    assert len(calls) == 1


def test_the_engine_never_fails_a_record_over_it():
    nothing = dict.fromkeys(LOCAL_FIELDS)
    broken = MagicMock()
    broken.describe.side_effect = RuntimeError("boom")
    handler = SimpleNamespace(packet_peers=broken)
    assert RepeaterHandler._packet_peer_fields(handler, TEXT, b"\x01\x02\x03\x04") == nothing
    assert (
        RepeaterHandler._packet_peer_fields(SimpleNamespace(packet_peers=None), TEXT, b"\x01")
        == nothing
    )


def test_the_engine_records_what_the_resolver_found():
    resolver = _resolver([HOSTED], [REMOTE_A])
    handler = SimpleNamespace(packet_peers=resolver)
    payload = _datagram(REMOTE_A, HOSTED.get_public_key())
    fields = RepeaterHandler._packet_peer_fields(handler, TEXT, payload)
    assert fields == {
        "src_key": _hex(REMOTE_A),
        "dst_key": _hex(HOSTED),
        "channel_name": None,
        "sender_name": None,
    }


# Channels.
def _channel(name: str, secret: bytes):
    return SimpleNamespace(name=name, secret=normalize_channel_secret(secret))


def _sharing_a_hash_byte(count: int):
    """``count`` channels whose keys hash to the same first byte (found by search)."""
    by_byte = {}
    i = 0
    while True:
        secret = hashlib.sha256(f"channel-{i}".encode()).digest()[:16]
        group = by_byte.setdefault(derive_channel_hash(normalize_channel_secret(secret)), [])
        group.append(_channel(f"#channel-{i}", secret))
        if len(group) == count:
            return group
        i += 1


def _channel_packet(channel, text: bytes, flags: int = 0) -> bytes:
    key = normalize_channel_secret(channel.secret)
    plaintext = (1796500000).to_bytes(4, "little") + bytes([flags]) + text
    return bytes([derive_channel_hash(key)]) + CryptoUtils.encrypt_then_mac(
        key[:16], key, plaintext
    )


PUBLIC = _channel("Public", bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72"))


def _channel_resolver(*channels):
    return PacketPeerResolver(
        local_identities=lambda: [], known_keys=lambda: [], channels=lambda: list(channels)
    )


def test_a_channel_text_names_its_channel_and_sender_but_keeps_no_message():
    resolver = _channel_resolver(PUBLIC)
    payload = _channel_packet(PUBLIC, b"Hiker-1: meet at the tower at noon")
    assert resolver.channel(CHANNEL_TEXT, payload) == ("Public", "Hiker-1")
    found = resolver.describe(CHANNEL_TEXT, payload)
    assert found == {
        "src_key": None,
        "dst_key": None,
        "channel_name": "Public",
        "sender_name": "Hiker-1",
    }
    assert not any("tower" in str(value) for value in found.values())


def test_the_channel_whose_key_opens_the_packet_is_the_one_named():
    first, second = _sharing_a_hash_byte(2)
    resolver = _channel_resolver(first, second)
    for channel in (first, second):
        payload = _channel_packet(channel, b"Someone: hello")
        assert resolver.channel(CHANNEL_TEXT, payload) == (channel.name, "Someone")


def test_a_channel_no_hosted_companion_has_is_left_unnamed():
    other = _channel("#private", b"\x42" * 16)
    resolver = _channel_resolver(PUBLIC)
    assert resolver.channel(CHANNEL_TEXT, _channel_packet(other, b"Someone: hello")) == NO_CHANNEL
    assert (
        _channel_resolver().channel(CHANNEL_TEXT, _channel_packet(PUBLIC, b"Someone: hello"))
        == NO_CHANNEL
    )


def test_channel_data_and_unusual_texts_name_the_channel_only():
    resolver = _channel_resolver(PUBLIC)
    assert resolver.channel(CHANNEL_DATA, _channel_packet(PUBLIC, b"\x01\x00\x03abc")) == (
        "Public",
        None,
    )
    assert resolver.channel(CHANNEL_TEXT, _channel_packet(PUBLIC, b"no sender here")) == (
        "Public",
        None,
    )
    assert resolver.channel(CHANNEL_TEXT, _channel_packet(PUBLIC, b"Name: signed", flags=0x08)) == (
        "Public",
        None,
    )
    assert resolver.channel(TEXT, _channel_packet(PUBLIC, b"Name: hi")) == NO_CHANNEL
    assert resolver.channel(CHANNEL_TEXT, b"\x01\x02") == NO_CHANNEL


def test_channels_are_read_in_any_usual_shape_and_bad_ones_skipped():
    resolver = PacketPeerResolver(
        local_identities=lambda: [],
        known_keys=lambda: [],
        channels=lambda: [
            ("Public", PUBLIC.secret.hex()),  # a pair, the key as hex
            SimpleNamespace(name="empty", secret=b""),
            SimpleNamespace(name="broken", secret="not hex"),
            None,
        ],
    )
    payload = _channel_packet(PUBLIC, b"Someone: hello")
    assert resolver.channel(CHANNEL_TEXT, payload) == ("Public", "Someone")
    assert resolver.describe_hex(CHANNEL_TEXT, payload.hex())["sender_name"] == "Someone"
    assert resolver.describe_hex(CHANNEL_TEXT, "zz") == dict.fromkeys(LOCAL_FIELDS)


def test_the_daemon_offers_the_channels_of_every_hosted_companion():
    store = MagicMock()
    store.max_channels = 3
    store.get.side_effect = lambda idx: {0: PUBLIC, 2: _channel("#yyy", b"\x07" * 16)}.get(idx)
    daemon = SimpleNamespace(
        companion_bridges={1: SimpleNamespace(channels=store), 2: SimpleNamespace()}
    )
    assert [c.name for c in RepeaterDaemon._known_channels(daemon)] == ["Public", "#yyy"]


# What it finds stays on this node.
def _collector(tmp_path) -> StorageCollector:
    config = {"storage": {"storage_dir": str(tmp_path)}, "repeater": {"node_name": "test-node"}}
    with (
        patch("repeater.data_acquisition.storage_collector.SQLiteHandler"),
        patch("repeater.data_acquisition.storage_collector.RRDToolHandler"),
        patch("repeater.data_acquisition.hardware_stats.HardwareStatsCollector"),
    ):
        collector = StorageCollector(config=config)
    collector._stats_stop_event.set()
    if collector._stats_thread is not None:
        collector._stats_thread.join(timeout=1)
    collector.mqtt_handler = MagicMock()
    collector.mqtt_handler.public_key = "AB" * 32
    collector._publish_to_glass = MagicMock()
    collector._publish_packet_to_mqtt = MagicMock()
    collector.websocket_broadcast_packet = MagicMock()
    collector.websocket_available = True
    return collector


def test_the_keys_reach_this_nodes_screen_but_nothing_published(tmp_path):
    collector = _collector(tmp_path)
    record = {
        "type": RESPONSE,
        "rssi": -98,
        "snr": 10.0,
        "src_hash": "58",
        "src_key": "58" * 32,
        "dst_key": "BF" * 32,
        "channel_name": "Public",
        "sender_name": "Someone",
    }

    collector._publish_packet_sync(record, skip_mqtt=False)

    glass_record = collector._publish_to_glass.call_args.args[0]
    mqtt_record = collector._publish_packet_to_mqtt.call_args.args[0]
    screen_record = collector.websocket_broadcast_packet.call_args.args[0]
    for published in (glass_record, mqtt_record):
        assert not set(LOCAL_FIELDS) & set(published)
        assert published["src_hash"] == "58"
    assert screen_record["src_key"] == "58" * 32
    assert screen_record["sender_name"] == "Someone"
    assert record["dst_key"] == "BF" * 32  # the caller's record is left as it was


def test_a_record_without_keys_is_passed_on_as_is():
    record = {"type": TEXT}
    assert without_local_only_fields(record) is record
