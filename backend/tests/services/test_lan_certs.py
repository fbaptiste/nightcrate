from __future__ import annotations

import ipaddress
import json
import os
import plistlib
import socket
import ssl
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from nightcrate.services.lan import addresses
from nightcrate.services.lan.addresses import NetworkNames
from nightcrate.services.lan.certs import (
    Authority,
    AuthorityUnreadable,
    authority_der,
    ios_profile,
    issue_server_certificate,
    load_or_create_authority,
    load_or_issue_server,
    needs_reissue,
)

# The real time: TLS handshakes check these certificates against the system clock.
NOW = datetime.now(UTC).replace(microsecond=0)
NAMES = NetworkNames(
    dns=("my-mac.local",),
    ips=(ipaddress.ip_address("192.168.1.20"),),
)


def _authority(tmp_path: Path):
    return load_or_create_authority(tmp_path, "my-mac", NOW)


def _handshake(tmp_path: Path, ca_pem: bytes, cert_pem: bytes, key_pem: bytes, name: str):
    cert_path = tmp_path / "handshake-cert.pem"
    key_path = tmp_path / "handshake-key.pem"
    cert_path.write_bytes(cert_pem)
    key_path.write_bytes(key_pem)
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_path, key_path)
    client_context = ssl.create_default_context(cadata=ca_pem.decode())
    listener = socket.socket()
    try:
        listener.bind(("127.0.0.1", 0))
    except PermissionError:
        listener.close()
        pytest.skip("sandbox blocks loopback socket binding")
    listener.listen()
    listener.settimeout(1)
    errors: list[BaseException] = []

    # One byte each way, so neither side closes while the other is still
    # talking. Windows aborts a socket whose peer closed with data unread.
    server_context.num_tickets = 0

    def serve():
        try:
            conn, _ = listener.accept()
            conn.settimeout(3)
            with conn, server_context.wrap_socket(conn, server_side=True) as tls:
                if tls.recv(1) != b"x":
                    raise AssertionError("client byte missing")
                tls.sendall(b"y")
        except BaseException as exc:  # test helper reports server-side TLS failures
            errors.append(exc)
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        with socket.create_connection(listener.getsockname(), timeout=3) as conn:
            with client_context.wrap_socket(conn, server_hostname=name) as tls:
                tls.sendall(b"x")
                assert tls.recv(1) == b"y"
    finally:
        listener.close()
        thread.join(timeout=3)
    assert not thread.is_alive()
    return errors


def test_authority_extensions(tmp_path):
    authority = _authority(tmp_path)
    cert = x509.load_pem_x509_certificate(authority.cert_pem)
    basic = cert.extensions.get_extension_for_class(x509.BasicConstraints)
    usage = cert.extensions.get_extension_for_class(x509.KeyUsage)
    constraints = cert.extensions.get_extension_for_class(x509.NameConstraints)
    subject_key_id = cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    authority_key_id = cert.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier)

    assert basic.critical and basic.value == x509.BasicConstraints(ca=True, path_length=0)
    assert usage.critical and usage.value.key_cert_sign and usage.value.crl_sign
    assert constraints.critical
    assert constraints.value.permitted_subtrees == [
        x509.DNSName("local"),
        *(x509.IPAddress(network) for network in addresses.PERMITTED_NETWORKS),
    ]
    assert not subject_key_id.critical
    assert not authority_key_id.critical
    assert authority_key_id.value.key_identifier == subject_key_id.value.digest
    assert cert.not_valid_after_utc - cert.not_valid_before_utc == timedelta(days=3650)


def test_server_extensions(tmp_path):
    authority = _authority(tmp_path)
    issued = issue_server_certificate(authority, NAMES, NOW)
    cert = x509.load_pem_x509_certificate(issued.cert_pem)
    ca = x509.load_pem_x509_certificate(authority.cert_pem)
    sans = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    subject_key_id = cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    authority_key_id = cert.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier)
    basic = cert.extensions.get_extension_for_class(x509.BasicConstraints)
    usage = cert.extensions.get_extension_for_class(x509.KeyUsage)
    ca_subject_key_id = ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value

    assert sans.get_values_for_type(x509.DNSName) == list(NAMES.dns)
    assert sans.get_values_for_type(x509.IPAddress) == list(NAMES.ips)
    assert eku == x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH])
    assert not subject_key_id.critical
    assert not authority_key_id.critical
    assert authority_key_id.value.key_identifier == ca_subject_key_id.digest
    assert basic.critical and basic.value == x509.BasicConstraints(ca=False, path_length=None)
    assert usage.critical
    assert usage.value.digital_signature
    assert not any(
        (
            usage.value.content_commitment,
            usage.value.key_encipherment,
            usage.value.data_encipherment,
            usage.value.key_agreement,
            usage.value.key_cert_sign,
            usage.value.crl_sign,
        )
    )
    assert cert.not_valid_after_utc - cert.not_valid_before_utc == timedelta(days=397)
    ca.public_key().verify(
        cert.signature, cert.tbs_certificate_bytes, ec.ECDSA(cert.signature_hash_algorithm)
    )


def test_server_aki_uses_public_key_when_existing_authority_has_no_ski():
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "legacy local CA")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW)
        .not_valid_after(NOW + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    authority = Authority(
        cert_pem=cert.public_bytes(serialization.Encoding.PEM),
        key_pem=key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )

    issued = issue_server_certificate(authority, NAMES, NOW)
    server = x509.load_pem_x509_certificate(issued.cert_pem)
    authority_key_id = server.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value
    expected = x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key())

    assert authority_key_id.key_identifier == expected.key_identifier


def test_needs_reissue_on_new_address_and_near_expiry(tmp_path):
    issued, _ = load_or_issue_server(tmp_path, _authority(tmp_path), NAMES, NOW)
    assert not needs_reissue(issued, NAMES, NOW)
    changed = NetworkNames(NAMES.dns, (ipaddress.ip_address("192.168.1.21"),))
    assert needs_reissue(issued, changed, NOW)
    assert needs_reissue(issued, NAMES, issued.not_after - timedelta(days=30))


def test_existing_server_without_aki_is_reissued(tmp_path):
    authority = _authority(tmp_path)
    ca = x509.load_pem_x509_certificate(authority.cert_pem)
    ca_key = serialization.load_pem_private_key(authority.key_pem, password=None)
    key = ec.generate_private_key(ec.SECP256R1())
    legacy = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "my-mac.local")]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW)
        .not_valid_after(NOW + timedelta(days=397))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("my-mac.local")]), False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .sign(ca_key, hashes.SHA256())
    )
    legacy_pem = legacy.public_bytes(serialization.Encoding.PEM)
    (tmp_path / "server.pem").write_bytes(legacy_pem)
    (tmp_path / "server-key.pem").write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (tmp_path / "server.json").write_text(
        json.dumps(
            {
                "dns": list(NAMES.dns),
                "ips": [str(value) for value in NAMES.ips],
                "not_after": (NOW + timedelta(days=397)).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    issued, _previous = load_or_issue_server(tmp_path, authority, NAMES, NOW)

    assert issued.cert_pem != legacy_pem
    cert = x509.load_pem_x509_certificate(issued.cert_pem)
    cert.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier)


def test_existing_unreadable_authority_raises_and_is_untouched(tmp_path):
    cert = tmp_path / "ca.pem"
    key = tmp_path / "ca-key.pem"
    cert.write_bytes(b"bad cert")
    key.write_bytes(b"bad key")

    with pytest.raises(AuthorityUnreadable):
        load_or_create_authority(tmp_path, "my-mac", NOW)

    assert cert.read_bytes() == b"bad cert"
    assert key.read_bytes() == b"bad key"


def test_tls_handshake_with_only_authority_trusted(tmp_path):
    authority = _authority(tmp_path)
    issued = issue_server_certificate(authority, NAMES, NOW)
    assert (
        _handshake(tmp_path, authority.cert_pem, issued.cert_pem, issued.key_pem, "my-mac.local")
        == []
    )
    with pytest.raises(ssl.SSLCertVerificationError, match="Hostname mismatch"):
        _handshake(tmp_path, authority.cert_pem, issued.cert_pem, issued.key_pem, "example.com")


def _outside_certificate(authority):
    ca = x509.load_pem_x509_certificate(authority.cert_pem)
    ca_key = serialization.load_pem_private_key(authority.key_pem, password=None)
    key = ec.generate_private_key(ec.SECP256R1())
    try:
        ca_subject_key_id = ca.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value
    except x509.ExtensionNotFound:
        authority_key_id = x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.public_key())
    else:
        authority_key_id = x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
            ca_subject_key_id
        )
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "example.com")]))
        .issuer_name(ca.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW)
        .not_valid_after(NOW + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("example.com")]), False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(authority_key_id, critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .sign(ca_key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM), key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def test_name_outside_constraints_rejected(tmp_path):
    authority = _authority(tmp_path)
    cert_pem, key_pem = _outside_certificate(authority)
    with pytest.raises(ssl.SSLCertVerificationError, match="permitted subtree"):
        _handshake(tmp_path, authority.cert_pem, cert_pem, key_pem, "example.com")

    issued = issue_server_certificate(authority, NAMES, NOW)
    assert (
        _handshake(tmp_path, authority.cert_pem, issued.cert_pem, issued.key_pem, "my-mac.local")
        == []
    )


@pytest.mark.parametrize("name", ["a" * 29, "a" * 30, "a" * 63, "ü" * 40])
def test_long_computer_name_fits_the_authority(tmp_path, name):
    authority = load_or_create_authority(tmp_path, name, NOW)
    cert = x509.load_pem_x509_certificate(authority.cert_pem)
    common_name = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
    assert common_name.startswith(f"NightCrate on {name[:14]}")
    assert common_name.endswith(" (local network only)")
    assert len(common_name.encode()) <= 64


def test_longest_host_name_handshake(tmp_path):
    authority = _authority(tmp_path)
    name = "a" * 63 + ".local"
    issued = issue_server_certificate(authority, NetworkNames((name,), NAMES.ips), NOW)
    assert _handshake(tmp_path, authority.cert_pem, issued.cert_pem, issued.key_pem, name) == []


def test_certificates_are_valid_for_a_device_with_a_slow_clock(tmp_path):
    authority = _authority(tmp_path)
    issued = issue_server_certificate(authority, NAMES, NOW)
    for pem in (authority.cert_pem, issued.cert_pem):
        cert = x509.load_pem_x509_certificate(pem)
        assert cert.not_valid_before_utc == NOW - timedelta(days=1)
    server = x509.load_pem_x509_certificate(issued.cert_pem)
    assert issued.not_after == server.not_valid_after_utc == NOW + timedelta(days=396)


def test_server_certificate_from_a_deleted_authority_is_reissued(tmp_path):
    first, _ = load_or_issue_server(tmp_path, _authority(tmp_path), NAMES, NOW)
    (tmp_path / "ca.pem").unlink()
    (tmp_path / "ca-key.pem").unlink()
    replacement = _authority(tmp_path)

    issued, previous = load_or_issue_server(tmp_path, replacement, NAMES, NOW)

    assert issued.cert_pem != first.cert_pem
    assert previous is None
    x509.load_pem_x509_certificate(issued.cert_pem).verify_directly_issued_by(
        x509.load_pem_x509_certificate(replacement.cert_pem)
    )
    assert load_or_issue_server(tmp_path, replacement, NAMES, NOW)[0].cert_pem == issued.cert_pem


def test_certificate_names_come_from_the_certificate(tmp_path):
    authority = _authority(tmp_path)
    other = NetworkNames(NAMES.dns, (ipaddress.ip_address("192.168.1.99"),))
    load_or_issue_server(tmp_path, authority, other, NOW)
    # An older build's record that disagrees with the certificate changes nothing.
    (tmp_path / "server.json").write_text(
        json.dumps(
            {
                "dns": list(NAMES.dns),
                "ips": [str(value) for value in NAMES.ips],
                "not_after": (NOW + timedelta(days=397)).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    issued, previous = load_or_issue_server(tmp_path, authority, NAMES, NOW)

    assert previous == other
    cert = x509.load_pem_x509_certificate(issued.cert_pem)
    covered = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert tuple(covered.get_values_for_type(x509.IPAddress)) == NAMES.ips


@pytest.mark.parametrize(
    ("hostname", "expected"),
    [("BÜRO-PC", None), ("Office-PC", "office-pc.local"), ("pc.example.com", "pc.local")],
)
def test_local_name_must_fit_a_certificate(monkeypatch, hostname, expected):
    monkeypatch.setattr(addresses.sys, "platform", "win32")
    monkeypatch.setattr(addresses.socket, "gethostname", lambda: hostname)
    assert addresses.local_name() == expected


def test_private_addresses_filters(monkeypatch):
    monkeypatch.setattr(
        addresses.psutil,
        "net_if_stats",
        lambda: {"up": SimpleNamespace(isup=True), "down": SimpleNamespace(isup=False)},
    )
    monkeypatch.setattr(
        addresses.psutil,
        "net_if_addrs",
        lambda: {
            "up": [
                SimpleNamespace(family=socket.AF_INET, address="192.168.1.20"),
                SimpleNamespace(family=socket.AF_INET, address="127.0.0.1"),
                SimpleNamespace(family=socket.AF_INET, address="100.64.0.2"),
                SimpleNamespace(family=socket.AF_INET6, address="fe80::1%en0"),
                SimpleNamespace(family=socket.AF_INET6, address="fd00::2"),
            ],
            "down": [SimpleNamespace(family=socket.AF_INET, address="10.0.0.2")],
        },
    )

    assert addresses.private_addresses() == (
        ipaddress.ip_address("192.168.1.20"),
        ipaddress.ip_address("fd00::2"),
    )


def test_ios_profile_contains_der(tmp_path):
    authority = _authority(tmp_path)
    profile = plistlib.loads(ios_profile(authority, "NightCrate on my-mac"))
    assert profile["PayloadContent"][0]["PayloadContent"] == authority_der(authority)


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode asserted in store tests")
def test_private_keys_mode_0600(tmp_path):
    authority = _authority(tmp_path)
    load_or_issue_server(tmp_path, authority, NAMES, NOW)
    assert (tmp_path / "ca-key.pem").stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "server-key.pem").stat().st_mode & 0o777 == 0o600
