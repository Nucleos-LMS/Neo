"""neo/core/conn_providers: per-org connection providers.

Pins:
  * an install that never saved the new settings resolves the SAME OAuth app
    and builds the SAME refresh request as before (golden equivalence with
    integrations_registry's own refresh forms);
  * org settings win over env once an admin saves them;
  * the secret never rides on OrgApp;
  * every scope the live install asks for has a plain-language sentence, and
    no member-facing sentence uses vendor jargon;
  * an unknown scope is shown, never dropped.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import conn_providers as cp  # noqa: E402
from neo.core import org_config  # noqa: E402

_ENV = ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MICROSOFT_CLIENT_ID",
        "MICROSOFT_CLIENT_SECRET", "MICROSOFT_TENANT_ID", "M365_OAUTH_CLIENT_PATH",
        "SLACK_CLIENT_ID", "SLACK_CLIENT_SECRET")


@pytest.fixture()
def iso(tmp_path, monkeypatch):
    """Isolated creds dir, empty vault, empty org settings, clean env."""
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    for n in _ENV:
        monkeypatch.delenv(n, raising=False)
    from neo.core import app_secrets
    vault: dict[str, str] = {}
    monkeypatch.setattr(app_secrets, "get", lambda name: vault.get(name, ""))
    settings: dict[str, str] = {}
    real_get = org_config.get

    def fake_get(key, *a, **kw):
        if key in settings:
            return settings[key]
        if key.startswith("oauth_"):
            return ""
        return real_get(key, *a, **kw)
    monkeypatch.setattr(org_config, "get", fake_get)
    return {"creds": creds, "vault": vault, "settings": settings}


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

def test_registry_lookup():
    assert {p.id for p in cp.all_providers()} == {"microsoft", "google", "slack"}
    assert cp.for_slug("ms_graph").id == "microsoft"
    assert cp.for_slug("google_personal").id == "google"
    assert cp.for_slug("google_some_secondary").id == "google"
    assert cp.for_slug("slack").id == "slack"
    assert cp.for_slug("readai") is None
    assert cp.for_slug("") is None
    assert cp.get("MICROSOFT").id == "microsoft"
    assert cp.get("nope") is None
    assert cp.refresh_request("readai", {"refresh_token": "r"}) is None


def test_org_keys_registered_admin_only():
    for k in ("oauth_microsoft_client_id", "oauth_microsoft_tenant",
              "oauth_google_client_id", "oauth_slack_client_id"):
        spec = org_config.REGISTRY[k]
        assert spec[0] is str and spec[1] == "" and spec[3] is True, k


def test_vault_secret_names_exist():
    from neo.core import app_secrets
    for n in ("microsoft_app", "google_app", "slack_app"):
        assert app_secrets.label_for(n).startswith("Neo system: ")


# ---------------------------------------------------------------------------
# Resolution: settings > env > file; secret never on OrgApp
# ---------------------------------------------------------------------------

def test_nothing_configured(iso):
    for pid in ("microsoft", "google", "slack"):
        app = cp.org_app(pid)
        assert app.client_id == "" and app.source == "none" and not app.configured
    assert cp.org_app("microsoft").tenant == "common"


def test_env_install_unchanged(iso, monkeypatch):
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "ms-env-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "ms-env-secret")
    monkeypatch.setenv("MICROSOFT_TENANT_ID", "tenant-env")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-env-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-env-secret")
    ms = cp.org_app("microsoft")
    assert (ms.client_id, ms.tenant, ms.source, ms.configured) == (
        "ms-env-id", "tenant-env", "env", True)
    assert cp.org_app_secret("microsoft") == "ms-env-secret"
    g = cp.org_app("google")
    assert (g.client_id, g.source, g.configured) == ("g-env-id", "env", True)
    assert cp.org_app_secret("google") == "g-env-secret"


def test_settings_win_over_env(iso, monkeypatch):
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "ms-env-id")
    monkeypatch.setenv("MICROSOFT_TENANT_ID", "tenant-env")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-env-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-env-secret")
    iso["settings"].update({"oauth_microsoft_client_id": "ms-org-id",
                            "oauth_microsoft_tenant": "tenant-org",
                            "oauth_google_client_id": "g-org-id",
                            "oauth_slack_client_id": "123.456"})
    iso["vault"].update({"microsoft_app": "ms-vault-secret",
                         "google_app": "g-vault-secret", "slack_app": "s-vault"})
    ms = cp.org_app("microsoft")
    assert (ms.client_id, ms.tenant, ms.source) == ("ms-org-id", "tenant-org", "settings")
    assert cp.org_app_secret("microsoft") == "ms-vault-secret"
    g = cp.org_app("google")
    assert (g.client_id, g.source) == ("g-org-id", "settings")
    assert cp.org_app_secret("google") == "g-vault-secret"
    s = cp.org_app("slack")
    assert (s.client_id, s.source, s.configured) == ("123.456", "settings", True)


def test_client_files_are_the_last_fallback(iso):
    (iso["creds"] / "oauth_client.json").write_text(json.dumps(
        {"installed": {"client_id": "g-file-id", "client_secret": "g-file-secret"}}))
    (iso["creds"] / "m365_oauth_client.json").write_text(json.dumps(
        {"client_id": "ms-file-id", "client_secret": "ms-file-secret"}))
    (iso["creds"] / "slack_oauth_client.json").write_text(json.dumps(
        {"client_id": "1.2", "client_secret": "abc"}))
    assert (cp.org_app("google").client_id, cp.org_app("google").source) == ("g-file-id", "file")
    assert cp.org_app_secret("google") == "g-file-secret"
    assert cp.org_app("microsoft").client_id == "ms-file-id"
    assert cp.org_app_secret("microsoft") == "ms-file-secret"
    assert cp.org_app("slack").configured


def test_secret_never_on_org_app(iso, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-env-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "s3cr3t-value")
    app = cp.org_app("google")
    assert "s3cr3t-value" not in repr(app)
    assert "s3cr3t-value" not in json.dumps(asdict(app))
    assert not any("secret" == k for k in asdict(app))


# ---------------------------------------------------------------------------
# Golden equivalence with integrations_registry's refresh forms
# ---------------------------------------------------------------------------

def _registry():
    from neo.core import integrations_registry as ir
    return ir


# Frozen copies of integrations_registry's refresh forms as they were BEFORE
# slice 2 routed them through conn_providers. The live functions now delegate
# to the providers, so the golden reference has to live here.
def _legacy_google_refresh_form(integration, token, refresh_token):
    ir = _registry()
    client_id = token.get("client_id") or os.environ.get("GOOGLE_CLIENT_ID", "")
    client_secret = token.get("client_secret") or os.environ.get("GOOGLE_CLIENT_SECRET", "")
    client_blob = ir._read_json(integration.oauth_client_path) or {}
    client_id = client_id or client_blob.get("client_id", "")
    client_secret = client_secret or client_blob.get("client_secret", "")
    endpoint = token.get("token_uri") or "https://oauth2.googleapis.com/token"
    return endpoint, {"grant_type": "refresh_token", "refresh_token": refresh_token,
                      "client_id": client_id, "client_secret": client_secret}


def _legacy_ms_graph_refresh_form(integration, token, refresh_token):
    tenant = token.get("tenant_id") or os.environ.get("MICROSOFT_TENANT_ID", "common")
    endpoint = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    client_id = token.get("client_id") or os.environ.get("MICROSOFT_CLIENT_ID", "")
    from neo.core.ms_app_secret import client_secret as _ms_secret
    client_secret = _ms_secret()
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": client_id}
    if client_secret:
        form["client_secret"] = client_secret
    return endpoint, form


def _row(slug: str, client_file: str):
    ir = _registry()
    return ir.Integration(slug=slug, display_name=slug, kind="oauth",
                          identity_mode="personal", oauth_client_file=client_file)


GOOGLE_CASES = [
    # (env, token extras, client file blob)
    ({"GOOGLE_CLIENT_ID": "e-id", "GOOGLE_CLIENT_SECRET": "e-sec"}, {}, None),
    ({"GOOGLE_CLIENT_ID": "e-id", "GOOGLE_CLIENT_SECRET": "e-sec"},
     {"client_id": "t-id", "client_secret": "t-sec", "token_uri": "https://t.example/tok"}, None),
    ({}, {"client_id": "t-id", "client_secret": "t-sec"}, None),
    ({}, {}, {"client_id": "f-id", "client_secret": "f-sec"}),
    ({"GOOGLE_CLIENT_ID": "e-id"}, {}, {"client_id": "f-id", "client_secret": "f-sec"}),
]


@pytest.mark.parametrize("envv,tok,blob", GOOGLE_CASES)
def test_google_refresh_matches_registry(iso, monkeypatch, envv, tok, blob):
    for k, v in envv.items():
        monkeypatch.setenv(k, v)
    if blob is not None:
        (iso["creds"] / "oauth_client.json").write_text(json.dumps(blob))
    token = {"refresh_token": "r-1", **tok}
    ir = _registry()
    row = _row("google_personal", "oauth_client.json")
    want = _legacy_google_refresh_form(row, token, "r-1")
    got = cp.refresh_request("google_personal", token, ir._read_json(row.oauth_client_path))
    assert got == want
    assert ir._google_refresh_form(row, token, "r-1") == want


MS_CASES = [
    ({"MICROSOFT_CLIENT_ID": "e-id", "MICROSOFT_CLIENT_SECRET": "e-sec",
      "MICROSOFT_TENANT_ID": "e-ten"}, {}),
    ({"MICROSOFT_CLIENT_ID": "e-id", "MICROSOFT_CLIENT_SECRET": "e-sec"},
     {"tenant_id": "t-ten", "client_id": "t-id"}),
    ({"MICROSOFT_CLIENT_ID": "e-id"}, {}),  # no secret anywhere: no client_secret key
    ({"MICROSOFT_CLIENT_SECRET": "e-sec"}, {"client_id": "t-id"}),
]


@pytest.mark.parametrize("envv,tok", MS_CASES)
def test_ms_refresh_matches_registry(iso, monkeypatch, envv, tok):
    for k, v in envv.items():
        monkeypatch.setenv(k, v)
    token = {"refresh_token": "r-2", **tok}
    ir = _registry()
    row = _row("ms_graph", "m365_oauth_client.json")
    want = _legacy_ms_graph_refresh_form(row, token, "r-2")
    got = cp.refresh_request("ms_graph", token, {})
    assert got == want
    assert ir._ms_graph_refresh_form(row, token, "r-2") == want


def test_ms_refresh_uses_org_settings_when_token_is_silent(iso):
    iso["settings"].update({"oauth_microsoft_client_id": "org-id",
                            "oauth_microsoft_tenant": "org-ten"})
    iso["vault"]["microsoft_app"] = "org-sec"
    ep, form = cp.refresh_request("ms_graph", {"refresh_token": "r"}, {})
    assert ep == "https://login.microsoftonline.com/org-ten/oauth2/v2.0/token"
    assert form == {"grant_type": "refresh_token", "refresh_token": "r",
                    "client_id": "org-id", "client_secret": "org-sec"}
    # the ISSUING client in the token still wins (it must redeem its own refresh)
    ep2, form2 = cp.refresh_request(
        "ms_graph", {"refresh_token": "r", "client_id": "issuer", "tenant_id": "t0"}, {})
    assert "/t0/" in ep2 and form2["client_id"] == "issuer"


# ---------------------------------------------------------------------------
# Plain language
# ---------------------------------------------------------------------------

def _live_ms_scopes() -> list[str]:
    from neo.web import auth as web_auth
    return web_auth.MICROSOFT_GRAPH_SCOPES.split()


def _slack_record_scopes() -> list[str]:
    rec = json.loads((ROOT / "neo" / "domain" / "app_records" / "slack.json").read_text())
    return rec["spec"]["oauth"]["scopes"]


def _google_menu_scopes() -> list[str]:
    from neo.web.routes import auth as routes_auth
    out: list[str] = []
    for tup in routes_auth.GOOGLE_PERSONAL_SCOPE_CHOICES.values():
        out.extend(tup)
    return out


@pytest.mark.parametrize("pid,scopes", [
    ("microsoft", _live_ms_scopes),
    ("slack", _slack_record_scopes),
    ("google", _google_menu_scopes),
])
def test_every_scope_the_install_asks_for_has_a_sentence(pid, scopes):
    p = cp.get(pid)
    missing = [s for s in scopes() if p.scope(s) is None]
    assert missing == [], f"{pid} scopes with no plain-language sentence: {missing}"


def test_defaults_are_known_scopes():
    for p in cp.all_providers():
        assert [s for s in p.default_scopes if p.scope(s) is None] == [], p.id


JARGON = ("scope", "token", "tenant", " api", "oauth", "graph", "delegated", ".all")


def test_member_sentences_have_no_jargon():
    for p in cp.all_providers():
        for s in p.scopes:
            low = " " + s.sentence.lower()
            assert not any(j in low for j in JARGON), (p.id, s.id, s.sentence)
            assert "—" not in s.sentence and "–" not in s.sentence


def test_describe_access_orders_dedupes_and_never_drops():
    p = cp.get("microsoft")
    lines = p.describe_access(["Mail.Send", "openid", "Mail.Send", "Weird.Scope",
                               "Sites.FullControl.All", "", "Calendars.ReadWrite"])
    sentences = [l["sentence"] for l in lines]
    assert sentences[0] == "Know who you are when you sign in"
    assert sentences.count("Send email as you") == 1
    assert sentences[-1] == "Other access: Weird.Scope"
    assert lines[-1]["sensitive"] is True
    full = next(l for l in lines if "Fully manage SharePoint" in l["sentence"])
    assert full["sensitive"] and full["writes"]
    # identity < mail < calendar < admin
    idx = {g: i for i, g in enumerate(l["group"] for l in lines)}
    assert idx["identity"] < idx["mail"] < idx["calendar"] < idx["admin"]


def test_describe_access_merges_duplicate_sentences():
    p = cp.get("google")
    lines = p.describe_access(["email", "https://www.googleapis.com/auth/userinfo.email"])
    assert [l["sentence"] for l in lines] == ["See your email address"]


def test_provider_urls_fill_tenant():
    ms = cp.get("microsoft")
    assert ms.url("token", "abc") == "https://login.microsoftonline.com/abc/oauth2/v2.0/token"
    assert ms.url("discovery") == (
        "https://login.microsoftonline.com/common/v2.0/.well-known/openid-configuration")
    from neo.web import auth as web_auth
    assert ms.url("discovery", "x") == web_auth.MICROSOFT_DISCOVERY_TEMPLATE.format(tenant="x")
    assert cp.get("google").discovery_url == web_auth.GOOGLE_DISCOVERY


# ---------------------------------------------------------------------------
# Slice 2: sign-in (neo/web/auth.py) routed through the providers
# ---------------------------------------------------------------------------

def _legacy_signin(env: dict, ms_secret: str):
    """What build_oauth()/provider_configured() produced before slice 2."""
    from neo.web import auth as A
    g = (env.get("GOOGLE_CLIENT_ID", ""), env.get("GOOGLE_CLIENT_SECRET", ""),
         A.GOOGLE_DISCOVERY, "openid email profile")
    ms = (env.get("MICROSOFT_CLIENT_ID", ""), ms_secret,
          A.MICROSOFT_DISCOVERY_TEMPLATE.format(tenant=env.get("MICROSOFT_TENANT_ID", "common")),
          A.MICROSOFT_GRAPH_SCOPES)
    conf = {"google": bool(env.get("GOOGLE_CLIENT_ID") and env.get("GOOGLE_CLIENT_SECRET")),
            "microsoft": bool(env.get("MICROSOFT_CLIENT_ID") and ms_secret)}
    return g, ms, conf


def _built(oauth, name):
    c = oauth.create_client(name)
    return (c.client_id, c.client_secret, c._server_metadata_url, c.client_kwargs["scope"])


SIGNIN_ENVS = [
    {},
    {"GOOGLE_CLIENT_ID": "g-id", "GOOGLE_CLIENT_SECRET": "g-sec"},
    {"GOOGLE_CLIENT_ID": "g-id"},
    {"GOOGLE_CLIENT_SECRET": "g-sec"},
    {"MICROSOFT_CLIENT_ID": "m-id", "MICROSOFT_CLIENT_SECRET": "m-sec",
     "MICROSOFT_TENANT_ID": "m-ten"},
    {"MICROSOFT_CLIENT_ID": "m-id"},
    {"MICROSOFT_CLIENT_SECRET": "m-sec", "MICROSOFT_TENANT_ID": "m-ten"},
    {"GOOGLE_CLIENT_ID": "g-id", "GOOGLE_CLIENT_SECRET": "g-sec",
     "MICROSOFT_CLIENT_ID": "m-id", "MICROSOFT_CLIENT_SECRET": "m-sec"},
]


@pytest.mark.parametrize("envv", SIGNIN_ENVS)
def test_signin_unchanged_for_env_installs(iso, monkeypatch, envv):
    for k, v in envv.items():
        monkeypatch.setenv(k, v)
    from neo.web import auth as A
    from neo.core.ms_app_secret import client_secret as ms_secret
    g, ms, conf = _legacy_signin(envv, ms_secret())
    oauth = A.build_oauth()
    assert _built(oauth, "google") == g
    assert _built(oauth, "microsoft") == ms
    assert {p: A.provider_configured(p) for p in conf} == conf
    assert A.provider_configured("slack") is False


def test_stray_client_files_do_not_turn_on_signin(iso):
    """Sign-in never read the creds-dir client files; an env-less box that has
    them (from the connect wizard) must not grow a sign-in button."""
    (iso["creds"] / "oauth_client.json").write_text(
        json.dumps({"web": {"client_id": "f-id", "client_secret": "f-sec"}}))
    (iso["creds"] / "m365_oauth_client.json").write_text(
        json.dumps({"client_id": "mf-id", "client_secret": "mf-sec"}))
    from neo.web import auth as A
    assert A.provider_configured("google") is False
    oauth = A.build_oauth()
    assert _built(oauth, "google")[0] == ""
    # Microsoft's SECRET chain always ended at the file; its client id did not.
    assert _built(oauth, "microsoft")[0] == ""
    assert A.provider_configured("microsoft") is False
    assert cp.org_app("google").source == "file"      # status still sees it
    assert cp.signin_app("google").source == "none"


def test_signin_uses_org_settings_once_saved(iso, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "env-g")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "env-m")
    iso["settings"].update({"oauth_google_client_id": "org-g",
                            "oauth_microsoft_client_id": "org-m",
                            "oauth_microsoft_tenant": "org-ten",
                            "oauth_microsoft_scopes": "openid offline_access Mail.Read"})
    iso["vault"].update({"google_app": "org-g-sec", "microsoft_app": "org-m-sec"})
    from neo.web import auth as A
    oauth = A.build_oauth()
    assert _built(oauth, "google")[:2] == ("org-g", "org-g-sec")
    cid, sec, meta, scope = _built(oauth, "microsoft")
    assert (cid, sec) == ("org-m", "org-m-sec")
    assert "/org-ten/" in meta
    assert scope == "openid offline_access Mail.Read"
    assert A.provider_configured("google") and A.provider_configured("microsoft")


def test_persisted_token_blobs_name_the_signin_app():
    """The token blobs written at sign-in/connect must name the client that
    minted them (refresh redeems against it): no direct env reads remain."""
    src = (ROOT / "neo" / "web" / "routes" / "auth.py").read_text()
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
                 "MICROSOFT_CLIENT_ID", "MICROSOFT_TENANT_ID"):
        assert f'os.environ.get("{name}"' not in src, name
    assert src.count('_signin("google")[0].client_id') == 2
    assert '_signin("microsoft")[0].tenant' in src


def test_graph_client_refresh_falls_back_to_signin_app(iso, monkeypatch, tmp_path):
    """GraphClient's own refresh: a token that does not name its issuer uses
    the org's sign-in app (settings, then env), like the registry refresh."""
    iso["settings"].update({"oauth_microsoft_client_id": "org-m",
                            "oauth_microsoft_tenant": "org-ten"})
    iso["vault"]["microsoft_app"] = "org-sec"
    from neo.domain import ms_graph as G
    seen = {}

    def fake_http(method, url, data=None, headers=None, **kw):
        seen["url"] = url
        seen["data"] = dict(__import__("urllib.parse").parse.parse_qsl(data.decode()))
        raise RuntimeError("stop after the POST is built")
    c = G.GraphClient.__new__(G.GraphClient)
    monkeypatch.setattr(c, "_load_token", lambda: {"refresh_token": "r1"}, raising=False)
    monkeypatch.setattr(c, "_http_request", fake_http, raising=False)
    with pytest.raises(RuntimeError):
        c._refresh_token()
    assert "/org-ten/" in seen.get("url", "")
    assert seen["data"]["client_id"] == "org-m"


# ---------------------------------------------------------------------------
# Slice 3: readiness + requested scopes
# ---------------------------------------------------------------------------

def test_slack_readiness_reads_its_client_file(iso):
    # app_auth has always read slack_oauth_client.json for the Slack connect,
    # so for Slack (only) the file counts toward "members can sign in".
    assert cp.signin_ready("slack") is False
    (iso["creds"] / "slack_oauth_client.json").write_text(
        json.dumps({"client_id": "S1", "client_secret": "x"}))
    assert cp.signin_ready("slack") is True
    # Google's file never turned sign-in on; it still must not.
    (iso["creds"] / "oauth_client.json").write_text(
        json.dumps({"installed": {"client_id": "G1", "client_secret": "y"}}))
    assert cp.signin_ready("google") is False


def test_requested_scopes_dedupes_and_falls_back():
    assert cp.requested_scopes("microsoft", ["openid", "openid", " Mail.Read "]) == [
        "openid", "Mail.Read"]
    assert cp.requested_scopes("slack") == list(cp.get("slack").default_scopes)
    assert cp.requested_scopes("nope") == []


def test_every_google_connect_scope_has_a_sentence():
    from neo.web.routes.auth import _STATIC_GOOGLE_CONNECT_TARGETS
    g = cp.get("google")
    for slug, cfg in _STATIC_GOOGLE_CONNECT_TARGETS.items():
        for s in cfg.get("scopes") or ():
            assert g.scope(s) is not None, f"{slug}: {s} has no plain-language sentence"
