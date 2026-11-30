"""Message sizes at the limits, in bytes, with accents and emojis.

MeshCore counts UTF-8 bytes, not characters: "é" is 2 bytes and "🚁" is 4.
These tests pin what happens at each limit for a private message, a channel
message and a room post, and separate two things that are easy to confuse:

- the *message*, which must always reach the companion client whole;
- its entry in the *RX log* (PUSH_CODE_LOG_RX_DATA), which firmware and this
  server both skip when the radio packet is longer than MAX_FRAME_SIZE - 3.
"""

import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from openhop_core import LocalIdentity
from openhop_core.companion.constants import (
    CMD_SEND_TXT_MSG,
    MAX_FRAME_SIZE,
    PUSH_CODE_LOG_RX_DATA,
    RESP_CODE_CHANNEL_MSG_RECV_V3,
    RESP_CODE_CONTACT_MSG_RECV_V3,
)
from openhop_core.companion.models import QueuedMessage
from openhop_core.protocol.constants import MAX_TEXT_LEN
from openhop_core.protocol.packet_builder import PacketBuilder

from repeater.companion.frame_server import CompanionFrameServer
from repeater.handler_helpers.room_server import MAX_POST_TEXT_LEN

TXT_TYPE_SIGNED_PLAIN = 2
SENDER = "VA2EFM"
CHANNELS = [{"name": "essai", "secret": "00112233445566778899aabbccddeeff"}]


def _text(n_bytes: int) -> str:
    """A French text with accents and emojis that is exactly ``n_bytes`` long."""
    base = "Été à Cap-Chat 🚁, vérifié près du phare ⛑️ ! " * 8
    text = base.encode("utf-8")[:n_bytes].decode("utf-8", errors="ignore")
    return text + "a" * (n_bytes - len(text.encode("utf-8")))


def _server():
    server = CompanionFrameServer(bridge=MagicMock(), companion_hash="ab", port=0)
    server._write_queue = asyncio.Queue()
    server._app_target_ver = 3
    return server


def _frames(server):
    frames = []
    while not server._write_queue.empty():
        frames.append(server._write_queue.get_nowait()[3:])
    return frames


def _contact():
    return SimpleNamespace(public_key=LocalIdentity().get_public_key().hex(), out_path=[])


def test_the_helper_counts_bytes_not_characters():
    text = _text(160)
    assert len(text.encode("utf-8")) == 160
    assert len(text) < 160
    assert "🚁" in text and "É" in text


# -- the message itself always arrives whole --------------------------------


@pytest.mark.parametrize("n_bytes", [1, 100, 155, 156, MAX_TEXT_LEN])
def test_a_private_message_is_delivered_whole(n_bytes):
    text = _text(n_bytes)
    frame = _server()._build_message_frame(QueuedMessage(sender_key=bytes(32), text=text))
    assert frame[0] == RESP_CODE_CONTACT_MSG_RECV_V3
    assert len(frame) <= MAX_FRAME_SIZE
    assert frame[16:].decode("utf-8") == text


def test_the_longest_private_message_fills_the_frame_exactly():
    frame = _server()._build_message_frame(
        QueuedMessage(sender_key=bytes(32), text=_text(MAX_TEXT_LEN))
    )
    # 176 bytes: with the 172-byte frame of firmware before March 2026 the last
    # four bytes of a 160-byte message did not fit.
    assert len(frame) == MAX_FRAME_SIZE == 176


@pytest.mark.parametrize("n_bytes", [1, 100, MAX_POST_TEXT_LEN])
def test_a_room_post_is_delivered_whole(n_bytes):
    text = _text(n_bytes)
    msg = QueuedMessage(
        sender_key=bytes(32),
        txt_type=TXT_TYPE_SIGNED_PLAIN,
        text=text,
        sender_prefix=b"\x01\x02\x03\x04",
    )
    frame = _server()._build_message_frame(msg)
    assert len(frame) <= MAX_FRAME_SIZE
    assert frame[16:20] == b"\x01\x02\x03\x04"
    assert frame[20:].decode("utf-8") == text


@pytest.mark.parametrize("n_bytes", [1, 100, 155, 156, MAX_TEXT_LEN])
def test_a_channel_message_is_delivered_whole(n_bytes):
    # On a channel the 160 bytes include the "<sender>: " prefix.
    text = _text(n_bytes)
    msg = QueuedMessage(sender_key=bytes(32), is_channel=True, channel_idx=1, text=text)
    frame = _server()._build_message_frame(msg)
    assert frame[0] == RESP_CODE_CHANNEL_MSG_RECV_V3
    assert len(frame) <= MAX_FRAME_SIZE
    assert frame[11:].decode("utf-8") == text


# -- what a sender may put in one message -----------------------------------


def test_a_private_message_holds_160_bytes_and_not_one_more():
    me = LocalIdentity()
    PacketBuilder.create_text_message(_contact(), me, _text(MAX_TEXT_LEN))
    with pytest.raises(ValueError, match="too long"):
        PacketBuilder.create_text_message(_contact(), me, _text(MAX_TEXT_LEN + 1))


def test_a_channel_message_is_cut_on_a_character_boundary():
    # 160 bytes minus "VA2EFM: " leaves 152; a 4-byte emoji straddling the cut
    # is dropped whole rather than sent as broken bytes.
    budget = MAX_TEXT_LEN - len(f"{SENDER}: ".encode())
    text = "a" * (budget - 2) + "🚁" + "suite"
    packet = PacketBuilder.create_group_datagram("essai", LocalIdentity(), text, SENDER, CHANNELS)
    whole = PacketBuilder.create_group_datagram(
        "essai", LocalIdentity(), "a" * (budget - 2), SENDER, CHANNELS
    )
    assert len(packet.write_to()) == len(whole.write_to())


def test_the_send_command_hands_the_text_over_untouched():
    server = _server()
    contact = SimpleNamespace(public_key_bytes=bytes(32))
    server.bridge.contacts.get_by_key_prefix.return_value = contact
    server.bridge.send_text_message = AsyncMock(
        return_value=SimpleNamespace(success=True, expected_ack=1, timeout_ms=1000, is_flood=True)
    )
    text = _text(MAX_TEXT_LEN)
    data = bytes([0, 0]) + struct.pack("<I", 1795000000) + bytes(6) + text.encode("utf-8")
    assert 1 + len(data) <= MAX_FRAME_SIZE  # the command fits a frame too
    asyncio.run(server._cmd_handlers[CMD_SEND_TXT_MSG](data))
    assert server.bridge.send_text_message.await_args.args[1] == text


# -- the RX log entry: skipped for the longest packets, as on firmware -------


def _rx_logged(raw: bytes) -> bool:
    server = _server()
    server.push_rx_raw(1.0, -90, raw)
    frames = _frames(server)
    return bool(frames) and frames[0][0] == PUSH_CODE_LOG_RX_DATA and frames[0][3:] == raw


@pytest.mark.parametrize(
    "n_bytes,logged",
    [(1, True), (100, True), (155, True), (156, False), (MAX_TEXT_LEN, False)],
)
def test_rx_log_of_a_private_message(n_bytes, logged):
    packet, _ = PacketBuilder.create_text_message(
        _contact(), LocalIdentity(), _text(n_bytes), message_type="flood"
    )
    assert _rx_logged(packet.write_to()) is logged


def test_rx_log_of_a_room_post_always_fits_at_zero_hop():
    packet, _ = PacketBuilder.create_text_message(
        _contact(),
        LocalIdentity(),
        _text(MAX_POST_TEXT_LEN),
        message_type="flood",
        txt_type=TXT_TYPE_SIGNED_PLAIN,
    )
    assert _rx_logged(packet.write_to()) is True


@pytest.mark.parametrize("content_bytes,logged", [(100, True), (155, True), (156, False)])
def test_rx_log_of_a_channel_message(content_bytes, logged):
    text = _text(content_bytes - len(f"{SENDER}: ".encode()))
    packet = PacketBuilder.create_group_datagram("essai", LocalIdentity(), text, SENDER, CHANNELS)
    assert _rx_logged(packet.write_to()) is logged


def test_each_hop_leaves_less_room_in_the_rx_log():
    # A 155-byte private message is a 166-byte packet at zero hop. The frame
    # holds 173, so it stays in the log for 7 path bytes: two hops of 3-byte
    # hashes (path.hash.mode 2), not three.
    packet, _ = PacketBuilder.create_text_message(
        _contact(), LocalIdentity(), _text(155), message_type="flood"
    )
    raw = packet.write_to()
    assert len(raw) == 166
    assert _rx_logged(raw + bytes(6)) is True
    assert _rx_logged(raw + bytes(9)) is False
