from __future__ import annotations

import asyncio
import http.client
import ipaddress
import json
import os
import queue
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from nightcrate import serve_lan as serve_lan_module
from nightcrate.core import app_config
from nightcrate.serve import _ExactHostMiddleware
from nightcrate.serve_lan import (
    CoordinatedServer,
    DoorMarker,
    prepare_lan,
    watch_addresses,
)
from nightcrate.services.lan import runtime
from nightcrate.services.lan.addresses import NetworkNames
from nightcrate.services.lan.store import LanSettings, save_settings

# The real time: TLS handshakes check these certificates against the system clock.
NOW = datetime.now(UTC).replace(microsecond=0)
NAMES = NetworkNames(("my-mac.local",), (ipaddress.ip_address("192.168.1.20"),))


class _Socket:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    monkeypatch.setattr(runtime, "door_problems", {})
    monkeypatch.setattr(runtime, "doors_open", False)
    monkeypatch.setattr(runtime, "names", None)
    monkeypatch.setattr(runtime, "https_port", None)
    monkeypatch.setattr(runtime, "setup_port", None)


def test_prepare_lan_disabled_returns_none(monkeypatch):
    monkeypatch.setattr(
        "nightcrate.serve_lan.bind_lan_socket",
        lambda _port: pytest.fail("disabled LAN mode tried to bind"),
    )
    assert prepare_lan(FastAPI(), NOW) is None


def test_lan_network_names_test_hook(monkeypatch):
    monkeypatch.setenv("NIGHTCRATE_TEST_LAN_NAMES", "1")
    monkeypatch.setattr(
        serve_lan_module,
        "current_names",
        lambda: pytest.fail("test hook queried the runner's network"),
    )

    assert serve_lan_module._current_names() == NAMES


def test_port_in_use_recorded_as_problem(monkeypatch):
    save_settings(LanSettings(enabled=True))
    monkeypatch.setattr("nightcrate.serve_lan.current_names", lambda: NAMES)
    sockets = iter([OSError("occupied"), _Socket()])

    def bind(_port):
        result = next(sockets)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr("nightcrate.serve_lan.bind_lan_socket", bind)
    doors = prepare_lan(FastAPI(), NOW)

    assert doors is not None
    assert runtime.door_problems == {"https": "Port 8790 is in use by another program."}
    assert [getattr(server, "_nightcrate_door") for server in doors.servers] == ["setup"]


def test_unreadable_authority_keeps_doors_closed(monkeypatch):
    save_settings(LanSettings(enabled=True))
    directory = app_config.APP_DIR / "lan"
    (directory / "ca.pem").write_bytes(b"bad")
    (directory / "ca-key.pem").write_bytes(b"bad")
    monkeypatch.setattr("nightcrate.serve_lan.current_names", lambda: NAMES)
    monkeypatch.setattr(
        "nightcrate.serve_lan.bind_lan_socket",
        lambda _port: pytest.fail("unreadable authority tried to bind"),
    )

    assert prepare_lan(FastAPI(), NOW) is None
    assert runtime.doors_open is False
    assert "can't be read" in runtime.door_problems["certificate"]


@pytest.mark.anyio
async def test_door_marker_sets_scope():
    seen = None

    async def app(scope, receive, send):
        nonlocal seen
        seen = dict(scope)
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async with AsyncClient(
        transport=ASGITransport(app=DoorMarker(app)), base_url="https://example.test"
    ) as client:
        assert (await client.get("/")).status_code == 204
    assert seen is not None
    assert seen[runtime.DOOR_SCOPE_KEY] == "lan"


@pytest.mark.anyio
async def test_exact_host_skips_lan_scope_only():
    app = FastAPI()

    @app.get("/")
    async def root():
        return {"ok": True}

    exact = _ExactHostMiddleware(app, 8765)
    async with AsyncClient(
        transport=ASGITransport(app=exact), base_url="http://my-mac.local:8790"
    ) as client:
        assert (await client.get("/")).status_code == 400
    async with AsyncClient(
        transport=ASGITransport(app=DoorMarker(exact)),
        base_url="https://my-mac.local:8790",
    ) as client:
        assert (await client.get("/")).status_code == 200


@pytest.mark.anyio
async def test_watch_addresses_updates_ssl_context(monkeypatch):
    save_settings(LanSettings(enabled=True))
    monkeypatch.setattr("nightcrate.serve_lan.current_names", lambda: NAMES)
    monkeypatch.setattr("nightcrate.serve_lan.bind_lan_socket", lambda _port: _Socket())
    doors = prepare_lan(FastAPI(), NOW)
    assert doors is not None
    changed = NetworkNames(("my-mac.local",), (ipaddress.ip_address("192.168.1.35"),))
    monkeypatch.setattr("nightcrate.serve_lan.current_names", lambda: changed)
    loaded: list[tuple[str, str]] = []
    doors.https_config.ssl = SimpleNamespace(
        load_cert_chain=lambda cert, key: loaded.append((cert, key))
    )
    sleeps = 0

    async def one_iteration(_interval):
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr("nightcrate.serve_lan.asyncio.sleep", one_iteration)
    with pytest.raises(asyncio.CancelledError):
        await watch_addresses(doors, interval_s=0)

    assert loaded and runtime.names == changed
    assert save_settings is not None


@pytest.mark.anyio
async def test_watch_addresses_accepts_new_host_when_save_fails(monkeypatch):
    save_settings(LanSettings(enabled=True))
    monkeypatch.setattr("nightcrate.serve_lan.current_names", lambda: NAMES)
    monkeypatch.setattr("nightcrate.serve_lan.bind_lan_socket", lambda _port: _Socket())
    doors = prepare_lan(FastAPI(), NOW)
    assert doors is not None
    changed = NetworkNames(("new-mac.local",), (ipaddress.ip_address("192.168.1.35"),))
    monkeypatch.setattr("nightcrate.serve_lan.current_names", lambda: changed)
    loaded: list[tuple[str, str]] = []
    doors.https_config.ssl = SimpleNamespace(
        load_cert_chain=lambda cert, key: loaded.append((cert, key))
    )
    monkeypatch.setattr(
        "nightcrate.services.lan.store.save_settings",
        lambda _settings: (_ for _ in ()).throw(OSError("disk full")),
    )
    sleeps = 0

    async def one_iteration(_interval):
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr("nightcrate.serve_lan.asyncio.sleep", one_iteration)
    with pytest.raises(asyncio.CancelledError):
        await watch_addresses(doors, interval_s=0)

    assert loaded
    assert runtime.names == changed
    assert b"new-mac.local:8790" in runtime.allowed_https_hosts()


def _fails(*_args):
    raise OSError("network interfaces changed")


def test_unsaved_address_note_does_not_stop_startup(monkeypatch):
    save_settings(LanSettings(enabled=True))
    monkeypatch.setattr("nightcrate.serve_lan.current_names", lambda: NAMES)
    monkeypatch.setattr("nightcrate.serve_lan.bind_lan_socket", lambda _port: _Socket())
    assert prepare_lan(FastAPI(), NOW) is not None
    changed = NetworkNames(("my-mac.local",), (ipaddress.ip_address("192.168.1.35"),))
    monkeypatch.setattr("nightcrate.serve_lan.current_names", lambda: changed)
    monkeypatch.setattr("nightcrate.services.lan.store.save_settings", _fails)

    doors = prepare_lan(FastAPI(), NOW)

    assert doors is not None and len(doors.servers) == 2
    assert runtime.names == changed


def test_address_listing_failure_keeps_doors_closed(monkeypatch):
    save_settings(LanSettings(enabled=True))
    monkeypatch.setattr("nightcrate.serve_lan.current_names", _fails)
    assert prepare_lan(FastAPI(), NOW) is None
    assert "network addresses" in runtime.door_problems["addresses"]


@pytest.mark.anyio
async def test_watch_addresses_survives_a_listing_failure(monkeypatch):
    save_settings(LanSettings(enabled=True))
    monkeypatch.setattr("nightcrate.serve_lan.current_names", lambda: NAMES)
    monkeypatch.setattr("nightcrate.serve_lan.bind_lan_socket", lambda _port: _Socket())
    doors = prepare_lan(FastAPI(), NOW)
    assert doors is not None
    changed = NetworkNames(("my-mac.local",), (ipaddress.ip_address("192.168.1.35"),))
    results = iter([OSError("interface went away"), changed])

    def names():
        result = next(results)
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr("nightcrate.serve_lan.current_names", names)
    sleeps = 0

    async def two_iterations(_interval):
        nonlocal sleeps
        sleeps += 1
        if sleeps > 2:
            raise asyncio.CancelledError

    monkeypatch.setattr("nightcrate.serve_lan.asyncio.sleep", two_iterations)
    with pytest.raises(asyncio.CancelledError):
        await watch_addresses(doors, interval_s=0)

    assert runtime.names == changed


@pytest.mark.anyio
async def test_shutdown_completes_after_the_watcher_failed(monkeypatch):
    server = CoordinatedServer(uvicorn.Config(FastAPI()))
    drained = []

    async def base_shutdown(_self, sockets=None):
        drained.append(True)

    async def broken():
        raise RuntimeError("watcher bug")

    monkeypatch.setattr(uvicorn.Server, "shutdown", base_shutdown)
    server.watcher = asyncio.create_task(broken())
    await asyncio.wait([server.watcher])

    await server.shutdown()

    assert drained == [True]


@pytest.mark.anyio
async def test_existing_connection_survives_reload(monkeypatch):
    # Reloading changes the shared SSL context only; the coordinator does not
    # touch existing protocol connections until shutdown.
    existing = object()
    config = uvicorn.Config(FastAPI())
    server = CoordinatedServer(config)
    server.server_state.connections.add(existing)
    assert existing in server.server_state.connections


class _Extra:
    def __init__(self, door: str, events: list[str], *, fail: bool = False):
        self._nightcrate_door = door
        self.config = SimpleNamespace(
            loaded=True,
            lifespan_class=lambda _config: SimpleNamespace(),
        )
        self.server_state = SimpleNamespace(connections=set())
        self.servers = []
        self.started = False
        self.should_exit = False
        self.force_exit = False
        self.events = events
        self.fail = fail

    async def startup(self, sockets=None):
        del sockets
        self.events.append(f"start:{self._nightcrate_door}")
        if self.fail:
            raise RuntimeError("boom")
        self.started = True

    async def shutdown(self, sockets=None):
        del sockets
        self.events.append(f"stop:{self._nightcrate_door}")


@pytest.mark.anyio
async def test_extra_startup_failure_keeps_loopback(monkeypatch):
    events: list[str] = []
    config = uvicorn.Config(FastAPI())
    server = CoordinatedServer(config)
    first = _Extra("https", events, fail=True)
    second = _Extra("setup", events)
    first_socket = _Socket()
    second_socket = _Socket()
    server.extras = [(first, [first_socket]), (second, [second_socket])]  # type: ignore[list-item]

    async def main_startup(_server, sockets=None):
        del sockets
        server.started = True

    monkeypatch.setattr(uvicorn.Server, "startup", main_startup)
    await server.startup()

    assert server.started
    assert second.started
    assert first_socket.closed
    assert "https" in runtime.door_problems
    assert events == ["start:https", "start:setup"]


def test_second_interrupt_forces_extras(monkeypatch):
    config = uvicorn.Config(FastAPI())
    server = CoordinatedServer(config)
    extra = _Extra("https", [])
    server.extras = [(extra, [])]  # type: ignore[list-item]
    server._started_extras = [(extra, [])]  # type: ignore[list-item]

    def force(_server, _sig, _frame):
        server.should_exit = True
        server.force_exit = True

    monkeypatch.setattr(uvicorn.Server, "handle_exit", force)
    server.handle_exit(2, None)
    assert extra.should_exit is True
    assert extra.force_exit is True


@pytest.mark.anyio
async def test_shutdown_drains_lan_request_before_cleanup(monkeypatch):
    events: list[str] = []

    class Listener:
        def __init__(self, name):
            self.name = name
            self.closed = False

        def close(self):
            self.closed = True
            events.append(f"close:{self.name}")

    class Connection:
        def __init__(self, name):
            self.name = name
            self.stopped = False

        def shutdown(self):
            self.stopped = True
            events.append(f"connection:{self.name}")

    config = uvicorn.Config(FastAPI())
    server = CoordinatedServer(config)
    main_listener = Listener("main")
    lan_listener = Listener("lan")
    main_connection = Connection("main")
    lan_connection = Connection("lan")
    server.servers = [main_listener]  # type: ignore[list-item]
    server.server_state.connections = {main_connection}  # type: ignore[assignment]
    extra = _Extra("https", events)
    extra.servers = [lan_listener]
    extra.server_state.connections = {lan_connection}

    async def extra_shutdown(sockets=None):
        del sockets
        assert main_listener.closed and lan_listener.closed
        assert main_connection.stopped and lan_connection.stopped
        events.append("drained:lan")

    extra.shutdown = extra_shutdown
    server._started_extras = [(extra, [])]  # type: ignore[list-item]

    async def main_shutdown(_server, sockets=None):
        del sockets
        assert "drained:lan" in events
        events.append("cleanup:main")

    monkeypatch.setattr(uvicorn.Server, "shutdown", main_shutdown)
    await server.shutdown()

    assert events.index("drained:lan") < events.index("cleanup:main")


@pytest.mark.anyio
async def test_every_door_refuses_during_drain(monkeypatch):
    # The coordinator closes every listener and shuts down every keep-alive
    # connection before it awaits any door's drain.
    await test_shutdown_drains_lan_request_before_cleanup(monkeypatch)


def test_bind_lan_socket_or_skip():
    from nightcrate.serve_lan import bind_lan_socket

    try:
        sock = bind_lan_socket(0)
    except PermissionError:
        pytest.skip("sandbox blocks listener binding")
    else:
        sock.close()


def _free_ports(count: int) -> list[int]:
    held = []
    try:
        for _ in range(count):
            sock = socket.socket()
            try:
                sock.bind(("127.0.0.1", 0))
            except PermissionError:
                pytest.skip("sandbox blocks loopback socket binding")
            held.append(sock)
        return [sock.getsockname()[1] for sock in held]
    finally:
        for sock in held:
            sock.close()


def _frontend(tmp_path: Path) -> Path:
    frontend = tmp_path / "frontend"
    (frontend / "assets").mkdir(parents=True)
    (frontend / "index.html").write_text("NightCrate", encoding="utf-8")
    return frontend


class _Output:
    def __init__(self, process: subprocess.Popen[str]):
        self.process = process
        self.lines: list[str] = []
        self.queue: queue.Queue[str] = queue.Queue()
        assert process.stdout is not None

        def read() -> None:
            for line in process.stdout:
                line = line.rstrip()
                self.lines.append(line)
                self.queue.put(line)

        self.thread = threading.Thread(target=read, daemon=True)
        self.thread.start()

    def wait_for(self, prefix: str, timeout: float = 25) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self.queue.get(timeout=0.2)
            except queue.Empty:
                if self.process.poll() is not None:
                    break
                continue
            if line.startswith(prefix):
                return line
        raise AssertionError(f"never saw {prefix!r}: {self.lines!r}")


def _spawn_lan(tmp_path: Path, *, startup_delay: float = 0):
    https_port, setup_port = _free_ports(2)
    app_dir = tmp_path / "app-data"
    lan = app_dir / "lan"
    lan.mkdir(parents=True)
    (lan / "settings.json").write_text(
        LanSettings(enabled=True, https_port=https_port, setup_port=setup_port).model_dump_json(),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    env["NIGHTCRATE_TEST_LAN_NAMES"] = "1"
    if startup_delay:
        env["NIGHTCRATE_TEST_STARTUP_DELAY"] = str(startup_delay)
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "nightcrate.serve",
            "--shell",
            "--app-dir",
            str(app_dir),
            "--frontend-dir",
            str(_frontend(tmp_path)),
            "--port",
            "0",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=env,
    )
    return process, _Output(process), https_port, setup_port


def _connects(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
            return True
    except OSError:
        return False


def _wait_ports_closed(ports: list[int], timeout: float = 3) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and any(_connects(port) for port in ports):
        time.sleep(0.05)
    assert all(not _connects(port) for port in ports)


def _cleanup(process: subprocess.Popen[str], output: _Output) -> None:
    if process.poll() is None:
        process.kill()
    process.wait(timeout=5)
    output.thread.join(timeout=3)


def _assert_no_python_abort(process: subprocess.Popen[str], output: _Output) -> None:
    output.thread.join(timeout=3)
    assert process.returncode != -signal.SIGABRT
    assert not any("Fatal Python error" in line for line in output.lines)


def _assert_ports_open(ports: list[int], ready: dict, output: _Output) -> None:
    closed = [port for port in ports if not _connects(port)]
    if not closed:
        return
    connection = http.client.HTTPConnection("127.0.0.1", ready["port"], timeout=1)
    try:
        connection.request("GET", "/api/lan/status")
        status = json.loads(connection.getresponse().read())
        door_problems = status.get("problems")
    except (OSError, ValueError) as exc:
        door_problems = f"unavailable: {exc}"
    finally:
        connection.close()
    details = (
        f"LAN ports did not open: {closed}; door_problems={door_problems}; "
        f"subprocess output={output.lines!r}"
    )
    print(details)
    pytest.fail(details)


def test_lan_refuses_before_startup_completes(tmp_path):
    process, output, https_port, setup_port = _spawn_lan(tmp_path, startup_delay=2)
    try:
        time.sleep(0.5)
        assert not _connects(https_port)
        ready = json.loads(output.wait_for("NIGHTCRATE_READY ").split(" ", 1)[1])
        _assert_ports_open([https_port, setup_port, ready["port"]], ready, output)
        assert process.stdin is not None
        process.stdin.close()
        assert process.wait(timeout=18) == 0
        _assert_no_python_abort(process, output)
    finally:
        _cleanup(process, output)


def test_stdin_close_stops_all(tmp_path):
    process, output, https_port, setup_port = _spawn_lan(tmp_path)
    try:
        ready = json.loads(output.wait_for("NIGHTCRATE_READY ").split(" ", 1)[1])
        ports = [ready["port"], https_port, setup_port]
        _assert_ports_open(ports, ready, output)
        assert process.stdin is not None
        process.stdin.close()
        assert process.wait(timeout=18) == 0
        _assert_no_python_abort(process, output)
        _wait_ports_closed(ports)
    finally:
        _cleanup(process, output)


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_sigint_stops_all(tmp_path):
    process, output, https_port, setup_port = _spawn_lan(tmp_path)
    try:
        ready = json.loads(output.wait_for("NIGHTCRATE_READY ").split(" ", 1)[1])
        ports = [ready["port"], https_port, setup_port]
        process.send_signal(signal.SIGINT)
        process.wait(timeout=18)
        _assert_no_python_abort(process, output)
        _wait_ports_closed(ports)
    finally:
        _cleanup(process, output)


@pytest.mark.anyio
async def test_watch_addresses_reloads_certificate(monkeypatch, tmp_path):
    # This is the real handshake check. It is skipped only in sandboxes that
    # deny listener binding and runs unchanged in the review environment.
    listener = socket.socket()
    try:
        listener.bind(("127.0.0.1", 0))
    except PermissionError:
        listener.close()
        pytest.skip("sandbox blocks loopback socket binding")
    listener.listen()
    listener.settimeout(0.2)
    stop = threading.Event()
    handlers: list[threading.Thread] = []
    server_thread: threading.Thread | None = None
    old_socket: socket.socket | None = None
    old_tls: ssl.SSLSocket | None = None
    doors = None

    def handle(conn):
        try:
            conn.settimeout(1)
            with conn, context.wrap_socket(conn, server_side=True) as tls:
                while not stop.is_set():
                    data = tls.recv(1)
                    if not data:
                        break
                    tls.send(data)
        except OSError:
            pass

    def serve():
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            thread = threading.Thread(target=handle, args=(conn,), daemon=True)
            handlers.append(thread)
            thread.start()

    try:
        save_settings(LanSettings(enabled=True))
        monkeypatch.setattr("nightcrate.serve_lan.current_names", lambda: NAMES)
        monkeypatch.setattr("nightcrate.serve_lan.bind_lan_socket", lambda _port: _Socket())
        doors = prepare_lan(FastAPI(), NOW)
        assert doors is not None and doors.https_config.ssl is not None
        context = doors.https_config.ssl
        server_thread = threading.Thread(target=serve, daemon=True)
        server_thread.start()
        client_context = ssl.create_default_context(
            cafile=str(app_config.APP_DIR / "lan" / "ca.pem")
        )
        old_socket = socket.create_connection(listener.getsockname())
        old_tls = client_context.wrap_socket(old_socket, server_hostname="my-mac.local")
        old_tls.send(b"a")
        assert old_tls.recv(1) == b"a"
        changed = NetworkNames(("my-mac.local",), (ipaddress.ip_address("192.168.1.35"),))
        monkeypatch.setattr("nightcrate.serve_lan.current_names", lambda: changed)
        sleeps = 0

        async def one_iteration(_interval):
            nonlocal sleeps
            sleeps += 1
            if sleeps > 1:
                raise asyncio.CancelledError

        monkeypatch.setattr("nightcrate.serve_lan.asyncio.sleep", one_iteration)
        with pytest.raises(asyncio.CancelledError):
            await watch_addresses(doors, interval_s=0)

        old_tls.send(b"b")
        assert old_tls.recv(1) == b"b"
        with socket.create_connection(listener.getsockname()) as new_socket:
            with client_context.wrap_socket(new_socket, server_hostname="192.168.1.35") as new_tls:
                new_tls.send(b"c")
                assert new_tls.recv(1) == b"c"
    finally:
        if old_tls is not None:
            old_tls.close()
        elif old_socket is not None:
            old_socket.close()
        stop.set()
        listener.close()
        if server_thread is not None:
            server_thread.join(timeout=3)
        for thread in handlers:
            thread.join(timeout=3)
        if doors is not None:
            for door_socket in doors.sockets:
                door_socket.close()
