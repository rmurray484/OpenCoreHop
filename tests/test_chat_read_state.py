"""Read marks of the console's chat are kept by the node, so every screen agrees (OpenCoreHop)."""

from types import SimpleNamespace

import cherrypy
import pytest

from repeater.data_acquisition.sqlite_handler import SQLiteHandler
from repeater.web.companion_endpoints import CompanionAPIEndpoints

ME = bytes([0x37]) + bytes(31)
ALICE = bytes([0xA1]) * 32
BOB = bytes([0xB2]) * 32


def _receive(db, sender, *, channel=None, text="hello"):
    db.companion_record_history(
        ME,
        {
            "sender_key": sender,
            "recipient_key": ME,
            "txt_type": 0,
            "timestamp": 1,
            "text": text,
            "is_channel": channel is not None,
            "channel_idx": channel or 0,
        },
    )
    return db.chat_last_history_id(ME)


@pytest.fixture
def db(tmp_path):
    handler = SQLiteHandler(tmp_path)
    if not hasattr(handler, "companion_record_history"):
        pytest.skip("history recording not available")
    return handler


def test_what_was_there_before_the_chat_opened_is_not_unread(db):
    _receive(db, ALICE)
    _receive(db, ALICE)
    assert db.chat_read_state(ME) == {"*": 2}
    assert db.chat_unread_counts(ME) == {}


def test_new_messages_are_unread_per_conversation(db):
    db.chat_read_state(ME)
    _receive(db, ALICE)
    _receive(db, ALICE)
    _receive(db, BOB)
    _receive(db, bytes(32), channel=2)
    _receive(db, ME, channel=2)  # what the companion sent itself is never unread
    assert db.chat_unread_counts(ME) == {
        "dm:" + ALICE.hex(): 2,
        "dm:" + BOB.hex(): 1,
        "ch:2": 1,
    }


def test_marking_read_clears_only_that_conversation_up_to_that_message(db):
    db.chat_read_state(ME)
    first = _receive(db, ALICE)
    _receive(db, ALICE)
    _receive(db, BOB)
    db.chat_mark_read(ME, "dm:" + ALICE.hex(), first)
    assert db.chat_unread_counts(ME) == {"dm:" + ALICE.hex(): 1, "dm:" + BOB.hex(): 1}


def test_a_mark_never_goes_back_and_never_runs_ahead_of_history(db):
    db.chat_read_state(ME)
    _receive(db, ALICE)
    last = _receive(db, ALICE)
    key = "dm:" + ALICE.hex()
    assert db.chat_mark_read(ME, key, 10**9)[key] == last
    assert db.chat_mark_read(ME, key, 1)[key] == last
    _receive(db, ALICE)
    assert db.chat_unread_counts(ME) == {key: 1}


def test_marks_are_shared_by_every_reader_and_survive_a_restart(db, tmp_path):
    db.chat_read_state(ME)
    last = _receive(db, ALICE)
    db.chat_mark_read(ME, "dm:" + ALICE.hex(), last)
    other_screen = SQLiteHandler(tmp_path)
    assert other_screen.chat_unread_counts(ME) == {}
    assert other_screen.chat_read_state(ME)["dm:" + ALICE.hex()] == last


def test_marks_do_not_touch_the_companion_protocol_prefs(db):
    db.companion_save_prefs("0x37", {"node_name": "kept"})
    db.chat_read_state(ME)
    db.chat_mark_read(ME, "ch:0", _receive(db, bytes(32), channel=0))
    assert db.companion_load_prefs("0x37") == {"node_name": "kept"}


def test_marks_stay_bounded(db, monkeypatch):
    monkeypatch.setattr(SQLiteHandler, "CHAT_READ_MAX_CONVERSATIONS", 6)
    db.chat_read_state(ME)
    for i in range(20):
        sender = bytes([i + 1]) * 32
        db.chat_mark_read(ME, "dm:" + sender.hex(), _receive(db, sender))
    state = db.chat_read_state(ME)
    assert len(state) <= 9
    assert db.chat_unread_counts(ME) == {}  # folded marks became the baseline, nothing reappears


# --- endpoints ------------------------------------------------------------------------


def _api(db, history=True):
    bridge = SimpleNamespace(
        get_public_key=lambda: ME,
        message_history=history,
        prefs=SimpleNamespace(node_name="HQ"),
    )
    daemon = SimpleNamespace(
        companion_bridges={0x37: bridge},
        repeater_handler=SimpleNamespace(storage=SimpleNamespace(sqlite_handler=db)),
    )
    api = CompanionAPIEndpoints(daemon_instance=daemon)
    api._get_bridge = lambda **kwargs: bridge
    return api


def test_unread_endpoint_totals_companions_with_history(db):
    db.chat_read_state(ME)
    _receive(db, ALICE)
    _receive(db, bytes(32), channel=1)
    answer = CompanionAPIEndpoints.unread.__wrapped__(_api(db))["data"]
    assert answer["total"] == 2
    assert answer["companions"][0]["conversations"] == {"dm:" + ALICE.hex(): 1, "ch:1": 1}
    assert CompanionAPIEndpoints.unread.__wrapped__(_api(db, history=False))["data"] == {
        "companions": [],
        "total": 0,
    }


def test_read_state_is_refused_without_history(db):
    with pytest.raises(cherrypy.HTTPError) as refused:
        CompanionAPIEndpoints.read_state.__wrapped__(_api(db, history=False))
    assert refused.value.status == 404


@pytest.mark.parametrize(
    "body",
    [
        {"conversation": "dm:xyz", "id": 1},
        {"conversation": "ch:1; DROP", "id": 1},
        {"conversation": "*", "id": 1},
        {"conversation": "ch:1", "id": "soon"},
        {"conversation": "ch:1", "id": -4},
        {"id": 1},
    ],
)
def test_mark_read_validates_its_input(db, body, monkeypatch):
    api = _api(db)
    api._require_post = lambda: None
    api._get_json_body = lambda: body
    with pytest.raises(cherrypy.HTTPError) as refused:
        CompanionAPIEndpoints.mark_read.__wrapped__(api)
    assert refused.value.status == 400


def test_mark_read_endpoint_moves_the_mark(db):
    db.chat_read_state(ME)
    last = _receive(db, bytes(32), channel=1)
    api = _api(db)
    api._require_post = lambda: None
    api._get_json_body = lambda: {"conversation": "ch:1", "id": last}
    assert CompanionAPIEndpoints.mark_read.__wrapped__(api)["data"]["seen"]["ch:1"] == last
    assert db.chat_unread_counts(ME) == {}
