"""One-time OAuth login for the Oura MCP server.

Run on the server:  uv run python Python/oura_auth.py

Open the printed URL in any browser, approve access, then paste the full URL you are redirected to
(the page itself may fail to load; that's fine, only the URL matters).
"""

import secrets
from urllib.parse import parse_qs, urlparse

from oura_client import OuraClient


def main() -> None:
    client = OuraClient()
    state = secrets.token_urlsafe(16)
    print("1. Open this URL and approve access:\n")
    print(client.authorize_url(state))
    print(f"\n2. You will be redirected to {client.redirect_uri}?code=... (the page may not load).")
    redirected = input("3. Paste the full redirected URL here: ").strip()

    query = parse_qs(urlparse(redirected).query)
    if "error" in query:
        raise SystemExit(f"Authorization failed: {query['error'][0]}")
    if query.get("state", [None])[0] != state:
        raise SystemExit("State mismatch; start again.")
    client.exchange_code(query["code"][0])
    print(f"Authorized. Tokens saved to {client.token_file}")
    print(client.get("personal_info"))


if __name__ == "__main__":
    main()
