"""A person's own Google account: what an app may read from its mailbox."""
from __future__ import annotations

SLUG = "google_personal"

_BASE = "https://gmail.googleapis.com"
_PREFIX = "/gmail/v1/users/me/"


def read(person: str, path: str, params: dict):
    """A GET on the person's own Gmail (``neo.domain.app_reads``)."""
    from google.auth.transport.requests import AuthorizedSession

    from neo.core import connections
    from neo.domain.mail_adapters import google_credentials

    if not path.startswith(_PREFIX):
        raise ValueError("only your own mailbox can be read here")
    token = connections.own_token_path(person, SLUG)
    if token is None:
        raise RuntimeError("your personal Google account is not connected")
    with AuthorizedSession(google_credentials(token)) as http:
        r = http.get(_BASE + path, params=params, timeout=60, allow_redirects=False)
    if r.status_code != 200:
        raise RuntimeError(f"Gmail answered {r.status_code}")
    return r.json()
