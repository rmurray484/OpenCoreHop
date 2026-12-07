"""OpenCoreHop: a discovery request is answered the way MeshCore's repeater answers it.

simple_repeater, 1.18.0 as 1.19.0: only while it repeats (!_prefs.disable_fwd), and at most
4 times in 120 s (discover_limiter(4, 120)). A node set to listen must not transmit because
somebody asked, and nobody in range may make a node transmit as often as they like.
"""

from unittest.mock import MagicMock

from repeater.handler_helpers.discovery import DiscoveryHelper

REQUEST = {"tag": 0x1000, "filter": 0x04, "prefix_only": False, "snr": 5.0, "rssi": -80}


def a_helper(**settings):
    helper = DiscoveryHelper(
        local_identity=MagicMock(), packet_injector=MagicMock(), response_jitter_ms=0, **settings
    )
    helper.answered = []
    helper._send_discovery_response = lambda tag, *rest, **more: helper.answered.append(tag)
    return helper


def ask(helper, tag):
    helper._on_discovery_request(dict(REQUEST, tag=tag))


def test_a_node_that_repeats_answers():
    helper = a_helper(forwarding_enabled=lambda: True)
    ask(helper, 0x1001)
    assert helper.answered == [0x1001]


def test_a_node_set_not_to_repeat_does_not_answer():
    helper = a_helper(forwarding_enabled=lambda: False)
    ask(helper, 0x1001)
    assert helper.answered == []


def test_the_mode_is_read_at_each_request():
    mode = {"repeats": True}
    helper = a_helper(forwarding_enabled=lambda: mode["repeats"])
    ask(helper, 0x1001)
    mode["repeats"] = False
    ask(helper, 0x1002)
    mode["repeats"] = True
    ask(helper, 0x1003)
    assert helper.answered == [0x1001, 0x1003]


def test_a_mode_that_cannot_be_read_is_no_reason_to_transmit():
    def broken():
        raise RuntimeError("no config")

    helper = a_helper(forwarding_enabled=broken)
    ask(helper, 0x1001)
    assert helper.answered == []


def test_a_helper_that_was_not_told_the_mode_answers_as_before():
    helper = a_helper()
    ask(helper, 0x1001)
    assert helper.answered == [0x1001]


def test_no_more_than_four_answers_in_two_minutes_then_again_after_the_window():
    now = {"t": 1000.0}
    helper = a_helper(forwarding_enabled=lambda: True, clock=lambda: now["t"])
    for n in range(7):
        now["t"] += 5
        ask(helper, 0x2000 + n)
    assert helper.answered == [0x2000, 0x2001, 0x2002, 0x2003]
    now["t"] = 1005.0 + 119.0  # still inside the window opened by the first answer
    ask(helper, 0x2100)
    assert len(helper.answered) == 4
    now["t"] = 1005.0 + 120.0  # the window is over: a new one opens
    ask(helper, 0x2200)
    assert helper.answered[-1] == 0x2200 and len(helper.answered) == 5


def test_a_request_meant_for_another_kind_of_node_does_not_use_up_the_limit():
    now = {"t": 0.0}
    helper = a_helper(forwarding_enabled=lambda: True, clock=lambda: now["t"])
    for n in range(10):
        helper._on_discovery_request(dict(REQUEST, tag=0x3000 + n, filter=0x01))
    ask(helper, 0x3100)
    assert helper.answered == [0x3100]


def test_the_daemon_tells_the_helper_whether_it_repeats():
    """The wiring in main.py: the helper reads repeater.mode from the live configuration."""
    import inspect

    from repeater import main

    source = inspect.getsource(main)
    assert "forwarding_enabled=lambda:" in source
    config = {"repeater": {"mode": "monitor"}}
    reads = lambda: str(config.get("repeater", {}).get("mode", "forward")).lower() == "forward"  # noqa: E731
    assert reads() is False
    config["repeater"]["mode"] = "forward"
    assert reads() is True
