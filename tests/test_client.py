"""OAuth login, token refresh and paging in oura_client."""

import json
import stat
import threading
from datetime import date
from urllib.parse import parse_qs, urlparse

import pytest
from conftest import expire

from oura_client import SCOPES, OuraAuthError


def tokens_of(client):
    return json.loads(client.token_file.read_text())


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


# ---- Login ---------------------------------------------------------------------


def test_begin_authorization_saves_private_state_and_builds_url(client):
    url = client.begin_authorization()
    query = parse_qs(urlparse(url).query)
    assert query["state"] == [client.state_file.read_text()]
    assert query["scope"] == [SCOPES]
    assert query["redirect_uri"] == ["https://example.test/callback"]
    assert mode(client.state_file) == 0o600


def test_complete_authorization_exchanges_code_and_consumes_state(client, fake):
    state = parse_qs(urlparse(client.begin_authorization()).query)["state"][0]
    client.complete_authorization(f"code=good-code&state={state}")

    assert tokens_of(client)["access_token"] in fake.valid_access
    assert mode(client.token_file) == 0o600
    assert not client.state_file.exists()
    assert fake.token_requests[-1]["redirect_uri"] == "https://example.test/callback"


@pytest.mark.parametrize(
    "query, message",
    [
        ("code=good-code&state=wrong", "Unknown or expired login"),
        ("code=good-code", "Unknown or expired login"),
        ("error=access_denied&state=whatever", "access_denied"),
    ],
)
def test_complete_authorization_rejects_bad_redirects(client, fake, query, message):
    client.begin_authorization()
    with pytest.raises(OuraAuthError, match=message):
        client.complete_authorization(query)
    assert client.state_file.exists(), "a rejected attempt must not use up the real login"
    assert fake.token_requests == []


def test_complete_authorization_without_a_started_login(client, fake):
    with pytest.raises(OuraAuthError, match="Unknown or expired login"):
        client.complete_authorization("code=good-code&state=anything")
    assert fake.token_requests == []


def test_failed_code_exchange_raises(client):
    state = parse_qs(urlparse(client.begin_authorization()).query)["state"][0]
    with pytest.raises(OuraAuthError, match="invalid_grant"):
        client.complete_authorization(f"code=expired-code&state={state}")


def test_unauthorized_client_says_how_to_log_in(client):
    with pytest.raises(OuraAuthError, match="oura_auth.py"):
        client.get("personal_info")


# ---- Refresh -------------------------------------------------------------------


def test_valid_token_is_used_without_refreshing(authorized, fake):
    assert authorized.get("personal_info")["id"] == "user"
    assert fake.token_requests == []


def test_expired_token_is_refreshed_before_the_call(authorized, fake):
    old = tokens_of(authorized)
    expire(authorized)
    authorized.get("personal_info")

    new = tokens_of(authorized)
    assert [r["grant_type"] for r in fake.token_requests] == ["refresh_token"]
    assert fake.token_requests[0]["refresh_token"] == old["refresh_token"]
    assert new["refresh_token"] != old["refresh_token"]


def test_revoked_token_401_refreshes_once_and_retries(authorized, fake):
    fake.valid_access.clear()
    assert authorized.get("personal_info")["id"] == "user"
    assert len(fake.token_requests) == 1
    assert len(fake.api_requests) == 2


def test_missing_scope_401_does_not_spend_the_refresh_token(authorized, fake):
    fake.scope_denied.add("daily_resilience")
    fake.data["daily_resilience"] = []
    with pytest.raises(RuntimeError, match="scope"):
        authorized.get("daily_resilience")
    assert fake.token_requests == []


def test_token_already_refreshed_by_another_process_is_reused(authorized, make_client, fake):
    stale = tokens_of(authorized)["access_token"]
    make_client().refresh()  # e.g. the renewal timer, sharing the token file
    assert authorized._access_token(rejected=stale) == tokens_of(authorized)["access_token"]
    assert len(fake.token_requests) == 1


def test_refresh_rotates_the_pair_and_returns_expiry(authorized, fake):
    old = tokens_of(authorized)
    expires_at = authorized.refresh()
    new = tokens_of(authorized)
    assert new["refresh_token"] != old["refresh_token"]
    assert new["expires_at"] == expires_at
    assert old["refresh_token"] not in fake.valid_refresh


def test_concurrent_refreshes_across_clients_never_reuse_a_refresh_token(authorized, make_client, fake):
    """Separate clients stand in for separate processes: only the file lock keeps them apart."""
    expire(authorized)
    clients = [make_client() for _ in range(6)]
    errors = []

    def call(c):
        try:
            c.get("personal_info")
        except Exception as error:  # pragma: no cover - reported below
            errors.append(error)

    threads = [threading.Thread(target=call, args=(c,)) for c in clients]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    used = [r["refresh_token"] for r in fake.token_requests]
    assert len(used) == 1, f"expected a single refresh, got {used}"
    assert tokens_of(authorized)["refresh_token"] in fake.valid_refresh


# ---- Paging and dates ----------------------------------------------------------


def test_collection_follows_next_token(authorized, fake):
    fake.page_size = 2
    fake.data["workout"] = [{"id": i} for i in range(5)]
    assert [w["id"] for w in authorized.collection("workout", {})] == [0, 1, 2, 3, 4]
    assert len(fake.api_requests) == 3


def test_by_day_asks_for_an_extra_day_and_filters_to_the_inclusive_range(authorized, fake):
    fake.data["daily_sleep"] = [{"day": d} for d in ("2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04")]
    rows = authorized.by_day("daily_sleep", date(2026, 12, 2), date(2026, 12, 3))
    assert [r["day"] for r in rows] == ["2026-12-02", "2026-12-03"]
    params = fake.api_requests[-1].url.params
    assert (params["start_date"], params["end_date"]) == ("2026-12-02", "2026-12-04")


def test_api_errors_include_the_status_and_body(authorized):
    with pytest.raises(RuntimeError, match=r"no_such_endpoint failed \(404\)"):
        authorized.get("no_such_endpoint")


@pytest.mark.parametrize("failure", ["timeout", "503"])
def test_one_transient_failure_is_retried(authorized, fake, monkeypatch, failure):
    import httpx

    monkeypatch.setattr("oura_client.time.sleep", lambda _: None)
    real = fake.handler
    calls = []

    def flaky(request):
        calls.append(request)
        if len(calls) == 1:
            if failure == "timeout":
                raise httpx.ReadTimeout("stalled", request=request)
            return httpx.Response(503, text="unavailable")
        return real(request)

    authorized._http = httpx.Client(transport=httpx.MockTransport(flaky))
    assert authorized.get("personal_info")["id"] == "user"
    assert len(calls) == 2


def test_persistent_server_errors_surface_after_one_retry(authorized, fake, monkeypatch):
    import httpx

    monkeypatch.setattr("oura_client.time.sleep", lambda _: None)
    authorized._http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(502, text="bad gateway")))
    with pytest.raises(RuntimeError, match="502"):
        authorized.get("personal_info")
