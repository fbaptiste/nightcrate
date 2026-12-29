import asyncio
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiosqlite import Connection
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from nightcrate.api import admin, project_solve, projects, star_catalog
from nightcrate.api import workspace_pin as middleware_module
from nightcrate.api.workspace_pin import WorkspacePinMiddleware
from nightcrate.core.app_config import AppConfig, DatabaseEntry, save_config
from nightcrate.db import session
from nightcrate.db.workspace_upgrade import WorkspaceProblem
from nightcrate.main import app as main_app
from nightcrate.services import image_cache, thumbnails
from nightcrate.services.plate_solve_models import PlateSolveResult


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _disable_gpu(monkeypatch):
    monkeypatch.setattr("nightcrate.core.compute._mlx_available", False)
    monkeypatch.setattr("nightcrate.core.compute._cupy_available", False)


def test_identity_stable_for_same_database(_template_db, tmp_path):
    db = tmp_path / "workspace" / "nightcrate.db"
    db.parent.mkdir()
    shutil.copyfile(_template_db, db)
    assert session.workspace_identity_for(db) == session.workspace_identity_for(db)


def test_identity_differs_for_new_database_in_same_folder(_template_db, tmp_path):
    db = tmp_path / "workspace" / "nightcrate.db"
    db.parent.mkdir()
    shutil.copyfile(_template_db, db)
    first = session.workspace_identity_for(db)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE _yoyo_migration SET applied_at_utc = '2999-01-01' ")
        conn.commit()
    assert session.workspace_identity_for(db) != first


@pytest.mark.anyio
async def test_pinned_request_and_background_task_survive_switch(_template_db, tmp_path):
    a = tmp_path / "a" / "nightcrate.db"
    b = tmp_path / "b" / "nightcrate.db"
    a.parent.mkdir()
    b.parent.mkdir()
    shutil.copyfile(_template_db, a)
    shutil.copyfile(_template_db, b)
    session.adopt_workspace(a)
    paused = asyncio.Event()
    resume = asyncio.Event()
    seen = []
    app = FastAPI()

    @app.get("/pause")
    async def pause():
        async def inherited():
            await resume.wait()
            seen.append(session.get_db_path())

        child = asyncio.create_task(inherited())
        paused.set()
        await resume.wait()
        await child
        return {"path": str(session.get_db_path())}

    wrapped = WorkspacePinMiddleware(app)
    async with AsyncClient(transport=ASGITransport(app=wrapped), base_url="http://test") as client:
        request = asyncio.create_task(client.get("/pause"))
        await paused.wait()
        session.adopt_workspace(b)
        resume.set()
        response = await request
    assert response.json() == {"path": str(a)}
    assert seen == [a]


def test_workspace_lease_tracks_nested_use():
    assert not session.workspace_in_use("workspace-a")
    with session.lease_workspace("workspace-a"):
        assert session.workspace_in_use("workspace-a")
        with session.lease_workspace("workspace-a"):
            assert session.workspace_in_use("workspace-a")
        assert session.workspace_in_use("workspace-a")
    assert not session.workspace_in_use("workspace-a")


@pytest.mark.anyio
async def test_workspace_task_releases_lease_when_cancelled_before_start():
    identity = session.workspace_identity()
    assert identity is not None

    async def never_started():
        await asyncio.sleep(60)

    task = session.create_workspace_task(never_started())
    assert session.workspace_in_use(identity)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert not session.workspace_in_use(identity)


@pytest.mark.anyio
async def test_background_thumbnail_blocks_deleting_its_workspace(
    monkeypatch, _template_db, tmp_path
):
    a = tmp_path / "a" / "nightcrate.db"
    b = tmp_path / "b" / "nightcrate.db"
    a.parent.mkdir()
    b.parent.mkdir()
    shutil.copyfile(_template_db, a)
    with closing(sqlite3.connect(a)) as conn:
        conn.execute(
            "INSERT INTO dso_catalog_source "
            "(source_id, category, display_name, file_path, file_hash) "
            "VALUES ('lease-test', 'openngc', 'Lease test', '/dev/null', 'abc')"
        )
        source_id = int(
            conn.execute(
                "SELECT id FROM dso_catalog_source WHERE source_id = 'lease-test'"
            ).fetchone()[0]
        )
        conn.execute(
            "INSERT INTO dso (id, primary_designation, obj_type, ra_deg, dec_deg, "
            "source_catalog_id, source_row_hash) VALUES (900001, 'LEASE', 'G', 1, 2, ?, 'h')",
            (source_id,),
        )
        conn.commit()
    shutil.copyfile(a, b)
    save_config(
        AppConfig(
            databases={
                str(a.parent): DatabaseEntry(name="A"),
                str(b.parent): DatabaseEntry(name="B"),
            },
            active_db=str(a.parent),
        )
    )
    session.adopt_workspace(a)
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def paused_render(*_args, **_kwargs):
        entered.set()
        await resume.wait()
        return SimpleNamespace(jpeg=b"thumbnail")

    monkeypatch.setattr(thumbnails.hips_tiles, "render", paused_render)
    monkeypatch.setattr(image_cache, "evict_lru_locked", AsyncMock(return_value=0))
    route_app = FastAPI()

    @route_app.get("/thumbnail")
    async def thumbnail():
        async with session.get_db() as conn:
            await thumbnails.get_thumbnail(
                conn,
                dso_id=900001,
                variant="list",
                ra_deg=1,
                dec_deg=2,
                maj_axis_arcmin=5,
                max_cache_bytes=10_000_000,
                conn_factory=session.get_db,
            )
        return {"ok": True}

    async with AsyncClient(
        transport=ASGITransport(app=WorkspacePinMiddleware(route_app)),
        base_url="http://test",
    ) as client:
        assert (await client.get("/thumbnail")).status_code == 200
    await entered.wait()
    a_identity = session.workspace_identity_for(a)
    assert session.workspace_in_use(a_identity)

    config = AppConfig(
        databases={
            str(a.parent): DatabaseEntry(name="A"),
            str(b.parent): DatabaseEntry(name="B"),
        },
        active_db=str(b.parent),
    )
    save_config(config)
    session.adopt_workspace(b)
    async with AsyncClient(transport=ASGITransport(app=main_app), base_url="http://test") as client:
        refused = await client.request(
            "DELETE",
            "/api/admin/database?delete_file=true",
            json={"path": str(a.parent)},
        )
        assert refused.status_code == 409
        assert refused.json() == {
            "detail": {
                "code": "work_running",
                "running": [{"kind": "other", "label": "work in that workspace"}],
            }
        }
        assert a.is_file()

        resume.set()
        await asyncio.gather(*list(thumbnails._in_flight.values()))
        assert not session.workspace_in_use(a_identity)
        deleted = await client.request(
            "DELETE",
            "/api/admin/database?delete_file=true",
            json={"path": str(a.parent)},
        )
    assert deleted.status_code == 200, deleted.text
    assert not a.parent.exists()


@pytest.mark.anyio
async def test_identity_header_and_stale_request(monkeypatch, _template_db, tmp_path):
    db = tmp_path / "a" / "nightcrate.db"
    db.parent.mkdir()
    shutil.copyfile(_template_db, db)
    session.adopt_workspace(db)
    identity = session.active_identity()
    monkeypatch.setattr(
        middleware_module,
        "load_config",
        lambda: type(
            "Config",
            (),
            {
                "active_db": str(db.parent),
                "databases": {str(db.parent): type("E", (), {"name": "A"})()},
            },
        )(),
    )
    app = FastAPI()

    @app.get("/api/value")
    async def value():
        return {"ok": True}

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    wrapped = WorkspacePinMiddleware(app)
    async with AsyncClient(transport=ASGITransport(app=wrapped), base_url="http://test") as client:
        good = await client.get("/api/value", headers={"X-NightCrate-Workspace": identity})
        missing = await client.get("/api/value")
        stale_header = await client.get("/api/value", headers={"X-NightCrate-Workspace": "old"})
        stale = await client.get("/api/value?wsid=old")
        exempt = await client.get("/api/health", headers={"X-NightCrate-Workspace": "old"})
    assert good.headers["x-nightcrate-workspace"] == identity
    assert missing.status_code == 200
    assert stale_header.status_code == 409
    assert stale.status_code == 409
    assert stale.json() == {"detail": {"code": "workspace_changed", "workspace_name": "A"}}
    assert exempt.status_code == 200


@pytest.mark.anyio
async def test_stale_wsid_query_refused(monkeypatch, _template_db, tmp_path):
    db = tmp_path / "a" / "nightcrate.db"
    db.parent.mkdir()
    shutil.copyfile(_template_db, db)
    session.adopt_workspace(db)
    monkeypatch.setattr(
        middleware_module,
        "load_config",
        lambda: SimpleNamespace(
            active_db=str(db.parent),
            databases={str(db.parent): SimpleNamespace(name="Pinned A")},
        ),
    )
    wrapped = WorkspacePinMiddleware(FastAPI())
    async with AsyncClient(transport=ASGITransport(app=wrapped), base_url="http://test") as client:
        response = await client.get("/api/projects/1/thumbnail?wsid=stale")
    assert response.status_code == 409
    assert response.json() == {
        "detail": {"code": "workspace_changed", "workspace_name": "Pinned A"}
    }


@pytest.mark.anyio
async def test_exempt_paths_ignore_stale_identity(_template_db, tmp_path):
    db = tmp_path / "a" / "nightcrate.db"
    db.parent.mkdir()
    shutil.copyfile(_template_db, db)
    session.adopt_workspace(db)
    app = FastAPI()
    for path in (
        "/api/health",
        "/api/admin/database/activate",
        "/api/admin/database/setup",
        "/api/lan/status",
    ):
        app.add_api_route(path, lambda: {"ok": True}, methods=["GET", "POST"])
    wrapped = WorkspacePinMiddleware(app)
    async with AsyncClient(transport=ASGITransport(app=wrapped), base_url="http://test") as client:
        responses = [
            await client.request(
                "POST" if "database" in path else "GET",
                path,
                headers={"X-NightCrate-Workspace": "stale"},
            )
            for path in (
                "/api/health",
                "/api/admin/database/activate",
                "/api/admin/database/setup",
                "/api/lan/status",
            )
        ]
    assert [response.status_code for response in responses] == [200, 200, 200, 200]


@pytest.mark.anyio
async def test_activation_response_carries_new_identity(monkeypatch, _template_db, tmp_path):
    old_db = tmp_path / "old" / "nightcrate.db"
    new_db = tmp_path / "new" / "nightcrate.db"
    old_db.parent.mkdir()
    new_db.parent.mkdir()
    shutil.copyfile(_template_db, old_db)
    shutil.copyfile(_template_db, new_db)
    session.adopt_workspace(old_db)
    save_config(
        AppConfig(
            databases={
                str(old_db.parent): DatabaseEntry(name="Old"),
                str(new_db.parent): DatabaseEntry(name="New"),
            },
            active_db=str(old_db.parent),
        )
    )
    monkeypatch.setattr(admin, "_initialize_database", lambda *_args: None)
    monkeypatch.setattr(admin, "_rehydrate_caches_for_active_db", AsyncMock(return_value={}))
    monkeypatch.setattr(
        admin, "get_settings", AsyncMock(return_value=SimpleNamespace(gpu_acceleration=False))
    )
    async with AsyncClient(transport=ASGITransport(app=main_app), base_url="http://test") as client:
        response = await client.post(
            "/api/admin/database/activate", json={"path": str(new_db.parent)}
        )
    assert response.status_code == 200, response.text
    assert response.headers["x-nightcrate-workspace"] == session.workspace_identity_for(new_db)


@pytest.mark.anyio
async def test_activation_from_refused_workspace(monkeypatch, _template_db, tmp_path):
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    shutil.copyfile(_template_db, replacement / "nightcrate.db")
    save_config(AppConfig(databases={str(replacement): DatabaseEntry(name="Replacement")}))
    session.set_workspace_problem(
        WorkspaceProblem(
            kind="unreadable",
            workspace_path=str(tmp_path / "broken"),
            workspace_name="Broken",
            last_opened_by=None,
            error="bad database",
            backup_path=None,
        )
    )
    gpu = []
    monkeypatch.setattr(admin, "_initialize_database", lambda *_args: None)
    monkeypatch.setattr(admin, "_rehydrate_caches_for_active_db", AsyncMock(return_value={}))
    monkeypatch.setattr(
        admin, "get_settings", AsyncMock(return_value=SimpleNamespace(gpu_acceleration=True))
    )
    monkeypatch.setattr(admin, "set_gpu_enabled", gpu.append)
    async with AsyncClient(transport=ASGITransport(app=main_app), base_url="http://test") as client:
        response = await client.post(
            "/api/admin/database/activate", json={"path": str(replacement)}
        )
        projects = await client.get("/api/projects")
    assert response.status_code == 200, response.text
    assert response.headers["x-nightcrate-workspace"] == session.workspace_identity_for(
        replacement / "nightcrate.db"
    )
    assert projects.status_code == 200
    assert gpu == [True]


@pytest.mark.anyio
async def test_setup_from_refused_workspace(monkeypatch, tmp_path):
    replacement = tmp_path / "new-workspace"
    session.set_workspace_problem(
        WorkspaceProblem(
            kind="unreadable",
            workspace_path=str(tmp_path / "broken"),
            workspace_name="Broken",
            last_opened_by=None,
            error="bad database",
            backup_path=None,
        )
    )
    gpu = []
    monkeypatch.setattr(admin, "_rehydrate_caches_for_active_db", AsyncMock(return_value={}))
    monkeypatch.setattr(
        admin, "get_settings", AsyncMock(return_value=SimpleNamespace(gpu_acceleration=False))
    )
    monkeypatch.setattr(admin, "set_gpu_enabled", gpu.append)
    async with AsyncClient(transport=ASGITransport(app=main_app), base_url="http://test") as client:
        response = await client.post(
            "/api/admin/database/setup",
            json={"path": str(replacement), "name": "Replacement"},
        )
        projects = await client.get("/api/projects")
    assert response.status_code == 200, response.text
    assert response.headers["x-nightcrate-workspace"] == session.workspace_identity_for(
        replacement / "nightcrate.db"
    )
    assert projects.status_code == 200
    assert gpu == [False]


@pytest.mark.anyio
async def test_activation_repins_for_its_cache_reindex(monkeypatch, _template_db, tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    shutil.copyfile(_template_db, target / "nightcrate.db")
    save_config(AppConfig(databases={str(target): DatabaseEntry(name="Target")}))
    seen = []

    async def reindex():
        seen.append(session.get_db_path())
        return {"thumbnails_indexed": 7}

    monkeypatch.setattr(admin, "_initialize_database", lambda *_args: None)
    monkeypatch.setattr(admin, "_rehydrate_caches_for_active_db", reindex)
    monkeypatch.setattr(
        admin, "get_settings", AsyncMock(return_value=SimpleNamespace(gpu_acceleration=False))
    )
    async with AsyncClient(transport=ASGITransport(app=main_app), base_url="http://test") as client:
        response = await client.post("/api/admin/database/activate", json={"path": str(target)})
    assert response.status_code == 200
    assert seen == [target / "nightcrate.db"]


@pytest.mark.anyio
async def test_star_catalog_rig_coverage_uses_pin(monkeypatch, _template_db, tmp_path):
    a = tmp_path / "a" / "nightcrate.db"
    b = tmp_path / "b" / "nightcrate.db"
    a.parent.mkdir()
    b.parent.mkdir()
    shutil.copyfile(_template_db, a)
    shutil.copyfile(_template_db, b)
    session.adopt_workspace(a)
    token = session.pin_workspace()
    try:
        session.adopt_workspace(b)
        seen = []

        class Connection:
            async def execute_fetchall(self, _query):
                return []

        class Database:
            async def __aenter__(self):
                return Connection()

            async def __aexit__(self, *_args):
                return None

        def connect(path):
            seen.append(path)
            return Database()

        monkeypatch.setattr(star_catalog.aiosqlite, "connect", connect)
        assert await star_catalog._rig_coverage() == []
        assert seen == [a]
    finally:
        session.reset_pin(token)


def _copy_workspace_database(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True)
    with sqlite3.connect(source) as source_conn, sqlite3.connect(target) as target_conn:
        source_conn.backup(target_conn)


def _project_row_count(db: Path, table: str, project_id: int) -> int:
    column = "id" if table == "project" else "project_id"
    with sqlite3.connect(db) as conn:
        return int(
            conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {column} = ?",  # nosec B608
                (project_id,),
            ).fetchone()[0]
        )


@pytest.mark.anyio
async def test_add_images_across_switch(monkeypatch, tmp_path):
    a = session.get_db_path()
    b = tmp_path / "workspace-b" / "nightcrate.db"
    image = tmp_path / "source.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 50)
    paused = asyncio.Event()
    resume = asyncio.Event()
    original_to_thread = projects.asyncio.to_thread

    async with AsyncClient(transport=ASGITransport(app=main_app), base_url="http://test") as client:
        project_id = (await client.post("/api/projects", json={"name": "Pinned add"})).json()["id"]
        _copy_workspace_database(a, b)

        async def controlled_to_thread(func, *args, **kwargs):
            if func is projects.generate_rendered_images:
                paused.set()
                await resume.wait()
                out_dir = Path(args[1])
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "thumb_sm.jpg").write_bytes(b"A preview")
                return None
            return await original_to_thread(func, *args, **kwargs)

        monkeypatch.setattr(projects.asyncio, "to_thread", controlled_to_thread)
        request = asyncio.create_task(
            client.post(f"/api/projects/{project_id}/images", json={"file_paths": [str(image)]})
        )
        await paused.wait()
        session.adopt_workspace(b)
        resume.set()
        response = await request

    assert response.status_code == 201, response.text
    image_id = response.json()[0]["id"]
    assert _project_row_count(a, "project_image", project_id) == 1
    assert _project_row_count(b, "project_image", project_id) == 0
    assert (
        a.parent / "project_data" / str(project_id) / f"img_{image_id}" / "thumb_sm.jpg"
    ).read_bytes() == b"A preview"
    assert not (b.parent / "project_data" / str(project_id)).exists()


@pytest.mark.anyio
async def test_remove_image_across_switch(monkeypatch, tmp_path):
    a = session.get_db_path()
    b = tmp_path / "workspace-b" / "nightcrate.db"
    image = tmp_path / "source.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 50)
    paused = asyncio.Event()
    resume = asyncio.Event()
    original_promote = projects._auto_promote_main

    async with AsyncClient(transport=ASGITransport(app=main_app), base_url="http://test") as client:
        project_id = (await client.post("/api/projects", json={"name": "Pinned remove"})).json()[
            "id"
        ]
        monkeypatch.setattr(projects, "generate_rendered_images", lambda *_args: None)
        image_id = (
            await client.post(
                f"/api/projects/{project_id}/images", json={"file_paths": [str(image)]}
            )
        ).json()[0]["id"]
        _copy_workspace_database(a, b)
        b_folder = b.parent / "project_data" / str(project_id) / f"img_{image_id}"
        b_folder.mkdir(parents=True)
        (b_folder / "kept.jpg").write_bytes(b"B")

        async def pause_after_delete(conn, pid):
            await original_promote(conn, pid)
            paused.set()
            await resume.wait()

        monkeypatch.setattr(projects, "_auto_promote_main", pause_after_delete)
        request = asyncio.create_task(
            client.delete(f"/api/projects/{project_id}/images/{image_id}")
        )
        await paused.wait()
        session.adopt_workspace(b)
        resume.set()
        response = await request

    assert response.status_code == 204, response.text
    assert _project_row_count(a, "project_image", project_id) == 0
    assert _project_row_count(b, "project_image", project_id) == 1
    assert (b_folder / "kept.jpg").read_bytes() == b"B"


@pytest.mark.anyio
async def test_delete_project_across_switch(monkeypatch, tmp_path):
    a = session.get_db_path()
    b = tmp_path / "workspace-b" / "nightcrate.db"
    paused = asyncio.Event()
    resume = asyncio.Event()
    original_commit = Connection.commit
    commit_calls = 0

    async with AsyncClient(transport=ASGITransport(app=main_app), base_url="http://test") as client:
        project_id = (await client.post("/api/projects", json={"name": "Pinned delete"})).json()[
            "id"
        ]
        _copy_workspace_database(a, b)
        a_folder = a.parent / "project_data" / str(project_id)
        b_folder = b.parent / "project_data" / str(project_id)
        a_folder.mkdir(parents=True)
        b_folder.mkdir(parents=True)
        (a_folder / "owned.txt").write_bytes(b"A")
        (b_folder / "owned.txt").write_bytes(b"B")

        async def pause_commit(conn):
            nonlocal commit_calls
            await original_commit(conn)
            commit_calls += 1
            if commit_calls == 1:
                paused.set()
                await resume.wait()

        monkeypatch.setattr(Connection, "commit", pause_commit)
        request = asyncio.create_task(client.delete(f"/api/projects/{project_id}/permanent"))
        await paused.wait()
        session.adopt_workspace(b)
        resume.set()
        response = await request

    assert response.status_code == 204, response.text
    assert _project_row_count(a, "project", project_id) == 0
    assert _project_row_count(b, "project", project_id) == 1
    assert not a_folder.exists()
    assert (b_folder / "owned.txt").read_bytes() == b"B"


@pytest.mark.anyio
async def test_crop_thumbnail_across_switch(monkeypatch, tmp_path):
    a = session.get_db_path()
    b = tmp_path / "workspace-b" / "nightcrate.db"
    source = tmp_path / "source.png"
    source.write_bytes(b"source")
    paused = asyncio.Event()
    resume = asyncio.Event()

    async with AsyncClient(transport=ASGITransport(app=main_app), base_url="http://test") as client:
        project_id = (await client.post("/api/projects", json={"name": "Pinned crop"})).json()["id"]
        with sqlite3.connect(a) as conn:
            conn.execute(
                "INSERT INTO project_image (project_id, file_path, display_order, is_main) "
                "VALUES (?, ?, 0, 1)",
                (project_id, str(source)),
            )
            conn.commit()
        _copy_workspace_database(a, b)

        async def generate(_source, _size, _crop, output):
            paused.set()
            await resume.wait()
            Path(output).write_bytes(b"A crop")

        monkeypatch.setattr(projects, "_generate_crop_file", generate)
        request = asyncio.create_task(
            client.put(
                f"/api/projects/{project_id}/thumbnails",
                json={"crops": {"small": {"crop_x": 0, "crop_y": 0, "crop_w": 1, "crop_h": 1}}},
            )
        )
        await paused.wait()
        session.adopt_workspace(b)
        resume.set()
        response = await request

    assert response.status_code == 200, response.text
    assert _project_row_count(a, "project_thumbnail", project_id) == 1
    assert _project_row_count(b, "project_thumbnail", project_id) == 0
    crops = list((a.parent / "project_data" / str(project_id)).glob("thumb_crop_*"))
    assert [path.read_bytes() for path in crops] == [b"A crop"]


@pytest.mark.anyio
async def test_solve_publish_across_switch(monkeypatch, tmp_path):
    a = session.get_db_path()
    b = tmp_path / "workspace-b" / "nightcrate.db"
    paused = asyncio.Event()
    resume = asyncio.Event()
    result = PlateSolveResult(
        solved=True,
        solver="native",
        ra_deg=210.0,
        dec_deg=54.0,
        image_width=100,
        image_height=100,
        cd1_1=-0.001,
        cd1_2=0.0,
        cd2_1=0.0,
        cd2_2=0.001,
        crpix1=50.0,
        crpix2=50.0,
    )

    async with AsyncClient(transport=ASGITransport(app=main_app), base_url="http://test") as client:
        project_id = (await client.post("/api/projects", json={"name": "Pinned solve"})).json()[
            "id"
        ]
        with sqlite3.connect(a) as conn:
            conn.execute(
                "INSERT INTO dso_catalog_source "
                "(source_id, category, display_name, file_path, file_hash) "
                "VALUES ('pin-test', 'openngc', 'Pin test', '/dev/null', 'abc')"
            )
            source_id = int(
                conn.execute(
                    "SELECT id FROM dso_catalog_source WHERE source_id = 'pin-test'"
                ).fetchone()[0]
            )
            conn.execute(
                "INSERT INTO dso (id, primary_designation, obj_type, ra_deg, dec_deg, "
                "source_catalog_id, source_row_hash) "
                "VALUES (101, 'A-OBJECT', 'G', 210, 54, ?, 'h')",
                (source_id,),
            )
            conn.commit()
        _copy_workspace_database(a, b)
        with sqlite3.connect(b) as conn:
            conn.execute("DELETE FROM dso WHERE id = 101")
            cursor = conn.execute(
                "INSERT INTO project_solve (project_id, image_path, image_width, image_height, "
                "center_ra_deg, center_dec_deg, cd1_1, cd1_2, cd2_1, cd2_2, "
                "crpix1, crpix2, solved_at) "
                "VALUES (?, 'old.fits', 1, 1, 0, 0, 1, 0, 0, 1, 1, 1, datetime('now'))",
                (project_id,),
            )
            old_solve_id = int(cursor.lastrowid)
            conn.commit()
        old_image = (
            b.parent / "project_data" / str(project_id) / "solve" / str(old_solve_id) / "full.jpg"
        )
        old_image.parent.mkdir(parents=True)
        old_image.write_bytes(b"B current")

        async def render(_source, staging):
            Path(staging).mkdir(parents=True, exist_ok=True)
            (Path(staging) / "full.jpg").write_bytes(b"A solve")

        async def paused_solve(*_args, **_kwargs):
            # Pause before the cone search, so the real object lookup runs after
            # the switch and must still read workspace A through the pin.
            paused.set()
            await resume.wait()
            return result

        monkeypatch.setattr(
            project_solve,
            "get_settings",
            AsyncMock(
                return_value=SimpleNamespace(default_solver="native", astap_executable_path=None)
            ),
        )
        monkeypatch.setattr(project_solve, "_ensure_primary_fits_image", lambda *_args: None)
        monkeypatch.setattr(project_solve, "run_solve", paused_solve)
        monkeypatch.setattr(project_solve, "_render_to_staging", render)
        request = asyncio.create_task(
            client.post(
                f"/api/projects/{project_id}/solve",
                json={
                    "image_path": "/fake/image.fits",
                    "operation_id": str(uuid4()),
                    "solver": "native",
                },
            )
        )
        await paused.wait()
        session.adopt_workspace(b)
        resume.set()
        response = await request

    assert response.status_code == 200, response.text
    assert _project_row_count(a, "project_solve", project_id) == 1
    assert _project_row_count(b, "project_solve", project_id) == 1
    assert [item["dso_id"] for item in response.json()["objects"]] == [101]
    with sqlite3.connect(b) as conn:
        assert conn.execute("SELECT COUNT(*) FROM dso WHERE id = 101").fetchone()[0] == 0
    assert old_image.read_bytes() == b"B current"
    a_images = list((a.parent / "project_data" / str(project_id) / "solve").glob("*/full.jpg"))
    assert [path.read_bytes() for path in a_images] == [b"A solve"]
