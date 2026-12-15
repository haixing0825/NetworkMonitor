"""Log a TestClient into the local service the way the window does.

The bootstrap response sets the session cookie and hands the page its
port-scoped session token (kept in sessionStorage by the real UI); the client
then sends that token on every request, as the SPA's API client does.
"""
from __future__ import annotations

import re

_TOKEN = re.compile(r'sessionStorage\.setItem\("nm_session", "([^"]+)"\)')


def page_token(bootstrap_html: str) -> str:
    match = _TOKEN.search(bootstrap_html)
    if match is None:
        raise AssertionError("bootstrap page did not hand over a session token")
    return match.group(1)


def login(client, auth) -> str:
    response = client.post("/api/auth/bootstrap", data={"code": auth._peek_latest_code_for_test()})
    token = page_token(response.text)
    client.headers["X-NM-Session"] = token
    return token
