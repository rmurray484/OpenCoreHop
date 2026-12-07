"""The console's HTTPS certificate, made by the node itself (OpenCoreHop)."""

import os
import ssl
import stat

from repeater.web import tls_setup as tls
from repeater.web.http_server import https_redirect_target


def test_an_authority_and_a_certificate_are_made_once(tmp_path, monkeypatch):
    monkeypatch.setattr(tls, "local_addresses", lambda: ["127.0.0.1", "192.0.2.10"])
    directory = str(tmp_path / "tls")
    certificate, key = tls.ensure_certificates(directory, ["node.example"])
    for name, mode in (
        ("ca.key", 0o600),
        ("server.key", 0o600),
        ("ca.crt", 0o644),
        ("server.crt", 0o644),
    ):
        assert stat.S_IMODE(os.stat(os.path.join(directory, name)).st_mode) == mode
    seen = tls.describe(directory)
    assert (
        "node.example" in seen["names"]
        and "opencorehop.local" in seen["names"]
        and "localhost" in seen["names"]
    )
    assert seen["addresses"] == ["127.0.0.1", "192.0.2.10"]
    first = (seen["fingerprint_sha256"], seen["authority_fingerprint_sha256"])
    tls.ensure_certificates(directory, ["node.example"])  # nothing changed: nothing remade
    again = tls.describe(directory)
    assert (again["fingerprint_sha256"], again["authority_fingerprint_sha256"]) == first
    # A real TLS stack accepts the pair, and the chain checks against the authority.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    client = ssl.create_default_context(cafile=os.path.join(directory, "ca.crt"))
    assert client.verify_mode == ssl.CERT_REQUIRED


def test_a_new_address_or_name_renews_the_certificate_but_keeps_the_authority(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(tls, "local_addresses", lambda: ["127.0.0.1"])
    directory = str(tmp_path / "tls")
    tls.ensure_certificates(directory)
    before = tls.describe(directory)
    monkeypatch.setattr(tls, "local_addresses", lambda: ["127.0.0.1", "192.0.2.77"])
    tls.ensure_certificates(directory)
    after = tls.describe(directory)
    assert "192.0.2.77" in after["addresses"]
    assert after["fingerprint_sha256"] != before["fingerprint_sha256"]
    assert after["authority_fingerprint_sha256"] == before["authority_fingerprint_sha256"]


def test_a_long_host_name_still_gets_its_certificate(tmp_path, monkeypatch):
    # X.509 gives a common name 64 bytes: a 36-character host name left a node without HTTPS.
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    long_host = "relay-on-the-north-east-ridge-number-01"  # 39 characters
    monkeypatch.setattr(tls.socket, "gethostname", lambda: long_host)
    monkeypatch.setattr(tls, "local_addresses", lambda: ["127.0.0.1"])
    directory = str(tmp_path / "tls")
    longest = "a-name-" + "x" * 60 + ".example"  # 75 characters: too long for a common name
    certificate, key = tls.ensure_certificates(directory, [longest])

    with open(os.path.join(directory, "ca.crt"), "rb") as f:
        authority = x509.load_pem_x509_certificate(f.read())
    name = authority.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
    assert len(name.encode()) <= 64 and name.startswith(
        "OpenCoreHop local authority (relay-on-the-north"
    )
    seen = tls.describe(directory)
    assert (
        long_host in seen["names"]
        and f"{long_host}.local" in seen["names"]
        and longest in seen["names"]
    )
    with open(certificate, "rb") as f:
        server = x509.load_pem_x509_certificate(f.read())
    assert len(server.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value.encode()) <= 64
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(certificate, key)


def test_a_common_name_is_cut_to_what_it_can_hold():
    assert tls._fits("abc", 64) == "abc"
    assert tls._fits("é" * 40, 64) == "é" * 32  # counted in bytes, never cut inside a character
    assert tls._server_common_name(["x" * 70, "node.local"]) == "node.local"
    assert tls._server_common_name(["x" * 70]) == "opencorehop"


def test_renewal_comes_before_the_end():
    current = {"names": ["a"], "addresses": ["127.0.0.1"], "not_after": 1_000_000}
    day = 86400
    assert tls.needs_renewal(None, ["a"], []) is True
    assert tls.needs_renewal(current, ["a"], ["127.0.0.1"], now=1_000_000 - 100 * day) is False
    assert tls.needs_renewal(current, ["a"], ["127.0.0.1"], now=1_000_000 - 10 * day) is True
    assert tls.needs_renewal(current, ["a", "b"], [], now=1_000_000 - 100 * day) is True


def test_settings_default_to_https_on_with_redirect():
    assert tls.https_settings({}) == {
        "enabled": True,
        "port": 8443,
        "redirect": True,
        "certificate": None,
        "private_key": None,
        "names": [],
    }
    off = tls.https_settings(
        {"http": {"https": {"enabled": False, "port": "9443", "redirect": False}}}
    )
    assert (off["enabled"], off["port"], off["redirect"]) == (False, 9443, False)
    assert tls.https_settings({"http": {"https": {"port": "n'importe quoi"}}})["port"] == 8443
    assert tls.https_settings({"http": {"https": {"port": 70000}}})["port"] == 8443


def test_plain_http_is_sent_to_https_except_where_it_would_break_something():
    def go(**k):
        asked = {
            "scheme": "http",
            "remote_ip": "192.0.2.5",
            "host_header": "opencorehop.local:8000",
            "path": "/communications",
            "query": "",
            "https_port": 8443,
            **k,
        }
        return https_redirect_target(**asked)

    assert go() == "https://opencorehop.local:8443/communications"
    assert go(query="a=1&b=2") == "https://opencorehop.local:8443/communications?a=1&b=2"
    assert go(host_header="192.0.2.9:8000", path="") == "https://192.0.2.9:8443/"
    assert go(host_header="[2001:db8::1]:8000") == "https://[2001:db8::1]:8443/communications"
    assert go(scheme="https") is None
    assert go(https_port=None) is None
    for loopback in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        assert go(remote_ip=loopback) is None  # this machine's own tools keep working
    assert go(upgrade="WebSocket") is None
    for bad in ("", "evil.example/\r\nSet-Cookie: x", "a b", "héhé"):
        assert go(host_header=bad) is None  # never echoed into a redirect
