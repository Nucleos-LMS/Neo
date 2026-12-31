"""Turn-token auth for ``/api/*`` (tenant boundary 3b, neo/web/turn_auth.py).

An isolated turn has no cookie and no database. It calls the ordinary API
over loopback with ``X-Neo-Turn-Token`` and is signed in as the token's
requester — that user's own row and role, never wider — for that request
only. Everything that is not loopback-with-no-forwarded-header, or not a
token this host signed, is exactly as unauthenticated as before.

Paths are relative to this file: the promotion gate runs the suite in a
detached worktree.
"""
from __future__ import annotations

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
JSON = {"accept": "application/json"}


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "turn-api-auth.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{HARP}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    from neo.web import turn_auth
    turn_auth._AUDITED.clear()
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    st = a.state.store
    base = getattr(st, "_base", None) or st
    base.add_invited_user(ALEX, role="super_admin"); base.set_user_role(ALEX, "super_admin")
    base.add_invited_user(HARP, role="member"); base.set_user_role(HARP, "member")
    tn_alex, _ = base.get_or_create_task(thread_ts="web-n", session_uuid="u1", conversation_id=None,
                                         local_task_id="web-n", user_message="alex's sample task",
                                         now=1000, task_kind="dm_claude", owner_email=ALEX)
    tn_harp, _ = base.get_or_create_task(thread_ts="web-c", session_uuid="u2", conversation_id=None,
                                         local_task_id="web-c", user_message="harp's notes",
                                         now=1001, task_kind="dm_claude", owner_email=HARP)
    a.state._t = {"alex": tn_alex, "harp": tn_harp, "base": base}
    return a


def _client(app, host=LOOP):
    return TestClient(app, base_url="http://127.0.0.1:8443", client=host)


def _h(token, **extra):
    return {**JSON, tp.HEADER: token, **extra}


def test_loopback_token_acts_as_the_requester_and_no_wider(app):
    t = app.state._t
    c = _client(app)
    tok = tp.mint(t["harp"], HARP)
    me = c.get("/api/me", headers=_h(tok))
    assert me.status_code == 200, me.text
    assert me.json()["email"] == HARP and me.json()["role"] == "member"
    own = c.get(f"/api/tasks/{t['harp']}", headers=_h(tok))
    assert own.status_code == 200, own.text
    other = c.get(f"/api/tasks/{t['alex']}", headers=_h(tok))
    assert other.status_code in (403, 404), other.text
    # No cookie is minted for a turn.
    assert "vulcan_session" not in (me.headers.get("set-cookie") or "")
    assert not c.cookies.get("vulcan_session")


def test_a_token_without_a_requester_is_the_primary_user(app):
    t = app.state._t
    me = _client(app).get("/api/me", headers=_h(tp.mint(t["alex"], None)))
    assert me.status_code == 200 and me.json()["email"] == ALEX


def test_a_token_without_a_requester_on_a_members_task_is_that_member_not_the_admin(app):
    """An empty requester used to mean the primary user (the
    super admin) on ANY task. It now means the task's own owner."""
    t = app.state._t
    c = _client(app)
    me = c.get("/api/me", headers=_h(tp.mint(t["harp"], None)))
    assert me.status_code == 200, me.text
    assert me.json()["email"] == HARP and me.json()["role"] == "member"
    other = c.get(f"/api/tasks/{t['alex']}", headers=_h(tp.mint(t["harp"], None)))
    assert other.status_code in (403, 404), other.text


def test_a_token_without_a_requester_for_an_unknown_task_is_nobody(app):
    me = _client(app).get("/api/me", headers=_h(tp.mint(987654, None)))
    assert me.status_code == 401, me.text


def test_not_loopback_forwarded_bad_or_expired_tokens_are_ignored(app):
    t = app.state._t
    tok = tp.mint(t["harp"], HARP)
    assert _client(app, host=("10.1.2.3", 4000)).get("/api/me", headers=_h(tok)).status_code == 401
    assert _client(app).get("/api/me", headers=_h(tok, **{"x-forwarded-for": "8.8.8.8"})).status_code == 401
    assert _client(app).get("/api/me", headers=_h(tok, forwarded="for=8.8.8.8")).status_code == 401
    assert _client(app).get("/api/me", headers=_h("v1.bogus.sig")).status_code == 401
    assert _client(app).get("/api/me", headers=_h(tp.mint(t["harp"], HARP, ttl_secs=-10))).status_code == 401
    assert _client(app).get("/api/me", headers=JSON).status_code == 401


def test_an_unknown_requester_is_not_signed_in(app):
    t = app.state._t
    tok = tp.mint(t["harp"], "nobody@else.example")
    assert _client(app).get("/api/me", headers=_h(tok)).status_code == 401


def test_the_kill_switch_turns_it_off(app, monkeypatch):
    t = app.state._t
    monkeypatch.setenv("ECHO_TURN_API_AUTH", "0")
    assert _client(app).get("/api/me", headers=_h(tp.mint(t["harp"], HARP))).status_code == 401


def test_a_mutating_route_works_and_lands_as_the_requester(app):
    t = app.state._t
    c = _client(app)
    body = {"slug": "acme_expense", "display_name": "Acme Expense", "kind": "api_key",
            "identity_mode": "org", "category": "Finance"}
    r = c.post("/api/org/apps", headers=_h(tp.mint(t["harp"], HARP)), json=body)
    assert r.status_code in (200, 201), r.text
    from neo.domain import org_apps
    assert org_apps.get_spec("acme_expense")
    assert org_apps._owner_of("acme_expense") == HARP


def test_the_call_is_audited_once_per_task_and_path(app):
    t = app.state._t
    c = _client(app)
    tok = tp.mint(t["harp"], HARP)
    for _ in range(3):
        c.get("/api/me", headers=_h(tok))
    rows = [r for r in t["base"].list_turn_audit(event="turn_api_auth")]
    assert len(rows) == 1
    assert rows[0]["requester"] == HARP and rows[0]["task_number"] == t["harp"]
    assert rows[0]["detail"] == "GET /api/me"


def test_resolve_signs_in_with_the_stores_role_never_wider(app):
    # /api/me re-reads the role from the users table, so it cannot catch a
    # widened session role — pin resolve() itself: the injected identity is
    # the requester's OWN row and role, verbatim.
    t = app.state._t
    from neo.web import turn_auth
    tok = tp.mint(t["harp"], HARP)
    scope = {"type": "http", "method": "GET", "path": "/api/me", "client": LOOP,
             "headers": [(tp.HEADER.lower().encode(), tok.encode())], "app": app}
    user = turn_auth.resolve(scope)
    assert user is not None
    assert user["email"] == HARP
    assert user["role"] == "member"


def test_only_api_paths_are_eligible():
    from neo.web import turn_auth
    scope = {"type": "http", "path": "/app/", "client": LOOP,
             "headers": [(b"x-neo-turn-token", b"v1.x.y")]}
    assert turn_auth.resolve(scope) is None


def test_is_loopback_rule():
    from neo.web import turn_auth
    assert turn_auth.is_loopback({"client": ("127.0.0.1", 1), "headers": []})
    assert turn_auth.is_loopback({"client": ("::1", 1), "headers": []})
    assert not turn_auth.is_loopback({"client": ("10.0.0.1", 1), "headers": []})
    assert not turn_auth.is_loopback({"client": ("127.0.0.1", 1),
                                      "headers": [(b"x-real-ip", b"1.2.3.4")]})
    assert not turn_auth.is_loopback({"client": None, "headers": []})
