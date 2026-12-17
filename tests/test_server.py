"""MCP tools, the /callback route and the secret endpoint path in OuraMCPServer."""

import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

import OuraMCPServer as server

SECRET = os.environ["MCP_PATH_SECRET"]
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def rows(payload: str) -> list:
    return json.loads(payload)["rows"]


@pytest.fixture(autouse=True)
def use_fake_oura(authorized, monkeypatch):
    """Point the server's module-level client at the fake API so nothing touches real tokens."""
    monkeypatch.setattr(server, "oura", authorized)
    monkeypatch.setattr(server, "_tz_cache", None)


@pytest.fixture(scope="module")
def http():
    # The streamable HTTP session manager can only start once per FastMCP instance, so share one app.
    with TestClient(server.mcp.streamable_http_app()) as client:
        yield client


# ---- Date ranges and trimming ---------------------------------------------------


def test_range_defaults_to_the_last_seven_days_inclusive():
    start, end = server._range(None, None)
    assert end == date.today()
    assert (end - start).days == 6


def test_range_rejects_reversed_and_malformed_dates():
    with pytest.raises(ValueError, match="on or before"):
        server._range("2026-12-05", "2026-12-01")
    with pytest.raises(ValueError):
        server._range("12/01/2026", None)


def test_sample_series_are_dropped_unless_requested(fake):
    night = {
        "day": date.today().isoformat(),
        "average_hrv": 50,
        "heart_rate": {"items": [60] * 100},
        "sleep_phase_30_sec": "1" * 900,
        "app_sleep_phase_5_min": "4" * 90,
    }
    fake.data["sleep"] = [night]
    assert rows(server.get_sleep()) == [{"day": night["day"], "average_hrv": 50}]
    assert rows(server.get_sleep(include_samples=True)) == [night]


# ---- Output shape and pruning --------------------------------------------------


def test_tools_return_one_compact_json_text_block(fake):
    import asyncio

    fake.data["daily_stress"] = [{"day": "2026-12-01", "stress_high": 1}, {"day": "2026-12-02", "stress_high": 2}]
    result = asyncio.run(server.mcp.call_tool("get_stress", {"start_date": "2026-12-01", "end_date": "2026-12-02"}))
    content = result[0] if isinstance(result, tuple) else result
    assert len(content) == 1, "one block, not one per row"
    assert not isinstance(result, tuple) or result[1] is None, "no duplicate structured copy"
    assert "\n" not in content[0].text and ": " not in content[0].text


def test_sleep_drops_readiness_snapshot_and_bookkeeping(fake):
    fake.data["sleep"] = [
        {
            "day": "2026-12-10",
            "id": "uuid",
            "ring_id": None,
            "period": 0,
            "readiness": {"score": 76, "contributors": {"previous_night": 79}},
            "readiness_score_delta": 1,
            "sleep_score_delta": 0,
            "sleep_algorithm_version": "v2",
            "sleep_analysis_reason": "foreground_sleep_analysis",
            "low_battery_alert": False,
            "total_sleep_duration": 28000,
        }
    ]
    assert rows(server.get_sleep("2026-12-10", "2026-12-10")) == [{"day": "2026-12-10", "total_sleep_duration": 28000}]


def test_low_battery_alert_is_kept_when_true(fake):
    fake.data["sleep"] = [{"day": "2026-12-10", "low_battery_alert": True}]
    assert rows(server.get_sleep("2026-12-10", "2026-12-10"))[0]["low_battery_alert"] is True


def test_daily_timestamp_is_dropped_and_spo2_flattened(fake):
    fake.data["daily_spo2"] = [
        {"day": "2026-12-10", "timestamp": "2026-12-10T00:00:00.000Z", "spo2_percentage": {"average": 96.5}}
    ]
    assert rows(server.get_spo2("2026-12-10", "2026-12-10")) == [{"day": "2026-12-10", "spo2_avg": 96.5}]


def test_personal_info_omits_email_and_id(fake):
    info = json.loads(server.get_personal_info())
    assert "email" not in info and "id" not in info
    assert info["age"] == 30


def test_todays_accumulating_rows_are_marked_partial(fake):
    today, yesterday = date.today(), date.today() - timedelta(days=1)
    fake.data["daily_stress"] = [{"day": yesterday.isoformat()}, {"day": today.isoformat()}]
    fake.data["daily_readiness"] = [{"day": today.isoformat(), "score": 80}]
    stress = rows(server.get_stress(yesterday.isoformat(), today.isoformat()))
    assert [r.get("is_partial") for r in stress] == [None, True]
    assert "is_partial" not in rows(server.get_readiness())[0], "readiness is final once you wake up"


@pytest.mark.parametrize(
    "tool, phrase",
    [
        ("get_vo2_max", "walking test"),
        ("get_tags", "none were logged, or they haven't synced"),
        ("get_workouts", "Apple Health"),
        ("get_bedtime_guidance", "doesn't produce it every day"),
        ("get_spo2", "wasn't worn"),
    ],
)
def test_empty_results_explain_why(fake, tool, phrase):
    fake.data.update({p: [] for p in ("vO2_max", "enhanced_tag", "workout", "sleep_time", "daily_spo2", "daily_activity")})
    result = json.loads(getattr(server, tool)())
    assert result["rows"] == []
    assert result["note"].startswith("Oura returned no "), "say what was observed before suggesting causes"
    assert phrase in result["note"]


def test_floats_are_rounded_everywhere(fake):
    fake.data["daily_cardiovascular_age"] = [
        {"day": "2026-12-10", "pulse_wave_velocity": 6.160679817199707, "nested": {"x": [1.23456]}}
    ]
    [row] = rows(server.get_cardiovascular_age("2026-12-10", "2026-12-10"))
    assert row == {"day": "2026-12-10", "pulse_wave_velocity": 6.16, "nested": {"x": [1.23]}}


def test_guidelines_cover_sleep_heart_rate_and_resilience():
    text = server.get_tool_guidelines()
    assert 'labeled source "rest"' in text
    assert "today has none yet" in text


# ---- Daily overview -------------------------------------------------------------


def overview_sources(fake, day):
    fake.data.update(
        {
            "daily_sleep": [{"day": day, "score": 80}],
            "sleep": [
                {"day": day, "type": "late_nap", "total_sleep_duration": 1800, "average_hrv": 20},
                {
                    "day": day,
                    "type": "long_sleep",
                    "total_sleep_duration": 27000,
                    "average_hrv": 48,
                    "lowest_heart_rate": 52,
                    "average_breath": 14.5,
                },
            ],
            "daily_readiness": [{"day": day, "score": 75, "temperature_deviation": -0.1}],
            "daily_activity": [{"day": day, "score": 90, "steps": 8000, "non_wear_time": 16920}],
            "daily_stress": [{"day": day, "stress_high": 1800, "recovery_high": 3600, "day_summary": "normal"}],
            "daily_resilience": [{"day": day, "level": "solid"}],
            "daily_spo2": [{"day": day, "spo2_percentage": {"average": 97.0}}],
            "rest_mode_period": [],
        }
    )


def test_daily_overview_merges_sources_by_day(fake):
    day = (date.today() - timedelta(days=1)).isoformat()
    overview_sources(fake, day)
    [row] = rows(server.get_daily_overview())
    assert row == {
        "day": day,
        "sleep_score": 80,
        "sleep_hours": 7.5,
        "deep_sleep_hours": None,
        "rem_sleep_hours": None,
        "hrv_avg": 48,
        "lowest_hr": 52,
        "breath_rate": 14.5,
        "readiness_score": 75,
        "temperature_deviation": -0.1,
        "activity_score": 90,
        "steps": 8000,
        "active_calories": None,
        "total_calories": None,
        "non_wear_hours": 4.7,
        "stress_high_hours": 0.5,
        "recovery_high_hours": 1.0,
        "stress_summary": "normal",
        "resilience_level": "solid",
        "spo2_avg": 97.0,
        "breathing_disturbance_index": None,
        "night_status": "final",
    }


def test_daily_overview_marks_today_partial_and_rest_mode_days(fake):
    today = date.today()
    overview_sources(fake, today.isoformat())
    fake.data["rest_mode_period"] = [{"start_day": (today - timedelta(days=40)).isoformat(), "end_day": None}]
    [row] = rows(server.get_daily_overview())
    assert row["activity_partial"] is True and "is_partial" not in row
    assert row["night_status"] == "final", "today's night is done once Oura has scored it"
    assert row["rest_mode"] is True


def test_an_unscored_night_today_is_pending_not_final(fake):
    today, yesterday = date.today(), date.today() - timedelta(days=1)
    fake.data.update(
        {
            "daily_sleep": [{"day": yesterday.isoformat(), "score": 80}],
            # Mid-night: Oura has synced a 2-hour "sleep" period and nothing is scored yet.
            "sleep": [
                {"day": yesterday.isoformat(), "type": "long_sleep", "total_sleep_duration": 27000},
                {"day": today.isoformat(), "type": "sleep", "total_sleep_duration": 7200, "average_hrv": 69},
            ],
            "daily_readiness": [],
            "daily_activity": [{"day": today.isoformat(), "steps": 40}],
            "daily_stress": [],
            "daily_resilience": [],
            "daily_spo2": [],
            "rest_mode_period": [],
        }
    )
    past, now = rows(server.get_daily_overview())
    assert past["night_status"] == "final"
    assert (now["night_status"], now["sleep_hours"], now["sleep_score"]) == ("pending", 2.0, None)
    assert now["activity_partial"] is True


def test_night_status_for_past_days_without_a_score(fake):
    assert server._night_status("2026-12-10", "2026-12-17", {}, [{"type": "long_sleep"}]) == "final"
    assert server._night_status("2026-12-10", "2026-12-17", {}, []) is None
    assert server._night_status("2026-12-17", "2026-12-17", {}, []) == "pending", "nothing synced yet"
    assert server._night_status("2026-12-17", "2026-12-17", {"score": 70}, []) == "final"


def test_rest_mode_days_cover_only_the_period(fake):
    fake.data["rest_mode_period"] = [{"start_day": "2026-12-02", "end_day": "2026-12-03"}]
    assert server._rest_mode_days(date(2026, 12, 1), date(2026, 12, 5)) == {"2026-12-02", "2026-12-03"}


def test_daily_overview_reports_failing_sources_alongside_data(fake):
    today = date.today().isoformat()
    overview_sources(fake, today)
    fake.scope_denied.add("daily_resilience")
    result = json.loads(server.get_daily_overview())
    assert result["rows"][0]["sleep_score"] == 80
    assert "scope" in result["errors"]["resilience"]


def test_daily_overview_raises_when_every_source_fails(fake):
    fake.valid_access.clear()
    fake.valid_refresh.clear()  # refreshing fails too, as if the login were revoked
    with pytest.raises(RuntimeError):
        server.get_daily_overview()


# ---- Heart rate -----------------------------------------------------------------


def hr_samples(start, pattern):
    """pattern: (count, seconds_between, bpm, source) runs, back to back."""
    out, t = [], start
    for count, gap, bpm, source in pattern:
        for _ in range(count):
            out.append({"timestamp": t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"), "bpm": bpm, "source": source, "producer_timestamp": 1})
            t += timedelta(seconds=gap)
    return out


def test_heart_rate_average_is_time_weighted_not_per_sample(fake):
    start = datetime(2026, 12, 10, 0, 0).astimezone()
    # One hour resting at 60 bpm (every 5 min), then 10 minutes awake at 100 bpm (every 10 s).
    fake.data["heartrate"] = hr_samples(start, [(12, 300, 60, "rest"), (60, 10, 100, "awake")])
    result = json.loads(server.get_heart_rate(start.isoformat(), (start + timedelta(hours=2)).isoformat()))
    assert result["sample_count"] == 72
    # A per-sample mean would be ~94.4; weighting by time gives ~65.7.
    assert 64 < result["avg_bpm_time_weighted"] < 67
    assert result["by_source"] == {"awake": {"avg": 100.0, "samples": 60}, "rest": {"avg": 60.0, "samples": 12}}


def test_heart_rate_buckets_are_fixed_time_windows_in_local_time(fake):
    start = datetime(2026, 12, 10, 0, 0).astimezone()
    fake.data["heartrate"] = hr_samples(start, [(12, 300, 60, "rest"), (60, 10, 100, "awake")])
    result = json.loads(
        server.get_heart_rate(start.isoformat(), (start + timedelta(hours=2)).isoformat(), max_points=4)
    )
    buckets = result["buckets"]
    assert [b["start"] for b in buckets] == [(start + timedelta(minutes=m)).isoformat(timespec="minutes") for m in (0, 30, 60)]
    assert not any(b["start"].endswith("Z") for b in buckets)
    assert buckets[0] == {"start": buckets[0]["start"], "avg": 60.0, "min": 60, "max": 60, "source": "rest"}
    assert buckets[-1]["source"] == "awake"
    assert "producer_timestamp" not in json.dumps(result)


def test_heart_rate_max_points_sets_the_bucket_width(fake):
    fake.data["heartrate"] = []
    day = json.loads(server.get_heart_rate("2026-12-10T00:00:00", "2026-12-11T00:00:00"))
    six_hours = json.loads(server.get_heart_rate("2026-12-10T00:00:00", "2026-12-10T06:00:00", max_points=20))
    week = json.loads(server.get_heart_rate("2026-12-04T00:00:00", "2026-12-11T00:00:00", max_points=24))
    short = json.loads(server.get_heart_rate("2026-12-10T00:00:00", "2026-12-10T01:00:00", max_points=500))
    assert day["bucket_minutes"] == 15  # default 96 points over a day
    assert six_hours["bucket_minutes"] == 18
    assert week["bucket_minutes"] == 420
    assert short["bucket_minutes"] == 5, "never finer than Oura's 5-minute resting cadence"
    assert "not have been worn" in day["note"]
    with pytest.raises(ValueError):
        server.get_heart_rate(max_points=0)


def test_heart_rate_never_returns_more_than_max_points(fake):
    start = datetime(2026, 12, 10, 0, 0).astimezone()
    fake.data["heartrate"] = hr_samples(start, [(288, 300, 60, "rest")])  # a full day at 5-minute spacing
    result = json.loads(server.get_heart_rate(start.isoformat(), (start + timedelta(days=1)).isoformat(), max_points=24))
    assert len(result["buckets"]) == 24


def test_heart_rate_rejects_reversed_range():
    with pytest.raises(ValueError):
        server.get_heart_rate("2026-12-11T00:00:00", "2026-12-10T00:00:00")


def test_heart_rate_sends_timezone_aware_datetimes(fake):
    fake.data["heartrate"] = []
    server.get_heart_rate("2026-12-10T08:00:00", "2026-12-10T09:00:00")
    params = fake.api_requests[-1].url.params
    start, end = (datetime.fromisoformat(params[k]) for k in ("start_datetime", "end_datetime"))
    assert start.tzinfo is not None
    assert end - start == timedelta(hours=1)


def test_every_registered_tool_has_a_description():
    import asyncio

    tools = asyncio.run(server.mcp.list_tools())
    assert len(tools) == 18
    assert all(t.description for t in tools)


# ---- HTTP surface ----------------------------------------------------------------


def test_mcp_endpoint_only_answers_at_the_secret_path(http):
    assert http.post(f"/{SECRET}/mcp", json=INIT, headers=MCP_HEADERS).status_code == 200
    assert http.post("/mcp", json=INIT, headers=MCP_HEADERS).status_code == 404
    assert http.post("/wrong-secret/mcp", json=INIT, headers=MCP_HEADERS).status_code == 404
    assert http.get("/").status_code == 404


def test_callback_rejects_a_login_not_started_on_the_server(http, fake):
    response = http.get("/callback?code=good-code&state=forged")
    assert response.status_code == 400
    assert fake.token_requests == []


def test_callback_completes_a_login_started_on_the_server(http, authorized, fake):
    state = parse_qs(urlparse(authorized.begin_authorization()).query)["state"][0]
    response = http.get(f"/callback?code=good-code&state={state}")
    assert response.status_code == 200
    assert "authorized" in response.text
    assert fake.token_requests[-1]["grant_type"] == "authorization_code"


@pytest.mark.parametrize("secret", ["", "too-short"])
def test_server_refuses_to_start_without_a_strong_secret(secret, tmp_path):
    env = {**os.environ, "MCP_PATH_SECRET": secret, "mcp_path_secret": secret}
    python_dir = Path(server.__file__).parent
    result = subprocess.run(
        [sys.executable, "-c", "import OuraMCPServer"], cwd=python_dir, env=env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "mcp_path_secret" in result.stderr


# ---- Trends -----------------------------------------------------------------------


def trend_data(fake, end, values, **extra):
    """One row per day ending at `end`, oldest first. values: {metric_source_field: [..]}."""
    days = [(end - timedelta(days=len(values["score"]) - 1 - i)).isoformat() for i in range(len(values["score"]))]
    fake.data.update(
        {
            "daily_sleep": [{"day": d, "score": v} for d, v in zip(days, values["score"])],
            "sleep": [
                {"day": d, "type": "long_sleep", "total_sleep_duration": 7 * 3600, "average_hrv": h, "lowest_heart_rate": 55}
                for d, h in zip(days, values.get("hrv", [50] * len(days)))
            ],
            "daily_readiness": [{"day": d, "score": 80} for d in days],
            "daily_activity": [
                {"day": d, "steps": st, "non_wear_time": nw}
                for d, st, nw in zip(days, values.get("steps", [5000] * len(days)), values.get("non_wear", [0] * len(days)))
            ],
            "daily_stress": [],
            "daily_resilience": [],
            "daily_spo2": [],
            "rest_mode_period": extra.get("rest_mode", []),
        }
    )
    return days


def trends(**kwargs):
    return json.loads(server.get_trends(**kwargs))


def test_trends_compare_recent_days_with_the_baseline(fake):
    end = date.today() - timedelta(days=1)
    # Two baseline weeks alternating 70/80 (mean 75, sd ~5.2), then a recent week at 85.
    trend_data(fake, end, {"score": [70, 80] * 7 + [85] * 7})
    result = trends(metrics=["sleep_score"], weeks=3, end_date=end.isoformat())
    m = result["metrics"]["sleep_score"]
    assert (m["recent_avg"], m["baseline_avg"], m["change"]) == (85, 75, 10)
    assert m["change_pct"] == 13.33
    assert m["change_in_sd"] == 1.93
    assert m["assessment"] == "notably higher (better)"
    assert m["better"] == "higher"
    assert [w["avg"] for w in m["weekly"]] == [74.29, 75.71, 85]  # 7-day weeks split the 70/80 pattern 4:3
    assert m["weekly"][-1]["week_end"] == end.isoformat()
    assert m["min"] == {"day": (end - timedelta(days=20)).isoformat(), "value": 70}
    assert result["recent"] == {"start": (end - timedelta(days=6)).isoformat(), "end": end.isoformat()}


def test_trend_slope_is_per_week(fake):
    end = date.today() - timedelta(days=1)
    trend_data(fake, end, {"score": list(range(60, 81))})  # +1 a day
    assert trends(metrics=["sleep_score"], weeks=3, end_date=end.isoformat())["metrics"]["sleep_score"]["slope_per_week"] == 7


def test_lower_is_better_metrics_say_so(fake):
    end = date.today() - timedelta(days=1)
    trend_data(fake, end, {"score": [80] * 21, "hrv": [40, 50] * 7 + [70] * 7})
    hrv = trends(metrics=["hrv_avg"], weeks=3, end_date=end.isoformat())["metrics"]["hrv_avg"]
    assert hrv["assessment"].endswith("(better)")
    assert server._label(1.2, "lower") == "notably higher (worse)"
    assert server._label(-0.3, None) == "slightly lower"
    assert server._label(0.1, "higher") == "about the same"


def test_trends_exclude_rest_mode_low_wear_and_todays_partial_steps(fake):
    end = date.today()
    non_wear = [0] * 21
    non_wear[-3] = 5 * 3600  # ring off 5 hours two days ago
    steps = [5000] * 20 + [300]  # today, so far
    days = trend_data(
        fake,
        end,
        {"score": [80] * 21, "steps": steps, "non_wear": non_wear},
        rest_mode=[{"start_day": (end - timedelta(days=10)).isoformat(), "end_day": (end - timedelta(days=9)).isoformat()}],
    )
    result = trends(metrics=["steps", "sleep_score"], weeks=3)
    assert result["excluded"] == {
        "rest_mode_days": [days[-11], days[-10]],
        "low_wear_days_for_activity": [days[-3]],
        "partial_day_for_accumulating_metrics": days[-1],
        "pending_night_for_sleep_metrics": None,
    }
    assert result["metrics"]["steps"]["days_with_data"] == 21 - 2 - 1 - 1
    assert result["metrics"]["steps"]["recent_avg"] == 5000, "today's 300 steps must not drag the average down"
    assert result["metrics"]["sleep_score"]["days_with_data"] == 21 - 2, "sleep is final today; only rest mode is out"
    looser = trends(metrics=["steps"], weeks=3, low_wear_hours=6)
    assert looser["excluded"]["low_wear_days_for_activity"] == []


def test_trends_leave_out_a_pending_night_from_sleep_metrics(fake):
    end = date.today()
    days = trend_data(fake, end, {"score": [80] * 20 + [None], "hrv": [50] * 20 + [10]})
    # Today's night is still in progress: a short partial period, no score.
    fake.data["daily_sleep"] = [r for r in fake.data["daily_sleep"] if r["day"] != days[-1]]
    result = trends(metrics=["hrv_avg", "steps"], weeks=3)
    assert result["excluded"]["pending_night_for_sleep_metrics"] == days[-1]
    hrv = result["metrics"]["hrv_avg"]
    assert hrv["days_with_data"] == 20 and hrv["recent_avg"] == 50, "the partial night's 10 ms must not count"
    assert "driven_by_one_day" not in hrv


def test_trends_default_metrics_and_validation(fake):
    end = date.today() - timedelta(days=1)
    trend_data(fake, end, {"score": [80] * 14})
    assert list(trends(weeks=2, end_date=end.isoformat())["metrics"]) == server.DEFAULT_TREND_METRICS
    with pytest.raises(ValueError, match="weeks"):
        server.get_trends(weeks=1)
    with pytest.raises(ValueError, match="recent_days"):
        server.get_trends(weeks=2, recent_days=8)
    with pytest.raises(ValueError, match="Unknown metrics"):
        server.get_trends(metrics=["vibes"])


def test_trends_with_missing_data_say_so(fake):
    end = date.today() - timedelta(days=1)
    trend_data(fake, end, {"score": [80] * 14})
    result = trends(metrics=["spo2_avg", "sleep_score"], weeks=2, recent_days=3, end_date=end.isoformat())
    assert result["metrics"]["spo2_avg"]["days_with_data"] == 0
    assert "No data" in result["metrics"]["spo2_avg"]["note"]
    flat = result["metrics"]["sleep_score"]
    assert flat["change"] == 0 and flat["change_in_sd"] is None and flat["assessment"] is None


def test_trends_report_medians_and_day_counts(fake):
    end = date.today() - timedelta(days=1)
    trend_data(fake, end, {"score": [70, 80] * 7 + [85] * 7})
    m = trends(metrics=["sleep_score"], weeks=3, end_date=end.isoformat())["metrics"]["sleep_score"]
    assert (m["recent_median"], m["baseline_median"]) == (85, 75)
    assert (m["recent_days"], m["baseline_days"]) == (7, 14)
    assert "low_confidence" not in m and "driven_by_one_day" not in m


def test_trends_flag_a_single_day_that_drives_the_assessment(fake):
    end = date.today() - timedelta(days=1)
    # A steady baseline, then a recent week that is normal except for one terrible night.
    hrv = [48, 52] * 7 + [50, 50, 50, 20, 50, 50, 50]
    days = trend_data(fake, end, {"score": [80] * 21, "hrv": hrv})
    m = trends(metrics=["hrv_avg"], weeks=3, end_date=end.isoformat())["metrics"]["hrv_avg"]
    assert m["assessment"] == "notably lower (worse)"
    assert m["recent_median"] == 50, "the median shows the typical night was normal"
    assert m["driven_by_one_day"] == {
        "day": days[-4],
        "value": 20,
        "change_in_sd_without_it": 0.0,
        "assessment_without_it": "about the same",
    }


def test_trends_do_not_flag_small_swings_across_a_band_edge(fake):
    end = date.today() - timedelta(days=1)
    baseline = [40.0, 60.0] * 7
    recent = [55.0, 55.0, 55.0, 55.0, 56.0, 56.0, 55.1]  # sits just above the 0.5 sd "moderately" edge
    trend_data(fake, end, {"score": [80] * 21, "hrv": baseline + recent})
    m = trends(metrics=["hrv_avg"], weeks=3, end_date=end.isoformat())["metrics"]["hrv_avg"]

    # Precondition: dropping one 56 really does cross into "slightly higher"...
    without = server._effect(recent[:4] + recent[5:], baseline)
    assert server._label(without, "higher") != m["assessment"]
    # ...but it moves the result by far less than ONE_DAY_SWING, so it isn't worth a caveat.
    assert abs(m["change_in_sd"] - without) < server.ONE_DAY_SWING
    assert "driven_by_one_day" not in m


def test_trends_mark_thin_data_as_low_confidence(fake):
    end = date.today() - timedelta(days=1)
    non_wear = [0] * 14 + [5 * 3600] * 3 + [0] * 4  # ring off most of three recent days
    trend_data(fake, end, {"score": [80] * 21, "non_wear": non_wear})
    m = trends(metrics=["steps"], weeks=3, end_date=end.isoformat())["metrics"]["steps"]
    assert m["recent_days"] == 4
    assert "Only 4 recent" in m["low_confidence"]



# ---- Workouts -----------------------------------------------------------------------


def test_heart_rate_ranges_are_fetched_in_chunks_without_duplicates(fake):
    start = datetime(2026, 12, 1, 0, 0).astimezone()
    fake.data["heartrate"] = hr_samples(start, [(10 * 24 * 12, 300, 60, "rest")])  # 10 days, every 5 minutes
    result = json.loads(server.get_heart_rate(start.isoformat(), (start + timedelta(days=10)).isoformat()))
    assert len(fake.heart_rate_windows) == 4  # 3-day chunks
    assert result["sample_count"] == 10 * 24 * 12


def activity_day(day, classes_from_4am, met_items=None):
    """A daily_activity row whose 5-minute classes start at 4am local, like Oura's."""
    day_start = datetime.fromisoformat(f"{day}T04:00:00").astimezone()
    row = {"day": day, "timestamp": day_start.isoformat(), "class_5_min": classes_from_4am}
    if met_items is not None:
        row["met"] = {"interval": 60, "items": met_items, "timestamp": day_start.isoformat()}
    return row


def test_active_periods_come_from_sustained_medium_or_high_activity(fake):
    # 4am + 13h50m = 17:50: 40 min medium, 20 min high, then the ring comes off.
    classes = "2" * 166 + "4" * 8 + "5" * 4 + "0" * 10
    mets = [1.0] * (166 * 5) + [5.0] * 40 + [8.0] * 20 + [0.0] * 50
    fake.data.update({"workout": [], "daily_activity": [activity_day("2026-12-09", classes, mets)]})
    result = json.loads(server.get_workouts("2026-12-09", "2026-12-09"))
    [period] = result["active_periods"]
    assert period["start"][11:16] == "17:50" and period["end"][11:16] == "18:50"
    assert (period["minutes"], period["medium_minutes"], period["high_minutes"]) == (60, 40, 20)
    assert period["avg_met"] == 6.0
    assert result["rows"] == []
    assert "active_periods" in result["note"]


def test_one_quiet_slot_is_a_pause_but_two_end_the_period(fake):
    classes = "2" * 10 + "4444" + "3" + "4444" + "22" + "5555" + "2" * 10
    fake.data.update({"workout": [], "daily_activity": [activity_day("2026-12-09", classes)]})
    periods = json.loads(server.get_workouts("2026-12-09", "2026-12-09"))["active_periods"]
    assert [(p["start"][11:16], p["minutes"]) for p in periods] == [("04:50", 45), ("05:45", 20)]
    assert periods[0]["avg_met"] is None, "no MET data, no made-up average"


def test_short_bursts_are_not_reported(fake):
    classes = "2" * 10 + "444" + "2" * 10 + "5" + "2" * 10  # 15 and 5 minutes
    fake.data.update({"workout": [], "daily_activity": [activity_day("2026-12-09", classes)]})
    assert json.loads(server.get_workouts("2026-12-09", "2026-12-09"))["active_periods"] == []


def test_workouts_keep_oura_records_alongside_periods(fake):
    fake.data["workout"] = [{"day": "2026-12-09", "activity": "running", "id": "x", "calories": 300.456}]
    fake.data["daily_activity"] = []
    result = json.loads(server.get_workouts("2026-12-09", "2026-12-09"))
    assert result["rows"] == [{"day": "2026-12-09", "activity": "running", "calories": 300.46}]
    assert result["active_periods"] == []
    assert "note" not in result


# ---- Time zone ----------------------------------------------------------------------


def test_user_time_zone_comes_from_the_newest_ring_timestamp(fake):
    fake.data["sleep"] = [
        {"day": "2026-12-12", "bedtime_end": "2026-12-12T07:00:00-05:00"},
        {"day": "2026-12-14", "bedtime_end": "2026-12-14T07:00:00-08:00"},  # flew west
    ]
    fake.data["daily_activity"] = [{"day": "2026-12-13", "timestamp": "2026-12-13T04:00:00-05:00"}]
    tz = server._user_tz()
    assert tz.utcoffset(None) == timedelta(hours=-8)
    assert server._today() == datetime.now(tz).date()
    calls = len(fake.api_requests)
    server._user_tz()
    assert len(fake.api_requests) == calls, "cached"


def test_user_time_zone_falls_back_to_the_server_zone(fake):
    assert server._user_tz().utcoffset(datetime.now()) == datetime.now().astimezone().utcoffset()
    assert server._tz_cache is None, "a fallback isn't cached, so the next call tries again"


def test_active_periods_keep_the_rings_offset(fake):
    day_start = "2026-12-14T04:00:00+09:30"  # not the server's zone
    classes = "2" * 10 + "4" * 6
    fake.data.update({"workout": [], "daily_activity": [{"day": "2026-12-14", "timestamp": day_start, "class_5_min": classes}]})
    [period] = json.loads(server.get_workouts("2026-12-14", "2026-12-14"))["active_periods"]
    assert (period["start"], period["end"]) == ("2026-12-14T04:50+09:30", "2026-12-14T05:20+09:30")


def test_heart_rate_uses_the_rings_time_zone(fake):
    fake.data["sleep"] = [{"day": "2026-12-14", "bedtime_end": "2026-12-14T07:00:00+09:30"}]
    start = datetime(2026, 12, 14, 0, 0, tzinfo=timezone(timedelta(hours=9, minutes=30)))
    fake.data["heartrate"] = hr_samples(start, [(12, 300, 60, "rest")])
    result = json.loads(server.get_heart_rate("2026-12-14T00:00:00", "2026-12-14T01:00:00", max_points=2))
    assert result["start"] == "2026-12-14T00:00+09:30", "a naive time is the user's local time"
    assert [b["start"] for b in result["buckets"]] == ["2026-12-14T00:00+09:30", "2026-12-14T00:30+09:30"]
