"""NTP servers chosen from the web console (OpenCoreHop): what is accepted, stored and read back."""

import os
import stat
import subprocess
from pathlib import Path

import pytest

from repeater.web import ntp_endpoints as ntp

HELPER = Path(__file__).resolve().parents[1] / "scripts" / "opencorehop-time"


def test_names_and_addresses_are_accepted_and_tidied():
    assert ntp.validate_servers([" 192.0.2.1 ", "pool.ntp.org", "", "fd00::1", "192.0.2.1"]) == [
        "192.0.2.1",
        "pool.ntp.org",
        "fd00::1",
    ]
    assert ntp.validate_servers([]) == []


@pytest.mark.parametrize(
    "bad",
    [
        "a b",
        "host;reboot",
        "$(id)",
        "-option",
        "host\nNTP=evil",
        "pool.ntp.org iburst",
        "x" * 254,
        "héhé.example",
        "a/b",
    ],
)
def test_anything_that_is_not_a_name_or_an_address_is_refused(bad):
    with pytest.raises(ValueError):
        ntp.validate_servers([bad])


def test_the_list_must_be_a_short_list_of_text():
    with pytest.raises(ValueError):
        ntp.validate_servers("192.0.2.1")
    with pytest.raises(ValueError):
        ntp.validate_servers([1])
    with pytest.raises(ValueError):
        ntp.validate_servers([f"10.0.0.{i}" for i in range(ntp.MAX_SERVERS + 1)])


def test_the_list_is_written_whole_and_read_back(tmp_path):
    path = str(tmp_path / "ntp-servers")
    assert ntp.read_servers(path) == []
    ntp.write_servers(["192.0.2.1", "pool.ntp.org"], path)
    assert Path(path).read_text() == "192.0.2.1\npool.ntp.org\n"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
    assert ntp.read_servers(path) == ["192.0.2.1", "pool.ntp.org"]
    ntp.write_servers([], path)
    assert ntp.read_servers(path) == []


def test_a_line_someone_else_wrote_into_the_list_is_not_shown(tmp_path):
    path = tmp_path / "ntp-servers"
    path.write_text("192.0.2.1\nhost;reboot\n\n")
    assert ntp.read_servers(str(path)) == ["192.0.2.1"]


def test_what_the_time_services_say_is_read():
    shown = ntp.parse_show(
        "ServerName=192.0.2.1\nServerAddress=192.0.2.1\nPollIntervalUSec=34min\n"
    )
    assert shown["ServerName"] == "192.0.2.1"
    tracking = "Reference ID    : C0000201 (192.0.2.1)\nStratum         : 3\n"
    assert ntp.parse_chrony_tracking(tracking) == "192.0.2.1"
    assert ntp.parse_chrony_tracking("Reference ID    : 00000000 ()\n") is None
    assert ntp.parse_chrony_tracking("") is None


def test_the_helper_refuses_everything_but_its_one_action():
    """Not root here: it must stop before doing anything, whatever it is asked."""
    if os.geteuid() == 0 or not HELPER.exists():
        pytest.skip("needs the helper script and a non-root user")
    for args in ([], ["apply"], ["apply", "extra"], ["status"]):
        result = subprocess.run(
            ["bash", str(HELPER), *args], capture_output=True, text=True, timeout=20
        )
        assert result.returncode != 0
        assert result.stdout.startswith("ERROR\t")
