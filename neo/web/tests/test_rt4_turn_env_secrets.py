"""Turn env secrets and human taps.

(a) A member's NON-Claude turn on the router-refused path (no seat, no org
    key) used to get ``credential_free_env(os.environ)``: the whole service env
    minus Claude creds, so its bash held VULCAN_SESSION_SECRET and every
    provider key, and NO turn token. It now gets the normal turn env.
(b) A super-admin turn kept VULCAN_SESSION_SECRET (sign a cookie for anyone),
    and a request carrying a turn token AND a cookie skipped the human-tap
    gate. Signing secrets are now withheld from every turn, and the gate
    refuses any token-bearing request on a tap route, cookie or not.
(c) When the org pays, ANTHROPIC_API_KEY carried the real org key into the
    non-Claude turn's bash env. The tool env now blanks every Claude cred.

Paths are relative to this file: the promotion gate runs the suite in a
detached worktree.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import agent_loop, engine, spawn_options  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402

SECRET = "rt4-session-secret-not-prod"
APPROVAL = "rt4-approval-secret-not-prod"
OPENAI = "sk-rt4-openai-not-real"
ORGKEY = "rt4-fake-org-meter-key-not-real"
MEMBER = "harp@example.com"
ADMIN = "alex@example.com"


@pytest.fixture
def svc_env(monkeypatch, tmp_path):
    """A service env that carries every secret an attacker would go after."""
    monkeypatch.setenv("VULCAN_SESSION_SECRET", SECRET)
    monkeypatch.setenv("ECHO_APPROVAL_SECRET", APPROVAL)
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI)
    monkeypatch.setenv("ANTHROPIC_API_KEY", ORGKEY)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-rt4-not-real")
    monkeypatch.setenv("NEO_AUTORECORD", "0")
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.delenv("ECHO_TURN_TOKEN", raising=False)
    return tmp_path


def _router_refuses(monkeypatch):
    def refuse(*a, **k):
        raise spawn_options.Unauthorized(spawn_options.REFUSE_NO_ORG_KEY)
    monkeypatch.setattr(spawn_options, "sdk_env", refuse)


def _org_pays(monkeypatch):
    """What _org hands back: the service env with the org key in it."""
    import os

    def pay(*a, **k):
        env = dict(os.environ)
        env["ANTHROPIC_API_KEY"] = ORGKEY
        env["CLAUDE_CODE_OAUTH_TOKEN"] = ""
        return env
    monkeypatch.setattr(spawn_options, "sdk_env", pay)


def _bash(env, ws, name):
    out = agent_loop._exec_bash({"command": f'printf "[%s]" "${{{name}:-}}"'}, ws, env)
    assert out.startswith("exit=0"), out
    return out.split("\n", 1)[1]


def _as(monkeypatch, super_admin: bool):
    monkeypatch.setattr(engine, "_is_super_admin", lambda *a, **k: super_admin)


# --- (a) ---------------------------------------------------------------------

def test_member_non_claude_turn_router_refused_has_token_and_no_secrets(svc_env, monkeypatch):
    _router_refuses(monkeypatch)
    _as(monkeypatch, False)
    env = agent_loop._turn_env(MEMBER, None, 42, svc_env)
    p = tp.verify(env.get("NEO_TURN_TOKEN"), secret=SECRET.encode())
    assert p and int(p["task_number"]) == 42 and p["requester"] == MEMBER
    assert env.get("NEO_TASK_NUMBER") == "42"
    for name in ("VULCAN_SESSION_SECRET", "ECHO_APPROVAL_SECRET", "OPENAI_API_KEY",
                 "SLACK_BOT_TOKEN", "ANTHROPIC_API_KEY"):
        assert env.get(name, "") == "", name
        assert _bash(env, svc_env, name) == "[]", name


def test_engine_still_raises_for_claude_callers_when_router_refuses(svc_env, monkeypatch):
    _router_refuses(monkeypatch)
    with pytest.raises(spawn_options.Unauthorized):
        engine._turn_env(requester=MEMBER, store=None, task_number=42, workspace=svc_env)


def test_builder_failure_fallback_is_scrubbed_not_the_service_env(svc_env, monkeypatch):
    def boom(**k):
        raise RuntimeError("engine unavailable")
    monkeypatch.setattr(engine, "_turn_env", boom)
    env = agent_loop._turn_env(MEMBER, None, 42, svc_env)
    assert tp.verify(env.get("NEO_TURN_TOKEN"), secret=SECRET.encode())
    for name in ("VULCAN_SESSION_SECRET", "OPENAI_API_KEY", "SLACK_BOT_TOKEN",
                 "ANTHROPIC_API_KEY"):
        assert env.get(name, "") == "", name


# --- (b) ---------------------------------------------------------------------

def test_super_admin_turn_env_lacks_signing_secrets(svc_env, monkeypatch):
    _org_pays(monkeypatch)
    _as(monkeypatch, True)
    env = engine._turn_env(requester=ADMIN, store=object(), task_number=7,
                           workspace=svc_env)
    for name in spawn_options.TURN_WITHHELD_SIGNING_SECRETS:
        assert env.get(name) == "", name
    # The service posts to Slack for the turn; the key stays with it.
    for name in spawn_options.TURN_WITHHELD_SEND_KEYS:
        assert env.get(name) == "", name
    assert {"TWILIO_AUTH_TOKEN", "VAPID_PRIVATE_KEY"} <= set(spawn_options.TURN_WITHHELD_SEND_KEYS)
    # Still the unrestricted env otherwise: this is the super-admin path.
    assert env.get("OPENAI_API_KEY") == OPENAI
    assert tp.verify(env.get("NEO_TURN_TOKEN"), secret=SECRET.encode())


def test_super_admin_tool_env_lacks_session_secret_in_bash(svc_env, monkeypatch):
    _org_pays(monkeypatch)
    _as(monkeypatch, True)
    env = agent_loop._turn_env(ADMIN, object(), 7, svc_env)
    assert _bash(env, svc_env, "VULCAN_SESSION_SECRET") == "[]"
    assert _bash(env, svc_env, "ECHO_APPROVAL_SECRET") == "[]"


# --- (c) ---------------------------------------------------------------------

@pytest.mark.parametrize("super_admin", [False, True])
def test_agent_loop_bash_env_lacks_org_key_when_org_pays(svc_env, monkeypatch, super_admin):
    _org_pays(monkeypatch)
    _as(monkeypatch, super_admin)
    who = ADMIN if super_admin else MEMBER
    env = agent_loop._turn_env(who, object(), 9, svc_env)
    assert env.get("ANTHROPIC_API_KEY") == ""
    assert _bash(env, svc_env, "ANTHROPIC_API_KEY") == "[]"
    assert tp.verify(env.get("NEO_TURN_TOKEN"), secret=SECRET.encode())


# --- (b) the human-tap gate with a cookie ------------------------------------

pytest.importorskip("authlib")


class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "rt4-taps.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ADMIN},{MEMBER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path / "workspaces"))
    monkeypatch.setenv("ECHO_PRIMARY_USER", ADMIN)
    monkeypatch.setenv("NEO_ALLOW_ANY_BRANCH", "1")
    monkeypatch.delenv("ECHO_TURN_API_AUTH", raising=False)
    from neo.web import turn_auth
    turn_auth._AUDITED.clear()
    import neo.web.app as vulcan_app_mod
    a = vulcan_app_mod.create_app()
    st = a.state.store
    base = getattr(st, "_base", None) or st
    base.add_invited_user(ADMIN, role="super_admin")
    base.set_user_role(ADMIN, "super_admin")
    tn, _ = base.get_or_create_task(thread_ts="web-rt4", session_uuid="u1",
                                    conversation_id=None, local_task_id="web-rt4",
                                    user_message="rt4", now=1000, task_kind="dm_claude",
                                    owner_email=ADMIN)
    a.state._tn = tn
    return a


def _signed_in(app):
    from fastapi.testclient import TestClient
    c = TestClient(app, base_url="https://127.0.0.1:8443", client=("127.0.0.1", 51000))
    app.state.oauth = _FakeOAuth({"email": ADMIN, "name": "Alex"})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    # The cookie really signs the client in (https_only cookie: https base).
    me = c.get("/api/me", headers={"accept": "application/json"})
    assert me.status_code == 200 and ADMIN in me.text, (me.status_code, me.text[:200])
    return c


def _refused(r):
    return r.status_code == 403 and (r.json() or {}).get("error") == "human_tap_only"


@pytest.mark.parametrize("header", ["X-Neo-Turn-Token", "X-Echo-Turn-Token",
                                    "X-Neo-Job-Token"])
def test_turn_token_plus_valid_cookie_on_human_tap_route_is_403(app, header):
    c = _signed_in(app)
    tok = tp.mint(app.state._tn, ADMIN)
    for path in ("/api/selfmod/promote", "/api/connections/borrow-requests/3/approve"):
        r = c.post(path, headers={"accept": "application/json", header: tok},
                   json={"branch": "selfmod/x", "sha": "0" * 40})
        assert _refused(r), (header, path, r.status_code, r.text)


def test_cookie_alone_is_not_refused_as_a_turn(app):
    c = _signed_in(app)
    r = c.post("/api/selfmod/promote", headers={"accept": "application/json"},
               json={"branch": "selfmod/x", "sha": "0" * 40})
    assert not _refused(r), r.text
