"""What the bell says about the modem's firmware and about MeshCore releases.

Asked for by an operator on 2026-12-07: the bell told him about the program, the operating
system and the plugins, and nothing about a newer build of his modem's firmware or a new
MeshCore release. He had learnt of MeshCore 1.19.0 three days after it came out, by chance.
"""

import json

import pytest

from repeater import kiss_flash
from repeater.web import news_endpoints
from repeater.web.news_endpoints import (
    CHECK_EVERY_S,
    RETRY_AFTER_ERROR_S,
    MeshCoreReleases,
    NewsAPIEndpoints,
    meshcore_news,
    modem_news,
    release_version,
    shipped_release,
)

CATALOGUE = [
    {"board": "Heltec V3", "build": 3, "meshcore": None},
    {"board": "Heltec V3", "build": 4, "meshcore": "1.19.0"},
]


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class Fetch:
    """GitHub's answer, or its failure, and how many times it was asked."""

    def __init__(self, tag="companion-v1.19.0", published="2026-12-03"):
        self.tag, self.published, self.error, self.calls = tag, published, None, 0

    def __call__(self):
        self.calls += 1
        if self.error:
            raise self.error
        return {"tag": self.tag, "published": self.published}


# -- release names ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tag, version",
    [
        ("companion-v1.19.0", (1, 19, 0)),
        ("repeater-v1.19.0", (1, 19, 0)),
        ("room-server-v1.20.1", (1, 20, 1)),
        ("1.19.0", (1, 19, 0)),
        ("v1.19", (1, 19, 0)),
    ],
)
def test_a_release_is_read_from_any_of_meshcores_tag_names(tag, version):
    assert release_version(tag) == version


@pytest.mark.parametrize("tag", ["", None, "nightly", "companion-v1.19.0-rc1", "dev", "1"])
def test_what_is_not_a_release_is_not_taken_for_one(tag):
    assert release_version(tag) is None


# -- the modem ----------------------------------------------------------------------------------


def test_no_kiss_modem_no_modem_line():
    assert modem_news(None, CATALOGUE) is None


@pytest.mark.parametrize(
    "running, available, follows",
    [(3, True, None), (4, False, "1.19.0"), (0, True, None), (None, False, None), (5, False, None)],
)
def test_a_newer_build_shipped_for_this_board_is_said(running, available, follows):
    news = modem_news({"connected": True, "board": "Heltec V3", "vendor_build": running}, CATALOGUE)
    assert news["running_build"] == running
    assert news["latest_build"] == 4
    assert news["update_available"] is available
    assert news["follows_meshcore"] == follows
    assert news["latest_follows_meshcore"] == "1.19.0"


def test_a_board_with_no_build_shipped_is_offered_nothing():
    news = modem_news(
        {"connected": True, "board": "Heltec V4.3 OLED", "vendor_build": 4}, CATALOGUE
    )
    assert news["latest_build"] is None
    assert news["update_available"] is False
    assert news["latest_follows_meshcore"] is None


def test_the_shipped_catalogue_says_which_release_its_newest_build_follows():
    builds = kiss_flash.builds_for_board("Heltec V3", kiss_flash.load_catalogue())
    assert builds[0]["build"] >= 4
    assert release_version(builds[0]["meshcore"]) >= (1, 19, 0)


# -- MeshCore releases --------------------------------------------------------------------------


def test_github_is_asked_once_and_not_again_for_half_a_day(tmp_path):
    clock, fetch = Clock(), Fetch()
    releases = MeshCoreReleases(tmp_path / "news_state.json", fetch, clock)
    assert releases.snapshot()["latest"] is None
    assert releases.refresh_if_due(background=False) is True
    assert releases.snapshot()["latest"] == "1.19.0"
    assert releases.snapshot()["published"] == "2026-12-03"
    clock.now += CHECK_EVERY_S - 60
    assert releases.refresh_if_due(background=False) is False
    assert fetch.calls == 1
    clock.now += 120
    fetch.tag = "companion-v1.20.0"
    assert releases.refresh_if_due(background=False) is True
    assert releases.snapshot()["latest"] == "1.20.0"
    assert fetch.calls == 2


def test_what_was_learnt_is_kept_across_a_restart(tmp_path):
    clock, fetch = Clock(), Fetch()
    MeshCoreReleases(tmp_path / "news_state.json", fetch, clock).refresh_if_due(background=False)
    again = Fetch(tag="companion-v9.9.9")
    restarted = MeshCoreReleases(tmp_path / "news_state.json", again, clock)
    assert restarted.snapshot()["latest"] == "1.19.0"
    assert restarted.refresh_if_due(background=False) is False  # not asked again at each restart
    assert again.calls == 0


def test_a_node_without_internet_says_so_keeps_what_it_knew_and_tries_again_later(tmp_path):
    clock, fetch = Clock(), Fetch()
    releases = MeshCoreReleases(tmp_path / "news_state.json", fetch, clock)
    releases.refresh_if_due(background=False)
    clock.now += CHECK_EVERY_S + 1
    fetch.error = OSError("Network is unreachable")
    assert releases.refresh_if_due(background=False) is True
    state = releases.snapshot()
    assert state["latest"] == "1.19.0" and "unreachable" in state["error"]
    clock.now += RETRY_AFTER_ERROR_S - 60
    assert releases.refresh_if_due(background=False) is False
    clock.now += 120
    fetch.error = None
    assert releases.refresh_if_due(background=False) is True
    assert releases.snapshot()["error"] is None
    assert fetch.calls == 3


def test_a_tag_that_is_not_a_release_changes_nothing(tmp_path):
    fetch = Fetch(tag="nightly-2026-12-07")
    releases = MeshCoreReleases(tmp_path / "news_state.json", fetch, Clock())
    releases.refresh_if_due(background=False)
    state = releases.snapshot()
    assert state["latest"] is None and "unexpected release tag" in state["error"]
    assert not (tmp_path / "news_state.json").exists()


@pytest.mark.parametrize(
    "content", ["not json", "[]", '{"meshcore": {"latest": "soon", "checked_at": 1}}', "{}"]
)
def test_a_damaged_state_file_is_ignored(tmp_path, content):
    (tmp_path / "news_state.json").write_text(content)
    releases = MeshCoreReleases(tmp_path / "news_state.json", Fetch(), Clock())
    assert releases.snapshot()["latest"] is None
    assert releases.due() is True


def test_the_request_never_waits_for_github(tmp_path):
    import threading

    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        release.wait(5)
        return {"tag": "companion-v1.19.0", "published": "2026-12-03"}

    releases = MeshCoreReleases(tmp_path / "news_state.json", slow, Clock())
    assert releases.refresh_if_due() is True  # in the background: returns at once
    assert started.wait(5)
    assert releases.snapshot()["checking"] is True
    assert releases.refresh_if_due() is False  # one check at a time
    release.set()
    for _ in range(100):
        if not releases.snapshot()["checking"]:
            break
        threading.Event().wait(0.02)
    assert releases.snapshot()["latest"] == "1.19.0"


# -- what the bell is told ----------------------------------------------------------------------


def test_a_release_newer_than_what_this_program_ships_is_said():
    known = {
        "latest": "1.20.0",
        "published": "2027-01-15",
        "checked_at": 1_800_000_000.0,
        "error": None,
    }
    assert meshcore_news(known, "1.19.0", True)["newer_than_shipped"] is True
    assert (
        meshcore_news(dict(known, latest="1.19.0"), "1.19.0", True)["newer_than_shipped"] is False
    )
    assert meshcore_news(dict(known, latest=None), "1.19.0", True)["newer_than_shipped"] is None
    assert meshcore_news(known, None, True)["newer_than_shipped"] is None
    assert meshcore_news(known, "1.19.0", True)["shipped_follows"] == "1.19.0"


def test_what_this_program_ships_is_the_newest_release_any_of_its_builds_follows():
    assert shipped_release(CATALOGUE) == "1.19.0"
    assert (
        shipped_release(CATALOGUE + [{"board": "Other", "build": 1, "meshcore": "1.20.1"}])
        == "1.20.1"
    )
    assert shipped_release([{"board": "Heltec V3", "build": 3, "meshcore": None}]) is None
    assert shipped_release([]) is None


def test_a_node_whose_board_has_no_build_here_is_told_about_a_new_release_all_the_same(
    tmp_path, monkeypatch
):
    # The operator who asked for this runs a board the catalogue has no build for: the bell must not
    # stay silent for him the day MeshCore publishes.
    from types import SimpleNamespace

    from repeater.web import kiss_modem_endpoints

    monkeypatch.setattr(
        kiss_modem_endpoints,
        "modem_summary",
        lambda radio: {"connected": True, "board": "Heltec V4.3 OLED", "vendor_build": 4},
    )
    monkeypatch.setattr(kiss_flash, "load_catalogue", lambda *a, **k: CATALOGUE)
    releases = MeshCoreReleases(
        tmp_path / "news_state.json", Fetch(tag="companion-v1.20.0"), Clock()
    )
    releases.refresh_if_due(background=False)
    summary = NewsAPIEndpoints(
        SimpleNamespace(_radio=lambda: object()), {}, releases
    ).build_summary()
    assert (
        summary["modem"]["latest_build"] is None and summary["modem"]["update_available"] is False
    )
    assert summary["meshcore"]["newer_than_shipped"] is True
    assert summary["meshcore"]["shipped_follows"] == "1.19.0"


def test_turned_off_nothing_is_asked_and_nothing_is_said(tmp_path, monkeypatch):
    fetch = Fetch()
    monkeypatch.setattr(kiss_flash, "load_catalogue", lambda *a, **k: CATALOGUE)
    news = NewsAPIEndpoints(
        None,
        {"news": {"meshcore_releases": False}},
        MeshCoreReleases(tmp_path / "news_state.json", fetch, Clock()),
    )
    summary = news.build_summary()
    assert summary["modem"] is None
    assert summary["meshcore"]["enabled"] is False
    assert [
        summary["meshcore"][k]
        for k in ("latest", "published", "checked_at", "error", "newer_than_shipped")
    ] == [
        None,
        None,
        None,
        None,
        None,
    ]
    assert fetch.calls == 0


def test_the_summary_puts_the_modem_and_meshcore_side_by_side(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from repeater.web import kiss_modem_endpoints

    monkeypatch.setattr(
        kiss_modem_endpoints,
        "modem_summary",
        lambda radio: {"connected": True, "board": "Heltec V3", "vendor_build": 3},
    )
    monkeypatch.setattr(kiss_flash, "load_catalogue", lambda *a, **k: CATALOGUE)
    releases = MeshCoreReleases(
        tmp_path / "news_state.json", Fetch(tag="repeater-v1.20.0"), Clock()
    )
    releases.refresh_if_due(background=False)
    news = NewsAPIEndpoints(SimpleNamespace(_radio=lambda: object()), {}, releases)
    summary = news.build_summary()
    assert summary["modem"]["update_available"] is True and summary["modem"]["latest_build"] == 4
    assert (
        summary["meshcore"]["latest"] == "1.20.0"
        and summary["meshcore"]["newer_than_shipped"] is True
    )
    json.dumps(summary)  # what goes to the browser is plain JSON


def test_a_modem_that_cannot_be_read_does_not_break_the_bell(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from repeater.web import kiss_modem_endpoints

    def broken(radio):
        raise RuntimeError("serial port gone")

    monkeypatch.setattr(kiss_modem_endpoints, "modem_summary", broken)
    news = NewsAPIEndpoints(
        SimpleNamespace(_radio=lambda: object()),
        {},
        MeshCoreReleases(tmp_path / "news_state.json", Fetch(), Clock()),
    )
    assert news.build_summary()["modem"] is None


def test_the_release_check_goes_through_the_programs_own_github_door(monkeypatch):
    from repeater.web import update_endpoints

    seen = []

    def fake(url, timeout=10):
        seen.append(url)
        return json.dumps({"tag_name": "companion-v1.19.0", "published_at": "2026-12-03T10:31:50Z"})

    monkeypatch.setattr(update_endpoints, "_fetch_url", fake)
    assert news_endpoints._fetch_latest_release() == {
        "tag": "companion-v1.19.0",
        "published": "2026-12-03",
    }
    assert seen == ["https://api.github.com/repos/meshcore-dev/MeshCore/releases/latest"]
