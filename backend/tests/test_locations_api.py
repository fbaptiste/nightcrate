"""Tests for the locations API endpoints."""

import pytest
from httpx import ASGITransport, AsyncClient

from nightcrate.db.session import get_db
from nightcrate.main import app


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


SAMPLE_LOCATION = {
    "name": "Backyard Observatory",
    "latitude": 34.05,
    "longitude": -118.25,
    "elevation_m": 100.0,
    "timezone": "America/Los_Angeles",
    "bortle_class": 6,
    "sqm_reading": 18.5,
    "city": "Los Angeles",
    "state_province": "CA",
    "country": "US",
    "postal_code": "90001",
    "notes": "Light-polluted urban site",
}


def _make_location(**overrides) -> dict:
    """Return a location payload with optional overrides."""
    loc = {**SAMPLE_LOCATION, **overrides}
    return loc


# ---------------------------------------------------------------------------
# Basic CRUD
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_create_and_read_location(client):
    """Create a location, then read it back by ID."""
    resp = await client.post("/api/locations", json=SAMPLE_LOCATION)
    assert resp.status_code == 201
    data = resp.json()
    assert data["name"] == SAMPLE_LOCATION["name"]
    assert data["latitude"] == SAMPLE_LOCATION["latitude"]
    assert data["longitude"] == SAMPLE_LOCATION["longitude"]
    assert data["timezone"] == SAMPLE_LOCATION["timezone"]
    assert data["bortle_class"] == SAMPLE_LOCATION["bortle_class"]
    assert data["is_default"] is True  # First location auto-promoted
    assert "id" in data
    assert "created_at" in data
    assert "updated_at" in data

    loc_id = data["id"]
    get_resp = await client.get(f"/api/locations/{loc_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["name"] == SAMPLE_LOCATION["name"]


@pytest.mark.anyio
async def test_update_location(client):
    """Create a location, update all fields, verify changes."""
    create = await client.post("/api/locations", json=SAMPLE_LOCATION)
    loc_id = create.json()["id"]

    update_payload = {
        "name": "Updated Name",
        "latitude": 45.0,
        "longitude": -90.0,
        "elevation_m": 500.0,
        "timezone": "America/Chicago",
        "bortle_class": 3,
        "sqm_reading": 21.0,
        "city": "Rural Town",
        "state_province": "WI",
        "country": "US",
        "postal_code": "54000",
        "notes": "Dark sky site",
    }

    resp = await client.put(f"/api/locations/{loc_id}", json=update_payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "Updated Name"
    assert data["latitude"] == 45.0
    assert data["timezone"] == "America/Chicago"
    assert data["bortle_class"] == 3


@pytest.mark.anyio
async def test_delete_location_soft_deletes(client):
    """Delete marks `active=0` but keeps the row — the default list hides it,
    GET by id still returns it (so callers can show retired items when they
    want to), and `?include_retired=true` puts it back in the list."""
    create = await client.post("/api/locations", json=SAMPLE_LOCATION)
    loc_id = create.json()["id"]

    del_resp = await client.delete(f"/api/locations/{loc_id}")
    assert del_resp.status_code == 200
    assert del_resp.json()["ok"] is True

    # GET by id: still returns (active=False).
    get_resp = await client.get(f"/api/locations/{loc_id}")
    assert get_resp.status_code == 200
    assert get_resp.json()["active"] is False

    # Default list: excludes retired rows.
    list_default = await client.get("/api/locations")
    assert all(row["id"] != loc_id for row in list_default.json())

    # With include_retired: shows it.
    list_all = await client.get("/api/locations?include_retired=true")
    assert any(row["id"] == loc_id for row in list_all.json())


@pytest.mark.anyio
async def test_restore_location(client):
    """Soft-deleted location can be restored via POST /{id}/restore."""
    create = await client.post("/api/locations", json=SAMPLE_LOCATION)
    loc_id = create.json()["id"]
    await client.delete(f"/api/locations/{loc_id}")

    restore = await client.post(f"/api/locations/{loc_id}/restore")
    assert restore.status_code == 200
    assert restore.json()["active"] is True

    # And the default list contains it again.
    list_default = await client.get("/api/locations")
    assert any(row["id"] == loc_id for row in list_default.json())


@pytest.mark.anyio
async def test_list_locations(client):
    """Create two locations, list them, verify order (default first)."""
    await client.post("/api/locations", json=_make_location(name="Zebra Site"))
    await client.post("/api/locations", json=_make_location(name="Alpha Site"))

    resp = await client.get("/api/locations")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 2
    # Default should be first
    assert data[0]["is_default"] is True


# ---------------------------------------------------------------------------
# Default location promotion
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_delete_default_promotes_next(client):
    """Delete the default location; the next one should become default."""
    loc1 = (await client.post("/api/locations", json=_make_location(name="Site A"))).json()
    loc2 = (await client.post("/api/locations", json=_make_location(name="Site B"))).json()

    # First location is auto-default
    assert loc1["is_default"] is True
    assert loc2["is_default"] is False

    # Delete the default
    await client.delete(f"/api/locations/{loc1['id']}")

    # Second should now be default
    get_resp = await client.get(f"/api/locations/{loc2['id']}")
    assert get_resp.json()["is_default"] is True


# ---------------------------------------------------------------------------
# Unique name constraint
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_duplicate_name_rejected(client):
    """Creating two locations with the same name returns 409."""
    await client.post("/api/locations", json=SAMPLE_LOCATION)
    resp = await client.post("/api/locations", json=SAMPLE_LOCATION)
    assert resp.status_code == 409
    assert "already exists" in resp.json()["detail"].lower()


@pytest.mark.anyio
async def test_update_to_duplicate_name_rejected(client):
    """Updating a location name to an existing name returns 409."""
    await client.post("/api/locations", json=_make_location(name="Site A"))
    loc2 = (await client.post("/api/locations", json=_make_location(name="Site B"))).json()

    resp = await client.put(f"/api/locations/{loc2['id']}", json={"name": "Site A"})
    assert resp.status_code == 409


# ---------------------------------------------------------------------------
# Partial update
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_partial_update_preserves_fields(client):
    """Update only the name; other fields stay unchanged."""
    create = await client.post("/api/locations", json=SAMPLE_LOCATION)
    original = create.json()

    resp = await client.put(f"/api/locations/{original['id']}", json={"name": "New Name"})
    assert resp.status_code == 200
    updated = resp.json()

    assert updated["name"] == "New Name"
    # Everything else should be the same
    assert updated["latitude"] == original["latitude"]
    assert updated["longitude"] == original["longitude"]
    assert updated["timezone"] == original["timezone"]
    assert updated["bortle_class"] == original["bortle_class"]
    assert updated["sqm_reading"] == original["sqm_reading"]
    assert updated["city"] == original["city"]
    assert updated["country"] == original["country"]
    assert updated["notes"] == original["notes"]


async def _seed_weather_cache(location_id: int) -> None:
    async with get_db() as conn:
        await conn.execute(
            """
            INSERT INTO weather_cache (
                location_id, source, start_date, end_date, response_json
            ) VALUES (?, 'forecast', '2026-10-17', '2026-10-24', '{}')
            """,
            (location_id,),
        )
        await conn.commit()


async def _weather_cache_count(location_id: int) -> int:
    async with get_db() as conn:
        cursor = await conn.execute(
            "SELECT COUNT(*) FROM weather_cache WHERE location_id = ?",
            (location_id,),
        )
        row = await cursor.fetchone()
    return row[0]


@pytest.mark.anyio
async def test_coordinate_update_clears_weather_cache(client):
    location = (await client.post("/api/locations", json=SAMPLE_LOCATION)).json()
    await _seed_weather_cache(location["id"])

    response = await client.put(
        f"/api/locations/{location['id']}",
        json={"latitude": 35.0},
    )

    assert response.status_code == 200
    assert await _weather_cache_count(location["id"]) == 0


@pytest.mark.anyio
async def test_name_update_preserves_weather_cache(client):
    location = (await client.post("/api/locations", json=SAMPLE_LOCATION)).json()
    await _seed_weather_cache(location["id"])

    response = await client.put(
        f"/api/locations/{location['id']}",
        json={"name": "Renamed Observatory"},
    )

    assert response.status_code == 200
    assert await _weather_cache_count(location["id"]) == 1


# ---------------------------------------------------------------------------
# Set default endpoint
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_set_default(client):
    """POST /api/locations/{id}/set-default clears old default."""
    loc1 = (await client.post("/api/locations", json=_make_location(name="Site A"))).json()
    loc2 = (await client.post("/api/locations", json=_make_location(name="Site B"))).json()

    assert loc1["is_default"] is True

    # Make loc2 the default
    resp = await client.post(f"/api/locations/{loc2['id']}/set-default")
    assert resp.status_code == 200
    assert resp.json()["is_default"] is True

    # loc1 should no longer be default
    loc1_refreshed = (await client.get(f"/api/locations/{loc1['id']}")).json()
    assert loc1_refreshed["is_default"] is False


@pytest.mark.anyio
async def test_get_default_location(client):
    """GET /api/locations/default returns the default location."""
    await client.post("/api/locations", json=_make_location(name="Site A"))

    resp = await client.get("/api/locations/default")
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "Site A"
    assert data["is_default"] is True


@pytest.mark.anyio
async def test_get_default_location_none(client):
    """GET /api/locations/default returns null when no locations exist."""
    resp = await client.get("/api/locations/default")
    assert resp.status_code == 200
    assert resp.json() is None


# ---------------------------------------------------------------------------
# Delete last location
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_delete_last_location(client):
    """Delete the only location; list should be empty."""
    loc = (await client.post("/api/locations", json=SAMPLE_LOCATION)).json()
    await client.delete(f"/api/locations/{loc['id']}")

    resp = await client.get("/api/locations")
    assert resp.status_code == 200
    assert resp.json() == []


# ---------------------------------------------------------------------------
# 404 on missing
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_get_nonexistent_location(client):
    resp = await client.get("/api/locations/99999")
    assert resp.status_code == 404


@pytest.mark.anyio
async def test_update_nonexistent_location(client):
    resp = await client.put("/api/locations/99999", json={"name": "Nope"})
    assert resp.status_code == 404


@pytest.mark.anyio
async def test_delete_nonexistent_location(client):
    resp = await client.delete("/api/locations/99999")
    assert resp.status_code == 404


@pytest.mark.anyio
async def test_set_default_nonexistent_location(client):
    resp = await client.post("/api/locations/99999/set-default")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Geographic timezone
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_create_location_sets_geo_timezone(client):
    """Creating a location with Paris coords should set geo_timezone to Europe/Paris."""
    loc = _make_location(name="Paris", latitude=48.8566, longitude=2.3522, timezone="Europe/Paris")
    resp = await client.post("/api/locations", json=loc)
    assert resp.status_code == 201
    data = resp.json()
    assert data["geo_timezone"] == "Europe/Paris"


@pytest.mark.anyio
async def test_create_location_preserves_custom_timezone(client):
    """User sets display timezone to Phoenix for a Paris location."""
    loc = _make_location(
        name="Paris Remote", latitude=48.8566, longitude=2.3522, timezone="America/Phoenix"
    )
    resp = await client.post("/api/locations", json=loc)
    assert resp.status_code == 201
    data = resp.json()
    assert data["timezone"] == "America/Phoenix"
    assert data["geo_timezone"] == "Europe/Paris"


@pytest.mark.anyio
async def test_update_coordinates_recomputes_geo_timezone(client):
    """Changing coordinates should update geo_timezone."""
    loc = _make_location(name="Moving", latitude=48.8566, longitude=2.3522, timezone="Europe/Paris")
    resp = await client.post("/api/locations", json=loc)
    loc_id = resp.json()["id"]
    assert resp.json()["geo_timezone"] == "Europe/Paris"

    # Move to Tokyo
    tokyo = {"latitude": 35.6762, "longitude": 139.6503}
    resp = await client.put(f"/api/locations/{loc_id}", json=tokyo)
    assert resp.status_code == 200
    assert resp.json()["geo_timezone"] == "Asia/Tokyo"


@pytest.mark.anyio
async def test_saving_unmoved_location_keeps_corrected_geo_timezone(client):
    """The form resends the position on every save; only a move looks the zone up again."""
    loc = _make_location(name="Border", latitude=33.4484, longitude=-112.074)
    created = (await client.post("/api/locations", json=loc)).json()
    assert created["geo_timezone"] == "America/Phoenix"
    url = f"/api/locations/{created['id']}"
    await client.put(url, json={"geo_timezone": "America/Denver"})

    unmoved = await client.put(url, json={**loc, "notes": "changed"})
    assert unmoved.json()["geo_timezone"] == "America/Denver"
    assert unmoved.json()["notes"] == "changed"

    moved = await client.put(url, json={**loc, "latitude": 35.6762, "longitude": 139.6503})
    assert moved.json()["geo_timezone"] == "Asia/Tokyo"


@pytest.mark.anyio
async def test_saving_unmoved_location_fills_missing_geo_timezone(client):
    loc = _make_location(name="Older", latitude=33.4484, longitude=-112.074)
    created = (await client.post("/api/locations", json=loc)).json()
    async with get_db() as conn:
        await conn.execute("UPDATE location SET geo_timezone = NULL WHERE id = ?", (created["id"],))
        await conn.commit()
    saved = await client.put(f"/api/locations/{created['id']}", json=loc)
    assert saved.json()["geo_timezone"] == "America/Phoenix"


@pytest.mark.anyio
async def test_update_coordinates_preserves_display_timezone(client):
    """Changing coordinates should NOT change the user's display timezone."""
    loc = _make_location(
        name="Remote Obs", latitude=48.8566, longitude=2.3522, timezone="America/Phoenix"
    )
    resp = await client.post("/api/locations", json=loc)
    loc_id = resp.json()["id"]

    tokyo = {"latitude": 35.6762, "longitude": 139.6503}
    resp = await client.put(f"/api/locations/{loc_id}", json=tokyo)
    assert resp.status_code == 200
    data = resp.json()
    assert data["timezone"] == "America/Phoenix"  # unchanged
    assert data["geo_timezone"] == "Asia/Tokyo"  # updated


@pytest.mark.anyio
async def test_update_non_coordinate_fields_preserves_geo_timezone(client):
    """Updating name/notes should not recompute geo_timezone."""
    loc = _make_location(name="Stable", latitude=48.8566, longitude=2.3522, timezone="Europe/Paris")
    resp = await client.post("/api/locations", json=loc)
    loc_id = resp.json()["id"]

    resp = await client.put(f"/api/locations/{loc_id}", json={"name": "Renamed"})
    assert resp.status_code == 200
    assert resp.json()["geo_timezone"] == "Europe/Paris"


@pytest.mark.anyio
async def test_geo_timezone_endpoint_paris(client):
    """Lookup endpoint returns Europe/Paris for Paris coordinates."""
    resp = await client.get("/api/locations/geo-timezone?latitude=48.8566&longitude=2.3522")
    assert resp.status_code == 200
    assert resp.json()["geo_timezone"] == "Europe/Paris"


@pytest.mark.anyio
async def test_geo_timezone_endpoint_phoenix(client):
    """Lookup endpoint returns America/Phoenix for Phoenix coordinates."""
    resp = await client.get("/api/locations/geo-timezone?latitude=33.4484&longitude=-112.0740")
    assert resp.status_code == 200
    assert resp.json()["geo_timezone"] == "America/Phoenix"


@pytest.mark.anyio
async def test_geo_timezone_endpoint_southern_hemisphere(client):
    """Lookup endpoint works for southern hemisphere (Chile)."""
    resp = await client.get("/api/locations/geo-timezone?latitude=-30.2&longitude=-70.8")
    assert resp.status_code == 200
    assert resp.json()["geo_timezone"] == "America/Santiago"


@pytest.mark.anyio
async def test_geo_timezone_endpoint_invalid_coords(client):
    """Lookup endpoint rejects out-of-range coordinates."""
    resp = await client.get("/api/locations/geo-timezone?latitude=100&longitude=0")
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_geo_timezone_endpoint_ocean(client):
    """Lookup endpoint returns a timezone even for mid-ocean coordinates."""
    resp = await client.get("/api/locations/geo-timezone?latitude=0&longitude=-30")
    assert resp.status_code == 200
    # Ocean coords may return Etc/GMT+X — just verify it's non-null
    assert resp.json()["geo_timezone"] is not None


# ── Atomic create with horizons (v0.20.0 Option B) ──────────────────────────


@pytest.mark.anyio
async def test_create_location_auto_seeds_default_horizon_when_horizons_absent(client):
    """Legacy behavior — omit ``horizons`` → backend auto-seeds a 0° flat default."""
    loc = _make_location(name="NoSeed", latitude=33.0, longitude=-111.0, timezone="America/Phoenix")
    resp = await client.post("/api/locations", json=loc)
    assert resp.status_code == 201
    loc_id = resp.json()["id"]

    hz = (await client.get(f"/api/locations/{loc_id}/horizons")).json()
    assert len(hz) == 1
    assert hz[0]["type"] == "artificial"
    assert hz[0]["flat_altitude_deg"] == 0.0
    assert hz[0]["is_default"] is True


@pytest.mark.anyio
async def test_create_location_with_horizons_skips_auto_seed(client):
    """When ``horizons`` is provided, the server uses them verbatim and does
    NOT also add a 0° auto-seed."""
    loc = _make_location(
        name="WithHorizons",
        latitude=33.0,
        longitude=-111.0,
        timezone="America/Phoenix",
    )
    loc["horizons"] = [
        {"name": "15° flat", "type": "artificial", "flat_altitude_deg": 15.0, "is_default": True},
        {"name": "30° flat", "type": "artificial", "flat_altitude_deg": 30.0, "is_default": False},
    ]
    resp = await client.post("/api/locations", json=loc)
    assert resp.status_code == 201
    loc_id = resp.json()["id"]

    hz = (await client.get(f"/api/locations/{loc_id}/horizons")).json()
    assert len(hz) == 2
    names = sorted(h["name"] for h in hz)
    assert names == ["15° flat", "30° flat"]
    # No 0° auto-seed.
    assert not any(h["flat_altitude_deg"] == 0.0 for h in hz)
    # Exactly one default, on the 15° horizon.
    defaults = [h for h in hz if h["is_default"]]
    assert len(defaults) == 1
    assert defaults[0]["name"] == "15° flat"


@pytest.mark.anyio
async def test_create_location_with_custom_horizon_atomic(client):
    """Custom horizon seeds with points are inserted in the same
    transaction as the location."""
    loc = _make_location(
        name="Custom",
        latitude=33.0,
        longitude=-111.0,
        timezone="America/Phoenix",
    )
    loc["horizons"] = [
        {
            "name": "My rooftop",
            "type": "custom",
            "points": [
                {"azimuth_deg": 0, "altitude_deg": 5},
                {"azimuth_deg": 90, "altitude_deg": 10},
                {"azimuth_deg": 180, "altitude_deg": 8},
                {"azimuth_deg": 270, "altitude_deg": 12},
            ],
            "source": "drawn",
            "is_default": True,
        }
    ]
    resp = await client.post("/api/locations", json=loc)
    assert resp.status_code == 201
    loc_id = resp.json()["id"]

    hz = (await client.get(f"/api/locations/{loc_id}/horizons")).json()
    assert len(hz) == 1
    assert hz[0]["type"] == "custom"
    assert hz[0]["is_default"] is True
    assert len(hz[0]["points"]) == 4


@pytest.mark.anyio
async def test_create_location_rejects_empty_horizons_list(client):
    """Empty list is 422 — the "≥1 horizon per location" invariant would
    be violated. Either omit the field (to get auto-seed) or provide ≥1."""
    loc = _make_location(
        name="EmptyList", latitude=33.0, longitude=-111.0, timezone="America/Phoenix"
    )
    loc["horizons"] = []
    resp = await client.post("/api/locations", json=loc)
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_create_location_rejects_multiple_defaults(client):
    loc = _make_location(
        name="TwoDefaults", latitude=33.0, longitude=-111.0, timezone="America/Phoenix"
    )
    loc["horizons"] = [
        {"name": "a", "type": "artificial", "flat_altitude_deg": 10.0, "is_default": True},
        {"name": "b", "type": "artificial", "flat_altitude_deg": 20.0, "is_default": True},
    ]
    resp = await client.post("/api/locations", json=loc)
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_create_location_rejects_no_default(client):
    loc = _make_location(
        name="NoDefault", latitude=33.0, longitude=-111.0, timezone="America/Phoenix"
    )
    loc["horizons"] = [
        {"name": "a", "type": "artificial", "flat_altitude_deg": 10.0, "is_default": False},
    ]
    resp = await client.post("/api/locations", json=loc)
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_create_location_rejects_two_customs(client):
    loc = _make_location(
        name="TwoCustoms", latitude=33.0, longitude=-111.0, timezone="America/Phoenix"
    )
    points = [
        {"azimuth_deg": 0, "altitude_deg": 5},
        {"azimuth_deg": 180, "altitude_deg": 8},
    ]
    loc["horizons"] = [
        {"name": "first", "type": "custom", "points": points, "is_default": True},
        {"name": "second", "type": "custom", "points": points, "is_default": False},
    ]
    resp = await client.post("/api/locations", json=loc)
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_create_location_rejects_duplicate_horizon_names(client):
    loc = _make_location(
        name="DupNames", latitude=33.0, longitude=-111.0, timezone="America/Phoenix"
    )
    loc["horizons"] = [
        {"name": "a", "type": "artificial", "flat_altitude_deg": 10.0, "is_default": True},
        {"name": "a", "type": "artificial", "flat_altitude_deg": 20.0, "is_default": False},
    ]
    resp = await client.post("/api/locations", json=loc)
    assert resp.status_code == 422


async def test_timezones_without_system_tz_database(client, no_system_tz_database, monkeypatch):
    """Issue #16: Windows has no system database, so the list must come from tzdata."""
    monkeypatch.setattr("nightcrate.api.locations._TIMEZONES", None)
    response = await client.get("/api/locations/timezones")
    assert response.status_code == 200
    zones = response.json()
    assert "Europe/Rome" in zones
    assert "Australia/Sydney" in zones
