"""Oura API v2 client with OAuth2 token storage and automatic refresh."""

import fcntl
import json
import os
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qs, urlencode

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
TOKEN_FILE = ROOT / ".oura_tokens.json"
STATE_FILE = ROOT / ".oura_auth_state"

AUTHORIZE_URL = "https://cloud.ouraring.com/oauth/authorize"
TOKEN_URL = "https://moi.ouraring.com/oauth/v2/ext/oauth-token"
API_BASE = "https://api.ouraring.com/v2/usercollection"
SCOPES = "email personal daily heartrate workout tag session spo2 stress heart_health"
DEFAULT_REDIRECT_URI = "http://localhost:8765/callback"

load_dotenv(ROOT / ".env")


def env(name: str, default: str | None = None) -> str | None:
    """Read an env var by upper- or lower-case name."""
    return os.getenv(name.upper()) or os.getenv(name.lower()) or default


class OuraAuthError(RuntimeError):
    pass


class OuraClient:
    def __init__(
        self,
        token_file: Path = TOKEN_FILE,
        state_file: Path = STATE_FILE,
        transport: httpx.BaseTransport | None = None,
    ):
        self.client_id = env("oura_client_id")
        self.client_secret = env("oura_client_secret")
        self.redirect_uri = env("oura_redirect_uri", DEFAULT_REDIRECT_URI)
        if not self.client_id or not self.client_secret:
            raise OuraAuthError("oura_client_id and oura_client_secret must be set in .env")
        self.token_file = token_file
        self.state_file = state_file
        self._lock = threading.Lock()
        self._http = httpx.Client(timeout=20, transport=transport)

    # ---- OAuth -------------------------------------------------------------

    def begin_authorization(self) -> str:
        """Create a one-time state, save it on disk, and return the URL the user opens to approve access."""
        state = secrets.token_urlsafe(16)
        self.state_file.write_text(state)
        self.state_file.chmod(0o600)
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": SCOPES,
            "state": state,
        }
        return f"{AUTHORIZE_URL}?{urlencode(params)}"

    def complete_authorization(self, query: str) -> None:
        """Validate the redirect's query string against the saved state and exchange its code for tokens.

        Only a state created on this machine by begin_authorization is accepted, so a stranger hitting the
        public callback cannot link a different Oura account."""
        params = parse_qs(query)
        if "error" in params:
            raise OuraAuthError(f"Authorization failed: {params['error'][0]}")
        expected = self.state_file.read_text().strip() if self.state_file.exists() else None
        if not expected or not secrets.compare_digest(params.get("state", [""])[0], expected):
            raise OuraAuthError("Unknown or expired login. Start again with `uv run python Python/oura_auth.py`.")
        if "code" not in params:
            raise OuraAuthError("No authorization code in the redirect.")
        self.state_file.unlink()
        self._request_token(
            {"grant_type": "authorization_code", "code": params["code"][0], "redirect_uri": self.redirect_uri}
        )

    def _request_token(self, data: dict[str, str]) -> dict[str, Any]:
        response = self._http.post(
            TOKEN_URL,
            data={**data, "client_id": self.client_id, "client_secret": self.client_secret},
        )
        if response.status_code != 200:
            raise OuraAuthError(f"Token request failed ({response.status_code}): {response.text}")
        tokens = response.json()
        tokens["expires_at"] = time.time() + tokens.get("expires_in", 0) - 60
        self._save_tokens(tokens)
        return tokens

    def _load_tokens(self) -> dict[str, Any]:
        if not self.token_file.exists():
            raise OuraAuthError("Not authorized. Run `uv run python Python/oura_auth.py` on the server first.")
        return json.loads(self.token_file.read_text())

    def _save_tokens(self, tokens: dict[str, Any]) -> None:
        tmp = self.token_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(tokens, indent=2))
        tmp.chmod(0o600)
        tmp.replace(self.token_file)

    @contextmanager
    def _token_lock(self) -> Iterator[None]:
        """Serialize token refreshes across threads and processes (the server and the renewal timer).

        Oura refresh tokens are single use, so two concurrent refreshes would leave one holding a dead token."""
        with self._lock, open(self.token_file.with_suffix(".lock"), "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _refresh(self, tokens: dict[str, Any]) -> dict[str, Any]:
        return self._request_token({"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]})

    def _access_token(self, rejected: str | None = None) -> str:
        """Return a valid access token, refreshing if it has expired or if the API rejected `rejected`."""
        with self._token_lock():
            tokens = self._load_tokens()
            expired = time.time() >= tokens.get("expires_at", 0)
            # If another process already refreshed, the token on disk differs from the rejected one: use it.
            if expired or (rejected is not None and tokens["access_token"] == rejected):
                tokens = self._refresh(tokens)
            return tokens["access_token"]

    def refresh(self) -> float:
        """Refresh the token pair now, keeping the refresh token in use. Returns the new expiry timestamp."""
        with self._token_lock():
            return self._refresh(self._load_tokens())["expires_at"]

    # ---- API ---------------------------------------------------------------

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{API_BASE}/{path}"
        params = {k: v for k, v in (params or {}).items() if v is not None}
        token = self._access_token()
        response = self._send(url, params, token)
        # Refresh only for an expired/revoked token, not a missing scope: refreshing spends the single-use
        # refresh token and cannot add scopes.
        if response.status_code == 401 and "scope" not in response.text:
            token = self._access_token(rejected=token)
            response = self._send(url, params, token)
        if response.status_code >= 400:
            raise RuntimeError(f"Oura API {path} failed ({response.status_code}): {response.text}")
        return response.json()

    def _send(self, url: str, params: dict[str, Any], token: str) -> httpx.Response:
        """GET once, retrying a single time on a network error, timeout or 5xx (Oura occasionally stalls)."""
        headers = {"Authorization": f"Bearer {token}"}
        try:
            response = self._http.get(url, params=params, headers=headers)
            if response.status_code < 500:
                return response
        except httpx.TransportError:
            pass
        time.sleep(1)
        return self._http.get(url, params=params, headers=headers)

    def collection(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """Fetch every page of a collection endpoint."""
        items: list[dict[str, Any]] = []
        params = dict(params)
        while True:
            page = self.get(path, params)
            items.extend(page.get("data", []))
            next_token = page.get("next_token")
            if not next_token:
                return items
            params["next_token"] = next_token

    def by_day(self, path: str, start_date: date, end_date: date) -> list[dict[str, Any]]:
        """Fetch a day-keyed collection for start_date..end_date inclusive."""
        # Oura's end_date is not consistently inclusive, so ask for one extra day and filter.
        items = self.collection(
            path, {"start_date": start_date.isoformat(), "end_date": (end_date + timedelta(days=1)).isoformat()}
        )
        return [i for i in items if "day" not in i or start_date.isoformat() <= i["day"] <= end_date.isoformat()]
