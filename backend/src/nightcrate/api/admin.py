"""Admin API endpoints — database management, status, and app info."""

import asyncio
import dataclasses
import importlib.resources
import logging
import sqlite3
import sys
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from nightcrate.api.app_activity import (
    RunningActivity,
    _resolve_activity,
    admit_work,
    running_kinds,
)
from nightcrate.api.catalog_choice_models import OptionalCatalogStatus, RemovalPreview
from nightcrate.core import app_config, runtime
from nightcrate.core.app_config import (
    DatabaseEntry,
    load_config,
    save_config,
    workspace_db_path,
)
from nightcrate.core.compute import set_gpu_enabled
from nightcrate.core.config import get_settings
from nightcrate.db.session import (
    active_db_path_or_none,
    adopt_workspace,
    get_db_path,
    pin_workspace,
    workspace_identity_for,
    workspace_in_use,
    workspace_problem,
)
from nightcrate.db.workspace_upgrade import (
    WorkspaceRefused,
    initialize_workspace,
)
from nightcrate.seed_loader import load_all
from nightcrate.services import catalog_progress, raw_support

router = APIRouter(prefix="/api/admin", tags=["Administration"])
logger = logging.getLogger("nightcrate.api.admin")

_CATALOG_DATABASE_CONFLICT = "a catalog update"
_DATABASE_CHANGE_LOCK = asyncio.Lock()


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class CreateDatabaseRequest(BaseModel):
    path: str
    name: str
    # A folder that already holds files needs an explicit yes.
    confirmed: bool = False


class ActivateDatabaseRequest(BaseModel):
    path: str


class RemoveDatabaseRequest(BaseModel):
    path: str


class WorkspaceProblemResponse(BaseModel):
    kind: Literal["newer", "unreadable", "backup_failed", "upgrade_failed", "restore_failed"]
    workspace_path: str
    workspace_name: str
    last_opened_by: str | None
    error: str | None
    backup_path: str | None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _clear_planner_visibility_cache() -> None:
    """Discard database-specific planner snapshots after catalog or DB changes."""
    from nightcrate.services import planner_visibility

    planner_visibility.default_cache.clear()


async def _guard_database_change() -> None:
    """Admit one database change without yielding on the passing path."""
    running = running_kinds()
    extra: RunningActivity | None = None
    if runtime.admitted_work > 1:
        extra = RunningActivity(kind="other", label="another task that has just started")
    elif _DATABASE_CHANGE_LOCK.locked():
        extra = RunningActivity(kind="workspace_change", label="another workspace change")
    if running or extra is not None:
        resolved = await _resolve_activity(running)
        for item in resolved:
            if item.kind == "scan":
                item.label = f"a scan in “{item.label}”" if item.label else "a scan"
            elif item.kind == "frame_analysis":
                item.label = "frame analysis"
            elif item.kind == "plate_solve":
                item.label = "a plate solve"
            elif item.kind == "catalog":
                item.label = _CATALOG_DATABASE_CONFLICT
            elif item.kind == "star_catalog":
                item.label = "star-catalog work"
        if extra is not None:
            resolved.append(extra)
        raise HTTPException(
            status_code=409,
            detail={
                "code": "work_running",
                "running": [item.model_dump() for item in resolved],
            },
        )
    await _DATABASE_CHANGE_LOCK.acquire()


def _db_size(workspace_path: str) -> int | None:
    """Return database file size in bytes, or None if not found."""
    db = workspace_db_path(Path(workspace_path))
    if db.is_file():
        return db.stat().st_size
    return None


def _initialize_database(db_path: Path, name: str | None = None) -> None:
    """Run migrations, the equipment seed loader, and the DSO catalog
    loader on a database.

    The catalog loader is a no-op when the user's
    ``APP_DIR/catalogs/`` tree is empty — no files, nothing to load,
    no error. When catalog files DO exist locally (a common case
    after the user creates a second database on a machine that
    already fetched OpenNGC / Sharpless / Barnard / 50 MGC for a
    prior database) the new DB gets populated automatically, no
    manual "Reload from local cache" click required.
    """
    result = initialize_workspace(
        db_path.parent,
        name or db_path.parent.name,
        runtime.app_version(),
        on_step=lambda step: runtime.report_step(step, name or db_path.parent.name),
    )
    runtime.last_activation_backup = result.backup_path
    _clear_planner_visibility_cache()


def _refused_response(exc: WorkspaceRefused) -> HTTPException:
    problem = WorkspaceProblemResponse(**dataclasses.asdict(exc.problem))
    return HTTPException(status_code=409, detail={"problem": problem.model_dump()})


# Same tuple-constant pattern used in main.py's lifespan hook — sidesteps
# the py314 ruff-format bug on multi-exception ``except`` clauses.
_REHYDRATE_ERRS: tuple[type[BaseException], ...] = (OSError, RuntimeError)


async def _rehydrate_caches_for_active_db() -> dict[str, int]:
    """Re-index on-disk thumbnail + sky-tile files into the active DB.

    Thumbnail and sky-tile JPEGs on disk are keyed on stable sky-
    coordinate / HEALPix-region identity (not on the SQLite AUTO
    INCREMENT ``dso_id``), so a DB wipe or hot-swap leaves the files
    intact — we just need to rebuild the DB index from them. The
    FastAPI lifespan startup hook does this on process boot; this
    helper does it on admin DB-activate AND on explicit user-driven
    reindex requests so a hot-swapped DB gets the same treatment
    without restarting the backend.

    Returns per-cache counts: ``rehydrated`` (rows newly inserted this
    run), ``orphans_removed`` (on-disk files swept), and ``indexed``
    (total rows in the cache index after rehydrate — what the UI
    surfaces as the user-facing "X tiles indexed" count).
    """
    import aiosqlite

    from nightcrate.db.session import get_db

    thumbs_rehydrated = thumbs_orphans = thumbs_total = 0
    try:
        from nightcrate.services.thumbnails import reconcile as reconcile_thumbnails

        async with get_db() as conn:
            conn.row_factory = aiosqlite.Row
            result = await reconcile_thumbnails(conn)
            thumbs_rehydrated = result.rehydrated
            thumbs_orphans = result.orphans_removed
            cur = await conn.execute("SELECT COUNT(*) AS n FROM thumbnail_cache")
            row = await cur.fetchone()
            thumbs_total = int(row["n"]) if row else 0
    except _REHYDRATE_ERRS:
        # Non-fatal — first tile request would just go out to CDS instead
        # of reusing the on-disk cache.
        pass

    tiles_rehydrated = tiles_orphans = tiles_total = 0
    try:
        from nightcrate.services.sky_tile_cache import reconcile as reconcile_sky_tiles

        async with get_db() as conn:
            conn.row_factory = aiosqlite.Row
            result = await reconcile_sky_tiles(conn)
            tiles_rehydrated = result.rehydrated
            tiles_orphans = result.orphans_removed
            cur = await conn.execute("SELECT COUNT(*) AS n FROM sky_tile_cache")
            row = await cur.fetchone()
            tiles_total = int(row["n"]) if row else 0
    except _REHYDRATE_ERRS:
        pass

    return {
        "thumbnails_rehydrated": thumbs_rehydrated,
        "thumbnails_orphans_removed": thumbs_orphans,
        "thumbnails_indexed": thumbs_total,
        "sky_tiles_rehydrated": tiles_rehydrated,
        "sky_tiles_orphans_removed": tiles_orphans,
        "sky_tiles_indexed": tiles_total,
    }


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/info")
async def admin_info() -> dict:
    """Return read-only application info."""
    from nightcrate.core.app_config import get_projects_root

    db_path = active_db_path_or_none()
    workspace = db_path.parent if db_path is not None else None
    projects_root = get_projects_root()
    return {
        "config_file": str(app_config.CONFIG_PATH),
        "app_data_dir": str(app_config.APP_DIR),
        "backend_root": str(Path(__file__).resolve().parents[1]),
        "seed_data_dir": str(importlib.resources.files("nightcrate") / "data" / "seed"),
        "workspace_dir": str(workspace) if workspace else None,
        "projects_dir": str(projects_root) if projects_root else None,
        "python_version": sys.version.split()[0],
        "log_dir": str(runtime.log_dir) if runtime.log_dir is not None else None,
        "licences_dir": (
            str(Path(sys.executable).resolve().parent / "licences")
            if getattr(sys, "frozen", False)
            and (Path(sys.executable).resolve().parent / "licences").is_dir()
            else None
        ),
    }


@router.post("/raw-check")
async def raw_check() -> dict[str, str]:
    """Exercise installed camera-raw libraries without touching user files."""
    reason = await asyncio.to_thread(raw_support.self_check)
    return {"raw_files": reason or "available"}


@router.get("/status")
async def admin_status() -> dict:
    """Return database configuration status."""
    config = load_config()

    active_db_info = None
    if config.active_db is not None:
        size = _db_size(config.active_db)
        available = size is not None
        active_db_info = {
            "path": config.active_db,
            "name": config.databases.get(config.active_db, DatabaseEntry(name="")).name,
            "available": available,
            "size_bytes": size,
        }

    known_databases = []
    for path, entry in config.databases.items():
        size = _db_size(path)
        known_databases.append(
            {
                "path": path,
                "name": entry.name,
                "available": size is not None,
                "size_bytes": size,
            }
        )

    return {
        "db_configured": (
            config.db_configured
            and active_db_path_or_none() is not None
            and workspace_problem() is None
        ),
        "active_db": active_db_info,
        "known_databases": known_databases,
    }


# Files the operating system leaves in a folder the user would call empty.
_FOLDER_CLUTTER = {".ds_store", ".localized", "thumbs.db", "desktop.ini"}


def _confirm_filled_folder(folder: Path, confirmed: bool) -> None:
    """Deleting a workspace deletes its whole folder, so ask before sharing one."""
    if confirmed or not folder.is_dir():
        return
    if any(
        item.name.lower() not in _FOLDER_CLUTTER or item.is_symlink() or not item.is_file()
        for item in folder.iterdir()
    ):
        raise HTTPException(status_code=409, detail={"code": "folder_not_empty"})


@router.post("/database/create", dependencies=[Depends(admit_work)])
async def create_database(req: CreateDatabaseRequest) -> dict:
    """Create a new workspace folder with a database inside it."""
    guarded = False
    try:
        await _guard_database_change()
        guarded = True
        ws = Path(req.path)
        db_path = workspace_db_path(ws)

        if db_path.exists():
            raise HTTPException(status_code=400, detail=f"Workspace already exists: {req.path}")
        _confirm_filled_folder(ws, req.confirmed)

        ws.mkdir(parents=True, exist_ok=True)
        try:
            _initialize_database(db_path, req.name)
        except WorkspaceRefused as exc:
            raise _refused_response(exc) from exc

        config = load_config()
        config.databases[req.path] = DatabaseEntry(name=req.name)
        save_config(config)

        return {
            "path": req.path,
            "name": req.name,
            "size_bytes": _db_size(req.path),
            "available": True,
        }
    finally:
        if guarded:
            _DATABASE_CHANGE_LOCK.release()


@router.post("/database/add", dependencies=[Depends(admit_work)])
async def add_existing_database(req: CreateDatabaseRequest) -> dict:
    """Register an existing workspace folder in the config."""
    guarded = False
    try:
        await _guard_database_change()
        guarded = True
        ws = Path(req.path)
        db_path = workspace_db_path(ws)

        if not db_path.is_file():
            raise HTTPException(
                status_code=400,
                detail=f"No nightcrate.db found in: {req.path}",
            )

        config = load_config()
        if req.path in config.databases:
            raise HTTPException(status_code=409, detail=f"Workspace already registered: {req.path}")

        config.databases[req.path] = DatabaseEntry(name=req.name)
        save_config(config)

        return {
            "path": req.path,
            "name": req.name,
            "size_bytes": _db_size(req.path),
            "available": True,
        }
    finally:
        if guarded:
            _DATABASE_CHANGE_LOCK.release()


@router.post("/database/activate", dependencies=[Depends(admit_work)])
async def activate_database(req: ActivateDatabaseRequest) -> dict:
    """Activate a known workspace, running migrations and seed loader first."""
    guarded = False
    try:
        await _guard_database_change()
        guarded = True
        config = load_config()

        if req.path not in config.databases:
            raise HTTPException(status_code=400, detail=f"Path not in known workspaces: {req.path}")

        db_path = workspace_db_path(Path(req.path))
        if not db_path.is_file():
            raise HTTPException(
                status_code=400, detail=f"Database not found in workspace: {req.path}"
            )

        entry = config.databases[req.path]
        try:
            _initialize_database(db_path, entry.name)
        except WorkspaceRefused as exc:
            raise _refused_response(exc) from exc

        config.active_db = req.path
        save_config(config)
        adopt_workspace(db_path)
        pin_workspace()
        _clear_planner_visibility_cache()
        set_gpu_enabled((await get_settings()).gpu_acceleration)
        await _rehydrate_caches_for_active_db()

        return {
            "path": req.path,
            "name": entry.name,
            "available": True,
            "size_bytes": _db_size(req.path),
        }
    finally:
        if guarded:
            _DATABASE_CHANGE_LOCK.release()


@router.post("/database/setup", dependencies=[Depends(admit_work)])
async def setup_database(req: CreateDatabaseRequest) -> dict:
    """First-run setup: create workspace, migrate, seed, and activate.

    Returns 409 if a database is already configured.
    """
    guarded = False
    try:
        await _guard_database_change()
        guarded = True
        config = load_config()
        if config.db_configured and workspace_problem() is None:
            raise HTTPException(
                status_code=409, detail="A database is already configured. Use activate instead."
            )

        ws = Path(req.path)
        db_path = workspace_db_path(ws)

        if db_path.exists():
            raise HTTPException(status_code=400, detail=f"Workspace already exists: {req.path}")
        _confirm_filled_folder(ws, req.confirmed)

        ws.mkdir(parents=True, exist_ok=True)
        try:
            _initialize_database(db_path, req.name)
        except WorkspaceRefused as exc:
            raise _refused_response(exc) from exc

        config = load_config()
        config.databases[req.path] = DatabaseEntry(name=req.name)
        config.active_db = req.path
        save_config(config)
        adopt_workspace(db_path)
        pin_workspace()
        _clear_planner_visibility_cache()
        set_gpu_enabled((await get_settings()).gpu_acceleration)
        await _rehydrate_caches_for_active_db()

        return {
            "path": req.path,
            "name": req.name,
            "size_bytes": _db_size(req.path),
            "available": True,
        }
    finally:
        if guarded:
            _DATABASE_CHANGE_LOCK.release()


def _folder_holds(folder: Path, path: Path) -> bool:
    """Whether ``path`` is ``folder`` or lies anywhere inside it.

    Compares folders on disk as well as spellings: drives that ignore case
    (macOS and Windows by default) treat ``/Users/x`` and ``/users/x`` as one
    folder, which a text comparison misses.
    """
    folder = folder.resolve()
    path = path.resolve()
    if path.is_relative_to(folder):
        return True
    if not folder.exists():
        return False
    for ancestor in (path, *path.parents):
        try:
            if ancestor.exists() and ancestor.samefile(folder):
                return True
        except OSError:
            continue
    return False


@router.delete("/database", dependencies=[Depends(admit_work)])
async def remove_database(
    req: RemoveDatabaseRequest,
    delete_file: bool = Query(False, description="Also delete the workspace folder from disk"),
) -> dict:
    """Remove a workspace from the known list, optionally deleting the folder."""
    import shutil

    guarded = False
    try:
        if delete_file:
            await _guard_database_change()
            guarded = True

        config = load_config()

        if config.active_db == req.path:
            raise HTTPException(
                status_code=400,
                detail="Cannot remove the active workspace. Activate another first.",
            )

        if req.path not in config.databases:
            raise HTTPException(status_code=400, detail=f"Path not in known workspaces: {req.path}")

        if delete_file:
            # Deleting the folder deletes everything in it, so it must not hold
            # another known workspace, least of all the active one.
            folder = Path(req.path)
            workspaces = {path: entry.name for path, entry in config.databases.items()}
            if config.active_db is not None:
                workspaces.setdefault(config.active_db, "")
            for other, name in workspaces.items():
                if other != req.path and _folder_holds(folder, Path(other)):
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"This folder also holds the workspace \u201c{name or other}\u201d"
                            f" ({other}). Remove that workspace first, or remove this one"
                            " without deleting its folder."
                        ),
                    )

            identity = workspace_identity_for(workspace_db_path(folder))
            if workspace_in_use(identity):
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "work_running",
                        "running": [{"kind": "other", "label": "work in that workspace"}],
                    },
                )

        if delete_file:
            ws = Path(req.path)
            if ws.is_dir():
                try:
                    shutil.rmtree(ws)
                except OSError as exc:
                    logger.warning("[workspace] couldn't delete folder %s: %s", ws, exc)
                    raise HTTPException(
                        status_code=409,
                        detail=f"NightCrate couldn't delete the workspace folder: {exc}",
                    ) from exc

        del config.databases[req.path]
        save_config(config)

        return {"ok": True}
    finally:
        if guarded:
            _DATABASE_CHANGE_LOCK.release()


class CreateFolderRequest(BaseModel):
    path: str


@router.post("/mkdir")
async def create_folder(req: CreateFolderRequest) -> dict:
    """Create a new directory at the given path."""
    target = Path(req.path)
    if target.exists():
        raise HTTPException(status_code=409, detail=f"Already exists: {req.path}")
    try:
        target.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"path": str(target.resolve())}


@router.post("/reseed", dependencies=[Depends(admit_work)])
async def reseed_equipment() -> dict:
    """Re-run the seed loader on the active database.

    Inserts new seed rows, updates unchanged seed rows with new CSV data,
    and skips user-modified rows. Returns a summary of what changed.
    """
    if not load_config().db_configured or active_db_path_or_none() is None:
        raise HTTPException(status_code=400, detail="No database is configured")

    db_path = get_db_path()
    csv_root = importlib.resources.files("nightcrate") / "data" / "seed"

    sync_conn = sqlite3.connect(str(db_path))
    try:
        sync_conn.row_factory = sqlite3.Row
        sync_conn.execute("PRAGMA foreign_keys = ON")
        report = load_all(sync_conn, csv_root, "update")
        sync_conn.commit()
    finally:
        sync_conn.close()

    # Build summary
    summary = {
        "mode": report.mode,
        "ok": report.ok,
        "tables": {},
    }
    total_inserted = 0
    total_updated = 0
    total_unchanged = 0
    total_rehashed = 0
    total_skipped = 0
    for table_name, tr in report.per_table.items():
        total_inserted += tr.inserted
        total_updated += tr.updated
        total_unchanged += tr.unchanged
        total_rehashed += tr.rehashed
        total_skipped += len(tr.skipped_user_modified)
        if tr.inserted or tr.updated or tr.rehashed or tr.skipped_user_modified or tr.orphaned:
            summary["tables"][table_name] = {
                "inserted": tr.inserted,
                "updated": tr.updated,
                "unchanged": tr.unchanged,
                "rehashed": tr.rehashed,
                "skipped_user_modified": tr.skipped_user_modified,
                "orphaned": tr.orphaned,
            }
    summary["total_inserted"] = total_inserted
    summary["total_updated"] = total_updated
    summary["total_unchanged"] = total_unchanged
    summary["total_rehashed"] = total_rehashed
    summary["total_skipped"] = total_skipped

    return summary


def _summary_to_dict(summary) -> dict:
    return {
        "total_dsos": summary.total_dsos,
        "total_designations": summary.total_designations,
        "per_source": [
            {
                "source_id": r.source_id,
                "status": r.status,
                "dso_count": r.dso_count,
                "designation_count": r.designation_count,
                "unresolved_duplicates": r.unresolved_duplicates,
                "error": r.error,
            }
            for r in summary.results
        ],
    }


def _run_loader(force: bool):
    """Shared helper: open a sync sqlite3 connection against the active DB
    and run the catalog loader against the user-writable catalogs dir.
    """
    from nightcrate.catalog_loader import load_catalogs
    from nightcrate.catalog_loader.registry import user_catalogs_root

    if not load_config().db_configured or active_db_path_or_none() is None:
        raise HTTPException(status_code=400, detail="No database is configured")

    db_path = get_db_path()
    sync_conn = sqlite3.connect(str(db_path))
    try:
        sync_conn.execute("PRAGMA foreign_keys = ON")
        return load_catalogs(sync_conn, user_catalogs_root(), force=force)
    finally:
        sync_conn.close()
        _clear_planner_visibility_cache()


def _start_catalog_action(action: str, *, source: str | None = None) -> str:
    try:
        return catalog_progress.start(action, source=source)
    except catalog_progress.CatalogOperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _require_configured_database() -> None:
    if not load_config().db_configured or active_db_path_or_none() is None:
        raise HTTPException(status_code=400, detail="No database is configured")


_CATALOG_SOURCE_NAMES = {
    "openngc": "OpenNGC",
    "openngc_addendum": "OpenNGC addendum",
    "github_50mgc": "50 MGC",
    "wikidata_external_refs": "Wikidata",
    "nightcrate_augment": "NightCrate object data",
    "nightcrate_sharpless_crossref": "NightCrate Sharpless cross-references",
    "nightcrate_barnard_crossref": "NightCrate Barnard cross-references",
    "nightcrate_external_refs": "NightCrate external references",
}


def _catalog_source_name(source_id: str) -> str:
    from nightcrate.catalog_loader.registry import catalogs_for_source

    catalogs = catalogs_for_source(source_id)
    if catalogs:
        return catalogs[0].display_name
    return _CATALOG_SOURCE_NAMES.get(source_id, source_id.replace("_", " ").title())


def _catalog_result_detail(result) -> str:
    source_name = _catalog_source_name(result.source_id)
    if result.status == "missing":
        return f"{source_name}: not downloaded yet"
    if result.error:
        return f"{source_name}: {result.error}"
    return f"{source_name}: {result.status}"


class _CatalogAction:
    """Endpoint-owned reservation whose terminal state is always retained."""

    def __init__(self, action: str, *, source: str | None = None, reload: bool = False) -> None:
        self.operation_id = _start_catalog_action(action, source=source)
        self.progress = catalog_progress.callback(self.operation_id)
        self.outcome: catalog_progress.CatalogOutcome = "failed"
        self.message = "Catalog reload failed." if reload else "Download failed. See details below."
        self.detail: str | None = None
        self.reload = reload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, _traceback) -> bool:
        if exc is not None and self.detail is None:
            self.detail = (
                "Request cancelled." if isinstance(exc, asyncio.CancelledError) else str(exc)
            )
            if not self.detail:
                self.detail = type(exc).__name__
        catalog_progress.finish(
            self.operation_id,
            outcome=self.outcome,
            message=self.message,
            detail=self.detail,
        )
        return False

    def loading(self) -> None:
        self.progress(
            catalog_progress.ProgressUpdate("loading", "Updating catalogs in the database…")
        )
        if not self.reload:
            self.message = "Download saved; database update failed."

    def complete(
        self,
        summary,
        target_ids: set[str],
        display_name: str,
        *,
        success_message: str | None = None,
        allow_skipped: bool = False,
    ) -> None:
        results = [result for result in summary.results if result.source_id in target_ids]
        failures = [result for result in results if result.status == "failed"]
        warnings = [
            result
            for result in results
            if (not self.reload and result.status == "missing")
            or (result.status == "skipped" and result.error)
        ]
        expected_statuses = {"loaded", "unchanged", "failed", "missing"}
        if allow_skipped:
            expected_statuses.add("skipped")
        unexpected = [
            result
            for result in results
            if result.status not in expected_statuses and result not in warnings
        ]
        if failures:
            self.outcome = "failed"
            self.message = (
                "Catalog reload failed."
                if self.reload
                else "Download saved; database update failed."
            )
            issues = [*failures, *warnings, *unexpected]
            details = [_catalog_result_detail(result) for result in issues]
            missing_results = target_ids - {result.source_id for result in results}
            details.extend(
                f"No loader result for {_catalog_source_name(source_id)}"
                for source_id in sorted(missing_results)
            )
            self.detail = "; ".join(details)
        elif warnings or unexpected or len(results) != len(target_ids):
            self.outcome = "warning"
            self.message = (
                "Reload finished with warnings."
                if self.reload
                else "Update finished with warnings. See details below."
            )
            issues = [*warnings, *unexpected]
            details = [_catalog_result_detail(result) for result in issues]
            missing_results = target_ids - {result.source_id for result in results}
            details.extend(
                f"No loader result for {_catalog_source_name(source_id)}"
                for source_id in sorted(missing_results)
            )
            self.detail = "; ".join(details)
        else:
            self.outcome = "success"
            self.message = (
                "Cached catalogs reloaded."
                if self.reload
                else success_message or f"{display_name} loaded."
            )
            self.detail = None


@router.get("/catalogs/fetch-status")
async def catalog_fetch_status() -> dict | None:
    """Return process-local catalog progress without opening the database."""
    return catalog_progress.snapshot()


@router.post("/catalogs/reload", dependencies=[Depends(admit_work)])
async def reload_catalogs(force: bool = Query(True)) -> dict:
    """Re-parse the local catalog cache without re-downloading.

    For when the user wants the loader to re-read already-downloaded files
    (e.g., after a schema tweak). Does NOT reach out to GitHub; use
    ``POST /catalogs/fetch-from-github`` for that.
    """
    _require_configured_database()
    with _CatalogAction("reload_all", reload=True) as action:
        action.progress(catalog_progress.ProgressUpdate("reloading", "Reloading cached catalogs…"))
        summary = _run_loader(force=force)
        action.complete(
            summary,
            {result.source_id for result in summary.results},
            "Cached catalogs",
            allow_skipped=True,
        )
        return _summary_to_dict(summary)


@router.get("/catalogs/remote-version")
async def remote_catalog_version() -> dict:
    """Return the latest OpenNGC release tag available on GitHub alongside
    the locally-installed version (if any) for comparison.
    """
    from nightcrate.catalog_loader import remote
    from nightcrate.catalog_loader.registry import read_installed_version, user_catalogs_root

    installed = read_installed_version(user_catalogs_root())
    try:
        release = await remote.fetch_latest_release()
    except Exception as exc:  # noqa: BLE001 — surface as 502 with a clear reason
        raise HTTPException(
            status_code=502,
            detail=f"Could not reach GitHub: {exc}",
        ) from exc

    return {
        "latest_tag": release.tag_name,
        "latest_published_at": release.published_at,
        "release_url": release.release_url,
        "installed_version": installed,
        "has_update": installed is not None and installed != release.tag_name,
    }


@router.post("/catalogs/fetch-from-github", dependencies=[Depends(admit_work)])
async def fetch_catalogs_from_github() -> dict:
    """Download the latest OpenNGC release from GitHub into the user's
    catalogs dir and then run the loader. Returns the load summary plus
    the fetched release tag.
    """
    from nightcrate.catalog_loader import remote
    from nightcrate.catalog_loader.registry import user_catalogs_root

    _require_configured_database()
    with _CatalogAction("fetch_openngc", source="openngc") as action:
        try:
            release = await remote.fetch_latest_release(action.progress)
            await remote.download_openngc(
                release,
                user_catalogs_root(),
                action.progress,
            )
        except Exception as exc:  # noqa: BLE001 — surface as 502 with a clear reason
            action.detail = str(exc)
            raise HTTPException(
                status_code=502,
                detail=f"Failed to download catalog from GitHub: {exc}",
            ) from exc

        action.loading()
        summary = _run_loader(force=False)
        action.complete(summary, {"openngc", "openngc_addendum"}, "OpenNGC")
        return {
            "fetched_version": release.tag_name,
            **_summary_to_dict(summary),
        }


# ---------------------------------------------------------------------------
# Optional object catalogs
# ---------------------------------------------------------------------------


def _require_optional_catalog(catalog_id: str):
    from nightcrate.catalog_loader.registry import optional_catalog

    catalog = optional_catalog(catalog_id)
    if catalog is None:
        raise HTTPException(status_code=404, detail=f"Unknown optional catalog: {catalog_id}")
    return catalog


def _catalog_applied_states(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        str(row[0]): str(row[1])
        for row in conn.execute("SELECT catalog_id, state FROM dso_catalog_applied").fetchall()
    }


@router.get(
    "/catalogs/optional",
    response_model=list[OptionalCatalogStatus],
)
async def optional_catalogs() -> list[OptionalCatalogStatus]:
    """List optional object catalogs in their stable registry order."""
    from nightcrate.catalog_loader.catalog_choice import effective_state, read_choice
    from nightcrate.catalog_loader.registry import (
        OPTIONAL_CATALOGS,
        optional_catalog_install,
        user_catalogs_root,
    )

    _require_configured_database()
    catalogs_root = user_catalogs_root()
    choice = read_choice(catalogs_root)
    with sqlite3.connect(str(get_db_path())) as conn:
        applied = _catalog_applied_states(conn)
        object_counts = {
            str(row[0]): int(row[1])
            for row in conn.execute(
                """
                SELECT e.catalog_id, COUNT(DISTINCT e.dso_id)
                FROM dso_source_entry e
                JOIN dso d ON d.id = e.dso_id
                WHERE d.active = 1
                GROUP BY e.catalog_id
                """
            ).fetchall()
        }
        statuses: list[OptionalCatalogStatus] = []
        for catalog in OPTIONAL_CATALOGS:
            installed, version = optional_catalog_install(catalog, catalogs_root)
            state = effective_state(choice, catalog, applied.get(catalog.catalog_id))
            explicitly_chosen = choice is not None and catalog.catalog_id in choice.chosen
            explicitly_removed = choice is not None and catalog.catalog_id in choice.removed
            if (
                state == "on"
                and catalog.legacy_default
                and not explicitly_chosen
                and not explicitly_removed
                and catalog.catalog_id not in applied
                and not installed
            ):
                state = "off"
            statuses.append(
                OptionalCatalogStatus(
                    catalog_id=catalog.catalog_id,
                    display_name=catalog.display_name,
                    credit=catalog.credit,
                    kind=catalog.kind,
                    state=state,
                    installed=installed,
                    version=version,
                    object_count=object_counts.get(catalog.catalog_id, 0),
                )
            )
    return statuses


def _preview_catalog_removal(catalog_id: str) -> RemovalPreview:
    from nightcrate.catalog_loader.loader import prepare_removal_step
    from nightcrate.catalog_loader.reconcile import apply_object_set
    from nightcrate.catalog_loader.registry import user_catalogs_root

    with sqlite3.connect(str(get_db_path())) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        plan = prepare_removal_step(conn, user_catalogs_root(), catalog_id)
        if plan.deferred_reason is not None or plan.preparation_error is not None:
            return RemovalPreview(
                objects_removed=0,
                objects_kept=0,
                blocked_reason=plan.deferred_reason or plan.preparation_error,
            )
        if not plan.run or plan.object_set is None:
            return RemovalPreview(objects_removed=0, objects_kept=0, blocked_reason=None)
        removed_catalogs = frozenset(
            item for item, state in plan.effective.items() if state == "removed"
        )
        report = apply_object_set(
            conn,
            plan.object_set,
            (),
            removed_catalogs=removed_catalogs,
            dry_run=True,
        )
        return RemovalPreview(
            objects_removed=report.deleted,
            objects_kept=report.kept_linked,
            blocked_reason=None,
        )


@router.get(
    "/catalogs/optional/{catalog_id}/removal-preview",
    response_model=RemovalPreview,
)
async def optional_catalog_removal_preview(catalog_id: str) -> RemovalPreview:
    _require_optional_catalog(catalog_id)
    _require_configured_database()
    current = catalog_progress.snapshot()
    if current is not None and current["outcome"] is None:
        raise HTTPException(status_code=409, detail="Another catalog update is running.")
    return _preview_catalog_removal(catalog_id)


@router.post("/catalogs/optional/{catalog_id}/add", dependencies=[Depends(admit_work)])
async def add_optional_catalog(catalog_id: str) -> dict:
    """Download (when needed), select, and load one optional catalog."""
    from nightcrate.catalog_loader.catalog_choice import read_choice, with_added, write_choice
    from nightcrate.catalog_loader.registry import user_catalogs_root
    from nightcrate.catalog_loader.vizier import NoVizierSource, fetch_vizier_tables

    catalog = _require_optional_catalog(catalog_id)
    _require_configured_database()
    catalogs_root = user_catalogs_root()
    with _CatalogAction("add_catalog", source=catalog_id) as action:
        results = []
        if catalog.kind == "vizier":
            try:
                results = await fetch_vizier_tables(
                    catalog.fetch_specs,
                    catalogs_root,
                    action.progress,
                    catalog_id=catalog_id,
                )
            except NoVizierSource as exc:
                logger.warning("[catalogs] %s", exc)
                if exc.part_count > 1 and exc.table_display_name is not None:
                    summary = exc.summary[:1].upper() + exc.summary[1:]
                    detail = (
                        f"Couldn't download {catalog.display_name}: part {exc.part_index} "
                        f"of {exc.part_count}, {exc.table_display_name}. {summary}."
                    )
                else:
                    detail = f"Couldn't download {catalog.display_name}: {exc.summary}."
                action.detail = detail
                action.message = "Download failed: no mirror had a usable copy."
                raise HTTPException(status_code=502, detail=detail) from exc
            except Exception as exc:  # noqa: BLE001 — translate fetch/publication failures
                action.detail = str(exc)
                raise HTTPException(
                    status_code=502,
                    detail=f"Failed to download {catalog.display_name} from VizieR: {exc}",
                ) from exc
        try:
            write_choice(catalogs_root, with_added(read_choice(catalogs_root), catalog_id))
        except Exception as exc:  # noqa: BLE001 — router owns the 500 boundary
            logger.exception("[catalogs] failed to save optional catalog choice")
            action.detail = str(exc)
            raise HTTPException(
                status_code=500, detail="Could not save the catalog choice."
            ) from exc

        action.loading()
        summary = _run_loader(force=False)
        action.complete(summary, set(catalog.source_ids), catalog.display_name)
        return {
            "fetched_at": results[-1].fetched_at if results else None,
            "size_bytes": sum(result.size_bytes for result in results),
            **_summary_to_dict(summary),
        }


@router.post("/catalogs/optional/{catalog_id}/remove", dependencies=[Depends(admit_work)])
async def remove_optional_catalog(catalog_id: str) -> dict:
    """Remove one optional catalog while preserving user-linked objects."""
    from nightcrate.catalog_loader.catalog_choice import (
        effective_state,
        read_choice,
        with_removed,
        write_choice,
    )
    from nightcrate.catalog_loader.registry import (
        OPTIONAL_CATALOGS,
        user_catalogs_root,
    )
    from nightcrate.catalog_loader.vizier import remove_vizier_files

    catalog = _require_optional_catalog(catalog_id)
    _require_configured_database()
    catalogs_root = user_catalogs_root()
    with _CatalogAction("remove_catalog", source=catalog_id) as action:
        from nightcrate.catalog_loader.loader import prepare_removal_step

        with sqlite3.connect(str(get_db_path())) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            plan = prepare_removal_step(conn, catalogs_root, catalog_id)
        blocked_reason = plan.deferred_reason or plan.preparation_error
        if blocked_reason is not None:
            action.detail = blocked_reason
            action.message = "Catalog removal is blocked."
            raise HTTPException(status_code=409, detail=blocked_reason)

        choice = with_removed(read_choice(catalogs_root), catalog_id)
        try:
            write_choice(catalogs_root, choice)
            if catalog.kind == "vizier":
                with sqlite3.connect(str(get_db_path())) as conn:
                    applied = _catalog_applied_states(conn)
                shared_files: set[str] = set()
                own_files = {spec.output_filename for spec in catalog.fetch_specs}
                for other in OPTIONAL_CATALOGS:
                    if other.catalog_id == catalog_id:
                        continue
                    if effective_state(choice, other, applied.get(other.catalog_id)) != "on":
                        continue
                    shared_files.update(
                        own_files & {spec.output_filename for spec in other.fetch_specs}
                    )
                remove_vizier_files(
                    catalog_id,
                    own_files,
                    catalogs_root,
                    keep_files=shared_files,
                )
        except Exception as exc:  # noqa: BLE001 — router owns the 500 boundary
            logger.exception("[catalogs] failed to remove optional catalog files")
            action.detail = str(exc)
            raise HTTPException(status_code=500, detail="Could not remove the catalog.") from exc

        action.loading()
        summary = _run_loader(force=False)
        action.complete(
            summary,
            set(catalog.source_ids),
            catalog.display_name,
            success_message=f"{catalog.display_name} removed.",
            allow_skipped=True,
        )
        return {
            **_summary_to_dict(summary),
            "objects_removed": summary.objects_removed,
            "objects_kept": summary.objects_kept,
        }


@router.post("/catalogs/nightcrate/reload", dependencies=[Depends(admit_work)])
async def reload_nightcrate_catalogs() -> dict:
    """Re-read the vendored NightCrate CSVs (augment + crossref files) and
    re-run the loader so edits to those files take effect without restarting
    the app.
    """
    _require_configured_database()
    with _CatalogAction("reload_nightcrate", source="nightcrate", reload=True) as action:
        action.progress(catalog_progress.ProgressUpdate("reloading", "Reloading cached catalogs…"))
        summary = _run_loader(force=True)
        action.complete(summary, {result.source_id for result in summary.results}, "NightCrate")
        return _summary_to_dict(summary)


# ---------------------------------------------------------------------------
# 50 MGC (GitHub fetch, not VizieR) — v0.15.0
# ---------------------------------------------------------------------------


@router.get("/catalogs/50mgc/remote-version")
async def mgc50_remote_version() -> dict:
    """Status of the 50 MGC fetch: whether the file has been downloaded
    and when.

    GitHub raw-content endpoints don't expose a meaningful "latest tag"
    for the 50 MGC repo (it's a single ``main`` branch with an
    occasionally-updated ``catalog.fits``). So the UI just reports an
    installed timestamp if present; clicking Fetch re-downloads.
    """
    from nightcrate.catalog_loader.mgc50_fetch import (
        MGC50_RAW_URL,
        MGC50_REPO_URL,
        read_installed_fetch,
    )
    from nightcrate.catalog_loader.registry import user_catalogs_root

    installed = read_installed_fetch(user_catalogs_root())
    return {
        "source_id": "github_50mgc",
        "display_name": "50 Mpc Galaxy Catalog (Ohlson+ 2024)",
        "repository_url": MGC50_REPO_URL,
        "raw_url": MGC50_RAW_URL,
        "installed_fetched_at": installed.get("fetched_at"),
        "installed_sha256": installed.get("sha256"),
        # There's no "update available" semantic here — GitHub raw URLs don't
        # carry tag metadata for this repo. The user re-fetches when they
        # feel like it.
        "has_update": False,
    }


@router.post("/catalogs/50mgc/fetch", dependencies=[Depends(admit_work)])
async def mgc50_fetch() -> dict:
    """Download ``catalog.fits`` from the 50 MGC GitHub mirror atomically
    and run the loader.
    """
    from nightcrate.catalog_loader.mgc50_fetch import fetch_50mgc_from_github
    from nightcrate.catalog_loader.registry import user_catalogs_root

    _require_configured_database()
    with _CatalogAction("fetch_50mgc", source="github_50mgc") as action:
        try:
            result = await fetch_50mgc_from_github(user_catalogs_root(), action.progress)
        except Exception as exc:  # noqa: BLE001 — surface 502 with reason
            action.detail = str(exc)
            raise HTTPException(
                status_code=502,
                detail=f"Failed to download 50 MGC from GitHub: {exc}",
            ) from exc

        action.loading()
        summary = _run_loader(force=False)
        action.complete(summary, {"github_50mgc"}, "50 MGC")
        return {
            "source_id": "github_50mgc",
            "fetched_at": result.fetched_at,
            "size_bytes": result.size_bytes,
            "sha256": result.sha256,
            **_summary_to_dict(summary),
        }


# ---------------------------------------------------------------------------
# Wikidata (SPARQL fetch) — v0.20.0
# ---------------------------------------------------------------------------


@router.get("/catalogs/wikidata/remote-version")
async def wikidata_remote_version() -> dict:
    """Status of the Wikidata fetch.

    Wikidata has no version number — the query service returns "whatever
    exists now." We report the installed ``fetched_at`` + ``sha256`` if a
    prior fetch is on disk; ``can_check_remote`` is always False so the UI
    shows "Fetch latest" unconditionally.
    """
    from nightcrate.catalog_loader.registry import user_catalogs_root
    from nightcrate.catalog_loader.wikidata import (
        QUERY_VERSION,
        WIKIDATA_SPARQL_URL,
        read_installed_version,
    )

    installed = read_installed_version(user_catalogs_root())
    installed_query_version = installed.get("query_version")
    return {
        "source_id": "wikidata_external_refs",
        "display_name": "Wikidata (external references)",
        "endpoint_url": WIKIDATA_SPARQL_URL,
        "installed_fetched_at": installed.get("fetched_at"),
        "installed_sha256": installed.get("sha256"),
        "installed_query_version": installed_query_version,
        "current_query_version": QUERY_VERSION,
        # No remote-version semantic; always offer a refetch.
        "can_check_remote": False,
        "has_update": (
            installed.get("fetched_at") is not None and installed_query_version != QUERY_VERSION
        ),
    }


@router.post("/catalogs/wikidata/fetch", dependencies=[Depends(admit_work)])
async def wikidata_fetch() -> dict:
    """Run the SPARQL query against Wikidata, store the TSV atomically,
    and reload catalogs so the new rows land in ``dso_external_ref``.
    """
    from nightcrate.catalog_loader.registry import user_catalogs_root
    from nightcrate.catalog_loader.wikidata import fetch_wikidata_external_refs

    _require_configured_database()
    with _CatalogAction("fetch_wikidata", source="wikidata_external_refs") as action:
        try:
            result = await fetch_wikidata_external_refs(
                user_catalogs_root(),
                app_version=runtime.app_version(),
                on_progress=action.progress,
            )
        except Exception as exc:  # noqa: BLE001 — surface 502 with reason
            action.detail = str(exc)
            raise HTTPException(
                status_code=502,
                detail=f"Failed to fetch Wikidata SPARQL: {exc}",
            ) from exc

        action.loading()
        summary = _run_loader(force=False)
        action.complete(summary, {"wikidata_external_refs"}, "Wikidata references")
        return {
            "source_id": "wikidata_external_refs",
            "fetched_at": result.fetched_at,
            "size_bytes": result.size_bytes,
            "sha256": result.sha256,
            "query_version": result.query_version,
            **_summary_to_dict(summary),
        }


# ---------------------------------------------------------------------------
# Image cache reindex (thumbnails + sky-tiles) — v0.20.0
# ---------------------------------------------------------------------------


@router.post("/caches/reindex-images", dependencies=[Depends(admit_work)])
async def reindex_image_caches() -> dict:
    """Re-index on-disk thumbnail + sky-tile JPEGs into the active DB.

    The cache index tables (``thumbnail_cache``, ``sky_tile_cache``) are
    empty after a database wipe or recreation, but the JPEG files on
    disk are keyed on stable sky-coordinate / HEALPix-region identity
    and survive DB swaps. This endpoint parses each un-indexed on-disk
    file, resolves it against the current DB, and reinserts the index
    row — avoiding a CDS re-fetch for every tile the user has already
    seen. The FastAPI lifespan startup hook runs the same logic on
    process boot, but this endpoint lets the user trigger it explicitly
    without restarting the backend.
    """
    if not load_config().db_configured or active_db_path_or_none() is None:
        raise HTTPException(status_code=400, detail="No database is configured")
    return await _rehydrate_caches_for_active_db()
