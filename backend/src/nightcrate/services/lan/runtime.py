"""Process-local state shared by the LAN servers and API."""

from __future__ import annotations

import ipaddress

from nightcrate.services.lan.addresses import NetworkNames
from nightcrate.services.lan.pairing import PairingCodes

DOOR_SCOPE_KEY = "nightcrate_door"

available = False
doors_open = False
door_problems: dict[str, str] = {}
names: NetworkNames | None = None
https_port: int | None = None
setup_port: int | None = None
pairing_codes = PairingCodes()


def _host(address: str | ipaddress.IPv4Address | ipaddress.IPv6Address, port: int) -> bytes:
    text = str(address).lower()
    if isinstance(address, ipaddress.IPv6Address):
        text = f"[{text}]"
    return f"{text}:{port}".encode()


def _allowed(port: int | None) -> frozenset[bytes]:
    if port is None or names is None:
        return frozenset()
    return frozenset(
        [_host(value, port) for value in names.dns] + [_host(value, port) for value in names.ips]
    )


def allowed_https_hosts() -> frozenset[bytes]:
    return _allowed(https_port)


def allowed_setup_hosts() -> frozenset[bytes]:
    return _allowed(setup_port)
