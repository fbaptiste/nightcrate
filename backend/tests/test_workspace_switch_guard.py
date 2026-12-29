import asyncio
import shutil
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import aiosqlite
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient

from nightcrate.api import admin, app_activity, ingest, plate_solve, updates, weather
from nightcrate.core import runtime
from nightcrate.core.app_config import AppConfig, DatabaseEntry, save_config
from nightcrate.db import session
from nightcrate.main import app
from nightcrate.services import image_cache, thumbnails


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _reset_guard_state():
    runtime.admitted_work = 1
    ingest._last_analyze_batch_end = None
    yield
    runtime.admitted_work = 0
    ingest._last_analyze_batch_end = None


def test_analysis_grace_is_reported_and_expires(monkeypatch):
    monkeypatch.setattr(app_activity.solve_operations, "active_operation", lambda: None)
    monkeypatch.setattr(app_activity.catalog_progress, "snapshot", lambda: None)
    monkeypatch.setattr(app_activity.star_fetch, "current_operation", lambda: None)
    ingest._last_analyze_batch_end = time.monotonic() - 5
    assert ("frame_analysis", None) in app_activity.running_kinds()
    ingest._last_analyze_batch_end = time.monotonic() - 21
    assert ("frame_analysis", None) not in app_activity.running_kinds()


@pytest.mark.anyio
async def test_guard_refuses_admitted_work(monkeypatch):
    monkeypatch.setattr(admin, "running_kinds", lambda: [])
    runtime.admitted_work = 2
    with pytest.raises(HTTPException) as raised:
        await admin._guard_database_change()
    assert raised.value.detail == {
        "code": "work_running",
        "running": [{"kind": "other", "label": "another task that has just started"}],
    }


@pytest.mark.anyio
async def test_guard_takes_lock_without_yielding(monkeypatch):
    monkeypatch.setattr(admin, "running_kinds", lambda: [])
    await admin._guard_database_change()
    assert admin._DATABASE_CHANGE_LOCK.locked()
    admin._DATABASE_CHANGE_LOCK.release()


@pytest.mark.anyio
async def test_concurrent_change_is_refused(monkeypatch):
    monkeypatch.setattr(admin, "running_kinds", lambda: [])
    await admin._guard_database_change()
    try:
        with pytest.raises(HTTPException) as raised:
            await admin._guard_database_change()
        assert raised.value.detail["running"] == [
            {"kind": "workspace_change", "label": "another workspace change"}
        ]
    finally:
        admin._DATABASE_CHANGE_LOCK.release()


@pytest.mark.anyio
async def test_scan_refusal_body_names_work(monkeypatch):
    monkeypatch.setattr(admin, "running_kinds", lambda: [("scan", None)])
    with pytest.raises(HTTPException) as raised:
        await admin._guard_database_change()
    assert raised.value.detail == {
        "code": "work_running",
        "running": [{"kind": "scan", "label": "a scan"}],
    }


@pytest.mark.anyio
async def test_activation_refused_during_plate_solve(monkeypatch, tmp_path):
    runtime.admitted_work = 0
    monkeypatch.setattr(app_activity, "running_kinds", lambda: [("plate_solve", None)])
    monkeypatch.setattr(admin, "running_kinds", app_activity.running_kinds)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/admin/database/activate", json={"path": str(tmp_path / "other")}
        )
    assert response.status_code == 409
    assert response.json()["detail"]["running"] == [
        {"kind": "plate_solve", "label": "a plate solve"}
    ]


@pytest.mark.anyio
async def test_activation_refused_while_solve_admitted_before_claim(monkeypatch, tmp_path):
    runtime.admitted_work = 0
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def paused_settings():
        entered.set()
        await resume.wait()
        return SimpleNamespace(default_solver="native", astap_executable_path=None)

    monkeypatch.setattr(plate_solve, "get_settings", paused_settings)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        solve = asyncio.create_task(
            client.post(
                "/api/plate-solve/solve",
                json={
                    "image_path": "/fake.fits",
                    "operation_id": str(uuid4()),
                    "solver": "native",
                },
            )
        )
        await entered.wait()
        refused = await client.post(
            "/api/admin/database/activate", json={"path": str(tmp_path / "other")}
        )
        resume.set()
        await solve
    assert refused.status_code == 409
    assert refused.json()["detail"]["running"] == [
        {"kind": "other", "label": "another task that has just started"}
    ]


@pytest.mark.anyio
async def test_concurrent_activations_one_refused(monkeypatch, _template_db, tmp_path):
    runtime.admitted_work = 0
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    shutil.copyfile(_template_db, first / "nightcrate.db")
    shutil.copyfile(_template_db, second / "nightcrate.db")
    save_config(
        AppConfig(
            databases={
                str(first): DatabaseEntry(name="First"),
                str(second): DatabaseEntry(name="Second"),
            }
        )
    )
    entered = asyncio.Event()
    resume = asyncio.Event()
    calls = 0

    async def settings():
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await resume.wait()
        return SimpleNamespace(gpu_acceleration=False)

    monkeypatch.setattr(admin, "_initialize_database", lambda *_args: None)
    monkeypatch.setattr(admin, "get_settings", settings)
    monkeypatch.setattr(admin, "_rehydrate_caches_for_active_db", AsyncMock(return_value={}))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        activation = asyncio.create_task(
            client.post("/api/admin/database/activate", json={"path": str(first)})
        )
        await entered.wait()
        refused = await client.post("/api/admin/database/activate", json={"path": str(second)})
        resume.set()
        completed = await activation
    assert completed.status_code == 200
    assert refused.status_code == 409
    assert refused.json()["detail"]["running"] == [
        {"kind": "other", "label": "another task that has just started"}
    ]


@pytest.mark.anyio
async def test_forecast_failure_after_switch_stays_in_old_workspace(
    monkeypatch, _template_db, tmp_path
):
    a = session.get_db_path()
    b = tmp_path / "b" / "nightcrate.db"
    b.parent.mkdir()
    shutil.copyfile(_template_db, b)
    session.adopt_workspace(a)
    token = session.pin_workspace()
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def no_cache(*_args):
        return None

    async def fail_fetch(*_args, **_kwargs):
        entered.set()
        await resume.wait()
        raise OSError("offline")

    monkeypatch.setattr(weather, "_cache_row", no_cache)
    monkeypatch.setattr(weather, "fetch_weather", fail_fetch)
    try:
        request = asyncio.create_task(
            weather._fetch_or_cached(17, 33.4, -112.0, "America/Phoenix", ttl_hours=1)
        )
        await entered.wait()
        session.adopt_workspace(b)
        resume.set()
        with pytest.raises(HTTPException):
            await request
        assert (session.workspace_identity_for(a), 17, "forecast") in weather._refresh_failures
        assert (session.workspace_identity_for(b), 17, "forecast") not in weather._refresh_failures
    finally:
        session.reset_pin(token)


def _thumbnail_key() -> thumbnails.ThumbnailKey:
    return thumbnails.ThumbnailKey(
        dso_id=1,
        variant="list",
        width=180,
        height=180,
        ra_deg_x10000=10,
        dec_deg_x10000=20,
    )


@pytest.mark.anyio
async def test_thumbnail_task_after_switch_not_joined(_template_db, tmp_path):
    a = session.get_db_path()
    b = tmp_path / "b" / "nightcrate.db"
    b.parent.mkdir()
    shutil.copyfile(_template_db, b)
    key = _thumbnail_key()
    session.adopt_workspace(a)
    a_key = thumbnails._memory_key(key)
    task = asyncio.create_task(asyncio.sleep(0))
    thumbnails._in_flight[a_key] = task
    session.adopt_workspace(b)
    b_key = thumbnails._memory_key(key)
    try:
        assert a_key != b_key
        assert b_key not in thumbnails._in_flight
    finally:
        await task
        thumbnails._in_flight.pop(a_key, None)


@pytest.mark.anyio
@pytest.mark.parametrize("_run", [1, 2])
async def test_shared_locks_are_not_tied_to_an_earlier_test(_run):
    # The second run fails if the first one's event loop still owns a lock.
    async def hold(lock):
        async with lock:
            await asyncio.sleep(0)

    for lock in (
        admin._DATABASE_CHANGE_LOCK,
        ingest._INGEST_LOCK,
        ingest._ANALYZE_LOCK,
        updates._state_lock,
        updates._single_flight_lock,
        image_cache.lock,
    ):
        await asyncio.gather(hold(lock), hold(lock))


@pytest.mark.anyio
async def test_same_key_renders_in_two_workspaces(monkeypatch, tmp_path):
    a = session.get_db_path()
    b = tmp_path / "b" / "nightcrate.db"
    with sqlite3.connect(a) as conn:
        conn.execute(
            "INSERT INTO dso_catalog_source "
            "(source_id, category, display_name, file_path, file_hash) "
            "VALUES ('gate-test', 'openngc', 'Gate test', '/dev/null', 'abc')"
        )
        source_id = int(
            conn.execute(
                "SELECT id FROM dso_catalog_source WHERE source_id = 'gate-test'"
            ).fetchone()[0]
        )
        conn.execute(
            "INSERT INTO dso (id, primary_designation, obj_type, ra_deg, dec_deg, "
            "source_catalog_id, source_row_hash) VALUES (1, 'TEST', 'G', 1, 2, ?, 'h')",
            (source_id,),
        )
        conn.commit()
    b.parent.mkdir()
    shutil.copyfile(a, b)
    key = _thumbnail_key()
    monkeypatch.setattr(
        thumbnails.hips_tiles,
        "render",
        AsyncMock(return_value=SimpleNamespace(jpeg=b"same-key-render")),
    )
    monkeypatch.setattr(image_cache, "evict_lru_locked", AsyncMock(return_value=0))

    async def render(db_path):
        pin = session.WorkspacePin(
            db_path=db_path,
            key=str(db_path.parent),
            identity=session.workspace_identity_for(db_path),
        )
        token = session.pin_workspace(pin)
        try:
            async with aiosqlite.connect(db_path) as conn:
                conn.row_factory = aiosqlite.Row
                await conn.execute("PRAGMA foreign_keys = ON")
                await thumbnails._fetch_and_store(
                    conn,
                    key,
                    ra_deg=1,
                    dec_deg=2,
                    extent_deg=1,
                    max_cache_bytes=1,
                )
        finally:
            session.reset_pin(token)

    await asyncio.gather(render(a), render(b))
    for db_path in (a, b):
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM thumbnail_cache").fetchone()[0] == 1
    assert thumbnails._thumb_path(key).read_bytes() == b"same-key-render"


def test_old_workspace_db_failure_does_not_back_off_new(_template_db, tmp_path):
    a = session.get_db_path()
    b = tmp_path / "b" / "nightcrate.db"
    b.parent.mkdir()
    shutil.copyfile(_template_db, b)
    key = _thumbnail_key()
    session.adopt_workspace(a)
    thumbnails._failure_backoff[thumbnails._memory_key(key)] = time.monotonic() + 60
    session.adopt_workspace(b)
    assert thumbnails._failure_backoff_active(key) is False


@pytest.mark.anyio
async def test_activation_reapplies_gpu_setting(monkeypatch, _template_db, tmp_path):
    runtime.admitted_work = 0
    target = tmp_path / "gpu-target"
    target.mkdir()
    shutil.copyfile(_template_db, target / "nightcrate.db")
    save_config(AppConfig(databases={str(target): DatabaseEntry(name="GPU target")}))
    applied = []
    monkeypatch.setattr(admin, "_initialize_database", lambda *_args: None)
    monkeypatch.setattr(
        admin, "get_settings", AsyncMock(return_value=SimpleNamespace(gpu_acceleration=True))
    )
    monkeypatch.setattr(admin, "set_gpu_enabled", applied.append)
    monkeypatch.setattr(admin, "_rehydrate_caches_for_active_db", AsyncMock(return_value={}))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/admin/database/activate", json={"path": str(target)})
    assert response.status_code == 200, response.text
    assert applied == [True]
