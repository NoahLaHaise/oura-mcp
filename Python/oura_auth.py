"""One-time OAuth login for the Oura MCP server.

    uv run python Python/oura_auth.py
        Prints an authorization URL. Open it in any browser and approve access. If the redirect URI points
        at the running MCP server's /callback, it finishes the login automatically.

    uv run python Python/oura_auth.py '<full redirected URL>'
        Finishes the login by hand (for a localhost redirect URI). Oura codes expire within about a
        minute, so be quick.
"""

import sys
from urllib.parse import urlparse

from oura_client import OuraAuthError, OuraClient


def main() -> None:
    client = OuraClient()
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
