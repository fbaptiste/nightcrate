import asyncio
import os
import shutil
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from nightcrate.api import planner
from nightcrate.api import settings as settings_api
from nightcrate.core.config import Settings
from nightcrate.db import session
from nightcrate.main import app
from nightcrate.services import image_cache, sky_tile_cache, thumbnails


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_failed_rehydrate_skips_sweep_and_keeps_files(monkeypatch, tmp_path):
    folder = image_cache.cache_dir("thumbnail", create=True)
    temporary = folder / ".ra1_dec1_list_180x180.jpg.tmp"
    temporary.write_bytes(b"keep")

    async def fail(_conn):
        raise RuntimeError("bad index")

    monkeypatch.setattr(thumbnails, "_rehydrate_locked", fail)
    with pytest.raises(RuntimeError):
        await thumbnails.reconcile(object())
    assert temporary.read_bytes() == b"keep"


@pytest.mark.anyio
async def test_reconcile_keeps_valid_unindexed_files_and_removes_temp(_test_db):
    folder = image_cache.cache_dir("thumbnail", create=True)
    valid = folder / "ra1_dec1_list_180x180.jpg"
    temporary = folder / ".ra2_dec2_list_180x180.jpg.tmp"
    valid.write_bytes(b"valid")
    temporary.write_bytes(b"temporary")

    class EmptyConnection:
        async def execute(self, *_args, **_kwargs):
            class Cursor:
                async def fetchall(self):
                    return []

            return Cursor()

    result = await thumbnails.reconcile(EmptyConnection())
    assert result.orphans_removed == 1
    assert valid.read_bytes() == b"valid"
    assert not temporary.exists()


@pytest.mark.anyio
async def test_no_eviction_without_active_workspace(monkeypatch):
    monkeypatch.setattr(image_cache.session, "active_db_path", lambda: None)
    monkeypatch.setattr(image_cache.session, "active_identity", lambda: None)
    assert await image_cache.current_budget() is None


@pytest.mark.anyio
async def test_no_eviction_when_settings_unreadable(monkeypatch, tmp_path):
    db = tmp_path / "nightcrate.db"
    monkeypatch.setattr(image_cache.session, "active_db_path", lambda: db)
    monkeypatch.setattr(image_cache.session, "active_identity", lambda: "A")

    async def fail(_path):
        raise OSError("unreadable")

    monkeypatch.setattr(image_cache, "read_settings_at", fail)
    image_cache.budget_changed()
    assert await image_cache.current_budget() is None


@pytest.mark.anyio
async def test_switch_during_budget_read_retries(monkeypatch, tmp_path):
    paths = [tmp_path / "a.db", tmp_path / "b.db"]
    identities = ["A", "B"]
    state = 0
    reads = []
    monkeypatch.setattr(image_cache.session, "active_db_path", lambda: paths[state])
    monkeypatch.setattr(image_cache.session, "active_identity", lambda: identities[state])

    async def read(path):
        nonlocal state
        reads.append(path)
        if state == 0:
            state = 1
            return Settings(thumbnail_cache_max_mb=1)
        return Settings(thumbnail_cache_max_mb=2)

    monkeypatch.setattr(image_cache, "read_settings_at", read)
    image_cache.budget_changed()
    assert await image_cache.current_budget() == 2 * 1024 * 1024
    assert reads == paths


class _Rows:
    def __init__(self, rows=()):
        self.rows = list(rows)

    async def fetchall(self):
        return self.rows

    async def fetchone(self):
        return self.rows[0] if self.rows else None


class _EmptyConnection:
    def __init__(self):
        self.commits = 0
        self.executed = []

    async def execute(self, query, parameters=()):
        self.executed.append((query, parameters))
        return _Rows()

    async def commit(self):
        self.commits += 1


@pytest.mark.anyio
async def test_publish_during_reconcile_not_swept(monkeypatch, _test_db):
    entered = asyncio.Event()
    resume = asyncio.Event()
    publish_started = asyncio.Event()
    published = image_cache.cache_dir("thumbnail", create=True) / "ra10_dec20_list_180x180.jpg"
    async with session.get_db() as conn:
        await conn.execute(
            "INSERT INTO dso_catalog_source "
            "(source_id, category, display_name, file_path, file_hash) "
            "VALUES ('test-publish', 'openngc', 'Test', '/dev/null', 'abc')"
        )
        cursor = await conn.execute(
            "SELECT id FROM dso_catalog_source WHERE source_id = 'test-publish'"
        )
        source_id = int((await cursor.fetchone())["id"])
        await conn.execute(
            "INSERT INTO dso (id, primary_designation, obj_type, ra_deg, dec_deg, "
            "source_catalog_id, source_row_hash) VALUES (1, 'TEST-1', 'G', 1, 2, ?, 'h')",
            (source_id,),
        )
        await conn.commit()

    async def paused_rehydrate(_conn):
        entered.set()
        await resume.wait()
        return 0

    async def publisher():
        publish_started.set()
        async with session.get_db() as conn:
            async with image_cache.lock:
                published.write_bytes(b"published")
                image_cache.note_file_written(published, None)
                await conn.execute(
                    "INSERT INTO thumbnail_cache "
                    "(dso_id, variant, width, height, file_path, source, bytes) "
                    "VALUES (?, 'list', 180, 180, ?, 'dss2_color', ?)",
                    (1, published.name, len(b"published")),
                )
                await conn.commit()

    monkeypatch.setattr(thumbnails, "_rehydrate_locked", paused_rehydrate)
    reconcile = asyncio.create_task(thumbnails.reconcile(_EmptyConnection()))
    await entered.wait()
    publish = asyncio.create_task(publisher())
    await publish_started.wait()
    await asyncio.sleep(0)
    assert not publish.done()
    resume.set()
    result = await reconcile
    await publish
    assert result == thumbnails.ReconcileResult(rehydrated=0, orphans_removed=0)
    assert published.read_bytes() == b"published"
    with sqlite3.connect(session.get_db_path()) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM thumbnail_cache WHERE file_path = ?", (published.name,)
            ).fetchone()[0]
            == 1
        )


@pytest.mark.anyio
async def test_other_workspace_files_survive_switch(monkeypatch, _template_db, tmp_path):
    a = session.get_db_path()
    thumb = image_cache.cache_dir("thumbnail", create=True) / "ra1_dec2_list_180x180.jpg"
    tile = (
        image_cache.cache_dir("sky_tile", create=True)
        / "CDS_P_DSS2_color_n8_p1_narrow_10_32x32_0_0.jpg"
    )
    thumb.write_bytes(b"A thumbnail")
    tile.write_bytes(b"A sky tile")
    b = tmp_path / "b" / "nightcrate.db"
    b.parent.mkdir()
    shutil.copyfile(_template_db, b)
    session.adopt_workspace(b)
    monkeypatch.setattr(thumbnails, "_rehydrate_locked", AsyncMock(return_value=0))
    monkeypatch.setattr(sky_tile_cache, "_rehydrate_locked", AsyncMock(return_value=0))
    await thumbnails.reconcile(_EmptyConnection())
    await sky_tile_cache.reconcile(_EmptyConnection())
    session.adopt_workspace(a)
    thumb_row = {
        "id": 1,
        "file_path": thumb.name,
        "fetch_error": None,
        "source": "dss2_color",
    }
    tile_row = {
        "id": 2,
        "file_path": tile.name,
        "fetch_error": None,
        "source": "dss2_color",
    }
    monkeypatch.setattr(thumbnails, "_lookup_cache_row", AsyncMock(return_value=thumb_row))
    monkeypatch.setattr(sky_tile_cache, "_lookup_cache_row", AsyncMock(return_value=tile_row))
    monkeypatch.setattr(thumbnails, "_touch_last_access", AsyncMock())
    monkeypatch.setattr(sky_tile_cache, "_touch_last_access", AsyncMock())
    monkeypatch.setattr(thumbnails.hips_tiles, "render", AsyncMock(side_effect=OSError("offline")))
    thumb_result = await thumbnails.get_thumbnail(
        object(),
        dso_id=1,
        variant="list",
        ra_deg=0.0001,
        dec_deg=0.0002,
        maj_axis_arcmin=1,
        max_cache_bytes=1,
        conn_factory=None,
    )
    tile_result = await sky_tile_cache.get_cell(
        object(),
        key=sky_tile_cache.make_cell_key(
            hips_survey="CDS/P/DSS2/color",
            healpix_nside=8,
            healpix_ipix=1,
            tier=sky_tile_cache.TIERS["narrow"],
            cell_i=0,
            cell_j=0,
        ),
        region_ra_deg=0,
        region_dec_deg=0,
        max_cache_bytes=1,
        conn_factory=None,
    )
    assert thumb_result.body == b"A thumbnail"
    assert tile_result.body == b"A sky tile"


@pytest.mark.anyio
async def test_hit_touches_file_time(monkeypatch):
    path = image_cache.cache_dir("thumbnail", create=True) / "ra10000_dec20000_list_180x180.jpg"
    path.write_bytes(b"hit")
    old = 1_500_000_000
    os.utime(path, (old, old))
    row = {"id": 1, "file_path": path.name, "fetch_error": None, "source": "dss2_color"}
    monkeypatch.setattr(thumbnails, "_lookup_cache_row", AsyncMock(return_value=row))
    monkeypatch.setattr(thumbnails, "_touch_last_access", AsyncMock())
    result = await thumbnails.get_thumbnail(
        object(),
        dso_id=1,
        variant="list",
        ra_deg=1.0,
        dec_deg=2.0,
        maj_axis_arcmin=1.0,
        max_cache_bytes=1,
        conn_factory=None,
    )
    normal_mtime = path.stat().st_mtime
    assert result.body == b"hit"
    assert normal_mtime > old

    os.utime(path, (old, old))
    rows = iter((None, row))
    monkeypatch.setattr(
        thumbnails, "_lookup_cache_row", AsyncMock(side_effect=lambda *_: next(rows))
    )

    async def completed_fetch(*_args, **_kwargs):
        return None

    monkeypatch.setattr(thumbnails, "_background_wrapper", completed_fetch)
    result = await thumbnails.get_thumbnail(
        object(),
        dso_id=1,
        variant="list",
        ra_deg=1.0,
        dec_deg=2.0,
        maj_axis_arcmin=1.0,
        max_cache_bytes=1,
        conn_factory=None,
        wait_timeout_s=1,
    )
    assert result.body == b"hit"
    assert path.stat().st_mtime > old
    thumbnails._in_flight.clear()


@pytest.mark.anyio
async def test_shared_budget_evicts_oldest_across_workspaces(monkeypatch):
    thumb = image_cache.cache_dir("thumbnail", create=True) / "ra1_dec1_list_180x180.jpg"
    tile = (
        image_cache.cache_dir("sky_tile", create=True)
        / "CDS_P_DSS2_color_n8_p1_narrow_10_32x32_0_0.jpg"
    )
    thumb.write_bytes(b"oldest")
    tile.write_bytes(b"newest")
    os.utime(thumb, (1, 1))
    os.utime(tile, (2, 2))
    image_cache.rebuild_physical_total()
    monkeypatch.setattr(image_cache, "current_budget", AsyncMock(return_value=len(b"newest")))
    async with image_cache.lock:
        removed = await image_cache.evict_lru_locked(_EmptyConnection())
    assert removed == 1
    assert not thumb.exists()
    assert tile.read_bytes() == b"newest"


@pytest.mark.anyio
async def test_evicted_file_refetched_by_other_workspace(monkeypatch):
    missing = "ra10000_dec20000_list_180x180.jpg"
    row = {"id": 3, "file_path": missing, "fetch_error": None, "source": "dss2_color"}
    deleted = AsyncMock()
    fetched = asyncio.Event()
    monkeypatch.setattr(thumbnails, "_lookup_cache_row", AsyncMock(return_value=row))
    monkeypatch.setattr(thumbnails, "_delete_cache_row", deleted)

    async def fail_fetch(*_args, **_kwargs):
        fetched.set()

    monkeypatch.setattr(thumbnails, "_background_wrapper", fail_fetch)
    conn = object()
    result = await thumbnails.get_thumbnail(
        conn,
        dso_id=1,
        variant="list",
        ra_deg=1.0,
        dec_deg=2.0,
        maj_axis_arcmin=1.0,
        max_cache_bytes=1,
        conn_factory=None,
    )
    await fetched.wait()
    await asyncio.sleep(0)
    thumbnails._in_flight.clear()
    assert result.status == "placeholder"
    deleted.assert_awaited_once_with(conn, 3)


@pytest.mark.anyio
async def test_stats_report_physical_totals(monkeypatch):
    thumb = image_cache.cache_dir("thumbnail", create=True) / "ra1_dec1_list_180x180.jpg"
    tile = (
        image_cache.cache_dir("sky_tile", create=True)
        / "CDS_P_DSS2_color_n8_p1_narrow_10_32x32_0_0.jpg"
    )
    thumb.write_bytes(b"thumb")
    tile.write_bytes(b"tile-bytes")
    monkeypatch.setattr(
        planner, "get_settings", AsyncMock(return_value=Settings(thumbnail_cache_max_mb=10))
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        combined = await client.get("/api/planner/thumbnails/cache/stats")
        sky = await client.get("/api/planner/sky-tile/cache/stats")
    assert combined.json()["row_count"] == 2
    assert combined.json()["total_bytes"] == len(b"thumb") + len(b"tile-bytes")
    assert sky.json()["row_count"] == 1
    assert sky.json()["total_bytes"] == len(b"tile-bytes")


@pytest.mark.anyio
async def test_running_total_tracks_publish_and_delete(monkeypatch):
    folder = image_cache.cache_dir("thumbnail", create=True)
    replaced = folder / "ra1_dec1_list_180x180.jpg"
    failed_row = folder / "ra2_dec2_list_180x180.jpg"
    cancelled = folder / "ra3_dec3_list_180x180.jpg"
    replaced.write_bytes(b"old")
    image_cache.rebuild_physical_total()
    replaced.write_bytes(b"replacement")
    image_cache.note_file_written(replaced, len(b"old"))
    failed_row.write_bytes(b"row failed")
    image_cache.note_file_written(failed_row, None)
    cancelled.write_bytes(b"cancelled after replace")
    image_cache.note_file_written(cancelled, None)
    assert image_cache.physical_total() == sum(
        path.stat().st_size for path in (replaced, failed_row, cancelled)
    )
    failed_size = failed_row.stat().st_size
    failed_row.unlink()
    image_cache.note_file_removed(failed_size)
    assert image_cache.physical_total() == replaced.stat().st_size + cancelled.stat().st_size

    protected = folder / "ra4_dec4_list_180x180.jpg"
    protected.write_bytes(b"unlink fails")
    image_cache.note_file_written(protected, None)
    original_unlink = Path.unlink

    def selective_unlink(path, *args, **kwargs):
        if path == protected:
            raise OSError("busy")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", selective_unlink)
    assert await image_cache.clear_all(_EmptyConnection()) == 2
    assert protected.read_bytes() == b"unlink fails"
    assert image_cache.physical_total() == protected.stat().st_size


@pytest.mark.anyio
async def test_clear_all_removes_every_recognised_file():
    thumb = image_cache.cache_dir("thumbnail", create=True)
    sky = image_cache.cache_dir("sky_tile", create=True)
    recognised = [
        thumb / "ra1_dec1_list_180x180.jpg",
        thumb / "1_list_180x180.jpg",
        sky / "CDS_P_DSS2_color_n8_p1_narrow_10_32x32_0_0.jpg",
    ]
    bystanders = [thumb / "notes.txt", sky / "foreign.jpg"]
    for path in [*recognised, *bystanders]:
        path.write_bytes(path.name.encode())
    deleted = await image_cache.clear_all(_EmptyConnection())
    assert deleted == 3
    assert all(not path.exists() for path in recognised)
    assert all(path.exists() for path in bystanders)


@pytest.mark.anyio
async def test_late_render_uses_current_budget(monkeypatch, tmp_path):
    old = image_cache.cache_dir("thumbnail", create=True) / "ra1_dec1_list_180x180.jpg"
    late = image_cache.cache_dir("thumbnail", create=True) / "ra2_dec2_list_180x180.jpg"
    old.write_bytes(b"old")
    late.write_bytes(b"late")
    image_cache.rebuild_physical_total()
    a = tmp_path / "a.db"
    b = tmp_path / "b.db"
    active = {"path": a, "identity": "A"}
    monkeypatch.setattr(image_cache.session, "active_db_path", lambda: active["path"])
    monkeypatch.setattr(image_cache.session, "active_identity", lambda: active["identity"])

    async def stored_budget(path):
        return Settings(thumbnail_cache_max_mb=0 if path == a else 1)

    monkeypatch.setattr(image_cache, "read_settings_at", stored_budget)
    image_cache.budget_changed()
    active.update(path=b, identity="B")
    async with image_cache.lock:
        assert await image_cache.evict_lru_locked(_EmptyConnection()) == 0
    assert old.exists()
    assert late.exists()


@pytest.mark.anyio
async def test_out_of_order_saves_use_stored_budget(monkeypatch, tmp_path):
    stored = {"value": 3}
    db = tmp_path / "active.db"
    monkeypatch.setattr(image_cache.session, "active_db_path", lambda: db)
    monkeypatch.setattr(image_cache.session, "active_identity", lambda: "active")

    async def read(_path):
        return Settings(thumbnail_cache_max_mb=stored["value"])

    monkeypatch.setattr(image_cache, "read_settings_at", read)
    image_cache.budget_changed()
    stored["value"] = 7
    image_cache.budget_changed()
    assert await image_cache.current_budget() == 7 * 1024 * 1024


@pytest.mark.anyio
async def test_put_and_patch_invalidate_budget(monkeypatch):
    revisions = []
    monkeypatch.setattr(settings_api, "update_settings", AsyncMock(return_value=Settings()))
    monkeypatch.setattr(settings_api, "update_settings_partial", AsyncMock(return_value=Settings()))
    monkeypatch.setattr(settings_api.image_cache, "budget_changed", lambda: revisions.append(1))
    monkeypatch.setattr(settings_api, "set_gpu_enabled", lambda *_args: None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        put = await client.put("/api/settings", json=Settings().model_dump())
        patch = await client.patch("/api/settings", json={"thumbnail_cache_max_mb": 12})
    assert put.status_code == 200
    assert patch.status_code == 200
    assert revisions == [1, 1]


@pytest.mark.anyio
async def test_no_await_between_budget_and_unlinks(monkeypatch):
    first = image_cache.cache_dir("thumbnail", create=True) / "ra1_dec1_list_180x180.jpg"
    second = image_cache.cache_dir("thumbnail", create=True) / "ra2_dec2_list_180x180.jpg"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    image_cache.rebuild_physical_total()
    monkeypatch.setattr(image_cache, "current_budget", AsyncMock(return_value=0))

    class AssertUnlinked(_EmptyConnection):
        async def execute(self, query, parameters=()):
            assert not first.exists()
            assert not second.exists()
            return await super().execute(query, parameters)

    async with image_cache.lock:
        removed = await image_cache.evict_lru_locked(AssertUnlinked())
    assert removed == 2


@pytest.mark.anyio
async def test_cache_clear_does_not_restore_old_limit(monkeypatch):
    loaded = asyncio.Event()
    resume = asyncio.Event()
    stored = {"limit": 5, "generation": 0}
    updates = []

    async def load_for_clear():
        snapshot = Settings(
            thumbnail_cache_max_mb=stored["limit"],
            thumbnail_cache_generation=stored["generation"],
        )
        loaded.set()
        await resume.wait()
        return snapshot

    async def update(values):
        updates.append(values)
        stored["generation"] = values["thumbnail_cache_generation"]
        return Settings(
            thumbnail_cache_max_mb=stored["limit"],
            thumbnail_cache_generation=stored["generation"],
        )

    async def patch_limit(values):
        stored["limit"] = values["thumbnail_cache_max_mb"]
        return Settings(
            thumbnail_cache_max_mb=stored["limit"],
            thumbnail_cache_generation=stored["generation"],
        )

    monkeypatch.setattr(planner, "get_settings", load_for_clear)
    monkeypatch.setattr(planner, "update_settings_partial", update)
    monkeypatch.setattr(settings_api, "update_settings_partial", patch_limit)
    monkeypatch.setattr(image_cache, "clear_all", AsyncMock(return_value=0))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        clearing = asyncio.create_task(client.post("/api/planner/thumbnails/cache/clear"))
        await loaded.wait()
        patched = await client.patch("/api/settings", json={"thumbnail_cache_max_mb": 12})
        resume.set()
        response = await clearing
    assert response.status_code == 200
    assert patched.status_code == 200
    assert stored == {"limit": 12, "generation": 1}
    assert updates == [{"thumbnail_cache_generation": 1}]
    assert "thumbnail_cache_max_mb" not in updates[0]


@pytest.mark.anyio
async def test_legacy_file_still_served_offline(monkeypatch):
    path = image_cache.cache_dir("thumbnail", create=True) / "1_list_180x180.jpg"
    path.write_bytes(b"legacy bytes")
    row = {"id": 1, "file_path": path.name, "fetch_error": None, "source": "dss2_color"}
    monkeypatch.setattr(thumbnails, "_lookup_cache_row", AsyncMock(return_value=row))
    monkeypatch.setattr(thumbnails, "_touch_last_access", AsyncMock())
    monkeypatch.setattr(thumbnails.hips_tiles, "render", AsyncMock(side_effect=OSError("offline")))
    await thumbnails.sync_orphan_files(_EmptyConnection())
    result = await thumbnails.get_thumbnail(
        object(),
        dso_id=1,
        variant="list",
        ra_deg=1.0,
        dec_deg=2.0,
        maj_axis_arcmin=1.0,
        max_cache_bytes=1,
        conn_factory=None,
    )
    assert result.status == "hit"
    assert result.body == b"legacy bytes"


@pytest.mark.anyio
async def test_reconcile_counts_match_previous_behaviour(monkeypatch):
    monkeypatch.setattr(thumbnails, "_rehydrate_locked", AsyncMock(return_value=4))
    monkeypatch.setattr(thumbnails, "_sync_orphans_locked", AsyncMock(return_value=2))
    monkeypatch.setattr(sky_tile_cache, "_rehydrate_locked", AsyncMock(return_value=3))
    monkeypatch.setattr(sky_tile_cache, "_sync_orphans_locked", AsyncMock(return_value=1))
    assert await thumbnails.reconcile(_EmptyConnection()) == thumbnails.ReconcileResult(4, 2)
    assert await sky_tile_cache.reconcile(_EmptyConnection()) == sky_tile_cache.ReconcileResult(
        3, 1
    )
