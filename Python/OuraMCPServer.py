"""MCP server exposing Oura Ring data tools."""

import json
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Any, Callable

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

# Tools return one compact JSON string. FastMCP would otherwise send each list item as its own indented block
# plus a second structured copy of the same data.
tool: Callable = mcp.tool(structured_output=False)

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

# Fields that cost tokens without helping:
# - ids and bookkeeping (id, ring_id, period, algorithm version and reason, score deltas)
# - timestamp: the start of Oura's day window (4am local for activity); `day` is the field to use
# - readiness inside a sleep period: a snapshot taken at wake-up that Oura later recalculates, so it
#   disagrees with get_readiness
DROP_FIELDS = {
    "id",
    "ring_id",
    "period",
    "timestamp",
    "readiness",
    "readiness_score_delta",
    "sleep_score_delta",
    "sleep_algorithm_version",
    "sleep_analysis_reason",
}

# Collections whose row for today keeps accumulating until the day ends.
ACCUMULATING = {"daily_activity", "daily_stress"}

EMPTY_NOTES = {
    "vO2_max": "No VO2 max estimates. Oura only estimates VO2 max after the walking test in the Oura app.",
    "workout": "No workouts in this range, neither auto-detected nor logged in the Oura app.",
    "session": "No meditation, breathing or rest sessions in this range.",
    "enhanced_tag": "No tags logged in the Oura app in this range.",
    "sleep_time": "No bedtime guidance in this range; Oura needs several recent nights of sleep data.",
    "daily_cardiovascular_age": "No cardiovascular age estimates in this range.",
    "daily_resilience": "No resilience levels in this range; Oura needs about two weeks of data first.",
}
DEFAULT_EMPTY_NOTE = "No data in this range. The ring may not have been worn, or the data hasn't synced yet."

GUIDELINES = """
Oura Tools Guidelines:
- All data comes live from the user's Oura Ring via the Oura API v2. It is the single source of truth; do not guess values.
- Dates are YYYY-MM-DD in the user's local time and every timestamp returned is local time. Ranges are inclusive;
  if omitted, the range is the last 7 days ending today.
- Rows with "is_partial": true are for today and still accumulating: steps, calories and stress are only the day so
  far, and zeros there mean "nothing yet", not a calm or inactive day. Oura's activity day runs 4am to 4am.
- A night's sleep (and the readiness it feeds) is labeled with the day the user woke up.
- Before calling a day inactive, check non_wear_hours in get_daily_overview: the ring may have been off. Days with
  "rest_mode": true were flagged by the user as illness or recovery; don't read them as a decline.
- Scores (sleep, readiness, activity) are 0-100. get_daily_overview reports durations in hours; the detail tools
  report them in seconds. Temperatures are deviations in degrees C from the user's baseline.
- get_daily_overview is the best starting point; drill into get_sleep, get_readiness, get_heart_rate etc. for detail.
- An empty result comes with a "note" explaining why. Per-interval sample series (5-minute heart rate/HRV,
  30-second movement, etc.) are omitted by default; pass include_samples=True only when needed, since they are large.
"""


def _json(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def _range(start_date: str | None, end_date: str | None, default_days: int = 7) -> tuple[date, date]:
    end = date.fromisoformat(end_date) if end_date else date.today()
    start = date.fromisoformat(start_date) if start_date else end - timedelta(days=default_days - 1)
    if start > end:
        raise ValueError("start_date must be on or before end_date")
    return start, end


def _clean(item: dict[str, Any], include_samples: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in item.items():
        if key in DROP_FIELDS or (key in SAMPLE_FIELDS and not include_samples):
            continue
        if key == "low_battery_alert" and not value:
            continue
        if key == "spo2_percentage":
            out["spo2_avg"] = (value or {}).get("average")
            continue
        out[key] = value
    return out


def _rows(path: str, items: list[dict[str, Any]], include_samples: bool = False) -> str:
    today = date.today().isoformat()
    rows = []
    for item in items:
        row = _clean(item, include_samples)
        if path in ACCUMULATING and row.get("day") == today:
            row["is_partial"] = True
        rows.append(row)
    if not rows:
        return _json({"rows": [], "note": EMPTY_NOTES.get(path, DEFAULT_EMPTY_NOTE)})
    return _json({"rows": rows})


def _daily(path: str, start_date: str | None, end_date: str | None, include_samples: bool = False) -> str:
    start, end = _range(start_date, end_date)
    return _rows(path, oura.by_day(path, start, end), include_samples)


def _hours(seconds: float | None) -> float | None:
    return round(seconds / 3600, 2) if seconds is not None else None


def _main_sleep(periods: list[dict[str, Any]]) -> dict[str, Any]:
    """The night's main sleep: the longest long_sleep, else the longest period of any type."""
    if not periods:
        return {}
    long = [p for p in periods if p.get("type") == "long_sleep"] or periods
    return max(long, key=lambda p: p.get("total_sleep_duration") or 0)


def _rest_mode_days(start: date, end: date) -> set[str]:
    periods = oura.collection(
        "rest_mode_period", {"start_date": (start - timedelta(days=30)).isoformat(), "end_date": end.isoformat()}
    )
    days = set()
    for period in periods:
        first = date.fromisoformat(period["start_day"])
        last = date.fromisoformat(period["end_day"]) if period.get("end_day") else date.today()
        day = max(first, start)
        while day <= min(last, end):
            days.add(day.isoformat())
            day += timedelta(days=1)
    return days


@mcp.custom_route("/callback", methods=["GET"])
async def oauth_callback(request: Request) -> PlainTextResponse:
    """Oura OAuth redirect target. Only completes a login started on this machine with oura_auth.py."""
    try:
        oura.complete_authorization(request.url.query)
    except OuraAuthError as error:
        return PlainTextResponse(str(error), status_code=400)
    return PlainTextResponse("Oura authorized. You can close this tab.")


@tool
def get_tool_guidelines() -> str:
    """Guidelines for using the Oura tools. You should pull this before using any other tool."""
    return GUIDELINES


@tool
def get_personal_info() -> str:
    """The user's Oura profile: age, weight (kg), height (m) and biological sex."""
    info = oura.get("personal_info")
    return _json({k: v for k, v in info.items() if k not in {"id", "email"}})


@tool
def get_daily_overview(start_date: str | None = None, end_date: str | None = None) -> str:
    """One row per day with the numbers people ask about most: sleep score and hours, HRV, lowest heart rate,
    breathing rate, readiness score, temperature deviation, activity score, steps, calories, non-wear time,
    stress, resilience, SpO2 and rest mode.

    Best first call for questions like "how did I sleep this week" or "how am I doing"."""
    start, end = _range(start_date, end_date)
    sources: dict[str, Callable[[], Any]] = {
        "sleep_score": lambda: oura.by_day("daily_sleep", start, end),
        "sleep": lambda: oura.by_day("sleep", start, end),
        "readiness": lambda: oura.by_day("daily_readiness", start, end),
        "activity": lambda: oura.by_day("daily_activity", start, end),
        "stress": lambda: oura.by_day("daily_stress", start, end),
        "resilience": lambda: oura.by_day("daily_resilience", start, end),
        "spo2": lambda: oura.by_day("daily_spo2", start, end),
        "rest_mode": lambda: _rest_mode_days(start, end),
    }
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        futures = {name: pool.submit(fetch) for name, fetch in sources.items()}
    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for name, future in futures.items():
        try:
            results[name] = future.result()
        except Exception as error:
            errors[name] = str(error)
    if errors and len(errors) == len(sources):
        raise RuntimeError(next(iter(errors.values())))

    days: dict[str, dict[str, Any]] = {}
    sleep_periods: dict[str, list[dict[str, Any]]] = {}
    for name, items in results.items():
        if name == "rest_mode":
            continue
        for item in items:
            if name == "sleep":
                sleep_periods.setdefault(item["day"], []).append(item)
            days.setdefault(item["day"], {})[name] = item
    rest_mode = results.get("rest_mode", set())

    today = date.today().isoformat()
    rows = []
    for day in sorted(days):
        d = days[day]
        score, ready, act = d.get("sleep_score", {}), d.get("readiness", {}), d.get("activity", {})
        stress, resil, spo2 = d.get("stress", {}), d.get("resilience", {}), d.get("spo2", {})
        night = _main_sleep(sleep_periods.get(day, []))
        row = {
            "day": day,
            "sleep_score": score.get("score"),
            "sleep_hours": _hours(night.get("total_sleep_duration")),
            "hrv_avg": night.get("average_hrv"),
            "lowest_hr": night.get("lowest_heart_rate"),
            "breath_rate": night.get("average_breath"),
            "readiness_score": ready.get("score"),
            "temperature_deviation": ready.get("temperature_deviation"),
            "activity_score": act.get("score"),
            "steps": act.get("steps"),
            "active_calories": act.get("active_calories"),
            "total_calories": act.get("total_calories"),
            "non_wear_hours": _hours(act.get("non_wear_time")),
            "stress_high_hours": _hours(stress.get("stress_high")),
            "recovery_high_hours": _hours(stress.get("recovery_high")),
            "stress_summary": stress.get("day_summary"),
            "resilience_level": resil.get("level"),
            "spo2_avg": (spo2.get("spo2_percentage") or {}).get("average"),
            "breathing_disturbance_index": spo2.get("breathing_disturbance_index"),
        }
        if day in rest_mode:
            row["rest_mode"] = True
        if day == today:
            row["is_partial"] = True
        rows.append(row)

    payload: dict[str, Any] = {"rows": rows}
    if not rows:
        payload["note"] = DEFAULT_EMPTY_NOTE
    if errors:
        payload["errors"] = errors
    return _json(payload)


@tool
def get_daily_sleep(start_date: str | None = None, end_date: str | None = None) -> str:
    """Daily sleep score and its contributors (deep sleep, efficiency, latency, REM, restfulness, timing, total)."""
    return _daily("daily_sleep", start_date, end_date)


@tool
def get_sleep(start_date: str | None = None, end_date: str | None = None, include_samples: bool = False) -> str:
    """Detailed sleep periods: bedtime start/end, total/deep/light/REM/awake durations (seconds), efficiency,
    latency, average/lowest heart rate, average HRV, average breathing rate, and type (long_sleep, nap, rest...).
    For readiness use get_readiness.

    include_samples adds 5-minute heart rate and HRV series, sleep phases and movement."""
    return _daily("sleep", start_date, end_date, include_samples)


@tool
def get_readiness(start_date: str | None = None, end_date: str | None = None) -> str:
    """Daily readiness score, temperature deviation and contributors (HRV balance, resting heart rate,
    recovery index, sleep balance, sleep regularity, previous night, previous day activity, body temperature,
    activity balance)."""
    return _daily("daily_readiness", start_date, end_date)


@tool
def get_activity(start_date: str | None = None, end_date: str | None = None, include_samples: bool = False) -> str:
    """Daily activity: score, steps, active/total calories, walking-equivalent distance, high/medium/low activity
    time, sedentary, resting and non-wear time (seconds), inactivity alerts, and contributors.

    include_samples adds the 5-minute activity class and MET series."""
    return _daily("daily_activity", start_date, end_date, include_samples)


def _bucket_heart_rate(
    samples: list[dict[str, Any]], origin: datetime, bucket: timedelta
) -> tuple[list[dict[str, Any]], float | None]:
    """Average samples into fixed time buckets and compute a time-weighted mean.

    Oura samples every few seconds while awake or exercising but every 5 minutes at rest, so a plain sample mean
    (or thinning by sample count) over-weights active periods."""
    times = [datetime.fromisoformat(s["timestamp"].replace("Z", "+00:00")) for s in samples]
    gap_cap = timedelta(minutes=15)  # a longer gap means the ring was off; don't let one sample stand in for it
    weighted = total = 0.0
    for i, sample in enumerate(samples):
        # Each sample stands for the time until the next one; the last reuses the gap before it.
        if i + 1 < len(samples):
            span = min(times[i + 1] - times[i], gap_cap)
        elif i > 0:
            span = min(times[i] - times[i - 1], gap_cap)
        else:
            span = timedelta(minutes=5)
        weighted += sample["bpm"] * span.total_seconds()
        total += span.total_seconds()
    time_weighted = round(weighted / total, 1) if total else None

    buckets: dict[datetime, list[dict[str, Any]]] = {}
    for when, sample in zip(times, samples):
        key = origin + bucket * ((when - origin) // bucket)
        buckets.setdefault(key, []).append(sample)
    series = []
    for key in sorted(buckets):
        group = buckets[key]
        bpms = [s["bpm"] for s in group]
        sources = [s["source"] for s in group]
        series.append(
            {
                "start": key.astimezone().isoformat(timespec="minutes"),
                "avg": round(sum(bpms) / len(bpms), 1),
                "min": min(bpms),
                "max": max(bpms),
                "source": max(set(sources), key=sources.count),
            }
        )
    return series, time_weighted


@tool
def get_heart_rate(
    start_datetime: str | None = None, end_datetime: str | None = None, bucket_minutes: int | None = None
) -> str:
    """Heart rate between two ISO datetimes (local time if no offset). Defaults to the last 24 hours. Range may be
    at most 30 days.

    Returns min/max, a time-weighted average, per-source averages (awake, rest, sleep, workout, session), and the
    series averaged into fixed time buckets in local time. bucket_minutes defaults to about 300 buckets over the
    range (at least 5 minutes)."""
    end = datetime.fromisoformat(end_datetime) if end_datetime else datetime.now()
    start = datetime.fromisoformat(start_datetime) if start_datetime else end - timedelta(days=1)
    start = start if start.tzinfo else start.astimezone()
    end = end if end.tzinfo else end.astimezone()
    if start >= end:
        raise ValueError("start_datetime must be before end_datetime")
    minutes = bucket_minutes or max(5, math.ceil((end - start).total_seconds() / 60 / 300))

    samples = oura.collection("heartrate", {"start_datetime": start.isoformat(), "end_datetime": end.isoformat()})
    samples.sort(key=lambda s: s["timestamp"])
    series, time_weighted = _bucket_heart_rate(samples, start, timedelta(minutes=minutes))

    by_source: dict[str, list[int]] = {}
    for sample in samples:
        by_source.setdefault(sample["source"], []).append(sample["bpm"])
    bpms = [s["bpm"] for s in samples]
    payload: dict[str, Any] = {
        "start": start.isoformat(timespec="minutes"),
        "end": end.isoformat(timespec="minutes"),
        "sample_count": len(bpms),
        "min_bpm": min(bpms, default=None),
        "max_bpm": max(bpms, default=None),
        "avg_bpm_time_weighted": time_weighted,
        "by_source": {
            source: {"avg": round(sum(values) / len(values), 1), "samples": len(values)}
            for source, values in sorted(by_source.items())
        },
        "bucket_minutes": minutes,
        "buckets": series,
    }
    if not samples:
        payload["note"] = "No heart rate samples in this range. The ring may not have been worn."
    return _json(payload)


@tool
def get_workouts(start_date: str | None = None, end_date: str | None = None) -> str:
    """Workouts: activity type, start/end time, calories, distance, intensity and source (manual, autodetected...)."""
    return _daily("workout", start_date, end_date)


@tool
def get_sessions(start_date: str | None = None, end_date: str | None = None, include_samples: bool = False) -> str:
    """Guided/unguided sessions (meditation, breathing, rest...) with start/end time, mood and type.

    include_samples adds heart rate, HRV and motion series."""
    return _daily("session", start_date, end_date, include_samples)


@tool
def get_stress(start_date: str | None = None, end_date: str | None = None) -> str:
    """Daily stress: seconds of high stress and high recovery, and a day summary (restored, normal, stressful)."""
    return _daily("daily_stress", start_date, end_date)


@tool
def get_resilience(start_date: str | None = None, end_date: str | None = None) -> str:
    """Daily resilience level (limited ... exceptional) and contributors (sleep recovery, daytime recovery, stress)."""
    return _daily("daily_resilience", start_date, end_date)


@tool
def get_spo2(start_date: str | None = None, end_date: str | None = None) -> str:
    """Nightly average blood oxygen (spo2_avg, %) and breathing disturbance index."""
    return _daily("daily_spo2", start_date, end_date)


@tool
def get_cardiovascular_age(start_date: str | None = None, end_date: str | None = None) -> str:
    """Estimated vascular (cardiovascular) age per day."""
    return _daily("daily_cardiovascular_age", start_date, end_date)


@tool
def get_vo2_max(start_date: str | None = None, end_date: str | None = None) -> str:
    """Estimated VO2 max per day (needs the walking test in the Oura app)."""
    return _daily("vO2_max", start_date, end_date)


@tool
def get_tags(start_date: str | None = None, end_date: str | None = None) -> str:
    """Tags the user logged in the Oura app (e.g. alcohol, caffeine, sick), with time and comment."""
    return _daily("enhanced_tag", start_date, end_date)


@tool
def get_bedtime_guidance(start_date: str | None = None, end_date: str | None = None) -> str:
    """Oura's recommended bedtime window and sleep-timing status per day."""
    return _daily("sleep_time", start_date, end_date)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(mcp.streamable_http_app(), host="0.0.0.0", port=8081)
