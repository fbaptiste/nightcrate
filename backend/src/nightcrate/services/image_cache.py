"""Shared safety and budget controls for the rendered-image disk caches."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

import aiosqlite

from nightcrate.core import app_config
from nightcrate.core.config import read_settings_at
from nightcrate.db import session

logger = logging.getLogger("nightcrate.image_cache")


# Publication, eviction, clearing, reconciliation, and orphan sweeping all
# mutate the same on-disk budget. Rendering deliberately happens outside this
# lock in the two cache services.
lock = asyncio.Lock()
_generation = 0
_physical_total_bytes: int | None = None
_physical_total_root: Path | None = None
_budget_revision = 0
_budget_cache_key: tuple[str | None, int] | None = None
_budget_cache_value: int | None = None


# These patterns define the files NightCrate owns in the two cache directories.
# Keep them here so clearing and each cache's reconciliation sweep use the same
# allow-list. Temporary publication files wrap an owned JPEG as
# ``.<filename>.tmp`` and are recognized by :func:`is_cache_owned_filename`.
THUMBNAIL_FILENAME_RE = re.compile(
    r"^ra(?P<ra>\d+)_dec(?P<dec>-?\d+)_"
    r"(?P<variant>list|detail|rig_framed|fov_simulator|checklist)_"
    r"(?P<width>\d+)x(?P<height>\d+)"
    r"(?:_(?P<fmaj>-?\d+)_(?P<fmin>-?\d+))?"
    r"\.jpg$"
)
LEGACY_THUMBNAIL_FILENAME_RE = re.compile(
    r"^\d+_"
    r"(?:list|detail|rig_framed|fov_simulator|checklist)_"
    r"\d+x\d+"
    r"(?:_-?\d+_-?\d+)?"
    r"(?:_c-?\d+_-?\d+)?"
    r"\.jpg$"
)
SKY_TILE_FILENAME_RE = re.compile(
    r"^[A-Za-z0-9_]+_n\d+_p\d+_(narrow|med|wide)_\d+_"
    r"\d+x\d+_-?\d+_-?\d+\.jpg$"
)


def generation() -> int:
    """Return the process-local cache generation used to reject stale renders."""
    return _generation


def advance_generation() -> int:
    """Invalidate renders that started before a cache clear."""
    global _generation
    _generation += 1
    return _generation


def cache_dir(kind: str, *, create: bool = False) -> Path:
    """Return a cache directory using the current ``APP_DIR`` value."""
    if kind == "thumbnail":
        directory = app_config.APP_DIR / "thumbnails"
    elif kind == "sky_tile":
        directory = app_config.APP_DIR / "sky_tiles"
    else:
        raise ValueError(f"Unknown image-cache kind: {kind}")
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    return directory


def resolve_path(stored: str, kind: str) -> Path | None:
    """Resolve a stored filename or legacy absolute path inside today's cache.

    Legacy rows may contain POSIX or Windows absolute paths from another app
    data folder. Only their basename is portable. Traversal, nested paths, NUL
    bytes, and symlinks escaping the current cache directory are rejected.
    """
    if not stored or "\x00" in stored:
        return None
    normalized = stored.replace("\\", "/")
    parts = normalized.split("/")
    if any(part == ".." for part in parts):
        return None
    legacy_absolute = normalized.startswith("/") or (
        len(normalized) >= 3 and normalized[1] == ":" and normalized[2] == "/"
    )
    if "/" in normalized and not legacy_absolute:
        return None
    filename = parts[-1]
    if filename in {"", ".", ".."}:
        return None

    directory = cache_dir(kind)
    candidate = directory / filename
    try:
        root = directory.resolve(strict=False)
        resolved = candidate.resolve(strict=False)
    except OSError:
        return None
    if not resolved.is_relative_to(root):
        return None
    return candidate


def is_cache_owned_filename(filename: str, kind: str) -> bool:
    """Return whether *filename* is a recognized cache JPEG or its temp file."""
    candidate = filename
    if candidate.startswith(".") and candidate.endswith(".tmp"):
        candidate = candidate[1:-4]
    if kind == "thumbnail":
        return bool(
            THUMBNAIL_FILENAME_RE.fullmatch(candidate)
            or LEGACY_THUMBNAIL_FILENAME_RE.fullmatch(candidate)
        )
    if kind == "sky_tile":
        return bool(SKY_TILE_FILENAME_RE.fullmatch(candidate))
    raise ValueError(f"Unknown image-cache kind: {kind}")


def _physical_files(kind: str | None = None) -> list[tuple[Path, str, int, float]]:
    files: list[tuple[Path, str, int, float]] = []
    kinds = (kind,) if kind is not None else ("thumbnail", "sky_tile")
    for cache_kind in kinds:
        directory = cache_dir(cache_kind)
        if not directory.is_dir():
            continue
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file() or not is_cache_owned_filename(entry.name, cache_kind):
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            files.append((entry, cache_kind, stat.st_size, stat.st_mtime))
    return files


def rebuild_physical_total() -> int:
    global _physical_total_bytes, _physical_total_root
    _physical_total_bytes = sum(item[2] for item in _physical_files())
    _physical_total_root = app_config.APP_DIR
    return _physical_total_bytes


def physical_total() -> int:
    if _physical_total_bytes is None or _physical_total_root != app_config.APP_DIR:
        return rebuild_physical_total()
    return _physical_total_bytes


def note_file_written(path: Path, previous_size: int | None) -> None:
    global _physical_total_bytes
    if _physical_total_bytes is None or _physical_total_root != app_config.APP_DIR:
        rebuild_physical_total()
        return
    try:
        size = path.stat().st_size
    except OSError:
        return
    _physical_total_bytes += size - (previous_size or 0)


def note_file_removed(size: int) -> None:
    global _physical_total_bytes
    if _physical_total_root != app_config.APP_DIR:
        rebuild_physical_total()
        return
    if _physical_total_bytes is not None:
        _physical_total_bytes = max(0, _physical_total_bytes - size)


def budget_changed() -> None:
    global _budget_revision
    _budget_revision += 1


async def current_budget() -> int | None:
    """Read and validate the active workspace's shared image-cache budget."""
    global _budget_cache_key, _budget_cache_value
    for _attempt in range(3):
        before = (session.active_identity(), session.active_db_path(), _budget_revision)
        identity, db_path, revision = before
        if db_path is None:
            logger.debug("[cache] eviction skipped: no active workspace")
            return None
        cache_key = (identity, revision)
        if cache_key == _budget_cache_key:
            return _budget_cache_value
        try:
            settings = await read_settings_at(db_path)
        except Exception:  # noqa: BLE001 — cache eviction is non-critical
            logger.debug("[cache] eviction skipped: settings unreadable", exc_info=True)
            return None
        after = (session.active_identity(), session.active_db_path(), _budget_revision)
        if before != after:
            continue
        value = settings.thumbnail_cache_max_mb * 1024 * 1024
        _budget_cache_key = cache_key
        _budget_cache_value = value
        return value
    logger.debug("[cache] eviction skipped: active workspace kept changing")
    return None


async def evict_lru_locked(conn: aiosqlite.Connection) -> int:
    """Evict physical files oldest-first while the caller holds :data:`lock`."""
    max_bytes = await current_budget()
    if max_bytes is None or physical_total() <= max_bytes:
        return 0

    files = sorted(_physical_files(), key=lambda item: (item[3], str(item[0])))
    removed: list[tuple[str, str]] = []
    total = physical_total()
    for path, kind, size, _mtime in files:
        if total <= max_bytes:
            break
        try:
            path.unlink()
        except OSError:
            continue
        note_file_removed(size)
        total -= size
        removed.append((kind, path.name))

    removed_by_kind: dict[str, set[str]] = {"thumbnail": set(), "sky_tile": set()}
    for kind, filename in removed:
        removed_by_kind[kind].add(filename)
    for kind, filenames in removed_by_kind.items():
        if not filenames:
            continue
        table = "thumbnail_cache" if kind == "thumbnail" else "sky_tile_cache"
        cursor = await conn.execute(f"SELECT id, file_path FROM {table}")  # nosec B608
        for row in await cursor.fetchall():
            path = resolve_path(str(row["file_path"]), kind)
            if path is not None and path.name in filenames:
                await conn.execute(f"DELETE FROM {table} WHERE id = ?", (row["id"],))  # nosec B608
    if removed:
        await conn.commit()
    return len(removed)


def physical_stats(kind: str | None = None) -> tuple[int, int]:
    files = _physical_files(kind)
    return len(files), sum(item[2] for item in files)


async def combined_stats(conn: aiosqlite.Connection, *, max_bytes: int) -> dict[str, int]:
    """Return physical usage for both rendered-image caches."""
    del conn
    count, total = physical_stats()
    return {"total_bytes": total, "row_count": count, "max_bytes": max_bytes}


async def clear_all(conn: aiosqlite.Connection) -> int:
    """Clear both cache tables and files as one generation."""
    async with lock:
        paths: set[Path] = set()
        for kind, table in (("thumbnail", "thumbnail_cache"), ("sky_tile", "sky_tile_cache")):
            cursor = await conn.execute(f"SELECT file_path FROM {table}")  # nosec B608
            for row in await cursor.fetchall():
                if path := resolve_path(str(row["file_path"]), kind):
                    if is_cache_owned_filename(path.name, kind):
                        paths.add(path)

            directory = cache_dir(kind)
            if not directory.is_dir():
                continue
            for entry in directory.iterdir():
                if not entry.is_file() or not is_cache_owned_filename(entry.name, kind):
                    continue
                if path := resolve_path(entry.name, kind):
                    paths.add(path)

        deleted = 0
        for path in sorted(paths):
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError:
                continue
            note_file_removed(size)
            deleted += 1
        await conn.execute("DELETE FROM thumbnail_cache")
        await conn.execute("DELETE FROM sky_tile_cache")
        await conn.commit()
        advance_generation()
        return deleted
