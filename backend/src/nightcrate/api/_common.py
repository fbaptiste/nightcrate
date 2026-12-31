"""Shared router helpers — row serialisation, boolean normalisation,
seed-field stripping, and structured integrity-error handling."""

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import aiosqlite
from fastapi import HTTPException

from nightcrate.api.dso_models import DsoDesignation
from nightcrate.services.dso_sorting import catalog_rank, designation_sort_key

_SEED_KEYS: tuple[str, ...] = ("source", "seed_key", "seed_hash")
_ID_QUERY_BATCH_SIZE = 500


def row_to_dict(
    row: Any,
    *,
    extra_fn: Callable[[dict], None] | None = None,
) -> dict:
    """Turn an ``aiosqlite.Row`` into a plain ``dict``.

    ``extra_fn`` is an optional post-processing hook — for example, locations
    use it to derive ``latitude_display`` / ``longitude_display``. It runs in
    place and may add/overwrite keys but should not raise on missing columns.
    """
    d = dict(row)
    if extra_fn is not None:
        extra_fn(d)
    return d


def bool_fields(d: dict, *keys: str) -> dict:
    """Coerce the given INTEGER(0/1) columns to Python booleans, in place."""
    for k in keys:
        if k in d and d[k] is not None:
            d[k] = bool(d[k])
    return d


def strip_seed(d: dict) -> dict:
    """Drop seed-tracking columns (source/seed_key/seed_hash) from a row
    dict so they never leak into API responses."""
    for k in _SEED_KEYS:
        d.pop(k, None)
    return d


async def load_other_names(conn: Any, dso_ids: list[int]) -> dict[int, list[str]]:
    """Fetch ordered alternate names using bounded batches of DSO IDs."""
    unique_ids = list(dict.fromkeys(dso_ids))
    grouped: dict[int, list[str]] = {dso_id: [] for dso_id in unique_ids}
    for start in range(0, len(unique_ids), _ID_QUERY_BATCH_SIZE):
        batch = unique_ids[start : start + _ID_QUERY_BATCH_SIZE]
        placeholders = ",".join("?" * len(batch))
        cursor = await conn.execute(
            f"""
            SELECT dso_id, name
            FROM dso_other_name
            WHERE dso_id IN ({placeholders})
            ORDER BY dso_id, position
            """,  # noqa: S608  # nosec B608 - fixed-size batches of integer IDs
            batch,
        )
        for row in await cursor.fetchall():
            grouped[int(row["dso_id"])].append(str(row["name"]))
    return grouped


async def load_designations(conn: Any, dso_ids: list[int]) -> dict[int, list[DsoDesignation]]:
    """Fetch complete designation lists in canonical order using bounded batches."""
    unique_ids = list(dict.fromkeys(dso_ids))
    grouped: dict[int, list[DsoDesignation]] = {dso_id: [] for dso_id in unique_ids}
    if not unique_ids:
        return grouped

    await conn.create_function("designation_key", 1, designation_sort_key, deterministic=True)
    await conn.create_function("catalog_rank", 1, catalog_rank, deterministic=True)
    for start in range(0, len(unique_ids), _ID_QUERY_BATCH_SIZE):
        batch = unique_ids[start : start + _ID_QUERY_BATCH_SIZE]
        placeholders = ",".join("?" * len(batch))
        cursor = await conn.execute(
            f"""
            SELECT id, dso_id, catalog, identifier, display_form, is_primary
            FROM dso_designation
            WHERE dso_id IN ({placeholders})
            ORDER BY dso_id, catalog_rank(catalog), catalog,
                     designation_key(display_form), id
            """,  # noqa: S608  # nosec B608 - fixed-size batches of integer IDs
            batch,
        )
        for row in await cursor.fetchall():
            grouped[int(row["dso_id"])].append(
                DsoDesignation(
                    catalog=row["catalog"],
                    identifier=row["identifier"],
                    display_form=row["display_form"],
                    is_primary=bool(row["is_primary"]),
                )
            )
    return grouped


async def get_or_404(conn: Any, table: str, row_id: int, label: str = "Item") -> dict:
    """Fetch a single row by ID or raise 404.

    ``table`` is an internal constant (never user input); see the existing
    ``# nosec B608`` rationale across the equipment routes.
    """
    row = await conn.execute(
        f"SELECT * FROM {table} WHERE id = ?",  # nosec B608 - table name from internal allow-list, not user input
        (row_id,),
    )
    result = await row.fetchone()
    if result is None:
        raise HTTPException(status_code=404, detail=f"{label} not found: {row_id}")
    return row_to_dict(result)


@contextmanager
def integrity_guard(
    *,
    conflict_detail: str,
    constraint_map: dict[str, str] | None = None,
    check_detail: str | None = None,
) -> Iterator[None]:
    """Translate SQLite integrity errors into HTTP responses.

    Wraps an INSERT/UPDATE block and converts structured SQLite error names
    (`sqlite_errorname`) into the appropriate HTTPException:

    - ``SQLITE_CONSTRAINT_UNIQUE`` → 409. If ``constraint_map`` is provided,
      the exception's ``str()`` is searched for each mapping key; the first
      match wins and its value becomes the 409 detail. ``conflict_detail``
      is the fallback when no mapping key matches (or when no map is given).
    - ``SQLITE_CONSTRAINT_CHECK`` → 422 with ``check_detail`` (if set).
      Covers closed-vocabulary CHECK constraints like `software.category`.

    Non-matching integrity errors propagate unchanged.

    Usage::

        with integrity_guard(conflict_detail="Camera already exists"):
            await conn.execute("INSERT INTO camera ...")

        with integrity_guard(
            conflict_detail="Name already exists",
            constraint_map={
                "idx_telescope_one_native": "A native config already exists",
            },
        ):
            ...
    """
    try:
        yield
    except aiosqlite.IntegrityError as exc:
        errname = getattr(exc, "sqlite_errorname", "") or ""
        if errname == "SQLITE_CONSTRAINT_UNIQUE":
            if constraint_map:
                msg = str(exc)
                for needle, detail in constraint_map.items():
                    if needle in msg:
                        raise HTTPException(status_code=409, detail=detail) from exc
            raise HTTPException(status_code=409, detail=conflict_detail) from exc
        if errname == "SQLITE_CONSTRAINT_CHECK" and check_detail is not None:
            raise HTTPException(status_code=422, detail=check_detail) from exc
        raise


async def drain_on_cancel(task: asyncio.Task):
    """Wait for a task to finish even when cancelled, then pass the cancellation on."""
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except BaseException:
            if cancelled is None:
                raise
    if cancelled is not None:
        if not task.cancelled():
            task.exception()
        raise cancelled
    return task.result()
