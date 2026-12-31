"""Permanent deletion without rendering any images."""

import pytest
from httpx import ASGITransport, AsyncClient

from nightcrate.api import projects
from nightcrate.main import app


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_leftover_path_reported(tmp_path, monkeypatch, anyio_backend):
    monkeypatch.setattr(projects, "_projects_root", lambda: tmp_path)

    def locked(path):
        raise PermissionError("locked")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        pid = (await client.post("/api/projects", json={"name": "Stuck"})).json()["id"]
        folder = tmp_path / str(pid)
        folder.mkdir()
        (folder / "original.fits").touch()
        with monkeypatch.context() as patch:
            patch.setattr(projects.shutil, "rmtree", locked)
            response = await client.delete(f"/api/projects/{pid}/permanent")
        assert response.status_code == 200
        leftover = next(tmp_path.glob(f".deleted-{pid}-*"))
        assert response.json() == {"leftover_path": str(leftover)}
        assert (leftover / "original.fits").exists()
        assert (await client.get(f"/api/projects/{pid}")).status_code == 404


async def test_cancelled_deletion_never_restores_a_deleted_projects_files(tmp_path, monkeypatch):
    """The commit runs on its own thread, so it lands even if the request is cancelled."""
    import asyncio

    import aiosqlite

    from nightcrate.api import projects as api
    from nightcrate.db.session import get_db

    async with get_db() as conn:
        cursor = await conn.execute("INSERT INTO project (name) VALUES ('Cancelled')")
        project_id = cursor.lastrowid
        await conn.commit()
    folder = api._permanent_dir(project_id)
    folder.mkdir(parents=True)
    (folder / "thumb.jpg").write_bytes(b"x")

    committing = asyncio.Event()
    real_commit = aiosqlite.Connection.commit

    async def slow_commit(self):
        committing.set()
        await asyncio.sleep(0.05)
        await real_commit(self)

    with monkeypatch.context() as patch:
        patch.setattr(aiosqlite.Connection, "commit", slow_commit)
        task = asyncio.create_task(api.permanently_delete_project(project_id))
        await committing.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async with get_db() as conn:
        cursor = await conn.execute("SELECT 1 FROM project WHERE id = ?", (project_id,))
        assert await cursor.fetchone() is None
    assert not folder.exists()
    assert not list(folder.parent.glob(".deleted-*"))
