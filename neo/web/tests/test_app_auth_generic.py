"""Generic record-driven OAuth (/auth/<slug>) + Slack as a shipped app record.

Slice S1 of Slack de-hardcoding. Pins BEHAVIOUR PARITY with the
deleted committed registry row and neo/web/routes/slack.py:

  * the slack record resolves to the same Integration fields the row had
    (connections paths, identity, per_user_only, actions, setup recipe);
  * the stored token blob is key-for-key what the old _persist_token wrote;
  * /auth/slack/start builds the same authorize URL; /auth/slack/callback
    (owned by auth_router) is delegated to the generic engine and persists
    into the signed-in user's own vault;
  * the seed is idempotent, keeps a human edit, never resurrects a removal,
    and still resolves when state.db is unreadable;
  * a record can never choose its route, client file or a non-https URL.
"""
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient
from neo.web.tests.press_connect import agree  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

SUPER = "alex@example.com"
BLAIR = "blair@example.com"

# The deleted committed row (integrations_registry.py); only its note is new, since
# an admin now sets up the Slack app on screen.
OLD_ROW = dict(
    slug="slack", identity_mode="personal", per_user_only=True,
    display_name="Slack (search + your DMs)", kind="oauth",
    category="Productivity", icon="slack",
    token_file="slack_user_token.json", flag_file="slack_enabled.flag",
    oauth_client_file="slack_oauth_client.json",
    start_route="/auth/slack/start",
    actions=("connect", "pause", "enable", "disconnect"),
    note="User token (xoxp) for Slack search + reading your own "
         "conversations. The Slack app itself (its bot and app-level token) is set up "
         "once for everyone by an admin and is separate from this.",
)
OLD_SETUP_KEYS = ("client_id", "client_secret", "redirect_uri")
OLD_SCOPES = ("search:read", "chat:write", "im:history", "im:read", "im:write",
              "mpim:history", "mpim:read", "groups:history", "groups:read",
              "channels:history", "channels:read", "users:read",
              "users:read.email")


def _old_persist(token, email, now):
    """neo/web/routes/slack.py::_persist_token's blob, verbatim logic."""
    authed = token.get("authed_user") or {}
    team = token.get("team") or {}
    user_token = authed.get("access_token")
    persist = {
        "access_token": user_token, "user_token": user_token,
        "token_type": authed.get("token_type", "user"), "issued_at": now,
        "scope": authed.get("scope", ""), "user_scope": authed.get("scope", ""),
        "authed_user_id": authed.get("id"), "team_id": team.get("id"),
        "team_name": team.get("name"), "app_id": token.get("app_id"),
        "vault_owner": (email or "").strip().lower() or None,
    }
    if token.get("access_token"):
        persist["bot_token"] = token["access_token"]
        persist["bot_scope"] = token.get("scope", "")
    if authed.get("expires_in"):
        persist["expires_at"] = now + int(authed["expires_in"])
    if authed.get("refresh_token"):
        persist["refresh_token"] = authed["refresh_token"]
    return persist


@pytest.fixture
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.delenv("SLACK_USER_TOKEN_PATH", raising=False)
    monkeypatch.delenv("SLACK_FLAG_PATH", raising=False)
    from neo.domain import app_seed
    app_seed._attempted.clear()
    app_seed._ensured.clear()
    return creds


# --- record == the old row ---------------------------------------------------

def test_slack_record_resolves_to_the_old_row(env):
    from neo.core import integrations_registry as reg
    assert all(i.slug != "slack" for i in reg.REGISTRY)  # no committed row
    ig = reg.get_integration("slack")
    assert ig is not None
    for k, v in OLD_ROW.items():
        assert getattr(ig, k) == v, k
    r = reg.setup_recipe(ig)
    assert r["credential_file"] == "slack_oauth_client.json"
    assert tuple(r["credential_keys"]) == OLD_SETUP_KEYS
    assert r["manifest"] is True
    assert r["console_url"] == "https://api.slack.com/apps"
    assert len(r["steps"]) == 6
    assert any(i.slug == "slack" for i in reg.all_integrations())


def test_connections_paths_unchanged(env):
    from neo.core import connections
    assert connections.identity_mode("slack") == "personal"
    assert connections._per_user_only("slack") is True
    assert connections.token_path(BLAIR, "slack") == \
        env / "users" / BLAIR / "slack_user_token.json"
    assert connections.flag_path(BLAIR, "slack") == \
        env / "users" / BLAIR / "slack_enabled.flag"


def test_existing_grant_keeps_working(env):
    """A box that already had Slack connected: the token file on disk is
    found and reads connected through the record path."""
    from neo.core import integrations_registry as reg
    d = env / "users" / BLAIR
    d.mkdir(parents=True)
    (d / "slack_user_token.json").write_text(json.dumps(
        {"access_token": "xoxp-blair", "scope": "search:read,chat:write"}))
    (d / "slack_enabled.flag").touch()
    (env / "slack_oauth_client.json").write_text(json.dumps({"client_id": "1"}))
    st = reg.status_for(reg.get_integration("slack"), user=BLAIR)
    assert st["status"] == "connected"
    assert st["token_present"] is True and st["flag_present"] is True


def test_manifest_user_scopes_cover_the_record(env):
    from neo.domain import app_seed, app_setup
    scopes = app_seed.seeds()["slack"]["spec"]["oauth"]["scopes"]
    assert tuple(scopes) == OLD_SCOPES
    # the manifest template (S2: moved out of integrations_registry) must
    # grant every user scope the connect flow requests
    user = app_setup.manifest_values("slack", "oauth_config", "scopes", "user")
    assert user and set(scopes) <= set(user)


# --- token blob + authorize/exchange parity ---------------------------------

@pytest.mark.parametrize("resp", [
    {"ok": True, "app_id": "A1", "team": {"id": "T1", "name": "Acme"},
     "authed_user": {"id": "U1", "scope": "search:read,chat:write",
                     "access_token": "xoxp-1", "token_type": "user"}},
    {"ok": True, "app_id": "A1", "team": {"id": "T1", "name": "Acme"},
     "authed_user": {"id": "U1", "scope": "search:read",
                     "access_token": "xoxp-1", "expires_in": 43200,
                     "refresh_token": "xoxe-1"}},
    {"ok": True, "access_token": "xoxb-9", "scope": "chat:write",
     "team": {"id": "T1"}, "authed_user": {"id": "U1", "access_token": "xoxp-2"}},
])
def test_token_blob_matches_old_persist(env, resp):
    from neo.domain import app_auth, app_seed
    block = app_seed.seeds()["slack"]["spec"]["oauth"]
    now = int(time.time())
    assert app_auth.response_problem(block, resp) is None
    assert app_auth.token_blob(block, resp, " Blair@Example.com ", now) == \
        _old_persist(resp, " Blair@Example.com ", now)


def test_response_failures(env):
    from neo.domain import app_auth, app_seed
    block = app_seed.seeds()["slack"]["spec"]["oauth"]
    assert "invalid_code" in app_auth.response_problem(
        block, {"ok": False, "error": "invalid_code"})
    assert "access_token" in app_auth.response_problem(
        block, {"ok": True, "access_token": "xoxb-only"})


def test_authorize_url_and_exchange_match_old_flow(env, monkeypatch):
    from neo.domain import app_auth, app_seed
    block = app_seed.seeds()["slack"]["spec"]["oauth"]
    client = {"client_id": "1.2", "client_secret": "s",
              "redirect_uri": "https://x.example/auth/slack/callback"}
    url = urlparse(app_auth.authorize_url("slack", block, client, "ST", "https://o"))
    assert f"{url.scheme}://{url.netloc}{url.path}" == \
        "https://slack.com/oauth/v2/authorize"
    q = parse_qs(url.query)
    assert q == {"client_id": ["1.2"], "user_scope": [",".join(OLD_SCOPES)],
                 "redirect_uri": [client["redirect_uri"]], "state": ["ST"]}
    # the old config key user_scopes still overrides
    q2 = parse_qs(urlparse(app_auth.authorize_url(
        "slack", block, dict(client, user_scopes=["a", "b"]), "S", "o")).query)
    assert q2["user_scope"] == ["a,b"]

    seen = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"ok": true}'

    def _urlopen(req, timeout=0):
        seen["url"] = req.full_url
        seen["form"] = parse_qs(req.data.decode())
        return _Resp()

    monkeypatch.setattr(app_auth.net_reach, "urlopen", _urlopen)
    assert app_auth.exchange_code("slack", block, client, "C", "o") == {"ok": True}
    assert seen["url"] == "https://slack.com/api/oauth.v2.access"
    assert seen["form"] == {"client_id": ["1.2"], "client_secret": ["s"],
                            "code": ["C"], "redirect_uri": [client["redirect_uri"]]}


# --- routes ------------------------------------------------------------------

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
def client(env, monkeypatch):
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{SUPER},{BLAIR}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as m
    app = m.create_app()
    c = TestClient(app, base_url="https://testserver")
    c.app_ref = app
    return c


def _login(c, email):
    c.app_ref.state.oauth = _FakeOAuth({"email": email, "name": "x"})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text  # login provider NOT delegated


def test_start_unconfigured_routes_to_wizard(client):
    _login(client, BLAIR)
    r = client.get("/auth/slack/start", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/app/integrations?setup=slack#setup-wizard"


def test_unknown_slug_404s(client):
    _login(client, BLAIR)
    assert client.get("/auth/nope_app/start").status_code == 404
    assert client.get("/auth/nope_app/callback?code=x").status_code == 404


def test_hand_written_provider_start_still_wins(client):
    from neo.web.tests.route_paths import mounted_paths  # noqa: WPS433
    paths = mounted_paths(client.app_ref)
    assert "/auth/notion/start" in paths and "/auth/{slug}/start" in paths
    order = [getattr(r, "path", "") for r in client.app_ref.router.routes]
    assert order.index("/auth/notion/start") < order.index("/auth/{slug}/start")


def test_full_slack_round_trip(client, env, monkeypatch):
    (env / "slack_oauth_client.json").write_text(json.dumps({
        "client_id": "1.2", "client_secret": "s",
        "redirect_uri": "https://testserver/auth/slack/callback"}))
    _login(client, BLAIR)
    r = client.get("/auth/slack/start", follow_redirects=False)
    assert r.status_code == 307
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]

    from neo.domain import app_auth
    monkeypatch.setattr(app_auth, "exchange_code", lambda *a, **k: {
        "ok": True, "app_id": "A1", "team": {"id": "T1", "name": "Acme <b>"},
        "authed_user": {"id": "U1", "scope": "search:read",
                        "access_token": "xoxp-blair"}})
    r = agree(client, f"/auth/slack/callback?code=C&state={state}")
    assert r.status_code == 200, r.text
    assert "Slack (search + your DMs) connected" in r.text
    assert "Acme &lt;b&gt;" in r.text and "Acme <b>" not in r.text
    tok = json.loads((env / "users" / BLAIR / "slack_user_token.json").read_text())
    assert tok["user_token"] == "xoxp-blair" and tok["vault_owner"] == BLAIR
    assert (env / "users" / BLAIR / "slack_enabled.flag").exists()
    # one-shot state: a replayed callback is refused
    assert client.get(f"/auth/slack/callback?code=C&state={state}").status_code == 400


# --- seed migration ----------------------------------------------------------

def test_seed_is_idempotent_keeps_edits_and_removals(env):
    from neo.domain import app_seed, org_apps
    assert app_seed.ensure("slack") == {"slack": "created"}
    assert app_seed.ensure("slack") == {"slack": "unchanged"}
    # a human edit (super admin) survives the next boot
    spec = org_apps.get_spec("slack")
    spec["note"] = "local wording"
    org_apps.add_app(spec, created_by=app_seed.SYSTEM_OWNER, visibility="org_guests")
    assert app_seed.ensure("slack") == {"slack": "edited"}
    assert org_apps.get_spec("slack")["note"] == "local wording"
    # a removal is never resurrected
    org_apps.remove_app("slack")
    assert app_seed.ensure("slack") == {"slack": "removed"}
    app_seed._attempted.clear()
    from neo.core import integrations_registry as reg
    assert reg.get_integration("slack") is None


def test_shipped_spec_resolves_when_db_unreadable(env, monkeypatch):
    from neo.domain import app_seed, org_apps

    def _boom(*a, **k):
        raise __import__("sqlite3").OperationalError("unable to open database")

    monkeypatch.setattr(org_apps, "get_spec", _boom)
    monkeypatch.setattr(org_apps, "_conn", _boom)
    ig = app_seed.resolve_missing("slack")
    assert ig is not None and ig.token_file == "slack_user_token.json"
    assert ig.per_user_only is True


# --- a record can't steer the engine ----------------------------------------

def _oauth_spec(**over):
    block = {"authorize_url": "https://p.example/authorize",
             "token_url": "https://p.example/token"}
    block.update(over.pop("oauth", {}))
    spec = {"slug": "acme_oauth", "display_name": "Acme", "kind": "oauth",
            "identity_mode": "personal", "oauth": block}
    spec.update(over)
    return spec


def test_validation_refuses_unsafe_records(env):
    from neo.domain import org_apps
    assert org_apps.validate_spec(_oauth_spec()) == []
    assert org_apps.validate_spec(_oauth_spec(oauth={"token_url": "http://p.example/t"}))
    assert org_apps.validate_spec(_oauth_spec(oauth={"authorize_url": "https://169.254.169.254/"}))
    assert org_apps.validate_spec(_oauth_spec(oauth={"redirect_uri": "https://evil"}))
    assert org_apps.validate_spec(_oauth_spec(slug="google"))
    assert org_apps.validate_spec(_oauth_spec(start_route="https://evil/x"))
    assert org_apps.validate_spec(_oauth_spec(oauth_client_file="slack_oauth_client.json"))
    assert org_apps.validate_spec(dict(_oauth_spec(), kind="api_key"))


def test_runtime_oauth_record_derives_route_and_client_file(env):
    from neo.core import integrations_registry as reg
    from neo.domain import org_apps
    org_apps.add_app(_oauth_spec(), created_by=SUPER, visibility="org")
    ig = reg.get_integration("acme_oauth")
    assert ig.start_route == "/auth/acme_oauth/start"
    assert ig.oauth_client_file == "acme_oauth_oauth_client.json"
    assert "connect" in ig.actions
    assert ig.token_file == "acme_oauth_token.json"


def test_persist_acl_targets_the_turn_account():
    """vault-acl-honesty: a deleted service account made every
    setfacl a silent no-op; the generic engine grants the live one."""
    from neo.core import paths, vault_acl
    from neo.domain import app_auth
    assert app_auth.ACL_READ_USER == vault_acl.TURN_ACCOUNT == paths.service_user()


def test_shipped_record_is_visible_to_everyone_like_the_row(env):
    """The committed row was resolvable by ANY requester (a Slack-only user
    with no web role included). The shipped record must be too — while a
    person's own private app stays private."""
    from neo.core import connections
    from neo.domain import app_seed, org_apps
    app_seed.ensure("slack")
    nobody = "no-role@elsewhere.example"
    assert org_apps.can_view("slack", nobody)
    connections._hidden_memo.clear()
    assert connections._app_hidden_from(nobody, "slack") is None
    # The RECORD is visible to everyone; the CREDENTIAL is not. Fail-closed
    # identity: a name that is not a Neo member gets
    # nothing, and says why; it never borrows the org's or the owner's.
    grant = connections.credentials_for(nobody, "slack", action="test")
    assert grant.deny_reason and grant.source == "none"
    assert grant.token_path is None
    # A Slack-only person the identity registry knows is a known person too.
    connections.register_identity("slack-only@elsewhere.example")
    known = connections.credentials_for("slack-only@elsewhere.example", "slack",
                                        action="test")
    assert "not a Neo member" not in (known.deny_reason or "")
    # A signed-in member (a users row) is not hidden from the shipped record
    # and is not refused by the identity gate.
    import sqlite3
    db = sqlite3.connect(str(env.parent / "state.db"))
    db.execute("CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, role TEXT)")
    db.execute("INSERT OR REPLACE INTO users (email, role) VALUES (?, 'member')",
               (BLAIR,))
    db.commit()
    db.close()
    connections._hidden_memo.clear()
    assert org_apps.can_view("slack", BLAIR)
    assert connections._app_hidden_from(BLAIR, "slack") is None
    member = connections.credentials_for(BLAIR, "slack", action="test")
    assert "not a Neo member" not in (member.deny_reason or "")
    assert "unresolved" not in (member.deny_reason or "")
    org_apps.add_app({"slug": "blair_private", "display_name": "B",
                      "kind": "api_key", "identity_mode": "personal",
                      "category": "Productivity"}, created_by=BLAIR)
    assert not org_apps.can_view("blair_private", nobody)
