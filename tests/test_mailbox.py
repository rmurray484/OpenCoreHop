"""Private messages kept for a node that is away: what is kept, what is not, and when it goes out again."""

import asyncio
import json

import pytest

from repeater import mailbox
from repeater.mailbox import Mailbox, prepare_for_replay

TXT, ACK, PATH, ADVERT = 2, 3, 8, 4


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class Sender:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    async def __call__(self, row):
        self.sent.append(row["hash"])
        return self.ok


@pytest.fixture(autouse=True)
def no_spacing(monkeypatch):
    monkeypatch.setattr(mailbox, "SPACING_SECONDS", 0)
    monkeypatch.setattr(mailbox, "STAGGER_SECONDS", 0)


def make(tmp_path, clock=None, sender=None, config=None, infrastructure=(), local=("0A",)):
    return Mailbox(
        config if config is not None else {"mailbox": {"enabled": True}},
        tmp_path,
        sender or Sender(),
        infrastructure_hashes=lambda: infrastructure,
        local_hashes=lambda: local,
        clock=clock or Clock(),
    )


def message(src="A1", dst="B2", raw="aa01", length=40, received=True, **more):
    return {
        "type": TXT,
        "route": 1,
        "src_hash": src,
        "dst_hash": dst,
        "raw_packet": raw,
        "packet_hash": ("h" + raw) if raw else None,
        "length": length,
        "rssi": -90 if received else None,
        "snr": 5.0 if received else None,
        "transmitted": True,
        "is_duplicate": False,
        **more,
    }


def heard(src, kind=ADVERT, dst=None):
    return {"type": kind, "src_hash": src, "dst_hash": dst, "rssi": -100, "transmitted": False}


def step(box):
    return asyncio.run(box.step())


def settle(box, clock):
    clock.now += mailbox.SETTLE_SECONDS + 1
    step(box)


def held(box):
    return [(row["from"], row["to"], row["state"], row["attempts"]) for row in box.status()["held"]]


def test_it_is_off_unless_turned_on(tmp_path):
    clock = Clock()
    box = make(tmp_path, clock=clock, config={})
    box.observe(message())
    settle(box, clock)
    assert box.status()["enabled"] is False and held(box) == []
    assert mailbox.settings({"mailbox": {"enabled": True, "keep_days": 999}}) == {"enabled": True, "keep_days": 30}
    assert mailbox.settings({"mailbox": {"enabled": "yes", "keep_days": "x"}}) == {"enabled": False, "keep_days": 7}


def test_a_message_for_a_node_that_looks_away_is_kept_and_written(tmp_path):
    clock = Clock()
    box = make(tmp_path, clock=clock)
    box.observe(message())
    step(box)
    assert held(box) == [] and box.status()["settling"] == 1
    settle(box, clock)
    assert held(box) == [("A1", "B2", "waiting", 0)]
    box.save()
    stored = json.loads((tmp_path / "mailbox.json").read_text())
    assert [(r["src"], r["dst"], r["raw"]) for r in stored["held"]] == [("A1", "B2", "aa01")]
    assert (tmp_path / "mailbox.json").stat().st_mode & 0o777 == 0o600


def test_a_node_heard_a_moment_before_and_silent_since_has_just_gone_away(tmp_path):
    clock = Clock()
    box = make(tmp_path, clock=clock)
    box.observe(heard("B2"))
    clock.now += 60
    box.observe(message())
    settle(box, clock)
    assert held(box) == [("A1", "B2", "waiting", 0)]
    # Having been heard before the message does not send it out again.
    assert step(box) == 0


def test_a_sign_of_delivery_within_the_window_means_nothing_is_kept(tmp_path):
    for sign in (heard("B2", PATH, dst="A1"), heard(None, ACK), heard("B2")):
        clock = Clock()
        box = make(tmp_path, clock=clock)
        box.observe(message())
        clock.now += 20
        box.observe(sign)
        settle(box, clock)
        assert held(box) == [], sign


def test_an_acknowledgement_long_after_the_message_is_not_credited_to_it(tmp_path):
    clock = Clock()
    box = make(tmp_path, clock=clock)
    box.observe(message())
    clock.now += mailbox.ACK_WAIT_SECONDS + 30
    box.observe(heard(None, ACK))
    settle(box, clock)
    assert held(box) == [("A1", "B2", "waiting", 0)]


def test_the_retries_of_a_message_count_once_but_two_messages_are_two(tmp_path):
    clock = Clock()
    box = make(tmp_path, clock=clock)
    for attempt in range(4):
        box.observe(message(raw=f"aa0{attempt}", length=40))
        clock.now += 15
    box.observe(message(raw="bb00", length=72))
    settle(box, clock)
    rows = box.status()["held"]
    assert len(rows) == 2
    box.save()
    kept = [r["raw"] for r in json.loads((tmp_path / "mailbox.json").read_text())["held"]]
    assert kept == ["aa03", "bb00"]


def test_administration_and_what_is_for_this_node_are_never_kept(tmp_path):
    clock = Clock()
    box = make(tmp_path, clock=clock, infrastructure=("58", "6e"), local=("0A", "37"))
    box.observe(message(src="58", dst="B2", raw="01"))  # a repeater answering a command
    box.observe(message(src="A1", dst="6E", raw="02"))  # a post to a room server
    box.observe(message(src="A1", dst="37", raw="03"))  # for a companion of this node
    box.observe(message(src="A1", dst="B2", raw="04", transmitted=False))  # overheard, not relayed
    box.observe(message(src="A1", dst="B2", raw="05", is_duplicate=True))
    box.observe(message(src=None, dst="B2", raw="06"))
    box.observe(message(src="A1", dst="B2", raw=None))
    box.observe({"type": TXT})
    box.observe(None)
    settle(box, clock)
    assert held(box) == []
    # A message written on this node for a node that is away is kept like any other.
    box.observe(message(src="37", dst="B2", raw="07", received=False))
    settle(box, clock)
    assert held(box) == [("37", "B2", "waiting", 0)]


def test_a_kept_message_goes_out_when_its_destination_is_heard_and_is_done_when_the_path_comes_back(tmp_path):
    clock, sender = Clock(), Sender()
    box = make(tmp_path, clock=clock, sender=sender)
    box.observe(message())
    settle(box, clock)
    clock.now += 7200
    assert step(box) == 0 and sender.sent == []
    box.observe(heard("B2"))
    assert step(box) == 1 and sender.sent == ["haa01"]
    assert held(box) == [("A1", "B2", "sent", 1)]
    # What this node just sent comes back through the recorder: it is not a new message.
    box.observe(message(raw="aa01ff", packet_hash="haa01", received=False))
    clock.now += 5
    box.observe(heard("B2", PATH, dst="A1"))
    assert held(box) == [] and box.status()["delivered"] == 1
    settle(box, clock)
    assert held(box) == [] and sender.sent == ["haa01"]


def test_without_an_acknowledgement_it_waits_for_the_next_time_the_node_is_heard(tmp_path):
    clock, sender = Clock(), Sender()
    box = make(tmp_path, clock=clock, sender=sender)
    box.observe(message())
    settle(box, clock)
    box.observe(heard("B2"))
    step(box)
    clock.now += mailbox.ACK_WAIT_SECONDS + 1
    step(box)
    assert held(box) == [("A1", "B2", "waiting", 1)]
    # Not again until the node is heard once more, and not too soon.
    clock.now += 60
    assert step(box) == 0
    box.observe(heard("B2"))
    assert step(box) == 0
    clock.now += mailbox.RETRY_AFTER_SECONDS
    assert step(box) == 1 and len(sender.sent) == 2
    # An acknowledgement right after the second try settles it.
    clock.now += 3
    box.observe(heard(None, ACK))
    assert held(box) == [] and box.status()["delivered"] == 1


def test_it_gives_up_after_too_many_tries_or_too_many_days(tmp_path):
    clock, sender = Clock(), Sender()
    box = make(tmp_path, clock=clock, sender=sender)
    box.observe(message())
    settle(box, clock)
    for _ in range(mailbox.MAX_ATTEMPTS):
        clock.now += mailbox.RETRY_AFTER_SECONDS + 1
        box.observe(heard("B2"))
        step(box)
    clock.now += mailbox.ACK_WAIT_SECONDS + 1
    step(box)
    assert held(box) == [] and box.status()["expired"] == 1 and len(sender.sent) == mailbox.MAX_ATTEMPTS

    clock2 = Clock()
    box2 = make(tmp_path / "b", clock=clock2, config={"mailbox": {"enabled": True, "keep_days": 2}})
    box2.observe(message())
    settle(box2, clock2)
    clock2.now += 2 * 86400 + 1
    step(box2)
    assert held(box2) == [] and box2.status()["expired"] == 1


def test_two_repeaters_that_keep_the_same_message_do_not_both_send_it(tmp_path, monkeypatch):
    monkeypatch.setattr(mailbox, "STAGGER_SECONDS", 10)
    monkeypatch.setattr(mailbox.random, "uniform", lambda low, high: high)
    clock, sender = Clock(), Sender()
    box = make(tmp_path, clock=clock, sender=sender)
    box.observe(message())
    settle(box, clock)
    box.observe(heard("B2"))
    # It waits its random moment before sending.
    assert step(box) == 0 and sender.sent == []
    # Meanwhile the other repeater sends the very same message: this one stands back.
    clock.now += 4
    box.observe(message(raw="aa01ee", packet_hash="haa01"))
    assert held(box) == [("A1", "B2", "sent", 0)]
    clock.now += 10
    assert step(box) == 0 and sender.sent == []
    # The destination answers the sender: delivered, without this repeater having sent anything.
    box.observe(heard("B2", PATH, dst="A1"))
    assert held(box) == [] and box.status()["delivered"] == 1 and sender.sent == []


def test_when_the_other_repeater_gets_no_answer_this_one_takes_its_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(mailbox, "STAGGER_SECONDS", 10)
    monkeypatch.setattr(mailbox.random, "uniform", lambda low, high: high)
    clock, sender = Clock(), Sender()
    box = make(tmp_path, clock=clock, sender=sender)
    box.observe(message())
    settle(box, clock)
    box.observe(heard("B2"))
    step(box)
    box.observe(message(raw="aa01ee", packet_hash="haa01"))
    clock.now += mailbox.ACK_WAIT_SECONDS + 1
    step(box)
    assert held(box) == [("A1", "B2", "waiting", 0)]
    clock.now += mailbox.RETRY_AFTER_SECONDS
    box.observe(heard("B2"))
    step(box)
    clock.now += 11
    assert step(box) == 1 and sender.sent == ["haa01"]


def ack_of(code):
    return {"type": ACK, "rssi": -40, "transmitted": False, "payload": code + "00c9"}


def test_a_message_written_on_this_node_is_done_only_by_its_own_acknowledgement(tmp_path):
    clock, sender = Clock(), Sender()
    box = make(tmp_path, clock=clock, sender=sender, local=("0A", "BF"))
    # The expected acknowledgement 0xD5A889ED travels on the air as ed 89 a8 d5.
    box.note_sent(bytes.fromhex("bfd1"), bytes.fromhex("8e01"), 0xD5A889ED)
    box.observe(message(src="BF", dst="8E", received=False))
    # Somebody else's acknowledgement goes by: it is not taken for this message's.
    clock.now += 5
    box.observe(ack_of("11223344"))
    settle(box, clock)
    assert held(box) == [("BF", "8E", "waiting", 0)]

    box.observe(heard("8E"))
    step(box)
    assert held(box) == [("BF", "8E", "sent", 1)]
    clock.now += 2
    box.observe(ack_of("11223344"))
    assert held(box) == [("BF", "8E", "sent", 1)]
    box.observe(ack_of("ed89a8d5"))
    assert held(box) == [] and box.status()["delivered"] == 1


def test_the_note_and_the_packet_pair_up_in_either_order_and_survive_a_restart(tmp_path):
    clock = Clock()
    box = make(tmp_path, clock=clock, local=("0A", "BF"))
    box.observe(message(src="BF", dst="8E", received=False))
    clock.now += 1
    box.note_sent(bytes.fromhex("bf"), bytes.fromhex("8e"), bytes.fromhex("ed89a8d5"))
    # A note for another pair, or a late one, changes nothing; bad values are ignored.
    box.note_sent(bytes.fromhex("bf"), bytes.fromhex("77"), 5)
    box.note_sent(None, None, None)
    box.note_sent(bytes.fromhex("bf"), bytes.fromhex("8e"), 0)
    settle(box, clock)
    asyncio.run(box.stop())
    again = make(tmp_path, clock=clock, local=("0A", "BF"))
    # Its own acknowledgement settles it even though this box has not sent it again yet.
    again.observe(ack_of("ed89a8d5"))
    assert held(again) == [] and again.status()["delivered"] == 1


def test_a_relayed_message_never_takes_the_acknowledgement_of_a_local_one(tmp_path):
    clock = Clock()
    box = make(tmp_path, clock=clock, local=("0A", "BF"))
    box.note_sent(bytes.fromhex("bf"), bytes.fromhex("8e"), 0xD5A889ED)
    # Relayed, between the same two hashes by coincidence: no acknowledgement is known for it.
    box.observe(message(src="BF", dst="8E", received=True))
    settle(box, clock)
    again = json.loads(json.dumps(box.status()))
    assert [r["state"] for r in again["held"]] == ["waiting"]
    box.save()
    assert json.loads((tmp_path / "mailbox.json").read_text())["held"][0]["ack"] is None


def test_a_send_that_fails_counts_as_a_try_and_the_message_stays(tmp_path):
    clock, sender = Clock(), Sender(ok=False)
    box = make(tmp_path, clock=clock, sender=sender)
    box.observe(message())
    settle(box, clock)
    box.observe(heard("B2"))
    assert step(box) == 0
    assert held(box) == [("A1", "B2", "waiting", 1)]


def test_the_box_survives_a_restart_and_can_be_emptied_by_hand(tmp_path):
    clock = Clock()
    box = make(tmp_path, clock=clock)
    box.observe(message())
    box.observe(message(src="C3", dst="D4", raw="cc01"))
    settle(box, clock)
    asyncio.run(box.stop())

    again = make(tmp_path, clock=clock, sender=Sender())
    assert sorted(held(again)) == [("A1", "B2", "waiting", 0), ("C3", "D4", "waiting", 0)]
    # The same packet heard again after the restart is still not a new message.
    again.observe(message())
    settle(again, clock)
    assert len(held(again)) == 2
    first = again.status()["held"][0]["id"]
    assert again.forget(first) is True and again.forget(first) is False
    assert len(held(again)) == 1


def test_a_full_box_refuses_rather_than_growing(tmp_path, monkeypatch):
    monkeypatch.setattr(mailbox, "MAX_HELD_PER_DESTINATION", 2)
    clock = Clock()
    box = make(tmp_path, clock=clock)
    for i in range(4):
        box.observe(message(raw=f"aa{i}", length=40 + i))
    settle(box, clock)
    assert len(held(box)) == 2


def test_a_broken_file_does_not_stop_the_node(tmp_path):
    (tmp_path / "mailbox.json").write_text("{not json")
    assert held(make(tmp_path)) == []
    (tmp_path / "mailbox.json").write_text(json.dumps({"held": [{"t": 1}, "x", {"t": 2, "src": "A1", "dst": "B2", "raw": "aa"}]}))
    assert [row[:2] for row in held(make(tmp_path))] == [("A1", "B2")]


# -- the path a packet gets when it goes out again -----------------------------


class Packet:
    def __init__(self, flood, path, size=1):
        self._flood = flood
        self.path = bytearray(path)
        self.path_len = None
        self._size = size

    def get_path_hash_size(self):
        return self._size

    def is_route_flood(self):
        return self._flood

    def is_route_direct(self):
        return not self._flood


def encode(size, hops):
    return (size, hops)


def test_a_flood_gets_this_node_at_the_end_of_its_path():
    packet = Packet(True, b"\x11\x22")
    assert prepare_for_replay(packet, b"\x0a\xbc\xaf", encode) is True
    assert bytes(packet.path) == b"\x11\x22\x0a" and packet.path_len == (1, 3)
    wide = Packet(True, b"", size=3)
    assert prepare_for_replay(wide, b"\x0a\xbc\xaf", encode) is True
    assert bytes(wide.path) == b"\x0a\xbc\xaf" and wide.path_len == (3, 1)
    assert prepare_for_replay(Packet(True, bytes(63)), b"\x0a", encode) is False


def test_a_direct_packet_loses_its_first_hop_when_that_hop_is_this_node():
    packet = Packet(False, b"\x0a\x58")
    assert prepare_for_replay(packet, b"\x0a\xbc\xaf", encode) is True
    assert bytes(packet.path) == b"\x58" and packet.path_len == (1, 1)
    assert prepare_for_replay(Packet(False, b"\x58\x0a"), b"\x0a", encode) is False
    assert prepare_for_replay(Packet(False, b""), b"\x0a", encode) is False


# -- the endpoints -------------------------------------------------------------

import cherrypy  # noqa: E402

from repeater.web.mailbox_endpoints import MailboxAPIEndpoints  # noqa: E402


class Manager:
    def __init__(self, ok=True):
        self.ok = ok

    def save_to_file(self):
        return self.ok


class Api:
    def __init__(self, box, config, manager=None):
        storage = type("S", (), {"get_neighbors": lambda self: {"b2" + "0" * 62: {"node_name": "Tablet"}, "ff" * 32: {"node_name": "Other"}}})()
        identities = type("I", (), {"list_identities": lambda self: [{"hash": "0xA1", "name": "Console"}]})()
        handler = type("H", (), {"storage": storage})()
        self.daemon_instance = type("D", (), {"mailbox": box, "repeater_handler": handler, "identity_manager": identities})()
        self.config = config
        self.config_manager = manager or Manager()


@pytest.fixture
def request_as():
    def set_request(method, body=None):
        cherrypy.request.method = method
        cherrypy.request.json = body
        cherrypy.response.status = None

    yield set_request
    cherrypy.request.method = "GET"
    cherrypy.request.json = None
    cherrypy.response.status = None


def test_the_listing_says_who_is_waited_for_and_never_what_was_written(tmp_path, request_as):
    clock = Clock()
    config = {"mailbox": {"enabled": True}}
    box = make(tmp_path, clock=clock, config=config)
    box.observe(message(raw="c0ffee"))
    settle(box, clock)
    request_as("GET")
    out = MailboxAPIEndpoints(Api(box, config)).index()
    assert out["available"] is True and out["enabled"] is True
    assert [(r["from"], r["to"], r["state"]) for r in out["held"]] == [("A1", "B2", "waiting")]
    assert out["names"] == {"B2": ["Tablet"], "A1": ["Console"]}
    assert "c0ffee" not in json.dumps(out)
    assert MailboxAPIEndpoints(Api(None, {})).index()["available"] is False


def test_settings_and_forgetting_by_hand(tmp_path, request_as):
    clock = Clock()
    config = {}
    box = make(tmp_path, clock=clock, config=config)
    manager = Manager()
    endpoints = MailboxAPIEndpoints(Api(box, config, manager))
    for bad in (None, {"enabled": 1}, {"enabled": True, "keep_days": 0}, {"enabled": True, "keep_days": 2.5}):
        request_as("POST", bad)
        assert endpoints.settings()["success"] is False and cherrypy.response.status == 400
    request_as("POST", {"enabled": True, "keep_days": 3})
    assert endpoints.settings() == {"success": True, "enabled": True, "keep_days": 3}
    assert config == {"mailbox": {"enabled": True, "keep_days": 3}}
    manager.ok = False
    request_as("POST", {"enabled": False})
    assert endpoints.settings()["success"] is False and cherrypy.response.status == 500
    assert config["mailbox"]["enabled"] is True

    box.observe(message())
    settle(box, clock)
    kept = box.status()["held"][0]["id"]
    request_as("POST", {"id": kept + 99})
    assert endpoints.forget()["success"] is False and cherrypy.response.status == 404
    request_as("POST", {"id": kept})
    assert endpoints.forget() == {"success": True}
    assert box.status()["held"] == []
