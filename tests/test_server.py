"""MCP tools, the /callback route and the secret endpoint path in OuraMCPServer."""

import os
import subprocess
import sys
from datetime import date, datetime, timedelta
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


@pytest.fixture(autouse=True)
def use_fake_oura(authorized, monkeypatch):
    """Point the server's module-level client at the fake API so nothing touches real tokens."""
    monkeypatch.setattr(server, "oura", authorized)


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
    assert server.get_sleep() == [{"day": night["day"], "average_hrv": 50}]
    assert server.get_sleep(include_samples=True) == [night]


# ---- Tools ---------------------------------------------------------------------


def test_daily_overview_merges_sources_by_day(fake):
    today = date.today().isoformat()
    fake.data.update(
        {
            "daily_sleep": [{"day": today, "score": 80}],
            "daily_readiness": [{"day": today, "score": 75, "temperature_deviation": -0.1}],
            "daily_activity": [{"day": today, "score": 90, "steps": 8000}],
            "daily_stress": [{"day": today, "stress_high": 600, "day_summary": "normal"}],
            "daily_resilience": [{"day": today, "level": "solid"}],
            "daily_spo2": [{"day": today, "spo2_percentage": {"average": 97.0}}],
        }
    )
    [row] = server.get_daily_overview()
    assert row["sleep_score"] == 80
    assert row["readiness_score"] == 75
    assert row["steps"] == 8000
    assert row["stress_summary"] == "normal"
    assert row["resilience_level"] == "solid"
    assert row["spo2_average"] == 97.0


def test_daily_overview_reports_failing_sources_alongside_data(fake):
    today = date.today().isoformat()
    fake.data.update({p: [] for p in ("daily_readiness", "daily_activity", "daily_stress", "daily_spo2")})
    fake.data["daily_sleep"] = [{"day": today, "score": 80}]
    fake.scope_denied.add("daily_resilience")
    rows = server.get_daily_overview()
    assert rows[0]["sleep_score"] == 80
    assert "scope" in rows[-1]["errors"]["resilience"]


def test_daily_overview_raises_when_every_source_fails(fake):
    fake.valid_access.clear()
    fake.valid_refresh.clear()  # refreshing fails too, as if the login were revoked
    with pytest.raises(RuntimeError):
        server.get_daily_overview()


def test_heart_rate_summarizes_and_thins_samples(fake):
    fake.data["heartrate"] = [{"bpm": bpm, "timestamp": f"t{i}"} for i, bpm in enumerate(range(50, 150))]
    result = server.get_heart_rate(max_points=10)
    assert (result["min_bpm"], result["avg_bpm"], result["max_bpm"]) == (50, 99.5, 149)
    assert result["sample_count"] == 100
    assert len(result["samples"]) == 10


def test_heart_rate_sends_timezone_aware_datetimes(fake):
    fake.data["heartrate"] = []
    result = server.get_heart_rate("2026-12-10T08:00:00", "2026-12-10T09:00:00")
    assert result["avg_bpm"] is None
    params = fake.api_requests[-1].url.params
    assert datetime.fromisoformat(params["start_datetime"]).tzinfo is not None
    assert datetime.fromisoformat(params["end_datetime"]) - datetime.fromisoformat(
        params["start_datetime"]
    ) == timedelta(hours=1)


def test_every_registered_tool_has_a_description():
    import asyncio

    tools = asyncio.run(server.mcp.list_tools())
    assert len(tools) == 17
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
