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
import sys
from typing import Any

import aiohttp
import httpx
from esolat import EsolatClient, EsolatError, get_current_time_utc
from jejakmasjid import API_TYPE_MAP, JejakMasjidError, async_fetch_nearby

MALAYSIA_LAT_MIN, MALAYSIA_LAT_MAX = 1.0, 7.5
MALAYSIA_LON_MIN, MALAYSIA_LON_MAX = 99.5, 119.5
MAX_MOSQUES_RETURNED = 15
OSM_HEADERS = {"User-Agent": "esolat-skill-cli/1.0 (https://github.com/zubir2k/esolat-mcp)"}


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

    try:
        async with EsolatClient() as client:
            prayer_res = await client.get_prayer_times(
                latitude=lat,
                longitude=lon,
                month=target_month,
                year=target_year,
            )
            prayers = [p.to_dict() for p in prayer_res.prayers]
    except EsolatError as err:
        return {"error": f"Failed to fetch prayer times: {err}"}
    except Exception:
        return {"error": "Network error while fetching prayer times. Please try again later."}

    if args.date:
        prayers = [p for p in prayers if p.get("date") == args.date]

    return {
        "current_time_utc": get_current_time_utc(),
        "zone": prayer_res.zone,
        "prayers": prayers,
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
    except (JejakMasjidError, Exception):
        pass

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
                                "distance_km": round(float(item["distance"]), 2),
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
        "prayers": lambda: cmd_prayers(args),
        "mosques": lambda: cmd_mosques(args),
        "events": lambda: cmd_events(args),
    }
    result = asyncio.run(handlers[args.command]())
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 1 if isinstance(result, dict) and "error" in result else 0


if __name__ == "__main__":
    sys.exit(main())
