"""A companion hosted by the node answers a contact that asks for its telemetry (OpenCoreHop).

A device running MeshCore's companion firmware answers such a request when its
owner allows it (companion_radio, MyMesh::onContactRequest): base telemetry is
denied, allowed to all, or allowed to the contacts flagged for it. Until
3 December 2026 a companion hosted here had no one to answer a request at all:
it stayed silent whatever its settings.

The first tests go through the router with real keys and real encryption, as a
request arrives on the node. The others pin the permissions down.
"""

import asyncio
import functools
from unittest.mock import AsyncMock, MagicMock

from openhop_core.companion import CompanionBridge, Contact
from openhop_core.companion.constants import (
    CONTACT_FLAG_FAVOURITE,
    CONTACT_FLAG_TELEM_BASE,
    TELEM_MODE_ALLOW_ALL,
    TELEM_MODE_ALLOW_FLAGS,
    TELEM_MODE_DENY,
)
from openhop_core.protocol import LocalIdentity
from openhop_core.protocol.cayenne_lpp import TELEM_CHANNEL_SELF, encode_temperature, encode_voltage

from repeater.companion.bridge import RepeaterCompanionBridge, _Requester
from repeater.packet_router import PacketRouter

US = bytes.fromhex("0abcaf")
VITALS = {"temperature_c": 41.5, "supply_mv": 4180}
EXPECTED = encode_voltage(TELEM_CHANNEL_SELF, 4.18) + encode_temperature(TELEM_CHANNEL_SELF, 41.5)


def a_node():
    daemon = MagicMock()
    daemon.repeater_handler = AsyncMock(return_value=True)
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
        setattr(daemon, name, None)
    daemon.companion_bridges = {}
    daemon.dispatcher = MagicMock()
    daemon.dispatcher._register_ack_received = AsyncMock()
    daemon._on_raw_rx_for_companions = None
    return daemon


async def asked(mode, *, contact_flags=0, known=True, vitals=VITALS, timeout=3.0):
    """A companion elsewhere on the node asks the hosted one for its telemetry; what came back."""
    asker_id, hosted_id = LocalIdentity(), LocalIdentity()
    while hosted_id.get_public_key()[0] == asker_id.get_public_key()[0]:
        hosted_id = LocalIdentity()
    asker_hash, hosted_hash = asker_id.get_public_key()[0], hosted_id.get_public_key()[0]
    daemon = a_node()
    router = PacketRouter(daemon)

    def injector(origin):
        return functools.partial(router.inject_packet, origin_hash=f"0x{origin:02x}")

    asker = CompanionBridge(asker_id, injector(asker_hash), node_name="asker")
    hosted = RepeaterCompanionBridge(hosted_id, injector(hosted_hash), node_name="hosted")
    hosted.modem_vitals = lambda: vitals
    hosted.prefs.telemetry_mode_base = mode
    daemon.companion_bridges = {asker_hash: asker, hosted_hash: hosted}
    direct = dict(adv_type=1, out_path_len=0, out_path=b"")
    asker.add_update_contact(
        Contact(public_key=hosted_id.get_public_key(), name="hosted", **direct)
    )
    if known:
        hosted.add_update_contact(
            Contact(
                public_key=asker_id.get_public_key(), name="asker", flags=contact_flags, **direct
            )
        )
    await router.start()
    try:
        return await asker.send_telemetry_request(hosted_id.get_public_key(), timeout=timeout)
    finally:
        await router.stop()


def carries(reply, wanted: bytes) -> bool:
    """True when these bytes are somewhere in the reply, as bytes or as hex text."""
    if isinstance(reply, (bytes, bytearray)):
        return wanted in bytes(reply)
    if isinstance(reply, str):
        return wanted.hex() in reply.lower()
    if isinstance(reply, dict):
        return any(carries(value, wanted) for value in reply.values())
    if isinstance(reply, (list, tuple)):
        return any(carries(value, wanted) for value in reply)
    return False


def test_allowed_to_all_it_answers_with_the_boards_supply_and_temperature():
    reply = asyncio.run(asked(TELEM_MODE_ALLOW_ALL))
    assert reply.get("success") is True, reply
    assert carries(reply, EXPECTED), reply


def test_denied_it_stays_silent_as_the_firmware_does():
    reply = asyncio.run(asked(TELEM_MODE_DENY, timeout=1.5))
    assert reply.get("success") is not True


def test_a_stranger_is_never_answered():
    reply = asyncio.run(asked(TELEM_MODE_ALLOW_ALL, known=False, timeout=1.5))
    assert reply.get("success") is not True


# -- the permissions, as the firmware works them out -------------------------------------


def a_companion(mode, vitals=VITALS):
    companion = RepeaterCompanionBridge(LocalIdentity(), AsyncMock(), node_name="hosted")
    companion.modem_vitals = (lambda: vitals) if vitals is not None else None
    companion.prefs.telemetry_mode_base = mode
    return companion


def a_contact(flags=0):
    return _Requester(Contact(public_key=LocalIdentity().get_public_key(), name="c", flags=flags))


def test_by_flags_only_a_contact_flagged_for_base_telemetry_is_answered():
    companion = a_companion(TELEM_MODE_ALLOW_FLAGS)
    assert companion._answer_telemetry(a_contact(CONTACT_FLAG_TELEM_BASE), 0, b"\x00") == EXPECTED
    assert companion._answer_telemetry(a_contact(0), 0, b"\x00") is None
    # "Favourite" is the lowest bit and gives no right to telemetry.
    assert companion._answer_telemetry(a_contact(CONTACT_FLAG_FAVOURITE), 0, b"\x00") is None


def test_a_request_that_does_not_want_the_base_telemetry_gets_nothing():
    # The request's own inverse mask narrows what is allowed: base refused, no reply.
    companion = a_companion(TELEM_MODE_ALLOW_ALL)
    assert companion._answer_telemetry(a_contact(), 0, b"\x01") is None
    assert companion._answer_telemetry(a_contact(), 0, b"\x06") == EXPECTED
    assert companion._answer_telemetry(a_contact(), 0, b"") == EXPECTED


def test_with_no_modem_figures_the_answer_is_the_voltage_floor():
    floor = encode_voltage(TELEM_CHANNEL_SELF, 0.0)
    for vitals in (None, {}, {"temperature_c": None, "supply_mv": None}, {"supply_mv": "x"}):
        assert (
            a_companion(TELEM_MODE_ALLOW_ALL, vitals)._answer_telemetry(a_contact(), 0, b"\x00")
            == floor
        )


def test_a_getter_that_fails_never_breaks_the_answer():
    companion = a_companion(TELEM_MODE_ALLOW_ALL)

    def broken():
        raise RuntimeError("modem being flashed")

    companion.modem_vitals = broken
    assert companion._answer_telemetry(a_contact(), 0, b"\x00") == encode_voltage(
        TELEM_CHANNEL_SELF, 0.0
    )


def test_only_telemetry_is_answered_not_a_keep_alive_nor_a_status_request():
    companion = a_companion(TELEM_MODE_ALLOW_ALL)
    handler = companion._handlers[0x00]  # PAYLOAD_TYPE_REQ
    assert callable(handler)
    from repeater.companion.bridge import _CompanionRequestHandler

    inner = _CompanionRequestHandler(
        local_identity=LocalIdentity(),
        contacts=None,
        request_handlers={0x03: companion._answer_telemetry},
    )
    contact = a_contact()
    assert asyncio.run(inner._handle_request(contact, 7, 0x02, b"")) is None  # keep-alive
    assert asyncio.run(inner._handle_request(contact, 7, 0x01, b"")) is None  # status
    assert (
        asyncio.run(inner._handle_request(contact, 7, 0x03, b"\x00"))
        == (7).to_bytes(4, "little") + EXPECTED
    )
