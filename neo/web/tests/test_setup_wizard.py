"""New-org setup wizard (/api/setup + the /integrations super-admin section).

Pins:
  * super_admin-only gating (anonymous 401, member 403, super 200);
  * status rows carry identity_mode + recipe and flip `configured` when the
    oauth client file exists;
  * the rendered Slack manifest derives from the REAL prod app: bot scopes
    from the prod manifest frozen at S3 (the hand-synced
    manifest JSON it replaced), ALL bot.py-handled events, the user scopes
    the /auth/slack flow requests (superset check), and THIS org's templated
    redirect URL;
  * credential paste: shape validation rejects garbage (422, nothing
    written), a valid Slack client id/secret writes slack_oauth_client.json
    0600 with exactly the keys neo/domain/app_auth.py's load_client reads;
  * env-only integrations (ms_graph) refuse paste — the wizard never
    writes .env.
"""
import json
import os
import stat
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web.app import create_app  # noqa: E402

SUPER = "alex@example.com"
MEMBER = "kendall.example@example.com"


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
def creds(monkeypatch, tmp_path):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    return d


@pytest.fixture
def app(monkeypatch, tmp_path, creds):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "setup-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{SUPER},{MEMBER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://staging.neo.example.com")
    import neo.web.app as m
    return m.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email, role=None):
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    if role:
        # users-row upsert on login is gated behind VULCAN_MULTI_USER, so
        # create the DB row explicitly — the role check reads the DB.
        app.state.store.upsert_user(email, name=email.split("@")[0])
        app.state.store.set_user_role(email, role)


def test_routes_mounted(app):
    from .route_paths import mounted_paths

    paths = mounted_paths(app)
    assert "/api/setup/status" in paths
    assert "/api/setup/{slug}/manifest" in paths
    assert "/api/setup/{slug}/credentials" in paths


def test_gating_anonymous_and_member(client, app):
    assert client.get("/api/setup/status").status_code == 401
    _login(client, app, MEMBER, role="member")
    assert client.get("/api/setup/status").status_code == 403
    assert client.post("/api/setup/slack/manifest", json={}).status_code == 403
    assert client.post(
        "/api/setup/slack/credentials", json={"client_id": "1.1"}
    ).status_code == 403


def test_status_rows_for_super(client, app, creds):
    _login(client, app, SUPER, role="super_admin")
    r = client.get("/api/setup/status")
    assert r.status_code == 200
    data = r.json()
    rows = {row["slug"]: row for row in data["rows"]}
    slack = rows["slack"]
    assert slack["identity_mode"] == "personal"
    assert slack["has_recipe"] and slack["recipe"]["manifest"] is True
    assert slack["configured"] is False
    assert "client_id" in slack["recipe"]["credential_keys"]
    # api_key rows get an auto recipe (self-serve via rotate-key)
    assert rows["clickup"]["has_recipe"] is True
    assert rows["clickup"]["recipe"]["credential_file"] is None
    # writing the client file flips configured
    (creds / "slack_oauth_client.json").write_text("{}")
    rows2 = {row["slug"]: row
             for row in client.get("/api/setup/status").json()["rows"]}
    assert rows2["slack"]["configured"] is True


def test_manifest_derives_from_real_app_and_templates_org(client, app):
    _login(client, app, SUPER, role="super_admin")
    r = client.post("/api/setup/slack/manifest", json={})
    assert r.status_code == 200
    text = r.text
    # org-templated redirect (VULCAN_PUBLIC_URL)
    assert '"https://staging.neo.example.com/auth/slack/callback"' in text
    # real prod manifest facts (the file the template superseded, frozen)
    base = json.loads(
        (Path(__file__).resolve().parent
         / "frozen_s3" / "slack_app_manifest.json").read_text()
    )
    for scope in base["oauth_config"]["scopes"]["bot"]:
        assert f'"{scope}"' in text, f"bot scope {scope} missing"
    # every event bot.py handles is subscribed (incl. membership events the
    # checked-in prod manifest predates)
    for ev in ("app_mention", "message.im", "reaction_added",
               "reaction_removed", "member_joined_channel",
               "member_left_channel", "channel_left", "group_left"):
        assert f'"{ev}"' in text, f"bot event {ev} missing"
    # the user scopes the /auth/slack flow requests are all present
    from neo.domain import app_seed
    for scope in app_seed.seeds()["slack"]["spec"]["oauth"]["scopes"]:
        assert f'"{scope}"' in text, f"user scope {scope} missing"
    # send-as-user needs chat:write (slack_api.can_send_as_user gates on it)
    assert '"chat:write"' in text
    assert "socket_mode_enabled: true" in text


def test_manifest_404_for_recipeless_slug(client, app):
    _login(client, app, SUPER, role="super_admin")
    assert client.post("/api/setup/github/manifest", json={}).status_code == 404
    assert client.post("/api/setup/nope/manifest", json={}).status_code == 404


def test_credentials_rejects_garbage_and_writes_nothing(client, app, creds):
    _login(client, app, SUPER, role="super_admin")
    r = client.post("/api/setup/slack/credentials", json={
        "client_id": "not-a-client-id", "client_secret": "short",
    })
    assert r.status_code == 422
    body = r.json()
    assert body["ok"] is False and body["errors"]
    assert not (creds / "slack_oauth_client.json").exists()


def test_credentials_valid_slack_writes_0600_client_file(client, app, creds, monkeypatch):
    from neo.core import public_http

    from .slack_stand_in import Slack
    slack = Slack()
    monkeypatch.setattr(public_http, "open_same_host", slack.reach)
    _login(client, app, SUPER, role="super_admin")
    r = client.post("/api/setup/slack/credentials", json={
        "client_id": "1234567890.0987654321",
        "client_secret": "a" * 32,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["written"] == "slack_oauth_client.json"
    out = creds / "slack_oauth_client.json"
    assert out.exists()
    mode = stat.S_IMODE(out.stat().st_mode)
    assert mode == 0o600, oct(mode)
    blob = json.loads(out.read_text())
    # exactly the keys neo/domain/app_auth.py load_client / start flow read
    assert blob["client_id"] == "1234567890.0987654321"
    assert blob["client_secret"] == "a" * 32
    assert blob["redirect_uri"] == (
        "https://staging.neo.example.com/auth/slack/callback"
    )
    # the response never echoes the secret back
    assert "a" * 32 not in r.text
    slack.close()


def test_env_only_integration_refuses_paste(client, app, creds):
    _login(client, app, SUPER, role="super_admin")
    r = client.post("/api/setup/ms_graph/credentials", json={
        "client_id": "x" * 36, "client_secret": "y" * 20,
    })
    assert r.status_code == 400
    assert r.json()["error"] == "paste_not_supported"
    assert not (creds / "m365_oauth_client.json").exists()


def test_wizard_section_renders_for_super_only(client, app):
    _login(client, app, MEMBER, role="member")
    page = client.get("/integrations")
    assert page.status_code == 200
    assert 'id="setup-wizard"' not in page.text  # (My-devices reuses the header class)
    _login(client, app, SUPER, role="super_admin")
    page = client.get("/integrations")
    assert page.status_code == 200
    assert 'id="setup-wizard"' in page.text
    assert "Workspace setup" in page.text
    assert 'data-slug="slack"' in page.text


# --- Salesforce ---------------------------------------
#
# The registry row existed but nothing could ever produce a WORKING client
# file for a My Domain org: the generic oauth validator drops every key but
# client_id/client_secret/redirect_uri, and app_plugins/salesforce/connect.py reads
# login_base for both the authorize URL and the token endpoint.

SF_KEY = "3MVG9" + "k" * 80
SF_SECRET = "s" * 64


@pytest.fixture
def no_discovery(monkeypatch):
    """Keep the validator's live OIDC probe off the network.

    It fails CLOSED into a note (never an error), so the shape assertions
    below are about the validator, not about egress from the test box.
    """
    def _boom(*a, **k):
        raise OSError("no egress in tests")
    monkeypatch.setattr("neo.domain.app_plugins.salesforce.setup_check.net_reach.urlopen", _boom)


def _post_sf(client, **fields):
    body = {"client_id": SF_KEY, "client_secret": SF_SECRET}
    body.update(fields)
    return client.post("/api/setup/salesforce/credentials", json=body)


def test_salesforce_my_domain_survives_into_the_client_file(
    client, app, creds, no_discovery
):
    """The regression: login_base must reach the file, and the file must
    drive salesforce.py's authorize/token URLs at that My Domain."""
    _login(client, app, SUPER, role="super_admin")
    r = _post_sf(client, login_base="acme.my.salesforce.com")
    assert r.status_code == 200, r.text
    blob = json.loads((creds / "salesforce_oauth_client.json").read_text())
    assert blob["login_base"] == "https://acme.my.salesforce.com"  # normalized
    assert blob["client_id"] == SF_KEY
    assert blob["redirect_uri"] == (
        "https://staging.neo.example.com/auth/salesforce/callback"
    )
    assert SF_SECRET not in r.text  # never echoed back

    # the real consumer of this file agrees it points at the My Domain
    from neo.domain.app_plugins.salesforce import connect as sf
    assert sf._authorize_url(blob) == (
        "https://acme.my.salesforce.com/services/oauth2/authorize"
    )
    assert sf._token_url(blob) == (
        "https://acme.my.salesforce.com/services/oauth2/token"
    )


def test_salesforce_without_my_domain_defaults_to_shared_login_host(
    client, app, creds, no_discovery
):
    _login(client, app, SUPER, role="super_admin")
    r = _post_sf(client)
    assert r.status_code == 200, r.text
    blob = json.loads((creds / "salesforce_oauth_client.json").read_text())
    # omitted, not blanked — salesforce.py's `or DEFAULT_LOGIN_BASE` stays
    # the single source of the default
    assert "login_base" not in blob
    from neo.domain.app_plugins.salesforce import connect as sf
    assert sf._authorize_url(blob).startswith("https://login.salesforce.com/")
    assert any("login.salesforce.com" in n for n in r.json()["notes"])


@pytest.mark.parametrize("bad", [
    "evil.example.com",                       # not Salesforce at all
    "http://acme.my.salesforce.com",          # downgraded scheme
    "https://acme.my.salesforce.com/path",    # host-plus-path
    "https://salesforce.com.evil.example",    # suffix-confusion
])
def test_salesforce_rejects_a_non_salesforce_login_host(
    client, app, creds, no_discovery, bad
):
    """login_base decides where the Consumer Secret is POSTed, so an
    unvalidated host would be a credential-exfiltration primitive."""
    _login(client, app, SUPER, role="super_admin")
    r = _post_sf(client, login_base=bad)
    assert r.status_code == 422, r.text
    assert not (creds / "salesforce_oauth_client.json").exists()


def test_salesforce_rejects_garbage_and_mismatched_callback(
    client, app, creds, no_discovery
):
    _login(client, app, SUPER, role="super_admin")
    assert _post_sf(client, client_id="short").status_code == 422
    # a redirect_uri that doesn't match the Connected App's Callback URL
    r = _post_sf(client, redirect_uri="https://neo.example.com/auth/sf/cb")
    assert r.status_code == 422
    assert not (creds / "salesforce_oauth_client.json").exists()


def test_salesforce_recipe_scopes_match_the_flow(client, app):
    """The recipe told admins to select scopes the flow never requests;
    Salesforce then rejects the authorize call with invalid_scope."""
    from neo.domain.app_plugins.salesforce import connect as sf
    _login(client, app, SUPER, role="super_admin")
    rows = {r["slug"]: r for r in client.get("/api/setup/status").json()["rows"]}
    steps = " ".join(rows["salesforce"]["recipe"]["steps"])
    for scope in sf.DEFAULT_SCOPES:
        assert scope in steps, f"recipe never tells the admin to add {scope}"
    assert "offline_access" not in steps  # not in DEFAULT_SCOPES; was a lie
    assert "login_base" in rows["salesforce"]["recipe"]["credential_keys"]
