"""Tests for the activity console — request tracking middleware and endpoints."""

import time
from datetime import datetime

import pytest
from httpx import ASGITransport, AsyncClient

from nightcrate.api.diagnostics import _records, _redact_query
from nightcrate.main import app


@pytest.fixture(autouse=True)
def _clear_records():
    """Clear tracked records before each test."""
    _records.clear()
    yield
    _records.clear()


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


class TestRequestTracking:
    async def test_requests_are_recorded(self, client: AsyncClient):
        await client.get("/api/images/recent")
        assert len(_records) >= 1
        rec = _records[-1]
        assert rec.path == "/api/images/recent"
        assert rec.method == "GET"
        assert rec.status_code == 200

    async def test_timestamp_is_start_time(self, client: AsyncClient):
        start = time.time()
        await client.get("/api/images/recent")
        rec = _records[-1]
        ts_epoch = datetime.fromisoformat(rec.timestamp).timestamp()
        assert abs(ts_epoch - start) < 1.0

    async def test_duration_is_positive(self, client: AsyncClient):
        await client.get("/api/images/recent")
        assert _records[-1].duration_ms > 0

    async def test_diagnostics_requests_are_skipped(self, client: AsyncClient):
        count_before = len(_records)
        await client.get("/api/diagnostics/activity")
        assert len(_records) == count_before

    async def test_activity_from_header(self, client: AsyncClient):
        await client.get("/api/images/recent", headers={"X-Activity": "Test Activity"})
        assert _records[-1].activity == "Test Activity"

    async def test_activity_from_query_string(self, client: AsyncClient):
        await client.get("/api/images/recent?_activity=From+QS")
        assert _records[-1].activity == "From QS"

    async def test_activity_record_redacts_token(self, client: AsyncClient):
        await client.delete("/api/app/install-reservation?token=abc")
        assert _records[-1].query == "token=…"


class TestActivityEndpoint:
    async def test_empty_activity(self, client: AsyncClient):
        resp = await client.get("/api/diagnostics/activity")
        assert resp.status_code == 200
        assert resp.json()["groups"] == []

    async def test_groups_by_activity(self, client: AsyncClient):
        await client.get("/api/images/recent", headers={"X-Activity": "Group A"})
        await client.get("/api/images/recent", headers={"X-Activity": "Group A"})
        await client.get("/api/images/recent", headers={"X-Activity": "Group B"})
        data = (await client.get("/api/diagnostics/activity")).json()
        assert len(data["groups"]) == 2
        assert data["groups"][0]["activity"] == "Group A"
        assert len(data["groups"][0]["requests"]) == 2
        assert data["groups"][1]["activity"] == "Group B"
        assert len(data["groups"][1]["requests"]) == 1

    async def test_clear_activity(self, client: AsyncClient):
        await client.get("/api/images/recent")
        assert len(_records) > 0
        resp = await client.delete("/api/diagnostics/activity")
        assert resp.status_code == 200
        assert len(_records) == 0


def test_redact_query_replaces_every_token():
    assert _redact_query("token=abc&x=1&token=def") == "token=…&x=1&token=…"
