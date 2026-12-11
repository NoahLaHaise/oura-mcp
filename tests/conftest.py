"""Shared fixtures: a fake Oura API and clients wired to it.

Fake credentials are set before any project module is imported. load_dotenv never overrides variables that
are already set, and env() checks upper-case names first, so the real .env values are never used here.
"""

import json
import os
import time
from datetime import datetime
from typing import Any

import httpx
import pytest

os.environ.update(
    {
        "OURA_CLIENT_ID": "test-client",
        "OURA_CLIENT_SECRET": "test-secret",
        "OURA_REDIRECT_URI": "https://example.test/callback",
        "MCP_PATH_SECRET": "test-path-secret-0123456789abcdef",
    }
)

from oura_client import TOKEN_URL, OuraClient  # noqa: E402


class FakeOura:
    """In-memory Oura API. Like the real one, each refresh token can be used only once."""

    def __init__(self) -> None:
        self.data: dict[str, list[dict[str, Any]]] = {}
        self.page_size = 1000
        self.scope_denied: set[str] = set()
        self.valid_access: set[str] = set()
        self.valid_refresh: set[str] = set()
        self.token_requests: list[dict[str, str]] = []
        self.api_requests: list[httpx.Request] = []
        self.heart_rate_windows: list[str] = []
        self.expires_in = 2_592_000
        self._counter = 0

    def issue(self) -> dict[str, Any]:
        self._counter += 1
        access, refresh = f"access-{self._counter}", f"refresh-{self._counter}"
        self.valid_access.add(access)
        self.valid_refresh.add(refresh)
        return {"access_token": access, "refresh_token": refresh, "expires_in": self.expires_in, "token_type": "bearer"}

    def handler(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return self._token(request)
        return self._api(request)

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = dict(httpx.QueryParams(request.content.decode()))
        self.token_requests.append(form)
        if form.get("client_secret") != "test-secret":
            return httpx.Response(401, json={"error": "invalid_client"})
        if form["grant_type"] == "authorization_code":
            if form.get("code") != "good-code":
                return httpx.Response(400, json={"error": "invalid_grant"})
        elif form["grant_type"] == "refresh_token":
            if form.get("refresh_token") not in self.valid_refresh:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.valid_refresh.discard(form["refresh_token"])
        return httpx.Response(200, json=self.issue())

    def _api(self, request: httpx.Request) -> httpx.Response:
        self.api_requests.append(request)
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        path = request.url.path.rsplit("/", 1)[-1]
        if token not in self.valid_access:
            return httpx.Response(401, json={"detail": "Invalid token"})
        if path in self.scope_denied:
            return httpx.Response(401, json={"detail": "Token is not authorized access stress scope."})
        if path == "personal_info":
            return httpx.Response(200, json={"id": "user", "age": 30})
        if path not in self.data:
            return httpx.Response(404, json={"detail": "Not found"})
        source = self.data[path]
        if path == "heartrate":  # the real API returns only samples in [start_datetime, end_datetime)
            window_start = datetime.fromisoformat(request.url.params["start_datetime"])
            window_end = datetime.fromisoformat(request.url.params["end_datetime"])
            source = [
                s for s in source
                if window_start <= datetime.fromisoformat(s["timestamp"].replace("Z", "+00:00")) < window_end
            ]
        self.heart_rate_windows.append(request.url.params.get("start_datetime")) if path == "heartrate" else None
        start = int(request.url.params.get("next_token", 0))
        items = source[start : start + self.page_size]
        more = start + self.page_size < len(source)
        return httpx.Response(200, json={"data": items, "next_token": str(start + self.page_size) if more else None})


@pytest.fixture
def fake() -> FakeOura:
    return FakeOura()


@pytest.fixture
def make_client(fake, tmp_path):
    """Build clients that share one token file (like the server and the renewal timer) and the fake API."""

    def build() -> OuraClient:
        return OuraClient(
            token_file=tmp_path / "tokens.json",
            state_file=tmp_path / "state",
            transport=httpx.MockTransport(fake.handler),
        )

    return build


@pytest.fixture
def client(make_client):
    return make_client()


@pytest.fixture
def authorized(client, fake):
    """A client holding a valid, unexpired token pair."""
    tokens = fake.issue()
    tokens["expires_at"] = time.time() + 3600
    client.token_file.write_text(json.dumps(tokens))
    return client


def expire(client: OuraClient) -> None:
    tokens = json.loads(client.token_file.read_text())
    tokens["expires_at"] = time.time() - 1
    client.token_file.write_text(json.dumps(tokens))
