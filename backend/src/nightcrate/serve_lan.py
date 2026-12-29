"""LAN listeners coordinated with the production loopback server."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
import ssl
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send

from nightcrate.api.lan_setup_app import build_setup_app
from nightcrate.core import runtime as core_runtime
from nightcrate.core.test_hooks import lan_network_names
from nightcrate.services.lan import runtime
from nightcrate.services.lan.addresses import NetworkNames, current_names
from nightcrate.services.lan.certs import (
    AuthorityUnreadable,
    load_or_create_authority,
    load_or_issue_server,
)
from nightcrate.services.lan.store import (
    AddressChange,
    lan_dir,
    load_settings,
    update_settings,
)

logger = logging.getLogger(__name__)
EXTRA_GRACEFUL_SHUTDOWN_S = 4


class DoorMarker:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope[runtime.DOOR_SCOPE_KEY] = "lan"
        await self.app(scope, receive, send)


def bind_lan_socket(port: int) -> socket.socket:
    if socket.has_dualstack_ipv6():
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        address: tuple[Any, ...] = ("::", port)
    else:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # Binding all interfaces is the purpose of this opt-in LAN listener.
        address = ("0.0.0.0", port)  # nosec B104
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(address)
        return sock
    except BaseException:
        sock.close()
        raise


@dataclass
class LanDoors:
    servers: list[uvicorn.Server]
    sockets: list[socket.socket]
    https_config: uvicorn.Config


def _door_server(config: uvicorn.Config, door: str) -> uvicorn.Server:
    server = uvicorn.Server(config)
    server._nightcrate_door = door  # type: ignore[attr-defined]
    return server


def _record_address_change(
    previous: NetworkNames | None,
    current: NetworkNames,
    now: datetime,
) -> None:
    if previous is None or previous.ips == current.ips:
        return
    change = AddressChange(
        previous=[str(value) for value in previous.ips],
        current=[str(value) for value in current.ips],
        at=now,
    )
    try:
        update_settings(
            lambda settings: settings.model_copy(update={"last_address_change": change})
        )
    except OSError:
        # Only Admin's notice depends on this, so the doors open regardless.
        logger.warning("[lan] couldn't record the network address change", exc_info=True)


def _current_names() -> NetworkNames:
    override = lan_network_names()
    if override is None:
        return current_names()
    dns, ips = override
    return NetworkNames(dns, tuple(ipaddress.ip_address(value) for value in ips))


def prepare_lan(app: ASGIApp, now: datetime) -> LanDoors | None:
    settings = load_settings()
    runtime.doors_open = False
    runtime.door_problems.clear()
    runtime.https_port = settings.https_port
    runtime.setup_port = settings.setup_port
    if not settings.enabled:
        return None

    try:
        names = _current_names()
    except Exception as exc:
        runtime.door_problems["addresses"] = (
            f"NightCrate couldn't list this computer's network addresses: {exc}"
        )
        logger.exception("[lan] listing network addresses failed")
        return None
    runtime.names = names
    computer = names.dns[0].removesuffix(".local") if names.dns else socket.gethostname()
    try:
        authority = load_or_create_authority(lan_dir(), computer, now)
        _certificate, previous = load_or_issue_server(lan_dir(), authority, names, now)
    except AuthorityUnreadable as exc:
        runtime.door_problems["certificate"] = str(exc)
        logger.warning("[lan] %s", exc)
        return None
    except (OSError, ValueError) as exc:
        message = f"NightCrate couldn't prepare the LAN certificate: {exc}"
        runtime.door_problems["certificate"] = message
        logger.exception("[lan] certificate preparation failed")
        return None

    _record_address_change(previous, names, now)
    https_config = uvicorn.Config(
        DoorMarker(app),
        ssl_certfile=str(lan_dir() / "server.pem"),
        ssl_keyfile=str(lan_dir() / "server-key.pem"),
        lifespan="off",
        timeout_graceful_shutdown=EXTRA_GRACEFUL_SHUTDOWN_S,
    )
    try:
        https_config.load()
    except (OSError, ssl.SSLError) as exc:
        runtime.door_problems["https"] = "NightCrate couldn't load the HTTPS certificate."
        logger.exception("[lan] HTTPS certificate loading failed: %s", exc)
        return None
    setup_config = uvicorn.Config(
        build_setup_app(),
        lifespan="off",
        timeout_graceful_shutdown=EXTRA_GRACEFUL_SHUTDOWN_S,
    )

    servers: list[uvicorn.Server] = []
    sockets: list[socket.socket] = []
    for door, port, config in (
        ("https", settings.https_port, https_config),
        ("setup", settings.setup_port, setup_config),
    ):
        try:
            sock = bind_lan_socket(port)
        except OSError:
            runtime.door_problems[door] = f"Port {port} is in use by another program."
            logger.warning("[lan] %s door port %d is unavailable", door, port)
            continue
        servers.append(_door_server(config, door))
        sockets.append(sock)
    return LanDoors(servers=servers, sockets=sockets, https_config=https_config)


async def watch_addresses(doors: LanDoors, interval_s: float = 60.0) -> None:
    while True:
        await asyncio.sleep(interval_s)
        try:
            names = await asyncio.to_thread(_current_names)
            if names == runtime.names:
                continue
            authority = await asyncio.to_thread(
                load_or_create_authority,
                lan_dir(),
                names.dns[0].removesuffix(".local") if names.dns else socket.gethostname(),
                core_runtime.utcnow(),
            )
            _certificate, previous = await asyncio.to_thread(
                load_or_issue_server,
                lan_dir(),
                authority,
                names,
                core_runtime.utcnow(),
            )
            ssl_context = doors.https_config.ssl
            if ssl_context is None:
                logger.error("[lan] HTTPS context disappeared; address watcher stopped")
                return
            ssl_context.load_cert_chain(
                str(lan_dir() / "server.pem"), str(lan_dir() / "server-key.pem")
            )
            old_names = runtime.names
            runtime.names = names
            await asyncio.to_thread(
                _record_address_change,
                previous or old_names,
                names,
                core_runtime.utcnow(),
            )
            logger.info("[lan] network names changed; reloaded the server certificate")
        except Exception:
            # One failed check must not end the watch; the next one tries again.
            logger.exception("[lan] couldn't check the network addresses or renew the certificate")


class CoordinatedServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config):
        super().__init__(config)
        self.extras: list[tuple[uvicorn.Server, list[socket.socket]]] = []
        self.watcher: asyncio.Task[None] | None = None
        self.lan_doors: LanDoors | None = None
        self.extras_ready = False
        self._started_extras: list[tuple[uvicorn.Server, list[socket.socket]]] = []

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        if not self.started or self.should_exit:
            self.extras_ready = True
            return
        for extra, extra_sockets in self.extras:
            door = getattr(extra, "_nightcrate_door", "lan")
            try:
                if not extra.config.loaded:
                    extra.config.load()
                extra.lifespan = extra.config.lifespan_class(extra.config)
                await extra.startup(sockets=extra_sockets)
            except (Exception, SystemExit) as exc:
                for listener in getattr(extra, "servers", []):
                    listener.close()
                for sock in extra_sockets:
                    sock.close()
                runtime.door_problems[door] = f"The {door} door couldn't start: {exc}"
                logger.exception("[lan] %s door startup failed", door)
                continue
            self._started_extras.append((extra, extra_sockets))
        started_doors = {
            getattr(extra, "_nightcrate_door", "lan") for extra, _sockets in self._started_extras
        }
        runtime.doors_open = {"https", "setup"} <= started_doors
        if self.lan_doors is not None and "https" in started_doors:
            self.watcher = asyncio.create_task(
                watch_addresses(self.lan_doors), name="nightcrate-lan-addresses"
            )
        self.extras_ready = True

    @staticmethod
    def _stop_admission(server: uvicorn.Server) -> None:
        for listener in getattr(server, "servers", []):
            listener.close()
        for connection in list(server.server_state.connections):
            connection.shutdown()

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        runtime.doors_open = False
        if self.watcher is not None:
            self.watcher.cancel()
            # A watcher that failed must not stop the servers from draining.
            await asyncio.gather(self.watcher, return_exceptions=True)
            self.watcher = None

        self._stop_admission(self)
        for extra, _extra_sockets in self._started_extras:
            self._stop_admission(extra)

        await asyncio.gather(
            *(
                extra.shutdown(sockets=extra_sockets)
                for extra, extra_sockets in self._started_extras
            )
        )
        await super().shutdown(sockets)

    def handle_exit(self, sig: int, frame) -> None:
        super().handle_exit(sig, frame)
        for extra, _sockets in self.extras:
            extra.should_exit = self.should_exit
            if self.force_exit:
                extra.force_exit = True
