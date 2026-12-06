"""A console reply carries a timestamp of its own: never used twice, never the command's.

Firmware stamps replies with ``getCurrentTimeUnique`` and steps past the command's
timestamp. Two equal replies stamped with the same second are one and the same
packet, and every receiver drops the second as already seen.
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from openhop_core import LocalIdentity
from openhop_core.protocol import Identity
from openhop_core.protocol.packet_builder import PacketBuilder

from repeater.handler_helpers.login import LoginHelper
from repeater.handler_helpers.text import TextHelper

TXT_TYPE_CLI_DATA = 1


class _Dest:
    def __init__(self, pubkey: bytes):
        self.public_key = pubkey.hex()
        self.out_path = []
        self.out_path_len = -1


def _node(tmp_path, sent):
    while True:
        node, admin = LocalIdentity(), LocalIdentity()
        if node.get_public_key()[0] != admin.get_public_key()[0]:
            break
    config = {
        "repeater": {"node_name": "NODE", "security": {"admin_password": "NODE-ADMIN"}},
        "radio": {
            "frequency": 910525000,
            "bandwidth": 62500,
            "spreading_factor": 7,
            "coding_rate": 5,
            "tx_power": 22,
        },
        "mesh": {},
    }

    async def injector(packet, **kwargs):
        sent.append(packet)
        return True

    login = LoginHelper(identity_manager=MagicMock(), packet_injector=AsyncMock())
    login.register_identity("repeater", node, identity_type="repeater", config=config)
    acl = login.acls[node.get_public_key()[0]]
    ok, _ = acl.authenticate_client(
        client_identity=Identity(admin.get_public_key()),
        shared_secret=Identity(admin.get_public_key()).calc_shared_secret(node.get_private_key()),
        password="NODE-ADMIN",
        timestamp=1,
        target_identity_hash=node.get_public_key()[0],
        target_identity_name="repeater",
        target_identity_config={**config, "type": "repeater"},
    )
    assert ok
    manager = SimpleNamespace(
        save_to_file=MagicMock(return_value=True), live_update_daemon=MagicMock()
    )
    text = TextHelper(
        identity_manager=MagicMock(),
        packet_injector=injector,
        acl_dict=login.acls,
        config_path=str(tmp_path / "config.yaml"),
        config=config,
        config_manager=manager,
    )
    text.register_identity("repeater", node, identity_type="repeater", radio_config=config)
    return node, admin, text


@pytest.mark.asyncio
async def test_equal_replies_in_one_second_are_two_different_packets(tmp_path, monkeypatch):
    sent = []
    node, admin, text = _node(tmp_path, sent)
    stamps = []
    build = PacketBuilder.create_datagram

    def recording(*args, **kwargs):
        stamps.append(int.from_bytes(kwargs["plaintext"][:4], "little"))
        return build(*args, **kwargs)

    monkeypatch.setattr(PacketBuilder, "create_datagram", staticmethod(recording))
    frozen = 1_800_000_000
    monkeypatch.setattr("repeater.handler_helpers.text.time.time", lambda: float(frozen))

    # Three commands in the same second; the second is stamped exactly "now".
    for command_stamp in (frozen - 1, frozen, frozen + 1):
        packet, _crc = PacketBuilder.create_text_message(
            _Dest(node.get_public_key()),
            admin,
            "get role",
            0,
            "direct",
            None,
            TXT_TYPE_CLI_DATA,
            command_stamp,
        )
        await text.process_text_packet(packet)
    await asyncio.sleep(0.1)

    assert len(stamps) == 3 and len(sent) == 3
    assert stamps == sorted(set(stamps)), stamps  # strictly increasing: never used twice
    assert stamps[0] != frozen - 1 and stamps[1] != frozen and stamps[2] != frozen + 1
    hashes = {bytes(p.calculate_packet_hash()) for p in sent}
    assert len(hashes) == 3  # three packets on the air, not one seen three times


def test_reply_timestamp_follows_the_clock_and_never_repeats(monkeypatch):
    helper = TextHelper(identity_manager=MagicMock(), acl_dict={})
    now = [1_800_000_000.4]
    monkeypatch.setattr("repeater.handler_helpers.text.time.time", lambda: now[0])

    first = helper._reply_timestamp()
    assert first == 1_800_000_000
    assert helper._reply_timestamp() == first + 1  # same second: the next value
    assert helper._reply_timestamp(sender_timestamp=first + 2) == first + 3  # not the command's
    now[0] += 60
    assert helper._reply_timestamp() == 1_800_000_060  # back on the clock once it has caught up
    assert helper._reply_timestamp(sender_timestamp=1_800_000_061) == 1_800_000_062
