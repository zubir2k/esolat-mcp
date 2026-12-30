#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "python-esolat>=0.1.0",
#   "python-jejakmasjid>=0.3.6",
#   "aiohttp>=3.9.0",
#   "httpx>=0.27.0",
# ]
# ///
"""Standalone CLI fallback for the eSolat agent skill.

Mirrors the JSON output schema of esolat-mcp so agents can invoke it via `uv run`
when the MCP server is not configured.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import math
from typing import Any

import aiohttp
import httpx
from esolat import EsolatClient, EsolatError, get_current_time_utc
from jejakmasjid import API_TYPE_MAP, JejakMasjidError, async_fetch_nearby

MALAYSIA_LAT_MIN, MALAYSIA_LAT_MAX = 1.0, 7.5
MALAYSIA_LON_MIN, MALAYSIA_LON_MAX = 99.5, 119.5
MAX_MOSQUES_RETURNED = 15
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
OSM_HEADERS = {"User-Agent": "esolat-skill-cli/1.1 (https://github.com/zubir2k/esolat-mcp)"}


def is_malaysia(lat: float, lon: float) -> bool:
    return (
        MALAYSIA_LAT_MIN <= lat <= MALAYSIA_LAT_MAX
        and MALAYSIA_LON_MIN <= lon <= MALAYSIA_LON_MAX
    )


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


async def resolve_location(
    location_name: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
) -> tuple[float, float] | dict[str, str]:
    if location_name:
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
                response = await client.get(
                    "https://nominatim.openstreetmap.org/search",
                    params={"q": location_name, "format": "json", "limit": 1},
                    headers=OSM_HEADERS,
                )
                data = response.json()
        except (httpx.RequestError, ValueError):
            return {
                "error": (
                    "Location lookup failed: could not reach or parse "
                    "OpenStreetMap data. Try again later."
                )
            }
        if not data:
            return {
                "error": (
                    f"Location '{location_name}' could not be resolved. "
                    "Try a different name or use coordinates."
                )
            }
        return (float(data[0]["lat"]), float(data[0]["lon"]))

    if latitude is not None and longitude is not None:
        return (latitude, longitude)

    return {"error": "Provide either a location_name string or latitude/longitude coordinates."}


async def cmd_time() -> dict[str, str]:
    return {"current_time_utc": get_current_time_utc(), "source": "server"}


def _parse_utc(iso_str: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(iso_str.replace("Z", "+00:00"))


def _format_duration_human(minutes: int) -> str:
    h, m = divmod(max(0, minutes), 60)
    if h and m:
        return f"{h}h {m}m"
    if h:
        return f"{h}h"
    return f"{m}m"


async def _fetch_month(lat: float, lon: float, year: int, month: int) -> dict[str, Any]:
    try:
        async with EsolatClient() as client:
            prayer_res = await client.get_prayer_times(
                latitude=lat,
                longitude=lon,
                month=month,
                year=year,
            )
            return {
                "zone": prayer_res.zone,
                "prayers": [p.to_dict() for p in prayer_res.prayers],
            }
    except EsolatError as err:
        return {"error": f"Failed to fetch prayer times: {err}"}
    except Exception:
        return {"error": "Network error while fetching prayer times. Please try again later."}


async def cmd_next(args: argparse.Namespace) -> dict[str, Any]:
    location = await resolve_location(args.location, args.lat, args.lon)
    if isinstance(location, dict):
        return location
    lat, lon = location

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    cur = await _fetch_month(lat, lon, now_utc.year, now_utc.month)
    if "error" in cur:
        return cur
    days = list(cur["prayers"])
    if not days:
        return {"error": "No prayer times available for this location."}

    if now_utc < _parse_utc(days[0]["fajr"]):
        prev_y, prev_m = (now_utc.year - 1, 12) if now_utc.month == 1 else (now_utc.year, now_utc.month - 1)
        prev_res = await _fetch_month(lat, lon, prev_y, prev_m)
        if "prayers" in prev_res:
            days = prev_res["prayers"][-2:] + days
    if now_utc >= _parse_utc(days[-1]["isha"]):
        next_y, next_m = (now_utc.year + 1, 1) if now_utc.month == 12 else (now_utc.year, now_utc.month + 1)
        next_res = await _fetch_month(lat, lon, next_y, next_m)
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


async def cmd_prayers(args: argparse.Namespace) -> dict[str, Any]:
    location = await resolve_location(args.location, args.lat, args.lon)
    if isinstance(location, dict):
        return location
    lat, lon = location

    today = datetime.date.today()
    target_year = args.year or today.year
    target_month = args.month or today.month
    if args.date:
        try:
            parsed = datetime.date.fromisoformat(args.date)
            target_year, target_month = parsed.year, parsed.month
        except ValueError:
            return {"error": f"Invalid --date '{args.date}'. Expected YYYY-MM-DD."}

    fetched = await _fetch_month(lat, lon, target_year, target_month)
    if "error" in fetched:
        return fetched
    prayers = fetched["prayers"]

    if args.date:
        prayers = [p for p in prayers if p.get("date") == args.date]

    return {
        "current_time_utc": get_current_time_utc(),
        "zone": fetched["zone"],
        "prayers": prayers,
        "derived_times": DERIVED_TIMES_NOTE,
    }


async def cmd_mosques(args: argparse.Namespace) -> list[dict[str, Any]] | dict[str, str]:
    location = await resolve_location(args.location, args.lat, args.lon)
    if isinstance(location, dict):
        return location
    lat, lon = location
    distance_km = args.distance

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
                entry: dict[str, Any] = {
                    "name": p["name"].strip(),
                    "type": p.get("type", "masjid"),
                    "distance_km": round(dist_km, 2),
                    "coordinates": {"latitude": m_lat, "longitude": m_lon},
                    "google_maps_link": f"https://maps.google.com/?q={m_lat},{m_lon}",
                    "waze_link": f"https://waze.com/ul?ll={m_lat},{m_lon}&navigate=yes&z=10",
                }
                if p.get("direction"):
                    entry["direction"] = p["direction"]
                if p.get("url"):
                    entry["url"] = p["url"]
                if p.get("kursus_haji") is not None:
                    entry["kursus_haji"] = p["kursus_haji"]
                mosque_list.append(entry)
    except (JejakMasjidError, aiohttp.ClientError, TimeoutError, ValueError) as err:
        logging.getLogger(__name__).debug("JejakMasjid fallback triggered: %s", err)

    if not mosque_list and is_malaysia(lat, lon):
        try:
            url = (
                "https://www.e-solat.gov.my/index.php"
                f"?r=esolatApi/nearestMosque&lat={lat}&long={lon}&dist={distance_km}"
            )
            async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
                response = await client.get(url)
                if response.status_code == 200:
                    raw_data = response.json()
                    for item in raw_data.get("locationData", []):
                        m_lat = float(item["latitud"])
                        m_lon = float(item["longitud"])
                        mosque_list.append(
                            {
                                "name": item["nama_masjid"].strip(),
                                "type": "masjid",
                                "distance_km": round(haversine_distance(lat, lon, m_lat, m_lon), 2),
                                "coordinates": {"latitude": m_lat, "longitude": m_lon},
                                "google_maps_link": f"https://maps.google.com/?q={m_lat},{m_lon}",
                                "waze_link": f"https://waze.com/ul?ll={m_lat},{m_lon}&navigate=yes&z=10",
                            }
                        )
        except (httpx.RequestError, ValueError):
            return {"error": "Network error while searching for mosques. Please try again later."}

    mosque_list.sort(key=lambda x: x["distance_km"])
    return mosque_list[:MAX_MOSQUES_RETURNED]


async def cmd_events(args: argparse.Namespace) -> list[dict[str, Any]] | dict[str, str]:
    target_year = args.year or datetime.date.today().year
    local_route = True

    if args.location or (args.lat is not None and args.lon is not None):
        location = await resolve_location(args.location, args.lat, args.lon)
        if not isinstance(location, dict):
            lat, lon = location
            local_route = is_malaysia(lat, lon)

    try:
        async with EsolatClient() as client:
            events = await client.get_islamic_events(year=target_year, is_malaysia=local_route)
            return [e.to_dict() for e in events]
    except EsolatError as err:
        return {"error": f"Failed to fetch Islamic events: {err}"}
    except Exception:
        return {"error": "Network error while fetching Islamic events. Please try again later."}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="esolat_cli.py",
        description="CLI fallback for the eSolat agent skill (JAKIM/Aladhan + JejakMasjid).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("time", help="Return current UTC server timestamp.")

    p_next = sub.add_parser("next", help="Get today's schedule, current waktu, and next prayer countdown.")
    p_next.add_argument("--location", help="Place name, e.g. 'Kajang, Selangor'")
    p_next.add_argument("--lat", type=float, help="GPS latitude")
    p_next.add_argument("--lon", type=float, help="GPS longitude")

    p_prayers = sub.add_parser("prayers", help="Get monthly (or single-date) prayer times.")
    p_prayers.add_argument("--location", help="Place name, e.g. 'Kajang, Selangor'")
    p_prayers.add_argument("--lat", type=float, help="GPS latitude")
    p_prayers.add_argument("--lon", type=float, help="GPS longitude")
    p_prayers.add_argument("--month", type=int, help="Month (1-12)")
    p_prayers.add_argument("--year", type=int, help="Gregorian year")
    p_prayers.add_argument("--date", help="Optional filter for a single YYYY-MM-DD date")

    p_mosques = sub.add_parser("mosques", help="Find nearest masjids and suraus.")
    p_mosques.add_argument("--location", help="Place name, e.g. 'KLCC'")
    p_mosques.add_argument("--lat", type=float, help="GPS latitude")
    p_mosques.add_argument("--lon", type=float, help="GPS longitude")
    p_mosques.add_argument("--distance", type=int, default=5, help="Search radius in km (default: 5)")

    p_events = sub.add_parser("events", help="Get yearly Islamic calendar events.")
    p_events.add_argument("--location", help="Optional place name (defaults to Malaysia)")
    p_events.add_argument("--lat", type=float, help="Optional GPS latitude")
    p_events.add_argument("--lon", type=float, help="Optional GPS longitude")
    p_events.add_argument("--year", type=int, help="Gregorian year")

    return parser


def main() -> int:
    args = build_parser().parse_args()
    handlers = {
        "time": lambda: cmd_time(),
        "next": lambda: cmd_next(args),
        "prayers": lambda: cmd_prayers(args),
        "mosques": lambda: cmd_mosques(args),
        "events": lambda: cmd_events(args),
    }
    result = asyncio.run(handlers[args.command]())
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1 if isinstance(result, dict) and "error" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
