![eSolatMCP](https://github.com/user-attachments/assets/0ad3b631-1f0d-4906-9e9e-442a009ff89e)

[![GitHub Repo stars](https://img.shields.io/github/stars/zubir2k/esolat-mcp?style=social)](https://github.com/zubir2k/esolat-mcp/stargazers)
![MCP](https://img.shields.io/badge/MCP-Compatible-blue)
![Python](https://img.shields.io/badge/Python-3.11+-blue)
![Docker](https://img.shields.io/badge/Docker-Supported-blue)
[![Buy](https://img.shields.io/badge/Belanja-Coffee-yellow.svg)](https://zubirco.de/buymecoffee)

MCP server for accurate Malaysian prayer times (official JAKIM/e-Solat), nearest masjid and surau, and Islamic calendar events.

Gives AI assistants like **Claude Desktop**, **Claude Code**, **Cursor**, **Copilot**, and **Antigravity** direct access to prayer times, mosque finder, and Hijri calendar tools grounded in official JAKIM data with smart Malaysia-first routing.

## Features

- **Official JAKIM & Global data** powered by `python-esolat` (WaktuSolat & Aladhan APIs), returning the JAKIM zone code (`SGR01`, `WLY01`, etc.) and `imsak`
- **Next-prayer & countdown tool** (`get_next_prayer`) for instant current waktu and remaining minutes without pulling a full month
- **Derived sunnah times** clearly labeled as conventions (`dhuha` = Syuruk + 28 min, `isyraq` = Syuruk + 12 min)
- **Malay Hijri month names** (Muharram, Safar, etc.)
- **Global fallback** using Aladhan API
- **Nearest mosques/suraus** powered by `python-jejakmasjid` with Haversine km distances, Google Maps & Waze deep links
- **Yearly Islamic events** (Eid, Ramadan, Maulidur Rasul, etc.)
- Dual mode: **Local (stdio)** + **Remote (Docker + HTTP with `Authorization: Bearer` or webhook path auth)**
- Health dashboard for upstream APIs

[![esolat-mcp MCP server – quality and maintenance score on Glama](https://glama.ai/mcp/servers/zubir2k/esolat-mcp/badges/card.svg)](https://glama.ai/mcp/servers/zubir2k/esolat-mcp)

<a href="https://makakami.com.my/app/esolat-mcp">
  <img src="https://makakami.com.my/badge/esolat-mcp.svg"
    alt="Listed on MakaKami"
    width="150" height="40">
</a>

## Tools

The server registers **five** tools that AI assistants can discover and call automatically:

1. **`get_next_prayer`**
   - Returns today's prayer schedule, current prayer window, next obligatory prayer, and exact time remaining (minutes + human-readable)
   - Includes JAKIM zone code, `imsak`, today's Hijri date, `hijri_now` (rolls over at Maghrib), and `derived_times` convention notes
   - Preferred for *"what's next?"*, countdowns, and today's schedule (~95% fewer tokens than a full month)

2. **`get_monthly_prayer_times`**
   - Get full monthly, single-date (`date="YYYY-MM-DD"`), or custom date-range (`start_date` + `end_date`, up to 62 days across month boundaries) prayer schedules (`imsak`, `fajr`, `syuruk`, `isyraq`, `dhuha`, `dhuhr`, `asr`, `maghrib`, `isha`)
   - Accepts place name or latitude/longitude
   - Returns JAKIM zone code, Gregorian + Hijri dates, and `derived_times` convention notes

3. **`find_nearest_mosques`**
   - Find up to 15 nearest masjid/surau
   - Default radius: 5 km (configurable)
   - Powered by JejakMasjid (with official JAKIM e-Solat SISMIM fallback for Malaysia)
   - Includes place type (`masjid`/`surau`), distance (`distance_km`), cardinal direction (`E`, `NW`), coordinates, Google Maps & Waze links, and direct profile URLs

4. **`get_yearly_islamic_events`**
   - Major Islamic dates and holidays for a given year
   - Malaysia-aware routing (official JAKIM takwim)

5. **`get_current_time`**
   - Returns the current server UTC timestamp (anchor clock for date comparisons and event countdowns)

## Quick Start

### Option 1: Local / Stdio Mode (Recommended for Claude Desktop)

**No clone needed:**
```bash
uvx esolat-mcp
```

**Claude Desktop config example:**
```JSON
{
  "mcpServers": {
     "esolat": {
      "command": "uvx",
      "args": ["esolat-mcp"]
    }
  }
}
```

### Option 2: Docker / Remote HTTP Mode (Self-hosted)

**1. Clone the repo and set up token:**
```Bash
git clone https://github.com/zubir2k/esolat-mcp.git
cd esolat-mcp
cp .env.example .env
```

**2. Generate a strong token:**
```Bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
# or: openssl rand -hex 32
```

**3. Paste it into `.env` as `MCP_WEBHOOK_TOKEN=your_token_here`**

**4. Build and Start the container:**
```Bash
docker build -t esolat-mcp:latest .
docker compose up -d
```
**5. Endpoints**

**- Recommended: `Authorization: Bearer <MCP_WEBHOOK_TOKEN>` Header Auth** *(keeps tokens out of URLs & access logs)*
```
MCP endpoint     : http://your-server-ip:8626/mcp
Health dashboard : http://your-server-ip:8626/health
Header           : Authorization: Bearer <MCP_WEBHOOK_TOKEN>
```

**- Legacy / Webhook Path Auth** *(kept for backward compatibility with n8n & older clients)*
```
MCP endpoint     : http://your-server-ip:8626/api/webhook/<MCP_WEBHOOK_TOKEN>/mcp
Health dashboard : http://your-server-ip:8626/api/webhook/<MCP_WEBHOOK_TOKEN>
```
(GET health endpoint shows live status of JejakMasjid, JAKIM, WaktuSolat, and Nominatim APIs)

> [!WARNING]
> Always keep your `MCP_WEBHOOK_TOKEN` secret. Prefer **`Authorization: Bearer`** header auth over URL-path tokens so secrets do not appear in reverse-proxy access logs or URL bars.
>
> **For production:** Put the server behind a reverse proxy (Nginx/Cloudflare) with HTTPS.

> [!TIP]
> **Prefer a simpler setup?**
> If you want a no-server, no-Docker solution that runs on the edge, consider my **Cloudflare Worker edition** (free tier eligible). It automatically enforces HTTPS and avoids the self-hosting risks mentioned above.
>
> 👉 Head over to the repo: [zubir2k/esolat-cfworker](https://github.com/zubir2k/esolat-cfworker)

## Agent Skill (`SKILL.md`)

A companion open-standard [Agent Skill](skills/esolat/SKILL.md) is bundled in this repository so AI coding assistants (**Claude Code, Cursor, GitHub Copilot, Codex, Antigravity**, and 20+ other agents) know **when and how** to query prayer times, convert UTC to local timezones, avoid Hijri-date hallucinations, and format mosque navigation links.

**Install with one command:**
```bash
npx skills add zubir2k/esolat-mcp
```

- **MCP-First:** Automatically uses the `esolat-mcp` tools when connected.
- **Zero-Setup Fallback:** Includes a lightweight `uv run` CLI wrapper ([`skills/esolat/scripts/esolat_cli.py`](skills/esolat/scripts/esolat_cli.py)) backed by `python-esolat` and `python-jejakmasjid`, so it works out of the box even before configuring an MCP server.

## Usage Examples (Claude)
### Prayer Times

_"What are today's prayer times in Kuala Lumpur?" \
"Show me full prayer schedule for Penang this Ramadan." \
"Prayer times for Kota Kinabalu next week."_

### Mosques

_"Find the nearest mosque to me." \
"Mosques within 10km of Petaling Jaya." \
"Nearest surau from KLCC."_

### Events & Planning

_"Major Islamic events in 2026 for Malaysia." \
"Plan my trip to Johor Bahru: prayer times + nearest mosques + Eid dates."_

## Visual
### Claude Config
![Config](https://github.com/user-attachments/assets/5cdca516-0b5d-4782-85e0-2c1ee0360b6a)

### Claude Prompt
![Prompt](https://github.com/user-attachments/assets/387213a0-6dc4-4c0e-a3ad-339277019255)


## Credits

- [JejakMasjid](https://jejakmasjid.my/) - Comprehensive crowdsourced & verified Masjid & Surau locator
- [e-solat](https://www.e-solat.gov.my/) JAKIM - For the official prayer times
- [WaktuSolat.app](https://waktusolat.app/) - Prayer Time by GPS
- [Model Context Protocol](https://modelcontextprotocol.io/) - For the MCP framework

## License

This project is licensed under the MIT License.

## Disclaimer & Data Source

### Important Notice & Reliability Disclaimer
This integration pulls data directly from the official **e-Solat JAKIM (Department of Islamic Development Malaysia)** portal. However, please note:

- **No Liability:** This integration is a community-driven project provided "as is" without any guarantees. The maintainer is **not solely or legally responsible** for any discrepancies, inaccuracies, delays, or omissions in prayer times or calendar dates.
- **Verify Important Times:** Users are strictly advised to regularly check and verify times against the official **[JAKIM eSolat Portal](https://www.e-solat.gov.my/)** or official local announcements, especially for critical obligations (e.g., fasting, community prayers).
- **Network & Upstream Dependencies:** Synchronization depends on upstream API availability and local network connectivity. Discrepancies caused by unexpected server updates from JAKIM or local server downtime are outside the control of this software.

*By using this tool, you acknowledge and agree that the developer holds no liability for missed schedules or data inaccuracies.*
