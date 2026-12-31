"""Directory-scan ingest pipeline + catalog endpoints (v0.40.0, v0.41.1).

The HTTP/DB boundary for cataloging a folder. Orchestrates:

    scan (fast walk) -> ProcessPool header parse
    -> content-hash UPSERT into sub_frame / processed_image / file_location
    -> rig and session formation
    -> ingestion_run counters

Frames are cataloged from their FITS headers alone. There is deliberately no
automatic equipment identification (v0.41.1 removed the header-to-equipment
resolver and the rig-attribution pass): a project carries its rigs via
project_rig, and that is the equipment context. ``sub_frame.filter_name_hint``
holds the header's filter name and is the only filter fact.

Ingest does not create ``project_session`` rows. Building the user-facing session
list for the first time is an explicit action on the Sessions tab. Once automatic
rows exist, changing a source folder's rig rebuilds them so they cannot retain the
old rig (``services/session_derivation.py``).

This module owns the transaction; the pure services (ingest_scanner,
ingest_classify, ingest_sessions) never commit. One ingest runs at a time per
process (global single-flight, 409 if busy).

Catalog endpoints are read-only except for frame-type corrections (single and
bulk).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import Counter
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse, Response

from nightcrate.api._common import bool_fields, drain_on_cancel, get_or_404, row_to_dict
from nightcrate.api.app_activity import admit_work
from nightcrate.core import app_config, child_processes
from nightcrate.core.compute import effective_worker_count
from nightcrate.core.config import get_settings
from nightcrate.core.tasks import drain_task_map
from nightcrate.db.session import (
    create_workspace_task,
    get_db,
    lease_workspace,
    workspace_identity,
    workspace_key,
)
from nightcrate.services import ingest_progress
from nightcrate.services.catalog_thumbnail import (
    DEFAULT_MAX_PX,
    render_thumbnail_bytes,
)
from nightcrate.services.catalog_thumbnail import (
    RENDER_VERSION as THUMB_RENDER_VERSION,
)
from nightcrate.services.fits_header_map import extract_metadata
from nightcrate.services.frame_quality import analyze_frame_file, wants_stars
from nightcrate.services.ingest_classify import (
    CATEGORY_LOG,
    CATEGORY_OTHER,
    CATEGORY_PROCESSED,
    CATEGORY_PXIPROJECT,
    classify_frame,
)
from nightcrate.services.ingest_models import (
    BulkCorrectionResult,
    BulkFrameCorrection,
    CatalogDeleteRequest,
    CatalogDeleteResult,
    CatalogFilterStat,
    CatalogFrame,
    CatalogFramesPage,
    CatalogMaster,
    CatalogMastersPage,
    CatalogOther,
    CatalogOthersPage,
    CatalogSummary,
    CorrectableField,
    FrameCorrection,
    FrameTypeName,
    IngestProgress,
    IngestStatus,
    QualityAnalyzeRequest,
    QualityAnalyzeResult,
    QualityCounts,
    QualityPending,
    SourceFolder,
    SourceFolderCreate,
    SourceFolderUpdate,
    UncatalogedFile,
    UncatalogedList,
)
from nightcrate.services.ingest_scanner import (
    header_bearing,
    make_pool,
    parse_image_file,
    path_content_hash,
    scan_directory,
)
from nightcrate.services.ingest_sessions import (
    assign_rigs_and_sessions,
    folder_prefix,
    observing_night,
    project_geo_timezone,
)
from nightcrate.services.line_names import canonicalize_line_name
from nightcrate.services.session_derivation import refresh_auto_sessions

logger = logging.getLogger("nightcrate.ingest")
_LOG_PREFIX = "[ingest]"
_QUALITY_PREFIX = "[frame-quality]"

# Module-level tuple: ruff format strips parens from inline ``except (A, B):`` on
# py3.14, producing invalid Py2 syntax. Referencing a constant sidesteps it.
_COERCE_ERRORS = (TypeError, ValueError)
_OBSERVING_NIGHT_ERRORS = (TypeError, ValueError, OverflowError)

# Arcsec per pixel for a frame, as a SQL expression over the joins in
# _FRAME_SELECT. 206.265 converts (micron / millimetre) to arcseconds.
#
# HFR is measured and stored in PIXELS, which is only comparable within one rig —
# the same seeing reads 6 px at 1960 mm and 2 px at 600 mm. Multiplying by this
# gives the angular figure, which IS comparable, and is what an astrophotographer
# actually means by "how good was the seeing".
#
# Precedence: a plate-solved / header pixel scale on the frame wins, because it
# was measured on the sky. Otherwise derive it from the rig the user tagged.
# Binning multiplies the effective pixel pitch. NULL when the rig is untagged or
# its optics/camera are incomplete — the UI then shows pixels, never a guess.
_PIXEL_SCALE_SQL = (
    "COALESCE(sf.pixel_scale_arcsec, "
    "206.265 * sen.pixel_size_um * COALESCE(sf.binning_x, 1) "
    "/ NULLIF(tc.effective_focal_length_mm, 0))"
)

# Allow-list of catalog sort orders (v0.41.3). The values are interpolated into
# SQL, so this dict is the only thing that may ever reach an ORDER BY — a caller's
# string is looked up here, never used. ``x IS NULL`` first in every key sorts
# unanalyzed frames last regardless of direction, matching the app-wide rule that
# blanks sort last.
_FRAME_SORTS = {
    "path": "ORDER BY fl.path, sf.date_obs_utc, sf.id",
    "date": (
        "ORDER BY julianday(sf.date_obs_utc) IS NULL, julianday(sf.date_obs_utc) ASC, sf.id ASC"
    ),
    "date_desc": (
        "ORDER BY julianday(sf.date_obs_utc) IS NULL, julianday(sf.date_obs_utc) DESC, sf.id DESC"
    ),
    # Worst focus/seeing first — the point of the quality pass.
    # Pixels: right within one rig, misleading across two — a long focal length
    # inflates every frame's figure. The arcsec orders below are the honest ones
    # for a multi-rig project, and fall back to pixels when the scale is unknown.
    "hfr_desc": "ORDER BY sf.hfr IS NULL, sf.hfr DESC, fl.path, sf.id",
    "hfr_asc": "ORDER BY sf.hfr IS NULL, sf.hfr ASC, fl.path, sf.id",
    "hfr_arcsec_desc": (
        f"ORDER BY sf.hfr IS NULL, sf.hfr * COALESCE({_PIXEL_SCALE_SQL}, 1) DESC, fl.path, sf.id"
    ),
    "hfr_arcsec_asc": (
        f"ORDER BY sf.hfr IS NULL, sf.hfr * COALESCE({_PIXEL_SCALE_SQL}, 1) ASC, fl.path, sf.id"
    ),
    # Fewest stars first — clouds, dew, or a frame that lost the target.
    "stars_asc": "ORDER BY sf.star_count IS NULL, sf.star_count ASC, fl.path, sf.id",
    "stars_desc": "ORDER BY sf.star_count IS NULL, sf.star_count DESC, fl.path, sf.id",
    # Brightest sky first — moon, twilight, or light pollution creeping in.
    "background_desc": (
        "ORDER BY sf.background_adu IS NULL, sf.background_adu DESC, fl.path, sf.id"
    ),
    "background_asc": ("ORDER BY sf.background_adu IS NULL, sf.background_adu ASC, fl.path, sf.id"),
}

router = APIRouter(prefix="/api/projects", tags=["Projects"])

# Single-flight guard: at most one ingest run in flight per process.
_INGEST_LOCK = asyncio.Lock()
_active_ingest_project_id: int | None = None

# Separate from _INGEST_LOCK: the quality pass reads files and writes only the
# quality columns, so it need not queue behind a folder re-scan (and vice versa).
# Each is still single-flight against itself.
_ANALYZE_LOCK = asyncio.Lock()
ANALYZE_GRACE_S = 20.0
_last_analyze_batch_end: float | None = None

# Bound concurrent thumbnail renders so a grid drawing many cells can't stampede
# the loader (each render still reads a file). Renders run in a thread; results
# are cached on disk by content hash, so this only gates first-time renders.
_THUMB_SEM = asyncio.Semaphore(3)
_thumbnail_in_flight: dict[Path, asyncio.Task[None]] = {}
_thumbnail_running: set[asyncio.Task[None]] = set()


def _thumb_cache_dir() -> Path:
    # Read APP_DIR at call time so the test harness's monkeypatch is honored.
    return app_config.APP_DIR / "catalog_thumbnails"


# ── Source-folder binding ─────────────────────────────────────────────────────


_FOLDER_SELECT = (
    "SELECT psf.*, r.name AS rig_name "
    "FROM project_source_folder psf "
    "LEFT JOIN rig r ON r.id = psf.rig_id "
)


def _folder_response(d: dict) -> SourceFolder:
    bool_fields(d, "is_primary")
    return SourceFolder(**d)


async def _fetch_folder(conn, folder_id: int) -> SourceFolder:
    cursor = await conn.execute(
        f"{_FOLDER_SELECT} WHERE psf.id = ?",  # nosec B608 - constant SELECT
        (folder_id,),
    )
    return _folder_response(row_to_dict(await cursor.fetchone()))


@router.get("/{project_id}/folders", response_model=list[SourceFolder])
async def list_folders(project_id: int) -> list[SourceFolder]:
    async with get_db() as conn:
        await get_or_404(conn, "project", project_id, "Project")
        cursor = await conn.execute(
            f"{_FOLDER_SELECT} WHERE psf.project_id = ? "  # nosec B608 - constant SELECT
            "ORDER BY psf.is_primary DESC, psf.added_at",
            (project_id,),
        )
        return [_folder_response(row_to_dict(r)) for r in await cursor.fetchall()]


@router.post("/{project_id}/folders", response_model=SourceFolder, status_code=201)
async def add_folder(project_id: int, body: SourceFolderCreate) -> SourceFolder:
    path = body.path.strip()
    if not path:
        raise HTTPException(status_code=422, detail="Folder path is required")
    async with get_db() as conn:
        await get_or_404(conn, "project", project_id, "Project")
        # First folder for a project is implicitly primary.
        cursor = await conn.execute(
            "SELECT COUNT(*) AS n FROM project_source_folder WHERE project_id = ?",
            (project_id,),
        )
        is_first = (await cursor.fetchone())["n"] == 0
        make_primary = body.is_primary or is_first
        if make_primary:
            await conn.execute(
                "UPDATE project_source_folder SET is_primary = 0 WHERE project_id = ?",
                (project_id,),
            )
        if body.rig_id is not None:
            await get_or_404(conn, "rig", body.rig_id, "Rig")
        try:
            cursor = await conn.execute(
                "INSERT INTO project_source_folder "
                "(project_id, path, is_primary, rig_id) VALUES (?, ?, ?, ?)",
                (
                    project_id,
                    path,
                    1 if make_primary else 0,
                    body.rig_id,
                ),
            )
            folder_id = cursor.lastrowid
        except Exception as exc:  # noqa: BLE001 - translate UNIQUE(project_id, path)
            if "UNIQUE" in str(exc):
                raise HTTPException(status_code=409, detail="Folder already added") from exc
            raise
        # A folder can be bound over files another folder already cataloged (or
        # re-bound after removal), so let the single owner settle rig + session.
        await assign_rigs_and_sessions(
            conn, project_id, await project_geo_timezone(conn, project_id)
        )
        await refresh_auto_sessions(
            conn, project_id, tz_name=await project_geo_timezone(conn, project_id)
        )
        await conn.commit()
        return await _fetch_folder(conn, folder_id)


@router.put("/{project_id}/folders/{folder_id}/primary", response_model=SourceFolder)
async def set_primary_folder(project_id: int, folder_id: int) -> SourceFolder:
    async with get_db() as conn:
        await _get_folder_or_404(conn, project_id, folder_id)
        await conn.execute(
            "UPDATE project_source_folder SET is_primary = 0 WHERE project_id = ?", (project_id,)
        )
        await conn.execute(
            "UPDATE project_source_folder SET is_primary = 1 WHERE id = ?", (folder_id,)
        )
        await conn.commit()
        return await _fetch_folder(conn, folder_id)


@router.patch("/{project_id}/folders/{folder_id}", response_model=SourceFolder)
async def update_folder(project_id: int, folder_id: int, body: SourceFolderUpdate) -> SourceFolder:
    """Tag a source folder with the rig that shot it (explicit null clears it).

    The user declares it; nothing infers it from a header. Frames already
    cataloged are re-tagged in place and their sessions re-keyed, so the change
    takes effect without a re-scan. Nested bindings resolve innermost-first, so
    tagging a parent folder never steals a nested folder's frames.
    """
    async with get_db() as conn:
        await conn.execute("PRAGMA foreign_keys = ON")
        folder = await _get_folder_or_404(conn, project_id, folder_id)
        sent = body.model_fields_set
        if "rig_id" not in sent:
            return await _fetch_folder(conn, folder_id)
        if body.rig_id is not None:
            await get_or_404(conn, "rig", body.rig_id, "Rig")
        rig_changed = body.rig_id != folder["rig_id"]
        await conn.execute(
            "UPDATE project_source_folder SET rig_id = ? WHERE id = ?",
            (body.rig_id, folder_id),
        )
        tz_name = await project_geo_timezone(conn, project_id)
        await assign_rigs_and_sessions(conn, project_id, tz_name)
        if rig_changed:
            await refresh_auto_sessions(conn, project_id, tz_name=tz_name)
        await conn.commit()
        return await _fetch_folder(conn, folder_id)


@router.delete("/{project_id}/folders/{folder_id}", status_code=204)
async def remove_folder(project_id: int, folder_id: int, confirmed: bool = True) -> None:
    """Unbind a source folder AND drop everything cataloged from under it.

    Cataloged files are matched by path prefix within this project (each project
    owns its own file rows). A sub/master that also has a file_location under
    another still-bound folder survives the orphan sweep; only items left with no
    file_location are deleted. Auto-sessions emptied by the removal are dropped too.
    """
    async with get_db() as conn:
        await conn.execute("PRAGMA foreign_keys = ON")
        await conn.execute("BEGIN IMMEDIATE")
        folder = await _get_folder_or_404(conn, project_id, folder_id)
        cursor = await conn.execute(
            "SELECT path FROM project_source_folder WHERE project_id = ? AND id != ?",
            (project_id, folder_id),
        )
        other_folders = [row["path"] for row in await cursor.fetchall()]
        cursor = await conn.execute(
            "SELECT id, path FROM uncataloged_file WHERE project_id = ?", (project_id,)
        )
        remove_uncataloged_ids = [
            row["id"]
            for row in await cursor.fetchall()
            if _folder_can_retry_path(folder["path"], row["path"])
            and not any(_folder_can_retry_path(other, row["path"]) for other in other_folders)
        ]
        if remove_uncataloged_ids:
            placeholders = ",".join("?" * len(remove_uncataloged_ids))
            await conn.execute(
                f"DELETE FROM uncataloged_file WHERE id IN ({placeholders})",  # nosec B608
                remove_uncataloged_ids,
            )
        # Exact prefix match (folder + separator) so underscores/percent in real
        # paths can't act as LIKE wildcards. folder_prefix picks the separator the
        # folder's children actually carry: `/` for a plain directory or one
        # inside an archive, `::` for an archive bound at its root. Building it
        # here with a hardcoded `/` got both the archive-root case and Windows
        # wrong, and in both the DELETE simply matched nothing — the folder went
        # away and its frames stayed behind, invisible to the orphan sweep.
        prefix = folder_prefix(folder["path"])
        if not confirmed:
            # The UI asks for an empty-only removal. Check under the same write
            # lock as the deletion so a concurrent scan cannot bypass the prompt.
            cursor = await conn.execute(
                "SELECT 1 FROM file_location WHERE project_id = ? "
                "AND substr(path, 1, length(?)) = ? LIMIT 1",
                (project_id, prefix, prefix),
            )
            if await cursor.fetchone() or remove_uncataloged_ids:
                raise HTTPException(status_code=409, detail={"code": "cataloged_folder"})

        await conn.execute(
            "DELETE FROM file_location WHERE project_id = ? AND substr(path, 1, length(?)) = ?",
            (project_id, prefix, prefix),
        )
        await _sweep_orphan_images(conn, project_id)
        await conn.execute("DELETE FROM project_source_folder WHERE id = ?", (folder_id,))
        # A sub that survived via a file_location under another still-bound folder
        # may have been getting its rig from the folder just removed, so re-pick
        # rig + session rather than only sweeping. This also drops emptied sessions.
        await assign_rigs_and_sessions(
            conn, project_id, await project_geo_timezone(conn, project_id)
        )
        await refresh_auto_sessions(
            conn, project_id, tz_name=await project_geo_timezone(conn, project_id)
        )
        await conn.commit()


async def _repair_legacy_links(conn, project_id: int) -> None:
    """Resolve dual links only when category and hash identify exactly one image."""
    await conn.execute(
        "UPDATE file_location AS fl SET "
        "sub_frame_id = CASE WHEN category = 'processed' THEN NULL ELSE sub_frame_id END, "
        "processed_image_id = CASE WHEN category = 'sub_frame' "
        "THEN NULL ELSE processed_image_id END "
        "FROM sub_frame sf, processed_image pi "
        "WHERE fl.project_id = ? AND sf.project_id = fl.project_id "
        "AND pi.project_id = fl.project_id AND sf.id = fl.sub_frame_id "
        "AND pi.id = fl.processed_image_id AND sf.content_hash != pi.content_hash "
        "AND ((fl.category = 'processed' AND fl.file_hash = pi.content_hash) "
        "OR (fl.category = 'sub_frame' AND fl.file_hash = sf.content_hash))",
        (project_id,),
    )


def _location_owners(row) -> list[str]:
    """Hashes of the images a location holds: one, or both if nothing tells them apart.

    Must pick the same single owner as ``_repair_legacy_links``.
    """
    sub, master = row["sub_hash"], row["master_hash"]
    if sub and master and sub != master:
        if row["category"] == "processed" and row["file_hash"] == master:
            return [master]
        if row["category"] == "sub_frame" and row["file_hash"] == sub:
            return [sub]
    return [digest for digest in (sub, master) if digest]


async def _sweep_orphan_images(conn, project_id: int) -> None:
    """Only an absent location proves an orphan. Offline paths still count."""
    # The legacy cover FK has no ON DELETE action. Setup stamps cascade and
    # session events retain their records with a NULL related frame.
    await conn.execute(
        "UPDATE project SET cover_sub_frame_id = NULL WHERE id = ? "
        "AND cover_sub_frame_id IS NOT NULL AND NOT EXISTS "
        "(SELECT 1 FROM file_location fl WHERE fl.sub_frame_id = project.cover_sub_frame_id)",
        (project_id,),
    )
    await conn.execute(
        "DELETE FROM sub_frame WHERE project_id = ? AND NOT EXISTS "
        "(SELECT 1 FROM file_location fl WHERE fl.sub_frame_id = sub_frame.id)",
        (project_id,),
    )
    await conn.execute(
        "DELETE FROM processed_image WHERE project_id = ? AND NOT EXISTS "
        "(SELECT 1 FROM file_location fl WHERE fl.processed_image_id = processed_image.id)",
        (project_id,),
    )


async def _get_folder_or_404(conn, project_id: int, folder_id: int) -> dict:
    cursor = await conn.execute(
        "SELECT * FROM project_source_folder WHERE id = ? AND project_id = ?",
        (folder_id, project_id),
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Source folder not found: {folder_id}")
    return row_to_dict(row)


# ── Ingest run ────────────────────────────────────────────────────────────────


@router.post(
    "/{project_id}/ingest", response_model=IngestStatus, dependencies=[Depends(admit_work)]
)
async def start_ingest(
    project_id: int,
    folder_id: int | None = Query(default=None, description="Scan only this source folder"),
) -> IngestStatus:
    """Scan bound folders and catalog their contents (idempotent re-ingest).

    With ``folder_id`` only that folder is (re-)scanned; without it, every bound
    folder is scanned. Project-wide post-processing (dark-flat reclassification)
    runs either way, so a single-folder scan still settles cross-folder matches.
    """
    workspace = workspace_key()
    if _INGEST_LOCK.locked():
        raise HTTPException(status_code=409, detail="An ingest is already running")
    # No await separates the busy check from the acquire. asyncio.Lock claims an
    # unlocked lock synchronously, so two requests cannot both pass admission and
    # have one queue behind the other.
    await _INGEST_LOCK.acquire()
    global _active_ingest_project_id
    try:
        async with get_db() as conn:
            await get_or_404(conn, "project", project_id, "Project")
            if folder_id is not None:
                folder = await _get_folder_or_404(conn, project_id, folder_id)
                folders = [folder["path"]]
            else:
                cursor = await conn.execute(
                    "SELECT path FROM project_source_folder WHERE project_id = ? ORDER BY added_at",
                    (project_id,),
                )
                folders = [r["path"] for r in await cursor.fetchall()]
            if not folders:
                raise HTTPException(status_code=422, detail="Project has no source folders")

        _active_ingest_project_id = project_id
        return await _run_ingest(project_id, folders, workspace)
    finally:
        _active_ingest_project_id = None
        _INGEST_LOCK.release()


@router.get("/{project_id}/ingest/progress", response_model=IngestProgress | None)
async def get_ingest_progress(project_id: int) -> IngestProgress | None:
    """Return the active or briefly retained scan for this workspace and project."""
    value = ingest_progress.snapshot(workspace_key(), project_id)
    return IngestProgress(**value) if value is not None else None


async def _run_ingest(project_id: int, folders: list[str], workspace: str) -> IngestStatus:
    settings = await get_settings()
    configured = settings.max_worker_cores
    n_workers = max(1, int(configured)) if configured else max(1, (os.cpu_count() or 2) - 1)

    async with get_db() as conn:
        await conn.execute("PRAGMA foreign_keys = ON")
        cursor = await conn.execute(
            "INSERT INTO ingestion_run (project_id, source_path, status) VALUES (?, ?, 'running')",
            (project_id, os.pathsep.join(folders)),
        )
        run_id = cursor.lastrowid
        await conn.commit()
        errors: list[dict] = []
        counters = {"scanned": 0, "inserted": 0, "updated": 0, "skipped": 0}
        cancelled: asyncio.CancelledError | None = None
        status = "running"
        result: IngestStatus | None = None
        terminal_error: BaseException | None = None
        ingest_progress.start(workspace, project_id, run_id)
        try:
            tz_name = await project_geo_timezone(conn, project_id)

            # One spawn pool for the whole run, shut down via the context manager so no
            # worker processes linger (which would wedge `uvicorn --reload` restarts).
            # n_workers == 1 → parse inline, no pool at all.
            pool = None
            committed = None
            with ExitStack() as stack:
                try:
                    pool = make_pool(n_workers) if n_workers > 1 else None
                    if pool is not None:
                        stack.enter_context(child_processes.registered_pool(pool))
                    # A later folder can contain the original under a new name.
                    # Keep only changed paths' metadata beyond their folder.
                    cursor = await conn.execute(
                        "SELECT fl.path, fl.category, fl.file_hash, sf.id, sf.frame_type, "
                        "sf.content_hash AS sub_hash, pi.content_hash AS master_hash "
                        "FROM file_location fl "
                        "LEFT JOIN sub_frame sf ON sf.id = fl.sub_frame_id "
                        "LEFT JOIN processed_image pi ON pi.id = fl.processed_image_id "
                        "WHERE fl.project_id = ? AND (sf.id IS NOT NULL OR pi.id IS NOT NULL)",
                        (project_id,),
                    )
                    rows = await cursor.fetchall()
                    owners = {row["path"]: _location_owners(row) for row in rows}
                    previous = {path: digests[0] for path, digests in owners.items()}
                    dark_flats = {row["id"] for row in rows if row["frame_type"] == "dark_flat"}
                    dual = {row["path"] for row in rows if row["sub_hash"] and row["master_hash"]}
                    del rows
                    locations = Counter(digest for digests in owners.values() for digest in digests)
                    seen: set[str] = set()
                    changed: dict[str, tuple[str, dict]] = {}
                    for folder in folders:
                        parsed = await _ingest_folder(
                            conn,
                            project_id,
                            run_id,
                            folder,
                            pool,
                            errors,
                            counters,
                            tz_name,
                            previous,
                            dual,
                        )
                        for result in parsed:
                            digest = result.get("content_hash")
                            if digest and not result.get("error"):
                                seen.add(digest)
                                path = result["path"]
                                # A file still being copied must not replace the
                                # exposure it overwrites, or clear its measurements.
                                # The scan after the copy finishes does that.
                                if result.get("warnings") and path in previous:
                                    continue
                                if path in dual or previous.get(path, digest) != digest:
                                    changed[path] = (folder, result)
                    committed = counters.copy()
                    # Unlinking and the sweep must land together: a cancelled scan
                    # would otherwise leave a counted light with no file.
                    await conn.execute("BEGIN IMMEDIATE")
                    await _repair_legacy_links(conn, project_id)
                    for path, (folder, result) in changed.items():
                        old_hash = previous[path]
                        if (
                            len(owners[path]) == 1
                            and locations[old_hash] == 1
                            and old_hash not in seen
                        ):
                            result["replaces"] = old_hash
                        failure = await _save_file(
                            conn, project_id, run_id, result, counters, tz_name, folder
                        )
                        if failure:
                            errors.append(failure)
                            await _record_uncataloged(conn, project_id, run_id, failure)
                    await _sweep_orphan_images(conn, project_id)
                    await _reclassify_dark_flats(conn, project_id, dark_flats)
                    # Rig + session are assigned in one post-pass rather than per file: a
                    # frame's rig depends on which bound folder *innermost* contains it,
                    # which isn't known until every folder is on the table. The pass also
                    # sweeps sessions a re-scan emptied. Automatic capture batches
                    # follow those cataloged lights in this same transaction.
                    ingest_progress.stage("grouping")
                    await assign_rigs_and_sessions(conn, project_id, tz_name)
                    await refresh_auto_sessions(conn, project_id, tz_name=tz_name)
                    status = "completed"
                except asyncio.CancelledError as exc:
                    status = "cancelled"
                    cancelled = exc
                    await conn.rollback()
                except Exception as exc:  # noqa: BLE001 - record failure on the run
                    logger.exception("%s run %d failed", _LOG_PREFIX, run_id)
                    errors.append({"path": None, "error": f"{type(exc).__name__}: {exc}"})
                    status = "failed"
                    await conn.rollback()
                finally:
                    if status != "completed" and committed is not None:
                        counters.update(committed)
                    if pool is not None:
                        pool.shutdown(wait=True, cancel_futures=True)

            await conn.execute(
                "UPDATE ingestion_run SET status = ?, files_scanned = ?, subs_inserted = ?, "
                "subs_updated = ?, subs_skipped = ?, errors_count = ?, errors_json = ?, "
                "finished_at = datetime('now') WHERE id = ?",
                (
                    status,
                    counters["scanned"],
                    counters["inserted"],
                    counters["updated"],
                    counters["skipped"],
                    len(errors),
                    json.dumps(errors) if errors else None,
                    run_id,
                ),
            )
            await conn.commit()

            logger.info(
                "%s run %d %s: scanned=%d inserted=%d updated=%d skipped=%d errors=%d",
                _LOG_PREFIX,
                run_id,
                status,
                counters["scanned"],
                counters["inserted"],
                counters["updated"],
                counters["skipped"],
                len(errors),
            )
            result = IngestStatus(
                run_id=run_id,
                project_id=project_id,
                status=status,
                files_scanned=counters["scanned"],
                subs_inserted=counters["inserted"],
                subs_updated=counters["updated"],
                subs_skipped=counters["skipped"],
                errors_count=len(errors),
                first_error=_first_error(errors),
            )
            if cancelled is not None:
                raise cancelled
            return result
        except BaseException as exc:
            terminal_error = exc
            raise
        finally:
            if result is None:
                # Only an escaping exception leaves result unset; the fallback
                # keeps the record terminal even if that ever changes.
                if terminal_error is None:
                    terminal_error = RuntimeError("scan ended without a result")
                error_text = str(terminal_error)
                result = IngestStatus(
                    run_id=run_id,
                    project_id=project_id,
                    status=(
                        "cancelled"
                        if isinstance(terminal_error, asyncio.CancelledError)
                        else "failed"
                    ),
                    files_scanned=counters["scanned"],
                    subs_inserted=counters["inserted"],
                    subs_updated=counters["updated"],
                    subs_skipped=counters["skipped"],
                    errors_count=len(errors) + 1,
                    first_error=(
                        f"{type(terminal_error).__name__}: {error_text}"
                        if error_text
                        else type(terminal_error).__name__
                    ),
                )
            ingest_progress.finish(result)


async def _to_thread_and_drain_on_cancel(function, /, *args):
    """Run synchronous work without letting cancellation outlive its thread."""
    return await drain_on_cancel(asyncio.create_task(asyncio.to_thread(function, *args)))


def _first_error(errors: list[dict]) -> str | None:
    """The first three problems, so one bad file doesn't hide the others."""
    if not errors:
        return None
    text = "; ".join(_error_text(error).rstrip(".") for error in errors[:3])
    return f"{text}; and {len(errors) - 3} more" if len(errors) > 3 else text


def _error_text(first: dict) -> str:
    if not first.get("path"):
        return first["error"]
    path = first["path"]
    if first["error"].startswith(("couldn't", "scan results")):
        label = path
    else:
        label = Path(path.rsplit("::", 1)[-1]).name
    return f"{label}: {first['error']}"


async def _ingest_folder(
    conn, project_id, run_id, folder, pool, errors, counters, geo_tz: str | None, previous, dual
) -> list[dict]:
    ingest_progress.folder(folder)
    ingest_progress.stage("listing")
    report = await _to_thread_and_drain_on_cancel(scan_directory, folder)
    entries = header_bearing(report.entries)
    ingest_progress.total(len(entries))
    ingest_progress.stage("reading")
    parsed = await _parse_in_pool(entries, pool)
    ingest_progress.stage("saving")
    counters_before = counters.copy()
    errors_before = len(errors)
    failures: list[dict] = []
    commit: asyncio.Task | None = None
    try:
        await conn.execute("BEGIN")
        counters["scanned"] += len(report.entries)

        for entry in report.entries:
            if entry.category in (CATEGORY_PXIPROJECT, CATEGORY_LOG, CATEGORY_OTHER):
                await _upsert_plain_location(conn, project_id, entry)

        for result in parsed:
            if result.get("error"):
                errors.append({"path": result["path"], "error": result["error"]})
                failures.append(result)
                continue
            path = result["path"]
            errors.extend({"path": path, "error": msg} for msg in result.get("warnings", []))
            digest = result.get("content_hash")
            if path in dual or previous.get(path, digest) != digest:
                continue
            failure = await _save_file(conn, project_id, run_id, result, counters, geo_tz, folder)
            if failure:
                errors.append(failure)
                failures.append(failure)

        if report.root_error is not None:
            errors.append({"path": folder, "error": f"couldn't be read — {report.root_error}"})
        else:
            for directory, message in report.unlisted_dirs:
                errors.append({"path": directory, "error": f"couldn't be read — {message}"})
            failures.extend(
                {"path": path, "error": message, "reason": "unreadable"}
                for path, message in report.unreadable_files
            )
            errors.extend(
                {"path": path, "error": message} for path, message in report.unreadable_files
            )
            await _reconcile_uncataloged(
                conn,
                project_id,
                run_id,
                folder,
                failures,
                [path for path, _ in report.unlisted_dirs],
                report.skipped_dirs,
            )
        # Keep offline locations for later, but prefer a copy verified by this scan.
        listed = {entry.path for entry in report.entries}
        excluded = [*report.skipped_dirs, *(path for path, _ in report.unlisted_dirs)]
        unreadable = {path for path, _ in report.unreadable_files}
        unreadable.update(failure["path"] for failure in failures)
        unavailable = [
            (
                "unreadable" if report.root_error or path in unreadable else "missing",
                project_id,
                path,
            )
            for path in previous
            if (path not in listed or path in unreadable)
            and _folder_can_retry_path(folder, path)
            and not any(_path_is_under(path, directory) for directory in excluded)
        ]
        # Different contents than cataloged. A save that links the new ones resets this.
        unavailable.extend(
            ("hash_mismatch", project_id, result["path"])
            for result in parsed
            if not result.get("error")
            and previous.get(result["path"], result["content_hash"]) != result["content_hash"]
        )
        if unavailable:
            await conn.executemany(
                "UPDATE file_location SET last_verified_status = ?, "
                "last_verified_at = datetime('now') "
                "WHERE project_id = ? AND path = ?",
                unavailable,
            )
        # Once queued, the commit lands even if this scan is cancelled. Wait for
        # it, so the run reports what was really saved.
        commit = asyncio.create_task(conn.commit())
        await drain_on_cancel(commit)
        return parsed
    except asyncio.CancelledError:
        saved = commit and not commit.cancelled() and commit.exception() is None
        if not saved:
            counters.clear()
            counters.update(counters_before)
            del errors[errors_before:]
        raise
    except Exception as exc:  # noqa: BLE001 - the folder is the atomic unit
        await conn.rollback()
        counters.clear()
        counters.update(counters_before)
        del errors[errors_before:]
        errors.append(
            {
                "path": folder,
                "error": f"scan results couldn't be saved — {type(exc).__name__}: {exc}",
            }
        )
        return []


async def _save_file(conn, project_id, run_id, result, counters, geo_tz, folder) -> dict | None:
    file_counters = counters.copy()
    await conn.execute("SAVEPOINT ingest_file")
    try:
        await _persist_parsed(conn, project_id, run_id, result, counters, geo_tz, folder)
    except Exception as exc:  # noqa: BLE001 - keep the other files
        await conn.execute("ROLLBACK TO ingest_file")
        counters.update(file_counters)
        return {
            "path": result["path"],
            "error": f"{type(exc).__name__}: {exc}",
            "reason": "unreadable",
        }
    finally:
        await conn.execute("RELEASE ingest_file")
    return None


def _path_is_covered(path: str, folder: str) -> bool:
    prefix = folder_prefix(folder)
    if "::" in prefix:
        return path.startswith(prefix)
    return "::" not in path and path.startswith(prefix)


def _path_is_under(path: str, directory: str) -> bool:
    separator = "/" if "::" in directory else os.sep
    return path == directory or path.startswith(directory.rstrip(separator) + separator)


def _folder_can_retry_path(folder: str, path: str) -> bool:
    if not _path_is_covered(path, folder):
        return False
    relative = path[len(folder_prefix(folder)) :]
    directories = relative.replace("\\", "/").split("/")[:-1]
    return not any(
        component.startswith(".") or component.lower().endswith(".pxiproject")
        for component in directories
    )


async def _reconcile_uncataloged(
    conn,
    project_id: int,
    run_id: int,
    folder: str,
    failures: list[dict],
    unlisted_dirs: list[str],
    skipped_dirs: list[str],
) -> None:
    cursor = await conn.execute(
        "SELECT id, path FROM uncataloged_file WHERE project_id = ?", (project_id,)
    )
    excluded = [*unlisted_dirs, *skipped_dirs]
    delete_ids = [
        row["id"]
        for row in await cursor.fetchall()
        if _path_is_covered(row["path"], folder)
        and not any(_path_is_under(row["path"], path) for path in excluded)
    ]
    if delete_ids:
        placeholders = ",".join("?" * len(delete_ids))
        await conn.execute(
            f"DELETE FROM uncataloged_file WHERE id IN ({placeholders})",  # nosec B608
            delete_ids,
        )
    for failure in failures:
        await _record_uncataloged(conn, project_id, run_id, failure)


async def _record_uncataloged(conn, project_id, run_id, failure):
    await conn.execute(
        """
            INSERT INTO uncataloged_file (project_id, path, reason, message, run_id)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(project_id, path) DO UPDATE SET
                reason = excluded.reason,
                message = excluded.message,
                run_id = excluded.run_id,
                detected_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
            """,
        (
            project_id,
            failure["path"],
            failure.get("reason", "unreadable"),
            failure["error"],
            run_id,
        ),
    )


async def _parse_in_pool(entries, pool) -> list[dict]:
    if not entries:
        return []
    paths = [e.path for e in entries]
    # No pool (single-core) or a single file → parse inline, no IPC overhead.
    if pool is None or len(paths) == 1:
        results = []
        for path in paths:
            try:
                result = await _to_thread_and_drain_on_cancel(parse_image_file, path)
            except Exception:
                ingest_progress.file_read(path, False)
                raise
            ingest_progress.file_read(path, not bool(result.get("error")))
            results.append(result)
        return results
    loop = asyncio.get_running_loop()
    futures = [loop.run_in_executor(pool, parse_image_file, p) for p in paths]

    def report(future, path: str) -> None:
        if future.cancelled():
            return
        try:
            result = future.result()
        except Exception:
            ingest_progress.file_read(path, False)
        else:
            ingest_progress.file_read(path, not bool(result.get("error")))

    for path, future in zip(paths, futures, strict=True):
        future.add_done_callback(lambda completed, path=path: report(completed, path))
    return list(await asyncio.gather(*futures))


async def _persist_parsed(
    conn, project_id, run_id, result, counters, geo_tz: str | None, bound_folder: str
) -> None:
    meta = result["meta"]
    raw_header = result["raw_header"]
    filename = Path(result["path"].rsplit("::", 1)[-1]).name
    route, frame_type, frame_type_basis = classify_frame(
        meta,
        raw_header,
        filename=filename,
        folder_names=_classification_folder_names(result["path"], bound_folder),
    )

    date_obs, date_obs_source = _coerce_date_obs(meta, result["mtime"], geo_tz)

    if route == CATEGORY_PROCESSED:
        await _upsert_processed(
            conn,
            project_id,
            run_id,
            result,
            meta,
            raw_header,
            frame_type,
            date_obs,
            counters,
        )
        return

    # Sub frame.
    sub_id, was_insert = await _upsert_sub_frame(
        conn,
        project_id,
        run_id,
        result,
        meta,
        raw_header,
        frame_type,
        frame_type_basis,
        date_obs,
        date_obs_source,
    )
    counters["inserted" if was_insert else "updated"] += 1

    # Session and rig are assigned project-wide after every folder is walked
    # (assign_rigs_and_sessions), because the rig depends on which bound folder
    # innermost contains the file and that isn't knowable here.
    await _link_file_location(conn, project_id, result, "sub_frame", sub_id)


async def _image_id(conn, project_id, result, table: str) -> tuple[int | None, bool]:
    """Prefer the incoming hash. Recheck sole ownership under the write lock."""
    cursor = await conn.execute(
        f"SELECT id FROM {table} WHERE project_id = ? AND content_hash = ?",  # nosec B608
        (project_id, result["content_hash"]),
    )
    existing = await cursor.fetchone()
    if existing or "replaces" not in result:
        return (existing["id"] if existing else None), False

    # table is one of two internal literals. Check the image hash too, since
    # an overlapping folder or a concurrent edit can change a location.
    cursor = await conn.execute(
        f"SELECT image.id FROM {table} image "  # nosec B608
        f"JOIN file_location fl ON fl.{table}_id = image.id "
        "WHERE image.project_id = ? AND image.content_hash = ? "
        "AND fl.project_id = ? AND fl.path = ? "
        f"AND NOT EXISTS (SELECT 1 FROM file_location other WHERE other.{table}_id = image.id "
        "AND other.id != fl.id)",
        (project_id, result["replaces"], project_id, result["path"]),
    )
    old = await cursor.fetchone()
    return (old["id"], True) if old else (None, False)


_STAR_RESULTS = (
    "hfr",
    "star_count",
    "snr_estimate",
    "quality_analyzed_at",
    "quality_status",
    "quality_error",
)
_CLEAR_STAR_RESULTS = ", ".join(f"{field} = NULL" for field in _STAR_RESULTS)


async def _upsert_sub_frame(
    conn,
    project_id,
    run_id,
    result,
    meta,
    raw_header,
    frame_type,
    frame_type_basis,
    date_obs,
    date_obs_source,
) -> tuple[int, bool]:
    content_hash = result["content_hash"]
    existing, replacing = await _image_id(conn, project_id, result, "sub_frame")

    # Filters only matter for lights and flats. Darks / dark-flats / bias are
    # filterless by definition (calibration darks are never matched on filter),
    # so drop any FILTER the header happened to carry.
    keeps_filter = frame_type in ("light", "flat")

    cols = {
        "frame_type": frame_type,
        "frame_type_basis": frame_type_basis,
        "filter_name_hint": _as_str(meta.get("filter_name")) if keeps_filter else None,
        "exposure_seconds": _as_float(meta.get("exposure_time")) or 0.0,
        "gain": _as_float(meta.get("gain")),
        "iso": _as_int(meta.get("iso")),
        "offset_adu": _as_float(meta.get("offset")),
        "sensor_temp_c": _as_float(meta.get("sensor_temp")),
        "camera_temp_c": _as_float(meta.get("camera_temp")),
        "set_temp_c": _as_float(meta.get("sensor_temp_target")),
        "binning_x": _as_int(meta.get("binning_x")),
        "binning_y": _as_int(meta.get("binning_y")),
        "bit_depth": _as_int(meta.get("bit_depth")),
        "image_width": _as_int(meta.get("image_width")),
        "image_height": _as_int(meta.get("image_height")),
        "date_obs_utc": date_obs,
        "date_obs_source": date_obs_source,
        "airmass": _as_float(meta.get("airmass")),
        "object_hint": _as_str(meta.get("object_name")),
        "fits_header_json": json.dumps(raw_header),
        "file_metadata_json": (
            json.dumps(result["file_metadata"]) if result.get("file_metadata") is not None else None
        ),
        "ingestion_run_id": run_id,
    }

    if existing is None:
        cols["project_id"] = project_id
        cols["content_hash"] = content_hash
        names = ", ".join(cols)
        placeholders = ", ".join("?" for _ in cols)
        cursor = await conn.execute(
            f"INSERT INTO sub_frame ({names}) VALUES ({placeholders})",  # nosec B608 - column names from fixed internal dict, not user input
            tuple(cols.values()),
        )
        return cursor.lastrowid, True

    if replacing:
        cols.update(
            content_hash=content_hash,
            median_adu=None,
            background_adu=None,
            quality_method=None,
            quality_units=None,
        )
        cols.update(dict.fromkeys(_STAR_RESULTS))
    else:
        # A header dark may still be a dark-flat. Compare those types after
        # the exposure pass so an unchanged rescan keeps its measurements.
        await conn.execute(
            f"UPDATE sub_frame SET {_CLEAR_STAR_RESULTS} "  # nosec B608 - fixed column names
            "WHERE id = ? AND frame_type_source = 'auto' AND frame_type != ? "
            "AND NOT (frame_type = 'dark_flat' AND ? = 'dark')",
            (existing, frame_type, frame_type),
        )

    # Re-scan must never clobber a hand correction (migration 0043): frame_type
    # keeps its stored value while frame_type_source = 'user'.
    #
    # An automatic filter is derived from (header FILTER, effective frame type),
    # where "effective" means the corrected type when one was set. A user filter
    # is preserved verbatim. Recomputing the automatic case means a frame corrected
    # *to* light or flat gets its header filter back, while matching calibration
    # types lose it (matching_flats joins on this column).
    cols.pop("filter_name_hint")  # rebuilt below from the effective frame type
    raw_hint = _as_str(meta.get("filter_name"))
    set_clause = ", ".join(
        "frame_type = CASE WHEN frame_type_source = 'user' THEN frame_type ELSE ? END"
        if k == "frame_type"
        else f"{k} = ?"
        for k in cols
    )
    await conn.execute(
        f"UPDATE sub_frame SET {set_clause}, filter_name_hint = CASE WHEN "  # nosec B608 - set_clause is built from a fixed internal column dict; every value is parameterized
        "filter_name_source = 'user' THEN filter_name_hint WHEN "
        "(CASE WHEN frame_type_source = 'user' THEN frame_type ELSE ? END) "
        "IN ('light', 'flat') THEN ? ELSE NULL END WHERE id = ?",
        (*cols.values(), frame_type, raw_hint, existing),
    )
    if replacing:
        return existing, False
    if _legacy_quality_unchanged(result, raw_header):
        await conn.execute(
            "UPDATE sub_frame SET quality_units = 'adu' WHERE id = ? "
            "AND quality_method IS NULL AND (hfr IS NOT NULL OR star_count IS NOT NULL "
            "OR median_adu IS NOT NULL OR background_adu IS NOT NULL "
            "OR snr_estimate IS NOT NULL OR quality_analyzed_at IS NOT NULL "
            "OR quality_status IS NOT NULL OR quality_error IS NOT NULL)",
            (existing,),
        )
    else:
        await conn.execute(
            "UPDATE sub_frame SET hfr = NULL, star_count = NULL, median_adu = NULL, "
            "background_adu = NULL, snr_estimate = NULL, quality_analyzed_at = NULL, "
            "quality_status = NULL, quality_error = NULL, quality_units = NULL "
            "WHERE id = ? AND quality_method IS NULL AND (hfr IS NOT NULL "
            "OR star_count IS NOT NULL OR median_adu IS NOT NULL "
            "OR background_adu IS NOT NULL OR snr_estimate IS NOT NULL "
            "OR quality_analyzed_at IS NOT NULL OR quality_status IS NOT NULL "
            "OR quality_error IS NOT NULL)",
            (existing,),
        )
    return existing, False


async def _upsert_processed(
    conn,
    project_id,
    run_id,
    result,
    meta,
    raw_header,
    frame_type,
    date_obs,
    counters,
) -> None:
    content_hash = result["content_hash"]
    existing, replacing = await _image_id(conn, project_id, result, "processed_image")
    # Masters carry no equipment identification, so the bandpass parsed from the
    # FILTER keyword (e.g. "Ha") is the filter the Masters tab shows. Only
    # lights/flats carry a filter; darks/bias stay NULL.
    line_name = None
    if frame_type in ("light", "flat"):
        line_name = canonicalize_line_name(raw_header.get("FILTER") or "")
    ncombine = (
        _as_int(meta.get("pi_ncombine"))
        or _as_int(raw_header.get("STACKCNT"))
        or _as_int(raw_header.get("NIMAGES"))
    )
    cols = {
        "image_kind": "master",
        "frame_type": frame_type,
        "line_name": line_name,
        "ncombine": ncombine,
        "total_exposure_seconds": _total_exposure(raw_header, ncombine),
        "date_obs_utc": date_obs,
        "image_width": _as_int(meta.get("image_width")),
        "image_height": _as_int(meta.get("image_height")),
        "fits_header_json": json.dumps(raw_header),
        "ingestion_run_id": run_id,
    }
    if existing is None:
        cols["project_id"] = project_id
        cols["content_hash"] = content_hash
        names = ", ".join(cols)
        placeholders = ", ".join("?" for _ in cols)
        cursor = await conn.execute(
            f"INSERT INTO processed_image ({names}) VALUES ({placeholders})",  # nosec B608 - column names from fixed internal dict, not user input
            tuple(cols.values()),
        )
        pid = cursor.lastrowid
        counters["inserted"] += 1
    else:
        if replacing:
            cols["content_hash"] = content_hash
        set_clause = ", ".join(f"{k} = ?" for k in cols)
        await conn.execute(
            f"UPDATE processed_image SET {set_clause} WHERE id = ?",  # nosec B608 - column names from fixed internal dict, not user input
            (*cols.values(), existing),
        )
        pid = existing
        counters["updated"] += 1
    await _link_file_location(conn, project_id, result, "processed", pid)


async def _link_file_location(conn, project_id, result, category, entity_id) -> None:
    # col is one of two literals chosen above — never user input.
    col = "sub_frame_id" if category == "sub_frame" else "processed_image_id"
    await conn.execute(
        "INSERT INTO file_location "  # nosec B608 - col is a fixed literal, not user input
        f"(project_id, path, category, {col}, file_hash, size_bytes, mtime, "
        "last_verified_status, last_verified_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'ok', datetime('now')) "
        "ON CONFLICT(project_id, path) DO UPDATE SET category = excluded.category, "
        "last_verified_status = 'ok', last_verified_at = excluded.last_verified_at, "
        "sub_frame_id = excluded.sub_frame_id, processed_image_id = excluded.processed_image_id, "
        "file_hash = excluded.file_hash, "
        "size_bytes = excluded.size_bytes, mtime = excluded.mtime",
        (
            project_id,
            result["path"],
            category,
            entity_id,
            result["content_hash"],
            result.get("size_bytes"),
            result.get("mtime"),
        ),
    )


async def _upsert_plain_location(conn, project_id, entry) -> None:
    await conn.execute(
        "INSERT INTO file_location (project_id, path, category, size_bytes, mtime) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(project_id, path) DO UPDATE SET category = excluded.category, "
        "size_bytes = excluded.size_bytes, mtime = excluded.mtime",
        (project_id, entry.path, entry.category, entry.size_bytes or None, entry.mtime),
    )


async def _reclassify_dark_flats(conn, project_id: int, previous_dark_flats: set[int]) -> None:
    """Promote ``dark`` frames that are actually dark-flats to ``dark_flat``.

    Capture software (notably ASIAir) labels dark-flats just ``IMAGETYP=DARK`` —
    indistinguishable from real darks by header alone. The distinguishing signal is
    exposure: a dark-flat is shot at the *flats'* exposure, not the lights'. So a
    dark is reclassified ``dark_flat`` when some flat's exposure is within ±20 %
    (0.8–1.25×) of it AND no light is within that range.

    The tolerance matters: ASIAir flats are *auto-exposed* (e.g. 2.208 s) while the
    matching dark-flats use the nominal setting (2.2 s), so exact equality misses
    them — but flats (seconds) and lights (minutes) are ~100× apart, so a loose
    ratio never confuses the two. Project-scoped and idempotent. Real darks (which
    match the lights' exposure) and master darks (``processed_image``) are untouched.

    Frames whose ``frame_type_source`` is ``'user'`` are skipped (migration 0043):
    this pass runs on every scan, so without the guard it would silently revert a
    manual correction.
    """
    await conn.execute(
        "UPDATE sub_frame SET frame_type = 'dark_flat' WHERE id IN ("
        "  SELECT sf.id FROM sub_frame sf "
        "  WHERE sf.project_id = ? AND sf.frame_type = 'dark' AND sf.exposure_seconds > 0 "
        "    AND sf.frame_type_source = 'auto' "
        "    AND EXISTS ("
        "      SELECT 1 FROM sub_frame f "
        "      WHERE f.project_id = ? AND f.frame_type = 'flat' "
        "        AND f.exposure_seconds BETWEEN sf.exposure_seconds * 0.8 "
        "                                   AND sf.exposure_seconds * 1.25) "
        "    AND NOT EXISTS ("
        "      SELECT 1 FROM sub_frame l "
        "      WHERE l.project_id = ? AND l.frame_type = 'light' "
        "        AND l.exposure_seconds BETWEEN sf.exposure_seconds * 0.8 "
        "                                   AND sf.exposure_seconds * 1.25)"
        ")",
        (project_id, project_id, project_id),
    )
    # Compare the final classification with the pre-scan type. A header dark
    # promoted back to dark-flat has the same effective type as before.
    cursor = await conn.execute(
        "SELECT id, frame_type FROM sub_frame WHERE project_id = ? "
        "AND frame_type_source = 'auto' AND frame_type IN ('dark', 'dark_flat') "
        "AND (quality_analyzed_at IS NOT NULL OR quality_status IS NOT NULL "
        "OR quality_error IS NOT NULL OR hfr IS NOT NULL OR star_count IS NOT NULL "
        "OR snr_estimate IS NOT NULL)",
        (project_id,),
    )
    changed = [
        (row["id"],)
        for row in await cursor.fetchall()
        if (row["id"] in previous_dark_flats) != (row["frame_type"] == "dark_flat")
    ]
    await conn.executemany(
        f"UPDATE sub_frame SET {_CLEAR_STAR_RESULTS} WHERE id = ?",  # nosec B608 - fixed columns
        changed,
    )


async def _project_display_tz(conn, project_id: int) -> str:
    """The IANA timezone for displaying dates: the project location's *display*
    timezone (``location.timezone``), or UTC if the project has no location."""
    cursor = await conn.execute(
        "SELECT l.timezone FROM project p LEFT JOIN location l ON l.id = p.location_id "
        "WHERE p.id = ?",
        (project_id,),
    )
    row = await cursor.fetchone()
    return (row["timezone"] if row and row["timezone"] else None) or "UTC"


# ── Catalog (read-only) ───────────────────────────────────────────────────────


@router.get("/{project_id}/catalog/summary", response_model=CatalogSummary)
async def catalog_summary(project_id: int) -> CatalogSummary:
    async with get_db() as conn:
        await get_or_404(conn, "project", project_id, "Project")
        s = CatalogSummary()
        cursor = await conn.execute(
            "SELECT frame_type, COUNT(*) AS n FROM sub_frame "
            "WHERE project_id = ? GROUP BY frame_type",
            (project_id,),
        )
        by_type = {row["frame_type"]: row["n"] for row in await cursor.fetchall()}
        s.lights = by_type.get("light", 0)
        s.darks = by_type.get("dark", 0)
        s.flats = by_type.get("flat", 0)
        s.bias = by_type.get("bias", 0)
        s.dark_flats = by_type.get("dark_flat", 0)
        s.unknown_frames = by_type.get("unknown", 0)

        s.processed = await _count(
            conn, "SELECT COUNT(*) FROM processed_image WHERE project_id = ?", (project_id,)
        )
        s.sessions = await _count(
            conn, "SELECT COUNT(*) FROM session WHERE project_id = ?", (project_id,)
        )
        # Non-frame file counts (pxiproject/log/other) — each project owns its
        # file_location rows, so scope is a plain project_id match.
        cursor = await conn.execute(
            "SELECT category, COUNT(*) AS n FROM file_location "
            "WHERE project_id = ? GROUP BY category",
            (project_id,),
        )
        cat = {row["category"]: row["n"] for row in await cursor.fetchall()}
        s.pxiprojects = cat.get("pxiproject", 0)
        s.logs = cat.get("log", 0)
        s.other = cat.get("other", 0)
        s.uncataloged = await _count(
            conn, "SELECT COUNT(*) FROM uncataloged_file WHERE project_id = ?", (project_id,)
        )
        s.total_files = (
            s.lights
            + s.darks
            + s.flats
            + s.bias
            + s.dark_flats
            + s.unknown_frames
            + s.processed
            + s.pxiprojects
            + s.logs
            + s.other
        )
        return s


@router.get("/{project_id}/catalog/uncataloged", response_model=UncatalogedList)
async def catalog_uncataloged(project_id: int) -> UncatalogedList:
    async with get_db() as conn:
        await get_or_404(conn, "project", project_id, "Project")
        timezone = await _project_display_tz(conn, project_id)
        cursor = await conn.execute(
            """
            SELECT uf.id, uf.path, uf.reason, uf.message, uf.detected_at,
                   EXISTS (
                       SELECT 1 FROM file_location fl
                       WHERE fl.project_id = uf.project_id AND fl.path = uf.path
                   ) AS cataloged_earlier
            FROM uncataloged_file uf
            WHERE uf.project_id = ?
            ORDER BY uf.detected_at DESC, uf.path
            """,
            (project_id,),
        )
        files = []
        for row in await cursor.fetchall():
            value = row_to_dict(row)
            value["cataloged_earlier"] = bool(value["cataloged_earlier"])
            files.append(UncatalogedFile(**value))
        return UncatalogedList(timezone=timezone, files=files)


@router.get("/{project_id}/catalog/frames", response_model=CatalogFramesPage)
async def catalog_frames(
    project_id: int,
    limit: int = Query(default=500, ge=1, le=100000),
    offset: int = Query(default=0, ge=0),
    frame_type: str | None = Query(default=None, description="Filter by frame_type"),
    filter_name: str | None = Query(default=None, description="Filter by filter name (pill)"),
    filter_missing: bool = Query(default=False, description="Filter to frames with no filter name"),
    sort: str | None = Query(default=None, description=f"One of {sorted(_FRAME_SORTS)}"),
) -> CatalogFramesPage:
    # Optional frame_type filter (drives the count-pill filtering in the UI) and
    # filter-name scope (clicking a Lights/Flats filter pill, matching the same
    # filter_name_hint the pills are grouped by).
    if filter_name is not None and filter_missing:
        raise HTTPException(
            status_code=422, detail="Choose filter_name or filter_missing, not both."
        )
    scope, scope_params = _frame_scope(frame_type, filter_name, filter_missing)
    # An explicit sort wins; otherwise keep the per-tab default. Flats are
    # organised per-filter (you match flats to lights by filter), so sort by filter
    # first. Lights/calibration sort by path so raw vs per-stage outputs bunch
    # together; date_obs is the within-group tiebreak.
    if sort and sort in _FRAME_SORTS:
        order_clause = _FRAME_SORTS[sort]
    elif frame_type == "flat":
        order_clause = "ORDER BY sf.filter_name_hint, fl.path, sf.date_obs_utc, sf.id"
    else:
        order_clause = "ORDER BY fl.path, sf.date_obs_utc, sf.id"
    async with get_db() as conn:
        await get_or_404(conn, "project", project_id, "Project")
        total = await _count(
            conn,
            "SELECT COUNT(*) FROM sub_frame sf "
            # nosec B608 - clauses are fixed literals; values are parameterized
            f"WHERE sf.project_id = ?{scope}",
            (project_id, *scope_params),
        )
        cursor = await conn.execute(
            _FRAME_SELECT
            # nosec B608 - clauses are fixed literals; values are parameterized
            + f"WHERE sf.project_id = ?{scope} "
            f"GROUP BY sf.id {order_clause} LIMIT ? OFFSET ?",
            (project_id, *scope_params, limit, offset),
        )
        frame_rows = await cursor.fetchall()
        night_tz = await project_geo_timezone(conn, project_id)
        rows = [_catalog_frame(row_to_dict(r), night_tz) for r in frame_rows]
        tz = await _project_display_tz(conn, project_id)
        return CatalogFramesPage(rows=rows, total=total, timezone=tz)


@router.post("/{project_id}/catalog/delete", response_model=CatalogDeleteResult)
async def catalog_delete(project_id: int, body: CatalogDeleteRequest) -> CatalogDeleteResult:
    """Remove items from this project's catalog. Files on disk are never touched.

    **A re-scan of a still-bound source folder will catalog these again** — the
    catalog is a view of what is under the bound folders, and nothing records
    that you removed something. That is the deliberate, documented behaviour, not
    an oversight: the UI says so before you confirm. To keep files out for good,
    unbind the folder or move them out of it.

    Deleting a sub frame or a processed image takes its file locations with it.
    Deleting a plain file removes only that row; if it was the last location of a
    sub or master, the orphan sweep drops that too.
    """
    if not (body.sub_frame_ids or body.processed_image_ids or body.file_ids):
        raise HTTPException(status_code=422, detail="Nothing to delete")

    result = CatalogDeleteResult()
    async with get_db() as conn:
        await conn.execute("PRAGMA foreign_keys = ON")
        await get_or_404(conn, "project", project_id, "Project")

        for ids, table, field in (
            (body.sub_frame_ids, "sub_frame", "sub_frames"),
            (body.processed_image_ids, "processed_image", "processed_images"),
        ):
            if not ids:
                continue
            marks = ",".join("?" * len(ids))
            # Scoped to the project on both statements: an id from another
            # project must not be deletable by sending it here.
            await conn.execute(
                # only the placeholder count is interpolated; ids are parameterized
                f"DELETE FROM file_location WHERE project_id = ? AND {table}_id IN ({marks})",  # nosec B608
                (project_id, *ids),
            )
            cursor = await conn.execute(
                # only the placeholder count is interpolated; ids are parameterized
                f"DELETE FROM {table} WHERE project_id = ? AND id IN ({marks})",  # nosec B608
                (project_id, *ids),
            )
            setattr(result, field, cursor.rowcount)

        if body.file_ids:
            marks = ",".join("?" * len(body.file_ids))
            cursor = await conn.execute(
                # only the placeholder count is interpolated; ids are parameterized
                f"DELETE FROM file_location WHERE project_id = ? AND id IN ({marks})",  # nosec B608
                (project_id, *body.file_ids),
            )
            result.files = cursor.rowcount
            await _sweep_orphan_images(conn, project_id)

        # Removing frames can empty a session and can change which folder a
        # surviving frame's rig comes from, so let the single owner settle all three.
        await assign_rigs_and_sessions(
            conn, project_id, await project_geo_timezone(conn, project_id)
        )
        await refresh_auto_sessions(
            conn, project_id, tz_name=await project_geo_timezone(conn, project_id)
        )
        await conn.commit()

    logger.info(
        "%s project %d deleted: subs=%d masters=%d files=%d",
        _LOG_PREFIX,
        project_id,
        result.sub_frames,
        result.processed_images,
        result.files,
    )
    return result


# Prefer a verified copy, then an unverified legacy location, then an offline
# one. Use the same row for path and size, including on paginated listings.
_LOCATION_ORDER = (
    "CASE WHEN last_verified_status = 'ok' THEN 0 "
    "WHEN last_verified_status IS NULL THEN 1 ELSE 2 END, id"
)
_FRAME_LOCATION = (
    "LEFT JOIN file_location fl ON fl.id = (SELECT id FROM file_location "  # nosec B608 - constant order
    f"WHERE sub_frame_id = sf.id ORDER BY {_LOCATION_ORDER} LIMIT 1) "
)
_MASTER_LOCATION = (
    "LEFT JOIN file_location fl ON fl.id = (SELECT id FROM file_location "  # nosec B608 - constant order
    f"WHERE processed_image_id = pi.id ORDER BY {_LOCATION_ORDER} LIMIT 1) "
)


# ── Frame quality analysis (v0.41.3) ──────────────────────────────────────────
#
# A full pass over a real library is 210 GB and several minutes, so the run is
# driven by the client: it fetches the pending ids once, then POSTs them back in
# batches. Each batch is an ordinary short request. Progress, cancel and
# resume-where-it-stopped all fall out of that for free, and the app keeps its
# "all work is request-driven, no background tasks" property.


def _frame_scope(
    frame_type: str | None,
    filter_name: str | None,
    filter_missing: bool = False,
) -> tuple[str, tuple]:
    """Build the WHERE fragment + params selecting the frames in scope.

    Shared by the listing, the quality-pending count and the quality summary so
    the three can never disagree about what "this tab, this filter pill" means.
    The frame-type vocabulary comes from ``FrameTypeName`` rather than a literal,
    so adding a frame type reaches every caller.
    """
    clause = ""
    params: tuple = ()
    if frame_type in get_args(FrameTypeName):
        clause += " AND sf.frame_type = ?"
        params += (frame_type,)
    if filter_name:
        clause += " AND sf.filter_name_hint = ?"
        params += (filter_name,)
    if filter_missing:
        clause += " AND sf.filter_name_hint IS NULL"
    return clause, params


@router.get("/{project_id}/catalog/analyze/pending", response_model=QualityPending)
async def catalog_analyze_pending(
    project_id: int,
    frame_type: str | None = Query(default=None, description="Scope to one frame_type"),
    filter_name: str | None = Query(default=None, description="Scope to one filter pill"),
    filter_missing: bool = Query(default=False, description="Scope to missing filter names"),
    force: bool = Query(default=False, description="Include already-analyzed frames"),
) -> QualityPending:
    """The frames awaiting quality analysis, as one ordered id list.

    Returns the whole list rather than a page — the client batches it locally, so
    progress is exact and there is no re-querying a target that moves as rows are
    analyzed underneath it.
    """
    if filter_name is not None and filter_missing:
        raise HTTPException(
            status_code=422, detail="Choose filter_name or filter_missing, not both."
        )
    scope, scope_params = _frame_scope(frame_type, filter_name, filter_missing)
    pending_clause = "" if force else " AND sf.quality_analyzed_at IS NULL"
    async with get_db() as conn:
        await get_or_404(conn, "project", project_id, "Project")
        total = await _count(
            conn,
            # clauses are fixed literals; values are parameterized
            f"SELECT COUNT(*) FROM sub_frame sf WHERE sf.project_id = ?{scope}",  # nosec B608
            (project_id, *scope_params),
        )
        cursor = await conn.execute(
            "SELECT sf.id FROM sub_frame sf "
            f"{_FRAME_LOCATION}"
            # nosec B608 - clauses are fixed literals; values are parameterized
            f"WHERE sf.project_id = ?{scope}{pending_clause} "
            "GROUP BY sf.id ORDER BY fl.path, sf.date_obs_utc, sf.id",
            (project_id, *scope_params),
        )
        ids = [int(r[0]) for r in await cursor.fetchall()]
        return QualityPending(frame_ids=ids, total=total)


@router.get("/{project_id}/catalog/analyze/summary", response_model=QualityCounts)
async def catalog_analyze_summary(
    project_id: int,
    frame_type: str | None = Query(default=None, description="Scope to one frame_type"),
    filter_name: str | None = Query(default=None, description="Scope to one filter pill"),
    filter_missing: bool = Query(default=False, description="Scope to missing filter names"),
) -> QualityCounts:
    """How much of this scope has been analyzed, for the Analyze button's label.

    Counts only — the button needs to distinguish "nothing measured yet" from
    "12 new frames since last time" from "all done, offer a re-run", and pulling
    the full pending id list on every tab switch just to length it would ship
    ~20 KB of ints for a number.
    """
    if filter_name is not None and filter_missing:
        raise HTTPException(
            status_code=422, detail="Choose filter_name or filter_missing, not both."
        )
    scope, scope_params = _frame_scope(frame_type, filter_name, filter_missing)
    async with get_db() as conn:
        await get_or_404(conn, "project", project_id, "Project")
        cursor = await conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN sf.quality_analyzed_at IS NOT NULL THEN 1 ELSE 0 END) AS analyzed, "
            "SUM(CASE WHEN sf.quality_status = 'unreadable' THEN 1 ELSE 0 END) AS unreadable "
            # nosec B608 - clauses are fixed literals; values are parameterized
            f"FROM sub_frame sf WHERE sf.project_id = ?{scope}",
            (project_id, *scope_params),
        )
        row = row_to_dict(await cursor.fetchone())
    total = int(row["total"] or 0)
    analyzed = int(row["analyzed"] or 0)
    return QualityCounts(
        total=total,
        analyzed=analyzed,
        pending=total - analyzed,
        unreadable=int(row["unreadable"] or 0),
    )


@router.post(
    "/{project_id}/catalog/analyze",
    response_model=QualityAnalyzeResult,
    dependencies=[Depends(admit_work)],
)
async def catalog_analyze(
    project_id: int,
    body: QualityAnalyzeRequest,
) -> QualityAnalyzeResult:
    """Compute quality metrics for one batch of frames.

    Star metrics are computed for lights only; ADU stats for every frame type.
    Every frame touched gets ``quality_analyzed_at`` set — including one that
    could not be read — so a file on an unmounted volume is reported once rather
    than retried on every subsequent run.
    """
    global _last_analyze_batch_end
    if _ANALYZE_LOCK.locked():
        raise HTTPException(status_code=409, detail="A frame analysis is already running")
    try:
        async with _ANALYZE_LOCK:
            return await _run_analyze(project_id, body)
    finally:
        _last_analyze_batch_end = time.monotonic()


async def _run_analyze(project_id: int, body: QualityAnalyzeRequest) -> QualityAnalyzeResult:
    settings = await get_settings()
    n_workers = effective_worker_count(settings.max_worker_cores)
    result = QualityAnalyzeResult()

    async with get_db() as conn:
        await get_or_404(conn, "project", project_id, "Project")
        placeholders = ",".join("?" * len(body.frame_ids))
        cursor = await conn.execute(
            "SELECT sf.id, sf.content_hash, sf.frame_type, sf.quality_analyzed_at, "  # nosec B608
            "fl.path, sf.median_adu, sf.background_adu, sf.hfr, sf.star_count, sf.snr_estimate, "
            "(SELECT json_group_array(path) FROM (SELECT path FROM file_location "
            f"WHERE sub_frame_id = sf.id ORDER BY {_LOCATION_ORDER})) AS paths "
            "FROM sub_frame sf "
            f"{_FRAME_LOCATION}"
            # nosec B608 - only the id placeholder count is interpolated
            f"WHERE sf.project_id = ? AND sf.id IN ({placeholders}) "
            "GROUP BY sf.id",
            (project_id, *body.frame_ids),
        )
        rows = [row_to_dict(r) for r in await cursor.fetchall()]

        todo: list[dict] = []
        for row in rows:
            if row["quality_analyzed_at"] and not body.force:
                result.skipped += 1
                continue
            if not row["path"]:
                # Cataloged with no file_location row — nothing to open. Mark it so
                # it leaves the queue instead of coming back every run.
                if await _write_quality(conn, row, None, "unreadable", "No file path on record"):
                    result.unreadable += 1
                    if len(result.errors) < 20:
                        result.errors.append(f"Frame {row['id']}: No file path on record")
                else:
                    result.skipped += 1
                continue
            todo.append(row)

        if todo:
            parsed = await _analyze_in_pool(todo, n_workers)
            for row, out in zip(todo, parsed, strict=True):
                error = out.get("error")
                status = "unreadable" if error else out["status"]
                if not await _write_quality(conn, row, None if error else out, status, error):
                    result.skipped += 1
                    continue
                if error:
                    result.unreadable += 1
                    if len(result.errors) < 20:
                        result.errors.append(f"{out['path']}: {out['error']}")
                    continue
                if out["status"] == "no_stars":
                    result.no_stars += 1
                result.analyzed += 1

        await conn.commit()

    logger.info(
        "%s project %d: analyzed=%d no_stars=%d unreadable=%d skipped=%d",
        _QUALITY_PREFIX,
        project_id,
        result.analyzed,
        result.no_stars,
        result.unreadable,
        result.skipped,
    )
    return result


async def _analyze_in_pool(todo: list[dict], n_workers: int) -> list[dict]:
    """Fan the batch out across a per-run ProcessPool.

    Per-run, never a module global: a long-lived spawn pool leaves worker
    processes alive that wedge ``uvicorn --reload`` (CLAUDE.md). A single frame
    or a single-core setting parses inline, skipping the IPC entirely.
    """
    args = [
        (json.loads(row["paths"]), row["content_hash"], wants_stars(row["frame_type"]))
        for row in todo
    ]
    if n_workers <= 1 or len(args) == 1:
        return [_analyze_copies(*item) for item in args]
    pool = make_pool(n_workers)
    with child_processes.registered_pool(pool):
        try:
            loop = asyncio.get_running_loop()
            futures = [loop.run_in_executor(pool, _analyze_copies, *item) for item in args]
            return list(await asyncio.gather(*futures))
        finally:
            pool.shutdown(wait=True, cancel_futures=True)


def _file_state(path: str) -> tuple[int, int, int, int]:
    """Identify the file on disk that holds ``path``: itself, or its archive."""
    info = Path(path.split("::", 1)[0]).stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _analyze_copies(paths: list[str], content_hash: str, with_stars: bool) -> dict:
    """Measure the first copy that still holds this frame.

    A recorded path may since have been given to another file, so check the
    contents before measuring them as this frame's.
    """
    first_error = None
    for path in paths:
        changed = {"path": path, "error": "The file has changed. Re-scan its folder."}
        try:
            # A sync could swap the file between the two reads.
            before = _file_state(path)
            if path_content_hash(path) == content_hash:
                result = analyze_frame_file(path, with_stars)
                if not result.get("error") and _file_state(path) != before:
                    result = changed
            else:
                result = changed
        except Exception as exc:  # noqa: BLE001 - try the other copies
            result = {"path": path, "error": f"{type(exc).__name__}: {exc}"}
        if not result.get("error"):
            return result
        if first_error is None:
            first_error = result
    return first_error or {"path": "", "error": "No file path on record"}


async def _write_quality(
    conn,
    frame: dict,
    out: dict | None,
    status: str,
    error: str | None,
) -> bool:
    """Persist one frame's outcome, retaining previous measurements on read failure.

    ``updated_at`` is set explicitly on purpose. ``trg_sub_frame_updated_at`` fires
    only ``WHEN NEW.updated_at = OLD.updated_at``, so writing it here suppresses the
    trigger's second, recursive UPDATE — one statement per frame instead of two,
    over a pass that touches thousands of rows. Don't "simplify" it away.
    """
    if error and any(
        frame[key] is not None
        for key in ("median_adu", "background_adu", "hfr", "star_count", "snr_estimate")
    ):
        cursor = await conn.execute(
            "SELECT 1 FROM sub_frame WHERE id = ? AND content_hash = ? AND frame_type = ?",
            (frame["id"], frame["content_hash"], frame["frame_type"]),
        )
        return await cursor.fetchone() is not None

    # A scan or correction can change the pixels or star analysis scope mid-batch.
    cursor = await conn.execute(
        "UPDATE sub_frame SET hfr = ?, star_count = ?, median_adu = ?, "
        "background_adu = ?, snr_estimate = ?, quality_status = ?, "
        "quality_error = ?, quality_method = 2, quality_units = ?, "
        "quality_analyzed_at = datetime('now'), "
        "updated_at = datetime('now') WHERE id = ? AND content_hash = ? AND frame_type = ?",
        (
            out["hfr"] if out else None,
            out["star_count"] if out else None,
            out["median_adu"] if out else None,
            out["background_adu"] if out else None,
            out["snr_estimate"] if out else None,
            status,
            error,
            out.get("quality_units") if out else None,
            frame["id"],
            frame["content_hash"],
            frame["frame_type"],
        ),
    )
    return cursor.rowcount == 1


def _require_correction(body: FrameCorrection) -> None:
    """422 unless the body actually asks for something.

    Stated as "did you send a correctable field?" rather than "is anything left
    after removing the non-correctable ones?" — the subtractive form silently
    stops guarding the moment a new bulk-only field is added.
    """
    if not (body.model_fields_set & set(get_args(CorrectableField))) and not body.reset_to_auto:
        raise HTTPException(status_code=422, detail="No correction fields provided")


def _header_filter_name(fits_header_json: str | None) -> str | None:
    """The FILTER value a frame would get from a fresh scan.

    Reads the stored header rather than the file on disk, so a correction works on
    a frame whose source volume is offline, and routes through the same
    ``extract_metadata`` normalization the ingest uses so the two can't disagree.
    """
    if not fits_header_json:
        return None
    try:
        header = json.loads(fits_header_json)
    except _COERCE_ERRORS:  # JSONDecodeError subclasses ValueError
        return None
    return _as_str(extract_metadata(header).get("filter_name"))


async def _automatic_filter_name(conn, frame, frame_type: str) -> str | None:
    if frame_type not in ("light", "flat"):
        return None
    header_name = _header_filter_name(frame["fits_header_json"])
    if header_name is not None:
        return header_name
    if frame["file_metadata_json"] is None or frame["rig_id"] is None:
        return None
    cursor = await conn.execute(
        "SELECT f.model_name FROM rig r LEFT JOIN filter f ON f.id = r.single_filter_id "
        "WHERE r.id = ?",
        (frame["rig_id"],),
    )
    row = await cursor.fetchone()
    return row["model_name"] if row is not None else None


async def _apply_correction(conn, project_id: int, frame_id: int, body: FrameCorrection) -> None:
    """Apply one classification correction. Caller owns the transaction.

    Shared by the single-frame and bulk endpoints so the two can never drift.
    """
    cursor = await conn.execute(
        "SELECT id, frame_type, frame_type_source, filter_name_source, fits_header_json, "
        "file_metadata_json, rig_id FROM sub_frame WHERE id = ? AND project_id = ?",
        (frame_id, project_id),
    )
    frame = await cursor.fetchone()
    if frame is None:
        raise HTTPException(status_code=404, detail=f"Frame {frame_id} not found")

    sent = body.model_fields_set
    updates: dict[str, object] = {}

    if "frame_type" in sent:
        if body.frame_type is None:
            raise HTTPException(status_code=422, detail="frame_type cannot be null")
        updates["frame_type"] = body.frame_type
        updates["frame_type_source"] = "user"
        if body.frame_type != frame["frame_type"]:
            # Median and background still apply, but star analysis depends on type.
            updates.update(dict.fromkeys(_STAR_RESULTS))
        # filter_name_hint follows the corrected type in BOTH directions: a frame
        # corrected to a calibration type loses it (only lights and flats carry a
        # filter), and one corrected back to light/flat gets the header's FILTER
        # again. A one-way null would strand the frame with no filter forever, and
        # matching_flats joins on this column.
        if frame["filter_name_source"] == "auto" and "filter" not in sent:
            updates["filter_name_hint"] = await _automatic_filter_name(conn, frame, body.frame_type)

    if "filter" in sent:
        updates["filter_name_hint"] = body.filter
        updates["filter_name_source"] = "user"

    for f in body.reset_to_auto:
        updates["filter_name_source" if f == "filter" else f"{f}_source"] = "auto"
        if f == "filter":
            effective_type = updates.get("frame_type", frame["frame_type"])
            updates["filter_name_hint"] = await _automatic_filter_name(
                conn, frame, str(effective_type)
            )

    if not updates:
        return
    set_clause = ", ".join(f"{k} = ?" for k in updates)
    await conn.execute(
        f"UPDATE sub_frame SET {set_clause} WHERE id = ?",  # nosec B608 - column names from a fixed internal allow-list, not user input
        (*updates.values(), frame_id),
    )


@router.patch("/{project_id}/catalog/frames/{frame_id}/classification", response_model=CatalogFrame)
async def correct_frame_classification(
    project_id: int, frame_id: int, body: FrameCorrection
) -> CatalogFrame:
    """Manually correct a frame's type.

    The type is re-derived by the ingest pipeline on every scan, so a correction
    marks ``frame_type_source = 'user'`` and the pass skips it (migration 0043).
    """
    _require_correction(body)

    async with get_db() as conn:
        await conn.execute("PRAGMA foreign_keys = ON")
        await get_or_404(conn, "project", project_id, "Project")
        await _apply_correction(conn, project_id, frame_id, body)
        await refresh_auto_sessions(
            conn, project_id, tz_name=await project_geo_timezone(conn, project_id)
        )
        await conn.commit()
        cursor = await conn.execute(
            _FRAME_SELECT + "WHERE sf.id = ? GROUP BY sf.id",  # nosec B608 - fixed literal
            (frame_id,),
        )
        night_tz = await project_geo_timezone(conn, project_id)
        return _catalog_frame(row_to_dict(await cursor.fetchone()), night_tz)


@router.post(
    "/{project_id}/catalog/frames/bulk-classification", response_model=BulkCorrectionResult
)
async def bulk_correct_frames(project_id: int, body: BulkFrameCorrection) -> BulkCorrectionResult:
    """Apply one classification correction to several frames in a single transaction.

    All-or-nothing: an unknown or out-of-project frame id 404s and nothing commits.
    """
    _require_correction(body)

    async with get_db() as conn:
        await conn.execute("PRAGMA foreign_keys = ON")
        await get_or_404(conn, "project", project_id, "Project")
        for frame_id in body.frame_ids:
            await _apply_correction(conn, project_id, frame_id, body)
        await refresh_auto_sessions(
            conn, project_id, tz_name=await project_geo_timezone(conn, project_id)
        )
        await conn.commit()
        return BulkCorrectionResult(updated=len(body.frame_ids))


@router.get("/{project_id}/catalog/filter-summary", response_model=list[CatalogFilterStat])
async def catalog_filter_summary(
    project_id: int,
    frame_type: str = Query(..., description="light | flat"),
) -> list[CatalogFilterStat]:
    """Per-filter count + total exposure for a frame type (the Lights/Flats pills)."""
    if frame_type not in ("light", "flat"):
        raise HTTPException(status_code=422, detail="frame_type must be 'light' or 'flat'")
    async with get_db() as conn:
        await get_or_404(conn, "project", project_id, "Project")
        cursor = await conn.execute(
            "SELECT sf.filter_name_hint AS filter_name, "
            "COUNT(*) AS n, COALESCE(SUM(sf.exposure_seconds), 0) AS total "
            "FROM sub_frame sf "
            "WHERE sf.project_id = ? AND sf.frame_type = ? "
            "GROUP BY filter_name ORDER BY filter_name",
            (project_id, frame_type),
        )
        return [
            CatalogFilterStat(
                filter_name=row["filter_name"], count=row["n"], total_seconds=row["total"]
            )
            for row in await cursor.fetchall()
        ]


@router.get("/{project_id}/catalog/masters", response_model=CatalogMastersPage)
async def catalog_masters(
    project_id: int,
    limit: int = Query(default=500, ge=1, le=100000),
    offset: int = Query(default=0, ge=0),
) -> CatalogMastersPage:
    """Processed / stacked images (masters) for the project."""
    async with get_db() as conn:
        await get_or_404(conn, "project", project_id, "Project")
        total = await _count(
            conn,
            "SELECT COUNT(*) FROM processed_image WHERE project_id = ?",
            (project_id,),
        )
        cursor = await conn.execute(
            "SELECT pi.id, pi.image_kind, pi.frame_type, pi.line_name, "  # nosec B608 - fixed location join
            "pi.ncombine, pi.total_exposure_seconds, "
            "pi.image_width, pi.image_height, pi.date_obs_utc, "
            "fl.path AS path, fl.size_bytes AS file_size_bytes "
            "FROM processed_image pi "
            f"{_MASTER_LOCATION}"
            "WHERE pi.project_id = ? "
            "GROUP BY pi.id ORDER BY fl.path, pi.id LIMIT ? OFFSET ?",
            (project_id, limit, offset),
        )
        rows = [_catalog_master(row_to_dict(r)) for r in await cursor.fetchall()]
        tz = await _project_display_tz(conn, project_id)
        return CatalogMastersPage(rows=rows, total=total, timezone=tz)


@router.get("/{project_id}/catalog/others", response_model=CatalogOthersPage)
async def catalog_others(
    project_id: int,
    limit: int = Query(default=500, ge=1, le=100000),
    offset: int = Query(default=0, ge=0),
    unclassified_only: bool = Query(
        default=False,
        description="Only unknown-type sub frames — the ones a correction can act on",
    ),
) -> CatalogOthersPage:
    """Catch-all: PixInsight projects, logs, other files, and unknown-type subs.

    ``unclassified_only`` drops the non-frame files. They dominate the tab on a
    PixInsight-processed project — WBPP writes an ``.xnml`` and an ``.xdrz``
    beside every registered sub, so a few hundred subs become a couple of
    thousand rows here — and none of them can be given a frame type, because
    they aren't frames. The "N frames could not be classified" alert links
    straight to this filtered view; without it the user is told to find 2 rows
    among 1,256.
    """
    async with get_db() as conn:
        await get_or_404(conn, "project", project_id, "Project")
        # Non-frame files owned by this project + this project's unknown-type subs.
        file_rows = (
            []
            if unclassified_only
            else await (
                await conn.execute(
                    "SELECT id, category, path, size_bytes, mtime FROM file_location "
                    "WHERE project_id = ? AND category IN ('pxiproject', 'log', 'other') "
                    "ORDER BY category, path",
                    (project_id,),
                )
            ).fetchall()
        )
        unknown_rows = await (
            await conn.execute(
                "SELECT sf.id, sf.content_hash, sf.date_obs_utc, fl.path AS path "  # nosec B608 - fixed location join
                "FROM sub_frame sf "
                f"{_FRAME_LOCATION}"
                "WHERE sf.project_id = ? AND sf.frame_type = 'unknown' "
                "GROUP BY sf.id ORDER BY sf.id",
                (project_id,),
            )
        ).fetchall()
        tz = await _project_display_tz(conn, project_id)

    items = [_catalog_other_file(row_to_dict(r)) for r in file_rows]
    items += [
        CatalogOther(
            id=d["id"],
            thumbnail_version=d["content_hash"],
            kind="sub_frame",
            type_label="Unknown frame",
            path=d.get("path"),
            date=d.get("date_obs_utc"),
        )
        for d in (row_to_dict(r) for r in unknown_rows)
    ]
    total = len(items)
    return CatalogOthersPage(rows=items[offset : offset + limit], total=total, timezone=tz)


_OTHER_TYPE_LABELS = {"pxiproject": "PixInsight Project", "log": "Log", "other": "Other"}


def _catalog_master(d: dict) -> CatalogMaster:
    ft = d.get("frame_type")
    kind = (d.get("image_kind") or "master").capitalize()
    type_label = f"{kind}: {ft.replace('_', ' ').title()}" if ft else kind
    dims = None
    if d.get("image_width") and d.get("image_height"):
        dims = f"{d['image_width']}x{d['image_height']}"
    return CatalogMaster(
        id=d["id"],
        type_label=type_label,
        frame_type=ft,
        filter_name=d.get("line_name"),
        ncombine=d.get("ncombine"),
        total_exposure_seconds=d.get("total_exposure_seconds"),
        dimensions=dims,
        file_size_bytes=d.get("file_size_bytes"),
        date_obs_utc=d.get("date_obs_utc"),
        path=d.get("path"),
    )


def _catalog_other_file(d: dict) -> CatalogOther:
    return CatalogOther(
        id=d["id"],
        kind="file",
        type_label=_OTHER_TYPE_LABELS.get(d.get("category", ""), "Other"),
        path=d.get("path"),
        size_bytes=d.get("size_bytes"),
        date=d.get("mtime"),
    )


@router.get("/{project_id}/catalog/frames/{frame_id}/thumbnail")
async def catalog_frame_thumbnail(project_id: int, frame_id: int):
    """Small auto-stretched JPEG preview for one cataloged sub frame."""
    async with get_db() as conn:
        cursor = await conn.execute(
            "SELECT sf.content_hash, fl.path AS path "  # nosec B608 - fixed location join
            "FROM sub_frame sf "
            f"{_FRAME_LOCATION}"
            "WHERE sf.id = ? AND sf.project_id = ? "
            "LIMIT 1",
            (frame_id, project_id),
        )
        row = await cursor.fetchone()
    return await _serve_thumbnail(row)


@router.get("/{project_id}/catalog/masters/{master_id}/thumbnail")
async def catalog_master_thumbnail(project_id: int, master_id: int):
    """Small auto-stretched JPEG preview for one processed/master image."""
    async with get_db() as conn:
        cursor = await conn.execute(
            "SELECT pi.content_hash, fl.path AS path "  # nosec B608 - fixed location join
            "FROM processed_image pi "
            f"{_MASTER_LOCATION}"
            "WHERE pi.id = ? AND pi.project_id = ? "
            "LIMIT 1",
            (master_id, project_id),
        )
        row = await cursor.fetchone()
    return await _serve_thumbnail(row)


async def _serve_thumbnail(row):
    """Serve (cached or freshly-rendered) thumbnail bytes for a {content_hash, path} row.

    Decimates the raw array before rendering (cheap even for ~26 MP images), caches
    on disk by content hash (stable across DB recreation), and bounds concurrent
    first-time renders. Unreadable / missing → 404 (the grid shows no preview, never
    a 500). Render is pure-numpy (mlx is not thread-safe — see catalog_thumbnail).
    """
    if row is None or not row["path"]:
        raise HTTPException(status_code=404, detail="No file for this item")

    candidates = _thumbnail_candidates(_thumb_cache_dir(), row["content_hash"], DEFAULT_MAX_PX)
    cache_path = candidates[0]
    if cache_path.is_file():
        return FileResponse(cache_path, media_type="image/jpeg")

    older = next((path for path in candidates[1:] if path.is_file()), None)
    if older is not None:
        cached = await _read_thumbnail_generation(older, candidates)
        if cached is not None:
            path, body = cached
            if path != cache_path:
                _refresh_thumbnail_in_background(
                    cache_path,
                    row["content_hash"],
                    row["path"],
                    DEFAULT_MAX_PX,
                )
            return Response(content=body, media_type="image/jpeg")

    async with _THUMB_SEM:
        if cache_path.is_file():  # another request rendered it while we waited
            return FileResponse(cache_path, media_type="image/jpeg")
        try:
            data = await asyncio.to_thread(render_thumbnail_bytes, row["path"], DEFAULT_MAX_PX)
        except Exception as exc:  # noqa: BLE001 - unreadable source → no preview, not a 500
            logger.info("%s thumbnail render failed for %s: %s", _LOG_PREFIX, row["path"], exc)
            raise HTTPException(status_code=404, detail="Could not render thumbnail") from exc
        if _write_cache_atomic(cache_path, data):
            _delete_older_thumbnail_generations(
                cache_path.parent,
                row["content_hash"],
                DEFAULT_MAX_PX,
            )
    return Response(content=data, media_type="image/jpeg")


def _thumbnail_candidates(cache_dir: Path, digest: str, max_px: int) -> list[Path]:
    """Return catalog-thumbnail generations newest first."""
    stem = f"{digest}_{max_px}"
    paths = [cache_dir / f"{stem}_v{THUMB_RENDER_VERSION}.jpg"]
    paths.extend(
        cache_dir / f"{stem}_v{version}.jpg" for version in range(THUMB_RENDER_VERSION - 1, 0, -1)
    )
    paths.append(cache_dir / f"{stem}.jpg")
    return paths


async def _read_thumbnail_generation(
    path: Path, candidates: list[Path]
) -> tuple[Path, bytes] | None:
    """Read a cached generation, retrying lookup once if refresh replaced it."""
    try:
        return path, await asyncio.to_thread(path.read_bytes)
    except FileNotFoundError:
        path = next((candidate for candidate in candidates if candidate.is_file()), None)
        if path is None:
            return None
        try:
            return path, await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError:
            return None


async def _refresh_thumbnail(
    cache_path: Path,
    digest: str,
    source_path: str,
    max_px: int,
) -> None:
    async with _THUMB_SEM:
        task = asyncio.current_task()
        if task is not None:
            _thumbnail_running.add(task)
        try:
            if cache_path.is_file():
                return
            data = await asyncio.to_thread(render_thumbnail_bytes, source_path, max_px)
            if _write_cache_atomic(cache_path, data):
                _delete_older_thumbnail_generations(cache_path.parent, digest, max_px)
        finally:
            if task is not None:
                _thumbnail_running.discard(task)


async def _background_thumbnail_wrapper(
    cache_path: Path,
    digest: str,
    source_path: str,
    max_px: int,
) -> None:
    with lease_workspace(workspace_identity()):
        try:
            await _refresh_thumbnail(cache_path, digest, source_path, max_px)
        except Exception as exc:  # noqa: BLE001 - refresh failures preserve the older file
            logger.info(
                "%s background thumbnail refresh failed for %s: %s",
                _LOG_PREFIX,
                source_path,
                exc,
            )
        finally:
            if _thumbnail_in_flight.get(cache_path) is asyncio.current_task():
                _thumbnail_in_flight.pop(cache_path, None)


def _refresh_thumbnail_in_background(
    cache_path: Path,
    digest: str,
    source_path: str,
    max_px: int,
) -> None:
    if cache_path in _thumbnail_in_flight:
        return
    task = create_workspace_task(
        _background_thumbnail_wrapper(cache_path, digest, source_path, max_px)
    )
    _thumbnail_in_flight[cache_path] = task


async def drain_background_thumbnail_refreshes(*, cancel_pending: bool = False) -> None:
    """Drain thumbnail refreshes, optionally cancelling queued work."""
    await drain_task_map(
        _thumbnail_in_flight,
        cancel_pending=cancel_pending,
        running=_thumbnail_running.copy(),
    )


def _write_cache_atomic(cache_path: Path, data: bytes) -> bool:
    """Write thumbnail bytes to the cache via a temp file + rename."""
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_bytes(data)
        tmp.replace(cache_path)
    except OSError as exc:  # caching is best-effort — serve the bytes regardless
        logger.warning("%s could not cache thumbnail %s: %s", _LOG_PREFIX, cache_path.name, exc)
        return False
    return True


def _delete_older_thumbnail_generations(cache_dir: Path, digest: str, max_px: int) -> None:
    """Remove exact older names for one catalog-thumbnail identity."""
    for path in _thumbnail_candidates(cache_dir, digest, max_px)[1:]:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning(
                "%s could not remove obsolete thumbnail %s",
                _LOG_PREFIX,
                path.name,
                exc_info=True,
            )


# Shared frame projection: the list endpoint and the single-frame refetch (after
# a correction) must return identical shapes.
#
# nosec B608 - the only interpolation is _PIXEL_SCALE_SQL, a module constant;
# every caller-supplied value is parameterized.
# Full-scale ADU for the frame's camera: 2^ADC - 1. NOT a constant 65535 — the
# ADC depth is a property of the camera, and a 12-bit body writes 0..4095 into a
# 16-bit file, so the container says nothing. Across one user's kit that can be
# 65535 (16-bit), 16383 (14-bit) and 4095 (12-bit) at once, which is why a bare
# ADU number can't be judged without it. NULL when the rig is untagged.
_FULL_SCALE_SQL = "CASE WHEN sen.adc_bit_depth > 0 THEN (1 << sen.adc_bit_depth) - 1 END"

_FRAME_SELECT = (
    "SELECT sf.id, sf.content_hash, sf.frame_type, sf.filter_name_hint, "
    "sf.object_hint, sf.exposure_seconds, sf.gain, sf.iso, sf.set_temp_c, "
    "sf.camera_temp_c, sf.binning_x, "
    "sf.binning_y, sf.image_width, sf.image_height, sf.date_obs_utc, sf.accepted, "
    "sf.frame_type_source, sf.frame_type_basis, sf.filter_name_source, sf.date_obs_source, "
    "sf.hfr, sf.star_count, sf.median_adu, sf.background_adu, sf.snr_estimate, "
    "sf.quality_status, sf.quality_analyzed_at, sf.quality_units, "
    "r.name AS rig_name, "
    f"{_PIXEL_SCALE_SQL} AS pixel_scale_arcsec, "  # nosec B608
    f"{_FULL_SCALE_SQL} AS full_scale_adu, "  # nosec B608
    "fl.path AS path, fl.size_bytes AS file_size_bytes "
    "FROM sub_frame sf "
    "LEFT JOIN rig r ON r.id = sf.rig_id "
    "LEFT JOIN sub_frame_equipment fe ON fe.sub_frame_id = sf.id "
    # Effective optics + sensor for the pixel scale above. All LEFT:
    # an untagged rig or an incomplete equipment record must not drop the frame.
    "LEFT JOIN telescope_configuration tc ON tc.id = fe.telescope_configuration_id "
    "LEFT JOIN camera cam ON cam.id = fe.camera_id "
    "LEFT JOIN sensor sen ON sen.id = cam.sensor_id "
    f"{_FRAME_LOCATION}"
)


def _catalog_frame(d: dict, night_tz: str | None) -> CatalogFrame:
    scale = d.get("pixel_scale_arcsec")
    binning = None
    if d.get("binning_x") and d.get("binning_y"):
        binning = f"{d['binning_x']}x{d['binning_y']}"
    try:
        night = observing_night(d["date_obs_utc"], night_tz) if d.get("date_obs_utc") else None
    except _OBSERVING_NIGHT_ERRORS:
        night = None
    return CatalogFrame(
        id=d["id"],
        thumbnail_version=d["content_hash"],
        kind="sub_frame",
        frame_type=d.get("frame_type"),
        path=d.get("path"),
        filter_name=d.get("filter_name_hint"),
        object_hint=d.get("object_hint"),
        exposure_seconds=d.get("exposure_seconds"),
        gain=d.get("gain"),
        iso=d.get("iso"),
        set_temp_c=d.get("set_temp_c"),
        camera_temp_c=d.get("camera_temp_c"),
        binning=binning,
        image_width=d.get("image_width"),
        image_height=d.get("image_height"),
        file_size_bytes=d.get("file_size_bytes"),
        date_obs_utc=d.get("date_obs_utc"),
        observing_night=night,
        accepted=bool(d["accepted"]) if d.get("accepted") is not None else None,
        rig_name=d.get("rig_name"),
        frame_type_source=d.get("frame_type_source"),
        frame_type_basis=d.get("frame_type_basis"),
        filter_name_source=d.get("filter_name_source"),
        date_obs_source=d.get("date_obs_source"),
        hfr=d.get("hfr"),
        star_count=d.get("star_count"),
        median_adu=d.get("median_adu"),
        background_adu=d.get("background_adu"),
        snr_estimate=d.get("snr_estimate"),
        quality_status=d.get("quality_status"),
        quality_analyzed_at=d.get("quality_analyzed_at"),
        quality_units=d.get("quality_units"),
        pixel_scale_arcsec=scale,
        full_scale_adu=d.get("full_scale_adu"),
        # Derived on read, never stored: re-tagging a folder's rig must change
        # this without re-measuring anything.
        hfr_arcsec=round(d["hfr"] * scale, 3) if d.get("hfr") and scale else None,
    )


# ── small coercion helpers ────────────────────────────────────────────────────


async def _count(conn, sql: str, params: tuple) -> int:
    cursor = await conn.execute(sql, params)
    row = await cursor.fetchone()
    return row[0] if row else 0


def _coerce_date_obs(meta: dict, fallback_mtime: str, geo_tz: str | None) -> tuple[str, str]:
    """Return capture time in UTC and the provenance of its timezone."""
    header = _as_str(meta.get("date_obs"))
    if header is not None:
        try:
            return _utc_iso(header, UTC), "header"
        except ValueError:
            pass

    captured = _as_str(meta.get("captured_local"))
    if captured is not None:
        offset_minutes = _as_int(meta.get("utc_offset_minutes"))
        if offset_minutes is not None:
            source = meta.get("time_source")
            provenance = "maker_note" if source == "maker_note" else "exif_offset"
            try:
                return _utc_iso(captured, timezone(timedelta(minutes=offset_minutes))), provenance
            except ValueError:
                pass
        if geo_tz:
            try:
                zone = ZoneInfo(geo_tz)
            except ZoneInfoNotFoundError:
                zone = None
            if zone is not None:
                try:
                    return _utc_iso(captured, zone), "estimated_project_zone"
                except ValueError:
                    pass
        # A naive datetime's astimezone() uses the computer's local timezone
        # rules for that date. Reusing today's fixed-offset tzinfo would shift
        # winter captures scanned in summer (and vice versa) by an hour.
        try:
            local_time = datetime.fromisoformat(captured.strip())
        except ValueError:
            pass
        else:
            return local_time.astimezone(UTC).isoformat(), "estimated_computer_zone"

    return _utc_iso(fallback_mtime, UTC), "file_time"


def _utc_iso(value: str, assumed_zone) -> str:
    text = value.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=assumed_zone)
    return parsed.astimezone(UTC).isoformat()


def _classification_folder_names(path: str, bound_folder: str) -> list[str]:
    """Folders eligible for name classification, nearest first and within scope."""
    path_left, path_sep, path_inner = path.partition("::")
    bound_left, bound_sep, bound_inner = bound_folder.partition("::")
    if path_sep and Path(path_left) == Path(bound_left):
        inner_parent = PurePosixPath(path_inner).parent
        if bound_sep and bound_inner:
            inner_bound = PurePosixPath(bound_inner)
            try:
                relative = inner_parent.relative_to(inner_bound)
            except ValueError:
                return []
            names = list(reversed(relative.parts))
            if inner_bound.name:
                names.append(inner_bound.name)
            return [name for name in names if name not in {"", "."}]

        names = list(reversed(inner_parent.parts))
        archive_name = Path(path_left).name
        for suffix in (".tar.gz", ".tar.bz2", ".tar.zst", ".tar", ".zip", ".7z"):
            if archive_name.lower().endswith(suffix):
                archive_name = archive_name[: -len(suffix)]
                break
        names.append(archive_name)
        return [name for name in names if name not in {"", "."}]

    file_parent = Path(path).parent
    bound = Path(bound_folder)
    try:
        relative = file_parent.relative_to(bound)
    except ValueError:
        return [bound.name] if bound.name else []
    names = list(reversed(relative.parts))
    if bound.name:
        names.append(bound.name)
    return names


def _legacy_quality_unchanged(result: dict, raw_header: dict) -> bool:
    """Whether the v0.54 measurement is byte-for-byte equivalent under v0.55."""
    if result.get("file_type") != "fits":
        return False
    try:
        return (
            int(raw_header.get("BITPIX")) == 16
            and float(raw_header.get("BZERO")) == 32768.0
            and float(raw_header.get("BSCALE", 1)) == 1.0
            and int(raw_header.get("NAXIS")) == 2
            and not _as_str(raw_header.get("BAYERPAT"))
            and not _as_str(raw_header.get("COLORTYP"))
        )
    except _COERCE_ERRORS:
        return False


def _as_str(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_float(value) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except _COERCE_ERRORS:
        return None


def _as_int(value) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except _COERCE_ERRORS:
        return None


def _total_exposure(raw_header: dict, ncombine: int | None) -> float | None:
    """Total integration time for a master (seconds).

    PixInsight writes the summed exposure as PCL:TotalExposureTime; otherwise fall
    back to single-frame EXPTIME × frames-combined when both are known.
    """
    direct = _as_float(raw_header.get("PCL:TotalExposureTime"))
    if direct:
        return direct
    exp = _as_float(raw_header.get("EXPTIME"))
    if exp and ncombine:
        return exp * ncombine
    return None
