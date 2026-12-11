# Oura MCP Server

A Model Context Protocol (MCP) server that gives Claude your Oura Ring data (sleep, readiness, activity, heart rate, stress, workouts and more) over a remote streamable HTTP connection.

## Tools

| Tool | Description |
|------|-------------|
| `get_tool_guidelines` | Usage guidelines Claude reads before calling any other tool |
| `get_personal_info` | Age, weight, height, biological sex, email |
| `get_daily_overview` | One row per day: sleep/readiness/activity scores, steps, calories, stress, resilience, SpO2 |
| `get_daily_sleep` | Daily sleep score and contributors |
| `get_sleep` | Detailed sleep periods: stages, efficiency, latency, HR, HRV, breathing (optional 5-min series) |
| `get_readiness` | Readiness score, temperature deviation and contributors |
| `get_activity` | Activity score, steps, calories, activity time breakdown (optional 5-min series) |
| `get_heart_rate` | Heart rate samples between two datetimes, with min/avg/max |
| `get_workouts` | Workouts with type, duration, calories, distance, intensity |
| `get_sessions` | Meditation/breathing/rest sessions |
| `get_stress` | Daily high-stress and high-recovery time |
| `get_resilience` | Daily resilience level and contributors |
| `get_spo2` | Nightly SpO2 and breathing disturbance index |
| `get_cardiovascular_age` | Estimated vascular age |
| `get_vo2_max` | Estimated VO2 max |
| `get_tags` | Tags logged in the Oura app |
| `get_bedtime_guidance` | Recommended bedtime window |

Date ranges are `YYYY-MM-DD`, inclusive, defaulting to the last 7 days.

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
   Tokens are stored in `.oura_tokens.json` (git-ignored) and refreshed automatically. Run it again whenever new scopes are added.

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

## Claude.ai Connector

Add a remote MCP connector in Claude.ai pointing to:
```
https://your-tunnel-domain.com/<mcp_path_secret>/mcp
```

Claude.ai connectors can't send a custom auth header, so the secret path is the credential: every other path returns 404 (apart from the OAuth `/callback`). Treat the full URL like a password. To rotate it, change `mcp_path_secret`, restart the service and update the connector.
