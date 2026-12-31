"""Scheduled server scripts under the fail-closed account rule (cron-trace).

Each test stands for a crontab / systemd job (or the neo-slack service) that
runs with NO turn: no NEO_REQUESTER, no NEO_TURN_TOKEN. The rule is that such a
job still gets what it uses today, by naming AUTOMATION_PRINCIPAL() (org
credentials) or by never asking the account layer at all (bot token, app-only
Graph, vault, direct files). A lookup that wants a PERSON's own credential
(Slack user token) is refused, and none of the scheduled jobs asks for one.

No network, no real credential; all state is tmp-scoped.
"""
from __future__ import annotations

import json
import os
import sqlite3

import pytest

OWNER = "owner@example.com"


@pytest.fixture
def cron_env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("NEO_PRIMARY_USER", OWNER)
    monkeypatch.setenv("NEO_PRINCIPAL_TELEMETRY", "0")
    for v in ("NEO_PRINCIPAL_FAILOPEN", "ECHO_PRINCIPAL_FAILOPEN", "NEO_REQUESTER",
              "ECHO_REQUESTER", "NEO_TURN_TOKEN", "ECHO_TURN_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    from neo.core import connections
    connections._hidden_memo.clear()
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE users (email TEXT PRIMARY KEY, role TEXT)")
    c.execute("CREATE TABLE connection_sharing (slug TEXT PRIMARY KEY, policy TEXT)")
    c.execute("INSERT INTO users VALUES (?, 'owner')", (OWNER,))
    for slug in ("clickup", "metabase"):
        c.execute("INSERT INTO connection_sharing VALUES (?, 'org')", (slug,))
    c.commit()
    c.close()
    for slug in ("clickup", "metabase"):
        (creds / connections._legacy_filename(slug)).write_text(
            json.dumps({"access_token": "ORG-" + slug}))
    return creds


def _refuse_account_layer(monkeypatch):
    """Any call into the per-person lookup raises: proves a caller never made it."""
    from neo.core import connections

    def boom(*a, **k):
        raise AssertionError("account lookup made by a job that must not make one")
    for name in ("credentials_for", "token_path", "flag_path", "own_token_path"):
        monkeypatch.setattr(connections, name, boom)


def test_the_tests_run_the_clone_not_the_deployed_tree():
    import neo
    from pathlib import Path
    repo = Path(__file__).resolve().parents[2]
    assert Path(neo.__file__).resolve().is_relative_to(repo)


# --- qa_sweep tick (clickup_sweep) ---

@pytest.mark.parametrize("module,path", [
    ("clickup", "neo.domain.clickup"),
    ("metabase", "neo.domain.app_plugins.metabase.client")])
def test_job_with_no_person_gets_the_org_file_by_name(cron_env, module, path):
    """qa_sweep (clickup_sweep), neo_aggregator, contacts: ClickUp/Metabase
    wrappers with no user."""
    import importlib
    from neo.core import connections
    mod = importlib.import_module(path)
    tok, _flag = mod._resolve(None, None)
    assert tok.name == connections._legacy_filename(module)
    assert tok.parent == cron_env


def test_a_bot_binding_a_named_owner_keeps_working(cron_env):
    """qa_sweep's default_client passes user=<job owner>: a known person on an
    org-shared slug still resolves to the org file."""
    from neo.core import connections
    from neo.domain import clickup
    tok, _ = clickup._resolve(OWNER, None)
    assert tok.name == connections._legacy_filename("clickup")


def test_a_job_inside_a_turn_without_a_requester_is_still_refused(cron_env, monkeypatch):
    """The other side: a turn token with no requester never becomes the owner."""
    from neo.core import connections
    monkeypatch.setenv("NEO_TURN_TOKEN", "t")
    with pytest.raises(connections.CredentialDenied):
        connections.resolve_token_file("clickup")


# --- courier, neo-slack service, bot posts, app-only mail, plain Graph -------

def test_slack_bot_and_app_tokens_need_no_person(cron_env, monkeypatch):
    """neo-slack (bot.py apps._raw), courier send_dm, usage report: the org
    token accessor takes no requester and never asks the account layer."""
    _refuse_account_layer(monkeypatch)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-1-fake")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-1-fake")
    from neo.domain import app_credentials
    assert app_credentials.org_token("slack", "bot", env_fallback="SLACK_BOT_TOKEN") == "xoxb-1-fake"
    assert app_credentials.org_token("slack", "app", env_fallback="SLACK_APP_TOKEN") == "xapp-1-fake"


def test_default_graph_client_never_asks_the_account_layer(cron_env, monkeypatch):
    """tenant_scan nightly (GraphClient()), triage, email poll, send_poll."""
    _refuse_account_layer(monkeypatch)
    from neo.domain import ms_graph
    c = ms_graph.GraphClient()
    assert str(c.token_path) == str(ms_graph.DEFAULT_TOKEN_PATH)


def test_app_only_graph_client_never_asks_the_account_layer(cron_env, monkeypatch):
    """courier email, usage report, email poll: the app-only client."""
    _refuse_account_layer(monkeypatch)
    from neo.domain import email_app
    try:
        email_app.AppOnlyGraphClient()
    except AssertionError:
        raise
    except Exception:  # noqa: BLE001 - no tenant config in a test is fine; no lookup is the point
        pass


# --- fleet feeder / publish-logins -------------------------------------------

def test_fleet_feeder_primary_checks_still_answer(cron_env):
    """fleet_app publish-logins uses connections._primary(); feed uses
    is_primary(<job user>) behind its own falsy guard."""
    from neo.core import connections
    assert connections._primary() == OWNER
    assert connections.is_primary(OWNER) is True
    assert connections.is_primary("someone@example.com") is False
    assert connections.is_primary(None) is False
    assert connections.is_primary("") is False


# --- a job that wants a PERSON's own credential gets nothing -----------------

def test_cron_job_asking_for_a_slack_user_token_is_refused(cron_env):
    """No scheduled job in the crontab does this (verified by reading each
    script); an ad-hoc script with no turn gets None, never the owner's token."""
    from neo.channels.slack import slack_api
    assert slack_api._user_token() is None
    assert slack_api._user_token_path() is None
