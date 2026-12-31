"""Generic OAuth refresh for kind="oauth" app records (opt-in ``refresh``).

Pins: an expired/near-expiry token is refreshed through the ONE entry point
(app_auth.fresh_blob) that every reader shares; a non-rotated refresh_token is
kept and a rotated one replaces it; a refused refresh becomes "reconnect
needed" (None + last_refresh_error), never a crash; transient failures keep
the old blob; N concurrent readers make ONE provider call; a record that did
not opt in (the shipped Slack record included) is never refreshed.
"""
import json
import os
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

OWNER = "blair@example.com"
SLUG = "acme_media"


def _spec(refresh=True, **over):
    block = {"authorize_url": "https://p.example/authorize",
             "token_url": "https://p.example/token",
             "scopes": ["a", "b"], "scope_separator": " ",
             "token_fields": {"access_token": "access_token",
                              "refresh_token": "refresh_token",
                              "token_type": "token_type", "scope": "scope"},
             "optional_fields": ["refresh_token"],
             "expires_in_field": "expires_in",
             "required_field": "access_token"}
    if refresh is not None:
        block["refresh"] = refresh
    block.update(over.pop("oauth", {}))
    spec = {"slug": SLUG, "display_name": "Acme Media", "kind": "oauth",
            "identity_mode": "personal", "per_user_only": True, "oauth": block}
    spec.update(over)
    return spec


@pytest.fixture
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.domain import app_seed
    app_seed._attempted.clear()
    app_seed._ensured.clear()
    return creds


@pytest.fixture
def calls(monkeypatch):
    """Fake token endpoint: set .reply = (status, body-dict); records forms."""
    from neo.domain import app_auth

    class Calls(list):
        reply = (200, {"access_token": "new-at", "expires_in": 3600,
                       "token_type": "Bearer"})
        delay = 0.0

    c = Calls()

    def fake(url, form):
        c.append((url, dict(form)))
        if c.delay:
            time.sleep(c.delay)
        st, body = c.reply
        return st, json.dumps(body)

    monkeypatch.setattr(app_auth, "_post_form", fake)
    return c


def _setup(env, spec=None, *, expires_in=-10, blob_extra=None):
    from neo.core import connections
    from neo.domain import org_apps
    org_apps.add_app(spec or _spec(), created_by=OWNER)
    (env / f"{SLUG}_oauth_client.json").write_text(json.dumps(
        {"client_id": "cid", "client_secret": "csecret"}))
    tp = connections.token_path(OWNER, SLUG)
    tp.parent.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    blob = {"access_token": "old-at", "refresh_token": "rt-1",
            "token_type": "Bearer", "scope": "a b", "issued_at": now - 3600,
            "expires_at": now + expires_in, "vault_owner": OWNER}
    blob.update(blob_extra or {})
    tp.write_text(json.dumps(blob))
    flag = connections.flag_path(OWNER, SLUG)
    if flag is not None:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
    return tp


def _token():
    from neo.domain import app_credentials
    return app_credentials.user_token(SLUG, OWNER)


# --- validation --------------------------------------------------------------

def test_validation(env):
    from neo.domain import org_apps
    assert org_apps.validate_spec(_spec()) == []
    assert org_apps.validate_spec(_spec(refresh=None)) == []
    assert org_apps.validate_spec(_spec(refresh="yes"))
    bad = _spec()
    del bad["oauth"]["token_fields"]["refresh_token"]
    assert any("refresh_token" in e for e in org_apps.validate_spec(bad))


# --- refresh -----------------------------------------------------------------

def test_expired_token_refreshes_through_the_shared_reader(env, calls):
    tp = _setup(env)
    assert _token() == "new-at"
    assert len(calls) == 1
    url, form = calls[0]
    assert url == "https://p.example/token"
    assert form == {"grant_type": "refresh_token", "refresh_token": "rt-1",
                    "client_id": "cid", "client_secret": "csecret"}
    saved = json.loads(tp.read_text())
    assert saved["access_token"] == "new-at"
    assert saved["expires_at"] > time.time() + 3000
    assert saved["refresh_token"] == "rt-1"          # not rotated: kept
    assert saved["scope"] == "a b"                   # not sent: kept
    assert saved["vault_owner"] == OWNER
    assert "last_refresh_error" not in saved
    assert _token() == "new-at" and len(calls) == 1  # now fresh: no 2nd call


def test_near_expiry_refreshes_but_far_expiry_does_not(env, calls):
    _setup(env, expires_in=60)                       # inside the skew
    assert _token() == "new-at" and len(calls) == 1


def test_fresh_token_is_not_refreshed(env, calls):
    _setup(env, expires_in=3000)
    assert _token() == "old-at" and calls == []


def test_rotated_refresh_token_replaces_the_old(env, calls):
    tp = _setup(env)
    calls.reply = (200, {"access_token": "new-at", "refresh_token": "rt-2",
                         "expires_in": 3600})
    assert _token() == "new-at"
    assert json.loads(tp.read_text())["refresh_token"] == "rt-2"


def test_refused_refresh_is_reconnect_needed_not_a_crash(env, calls):
    from neo.core import integrations_registry as reg
    tp = _setup(env)
    calls.reply = (400, {"error": "invalid_grant"})
    assert _token() is None
    saved = json.loads(tp.read_text())
    assert "invalid_grant" in saved["last_refresh_error"]
    assert saved["access_token"] == "old-at"         # nothing else touched
    assert _token() is None and len(calls) == 1      # no hammering
    st = reg.status_for(reg.get_integration(SLUG, viewer=OWNER), user=OWNER)
    assert st["status"] == "expired"                 # dashboard: reconnect


def test_refresh_reply_without_access_token_is_refused(env, calls):
    _setup(env)
    calls.reply = (200, {"token_type": "Bearer"})
    assert _token() is None


def test_transient_failure_keeps_the_old_blob(env, calls):
    tp = _setup(env)
    calls.reply = (503, {"error": "busy"})
    assert _token() == "old-at"
    assert "last_refresh_error" not in json.loads(tp.read_text())


def test_network_error_is_transient(env, monkeypatch):
    from neo.domain import app_auth
    _setup(env)

    def boom(url, form):
        raise OSError("unreachable")
    monkeypatch.setattr(app_auth, "_post_form", boom)
    assert _token() == "old-at"


def test_missing_client_is_transient(env, calls):
    _setup(env)
    (env / f"{SLUG}_oauth_client.json").unlink()
    assert _token() == "old-at" and calls == []


def test_concurrent_readers_make_one_provider_call(env, calls):
    _setup(env)
    calls.delay = 0.3
    out = []
    ts = [threading.Thread(target=lambda: out.append(_token()))
          for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert out == ["new-at"] * 8
    assert len(calls) == 1


# --- the guard: only an opted-in oauth record is ever refreshed --------------

def test_record_without_opt_in_is_never_refreshed(env, calls):
    _setup(env, _spec(refresh=None))
    assert _token() == "old-at" and calls == []
    _spec_false = _spec(refresh=False)
    from neo.domain import app_auth
    blob, state = app_auth.ensure_fresh(
        SLUG, env / "nope.json", data={"refresh_token": "x", "expires_at": 1},
        spec=_spec_false)
    assert state == "not_applicable" and calls == []


def test_slack_record_behaviour_unchanged(env, calls):
    """The shipped Slack record has no ``refresh``: an expired Slack grant
    reads exactly as before (no provider call, same token)."""
    from neo.core import connections
    from neo.domain import app_credentials, app_seed
    assert "refresh" not in app_seed.seeds()["slack"]["spec"]["oauth"]
    d = env / "users" / OWNER
    d.mkdir(parents=True, exist_ok=True)
    (d / "slack_user_token.json").write_text(json.dumps(
        {"access_token": "xoxp-blair", "refresh_token": "xoxe-1",
         "expires_at": 1, "scope": "search:read"}))
    (d / "slack_enabled.flag").touch()
    # a configured client, so a refresh WOULD fire if the guard let it
    (env / "slack_oauth_client.json").write_text(json.dumps(
        {"client_id": "1.2", "client_secret": "s"}))
    assert connections.token_path(OWNER, "slack") == d / "slack_user_token.json"
    assert app_credentials.user_token("slack", OWNER) == "xoxp-blair"
    assert calls == []


# --- the other consumers -----------------------------------------------------

def test_app_runner_identity_gets_the_refreshed_secret(env, calls, monkeypatch):
    from neo.domain import app_runner, org_apps
    _setup(env)
    ident = app_runner._identity_for(OWNER, SLUG, org_apps.get_spec(SLUG), None)
    assert ident.get("secret") == "new-at", ident
    calls.reply = (400, {"error": "invalid_grant"})
    _setup(env, blob_extra={"refresh_token": "rt-9"})  # expired again
    ident = app_runner._identity_for(OWNER, SLUG, org_apps.get_spec(SLUG), None)
    assert "secret" not in ident and ident["deny_reason"] == "reconnect needed"


def test_dashboard_reads_opted_in_record_as_auto_refresh(env, calls):
    from neo.core import integrations_registry as reg
    _setup(env)
    ig = reg.get_integration(SLUG, viewer=OWNER)
    assert ig.auto_refresh is True
    st = reg.status_for(ig, user=OWNER)
    assert st["status"] == "connected"               # expired-but-refreshable


def test_manual_refresh_button_uses_the_record_engine(env, calls):
    from neo.core import integrations_registry as reg
    tp = _setup(env, expires_in=3000, blob_extra={
        "last_refresh_error": "refresh refused: HTTP 400"})
    st = reg.refresh_oauth_token(reg.get_integration(SLUG, viewer=OWNER),
                                 OWNER)
    assert st["status"] == "connected" and len(calls) == 1
    saved = json.loads(tp.read_text())
    assert saved["access_token"] == "new-at"
    assert "last_refresh_error" not in saved
    calls.reply = (400, {"error": "invalid_grant"})
    with pytest.raises(reg.RefreshError):
        reg.refresh_oauth_token(reg.get_integration(SLUG, viewer=OWNER), OWNER)


def test_basic_client_auth_goes_in_the_header_not_the_form(env, monkeypatch):
    from neo.domain import app_auth
    seen = {}

    def fake(url, form, headers=None):
        seen.update(form=dict(form), headers=headers)
        return 200, json.dumps({"access_token": "new-at", "expires_in": 3600})

    monkeypatch.setattr(app_auth, "_post_form", fake)
    _setup(env, _spec(oauth={"client_auth": "basic"}))
    assert _token() == "new-at"
    assert "client_secret" not in seen["form"] and "client_id" not in seen["form"]
    assert seen["form"]["grant_type"] == "refresh_token"
    assert seen["headers"]["Authorization"].startswith("Basic ")


def test_basic_client_auth_on_the_first_exchange(monkeypatch):
    import base64
    import io

    from neo.domain import app_auth
    got = []

    def _urlopen(req, timeout=0):
        got.append(req)
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(app_auth.net_reach, "urlopen", _urlopen)
    client = {"client_id": "id-1", "client_secret": "made-up"}
    block = _spec(oauth={"client_auth": "basic"})["oauth"]
    app_auth.exchange_code(SLUG, block, client, "C", "https://o.example")
    form = parse_qs(got[0].data.decode())
    assert "client_secret" not in form and form["code"] == ["C"]
    pair = got[0].get_header("Authorization").removeprefix("Basic ")
    assert base64.b64decode(pair) == b"id-1:made-up"
    # The default is unchanged: in the form, no header.
    block.pop("client_auth")
    app_auth.exchange_code(SLUG, block, client, "C", "https://o.example")
    assert parse_qs(got[1].data.decode())["client_secret"] == ["made-up"]
    assert got[1].get_header("Authorization") is None


def test_client_auth_takes_two_values():
    from neo.domain import app_auth
    assert app_auth.validate_oauth(_spec(oauth={"client_auth": "header"})["oauth"])
    assert not app_auth.validate_oauth(_spec(oauth={"client_auth": "basic"})["oauth"])


def test_manual_refresh_that_was_not_saved_is_not_reported_as_done(env, calls, monkeypatch):
    from neo.core import integrations_registry as reg
    from neo.domain import app_auth
    _setup(env, expires_in=3000)

    def full(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(app_auth, "_write_blob", full)
    with pytest.raises(reg.RefreshError, match="could not be saved"):
        reg.refresh_oauth_token(reg.get_integration(SLUG, viewer=OWNER), OWNER)
    assert len(calls) == 1
