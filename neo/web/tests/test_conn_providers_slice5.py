"""Slice 5: the last env/.env/file lookups go through the
connection providers.

Pins:
  * app-only Microsoft Graph (AppOnly._mint, EmailApp, the support-sweep gate)
    resolves org settings, then MICROSOFT_* env, then (AppOnly only) the m365
    client file, per field. The tenant never falls back to 'common';
  * the Slack connect engine (app_auth.load_client) lays the org's settings +
    vault app over the creds file, and never reads env;
  * reconcile reads the instance env file ONLY when the vault has no Slack bot token;
  * ``tools/org_seed.py providers`` moves only what sign-in reads today,
    skips what is already set, never prints a value, and writes only with
    --apply --as.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import conn_providers as cp  # noqa: E402
from neo.core import org_config  # noqa: E402
from neo.core.conn_providers import microsoft as ms  # noqa: E402

_ENV = ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "MICROSOFT_CLIENT_ID",
        "MICROSOFT_CLIENT_SECRET", "MICROSOFT_TENANT_ID", "M365_OAUTH_CLIENT_PATH",
        "SLACK_CLIENT_ID", "SLACK_CLIENT_SECRET", "SLACK_BOT_TOKEN")


@pytest.fixture()
def iso(tmp_path, monkeypatch):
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


def _m365_file(creds: Path, **kw) -> None:
    (creds / "m365_oauth_client.json").write_text(json.dumps(kw))


# ---------------------------------------------------------------------------
# app-only Microsoft
# ---------------------------------------------------------------------------

def test_app_only_env_then_settings(iso, monkeypatch):
    monkeypatch.setenv("MICROSOFT_TENANT_ID", "tenant-env")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "cid-env")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "sec-env")
    assert ms.app_only(files=False) == ("tenant-env", "cid-env", "sec-env")
    iso["settings"]["oauth_microsoft_tenant"] = "tenant-set"
    iso["settings"]["oauth_microsoft_client_id"] = "cid-set"
    assert ms.app_only(files=False)[:2] == ("tenant-set", "cid-set")


def test_app_only_tenant_never_common(iso):
    assert ms.app_only(files=True) == ("", "", "")
    assert ms.app_only(files=False)[0] == ""


def test_app_only_file_per_field_only_when_files(iso, monkeypatch):
    _m365_file(iso["creds"], client_id="cid-file", client_secret="sec-file",
               tenant_id="tenant-file")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "cid-env")
    t, c, s = ms.app_only(files=True)
    assert (t, c, s) == ("tenant-file", "cid-env", "sec-file")
    assert ms.app_only(files=False)[:2] == ("", "cid-env")


def test_app_only_honours_client_path_override(iso, tmp_path, monkeypatch):
    other = tmp_path / "elsewhere.json"
    other.write_text(json.dumps({"client_id": "cid-o", "client_secret": "sec-o",
                                 "tenant_id": "tenant-o"}))
    _m365_file(iso["creds"], client_id="cid-file", tenant_id="tenant-file")
    monkeypatch.setenv("M365_OAUTH_CLIENT_PATH", str(other))
    t, c, _ = ms.app_only(files=True)
    assert (t, c) == ("tenant-o", "cid-o")


def test_apponly_mint_uses_settings(iso, monkeypatch):
    from neo.domain import ms_graph
    iso["settings"]["oauth_microsoft_tenant"] = "tenant-set"
    iso["settings"]["oauth_microsoft_client_id"] = "cid-set"
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "sec-env")
    seen = {}

    def fake_http(self, method, url, *, data=None, json_body=None, headers=None):
        seen["url"], seen["data"] = url, data.decode()
        return 200, json.dumps({"access_token": "a", "expires_in": 3600}), b""
    monkeypatch.setattr(ms_graph.GraphAppOnlyClient, "_http_request", fake_http, raising=False)
    client = ms_graph.GraphAppOnlyClient()
    try:
        client._mint()
    except Exception:  # noqa: BLE001 -- only the request shape matters here
        pass
    assert "tenant-set" in seen["url"]
    assert "client_id=cid-set" in seen["data"]


def test_apponly_mint_refuses_without_tenant(iso, monkeypatch):
    from neo.domain import ms_graph
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "cid")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "sec")
    with pytest.raises(ms_graph.GraphCredentialError):
        ms_graph.GraphAppOnlyClient()._mint()


def test_email_app_env_unchanged_and_settings_win(iso, monkeypatch):
    from neo.domain import email_app
    monkeypatch.setenv("MICROSOFT_TENANT_ID", "tenant-env")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "cid-env")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "sec-env")
    a = email_app.AppOnlyGraphClient(mailbox="box@example.com")
    assert (a.tenant_id, a.client_id, a.client_secret) == ("tenant-env", "cid-env", "sec-env")
    iso["settings"]["oauth_microsoft_client_id"] = "cid-set"
    assert email_app.AppOnlyGraphClient(mailbox="box@example.com").client_id == "cid-set"
    explicit = email_app.AppOnlyGraphClient(tenant_id="t", client_id="c", client_secret="s",
                                  mailbox="box@example.com")
    assert (explicit.tenant_id, explicit.client_id, explicit.client_secret) == ("t", "c", "s")


def test_email_app_never_reads_client_file(iso):
    from neo.domain import email_app
    _m365_file(iso["creds"], client_id="cid-file", tenant_id="tenant-file")
    a = email_app.AppOnlyGraphClient(mailbox="box@example.com")
    assert (a.tenant_id, a.client_id) == ("", "")


# ---------------------------------------------------------------------------
# Slack connect engine
# ---------------------------------------------------------------------------

def _slack_file(creds: Path, **kw) -> None:
    (creds / "slack_oauth_client.json").write_text(json.dumps(kw))


def test_load_client_file_only_unchanged(iso, monkeypatch):
    from neo.domain import app_auth
    monkeypatch.setenv("SLACK_CLIENT_ID", "cid-env")  # env is never read here
    with pytest.raises(app_auth.ClientMissing):
        app_auth.load_client("slack")
    _slack_file(iso["creds"], client_id="cid-file", client_secret="sec-file",
                redirect_uri="https://x.example/cb")
    assert app_auth.load_client("slack") == {
        "client_id": "cid-file", "client_secret": "sec-file",
        "redirect_uri": "https://x.example/cb"}


def test_load_client_settings_override_drops_stale_secret(iso):
    from neo.domain import app_auth
    _slack_file(iso["creds"], client_id="cid-file", client_secret="sec-file",
                redirect_uri="https://x.example/cb")
    iso["settings"]["oauth_slack_client_id"] = "cid-set"
    got = app_auth.load_client("slack")
    assert got["client_id"] == "cid-set"
    assert "client_secret" not in got  # the file's secret is the OLD app's
    assert got["redirect_uri"] == "https://x.example/cb"
    iso["vault"]["slack_app"] = "sec-vault"
    assert app_auth.load_client("slack")["client_secret"] == "sec-vault"


def test_load_client_settings_same_client_keeps_file_secret(iso):
    from neo.domain import app_auth
    _slack_file(iso["creds"], client_id="cid", client_secret="sec-file")
    iso["settings"]["oauth_slack_client_id"] = "cid"
    assert app_auth.load_client("slack")["client_secret"] == "sec-file"


def test_load_client_settings_without_file(iso):
    from neo.domain import app_auth
    iso["settings"]["oauth_slack_client_id"] = "cid-set"
    iso["vault"]["slack_app"] = "sec-vault"
    assert app_auth.load_client("slack") == {"client_id": "cid-set",
                                             "client_secret": "sec-vault"}


def test_load_client_other_slugs_ignore_provider_settings(iso):
    from neo.domain import app_auth
    iso["settings"]["oauth_slack_client_id"] = "cid-set"
    with pytest.raises(app_auth.ClientMissing):
        app_auth.load_client("notion")


# ---------------------------------------------------------------------------
# reconcile: .env only when the vault is empty
# ---------------------------------------------------------------------------

def test_reconcile_skips_dotenv_when_vault_has_token(iso, monkeypatch):
    from neo.web import reconcile
    import pathlib
    reads = []
    real = pathlib.Path.read_text

    from neo.core import paths as _paths
    env_name = pathlib.Path(_paths.env_file()).name

    def spy(self, *a, **kw):
        if self.name == env_name:
            reads.append(str(self))
            return "SLACK_BOT_TOKEN=xoxb-from-dotenv\n"
        return real(self, *a, **kw)
    monkeypatch.setattr(pathlib.Path, "read_text", spy)
    iso["vault"]["app:slack:bot"] = "xoxb-vault"
    reconcile._ensure_slack_token()
    assert reads == [] and "SLACK_BOT_TOKEN" not in os.environ
    iso["vault"].clear()
    reconcile._ensure_slack_token()
    assert len(reads) == 1
    assert os.environ.get("SLACK_BOT_TOKEN") == "xoxb-from-dotenv"
    monkeypatch.delenv("SLACK_BOT_TOKEN")


# ---------------------------------------------------------------------------
# tools/org_seed.py providers
# ---------------------------------------------------------------------------

def _seed_mod():
    spec = importlib.util.spec_from_file_location(
        "org_seed_t", ROOT / "tools" / "org_seed.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _plan(mod):
    return {(s["kind"], s["name"]): s for s in mod.provider_plan()}


def test_seed_plan_moves_only_what_signin_reads(iso, monkeypatch):
    mod = _seed_mod()
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "gcid-env")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "gsec-env")
    monkeypatch.setenv("MICROSOFT_TENANT_ID", "tenant-env")
    _m365_file(iso["creds"], client_id="mcid-file", client_secret="msec-file")
    _slack_file(iso["creds"], client_id="scid-file", client_secret="ssec-file")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-123")
    plan = _plan(mod)
    assert plan[("setting", "oauth_google_client_id")]["value"] == "gcid-env"
    assert plan[("secret", "google_app")]["value"] == "gsec-env"
    assert plan[("setting", "oauth_microsoft_tenant")]["value"] == "tenant-env"
    # Microsoft sign-in never read the client file for the client id.
    assert ("setting", "oauth_microsoft_client_id") not in plan
    # Slack sign-in DID read its file.
    assert plan[("setting", "oauth_slack_client_id")]["value"] == "scid-file"
    assert plan[("secret", "app:slack:bot")]["value"] == "xoxb-123"


def test_seed_plan_idempotent_and_shape_checked(iso, monkeypatch):
    mod = _seed_mod()
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "gcid-env")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "gsec-env")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "not-a-bot-token")
    iso["settings"]["oauth_google_client_id"] = "gcid-env"
    iso["vault"]["google_app"] = "gsec-env"
    # An org tenant already set is never rewritten, even with env present.
    monkeypatch.setenv("MICROSOFT_TENANT_ID", "tenant-env")
    iso["settings"]["oauth_microsoft_tenant"] = "tenant-org"
    assert mod.provider_plan() == []


def test_seed_cli_dry_run_never_prints_values(iso, monkeypatch, capsys):
    mod = _seed_mod()
    monkeypatch.setattr(mod, "_boot", lambda db: None)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "gcid-env")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "gsec-SECRETVALUE")
    writes = []
    monkeypatch.setattr(org_config, "set", lambda *a, **kw: writes.append(a))
    from neo.core import app_secrets
    monkeypatch.setattr(app_secrets, "upsert", lambda *a, **kw: writes.append(a))
    assert mod.main(["providers"]) == 0
    out = capsys.readouterr().out
    assert "gsec-SECRETVALUE" not in out and "gcid-env" not in out
    assert "would set: secret google_app" in out
    assert writes == []
    assert mod.main(["providers", "--apply"]) == 2
    assert writes == []
    assert mod.main(["providers", "--apply", "--as", "admin@example.com"]) == 0
    assert ("oauth_google_client_id", "gcid-env") in writes
    assert ("google_app", "gsec-SECRETVALUE") in writes
    assert "gsec-SECRETVALUE" not in capsys.readouterr().out
