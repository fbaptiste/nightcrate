"""Pure pairing-code and paired-device operations."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from nightcrate.services.lan.addresses import NetworkNames
from nightcrate.services.lan.store import (
    DevicesFile,
    ForgottenDevice,
    PairedDevice,
)

ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
CheckResult = Literal["ok", "wrong", "expired", "too_many", "closed", "no_code"]


@dataclass(frozen=True)
class IssuedCode:
    code: str
    expires_at: datetime


@dataclass(frozen=True)
class DeviceLookup:
    state: Literal["paired", "not_paired", "forgotten"]
    device: PairedDevice | None = None
    # The stored name of a forgotten device, so its page can say which
    # device was removed ("This iPad was removed …").
    forgotten_name: str | None = None


def format_code(raw: str) -> str:
    return f"{raw[:3]} {raw[3:]}"


def normalize_code(text: str) -> str:
    return text.upper().replace(" ", "").replace("-", "")


class PairingCodes:
    def __init__(self, choose: Callable[[str], str] = secrets.choice):
        self._choose = choose
        self._active: IssuedCode | None = None
        self._tries = 0
        self._failed_at: list[datetime] = []
        self._closed = False

    def new_code(self, now: datetime) -> IssuedCode:
        was_closed = self._closed
        issued = IssuedCode(
            code="".join(self._choose(ALPHABET) for _ in range(6)),
            expires_at=now + timedelta(minutes=10),
        )
        self._active = issued
        self._tries = 0
        cutoff = now.astimezone(UTC) - timedelta(minutes=10)
        self._failed_at = [value for value in self._failed_at if value.astimezone(UTC) >= cutoff]
        if was_closed:
            self._failed_at.clear()
        self._closed = False
        return issued

    def check(self, text: str, now: datetime) -> CheckResult:
        cutoff = now.astimezone(UTC) - timedelta(minutes=10)
        self._failed_at = [value for value in self._failed_at if value.astimezone(UTC) >= cutoff]
        if self._closed:
            return "closed"
        if self._active is None:
            return "no_code"
        if now.astimezone(UTC) >= self._active.expires_at.astimezone(UTC):
            self._active = None
            return "expired"
        if hmac.compare_digest(normalize_code(text), self._active.code):
            self._active = None
            return "ok"
        self._tries += 1
        self._failed_at.append(now)
        if len(self._failed_at) >= 20:
            self._closed = True
            self._active = None
            return "closed"
        if self._tries >= 5:
            self._active = None
            return "too_many"
        return "wrong"


def new_device_secret() -> tuple[str, str]:
    return secrets.token_hex(8), secrets.token_urlsafe(32)


def cookie_value(id: str, secret: str) -> str:
    return f"{id}.{secret}"


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def lookup(devices: DevicesFile, cookie: str | None) -> DeviceLookup:
    if not cookie or "." not in cookie:
        return DeviceLookup("not_paired")
    device_id, secret = cookie.split(".", 1)
    for device in devices.devices:
        if hmac.compare_digest(device.id, device_id) and hmac.compare_digest(
            device.secret_sha256, hash_secret(secret)
        ):
            return DeviceLookup("paired", device)
    for item in devices.forgotten:
        if hmac.compare_digest(item.id, device_id):
            return DeviceLookup("forgotten", forgotten_name=item.name)
    return DeviceLookup("not_paired")


def is_old_address(device: PairedDevice, current: NetworkNames) -> bool:
    try:
        address = ipaddress.ip_address(device.address)
    except ValueError:
        return False
    return address not in current.ips


def add_device(
    devices: DevicesFile,
    *,
    id: str,
    name: str,
    address: str,
    secret_sha256: str,
    now: datetime,
    current: NetworkNames,
) -> DevicesFile:
    retained: list[PairedDevice] = []
    forgotten = list(devices.forgotten)
    for device in devices.devices:
        if device.name.casefold() == name.casefold() and is_old_address(device, current):
            forgotten.append(ForgottenDevice(id=device.id, name=device.name, forgotten_at=now))
        else:
            retained.append(device)
    retained.append(
        PairedDevice(
            id=id,
            name=name,
            address=address,
            paired_at=now,
            last_used_at=now,
            secret_sha256=secret_sha256,
        )
    )
    return DevicesFile(devices=retained, forgotten=forgotten)


def forget(devices: DevicesFile, id: str, now: datetime) -> DevicesFile:
    retained: list[PairedDevice] = []
    forgotten = list(devices.forgotten)
    for device in devices.devices:
        if device.id == id:
            forgotten.append(ForgottenDevice(id=device.id, name=device.name, forgotten_at=now))
        else:
            retained.append(device)
    return DevicesFile(devices=retained, forgotten=forgotten)
