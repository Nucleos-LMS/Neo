"""Turn-token auth on WEBSOCKETS: loopback only, same scoping as
HTTP, and only the pane viewer socket (/ws/browser-session/...).

The probe path is /ws/browser-session/<unknown platform>: a signed-in socket
answers "Unknown platform", an unsigned one "Not signed in." -- so the auth
decision is observable without launching a browser.

Paths are relative to this file: the promotion gate runs the suite in a
detached worktree.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.core import turn_principal as tp  # noqa: E402

ALEX = "alex@example.com"      # primary + super admin
HARP = "harp@example.com"      # member
LOOP = ("127.0.0.1", 51000)
PROBE = "/ws/browser-session/no-such-platform"
NOT_SIGNED_IN = "Not signed in."


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "turn-ws-auth.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{HARP}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("NEO_STREAM_CANARY_SECS", "0")
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    from neo.web import turn_auth
    turn_auth._AUDITED.clear()
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    base = getattr(a.state.store, "_base", None) or a.state.store
    base.add_invited_user(ALEX, role="super_admin"); base.set_user_role(ALEX, "super_admin")
    base.add_invited_user(HARP, role="member"); base.set_user_role(HARP, "member")
    tn, _ = base.get_or_create_task(thread_ts="web-c", session_uuid="u2", conversation_id=None,
                                    local_task_id="web-c", user_message="harp's pane",
                                    now=1001, task_kind="dm_claude", owner_email=HARP)
    a.state._task = tn
    return a


def _first(app, *, host=LOOP, headers=None, path=PROBE) -> dict:
    c = TestClient(app, base_url="http://127.0.0.1:8443", client=host)
    with c.websocket_connect(path, headers=headers or {}) as ws:
        return json.loads(ws.receive_text())


def _tok(app, **kw):
    return tp.mint(app.state._task, HARP, **kw)


def test_loopback_ws_with_a_valid_token_is_signed_in(app):
    msg = _first(app, headers={tp.HEADER: _tok(app)})
    assert msg["t"] == "error"
    assert msg["msg"] != NOT_SIGNED_IN, msg
    assert "Unknown platform" in msg["msg"]


def test_loopback_ws_without_a_token_is_still_refused(app):
    assert _first(app)["msg"] == NOT_SIGNED_IN


def test_non_loopback_ws_is_refused_even_with_a_valid_token(app):
    for host in (("10.0.0.7", 4000), ("203.0.113.9", 4000), ("testclient", 50000)):
        msg = _first(app, host=host, headers={tp.HEADER: _tok(app)})
        assert msg["msg"] == NOT_SIGNED_IN, (host, msg)


def test_forwarded_ws_is_refused_even_from_loopback(app):
    # Anything nginx proxied carries a forwarded header: never a turn.
    for hdr in ("x-forwarded-for", "x-real-ip", "forwarded", "x-forwarded-host"):
        msg = _first(app, headers={tp.HEADER: _tok(app), hdr: "198.51.100.4"})
        assert msg["msg"] == NOT_SIGNED_IN, (hdr, msg)


def test_bad_or_expired_ws_token_is_refused(app):
    assert _first(app, headers={tp.HEADER: "v1.garbage.sig"})["msg"] == NOT_SIGNED_IN
    expired = _tok(app, ttl_secs=-10)
    assert _first(app, headers={tp.HEADER: expired})["msg"] == NOT_SIGNED_IN


def test_unknown_requester_ws_token_is_refused(app):
    tok = tp.mint(app.state._task, "nobody@else.example")
    assert _first(app, headers={tp.HEADER: tok})["msg"] == NOT_SIGNED_IN


def test_kill_switch_covers_websockets_too(app, monkeypatch):
    monkeypatch.setenv("ECHO_TURN_API_AUTH", "0")
    assert _first(app, headers={tp.HEADER: _tok(app)})["msg"] == NOT_SIGNED_IN


def test_resolve_ws_scope_same_rules_as_http(app):
    from neo.web import turn_auth
    tok = _tok(app)
    hdrs = [(tp.HEADER.lower().encode(), tok.encode())]
    ws = {"type": "websocket", "path": "/ws/browser-session/web", "client": LOOP,
          "headers": hdrs, "app": app}
    user = turn_auth.resolve(ws)
    assert user and user["email"] == HARP and user["role"] == "member"
    # Same token, same socket, but not loopback / not an allowed WS path.
    assert turn_auth.resolve({**ws, "client": ("10.0.0.7", 1)}) is None
    assert turn_auth.resolve({**ws, "headers": hdrs + [(b"x-forwarded-for", b"1.2.3.4")]}) is None
    for other in ("/ws/desktop/cdp-relay", "/ws/voice", "/api/me"):
        assert turn_auth.resolve({**ws, "path": other}) is None, other
    # HTTP is unchanged: only /api/* is eligible there.
    assert turn_auth.resolve({**ws, "type": "http", "path": "/ws/browser-session/web",
                              "method": "GET"}) is None


def test_job_credential_never_opens_a_websocket(app):
    from neo.web import turn_auth
    scope = {"type": "websocket", "path": "/ws/browser-session/web", "client": LOOP,
             "headers": [(turn_auth.JOB_HEADER, b"anything")], "app": app}
    assert turn_auth.resolve_job(scope) == (None, None)
    assert _first(app, headers={turn_auth.JOB_HEADER.decode(): "anything"})["msg"] == NOT_SIGNED_IN
