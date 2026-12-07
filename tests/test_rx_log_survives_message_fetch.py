"""OpenCoreHop: fetching messages must not stop the raw RX feed of the same connection.

openhop_core issue 122 reports that, on a companion frame connection, the raw RX push
(PUSH_CODE_LOG_RX_DATA, 0x88) stops for good after one get_msg, even when the answer is
"no more messages". This keeps the two together on the real frame server.
"""

import asyncio
from unittest.mock import MagicMock

import pytest
from openhop_core.companion.constants import PUSH_CODE_LOG_RX_DATA, RESP_CODE_NO_MORE_MESSAGES

from repeater.companion.frame_server import CompanionFrameServer


def _server(next_message=None):
    bridge = MagicMock()
    bridge.sync_next_message = lambda: next_message
    server = CompanionFrameServer(bridge=bridge, companion_hash="ab", port=0)
    server._write_queue = asyncio.Queue()
    return server


def _codes(server):
    codes = []
    while not server._write_queue.empty():
        codes.append(server._write_queue.get_nowait()[3])  # after prefix + length
    return codes


@pytest.mark.asyncio
async def test_the_rx_log_keeps_coming_after_a_fetch_that_finds_nothing():
    server = _server()
    server.push_rx_raw(2.5, -90, b"\x15" * 20)
    assert _codes(server) == [PUSH_CODE_LOG_RX_DATA]
    for _ in range(3):
        await server._cmd_sync_next_message(b"")
        assert _codes(server) == [RESP_CODE_NO_MORE_MESSAGES]
        server.push_rx_raw(2.5, -90, b"\x15" * 20)
        assert _codes(server) == [PUSH_CODE_LOG_RX_DATA]
