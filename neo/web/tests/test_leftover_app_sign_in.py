"""An app sign-in somebody left unfinished does not change the next one."""
from starlette.requests import Request

from neo.web import native_auth
from neo.web.routes import auth


def _login(monkeypatch, left):
    session = {native_auth.HANDOFF_KEY: left}
    scope = {"type": "http", "method": "GET", "path": "/login", "query_string": b"manual=1",
             "headers": [(b"host", b"neo.example")], "session": session, "scheme": "https",
             "server": ("neo.example", 443)}
    try:
        auth.login_page(Request(scope))
    except Exception:  # noqa: BLE001: only the session matters here, not the page
        pass
    return session


def test_the_login_page_drops_an_old_attempt_and_keeps_a_live_one(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret")
    live = native_auth.new_nonce()
    assert native_auth.HANDOFF_KEY not in _login(monkeypatch, "over")
    assert _login(monkeypatch, live).get(native_auth.HANDOFF_KEY) == live
