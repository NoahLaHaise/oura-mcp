# Oura MCP Server

A Model Context Protocol (MCP) server that gives Claude your Oura Ring data (sleep, readiness, activity, heart rate, stress, workouts and more) over a remote streamable HTTP connection.

## Tools

| Tool | Description |
|------|-------------|
| `get_tool_guidelines` | Usage guidelines Claude reads before calling any other tool |
| `get_personal_info` | Age, weight, height, biological sex |
| `get_daily_overview` | One row per day: sleep score and hours, HRV, lowest HR, breathing rate, readiness, temperature, activity score, steps, calories, non-wear time, stress, resilience, SpO2, rest mode, and whether the night is final or still pending |
| `get_trends` | Recent vs baseline averages, change (units, %, standard deviations), assessment, weekly slope, weekly averages, medians and min/max for up to 18 daily metrics over 2-52 weeks. Flags results driven by a single day and thin data. Excludes rest-mode days, today's partial activity, a night Oura hasn't scored yet, and low-wear days (`low_wear_hours`, default 4) for activity |
| `get_daily_sleep` | Daily sleep score and contributors |
| `get_sleep` | Detailed sleep periods: stages, efficiency, latency, HR, HRV, breathing (optional 5-min series). Readiness lives in `get_readiness` |
| `get_readiness` | Readiness score, temperature deviation and contributors |
| `get_activity` | Activity score, steps, calories, activity time breakdown (optional 5-min series) |
| `get_heart_rate` | Heart rate between two datetimes: min/max, time-weighted average, per-source averages and up to `max_points` (default 96) fixed time buckets in the ring's current time zone. Sleep is labeled `rest` |
| `get_workouts` | Oura's workout records, plus `active_periods`: every 20+ minute stretch of sustained medium/high activity from Oura's 5-minute activity record. Oura's API doesn't return workouts imported from Apple Health; they show up as active periods |
| `get_sessions` | Meditation/breathing/rest sessions |
| `get_stress` | Daily high-stress and high-recovery time |
| `get_resilience` | Daily resilience level and contributors |
| `get_spo2` | Nightly SpO2 and breathing disturbance index |
| `get_cardiovascular_age` | Estimated vascular age |
| `get_vo2_max` | Estimated VO2 max |
| `get_tags` | Tags logged in the Oura app |
| `get_bedtime_guidance` | Recommended bedtime window |

Date ranges are `YYYY-MM-DD`, inclusive, defaulting to the last 7 days.

Every tool returns one compact JSON payload (`{"rows": [...]}` for daily tools):

- **Time zone:** "today" and datetimes without an offset follow the ring's current time zone (from its latest sleep
  or activity record), not the server's. Every timestamp carries the ring's UTC offset at that time, so after
  travel the offsets differ between days.
- **Partial days:** today's still-accumulating activity and stress rows carry `"is_partial": true`
  (`"activity_partial": true` in `get_daily_overview`).
- **Unfinished nights:** the overview's `night_status` is `"final"` once Oura scores the night and `"pending"` until
  then; a pending night's sleep numbers cover only part of it.
- **Empty results** include a `note` saying why.
- Bookkeeping fields (ids, algorithm versions, score deltas) are dropped to save tokens.

## Setup

Requires Python 3.11+ and [uv](https://github.com/astral-sh/uv).

1. Create an application at the [Oura developer portal](https://cloud.ouraring.com/oauth/applications). Oura only allows `http` redirect URIs on `localhost`, so register the server's public https callback, e.g. `https://your-tunnel-domain.com/callback`.
2. Create `.env`:
   ```
   oura_client_id=...
   oura_client_secret=...
   oura_redirect_uri=https://your-tunnel-domain.com/callback
   mcp_path_secret=...   # python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
   ```
3. With the server running and reachable at that URL, print a login link and open it in any browser:
   ```bash
   uv run python Python/oura_auth.py
   ```
   Approve access and the server's `/callback` finishes the login ("Oura authorized"). The callback only accepts a login started on the server by this script, so it cannot be used to link another account.
   Tokens are stored in `.oura_tokens.json` (git-ignored) and refreshed automatically when they expire (every 30 days). Run it again whenever new scopes are added.

   Oura's authorization codes expire within about a minute, so the manual fallback (`localhost` redirect URI, then `uv run python Python/oura_auth.py '<redirected URL>'`) only works if you are quick.

## Running

* Start the MCP server (listens on port 8081):
```bash
uv run mcp run Python/OuraMCPServer.py --transport streamable-http
```

* *Optional* Expose it through a Cloudflare tunnel:
```bash
cloudflared tunnel run tunnel-name
```

* *Optional* systemd unit (`/etc/systemd/system/oura-mcp.service`):
```ini
[Unit]
Description=Oura MCP Server
After=network.target

[Service]
User=nlahaise
WorkingDirectory=/home/nlahaise/Code/oura-mcp
ExecStart=/home/nlahaise/.local/bin/uv run mcp run Python/OuraMCPServer.py --transport streamable-http
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

## Token renewal

Oura refresh tokens are single use, and the server only refreshes when a tool is called. A weekly systemd timer
refreshes the pair regardless, so a quiet month can't let the login lapse:

```bash
uv run python Python/oura_auth.py --refresh   # what the timer runs
```

`/etc/systemd/system/oura-token-refresh.service`:
```ini
[Unit]
Description=Refresh the Oura MCP OAuth token
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=nlahaise
WorkingDirectory=/home/nlahaise/Code/oura-mcp
ExecStart=/home/nlahaise/.local/bin/uv run python Python/oura_auth.py --refresh
```

`/etc/systemd/system/oura-token-refresh.timer`:
```ini
[Unit]
Description=Weekly Oura MCP token refresh

[Timer]
OnCalendar=weekly
Persistent=true
RandomizedDelaySec=1h

[Install]
WantedBy=timers.target
```

Enable with `sudo systemctl enable --now oura-token-refresh.timer`; check with `journalctl -u oura-token-refresh`.
The server and the timer share a file lock, so they never spend the same refresh token twice. If a refresh fails,
the journal says so: log in again with `oura_auth.py`.

## Tests

```bash
uv run pytest            # offline: fake Oura API, never touches your tokens (~2s)
uv run pytest -m live    # read-only calls to the real Oura API with your tokens
```

The live tests catch Oura changing endpoints, scopes or response shapes.

## Claude.ai Connector

Add a remote MCP connector in Claude.ai pointing to:
```
https://your-tunnel-domain.com/<mcp_path_secret>/mcp
```

Claude.ai connectors can't send a custom auth header, so the secret path is the credential: every other path returns 404 (apart from the OAuth `/callback`). Treat the full URL like a password. To rotate it, change `mcp_path_secret`, restart the service and update the connector.
