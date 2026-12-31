"""Unattended callers under fail-closed identity.

A sender gets only what their own Neo account gives them; an unknown or failed
lookup gets nothing and never becomes the owner. The flip side, pinned here:
timers, pollers, reminder wakes and sweeps must NAME who they run as, so none
of them silently gets nothing. Each test says which caller it stands for.

All state is tmp-scoped; no network, no real credential.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import types

import pytest

OWNER = "owner@example.com"
MEMBER = "member@example.com"
STRANGER = "stranger@evil.example"


@pytest.fixture
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("NEO_PRIMARY_USER", OWNER)
    monkeypatch.setenv("NEO_PRINCIPAL_TELEMETRY", "0")
    for v in ("NEO_PRINCIPAL_FAILOPEN", "ECHO_PRINCIPAL_FAILOPEN", "NEO_REQUESTER",
              "ECHO_REQUESTER", "NEO_TURN_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    from neo.core import connections
    connections._hidden_memo.clear()
    c = sqlite3.connect(str(db))
    c.execute("CREATE TABLE users (email TEXT PRIMARY KEY, role TEXT)")
    c.execute("CREATE TABLE connection_sharing (slug TEXT PRIMARY KEY, policy TEXT)")
    c.execute("INSERT INTO users VALUES (?, 'owner')", (OWNER,))
    c.execute("INSERT INTO users VALUES (?, 'member')", (MEMBER,))
    for slug in ("github", "clickup"):
        c.execute("INSERT INTO connection_sharing VALUES (?, 'org')", (slug,))
    c.commit()
    c.close()
    for slug in ("github", "clickup"):
        (creds / connections._legacy_filename(slug)).write_text(
            json.dumps({"access_token": "ORG-" + slug}))
    return creds


# --- timers / sweeps / pollers (no requester, no turn) ----------------------

@pytest.mark.parametrize("slug", ["github", "clickup"])
def test_timer_wrapper_call_names_the_automation_principal(env, slug):
    """Caller: any detached job, cron sweep or poller that calls an owned
    wrapper with no requester declared. It acts as the org and still gets the
    org credential."""
    from neo.core import connections
    p = connections.resolve_token_file(slug)
    assert p is not None and p.name == connections._legacy_filename(slug)


def test_automation_principal_is_a_known_principal(env):
    from neo.core import connections
    who = connections.AUTOMATION_PRINCIPAL()
    assert who == OWNER and connections._known_principal(who)
    for slug in ("github", "clickup"):
        g = connections.credentials_for(who, slug)
        assert g.available and g.source in ("org", "own"), slug  # split apps: the owner's own


def test_instance_without_a_primary_fails_loudly_not_silently(env, monkeypatch):
    """No primary configured: a timer's wrapper call raises CredentialDenied
    with the reason instead of quietly returning an empty path."""
    from neo.core import connections
    monkeypatch.delenv("NEO_PRIMARY_USER", raising=False)
    monkeypatch.delenv("ECHO_PRIMARY_USER", raising=False)
    monkeypatch.setattr(connections, "_primary", lambda: "")
    with pytest.raises(connections.CredentialDenied):
        connections.resolve_token_file("github")


def test_default_graph_clients_do_not_depend_on_a_requester(env, monkeypatch):
    """Callers: triage, meeting scan, the email poller and the
    send poller build GraphClient()/AppOnlyGraphClient() from the org's own
    token file. They never ask the identity choke point, so closing it cannot
    starve them."""
    from neo.core import connections
    from neo.domain import ms_graph

    def boom(*a, **k):
        raise AssertionError("the default Graph client asked the identity choke point")

    monkeypatch.setattr(connections, "credentials_for", boom)
    monkeypatch.setattr(connections, "token_path", boom)
    ms_graph.GraphClient()
    try:
        ms_graph.AppOnlyGraphClient()
    except AssertionError:
        raise
    except Exception:  # noqa: BLE001 - missing app credentials is not identity
        pass


# --- a failed lookup inside a turn is not a timer ---------------------------

def test_blank_requester_inside_a_turn_is_refused_not_the_owner(env, monkeypatch):
    """A turn that lost its requester carries a turn token. Its wrapper call
    must be refused, never quietly answered with the owner's credential."""
    from neo.core import connections
    monkeypatch.setenv("NEO_TURN_TOKEN", "t-123")
    with pytest.raises(connections.CredentialDenied):
        connections.resolve_token_file("github")
    with pytest.raises(connections.CredentialDenied):
        connections.resolve_token_file("github", user="")


def test_known_member_inside_a_turn_still_gets_the_org_credential(env, monkeypatch):
    from neo.core import connections
    monkeypatch.setenv("NEO_TURN_TOKEN", "t-123")
    monkeypatch.setenv("NEO_REQUESTER", MEMBER)
    assert connections.resolve_token_file("github") is not None


# --- reminder / detach / continuation wakes ---------------------------------

class _Store:
    def __init__(self, rows):
        self.rows = rows

    def list_vulcan_messages(self, _n):
        return self.rows

    def resolve_alias(self, a):
        return None


def _msg(author, principal=None):
    return {"author": author, "kind": "message", "principal": principal,
            "source": "web"}


def test_reminder_wake_runs_as_the_person_it_names(env):
    """Caller: a fired reminder / detach wake stamps the human in its principal
    column; the turn runs as them and gets their (org-shared) credential."""
    from neo.core import connections, workspace_guard
    store = _Store([_msg(MEMBER), _msg("reminder", MEMBER)])
    task = {"task_number": 1, "owner_email": OWNER}
    who = workspace_guard.turn_requester(store, task)
    assert who == MEMBER
    assert connections.credentials_for(who, "github").available


def test_wake_with_no_human_runs_as_the_task_owner(env):
    from neo.core import connections, workspace_guard
    store = _Store([_msg("reminder")])
    task = {"task_number": 2, "owner_email": OWNER}
    who = workspace_guard.turn_requester(store, task)
    assert who == OWNER
    assert connections.credentials_for(who, "github").available


def test_wake_naming_a_non_email_principal_gets_nothing(env):
    from neo.core import connections, workspace_guard
    store = _Store([_msg("reminder", "not-an-email")])
    who = workspace_guard.turn_requester(store, {"task_number": 3,
                                                 "owner_email": OWNER})
    g = connections.credentials_for(who, "github")
    assert not g.available and g.deny_reason and g.token_path is None


# --- org mailbox, devices ---------------------------------------------------

def test_org_mailbox_asked_for_by_name_gets_its_token(env, monkeypatch):
    """Caller: mail.for_org (echo@ style sender, send poller, triage notices)."""
    from neo.core import connections
    from neo.domain import mail
    monkeypatch.setattr(mail, "_declared_providers",
                        lambda: [("github", "microsoft_graph")])
    acct = mail.for_org("github")
    assert acct.slug == "github"
    assert str(acct._token_path).endswith(connections._legacy_filename("github"))


def test_device_calls_need_a_named_principal(env):
    """Caller: org automation that drives a paired device must pass
    AUTOMATION_PRINCIPAL(); None is refused (it is nobody)."""
    from neo.core import connections, devices
    assert devices._who_or_refuse("test", None) is None
    assert devices._who_or_refuse("test", "   ") is None
    assert devices._who_or_refuse("test", connections.AUTOMATION_PRINCIPAL()) == OWNER
