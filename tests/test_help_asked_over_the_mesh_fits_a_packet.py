"""Help asked over the mesh comes back, in one packet (OpenCoreHop).

On 3 December 2026 `help` was sent to a repeater over the mesh. The answer was
the console's own, 2 164 bytes, where a packet carries 184: building the reply
raised and nothing was ever sent. Over the mesh the help is now the short one,
and any other reply too long for a packet is cut to fit instead of being lost.
"""

from unittest.mock import MagicMock

from repeater.handler_helpers.mesh_cli import MeshCLI

LIMIT = MeshCLI.AIR_REPLY_BYTES


def a_cli():
    return MeshCLI("/nonexistent/config.yaml", {"radio": {}, "repeater": {}}, MagicMock())


def over_the_mesh(cli, command):
    return cli.handle_command(sender_pubkey=b"\x01" * 32, command=command, is_admin=True)


def at_the_console(cli, command):
    return cli.handle_command(
        sender_pubkey=b"\x01" * 32, command=command, is_admin=True, local=True
    )


def size(text):
    return len(text.encode("utf-8"))


def test_help_over_the_mesh_fits_one_reply():
    cli = a_cli()
    for command in ("help", "help get", "help set", "help reboot", "help region", "help nonsense"):
        reply = over_the_mesh(cli, command)
        assert reply and size(reply) <= LIMIT, (command, size(reply))


def test_it_still_says_where_to_look():
    reply = over_the_mesh(a_cli(), "help")
    assert "get" in reply and "set" in reply and "help get" in reply
    assert "tx" in over_the_mesh(a_cli(), "help get")
    assert "tx" in over_the_mesh(a_cli(), "help set")


def test_a_sequence_prefix_is_kept_and_the_reply_still_fits_a_packet():
    reply = over_the_mesh(a_cli(), "01|help")
    assert reply.startswith("01|") and size(reply) <= LIMIT + 3


def test_the_console_keeps_the_whole_help():
    cli = a_cli()
    full = at_the_console(cli, "help")
    assert size(full) > 1000 and "=== openHop CLI Commands ===" in full
    assert size(at_the_console(cli, "help set")) > LIMIT


def test_a_reply_too_long_is_cut_on_a_character_boundary_not_lost():
    assert MeshCLI.fit_for_air("short") == "short"
    exact = "x" * LIMIT
    assert MeshCLI.fit_for_air(exact) == exact
    cut = MeshCLI.fit_for_air("é" * 200)  # two bytes each
    assert size(cut) <= LIMIT and cut.endswith("...")
    cut.encode("utf-8").decode("utf-8")  # still whole characters
    assert MeshCLI.fit_for_air("y" * 5000).startswith("y" * 100)
