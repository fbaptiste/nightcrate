"""Tests for the admin API endpoints."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from nightcrate.api import admin
from nightcrate.main import app
from nightcrate.services import catalog_progress, thumbnails


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


# ---------------------------------------------------------------------------
# GET /api/admin/info
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_admin_info(client):
    resp = await client.get("/api/admin/info")
    assert resp.status_code == 200
    data = resp.json()
    assert "config_file" in data
    assert "app_data_dir" in data
    assert "backend_root" in data
    assert "seed_data_dir" in data
    assert "python_version" in data
    assert data["python_version"].startswith("3.")


# ---------------------------------------------------------------------------
# GET /api/admin/status (unconfigured)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_admin_status_unconfigured(client):
    resp = await client.get("/api/admin/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["db_configured"] is False
    assert data["active_db"] is None
    assert data["known_databases"] == []


# ---------------------------------------------------------------------------
# GET /api/health
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_health_includes_db_configured(client):
    resp = await client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert "db_configured" in data
    assert data["status"] == "ok"
    assert "version" in data


@pytest.mark.anyio
async def test_raw_check_reports_self_check_result(client, monkeypatch):
    monkeypatch.setattr(admin.raw_support, "self_check", lambda: "raw probe failed")
    response = await client.post("/api/admin/raw-check")
    assert response.status_code == 200
    assert response.json() == {"raw_files": "raw probe failed"}


@pytest.mark.anyio
async def test_active_catalog_update_guards_all_database_changes_before_side_effects(
    client, tmp_path
):
    operation_id = catalog_progress.start("fetch_openngc", source="openngc")
    message = "a catalog update"
    try:
        requests = (
            ("/api/admin/database/create", {"path": str(tmp_path / "create"), "name": "Create"}),
            ("/api/admin/database/add", {"path": str(tmp_path / "add"), "name": "Add"}),
            ("/api/admin/database/activate", {"path": str(tmp_path / "activate")}),
            ("/api/admin/database/setup", {"path": str(tmp_path / "setup"), "name": "Setup"}),
        )
        for endpoint, body in requests:
            response = await client.post(endpoint, json=body)
            assert response.status_code == 409
            assert response.json() == {
                "detail": {
                    "code": "work_running",
                    "running": [{"kind": "catalog", "label": message}],
                }
            }
        assert not any(
            (tmp_path / name).exists() for name in ("create", "add", "activate", "setup")
        )
    finally:
        catalog_progress.finish(
            operation_id,
            outcome="success",
            message="Finished",
        )

    # A retained finished snapshot is informational and no longer guards.
    response = await client.post(
        "/api/admin/database/add",
        json={"path": str(tmp_path / "missing"), "name": "Missing"},
    )
    assert response.status_code == 400


@pytest.mark.anyio
async def test_failed_reconciliation_does_not_run_orphan_sweep(monkeypatch):
    reconcile = AsyncMock(side_effect=OSError("unreadable cache directory"))
    sweep = AsyncMock()
    monkeypatch.setattr(thumbnails, "rehydrate_from_disk", reconcile)
    monkeypatch.setattr(thumbnails, "sync_orphan_files", sweep)

    result = await admin._rehydrate_caches_for_active_db()

    assert result["thumbnails_rehydrated"] == 0
    assert result["thumbnails_orphans_removed"] == 0
    sweep.assert_not_awaited()


# ---------------------------------------------------------------------------
# POST /api/admin/database/setup (first run)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_setup_first_run(client, tmp_path):
    db_path = str(tmp_path / "test_setup")
    resp = await client.post(
        "/api/admin/database/setup",
        json={"path": db_path, "name": "Test Setup DB"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["path"] == db_path
    assert data["name"] == "Test Setup DB"
    assert data["available"] is True
    assert data["size_bytes"] is not None
    assert (Path(db_path) / "nightcrate.db").is_file()


# ---------------------------------------------------------------------------
# POST /api/admin/database/setup — rejects if already configured
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_setup_rejects_if_configured(client, tmp_path):
    db_path = str(tmp_path / "test_setup_dup")
    # First call should succeed
    resp1 = await client.post(
        "/api/admin/database/setup",
        json={"path": db_path, "name": "First"},
    )
    assert resp1.status_code == 200

    # Second call should be rejected with 409
    db_path2 = str(tmp_path / "test_setup_dup2")
    resp2 = await client.post(
        "/api/admin/database/setup",
        json={"path": db_path2, "name": "Second"},
    )
    assert resp2.status_code == 409


# ---------------------------------------------------------------------------
# POST /api/admin/database/create
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_create_database(client, tmp_path):
    db_path = str(tmp_path / "test_create")
    resp = await client.post(
        "/api/admin/database/create",
        json={"path": db_path, "name": "New DB"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["path"] == db_path
    assert data["name"] == "New DB"
    assert data["available"] is True
    assert (Path(db_path) / "nightcrate.db").is_file()

    # Should NOT be set as active
    status = await client.get("/api/admin/status")
    status_data = status.json()
    assert status_data["active_db"] is None or status_data["active_db"]["path"] != db_path
    # But should be in known databases
    known_paths = [d["path"] for d in status_data["known_databases"]]
    assert db_path in known_paths


# ---------------------------------------------------------------------------
# POST /api/admin/database/activate
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_activate_database(client, tmp_path):
    # First create a database
    db_path = str(tmp_path / "test_activate")
    create_resp = await client.post(
        "/api/admin/database/create",
        json={"path": db_path, "name": "To Activate"},
    )
    assert create_resp.status_code == 200

    # Now activate it
    activate_resp = await client.post(
        "/api/admin/database/activate",
        json={"path": db_path},
    )
    assert activate_resp.status_code == 200
    data = activate_resp.json()
    assert data["path"] == db_path
    assert data["available"] is True

    # Status should reflect the active database
    status = await client.get("/api/admin/status")
    status_data = status.json()
    assert status_data["db_configured"] is True
    assert status_data["active_db"]["path"] == db_path


@pytest.mark.anyio
async def test_activate_database_clears_planner_cache(client, tmp_path):
    from datetime import UTC, datetime
    from typing import cast

    from nightcrate.services.planner_visibility import (
        VisibilitySnapshot,
        default_cache,
    )

    first_path = str(tmp_path / "first_workspace")
    second_path = str(tmp_path / "second_workspace")
    for path in (first_path, second_path):
        response = await client.post(
            "/api/admin/database/create",
            json={"path": path, "name": Path(path).name},
        )
        assert response.status_code == 200

    response = await client.post(
        "/api/admin/database/activate",
        json={"path": first_path},
    )
    assert response.status_code == 200

    default_cache._entries[("sentinel",)] = (
        datetime.now(UTC),
        cast(VisibilitySnapshot, object()),
    )

    try:
        response = await client.post(
            "/api/admin/database/activate",
            json={"path": second_path},
        )

        assert response.status_code == 200
        assert default_cache._entries == {}
    finally:
        default_cache.clear()


# ---------------------------------------------------------------------------
# POST /api/admin/database/activate — unknown path
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_activate_unknown_path(client, tmp_path):
    db_path = str(tmp_path / "nonexistent")
    resp = await client.post(
        "/api/admin/database/activate",
        json={"path": db_path},
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# POST /api/admin/database/activate — file missing
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_activate_missing_file(client, tmp_path, monkeypatch):
    # Manually add a path to config without creating the file
    from nightcrate.core.app_config import DatabaseEntry, load_config, save_config

    db_path = str(tmp_path / "missing")
    config = load_config()
    config.databases[db_path] = DatabaseEntry(name="Missing")
    save_config(config)

    resp = await client.post(
        "/api/admin/database/activate",
        json={"path": db_path},
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# DELETE /api/admin/database
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_remove_database(client, tmp_path):
    # Create a database
    db_path = str(tmp_path / "test_remove")
    await client.post(
        "/api/admin/database/create",
        json={"path": db_path, "name": "To Remove"},
    )

    # Remove it
    resp = await client.request(
        "DELETE",
        "/api/admin/database",
        json={"path": db_path},
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    # Should be gone from known databases
    status = await client.get("/api/admin/status")
    known_paths = [d["path"] for d in status.json()["known_databases"]]
    assert db_path not in known_paths

    # File should still exist on disk
    assert (Path(db_path) / "nightcrate.db").is_file()


# ---------------------------------------------------------------------------
# DELETE /api/admin/database — cannot remove active
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_remove_active_rejected(client, tmp_path):
    db_path = str(tmp_path / "test_remove_active")
    setup_resp = await client.post(
        "/api/admin/database/setup",
        json={"path": db_path, "name": "Active DB"},
    )
    assert setup_resp.status_code == 200

    resp = await client.request(
        "DELETE",
        "/api/admin/database",
        json={"path": db_path},
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# GET /api/admin/status — shows unavailable when file deleted
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_status_shows_unavailable(client, tmp_path):
    db_path = str(tmp_path / "test_unavailable")
    # Create database in known list without activating
    await client.post(
        "/api/admin/database/create",
        json={"path": db_path, "name": "Soon Gone"},
    )

    import shutil

    shutil.rmtree(db_path)

    status = await client.get("/api/admin/status")
    status_data = status.json()
    known = {d["path"]: d for d in status_data["known_databases"]}
    assert db_path in known
    assert known[db_path]["available"] is False
    assert known[db_path]["size_bytes"] is None


# ---------------------------------------------------------------------------
# POST /api/admin/mkdir
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_mkdir(client, tmp_path):
    new_dir = tmp_path / "new_folder"
    resp = await client.post("/api/admin/mkdir", json={"path": str(new_dir)})
    assert resp.status_code == 200
    assert new_dir.is_dir()


@pytest.mark.anyio
async def test_mkdir_already_exists(client, tmp_path):
    existing = tmp_path / "existing"
    existing.mkdir()
    resp = await client.post("/api/admin/mkdir", json={"path": str(existing)})
    assert resp.status_code == 409


# ---------------------------------------------------------------------------
# DELETE /api/admin/database — with delete_file=true
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_remove_database_deletes_file(client, tmp_path):
    db_path = str(tmp_path / "test_delete_file")
    await client.post(
        "/api/admin/database/create",
        json={"path": db_path, "name": "Delete Me"},
    )
    assert (Path(db_path) / "nightcrate.db").is_file()

    resp = await client.request(
        "DELETE",
        "/api/admin/database?delete_file=true",
        json={"path": db_path},
    )
    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    # File should be gone from disk
    assert not (Path(db_path) / "nightcrate.db").is_file()


@pytest.mark.anyio
async def test_remove_database_reports_folder_delete_failure(client, tmp_path, monkeypatch):
    db_path = tmp_path / "test_delete_failure"
    await client.post(
        "/api/admin/database/create",
        json={"path": str(db_path), "name": "Still Known"},
    )
    monkeypatch.setattr(
        "shutil.rmtree",
        lambda _path: (_ for _ in ()).throw(PermissionError("folder is in use")),
    )

    response = await client.request(
        "DELETE",
        "/api/admin/database?delete_file=true",
        json={"path": str(db_path)},
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "NightCrate couldn't delete the workspace folder: folder is in use"
    }
    assert db_path.is_dir()
    status = (await client.get("/api/admin/status")).json()
    assert str(db_path) in [item["path"] for item in status["known_databases"]]


@pytest.mark.anyio
async def test_remove_folder_refused_when_active_workspace_inside(client, tmp_path):
    # On Windows, Admin once proposed new workspaces inside the active one;
    # deleting the outer folder then deleted the active workspace too.
    outer = tmp_path / "Outer"
    inner = outer / "Inner"
    assert (
        await client.post("/api/admin/database/setup", json={"path": str(inner), "name": "Inner"})
    ).status_code == 200
    assert (
        await client.post(
            "/api/admin/database/create",
            json={"path": str(outer), "name": "Outer", "confirmed": True},
        )
    ).status_code == 200

    resp = await client.request(
        "DELETE", "/api/admin/database?delete_file=true", json={"path": str(outer)}
    )
    assert resp.status_code == 400
    assert "Inner" in resp.json()["detail"]
    assert (inner / "nightcrate.db").is_file()
    assert (outer / "nightcrate.db").is_file()
    status = (await client.get("/api/admin/status")).json()
    assert str(outer) in [db["path"] for db in status["known_databases"]]

    # Forgetting the outer workspace without deleting its folder is still fine.
    resp = await client.request("DELETE", "/api/admin/database", json={"path": str(outer)})
    assert resp.status_code == 200
    assert (inner / "nightcrate.db").is_file()


@pytest.mark.anyio
async def test_remove_folder_refused_when_other_workspace_inside(client, tmp_path):
    outer = tmp_path / "Outer"
    inner = outer / "Nested"
    for path, name in ((outer, "Outer"), (inner, "Nested")):
        resp = await client.post(
            "/api/admin/database/create", json={"path": str(path), "name": name}
        )
        assert resp.status_code == 200

    resp = await client.request(
        "DELETE", "/api/admin/database?delete_file=true", json={"path": str(outer)}
    )
    assert resp.status_code == 400
    assert "Nested" in resp.json()["detail"]
    assert (inner / "nightcrate.db").is_file()

    # Deleting the nested one first, then the outer one, works.
    for path in (inner, outer):
        resp = await client.request(
            "DELETE", "/api/admin/database?delete_file=true", json={"path": str(path)}
        )
        assert resp.status_code == 200
    assert not outer.exists()


@pytest.mark.anyio
async def test_remove_folder_refused_when_workspace_inside_spelled_differently(client, tmp_path):
    # macOS and Windows drives usually ignore case: "/Users/x" and "/users/x"
    # are one folder, so the guard must compare folders, not spellings.
    probe = tmp_path / "CaseProbe"
    probe.mkdir()
    if not (tmp_path / "caseprobe").exists():
        pytest.skip("case-sensitive filesystem")
    outer = tmp_path / "Outer"
    inner_respelled = Path(str(outer).swapcase()) / "Inner"
    for path, name in ((outer, "Outer"), (inner_respelled, "Inner")):
        resp = await client.post(
            "/api/admin/database/create", json={"path": str(path), "name": name}
        )
        assert resp.status_code == 200

    resp = await client.request(
        "DELETE", "/api/admin/database?delete_file=true", json={"path": str(outer)}
    )
    assert resp.status_code == 400
    assert "Inner" in resp.json()["detail"]
    assert (outer / "Inner" / "nightcrate.db").is_file()


# ---------------------------------------------------------------------------
# POST /api/admin/database/add — existing file
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_add_existing_database(client, tmp_path):
    ws = tmp_path / "existing_ws"
    ws.mkdir()
    (ws / "nightcrate.db").write_bytes(b"SQLite format 3\x00")

    resp = await client.post(
        "/api/admin/database/add",
        json={"path": str(ws), "name": "Existing DB"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "Existing DB"
    assert data["available"] is True


@pytest.mark.anyio
async def test_add_nonexistent_workspace_rejected(client, tmp_path):
    resp = await client.post(
        "/api/admin/database/add",
        json={"path": str(tmp_path / "nope"), "name": "Missing"},
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# POST /api/admin/database/create — already exists
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_create_database_already_exists(client, tmp_path):
    """Creating a workspace where nightcrate.db already exists should fail."""
    ws = tmp_path / "existing_ws2"
    ws.mkdir()
    (ws / "nightcrate.db").write_bytes(b"data")

    resp = await client.post(
        "/api/admin/database/create",
        json={"path": str(ws), "name": "Dup"},
    )
    assert resp.status_code == 400
    assert "already exists" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# POST /api/admin/database/add — duplicate registration
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_add_database_duplicate_rejected(client, tmp_path):
    """Adding an already-registered workspace should return 409."""
    ws = tmp_path / "dup_ws"
    ws.mkdir()
    (ws / "nightcrate.db").write_bytes(b"SQLite format 3\x00")

    resp1 = await client.post(
        "/api/admin/database/add",
        json={"path": str(ws), "name": "First"},
    )
    assert resp1.status_code == 200

    # Second add should fail with 409
    resp2 = await client.post(
        "/api/admin/database/add",
        json={"path": str(ws), "name": "Second"},
    )
    assert resp2.status_code == 409
    assert "already registered" in resp2.json()["detail"].lower()


# ---------------------------------------------------------------------------
# POST /api/admin/database/setup — path already exists
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_setup_existing_path_rejected(client, tmp_path):
    """Setup with a workspace where nightcrate.db exists should return 400."""
    ws = tmp_path / "taken_ws"
    ws.mkdir()
    (ws / "nightcrate.db").write_bytes(b"data")

    resp = await client.post(
        "/api/admin/database/setup",
        json={"path": str(ws), "name": "Taken"},
    )
    assert resp.status_code == 400
    assert "already exists" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# DELETE /api/admin/database — unknown path
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_remove_unknown_database_rejected(client, tmp_path):
    """Removing a path not in known databases should return 400."""
    resp = await client.request(
        "DELETE",
        "/api/admin/database",
        json={"path": str(tmp_path / "unknown.db")},
    )
    assert resp.status_code == 400
    assert "not in known workspaces" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# POST /api/admin/mkdir — OSError
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_mkdir_invalid_path(client, tmp_path):
    """Creating a directory at an invalid path should return 400."""
    parent_file = tmp_path / "not-a-directory"
    parent_file.write_text("file", encoding="utf-8")
    resp = await client.post(
        "/api/admin/mkdir",
        json={"path": str(parent_file / "impossible")},
    )
    assert resp.status_code == 400 or resp.status_code == 409


# ---------------------------------------------------------------------------
# POST /api/admin/reseed
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_reseed_no_database(client):
    """Reseed without a configured database should return 400."""
    resp = await client.post("/api/admin/reseed")
    assert resp.status_code == 400
    assert "no database" in resp.json()["detail"].lower()


@pytest.mark.anyio
async def test_reseed_with_active_database(client, tmp_path):
    """Reseed with an active database should run the seed loader."""
    # Set up a database first
    db_path = str(tmp_path / "reseed_test.db")
    setup_resp = await client.post(
        "/api/admin/database/setup",
        json={"path": db_path, "name": "Reseed Test"},
    )
    assert setup_resp.status_code == 200

    # Now reseed
    resp = await client.post("/api/admin/reseed")
    assert resp.status_code == 200
    data = resp.json()
    assert "mode" in data
    assert data["mode"] == "update"
    assert "ok" in data
    assert data["ok"] is True
    assert "total_inserted" in data
    assert "total_updated" in data
    assert "total_unchanged" in data
    assert "total_skipped" in data


# ---------------------------------------------------------------------------
# GET /api/admin/catalogs/remote-version
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_remote_version_reports_installed_and_latest(client, tmp_path, monkeypatch):
    """With a version.json present locally + GitHub reachable, returns both
    tags and flags has_update correctly."""
    # Point user_catalogs_root at the tmp_path.
    monkeypatch.setattr("nightcrate.core.app_config.APP_DIR", tmp_path)
    openngc_dir = tmp_path / "catalogs" / "openngc"
    openngc_dir.mkdir(parents=True)
    (openngc_dir / "version.json").write_text('{"version": "v20231203"}', encoding="utf-8")

    from nightcrate.catalog_loader import remote

    async def fake_fetch():
        return remote.RemoteReleaseInfo(
            tag_name="v20260307",
            published_at="2026-03-07T17:18:41Z",
            release_url="https://github.com/mattiaverga/OpenNGC/releases/tag/v20260307",
        )

    monkeypatch.setattr("nightcrate.catalog_loader.remote.fetch_latest_release", fake_fetch)

    resp = await client.get("/api/admin/catalogs/remote-version")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["latest_tag"] == "v20260307"
    assert data["installed_version"] == "v20231203"
    assert data["has_update"] is True


@pytest.mark.anyio
async def test_remote_version_no_installation(client, tmp_path, monkeypatch):
    monkeypatch.setattr("nightcrate.core.app_config.APP_DIR", tmp_path)

    from nightcrate.catalog_loader import remote

    async def fake_fetch():
        return remote.RemoteReleaseInfo(tag_name="v20260307", published_at=None, release_url="")

    monkeypatch.setattr("nightcrate.catalog_loader.remote.fetch_latest_release", fake_fetch)

    resp = await client.get("/api/admin/catalogs/remote-version")
    assert resp.status_code == 200
    data = resp.json()
    assert data["installed_version"] is None
    assert data["has_update"] is False


@pytest.mark.anyio
async def test_remote_version_returns_502_on_github_failure(client, tmp_path, monkeypatch):
    monkeypatch.setattr("nightcrate.core.app_config.APP_DIR", tmp_path)

    async def fake_fetch():
        raise RuntimeError("GitHub unreachable")

    monkeypatch.setattr("nightcrate.catalog_loader.remote.fetch_latest_release", fake_fetch)

    resp = await client.get("/api/admin/catalogs/remote-version")
    assert resp.status_code == 502
    assert "Could not reach GitHub" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# POST /api/admin/catalogs/fetch-from-github
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_fetch_from_github_no_database(client):
    resp = await client.post("/api/admin/catalogs/fetch-from-github")
    assert resp.status_code == 400
    assert "no database" in resp.json()["detail"].lower()


@pytest.mark.anyio
async def test_fetch_from_github_happy_path(client, tmp_path, monkeypatch):
    """Happy path: create a DB, mock the remote fetch/download, verify the
    endpoint runs the loader and returns a populated summary."""
    import shutil

    # Set up a database
    db_path = str(tmp_path / "catalogs_db.db")
    setup_resp = await client.post(
        "/api/admin/database/setup",
        json={"path": db_path, "name": "Catalogs Test"},
    )
    assert setup_resp.status_code == 200

    # Point user_catalogs_root at tmp_path and simulate the download by
    # copying mini fixtures into the expected layout.
    monkeypatch.setattr("nightcrate.core.app_config.APP_DIR", tmp_path)
    openngc_dir = tmp_path / "catalogs" / "openngc"
    openngc_dir.mkdir(parents=True)

    mini_fixture = Path(__file__).parent / "fixtures" / "catalogs" / "openngc"

    from nightcrate.catalog_loader import remote

    async def fake_fetch(_on_progress=None):
        return remote.RemoteReleaseInfo(tag_name="v20260307", published_at=None, release_url="")

    async def fake_download(release, catalogs_root, _on_progress=None):
        # Simulate a real download by staging the mini fixtures under the
        # expected filenames.
        shutil.copy(mini_fixture / "mini_NGC.csv", openngc_dir / "NGC.csv")
        shutil.copy(mini_fixture / "mini_addendum.csv", openngc_dir / "addendum.csv")
        (openngc_dir / "version.json").write_text('{"version": "v20260307"}', encoding="utf-8")
        return remote.DownloadReport(
            tag=release.tag_name,
            files=[],
            version_json_path=openngc_dir / "version.json",
        )

    monkeypatch.setattr("nightcrate.catalog_loader.remote.fetch_latest_release", fake_fetch)
    monkeypatch.setattr("nightcrate.catalog_loader.remote.download_openngc", fake_download)

    resp = await client.post("/api/admin/catalogs/fetch-from-github")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["fetched_version"] == "v20260307"
    assert data["total_dsos"] > 0
    assert any(s["status"] == "loaded" for s in data["per_source"])


@pytest.mark.anyio
async def test_fetch_from_github_network_failure_returns_502(client, tmp_path, monkeypatch):
    db_path = str(tmp_path / "catalogs_db.db")
    setup_resp = await client.post(
        "/api/admin/database/setup",
        json={"path": db_path, "name": "Catalogs Test"},
    )
    assert setup_resp.status_code == 200

    async def fake_fetch(_on_progress=None):
        raise RuntimeError("GitHub unreachable")

    monkeypatch.setattr("nightcrate.catalog_loader.remote.fetch_latest_release", fake_fetch)

    resp = await client.post("/api/admin/catalogs/fetch-from-github")
    assert resp.status_code == 502
    assert "Failed to download" in resp.json()["detail"]


@pytest.mark.anyio
async def test_fetch_routes_do_not_force(client, tmp_path, monkeypatch):
    from nightcrate.catalog_loader.loader import LoadSummary
    from nightcrate.catalog_loader.remote import RemoteReleaseInfo

    db_path = str(tmp_path / "fetch_force_db")
    assert (
        await client.post(
            "/api/admin/database/setup", json={"path": db_path, "name": "Fetch force"}
        )
    ).status_code == 200

    async def fake_fetch(_on_progress=None):
        return RemoteReleaseInfo("v-test", "2026-01-01", "https://example.invalid")

    async def fake_download(_release, _root, _on_progress=None):
        return None

    seen: list[bool] = []

    def fake_run_loader(force: bool):
        seen.append(force)
        return LoadSummary()

    monkeypatch.setattr("nightcrate.catalog_loader.remote.fetch_latest_release", fake_fetch)
    monkeypatch.setattr("nightcrate.catalog_loader.remote.download_openngc", fake_download)
    monkeypatch.setattr("nightcrate.api.admin._run_loader", fake_run_loader)

    response = await client.post("/api/admin/catalogs/fetch-from-github")
    assert response.status_code == 200
    assert seen == [False]


@pytest.mark.anyio
async def test_reload_skips_removed_catalog_without_warning(client, monkeypatch):
    from nightcrate.catalog_loader.loader import LoadSummary, SourceResult

    monkeypatch.setattr(admin, "load_config", lambda: SimpleNamespace(db_configured=True))
    monkeypatch.setattr(
        admin,
        "_run_loader",
        lambda force: LoadSummary(results=[SourceResult("sharpless", "skipped")]),
    )
    assert (await client.post("/api/admin/catalogs/reload")).status_code == 200
    assert catalog_progress.snapshot()["outcome"] == "success"


@pytest.mark.anyio
async def test_undownloaded_50mgc_has_no_update(client):
    data = (await client.get("/api/admin/catalogs/50mgc/remote-version")).json()
    assert data["installed_fetched_at"] is None
    assert data["has_update"] is False


@pytest.mark.anyio
async def test_reload_route_still_forces(client, tmp_path, monkeypatch):
    from nightcrate.catalog_loader.loader import LoadSummary

    db_path = str(tmp_path / "reload_force_db")
    assert (
        await client.post(
            "/api/admin/database/setup", json={"path": db_path, "name": "Reload force"}
        )
    ).status_code == 200
    seen: list[bool] = []

    def fake_run_loader(force: bool):
        seen.append(force)
        return LoadSummary()

    monkeypatch.setattr("nightcrate.api.admin._run_loader", fake_run_loader)
    response = await client.post("/api/admin/catalogs/reload")
    assert response.status_code == 200
    assert seen == [True]


@pytest.mark.anyio
async def test_admin_reload_clears_planner_cache(client, tmp_path, monkeypatch):
    from nightcrate.api import admin
    from nightcrate.services import planner_visibility

    db_path = str(tmp_path / "cache_clear_db")
    assert (
        await client.post(
            "/api/admin/database/setup", json={"path": db_path, "name": "Cache clear"}
        )
    ).status_code == 200
    cleared = 0

    def fake_clear():
        nonlocal cleared
        cleared += 1

    def fail_load(*_args, **_kwargs):
        raise RuntimeError("injected")

    monkeypatch.setattr(planner_visibility.default_cache, "clear", fake_clear)
    monkeypatch.setattr("nightcrate.catalog_loader.load_catalogs", fail_load)
    with pytest.raises(RuntimeError, match="injected"):
        admin._run_loader(force=False)
    assert cleared == 1


# ---------------------------------------------------------------------------
# Wikidata endpoints (v0.20.0)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_wikidata_remote_version_reports_not_loaded(client):
    """Before any fetch, ``remote-version`` reports no installed version
    and no update until a version has been fetched."""
    resp = await client.get("/api/admin/catalogs/wikidata/remote-version")
    assert resp.status_code == 200
    data = resp.json()
    assert data["source_id"] == "wikidata_external_refs"
    assert data["can_check_remote"] is False
    assert data["has_update"] is False
    assert data["installed_fetched_at"] is None
    # v3 (v0.21.1): SIMBAD in SPARQL, NED synthesised from primary_designation.
    assert data["current_query_version"] == "v3"


@pytest.mark.anyio
async def test_wikidata_fetch_requires_db_configured(client):
    """Fetching without a configured DB returns 400 — matches the 50mgc path."""
    resp = await client.post("/api/admin/catalogs/wikidata/fetch")
    assert resp.status_code == 400


@pytest.mark.anyio
async def test_wikidata_fetch_network_failure_returns_502(client, tmp_path, monkeypatch):
    """When the SPARQL fetcher raises, the endpoint surfaces a 502 with
    a clear "Failed to fetch Wikidata SPARQL" detail."""
    db_path = str(tmp_path / "wikidata_test_db.db")
    setup_resp = await client.post(
        "/api/admin/database/setup",
        json={"path": db_path, "name": "Wikidata Test"},
    )
    assert setup_resp.status_code == 200

    async def fake_fetch(*args, **kwargs):
        raise RuntimeError("Wikidata unreachable")

    monkeypatch.setattr(
        "nightcrate.catalog_loader.wikidata.fetch_wikidata_external_refs",
        fake_fetch,
    )

    resp = await client.post("/api/admin/catalogs/wikidata/fetch")
    assert resp.status_code == 502
    assert "Failed to fetch Wikidata SPARQL" in resp.json()["detail"]


@pytest.mark.anyio
async def test_wikidata_fetch_sends_app_version(client, tmp_path, monkeypatch):
    workspace = str(tmp_path / "wikidata-version")
    setup = await client.post(
        "/api/admin/database/setup", json={"path": workspace, "name": "Version"}
    )
    assert setup.status_code == 200
    received = None

    async def fake_fetch(_root, *, app_version, on_progress):
        nonlocal received
        received = app_version
        return SimpleNamespace(
            fetched_at="2026-11-15T00:00:00Z",
            size_bytes=1,
            sha256="abc",
            query_version="v3",
        )

    monkeypatch.setattr(
        "nightcrate.catalog_loader.wikidata.fetch_wikidata_external_refs", fake_fetch
    )
    response = await client.post("/api/admin/catalogs/wikidata/fetch")
    assert response.status_code == 200
    assert received == admin.runtime.app_version()


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["setup", "create"])
async def test_workspace_in_a_filled_folder_asks_first(client, tmp_path, action):
    """Deleting the workspace later deletes this whole folder."""
    if action == "create":
        first = {"path": str(tmp_path / "first"), "name": "First"}
        assert (await client.post("/api/admin/database/setup", json=first)).status_code == 200
    folder = tmp_path / "Pictures"
    folder.mkdir()
    (folder / "m42.tif").write_bytes(b"keep me")
    url = f"/api/admin/database/{action}"
    body = {"path": str(folder), "name": "Shared", "confirmed": False}

    refused = await client.post(url, json=body)
    assert refused.status_code == 409
    assert refused.json()["detail"] == {"code": "folder_not_empty"}
    assert [f.name for f in folder.iterdir()] == ["m42.tif"]
    known = (await client.get("/api/admin/status")).json()["known_databases"]
    assert str(folder) not in [db["path"] for db in known]

    assert (await client.post(url, json=body | {"confirmed": True})).status_code == 200
    assert (folder / "nightcrate.db").is_file()
    assert (folder / "m42.tif").read_bytes() == b"keep me"


@pytest.mark.anyio
@pytest.mark.parametrize("content", [None, ".DS_Store", "Thumbs.db"])
async def test_workspace_in_an_empty_folder_does_not_ask(client, tmp_path, content):
    folder = tmp_path / "Empty"
    if content:
        folder.mkdir()
        (folder / content).write_bytes(b"")
    body = {"path": str(folder), "name": "New", "confirmed": False}
    assert (await client.post("/api/admin/database/setup", json=body)).status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", ["setup", "create"])
async def test_a_folder_named_like_a_system_file_still_asks(client, tmp_path, endpoint):
    folder = tmp_path / "Pictures"
    (folder / "Thumbs.db").mkdir(parents=True)
    (folder / "Thumbs.db" / "M42.fit").write_bytes(b"image")
    # No "confirmed" at all must also count as not yet agreed.
    body = {"path": str(folder), "name": "Pictures"}
    refused = await client.post(f"/api/admin/database/{endpoint}", json=body)
    assert refused.status_code == 409
    assert refused.json()["detail"] == {"code": "folder_not_empty"}
    assert not (folder / "nightcrate.db").exists()
