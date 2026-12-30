import os
import hmac
import math
import logging
import datetime
import aiohttp
import httpx
from cachetools import TTLCache
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from mcp.server.fastmcp import FastMCP
from jejakmasjid import async_fetch_nearby, JejakMasjidError, API_TYPE_MAP
from esolat import EsolatClient, get_current_time_utc, EsolatError

# Conditional import: TransportSecuritySettings requires mcp >= 1.23.0
try:
    from mcp.server.transport_security import TransportSecuritySettings
    HAS_TRANSPORT_SECURITY = True
except ImportError:
    HAS_TRANSPORT_SECURITY = False

# ==================== LOGGING ====================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S"
)
logger = logging.getLogger("esolat-mcp")

# ==================== CONFIGURATION ====================

CURRENT_VERSION = "1.1.0"
PYPI_PACKAGE_NAME = "esolat-mcp"

# Token validation -- fail loudly in HTTP mode if unset or still using insecure default
_raw_token = os.environ.get("MCP_WEBHOOK_TOKEN", "")
if os.environ.get("MCP_TRANSPORT", "stdio").lower() == "http":
    if not _raw_token:
        raise RuntimeError(
            "[esolat-mcp] MCP_WEBHOOK_TOKEN is not set. "
            "Set it to a strong random secret before starting the HTTP server. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    if _raw_token == "esolat_secure_token":
        raise RuntimeError(
            "[esolat-mcp] MCP_WEBHOOK_TOKEN is still set to the insecure default 'esolat_secure_token'. "
            "Please change it to a strong random secret."
        )
WEBHOOK_TOKEN = _raw_token or "esolat_secure_token"  # stdio mode: value unused

PORT = int(os.environ.get("PORT", "8626"))
TRANSPORT = os.environ.get("MCP_TRANSPORT", "stdio").lower()

# ==================== CONSTANTS ====================

DHUHA_OFFSET_MINUTES = 28
ISYRAQ_OFFSET_MINUTES = 12
DERIVED_TIMES_NOTE = {
    "dhuha": "Syuruk + 28 min (convention, not directly published by JAKIM)",
    "isyraq": "Syuruk + 12 min (convention, not directly published by JAKIM)",
}
OBLIGATORY_PRAYERS = (
    ("fajr", "Subuh"),
    ("dhuhr", "Zohor"),
    ("asr", "Asar"),
    ("maghrib", "Maghrib"),
    ("isha", "Isyak"),
)
MALAYSIA_LAT_MIN, MALAYSIA_LAT_MAX = 1.0, 7.5
MALAYSIA_LON_MIN, MALAYSIA_LON_MAX = 99.5, 119.5
MAX_MOSQUES_RETURNED = 15
HEALTH_CHECK_TIMEOUT = 5.0

HIJRI_MONTHS = {
    "01": "Muharram", "02": "Safar", "03": "Rabi'ul Awwal", "04": "Rabi'ul Akhir",
    "05": "Jamadil Awwal", "06": "Jamadil Akhir", "07": "Rejab", "08": "Sha'aban",
    "09": "Ramadhan", "10": "Syawal", "11": "Zulkaedah", "12": "Zulhijjah"
}

OSM_HEADERS = {"User-Agent": "esolat-mcp-engine/1.0 (Self-Hosted Agent Context)"}

# ==================== GLOBAL HTTP CLIENT (connection pooling) ====================
# Single shared client enables TCP/TLS connection reuse across all tool calls.
http_client = httpx.AsyncClient(follow_redirects=True, timeout=15.0)

# ==================== CACHES ====================
_geocode_cache: TTLCache = TTLCache(maxsize=256, ttl=86400)
_prayer_cache: TTLCache = TTLCache(maxsize=128, ttl=3600)
_events_cache: TTLCache = TTLCache(maxsize=64, ttl=86400)
_pypi_cache: TTLCache = TTLCache(maxsize=1, ttl=3600)

# ==================== MCP INIT ====================

if TRANSPORT == "http" and HAS_TRANSPORT_SECURITY:
    mcp = FastMCP(
        "esolat-mcp",
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            # DNS rebinding protection is intentionally disabled.
            # This server binds to 0.0.0.0 to allow cross-device LAN access
            # (e.g. Hermes on 192.168.0.50 connecting to this server on 192.168.0.179).
            # The SDK's allowed_hosts check does not support CIDR/wildcard IP ranges,
            # so enabling it would block all LAN clients.
            # Security is enforced via the webhook token auth layer instead.
            enable_dns_rebinding_protection=False
        )
    )
elif TRANSPORT == "http":
    mcp = FastMCP("esolat-mcp", stateless_http=True)
else:
    mcp = FastMCP("esolat-mcp")

# ==================== HELPERS ====================

def is_malaysia(lat: float, lon: float) -> bool:
    return (MALAYSIA_LAT_MIN <= lat <= MALAYSIA_LAT_MAX) and (MALAYSIA_LON_MIN <= lon <= MALAYSIA_LON_MAX)

def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return round(R * c, 2)

async def check_api_status(url: str, headers: dict = None) -> str:
    try:
        res = await http_client.get(url, headers=headers, timeout=HEALTH_CHECK_TIMEOUT)
        return "CONNECTED" if res.status_code in [200, 400, 404] else "DEGRADED"
    except Exception as e:
        logger.warning("Health check failed for %s: %s", url, e)
        return "UNREACHABLE"

async def check_pypi_version() -> tuple[str, bool]:
    cache_key = "pypi_version"
    if cache_key in _pypi_cache:
        return _pypi_cache[cache_key]
    try:
        response = await http_client.get(f"https://pypi.org/pypi/{PYPI_PACKAGE_NAME}/json", timeout=5.0)
        if response.status_code == 200:
            latest = response.json()["info"]["version"]
            update_available = latest != CURRENT_VERSION
            result = (latest, update_available)
            _pypi_cache[cache_key] = result
            return result
    except Exception as e:
        logger.warning("PyPI version check failed: %s", e)
    return (CURRENT_VERSION, False)

async def resolve_location(location_name: str = None, latitude: float = None, longitude: float = None):
    if location_name:
        cache_key = location_name.strip().lower()
        if cache_key in _geocode_cache:
            return _geocode_cache[cache_key]
        try:
            response = await http_client.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": location_name, "format": "json", "limit": 1},
                headers=OSM_HEADERS,
                timeout=10.0
            )
            data = response.json()
        except (httpx.RequestError, ValueError) as e:
            logger.error("Geocoding failed for '%s': %s", location_name, e)
            return {"error": "Location lookup failed: could not reach or parse OpenStreetMap data. Try again later."}
        if not data:
            return {"error": f"Location '{location_name}' could not be resolved. Try a different name or use coordinates."}
        result = (float(data[0]["lat"]), float(data[0]["lon"]))
        _geocode_cache[cache_key] = result
        return result
    if latitude is not None and longitude is not None:
        return (latitude, longitude)
    return {"error": "Provide either a location_name string or latitude/longitude coordinates."}
# ==================== CURRENT TIME HELPER ====================

def _get_current_time_utc() -> dict:
    """
    Shared helper returning current UTC time. Zero external calls.
    Hijri date is intentionally NOT included here: it is region-dependent
    (moonsighting-based, can differ by +/-1 day between JAKIM, Saudi, etc.),
    so a pure arithmetic approximation would be misleading and inconsistent
    with the authoritative Hijri dates returned by get_monthly_prayer_times
    and get_yearly_islamic_events (sourced directly from JAKIM/Aladhan).
    """
    return {
        "current_time_utc": get_current_time_utc(),
        "source": "server"
    }

# ==================== MCP CORE TOOLS ====================

@mcp.tool()
async def get_current_time() -> dict:
    """
    Returns the current server UTC time.
    Use this tool first when the user asks about current prayer status, time remaining to next prayer,
    or any query that requires comparing current time against prayer times.
    For the Hijri date, use get_monthly_prayer_times or get_yearly_islamic_events instead,
    since the Hijri calendar is region-dependent (moonsighting-based) and those tools
    return the authoritative date sourced from JAKIM/Aladhan.
    """
    return _get_current_time_utc()


def _parse_utc(iso_str: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))


def _format_duration_human(minutes: int) -> str:
    h, m = divmod(max(0, minutes), 60)
    if h and m:
        return f"{h}h {m}m"
    if h:
        return f"{h}h"
    return f"{m}m"


async def _fetch_month_cached(lat: float, lon: float, year: int, month: int) -> dict:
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
    except EsolatError as e:
        logger.error("Error fetching prayer times: %s", e)
        return {"error": f"Failed to fetch prayer times: {e}"}
    except Exception as e:
        logger.error("Unexpected error fetching prayer times: %s", e)
        return {"error": "Network error while fetching prayer times. Please try again later."}

    result = {
        "zone": prayer_res.zone,
        "prayers": processed_prayers,
    }
    _prayer_cache[cache_key] = result
    return result


@mcp.tool()
async def get_next_prayer(
    location_name: str = None,
    latitude: float = None,
    longitude: float = None,
) -> dict:
    """
    Returns today's prayer schedule, the current prayer window, and the next obligatory prayer
    with exact time remaining (minutes and human-readable duration), plus the JAKIM zone code
    and Hijri date.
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

    # Handle month boundaries (e.g. UTC on 1st before local Fajr, or after last day's Isha)
    if now_utc < _parse_utc(days[0]["fajr"]):
        prev_y, prev_m = (now_utc.year - 1, 12) if now_utc.month == 1 else (now_utc.year, now_utc.month - 1)
        prev_res = await _fetch_month_cached(lat, lon, prev_y, prev_m)
        if "prayers" in prev_res:
            days = prev_res["prayers"][-2:] + days
    if now_utc >= _parse_utc(days[-1]["isha"]):
        next_y, next_m = (now_utc.year + 1, 1) if now_utc.month == 12 else (now_utc.year, now_utc.month + 1)
        next_res = await _fetch_month_cached(lat, lon, next_y, next_m)
        if "prayers" in next_res:
            days = days + next_res["prayers"][:2]

    timeline = []
    for day in days:
        for key, malay_name in OBLIGATORY_PRAYERS:
            if day.get(key):
                timeline.append((day, key, malay_name, _parse_utc(day[key])))

    next_item = next((item for item in timeline if item[3] > now_utc), None)
    prev_item = next((item for item in reversed(timeline) if item[3] <= now_utc), None)
    if next_item is None:
        return {"error": "Unable to determine the next prayer time."}

    # Solar noon (dhuhr) is ~12:00-13:30 local time, so closest dhuhr identifies the exact local day
    today_day = min(days, key=lambda d: abs((_parse_utc(d["dhuhr"]) - now_utc).total_seconds()))

    current_prayer = None
    if prev_item is not None:
        p_day, p_key, p_malay, _ = prev_item
        if p_key == "fajr" and p_day.get("syuruk") and now_utc >= _parse_utc(p_day["syuruk"]):
            if p_day.get("dhuha") and now_utc >= _parse_utc(p_day["dhuha"]):
                current_prayer = {
                    "name": "dhuha",
                    "malay_name": "Dhuha",
                    "type": "sunnah",
                    "started_at_utc": p_day["dhuha"],
                    "ends_at_utc": p_day["dhuhr"],
                }
            else:
                current_prayer = {
                    "name": "post_syuruk",
                    "malay_name": "Selepas Syuruk",
                    "type": "non_prayer",
                    "started_at_utc": p_day["syuruk"],
                    "ends_at_utc": p_day.get("dhuha") or p_day["dhuhr"],
                }
        else:
            ends_at = p_day["syuruk"] if (p_key == "fajr" and p_day.get("syuruk")) else next_item[0][next_item[1]]
            current_prayer = {
                "name": p_key,
                "malay_name": p_malay,
                "type": "obligatory",
                "started_at_utc": p_day[p_key],
                "ends_at_utc": ends_at,
            }

    remaining_mins = max(1, int((next_item[3] - now_utc).total_seconds() // 60))
    return {
        "current_time_utc": now_iso,
        "zone": cur["zone"],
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


@mcp.tool()
async def get_monthly_prayer_times(
    location_name: str = None,
    latitude: float = None,
    longitude: float = None,
    month: int = None,
    year: int = None,
    date: str = None,
) -> list | dict:
    """
    Fetches monthly (or single-date) prayer times based on GPS coordinates or a location name.
    Includes Imsak, Fajr (Subuh), Syuruk, Isyraq (+12m convention), Dhuha (+28m convention),
    Dhuhr (Zohor), Asr (Asar), Maghrib, Isha (Isyak), JAKIM zone code, and Hijri dates.
    Pass `date` (YYYY-MM-DD) to return only a single day and save tokens.
    For "what's next?" or today's countdown, prefer `get_next_prayer`.
    """
    location = await resolve_location(location_name, latitude, longitude)
    if isinstance(location, dict):
        return location
    lat, lon = location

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

    # Inject current_time_utc so agent can compare without a separate tool call
    return {
        "current_time_utc": _get_current_time_utc()["current_time_utc"],
        "zone": cached["zone"],
        "prayers": prayers,
        "derived_times": DERIVED_TIMES_NOTE,
    }


@mcp.tool()
async def find_nearest_mosques(
    location_name: str = None,
    latitude: float = None,
    longitude: float = None,
    distance_km: int = 5
) -> list | dict:
    """
    Finds verified mosques, masjids, or suraus within a target search radius.
    Powered by JejakMasjid (with JAKIM e-solat fallback for Malaysia).
    Returns place type, distance, cardinal direction, coordinates, and navigation links.
    """
    location = await resolve_location(location_name, latitude, longitude)
    if isinstance(location, dict):
        return location
    lat, lon = location

    mosque_list = []

    # 1. Primary: JejakMasjid (covers Malaysia & Singapore with classification, direction & profile URLs)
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
                mosque_entry = {
                    "name": p["name"].strip(),
                    "type": p.get("type", "masjid"),
                    "distance_km": round(dist_km, 2),
                    "coordinates": {"latitude": m_lat, "longitude": m_lon},
                    "google_maps_link": f"https://maps.google.com/?q={m_lat},{m_lon}",
                    "waze_link": f"https://waze.com/ul?ll={m_lat},{m_lon}&navigate=yes&z=10"
                }
                if p.get("direction"):
                    mosque_entry["direction"] = p["direction"]
                if p.get("url"):
                    mosque_entry["url"] = p["url"]
                if p.get("kursus_haji") is not None:
                    mosque_entry["kursus_haji"] = p["kursus_haji"]
                mosque_list.append(mosque_entry)
    except (JejakMasjidError, Exception) as err:
        logger.warning("JejakMasjid query failed or outside region: %s", err)

    # 2. Fallback for Malaysia: JAKIM e-solat SISMIM API
    if not mosque_list and is_malaysia(lat, lon):
        try:
            url = f"https://www.e-solat.gov.my/index.php?r=esolatApi/nearestMosque&lat={lat}&long={lon}&dist={distance_km}"
            response = await http_client.get(url, timeout=15.0)
            if response.status_code == 200:
                raw_data = response.json()
                for item in raw_data.get("locationData", []):
                    m_lat = float(item["latitud"])
                    m_lon = float(item["longitud"])
                    mosque_list.append({
                        "name": item["nama_masjid"].strip(),
                        "type": "masjid",
                        "distance_km": haversine_distance(lat, lon, m_lat, m_lon),
                        "coordinates": {"latitude": m_lat, "longitude": m_lon},
                        "google_maps_link": f"https://maps.google.com/?q={m_lat},{m_lon}",
                        "waze_link": f"https://waze.com/ul?ll={m_lat},{m_lon}&navigate=yes&z=10"
                    })
        except httpx.RequestError as e:
            logger.error("JAKIM fallback network error fetching mosques: %s", e)

    mosque_list.sort(key=lambda x: x["distance_km"])
    return mosque_list[:MAX_MOSQUES_RETURNED]

@mcp.tool()
async def get_yearly_islamic_events(
    location_name: str = None,
    latitude: float = None,
    longitude: float = None,
    target_year: int = None
) -> list | dict:
    """
    Retrieves significant Islamic calendar milestones for a target year.
    Defaults to the current year if not specified.
    """
    target_year = target_year or datetime.date.today().year

    try:
        location = await resolve_location(location_name, latitude, longitude)
        if isinstance(location, dict):
            local_route = True
        else:
            lat, lon = location
            local_route = is_malaysia(lat, lon)
    except Exception:
        local_route = True

    cache_key = (local_route, target_year)
    if cache_key in _events_cache:
        return _events_cache[cache_key]

    try:
        async with EsolatClient() as client:
            events = await client.get_islamic_events(year=target_year, is_malaysia=local_route)
            event_list = [e.to_dict() for e in events]
    except EsolatError as e:
        logger.error("Error fetching Islamic events: %s", e)
        return {"error": f"Failed to fetch Islamic events: {e}"}
    except Exception as e:
        logger.error("Network error fetching Islamic events: %s", e)
        return {"error": "Network error while fetching Islamic events. Please try again later."}

    _events_cache[cache_key] = event_list
    return event_list


# ==================== MCP RESOURCE: SERVER STATUS ====================

@mcp.resource("esolat://server-status")
async def get_server_status() -> dict:
    """
    MCP Resource: Returns live health status of the esolat-mcp server and all upstream APIs.
    Also reports the current version and whether a newer version is available on PyPI.
    Use this resource to proactively check if JAKIM or other APIs are down before calling prayer time tools.
    """
    return await _build_status_payload()


# ==================== SHARED STATUS BUILDER ====================

async def _build_status_payload() -> dict:
    import asyncio
    current_date = datetime.date.today()

    jakim_task = check_api_status("https://www.e-solat.gov.my/index.php?r=esolatApi/islamicevent&type=all")
    waktu_task = check_api_status(f"https://api.waktusolat.app/v2/solat/gps/3.0219423/101.791623?year={current_date.year}&month={current_date.month}")
    jejak_task = check_api_status("https://apiv2.jejakmasjid.my/api/map/nearby?lat=3.004&lng=101.788&radius=5")
    osm_task = check_api_status("https://nominatim.openstreetmap.org/search?q=Kajang&format=json&limit=1", headers=OSM_HEADERS)
    pypi_task = check_pypi_version()

    jakim_status, waktu_status, jejak_status, osm_status, (latest_version, update_available) = await asyncio.gather(
        jakim_task, waktu_task, jejak_task, osm_task, pypi_task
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
            "nominatim_geocoding": osm_status
        }
    }


# ==================== WEBHOOK TRANSPORT LAYER MIDDLEWARE ====================

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import PlainTextResponse, JSONResponse as StarletteJSONResponse

class SecurePathAndDashboardMiddleware(BaseHTTPMiddleware):
    @staticmethod
    def _has_valid_bearer(request: Request) -> bool:
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return False
        supplied = auth[7:].strip()
        return bool(supplied) and hmac.compare_digest(supplied, WEBHOOK_TOKEN)

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        method = request.method
        expected_prefix = f"/api/webhook/{WEBHOOK_TOKEN}"

        if path == "/favicon.ico":
            return StarletteJSONResponse(status_code=204, content=None)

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
            else:
                return StarletteJSONResponse(
                    status_code=400,
                    content={"error": "Use Authorization: Bearer <TOKEN> on /mcp or your webhook token path."}
                )

        # 1. Preferred: Authorization: Bearer <TOKEN> on /health or /mcp
        if self._has_valid_bearer(request):
            if path.rstrip("/") == "/health" and method == "GET":
                payload = await _build_status_payload()
                return StarletteJSONResponse(status_code=200, content=payload)
            if path == "/mcp" or path.startswith("/mcp/"):
                return await call_next(request)

        # 2. Backward-compatible: token in URL path (/api/webhook/<TOKEN>/...)
        if path == expected_prefix or path.startswith(expected_prefix + "/"):
            if path.rstrip("/") == expected_prefix.rstrip("/") and method == "GET":
                payload = await _build_status_payload()
                return StarletteJSONResponse(status_code=200, content=payload)
            request.scope["path"] = path[len(expected_prefix):] or "/"
            return await call_next(request)

        return StarletteJSONResponse(
            status_code=401,
            content={"error": "Unauthorized: provide a valid Authorization: Bearer token or webhook token path."}
        )


# ==================== ENTRYPOINT ====================

def main():
    """
    Dual-mode entrypoint.
    - MCP_TRANSPORT=stdio (default): local subprocess for Claude Desktop / Claude Code.
    - MCP_TRANSPORT=http: Streamable HTTP behind webhook-token middleware (Docker).
    """
    if TRANSPORT == "stdio":
        mcp.run(transport="stdio")
    else:
        import uvicorn
        app = mcp.streamable_http_app()
        app.add_middleware(SecurePathAndDashboardMiddleware)
        logger.info("Starting esolat-mcp HTTP server on 0.0.0.0:%s", PORT)
        uvicorn.run(
            app,
            host="0.0.0.0",
            port=PORT,
            proxy_headers=True,
            forwarded_allow_ips="*"
        )

if __name__ == "__main__":
    main()