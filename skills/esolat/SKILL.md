---
name: esolat
description: Accurate Malaysian and global Islamic prayer times (official JAKIM e-Solat with Aladhan global fallback), Hijri dates, Dhuha calculation, nearest masjid and surau finder with Google Maps and Waze links, and yearly Islamic calendar events. Use when the user asks about prayer times ("waktu solat", Subuh/Fajr, Syuruk, Dhuha, Zohor/Dhuhr, Asar/Asr, Maghrib, Isyak/Isha), countdown to next prayer, Ramadan Sahur/Iftar schedules, today's Hijri date, nearest mosque or surau ("masjid terdekat", "surau near me"), Islamic holidays (Ramadan, Aidilfitri, Aidiladha, Maal Hijrah, Maulidur Rasul), or scheduling meetings around prayer times. Do not use for general Islamic theology, fatwa, or fiqh rulings.
license: MIT
compatibility: Works with the esolat-mcp server (preferred) or standalone via uv (Python 3.11+) with internet access.
metadata:
  author: zubir2k
  version: "1.1.0"
  repository: https://github.com/zubir2k/esolat-mcp
---

# eSolat — Islamic Prayer Times, Mosque Finder & Calendar Skill

Provide accurate prayer times, Hijri dates, nearby masjids/suraus, and Islamic calendar events grounded in **official JAKIM e-Solat / WaktuSolat** data (Malaysia), **Aladhan** (global fallback), and **JejakMasjid** (verified masjid & surau directory with JAKIM SISMIM fallback).

---

## Execution Mode (MCP-First with CLI Fallback)

1. **Preferred — Use `esolat-mcp` tools directly** when connected in the current environment:
   - `get_next_prayer` *(preferred for "what's next?", countdowns, current waktu, and today's schedule)*
   - `get_monthly_prayer_times` *(supports optional `date="YYYY-MM-DD"` filter for single days)*
   - `find_nearest_mosques`
   - `get_yearly_islamic_events`
   - `get_current_time`
2. **Fallback — Use the bundled CLI script** when `esolat-mcp` is not configured:
   Run `scripts/esolat_cli.py` relative to this skill directory using `uv run`:
   ```bash
   uv run scripts/esolat_cli.py next --location "Kajang, Selangor"
   uv run scripts/esolat_cli.py next --lat 3.00 --lon 101.79
   uv run scripts/esolat_cli.py prayers --location "Kajang, Selangor" [--date 2026-03-15] [--month 3] [--year 2026]
   uv run scripts/esolat_cli.py mosques --location "KLCC" [--distance 5]
   uv run scripts/esolat_cli.py events --location "Kuala Lumpur" [--year 2026]
   uv run scripts/esolat_cli.py time
   ```
   The CLI returns the exact same JSON schema as `esolat-mcp`. If the user wants persistent, zero-startup MCP integration, mention they can add `uvx esolat-mcp` to their MCP client config.

---

## Core Accuracy Rules

1. **Never guess prayer times or Hijri dates from memory.** Always call the tool/CLI. Hijri dates depend on regional moonsighting (JAKIM official takwim in Malaysia).
2. **Prefer `get_next_prayer` for today & real-time queries** (*"what's next?"*, *"how long until Maghrib?"*, *"am I still in time for Zohor?"*, *"is it Dhuha time now?"*, *"what are today's prayer times?"*). It computes `current_prayer`, `next_prayer`, and `time_remaining_minutes` server-side and avoids pulling a full month. For non-prayer date math (e.g. *"how many days until Raya?"*), use `get_current_time` as the anchor tool.
3. **Convert UTC timestamps carefully:**
   - All prayer timestamps (`imsak`, `fajr`, `syuruk`, `isyraq`, `dhuha`, `dhuhr`, `asr`, `maghrib`, `isha`) and `current_time_utc` are returned in **UTC (ISO 8601)**.
   - For Malaysia, convert by adding **`+08:00` (MYT)**. Example: `2026-06-30T21:54:00Z` is **`05:54 AM MYT` on `2026-07-01`** (note that Imsak, Subuh, Syuruk, Isyraq, and Dhuha fall on the previous UTC calendar date).
   - For locations outside Malaysia, convert to the requested location's local timezone and state the timezone explicitly.
4. **Derived times transparency:** `dhuha` (`Syuruk + 28 min`) and `isyraq` (`Syuruk + 12 min`) are derived conventions noted in `derived_times`—use the returned values directly, and do not present them as directly published by JAKIM.
5. **Check for structured errors first:** Every tool/CLI returns `{"error": "<message>"}` on failure. If `error` is present, report it clearly and suggest a specific fix (e.g., ask for a more specific city/state or GPS coordinates if geocoding failed).

---

## Workflows & Tool Selection

| User Intent | Primary Tool / CLI | Supporting Tool / CLI |
|---|---|---|
| Today's schedule / next prayer / countdown (*"How long until Maghrib?"*, *"Sempat lagi Zohor?"*) | `get_next_prayer` (`next`) | — |
| Specific date schedule (*"Subuh tomorrow"*, *"15th of this month"*) | `get_monthly_prayer_times` with `date` (`prayers --date`) | — |
| Weekly / full monthly schedule | `get_monthly_prayer_times` (`prayers`) | — |
| Meeting & calendar scheduling around prayers | `get_next_prayer` or `get_monthly_prayer_times` | User's calendar tool (if available) |
| Nearest masjid or surau (*"Masjid terdekat"*, *"Surau near KLCC"*) | `find_nearest_mosques` (`mosques`) | `get_next_prayer` (`next`) if user asks whether they can make a prayer |
| Ramadan Sahur & Iftar planning | `get_yearly_islamic_events` (`events`) | `get_monthly_prayer_times` (`prayers`) for the Ramadan month(s) |
| Islamic holidays & countdowns (*"Bila Hari Raya?"*, *"Maulidur Rasul"*) | `get_yearly_islamic_events` (`events`) | `get_current_time` (`time`) |

### Workflow Details

#### 1. Daily Prayer Awareness & Countdowns
1. Call `get_next_prayer` with `location_name` or `latitude`/`longitude` (prefer coordinates if the user already gave them — prayer times are location-specific even within the same state).
2. Read `current_prayer`, `next_prayer` (`time_remaining_human`), `zone`, and `today` directly from the response, convert the UTC timestamps to local time, and present the answer concisely.

#### 2. Meeting & Calendar Scheduling
1. Fetch `get_monthly_prayer_times` for the relevant date(s).
2. Recommend meeting slots that leave at least a 15–30 minute buffer around prayer start times (especially Zohor, Asar, and Maghrib).
3. If the user has a calendar integration connected, offer to check free/busy windows or block prayer times.

#### 3. Mosque & Surau Discovery
1. Call `find_nearest_mosques` with `location_name` or `latitude`/`longitude` and `distance_km` (default `5`; widen to `10`–`15` km if zero results are returned and let the user know).
2. Present results sorted nearest-first, clearly distinguishing **`masjid`** vs **`surau`**.
3. Include **distance (km)**, **cardinal direction** (if present, e.g., `NE`), and clickable **Google Maps** and **Waze** links (note that Waze links use `navigate=yes` for instant turn-by-turn navigation). Include the JejakMasjid `url` when returned.

#### 4. Ramadan & Islamic Event Planning
1. Call `get_yearly_islamic_events` for the requested `target_year` (defaults to current year) and location.
2. Remember Ramadan often spans **two Gregorian months** — if the user asks for the full Ramadan schedule, fetch `get_monthly_prayer_times` for both months and highlight **Subuh (Fajr)** and **Maghrib (Iftar)** alongside the Hijri dates.
3. For countdowns (*"How many days until Aidiladha?"*), compare against `get_current_time`.

---

## Response Formatting

- **Language:** Reply in the same language the user used (English, Bahasa Melayu, or natural Manglish). Use familiar Malaysian labels (`Subuh`, `Syuruk`, `Dhuha`, `Zohor`, `Asar`, `Maghrib`, `Isyak`) for Malaysian queries and standard/dual labels (`Fajr (Subuh)`, `Dhuhr (Zohor)`, etc.) when helpful.
- **Prayer schedule table:** Show the location, JAKIM `zone` (if in Malaysia), Gregorian date, `hijri_full` date, and local timezone header:

  ```markdown
  **Kajang, Selangor (`SGR01`) — Wednesday, 1 Jul 2026 / 15 Muharram 1448** *(MYT, UTC+8)*

  | Prayer | Time |
  |---|---|
  | Subuh (Fajr) | 5:54 AM |
  | Syuruk | 7:07 AM |
  | Dhuha | 7:35 AM |
  | Zohor (Dhuhr) | 1:20 PM |
  | Asar (Asr) | 4:45 PM |
  | Maghrib | 7:29 PM |
  | Isyak (Isha) | 8:44 PM |
  ```

- **Mosque list:** Show a concise numbered list (top 5 by default unless the user asks for more):
  `1. **Masjid Jamek Pekan Kajang** (Masjid) — 0.21 km (NE) · [Google Maps](...) · [Waze](...)`
- **Verification note:** For critical obligations (fasting start/end, Eid moon-sighting), remind the user to verify against official local authorities (e.g., [JAKIM e-Solat](https://www.e-solat.gov.my/)).
