"""Export a whole node to one encrypted file, and bring it back (OpenCoreHop).

What makes this node itself goes into the archive: its configuration (identities, rooms,
companions, passwords), its identity key file when it has one, the database (messages,
contacts, packet history), the metrics, the advert schedule and the NTP servers.
Left out: map tiles (downloaded again), plug-in downloads, and the modem backups.

The archive holds private keys, so it is always encrypted with a passphrase:
scrypt (n=2**15, r=8, p=1) derives the key, AES-256-GCM seals the archive. Nothing in the
file says what it contains until it is opened with the right passphrase.

    python -m repeater.node_export export  FILE          (asks for the passphrase)
    python -m repeater.node_export inspect FILE          (lists what is inside)
    python -m repeater.node_export restore FILE --config /etc/openhop_repeater/config.yaml

Restore is done with the repeater service stopped; it sets the previous files aside first.
"""

import getpass
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from typing import Dict, Optional

MAGIC = b"OPENCOREHOP-NODE-1\n"
SALT_BYTES = 16
NONCE_BYTES = 12
SCRYPT_N = 2**15
MIN_PASSPHRASE = 10
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
# Name in the archive -> where it lives, relative to the storage directory.
STORAGE_FILES = {
    "storage/metrics.rrd": "metrics.rrd",
    "storage/periodic_adverts.json": "periodic_adverts.json",
    "storage/identity.key": os.path.join(".config", "openhop_repeater", "identity.key"),
}
CONFIG_SIDE_FILES = {"config/ntp-servers": "ntp-servers"}


class ExportError(Exception):
    """A message for the operator."""


def _key(passphrase: str, salt: bytes) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    return Scrypt(salt=salt, length=32, n=SCRYPT_N, r=8, p=1).derive(passphrase.encode("utf-8"))


def check_passphrase(passphrase) -> str:
    if not isinstance(passphrase, str) or len(passphrase) < MIN_PASSPHRASE:
        raise ExportError(f"The passphrase must have at least {MIN_PASSPHRASE} characters.")
    return passphrase


def encrypt(plain: bytes, passphrase: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    salt, nonce = os.urandom(SALT_BYTES), os.urandom(NONCE_BYTES)
    return MAGIC + salt + nonce + AESGCM(_key(passphrase, salt)).encrypt(nonce, plain, MAGIC)


def decrypt(sealed: bytes, passphrase: str) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not sealed.startswith(MAGIC):
        raise ExportError("This file is not an OpenCoreHop node export.")
    body = sealed[len(MAGIC) :]
    if len(body) < SALT_BYTES + NONCE_BYTES + 16:
        raise ExportError("This export is cut short.")
    salt, nonce = body[:SALT_BYTES], body[SALT_BYTES : SALT_BYTES + NONCE_BYTES]
    try:
        return AESGCM(_key(passphrase, salt)).decrypt(nonce, body[SALT_BYTES + NONCE_BYTES :], MAGIC)
    except InvalidTag:
        raise ExportError("Wrong passphrase, or the file was damaged.") from None


def _database_snapshot(path: str) -> Optional[bytes]:
    """A consistent copy of a live SQLite database, taken with its own backup call."""
    if not os.path.isfile(path):
        return None
    with tempfile.TemporaryDirectory() as directory:
        copy = os.path.join(directory, "repeater.db")
        source = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            target = sqlite3.connect(copy)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        with open(copy, "rb") as f:
            return f.read()


def collect(config_path: str, storage_dir: str) -> Dict[str, bytes]:
    """Everything that goes into the archive, by archive name."""
    files: Dict[str, bytes] = {}
    try:
        with open(config_path, "rb") as f:
            files["config/config.yaml"] = f.read()
    except OSError as exc:
        raise ExportError(f"The configuration could not be read: {exc}") from None
    for name, relative in CONFIG_SIDE_FILES.items():
        path = os.path.join(os.path.dirname(config_path), relative)
        if os.path.isfile(path):
            with open(path, "rb") as f:
                files[name] = f.read()
    database = _database_snapshot(os.path.join(storage_dir, "repeater.db"))
    if database is not None:
        files["storage/repeater.db"] = database
    for name, relative in STORAGE_FILES.items():
        path = os.path.join(storage_dir, relative)
        if os.path.isfile(path):
            with open(path, "rb") as f:
                files[name] = f.read()
    return files


def build_archive(files: Dict[str, bytes], node_name: str = "", version: str = "") -> bytes:
    manifest = {
        "format": 1,
        "created": int(time.time()),
        "node_name": node_name,
        "version": version,
        "files": {
            name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in sorted(files.items())
        },
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in [("manifest.json", json.dumps(manifest, indent=1).encode())] + sorted(
            files.items()
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o600
            info.mtime = manifest["created"]
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def open_archive(plain: bytes) -> tuple:
    """Return (manifest, files) after checking every file against the manifest."""
    files: Dict[str, bytes] = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(plain), mode="r:gz") as archive:
            for member in archive.getmembers():
                # Only plain files with the names this module writes: never a path outside.
                if not member.isfile() or member.name.startswith(("/", "..")) or ".." in member.name:
                    raise ExportError("This export holds something unexpected; nothing was restored.")
                files[member.name] = archive.extractfile(member).read()
    except tarfile.TarError as exc:
        raise ExportError(f"This export cannot be read: {exc}") from None
    try:
        manifest = json.loads(files.pop("manifest.json"))
    except (KeyError, ValueError):
        raise ExportError("This export has no readable manifest.") from None
    known = set(STORAGE_FILES) | set(CONFIG_SIDE_FILES) | {"config/config.yaml", "storage/repeater.db"}
    for name, data in files.items():
        entry = (manifest.get("files") or {}).get(name)
        if name not in known or not entry or hashlib.sha256(data).hexdigest() != entry.get("sha256"):
            raise ExportError(f"'{name}' does not match the manifest; nothing was restored.")
    if "config/config.yaml" not in files:
        raise ExportError("This export has no configuration; nothing was restored.")
    return manifest, files


def export_node(config_path: str, storage_dir: str, passphrase: str, node_name: str = "", version: str = "") -> bytes:
    check_passphrase(passphrase)
    sealed = encrypt(build_archive(collect(config_path, storage_dir), node_name, version), passphrase)
    if len(sealed) > MAX_ARCHIVE_BYTES:
        raise ExportError("The export is larger than expected; nothing was written.")
    return sealed


def write_private(path: str, data: bytes, mode: int = 0o600) -> None:
    """Write a file whole, readable by its owner only, replacing it in one step."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".export-")
    try:
        with os.fdopen(descriptor, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        if os.path.exists(temporary):
            os.unlink(temporary)
        raise


def restore_node(sealed: bytes, passphrase: str, config_path: str, storage_dir: str) -> dict:
    """Put an export back. The service must be stopped. Returns what was done."""
    manifest, files = open_archive(decrypt(sealed, passphrase))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    aside = os.path.join(storage_dir, f"before-restore-{stamp}")
    targets = {"config/config.yaml": config_path, "storage/repeater.db": os.path.join(storage_dir, "repeater.db")}
    for name, relative in STORAGE_FILES.items():
        targets[name] = os.path.join(storage_dir, relative)
    for name, relative in CONFIG_SIDE_FILES.items():
        targets[name] = os.path.join(os.path.dirname(config_path), relative)
    kept = []
    for name in files:
        path = targets[name]
        if os.path.isfile(path):
            os.makedirs(aside, mode=0o700, exist_ok=True)
            shutil.copy2(path, os.path.join(aside, name.replace("/", "_")))
            kept.append(name)
    # A database left in write-ahead mode keeps side files that belong to the old content.
    for suffix in ("-wal", "-shm"):
        side = targets["storage/repeater.db"] + suffix
        if "storage/repeater.db" in files and os.path.exists(side):
            os.unlink(side)
    for name, data in files.items():
        mode = 0o640 if name == "config/config.yaml" else 0o600 if name.endswith("identity.key") else 0o644
        write_private(targets[name], data, mode)
    return {
        "node_name": manifest.get("node_name"),
        "created": manifest.get("created"),
        "restored": sorted(files),
        "set_aside_in": aside if kept else None,
    }


def _storage_dir_of(config_path: str) -> str:
    import yaml

    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}
    return (config.get("storage") or {}).get("storage_dir") or "/var/lib/openhop_repeater"


def _node_name_of(config_path: str) -> str:
    import yaml

    try:
        with open(config_path, encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
        return str((config.get("repeater") or {}).get("node_name") or "")
    except (OSError, ValueError):
        return ""


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m repeater.node_export", description=__doc__.split("\n")[0])
    parser.add_argument("action", choices=("export", "inspect", "restore"))
    parser.add_argument("file")
    parser.add_argument("--config", default="/etc/openhop_repeater/config.yaml")
    parser.add_argument("--storage-dir", help="where the node keeps its data (read from the config by default)")
    parser.add_argument("--passphrase-file", help="a file whose first line is the passphrase (else it is asked)")
    args = parser.parse_args(argv)
    try:
        if args.passphrase_file:
            with open(args.passphrase_file, encoding="utf-8") as f:
                passphrase = f.readline().rstrip("\n")
        else:
            passphrase = getpass.getpass("Passphrase of the export: ")
        if args.action == "export":
            storage = args.storage_dir or _storage_dir_of(args.config)
            sealed = export_node(args.config, storage, passphrase, _node_name_of(args.config))
            write_private(args.file, sealed)
            print(f"Exported to {args.file} ({len(sealed)} bytes).")
            return 0
        with open(args.file, "rb") as f:
            sealed = f.read()
        if args.action == "inspect":
            manifest, files = open_archive(decrypt(sealed, passphrase))
            print(f"Node: {manifest.get('node_name') or '?'}, exported {time.ctime(manifest.get('created', 0))}")
            for name, data in sorted(files.items()):
                print(f"  {name}  {len(data)} bytes")
            return 0
        # restore: the target config may not exist yet, so the storage directory comes from
        # the option, or from the configuration inside the export.
        storage = args.storage_dir
        if not storage:
            import yaml

            _manifest, files = open_archive(decrypt(sealed, passphrase))
            inside = yaml.safe_load(files["config/config.yaml"]) or {}
            storage = (inside.get("storage") or {}).get("storage_dir") or "/var/lib/openhop_repeater"
        done = restore_node(sealed, passphrase, args.config, storage)
        print(f"Restored {done['node_name'] or 'the node'}: {', '.join(done['restored'])}")
        if done["set_aside_in"]:
            print(f"The files that were there are kept in {done['set_aside_in']}")
        return 0
    except ExportError as exc:
        print(f"Not done: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"Not done: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
