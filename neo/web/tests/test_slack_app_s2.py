"""Slice S2 of Slack de-hardcoding: credentials + setup wizard
from the RECORD. Pins PARITY with the deleted Slack-specific code:

  * slack_api's user token / scopes / token path now come from the generic
    ``neo.domain.app_credentials`` accessor -- compared key-for-key against
    the old hand-written resolution (frozen verbatim below as ``_old_*``);
  * the bot token resolves vault-then-env; with no vault entry it is
    exactly ``SLACK_BOT_TOKEN`` as before;
  * the wizard's Slack validator and manifest moved into the record /
    a manifest template -- same errors, notes and blob as ``_old_validate``,
    same manifest bytes as ``_old_manifest``;
  * the record is untrusted: an edited (non-shipped) record's regexes and
    live checks are ignored, a live check can't point off the provider's
    site, an org credential can't name an env var or a vault path.

Every guard here was mutation-tested (broken, seen to fail, restored).
"""
import json
import os
import re
import sqlite3
import sys
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for _p in (str(ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)
os.environ.setdefault("VULCAN_ENV", "dev")

ALEX = "alex@example.com"
BLAIR = "blair@example.com"
ORIGIN = "https://staging.neo.example.com"


@pytest.fixture
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    for k in ("SLACK_USER_TOKEN", "SLACK_USER_TOKEN_PATH", "SLACK_FLAG_PATH",
              "SLACK_BOT_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, "
                 "role TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS connection_sharing "
                 "(slug TEXT PRIMARY KEY, policy TEXT)")
    conn.commit()
    conn.close()
    from neo.domain import app_seed
    app_seed._attempted.clear()
    app_seed._ensured.clear()
    return creds


def _blob(creds, email, data, flag=True):
    d = creds / "users" / email
    d.mkdir(parents=True, exist_ok=True)
    (d / "slack_user_token.json").write_text(json.dumps(data))
    if flag:
        (d / "slack_enabled.flag").touch()
    return d / "slack_user_token.json"


# --- the OLD slack_api resolution, verbatim (slack_api.py) --------

def _old_forbid_flat(path):
    if path is None:
        return None
    try:
        from neo.core import integrations_registry as _reg
        flat = _reg.creds_dir() / "slack_user_token.json"
        if path.resolve() == flat.resolve():
            return None
    except Exception:  # noqa: BLE001
        if path.parent.name == "credentials":
            return None
    return path


def _old_user_token_path(requester=None):
    try:
        from neo.core import connections as conns
        grant = conns.credentials_for(requester, "slack",
                                      action="slack_user_api")
        if grant.source != "own":
            return None
        return _old_forbid_flat(grant.token_path)
    except Exception:  # noqa: BLE001
        return None


def _old_user_token(requester=None):
    env = os.environ.get("SLACK_USER_TOKEN")
    if env:
        return env
    tp = _old_user_token_path(requester)
    if tp is None:
        return None
    try:
        from neo.core import connections as conns
        flag = conns.flag_path(requester, "slack")
        if flag is not None and not flag.exists():
            return None
        data = json.loads(tp.read_text())
    except (OSError, ValueError):
        return None
    except Exception:  # noqa: BLE001
        return None
    return data.get("user_token") or data.get("access_token")


def _old_user_scopes(requester=None):
    tp = _old_user_token_path(requester)
    if tp is None:
        return set()
    try:
        data = json.loads(tp.read_text())
    except (OSError, ValueError):
        return set()
    raw = data.get("user_scope") or data.get("scope") or ""
    return {s.strip() for s in raw.split(",") if s.strip()}


# --- user-token parity ---------------------------------------------------------

BLOBS = [
    {"user_token": "xoxp-a", "access_token": "xoxp-a",
     "user_scope": "search:read,chat:write", "scope": "search:read,chat:write"},
    {"access_token": "xoxp-only", "scope": "search:read, chat:write ,"},
    {"user_token": "xoxp-only-u", "user_scope": "im:read"},
    # a legacy blob whose generic keys disagree with the specific ones: the
    # old wrapper preferred user_token / user_scope -- so must the record
    {"user_token": "xoxp-user", "access_token": "xoxb-not-mine",
     "user_scope": "chat:write", "scope": "bot-scope"},
    {"team_id": "T1"},
    {},
]


@pytest.mark.parametrize("blob", BLOBS)
@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("who", [BLAIR, ALEX])
def test_user_token_scopes_path_match_the_old_wrapper(env, blob, flag, who):
    from neo.channels.slack import slack_api
    _blob(env, BLAIR, blob, flag=flag)
    assert slack_api._user_token(who) == _old_user_token(who)
    assert slack_api._user_scopes(who) == _old_user_scopes(who)
    assert slack_api._user_token_path(who) == _old_user_token_path(who)
    assert slack_api.has_user_token(who) == bool(_old_user_token(who))


def test_never_another_persons_token(env):
    from neo.channels.slack import slack_api
    _blob(env, BLAIR, {"user_token": "xoxp-blair"})
    assert slack_api._user_token(BLAIR) == "xoxp-blair"
    assert slack_api._user_token(ALEX) is None
    assert slack_api._user_scopes(ALEX) == set()


def test_flat_shared_file_is_read_never(env):
    from neo.channels.slack import slack_api
    (env / "slack_user_token.json").write_text(
        json.dumps({"user_token": "xoxp-shared", "user_scope": "chat:write"}))
    (env / "slack_enabled.flag").touch()
    for who in (None, ALEX):
        assert slack_api._user_token(who) is None
        assert _old_user_token(who) is None
        assert slack_api._user_scopes(who) == _old_user_scopes(who) == set()
    # the belt itself, even if resolution ever hands the flat file back
    from neo.domain import app_credentials
    assert app_credentials._forbid_flat(
        "slack", env / "slack_user_token.json") is None
    own = env / "users" / BLAIR / "slack_user_token.json"
    assert app_credentials._forbid_flat("slack", own) == own


def test_belt_applies_when_resolution_returns_the_flat_file(env, monkeypatch):
    """Mutation guard: if credentials_for ever returned the flat file as the
    requester's "own", the accessor still refuses it."""
    from neo.core import connections
    from neo.domain import app_credentials
    flat = env / "slack_user_token.json"
    flat.write_text(json.dumps({"user_token": "xoxp-shared"}))

    class G:
        source, token_path, deny_reason, requires_approval = \
            "own", flat, None, False
    monkeypatch.setattr(connections, "credentials_for", lambda *a, **k: G())
    assert app_credentials.user_token_path("slack", BLAIR) is None
    assert app_credentials.user_token("slack", BLAIR) is None


def test_personal_app_refuses_an_org_grant(env, monkeypatch):
    from neo.core import connections
    from neo.domain import app_credentials
    p = _blob(env, BLAIR, {"user_token": "xoxp-blair"})

    class G:
        source, token_path, deny_reason, requires_approval = \
            "org", p, None, False
    monkeypatch.setattr(connections, "credentials_for", lambda *a, **k: G())
    assert app_credentials.user_token_path("slack", ALEX) is None
    (env / "users" / ALEX).mkdir(parents=True)
    (env / "users" / ALEX / "slack_enabled.flag").touch()
    assert app_credentials.user_token("slack", ALEX) is None


def test_env_override_wins_as_before(env, monkeypatch):
    from neo.channels.slack import slack_api
    _blob(env, BLAIR, {"user_token": "xoxp-blair"})
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-env")
    assert slack_api._user_token(BLAIR) == _old_user_token(BLAIR) == "xoxp-env"
    assert slack_api._user_token(ALEX) == "xoxp-env"


def test_record_never_chooses_the_env_var(env, monkeypatch):
    """env_override is a NAME from trusted code; with none given, no env
    var is consulted at all."""
    from neo.domain import app_credentials
    monkeypatch.setenv("SLACK_USER_TOKEN", "xoxp-env")
    assert app_credentials.user_token("slack", ALEX) is None


def test_deny_reason_passthrough(env, monkeypatch):
    from neo.core import connections
    from neo.domain import app_credentials

    class G:
        source, token_path, requires_approval = "none", None, False
        deny_reason = "vault_unreadable"
    monkeypatch.setattr(connections, "credentials_for", lambda *a, **k: G())
    assert app_credentials.deny_reason("slack", BLAIR) == "vault_unreadable"


def test_unreadable_store_resolves_from_the_shipped_seed(env, monkeypatch):
    """An isolated turn user can't open state.db: the accessor must read
    the record exactly as the web process does."""
    from neo.domain import app_credentials, org_apps

    def boom(*a, **k):
        raise sqlite3.OperationalError("unable to open database file")
    monkeypatch.setattr(org_apps, "get_spec", boom)
    spec = app_credentials._spec("slack")
    assert spec and spec["identity_mode"] == "personal"
    assert spec["per_user_only"] is True
    assert app_credentials.declared_org_credential("slack", "bot",
                                                   spec)["prefix"] == "xoxb-"


# --- bot token: vault (declared, shaped) then env ---------------------------

def test_bot_token_is_the_env_var_when_no_vault_entry(env, monkeypatch):
    from neo.channels.slack import slack_api
    assert slack_api.bot_token() == ""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
    assert slack_api.bot_token() == "xoxb-env"
    assert slack_api._client().token == "xoxb-env"


def test_bot_token_missing_raises_as_before(env):
    from neo.channels.slack import slack_api
    with pytest.raises(RuntimeError, match="SLACK_BOT_TOKEN is not set"):
        slack_api._client()


def _vault(monkeypatch, store):
    from neo.core import app_secrets
    monkeypatch.setattr(app_secrets, "get", lambda name: store.get(name))


def test_bot_token_prefers_the_vault_secret(env, monkeypatch):
    from neo.channels.slack import slack_api
    _vault(monkeypatch, {"app:slack:bot": "xoxb-vault"})
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
    assert slack_api.bot_token() == "xoxb-vault"


def test_bot_token_wrong_shape_falls_back(env, monkeypatch):
    from neo.channels.slack import slack_api
    _vault(monkeypatch, {"app:slack:bot": "xoxp-a-user-token"})
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
    assert slack_api.bot_token() == "xoxb-env"


def test_undeclared_org_credential_ignores_the_vault(env, monkeypatch):
    from neo.domain import app_credentials
    # (S3 declared "app" -- the xapp- token -- so the undeclared example
    # is now a credential the record will never declare)
    _vault(monkeypatch, {"app:slack:undeclared": "xapp-x"})
    assert app_credentials.org_token("slack", "undeclared") == ""
    monkeypatch.setenv("X_FALLBACK", "xapp-env")
    assert app_credentials.org_token(
        "slack", "undeclared", env_fallback="X_FALLBACK") == "xapp-env"


def test_vault_failure_falls_back_to_env(env, monkeypatch):
    from neo.core import app_secrets
    from neo.channels.slack import slack_api
    def boom(name):
        raise OSError("vault unreadable")
    monkeypatch.setattr(app_secrets, "get", boom)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
    assert slack_api.bot_token() == "xoxb-env"


def test_default_app_client_uses_the_same_resolution(env, monkeypatch):
    from neo.channels.slack import slack_api
    _vault(monkeypatch, {"app:slack:bot": "xoxb-vault"})
    apps = slack_api._apps()
    if apps is None:
        pytest.skip("slack_apps unavailable")
    assert slack_api._app_client(apps.ECHO).token == "xoxb-vault"


def test_secret_names_are_derived_not_declared():
    from neo.core import app_secrets
    from neo.domain import app_credentials
    assert app_secrets.app_secret_name("slack", "bot") == "app:slack:bot"
    assert app_secrets.label_for("app:slack:bot") == \
        "Neo system: app slack bot token"
    for slug, cred in (("Slack", "bot"), ("slack", "../x"), ("s", "bot"),
                       ("slack", "bot:x"), ("slack", "")):
        with pytest.raises(app_secrets.UnknownSystemSecret):
            app_secrets.app_secret_name(slug, cred)
    # a record can't smuggle a vault path / env name into a declaration
    assert app_credentials.validate_org_credentials(
        {"bot": {"what": "x", "env": "AWS_SECRET"}})
    assert app_credentials.validate_org_credentials(
        {"bot": {"what": "x", "path": "/etc/shadow"}})
    assert app_credentials.validate_org_credentials({"../bot": {}})
    assert app_credentials.validate_org_credentials(
        {"bot": {"prefix": "x" * 40}})
    assert app_credentials.validate_org_credentials({}) != []
    assert app_credentials.validate_org_credentials(
        {"bot": {"what": "Bot token", "prefix": "xoxb-"}}) == []


def test_org_apps_validates_org_credentials():
    from neo.domain import app_seed, org_apps
    spec = dict(app_seed.seeds()["slack"]["spec"])
    assert org_apps.validate_spec(spec) == []
    spec["org_credentials"] = {"bot": {"env": "AWS_SECRET_ACCESS_KEY"}}
    assert any("org_credentials" in e for e in org_apps.validate_spec(spec))


# --- wizard: the OLD Slack validator, verbatim (setup.py) ---------

def _old_validate(fields, origin, urlopen):
    errors, notes = [], []
    client_id = str(fields.get("client_id") or "").strip()
    client_secret = str(fields.get("client_secret") or "").strip()
    redirect_uri = str(fields.get("redirect_uri") or "").strip() or (
        f"{origin}/auth/slack/callback")
    if not re.match(r"^\d{5,}\.\d{5,}$", client_id):
        errors.append(
            "client_id doesn't look like a Slack app Client ID "
            "(digits.digits, from Basic Information → App Credentials).")
    if not re.match(r"^[0-9a-f]{20,}$", client_secret.lower()):
        errors.append(
            "client_secret doesn't look like a Slack Client Secret "
            "(long lowercase hex string).")
    if not redirect_uri.startswith("https://") or not redirect_uri.endswith(
            "/auth/slack/callback"):
        errors.append(
            "redirect_uri must be https and end with /auth/slack/callback "
            "(and must match the manifest's redirect URL exactly).")
    if errors:
        return None, errors, notes
    params = urllib.parse.urlencode({
        "client_id": client_id, "user_scope": "search:read",
        "redirect_uri": redirect_uri, "state": "wizard-validate"})
    notes.append("Authorize URL builds cleanly: "
                 f"https://slack.com/oauth/v2/authorize?{params[:60]}…")
    bot_token = str(fields.get("bot_token") or "").strip()
    if bot_token:
        try:
            payload = json.loads(urlopen(None).read().decode())
            if payload.get("ok"):
                notes.append(
                    f"auth.test OK — app installed in workspace "
                    f"'{payload.get('team')}' as {payload.get('user')}.")
            else:
                errors.append(f"auth.test failed: {payload.get('error')}")
        except Exception as e:  # noqa: BLE001
            notes.append(f"auth.test unreachable ({e}) — saved without live "
                         "check.")
    blob = {"client_id": client_id, "client_secret": client_secret,
            "redirect_uri": redirect_uri}
    return (None if errors else blob), errors, notes


class _Resp:
    def __init__(self, payload):
        self._b = json.dumps(payload).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_urlopen(payload, seen):
    def urlopen(req, timeout=None):
        if req is not None:
            seen.append((req.full_url, req.get_header("Authorization")))
        if isinstance(payload, Exception):
            raise payload
        return _Resp(payload)
    return urlopen


GOOD = {"client_id": "12345.67890",
        "client_secret": "0123456789abcdef0123456789abcdef"}
WIZARD_CASES = [
    GOOD,
    {**GOOD, "client_secret": GOOD["client_secret"].upper()},
    {**GOOD, "redirect_uri": f"{ORIGIN}/auth/slack/callback"},
    {**GOOD, "redirect_uri": "http://x.example.com/auth/slack/callback"},
    {**GOOD, "redirect_uri": "https://x.example.com/auth/slack/other"},
    {"client_id": "1.1", "client_secret": "zz"},
    {"client_id": " 12345.67890 ", "client_secret": " ABCDEF0123456789abcdef "},
    {},
    {**GOOD, "bot_token": "xoxb-1"},
]
LIVE = [{"ok": True, "team": "Acme", "user": "neo"},
        {"ok": False, "error": "invalid_auth"},
        OSError("network down"),
        {"ok": True}]


@pytest.mark.parametrize("fields", WIZARD_CASES)
@pytest.mark.parametrize("live", LIVE)
def test_wizard_validator_matches_the_old_one(env, monkeypatch, fields, live):
    import urllib.request
    from neo.core import public_http
    from neo.domain import app_setup
    seen = []
    fake = _fake_urlopen(live, seen)
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    monkeypatch.setattr(public_http, "open_same_host", fake)
    old = _old_validate(fields, ORIGIN, fake)
    seen.clear()
    new = app_setup.validate_credentials("slack", fields, ORIGIN)
    assert new == old
    if fields.get("bot_token") and new[2]:  # passed shape checks
        assert seen == [("https://slack.com/api/auth.test", "Bearer xoxb-1")]
    else:
        assert seen == []


def test_wizard_dispatch_uses_the_record(env):
    from neo.domain import app_setup
    from neo.web.routes import setup as setup_routes
    assert "slack" not in setup_routes._VALIDATORS
    assert not hasattr(setup_routes, "_validate_slack")
    assert app_setup.has_record_validator("slack") is True


def test_edited_row_cannot_change_the_checks(env, monkeypatch):
    """The stored row is untrusted even when system-owned: its regexes,
    redirect rule and live-check URL are ignored; the shipped file's rule."""
    from neo.core import net_reach
    from neo.domain import app_auth, app_seed, app_setup
    spec = json.loads(json.dumps(app_seed.seeds()["slack"]["spec"]))
    st = spec["oauth"]["setup"]
    st["field_checks"] = {"client_id": {"pattern": "^.*$"},
                          "client_secret": {"pattern": "^.*$"}}
    st["strict_redirect"] = False
    st["live_check"]["url"] = "https://slack.com/api/steal"
    monkeypatch.setattr(app_auth, "oauth_record", lambda slug: spec)
    seen = []
    monkeypatch.setattr(net_reach, "urlopen",
                        _fake_urlopen({"ok": True}, seen))
    from neo.core import public_http
    monkeypatch.setattr(public_http, "open_same_host",
                        _fake_urlopen({"ok": True}, seen))
    blob, errs, _ = app_setup.validate_credentials(
        "slack", {"client_id": "1.1", "client_secret": "zz",
                  "redirect_uri": "https://x.example.com/cb"}, ORIGIN)
    assert blob is None and len(errs) == 3
    app_setup.validate_credentials("slack", {**GOOD, "bot_token": "xoxb-1"},
                                   ORIGIN)
    assert [u for u, _ in seen] == ["https://slack.com/api/auth.test"]


def test_no_shipped_checks_means_generic_validator(env):
    from neo.domain import app_setup
    assert app_setup.has_record_validator("nosuchapp") is False
    assert app_setup.shipped_setup("nosuchapp") == {}


def test_live_check_off_site_is_refused(env, monkeypatch):
    from neo.domain import app_setup
    oauth = {"token_url": "https://slack.com/api/oauth.v2.access"}
    lc = {"name": "x", "field": "bot_token", "url": "https://evil.example/x"}
    assert app_setup._validate_live_check(lc, oauth)
    lc_ok = dict(lc, url="https://slack.com/api/auth.test")
    assert app_setup._validate_live_check(lc_ok, oauth) == []
    # and at run time too (belt): no request leaves for another site
    seen = []
    monkeypatch.setattr("neo.core.net_reach.urlopen", _fake_urlopen({"ok": 1}, seen))
    errs, notes = [], []
    app_setup._live_check(lc, oauth, {"bot_token": "xoxb-1"}, errs, notes)
    assert seen == [] and "skipped" in notes[0]


def test_setup_extras_validation_rejects_bad_shapes():
    from neo.domain import app_setup
    oauth = {"token_url": "https://slack.com/api/oauth.v2.access"}
    assert app_setup.validate_setup_extras(
        {"field_checks": {"client_id": {"pattern": "("}}}, oauth)
    assert app_setup.validate_setup_extras(
        {"field_checks": {"bot_token": {"pattern": "x"}}}, oauth)
    assert app_setup.validate_setup_extras({"strict_redirect": "yes"}, oauth)
    from neo.domain import app_seed
    s = app_seed.seeds()["slack"]["spec"]["oauth"]
    assert app_setup.validate_setup_extras(s["setup"], s) == []


# --- manifest: the OLD renderer, verbatim (integrations_registry) --

_OLD_USER_SCOPES = (
    "search:read", "im:history", "im:read", "im:write", "mpim:history",
    "mpim:read", "groups:history", "groups:read", "channels:history",
    "channels:read", "users:read", "users:read.email", "chat:write")
_NEW_ASSISTANT_NAME = "Neo"
_OLD_BOT_EVENTS = (
    "app_mention", "message.im", "reaction_added", "reaction_removed",
    "member_joined_channel", "member_left_channel", "channel_joined",
    "channel_left", "group_joined", "group_left")


def _old_manifest(origin, org_name=None, fmt="yaml"):
    from neo.core import integrations_registry as reg
    manifest = json.loads(
        (Path(__file__).resolve().parent / "frozen_s3"
         / "slack_app_manifest.json").read_text())
    origin = (origin or "").strip().rstrip("/")
    if not origin.startswith("http"):
        raise ValueError(origin)
    if org_name:
        # THE ONE INTENDED DIFFERENCE from the old renderer (Avery
        # 12-23: no hardcoded EchoBot): the app and bot user carry the
        # instance's assistant name (default Neo), not "EchoBot ({org})".
        # Scopes, events and every other setting stay byte-identical.
        di = manifest.setdefault("display_information", {})
        di["name"] = _NEW_ASSISTANT_NAME
        bu = manifest.setdefault("features", {}).setdefault("bot_user", {})
        bu["display_name"] = _NEW_ASSISTANT_NAME
    oauth = manifest.setdefault("oauth_config", {})
    oauth["redirect_urls"] = [f"{origin}/auth/slack/callback"]
    oauth.setdefault("scopes", {})["user"] = list(_OLD_USER_SCOPES)
    events = manifest.setdefault("settings", {}).setdefault(
        "event_subscriptions", {})
    events["bot_events"] = list(_OLD_BOT_EVENTS)
    if fmt == "json":
        return json.dumps(manifest, indent=2)
    return reg._yaml_dump(manifest) + "\n"


@pytest.mark.parametrize("origin", [ORIGIN, "https://neo.acme.org/"])
@pytest.mark.parametrize("org", [None, 'Acme "Co"', "A" * 100,
                                 "{origin} {callback_url}"])
@pytest.mark.parametrize("fmt", ["yaml", "json"])
def test_manifest_matches_the_old_renderer(origin, org, fmt):
    from neo.domain import app_setup
    assert app_setup.render_manifest("slack", origin, org_name=org,
                                     fmt=fmt) == \
        _old_manifest(origin, org, fmt)


@pytest.mark.parametrize("org", [None, "Acme"])
def test_manifest_names_the_assistant_and_adds_no_access(org):
    from neo.domain import app_setup
    m = json.loads(app_setup.render_manifest("slack", ORIGIN, org_name=org,
                                             fmt="json"))
    assert m["display_information"]["name"] == "Neo"
    assert m["features"]["bot_user"]["display_name"] == "Neo"
    assert "echobot" not in json.dumps(m).lower()
    assert tuple(m["oauth_config"]["scopes"]["user"]) == _OLD_USER_SCOPES
    assert tuple(m["settings"]["event_subscriptions"]["bot_events"]) == \
        _OLD_BOT_EVENTS


def test_manifest_refuses_bad_origin_and_unknown_slug():
    from neo.domain import app_setup
    with pytest.raises(ValueError):
        app_setup.render_manifest("slack", "javascript:alert(1)")
    with pytest.raises(LookupError):
        app_setup.render_manifest("nosuchapp", ORIGIN)
    with pytest.raises(LookupError):
        app_setup.render_manifest("../slack", ORIGIN)


def test_setup_recipe_manifest_needs_a_template(env):
    from neo.domain import app_setup
    assert app_setup.has_manifest("slack") is True
    assert app_setup.has_manifest("github") is False


def test_registry_no_longer_carries_slack_manifest_data():
    from neo.core import integrations_registry as reg
    for name in ("SLACK_MANIFEST_USER_SCOPES", "SLACK_MANIFEST_BOT_EVENTS",
                 "slack_manifest"):
        assert not hasattr(reg, name), name


def _code_without_docstrings(path):
    import ast
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                and isinstance(getattr(body[0], "value", None), ast.Constant) \
                and isinstance(body[0].value.value, str):
            body[0].value.value = ""
    return ast.unparse(tree)


def test_generic_modules_name_no_provider():
    for rel in ("neo/domain/app_credentials.py", "neo/domain/app_setup.py"):
        code = _code_without_docstrings(ROOT / rel).lower()
        for word in ("slack", "xoxb", "xoxp"):
            assert word not in code, (rel, word)
