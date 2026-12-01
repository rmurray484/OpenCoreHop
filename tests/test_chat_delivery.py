"""A sent direct message is marked delivered when its ACK comes back (OpenCoreHop)."""

import sqlite3

import pytest

from repeater.data_acquisition.sqlite_handler import SQLiteHandler

ME = bytes([0x37]) + bytes(31)
OTHER = bytes([0x38]) + bytes(31)
ALICE = bytes([0xA1]) * 32


def _send(db, *, ack, companion=ME, channel=None):
    db.companion_record_history(
        companion,
        {
            "sender_key": companion,
            "recipient_key": b"" if channel is not None else ALICE,
            "txt_type": 0,
            "timestamp": 1,
            "text": "hello",
            "is_channel": channel is not None,
            "channel_idx": channel or 0,
            "expected_ack": ack,
        },
    )
    return db.chat_last_history_id(companion)


def _row(db, companion, row_id):
    return next(r for r in db.companion_load_history(companion, 0, 500) if r["id"] == row_id)


@pytest.fixture
def db(tmp_path):
    return SQLiteHandler(tmp_path)


def test_a_sent_message_starts_unconfirmed(db):
    row = _row(db, ME, _send(db, ack=0x1234))
    assert row["acked_at"] is None and row["ack_trip_ms"] is None


def test_the_ack_marks_the_message_delivered_with_its_trip_time(db):
    row_id = _send(db, ack=0x1234)
    assert db.companion_record_ack(ME, 0x1234, 1850) is True
    row = _row(db, ME, row_id)
    assert row["acked_at"] is not None and row["ack_trip_ms"] == 1850
    assert db.companion_history_acks(ME, row_id) == {
        row_id: {"acked_at": row["acked_at"], "ack_trip_ms": 1850}
    }


def test_an_unknown_ack_marks_nothing(db):
    row_id = _send(db, ack=0x1234)
    assert db.companion_record_ack(ME, 0x9999, 10) is False
    assert _row(db, ME, row_id)["acked_at"] is None
    assert db.companion_history_acks(ME, 0) == {}


def test_only_the_newest_message_with_that_ack_is_marked(db):
    first = _send(db, ack=0x1234)
    second = _send(db, ack=0x1234)
    db.companion_record_ack(ME, 0x1234, 5)
    assert _row(db, ME, first)["acked_at"] is None
    assert _row(db, ME, second)["acked_at"] is not None
    # A second ACK does not overwrite the first; it confirms the older message.
    stamp = _row(db, ME, second)["acked_at"]
    db.companion_record_ack(ME, 0x1234, 99)
    assert _row(db, ME, second)["acked_at"] == stamp
    assert _row(db, ME, second)["ack_trip_ms"] == 5
    assert _row(db, ME, first)["ack_trip_ms"] == 99


def test_another_companions_message_is_left_alone(db):
    mine = _send(db, ack=0x1234)
    theirs = _send(db, ack=0x1234, companion=OTHER)
    db.companion_record_ack(ME, 0x1234, 5)
    assert _row(db, ME, mine)["acked_at"] is not None
    assert _row(db, OTHER, theirs)["acked_at"] is None
    assert db.companion_history_acks(OTHER, 0) == {}


def test_a_channel_message_is_never_marked(db):
    row_id = _send(db, ack=0x1234, channel=1)
    assert db.companion_record_ack(ME, 0x1234, 5) is False
    assert _row(db, ME, row_id)["acked_at"] is None


def test_acks_are_read_from_a_cursor(db):
    first = _send(db, ack=1)
    second = _send(db, ack=2)
    db.companion_record_ack(ME, 1, 5)
    db.companion_record_ack(ME, 2, 6)
    assert set(db.companion_history_acks(ME, first)) == {first, second}
    assert set(db.companion_history_acks(ME, second)) == {second}


def test_a_history_table_from_before_gets_the_columns(tmp_path):
    db = SQLiteHandler(tmp_path)
    _send(db, ack=7)
    with sqlite3.connect(db.sqlite_path) as conn:
        conn.execute("ALTER TABLE companion_message_history DROP COLUMN acked_at")
        conn.execute("ALTER TABLE companion_message_history DROP COLUMN ack_trip_ms")
        conn.execute(
            "DELETE FROM migrations WHERE migration_name = 'add_companion_message_history_ack'"
        )
    again = SQLiteHandler(tmp_path)
    # What was sent before ACKs were kept has an unknown delivery, not a failed one.
    assert _row(again, ME, 1)["ack_trip_ms"] == -1
    assert again.companion_record_ack(ME, 7, 3) is False
    new = _send(again, ack=7)
    assert again.companion_record_ack(ME, 7, 3) is True
    assert _row(again, ME, new)["ack_trip_ms"] == 3
