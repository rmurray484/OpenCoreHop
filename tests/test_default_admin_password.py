"""OpenCoreHop: a node still using a published default admin password refuses admin logins."""

import logging

from openhop_core import LocalIdentity
from openhop_core.protocol.identity import Identity

from repeater.handler_helpers.acl import ACL, PERM_ACL_ADMIN, PERM_ACL_GUEST


def _login(acl, password, config=None, name=None, timestamp=500):
    client = LocalIdentity()
    return acl.authenticate_client(
        client_identity=Identity(client.get_public_key()),
        shared_secret=b"s" * 32,
        password=password,
        timestamp=timestamp,
        target_identity_name=name,
        target_identity_config=config,
    )


def test_published_default_admin_password_is_refused(caplog):
    acl = ACL(admin_password="admin123", guest_password="guest123", local_identity=LocalIdentity())
    with caplog.at_level(logging.WARNING, logger="ACL"):
        assert _login(acl, "admin123") == (False, 0)
    assert any("published default" in r.getMessage() for r in caplog.records)


def test_own_admin_password_still_works():
    acl = ACL(
        admin_password="tempête-49", guest_password="guest123", local_identity=LocalIdentity()
    )
    assert _login(acl, "tempête-49") == (True, PERM_ACL_ADMIN)
    assert _login(acl, "admin123") == (False, 0)


def test_guest_login_is_not_affected_by_a_default_admin_password():
    acl = ACL(admin_password="admin123", guest_password="guest123", local_identity=LocalIdentity())
    assert _login(acl, "guest123") == (True, PERM_ACL_GUEST)


def test_room_server_example_admin_password_is_refused():
    acl = ACL(local_identity=LocalIdentity())
    room = {"type": "room_server", "settings": {"admin_password": "room_admin_password"}}
    assert _login(acl, "room_admin_password", config=room, name="BBS") == (False, 0)
