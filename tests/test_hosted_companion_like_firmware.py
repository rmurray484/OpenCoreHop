"""A hosted companion answers its app as a real MeshCore companion does.

Compared with MeshCore's companion firmware 1.18.0 on a Heltec V3, the official
command-line client asking both the same questions. Two answers differed.
"""

import asyncio
import socket
import struct

import pytest
from openhop_core import LocalIdentity
from openhop_core.companion.constants import (
    CMD_APP_START,
    CMD_GET_CUSTOM_VARS,
    CMD_LOGOUT,
    CMD_SET_CUSTOM_VAR,
    ERR_CODE_ILLEGAL_ARG,
    RESP_CODE_CUSTOM_VARS,
    RESP_CODE_ERR,
    RESP_CODE_OK,
    RESP_CODE_SELF_INFO,
)
from openhop_core.companion.models import Contact

from repeater.companion.bridge import RepeaterCompanionBridge
from repeater.companion.frame_server import CompanionFrameServer
from repeater.data_acquisition.sqlite_handler import SQLiteHandler

COMPANION_HASH = "0x11"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class _App:
    """The app's side of the frame protocol, over TCP as a real app connects."""

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    async def ask(self, frame: bytes, wait: float = 1.0) -> list:
        self.writer.write(b"<" + struct.pack("<H", len(frame)) + frame)
        await self.writer.drain()
        replies = []
        try:
            while True:
                head = await asyncio.wait_for(self.reader.readexactly(3), wait)
                replies.append(
                    await asyncio.wait_for(self.reader.readexactly(head[1] | head[2] << 8), wait)
                )
                wait = 0.2  # whatever else is on its way
        except (asyncio.TimeoutError, asyncio.IncompleteReadError):
            pass
        return replies


@pytest.mark.asyncio
async def test_over_tcp_a_hosted_companion_answers_as_a_real_companion(tmp_path, caplog):
    on_air = []

    async def injector(packet, **kwargs):
        on_air.append(packet)
        return True

    db = SQLiteHandler(tmp_path)
    bridge = RepeaterCompanionBridge(
        LocalIdentity(),
        injector,
        node_name="Companion",
        sqlite_handler=db,
        companion_hash=COMPANION_HASH,
    )
    port = _free_port()
    server = CompanionFrameServer(
        bridge, COMPANION_HASH, port=port, bind_address="127.0.0.1", sqlite_handler=db
    )
    await server.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        app = _App(reader, writer)
        hello = await app.ask(bytes([CMD_APP_START, 3]) + b"      test")
        assert hello and hello[0][0] == RESP_CODE_SELF_INFO

        # A custom variable is a board's sensor setting. A real companion with
        # none refuses whatever name comes, and lists none.
        refused = bytes([RESP_CODE_ERR, ERR_CODE_ILLEGAL_ARG])
        for variable in (b"gps:1", b"multi_ack:on", b"anything:at all"):
            assert await app.ask(bytes([CMD_SET_CUSTOM_VAR]) + variable) == [refused], variable
        assert await app.ask(bytes([CMD_GET_CUSTOM_VARS])) == [bytes([RESP_CODE_CUSTOM_VARS])]
        assert bridge.get_custom_vars() == {}

        # A logout frees the companion's own slot and answers OK. Nothing goes
        # on the air, and nothing is an error.
        repeater_key = bytes(range(32))
        bridge.contacts.add(Contact(public_key=repeater_key, name="Repeater", adv_type=2))
        with caplog.at_level("ERROR"):
            assert await app.ask(bytes([CMD_LOGOUT]) + repeater_key) == [bytes([RESP_CODE_OK])]
        assert on_air == []
        assert "Logout error" not in caplog.text and "fromhex" not in caplog.text
        assert not [record for record in caplog.records if record.levelname == "ERROR"]

        writer.close()
        await writer.wait_closed()
    finally:
        await server.stop()
        await bridge.stop()
