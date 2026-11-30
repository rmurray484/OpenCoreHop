"""Routine events must not be logged as faults.

Three things showed up as warnings in a healthy repeater's journal: a received
packet too long for a companion frame, a command the companion server does not
know, and a login repeated with the same timestamp.
"""

import asyncio
import logging
from unittest.mock import MagicMock

from openhop_core import LocalIdentity
from openhop_core.companion.constants import (
    ERR_CODE_UNSUPPORTED_CMD,
    MAX_FRAME_SIZE,
    PUSH_CODE_LOG_RX_DATA,
    RESP_CODE_ERR,
)
from openhop_core.protocol.identity import Identity

from repeater.companion.frame_server import CompanionFrameServer
from repeater.handler_helpers.acl import ACL, PERM_ACL_ADMIN


def _server():
    server = CompanionFrameServer(bridge=MagicMock(), companion_hash="ab", port=0)
    server._write_queue = asyncio.Queue()
    return server


def _frames(server):
    frames = []
    while not server._write_queue.empty():
        frames.append(server._write_queue.get_nowait()[3:])  # strip prefix + length
    return frames


def test_a_packet_that_fits_is_pushed_to_the_rx_log():
    server = _server()
    raw = bytes(MAX_FRAME_SIZE - 3)
    server.push_rx_raw(2.5, -90, raw)
    (frame,) = _frames(server)
    assert frame[0] == PUSH_CODE_LOG_RX_DATA
    assert frame[3:] == raw


def test_a_packet_too_long_for_a_frame_is_skipped_without_a_warning(caplog):
    server = _server()
    with caplog.at_level(logging.DEBUG, logger="CompanionFrameServer"):
        server.push_rx_raw(2.5, -90, bytes(MAX_FRAME_SIZE - 2))
    assert _frames(server) == []
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_an_unknown_command_gets_the_firmware_error_and_is_reported_once(caplog):
    server = _server()
    with caplog.at_level(logging.DEBUG, logger="CompanionFrameServer"):
        asyncio.run(server._handle_cmd(bytes([0x79, 0x01, 0x02])))
        asyncio.run(server._handle_cmd(bytes([0x79, 0x01, 0x02])))
    assert _frames(server) == [bytes([RESP_CODE_ERR, ERR_CODE_UNSUPPORTED_CMD])] * 2
    levels = [r.levelno for r in caplog.records if "unknown cmd" in r.getMessage()]
    assert levels == [logging.INFO, logging.DEBUG]
    assert "data=0102" in caplog.records[0].getMessage()


def _login(acl, client, timestamp):
    return acl.authenticate_client(
        client_identity=Identity(client.get_public_key()),
        shared_secret=b"s" * 32,
        password="adminpw",
        timestamp=timestamp,
        target_identity_config=None,
    )


def test_a_repeated_login_is_refused_without_crying_attack(caplog):
    acl = ACL(admin_password="adminpw", local_identity=LocalIdentity())
    client = LocalIdentity()
    assert _login(acl, client, 500) == (True, PERM_ACL_ADMIN)
    with caplog.at_level(logging.DEBUG, logger="ACL"):
        assert _login(acl, client, 500) == (False, 0)
    assert not any("attack" in r.getMessage() for r in caplog.records)
    assert any("Repeated login" in r.getMessage() for r in caplog.records)


def test_an_older_login_still_warns_of_a_replay(caplog):
    acl = ACL(admin_password="adminpw", local_identity=LocalIdentity())
    client = LocalIdentity()
    assert _login(acl, client, 500) == (True, PERM_ACL_ADMIN)
    with caplog.at_level(logging.DEBUG, logger="ACL"):
        assert _login(acl, client, 499) == (False, 0)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("Possible replay attack" in r.getMessage() for r in warnings)
