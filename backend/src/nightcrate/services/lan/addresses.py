"""Discover names and private addresses for the LAN doors."""

from __future__ import annotations

import ipaddress
import socket
import subprocess  # nosec B404
import sys
from collections.abc import Iterable
from dataclasses import dataclass

import psutil

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

PERMITTED_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "fc00::/7",
        "fe80::/10",
    )
)


@dataclass(frozen=True)
class NetworkNames:
    dns: tuple[str, ...]
    ips: tuple[IPAddress, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "dns", tuple(sorted(set(self.dns))))
        object.__setattr__(
            self,
            "ips",
            tuple(sorted(set(self.ips), key=lambda value: (value.version, int(value)))),
        )


def local_name() -> str | None:
    try:
        if sys.platform == "darwin":
            # No input reaches this command.
            result = subprocess.run(  # nosec B603
                ["/usr/sbin/scutil", "--get", "LocalHostName"],
                check=True,
                capture_output=True,
                text=True,
                timeout=2,
            )
            label = result.stdout.strip()
        else:
            label = socket.gethostname().split(".", 1)[0].strip()
    except OSError, subprocess.SubprocessError:
        return None
    # A certificate can't hold a name with other characters; the addresses still work.
    if not label or not label.isascii():
        return None
    return f"{label.lower()}.local"


def _permitted(address: IPAddress) -> bool:
    return any(address in network for network in PERMITTED_NETWORKS)


def private_addresses() -> tuple[IPAddress, ...]:
    stats = psutil.net_if_stats()
    result: set[IPAddress] = set()
    for interface, entries in psutil.net_if_addrs().items():
        if interface not in stats or not stats[interface].isup:
            continue
        for entry in entries:
            if entry.family not in (socket.AF_INET, socket.AF_INET6):
                continue
            try:
                address = ipaddress.ip_address(entry.address.split("%", 1)[0])
            except ValueError:
                continue
            if address.is_loopback or (
                isinstance(address, ipaddress.IPv6Address) and address.is_link_local
            ):
                continue
            if _permitted(address):
                result.add(address)
    return tuple(sorted(result, key=lambda value: (value.version, int(value))))


def primary_address(candidates: Iterable[IPAddress]) -> ipaddress.IPv4Address | None:
    ipv4 = sorted(
        (item for item in set(candidates) if isinstance(item, ipaddress.IPv4Address)),
        key=int,
    )
    if not ipv4:
        return None
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))
        selected = ipaddress.ip_address(sock.getsockname()[0])
        if isinstance(selected, ipaddress.IPv4Address) and selected in ipv4:
            return selected
    except OSError:
        pass
    finally:
        sock.close()
    return ipv4[0]


def current_names() -> NetworkNames:
    name = local_name()
    return NetworkNames(dns=(name,) if name else (), ips=private_addresses())
