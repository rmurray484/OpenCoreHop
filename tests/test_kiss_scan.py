"""Band sweep through the modem: checked before it is asked, read back whole."""

import struct

import pytest

from repeater import kiss_scan as ks


class Modem:
    def __init__(self, caps=ks.HW_CAP_BAND_SCAN | 0x19, replies=None, short=None):
        self.modem_capabilities = caps
        self.sent = []
        self.replies = replies
        self.short = short

    def _send_command(self, sub_cmd, data=b"", timeout=5.0):
        self.sent.append((sub_cmd, bytes(data), timeout))
        if self.replies is not None:
            return self.replies.pop(0) if self.replies else None
        start, step, count, dwell = struct.unpack("<IIHB", data)
        measured = count if self.short is None else min(count, self.short)
        peaks = [-(90 + (i % 5)) for i in range(measured)]
        means = [-(100 + (i % 3)) for i in range(measured)]
        return (
            0xA4,
            struct.pack("<IIH", start, step, measured)
            + struct.pack(f"{2 * measured}b", *peaks, *means),
        )


def test_the_whole_band_is_asked_in_pieces_and_put_back_together():
    modem = Modem()
    result = ks.scan_band(modem, 902_000_000, 928_000_000, 100_000, 10)
    assert result["points"] == 261 and result["asked_points"] == 261
    assert len(result["peak"]) == len(result["mean"]) == 261
    assert [struct.unpack("<IIHB", d) for _, d, _ in modem.sent] == [
        (902_000_000, 100_000, 200, 10),
        (922_000_000, 100_000, 61, 10),
    ]
    assert result["peak"][0] == -90 and result["mean"][0] == -100
    assert result["start_hz"] == 902_000_000 and result["step_hz"] == 100_000
    # each request is given the time the sweep takes, and no more than that plus a margin
    assert modem.sent[0][2] == pytest.approx(200 * 16 / 1000 + 3.0)


def test_a_request_is_checked_before_anything_is_sent():
    modem = Modem()
    for bad in (
        (928_000_000, 902_000_000, 100_000, 10),  # backwards
        (100_000_000, 928_000_000, 1_000_000, 10),  # below what the radio tunes
        (902_000_000, 1_000_000_000, 1_000_000, 10),  # above
        (902_000_000, 928_000_000, 500, 10),  # step too small
        (902_000_000, 928_000_000, 100_000, 0),
        (902_000_000, 928_000_000, 100_000, 51),
        (902_000_000, 928_000_000, 10_000, 10),  # 2601 points
        ("x", 928_000_000, 100_000, 10),
    ):
        with pytest.raises(ks.ScanError):
            ks.scan_band(modem, *bad)
    assert modem.sent == []
    assert ks.plan(902_000_000, 928_000_000, 100_000, 10)["seconds"] == pytest.approx(4.2, abs=0.1)


def test_a_modem_without_the_capability_is_never_asked():
    for caps in (0x19, 0, None):
        modem = Modem(caps=caps)
        with pytest.raises(ks.ScanError) as error:
            ks.scan_band(modem, 902_000_000, 928_000_000, 100_000, 10)
        assert "build 3" in str(error.value) and modem.sent == []


def test_refusals_and_silence_are_told_apart():
    busy = Modem(replies=[(0xF1, b"\x07")])
    with pytest.raises(ks.ScanError) as error:
        ks.scan_band(busy, 902_000_000, 904_000_000, 100_000, 10)
    assert "packet to send" in str(error.value)
    with pytest.raises(ks.ScanError) as error:
        ks.scan_band(Modem(replies=[(0xF1, b"\x02")]), 902_000_000, 904_000_000, 100_000, 10)
    assert "refused" in str(error.value)
    with pytest.raises(ks.ScanError) as error:
        ks.scan_band(Modem(replies=[]), 902_000_000, 904_000_000, 100_000, 10)
    assert "did not answer" in str(error.value)
    with pytest.raises(ks.ScanError):
        ks.scan_band(Modem(replies=[(0xA4, b"\x00" * 4)]), 902_000_000, 904_000_000, 100_000, 10)

    class Broken(Modem):
        def _send_command(self, *a, **k):
            raise OSError("port closed")

    with pytest.raises(ks.ScanError):
        ks.scan_band(Broken(), 902_000_000, 904_000_000, 100_000, 10)


def test_a_sweep_the_radio_cut_short_returns_what_was_measured():
    modem = Modem(short=40)
    result = ks.scan_band(modem, 902_000_000, 928_000_000, 100_000, 10)
    assert result["points"] == 40 and result["asked_points"] == 261
    assert len(modem.sent) == 1 and len(result["peak"]) == len(result["mean"]) == 40
