"""Read-only checks against the real Oura API, using the tokens in .oura_tokens.json.

Skipped by default. Run with:  uv run pytest -m live
They catch Oura changing endpoints, scopes or response shapes. They may refresh the token pair, which is the
same thing the server does on its own.
"""

import json

import pytest
from dotenv import dotenv_values

import OuraMCPServer as server
from oura_client import ROOT, TOKEN_FILE, OuraClient

pytestmark = pytest.mark.live

DAILY_TOOLS = [
    "get_daily_sleep",
    "get_sleep",
    "get_readiness",
    "get_activity",
    "get_workouts",
    "get_sessions",
    "get_stress",
    "get_resilience",
    "get_spo2",
    "get_cardiovascular_age",
    "get_vo2_max",
    "get_tags",
    "get_bedtime_guidance",
]


@pytest.fixture(scope="module")
def real_client():
    if not TOKEN_FILE.exists():
        pytest.skip("not logged in; run Python/oura_auth.py first")
    values = dotenv_values(ROOT / ".env")
    patch = pytest.MonkeyPatch()
    # conftest sets fake upper-case credentials; put the real ones in their place for this module.
    for key in ("oura_client_id", "oura_client_secret", "oura_redirect_uri"):
        patch.setenv(key.upper(), values[key])
    yield OuraClient()
    patch.undo()


@pytest.fixture(autouse=True)
def use_real_oura(real_client, monkeypatch):
    monkeypatch.setattr(server, "oura", real_client)


def test_personal_info():
    assert "age" in json.loads(server.get_personal_info())


@pytest.mark.parametrize("tool", DAILY_TOOLS)
def test_daily_tool_returns_rows_for_the_requested_days(tool):
    result = json.loads(getattr(server, tool)(start_date=None, end_date=None))
    assert all("day" in row for row in result["rows"])
    assert result["rows"] or result["note"]


def test_daily_overview_has_no_failing_sources():
    result = json.loads(server.get_daily_overview())
    assert result["rows"] and "errors" not in result
    assert any(row["sleep_hours"] for row in result["rows"])


def test_heart_rate():
    result = json.loads(server.get_heart_rate())
    assert result["sample_count"] > 0 and result["buckets"]


def test_trends_over_eight_weeks():
    result = json.loads(server.get_trends(metrics=list(server.TREND_METRICS)))
    assert "errors" not in result
    assert result["metrics"]["sleep_score"]["days_with_data"] > 30
    assert result["metrics"]["hrv_avg"]["weekly"]


def test_workouts_find_active_periods_over_a_month():
    from datetime import date, timedelta

    start = (date.today() - timedelta(days=30)).isoformat()
    result = json.loads(server.get_workouts(start_date=start))
    assert result["active_periods"], "this user works out most weeks; none in a month means detection broke"
