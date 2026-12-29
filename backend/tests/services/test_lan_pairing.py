from __future__ import annotations

import ipaddress
from datetime import UTC, datetime, timedelta

from nightcrate.services.lan.addresses import NetworkNames
from nightcrate.services.lan.pairing import (
    ALPHABET,
    PairingCodes,
    add_device,
    cookie_value,
    format_code,
    hash_secret,
    lookup,
    new_device_secret,
)
from nightcrate.services.lan.store import DevicesFile, ForgottenDevice, PairedDevice

NOW = datetime(2026, 11, 22, 12, tzinfo=UTC)


def _codes() -> PairingCodes:
    values = iter("K7Q4MD" * 10)
    return PairingCodes(lambda _alphabet: next(values))


def _device(id: str, name: str, address: str, secret: str = "secret") -> PairedDevice:
    return PairedDevice(
        id=id,
        name=name,
        address=address,
        paired_at=NOW,
        last_used_at=NOW,
        secret_sha256=hash_secret(secret),
    )


def test_code_alphabet_and_format():
    issued = _codes().new_code(NOW)
    assert issued.code == "K7Q4MD"
    assert set(issued.code) <= set(ALPHABET)
    assert format_code(issued.code) == "K7Q 4MD"


def test_code_once_only():
    codes = _codes()
    codes.new_code(NOW)
    assert codes.check("k7q-4md", NOW) == "ok"
    assert codes.check("K7Q4MD", NOW) == "no_code"


def test_code_expires_after_10_minutes():
    codes = _codes()
    codes.new_code(NOW)
    assert codes.check("K7Q4MD", NOW + timedelta(minutes=10)) == "expired"


def test_five_wrong_tries_end_code():
    codes = _codes()
    codes.new_code(NOW)
    assert [codes.check("AAAAAA", NOW) for _ in range(5)] == [
        "wrong",
        "wrong",
        "wrong",
        "wrong",
        "too_many",
    ]
    assert codes.check("K7Q4MD", NOW) == "no_code"


def test_twenty_failures_close_pairing_until_new_code():
    codes = _codes()
    results = []
    for _ in range(4):
        codes.new_code(NOW)
        results.extend(codes.check("AAAAAA", NOW) for _ in range(5))
    assert results[-1] == "closed"

    # A new code is the explicit action that reopens pairing.
    codes.new_code(NOW)
    assert codes.check("K7Q4MD", NOW) == "ok"


def test_lookup_paired_forgotten_unknown():
    devices = DevicesFile(
        devices=[_device("paired", "iPad", "my-mac.local")],
        forgotten=[ForgottenDevice(id="gone", name="Phone", forgotten_at=NOW)],
    )
    assert lookup(devices, cookie_value("paired", "secret")).state == "paired"
    assert lookup(devices, cookie_value("gone", "anything")).state == "forgotten"
    assert lookup(devices, cookie_value("unknown", "secret")).state == "not_paired"


def test_add_device_replaces_same_name_old_address_only():
    current = NetworkNames(
        dns=("my-mac.local",),
        ips=(ipaddress.ip_address("192.168.1.35"),),
    )
    devices = DevicesFile(
        devices=[
            _device("old", "iPad", "192.168.1.20"),
            _device("name", "iPad", "my-mac.local"),
            _device("current", "iPad", "192.168.1.35"),
        ]
    )

    result = add_device(
        devices,
        id="new",
        name="ipad",
        address="192.168.1.35",
        secret_sha256=hash_secret("new-secret"),
        now=NOW,
        current=current,
    )

    assert {item.id for item in result.devices} == {"name", "current", "new"}
    assert [item.id for item in result.forgotten] == ["old"]


def test_secret_never_stored_plain():
    device_id, secret = new_device_secret()
    assert secret not in hash_secret(secret)
    assert secret in cookie_value(device_id, secret)
