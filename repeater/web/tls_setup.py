"""HTTPS for the web console, made by the node itself (OpenCoreHop).

A node is a product that must stand alone: no reverse proxy, no public name, no Internet.
So it makes its own small authority and its own certificate, the way a router does, serves
the console over HTTPS and renews by itself. A browser warns the first time, because it
does not know that authority; the link is encrypted all the same. Importing the authority's
certificate (offered by the console) on a device removes the warning there.

Files, in <config directory>/tls, keys readable by the service only:
    ca.key  ca.crt        the node's authority (10 years)
    server.key server.crt the console's certificate (13 months, renewed 45 days before its end
                          or when the node's names or addresses change)
"""

import datetime
import ipaddress
import logging
import os
import socket
import subprocess  # nosec B404 - fixed system commands, no shell
from typing import List, Optional, Tuple

logger = logging.getLogger("Tls")

CA_DAYS = 3650
SERVER_DAYS = 397  # browsers refuse longer ones
RENEW_BEFORE_DAYS = 45
DEFAULT_PORT = 8443


def local_names(extra: Optional[List[str]] = None) -> List[str]:
    """Names this node answers to: its host name, the .local form, localhost."""
    host = socket.gethostname().split(".")[0].lower()
    names = ["localhost", "opencorehop.local"]
    if host:
        names += [host, f"{host}.local"]
    for name in extra or []:
        if isinstance(name, str) and name.strip():
            names.append(name.strip().lower())
    return sorted(set(names))


def local_addresses() -> List[str]:
    """Addresses of this machine (IPv4, and IPv6 that is not link-local), loopback included."""
    found = {"127.0.0.1", "::1"}
    try:
        out = subprocess.run(  # nosec B603 - fixed command, no shell
            ["/usr/sbin/ip", "-o", "addr", "show"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
        for line in out.splitlines():
            parts = line.split()
            for kind in ("inet", "inet6"):
                if kind in parts:
                    address = parts[parts.index(kind) + 1].split("/")[0]
                    if not address.lower().startswith("fe80"):
                        found.add(address)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(
                ("192.0.2.1", 9)
            )  # no packet is sent: only asks which address would be used
            found.add(probe.getsockname()[0])
        finally:
            probe.close()
    except OSError:
        pass
    valid = []
    for address in found:
        try:
            valid.append(str(ipaddress.ip_address(address)))
        except ValueError:
            continue
    return sorted(set(valid))


def _write(path: str, data: bytes, mode: int) -> None:
    descriptor = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(descriptor, "wb") as f:
        f.write(data)
    os.chmod(path + ".tmp", mode)
    os.replace(path + ".tmp", path)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


# X.509 gives a common name 64 bytes. A long host name went past it, and the node was
# left without a certificate, so without HTTPS (seen on 2026-12-07 with a 36-character name).
_COMMON_NAME_MAX = 64


def _fits(value: str, room: int = _COMMON_NAME_MAX) -> str:
    """The value cut to the bytes a common name can hold."""
    while len(value.encode("utf-8")) > room:
        value = value[:-1]
    return value


def _authority_common_name() -> str:
    before, after = "OpenCoreHop local authority (", ")"
    host = _fits(socket.gethostname(), _COMMON_NAME_MAX - len(before) - len(after))
    return f"{before}{host}{after}"


def _server_common_name(names: List[str]) -> str:
    """The first name that fits: the full list is in the alternative names, which have room."""
    for name in names:
        if name and len(name.encode("utf-8")) <= _COMMON_NAME_MAX:
            return name
    return "opencorehop"


def _make_authority(directory: str) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "OpenCoreHop"),
            x509.NameAttribute(NameOID.COMMON_NAME, _authority_common_name()),
        ]
    )
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_now() - datetime.timedelta(days=1))
        .not_valid_after(_now() + datetime.timedelta(days=CA_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    _write(
        os.path.join(directory, "ca.key"),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        0o600,
    )
    _write(
        os.path.join(directory, "ca.crt"),
        certificate.public_bytes(serialization.Encoding.PEM),
        0o644,
    )


def _make_server(directory: str, names: List[str], addresses: List[str]) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    with open(os.path.join(directory, "ca.key"), "rb") as f:
        ca_key = serialization.load_pem_private_key(f.read(), password=None)
    with open(os.path.join(directory, "ca.crt"), "rb") as f:
        ca = x509.load_pem_x509_certificate(f.read())
    key = ec.generate_private_key(ec.SECP256R1())
    alternative = [x509.DNSName(name) for name in names] + [
        x509.IPAddress(ipaddress.ip_address(address)) for address in addresses
    ]
    certificate = (
        x509.CertificateBuilder()
        .subject_name(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, _server_common_name(names))])
        )
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(_now() - datetime.timedelta(days=1))
        .not_valid_after(_now() + datetime.timedelta(days=SERVER_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName(alternative), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )
    _write(
        os.path.join(directory, "server.key"),
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        0o600,
    )
    # The authority's certificate follows: a client that trusts it can check the chain.
    _write(
        os.path.join(directory, "server.crt"),
        certificate.public_bytes(serialization.Encoding.PEM)
        + ca.public_bytes(serialization.Encoding.PEM),
        0o644,
    )


def describe(directory: str) -> Optional[dict]:
    """What the console's certificate covers and until when, or None when there is none."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes

        with open(os.path.join(directory, "server.crt"), "rb") as f:
            certificate = x509.load_pem_x509_certificates(f.read())[0]
        with open(os.path.join(directory, "ca.crt"), "rb") as f:
            ca = x509.load_pem_x509_certificate(f.read())
        alternative = certificate.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value
        return {
            "names": sorted(alternative.get_values_for_type(x509.DNSName)),
            "addresses": sorted(str(a) for a in alternative.get_values_for_type(x509.IPAddress)),
            "not_after": int(certificate.not_valid_after_utc.timestamp()),
            "authority_not_after": int(ca.not_valid_after_utc.timestamp()),
            "authority_fingerprint_sha256": ca.fingerprint(hashes.SHA256()).hex(),
            "fingerprint_sha256": certificate.fingerprint(hashes.SHA256()).hex(),
        }
    except Exception:  # noqa: BLE001 - missing or unreadable means "none"
        return None


def needs_renewal(
    current: Optional[dict], names: List[str], addresses: List[str], now: Optional[float] = None
) -> bool:
    if current is None:
        return True
    now = _now().timestamp() if now is None else now
    if current["not_after"] - now < RENEW_BEFORE_DAYS * 86400:
        return True
    return not (set(names) <= set(current["names"]) and set(addresses) <= set(current["addresses"]))


def ensure_certificates(directory: str, extra_names: Optional[List[str]] = None) -> Tuple[str, str]:
    """Make or renew the authority and the console's certificate. Returns (certificate, key) paths."""
    os.makedirs(directory, mode=0o750, exist_ok=True)
    if not (
        os.path.isfile(os.path.join(directory, "ca.key"))
        and os.path.isfile(os.path.join(directory, "ca.crt"))
    ):
        _make_authority(directory)
        logger.warning("[Tls] a local authority was made for this node in %s", directory)
    names, addresses = local_names(extra_names), local_addresses()
    if needs_renewal(describe(directory), names, addresses):
        _make_server(directory, names, addresses)
        logger.warning("[Tls] console certificate made for %s", ", ".join(names + addresses))
    return os.path.join(directory, "server.crt"), os.path.join(directory, "server.key")


def https_settings(config: dict) -> dict:
    """The http.https settings with their defaults: on, port 8443, plain HTTP redirected."""
    http = config.get("http") if isinstance(config, dict) else None
    https = (http or {}).get("https") if isinstance(http, dict) else None
    https = https if isinstance(https, dict) else {}
    try:
        port = int(https.get("port") or DEFAULT_PORT)
    except (TypeError, ValueError):
        port = DEFAULT_PORT
    return {
        "enabled": https.get("enabled", True) is not False,
        "port": port if 1 <= port <= 65535 else DEFAULT_PORT,
        "redirect": https.get("redirect", True) is not False,
        "certificate": https.get("certificate") or None,
        "private_key": https.get("private_key") or None,
        "names": https.get("names") if isinstance(https.get("names"), list) else [],
    }
