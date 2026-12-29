"""NightCrate's constrained local certificate authority and server certificate."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import plistlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from nightcrate.services.lan.addresses import PERMITTED_NETWORKS, NetworkNames
from nightcrate.services.lan.store import write_atomic, write_private


class AuthorityUnreadable(RuntimeError):
    """An existing certificate authority cannot be safely loaded."""


@dataclass(frozen=True)
class Authority:
    cert_pem: bytes
    key_pem: bytes


@dataclass(frozen=True)
class ServerCertificate:
    cert_pem: bytes
    key_pem: bytes
    names: NetworkNames
    not_after: datetime


def _private_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _load_authority(cert_pem: bytes, key_pem: bytes) -> tuple[x509.Certificate, object]:
    cert = x509.load_pem_x509_certificate(cert_pem)
    key = serialization.load_pem_private_key(key_pem, password=None)
    if cert.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ) != key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ):
        raise ValueError("the authority certificate and private key do not match")
    return cert, key


def load_or_create_authority(directory: Path, computer_name: str, now: datetime) -> Authority:
    cert_path = directory / "ca.pem"
    key_path = directory / "ca-key.pem"
    if cert_path.exists() or key_path.exists():
        try:
            cert_pem = cert_path.read_bytes()
            key_pem = key_path.read_bytes()
            _load_authority(cert_pem, key_pem)
        except (OSError, ValueError, TypeError) as exc:
            raise AuthorityUnreadable(
                "NightCrate's local certificate authority can't be read. "
                "The LAN doors were left closed."
            ) from exc
        return Authority(cert_pem=cert_pem, key_pem=key_pem)

    directory.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name(
        [
            x509.NameAttribute(
                NameOID.COMMON_NAME,
                f"NightCrate on {computer_name} (local network only)",
            )
        ]
    )
    permitted = [x509.DNSName("local")]
    permitted.extend(x509.IPAddress(network) for network in PERMITTED_NETWORKS)
    subject_key_identifier = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.NameConstraints(permitted_subtrees=permitted, excluded_subtrees=None),
            critical=True,
        )
        .add_extension(subject_key_identifier, critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(subject_key_identifier),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    authority = Authority(
        cert_pem=cert.public_bytes(serialization.Encoding.PEM),
        key_pem=_private_bytes(key),
    )
    write_atomic(cert_path, authority.cert_pem)
    write_private(key_path, authority.key_pem)
    return authority


def issue_server_certificate(
    authority: Authority, names: NetworkNames, now: datetime
) -> ServerCertificate:
    if not names.dns and not names.ips:
        raise ValueError("no permitted local network name or address is available")
    ca_cert, ca_key = _load_authority(authority.cert_pem, authority.key_pem)
    if not isinstance(ca_key, ec.EllipticCurvePrivateKey):
        raise ValueError("the authority key is not an EC private key")
    key = ec.generate_private_key(ec.SECP256R1())
    common_name = names.dns[0] if names.dns else str(names.ips[0])
    sans: list[x509.GeneralName] = [x509.DNSName(value) for value in names.dns]
    sans.extend(x509.IPAddress(value) for value in names.ips)
    try:
        ca_subject_key_identifier = ca_cert.extensions.get_extension_for_class(
            x509.SubjectKeyIdentifier
        ).value
    except x509.ExtensionNotFound:
        authority_key_identifier = x509.AuthorityKeyIdentifier.from_issuer_public_key(
            ca_cert.public_key()
        )
    else:
        authority_key_identifier = x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(
            ca_subject_key_identifier
        )
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=397))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(authority_key_identifier, critical=False)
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
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    return ServerCertificate(
        cert_pem=cert.public_bytes(serialization.Encoding.PEM),
        key_pem=_private_bytes(key),
        names=names,
        not_after=now + timedelta(days=397),
    )


def needs_reissue(existing: ServerCertificate | None, names: NetworkNames, now: datetime) -> bool:
    return (
        existing is None
        or existing.names != names
        or _aware(existing.not_after) - _aware(now) <= timedelta(days=30)
    )


def _load_server(directory: Path) -> ServerCertificate | None:
    try:
        raw = json.loads((directory / "server.json").read_text(encoding="utf-8"))
        cert_pem = (directory / "server.pem").read_bytes()
        key_pem = (directory / "server-key.pem").read_bytes()
        cert = x509.load_pem_x509_certificate(cert_pem)
        key = serialization.load_pem_private_key(key_pem, password=None)
        try:
            cert.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier)
        except x509.ExtensionNotFound:
            return None
        if cert.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ) != key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ):
            return None
        names = NetworkNames(
            dns=tuple(raw["dns"]),
            ips=tuple(ipaddress.ip_address(value) for value in raw["ips"]),
        )
        return ServerCertificate(
            cert_pem=cert_pem,
            key_pem=key_pem,
            names=names,
            not_after=datetime.fromisoformat(raw["not_after"]),
        )
    except OSError, ValueError, TypeError, KeyError, json.JSONDecodeError:
        return None


def load_or_issue_server(
    directory: Path,
    authority: Authority,
    names: NetworkNames,
    now: datetime,
) -> tuple[ServerCertificate, NetworkNames | None]:
    existing = _load_server(directory)
    if existing is not None and not needs_reissue(existing, names, now):
        return existing, None
    previous = existing.names if existing is not None and existing.names != names else None
    issued = issue_server_certificate(authority, names, now)
    write_atomic(directory / "server.pem", issued.cert_pem)
    write_private(directory / "server-key.pem", issued.key_pem)
    metadata = {
        "dns": list(issued.names.dns),
        "ips": [str(value) for value in issued.names.ips],
        "not_after": issued.not_after.isoformat(),
    }
    write_atomic(
        directory / "server.json",
        (json.dumps(metadata, indent=2) + "\n").encode(),
    )
    return issued, previous


def authority_der(authority: Authority) -> bytes:
    return x509.load_pem_x509_certificate(authority.cert_pem).public_bytes(
        serialization.Encoding.DER
    )


def ios_profile(authority: Authority, display_name: str) -> bytes:
    der = authority_der(authority)
    digest = hashlib.sha256(der).hexdigest()
    profile_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"nightcrate:{digest}:profile")).upper()
    cert_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"nightcrate:{digest}:certificate")).upper()
    payload = {
        "PayloadContent": der,
        "PayloadDescription": f"Trust {display_name} on this device.",
        "PayloadDisplayName": display_name,
        "PayloadIdentifier": f"org.nightcrate.ca.{digest}.certificate",
        "PayloadType": "com.apple.security.root",
        "PayloadUUID": cert_uuid,
        "PayloadVersion": 1,
    }
    profile = {
        "PayloadContent": [payload],
        "PayloadDescription": "Trust NightCrate on this local network.",
        "PayloadDisplayName": display_name,
        "PayloadIdentifier": f"org.nightcrate.ca.{digest}",
        "PayloadOrganization": "NightCrate",
        "PayloadRemovalDisallowed": False,
        "PayloadType": "Configuration",
        "PayloadUUID": profile_uuid,
        "PayloadVersion": 1,
    }
    return plistlib.dumps(profile, fmt=plistlib.FMT_XML, sort_keys=True)
