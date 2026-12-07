"""A client that drops its HTTPS connection is not logged as an error of the node (OpenCoreHop)."""

import logging

from repeater.web.http_server import _ClientWentAwayFilter, _quiet_clients_that_went_away

# What cheroot wrote on a node in service, 2 December 2026 (shortened).
SEEN_ON_A_NODE = (
    "[02/Dec/2026:15:45:44] ENGINE Unhandled error while processing an incoming connection "
    "SSLEOFError(8, 'EOF occurred in violation of protocol (_ssl.c:2495)')\n"
    "Traceback (most recent call last):\n"
    '  File "cheroot/server.py", line 1309, in communicate\n'
    "ssl.SSLError: [SSL: UNEXPECTED_EOF_WHILE_READING] unexpected eof while reading (_ssl.c:2650)\n"
    "During handling of the above exception, another exception occurred:\n"
    "ssl.SSLEOFError: EOF occurred in violation of protocol (_ssl.c:2495)\n"
)


def record(text, *args):
    return logging.LogRecord("cherrypy.error", logging.ERROR, __file__, 1, text, args or None, None)


def test_a_client_that_went_away_is_not_reported():
    quiet = _ClientWentAwayFilter()
    assert quiet.filter(record(SEEN_ON_A_NODE)) is False
    for how in (
        "OSError(9, 'Bad file descriptor')",
        "BrokenPipeError(32, 'Broken pipe')",
        "ConnectionResetError(104, 'Connection reset by peer')",
    ):
        text = "[x] ENGINE Unhandled error while processing an incoming connection " + how
        assert quiet.filter(record(text)) is False


def test_every_other_error_of_the_web_server_is_still_reported():
    quiet = _ClientWentAwayFilter()
    boom = "[x] ENGINE Unhandled error while processing an incoming connection ValueError('boom')"
    assert (
        quiet.filter(record(boom + "\nTraceback (most recent call last):\nValueError: boom"))
        is True
    )
    # The same cause under another heading is not ours to hide.
    assert (
        quiet.filter(
            record("[x] ENGINE Error in HTTPServer.serve\nOSError: [Errno 9] Bad file descriptor")
        )
        is True
    )
    assert quiet.filter(record("[x] ENGINE Bus STARTED")) is True
    # A record that cannot even be formatted is let through rather than swallowed.
    assert quiet.filter(record("%d items", "not a number")) is True


def test_it_is_put_on_the_web_server_s_error_log_once():
    log = logging.getLogger("test-web-error-log")
    _quiet_clients_that_went_away(log)
    _quiet_clients_that_went_away(log)
    assert sum(isinstance(f, _ClientWentAwayFilter) for f in log.filters) == 1
    seen = []
    handler = logging.Handler()
    handler.emit = seen.append
    log.addHandler(handler)
    log.propagate = False
    log.error(SEEN_ON_A_NODE)
    log.error(
        "[x] ENGINE Unhandled error while processing an incoming connection ValueError('boom')"
    )
    assert len(seen) == 1 and "boom" in seen[0].getMessage()
