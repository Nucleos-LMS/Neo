"""Phase I-0: principal fail-open TELEMETRY (docs/IDENTITY_V2_PLAN.md).

`credentials_for()` fails OPEN on identity — an unresolvable requester is
treated as the PRIMARY user and handed the org/flat credential. That branch
is load-bearing today (background automation passes no requester), so step
I-0 observes it instead of flipping it.

These tests pin BOTH halves:
  * the observation works — every None->primary site records its call site,
    once per external call, with enough detail to fix that call site;
  * the observation changes NOTHING — the grants, paths and answers are
    byte-identical to the pre-telemetry behaviour. A telemetry commit that
    moved behaviour would be the exact "timer goes dark" failure it exists
    to prevent.

All state is tmp-scoped; no network, no real credentials. Lives in
neo/web/tests/ because that is the suite the promotion gate actually runs.
"""
from __future__ import annotations

import importlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

# Paths are relative to THIS file, never a hardcoded install path: the
# promotion gate runs the suite in a detached worktree, and an absolute path
# would make the candidate's tests measure the DEPLOYED module instead.
_REPO = Path(__file__).resolve().parents[3]
for p in (str(_REPO),):
    if p not in sys.path:
        sys.path.insert(0, p)

ALEX = "alex@example.com"
BLAIR = "blair@example.com"
STRANGER = "stranger@elsewhere.example"


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Isolated creds dir + state.db, with the telemetry caches cleared."""
    creds = tmp_path / "creds"
    creds.mkdir()
    db = tmp_path / "state.db"
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.delenv("ECHO_PRINCIPAL_FAILOPEN", raising=False)
    monkeypatch.delenv("ECHO_PRINCIPAL_TELEMETRY", raising=False)
    monkeypatch.delenv("ECHO_REQUESTER", raising=False)
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, role TEXT)")
    # BLAIR is a known member (a users row). A name with no row is a stranger.
    conn.execute("INSERT OR REPLACE INTO users (email, role) VALUES (?, 'member')",
                 (BLAIR,))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS connection_sharing "
        "(slug TEXT PRIMARY KEY, policy TEXT)")
    conn.commit()
    conn.close()

    from neo.core import connections
    importlib.reload(connections)
    # Coalescing is per-process state: a stale pending slot from another test
    # would swallow this test's first write.
    connections._failopen_pending.clear()
    connections._failopen_seen.clear()
    return connections, creds, db


def _rows(connections):
    connections.flush_principal_failopen()
    return connections.principal_failopen_rows()


def _org_token(creds: Path, slug_file: str = "clickup_token.json"):
    (creds / slug_file).write_text(json.dumps({"api_key": "k"}))


# "readai" is identity_mode=org, so it exercises the org leg. "clickup" is
# split with a flat token, so an unresolvable requester short-circuits on the
# PERSONAL leg instead — both legs fail open, in different shapes.
ORG_SLUG, ORG_FILE = "readai", "readai_token.json"


# --- the observation --------------------------------------------------------

def test_unresolved_requester_records_the_call_site(env):
    connections, creds, _db = env
    _org_token(creds)
    connections.credentials_for(None, "clickup")
    rows = _rows(connections)
    sites = {r["site"] for r in rows}
    assert "credentials_for" in sites, rows
    row = next(r for r in rows if r["site"] == "credentials_for")
    assert row["app"] == "clickup"
    assert row["person_kind"] == "absent"
    assert row["hits"] >= 1
    # The caller fingerprint must name the CALLER, never connections.py.
    assert "test_principal_failopen_telemetry.py" in row["caller"]
    assert "connections.py:" not in row["caller"]


def test_resolved_requester_records_nothing(env):
    """The telemetry must be silent on the healthy path, or the inventory is
    noise and nobody can act on it."""
    connections, creds, _db = env
    _org_token(creds)
    connections.credentials_for(ALEX, "clickup")
    connections.credentials_for(BLAIR, "clickup")
    assert _rows(connections) == []


def test_unknown_requester_is_refused_and_recorded(env):
    """A name that is not a Neo member is the closed door: it gets nothing,
    never the org's or the owner's credential, and the inventory shows who."""
    connections, creds, _db = env
    _org_token(creds)
    grant = connections.credentials_for(STRANGER, "clickup")
    assert grant.source == "none" and grant.token_path is None
    assert grant.deny_reason
    assert any(r["site"] == "credentials_for" for r in _rows(connections))


def test_blank_requester_is_distinguished_from_absent(env):
    """None is automation (fix: pass AUTOMATION_PRINCIPAL()). An empty string
    is a corruption signal. They need different fixes, so they must not share
    an inventory row."""
    connections, creds, _db = env
    _org_token(creds)
    connections.credentials_for(None, "clickup")
    connections.credentials_for("", "clickup")
    kinds = {r["person_kind"] for r in _rows(connections)
             if r["site"] == "credentials_for"}
    assert kinds == {"absent", "blank"}


def test_one_external_call_is_one_inventory_row(env):
    """credentials_for() calls token_path() internally. The inventory counts
    CALL SITES, so that must not land as two rows for one event."""
    connections, creds, _db = env
    (creds / "oauth_tokens.json").write_text(json.dumps({"access_token": "t"}))
    connections.credentials_for(None, "google_primary")
    rows = _rows(connections)
    assert [r["site"] for r in rows] == ["credentials_for"], rows


def test_direct_token_path_call_is_recorded_on_its_own(env):
    """A caller that reaches token_path() WITHOUT going through the choke
    point is exactly the kind of site a grep misses — it must still appear."""
    connections, _creds, _db = env
    connections.token_path(None, "clickup")
    assert {r["site"] for r in _rows(connections)} == {"token_path"}


def test_repeat_hits_count_up_on_one_row(env):
    """A polling caller must not grow the table without bound."""
    connections, creds, _db = env
    _org_token(creds)
    for _ in range(25):
        connections.credentials_for(None, "clickup")
    rows = [r for r in _rows(connections) if r["site"] == "credentials_for"]
    assert len(rows) == 1
    assert rows[0]["hits"] == 25


def test_env_principal_is_captured_when_the_turn_declared_one(env, monkeypatch):
    """The most actionable row of all: the turn KNEW who it was acting for and
    the call site dropped it on the floor. That one is a pure threading fix."""
    connections, creds, _db = env
    _org_token(creds)
    monkeypatch.setenv("ECHO_REQUESTER", BLAIR)
    connections.credentials_for(None, "clickup")
    row = next(r for r in _rows(connections) if r["site"] == "credentials_for")
    assert row["env_principal"] == BLAIR


def test_telemetry_can_be_switched_off(env, monkeypatch):
    connections, creds, _db = env
    _org_token(creds)
    monkeypatch.setenv("ECHO_PRINCIPAL_TELEMETRY", "0")
    connections.credentials_for(None, "clickup")
    assert _rows(connections) == []


def test_telemetry_never_raises_when_the_db_is_unwritable(env, monkeypatch):
    """Telemetry must not be able to break the action it observes."""
    connections, creds, _db = env
    _org_token(creds, ORG_FILE)
    monkeypatch.setenv("NEO_STATE_DB", "/proc/definitely/not/writable.db")
    # The refusal itself must not raise when the inventory cannot be written.
    grant = connections.credentials_for(None, ORG_SLUG)
    assert grant.source == "none" and grant.token_path is None
    # And the explicit automation principal still gets the org credential.
    ok = connections.credentials_for(
        connections.AUTOMATION_PRINCIPAL(), ORG_SLUG)
    assert ok.source == "org" and ok.token_path is not None


def test_report_renders_the_inventory(env, capsys):
    connections, creds, _db = env
    _org_token(creds)
    connections.credentials_for(None, "clickup")
    assert connections._failopen_report(["--failopen-report"]) == 0
    out = capsys.readouterr().out
    assert "credentials_for" in out
    assert "AUTOMATION_PRINCIPAL()" in out


# --- zero behaviour change (the whole point of I-0) -------------------------

def test_unresolved_requester_gets_no_org_credential(env):
    """Phase I-1: an unresolved requester gets NOTHING. It never becomes the
    owner and never borrows the org's credential."""
    connections, creds, _db = env
    _org_token(creds, ORG_FILE)
    grant = connections.credentials_for(None, ORG_SLUG)
    assert grant.source == "none"
    assert grant.token_path is None
    assert grant.requester is None
    assert "unresolved" in grant.deny_reason


def test_unresolved_requester_gets_no_personal_token(env):
    """The sharper shape of the same hole: on a personal/split leg the unknown
    requester used to be handed the primary's flat token labelled 'own'. Now
    nobody gets nothing, and so does a name that is not a member."""
    connections, creds, _db = env
    _org_token(creds)                      # flat clickup_token.json
    for who in (None, "", "   ", "unverified:someone", STRANGER):
        grant = connections.credentials_for(who, "clickup")
        assert grant.source == "none", who
        assert grant.requester is None and grant.owner is None, who
        assert grant.token_path is None, who
        assert grant.deny_reason, who


def test_unresolved_requester_still_reads_the_primarys_flat_token(env):
    connections, creds, _db = env
    assert connections.token_path(None, "clickup") == creds / "clickup_token.json"
    assert connections.token_path(None, "clickup") == \
        connections.token_path(ALEX, "clickup")


def test_is_primary_of_nothing_is_false(env):
    connections, _creds, _db = env
    assert connections.is_primary(None) is False
    assert connections.is_primary("") is False
    assert connections.is_primary(ALEX) is True
    assert connections.is_primary(BLAIR) is False


def test_resolved_grants_are_unchanged(env):
    """A requester WITH their own credential still gets exactly their own."""
    connections, creds, _db = env
    d = creds / "users" / BLAIR
    d.mkdir(parents=True)
    (d / "clickup_token.json").write_text(json.dumps({"api_key": "blair"}))
    grant = connections.credentials_for(BLAIR, "clickup")
    assert grant.source == "own"
    assert grant.token_path == d / "clickup_token.json"


# --- the Phase I-1 scaffolding ---------------------------------------------

def test_automation_principal_is_explicit_and_implicit_gets_nothing(env):
    """A timer says who it runs as, BY NAME (AUTOMATION_PRINCIPAL(), today the
    primary user). That works and records nothing. The same call with None,
    which used to mean "the owner", now gets nothing and is recorded."""
    connections, creds, _db = env
    _org_token(creds, ORG_FILE)
    assert connections.AUTOMATION_PRINCIPAL() == ALEX
    explicit = connections.credentials_for(
        connections.AUTOMATION_PRINCIPAL(), ORG_SLUG)
    implicit = connections.credentials_for(None, ORG_SLUG)
    assert explicit.source == "org" and explicit.token_path == creds / ORG_FILE
    assert implicit.source == "none" and implicit.token_path is None
    # ...and the explicit call is NOT a fail-open, so it stays out of the
    # inventory. Only the implicit one is recorded.
    rows = [r for r in _rows(connections) if r["site"] == "credentials_for"]
    assert len(rows) == 1 and rows[0]["hits"] == 1


def test_automation_principal_follows_the_configured_primary(env, monkeypatch):
    connections, _creds, _db = env
    monkeypatch.setenv("ECHO_PRIMARY_USER", "ops@example.net")
    assert connections.AUTOMATION_PRINCIPAL() == "ops@example.net"


def test_failopen_switch_is_readable_and_off_by_default(env, monkeypatch):
    """The rollback switch can be set on a unit AHEAD of the flip."""
    connections, _creds, _db = env
    assert connections.failopen_enabled() is False
    monkeypatch.setenv("ECHO_PRINCIPAL_FAILOPEN", "1")
    assert connections.failopen_enabled() is True
    monkeypatch.setenv("ECHO_PRINCIPAL_FAILOPEN", "0")
    assert connections.failopen_enabled() is False


# --- the other instrumented sites ------------------------------------------

def test_device_lookup_records_its_call_site(env, monkeypatch):
    connections, _creds, db = env
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    from neo.core import devices
    importlib.reload(devices)
    assert devices.visible_devices(None) == []       # behaviour unchanged
    sites = {r["site"] for r in _rows(connections)}
    assert "devices.visible_devices" in sites


def test_device_lookup_with_a_requester_records_nothing(env, monkeypatch):
    connections, _creds, db = env
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    from neo.core import devices
    importlib.reload(devices)
    devices.visible_devices(BLAIR)
    assert _rows(connections) == []


def test_ownerless_send_records_its_call_site(env):
    """An ownerless send is recorded AND refused (multi-user phase 2); the
    old "send from Alex" answer survives only behind the rollback switch."""
    connections, _creds, _db = env
    from neo.domain import draft_send
    with pytest.raises(draft_send.DraftSendError):
        draft_send._delegated_token_path({"_sender_email": ""})
    sites = {r["site"] for r in _rows(connections)}
    assert "draft_send._delegated_token_path" in sites


def test_owned_send_records_nothing(env):
    connections, _creds, _db = env
    from neo.domain import draft_send
    assert draft_send._delegated_token_path({"_sender_email": ALEX}) is None
    assert _rows(connections) == []
