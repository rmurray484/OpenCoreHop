"""A limit on login attempts by radio, and a log of who came in.

MeshCore has none: a wrong password gets no reply, and a client may try as many as
the air carries. Each device the node hosts (the repeater, each room) now counts the
failures of a key and of all keys together, holds off whoever fails too often, and
writes who logged in, who was refused and who was held off.

Every test sends real ANON_REQ login packets through LoginHelper, as the router does.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openhop_core.protocol import LocalIdentity
from openhop_core.protocol.constants import CONTACT_TYPE_ROOM_SERVER
from openhop_core.protocol.packet_builder import PacketBuilder

from repeater.data_acquisition import sqlite_handler
from repeater.data_acquisition.sqlite_handler import SQLiteHandler
from repeater.handler_helpers.login import LoginHelper
from repeater.handler_helpers.login_guard import GuardSettings, LoginGuard

ADMIN, GUEST = "the-admin-pass", "the-guest-pass"
REPEATER = {"repeater": {"security": {"admin_password": ADMIN, "guest_password": GUEST}}}
ROOM = {"settings": {"admin_password": "room-admin", "guest_password": "room-guest"}}


class _Dest:
    """What PacketBuilder needs to know of the device a client logs in to."""

    def __init__(self, identity, room=False):
        self.public_key = identity.get_public_key().hex()
        self.out_path = []
        self.out_path_len = -1
        self.type = CONTACT_TYPE_ROOM_SERVER if room else 0


class _Node:
    """A LoginHelper over a real database, with a clock the test moves."""

    def __init__(self, tmp_path, config=None):
        self.now = 50_000.0
        self.stamp = 1_800_000_000
        self.store = SQLiteHandler(tmp_path)
        self.injector = AsyncMock()
        self.config = config or REPEATER
        self.helper = LoginHelper(
            identity_manager=MagicMock(),
            packet_injector=self.injector,
            sqlite_handler=self.store,
            config=self.config,
        )
        self.guard = self.helper.guard
        self.guard._clock = lambda: self.now
        self.guard._wall = lambda: 1_800_000_000.0 + self.now
        self.repeater = LocalIdentity()
        self.helper.register_identity("repeater", self.repeater, "repeater", self.config)
        self.rooms = {}

    def add_room(self, name="room-a", config=ROOM):
        # A hash byte of its own: the login handlers are found by it.
        while True:
            room = LocalIdentity()
            taken = {self.repeater.get_public_key()[0]}
            taken.update(r.get_public_key()[0] for r in self.rooms.values())
            if room.get_public_key()[0] not in taken:
                break
        self.rooms[name] = room
        self.helper.register_identity(name, room, "room_server", config)
        return room

    async def login(self, sender, password, device=None, stamp=None, rssi=None, snr=None):
        """One login request; True when the device answered it."""
        device = device or self.repeater
        if stamp is None:
            self.stamp += 1
            stamp = self.stamp
        dest = _Dest(device, room=device is not self.repeater)
        with patch.object(PacketBuilder, "_get_timestamp", return_value=stamp):
            packet = PacketBuilder.create_login_packet(dest, sender, password)
        if rssi is not None:
            packet._rssi = rssi
            packet._snr = snr
        before = self.injector.await_count
        assert await self.helper.process_login_packet(packet) is True
        with patch("asyncio.sleep", AsyncMock()):
            await asyncio.gather(*list(self.helper._pending_tasks))
        return self.injector.await_count > before

    def log(self, device=None):
        """The device's access log, oldest first, as (event, detail) pairs."""
        key = (device or self.repeater).get_public_key().hex()
        rows = self.store.get_access_log(key, limit=500)
        return [(row["event"], row["detail"]) for row in reversed(rows)]

    def status(self, device=None):
        return self.guard.status((device or self.repeater).get_public_key().hex())


@pytest.fixture
def node(tmp_path):
    return _Node(tmp_path)


@pytest.mark.asyncio
async def test_five_wrong_passwords_and_the_right_one_is_no_longer_examined(node):
    stranger = LocalIdentity()
    for _ in range(5):
        assert await node.login(stranger, "a guess") is False

    assert await node.login(stranger, ADMIN) is False  # held off: not even looked at

    assert node.log() == [("login_refused", "bad_password")] * 5 + [
        ("blocked", "5 wrong passwords in 10 min: ignored for 15 min")
    ]
    (held,) = node.status()["held"]
    assert held["client_pubkey"] == stranger.get_public_key().hex()
    assert held["kind"] == "blocked"
    assert held["ignored"] == 1
    assert held["until"] - held["since"] == 900


@pytest.mark.asyncio
async def test_each_refusal_says_where_its_key_stands(node):
    """ "Is that counted?": the line itself answers, failure 1 of 5, 2 of 5..."""
    stranger, admin = LocalIdentity(), LocalIdentity()
    key = node.repeater.get_public_key().hex()

    def counts(client):
        rows = reversed(node.store.get_access_log(key, limit=500))
        mine = [r for r in rows if r["client_pubkey"] == client.get_public_key().hex()]
        return [(r["event"], r["failures"], r["role"]) for r in mine]

    await node.login(stranger, "a guess")
    await node.login(stranger, "")  # no password: written, not counted
    node.now += 601  # the first one leaves the 10 minute window
    for _ in range(5):
        await node.login(stranger, "a guess")
    assert counts(stranger) == [("login_refused", n, None) for n in (1, 0, 1, 2, 3, 4, 5)] + [
        ("blocked", None, None)
    ]

    # A key holding admin rights: written, never counted, and the line says why.
    assert await node.login(admin, ADMIN) is True
    await node.login(admin, "a typo")
    assert counts(admin) == [("login", None, "admin"), ("login_refused", 0, "admin")]


@pytest.mark.asyncio
async def test_the_block_ends_by_itself_and_says_what_it_ignored(node):
    stranger = LocalIdentity()
    for _ in range(5):
        await node.login(stranger, "a guess")
    for _ in range(3):
        assert await node.login(stranger, ADMIN) is False

    node.now += 899
    assert await node.login(stranger, ADMIN) is False
    node.now += 2
    assert await node.login(stranger, ADMIN) is True

    assert node.log()[-2:] == [
        ("block_ended", "4 requests ignored during the block"),
        ("login", None),
    ]
    assert node.status()["held"] == []


@pytest.mark.asyncio
async def test_failures_older_than_the_window_are_forgotten_and_a_login_clears_them(node):
    someone = LocalIdentity()
    for _ in range(4):
        await node.login(someone, "a guess")
    node.now += 601  # the four are out of the 10 minute window
    for _ in range(4):
        await node.login(someone, "a guess")
    assert await node.login(someone, GUEST) is True  # still examined, and accepted

    for _ in range(4):  # the count started again at the login
        await node.login(someone, "a guess")
    assert await node.login(someone, GUEST) is True
    assert node.status()["held"] == []


@pytest.mark.asyncio
async def test_copies_of_one_request_are_one_attempt(node):
    """A request heard by two paths, or sent again by the radio, is the same attempt."""
    stranger = LocalIdentity()
    for _ in range(8):
        assert await node.login(stranger, "a guess", stamp=1_700_000_000) is False

    assert node.log() == [("login_refused", "bad_password")]
    assert node.status()["held"] == []


@pytest.mark.asyncio
async def test_nobody_gets_a_key_blocked_by_replaying_its_old_mistakes(node):
    """Whoever recorded a member's wrong passwords cannot send them again to lock the member out."""
    member = LocalIdentity()
    old = [1_700_000_100, 1_700_000_200, 1_700_000_300]
    for stamp in old:
        assert await node.login(member, "a typo", stamp=stamp) is False
    assert await node.login(member, GUEST, stamp=1_700_000_400) is True

    for _ in range(4):  # the recordings, played again and again, in any order
        for stamp in (old[2], old[0], old[1]):
            assert await node.login(member, "a typo", stamp=stamp) is False

    assert node.status()["held"] == []
    assert node.log().count(("login_refused", "bad_password")) == 3  # the member's own three
    assert await node.login(member, GUEST, stamp=1_700_000_500) is True


@pytest.mark.asyncio
async def test_a_key_holding_admin_rights_is_never_held_off(node):
    """Nobody else can send from the administrator's key: failing with it locks nobody out."""
    admin = LocalIdentity()
    assert await node.login(admin, ADMIN) is True
    for _ in range(12):
        assert await node.login(admin, "a typo") is False

    assert await node.login(admin, ADMIN) is True
    assert node.status()["held"] == []
    assert node.status()["brake"]["active"] is False
    assert node.log().count(("login_refused", "bad_password")) == 12


@pytest.mark.asyncio
async def test_asking_in_without_a_password_never_counts(node):
    """It guesses nothing: people may do it as often as they like, they just do not get in."""
    visitor = LocalIdentity()
    key = node.repeater.get_public_key().hex()
    for _ in range(12):
        assert await node.login(visitor, "") is False

    assert node.status()["held"] == []
    assert node.status()["brake"]["active"] is False
    rows = node.store.get_access_log(key, limit=500)
    assert [(r["event"], r["detail"], r["failures"]) for r in rows] == [
        ("login_refused", "guests_refused", 0)
    ] * 12

    # Wrong passwords still count, and the visits without one neither add to them
    # nor clear them.
    for _ in range(4):
        await node.login(visitor, "a guess")
    for _ in range(6):
        await node.login(visitor, "")
    assert node.status()["held"] == []
    await node.login(visitor, "a guess")
    assert node.status()["held"][0]["kind"] == "blocked"


@pytest.mark.asyncio
async def test_a_request_without_a_password_does_not_take_a_passwords_turn(node):
    """Slowed down, the device rations passwords: one that carries none is not rationed."""
    for _ in range(10):
        await node.login(LocalIdentity(), "a guess")
    assert node.status()["brake"]["active"] is True
    key = node.repeater.get_public_key().hex()
    written = len(node.store.get_access_log(key, limit=500))

    node.now += 21  # a password may be examined again
    assert await node.login(LocalIdentity(), "") is False  # refused, but looked at
    assert len(node.store.get_access_log(key, limit=500)) == written + 1
    assert await node.login(LocalIdentity(), GUEST) is True  # its turn was not taken
    assert node.status()["brake"]["ignored"] == 0


@pytest.mark.asyncio
async def test_many_keys_failing_slow_the_whole_device_down(node):
    """A new key costs nothing: ten failures, whoever sends them, and the device
    examines one password per 20 seconds."""
    for _ in range(10):
        assert await node.login(LocalIdentity(), "a guess") is False
    brake = node.status()["brake"]
    assert brake["active"] is True
    assert brake["until"] - brake["since"] == 900

    newcomer = LocalIdentity()
    assert await node.login(newcomer, GUEST) is False  # right password, not examined
    node.now += 19
    assert await node.login(newcomer, GUEST) is False
    node.now += 2
    assert await node.login(newcomer, GUEST) is True  # the 20 seconds are over

    assert await node.login(LocalIdentity(), GUEST) is False  # the next one waits again
    assert node.status()["brake"]["ignored"] == 3
    events = [event for event, _detail in node.log()]
    assert events.count("brake_on") == 1
    assert events.count("login_refused") == 10  # what was not examined left no line


@pytest.mark.asyncio
async def test_the_brake_spares_the_administrator_and_ends_by_itself(node):
    admin = LocalIdentity()
    assert await node.login(admin, ADMIN) is True
    for _ in range(10):
        await node.login(LocalIdentity(), "a guess")
    assert node.status()["brake"]["active"] is True

    assert await node.login(admin, ADMIN) is True  # at once
    await node.login(LocalIdentity(), GUEST)  # ignored

    node.now += 901
    assert await node.login(LocalIdentity(), GUEST) is True
    assert node.status()["brake"]["active"] is False
    assert node.log()[-2:] == [
        ("brake_off", "1 request ignored while slowed down"),
        ("login", None),
    ]


@pytest.mark.asyncio
async def test_each_device_is_guarded_apart(node):
    """A room and the repeater are two devices: held off on one, a key is not on the other."""
    room = node.add_room()
    visitor = LocalIdentity()
    for _ in range(5):
        assert await node.login(visitor, "a guess", device=room) is False
    assert await node.login(visitor, "room-guest", device=room) is False  # blocked there

    assert await node.login(visitor, GUEST) is True  # the repeater never saw it fail
    assert node.status(room)["held"][0]["kind"] == "blocked"
    assert node.status()["held"] == []
    assert [event for event, _ in node.log(room)] == ["login_refused"] * 5 + ["blocked"]
    assert node.log() == [("login", None)]


@pytest.mark.asyncio
async def test_a_room_counts_its_own_logins(node):
    room = node.add_room()
    member = LocalIdentity()
    assert await node.login(member, "room-guest", device=room) is True
    rows = node.store.get_access_log(room.get_public_key().hex())
    assert [(r["event"], r["role"], r["identity_label"]) for r in rows] == [
        ("login", "read_write", "room-a")
    ]


@pytest.mark.asyncio
async def test_an_operator_lifts_a_block(node):
    stranger = LocalIdentity()
    for _ in range(5):
        await node.login(stranger, "a guess")
    assert await node.login(stranger, GUEST) is False

    key = node.repeater.get_public_key().hex()
    assert node.guard.unblock(key, stranger.get_public_key(), by="admin") is True
    assert node.guard.unblock(key, stranger.get_public_key(), by="admin") is False  # nothing left

    assert await node.login(stranger, GUEST) is True
    last = node.store.get_access_log(key, limit=2)[1]
    assert (last["event"], last["via"], last["actor"]) == ("unblocked", "web", "admin")
    assert last["detail"] == "block lifted; 1 request ignored meanwhile"


@pytest.mark.asyncio
async def test_a_ban_holds_until_lifted_even_across_a_restart(node, tmp_path):
    troublemaker = LocalIdentity()
    key = node.repeater.get_public_key().hex()
    assert await node.login(troublemaker, GUEST) is True

    assert node.guard.ban(key, troublemaker.get_public_key(), "keeps wiping the room", "admin")
    node.now += 10 * 24 * 3600  # ten days later
    assert await node.login(troublemaker, GUEST) is False
    assert await node.login(troublemaker, ADMIN) is False

    # The node restarts: the ban was stored, a block would not have been.
    again = LoginHelper(
        identity_manager=MagicMock(),
        packet_injector=node.injector,
        sqlite_handler=node.store,
        config=REPEATER,
    )
    again.register_identity("repeater", node.repeater, "repeater", REPEATER)
    node.helper, node.guard = again, again.guard
    assert await node.login(troublemaker, GUEST) is False
    (held,) = node.status()["held"]
    assert (held["kind"], held["reason"], held["by"], held["until"]) == (
        "banned",
        "keeps wiping the room",
        "admin",
        None,
    )

    assert again.guard.unblock(key, troublemaker.get_public_key(), by="admin") is True
    assert await node.login(troublemaker, GUEST) is True
    assert node.store.load_access_bans(key) == []


@pytest.mark.asyncio
async def test_switched_off_the_limit_goes_and_the_bans_stay(tmp_path):
    config = {
        "repeater": {
            "security": {
                "admin_password": ADMIN,
                "guest_password": GUEST,
                "login_guard": {"enabled": False},
            }
        }
    }
    node = _Node(tmp_path, config)
    stranger, banned = LocalIdentity(), LocalIdentity()
    for _ in range(12):
        await node.login(stranger, "a guess")
    assert await node.login(stranger, GUEST) is True  # never held off
    assert node.status()["enabled"] is False

    node.guard.ban(node.repeater.get_public_key().hex(), banned.get_public_key(), "", "admin")
    assert await node.login(banned, GUEST) is False
    # The log is kept all the same.
    assert [event for event, _ in node.log()].count("login_refused") == 12


@pytest.mark.asyncio
async def test_the_log_says_how_the_request_arrived(node):
    """Signal and hops when the radio heard it; nothing invented when it did not."""
    by_radio, inside = LocalIdentity(), LocalIdentity()
    await node.login(by_radio, GUEST, rssi=-97, snr=5.5)
    await node.login(inside, GUEST)  # handed over inside the node: no radio, no level

    inside_row, radio_row = node.store.get_access_log(node.repeater.get_public_key().hex())
    assert (radio_row["rssi"], radio_row["snr"], radio_row["hops"], radio_row["route"]) == (
        -97,
        5.5,
        0,
        "flood",
    )
    assert radio_row["client_pubkey"] == by_radio.get_public_key().hex()
    assert (radio_row["role"], radio_row["via"]) == ("guest", "radio")
    assert (inside_row["rssi"], inside_row["snr"]) == (None, None)


@pytest.mark.asyncio
async def test_a_room_given_a_new_key_keeps_its_log_and_its_bans(node):
    room = node.add_room()
    old_key = room.get_public_key().hex()
    visitor, banned = LocalIdentity(), LocalIdentity()
    await node.login(visitor, "room-guest", device=room)
    node.guard.ban(old_key, banned.get_public_key(), "spam", "admin")

    new_room = LocalIdentity()
    new_key = new_room.get_public_key().hex()
    node.helper.move_room_acl("room-a", old_key, new_key, "room-b")

    assert node.store.get_access_log(old_key) == []
    assert [row["event"] for row in node.store.get_access_log(new_key)] == ["banned", "login"]
    assert [row["client_pubkey"] for row in node.store.load_access_bans(new_key)] == [
        banned.get_public_key().hex()
    ]
    assert node.guard.status(new_key)["held"][0]["kind"] == "banned"


@pytest.mark.asyncio
async def test_a_deleted_room_takes_its_bans_with_it(node):
    room = node.add_room()
    key = room.get_public_key().hex()
    node.guard.ban(key, LocalIdentity().get_public_key(), "spam", "admin")

    node.helper.forget_identity_acl("room-a", key)

    assert node.store.load_access_bans(key) == []
    assert node.guard.status(key) is None
    # What happened stays written until it ages out.
    assert [row["event"] for row in node.store.get_access_log(key)] == ["banned"]


@pytest.mark.asyncio
async def test_commands_sent_by_radio_are_written_with_who_sent_them(tmp_path, monkeypatch):
    """ "What was done, and by whom": each console command, with any password masked."""
    from openhop_core.protocol import Identity

    from tests.test_cli_like_firmware import TXT_TYPE_CLI_DATA, _Air
    from tests.test_cli_like_firmware import _Dest as _TextDest

    air = _Air(tmp_path, monkeypatch)
    store = air.text.sqlite_handler
    key = air.node.get_public_key().hex()
    guard = LoginGuard(store=store)
    guard.register_device(key, "repeater", "repeater")
    air.text.access_guard = guard

    assert await air.ask("get role") == "> repeater"
    await air.ask("set guest.password hunter2-new")

    # A guest asks too: refused, no reply, and written.
    while True:
        guest = LocalIdentity()
        if guest.get_public_key()[0] not in (
            air.node.get_public_key()[0],
            air.admin.get_public_key()[0],
        ):
            break
    ok, _ = air.acl.authenticate_client(
        client_identity=Identity(guest.get_public_key()),
        shared_secret=Identity(guest.get_public_key()).calc_shared_secret(
            air.node.get_private_key()
        ),
        password="NODE-GUEST",  # this harness does not hand the new one to the access list
        timestamp=1,
        target_identity_hash=air.node.get_public_key()[0],
        target_identity_name="repeater",
        target_identity_config={**air.config, "type": "repeater"},
    )
    assert ok
    packet, _crc = PacketBuilder.create_text_message(
        _TextDest(air.node.get_public_key()),
        guest,
        "set name MINE-NOW",
        0,
        "direct",
        None,
        TXT_TYPE_CLI_DATA,
        air.stamp + 10,
    )
    replies = len(air.replies)
    await air.text.process_text_packet(packet)
    assert len(air.replies) == replies

    refused, masked, first = store.get_access_log(key)
    assert (first["event"], first["detail"], first["role"]) == (
        "command",
        "get role => > repeater",
        "admin",
    )
    assert first["client_pubkey"] == air.admin.get_public_key().hex()
    assert masked["detail"] == "set guest.password *** => OK"
    assert (refused["event"], refused["detail"], refused["role"]) == (
        "command_refused",
        "set name MINE-NOW",
        "guest",
    )
    assert refused["client_pubkey"] == guest.get_public_key().hex()
    assert "hunter2" not in str(store.get_access_log(key))


def test_the_limits_come_from_the_config_and_a_bad_value_keeps_the_default():
    settings = GuardSettings.from_config(
        {
            "repeater": {
                "security": {
                    "login_guard": {
                        "max_failures": 3,
                        "block_seconds": 60,
                        "window_seconds": "ten",
                        "brake_failures": 0,
                        "brake_interval_seconds": True,
                    }
                }
            }
        }
    )
    assert settings == GuardSettings(max_failures=3, block_seconds=60)
    assert GuardSettings.from_config({}) == GuardSettings()
    assert GuardSettings.from_config({"repeater": {"security": {"login_guard": "off"}}}).enabled


def test_a_log_begun_before_the_count_was_written_gains_the_column(tmp_path):
    """A node that upgrades keeps its lines; the older ones simply say nothing of a count."""
    import sqlite3

    first = SQLiteHandler(tmp_path)
    with sqlite3.connect(first.sqlite_path) as conn:
        conn.execute("ALTER TABLE access_log DROP COLUMN failures")  # as the table was
        conn.execute(
            "INSERT INTO access_log (timestamp, identity_pubkey, identity_label, event, via, detail)"
            " VALUES (1, 'aa', 'repeater', 'login_refused', 'radio', 'bad_password')"
        )

    upgraded = SQLiteHandler(tmp_path)
    upgraded.add_access_event(
        timestamp=2,
        identity_pubkey="aa",
        identity_label="repeater",
        event="login_refused",
        via="radio",
        detail="bad_password",
        failures=3,
    )
    assert [row["failures"] for row in upgraded.get_access_log("aa")] == [3, None]


def test_the_log_ages_out_and_is_capped(tmp_path, monkeypatch):
    import time

    store = SQLiteHandler(tmp_path)
    now = time.time()

    def add(age_days, detail):
        store.add_access_event(
            timestamp=now - age_days * 86400,
            identity_pubkey="AA" * 32,
            identity_label="repeater",
            event="login",
            via="radio",
            detail=detail,
        )

    add(91, "too old")
    for i in range(6):
        add(1, f"recent {i}")

    monkeypatch.setattr(sqlite_handler, "ACCESS_LOG_MAX_ROWS", 4)
    store.cleanup_old_data(days=31)

    kept = [row["detail"] for row in store.get_access_log("aa" * 32)]
    assert kept == ["recent 5", "recent 4", "recent 3", "recent 2"]
    assert [row["detail"] for row in store.get_access_log("aa" * 32, limit=2, before_id=6)] == [
        "recent 3",
        "recent 2",
    ]
