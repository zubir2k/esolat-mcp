"""MCP server for Malaysian (JAKIM) and global (Aladhan) prayer times, mosques, and Hijri events."""
from __future__ import annotations

import asyncio
import datetime
import hmac
import logging
import math
import os
from typing import Any

import aiohttp
from cachetools import TTLCache
from esolat import EsolatClient, EsolatError, get_current_time_utc
import httpx
from jejakmasjid import API_TYPE_MAP, JejakMasjidError, async_fetch_nearby
from mcp.server.fastmcp import FastMCP
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

try:
    from mcp.types import ToolAnnotations

    HAS_TOOL_ANNOTATIONS = True
except ImportError:
    HAS_TOOL_ANNOTATIONS = False

try:
    from mcp.server.transport_security import TransportSecuritySettings

    HAS_TRANSPORT_SECURITY = True
except ImportError:
    HAS_TRANSPORT_SECURITY = False

logger = logging.getLogger("esolat-mcp")

CURRENT_VERSION = "1.2.1"
PYPI_PACKAGE_NAME = "esolat-mcp"

PORT = int(os.environ.get("PORT", "8626"))
HOST = os.environ.get("HOST", "0.0.0.0")  # nosec B104 — Docker/LAN access guarded by token middleware
TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio").lower()


def _resolve_webhook_token() -> str:
    """Validate and return the HTTP webhook token, failing loudly if unset or default in HTTP mode."""
    raw_token = os.environ.get("MCP_WEBHOOK_TOKEN", "")
    if TRANSPORT == "http":
        if not raw_token:
            raise RuntimeError(
                "[esolat-mcp] MCP_WEBHOOK_TOKEN is not set. "
                "Set a strong random value before starting the HTTP server."
            )
        if raw_token == "esolat_secure_token":
            raise RuntimeError(
                "[esolat-mcp] MCP_WEBHOOK_TOKEN is still set to the insecure default. "
                "Set a strong random value before starting the HTTP server."
            )
    return raw_token or "esolat_secure_token"


WEBHOOK_TOKEN = _resolve_webhook_token()

DHUHA_OFFSET_MINUTES = 28
ISYRAQ_OFFSET_MINUTES = 12
DERIVED_TIMES_NOTE = {
    "dhuha": "Syuruk + 28 min (convention, not directly published by JAKIM)",
    "isyraq": "Syuruk + 12 min (convention, not directly published by JAKIM)",
}
OBLIGATORY_PRAYERS: tuple[tuple[str, str], ...] = (
    ("fajr", "Subuh"),
    ("dhuhr", "Zohor"),
    ("asr", "Asar"),
    ("maghrib", "Maghrib"),
    ("isha", "Isyak"),
)
MALAYSIA_LAT_MIN, MALAYSIA_LAT_MAX = 1.0, 7.5
MALAYSIA_LON_MIN, MALAYSIA_LON_MAX = 99.5, 119.5
MAX_MOSQUES_RETURNED = 15
MAX_RANGE_DAYS = 62
HEALTH_CHECK_TIMEOUT = 5.0

NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
PYPI_PACKAGE_URL = f"https://pypi.org/pypi/{PYPI_PACKAGE_NAME}/json"
ESOLAT_BASE_URL = "https://www.e-solat.gov.my/index.php"
WAKTUSOLAT_HEALTH_URL_TEMPLATE = (
    "https://api.waktusolat.app/v2/solat/gps/3.0219423/101.791623?year={year}&month={month}"
)
JEJAKMASJID_HEALTH_URL = "https://apiv2.jejakmasjid.my/api/map/nearby?lat=3.004&lng=101.788&radius=5"
GOOGLE_MAPS_URL_TEMPLATE = "https://maps.google.com/?q={lat},{lon}"
WAZE_URL_TEMPLATE = "https://waze.com/ul?ll={lat},{lon}&navigate=yes&z=10"

OSM_HEADERS = {"User-Agent": "esolat-mcp-engine/1.0 (Self-Hosted Agent Context)"}

SERVER_INSTRUCTIONS = (
    "Official Malaysian prayer times (JAKIM / e-Solat) and worldwide prayer times (Aladhan), "
    "nearest masjids and suraus (JejakMasjid), and Islamic calendar events. "
    "Reply in the user's language (Bahasa Melayu or English). "
    "Malaysian prayer names: Subuh (Fajr), Zohor (Dhuhr), Asar (Asr), Maghrib, Isyak (Isha). "
    "Imsak, Syuruk (sunrise), Isyraq, and Dhuha are daily markers/sunnah periods, not obligatory prayers. "
    "Waktu berbuka puasa is Maghrib; fasting begins at Subuh, while Imsak is a precautionary mark before Subuh. "
    "The Islamic (Hijri) day begins at Maghrib — use `hijri_now` from `get_next_prayer` for the current Islamic date at this instant. "
    "Never estimate or hallucinate prayer times; if a tool reports times are unavailable, say so clearly."
)


def _annotations(*, idempotent: bool = True, open_world: bool = True) -> ToolAnnotations | None:
    if not HAS_TOOL_ANNOTATIONS:
        return None
    return ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=idempotent,
        openWorldHint=open_world,
    )


http_client = httpx.AsyncClient(follow_redirects=True, timeout=15.0)

_geocode_cache: TTLCache[str, tuple[float, float]] = TTLCache(maxsize=256, ttl=86400)
_prayer_cache: TTLCache[tuple[float, float, int, int], dict[str, Any]] = TTLCache(maxsize=128, ttl=3600)
_events_cache: TTLCache[tuple[bool, int], list[dict[str, Any]]] = TTLCache(maxsize=64, ttl=86400)
_pypi_cache: TTLCache[str, tuple[str, bool]] = TTLCache(maxsize=1, ttl=3600)


def _create_mcp() -> FastMCP:
    if TRANSPORT == "http" and HAS_TRANSPORT_SECURITY:
        return FastMCP(
            "esolat-mcp",
            instructions=SERVER_INSTRUCTIONS,
            stateless_http=True,
            transport_security=TransportSecuritySettings(
                # DNS rebinding protection is intentionally disabled for LAN access;
                # security is enforced via SecurePathAndDashboardMiddleware.
                enable_dns_rebinding_protection=False
            ),
        )
    if TRANSPORT == "http":
        return FastMCP("esolat-mcp", instructions=SERVER_INSTRUCTIONS, stateless_http=True)
    return FastMCP("esolat-mcp", instructions=SERVER_INSTRUCTIONS)


mcp = _create_mcp()


def is_malaysia(lat: float, lon: float) -> bool:
    """Return True when coordinates fall within Malaysia's bounding box."""
    return (MALAYSIA_LAT_MIN <= lat <= MALAYSIA_LAT_MAX) and (
        MALAYSIA_LON_MIN <= lon <= MALAYSIA_LON_MAX
    )


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Return great-circle distance in kilometers between two coordinates."""
    earth_radius_km = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return round(earth_radius_km * c, 2)


async def check_api_status(url: str, headers: dict[str, str] | None = None) -> str:
    """Probe an upstream endpoint and return CONNECTED, DEGRADED, or UNREACHABLE."""
    try:
        res = await http_client.get(url, headers=headers, timeout=HEALTH_CHECK_TIMEOUT)
        return "CONNECTED" if res.status_code in (200, 400, 404) else "DEGRADED"
    except (httpx.HTTPError, ValueError) as err:
        logger.warning("Health check failed for %s: %s", url, err)
        return "UNREACHABLE"


async def check_pypi_version() -> tuple[str, bool]:
    """Return (latest_version, update_available) from PyPI with 1-hour caching."""
    cache_key = "pypi_version"
    if cache_key in _pypi_cache:
        return _pypi_cache[cache_key]
    try:
        response = await http_client.get(PYPI_PACKAGE_URL, timeout=5.0)
        if response.status_code == 200:
            latest = str(response.json()["info"]["version"])
            result = (latest, latest != CURRENT_VERSION)
            _pypi_cache[cache_key] = result
            return result
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as err:
        logger.warning("PyPI version check failed: %s", err)
    return (CURRENT_VERSION, False)


async def resolve_location(
    location_name: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
) -> tuple[float, float] | dict[str, str]:
    """Resolve a place name via Nominatim or validate provided GPS coordinates."""
    if location_name:
        cache_key = location_name.strip().lower()
        if cache_key in _geocode_cache:
            return _geocode_cache[cache_key]
        try:
            response = await http_client.get(
                NOMINATIM_SEARCH_URL,
                params={"q": location_name, "format": "json", "limit": 1},
                headers=OSM_HEADERS,
                timeout=10.0,
            )
            data = response.json()
        except (httpx.RequestError, ValueError) as err:
            logger.error("Geocoding failed for '%s': %s", location_name, err)
            return {
                "error": "Location lookup failed: could not reach or parse OpenStreetMap data. Try again later."
            }
        if not data:
            return {
                "error": f"Location '{location_name}' could not be resolved. Try a different name or use coordinates."
            }
        result = (float(data[0]["lat"]), float(data[0]["lon"]))
        _geocode_cache[cache_key] = result
        return result
    if latitude is not None and longitude is not None:
        return (latitude, longitude)
    return {"error": "Provide either a location_name string or latitude/longitude coordinates."}


@mcp.tool(
    title="Current Server Time (UTC)",
    annotations=_annotations(idempotent=False, open_world=False),
)
async def get_current_time() -> dict[str, str]:
    """
    Returns the current server UTC time.
    Use this tool first when the user asks about current prayer status, time remaining to next prayer,
    or any query that requires comparing current time against prayer times.
    For the Hijri date, use get_monthly_prayer_times or get_yearly_islamic_events instead,
    since the Hijri calendar is region-dependent (moonsighting-based) and those tools
    return the authoritative date sourced from JAKIM/Aladhan.
    """
    return {
        "current_time_utc": get_current_time_utc(),
        "source": "server",
    }


def _parse_utc(iso_str: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))


def _format_duration_human(minutes: int) -> str:
    hours, mins = divmod(max(0, minutes), 60)
    if hours and mins:
        return f"{hours}h {mins}m"
    if hours:
        return f"{hours}h"
    return f"{mins}m"


async def _fetch_month_cached(lat: float, lon: float, year: int, month: int) -> dict[str, Any]:
    cache_key = (round(lat, 4), round(lon, 4), year, month)
    if cache_key in _prayer_cache:
        return _prayer_cache[cache_key]

    try:
        async with EsolatClient() as client:
            prayer_res = await client.get_prayer_times(
                latitude=lat,
                longitude=lon,
                month=month,
                year=year,
            )
            processed_prayers = [p.to_dict() for p in prayer_res.prayers]
    except EsolatError as err:
        logger.error("Error fetching prayer times: %s", err)
        return {"error": f"Failed to fetch prayer times: {err}"}
    except (httpx.HTTPError, aiohttp.ClientError, TimeoutError, ValueError) as err:
        logger.error("Network error fetching prayer times: %s", err)
        return {"error": "Network error while fetching prayer times. Please try again later."}

    result = {
        "zone": prayer_res.zone,
        "prayers": processed_prayers,
    }
    _prayer_cache[cache_key] = result
    return result


def _build_prayer_timeline(
    days: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], str, str, datetime.datetime]]:
    timeline: list[tuple[dict[str, Any], str, str, datetime.datetime]] = []
    for day in days:
        for key, malay_name in OBLIGATORY_PRAYERS:
            if day.get(key):
                timeline.append((day, key, malay_name, _parse_utc(day[key])))
    return timeline


def _determine_current_prayer(
    prev_item: tuple[dict[str, Any], str, str, datetime.datetime] | None,
    next_item: tuple[dict[str, Any], str, str, datetime.datetime],
    now_utc: datetime.datetime,
) -> dict[str, Any] | None:
    if prev_item is None:
        return None
    p_day, p_key, p_malay, _ = prev_item
    if p_key == "fajr" and p_day.get("syuruk") and now_utc >= _parse_utc(p_day["syuruk"]):
        if p_day.get("dhuha") and now_utc >= _parse_utc(p_day["dhuha"]):
            return {
                "name": "dhuha",
                "malay_name": "Dhuha",
                "type": "sunnah",
                "started_at_utc": p_day["dhuha"],
                "ends_at_utc": p_day["dhuhr"],
            }
        return {
            "name": "post_syuruk",
            "malay_name": "Selepas Syuruk",
            "type": "non_prayer",
            "started_at_utc": p_day["syuruk"],
            "ends_at_utc": p_day.get("dhuha") or p_day["dhuhr"],
        }
    ends_at = (
        p_day["syuruk"]
        if (p_key == "fajr" and p_day.get("syuruk"))
        else next_item[0][next_item[1]]
    )
    return {
        "name": p_key,
        "malay_name": p_malay,
        "type": "obligatory",
        "started_at_utc": p_day[p_key],
        "ends_at_utc": ends_at,
    }


@mcp.tool(
    title="Next Prayer & Today's Schedule (Waktu Solat Seterusnya)",
    annotations=_annotations(idempotent=False, open_world=True),
)
async def get_next_prayer(
    location_name: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
) -> dict[str, Any]:
    """
    Returns today's prayer schedule, the current prayer window, the next obligatory prayer
    with exact time remaining (minutes and human-readable duration), the JAKIM zone code,
    and both today's official Hijri date and `hijri_now` (which rolls over at Maghrib).
    Prefer this tool over get_monthly_prayer_times whenever the user asks "what's next?",
    "how long until Maghrib?", "am I still in time for Zohor?", "is it Dhuha time now?",
    or "what are today's prayer times?".
    """
    location = await resolve_location(location_name, latitude, longitude)
    if isinstance(location, dict):
        return location
    lat, lon = location

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    cur = await _fetch_month_cached(lat, lon, now_utc.year, now_utc.month)
    if "error" in cur:
        return cur
    days = list(cur["prayers"])
    if not days:
        return {"error": "No prayer times available for this location."}

    if now_utc < _parse_utc(days[0]["fajr"]):
        prev_y, prev_m = (now_utc.year - 1, 12) if now_utc.month == 1 else (now_utc.year, now_utc.month - 1)
        prev_res = await _fetch_month_cached(lat, lon, prev_y, prev_m)
        if "prayers" in prev_res:
            days = prev_res["prayers"][-2:] + days
    if now_utc >= _parse_utc(days[-1]["maghrib"]):
        next_y, next_m = (now_utc.year + 1, 1) if now_utc.month == 12 else (now_utc.year, now_utc.month + 1)
        next_res = await _fetch_month_cached(lat, lon, next_y, next_m)
        if "prayers" in next_res:
            days = days + next_res["prayers"][:2]

    timeline = _build_prayer_timeline(days)
    next_item = next((item for item in timeline if item[3] > now_utc), None)
    prev_item = next((item for item in reversed(timeline) if item[3] <= now_utc), None)
    if next_item is None:
        return {"error": "Unable to determine the next prayer time."}

    today_idx = min(
        range(len(days)),
        key=lambda i: abs((_parse_utc(days[i]["dhuhr"]) - now_utc).total_seconds()),
    )
    today_day = days[today_idx]

    after_maghrib = bool(today_day.get("maghrib") and now_utc >= _parse_utc(today_day["maghrib"]))
    hijri_source = days[today_idx + 1] if (after_maghrib and today_idx + 1 < len(days)) else today_day
    hijri_now = {
        "hijri_raw": hijri_source.get("hijri_raw"),
        "hijri_full": hijri_source.get("hijri_full"),
        "rolled_over_at_maghrib": after_maghrib and hijri_source is not today_day,
    }

    current_prayer = _determine_current_prayer(prev_item, next_item, now_utc)
    remaining_mins = max(1, int((next_item[3] - now_utc).total_seconds() // 60))
    return {
        "current_time_utc": now_iso,
        "zone": cur["zone"],
        "hijri_now": hijri_now,
        "current_prayer": current_prayer,
        "next_prayer": {
            "name": next_item[1],
            "malay_name": next_item[2],
            "time_utc": next_item[0][next_item[1]],
            "time_remaining_minutes": remaining_mins,
            "time_remaining_human": _format_duration_human(remaining_mins),
        },
        "today": today_day,
        "derived_times": DERIVED_TIMES_NOTE,
    }


def _parse_date_range(
    start_date: str | None, end_date: str | None
) -> tuple[datetime.date, datetime.date] | dict[str, str]:
    if not (start_date and end_date):
        return {"error": "Provide both start_date and end_date (YYYY-MM-DD) for a date range."}
    try:
        d_start = datetime.date.fromisoformat(start_date)
        d_end = datetime.date.fromisoformat(end_date)
    except ValueError:
        return {"error": "Invalid start_date or end_date. Expected YYYY-MM-DD."}
    if d_end < d_start:
        return {"error": "end_date must be on or after start_date."}
    if (d_end - d_start).days + 1 > MAX_RANGE_DAYS:
        return {"error": f"Date range cannot exceed {MAX_RANGE_DAYS} days."}
    return (d_start, d_end)


async def _fetch_date_range_prayers(
    lat: float,
    lon: float,
    d_start: datetime.date,
    d_end: datetime.date,
    start_date: str,
    end_date: str,
) -> dict[str, Any]:
    months_to_fetch: list[tuple[int, int]] = []
    y, m = d_start.year, d_start.month
    while (y, m) <= (d_end.year, d_end.month):
        months_to_fetch.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)

    prayers: list[dict[str, Any]] = []
    zone: str | None = None
    for y, m in months_to_fetch:
        cached = await _fetch_month_cached(lat, lon, y, m)
        if "error" in cached:
            return cached
        zone = zone or cached["zone"]
        for p in cached["prayers"]:
            p_date = p.get("date")
            if p_date and start_date <= p_date <= end_date:
                prayers.append(p)

    return {
        "current_time_utc": get_current_time_utc(),
        "zone": zone,
        "start_date": start_date,
        "end_date": end_date,
        "count": len(prayers),
        "prayers": prayers,
        "derived_times": DERIVED_TIMES_NOTE,
    }


@mcp.tool(
    title="Prayer Times Schedule (Jadual Waktu Solat)",
    annotations=_annotations(idempotent=True, open_world=True),
)
async def get_monthly_prayer_times(
    location_name: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    month: int | None = None,
    year: int | None = None,
    date: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """
    Fetches monthly, single-date, or custom date-range prayer times (up to 62 days) based on
    GPS coordinates or a location name. Includes Imsak, Fajr (Subuh), Syuruk, Isyraq (+12m convention),
    Dhuha (+28m convention), Dhuhr (Zohor), Asr (Asar), Maghrib, Isha (Isyak), JAKIM zone code,
    and Hijri dates.
    - Pass `date` (YYYY-MM-DD) for a single day.
    - Pass `start_date` and `end_date` (YYYY-MM-DD, inclusive, max 62 days) for spans crossing
      month boundaries (e.g. a week or full month of Ramadan).
    - For "what's next?" or today's countdown, prefer `get_next_prayer`.
    """
    location = await resolve_location(location_name, latitude, longitude)
    if isinstance(location, dict):
        return location
    lat, lon = location

    if start_date or end_date:
        parsed_range = _parse_date_range(start_date, end_date)
        if isinstance(parsed_range, dict):
            return parsed_range
        return await _fetch_date_range_prayers(
            lat, lon, parsed_range[0], parsed_range[1], start_date or "", end_date or ""
        )

    current_date = datetime.date.today()
    target_month = month or current_date.month
    target_year = year or current_date.year

    if date:
        try:
            parsed = datetime.date.fromisoformat(date)
            target_year, target_month = parsed.year, parsed.month
        except ValueError:
            return {"error": f"Invalid date '{date}'. Expected YYYY-MM-DD."}

    cached = await _fetch_month_cached(lat, lon, target_year, target_month)
    if "error" in cached:
        return cached

    prayers = cached["prayers"]
    if date:
        prayers = [p for p in prayers if p.get("date") == date]

    return {
        "current_time_utc": get_current_time_utc(),
        "zone": cached["zone"],
        "prayers": prayers,
        "derived_times": DERIVED_TIMES_NOTE,
    }


def _format_mosque_entry(
    name: str,
    place_type: str,
    dist_km: float,
    m_lat: float,
    m_lon: float,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "name": name.strip(),
        "type": place_type,
        "distance_km": round(dist_km, 2),
        "coordinates": {"latitude": m_lat, "longitude": m_lon},
        "google_maps_link": GOOGLE_MAPS_URL_TEMPLATE.format(lat=m_lat, lon=m_lon),
        "waze_link": WAZE_URL_TEMPLATE.format(lat=m_lat, lon=m_lon),
    }
    if extra:
        entry.update(extra)
    return entry


@mcp.tool(
    title="Find Nearest Mosques & Suraus (Cari Masjid & Surau)",
    annotations=_annotations(idempotent=True, open_world=True),
)
async def find_nearest_mosques(
    location_name: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    distance_km: int = 5,
) -> list[dict[str, Any]] | dict[str, str]:
    """
    Finds verified mosques, masjids, or suraus within a target search radius.
    Powered by JejakMasjid (with JAKIM e-solat fallback for Malaysia).
    Returns place type, distance, cardinal direction, coordinates, and navigation links.
    """
    location = await resolve_location(location_name, latitude, longitude)
    if isinstance(location, dict):
        return location
    lat, lon = location

    mosque_list: list[dict[str, Any]] = []

    try:
        async with aiohttp.ClientSession() as session:
            places = await async_fetch_nearby(
                session, lat=lat, lon=lon, radius_km=distance_km, api_type=API_TYPE_MAP
            )
            for p in places:
                m_lat = float(p["latitude"])
                m_lon = float(p["longitude"])
                dist_km = p.get("distance_km")
                if dist_km is None:
                    dist_km = haversine_distance(lat, lon, m_lat, m_lon)
                extra: dict[str, Any] = {}
                for field in ("direction", "url"):
                    if p.get(field):
                        extra[field] = p[field]
                if p.get("kursus_haji") is not None:
                    extra["kursus_haji"] = p["kursus_haji"]
                mosque_list.append(
                    _format_mosque_entry(
                        p["name"], p.get("type", "masjid"), dist_km, m_lat, m_lon, extra
                    )
                )
    except (JejakMasjidError, aiohttp.ClientError, TimeoutError, ValueError, KeyError) as err:
        logger.warning("JejakMasjid query failed or outside region: %s", err)

    if not mosque_list and is_malaysia(lat, lon):
        try:
            response = await http_client.get(
                ESOLAT_BASE_URL,
                params={
                    "r": "esolatApi/nearestMosque",
                    "lat": lat,
                    "long": lon,
                    "dist": distance_km,
                },
                timeout=15.0,
            )
            if response.status_code == 200:
                raw_data = response.json()
                for item in raw_data.get("locationData", []):
                    m_lat = float(item["latitud"])
                    m_lon = float(item["longitud"])
                    dist_km = haversine_distance(lat, lon, m_lat, m_lon)
                    mosque_list.append(
                        _format_mosque_entry(item["nama_masjid"], "masjid", dist_km, m_lat, m_lon)
                    )
        except (httpx.RequestError, ValueError, KeyError, TypeError) as err:
            logger.error("JAKIM fallback error fetching mosques: %s", err)

    mosque_list.sort(key=lambda x: x["distance_km"])
    return mosque_list[:MAX_MOSQUES_RETURNED]


@mcp.tool(
    title="Yearly Islamic Calendar Events (Hari Kebesaran Islam)",
    annotations=_annotations(idempotent=True, open_world=True),
)
async def get_yearly_islamic_events(
    location_name: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    target_year: int | None = None,
) -> list[dict[str, Any]] | dict[str, str]:
    """
    Retrieves significant Islamic calendar milestones for a target year.
    Defaults to the current year if not specified.
    """
    target_year = target_year or datetime.date.today().year

    location = await resolve_location(location_name, latitude, longitude)
    if isinstance(location, dict):
        local_route = True
    else:
        lat, lon = location
        local_route = is_malaysia(lat, lon)

    cache_key = (local_route, target_year)
    if cache_key in _events_cache:
        return _events_cache[cache_key]

    try:
        async with EsolatClient() as client:
            events = await client.get_islamic_events(year=target_year, is_malaysia=local_route)
            event_list = [e.to_dict() for e in events]
    except EsolatError as err:
        logger.error("Error fetching Islamic events: %s", err)
        return {"error": f"Failed to fetch Islamic events: {err}"}
    except (httpx.HTTPError, aiohttp.ClientError, TimeoutError, ValueError) as err:
        logger.error("Network error fetching Islamic events: %s", err)
        return {"error": "Network error while fetching Islamic events. Please try again later."}

    _events_cache[cache_key] = event_list
    return event_list


@mcp.resource("esolat://server-status")
async def get_server_status() -> dict[str, Any]:
    """
    MCP Resource: Returns live health status of the esolat-mcp server and all upstream APIs.
    Also reports the current version and whether a newer version is available on PyPI.
    Use this resource to proactively check if JAKIM or other APIs are down before calling prayer time tools.
    """
    return await _build_status_payload()


async def _build_status_payload() -> dict[str, Any]:
    current_date = datetime.date.today()

    jakim_task = check_api_status(f"{ESOLAT_BASE_URL}?r=esolatApi/islamicevent&type=all")
    waktu_task = check_api_status(
        WAKTUSOLAT_HEALTH_URL_TEMPLATE.format(year=current_date.year, month=current_date.month)
    )
    jejak_task = check_api_status(JEJAKMASJID_HEALTH_URL)
    osm_task = check_api_status(
        f"{NOMINATIM_SEARCH_URL}?q=Kajang&format=json&limit=1", headers=OSM_HEADERS
    )
    pypi_task = check_pypi_version()

    jakim_status, waktu_status, jejak_status, osm_status, (latest_version, update_available) = (
        await asyncio.gather(jakim_task, waktu_task, jejak_task, osm_task, pypi_task)
    )

    return {
        "server": "esolat-mcp",
        "status": "ONLINE",
        "version": CURRENT_VERSION,
        "latest_version": latest_version,
        "update_available": update_available,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()[:-6] + "Z",
        "upstream_apis": {
            "jejak_masjid": jejak_status,
            "jakim_e_solat": jakim_status,
            "waktu_solat_app": waktu_status,
            "nominatim_geocoding": osm_status,
        },
    }


class SecurePathAndDashboardMiddleware(BaseHTTPMiddleware):
    """Enforce Bearer or legacy webhook-token authentication for HTTP transport."""

    @staticmethod
    def _has_valid_bearer(request: Request) -> bool:
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return False
        supplied = auth[7:].strip()
        return bool(supplied) and hmac.compare_digest(supplied, WEBHOOK_TOKEN)

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        path = request.url.path
        method = request.method
        expected_prefix = f"/api/webhook/{WEBHOOK_TOKEN}"

        if path == "/favicon.ico":
            return JSONResponse(status_code=204, content=None)

        if path == "/":
            if method == "GET":
                landing_text = (
                    "esolat-mcp server is up and running!\n\n"
                    "Connect with Authorization: Bearer <TOKEN> (recommended):\n"
                    f"  Health dashboard : http://<YOUR_IP_OR_DOMAIN>:{PORT}/health\n"
                    f"  MCP endpoint     : http://<YOUR_IP_OR_DOMAIN>:{PORT}/mcp\n\n"
                    "Or using legacy webhook token path:\n"
                    f"  Health dashboard : http://<YOUR_IP_OR_DOMAIN>:{PORT}/api/webhook/<TOKEN>/\n"
                    f"  MCP endpoint     : http://<YOUR_IP_OR_DOMAIN>:{PORT}/api/webhook/<TOKEN>/mcp\n\n"
                    "Refer to your .env or docker-compose.yml for the configured token."
                )
                return PlainTextResponse(status_code=200, content=landing_text)
            return JSONResponse(
                status_code=400,
                content={"error": "Use Authorization: Bearer <TOKEN> on /mcp or your webhook token path."},
            )

        if self._has_valid_bearer(request):
            if path.rstrip("/") == "/health":
                if method == "GET":
                    return JSONResponse(status_code=200, content=await _build_status_payload())
                return JSONResponse(status_code=405, content={"error": "Method not allowed."})
            if path == "/mcp" or path.startswith("/mcp/"):
                return await call_next(request)
            return JSONResponse(status_code=404, content={"error": "Not found."})

        if path == expected_prefix or path.startswith(expected_prefix + "/"):
            subpath = path[len(expected_prefix) :]
            if subpath in ("", "/", "/health"):
                if method == "GET":
                    return JSONResponse(status_code=200, content=await _build_status_payload())
                return JSONResponse(status_code=405, content={"error": "Method not allowed."})
            request.scope["path"] = subpath or "/"
            return await call_next(request)

        return JSONResponse(
            status_code=401,
            content={"error": "Unauthorized: provide a valid Authorization: Bearer token or webhook token path."},
        )


def main() -> None:
    """Run esolat-mcp in stdio (default) or Streamable HTTP mode."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    if TRANSPORT == "stdio":
        mcp.run(transport="stdio")
    else:
        import uvicorn

        app = mcp.streamable_http_app()
        app.add_middleware(SecurePathAndDashboardMiddleware)
        logger.info("Starting esolat-mcp HTTP server on %s:%s", HOST, PORT)
        uvicorn.run(
            app,
            host=HOST,
            port=PORT,
            proxy_headers=True,
            forwarded_allow_ips="*",
        )


if __name__ == "__main__":
    main()
