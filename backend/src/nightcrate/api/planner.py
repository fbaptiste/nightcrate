"""Target Planner API (v0.16.0–v0.21.0).

Routes for the "what's up tonight" planner page:

    GET  /api/planner/targets
    GET  /api/planner/targets/{dso_id}/score       — per-target scoring (v0.21.0)
    GET  /api/planner/targets/{dso_id}/sky-track
    GET  /api/planner/targets/{dso_id}/annual-hours
    GET  /api/planner/thumbnails/{dso_id}          — DSO-keyed cache (Pass A/B)
    POST /api/planner/thumbnails/cache/clear
    GET  /api/planner/thumbnails/cache/stats
    GET  /api/planner/sky-tile-grid                — view layout (Pass C, v0.18.0)
    GET  /api/planner/sky-tile                     — cell bytes (Pass C, v0.18.0)
    POST /api/planner/sky-tile/cache/clear
    GET  /api/planner/sky-tile/cache/stats
    GET  /api/planner/dsos/in-region

Visibility + sky-track + scoring computations are delegated to
``services/planner_*``. Thumbnail lifecycle is in
``services/thumbnails``. The v0.18.0 DSO-agnostic sky-tile cache
lives in ``services/sky_tile_cache`` and its math in
``services/sky_tiles``.
"""

from __future__ import annotations

import asyncio
import math
import os
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Query, Response

from nightcrate.api._common import load_other_names
from nightcrate.api.dso import dso_search_clause
from nightcrate.api.planner_models import (
    AnnualHoursPoint as AnnualHoursPointOut,
)
from nightcrate.api.planner_models import (
    AnnualHoursResponse,
    CacheClearResponse,
    DarkWindowOut,
    DimensionBreakdownOut,
    MoonYearPoint,
    MoonYearResponse,
    NearbyDsoItem,
    NearbyDsosResponse,
    PlannerDesignation,
    PlannerHorizonSummary,
    PlannerLocationSummary,
    PlannerRigSummary,
    PlannerTargetItem,
    PlannerTargetsResponse,
    ScoreBreakdownOut,
    SingleTargetScoreResponse,
    SkyTileCellLayout,
    SkyTileGridLayout,
    SkyTrackResponse,
    ThumbnailCacheStats,
    TwilightBandsOut,
)
from nightcrate.api.planner_models import (
    MoonDataPoint as MoonDataPointOut,
)
from nightcrate.core.config import get_settings, update_settings_partial
from nightcrate.db.session import get_db
from nightcrate.services import image_cache, sky_tile_cache, thumbnails
from nightcrate.services.astronomy import tonight_date
from nightcrate.services.dso_sorting import catalog_rank, designation_sort_key
from nightcrate.services.dso_type_groups import filter_type_code, raw_types_for_filter_codes
from nightcrate.services.messier import rig_view_field_deg
from nightcrate.services.planner_annual_hours import (
    compute_annual_hours,
    compute_moon_year,
    derive_phase_dates,
)
from nightcrate.services.planner_now_status import compute_now_status
from nightcrate.services.planner_scoring import (
    ScoringInput,
    TargetScore,
    score_targets,
    score_values,
)
from nightcrate.services.planner_scoring_constants import FILTER_LINES
from nightcrate.services.planner_sky_track import compute_sky_track
from nightcrate.services.planner_visibility import (
    DsoCoord,
    DsoVisibility,
    PlannerHorizon,
    PlannerLocation,
    compute_visibility_snapshot,
    default_cache,
)
from nightcrate.services.rig_calculators import (
    compute_coverage_pct,
    rig_fov_from_summary,
)
from nightcrate.services.sky_tile_cache import make_cell_key
from nightcrate.services.sky_tiles import (
    TIERS,
    Tier,
    compute_grid_layout,
    tangent_for_ipix,
    tier_for_fov,
)

router = APIRouter(prefix="/api/planner", tags=["Target Planner"])


# ── Sort fields catalog ─────────────────────────────────────────────────────
#
# Canonical list of fields the multi-sort accepts. Frontend's
# ``lib/plannerSortFields.ts`` mirrors this registry; keep the two in
# lockstep when adding a field. ``kind`` drives the sort behaviour:
# "string" sorts case-insensitively, "number" compares numerically,
# "now_status" uses a custom ordinal (up < rising < set).
PLANNER_SORT_FIELDS: dict[str, str] = {
    "primary_designation": "string",
    "common_name": "string",
    "constellation": "string",
    "obj_type": "string",
    "mag_v": "number",
    "maj_axis_arcmin": "number",
    "distance_pc": "number",
    "hours_visible": "number",
    "max_altitude_deg": "number",
    "altitude_at_transit_deg": "number",
    "transit_time_utc": "datetime",
    "min_moon_separation_deg": "number",
    "coverage_pct": "number",
    "now_status": "now_status",
    # v0.21.0 — 0-100 quality score, null for gated targets (always
    # sorts last, matching the nulls-last policy on every other
    # numeric field).
    "score_pct": "number",
}

_NOW_STATUS_ORDER = {"up": 0, "rising": 1, "set": 2}


@dataclass(slots=True)
class _PlannerCandidate:
    """Lightweight row used until pagination bounds validation work."""

    dso_id: int
    primary_designation: str
    common_name: str | None
    obj_type: str | None
    ra_deg: float
    dec_deg: float
    constellation: str | None
    maj_axis_arcmin: float | None
    min_axis_arcmin: float | None
    mag_v: float | None
    distance_pc: float | None
    hours_visible: float | None
    max_altitude_deg: float | None
    peak_time_utc: datetime | None
    transit_time_utc: datetime | None
    altitude_at_transit_deg: float | None
    min_moon_separation_deg: float | None
    coverage_pct: float | None
    now_status: str | None = None
    score_pct: int | None = None
    quality_label: str | None = None


def _score_breakdown_to_out(score: TargetScore) -> ScoreBreakdownOut:
    """Convert the scoring service's dataclass breakdown into the API
    Pydantic shape, preserving dimension order for UI render."""
    return ScoreBreakdownOut(
        dimensions=[
            DimensionBreakdownOut(
                key=dim.key,
                label=dim.label,
                score=round(dim.score, 4),
                weight=dim.weight,
                contribution=round(dim.contribution, 4),
                inputs=list(dim.inputs),
            )
            for dim in score.breakdown.dimensions
        ],
        gate_failures=list(score.breakdown.gate_failures),
    )


def _parse_filter_intent(raw: str | None) -> list[str]:
    """Parse a comma-separated filter-intent string. Raises 422 on any
    unknown line code; empty / whitespace returns an empty list."""
    if not raw or not raw.strip():
        return []
    parsed: list[str] = []
    for entry in raw.split(","):
        token = entry.strip()
        if not token:
            continue
        if token not in FILTER_LINES:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Unknown filter-intent code '{token}'. Allowed: {', '.join(FILTER_LINES)}."
                ),
            )
        parsed.append(token)
    return parsed


def _parse_sort(sort: str | None) -> list[tuple[str, str]]:
    """Parse ``field:dir,field:dir,...`` into a list of pairs.

    Returns an empty list when ``sort`` is ``None`` / empty. Raises
    ``HTTPException(422)`` on unknown field or invalid direction so
    callers get an actionable error instead of a silent no-op.
    """
    if not sort or not sort.strip():
        return []
    out: list[tuple[str, str]] = []
    for entry in sort.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" not in entry:
            raise HTTPException(
                status_code=422,
                detail=f"Sort entry '{entry}' missing ':asc' or ':desc' direction.",
            )
        field, _, direction = entry.partition(":")
        field = field.strip()
        direction = direction.strip().lower()
        if field not in PLANNER_SORT_FIELDS:
            raise HTTPException(status_code=422, detail=f"Unknown sort field: '{field}'")
        if direction not in ("asc", "desc"):
            raise HTTPException(
                status_code=422,
                detail=f"Sort direction must be 'asc' or 'desc', got '{direction}' for '{field}'.",
            )
        out.append((field, direction))
    return out


def _sort_value(item: PlannerTargetItem | _PlannerCandidate, field: str):
    """Pull a raw sortable value off a ``PlannerTargetItem``. ``None``
    values pass through — null handling lives in the comparator so
    direction never inverts "null sorts last". Empty or whitespace-
    only strings are coerced to ``None`` so OpenNGC rows that have
    ``common_name = ''`` (rather than NULL) still land in the
    null-last bucket instead of sorting alphabetically first / last."""
    value = getattr(item, field, None)
    kind = PLANNER_SORT_FIELDS[field]
    if value is None:
        return None
    if kind == "now_status":
        return _NOW_STATUS_ORDER.get(value, 99)
    if kind == "string":
        stripped = value.strip()
        if not stripped:
            return None
        if field == "primary_designation":
            return designation_sort_key(stripped)
        return stripped.lower()
    return value


def _sort_items(
    items: list[tuple[PlannerTargetItem | _PlannerCandidate, DsoVisibility | None]],
    sort_entries: list[tuple[str, str]],
) -> None:
    """Stable key-based multi-sort with nulls last in both directions."""
    items.sort(key=lambda entry: entry[0].dso_id)
    for field, direction in reversed(sort_entries):
        sort_values = {id(entry): _sort_value(entry[0], field) for entry in items}
        populated = [entry for entry in items if sort_values[id(entry)] is not None]
        nulls = [entry for entry in items if sort_values[id(entry)] is None]
        populated.sort(
            key=lambda entry: sort_values[id(entry)],
            reverse=direction == "desc",
        )
        items[:] = populated + nulls


# ── DB helpers ───────────────────────────────────────────────────────────────


async def _load_planner_location(conn, location_id: int) -> PlannerLocation:
    """Fetch a location and bundle into a ``PlannerLocation``.

    Raises 404 if the location doesn't exist or is soft-deleted, 400 if
    it lacks coordinates (the planner can't geocode).
    """
    cursor = await conn.execute(
        """
        SELECT id, latitude, longitude, elevation_m, timezone, updated_at
        FROM location
        WHERE id = ? AND active = 1
        """,
        (location_id,),
    )
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Location {location_id} not found")
    if row["latitude"] is None or row["longitude"] is None:
        raise HTTPException(
            status_code=400,
            detail="Location lacks coordinates; add latitude/longitude to plan targets here.",
        )

    return PlannerLocation(
        id=int(row["id"]),
        latitude_deg=float(row["latitude"]),
        longitude_deg=float(row["longitude"]),
        elevation_m=float(row["elevation_m"]) if row["elevation_m"] is not None else None,
        timezone=row["timezone"],
        updated_at=row["updated_at"],
    )


async def _load_planner_horizon(conn, location_id: int, horizon_id: int | None) -> PlannerHorizon:
    """Resolve a horizon for planner compute.

    ``horizon_id=None`` → location's default. When ``horizon_id`` is
    supplied but doesn't belong to ``location_id`` or has been deleted,
    returns 404. Points are loaded eagerly for custom horizons so the
    returned value object is self-contained (safe to pass across
    process-pool boundaries).
    """
    if horizon_id is not None:
        cursor = await conn.execute(
            "SELECT * FROM location_horizon WHERE id = ? AND location_id = ?",
            (horizon_id, location_id),
        )
    else:
        cursor = await conn.execute(
            "SELECT * FROM location_horizon WHERE location_id = ? AND is_default = 1",
            (location_id,),
        )
    row = await cursor.fetchone()
    if row is None:
        # Fallback: no row with is_default=1 shouldn't happen (the
        # migration seeds one; create-location also does) but guard
        # anyway so a corrupted DB surfaces a 500-ish 422 rather than
        # a mysterious crash inside the compute.
        raise HTTPException(
            status_code=404,
            detail=(
                f"Horizon not found for location {location_id}"
                if horizon_id is not None
                else f"Location {location_id} has no default horizon."
            ),
        )

    points: tuple[tuple[float, float], ...] = ()
    if row["type"] == "custom":
        cursor = await conn.execute(
            """
            SELECT azimuth_deg, altitude_deg
            FROM location_horizon_point
            WHERE horizon_id = ?
            ORDER BY azimuth_deg ASC
            """,
            (row["id"],),
        )
        point_rows = await cursor.fetchall()
        points = tuple((float(r["azimuth_deg"]), float(r["altitude_deg"])) for r in point_rows)

    return PlannerHorizon(
        id=int(row["id"]),
        location_id=int(row["location_id"]),
        name=str(row["name"]),
        type=str(row["type"]),
        flat_altitude_deg=float(row["flat_altitude_deg"])
        if row["flat_altitude_deg"] is not None
        else None,
        points=points,
        updated_at=str(row["updated_at"]),
    )


async def _load_location_name(conn, location_id: int) -> str:
    cursor = await conn.execute("SELECT name FROM location WHERE id = ?", (location_id,))
    row = await cursor.fetchone()
    return row["name"] if row else ""


async def _load_rig_fov(conn, rig_id: int) -> tuple[PlannerRigSummary, float, float]:
    """Return ``(summary, fov_major_deg, fov_minor_deg)`` for the rig.

    404 on missing/retired rig, 400 if the rig lacks the fields needed
    to compute FOV (no telescope configuration or no sensor).
    """
    cursor = await conn.execute("SELECT * FROM rig_summary WHERE id = ?", (rig_id,))
    row = await cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Rig {rig_id} not found")

    field = rig_fov_from_summary(row)
    if field is None:
        raise HTTPException(
            status_code=400,
            detail="Rig is missing focal length or sensor info; FOV cannot be computed.",
        )

    fov_major, fov_minor = field
    return (
        PlannerRigSummary(
            id=int(row["id"]),
            name=str(row["name"]),
            fov_major_deg=round(fov_major, 4),
            fov_minor_deg=round(fov_minor, 4),
        ),
        fov_major,
        fov_minor,
    )


async def _load_dsos(
    conn, *, include_metadata: bool = True
) -> tuple[list[DsoCoord], dict[int, dict]]:
    columns = (
        "id, primary_designation, common_name, obj_type, "
        "ra_deg, dec_deg, constellation, maj_axis_arcmin, min_axis_arcmin, "
        "mag_v, distance_pc"
        if include_metadata
        else "id, ra_deg, dec_deg, maj_axis_arcmin"
    )
    cursor = await conn.execute(
        f"""
        SELECT {columns}
        FROM dso
        WHERE active = 1 AND ra_deg IS NOT NULL AND dec_deg IS NOT NULL
        """,  # noqa: S608  # nosec B608 - columns are selected from fixed literals above
    )
    rows = await cursor.fetchall()
    coords = [
        DsoCoord(
            dso_id=int(r["id"]),
            ra_deg=float(r["ra_deg"]),
            dec_deg=float(r["dec_deg"]),
            maj_axis_arcmin=float(r["maj_axis_arcmin"])
            if r["maj_axis_arcmin"] is not None
            else None,
        )
        for r in rows
    ]
    metadata = {int(r["id"]): dict(r) for r in rows} if include_metadata else {}
    return coords, metadata


# ── Tonight-date helper ──────────────────────────────────────────────────────

# Single source of truth lives in services.astronomy; aliased here so the many
# existing _tonight_date(...) call sites are unchanged.
_tonight_date = tonight_date


# ── Core /targets endpoint ───────────────────────────────────────────────────


@router.get("/targets", response_model=PlannerTargetsResponse)
async def list_targets(
    location_id: int | None = None,
    horizon_id: int | None = Query(
        None,
        description=(
            "Horizon to evaluate visibility against. Defaults to the "
            "location's ``is_default=1`` horizon. Ignored in Anytime "
            "mode (``restrict_tonight=false``)."
        ),
    ),
    rig_id: int | None = None,
    date_: date | None = Query(None, alias="date"),
    type: str | None = Query(
        None,
        description=(
            "Comma-separated raw obj_type codes (e.g., 'G,HII,PN'). "
            "OR semantics — a DSO matches if its obj_type is any of the listed codes."
        ),
    ),
    constellation: str | None = Query(
        None,
        description=(
            "Comma-separated 3-letter IAU constellation codes (e.g., 'Ori,And'). "
            "OR semantics — a DSO matches if its constellation is any of the listed codes."
        ),
    ),
    catalog: str | None = Query(
        None,
        description=(
            "Comma-separated designation catalog codes (e.g., 'messier,ngc,barnard'). "
            "OR semantics — a DSO matches if it carries any of the listed catalogs."
        ),
    ),
    has_distance: bool | None = Query(
        None, description="If set, filter to DSOs with (true) or without (false) a distance value"
    ),
    min_hours: float | None = None,
    max_magnitude: float | None = None,
    min_size_arcmin: float | None = None,
    coverage_min_pct: float | None = Query(
        None,
        ge=0.0,
        le=200.0,
        description=(
            "Minimum FOV coverage percentage (inclusive). Requires a "
            "rig to be selected. Paired with ``coverage_max_pct`` to "
            "drive the Frames-Well range filter."
        ),
    ),
    coverage_max_pct: float | None = Query(
        None,
        ge=0.0,
        le=200.0,
        description=("Maximum FOV coverage percentage (inclusive). Requires a rig to be selected."),
    ),
    q: str | None = Query(
        None,
        description=(
            "Free-text search over object designations and every object name, "
            "plus group designations and names and the designation and every "
            "name of a group's whole object."
        ),
    ),
    restrict_tonight: bool = Query(
        True,
        description=(
            "When ``True`` (default) the response is limited to DSOs visible "
            "during tonight's astronomical-dark window from the selected "
            "location. When ``False`` the planner acts like a catalog "
            "browser: all active DSOs come back, no visibility computation "
            "runs, and the visibility fields on each item are ``None``."
        ),
    ),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    sort: str | None = Query(
        None,
        description=(
            "Comma-separated list of ``field:direction`` pairs (direction "
            "is ``asc`` or ``desc``) evaluated in order. Example: "
            "``hours_visible:desc,mag_v:asc``. Unknown fields return 422. "
            "If omitted, Tonight mode defaults to "
            "``score_pct:desc,primary_designation:asc``; Anytime defaults "
            "to ``primary_designation:asc``. Available fields: see "
            "``PLANNER_SORT_FIELDS`` in the planner API."
        ),
    ),
    filter_intent: str | None = Query(
        None,
        description=(
            "Comma-separated filter-line codes for tonight's session: "
            "any subset of Ha, SII, OIII, L, R, G, B. Drives the moon "
            "dimension of the scoring pipeline; a multi-band filter like "
            "L-eXtreme is represented as ``Ha,OIII``. Empty / absent → "
            "moon dimension is neutral for every target. Unknown codes "
            "return 422. Ignored in Anytime mode."
        ),
    ),
) -> PlannerTargetsResponse:
    # Tonight mode is location-dependent; Anytime is pure catalog
    # browse and works without one (first-run users with no locations
    # still get a usable Anytime page).
    if restrict_tonight and location_id is None:
        raise HTTPException(
            status_code=400,
            detail="location_id is required when restrict_tonight=true",
        )

    # Validate filter intent up-front so a bogus code 422s before any
    # expensive computation runs. Still validated in Anytime mode so
    # typos don't silently no-op until the user flips to Tonight.
    parsed_filter_intent = _parse_filter_intent(filter_intent)

    settings = await get_settings()

    location: PlannerLocation | None = None
    horizon: PlannerHorizon | None = None
    location_summary: PlannerLocationSummary | None = None
    horizon_summary: PlannerHorizonSummary | None = None
    async with get_db() as conn:
        if location_id is not None:
            location = await _load_planner_location(conn, location_id)
            location_name = await _load_location_name(conn, location_id)
            location_summary = PlannerLocationSummary(id=location.id, name=location_name)
            if restrict_tonight:
                horizon = await _load_planner_horizon(conn, location_id, horizon_id)
                horizon_summary = PlannerHorizonSummary(
                    id=horizon.id,
                    name=horizon.name,
                    type=horizon.type,
                    flat_altitude_deg=horizon.flat_altitude_deg,
                )

        rig_summary: PlannerRigSummary | None = None
        rig_fov: tuple[float, float] | None = None
        if rig_id is not None:
            rig_summary, fov_major, fov_minor = await _load_rig_fov(conn, rig_id)
            rig_fov = (fov_major, fov_minor)

        # Anytime mode has no location, so fall back to UTC for the
        # night-date anchor (only used for the response's ``date``
        # field — no visibility computation consumes it).
        tz_for_date = location.timezone if location is not None else "UTC"
        tonight = _tonight_date(tz_for_date)
        night_date = date_ if date_ is not None else tonight
        # "Now status" (up/rising/set *right now*) is only meaningful when
        # the requested night IS tonight — for any other date the current
        # instant says nothing about that night, so we suppress it below.
        is_requested_today = night_date == tonight
        dsos, metadata = await _load_dsos(conn)

    # "Anytime" mode skips the visibility snapshot entirely — the
    # handler acts as a paginated catalog browser with the same
    # metadata + search filters the "tonight only" path uses.
    snapshot = (
        await asyncio.to_thread(
            default_cache.get_or_compute,
            location,
            horizon,
            night_date,
            dsos,
        )
        if restrict_tonight and location is not None and horizon is not None
        else None
    )

    dark_window_out: DarkWindowOut | None = None
    moon_phase_pct_out = 0.0
    moon_phase_name_out: str | None = None
    if snapshot is not None:
        moon_phase_pct_out = snapshot.moon_phase_pct
        if snapshot.dark_window.start_utc and snapshot.dark_window.end_utc:
            dark_window_out = DarkWindowOut(
                start_utc=snapshot.dark_window.start_utc.isoformat(),
                end_utc=snapshot.dark_window.end_utc.isoformat(),
                hours=round(snapshot.dark_window.hours, 2),
            )
        # Compute the phase name at the same reference instant the
        # snapshot uses for phase percent — astro-dark start. Only
        # emit when a dark window actually exists; in polar summer
        # there's no meaningful observing anchor, so leave the field
        # null (matches the response-model contract that
        # ``moon_phase_name`` is populated only when there's a date
        # / location anchor to attach it to).
        if location is not None and snapshot.dark_window.start_utc is not None:
            from astropy.time import Time as _AstroTime

            from nightcrate.services.astronomy import compute_moon_phase_name
            from nightcrate.services.planner_visibility import _make_earth_location

            moon_phase_name_out = compute_moon_phase_name(
                _AstroTime(snapshot.dark_window.start_utc),
                _make_earth_location(location),
            )

        # Early return when astro-dark doesn't occur tonight (only
        # meaningful in "tonight only" mode — the "anytime" path
        # never reaches here).
        if not snapshot.per_dso or dark_window_out is None:
            return PlannerTargetsResponse(
                location=location_summary,
                horizon=horizon_summary,
                rig=rig_summary,
                date=night_date.isoformat(),
                dark_window=dark_window_out,
                moon_phase_pct=moon_phase_pct_out,
                moon_phase_name=moon_phase_name_out,
                total=0,
                offset=0,
                limit=limit,
                items=[],
                raw_type_counts={},
                catalog_counts={},
                constellation_counts={},
            )

    # Filter thresholds. Visibility hours retain their Tonight default,
    # while missing magnitude and size params mean "don't filter" in
    # both modes. The frontend sends the saved slider values only when
    # their corresponding checkboxes are enabled.
    if restrict_tonight:
        min_hours_eff = (
            min_hours if min_hours is not None else settings.planner_min_visibility_hours
        )
    else:
        min_hours_eff = min_hours if min_hours is not None else 0.0
    max_mag_eff = max_magnitude if max_magnitude is not None else float("inf")
    min_size_eff = min_size_arcmin if min_size_arcmin is not None else 0.0

    if snapshot is not None:
        visible_ids = [
            vis.dso_id for vis in snapshot.per_dso.values() if vis.hours_visible >= min_hours_eff
        ]
    else:
        # Anytime mode — every active DSO with coordinates is a candidate.
        visible_ids = [d.dso_id for d in dsos]
    async with get_db() as conn:
        # Optional free-text search — same matching rules as the DSO
        # catalog so a user's mental model carries across pages.
        search_match_ids: set[int] | None = None
        if q and q.strip():
            search_sql, search_params = dso_search_clause(q)
            cursor = await conn.execute(
                f"""
                SELECT DISTINCT d.id
                FROM dso d
                WHERE d.active = 1
                  AND {search_sql}
                """,  # noqa: S608  # nosec B608 - shared fixed SQL fragment
                search_params,
            )
            search_match_ids = {int(r["id"]) for r in await cursor.fetchall()}

    raw_type_filter: set[str] | None = None
    if type:
        raw_type_filter = set(
            raw_types_for_filter_codes(t.strip() for t in type.split(",") if t.strip())
        )
    constellation_filter: set[str] | None = None
    if constellation:
        constellation_filter = {c.strip() for c in constellation.split(",") if c.strip()}
    catalog_filter: set[str] | None = None
    if catalog:
        catalog_filter = {c.strip() for c in catalog.split(",") if c.strip()}

    # Catalog filter + per-DSO catalog tallies need a DSO→{catalogs}
    # lookup. Query the same active coordinate-bearing population directly;
    # an id-list would exceed SQLite's variable limit with all catalogs on.
    dso_catalogs: dict[int, set[str]] = {dso_id: set() for dso_id in visible_ids}
    catalog_display_candidates: dict[int, list[tuple[int, int, str, tuple, int, str]]] = {}
    if visible_ids:
        async with get_db() as conn:
            cursor = await conn.execute(
                """
                SELECT dd.dso_id, dd.catalog, dd.display_form, 0 AS source_order, dd.id
                FROM dso_designation dd JOIN dso d ON d.id = dd.dso_id
                WHERE d.active = 1 AND d.ra_deg IS NOT NULL AND d.dec_deg IS NOT NULL
                UNION ALL
                SELECT gm.dso_id, g.catalog, g.display_form, 1 AS source_order, g.id
                FROM dso_group_member gm
                JOIN dso_group g ON g.id = gm.group_id
                JOIN dso d ON d.id = gm.dso_id
                WHERE d.active = 1 AND d.ra_deg IS NOT NULL AND d.dec_deg IS NOT NULL
                """
            )
            for r in await cursor.fetchall():
                dso_id = int(r["dso_id"])
                if dso_id in dso_catalogs:
                    dso_catalogs[dso_id].add(r["catalog"])
                    if catalog_filter is not None and r["catalog"] in catalog_filter:
                        catalog_display_candidates.setdefault(dso_id, []).append(
                            (
                                int(r["source_order"]),
                                catalog_rank(str(r["catalog"])),
                                str(r["catalog"]),
                                designation_sort_key(str(r["display_form"])),
                                int(r["id"]),
                                str(r["display_form"]),
                            )
                        )

    catalog_display = {
        dso_id: min(candidates)[-1] for dso_id, candidates in catalog_display_candidates.items()
    }

    items: list[tuple[_PlannerCandidate, DsoVisibility | None]] = []
    # Faceted-search counts: per-chip-value tallies of DSOs that pass
    # every filter EXCEPT the one the chip belongs to. Lets the
    # frontend render "Galaxy (234)" labels that reflect the user's
    # current constellation / mag / visibility constraints.
    raw_type_counts: dict[str, int] = {}
    catalog_counts: dict[str, int] = {}
    constellation_counts: dict[str, int] = {}
    for dso_id in visible_ids:
        meta = metadata.get(dso_id)
        if meta is None:
            continue
        if search_match_ids is not None and dso_id not in search_match_ids:
            continue
        raw = meta["obj_type"]
        row_constellation = meta["constellation"]
        row_catalogs = dso_catalogs.get(dso_id, set())

        # Always-applied filters — not facet dimensions themselves.
        if has_distance is True and meta["distance_pc"] is None:
            continue
        if has_distance is False and meta["distance_pc"] is not None:
            continue

        mag_v = meta["mag_v"]
        if mag_v is not None and float(mag_v) > max_mag_eff:
            continue

        maj_axis = meta["maj_axis_arcmin"]
        if min_size_arcmin is not None:
            if maj_axis is None or float(maj_axis) < min_size_eff:
                continue

        coverage = (
            compute_coverage_pct(
                rig_fov[0],
                rig_fov[1],
                maj_axis,
                meta["min_axis_arcmin"],
            )
            if rig_fov is not None
            else None
        )
        # Frames-Well range filter — applied when the user has dialled
        # in a narrower band than the full 0–200 % range. A rig is
        # required to compute coverage; without a rig, the range
        # filter silently no-ops. ``None`` coverage (DSO has no size)
        # always fails the range filter when either bound is active.
        range_active = (coverage_min_pct is not None and coverage_min_pct > 0.0) or (
            coverage_max_pct is not None and coverage_max_pct < 200.0
        )
        if range_active and rig_fov is not None:
            if coverage is None:
                continue
            if coverage_min_pct is not None and coverage < coverage_min_pct:
                continue
            if coverage_max_pct is not None and coverage > coverage_max_pct:
                continue

        # At this point the DSO passes every non-facet-dimension filter.
        # Each facet count is incremented only when the DSO passes the
        # OTHER two facet dimensions — classic faceted-search semantics.
        passes_raw = raw_type_filter is None or raw in raw_type_filter
        passes_const = constellation_filter is None or (
            row_constellation is not None and row_constellation in constellation_filter
        )
        passes_catalog = catalog_filter is None or bool(row_catalogs & catalog_filter)

        if passes_const and passes_catalog:
            code = filter_type_code(raw)
            raw_type_counts[code] = raw_type_counts.get(code, 0) + 1
        if passes_raw and passes_catalog and row_constellation is not None:
            constellation_counts[row_constellation] = (
                constellation_counts.get(row_constellation, 0) + 1
            )
        if passes_raw and passes_const:
            # Each of the DSO's catalogs contributes one to its own tally.
            for c in row_catalogs:
                catalog_counts[c] = catalog_counts.get(c, 0) + 1

        # Now apply the three facet-dimension filters for the items list.
        if not (passes_raw and passes_const and passes_catalog):
            continue

        vis = snapshot.per_dso.get(dso_id) if snapshot is not None else None
        item = _PlannerCandidate(
            dso_id=dso_id,
            primary_designation=catalog_display.get(dso_id, meta["primary_designation"]),
            common_name=meta["common_name"],
            obj_type=meta["obj_type"],
            ra_deg=meta["ra_deg"],
            dec_deg=meta["dec_deg"],
            constellation=row_constellation,
            maj_axis_arcmin=maj_axis,
            min_axis_arcmin=meta["min_axis_arcmin"],
            mag_v=mag_v,
            distance_pc=meta["distance_pc"],
            hours_visible=vis.hours_visible if vis is not None else None,
            max_altitude_deg=vis.max_altitude_deg if vis is not None else None,
            peak_time_utc=vis.peak_time_utc if vis is not None else None,
            transit_time_utc=vis.transit_time_utc if vis is not None else None,
            altitude_at_transit_deg=(vis.altitude_at_transit_deg if vis is not None else None),
            min_moon_separation_deg=(vis.min_moon_separation_deg if vis is not None else None),
            coverage_pct=coverage,
            now_status=None,
        )
        items.append((item, vis))

    # Per-target scoring — Tonight mode only. Runs over the filtered
    # items so pagination / sort see the score. Settings changes re-run
    # the pass without invalidating the cached snapshot.
    if restrict_tonight and snapshot is not None and location is not None:
        scoring_inputs = [
            ScoringInput(
                dso_id=item.dso_id,
                obj_type=item.obj_type,
                coverage_pct=item.coverage_pct,
                hours_visible=item.hours_visible,
                peak_time_utc=vis.peak_time_utc if vis is not None else None,
                transit_time_utc=vis.transit_time_utc if vis is not None else None,
            )
            for item, vis in items
        ]
        values = score_values(
            scoring_inputs,
            snapshot,
            rig_fov[0] if rig_fov is not None else None,
            rig_fov[1] if rig_fov is not None else None,
            parsed_filter_intent,
            settings,
        )
        for item, _vis in items:
            value = values.get(item.dso_id)
            if value is None:
                continue
            item.score_pct, item.quality_label = value

    # Multi-sort in memory with mode-appropriate fallback. Null values
    # always sort to the end regardless of per-key direction; that's
    # enforced inside ``_sort_items``'s comparator.
    sort_entries = _parse_sort(sort)
    if not sort_entries:
        sort_entries = (
            [("score_pct", "desc"), ("primary_designation", "asc")]
            if restrict_tonight
            else [("primary_designation", "asc")]
        )

    can_compute_now = (
        restrict_tonight
        and is_requested_today
        and location is not None
        and horizon is not None
        and snapshot is not None
    )
    sorts_by_now = any(field == "now_status" for field, _direction in sort_entries)
    if can_compute_now and sorts_by_now:
        item_ids = {item.dso_id for item, _vis in items}
        now_status_by_dso = await asyncio.to_thread(
            compute_now_status,
            location,
            horizon,
            [dso for dso in dsos if dso.dso_id in item_ids],
            astro_dark_start_utc=snapshot.dark_window.start_utc,
            astro_dark_end_utc=snapshot.dark_window.end_utc,
        )
        for item, _vis in items:
            item.now_status = now_status_by_dso.get(item.dso_id)

    _sort_items(items, sort_entries)

    total = len(items)
    page = items[offset : offset + limit]

    if can_compute_now and not sorts_by_now:
        page_ids = {item.dso_id for item, _vis in page}
        now_status_by_dso = await asyncio.to_thread(
            compute_now_status,
            location,
            horizon,
            [dso for dso in dsos if dso.dso_id in page_ids],
            astro_dark_start_utc=snapshot.dark_window.start_utc,
            astro_dark_end_utc=snapshot.dark_window.end_utc,
        )
        for item, _vis in page:
            item.now_status = now_status_by_dso.get(item.dso_id)

    # Full score breakdowns and model validation are bounded by the page.
    page_scores: dict[int, TargetScore] = {}
    if restrict_tonight and snapshot is not None and location is not None and page:
        page_inputs = [
            ScoringInput(
                dso_id=item.dso_id,
                obj_type=item.obj_type,
                coverage_pct=item.coverage_pct,
                hours_visible=item.hours_visible,
                peak_time_utc=vis.peak_time_utc if vis is not None else None,
                transit_time_utc=vis.transit_time_utc if vis is not None else None,
            )
            for item, vis in page
        ]
        page_scores = score_targets(
            page_inputs,
            snapshot,
            rig_fov[0] if rig_fov is not None else None,
            rig_fov[1] if rig_fov is not None else None,
            parsed_filter_intent,
            settings,
            location.timezone,
        )
        for item, _vis in page:
            score = page_scores.get(item.dso_id)
            if score is not None:
                item.score_pct = score.score_pct
                item.quality_label = score.quality_label

    page_items: list[tuple[PlannerTargetItem, DsoVisibility | None]] = []
    for candidate, vis in page:
        score = page_scores.get(candidate.dso_id)
        page_items.append(
            (
                PlannerTargetItem(
                    dso_id=candidate.dso_id,
                    primary_designation=candidate.primary_designation,
                    common_name=candidate.common_name,
                    other_names=[],
                    obj_type=candidate.obj_type,
                    ra_deg=candidate.ra_deg,
                    dec_deg=candidate.dec_deg,
                    constellation=candidate.constellation,
                    maj_axis_arcmin=candidate.maj_axis_arcmin,
                    min_axis_arcmin=candidate.min_axis_arcmin,
                    mag_v=candidate.mag_v,
                    distance_pc=candidate.distance_pc,
                    hours_visible=candidate.hours_visible,
                    max_altitude_deg=candidate.max_altitude_deg,
                    peak_time_utc=(
                        candidate.peak_time_utc.isoformat()
                        if candidate.peak_time_utc is not None
                        else None
                    ),
                    transit_time_utc=(
                        candidate.transit_time_utc.isoformat()
                        if candidate.transit_time_utc is not None
                        else None
                    ),
                    altitude_at_transit_deg=candidate.altitude_at_transit_deg,
                    min_moon_separation_deg=candidate.min_moon_separation_deg,
                    coverage_pct=candidate.coverage_pct,
                    now_status=candidate.now_status,
                    score_pct=candidate.score_pct,
                    quality_label=candidate.quality_label,
                    score_breakdown=(_score_breakdown_to_out(score) if score is not None else None),
                ),
                vis,
            )
        )
    page = page_items

    # Batch-load the Wikipedia ref (the one user-facing chip the card
    # renders) + the full designations list for the ≤``limit`` items on
    # this page — run AFTER pagination so the queries are bounded
    # regardless of total catalog size. Wikidata QIDs stay detail-only
    # per the product spec. Multi-match DSOs may have multiple wikipedia
    # rows per dso_id (Stephan's Quintet generalised); the ORDER BY +
    # first-wins loop picks a deterministic one.
    page_dso_ids = [item.dso_id for item, _ in page]
    if page_dso_ids:
        placeholders = ",".join("?" * len(page_dso_ids))
        async with get_db() as conn:
            # Planner card shows an English-language Wikipedia chip. The
            # ``language = 'en'`` filter is explicit defence against a
            # future CSV override that stages a non-``en`` row earlier
            # in insertion order and would otherwise win the
            # ``setdefault`` tiebreak below.
            wikipedia_rows = await conn.execute(
                f"""
                SELECT dso_id, url, label
                FROM dso_external_ref
                WHERE provider = 'wikipedia'
                  AND language = 'en'
                  AND dso_id IN ({placeholders})
                ORDER BY dso_id, id
                """,  # noqa: S608  # nosec B608 — placeholders built only from ``?``
                page_dso_ids,
            )
            fetched_wiki = await wikipedia_rows.fetchall()

            designation_rows = await conn.execute(
                f"""
                SELECT dso_id, catalog, identifier, display_form, is_primary
                FROM dso_designation
                WHERE dso_id IN ({placeholders})
                ORDER BY dso_id, is_primary DESC, catalog, identifier
                """,  # noqa: S608  # nosec B608 — placeholders built only from ``?``
                page_dso_ids,
            )
            fetched_designations = await designation_rows.fetchall()
            other_names_by_dso = await load_other_names(conn, page_dso_ids)

        wikipedia_by_dso: dict[int, tuple[str | None, str | None]] = {}
        for row in fetched_wiki:
            dso_id_key = int(row["dso_id"])
            wikipedia_by_dso.setdefault(dso_id_key, (row["url"], row["label"]))

        designations_by_dso: dict[int, list[PlannerDesignation]] = {}
        for row in fetched_designations:
            dso_id_key = int(row["dso_id"])
            designations_by_dso.setdefault(dso_id_key, []).append(
                PlannerDesignation(
                    catalog=row["catalog"],
                    identifier=row["identifier"],
                    display_form=row["display_form"],
                    is_primary=bool(row["is_primary"]),
                )
            )

        for item, _vis in page:
            if item.dso_id in wikipedia_by_dso:
                url, label = wikipedia_by_dso[item.dso_id]
                item.wikipedia_url = url
                item.wikipedia_label = label
            item.designations = designations_by_dso.get(item.dso_id, [])
            item.other_names = other_names_by_dso.get(item.dso_id, [])

    return PlannerTargetsResponse(
        location=location_summary,
        horizon=horizon_summary,
        rig=rig_summary,
        date=night_date.isoformat(),
        dark_window=dark_window_out,
        moon_phase_pct=moon_phase_pct_out,
        moon_phase_name=moon_phase_name_out,
        total=total,
        offset=offset,
        limit=limit,
        items=[item for item, _ in page],
        raw_type_counts=raw_type_counts,
        catalog_counts=catalog_counts,
        constellation_counts=constellation_counts,
    )


# ── Single-target scoring (v0.21.0) ──────────────────────────────────────────


@router.get(
    "/targets/{dso_id}/score",
    response_model=SingleTargetScoreResponse,
)
async def score_single_target(
    dso_id: int,
    location_id: int,
    horizon_id: int | None = Query(
        None,
        description="Horizon to score against. Defaults to the location's default horizon.",
    ),
    rig_id: int | None = Query(
        None,
        description=(
            "Rig FOV to drive the frame-fit dimension + optional "
            "coverage gate. When omitted, frame-fit drops out."
        ),
    ),
    filter_intent: str | None = Query(
        None,
        description=(
            "Comma-separated filter-line codes the user intends to "
            "capture (Ha / SII / OIII / L / R / G / B). Empty → moon "
            "dimension is neutral."
        ),
    ),
    date_: date | None = Query(None, alias="date"),
) -> SingleTargetScoreResponse:
    """Score one target against a given preview context.

    Used by the Planner detail panel when the user overrides the
    rig / horizon / location from the page's choice — the list-
    fetch score is frozen on the page's rig, so panel-local
    overrides need to recompute the score against the new preview.
    Cheap (one snapshot lookup, one scoring-pass row).
    """
    parsed_intent = _parse_filter_intent(filter_intent)

    settings = await get_settings()

    async with get_db() as conn:
        location = await _load_planner_location(conn, location_id)
        horizon = await _load_planner_horizon(conn, location_id, horizon_id)
        rig_fov: tuple[float, float] | None = None
        if rig_id is not None:
            _, fov_major, fov_minor = await _load_rig_fov(conn, rig_id)
            rig_fov = (fov_major, fov_minor)
        cursor = await conn.execute(
            """
            SELECT id, primary_designation, common_name, obj_type,
                   ra_deg, dec_deg, constellation,
                   maj_axis_arcmin, min_axis_arcmin,
                   mag_v, distance_pc
            FROM dso
            WHERE id = ?
            """,
            (dso_id,),
        )
        metadata_row = await cursor.fetchone()
        dsos, _metadata = await _load_dsos(conn, include_metadata=False)

    if metadata_row is None:
        raise HTTPException(status_code=404, detail=f"DSO {dso_id} not found")
    meta = dict(metadata_row)

    night_date = date_ if date_ is not None else _tonight_date(location.timezone)
    snapshot = await asyncio.to_thread(
        default_cache.get_or_compute, location, horizon, night_date, dsos
    )

    vis = snapshot.per_dso.get(dso_id)
    if vis is None and meta["ra_deg"] is not None and meta["dec_deg"] is not None:
        snapshot = await asyncio.to_thread(
            compute_visibility_snapshot,
            location,
            horizon,
            night_date,
            [
                DsoCoord(
                    dso_id=dso_id,
                    ra_deg=float(meta["ra_deg"]),
                    dec_deg=float(meta["dec_deg"]),
                    maj_axis_arcmin=(
                        float(meta["maj_axis_arcmin"])
                        if meta["maj_axis_arcmin"] is not None
                        else None
                    ),
                )
            ],
        )
        vis = snapshot.per_dso.get(dso_id)
    coverage = (
        compute_coverage_pct(
            rig_fov[0],
            rig_fov[1],
            meta["maj_axis_arcmin"],
            meta["min_axis_arcmin"],
        )
        if rig_fov is not None
        else None
    )

    scoring_input = ScoringInput(
        dso_id=dso_id,
        obj_type=meta["obj_type"],
        coverage_pct=coverage,
        hours_visible=vis.hours_visible if vis is not None else None,
        peak_time_utc=vis.peak_time_utc if vis is not None else None,
        transit_time_utc=vis.transit_time_utc if vis is not None else None,
    )

    scores = score_targets(
        [scoring_input],
        snapshot,
        rig_fov[0] if rig_fov is not None else None,
        rig_fov[1] if rig_fov is not None else None,
        parsed_intent,
        settings,
        location.timezone,
    )
    score = scores[dso_id]
    return SingleTargetScoreResponse(
        dso_id=dso_id,
        score_pct=score.score_pct,
        quality_label=score.quality_label,
        score_breakdown=_score_breakdown_to_out(score),
        # Visibility facts so the panel renders fully even when this DSO
        # isn't in the loaded list page.
        hours_visible=vis.hours_visible if vis is not None else None,
        max_altitude_deg=vis.max_altitude_deg if vis is not None else None,
        peak_time_utc=vis.peak_time_utc.isoformat() if vis is not None else None,
        transit_time_utc=vis.transit_time_utc.isoformat() if vis is not None else None,
        altitude_at_transit_deg=vis.altitude_at_transit_deg if vis is not None else None,
        min_moon_separation_deg=(vis.min_moon_separation_deg if vis is not None else None),
    )


# ── Sky-track ────────────────────────────────────────────────────────────────


@router.get("/targets/{dso_id}/sky-track", response_model=SkyTrackResponse)
async def target_sky_track(
    dso_id: int,
    location_id: int,
    horizon_id: int | None = Query(
        None,
        description=(
            "Horizon to draw the reference line against. Defaults to the "
            "location's default horizon."
        ),
    ),
    date_: date | None = Query(None, alias="date"),
) -> SkyTrackResponse:
    async with get_db() as conn:
        location = await _load_planner_location(conn, location_id)
        horizon = await _load_planner_horizon(conn, location_id, horizon_id)
        cursor = await conn.execute("SELECT ra_deg, dec_deg FROM dso WHERE id = ?", (dso_id,))
        row = await cursor.fetchone()

    if row is None or row["ra_deg"] is None or row["dec_deg"] is None:
        raise HTTPException(status_code=404, detail=f"DSO {dso_id} not found / no coords")

    night_date = date_ if date_ is not None else _tonight_date(location.timezone)
    # Per-DSO astropy work is ~100 ms — still worth keeping off the loop.
    track = await asyncio.to_thread(
        compute_sky_track,
        location,
        horizon,
        night_date,
        (dso_id, float(row["ra_deg"]), float(row["dec_deg"])),
    )

    bands = track.twilight
    return SkyTrackResponse(
        dso_id=track.dso_id,
        times_utc=[t.isoformat() for t in track.times_utc],
        object_altitude_deg=track.object_altitude_deg,
        object_azimuth_deg=track.object_azimuth_deg,
        moon_altitude_deg=track.moon_altitude_deg,
        moon_azimuth_deg=track.moon_azimuth_deg,
        moon_separation_deg=track.moon_separation_deg,
        horizon_altitude_at_object_az=track.horizon_altitude_at_object_az,
        twilight=TwilightBandsOut(
            sunset_utc=bands.sunset_utc.isoformat() if bands.sunset_utc else None,
            civil_end_utc=bands.civil_end_utc.isoformat() if bands.civil_end_utc else None,
            nautical_end_utc=bands.nautical_end_utc.isoformat() if bands.nautical_end_utc else None,
            astro_start_utc=bands.astro_start_utc.isoformat() if bands.astro_start_utc else None,
            astro_end_utc=bands.astro_end_utc.isoformat() if bands.astro_end_utc else None,
            nautical_start_utc=bands.nautical_start_utc.isoformat()
            if bands.nautical_start_utc
            else None,
            civil_start_utc=bands.civil_start_utc.isoformat() if bands.civil_start_utc else None,
            sunrise_utc=bands.sunrise_utc.isoformat() if bands.sunrise_utc else None,
        ),
        moon_phase_pct=track.moon_phase_pct,
        peak_time_utc=track.peak_time_utc.isoformat(),
        peak_altitude_deg=track.peak_altitude_deg,
        transit_time_utc=track.transit_time_utc.isoformat() if track.transit_time_utc else None,
    )


# ── Annual hours above threshold (best-time-of-year chart) ───────────────────

_annual_hours_semaphore = asyncio.Semaphore(1)


@router.get(
    "/targets/{dso_id}/annual-hours",
    response_model=AnnualHoursResponse,
)
async def target_annual_hours(
    dso_id: int,
    location_id: int,
    horizon_id: int | None = Query(
        None,
        description=(
            "Horizon to count hours against. Defaults to the location's "
            "default horizon. Artificial horizons use their flat altitude "
            "value; custom horizons use the stored polyline."
        ),
    ),
    year: int | None = Query(
        None,
        description=(
            "Calendar year to plot. Defaults to the current year in the "
            "location's geographic timezone."
        ),
    ),
    moon_sep_deg: float = Query(
        0.0,
        ge=0.0,
        le=180.0,
    ),
    max_illumination_pct: float | None = Query(None, ge=0.0, le=100.0),
    min_separation_deg: float | None = Query(None, ge=0.0, le=180.0),
    moon_combine: str = Query("and"),
    include_moon: bool = Query(
        False,
        description=(
            "Compute moon altitude + illumination for display even when no moon "
            "filter is active (the annual chart's Moon-altitude line needs it)."
        ),
    ),
) -> AnnualHoursResponse:
    async with get_db() as conn:
        location = await _load_planner_location(conn, location_id)
        horizon = await _load_planner_horizon(conn, location_id, horizon_id)
        cursor = await conn.execute("SELECT ra_deg, dec_deg FROM dso WHERE id = ?", (dso_id,))
        row = await cursor.fetchone()

    if row is None or row["ra_deg"] is None or row["dec_deg"] is None:
        raise HTTPException(status_code=404, detail=f"DSO {dso_id} not found / no coords")

    if year is None:
        # Use the current year in the location's timezone — otherwise
        # users abroad can see the "wrong" year during the UTC wrap.
        year = datetime.now(ZoneInfo(location.timezone)).year

    settings = await get_settings()
    configured_workers = settings.max_worker_cores
    if configured_workers is None:
        configured_workers = max(1, (os.cpu_count() or 2) - 1)
    max_workers = max(1, int(configured_workers))

    async with _annual_hours_semaphore:
        track = await asyncio.to_thread(
            compute_annual_hours,
            location,
            horizon,
            year,
            (dso_id, float(row["ra_deg"]), float(row["dec_deg"])),
            moon_sep_deg=moon_sep_deg,
            max_illumination_pct=max_illumination_pct,
            min_separation_deg=min_separation_deg,
            moon_combine=moon_combine,
            include_moon=include_moon,
            max_workers=max_workers,
        )

    # "Tonight" in the location's timezone — same anchor as the sky-track /
    # dome — so the chart's today marker lines up with the matching night.
    # Only meaningful when it falls inside the plotted year.
    tonight = _tonight_date(location.timezone)
    today_iso = tonight.isoformat() if tonight.year == track.year else None

    return AnnualHoursResponse(
        dso_id=track.dso_id,
        year=track.year,
        horizon_id=track.horizon_id,
        horizon_type=track.horizon_type,
        horizon_name=track.horizon_name,
        flat_altitude_deg=track.flat_altitude_deg,
        moon_sep_deg=track.moon_sep_deg,
        today=today_iso,
        points=[AnnualHoursPointOut(date=p.date.isoformat(), hours=p.hours) for p in track.points],
        filtered_points=[
            AnnualHoursPointOut(date=p.date.isoformat(), hours=p.hours)
            for p in track.filtered_points
        ],
        moon_data=[
            MoonDataPointOut(
                date=m.date.isoformat(),
                illumination_pct=m.illumination_pct,
                min_separation_deg=m.min_separation_deg,
                max_altitude_deg=m.max_altitude_deg,
            )
            for m in track.moon_data
        ],
    )


@router.get("/moon-year", response_model=MoonYearResponse)
async def moon_year(
    location_id: int,
    year: int | None = Query(
        None,
        description="Calendar year. Defaults to the current year in the location's timezone.",
    ),
    horizon_id: int | None = Query(
        None, description="Ignored for the Moon line; accepted for parity with annual-hours."
    ),
) -> MoonYearResponse:
    """Per-night Moon peak altitude during darkness + illumination for a year,
    plus new- and full-moon dates. Target-independent (Sky Conditions calculator)."""
    async with get_db() as conn:
        location = await _load_planner_location(conn, location_id)
        horizon = await _load_planner_horizon(conn, location_id, horizon_id)
        cursor = await conn.execute("SELECT name FROM location WHERE id = ?", (location_id,))
        name_row = await cursor.fetchone()
    location_name = name_row["name"] if name_row else f"Location {location_id}"

    if year is None:
        year = datetime.now(ZoneInfo(location.timezone)).year

    settings = await get_settings()
    configured_workers = settings.max_worker_cores
    if configured_workers is None:
        configured_workers = max(1, (os.cpu_count() or 2) - 1)
    max_workers = max(1, int(configured_workers))

    async with _annual_hours_semaphore:
        moon_data = await asyncio.to_thread(
            compute_moon_year, location, horizon, year, max_workers=max_workers
        )
    new_moons, full_moons = derive_phase_dates(moon_data)

    return MoonYearResponse(
        year=year,
        location_id=location_id,
        location_name=location_name,
        timezone=location.timezone,
        points=[
            MoonYearPoint(
                date=m.date.isoformat(),
                max_altitude_deg=m.max_altitude_deg,
                illumination_pct=m.illumination_pct,
            )
            for m in moon_data
        ],
        new_moons=[d.isoformat() for d in new_moons],
        full_moons=[d.isoformat() for d in full_moons],
    )


# ── Thumbnails ───────────────────────────────────────────────────────────────


@router.get("/thumbnails/{dso_id}")
async def get_thumbnail(
    dso_id: int,
    variant: Literal["list", "detail", "rig_framed", "checklist"] = "list",
    fov_major_deg: float | None = None,
    fov_minor_deg: float | None = None,
    rig_id: int | None = None,
    render_key: str | None = None,
    wait_ms: int = Query(0, ge=0, le=10000),
) -> Response:
    if rig_id is not None and variant != "checklist":
        raise HTTPException(
            status_code=422,
            detail="rig_id is only valid for the checklist variant",
        )
    if variant == "rig_framed":
        if fov_major_deg is None or fov_minor_deg is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"variant={variant!r} requires fov_major_deg and fov_minor_deg query parameters"
                ),
            )
        if fov_major_deg <= 0 or fov_minor_deg <= 0:
            raise HTTPException(
                status_code=400,
                detail="fov_major_deg and fov_minor_deg must be positive",
            )

    settings = await get_settings()
    max_bytes = settings.thumbnail_cache_max_mb * 1024 * 1024

    async with get_db() as conn:
        cursor = await conn.execute(
            "SELECT ra_deg, dec_deg, maj_axis_arcmin FROM dso WHERE id = ?",
            (dso_id,),
        )
        dso_row = await cursor.fetchone()
        if dso_row is None or dso_row["ra_deg"] is None or dso_row["dec_deg"] is None:
            raise HTTPException(status_code=404, detail=f"DSO {dso_id} not found / no coords")

        field_deg = None
        if rig_id is not None:
            rig_cursor = await conn.execute(
                "SELECT * FROM rig_summary WHERE id = ? AND active = 1",
                (rig_id,),
            )
            rig_row = await rig_cursor.fetchone()
            rig_field = rig_fov_from_summary(rig_row) if rig_row is not None else None
            field_deg = rig_view_field_deg(*rig_field) if rig_field is not None else None
            if field_deg is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Rig {rig_id} has no supported checklist field",
                )

        if variant == "checklist" and render_key is not None:
            descriptor = (
                thumbnails.ChecklistRender.for_field(
                    float(dso_row["ra_deg"]),
                    float(dso_row["dec_deg"]),
                    field_deg,
                )
                if field_deg is not None
                else thumbnails.ChecklistRender.for_object(
                    float(dso_row["ra_deg"]),
                    float(dso_row["dec_deg"]),
                    dso_row["maj_axis_arcmin"],
                )
            )
            if render_key != descriptor.render_key:
                return Response(status_code=204, headers={"Cache-Control": "no-store"})

        result = await thumbnails.get_thumbnail(
            conn,
            dso_id=dso_id,
            variant=variant,
            ra_deg=float(dso_row["ra_deg"]),
            dec_deg=float(dso_row["dec_deg"]),
            maj_axis_arcmin=float(dso_row["maj_axis_arcmin"])
            if dso_row["maj_axis_arcmin"] is not None
            else None,
            field_deg=field_deg,
            max_cache_bytes=max_bytes,
            conn_factory=get_db,
            fov_major_deg=fov_major_deg,
            fov_minor_deg=fov_minor_deg,
            wait_timeout_s=wait_ms / 1000.0,
        )

    if result.status == "hit":
        return Response(
            content=result.body,
            media_type=result.content_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )
    if result.status == "placeholder":
        # Hard no-cache on the placeholder: the client polls by changing
        # the URL's ``__v`` cache-buster, but if a browser caches the
        # 1×1 PNG under the *base* URL, the next render serves stale
        # placeholder bytes even after the real image is in the backend
        # cache. Both the standard ``Cache-Control`` directive and the
        # legacy ``Pragma`` header are needed for older intermediaries.
        return Response(
            content=result.body,
            media_type=result.content_type,
            status_code=202,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )
    # error → 204 with no body (the error-backoff branch).
    return Response(
        status_code=204,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@router.get("/dsos/in-region", response_model=NearbyDsosResponse)
async def dsos_in_region(
    ra_center_deg: float = Query(..., ge=0.0, lt=360.0),
    dec_center_deg: float = Query(..., ge=-90.0, le=90.0),
    extent_deg: float = Query(..., gt=0.0),
    exclude_id: int | None = Query(None),
    limit: int = Query(500, ge=1, le=500),
) -> NearbyDsosResponse:
    """DSOs inside a sky region, for the FOV simulator annotation overlay.

    The region is a bounding box centred on (ra_center, dec_center) with
    side ``extent_deg``, inflated by 10% so objects whose centre sits
    just outside the frame but whose angular extent reaches inward are
    still returned.

    TODO: RA wrap-around near 0h/24h is not handled — a target whose
    region crosses RA=0 silently drops objects on the far side of the
    meridian. Acceptable for Pass B; revisit when planning targets near
    the celestial prime meridian.
    """
    half = (extent_deg / 2.0) * 1.1
    dec_min = max(-90.0, dec_center_deg - half)
    dec_max = min(90.0, dec_center_deg + half)
    # RA half-width widens at high declination so the sky-angular
    # bounding box stays roughly isotropic.
    cos_dec = max(math.cos(math.radians(dec_center_deg)), 1e-6)
    ra_half = half / cos_dec
    ra_min = ra_center_deg - ra_half
    ra_max = ra_center_deg + ra_half

    async with get_db() as conn:
        cursor = await conn.execute(
            """
            SELECT id, primary_designation, ra_deg, dec_deg,
                   maj_axis_arcmin, min_axis_arcmin, obj_type
            FROM dso
            WHERE active = 1
              AND ra_deg IS NOT NULL AND dec_deg IS NOT NULL
              AND dec_deg BETWEEN ? AND ?
              AND ra_deg  BETWEEN ? AND ?
              AND (? IS NULL OR id != ?)
            ORDER BY COALESCE(maj_axis_arcmin, 0) DESC
            LIMIT ?
            """,
            (dec_min, dec_max, ra_min, ra_max, exclude_id, exclude_id, limit),
        )
        rows = await cursor.fetchall()

    items = [
        NearbyDsoItem(
            id=int(r["id"]),
            primary_designation=str(r["primary_designation"]),
            ra_deg=float(r["ra_deg"]),
            dec_deg=float(r["dec_deg"]),
            maj_axis_arcmin=float(r["maj_axis_arcmin"])
            if r["maj_axis_arcmin"] is not None
            else None,
            min_axis_arcmin=float(r["min_axis_arcmin"])
            if r["min_axis_arcmin"] is not None
            else None,
            obj_type=str(r["obj_type"]),
        )
        for r in rows
    ]
    return NearbyDsosResponse(items=items)


@router.post("/thumbnails/cache/clear", response_model=CacheClearResponse)
async def clear_thumbnail_cache() -> CacheClearResponse:
    async with get_db() as conn:
        deleted = await image_cache.clear_all(conn)
    thumbnails.reset_failure_backoff()
    sky_tile_cache.reset_failure_backoff()
    # Bump the cache-generation counter so clients can discriminate
    # newly-fetched images from whatever the browser HTTP-cache holds
    # under the old URLs. Every thumbnail URL carries ``&_g=N`` sourced
    # from this counter.
    settings = await get_settings()
    await update_settings_partial(
        {"thumbnail_cache_generation": settings.thumbnail_cache_generation + 1}
    )
    image_cache.budget_changed()
    return CacheClearResponse(deleted_files=deleted)


@router.get("/thumbnails/cache/stats", response_model=ThumbnailCacheStats)
async def thumbnail_cache_stats() -> ThumbnailCacheStats:
    settings = await get_settings()
    max_bytes = settings.thumbnail_cache_max_mb * 1024 * 1024
    async with get_db() as conn:
        stats = await image_cache.combined_stats(conn, max_bytes=max_bytes)
    return ThumbnailCacheStats(
        **stats,
        generation=settings.thumbnail_cache_generation,
    )


# ── Sky-tile cache (v0.18.0 / Pass C) ────────────────────────────────────────


# HiPS surveys the sky-tile endpoint will fetch from. Limiting to a
# known allow-list keeps the cache URL space bounded and prevents
# clients from pointing CDS at arbitrary survey paths.
_ALLOWED_HIPS_SURVEYS = frozenset({"CDS/P/DSS2/color"})


@router.get("/sky-tile-grid", response_model=SkyTileGridLayout)
def get_sky_tile_grid(
    ra_deg: float = Query(..., ge=0.0, lt=360.0),
    dec_deg: float = Query(..., ge=-90.0, le=90.0),
    tier: Literal["narrow", "med", "wide"] | None = Query(
        None, description="Explicit tier. If omitted, derived from ``fov_major_deg``."
    ),
    fov_major_deg: float | None = Query(
        None, gt=0.0, le=60.0, description="Rig major FOV; selects a tier if ``tier`` is absent."
    ),
    extent_deg: float = Query(..., gt=0.0, le=60.0),
) -> SkyTileGridLayout:
    """Compute the cell layout for a simulator or preview view.

    Pure math — no CDS calls, no disk I/O. Runs in a few milliseconds.
    The frontend uses the returned ``cells`` list (each with identity
    + top-left composite pixel position) to request cell JPEGs via
    ``/api/planner/sky-tile`` and stitch them into the viewport.

    Caller must supply either ``tier`` directly, or ``fov_major_deg``
    for the backend to derive the tier from.
    """
    if tier is None:
        if fov_major_deg is None:
            raise HTTPException(
                status_code=400,
                detail="Supply either ``tier`` or ``fov_major_deg``.",
            )
        tier_spec = tier_for_fov(fov_major_deg)
    else:
        tier_spec = TIERS[tier]

    layout = compute_grid_layout(
        center_ra_deg=ra_deg,
        center_dec_deg=dec_deg,
        tier_name=tier_spec.name,
        extent_deg=extent_deg,
    )
    return SkyTileGridLayout(
        nside=layout.nside,
        ipix=layout.ipix,
        tangent_ra_deg=layout.tangent_ra_deg,
        tangent_dec_deg=layout.tangent_dec_deg,
        tier=layout.tier,
        cell_size_deg=layout.cell_size_deg,
        cell_width_px=layout.cell_width_px,
        cell_height_px=layout.cell_height_px,
        composite_width_px=layout.composite_width_px,
        composite_height_px=layout.composite_height_px,
        view_center_pixel_x=layout.view_center_pixel_x,
        view_center_pixel_y=layout.view_center_pixel_y,
        cells=[
            SkyTileCellLayout(
                nside=c.nside,
                ipix=c.ipix,
                tier=c.tier,
                cell_i=c.cell_i,
                cell_j=c.cell_j,
                pixel_x=c.pixel_x,
                pixel_y=c.pixel_y,
            )
            for c in layout.cells
        ],
    )


@router.get("/sky-tile")
async def get_sky_tile(
    hips: str = Query("CDS/P/DSS2/color", description="HiPS survey path."),
    nside: int = Query(..., ge=1, le=4096),
    ipix: int = Query(..., ge=0),
    tier: Literal["narrow", "med", "wide"] = Query(...),
    cell_i: int = Query(..., ge=-256, le=256),
    cell_j: int = Query(..., ge=-256, le=256),
    wait_ms: int = Query(0, ge=0, le=10000),
) -> Response:
    """Serve one HEALPix-regional TAN cell from the sky-tile cache.

    Cells are keyed by sky region + tier + cell offset — no DSO. Two
    DSOs whose 5×5 simulator views overlap in the same HEALPix region
    share every cell in the overlap. On a cache miss the endpoint
    schedules a background render from DSS2 colour HiPS tiles using the
    shared cell WCS (one tangent point for every cell in the region) and,
    with ``wait_ms > 0``, holds the request open under
    ``asyncio.shield`` so the real image ships in the same round trip.

    Returns 200 with the JPEG on a hit, 202 + 1×1 PNG placeholder on
    miss (client polls), or 204 during the 10-minute failure backoff.
    """
    if hips not in _ALLOWED_HIPS_SURVEYS:
        raise HTTPException(status_code=400, detail=f"Unsupported HiPS survey: {hips!r}")
    # ipix upper bound is 12 * nside² (HEALPix definition).
    if ipix >= 12 * nside * nside:
        raise HTTPException(
            status_code=400,
            detail=f"ipix={ipix} exceeds {12 * nside * nside - 1} for nside={nside}",
        )
    tier_name: Tier = tier  # Literal narrows to Tier.
    tier_spec = TIERS[tier_name]

    # Region tangent is a deterministic function of (nside, ipix).
    # Compute once and hand to the cache service so cells within the
    # region all share it.
    region_ra, region_dec = tangent_for_ipix(ipix)

    settings = await get_settings()
    max_bytes = settings.thumbnail_cache_max_mb * 1024 * 1024

    key = make_cell_key(
        hips_survey=hips,
        healpix_nside=nside,
        healpix_ipix=ipix,
        tier=tier_spec,
        cell_i=cell_i,
        cell_j=cell_j,
    )

    async with get_db() as conn:
        result = await sky_tile_cache.get_cell(
            conn,
            key=key,
            region_ra_deg=region_ra,
            region_dec_deg=region_dec,
            max_cache_bytes=max_bytes,
            conn_factory=get_db,
            wait_timeout_s=wait_ms / 1000.0,
        )

    if result.status == "hit":
        return Response(
            content=result.body,
            media_type=result.content_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )
    if result.status == "placeholder":
        # Same no-store contract as the thumbnails endpoint: the client
        # polls via a ``__v`` cache-buster, so a cached placeholder
        # would defeat the retry loop.
        return Response(
            content=result.body,
            media_type=result.content_type,
            status_code=202,
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )
    return Response(
        status_code=204,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"},
    )


@router.post("/sky-tile/cache/clear", response_model=CacheClearResponse)
async def clear_sky_tile_cache() -> CacheClearResponse:
    async with get_db() as conn:
        deleted = await sky_tile_cache.clear_cache(conn)
    settings = await get_settings()
    await update_settings_partial(
        {"thumbnail_cache_generation": settings.thumbnail_cache_generation + 1}
    )
    image_cache.budget_changed()
    return CacheClearResponse(deleted_files=deleted)


@router.get("/sky-tile/cache/stats", response_model=ThumbnailCacheStats)
async def sky_tile_cache_stats() -> ThumbnailCacheStats:
    settings = await get_settings()
    max_bytes = settings.thumbnail_cache_max_mb * 1024 * 1024
    async with get_db() as conn:
        stats = await sky_tile_cache.cache_stats(conn, max_bytes=max_bytes)
    return ThumbnailCacheStats(
        **stats,
        generation=settings.thumbnail_cache_generation,
    )
