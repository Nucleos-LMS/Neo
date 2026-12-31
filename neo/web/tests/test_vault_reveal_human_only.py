"""Reveal is HUMAN-ONLY.

The vault entry detail view's eye button rides POST /api/vault/{id}/reveal.
That route hands back plaintext, so it must answer only a person's own
signed-in browser. A loopback turn carrying X-Neo-Turn-Token is signed in as
its requester by neo/web/turn_auth.py for every other /api route; here it
must be refused, because a turn is a model-driven process and the model must
never see a password. The redacted list stays open to the turn (no secret
rides on it).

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
pytest.importorskip("cryptography")

from fastapi.testclient import TestClient  # noqa: E402

from neo.core import turn_principal as tp  # noqa: E402

ALEX = "alex@example.com"
LOOP = ("127.0.0.1", 51000)
JSON = {"accept": "application/json"}
SECRET = "synthetic-Pw-0xC0FFEE"


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "reveal-human.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", ALEX)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    monkeypatch.delenv("NEO_TURN_API_AUTH", raising=False)
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    from cryptography.fernet import Fernet
    (creds / "vault_master.key").write_bytes(Fernet.generate_key())
    (creds / "vault_enabled.flag").write_text("")
    from neo.web import turn_auth
    turn_auth._AUDITED.clear()
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    st = a.state.store
    base = getattr(st, "_base", None) or st
    base.add_invited_user(ALEX, role="super_admin")
    base.set_user_role(ALEX, "super_admin")
    tn, _ = base.get_or_create_task(thread_ts="web-v", session_uuid="u1", conversation_id=None,
                                    local_task_id="web-v", user_message="vault",
                                    now=1000, task_kind="dm_claude", owner_email=ALEX)
    from neo.core import vault
    eid = vault.add_entry("Acme", "login", url="https://acme.example",
                          username="alex", password=SECRET, owner=ALEX)["id"]
    a.state._t = {"task": tn, "eid": eid}
    return a


class _FakeOAuthClient:
    async def authorize_access_token(self, request):
        return {"userinfo": {"email": ALEX, "name": "Alex"}}


class _FakeOAuth:
    def create_client(self, name):
        return _FakeOAuthClient()


def _turn_headers(app):
    return {**JSON, tp.HEADER: tp.mint(app.state._t["task"], ALEX)}


def test_a_turn_token_cannot_reveal(app, monkeypatch):
    c = TestClient(app, base_url="http://127.0.0.1:8443", client=LOOP)
    eid = app.state._t["eid"]
    # The token IS accepted as the requester (the redacted list answers)...
    listed = c.get("/api/vault", headers=_turn_headers(app))
    assert listed.status_code == 200, listed.text
    assert [e["id"] for e in listed.json()["entries"]] == [eid]
    assert SECRET not in listed.text
    # ...but reveal is refused, and no plaintext rides on the refusal.
    r = c.post(f"/api/vault/{eid}/reveal", headers=_turn_headers(app))
    assert r.status_code == 403, r.text
    assert r.json()["error"] == "human_tap_only"
    assert SECRET not in r.text
    with monkeypatch.context() as m:        # and the route says so itself, were it ever off that list
        from neo.web import turn_auth, turn_routes
        m.setattr(turn_auth, "HUMAN_TAP_ROUTES", ())
        m.setattr(turn_routes, "rule", lambda *a: "free")
        m.setattr(turn_routes, "judge", lambda *a: "free")
        m.setattr(turn_routes, "depends", lambda *a: False)
        r = c.post(f"/api/vault/{eid}/reveal", headers=_turn_headers(app))
    assert r.status_code == 403 and r.json()["error"] == "human_only", r.text
    assert SECRET not in r.text


def test_the_owner_browser_still_reveals(app):
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth()
    assert c.get("/auth/google/callback?code=x", follow_redirects=False).status_code == 302
    r = c.post(f"/api/vault/{app.state._t['eid']}/reveal", headers=JSON)
    assert r.status_code == 200, r.text
    assert r.json()["entry"]["password"] == SECRET
