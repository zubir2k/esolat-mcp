"""Unit tests for esolat-mcp server tools, helpers, and HTTP auth middleware."""
from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

import server


def test_is_malaysia_and_haversine() -> None:
    assert server.is_malaysia(3.02, 101.79) is True
    assert server.is_malaysia(51.50, -0.12) is False
    dist = server.haversine_distance(3.0, 101.7, 3.0, 101.7)
    assert dist == 0.0
    assert server.haversine_distance(3.0, 101.7, 3.1, 101.8) > 10.0


async def test_get_current_time() -> None:
    res = await server.get_current_time()
    assert res["source"] == "server"
    assert res["current_time_utc"].endswith("Z")


async def test_resolve_location_coordinates_and_errors() -> None:
    assert await server.resolve_location(latitude=3.02, longitude=101.79) == (3.02, 101.79)
    err = await server.resolve_location()
    assert "error" in err


async def test_resolve_location_nominatim_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    server._geocode_cache.clear()
    mock_resp = MagicMock()
    mock_resp.json.return_value = [{"lat": "3.004", "lon": "101.788"}]
    mock_get = AsyncMock(return_value=mock_resp)
    monkeypatch.setattr(server.http_client, "get", mock_get)

    coords = await server.resolve_location(location_name="Kajang")
    assert coords == (3.004, 101.788)
    # Second call hits cache
    assert await server.resolve_location(location_name=" kajang ") == (3.004, 101.788)
    assert mock_get.await_count == 1


async def test_get_monthly_prayer_times_range_validation() -> None:
    bad_pair = await server.get_monthly_prayer_times(
        latitude=3.0, longitude=101.7, start_date="2026-10-01"
    )
    assert "error" in bad_pair

    bad_order = await server.get_monthly_prayer_times(
        latitude=3.0, longitude=101.7, start_date="2026-10-10", end_date="2026-10-01"
    )
    assert "error" in bad_order

    too_long = await server.get_monthly_prayer_times(
        latitude=3.0, longitude=101.7, start_date="2026-01-01", end_date="2026-04-01"
    )
    assert "error" in too_long


async def test_get_next_prayer_computes_countdown(monkeypatch: pytest.MonkeyPatch) -> None:
    sample_day = {
        "date": "2026-10-28",
        "fajr": "2026-10-27T21:48:00Z",
        "syuruk": "2026-10-27T23:00:00Z",
        "dhuha": "2026-10-27T23:28:00Z",
        "dhuhr": "2026-10-28T05:00:00Z",
        "asr": "2026-10-28T08:15:00Z",
        "maghrib": "2026-10-28T10:59:00Z",
        "isha": "2026-10-28T12:10:00Z",
        "hijri_raw": "1448-05-17",
        "hijri_full": "17 Jamadil Awwal 1448",
    }
    monkeypatch.setattr(
        server,
        "_fetch_month_cached",
        AsyncMock(return_value={"zone": "SGR01", "prayers": [sample_day]}),
    )

    fixed_now = datetime.datetime(2026, 10, 28, 4, 0, 0, tzinfo=datetime.timezone.utc)

    class _FixedDateTime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(server.datetime, "datetime", _FixedDateTime)
    res = await server.get_next_prayer(latitude=3.02, longitude=101.79)
    assert res["zone"] == "SGR01"
    assert res["current_prayer"]["name"] == "dhuha"
    assert res["next_prayer"]["name"] == "dhuhr"
    assert res["next_prayer"]["time_remaining_minutes"] == 60
    assert res["next_prayer"]["time_remaining_human"] == "1h"


async def test_find_nearest_mosques_jakim_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server, "async_fetch_nearby", AsyncMock(side_effect=server.JejakMasjidError("down"))
    )
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "locationData": [
            {"nama_masjid": "Masjid Jamek Kajang", "latitud": "2.993", "longitud": "101.787"}
        ]
    }
    monkeypatch.setattr(server.http_client, "get", AsyncMock(return_value=mock_resp))

    mosques = await server.find_nearest_mosques(latitude=3.0, longitude=101.79, distance_km=5)
    assert len(mosques) == 1
    assert mosques[0]["name"] == "Masjid Jamek Kajang"
    assert "maps.google.com" in mosques[0]["google_maps_link"]


async def test_get_yearly_islamic_events(monkeypatch: pytest.MonkeyPatch) -> None:
    server._events_cache.clear()
    fake_event = SimpleNamespace(to_dict=lambda: {"event": "Awal Muharram", "date": "2026-06-17"})
    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=False)
    fake_client.get_islamic_events = AsyncMock(return_value=[fake_event])

    with patch.object(server, "EsolatClient", return_value=fake_client):
        events = await server.get_yearly_islamic_events(
            latitude=3.02, longitude=101.79, target_year=2026
        )
    assert events == [{"event": "Awal Muharram", "date": "2026-06-17"}]


def test_http_middleware_auth_and_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "WEBHOOK_TOKEN", "test_secret_token_123")
    monkeypatch.setattr(
        server,
        "_build_status_payload",
        AsyncMock(return_value={"status": "ONLINE", "version": server.CURRENT_VERSION}),
    )

    async def _mcp_ok(request):
        return PlainTextResponse("mcp-ok")

    app = Starlette(routes=[Route("/mcp", _mcp_ok, methods=["POST"])])
    app.add_middleware(server.SecurePathAndDashboardMiddleware)
    client = TestClient(app)

    assert client.get("/").status_code == 200
    assert client.get("/health").status_code == 401

    headers = {"Authorization": "Bearer test_secret_token_123"}
    assert client.get("/health", headers=headers).status_code == 200
    assert client.post("/health", headers=headers).status_code == 405
    assert client.get("/unknown", headers=headers).status_code == 404
    assert client.post("/mcp", headers=headers).text == "mcp-ok"

    # Legacy webhook prefix
    assert client.get("/api/webhook/test_secret_token_123/health").status_code == 200
    assert client.post("/api/webhook/test_secret_token_123/mcp").text == "mcp-ok"
