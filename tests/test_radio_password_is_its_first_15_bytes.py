"""By radio, a password is its first 15 bytes: on the node as on the client.

MeshCore firmware keeps each password in ``char[16]`` (cut when it is set) and
a client never sends more than 15 bytes (``BaseChatMesh::sendLogin``). The
node compared the 15 bytes it received with the whole configured value, so a
longer admin or guest password could never log in, whatever the user typed
(openHop issue 633). The read-only password was already cut.
"""

import pytest
from openhop_core import LocalIdentity
from openhop_core.protocol import Identity

from repeater.handler_helpers.acl import (
    ACL,
    PERM_ACL_ADMIN,
    PERM_ACL_GUEST,
    PERM_ACL_READ_WRITE,
    REFUSED_BAD_PASSWORD,
    REFUSED_DEFAULT_PASSWORD,
    _wire_password,
)

ADMIN = "an-admin-password-of-32-bytes..."
GUEST = "a-guest-password-21b."
ROOM = {"type": "room_server"}


def _as_a_client_sends_it(typed: str) -> str:
    """What reaches the node: the first 15 bytes, decoded as the login handler does."""
    return typed.encode("utf-8")[:15].decode("utf-8", errors="ignore")


def _login(acl, typed, timestamp=10, config=None):
    client = LocalIdentity()
    return acl.authenticate_client_explained(
        Identity(client.get_public_key()),
        b"s" * 32,
        _as_a_client_sends_it(typed),
        timestamp,
        target_identity_config=config,
    )


def _refused(acl, typed, config=None):
    ok, _permissions, refusal = _login(acl, typed, config=config)
    return None if ok else refusal


@pytest.mark.parametrize("config", [None, ROOM], ids=["repeater", "room"])
def test_a_long_admin_password_logs_in(config):
    acl = ACL(admin_password=ADMIN, guest_password=GUEST)
    ok, permissions, _ = _login(acl, ADMIN, config=config)
    assert ok and permissions & 0x03 == PERM_ACL_ADMIN


@pytest.mark.parametrize(
    "config, role", [(None, PERM_ACL_GUEST), (ROOM, PERM_ACL_READ_WRITE)], ids=["repeater", "room"]
)
def test_a_long_guest_password_logs_in_with_the_guest_role(config, role):
    acl = ACL(admin_password=ADMIN, guest_password=GUEST)
    ok, permissions, _ = _login(acl, GUEST, config=config)
    assert ok and permissions & 0x03 == role


def test_typing_only_the_first_15_characters_is_the_same_login():
    acl = ACL(admin_password=ADMIN)
    ok, permissions, _ = _login(acl, ADMIN[:15])
    assert ok and permissions & 0x03 == PERM_ACL_ADMIN


def test_fourteen_right_characters_are_not_enough():
    acl = ACL(admin_password=ADMIN)
    assert _refused(acl, ADMIN[:14]) == REFUSED_BAD_PASSWORD


def test_a_wrong_fifteenth_character_is_refused():
    acl = ACL(admin_password=ADMIN)
    assert _refused(acl, ADMIN[:14] + "X") == REFUSED_BAD_PASSWORD


@pytest.mark.parametrize("length", [1, 8, 15])
def test_a_password_of_15_bytes_or_fewer_is_compared_whole(length):
    password = "abcdefghijklmno"[:length]
    acl = ACL(admin_password=password)
    ok, permissions, _ = _login(acl, password)
    assert ok and permissions & 0x03 == PERM_ACL_ADMIN
    if length > 1:
        assert _refused(acl, password[:-1]) == REFUSED_BAD_PASSWORD


def test_more_than_15_bytes_from_a_client_never_match():
    # Firmware compares what it received with its 15 stored bytes: a client
    # that sent the whole long password would be refused there too.
    acl = ACL(admin_password=ADMIN)
    client = LocalIdentity()
    ok, _permissions, refusal = acl.authenticate_client_explained(
        Identity(client.get_public_key()), b"s" * 32, ADMIN, 10
    )
    assert not ok and refusal == REFUSED_BAD_PASSWORD


def test_a_character_cut_in_two_by_the_15th_byte_is_dropped_on_both_sides():
    password = "abcdefghijklmn" + "é" + "tail"  # the "é" holds bytes 15 and 16
    assert _wire_password(password) == "abcdefghijklmn"
    acl = ACL(admin_password=password)
    ok, permissions, _ = _login(acl, password)
    assert ok and permissions & 0x03 == PERM_ACL_ADMIN


def test_a_published_default_stays_refused_under_its_first_15_bytes():
    # "room_admin_password" is 19 bytes long: its first 15 must not open the node.
    acl = ACL(admin_password="room_admin_password")
    assert _refused(acl, "room_admin_password") == REFUSED_DEFAULT_PASSWORD
    assert _refused(acl, "room_admin_pass") == REFUSED_DEFAULT_PASSWORD


def test_admin_comes_first_when_both_passwords_share_their_first_15_bytes():
    # As firmware, which tries the admin password first.
    acl = ACL(
        admin_password="same-first-15-bytes-admin", guest_password="same-first-15-bytes-guest"
    )
    ok, permissions, _ = _login(acl, "same-first-15-b")
    assert ok and permissions & 0x03 == PERM_ACL_ADMIN
