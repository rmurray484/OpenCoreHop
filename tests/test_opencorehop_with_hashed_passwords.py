"""OpenCoreHop's own rules, on openHop's hashed passwords and radio lease.

openHop can keep login passwords as Argon2id hashes and verifies them off the
radio loop (``ACL.authenticate_client_async``), and lends the radio to a
plugin. What OpenCoreHop adds must hold on these paths too:

- a long password already in the configuration is its first 15 bytes by radio,
  also when another password of the same device is hashed;
- a published default password administers nothing by radio, hashed or not;
- the access log is told why a login was refused;
- a hashed password is never read back by a hosted room's console;
- a node whose radio is a KISS modem lends nothing.
"""

import asyncio
from types import SimpleNamespace

import pytest
from openhop_core import LocalIdentity
from openhop_core.protocol import Identity

from repeater import passwords
from repeater.handler_helpers.acl import (
    ACL,
    PERM_ACL_ADMIN,
    PERM_ACL_GUEST,
    REFUSED_BAD_PASSWORD,
    REFUSED_BUSY,
    REFUSED_DEFAULT_PASSWORD,
)
from repeater.handler_helpers.login_guard import COUNTED_REFUSALS
from repeater.passwords import hash_password, is_password_hash
from repeater.radio_handover import leasable
from repeater.web.radio_lease import RadioLeaseEngine
from tests.test_hosted_room_cli import _config, _room_cli

LONG_GUEST = "a-guest-password-21b."


def _login(acl, typed, timestamp=10):
    """A login as the hashed path does it: what a client sends is 15 bytes at most."""
    sent = typed.encode("utf-8")[:15].decode("utf-8", errors="ignore")

    async def go():
        try:
            return await acl.authenticate_client_explained_async(
                Identity(LocalIdentity().get_public_key()),
                b"s" * 32,
                sent,
                timestamp,
                target_identity_config=None,
            )
        finally:
            await passwords.close_password_worker()

    return asyncio.run(go())


def test_a_long_plain_guest_password_logs_in_beside_a_hashed_admin_password():
    acl = ACL(admin_password=hash_password("admin-secret"), guest_password=LONG_GUEST)

    ok, permissions, refusal = _login(acl, LONG_GUEST)
    assert (ok, permissions & 0x03, refusal) == (True, PERM_ACL_GUEST, None)
    ok, permissions, refusal = _login(acl, "admin-secret")
    assert (ok, permissions & 0x03, refusal) == (True, PERM_ACL_ADMIN, None)


def test_the_hashed_path_says_why_it_refused():
    acl = ACL(admin_password=hash_password("admin-secret"), guest_password=LONG_GUEST)

    assert _login(acl, "not-the-password") == (False, 0, REFUSED_BAD_PASSWORD)
    # Fourteen right bytes of the long guest password are not fifteen.
    assert _login(acl, LONG_GUEST[:14]) == (False, 0, REFUSED_BAD_PASSWORD)


@pytest.mark.parametrize("default", ["admin123", "room_admin_password"])
def test_a_hashed_published_default_administers_nothing_by_radio(default):
    stored = hash_password(default[:15])  # a hash only exists for 15 bytes or fewer
    assert is_password_hash(stored)
    acl = ACL(admin_password=stored)

    assert _login(acl, default) == (False, 0, REFUSED_DEFAULT_PASSWORD)


def test_openhops_own_call_still_answers_with_two_values():
    acl = ACL(admin_password=hash_password("admin-secret"))

    async def go():
        try:
            return await acl.authenticate_client_async(
                Identity(LocalIdentity().get_public_key()), b"s" * 32, "admin-secret", 10
            )
        finally:
            await passwords.close_password_worker()

    ok, permissions = asyncio.run(go())
    assert ok and permissions & 0x03 == PERM_ACL_ADMIN


def test_a_check_that_could_not_run_is_not_a_wrong_password(monkeypatch):
    acl = ACL(admin_password=hash_password("admin-secret"))

    async def busy(_job):
        raise passwords.PasswordBusy("busy")

    monkeypatch.setattr("repeater.handler_helpers.acl.run_password_job", busy)

    assert _login(acl, "admin-secret") == (False, 0, REFUSED_BUSY)
    # The login guard counts wrong passwords against a sender, not this.
    assert REFUSED_BUSY not in COUNTED_REFUSALS


def test_a_hosted_rooms_console_never_reads_a_hashed_password_back():
    config = _config()
    settings = config["identities"]["room_servers"][0]["settings"]
    settings["guest_password"] = hash_password("room-guest")
    settings["ro_password"] = hash_password("room-reader")
    cli, _, _ = _room_cli(config=config)
    ask = lambda text: cli.handle_command(b"k" * 32, text, is_admin=True)  # noqa: E731

    assert ask("get guest.password") == "> (set)"
    assert ask("get ro.password") == "> (set)"
    assert "argon2" not in ask("get guest.password") + ask("get ro.password")


KISS_NODE = {
    "radio_type": "kiss",
    "kiss": {"port": "/dev/ttyUSB0", "baud_rate": 115200},
    "radio": {"frequency": 910525000},
}


def test_a_node_on_a_kiss_modem_lends_nothing():
    """openHop's radio lease is for a native SX1262 or an openHop modem: a KISS modem
    on USB, the radio of a node built around one, is left to the mesh alone."""
    ok, reason = leasable(KISS_NODE)
    assert ok is False and "kiss" in reason

    daemon = SimpleNamespace(
        config=KISS_NODE, radio=object(), radio_status="ok", suspend_radio=lambda **kw: None
    )
    engine = RadioLeaseEngine(daemon_instance=daemon, event_loop=object())
    try:
        status = engine.status()
        assert status["supported"] is False and status["state"] == "idle"
        with pytest.raises(Exception) as refused:
            engine.acquire("gdfu.updater", confirm_mesh_suspend=True)
        assert getattr(refused.value, "code", None) == "unsupported_radio"
    finally:
        engine.shutdown()
