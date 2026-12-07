"""The companion list says which companions keep message history (OpenCoreHop).

The Communications page reads past messages from that history, so it needs to know
whether a companion has it before offering a conversation view.
"""

from types import SimpleNamespace

from repeater.web.companion_endpoints import CompanionAPIEndpoints


def _bridge(first_byte, **extra):
    key = bytes([first_byte]) + bytes(31)
    return SimpleNamespace(
        prefs=SimpleNamespace(node_name=f"node-{first_byte:02x}"),
        get_public_key=lambda: key,
        is_running=True,
        contacts=SimpleNamespace(get_count=lambda: 0, max_contacts=100),
        channels=SimpleNamespace(get_count=lambda: 0),
        message_queue=SimpleNamespace(_max_size=16),
        **extra,
    )


def _index(bridges):
    daemon = SimpleNamespace(companion_bridges=bridges, identity_manager=None)
    answer = CompanionAPIEndpoints.index.__wrapped__(CompanionAPIEndpoints(daemon_instance=daemon))
    return {item["companion_hash"]: item for item in answer["data"]}


def test_index_reports_message_history_per_companion():
    items = _index(
        {0x11: _bridge(0x11, message_history=True), 0x22: _bridge(0x22, message_history=False)}
    )
    assert items["0x11"]["message_history"] is True
    assert items["0x22"]["message_history"] is False


def test_index_reads_a_missing_setting_as_off():
    assert _index({0x33: _bridge(0x33)})["0x33"]["message_history"] is False
