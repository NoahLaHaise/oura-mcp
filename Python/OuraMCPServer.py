"""MCP server exposing Oura Ring data tools."""

from datetime import date, datetime, timedelta
from typing import Any

import logging

from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from oura_client import OuraAuthError, OuraClient, env

logging.getLogger("httpx").setLevel(logging.WARNING)  # don't log every Oura request URL

# The MCP endpoint lives at /<secret>/mcp so the public URL itself is the credential (Claude.ai connectors
# can't send a custom auth header). Every other path 404s, except the OAuth /callback.
MCP_PATH_SECRET = env("mcp_path_secret")
if not MCP_PATH_SECRET or len(MCP_PATH_SECRET) < 24:
    raise SystemExit("Set mcp_path_secret in .env (at least 24 random characters).")

mcp = FastMCP("oura", host="0.0.0.0", port=8081, streamable_http_path=f"/{MCP_PATH_SECRET}/mcp")
oura = OuraClient()

# Large per-interval sample series. Dropped unless include_samples=True to keep responses small.
SAMPLE_FIELDS = {
    "heart_rate",
    "hrv",
    "movement_30_sec",
    "sleep_phase_5_min",
    "sleep_phase_30_sec",
    "app_sleep_phase_5_min",
    "class_5_min",
    "met",
    "motion_count",
}

GUIDELINES = """
Oura Tools Guidelines:
- All data comes live from the user's Oura Ring via the Oura API v2. It is the single source of truth; do not guess values.
- Dates are YYYY-MM-DD in the user's local time. Ranges are inclusive. If omitted, the range is the last 7 days
  ending today. Today's data may be incomplete (e.g. activity accumulates through the day, sleep posts after waking).
- Scores (sleep, readiness, activity, resilience) are 0-100. Durations are in seconds. Temperatures are deviations
  in degrees C from the user's baseline.
- A night's sleep is labeled with the day the user woke up.
- get_daily_overview is the best starting point; drill into get_sleep, get_heart_rate etc. for detail.
- Per-interval sample series (5-minute heart rate/HRV, 30-second movement, etc.) are omitted by default; pass
  include_samples=True only when needed, since they are large.
"""


def _range(start_date: str | None, end_date: str | None, default_days: int = 7) -> tuple[date, date]:
    end = date.fromisoformat(end_date) if end_date else date.today()
    start = date.fromisoformat(start_date) if start_date else end - timedelta(days=default_days - 1)
    if start > end:
        raise ValueError("start_date must be on or before end_date")
    return start, end


def _strip(items: list[dict[str, Any]], include_samples: bool) -> list[dict[str, Any]]:
    if include_samples:
        return items
    return [{k: v for k, v in item.items() if k not in SAMPLE_FIELDS} for item in items]


def _daily(path: str, start_date: str | None, end_date: str | None, include_samples: bool = False) -> list[dict]:
    start, end = _range(start_date, end_date)
    return _strip(oura.by_day(path, start, end), include_samples)


@mcp.custom_route("/callback", methods=["GET"])
async def oauth_callback(request: Request) -> PlainTextResponse:
    """Oura OAuth redirect target. Only completes a login started on this machine with oura_auth.py."""
    try:
        oura.complete_authorization(request.url.query)
    except OuraAuthError as error:
        return PlainTextResponse(str(error), status_code=400)
    return PlainTextResponse("Oura authorized. You can close this tab.")


@mcp.tool()
def get_tool_guidelines() -> str:
    """Guidelines for using the Oura tools. You should pull this before using any other tool."""
    return GUIDELINES


@mcp.tool()
def get_personal_info() -> dict:
    """The user's Oura profile: age, weight, height, biological sex and email."""
    return oura.get("personal_info")


@mcp.tool()
def get_daily_overview(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """One row per day combining sleep score, readiness score, activity score and steps, stress, resilience and SpO2.

    Best first call for questions like "how did I sleep this week" or "how am I trending"."""
    start, end = _range(start_date, end_date)
    sources = {
        "sleep": "daily_sleep",
        "readiness": "daily_readiness",
        "activity": "daily_activity",
        "stress": "daily_stress",
        "resilience": "daily_resilience",
        "spo2": "daily_spo2",
    }
    days: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    for name, path in sources.items():
        try:
            for item in oura.by_day(path, start, end):
                days.setdefault(item["day"], {"day": item["day"]})[name] = item
        except Exception as error:
            errors[name] = str(error)

    if errors and not days:
        raise RuntimeError(next(iter(errors.values())))

    rows = []
    for day in sorted(days):
        d = days[day]
        sleep, ready, act = d.get("sleep", {}), d.get("readiness", {}), d.get("activity", {})
        stress, resil, spo2 = d.get("stress", {}), d.get("resilience", {}), d.get("spo2", {})
        rows.append(
            {
                "day": day,
                "sleep_score": sleep.get("score"),
                "readiness_score": ready.get("score"),
                "temperature_deviation": ready.get("temperature_deviation"),
                "activity_score": act.get("score"),
                "steps": act.get("steps"),
                "active_calories": act.get("active_calories"),
                "total_calories": act.get("total_calories"),
                "stress_high_seconds": stress.get("stress_high"),
                "recovery_high_seconds": stress.get("recovery_high"),
                "stress_summary": stress.get("day_summary"),
                "resilience_level": resil.get("level"),
                "spo2_average": (spo2.get("spo2_percentage") or {}).get("average"),
                "breathing_disturbance_index": spo2.get("breathing_disturbance_index"),
            }
        )
    if errors:
        rows.append({"errors": errors})
    return rows


@mcp.tool()
def get_daily_sleep(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Daily sleep score and its contributors (deep sleep, efficiency, latency, REM, restfulness, timing, total)."""
    return _daily("daily_sleep", start_date, end_date)


@mcp.tool()
def get_sleep(start_date: str | None = None, end_date: str | None = None, include_samples: bool = False) -> list[dict]:
    """Detailed sleep periods: bedtime start/end, total/deep/light/REM/awake durations, efficiency, latency,
    average/lowest heart rate, average HRV, average breathing rate, and type (long_sleep, nap, rest...).

    include_samples adds 5-minute heart rate and HRV series, sleep phases and movement."""
    return _daily("sleep", start_date, end_date, include_samples)


@mcp.tool()
def get_readiness(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Daily readiness score, temperature deviation and contributors (HRV balance, resting heart rate,
    recovery index, sleep balance, previous day activity, body temperature, activity balance)."""
    return _daily("daily_readiness", start_date, end_date)


@mcp.tool()
def get_activity(start_date: str | None = None, end_date: str | None = None, include_samples: bool = False) -> list[dict]:
    """Daily activity: score, steps, active/total calories, walking-equivalent distance, high/medium/low activity
    time, sedentary and resting time, inactivity alerts, and contributors.

    include_samples adds the 5-minute activity class and MET series."""
    return _daily("daily_activity", start_date, end_date, include_samples)


@mcp.tool()
def get_heart_rate(
    start_datetime: str | None = None, end_datetime: str | None = None, max_points: int | None = 500
) -> dict:
    """Heart rate samples (bpm) with source (awake, rest, sleep, session, workout) between two ISO datetimes
    (local time if no offset). Defaults to the last 24 hours. Range may be at most 30 days.

    Returns min/avg/max and the samples, evenly thinned to max_points (null for all)."""
    end = datetime.fromisoformat(end_datetime) if end_datetime else datetime.now()
    start = datetime.fromisoformat(start_datetime) if start_datetime else end - timedelta(days=1)
    if start.tzinfo is None:
        start = start.astimezone()
    if end.tzinfo is None:
        end = end.astimezone()
    samples = oura.collection(
        "heartrate", {"start_datetime": start.isoformat(), "end_datetime": end.isoformat()}
    )
    bpms = [s["bpm"] for s in samples]
    if max_points and len(samples) > max_points:
        step = len(samples) / max_points
        samples = [samples[int(i * step)] for i in range(max_points)]
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "sample_count": len(bpms),
        "min_bpm": min(bpms, default=None),
        "avg_bpm": round(sum(bpms) / len(bpms), 1) if bpms else None,
        "max_bpm": max(bpms, default=None),
        "samples": samples,
    }


@mcp.tool()
def get_workouts(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Workouts: activity type, start/end time, calories, distance, intensity and source (manual, autodetected...)."""
    return _daily("workout", start_date, end_date)


@mcp.tool()
def get_sessions(start_date: str | None = None, end_date: str | None = None, include_samples: bool = False) -> list[dict]:
    """Guided/unguided sessions (meditation, breathing, rest...) with start/end time, mood and type.

    include_samples adds heart rate, HRV and motion series."""
    return _daily("session", start_date, end_date, include_samples)


@mcp.tool()
def get_stress(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Daily stress: seconds of high stress and high recovery, and a day summary (restored, normal, stressful)."""
    return _daily("daily_stress", start_date, end_date)


@mcp.tool()
def get_resilience(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Daily resilience level (limited ... exceptional) and contributors (sleep recovery, daytime recovery, stress)."""
    return _daily("daily_resilience", start_date, end_date)


@mcp.tool()
def get_spo2(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Nightly average blood oxygen (SpO2 %) and breathing disturbance index."""
    return _daily("daily_spo2", start_date, end_date)


@mcp.tool()
def get_cardiovascular_age(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Estimated vascular (cardiovascular) age per day."""
    return _daily("daily_cardiovascular_age", start_date, end_date)


@mcp.tool()
def get_vo2_max(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Estimated VO2 max per day."""
    return _daily("vO2_max", start_date, end_date)


@mcp.tool()
def get_tags(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Tags the user logged in the Oura app (e.g. alcohol, caffeine, sick), with time and comment."""
    return _daily("enhanced_tag", start_date, end_date)


@mcp.tool()
def get_bedtime_guidance(start_date: str | None = None, end_date: str | None = None) -> list[dict]:
    """Oura's recommended bedtime window and sleep-timing status per day."""
    return _daily("sleep_time", start_date, end_date)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(mcp.streamable_http_app(), host="0.0.0.0", port=8081)
