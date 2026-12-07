"""The links to the neighbours, measured on a schedule: off by default, both directions kept, gaps visible."""

import asyncio
import json

import cherrypy
import pytest

from repeater import link_watch
from repeater.link_watch import LinkWatch
from repeater.web.link_watch_endpoints import LinkWatchAPIEndpoints

BAIE = "58" * 32
OTHER = "ab" * 32
OURS = "0a" * 32


class Discovery:
    """Stands in for DiscoveryHelper: answers with what the test queued."""

    def __init__(self, rounds=None, fail=False):
        self.rounds = list(rounds or [])
        self.fail = fail
        self.sessions = {}
        self.created = []

    def cleanup_sessions(self):
        pass

    def create_session(self, **kwargs):
        sid = f"s{len(self.created)}"
        self.created.append(kwargs)
        self.sessions[sid] = {"status": "created", **kwargs}
        return {"session_id": sid}

    async def execute_session(self, sid):
        session = self.sessions[sid]
        if self.fail:
            session["status"] = "error"
            return
        for result in self.rounds.pop(0) if self.rounds else []:
            session["result_enricher"](dict(result))
        session["status"] = "completed"

    def get_session_snapshot(self, sid):
        return {"status": self.sessions[sid]["status"]}


def answer(key, they, we, rssi):
    return {"pub_key": key, "inbound_snr": they, "response_snr": we, "rssi": rssi, "node_type": 2}


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def make(tmp_path, config=None, discovery=None, clock=None, grace=0.0):
    return LinkWatch(
        config if config is not None else {"link_watch": {"enabled": True}},
        discovery if discovery is not None else Discovery(),
        tmp_path,
        local_pubkey=lambda: OURS,
        clock=clock or Clock(),
        startup_grace_seconds=grace,
    )


def test_it_is_off_unless_turned_on_and_the_interval_stays_within_bounds():
    assert link_watch.settings({}) == {"enabled": False, "interval_minutes": 60}
    assert link_watch.settings(None)["enabled"] is False
    assert link_watch.settings({"link_watch": "yes"})["enabled"] is False
    assert link_watch.settings({"link_watch": {"enabled": "true"}})["enabled"] is False
    assert link_watch.settings({"link_watch": {"enabled": True, "interval_minutes": 1}}) == {
        "enabled": True,
        "interval_minutes": 10,
    }
    assert (
        link_watch.settings({"link_watch": {"interval_minutes": 99999}})["interval_minutes"] == 1440
    )
    assert link_watch.settings({"link_watch": {"interval_minutes": "x"}})["interval_minutes"] == 60


def test_the_decoding_limit_follows_the_spreading_factor():
    assert link_watch.snr_limit_db(7) == -7.5
    assert link_watch.snr_limit_db(12) == -20.0
    assert link_watch.snr_limit_db(None) is None
    assert link_watch.snr_limit_db(3) is None


def test_a_measurement_keeps_both_directions_and_leaves_ourselves_out(tmp_path):
    discovery = Discovery([[answer(BAIE.upper(), 6.25, 0.75, -112), answer(OURS, 9, 9, -30)]])
    watch = make(tmp_path, discovery=discovery)
    row = asyncio.run(watch.measure())
    assert row == {
        "t": 1_800_000_000,
        "sent": True,
        "nodes": [{"key": BAIE, "they": 6.2, "we": 0.8, "rssi": -112}],
    }
    assert discovery.created[0]["filter_mask"] == 4
    assert discovery.created[0]["prefix_only"] is False
    written = (tmp_path / "link_watch.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in written] == [row]


def test_a_repeater_that_does_not_answer_leaves_a_gap_not_a_made_up_value(tmp_path):
    clock = Clock()
    discovery = Discovery(
        [[answer(BAIE, 6, 1, -112), answer(OTHER, 3, 2, -100)], [answer(OTHER, 3, 2, -100)], []]
    )
    watch = make(tmp_path, discovery=discovery, clock=clock)
    for _ in range(3):
        asyncio.run(watch.measure())
        clock.now += 3600
    keys = [[n["key"] for n in row["nodes"]] for row in watch.history()]
    assert keys == [[BAIE, OTHER], [OTHER], []]
    assert all(row["sent"] for row in watch.history())


def test_a_request_that_could_not_be_sent_is_said_so(tmp_path):
    watch = make(tmp_path, discovery=Discovery(fail=True))
    row = asyncio.run(watch.measure())
    assert row["sent"] is False and row["nodes"] == []


def test_the_schedule_waits_for_the_grace_then_follows_the_interval(tmp_path):
    clock = Clock()
    config = {"link_watch": {"enabled": True, "interval_minutes": 30}}
    watch = make(tmp_path, config=config, clock=clock, grace=300.0)
    assert watch.next_time() == clock.now + 300
    clock.now += 400
    asyncio.run(watch.measure())
    assert watch.next_time() == clock.now + 1800
    # Changed while running: taken into account without a restart.
    config["link_watch"]["interval_minutes"] = 120
    assert watch.next_time() == clock.now + 7200
    config["link_watch"]["enabled"] = False
    assert watch.next_time() is None


def test_nothing_is_scheduled_without_a_way_to_send(tmp_path):
    watch = LinkWatch({"link_watch": {"enabled": True}}, None, tmp_path, clock=Clock())
    assert watch.next_time() is None
    assert asyncio.run(watch.measure()) is None
    assert "allow_discovery" in watch.may_measure_now()


def test_the_history_survives_a_restart_and_old_or_broken_lines_are_dropped(tmp_path):
    clock = Clock()
    path = tmp_path / "link_watch.jsonl"
    old = {"t": clock.now - 91 * 86400, "sent": True, "nodes": []}
    recent = {
        "t": clock.now - 3600,
        "sent": True,
        "nodes": [{"key": BAIE, "they": 6.0, "we": 1.0, "rssi": -112}],
    }
    path.write_text(json.dumps(old) + "\n" + "not json\n" + '{"x":1}\n' + json.dumps(recent) + "\n")
    watch = make(tmp_path, clock=clock)
    assert watch.history() == [recent]
    assert [json.loads(line) for line in path.read_text().splitlines()] == [recent]
    # The next one is due an interval after the kept one, not at once.
    assert watch.next_time() == recent["t"] + 3600
    assert watch.history(since=recent["t"]) == []


def test_a_measurement_by_hand_is_refused_right_after_another(tmp_path):
    clock = Clock()
    watch = make(tmp_path, clock=clock)
    assert watch.may_measure_now() is None
    asyncio.run(watch.measure())
    assert "less than a minute" in watch.may_measure_now()
    clock.now += 61
    assert watch.may_measure_now() is None


def test_the_loop_measures_when_due_and_stops_cleanly(tmp_path, monkeypatch):
    monkeypatch.setattr(link_watch, "TICK_SECONDS", 0.01)
    discovery = Discovery([[answer(BAIE, 6, 1, -112)]])
    watch = make(tmp_path, discovery=discovery)

    async def scenario():
        watch.start()
        for _ in range(100):
            if watch.history():
                break
            await asyncio.sleep(0.01)
        await watch.stop()

    asyncio.run(scenario())
    # One measurement: the next is an hour away.
    assert len(watch.history()) == 1


# -- the endpoints -----------------------------------------------------------


class Manager:
    def __init__(self, ok=True):
        self.ok = ok
        self.saves = 0

    def save_to_file(self):
        self.saves += 1
        return self.ok


class Storage:
    def get_neighbors(self):
        return {
            BAIE: {"node_name": "YYY-Far-Shore"},
            OTHER: {"node_name": None},
            "cc" * 32: {"node_name": "X"},
        }


class Handler:
    storage = Storage()


class Daemon:
    def __init__(self, watch):
        self.link_watch = watch
        self.repeater_handler = Handler()


class Api:
    def __init__(self, watch, config, manager=None, loop=None):
        self.daemon_instance = Daemon(watch)
        self.config = config
        self.config_manager = manager or Manager()
        self.event_loop = loop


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


def test_the_listing_names_the_repeaters_that_answered(tmp_path, request_as):
    config = {"link_watch": {"enabled": True}, "radio": {"spreading_factor": 7}}
    watch = make(
        tmp_path,
        config=config,
        discovery=Discovery([[answer(BAIE, 6, 1, -112), answer(OTHER, 2, 2, -90)]]),
    )
    asyncio.run(watch.measure())
    request_as("GET")
    out = LinkWatchAPIEndpoints(Api(watch, config)).index()
    assert out["enabled"] is True and out["interval_minutes"] == 60 and out["available"] is True
    assert out["limit_snr_db"] == -7.5
    assert out["names"] == {BAIE: "YYY-Far-Shore"}
    assert len(out["measurements"]) == 1
    assert LinkWatchAPIEndpoints(Api(watch, config)).index(since="nan")["measurements"] != []
    assert (
        LinkWatchAPIEndpoints(Api(watch, config)).index(since=str(out["measurements"][0]["t"]))[
            "measurements"
        ]
        == []
    )


def test_the_listing_answers_even_when_the_watch_did_not_start(request_as):
    request_as("GET")
    out = LinkWatchAPIEndpoints(Api(None, {})).index()
    assert out["available"] is False and out["enabled"] is False and out["measurements"] == []


def test_settings_are_checked_saved_and_put_back_when_the_save_fails(tmp_path, request_as):
    config = {}
    watch = make(tmp_path, config=config)
    manager = Manager()
    endpoints = LinkWatchAPIEndpoints(Api(watch, config, manager))

    for bad in (
        None,
        {},
        {"enabled": "yes"},
        {"enabled": True, "interval_minutes": 5},
        {"enabled": True, "interval_minutes": 60.5},
        {"enabled": True, "interval_minutes": True},
    ):
        request_as("POST", bad)
        assert endpoints.settings()["success"] is False
        assert cherrypy.response.status == 400
    assert config == {} and manager.saves == 0

    request_as("POST", {"enabled": True, "interval_minutes": 30})
    out = endpoints.settings()
    assert out["success"] is True and out["enabled"] is True and out["interval_minutes"] == 30
    assert (
        config == {"link_watch": {"enabled": True, "interval_minutes": 30}} and manager.saves == 1
    )

    manager.ok = False
    request_as("POST", {"enabled": False})
    assert endpoints.settings()["success"] is False
    assert cherrypy.response.status == 500
    assert config == {"link_watch": {"enabled": True, "interval_minutes": 30}}

    request_as("GET")
    with pytest.raises(cherrypy.HTTPError):
        endpoints.settings()


def test_measuring_by_hand_runs_on_the_daemon_loop_and_is_refused_when_it_cannot(
    tmp_path, request_as
):
    config = {"link_watch": {"enabled": False}}
    watch = make(tmp_path, config=config, discovery=Discovery([[answer(BAIE, 6, 1, -112)]]))

    request_as("POST")
    assert LinkWatchAPIEndpoints(Api(watch, config, loop=None)).measure()["success"] is False
    assert cherrypy.response.status == 409

    async def scenario():
        loop = asyncio.get_running_loop()
        endpoints = LinkWatchAPIEndpoints(Api(watch, config, loop=loop))
        request_as("POST")
        first = await asyncio.to_thread(endpoints.measure)
        for _ in range(100):
            if watch.history():
                break
            await asyncio.sleep(0.01)
        second = await asyncio.to_thread(endpoints.measure)
        return first, second

    first, second = asyncio.run(scenario())
    assert first["success"] is True
    # Turned off does not forbid a look by hand; a second one right away is refused.
    assert len(watch.history()) == 1
    assert second["success"] is False and "less than a minute" in second["error"]
