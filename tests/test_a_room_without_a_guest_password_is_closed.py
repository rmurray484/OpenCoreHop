"""OpenCoreHop: a room server with no guest password lets nobody in without a password.

MeshCore firmware (and openHop since the 1.19 merge) reads an empty guest password
as "open": a blank login is admitted, read and write. Here that is a choice the
operator makes for a room (``settings.open_without_guest_password``), off by default.
A repeater is unchanged: as on firmware, an empty guest password lets a blank login
in as a guest.
"""

from unittest.mock import AsyncMock, MagicMock

from openhop_core import LocalIdentity
from openhop_core.protocol.identity import Identity

from repeater.handler_helpers.acl import (
    ACL,
    PERM_ACL_GUEST,
    PERM_ACL_READ_WRITE,
    REFUSED_GUESTS,
)
from repeater.handler_helpers.login import LoginHelper


def _blank_login(acl, room_settings=None, stamp=10):
    config = {"type": "room_server", "settings": room_settings} if room_settings else None
    return acl.authenticate_client_explained(
        client_identity=Identity(LocalIdentity().get_public_key()),
        shared_secret=b"s" * 32,
        password="",
        timestamp=stamp,
        target_identity_name="room-a" if config else "repeater",
        target_identity_config=config,
    )


def test_a_room_with_no_guest_password_refuses_a_blank_login():
    acl = ACL(admin_password="roomadmin", allow_read_only=False)
    assert acl.open_without_guest_password is False
    assert _blank_login(acl, {"admin_password": "roomadmin"}) == (False, 0, REFUSED_GUESTS)
    assert acl.get_all_clients() == []


def test_the_operator_may_open_such_a_room_as_firmware_does():
    acl = ACL(admin_password="roomadmin", allow_read_only=False)
    acl.open_without_guest_password = True
    ok, permissions, refusal = _blank_login(acl, {"admin_password": "roomadmin"})
    assert (ok, permissions, refusal) == (True, PERM_ACL_READ_WRITE, None)


def test_the_option_opens_nothing_once_a_guest_password_is_set():
    acl = ACL(admin_password="roomadmin", guest_password="roomguest", allow_read_only=False)
    acl.open_without_guest_password = True
    settings = {"admin_password": "roomadmin", "guest_password": "roomguest"}
    assert _blank_login(acl, settings) == (False, 0, REFUSED_GUESTS)


def test_a_repeater_is_as_it_always_was():
    acl = ACL(admin_password="admin", allow_read_only=False)
    ok, permissions, _ = _blank_login(acl)
    assert (ok, permissions) == (True, PERM_ACL_GUEST)


def test_the_node_reads_the_choice_from_the_rooms_own_settings():
    helper = LoginHelper(identity_manager=MagicMock(), packet_injector=AsyncMock())
    closed, opened = LocalIdentity(), LocalIdentity()
    while opened.get_public_key()[0] == closed.get_public_key()[0]:
        opened = LocalIdentity()
    helper.register_identity(
        "closed",
        closed,
        identity_type="room_server",
        config={"settings": {"admin_password": "roomadmin"}},
    )
    helper.register_identity(
        "opened",
        opened,
        identity_type="room_server",
        config={"settings": {"admin_password": "roomadmin", "open_without_guest_password": True}},
    )
    assert helper.acls_by_name["closed"].open_without_guest_password is False
    assert helper.acls_by_name["opened"].open_without_guest_password is True

    # Changed while the node runs, with the room's other passwords.
    assert helper.refresh_room_security("opened", {"admin_password": "roomadmin"}) is True
    assert helper.acls_by_name["opened"].open_without_guest_password is False
