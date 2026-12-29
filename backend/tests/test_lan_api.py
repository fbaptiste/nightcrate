from __future__ import annotations

import asyncio
import ipaddress
import threading
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from nightcrate.api import lan
from nightcrate.api.diagnostics import RequestTrackingMiddleware
from nightcrate.api.lan_access import LanAccessMiddleware
from nightcrate.api.workspace_pin import WorkspacePinMiddleware
from nightcrate.core import app_config
from nightcrate.core import runtime as core_runtime
from nightcrate.serve_lan import DoorMarker
from nightcrate.services.lan import runtime, store
from nightcrate.services.lan.addresses import NetworkNames
from nightcrate.services.lan.pairing import PairingCodes, cookie_value, hash_secret
from nightcrate.services.lan.store import (
    AddressChange,
    DevicesFile,
    ForgottenDevice,
    LanSettings,
    PairedDevice,
    load_devices,
    save_devices,
    save_settings,
)

NOW = datetime(2026, 11, 22, 12, tzinfo=UTC)


def _device(
    id: str = "paired", secret: str = "secret", *, address: str = "my-mac.local"
) -> PairedDevice:
    return PairedDevice(
        id=id,
        name="iPad",
        address=address,
        paired_at=NOW - timedelta(days=1),
        last_used_at=NOW,
        secret_sha256=hash_secret(secret),
    )


@pytest.fixture(autouse=True)
def _lan_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(app_config, "APP_DIR", tmp_path)
    monkeypatch.setattr(runtime, "available", True)
    monkeypatch.setattr(runtime, "doors_open", True)
    monkeypatch.setattr(runtime, "door_problems", {})
    monkeypatch.setattr(runtime, "https_port", 8790)
    monkeypatch.setattr(runtime, "setup_port", 8791)
    monkeypatch.setattr(
        runtime,
        "names",
        NetworkNames(
            ("my-mac.local",),
            (ipaddress.ip_address("192.168.1.20"),),
        ),
    )
    values = iter("K7Q4MD" * 20)
    monkeypatch.setattr(runtime, "pairing_codes", PairingCodes(lambda _a: next(values)))
    monkeypatch.setattr(core_runtime, "utcnow", lambda: NOW)
    save_settings(LanSettings(enabled=True))


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(LanAccessMiddleware)
    app.include_router(lan.router)

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "workspace_problem": {"path": "/private/workspace"}}

    @app.get("/api/data")
    async def data():
        return {"data": True}

    @app.get("/api/updates/status")
    async def update_status():
        return {"ok": True}

    @app.post("/api/updates/action")
    async def update_action():
        return {"ok": True}

    @app.post("/api/app/install-reservation")
    async def install():
        return {"ok": True}

    @app.get("/{path:path}")
    async def spa(path: str):
        return {"page": path}

    return app


def _lan_app():
    return DoorMarker(_app())


def _cookie(id: str = "paired", secret: str = "secret") -> dict[str, str]:
    return {"nightcrate_device": cookie_value(id, secret)}


def _origin() -> dict[str, str]:
    return {"origin": "https://my-mac.local:8790"}


def test_main_middleware_order():
    from nightcrate.main import app

    assert [item.cls for item in app.user_middleware[:3]] == [
        LanAccessMiddleware,
        WorkspacePinMiddleware,
        RequestTrackingMiddleware,
    ]


@pytest.mark.anyio
async def test_lan_host_header_must_match():
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as client:
        response = await client.get("/", headers={"host": "127.0.0.1:8765"})
    assert response.status_code == 400


@pytest.mark.anyio
async def test_client_door_header_grants_nothing():
    async with AsyncClient(
        transport=ASGITransport(app=_app()), base_url="http://127.0.0.1:8765"
    ) as client:
        assert (
            await client.get("/api/data", headers={"x-nightcrate-door": "lan"})
        ).status_code == 200
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as client:
        assert (
            await client.get("/api/data", headers={"x-nightcrate-door": "loopback"})
        ).status_code == 401


@pytest.mark.anyio
async def test_unpaired_api_401_and_spa_200():
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as client:
        api = await client.get("/api/data")
        page = await client.get("/projects/1")
    assert api.status_code == 401
    assert api.json()["detail"]["code"] == "not_paired"
    assert page.status_code == 200


@pytest.mark.anyio
async def test_unpaired_health_is_minimal_even_with_workspace_problem():
    inner = FastAPI()

    @inner.get("/api/health")
    async def health():
        return {"status": "ok", "workspace_problem": {"path": "/private/workspace"}}

    lan_app = DoorMarker(LanAccessMiddleware(WorkspacePinMiddleware(inner)))
    async with AsyncClient(
        transport=ASGITransport(app=lan_app), base_url="https://my-mac.local:8790"
    ) as client:
        response = await client.get("/api/health")
    assert response.json() == {"status": "ok"}
    assert "x-nightcrate-workspace" not in response.headers


@pytest.mark.anyio
async def test_forgotten_device_401_forgotten():
    save_devices(DevicesFile(forgotten=[ForgottenDevice(id="gone", name="iPad", forgotten_at=NOW)]))
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as client:
        response = await client.get("/api/data", cookies=_cookie("gone"))
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "forgotten"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/lan/status"),
        ("POST", "/api/updates/action"),
        ("POST", "/api/app/install-reservation"),
    ],
)
async def test_host_only_routes_403_on_lan(method, path):
    save_devices(DevicesFile(devices=[_device()]))
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as client:
        response = await client.request(method, path, cookies=_cookie(), headers=_origin())
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "host_only"


@pytest.mark.anyio
async def test_reading_updates_allowed_on_lan():
    save_devices(DevicesFile(devices=[_device()]))
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as client:
        assert (await client.get("/api/updates/status", cookies=_cookie())).status_code == 200


@pytest.mark.anyio
async def test_bad_origin_403():
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as client:
        response = await client.post(
            "/api/lan/pair",
            json={"code": "K7Q 4MD", "name": "iPad"},
            headers={"origin": "https://evil.example"},
        )
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "bad_origin"


@pytest.mark.anyio
async def test_pair_flow_sets_cookie_with_flags():
    runtime.pairing_codes.new_code(NOW)
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as client:
        response = await client.post(
            "/api/lan/pair",
            json={"code": "K7Q 4MD", "name": " iPad "},
            headers=_origin(),
        )
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert all(
        flag in cookie for flag in ("HttpOnly", "Secure", "SameSite=strict", "Max-Age=34560000")
    )
    stored = load_devices(NOW).devices[0]
    assert stored.name == "iPad"
    assert "K7Q4MD" not in (app_config.APP_DIR / "lan" / "devices.json").read_text()


@pytest.mark.anyio
async def test_pair_on_loopback_refused():
    runtime.pairing_codes.new_code(NOW)
    async with AsyncClient(
        transport=ASGITransport(app=_app()), base_url="http://127.0.0.1:8765"
    ) as client:
        response = await client.post("/api/lan/pair", json={"code": "K7Q 4MD", "name": "iPad"})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "lan_only"


@pytest.mark.anyio
async def test_device_status_on_both_doors():
    save_devices(DevicesFile(devices=[_device()]))
    async with AsyncClient(
        transport=ASGITransport(app=_app()), base_url="http://127.0.0.1:8765"
    ) as host:
        assert (await host.get("/api/lan/device-status")).json() == {
            "state": "host",
            "name": None,
        }
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as device:
        assert (await device.get("/api/lan/device-status", cookies=_cookie())).json() == {
            "state": "paired",
            "name": "iPad",
        }


@pytest.mark.anyio
async def test_device_status_names_a_forgotten_device():
    save_devices(
        DevicesFile(forgotten=[ForgottenDevice(id="gone", name="Kitchen iPad", forgotten_at=NOW)])
    )
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as device:
        response = await device.get("/api/lan/device-status", cookies=_cookie("gone"))
    assert response.json() == {"state": "forgotten", "name": "Kitchen iPad"}


@pytest.mark.anyio
async def test_trust_check_cors_only_for_setup_origins():
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as client:
        allowed = await client.get(
            "/api/lan/trust-check", headers={"origin": "http://192.168.1.20:8791"}
        )
        refused = await client.get(
            "/api/lan/trust-check", headers={"origin": "http://evil.example"}
        )
    assert allowed.headers["access-control-allow-origin"] == "http://192.168.1.20:8791"
    assert "access-control-allow-origin" not in refused.headers


@pytest.mark.anyio
async def test_status_marks_old_address_and_change_notice():
    save_devices(DevicesFile(devices=[_device(address="192.168.1.10")]))
    save_settings(
        LanSettings(
            enabled=True,
            last_address_change=AddressChange(
                previous=["192.168.1.10"], current=["192.168.1.20"], at=NOW
            ),
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=_app()), base_url="http://127.0.0.1:8765"
    ) as client:
        data = (await client.get("/api/lan/status")).json()
    assert data["devices"][0]["old_address"] is True
    assert data["address_change"]["previous"] == ["192.168.1.10"]


@pytest.mark.anyio
async def test_status_puts_setup_url_primary_address_first(monkeypatch):
    lower = ipaddress.ip_address("192.168.1.20")
    primary = ipaddress.ip_address("192.168.1.90")
    monkeypatch.setattr(runtime, "names", NetworkNames(("my-mac.local",), (lower, primary)))
    monkeypatch.setattr(lan, "primary_address", lambda _addresses: primary)
    async with AsyncClient(
        transport=ASGITransport(app=_app()), base_url="http://127.0.0.1:8765"
    ) as client:
        data = (await client.get("/api/lan/status")).json()
    assert data["setup_url"] == "http://192.168.1.90:8791"
    assert data["numbers"] == ["192.168.1.90", "192.168.1.20"]


@pytest.mark.anyio
async def test_last_used_written_hourly_not_per_request(monkeypatch):
    old = NOW - timedelta(hours=2)
    save_devices(DevicesFile(devices=[_device().model_copy(update={"last_used_at": old})]))
    current = NOW
    loads = 0
    real_load_devices = lan.load_devices

    def counted_load_devices(now):
        nonlocal loads
        loads += 1
        return real_load_devices(now)

    monkeypatch.setattr(lan, "load_devices", counted_load_devices)
    monkeypatch.setattr(core_runtime, "utcnow", lambda: current)
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as client:
        first = await client.get("/api/data", cookies=_cookie())
        assert "Max-Age=34560000" in first.headers["set-cookie"]
        current = NOW + timedelta(minutes=30)
        second = await client.get("/api/data", cookies=_cookie())
    assert "set-cookie" not in second.headers
    assert loads == 2
    assert load_devices(current).devices[0].last_used_at == NOW


@pytest.mark.anyio
async def test_unreadable_devices_survive_forget(monkeypatch):
    save_devices(DevicesFile(devices=[_device("one"), _device("two")]))
    path = app_config.APP_DIR / "lan" / "devices.json"
    before = path.read_bytes()
    real = type(path).read_text

    def locked(self, *args, **kwargs):
        if self.name == "devices.json":
            raise PermissionError("locked")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "read_text", locked)
    async with AsyncClient(
        transport=ASGITransport(app=_app()), base_url="http://127.0.0.1:8765"
    ) as client:
        response = await client.delete("/api/lan/devices/one")

    assert response.status_code == 503
    assert "Nothing was changed" in response.json()["detail"]
    assert path.read_bytes() == before


@pytest.mark.anyio
async def test_cancelled_forget_cannot_restore_another_device(monkeypatch):
    save_devices(DevicesFile(devices=[_device("one"), _device("two")]))
    real = store.save_devices
    saving, release = threading.Event(), threading.Event()

    def slow_first_save(devices):
        if not saving.is_set():
            saving.set()
            assert release.wait(5)
        real(devices)

    monkeypatch.setattr(store, "save_devices", slow_first_save)
    first = asyncio.create_task(lan.forget_device("one"))
    assert await asyncio.to_thread(saving.wait, 5)
    first.cancel()
    await asyncio.wait([first])
    second = asyncio.create_task(lan.forget_device("two"))
    await asyncio.sleep(0.1)
    release.set()
    await second

    assert load_devices(NOW).devices == []


@pytest.mark.anyio
async def test_recording_use_cannot_restore_a_forgotten_device(monkeypatch):
    old = _device().model_copy(update={"last_used_at": NOW - timedelta(hours=2)})
    save_devices(DevicesFile(devices=[old]))
    real = lan.read_devices

    async def forgotten_after_the_read(now=None):
        devices = await real(now)
        await lan.forget_device("paired")
        return devices

    monkeypatch.setattr(lan, "read_devices", forgotten_after_the_read)
    found, refreshed = await lan.lookup_and_touch(cookie_value("paired", "secret"), NOW)

    assert (found.state, refreshed) == ("forgotten", False)
    assert load_devices(NOW).devices == []


@pytest.mark.anyio
async def test_simultaneous_requests_record_use_once(monkeypatch):
    old = _device().model_copy(update={"last_used_at": NOW - timedelta(hours=2)})
    save_devices(DevicesFile(devices=[old]))
    stale = load_devices(NOW)
    real, saves = store.save_devices, []

    async def both_read_first(now=None):
        return stale

    def counted(devices):
        saves.append(devices)
        real(devices)

    monkeypatch.setattr(lan, "read_devices", both_read_first)
    monkeypatch.setattr(store, "save_devices", counted)
    cookie = cookie_value("paired", "secret")
    results = await asyncio.gather(*(lan.lookup_and_touch(cookie, NOW) for _ in range(4)))

    assert [found.state for found, _ in results] == ["paired"] * 4
    assert sorted(refreshed for _, refreshed in results) == [False, False, False, True]
    assert len(saves) == 1


@pytest.mark.anyio
async def test_unsaved_last_use_does_not_refuse_the_device(monkeypatch):
    old = _device().model_copy(update={"last_used_at": NOW - timedelta(hours=2)})
    save_devices(DevicesFile(devices=[old]))

    def fail(_devices):
        raise PermissionError("locked")

    monkeypatch.setattr(store, "save_devices", fail)
    found, refreshed = await lan.lookup_and_touch(cookie_value("paired", "secret"), NOW)
    assert (found.state, refreshed) == ("paired", False)


@pytest.mark.anyio
async def test_unsaved_pairing_asks_for_a_new_code(monkeypatch):
    issued = runtime.pairing_codes.new_code(NOW)

    def fail(_devices):
        raise PermissionError("locked")

    monkeypatch.setattr(store, "save_devices", fail)
    async with AsyncClient(
        transport=ASGITransport(app=_lan_app()), base_url="https://my-mac.local:8790"
    ) as client:
        response = await client.post(
            "/api/lan/pair", json={"code": issued.code, "name": "iPad"}, headers=_origin()
        )
    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "not_saved"}}
    assert "set-cookie" not in response.headers
