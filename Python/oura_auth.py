"""One-time OAuth login for the Oura MCP server.

    uv run python Python/oura_auth.py
        Prints an authorization URL. Open it in any browser and approve access. If the redirect URI points
        at the running MCP server's /callback, it finishes the login automatically.

    uv run python Python/oura_auth.py '<full redirected URL>'
        Finishes the login by hand (for a localhost redirect URI). Oura codes expire within about a
        minute, so be quick.

    uv run python Python/oura_auth.py --refresh
        Refreshes the token pair now. Run weekly by the oura-token-refresh systemd timer so the refresh
        token never sits unused long enough to expire.
"""

import sys
from datetime import datetime
from urllib.parse import urlparse

from oura_client import OuraAuthError, OuraClient


def main() -> None:
    client = OuraClient()
    if sys.argv[1:] == ["--refresh"]:
        try:
            expires_at = client.refresh()
        except OuraAuthError as error:
            raise SystemExit(f"Refresh failed, log in again: {error}")
        print(f"Token refreshed; access token valid until {datetime.fromtimestamp(expires_at):%Y-%m-%d %H:%M}")
        return
    if len(sys.argv) > 1:
        try:
            client.complete_authorization(urlparse(sys.argv[1]).query)
        except OuraAuthError as error:
            raise SystemExit(str(error))
        print(f"Authorized. Tokens saved to {client.token_file}")
        print(client.get("personal_info"))
        return

    print("Open this URL and approve access:\n")
    print(client.begin_authorization())
    print(f"\nOura will redirect to {client.redirect_uri}")


if __name__ == "__main__":
    main()
