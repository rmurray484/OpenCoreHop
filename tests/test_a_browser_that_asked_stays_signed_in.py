"""A browser that asked to stay signed in is not sent back to the login page (OpenCoreHop).

A console token lasts jwt_expiry_minutes (an hour) and was renewed only by a
page that kept asking: a console left open on a computer that slept overnight
woke up with an expired token, which nothing could renew. Its owner signed in
again every morning (reported 9 December 2026).

"Keep me signed in on this device" is a box on the login page, unticked by
default. A token made with it carries a deadline until which it may be renewed
after it expired (security.remember_days, 30 by default, 0 to take the box away).
An expired token still opens nothing but that renewal.

The first tests go through the real HTTP server, as a browser does. The night
is not waited for: the token the server gave at login is aged, every date in
it moved back, and signed again with the test secret.
"""

import json
import subprocess
import sys
import time

import jwt
import pytest

from repeater.web.auth.jwt_handler import (
    DEFAULT_REMEMBER_DAYS,
    MAX_REMEMBER_DAYS,
    JWTHandler,
    clamp_remember_days,
)

SECRET = "test-secret-only-for-the-console-tests"
DAY = 86400

SERVER = r"""
import json, pathlib, socket, sys, time, urllib.request, urllib.error
import jwt, yaml
from repeater.web import http_server as hs

root = pathlib.Path(sys.argv[1])
remember_days = json.loads(sys.argv[2])
secret, password = "test-secret-only-for-the-console-tests", "console-test-0123"
(root / "index.html").write_text("<html>UI</html>")
security = {"jwt_secret": secret, "admin_password": password, "jwt_expiry_minutes": 60}
if remember_days is not None:
    security["remember_days"] = remember_days
config = {"repeater": {"security": security},
          "storage": {"storage_dir": str(root / "storage")},
          "web": {"web_path": str(root)}}
path = root / "config.yaml"
path.write_text(yaml.safe_dump(config))
with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
hs.WEBSOCKET_AVAILABLE = False
server = hs.HTTPStatsServer(host="127.0.0.1", port=port, config=config, config_path=str(path))
base = f"http://127.0.0.1:{port}"

def call(route, token=None, body=None):
    headers = {"Authorization": "Bearer " + token} if token else {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base + route, headers=headers,
              data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        # A refused renewal answers 401 with its reason (openHop, since the 1.19 merge).
        try:
            return exc.code, json.loads(exc.read() or b"{}")
        except ValueError:
            return exc.code, {}

def login(remember):
    body = {"username": "admin", "password": password, "client_id": "browser-1"}
    if remember is not None:
        body["remember"] = remember
    return call("/auth/login", body=body)[1]

def claims(token):
    return jwt.decode(token, secret, algorithms=["HS256"], options={"verify_exp": False})

def aged(token, seconds):
    # The same token as it would be this many seconds later: every date moved back.
    payload = claims(token)
    for date in ("exp", "iat", "resume"):
        if date in payload:
            payload[date] -= seconds
    return jwt.encode(payload, secret, algorithm="HS256")

def refresh(token, client_id="browser-1"):
    return call("/auth/refresh", token, {"client_id": client_id})[1]

facts = {}
days = hs.DEFAULT_REMEMBER_DAYS if remember_days is None else remember_days
try:
    server.start()
    now = time.time()
    facts["offered_days"] = call("/api/site_info")[1].get("remember_days")

    kept = login(True)
    facts["remembered"] = kept.get("remembered")
    deadline = claims(kept["token"]).get("resume")
    facts["deadline_days"] = None if deadline is None else round((deadline - now) / 86400, 2)

    morning = aged(kept["token"], 9 * 3600)   # signed in at 22:00, back at 07:00
    facts["expired_token_opens_the_api"] = call("/auth/verify", morning)[0]
    renewed = refresh(morning)
    facts["renewed_in_the_morning"] = renewed.get("success")
    if renewed.get("token"):
        facts["new_token_opens_the_api"] = call("/auth/verify", renewed["token"])[0]
        again = claims(renewed["token"]).get("resume")
        facts["new_deadline_days"] = None if again is None else round((again - now) / 86400, 2)
    facts["another_browser"] = refresh(morning, "browser-2").get("success")
    facts["no_client_id"] = call("/auth/refresh", morning, {}) [1].get("success")
    facts["after_the_deadline"] = refresh(aged(kept["token"], (days + 1) * 86400)).get("success")
    facts["just_before_the_deadline"] = refresh(
        aged(kept["token"], days * 86400 - 600)).get("success")

    plain = login(None)
    facts["plain_remembered"] = plain.get("remembered")
    facts["plain_has_a_deadline"] = "resume" in claims(plain["token"])
    facts["plain_in_the_morning"] = refresh(aged(plain["token"], 9 * 3600)).get("success")
    facts["plain_still_valid"] = refresh(plain["token"]).get("success")
    facts["string_true_is_not_a_tick"] = login("true").get("remembered")

    forged = jwt.encode(dict(claims(morning), resume=int(now) + 86400), "another-secret-that-is-not-this-node-s",
                        algorithm="HS256")
    facts["forged"] = refresh(forged).get("success")
    print(json.dumps(facts))
finally:
    server.stop()
"""


def at_the_console(tmp_path, remember_days):
    result = subprocess.run(
        [sys.executable, "-c", SERVER, str(tmp_path), json.dumps(remember_days)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_the_morning_after_a_browser_that_asked_is_still_signed_in(tmp_path):
    assert at_the_console(tmp_path, None) == {
        "offered_days": DEFAULT_REMEMBER_DAYS,
        "remembered": True,
        "deadline_days": float(DEFAULT_REMEMBER_DAYS),
        # An expired token opens nothing but its own renewal.
        "expired_token_opens_the_api": 401,
        "renewed_in_the_morning": True,
        "new_token_opens_the_api": 200,
        # Counted again from the visit: asked again after that long away, not that long after login.
        "new_deadline_days": float(DEFAULT_REMEMBER_DAYS),
        "another_browser": False,
        "no_client_id": False,
        "after_the_deadline": False,
        "just_before_the_deadline": True,
        # Without the box, as before: an hour, and no more.
        "plain_remembered": False,
        "plain_has_a_deadline": False,
        "plain_in_the_morning": False,
        "plain_still_valid": True,
        "string_true_is_not_a_tick": False,
        "forged": False,
    }


def test_a_node_set_to_zero_days_keeps_no_one_signed_in(tmp_path):
    facts = at_the_console(tmp_path, 0)
    assert facts["offered_days"] == 0
    assert facts["remembered"] is False
    assert facts["deadline_days"] is None
    assert facts["renewed_in_the_morning"] is False
    assert facts["plain_still_valid"] is True


# -- the renewal rule, case by case ------------------------------------------------------


def a_token(handler, *, age, remember=True, client_id="browser-1", **changed):
    """A token as login made it `age` seconds ago, with what a test changes in it."""
    made = int(time.time()) - age
    payload = {
        "sub": "admin",
        "iat": made,
        "exp": made + handler.expiry_minutes * 60,
        "client_id": client_id,
    }
    if remember:
        payload["resume"] = made + DEFAULT_REMEMBER_DAYS * DAY
    payload.update(changed)
    payload = {key: value for key, value in payload.items() if value is not None}
    return jwt.encode(payload, handler.secret, algorithm="HS256")


def a_handler(remember_days=DEFAULT_REMEMBER_DAYS):
    return JWTHandler(SECRET, expiry_minutes=60, remember_days=remember_days)


def test_a_valid_token_is_renewed_whatever_it_asked():
    handler = a_handler()
    for remember in (True, False):
        payload = handler.verify_for_refresh(a_token(handler, age=600, remember=remember), "")
        assert payload and payload["sub"] == "admin" and "resumed" not in payload


def test_an_expired_one_is_renewed_for_its_own_browser_only():
    handler = a_handler()
    token = a_token(handler, age=9 * 3600)
    assert handler.verify_for_refresh(token, "browser-1")["resumed"] is True
    assert handler.verify_for_refresh(token, "browser-2") is None
    assert handler.verify_for_refresh(token, "") is None
    assert handler.verify_for_refresh(token, None) is None


def test_the_ordinary_check_never_takes_an_expired_token():
    handler = a_handler()
    assert handler.verify_jwt(a_token(handler, age=9 * 3600)) is None


@pytest.mark.parametrize(
    "changed",
    [
        {"remember": False},  # the box was not ticked
        {"resume": True},  # not a date
        {"resume": "9999999999"},  # not a date either
        {"resume": int(time.time()) - 60},  # the deadline has passed
        {"resume": int(time.time()) + (MAX_REMEMBER_DAYS + 30) * DAY},  # further than allowed
        {"client_id": ""},  # made for no browser
        {"client_id": None},
        {"exp": None},  # a token that never expires is not one of ours
        {"exp": "soon"},
    ],
)
def test_an_expired_token_that_does_not_qualify_is_refused(changed):
    handler = a_handler()
    remember = changed.pop("remember", True)
    token = a_token(handler, age=9 * 3600, remember=remember, **changed)
    asked = changed.get("client_id") or "browser-1"
    assert handler.verify_for_refresh(token, asked) is None


def test_lowering_the_setting_cuts_short_the_ones_waiting():
    made_at_the_default = a_token(a_handler(), age=9 * 3600)
    assert a_handler().verify_for_refresh(made_at_the_default, "browser-1")
    assert a_handler(1).verify_for_refresh(made_at_the_default, "browser-1") is None
    assert a_handler(0).verify_for_refresh(made_at_the_default, "browser-1") is None


def test_a_token_signed_by_someone_else_is_refused_expired_or_not():
    handler = a_handler()
    stranger = JWTHandler(
        "another-secret-that-is-not-this-node-s", expiry_minutes=60, remember_days=7
    )
    for age in (600, 9 * 3600):
        assert handler.verify_for_refresh(a_token(stranger, age=age), "browser-1") is None
    assert handler.verify_for_refresh("not-a-token", "browser-1") is None


def test_no_deadline_when_the_node_allows_none():
    assert a_handler(0).resume_deadline() is None
    assert a_handler(7).resume_deadline(now=1000) == 1000 + 7 * DAY


@pytest.mark.parametrize(
    "configured, days",
    [
        (7, 7),
        (0, 0),
        (-3, 0),
        (1.9, 1),
        (10_000, MAX_REMEMBER_DAYS),
        (True, 0),
        ("7", 0),
        (None, 0),
        (float("nan"), 0),
        (float("inf"), MAX_REMEMBER_DAYS),
    ],
)
def test_the_setting_is_a_whole_number_of_days_within_bounds(configured, days):
    assert clamp_remember_days(configured) == days
    assert a_handler(configured).remember_days == days


def test_a_password_change_ends_the_sessions_that_wait():
    """A browser that stays signed in is signed out by a change of the admin password.

    openHop binds every token to the admin credential it was issued under (MeshCore
    1.19 merge). That holds for the expired token a browser comes back with too:
    without it, changing a leaked password would not end the sessions it opened.
    """
    import jwt as pyjwt

    from repeater.web.auth.jwt_handler import JWTHandler

    secret, credential = "test-secret-only-for-this-test", ["first"]
    handler = JWTHandler(
        secret, expiry_minutes=60, remember_days=30, credential_state=lambda: credential[0]
    )
    kept = handler.create_jwt("admin", "browser-1", resume_until=handler.resume_deadline())
    claims = pyjwt.decode(kept, secret, algorithms=["HS256"])
    for date in ("exp", "iat"):
        claims[date] -= 9 * 3600  # the morning after
    morning = pyjwt.encode(claims, secret, algorithm="HS256")

    assert handler.verify_for_refresh(morning, "browser-1")["resumed"] is True
    assert handler.verify_for_refresh(kept, "browser-1")["sub"] == "admin"

    credential[0] = "second"  # the admin password was changed
    assert handler.verify_for_refresh(morning, "browser-1") is None
    assert handler.verify_for_refresh(kept, "browser-1") is None
    assert handler.verify_jwt(kept) is None
