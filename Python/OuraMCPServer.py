"""MCP server exposing Oura Ring data tools."""

import json
import logging
import math
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any, Callable, Literal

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

# Empty-result notes say what is known (Oura returned nothing) and list possible reasons, without claiming one.
EMPTY_NOTES = {
    "vO2_max": "Oura returned no VO2 max estimates for this range. Oura only estimates VO2 max after the walking "
    "test in the Oura app.",
    "workout": "Oura returned no workout records for this range. Possible reasons: no workouts were recorded, "
    "or they were imported from another app such as Apple Health (Oura's API doesn't return this user's "
    "imported workouts). Check active_periods for sustained medium/high activity, which captures those workouts.",
    "session": "Oura returned no meditation, breathing or rest sessions for this range.",
    "enhanced_tag": "Oura returned no tags for this range. Possible reasons: none were logged, or they haven't synced.",
    "sleep_time": "Oura returned no bedtime guidance for this range. Oura doesn't produce it every day; try a wider "
    "range.",
    "daily_cardiovascular_age": "Oura returned no cardiovascular age estimates for this range.",
    "daily_resilience": "Oura returned no resilience levels for this range. Resilience is computed for completed "
    "days, so today never has one.",
}
DEFAULT_EMPTY_NOTE = (
    "Oura returned no data for this range. Possible reasons: the ring wasn't worn, or the data hasn't synced yet."
)

GUIDELINES = """
Oura Tools Guidelines:
- All data comes live from the user's Oura Ring via the Oura API v2. It is the single source of truth; do not guess values.
- Dates are YYYY-MM-DD in the user's current time zone, which the server takes from the ring's latest data, so
  "today" follows the user when they travel. Every timestamp carries the UTC offset the ring was in at that time;
  after travel, offsets differ between days, and a change of offset between nights is a sign of travel. Ranges are
  inclusive; if omitted, the range is the last 7 days ending today.
- Rows with "is_partial": true (or "activity_partial": true in get_daily_overview) are for today and still
  accumulating: steps, calories and stress are only the day so far, and zeros there mean "nothing yet", not a calm
  or inactive day. Oura's activity day runs 4am to 4am.
- In get_daily_overview, "night_status" says whether the night is done: "final" once Oura has scored it, "pending"
  while today's night is unscored (the user may still be asleep, or the ring hasn't synced). Sleep hours, HRV and
  lowest heart rate on a pending night cover only part of it: don't report them as the night's result.
- A night's sleep (and the readiness it feeds) is labeled with the day the user woke up. Resilience is computed for
  completed days only, so today has none yet.
- Heart rate while asleep is labeled source "rest"; there is no "sleep" source.
- Before calling a day inactive, check non_wear_hours in get_daily_overview: the ring may have been off. Days with
  "rest_mode": true were flagged by the user as illness or recovery; don't read them as a decline.
- Scores (sleep, readiness, activity) are 0-100. get_daily_overview reports durations in hours; the detail tools
  report them in seconds. Temperatures are deviations in degrees C from the user's baseline.
- get_daily_overview is the best starting point; drill into get_sleep, get_readiness, get_heart_rate etc. for detail.
- For questions over weeks or months (improving? this month vs last?) use get_trends: it computes averages, changes,
  slopes and weekly averages server-side, so don't pull and average dozens of overview rows yourself.
- An empty result comes with a "note" explaining why. Per-interval sample series (5-minute heart rate/HRV,
  30-second movement, etc.) are omitted by default; pass include_samples=True only when needed, since they are large.
"""


def _json(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


TZ_CACHE_SECONDS = 1800
_tz_cache: tuple[float, tzinfo] | None = None


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else None


def _user_tz() -> tzinfo:
    """The ring's current UTC offset, from the newest sleep or activity timestamp Oura has.

    The server's own clock can be in a different zone from the user (and the user travels), so "today" and
    timestamps follow the ring. Falls back to the server's zone if Oura has nothing recent."""
    global _tz_cache
    if _tz_cache and time.monotonic() - _tz_cache[0] < TZ_CACHE_SECONDS:
        return _tz_cache[1]
    today_utc = datetime.now(timezone.utc).date()
    params = {"start_date": (today_utc - timedelta(days=2)).isoformat(), "end_date": (today_utc + timedelta(days=1)).isoformat()}
    with ThreadPoolExecutor(max_workers=2) as pool:
        sleep = pool.submit(oura.collection, "sleep", params)
        activity = pool.submit(oura.collection, "daily_activity", params)
    stamps: list[datetime] = []
    for future, field in ((sleep, "bedtime_end"), (activity, "timestamp")):
        try:
            stamps += [t for item in future.result() if (t := _parse_time(item.get(field)))]
        except Exception:
            continue
    if not stamps:
        return datetime.now().astimezone().tzinfo  # type: ignore[return-value]
    tz = max(stamps).tzinfo
    assert tz is not None
    _tz_cache = (time.monotonic(), tz)
    return tz


def _today() -> date:
    return datetime.now(_user_tz()).date()


def _range(start_date: str | None, end_date: str | None, default_days: int = 7) -> tuple[date, date]:
    end = date.fromisoformat(end_date) if end_date else _today()
    start = date.fromisoformat(start_date) if start_date else end - timedelta(days=default_days - 1)
    if start > end:
        raise ValueError("start_date must be on or before end_date")
    return start, end


def _tidy(value: Any) -> Any:
    """Round floats to 2 places (Oura sends values like 6.160679817199707), recursing into dicts and lists."""
    if isinstance(value, float):
        return round(value, 2)
    if isinstance(value, dict):
        return {k: _tidy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_tidy(v) for v in value]
    return value


def _clean(item: dict[str, Any], include_samples: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in item.items():
        if key in DROP_FIELDS or (key in SAMPLE_FIELDS and not include_samples):
            continue
        if key == "low_battery_alert" and not value:
            continue
        if key == "spo2_percentage":
            out["spo2_avg"] = _tidy((value or {}).get("average"))
            continue
        out[key] = _tidy(value)
    return out


def _rows(path: str, items: list[dict[str, Any]], include_samples: bool = False) -> str:
    today = _today().isoformat() if path in ACCUMULATING else None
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
        last = date.fromisoformat(period["end_day"]) if period.get("end_day") else _today()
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


def _night_status(day: str, today: str, score: dict[str, Any], periods: list[dict[str, Any]]) -> str | None:
    """"final" once Oura has scored the night; today's unscored night is "pending" (still asleep, or not yet
    synced and processed: Oura stores an unfinished night as type "sleep" and only scores it once it is done).
    An unscored night on an earlier day is over, so it is final too."""
    if score.get("score") is not None:
        return "final"
    if day == today:
        return "pending"
    return "final" if periods else None


def _day_rows(start: date, end: date) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """One merged row per day from every daily source, fetched in parallel. Shared by the overview and trends."""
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

    today = _today().isoformat()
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
            "deep_sleep_hours": _hours(night.get("deep_sleep_duration")),
            "rem_sleep_hours": _hours(night.get("rem_sleep_duration")),
            "hrv_avg": night.get("average_hrv"),
            "lowest_hr": night.get("lowest_heart_rate"),
            "breath_rate": _tidy(night.get("average_breath")),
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
            "spo2_avg": _tidy((spo2.get("spo2_percentage") or {}).get("average")),
            "breathing_disturbance_index": spo2.get("breathing_disturbance_index"),
        }
        row["night_status"] = _night_status(day, today, score, sleep_periods.get(day, []))
        if day in rest_mode:
            row["rest_mode"] = True
        if day == today:
            row["activity_partial"] = True
        rows.append(row)
    return rows, errors


@tool
def get_daily_overview(start_date: str | None = None, end_date: str | None = None) -> str:
    """One row per day with the numbers people ask about most: sleep score and hours (total, deep, REM), HRV,
    lowest heart rate, breathing rate, readiness score, temperature deviation, activity score, steps, calories,
    non-wear time, stress, resilience, SpO2 and rest mode.

    night_status is "final" once Oura has scored the night and "pending" while today's night is unscored: its
    sleep numbers are then only part of the night. activity_partial marks today's still-accumulating activity.

    Best first call for questions like "how did I sleep this week" or "how am I doing". For longer-term
    questions ("is my HRV improving?", "this month vs last") use get_trends instead of pulling many rows."""
    rows, errors = _day_rows(*_range(start_date, end_date))
    payload: dict[str, Any] = {"rows": rows}
    if not rows:
        payload["note"] = DEFAULT_EMPTY_NOTE
    if errors:
        payload["errors"] = errors
    return _json(payload)


# Metrics get_trends can analyze, and which direction is better (None: neither is simply better).
TREND_METRICS: dict[str, str | None] = {
    "sleep_score": "higher",
    "sleep_hours": "higher",
    "deep_sleep_hours": "higher",
    "rem_sleep_hours": "higher",
    "hrv_avg": "higher",
    "lowest_hr": "lower",
    "breath_rate": None,
    "readiness_score": "higher",
    "temperature_deviation": None,
    "activity_score": "higher",
    "steps": "higher",
    "active_calories": "higher",
    "total_calories": None,
    "non_wear_hours": None,
    "stress_high_hours": "lower",
    "recovery_high_hours": "higher",
    "spo2_avg": "higher",
    "breathing_disturbance_index": "lower",
}
DEFAULT_TREND_METRICS = ["sleep_score", "sleep_hours", "hrv_avg", "lowest_hr", "readiness_score", "steps"]
# Still accumulating on today's partial row, so today is left out of their stats.
ACCUMULATING_METRICS = {
    "activity_score",
    "steps",
    "active_calories",
    "total_calories",
    "non_wear_hours",
    "stress_high_hours",
    "recovery_high_hours",
}
# Measured over the night, so incomplete while the night is pending.
NIGHT_METRICS = {
    "sleep_score",
    "sleep_hours",
    "deep_sleep_hours",
    "rem_sleep_hours",
    "hrv_avg",
    "lowest_hr",
    "breath_rate",
    "readiness_score",
    "temperature_deviation",
    "spo2_avg",
    "breathing_disturbance_index",
}
# Undercounted when the ring was off for a good part of the day.
WEAR_SENSITIVE_METRICS = {"activity_score", "steps", "active_calories", "total_calories"}
TrendMetric = Literal[tuple(TREND_METRICS)]  # type: ignore[valid-type]


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def _label(z: float | None, better: str | None) -> str | None:
    if z is None:
        return None
    # Conventional effect-size bands: 0.2 small, 0.5 medium, 0.8 large.
    if abs(z) < 0.2:
        return "about the same"
    size = "slightly" if abs(z) < 0.5 else "moderately" if abs(z) < 0.8 else "notably"
    direction = "higher" if z > 0 else "lower"
    verdict = "" if better is None else (" (better)" if direction == better else " (worse)")
    return f"{size} {direction}{verdict}"


MIN_RECENT_SHARE = 0.7  # of the recent window's days
MIN_BASELINE_DAYS = 7
ONE_DAY_SWING = 0.3  # in standard deviations: smaller swings across a band edge aren't worth flagging


def _effect(recent: list[float], baseline: list[float]) -> float | None:
    """Change of the recent mean from the baseline mean, in baseline standard deviations."""
    if not recent or len(baseline) < 3:
        return None
    spread = statistics.stdev(baseline)
    return (statistics.fmean(recent) - statistics.fmean(baseline)) / spread if spread else None


def _trend(
    points: list[tuple[date, float]], end: date, recent_start: date, better: str | None
) -> dict[str, Any]:
    result: dict[str, Any] = {"better": better, "days_with_data": len(points)}
    if not points:
        result["note"] = "No data for this metric in the range."
        return result
    recent = [v for d, v in points if d >= recent_start]
    baseline = [v for d, v in points if d < recent_start]
    recent_avg = statistics.fmean(recent) if recent else None
    baseline_avg = statistics.fmean(baseline) if baseline else None
    result["recent_avg"] = _round(recent_avg)
    result["baseline_avg"] = _round(baseline_avg)
    # Medians resist a single unusual day; if they disagree with the averages, one day is probably driving it.
    result["recent_median"] = _round(statistics.median(recent)) if recent else None
    result["baseline_median"] = _round(statistics.median(baseline)) if baseline else None
    result["recent_days"] = len(recent)
    result["baseline_days"] = len(baseline)

    z = _effect(recent, baseline)
    if recent_avg is not None and baseline_avg is not None and len(baseline) >= 3:
        change = recent_avg - baseline_avg
        result["change"] = _round(change)
        result["change_pct"] = _round(100 * change / baseline_avg) if baseline_avg else None
        result["baseline_sd"] = _round(statistics.stdev(baseline))
        result["change_in_sd"] = _round(z)
        result["assessment"] = _label(z, better)
        window = (end - recent_start).days + 1
        if len(recent) < max(3, math.ceil(MIN_RECENT_SHARE * window)) or len(baseline) < MIN_BASELINE_DAYS:
            result["low_confidence"] = (
                f"Only {len(recent)} recent and {len(baseline)} baseline days have data; treat the assessment as "
                "tentative."
            )
        # Leave-one-out: find the single day whose removal moves the result most.
        if z is not None:
            swings = []
            for i, (day, value) in enumerate(points):
                rest = points[:i] + points[i + 1 :]
                z_without = _effect(
                    [v for d, v in rest if d >= recent_start], [v for d, v in rest if d < recent_start]
                )
                if z_without is not None:
                    swings.append((abs(z - z_without), day, value, z_without))
            if swings:
                swing, day, value, z_without = max(swings)
                if swing >= ONE_DAY_SWING and _label(z_without, better) != result["assessment"]:
                    result["driven_by_one_day"] = {
                        "day": day.isoformat(),
                        "value": _round(value),
                        "change_in_sd_without_it": _round(z_without),
                        "assessment_without_it": _label(z_without, better),
                    }
    else:
        result["note"] = "Not enough baseline days to compare."

    # Least-squares slope over every day in the range, per week.
    if len(points) >= 3 and (points[-1][0] - points[0][0]).days >= 7:
        xs = [(d - points[0][0]).days for d, _ in points]
        ys = [v for _, v in points]
        x_mean, y_mean = statistics.fmean(xs), statistics.fmean(ys)
        denominator = sum((x - x_mean) ** 2 for x in xs)
        slope = sum((x - x_mean) * (y - y_mean) for x, y in zip(xs, ys)) / denominator
        result["slope_per_week"] = _round(slope * 7)

    weekly: dict[date, list[float]] = {}
    for d, v in points:
        week_end = end - timedelta(days=7 * ((end - d).days // 7))
        weekly.setdefault(week_end, []).append(v)
    result["weekly"] = [
        {"week_end": week_end.isoformat(), "avg": _round(statistics.fmean(values)), "days": len(values)}
        for week_end, values in sorted(weekly.items())
    ]
    low = min(points, key=lambda p: p[1])
    high = max(points, key=lambda p: p[1])
    result["min"] = {"day": low[0].isoformat(), "value": low[1]}
    result["max"] = {"day": high[0].isoformat(), "value": high[1]}
    return result


@tool
def get_trends(
    metrics: list[TrendMetric] | None = None,
    weeks: int = 8,
    recent_days: int = 7,
    end_date: str | None = None,
    low_wear_hours: float = 4,
) -> str:
    """Trends for daily metrics over the last `weeks` weeks (2-52) ending end_date (default today), computed here
    so you don't have to pull and average many rows. Use for "is my HRV improving?", "how was this month vs last?".

    For each metric: recent_avg/median (the last `recent_days` days) vs baseline_avg/median (the rest of the
    range) with the number of days behind each, change,
    change_pct, change_in_sd (the change in units of the baseline's day-to-day standard deviation: under 0.2 is
    noise, 0.2/0.5/0.8 are slight/moderate/notable shifts), an assessment, slope_per_week across the whole range, weekly averages
    (weeks end on end_date) and the min/max days. `better` says whether higher or lower is better.
    "driven_by_one_day" appears when removing a single day would change the assessment, and "low_confidence" when
    under 70% of the recent window or fewer than 7 baseline days have data; mention these caveats when reporting the result.

    metrics defaults to sleep_score, sleep_hours, hrv_avg, lowest_hr, readiness_score and steps. Rest-mode days
    are excluded, today is excluded for metrics that are still accumulating, a night Oura hasn't scored yet is
    excluded from sleep and readiness metrics, and steps/calories/activity score
    are excluded on days the ring was off for low_wear_hours or more (steps undercount noticeably past ~4 hours);
    "excluded" lists them."""
    if not 2 <= weeks <= 52:
        raise ValueError("weeks must be between 2 and 52")
    if not 1 <= recent_days <= weeks * 7 // 2:
        raise ValueError("recent_days must be between 1 and half the range")
    unknown = set(metrics or []) - set(TREND_METRICS)
    if unknown:
        raise ValueError(f"Unknown metrics {sorted(unknown)}; choose from {sorted(TREND_METRICS)}")

    end = date.fromisoformat(end_date) if end_date else _today()
    start = end - timedelta(days=weeks * 7 - 1)
    recent_start = end - timedelta(days=recent_days - 1)
    rows, errors = _day_rows(start, end)

    rest_mode_days = [r["day"] for r in rows if r.get("rest_mode")]
    low_wear_days = [r["day"] for r in rows if (r.get("non_wear_hours") or 0) >= low_wear_hours]
    partial_day = next((r["day"] for r in rows if r.get("activity_partial")), None)
    pending_night = next((r["day"] for r in rows if r.get("night_status") == "pending"), None)

    trends = {}
    for metric in metrics or DEFAULT_TREND_METRICS:
        points = []
        for row in rows:
            value = row.get(metric)
            if value is None or row.get("rest_mode"):
                continue
            if row.get("activity_partial") and metric in ACCUMULATING_METRICS:
                continue
            if row.get("night_status") == "pending" and metric in NIGHT_METRICS:
                continue
            if metric in WEAR_SENSITIVE_METRICS and row["day"] in low_wear_days:
                continue
            points.append((date.fromisoformat(row["day"]), float(value)))
        trends[metric] = _trend(points, end, recent_start, TREND_METRICS[metric])

    payload: dict[str, Any] = {
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "recent": {"start": recent_start.isoformat(), "end": end.isoformat()},
        "baseline": {"start": start.isoformat(), "end": (recent_start - timedelta(days=1)).isoformat()},
        "excluded": {
            "rest_mode_days": rest_mode_days,
            "low_wear_days_for_activity": low_wear_days,
            "partial_day_for_accumulating_metrics": partial_day,
            "pending_night_for_sleep_metrics": pending_night,
        },
        "metrics": trends,
    }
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


# Oura allows up to 30 days per heartrate request but pages through it slowly, so fetch 3-day chunks in parallel.
HEART_RATE_CHUNK = timedelta(days=3)


def _heart_rate_samples(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """All heart-rate samples between two aware datetimes, oldest first."""
    chunks = []
    chunk_start = start
    while chunk_start < end:
        chunk_end = min(chunk_start + HEART_RATE_CHUNK, end)
        chunks.append({"start_datetime": chunk_start.isoformat(), "end_datetime": chunk_end.isoformat()})
        chunk_start = chunk_end
    with ThreadPoolExecutor(max_workers=min(8, len(chunks) or 1)) as pool:
        pages = list(pool.map(lambda params: oura.collection("heartrate", params), chunks))
    samples = [sample for page in pages for sample in page]
    samples.sort(key=lambda s: s["timestamp"])
    return samples


def _bucket_heart_rate(
    samples: list[dict[str, Any]], origin: datetime, bucket: timedelta, tz: tzinfo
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
                "start": key.astimezone(tz).isoformat(timespec="minutes"),
                "avg": round(sum(bpms) / len(bpms), 1),
                "min": min(bpms),
                "max": max(bpms),
                "source": max(set(sources), key=sources.count),
            }
        )
    return series, time_weighted


@tool
def get_heart_rate(
    start_datetime: str | None = None, end_datetime: str | None = None, max_points: int = 96
) -> str:
    """Heart rate between two ISO datetimes (the user's current time zone if no offset). Defaults to the last
    24 hours.

    Returns min/max, a time-weighted average, per-source averages, and the series averaged into at most max_points
    fixed time buckets in the user's current time zone (bucket width = range / max_points, at least 5 minutes; 96 gives 15-minute
    buckets over a day). Sources are awake, rest, workout and session: heart rate while asleep is labeled "rest",
    so for sleeping heart rate use a range covering the night (bedtime_start to bedtime_end from get_sleep), or
    get_sleep's average/lowest heart rate."""
    tz = _user_tz()
    end = datetime.fromisoformat(end_datetime) if end_datetime else datetime.now(tz)
    start = datetime.fromisoformat(start_datetime) if start_datetime else end - timedelta(days=1)
    start = start if start.tzinfo else start.replace(tzinfo=tz)
    end = end if end.tzinfo else end.replace(tzinfo=tz)
    if start >= end:
        raise ValueError("start_datetime must be before end_datetime")
    if max_points < 1:
        raise ValueError("max_points must be at least 1")
    minutes = max(5, math.ceil((end - start).total_seconds() / 60 / max_points))

    samples = _heart_rate_samples(start, end)
    series, time_weighted = _bucket_heart_rate(samples, start, timedelta(minutes=minutes), tz)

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


# Oura's 5-minute activity classes: 0 non-wear, 1 rest, 2 inactive, 3 low, 4 medium, 5 high.
ACTIVE_CLASSES = {"4", "5"}
MIN_ACTIVE_SLOTS = 4  # 20 minutes: shorter bursts are mostly walks
SLOT = timedelta(minutes=5)


def _active_periods(activity_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sustained medium/high activity from each day's 5-minute activity classes.

    A single quieter 5-minute slot doesn't end a period (a pause between sets); two do."""
    periods = []
    for row in activity_rows:
        classes = row.get("class_5_min") or ""
        if not classes or not row.get("timestamp"):
            continue
        # Oura's activity day starts at 4am local, with the ring's offset that day; periods keep that offset, as
        # sleep and workout records do, instead of being converted to the server's zone.
        day_start = datetime.fromisoformat(row["timestamp"])
        met = row.get("met") or {}
        met_items = met.get("items") or []
        met_start = datetime.fromisoformat(met["timestamp"]) if met.get("timestamp") else day_start
        met_interval = timedelta(seconds=met.get("interval") or 60)

        i = 0
        while i < len(classes):
            if classes[i] not in ACTIVE_CLASSES:
                i += 1
                continue
            first = last = i
            j = i + 1
            while j < len(classes) and j - last <= 2:
                if classes[j] in ACTIVE_CLASSES:
                    last = j
                j += 1
            if last - first + 1 >= MIN_ACTIVE_SLOTS:
                start = day_start + SLOT * first
                end = day_start + SLOT * (last + 1)
                mets = [m for k, m in enumerate(met_items) if start <= met_start + met_interval * k < end]
                span = classes[first : last + 1]
                periods.append(
                    {
                        "day": row["day"],
                        "start": start.isoformat(timespec="minutes"),
                        "end": end.isoformat(timespec="minutes"),
                        "minutes": (last - first + 1) * 5,
                        "high_minutes": span.count("5") * 5,
                        "medium_minutes": span.count("4") * 5,
                        "avg_met": round(statistics.fmean(mets), 1) if mets else None,
                    }
                )
            i = last + 1
    return periods


@tool
def get_workouts(start_date: str | None = None, end_date: str | None = None) -> str:
    """Workouts in two parts:

    rows: Oura's workout records (activity type, start/end time, calories, distance, intensity, source). Oura's API
    does not return workouts this user imports from Apple Health, so rows are usually empty.

    active_periods: every stretch of 20+ minutes of sustained medium or high activity from Oura's 5-minute activity
    record (start, end, minutes, high/medium minutes, average MET). This is where this user's workouts show up.
    The activity type is unknown, so describe them as active periods or likely workouts, not as a named sport. One
    period can contain more than one back-to-back workout. The ring often records no heart rate during exercise."""
    start, end = _range(start_date, end_date)
    with ThreadPoolExecutor(max_workers=2) as pool:
        workouts = pool.submit(oura.by_day, "workout", start, end)
        activity = pool.submit(oura.by_day, "daily_activity", start, end)
    payload = json.loads(_rows("workout", workouts.result()))
    payload["active_periods"] = _active_periods(activity.result())
    return _json(payload)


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
