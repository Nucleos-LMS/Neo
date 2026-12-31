"""Free personal accounts: sign-up by code, onboarding, BYOK,
invites, and the payer rule.

THE RULE: inside an org the org's ai_billing_policy decides; outside one,
only the person's own seat or provider key ever pays. An org key is NEVER
billed for a personal account's turn, whatever the org policy says.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "test")

from neo.core import org_config as oc  # noqa: E402
from neo.core import personal_accounts as pa  # noqa: E402
from neo.core import providers  # noqa: E402
from neo.core import spawn_options as so  # noqa: E402
from neo.core.storage import Store  # noqa: E402

ADMIN = "boss@example.net"
SOLO = "sam@example.org"
SEAT = "sk-ant-oat01-" + "s" * 40
ENV_KEY = "sk-ant-api03-ENVKEY" + "e" * 20
OPENAI_ORG = "sk-ORGOPENAI" + "o" * 30
OPENAI_MINE = "sk-MINEOPENAI" + "m" * 30


@pytest.fixture()
def store(tmp_path, monkeypatch):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", ENV_KEY)     # THE org key
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_ORG)     # org's OpenAI key
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setattr(oc, "_configured_db", None, raising=False)
    st = Store(db)
    st.upsert_user(ADMIN)
    st.set_user_role(ADMIN, "super_admin")
    oc.set(pa.SETTING, True, db=st)
    return st


def _env(**extra):
    return {"ANTHROPIC_API_KEY": ENV_KEY, "PATH": "/usr/bin", **extra}


def _no_org_key(env):
    blob = json.dumps(dict(env))
    assert ENV_KEY not in blob
    for name in so._KEY_ENV_NAMES:
        assert env.get(name, "") == ""


def _signup(store, ident, monkeypatch):
    sent = {}
    monkeypatch.setattr(pa, "_send_email_code", lambda e, c: sent.update(code=c))
    monkeypatch.setattr(pa, "_send_sms_code", lambda n, c: sent.update(code=c))
    pa.start_code(ident, db=store)
    return pa.verify_code(ident, sent["code"], store=store)["email"]


# ------------------------------------------------------- 1. no credential

@pytest.mark.parametrize("policy", ["seat_then_api_key", "api_key_only", "seat_only"])
def test_personal_without_credential_is_refused_never_org(store, monkeypatch, policy):
    oc.set("ai_billing_policy", policy, db=store)
    who = _signup(store, SOLO, monkeypatch)
    assert pa.is_personal(who, store)
    d = so.auth_env(_env(CLAUDE_CODE_OAUTH_TOKEN="sk-ant-oat01-parent"), who, store)
    env, meter = d
    assert meter == so.ONBOARDING_METER
    assert d.reason == so.REFUSE_PERSONAL_NO_CREDENTIAL
    _no_org_key(env)
    assert env.get("CLAUDE_CODE_OAUTH_TOKEN", "") == ""
    b = so.billing_block(who, store)
    assert b["state"] == so.ONBOARDING_METER and b["reason"] == "no_credential"
    assert "/app/onboarding" in b["message"]
    # Non-Anthropic providers never fall to the org's OpenAI key either.
    assert providers._api_key("openai", who) == ""
    assert providers.payer_for("openai", who) == f"byok:{who}"


def test_unreadable_personal_marker_refuses(store, monkeypatch):
    who = _signup(store, SOLO, monkeypatch)
    def boom(*a, **k):
        raise RuntimeError("db gone")
    monkeypatch.setattr(so, "_is_personal", boom)
    env, meter = so.auth_env(_env(), who, store)
    assert meter != so.API_METER
    _no_org_key(env)


# ------------------------------------------------------------ 2. own seat

def test_personal_with_seat_pays_with_seat(store, monkeypatch):
    oc.set("ai_billing_policy", "api_key_only", db=store)   # org says key; irrelevant
    who = _signup(store, SOLO, monkeypatch)
    store.set_seat_token(who, SEAT, label="t")
    env, meter = so.auth_env(_env(), who, store)
    assert meter == so.SEAT_METER
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == SEAT
    _no_org_key(env)
    assert so.billing_block(who, store) is None


def test_personal_parked_seat_does_not_fail_over_to_org(store, monkeypatch):
    import time
    who = _signup(store, SOLO, monkeypatch)
    store.set_seat_token(who, SEAT, label="t")
    store.mark_seat_exhausted(who, int(time.time()) + 3600, "rate limited")
    env, meter = so.auth_env(_env(), who, store)
    assert meter == so.ONBOARDING_METER
    _no_org_key(env)
    assert so.billing_block(who, store)["reason"] == "parked"


# ------------------------------------------------------------ 3. own BYOK

def test_personal_with_byok_pays_with_its_key(store, monkeypatch):
    who = _signup(store, SOLO, monkeypatch)
    pa.set_byok_key(who, "openai", OPENAI_MINE, db=store)
    assert providers._api_key("openai", who) == OPENAI_MINE   # not the org's
    assert providers.payer_for("openai", who) == f"byok:{who}"
    model = so.personal_byok_model(who, store)
    assert model in [r["id"] for r in providers.MODEL_CATALOG["openai"]]
    assert so.billing_block(who, store) is None               # may run, on its key
    # The Claude path is still refused: the key is not an Anthropic credential.
    env, meter = so.auth_env(_env(), who, store)
    assert meter == so.ONBOARDING_METER
    _no_org_key(env)
    # The key is stored sealed, never in clear.
    import sqlite3
    raw = sqlite3.connect(store.db_path).execute(
        "SELECT key_sealed FROM personal_ai_keys").fetchone()[0]
    assert OPENAI_MINE not in raw


def test_byok_refused_for_org_member_and_bad_shape(store, monkeypatch):
    store.upsert_user("pat@example.net")
    store.set_user_role("pat@example.net", "member")
    with pytest.raises(pa.SignupError):
        pa.set_byok_key("pat@example.net", "openai", OPENAI_MINE, db=store)
    who = _signup(store, SOLO, monkeypatch)
    with pytest.raises(pa.SignupError):
        pa.set_byok_key(who, "openai", "not-a-key", db=store)
    for prov in pa.key_providers():
        assert providers.MODEL_CATALOG.get(prov)   # never 'ready' with no model


# ----------------------------------------------------------- 4. org member

def test_org_member_gets_org_policy(store):
    member = "pat@example.net"
    store.upsert_user(member)
    store.set_user_role(member, "member")
    assert not pa.is_personal(member, store)
    env, meter = so.auth_env(_env(), member, store)
    assert meter == so.API_METER and env["ANTHROPIC_API_KEY"] == ENV_KEY
    oc.set("ai_billing_policy", "seat_only", db=store)
    env, meter = so.auth_env(_env(), member, store)
    assert meter == so.SEAT_REQUIRED_METER
    assert providers._api_key("openai", member) == OPENAI_ORG


# ------------------------------------------------- 5. invites email + phone

def test_invite_attaches_by_email_then_org_policy_applies(store, monkeypatch):
    who = _signup(store, SOLO, monkeypatch)
    inv = pa.create_invite(by=ADMIN, role="member", email=SOLO, store=store)
    assert [i["id"] for i in pa.pending_invites_for(who, db=store)] == [inv["id"]]
    out = pa.accept_invite(who, inv["id"], store=store)
    assert out["role"] == "member"
    assert not pa.is_personal(who, store)
    env, meter = so.auth_env(_env(), who, store)
    assert meter == so.API_METER                   # now the org's to decide
    with pytest.raises(pa.SignupError):            # single use
        pa.accept_invite(who, inv["id"], store=store)


def test_invite_attaches_by_phone(store, monkeypatch):
    who = _signup(store, "+1 415 555 0134", monkeypatch)
    assert who.endswith("@" + pa.PHONE_EMAIL_DOMAIN)
    inv = pa.create_invite(by=ADMIN, role="guest", phone="(415) 555-0134", store=store)
    assert [i["id"] for i in pa.pending_invites_for(who, db=store)] == [inv["id"]]
    assert pa.accept_invite(who, inv["id"], store=store)["role"] == "guest"


def test_invite_not_visible_to_someone_else(store, monkeypatch):
    who = _signup(store, SOLO, monkeypatch)
    inv = pa.create_invite(by=ADMIN, email="other@example.org", store=store)
    assert pa.pending_invites_for(who, db=store) == []
    with pytest.raises(pa.SignupError):
        pa.accept_invite(who, inv["id"], store=store)


def test_only_admins_invite(store, monkeypatch):
    who = _signup(store, SOLO, monkeypatch)
    with pytest.raises(PermissionError):
        pa.create_invite(by=who, email="x@example.org", store=store)


# ------------------------------------------------------------ sign-up gate

def test_signup_closed_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    st = Store(tmp_path / "s.db")
    assert pa.signup_enabled(st) is False
    with pytest.raises(pa.SignupError):
        pa.start_code(SOLO, db=st)


def test_code_cannot_take_over_existing_account(store, monkeypatch):
    monkeypatch.setattr(pa, "_send_email_code", lambda e, c: None)
    with pytest.raises(pa.SignupError):
        pa.start_code(ADMIN, db=store)


def test_wrong_code_and_attempt_cap(store, monkeypatch):
    sent = {}
    monkeypatch.setattr(pa, "_send_email_code", lambda e, c: sent.update(code=c))
    pa.start_code(SOLO, db=store)
    bad = "000000" if sent["code"] != "000000" else "111111"
    for _ in range(pa.MAX_ATTEMPTS):
        with pytest.raises(pa.SignupError):
            pa.verify_code(SOLO, bad, store=store)
    with pytest.raises(pa.SignupError):            # locked even with the right one
        pa.verify_code(SOLO, sent["code"], store=store)
    assert store.get_user(SOLO) is None


# ----------------------------------------------------------------- routes

@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "app.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.delenv("ECHO_PRIMARY_USER", raising=False)
    monkeypatch.delenv("VULCAN_ALLOWED_EMAILS", raising=False)
    monkeypatch.delenv("VULCAN_ALLOWED_DOMAINS", raising=False)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("OPENAI_API_KEY", OPENAI_ORG)
    import neo.web.app as m
    a = m.create_app()
    s = a.state.store
    s.upsert_user(ADMIN, "boss", "invite")
    s.set_user_role(ADMIN, "super_admin")
    from neo.web.routes import personal as routes
    for lim in (routes.START_LIMITER, routes.VERIFY_LIMITER):
        lim._hits.clear()
    return a


def _client(app):
    from starlette.testclient import TestClient
    return TestClient(app, base_url="https://testserver")


def test_routes_404_when_closed(app):
    c = _client(app)
    assert c.get("/signup").status_code == 404
    assert c.post("/auth/code/start", json={"identifier": SOLO}).status_code == 404
    assert "Create a free account" not in c.get("/login").text


def test_full_flow_over_http(app, monkeypatch):
    oc.set(pa.SETTING, True, db=app.state.store)
    sent = {}
    monkeypatch.setattr(pa, "_send_email_code", lambda e, c: sent.update(code=c))
    c = _client(app)
    assert "Create a free account" in c.get("/login").text
    assert c.get("/signup").status_code == 200
    assert c.post("/auth/code/start", json={"identifier": SOLO}).json()["ok"]
    r = c.post("/auth/code/verify", json={"identifier": SOLO, "code": sent["code"]})
    assert r.status_code == 200 and r.json()["next"] == "/app/onboarding"
    st = c.get("/api/me/onboarding").json()
    assert st["personal"] and st["state"] == "needs_credential"
    # A personal guest may open its own conversation.
    assert c.post("/api/tasks", json={"title": "hi"}).status_code != 403
    r = c.post("/api/me/ai-key", json={"provider": "openai", "api_key": OPENAI_MINE})
    assert r.status_code == 200 and r.json()["state"] == "ready_key"
    assert OPENAI_MINE not in r.text
    # Members can't create invites; the admin can.
    assert c.post("/api/org/invites", json={"email": SOLO}).status_code == 403
    inv = pa.create_invite(by=ADMIN, role="member", email=SOLO, store=app.state.store)
    invs = c.get("/api/me/invites").json()["invites"]
    assert [i["id"] for i in invs] == [inv["id"]]
    r = c.post(f"/api/me/invites/{inv['id']}/accept")
    assert r.status_code == 200 and r.json()["role"] == "member"
    assert c.get("/api/me/onboarding").json()["state"] == "member"


def test_signup_page_has_no_inline_script():
    """The app CSP is script-src 'self': an inline <script> on /signup is
    silently blocked and the code step never appears (caught by the
    Playwright walk)."""
    import re
    root = Path(__file__).resolve().parents[3]
    html = (root / "neo/web/templates/signup.html").read_text()
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html)
    assert (root / "neo/web/static/signup.js").is_file()
    css = (root / "neo/web/static/login.css").read_text()
    assert ".password-form[hidden]" in css


def test_store_double_without_db_path_does_not_refuse_members(store):
    """A store whose __getattr__ answers everything (db_path is a lambda) is
    not an unreadable marker: an org member must still be routed by the org
    policy, not refused (test_neo_env_rename's double)."""
    class _AnyStore:
        def __getattr__(self, name):
            return lambda *a, **k: None
    assert pa.is_personal("m@example.com", _AnyStore()) is False


def test_a_linked_address_is_the_account_it_is_linked_to(store, monkeypatch):
    """An address linked to somebody's account (an old employer's, say) opens
    their connections and saved logins. A code sent there must not sign in:
    whoever holds that old mailbox would become an admin's second self."""
    old = "boss@old-employer.example"
    store.add_alias(old, ADMIN, source="self-link")
    sent = []
    monkeypatch.setattr(pa, "_send_email_code", lambda e, c: sent.append(c))
    with pytest.raises(pa.SignupError, match="usual sign-in"):
        pa.start_code(old, db=store)
    assert sent == [] and store.get_user(old) is None


def test_a_code_asked_for_before_the_link_does_not_sign_in_after_it(store, monkeypatch):
    old, sent = "boss@old-employer.example", {}
    monkeypatch.setattr(pa, "_send_email_code", lambda e, c: sent.update(code=c))
    pa.start_code(old, db=store)
    store.add_alias(old, ADMIN, source="self-link")
    with pytest.raises(pa.SignupError, match="usual sign-in"):
        pa.verify_code(old, sent["code"], store=store)
    assert store.get_user(old) is None


def test_an_invite_ends(store, monkeypatch):
    """A mistyped number, or one that a phone company gives to somebody else,
    must not open the workspace to a stranger years later."""
    who = _signup(store, SOLO, monkeypatch)
    inv = pa.create_invite(by=ADMIN, role="member", email=SOLO, store=store)
    assert [i["id"] for i in pa.pending_invites_for(who, db=store)] == [inv["id"]]
    monkeypatch.setattr(pa, "_now", lambda: inv["created_at"] + 31 * 86400)
    assert pa.pending_invites_for(who, db=store) == []
    with pytest.raises(pa.SignupError):
        pa.accept_invite(who, inv["id"], store=store)
    assert store.get_user(who)["role"] == "guest"


@pytest.mark.parametrize("gone", ["demoted", "removed"])
def test_an_invite_from_somebody_no_longer_an_admin_is_closed(store, monkeypatch, gone):
    other = "second@example.net"
    store.upsert_user(other)
    store.set_user_role(other, "super_admin")
    who = _signup(store, SOLO, monkeypatch)
    inv = pa.create_invite(by=other, role="member", email=SOLO, store=store)
    if gone == "demoted":
        store.set_user_role(other, "member")
    else:
        store.remove_user(other)
    with pytest.raises(pa.SignupError):
        pa.accept_invite(who, inv["id"], store=store)
    assert store.get_user(who)["role"] == "guest" and pa.is_personal(who, store)


def test_a_phone_whose_account_is_linked_to_somebody_does_not_sign_in(store, monkeypatch):
    number = "+1 415 555 0134"
    who = _signup(store, number, monkeypatch)
    store.add_alias(who, ADMIN, source="self-link")
    sent = []
    monkeypatch.setattr(pa, "_send_sms_code", lambda n, c: sent.append(c))
    with pytest.raises(pa.SignupError, match="usual sign-in"):
        pa.start_code(number, db=store)
    assert sent == []


@pytest.mark.parametrize("held", ['{"cut off', '["not", "links"]'])
def test_a_damaged_list_of_linked_addresses_stops_sign_up(store, monkeypatch, held):
    """Taken for an empty list, it would let a linked address in as a stranger."""
    from neo.core import connections
    f = connections._identity_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(held)
    sent = []
    monkeypatch.setattr(pa, "_send_email_code", lambda e, c: sent.append(c))
    with pytest.raises(pa.SignupError, match="not working right now"):
        pa.start_code(SOLO, db=store)
    assert sent == []


def test_an_outside_members_invite_ends_with_the_super_admins_rights(store, monkeypatch):
    """A plain admin may not invite an outsider as a member, so an invite one
    sent before losing the super admin role stops working too."""
    other = "second@example.net"
    store.upsert_user(other)
    store.set_user_role(other, "super_admin")
    who = _signup(store, SOLO, monkeypatch)
    inv = pa.create_invite(by=other, role="member", email=SOLO, store=store)
    ok = pa.create_invite(by=other, role="guest", email=SOLO, store=store)
    store.set_user_role(other, "admin")
    assert [i["id"] for i in pa.pending_invites_for(who, db=store)] == [ok["id"]]
    with pytest.raises(pa.SignupError):
        pa.accept_invite(who, inv["id"], store=store)


def test_a_removed_person_does_not_return_through_the_invites_other_half(store, monkeypatch):
    number = "+1 415 555 0134"
    pa.create_invite(by=ADMIN, role="member", email=SOLO, phone=number, store=store)
    first = _signup(store, SOLO, monkeypatch)
    store.remove_user(first)
    again = _signup(store, number, monkeypatch)
    assert pa.pending_invites_for(again, db=store) == []
    # Asked back by an admin, they can come back.
    inv = pa.create_invite(by=ADMIN, role="member", email=SOLO, phone=number, store=store)
    assert inv["id"] in [i["id"] for i in pa.pending_invites_for(again, db=store)]
