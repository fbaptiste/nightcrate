"""Target Planner thumbnail cache.

Serves DSS2 Color JPEG thumbnails for DSOs from an LRU disk cache under
``APP_DIR/thumbnails/``. Misses return a lightweight placeholder and
enqueue a background render from HiPS tiles; the frontend
re-requests after a short delay and serves the cached image on the
retry.

Four variants share the cache:

    ``list``          180×180, object-framed
    ``detail``        800×800, object-framed, wide extent
    ``rig_framed``    180×180, fetched at the rig's FOV major axis; the
                      browser crops to the rig's aspect via ``object-fit``
    ``checklist``     800×600, object-framed for the Messier checklist

(The old ``fov_simulator`` variant was retired in v0.18.0 — the
simulator pulls from the DSO-agnostic ``sky_tile_cache`` now.)

Failures record a ``fetch_error`` row so repeated client polls don't
restart fetch storms upstream. Errors expire after a 10-minute backoff.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections.abc import AsyncIterator, Hashable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import aiosqlite
from astropy.wcs import WCS

from nightcrate.core.tasks import cancellation_safe_connection, drain_task_map
from nightcrate.db.session import create_workspace_task, lease_workspace, workspace_identity
from nightcrate.services import hips_tiles, image_cache

logger = logging.getLogger("nightcrate.thumbnails")

Variant = Literal["list", "detail", "rig_framed", "checklist"]

CHECKLIST_FRAMING_REVISION = 1

# ``rig_framed`` requires fov_major_deg + fov_minor_deg query params;
# the other variants reject those params as unused input.
_RIG_DEPENDENT: frozenset[Variant] = frozenset({"rig_framed"})

# 1×1 transparent PNG — small, valid, renders cleanly as a placeholder
# while the background fetch runs.
_PLACEHOLDER_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154785e63faffff3f0305000602020069b7c3c50000000049454e"
    "44ae426082"
)

_FETCH_ERROR_BACKOFF = timedelta(minutes=10)

# Cap how many cache-miss tasks can render at once. Waiting renders are admitted
# most-recently-requested first so pictures still visible in the UI move ahead
# of work left behind by scrolling or a rig change. The shared HiPS service
# applies the tighter CPU and upstream-request limits across both rendered-image
# caches.
_MAX_CONCURRENT_FETCHES = 8


@dataclass(slots=True)
class _GateEntry:
    key: Hashable
    recency: int
    future: asyncio.Future[None] | None
    active: bool
    acquired: bool = False


class _MostRecentRequestGate:
    """Bound concurrency while admitting the most recently touched waiter."""

    def __init__(self, capacity: int) -> None:
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self.capacity = capacity
        self.active_count = 0
        self._recency = 0
        self._entries: dict[Hashable, _GateEntry] = {}

    @property
    def waiting_count(self) -> int:
        return sum(not entry.active for entry in self._entries.values())

    def _next_recency(self) -> int:
        self._recency += 1
        return self._recency

    def schedule(self, key: Hashable) -> _GateEntry:
        """Reserve an immediate slot or add/refresh *key* as a waiter."""
        entry = self._entries.get(key)
        if entry is not None:
            if not entry.active:
                entry.recency = self._next_recency()
            return entry

        active = self.active_count < self.capacity
        future = None if active else asyncio.get_running_loop().create_future()
        entry = _GateEntry(
            key=key,
            recency=self._next_recency(),
            future=future,
            active=active,
        )
        self._entries[key] = entry
        if active:
            self.active_count += 1
        return entry

    def touch(self, key: Hashable) -> None:
        """Move a waiting key to the front without affecting active work."""
        entry = self._entries.get(key)
        if entry is not None and not entry.active:
            entry.recency = self._next_recency()

    async def _acquire(self, key: Hashable) -> _GateEntry:
        entry = self._entries.get(key)
        if entry is None:
            entry = self.schedule(key)
        if entry.acquired:
            raise RuntimeError(f"gate key already acquired: {key!r}")
        entry.acquired = True
        try:
            if entry.future is not None:
                await entry.future
        except BaseException:
            self._remove(entry)
            raise
        return entry

    def _remove(self, entry: _GateEntry) -> None:
        if self._entries.get(entry.key) is not entry:
            return
        self._entries.pop(entry.key)
        if entry.active:
            self.active_count -= 1
            self._admit_next()
        elif entry.future is not None and not entry.future.done():
            entry.future.cancel()

    def _admit_next(self) -> None:
        while self.active_count < self.capacity:
            waiting = [entry for entry in self._entries.values() if not entry.active]
            if not waiting:
                return
            entry = max(waiting, key=lambda candidate: candidate.recency)
            if entry.future is None or entry.future.cancelled():
                self._entries.pop(entry.key, None)
                continue
            entry.active = True
            self.active_count += 1
            entry.future.set_result(None)

    def abandon(self, entry: _GateEntry) -> None:
        """Remove the exact reservation owned by a task that has ended."""
        self._remove(entry)

    @asynccontextmanager
    async def slot(self, key: Hashable) -> AsyncIterator[None]:
        entry = await self._acquire(key)
        try:
            yield
        finally:
            self._remove(entry)


_fetch_gate = _MostRecentRequestGate(_MAX_CONCURRENT_FETCHES)


# ── Dataclasses ──────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ThumbnailDimensions:
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class ThumbnailResult:
    """What ``get_thumbnail`` returns to the API layer."""

    body: bytes
    content_type: str
    # "hit" → 200 with cached image; "placeholder" → 202 with a tiny PNG
    # while a fetch runs; "error" → 204 after the fetch-error backoff.
    status: Literal["hit", "placeholder", "error"]


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    rehydrated: int
    orphans_removed: int


@dataclass(frozen=True, slots=True)
class ChecklistRender:
    """Canonical, quantised description of a checklist survey render."""

    ra_e4: int
    dec_e4: int
    field_mdeg: int
    revision: int = CHECKLIST_FRAMING_REVISION
    width: int = 800
    height: int = 600

    @classmethod
    def for_object(
        cls,
        ra_deg: float,
        dec_deg: float,
        maj_axis_arcmin: float | None,
    ) -> ChecklistRender:
        field_deg = compute_angular_extent_deg(
            "checklist",
            dso_maj_axis_arcmin=maj_axis_arcmin,
        )
        return cls.for_field(ra_deg, dec_deg, field_deg)

    @classmethod
    def for_field(
        cls,
        ra_deg: float,
        dec_deg: float,
        field_deg: float,
    ) -> ChecklistRender:
        """Describe a checklist render at an explicit field width."""
        return cls(
            ra_e4=round(ra_deg * 10_000),
            dec_e4=round(dec_deg * 10_000),
            field_mdeg=round(field_deg * 1000),
            revision=CHECKLIST_FRAMING_REVISION,
        )

    @property
    def render_key(self) -> str:
        return (
            f"r{self.revision}_ra{self.ra_e4}_dec{self.dec_e4}_"
            f"f{self.field_mdeg}_{self.width}x{self.height}"
        )

    @property
    def file_name(self) -> str:
        return (
            f"ra{self.ra_e4}_dec{self.dec_e4}_checklist_"
            f"{self.width}x{self.height}_{self.field_mdeg}_{self.revision}.jpg"
        )

    @classmethod
    def from_file_name(cls, name: str) -> ChecklistRender | None:
        match = re.fullmatch(
            r"ra(?P<ra>-?\d+)_dec(?P<dec>-?\d+)_checklist_"
            r"(?P<width>\d+)x(?P<height>\d+)_"
            r"(?P<field>\d+)_(?P<revision>\d+)\.jpg",
            name,
        )
        if match is None:
            return None
        try:
            descriptor = cls(
                ra_e4=int(match.group("ra")),
                dec_e4=int(match.group("dec")),
                field_mdeg=int(match.group("field")),
                revision=int(match.group("revision")),
                width=int(match.group("width")),
                height=int(match.group("height")),
            )
        except TypeError, ValueError:
            return None
        return descriptor if descriptor.width > 0 and descriptor.height > 0 else None

    def wcs(self) -> WCS:
        return hips_tiles.thumbnail_wcs(
            self.ra_e4 / 10_000,
            self.dec_e4 / 10_000,
            self.field_mdeg / 1000,
            self.width,
            self.height,
        )


@dataclass(frozen=True, slots=True)
class ThumbnailKey:
    """Composite cache key — dso + variant + dimensions + rig FOV.

    FOV values are stored / compared as (deg × 1000) integers so two
    rigs that round to the same 0.001° share a cache entry. NULL
    fields use ``-1`` under COALESCE in the DB so a list/detail entry
    doesn't collide with a rig-framed one at the same dso_id.

    ``ra_deg_x10000`` / ``dec_deg_x10000`` are required for building
    the on-disk filename — the **filename is keyed on sky coordinates,
    not on dso_id**, so the cache survives a database recreation.
    Rehydrate reverses the mapping by matching coordinates against
    the current ``dso`` table to find the now-current FK value.

    ``center_ra_deg_x1000`` / ``center_dec_deg_x1000`` are retained
    on the cache schema (migration 0019) but unused now that the
    old panned ``fov_simulator`` variant is gone; they're always
    ``None`` here.
    """

    dso_id: int
    variant: Variant
    width: int
    height: int
    ra_deg_x10000: int
    dec_deg_x10000: int
    fov_major_deg_x1000: int | None = None
    fov_minor_deg_x1000: int | None = None
    center_ra_deg_x1000: int | None = None
    center_dec_deg_x1000: int | None = None
    render_key: str | None = None
    checklist: ChecklistRender | None = None


# Dedupe in-flight fetches keyed on the full ThumbnailKey. Concurrent
# polls for the same thumbnail wait on the same task rather than
# enqueuing duplicates.
_ThumbnailMemoryKey = tuple[str | None, ThumbnailKey]
_in_flight: dict[_ThumbnailMemoryKey, asyncio.Task] = {}
_failure_backoff: dict[_ThumbnailMemoryKey, float] = {}


def _memory_key(key: ThumbnailKey) -> _ThumbnailMemoryKey:
    return (workspace_identity(), key)


async def drain_background_fetches() -> None:
    """Cancel and await the fetches present when draining starts."""
    await drain_task_map(_in_flight)


def _clock() -> float:
    return time.monotonic()


def _failure_backoff_active(key: ThumbnailKey) -> bool:
    memory_key = _memory_key(key)
    deadline = _failure_backoff.get(memory_key)
    if deadline is None:
        return False
    if deadline > _clock():
        return True
    _failure_backoff.pop(memory_key, None)
    return False


# ── Variant sizing ───────────────────────────────────────────────────────────

_DIMENSIONS: dict[Variant, ThumbnailDimensions] = {
    "list": ThumbnailDimensions(180, 180),
    "detail": ThumbnailDimensions(800, 800),
    "rig_framed": ThumbnailDimensions(180, 180),
    "checklist": ThumbnailDimensions(800, 600),
}


def dimensions_for(variant: Variant) -> ThumbnailDimensions:
    return _DIMENSIONS[variant]


def compute_angular_extent_deg(
    variant: Variant,
    *,
    dso_maj_axis_arcmin: float | None,
    fov_major_deg: float | None = None,
    fov_minor_deg: float | None = None,
) -> float:
    """Angular extent (deg) to render for *variant*.

    ``list`` and ``detail`` scale with the DSO's major axis;
    ``rig_framed`` matches the rig's major-axis FOV exactly. Small /
    missing DSO sizes fall back to a minimum so the image is always
    readable.
    """
    # ``fov_minor_deg`` is retained in the signature for API
    # compatibility but unused now that the panned ``fov_simulator``
    # variant is gone.
    _ = fov_minor_deg
    if variant == "list":
        maj_deg = (dso_maj_axis_arcmin or 5.0) / 60.0
        return max(maj_deg * 1.5, 0.1)
    if variant == "detail":
        maj_deg = (dso_maj_axis_arcmin or 10.0) / 60.0
        return max(maj_deg * 3.5, 1.0)
    if variant == "checklist":
        maj_deg = (dso_maj_axis_arcmin or 5.0) / 60.0
        return max(maj_deg * 1.5, 0.15)
    if variant == "rig_framed":
        if fov_major_deg is None or fov_major_deg <= 0:
            raise ValueError("rig_framed variant requires a positive fov_major_deg")
        return fov_major_deg
    raise ValueError(f"Unknown variant: {variant}")


def _to_x1000(value: float | None) -> int | None:
    """Round deg float → int × 1000. ``None`` passes through."""
    if value is None:
        return None
    return round(value * 1000)


def _to_x10000(value: float) -> int:
    """Round deg float → int × 10000. ~0.36 arcsec precision; plenty
    for disambiguating DSO positions while still coarse enough that
    small floating-point rounding differences between loads don't
    produce different keys.
    """
    return round(value * 10000)


def make_key(
    dso_id: int,
    variant: Variant,
    *,
    ra_deg: float,
    dec_deg: float,
    maj_axis_arcmin: float | None = None,
    field_deg: float | None = None,
    fov_major_deg: float | None = None,
    fov_minor_deg: float | None = None,
    center_ra_deg: float | None = None,
    center_dec_deg: float | None = None,
) -> ThumbnailKey:
    """Build the cache key — rig-dependent variants require FOV params.

    ``ra_deg`` / ``dec_deg`` are the DSO's sky coordinates. They're
    required (no sensible default) because they drive the on-disk
    filename; see ``_thumb_path`` and ``rehydrate_from_disk`` for the
    path format and the round-trip back to a ``dso_id`` on a fresh
    database.

    ``center_ra_deg`` / ``center_dec_deg`` are retained for API
    compatibility with the old panned ``fov_simulator`` code path and
    are silently discarded — they never make it into the key now.
    """
    _ = center_ra_deg, center_dec_deg  # retired v0.18.0
    if variant in _RIG_DEPENDENT and (fov_major_deg is None or fov_minor_deg is None):
        raise ValueError(f"variant {variant!r} requires fov_major_deg + fov_minor_deg")
    dim = dimensions_for(variant)
    checklist = None
    if variant == "checklist":
        checklist = (
            ChecklistRender.for_field(ra_deg, dec_deg, field_deg)
            if field_deg is not None
            else ChecklistRender.for_object(ra_deg, dec_deg, maj_axis_arcmin)
        )
    # Rig-independent variants deliberately ignore passed-in FOV values so
    # a stray param can never fork the cache.
    if variant not in _RIG_DEPENDENT:
        fov_major_deg = None
        fov_minor_deg = None
    return ThumbnailKey(
        dso_id=dso_id,
        variant=variant,
        width=dim.width,
        height=dim.height,
        ra_deg_x10000=_to_x10000(ra_deg),
        dec_deg_x10000=_to_x10000(dec_deg),
        fov_major_deg_x1000=_to_x1000(fov_major_deg),
        fov_minor_deg_x1000=_to_x1000(fov_minor_deg),
        render_key=checklist.render_key if checklist is not None else None,
        checklist=checklist,
    )


# ── Filesystem helpers ───────────────────────────────────────────────────────


def thumb_dir(*, create: bool = True) -> Path:
    """User-writable directory under APP_DIR. Created on first access."""
    return image_cache.cache_dir("thumbnail", create=create)


def _thumb_path(key: ThumbnailKey) -> Path:
    """Disk location for *key*. Filename encodes RA/Dec × 10000
    (not dso_id) so the file survives database recreation — dso_id
    is a DB-specific label, (ra_deg, dec_deg) is the canonical DSO
    identity across catalog reloads.

    FOV suffix only appears on rig-dependent variants, preventing two
    rigs from clobbering each other's JPEGs.
    """
    if key.variant == "checklist":
        if key.checklist is None:
            raise ValueError("checklist key is missing its render descriptor")
        return thumb_dir() / key.checklist.file_name
    base = f"ra{key.ra_deg_x10000}_dec{key.dec_deg_x10000}_{key.variant}_{key.width}x{key.height}"
    if key.fov_major_deg_x1000 is not None and key.fov_minor_deg_x1000 is not None:
        base += f"_{key.fov_major_deg_x1000}_{key.fov_minor_deg_x1000}"
    return thumb_dir() / f"{base}.jpg"


# File-name pattern — must parse any stem produced by ``_thumb_path``.
# Groups: ra_x10000, dec_x10000, variant, width, height,
# fov_major_x1000?, fov_minor_x1000?
#
# ``fov_simulator`` is kept in the variant alternation so the orphan
# sweep still recognises + deletes its leftover on-disk JPEGs from the
# v0.17.0-era filename scheme; rehydrate never re-indexes them.
_THUMB_FILENAME_RE = image_cache.THUMBNAIL_FILENAME_RE

# Legacy pre-v0.18.2 filename pattern: ``{dso_id}_{variant}_{w}x{h}...``.
# Kept only so the orphan sweep can recognise and delete files from
# the old scheme — they're incompatible with the v0.18.2 RA/Dec
# rehydrate path and just take up disk space.
_LEGACY_THUMB_FILENAME_RE = image_cache.LEGACY_THUMBNAIL_FILENAME_RE


# ── Cache lookup and insertion ───────────────────────────────────────────────


def _coalesce_fov(v: int | None) -> int:
    """Match the DB's ``COALESCE(.., -1)`` wrapping for FOV columns."""
    return v if v is not None else -1


def _coalesce_center(v: int | None) -> int:
    """Match the DB's ``COALESCE(.., -999999)`` wrapping for sky-centre columns.

    Uses a distinct sentinel from the FOV columns so a legitimate 0.0
    centre (valid RA on the celestial equator) can't collide with the
    NULL sentinel.
    """
    return v if v is not None else -999999


async def _lookup_cache_row(conn: aiosqlite.Connection, key: ThumbnailKey) -> aiosqlite.Row | None:
    cursor = await conn.execute(
        """
        SELECT id, file_path, source, bytes, fetched_at, fetch_error
        FROM thumbnail_cache
        WHERE dso_id = ? AND variant = ? AND width = ? AND height = ?
          AND COALESCE(fov_major_deg_x1000, -1) = ?
          AND COALESCE(fov_minor_deg_x1000, -1) = ?
          AND COALESCE(center_ra_deg_x1000, -999999) = ?
          AND COALESCE(center_dec_deg_x1000, -999999) = ?
          AND COALESCE(render_key, '') = ?
        """,
        (
            key.dso_id,
            key.variant,
            key.width,
            key.height,
            _coalesce_fov(key.fov_major_deg_x1000),
            _coalesce_fov(key.fov_minor_deg_x1000),
            _coalesce_center(key.center_ra_deg_x1000),
            _coalesce_center(key.center_dec_deg_x1000),
            key.render_key or "",
        ),
    )
    return await cursor.fetchone()


async def _touch_last_access(conn: aiosqlite.Connection, row_id: int) -> None:
    await conn.execute(
        "UPDATE thumbnail_cache SET last_access_at = datetime('now') WHERE id = ?",
        (row_id,),
    )
    await conn.commit()


async def _delete_cache_row(conn: aiosqlite.Connection, row_id: int) -> None:
    await conn.execute("DELETE FROM thumbnail_cache WHERE id = ?", (row_id,))
    await conn.commit()


async def _evict_lru(conn: aiosqlite.Connection, max_bytes: int) -> int:
    """Evict against the budget shared with sky cells."""
    del max_bytes
    async with image_cache.lock:
        return await image_cache.evict_lru_locked(conn)


async def _insert_cache_row(
    conn: aiosqlite.Connection,
    key: ThumbnailKey,
    *,
    file_path: str,
    source: str,
    bytes_size: int,
    fetch_error: str | None = None,
) -> None:
    await conn.execute(
        """
        INSERT INTO thumbnail_cache (
            dso_id, variant, width, height,
            fov_major_deg_x1000, fov_minor_deg_x1000,
            center_ra_deg_x1000, center_dec_deg_x1000,
            render_key, file_path, source, bytes, fetch_error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            key.dso_id,
            key.variant,
            key.width,
            key.height,
            key.fov_major_deg_x1000,
            key.fov_minor_deg_x1000,
            key.center_ra_deg_x1000,
            key.center_dec_deg_x1000,
            key.render_key,
            file_path,
            source,
            bytes_size,
            fetch_error,
        ),
    )
    await conn.commit()


# ── Background fetch ─────────────────────────────────────────────────────────


async def _record_fetch_failure(
    conn: aiosqlite.Connection,
    key: ThumbnailKey,
    *,
    file_path: str,
    error: Exception,
    expected_generation: int | None = None,
) -> None:
    """Persist a failure sentinel, falling back to a process-local backoff."""
    async with image_cache.lock:
        if expected_generation is not None and expected_generation != image_cache.generation():
            return
        try:
            await conn.rollback()
        except Exception:  # noqa: BLE001 — recovery is best effort
            logger.debug("[thumbnails] rollback before failure sentinel failed", exc_info=True)
        try:
            await _insert_cache_row(
                conn,
                key,
                file_path=file_path,
                source="placeholder",
                bytes_size=0,
                fetch_error=str(error),
            )
        except Exception:  # noqa: BLE001 — the in-memory backoff is the final guard
            try:
                await conn.rollback()
            except Exception:  # noqa: BLE001 — recovery is best effort
                logger.debug("[thumbnails] rollback after failure sentinel failed", exc_info=True)
            _failure_backoff[_memory_key(key)] = _clock() + _FETCH_ERROR_BACKOFF.total_seconds()
            logger.exception(
                "[thumbnails] could not persist failure sentinel for dso=%s; using memory backoff",
                key.dso_id,
            )
        else:
            _failure_backoff.pop(_memory_key(key), None)


async def _fetch_and_store(
    conn: aiosqlite.Connection,
    key: ThumbnailKey,
    *,
    ra_deg: float,
    dec_deg: float,
    extent_deg: float,
    max_cache_bytes: int,
) -> None:
    """Render DSS2 colour from HiPS tiles and persist the result.

    Atomically replaces the JPEG before inserting the DB row. A crash
    between those steps can leave a complete orphan file for the existing
    startup sweep; it cannot expose a partial final JPEG. A persistent-failure
    branch inserts a ``fetch_error`` sentinel row so subsequent polls
    short-circuit.
    """
    render_generation = image_cache.generation()
    memory_key = _memory_key(key)
    async with _fetch_gate.slot(memory_key):
        try:
            if key.variant == "checklist":
                if key.checklist is None:
                    raise ValueError("invalid checklist render descriptor")
                wcs = key.checklist.wcs()
            else:
                wcs = hips_tiles.thumbnail_wcs(ra_deg, dec_deg, extent_deg, key.width, key.height)
            rendered = await hips_tiles.render(wcs, key.width, key.height)
        except Exception as exc:  # noqa: BLE001 — record failure, backoff
            logger.warning("[thumbnails] dso=%s render failed: %s", key.dso_id, exc)
            await _record_fetch_failure(
                conn,
                key,
                file_path=_thumb_path(key).name,
                error=exc,
                expected_generation=render_generation,
            )
            return

    path = _thumb_path(key)
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        async with image_cache.lock:
            if render_generation != image_cache.generation():
                return
            try:
                temporary.write_bytes(rendered.jpeg)
                try:
                    previous_size = path.stat().st_size
                except OSError:
                    previous_size = None
                os.replace(temporary, path)
                image_cache.note_file_written(path, previous_size)
            finally:
                temporary.unlink(missing_ok=True)
            await _insert_cache_row(
                conn,
                key,
                file_path=path.name,
                source="dss2_color",
                bytes_size=len(rendered.jpeg),
            )
            await image_cache.evict_lru_locked(conn)
    except Exception as exc:  # noqa: BLE001 — persist failure and enforce backoff
        logger.warning("[thumbnails] dso=%s persistence failed: %s", key.dso_id, exc)
        await _record_fetch_failure(
            conn,
            key,
            file_path=path.name,
            error=exc,
            expected_generation=render_generation,
        )
        return
    _failure_backoff.pop(memory_key, None)


async def _background_wrapper(
    conn_factory,
    key: ThumbnailKey,
    *,
    ra_deg: float,
    dec_deg: float,
    extent_deg: float,
    max_cache_bytes: int,
) -> None:
    """Run a fetch against a fresh aiosqlite connection.

    FastAPI's ``BackgroundTasks`` runs after the response — the original
    request's connection context is already closed, so we open our own.
    """
    with lease_workspace(workspace_identity()):
        try:
            async with cancellation_safe_connection(conn_factory) as conn:
                conn.row_factory = aiosqlite.Row
                await _fetch_and_store(
                    conn,
                    key,
                    ra_deg=ra_deg,
                    dec_deg=dec_deg,
                    extent_deg=extent_deg,
                    max_cache_bytes=max_cache_bytes,
                )
        except Exception:  # noqa: BLE001 — background task mustn't crash the server
            logger.exception("[thumbnails] background fetch crashed for dso=%s", key.dso_id)
        finally:
            memory_key = _memory_key(key)
            if _in_flight.get(memory_key) is asyncio.current_task():
                _in_flight.pop(memory_key, None)


# ── Public API ───────────────────────────────────────────────────────────────


async def get_thumbnail(
    conn: aiosqlite.Connection,
    *,
    dso_id: int,
    variant: Variant,
    ra_deg: float,
    dec_deg: float,
    maj_axis_arcmin: float | None,
    max_cache_bytes: int,
    conn_factory,
    field_deg: float | None = None,
    fov_major_deg: float | None = None,
    fov_minor_deg: float | None = None,
    wait_timeout_s: float = 0.0,
) -> ThumbnailResult:
    """Serve a thumbnail by variant, enqueuing a fetch on cache miss.

    ``conn`` is the current request's aiosqlite connection (used for the
    lookup + touch). ``conn_factory`` is an async context-manager
    factory (typically ``nightcrate.db.session.get_db``) used by the
    background task to open its own connection after the response is
    sent. ``field_deg`` overrides the object-framing rule for ``checklist``.
    ``fov_major_deg`` / ``fov_minor_deg`` are required for the
    ``rig_framed`` variant and rejected with a ``ValueError`` when
    missing.

    ``wait_timeout_s`` > 0 turns the endpoint into a long-poll: on a
    cache miss the request holds open, awaiting the background fetch
    task, and returns the real image in the same HTTP round trip. If
    the fetch doesn't complete within the window the call falls through
    to the placeholder path so the client can retry. Defaults to 0 for
    backwards compatibility with pollers.
    """
    key = make_key(
        dso_id,
        variant,
        ra_deg=ra_deg,
        dec_deg=dec_deg,
        maj_axis_arcmin=maj_axis_arcmin,
        field_deg=field_deg,
        fov_major_deg=fov_major_deg,
        fov_minor_deg=fov_minor_deg,
    )
    memory_key = _memory_key(key)
    effective_ra = key.checklist.ra_e4 / 10_000 if key.checklist is not None else ra_deg
    effective_dec = key.checklist.dec_e4 / 10_000 if key.checklist is not None else dec_deg
    logger.debug(
        "[thumb] req dso=%d variant=%s fov=(%s,%s) -> sky=(%.5f,%.5f)",
        dso_id,
        variant,
        f"{fov_major_deg:.4f}" if fov_major_deg is not None else "—",
        f"{fov_minor_deg:.4f}" if fov_minor_deg is not None else "—",
        effective_ra,
        effective_dec,
    )
    row = await _lookup_cache_row(conn, key)

    if row is not None and row["fetch_error"] is None and row["source"] != "placeholder":
        # Cache hit. Serve bytes from disk, refresh LRU timestamp.
        try:
            path = image_cache.resolve_path(str(row["file_path"]), "thumbnail")
            if path is None:
                raise FileNotFoundError
            body = path.read_bytes()
            try:
                os.utime(path)
            except OSError:
                pass
            await _touch_last_access(conn, row["id"])
            _failure_backoff.pop(memory_key, None)
            logger.debug("[thumb] hit dso=%d variant=%s bytes=%d", dso_id, variant, len(body))
            return ThumbnailResult(body=body, content_type="image/jpeg", status="hit")
        except FileNotFoundError:
            # Metadata orphan — the file was deleted out-of-band. Drop the
            # row and fall through to a fresh fetch.
            logger.warning(
                "[thumbnails] orphan metadata for dso=%s variant=%s — refetching",
                dso_id,
                variant,
            )
            await _delete_cache_row(conn, row["id"])
            row = None

    # Permanent-failure short-circuit during the backoff window.
    if row is not None and row["fetch_error"] is not None:
        fetched_at = datetime.fromisoformat(row["fetched_at"]).replace(tzinfo=UTC)
        if datetime.now(UTC) - fetched_at < _FETCH_ERROR_BACKOFF:
            return ThumbnailResult(body=b"", content_type="image/png", status="error")
        # Backoff expired — drop the row and try again.
        await _delete_cache_row(conn, row["id"])

    if _failure_backoff_active(key):
        return ThumbnailResult(body=b"", content_type="image/png", status="error")

    # Miss: schedule the background fetch (dedup via in-flight map).
    task = _in_flight.get(memory_key)
    if task is None:
        extent_deg = compute_angular_extent_deg(
            variant,
            dso_maj_axis_arcmin=maj_axis_arcmin,
            fov_major_deg=fov_major_deg,
            fov_minor_deg=fov_minor_deg,
        )
        if variant == "checklist":
            if key.checklist is None:
                raise ValueError("invalid checklist render descriptor")
            extent_deg = key.checklist.field_mdeg / 1000
        logger.debug(
            "[thumb] miss dso=%d variant=%s extent=%.4f° — enqueueing fetch",
            dso_id,
            variant,
            extent_deg,
        )
        gate = _fetch_gate
        gate_entry = gate.schedule(memory_key)
        task = create_workspace_task(
            _background_wrapper(
                conn_factory,
                key,
                ra_deg=effective_ra,
                dec_deg=effective_dec,
                extent_deg=extent_deg,
                max_cache_bytes=max_cache_bytes,
            )
        )
        _in_flight[memory_key] = task
        task.add_done_callback(lambda _task, owner=gate, entry=gate_entry: owner.abandon(entry))
    else:
        _fetch_gate.touch(memory_key)
        logger.debug(
            "[thumb] miss dso=%d variant=%s — fetch already in flight",
            dso_id,
            variant,
        )

    # Long-poll path: wait up to ``wait_timeout_s`` for the background
    # fetch to land the real image, then re-read the cache row and
    # serve it in the same HTTP round trip. ``asyncio.shield`` is
    # required — if the browser disconnects while we're waiting the
    # FastAPI handler gets cancelled, and without the shield that
    # cancellation would propagate into the CDS fetch and abort a
    # half-completed download. With the shield we just exit the wait,
    # leaving the background task to finish on its own.
    if wait_timeout_s > 0:
        try:
            await asyncio.wait_for(asyncio.shield(task), wait_timeout_s)
        except TimeoutError:
            pass
        else:
            row = await _lookup_cache_row(conn, key)
            if row is not None and row["fetch_error"] is None and row["source"] != "placeholder":
                try:
                    path = image_cache.resolve_path(str(row["file_path"]), "thumbnail")
                    if path is None:
                        raise FileNotFoundError
                    body = path.read_bytes()
                    try:
                        os.utime(path)
                    except OSError:
                        pass
                    await _touch_last_access(conn, row["id"])
                    logger.debug(
                        "[thumb] long-poll hit dso=%d variant=%s bytes=%d",
                        dso_id,
                        variant,
                        len(body),
                    )
                    return ThumbnailResult(body=body, content_type="image/jpeg", status="hit")
                except FileNotFoundError:
                    # Extremely unlikely — fetch just wrote the file —
                    # but if it happens, fall through to placeholder so
                    # the client retries and hits the orphan-metadata
                    # branch on the next pass.
                    pass
            if row is not None and row["fetch_error"] is not None:
                return ThumbnailResult(body=b"", content_type="image/png", status="error")
            if _failure_backoff_active(key):
                return ThumbnailResult(body=b"", content_type="image/png", status="error")

    return ThumbnailResult(body=_PLACEHOLDER_PNG, content_type="image/png", status="placeholder")


async def clear_cache(conn: aiosqlite.Connection) -> int:
    """Wipe every cached thumbnail (metadata + files). Returns files deleted."""
    async with image_cache.lock:
        cursor = await conn.execute("SELECT file_path FROM thumbnail_cache")
        rows = await cursor.fetchall()
        deleted = 0
        for row in rows:
            path = image_cache.resolve_path(str(row["file_path"]), "thumbnail")
            if path is None:
                continue
            existed = path.exists()
            path.unlink(missing_ok=True)
            deleted += int(existed)
        await conn.execute("DELETE FROM thumbnail_cache")
        await conn.commit()
        _failure_backoff.clear()
        image_cache.advance_generation()
        return deleted


def reset_failure_backoff() -> None:
    _failure_backoff.clear()


async def _rehydrate_locked(conn: aiosqlite.Connection) -> int:
    """Re-index on-disk thumbnail files that are missing from ``thumbnail_cache``.

    Runs on app startup before the orphan sweep so a user who wipes
    or switches the database doesn't lose their thumbnail cache —
    the JPEGs live in ``APP_DIR/thumbnails`` independently of the
    SQLite index. The filename encodes (RA × 10000, Dec × 10000)
    rather than the dso_id it was written under, so we can resolve
    each file to the **current** ``dso`` row by coordinate match —
    dso_id isn't stable across fresh catalog loads, but sky
    coordinates are.

    Skipped paths:
    - ``fov_simulator`` variant and pre-v0.18.1 ``{dso_id}_…`` filenames
      (both parse to ``None`` under the RA/Dec regex) — left for the
      orphan sweep.
    - Files whose RA/Dec don't match any current DSO row (catalog
      shrunk or entry removed).
    - Files with unparseable names.

    Returns the number of rows inserted.
    """
    d = thumb_dir(create=False)
    if not d.is_dir():
        return 0

    cursor = await conn.execute(
        "SELECT id, ra_deg, dec_deg FROM dso "
        "WHERE active = 1 AND ra_deg IS NOT NULL AND dec_deg IS NOT NULL"
    )
    coord_to_id: dict[tuple[int, int], int] = {}
    for row in await cursor.fetchall():
        coord = (round(row["ra_deg"] * 10000), round(row["dec_deg"] * 10000))
        coord_to_id.setdefault(coord, int(row["id"]))

    inserted = 0
    changed = False
    for entry in d.iterdir():
        if not entry.is_file() or entry.suffix != ".jpg":
            continue
        if image_cache.resolve_path(entry.name, "thumbnail") is None:
            continue
        match = _THUMB_FILENAME_RE.match(entry.name)
        if match is None or match.group("variant") == "fov_simulator":
            continue
        dso_id = coord_to_id.get((int(match.group("ra")), int(match.group("dec"))))
        if dso_id is None:
            continue
        size_bytes = entry.stat().st_size
        if size_bytes < 100:
            continue
        variant = match.group("variant")
        width = int(match.group("width"))
        height = int(match.group("height"))
        fmaj = (
            int(match.group("fmaj"))
            if variant != "checklist" and match.group("fmaj") is not None
            else None
        )
        fmin = (
            int(match.group("fmin"))
            if variant != "checklist" and match.group("fmin") is not None
            else None
        )
        descriptor = ChecklistRender.from_file_name(entry.name)
        if variant == "checklist" and descriptor is None:
            continue
        render_key = descriptor.render_key if descriptor is not None else None
        cursor = await conn.execute(
            """
            SELECT id, file_path, bytes FROM thumbnail_cache
            WHERE dso_id = ? AND variant = ? AND width = ? AND height = ?
              AND COALESCE(fov_major_deg_x1000, -1) = ?
              AND COALESCE(fov_minor_deg_x1000, -1) = ?
              AND center_ra_deg_x1000 IS NULL
              AND center_dec_deg_x1000 IS NULL
              AND COALESCE(render_key, '') = ?
            """,
            (
                dso_id,
                variant,
                width,
                height,
                _coalesce_fov(fmaj),
                _coalesce_fov(fmin),
                render_key or "",
            ),
        )
        existing = await cursor.fetchone()
        if existing is not None:
            if existing["file_path"] != entry.name or int(existing["bytes"]) != size_bytes:
                await conn.execute(
                    "UPDATE thumbnail_cache SET file_path = ?, bytes = ? WHERE id = ?",
                    (entry.name, size_bytes, existing["id"]),
                )
                changed = True
            continue
        await conn.execute(
            """
            INSERT INTO thumbnail_cache (
                dso_id, variant, width, height,
                fov_major_deg_x1000, fov_minor_deg_x1000,
                render_key, file_path, source, bytes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'dss2_color', ?)
            """,
            (
                dso_id,
                variant,
                width,
                height,
                fmaj,
                fmin,
                render_key,
                entry.name,
                size_bytes,
            ),
        )
        inserted += 1
        changed = True
    if changed:
        await conn.commit()
    if inserted:
        logger.info("[thumb] rehydrated %d on-disk file(s) into the cache index", inserted)
    return inserted


async def _sync_orphans_locked(conn: aiosqlite.Connection) -> int:
    """Delete on-disk thumbnail files not referenced by ``thumbnail_cache``.

    Called on app startup AFTER ``rehydrate_from_disk``, so any file
    that could be reattached to the index (matching DSO id + known
    variant) has already been. Anything left is either from an
    unknown DSO id (catalog was reshuffled), the retired
    ``fov_simulator`` variant, or a corrupt file.

    Returns the count of files removed.
    """
    d = thumb_dir(create=False)
    if not d.is_dir():
        return 0

    removed = 0
    for entry in d.iterdir():
        if not entry.is_file():
            continue
        if image_cache.resolve_path(entry.name, "thumbnail") is None:
            continue
        if entry.name.startswith(".") and entry.suffix == ".tmp":
            try:
                size = entry.stat().st_size
                entry.unlink()
            except OSError:
                continue
            image_cache.note_file_removed(size)
            removed += 1
            continue
        match = _THUMB_FILENAME_RE.match(entry.name)
        if match is None or match.group("variant") != "fov_simulator":
            continue
        try:
            size = entry.stat().st_size
            entry.unlink()
        except OSError:
            continue
        image_cache.note_file_removed(size)
        removed += 1
    if removed:
        logger.info("[thumbnails] startup sweep removed %d orphan file(s)", removed)
    return removed


async def rehydrate_from_disk(conn: aiosqlite.Connection) -> int:
    async with image_cache.lock:
        return await _rehydrate_locked(conn)


async def sync_orphan_files(conn: aiosqlite.Connection) -> int:
    async with image_cache.lock:
        return await _sync_orphans_locked(conn)


async def reconcile(conn: aiosqlite.Connection) -> ReconcileResult:
    """Rebuild the index and sweep retired files under one cache lock."""
    async with image_cache.lock:
        rehydrated = await _rehydrate_locked(conn)
        removed = await _sync_orphans_locked(conn)
        image_cache.rebuild_physical_total()
        return ReconcileResult(rehydrated=rehydrated, orphans_removed=removed)


async def cache_stats(conn: aiosqlite.Connection, *, max_bytes: int) -> dict[str, int]:
    """Return cache-usage metrics for the Settings page."""
    del conn
    count, total = image_cache.physical_stats("thumbnail")
    return {"total_bytes": total, "row_count": count, "max_bytes": max_bytes}
