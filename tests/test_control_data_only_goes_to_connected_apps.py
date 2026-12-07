"""A discovery answer is pushed to the companions an app is connected to, and to no other.

Seen on a node on 2026-12-07: its link check runs every hour, the answer was offered to
both hosted companions, no app was connected to either, and the journal took two warnings
an hour ("Push control data skipped: no client connection") for a situation that is normal.
"""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from repeater.companion.frame_server import CompanionFrameServer
from repeater.main import RepeaterDaemon

DISCOVERY_ANSWER = bytes([0x90, 0x00, 0x11, 0x22, 0x33, 0x44])


def _daemon():
    daemon = RepeaterDaemon.__new__(RepeaterDaemon)
    daemon.companion_frame_servers = []
    return daemon


def _companion():
    return CompanionFrameServer(bridge=MagicMock(), companion_hash="ab", port=0)


def test_a_companion_knows_whether_an_app_is_connected():
    server = _companion()
    assert server.has_client is False
    server._write_queue = asyncio.Queue()  # what the core sets when an app connects
    assert server.has_client is True
    server._write_queue = None
    assert server.has_client is False


@pytest.mark.asyncio
async def test_the_answer_goes_only_where_an_app_is_connected():
    daemon = _daemon()
    away = SimpleNamespace(has_client=False, push_control_data=AsyncMock())
    here = SimpleNamespace(has_client=True, push_control_data=AsyncMock())
    daemon.companion_frame_servers = [away, here]

    await daemon.deliver_control_data(11.2, -98, 0, b"", DISCOVERY_ANSWER)

    away.push_control_data.assert_not_awaited()
    here.push_control_data.assert_awaited_once_with(11.2, -98, 0, b"", DISCOVERY_ANSWER)


@pytest.mark.asyncio
async def test_nothing_is_written_to_the_journal_when_no_app_is_connected(caplog):
    daemon = _daemon()
    daemon.companion_frame_servers = [_companion(), _companion()]
    with caplog.at_level(logging.DEBUG):
        await daemon.deliver_control_data(11.2, -98, 0, b"", DISCOVERY_ANSWER)
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.asyncio
async def test_a_connected_app_still_receives_the_answer():
    daemon = _daemon()
    server = _companion()
    server._write_queue = asyncio.Queue()
    daemon.companion_frame_servers = [server]

    await daemon.deliver_control_data(11.2, -98, 0, b"", DISCOVERY_ANSWER)

    frame = server._write_queue.get_nowait()
    assert DISCOVERY_ANSWER in bytes(frame)


@pytest.mark.asyncio
async def test_a_frame_server_that_does_not_say_is_served_as_before():
    daemon = _daemon()
    older = SimpleNamespace(
        push_control_data=AsyncMock()
    )  # no has_client: an older or foreign server
    daemon.companion_frame_servers = [older]
    await daemon.deliver_control_data(1.0, -70, 0, b"", DISCOVERY_ANSWER)
    older.push_control_data.assert_awaited_once()
