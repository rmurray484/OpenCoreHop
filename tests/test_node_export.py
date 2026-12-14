"""A whole node in one encrypted file, and back (OpenCoreHop)."""

import os
import sqlite3
import stat

import pytest

from repeater import node_export as ne
from repeater.web import node_export_endpoints as nee

PASSPHRASE = "une phrase assez longue"


def _node(tmp_path, name="a"):
    root = tmp_path / name
    (root / "etc").mkdir(parents=True)
    storage = root / "var"
    (storage / ".config" / "openhop_repeater").mkdir(parents=True)
    config = root / "etc" / "config.yaml"
    config.write_text(f"repeater:\n  node_name: Essai\nstorage:\n  storage_dir: {storage}\n")
    (root / "etc" / "ntp-servers").write_text("192.0.2.1\n")
    (storage / "metrics.rrd").write_bytes(b"RRD" + bytes(200))
    (storage / "periodic_adverts.json").write_text('{"repeater": 1}')
    (storage / ".config" / "openhop_repeater" / "identity.key").write_bytes(b"cle-privee")
    (storage / "tiles").mkdir()
    (storage / "tiles" / "grosse.png").write_bytes(bytes(5000))
    db = sqlite3.connect(storage / "repeater.db")
    db.execute("create table messages (id integer primary key, texte text)")
    db.executemany("insert into messages (texte) values (?)", [("un",), ("deux",)])
    db.commit()
    db.close()
    return str(config), str(storage)


def test_a_round_trip_brings_everything_back(tmp_path):
    config, storage = _node(tmp_path, "a")
    sealed = ne.export_node(config, storage, PASSPHRASE, "Essai", "1.2.3")
    other_config, other_storage = (
        str(tmp_path / "b" / "etc" / "config.yaml"),
        str(tmp_path / "b" / "var"),
    )
    done = ne.restore_node(sealed, PASSPHRASE, other_config, other_storage)
    assert done["node_name"] == "Essai" and done["set_aside_in"] is None
    assert open(other_config).read() == open(config).read()
    assert open(os.path.join(os.path.dirname(other_config), "ntp-servers")).read() == "192.0.2.1\n"
    key = os.path.join(other_storage, ".config", "openhop_repeater", "identity.key")
    assert open(key, "rb").read() == b"cle-privee" and stat.S_IMODE(os.stat(key).st_mode) == 0o600
    rows = (
        sqlite3.connect(os.path.join(other_storage, "repeater.db"))
        .execute("select texte from messages")
        .fetchall()
    )
    assert rows == [("un",), ("deux",)]
    assert not os.path.exists(os.path.join(other_storage, "tiles"))  # downloaded again, not carried
    assert stat.S_IMODE(os.stat(other_config).st_mode) == 0o640


def test_nothing_readable_without_the_passphrase(tmp_path):
    config, storage = _node(tmp_path)
    sealed = ne.export_node(config, storage, PASSPHRASE)
    assert sealed.startswith(ne.MAGIC)
    for secret in (b"cle-privee", b"node_name", b"Essai", b"messages"):
        assert secret not in sealed
    with pytest.raises(ne.ExportError, match="Wrong passphrase"):
        ne.decrypt(sealed, "une autre phrase longue")


def test_a_damaged_or_foreign_file_restores_nothing(tmp_path):
    config, storage = _node(tmp_path)
    sealed = bytearray(ne.export_node(config, storage, PASSPHRASE))
    sealed[-20] ^= 0x01
    target = tmp_path / "c"
    with pytest.raises(ne.ExportError):
        ne.restore_node(bytes(sealed), PASSPHRASE, str(target / "config.yaml"), str(target / "var"))
    assert not target.exists()
    with pytest.raises(ne.ExportError, match="not an OpenCoreHop"):
        ne.decrypt(b"n'importe quoi", PASSPHRASE)
    with pytest.raises(ne.ExportError, match="cut short"):
        ne.decrypt(ne.MAGIC + b"court", PASSPHRASE)


def test_an_archive_with_an_unexpected_file_is_refused():
    plain = ne.build_archive({"config/config.yaml": b"a: 1\n", "../../etc/passwd": b"x"})
    with pytest.raises(ne.ExportError):
        ne.open_archive(plain)
    plain = ne.build_archive({"config/config.yaml": b"a: 1\n", "storage/autre.bin": b"x"})
    with pytest.raises(ne.ExportError, match="does not match"):
        ne.open_archive(plain)
    with pytest.raises(ne.ExportError, match="no configuration"):
        ne.open_archive(ne.build_archive({"storage/metrics.rrd": b"x"}))


def test_a_short_passphrase_is_refused(tmp_path):
    config, storage = _node(tmp_path)
    with pytest.raises(ne.ExportError, match="at least"):
        ne.export_node(config, storage, "court")
    with pytest.raises(ne.ExportError):
        ne.export_node(config, storage, None)


def test_restoring_over_a_node_sets_its_files_aside_first(tmp_path):
    config, storage = _node(tmp_path, "a")
    sealed = ne.export_node(config, storage, PASSPHRASE)
    other_config, other_storage = _node(tmp_path, "b")
    open(other_config, "w").write("repeater:\n  node_name: Ancien\n")
    open(os.path.join(other_storage, "repeater.db-wal"), "wb").write(b"reste")
    done = ne.restore_node(sealed, PASSPHRASE, other_config, other_storage)
    aside = done["set_aside_in"]
    assert "Ancien" in open(os.path.join(aside, "config_config.yaml")).read()
    assert stat.S_IMODE(os.stat(aside).st_mode) == 0o700
    assert "Essai" in open(other_config).read()
    assert not os.path.exists(os.path.join(other_storage, "repeater.db-wal"))


def test_the_command_line_exports_inspects_and_restores(tmp_path, capsys):
    config, storage = _node(tmp_path, "a")
    secret = tmp_path / "phrase"
    secret.write_text(PASSPHRASE + "\n")
    out = str(tmp_path / "node.opencorehop")
    assert ne.main(["export", out, "--config", config, "--passphrase-file", str(secret)]) == 0
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    assert ne.main(["inspect", out, "--passphrase-file", str(secret)]) == 0
    assert "storage/repeater.db" in capsys.readouterr().out
    target = tmp_path / "neuf"
    assert (
        ne.main(
            [
                "restore",
                out,
                "--config",
                str(target / "config.yaml"),
                "--storage-dir",
                str(target / "var"),
                "--passphrase-file",
                str(secret),
            ]
        )
        == 0
    )
    assert (target / "var" / "repeater.db").exists()
    wrong = tmp_path / "mauvaise"
    wrong.write_text("pas la bonne phrase\n")
    assert ne.main(["inspect", out, "--passphrase-file", str(wrong)]) == 1


def test_exports_in_a_folder_are_listed_newest_first_and_pruned(tmp_path):
    for index, name in enumerate(["a", "b", "c", "d"]):
        path = tmp_path / f"node-{name}{nee.SUFFIX}"
        path.write_bytes(b"x")
        os.utime(path, (1000 + index, 1000 + index))
    (tmp_path / "autre.txt").write_text("x")
    assert [item["name"][5] for item in nee.list_exports(str(tmp_path))] == ["d", "c", "b", "a"]
    assert sorted(nee.prune(str(tmp_path), 2)) == [f"node-a{nee.SUFFIX}", f"node-b{nee.SUFFIX}"]
    assert (tmp_path / "autre.txt").exists()
    assert nee.list_exports(None) == [] and nee.list_exports(str(tmp_path / "absent")) == []


def test_the_export_folder_must_exist_and_be_writable(tmp_path):
    assert nee.check_directory(str(tmp_path) + "/") == str(tmp_path)
    for bad in (None, "relatif", str(tmp_path / "absent")):
        with pytest.raises(ne.ExportError):
            nee.check_directory(bad)


def test_the_file_name_is_safe_whatever_the_node_is_called():
    name = nee.export_file_name("NODE-OBS/../HILLTOP 01🔒", when=0)
    assert "/" not in name and ".." not in name and name.endswith(nee.SUFFIX)
    assert nee.export_file_name("", when=0).startswith("node-")


# --- the padlock: the node closes exports alone, only the passphrase opens them ---


def test_a_padlock_closes_what_only_the_passphrase_opens(tmp_path):
    config, storage = _node(tmp_path)
    padlock = ne.make_padlock(PASSPHRASE)
    assert set(padlock) == {"salt", "public_key"}  # nothing in it can open an export
    sealed = ne.export_node_with_padlock(config, storage, padlock, "Essai")
    assert sealed.startswith(ne.MAGIC_PADLOCK)
    for secret in (b"cle-privee", b"node_name", b"Essai"):
        assert secret not in sealed
    assert ne.describe(sealed, PASSPHRASE)["node_name"] == "Essai"
    with pytest.raises(ne.ExportError, match="Wrong passphrase"):
        ne.describe(sealed, "une autre phrase longue")
    target = tmp_path / "neuf"
    done = ne.restore_node(sealed, PASSPHRASE, str(target / "config.yaml"), str(target / "var"))
    assert "storage/repeater.db" in done["restored"]


def test_two_padlocks_of_one_passphrase_differ_and_both_work(tmp_path):
    config, storage = _node(tmp_path)
    first, second = ne.make_padlock(PASSPHRASE), ne.make_padlock(PASSPHRASE)
    assert first != second
    for padlock in (first, second):
        assert ne.describe(ne.export_node_with_padlock(config, storage, padlock), PASSPHRASE)[
            "files"
        ]


def test_a_damaged_padlock_or_export_is_refused(tmp_path):
    config, storage = _node(tmp_path)
    for bad in (
        None,
        {},
        {"salt": "zz", "public_key": "00"},
        {"salt": "00" * 16, "public_key": "00" * 5},
    ):
        with pytest.raises(ne.ExportError):
            ne.export_node_with_padlock(config, storage, bad)
    sealed = bytearray(ne.export_node_with_padlock(config, storage, ne.make_padlock(PASSPHRASE)))
    sealed[30] ^= 1  # inside the sealed key
    with pytest.raises(ne.ExportError):
        ne.describe(bytes(sealed), PASSPHRASE)
    with pytest.raises(ne.ExportError, match="cut short"):
        ne.decrypt(ne.MAGIC_PADLOCK + b"court", PASSPHRASE)
    with pytest.raises(ne.ExportError, match="at least"):
        ne.make_padlock("court")


def test_the_nightly_export_is_due_once_a_day_from_its_hour():
    import time as _time

    day = _time.mktime((2026, 12, 1, 0, 0, 0, 0, 0, -1))
    at = lambda h, m=0: day + h * 3600 + m * 60  # noqa: E731
    assert nee.automatic_due(at(2, 59), 3, None) is False
    assert nee.automatic_due(at(3, 0), 3, None) is True
    assert nee.automatic_due(at(9), 3, at(3, 5)) is False  # already done today
    assert nee.automatic_due(at(9), 3, at(3, 5) - 86400) is True  # yesterday's does not count
    assert nee.automatic_due(at(1), 3, at(3, 5) - 86400) is False  # not yet today's hour
    for off in (None, "3", True, 24, -1):
        assert nee.automatic_due(at(12), off, None) is False


def _endpoints(tmp_path, settings):
    from types import SimpleNamespace

    config_path, storage = _node(tmp_path, "auto")
    api = SimpleNamespace(
        config={
            "repeater": {"node_name": "Essai"},
            "storage": {"storage_dir": storage},
            "node_export": settings,
        },
        config_manager=SimpleNamespace(config_path=config_path, save_to_file=lambda: True),
    )
    return nee.NodeExportAPIEndpoints(api, start_scheduler=False), storage


def test_the_automatic_export_writes_once_then_waits_for_tomorrow(tmp_path):
    import time as _time

    out = tmp_path / "partage"
    out.mkdir()
    ep, storage = _endpoints(
        tmp_path, {"directory": str(out), "padlock": ne.make_padlock(PASSPHRASE), "hour": 0}
    )
    now = _time.time()
    name = ep.run_automatic(now)
    assert name and (out / name).exists()
    assert ne.describe((out / name).read_bytes(), PASSPHRASE)["node_name"] == "Essai"
    assert ep.run_automatic(now + 60) is None
    state = nee.read_state(storage)
    assert state["last_name"] == name and state["last_error"] is None


def test_a_share_that_is_down_is_noted_and_does_not_stop_anything(tmp_path):
    import time as _time

    ep, storage = _endpoints(
        tmp_path,
        {"directory": str(tmp_path / "absent"), "padlock": ne.make_padlock(PASSPHRASE), "hour": 0},
    )
    now = _time.time()
    assert ep.run_automatic(now) is None
    assert "does not exist" in nee.read_state(storage)["last_error"]
    assert ep.run_automatic(now + 600) is None  # not hammered: one try an hour
    assert nee.read_state(storage)["last_try"] == now


def test_nothing_automatic_without_a_padlock_or_an_hour(tmp_path):
    out = tmp_path / "partage"
    out.mkdir()
    ep, _storage = _endpoints(tmp_path, {"directory": str(out), "hour": 0})
    assert ep.run_automatic() is None
    ep, _storage = _endpoints(
        tmp_path / "b", {"directory": str(out), "padlock": ne.make_padlock(PASSPHRASE)}
    )
    assert ep.run_automatic() is None
    assert list(out.iterdir()) == []


def test_the_console_certificate_travels_with_the_node(tmp_path):
    config, storage = _node(tmp_path, "a")
    tls = os.path.join(os.path.dirname(config), "tls")
    os.makedirs(tls)
    contents = {
        "ca.crt": b"autorite",
        "ca.key": b"cle de l autorite",
        "server.crt": b"certificat",
        "server.key": b"cle du serveur",
    }
    for name, data in contents.items():
        with open(os.path.join(tls, name), "wb") as f:
            f.write(data)
    sealed = ne.export_node(config, storage, PASSPHRASE, "Essai", "1.2.3")
    assert b"cle de l autorite" not in sealed  # sealed like the rest
    other_config, other_storage = (
        str(tmp_path / "b" / "etc" / "config.yaml"),
        str(tmp_path / "b" / "var"),
    )
    done = ne.restore_node(sealed, PASSPHRASE, other_config, other_storage)
    other_tls = os.path.join(os.path.dirname(other_config), "tls")
    for name, data in contents.items():
        path = os.path.join(other_tls, name)
        assert open(path, "rb").read() == data
        assert stat.S_IMODE(os.stat(path).st_mode) == (0o600 if name.endswith(".key") else 0o644)
    assert stat.S_IMODE(os.stat(other_tls).st_mode) == 0o750
    assert "config/tls/ca.key" in done["restored"]


def test_a_node_without_its_own_certificate_exports_as_before(tmp_path):
    config, storage = _node(tmp_path, "a")
    sealed = ne.export_node(config, storage, PASSPHRASE, "Essai", "1.2.3")
    other_config, other_storage = (
        str(tmp_path / "b" / "etc" / "config.yaml"),
        str(tmp_path / "b" / "var"),
    )
    done = ne.restore_node(sealed, PASSPHRASE, other_config, other_storage)
    assert not any(name.startswith("config/tls/") for name in done["restored"])
    assert not os.path.exists(os.path.join(os.path.dirname(other_config), "tls"))
