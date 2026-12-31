"""Regression guards: the credential-vault ACL self-repair and
error honesty when the vault is unreadable from the turn process.

The defect: ``credentials/users/`` carried ``user:echo:r--`` (no ``x``), so
the turn account could not traverse into any user dir; every per-file
``setfacl u:<legacy account>:r`` had been a silent no-op since that legacy
service account was deleted; and the resulting PermissionError was reported as
"not connected" instead of as an infrastructure fault.
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]

# Tests import the tree they live in (promotion-gate rule). The runtime venv
# carries a .pth that puts the DEPLOYED checkout on sys.path, so inside a
# selfmod worktree ``neo`` may already resolve to the deployed tree — purge it
# so this file measures the candidate, not production.
import neo as _neo_probe  # noqa: E402
if Path(_neo_probe.__file__).resolve().parent.parent != _REPO:
    for _m in [k for k in list(sys.modules)
               if k == "neo" or k.startswith("neo.")]:
        del sys.modules[_m]
    sys.modules.pop("neo.core.connections", None)
del _neo_probe


@pytest.fixture
def conns(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex@example.com")
    from neo.core import connections
    importlib.reload(connections)
    return connections


# ---------------------------------------------------------------------------
# _stat_state — the three-way stat
# ---------------------------------------------------------------------------

def test_stat_state_absent_and_ok(conns, tmp_path):
    assert conns._stat_state(None) == "absent"
    assert conns._stat_state(tmp_path / "nope.json") == "absent"
    p = tmp_path / "tok.json"
    p.write_text("{}")
    assert conns._stat_state(p) == "ok"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permission bits")
def test_stat_state_unreadable_on_permission_error(conns, tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    target = locked / "tok.json"
    target.write_text("{}")
    locked.chmod(0o000)
    try:
        assert conns._stat_state(target) == "unreadable"
        # the fail-closed helper still answers False, never raises
        assert conns._exists_quietly(target) is False
    finally:
        locked.chmod(0o755)


# ---------------------------------------------------------------------------
# credentials_for — an unreadable OWN vault is a named fault, not a disconnect
# ---------------------------------------------------------------------------

def _force_unreadable(monkeypatch, conns, path: Path):
    real = conns._stat_state

    def fake(p):
        if p is not None and Path(p) == path:
            return "unreadable"
        return real(p)

    monkeypatch.setattr(conns, "_stat_state", fake)


def test_unreadable_own_vault_sets_deny_reason(conns, monkeypatch, tmp_path):
    user = "member_a@example.com"
    conns.register_identity(user)   # a known member; only their vault is unreadable
    own = conns.token_path(user, "slack")
    assert own is not None
    monkeypatch.setattr(conns, "identity_mode", lambda app: "personal")
    _force_unreadable(monkeypatch, conns, own)
    grant = conns.credentials_for(user, "slack", action="test")
    assert grant.token_path is None
    assert grant.source == "none"
    assert grant.deny_reason and "UNREADABLE" in grant.deny_reason
    assert "not a disconnect" in grant.deny_reason.lower() or \
        "NOT a disconnect" in grant.deny_reason


def test_absent_own_vault_keeps_plain_none_grant(conns, monkeypatch):
    """A genuinely missing credential still resolves to a bare none-grant
    (the CONNECT_CARD path) — no fault language."""
    monkeypatch.setattr(conns, "identity_mode", lambda app: "personal")
    conns.register_identity("member_a@example.com")   # a known member, nothing connected
    grant = conns.credentials_for("member_a@example.com", "slack", action="test")
    assert grant.token_path is None
    assert not grant.deny_reason


# ---------------------------------------------------------------------------
# slack_api._user_client — surfaces the fault verbatim
# ---------------------------------------------------------------------------

def test_user_client_surfaces_vault_fault(conns, monkeypatch):
    from neo.channels.slack import slack_api
    monkeypatch.setattr(slack_api, "_user_token", lambda requester=None: None)

    class _G:
        deny_reason = "slack credential vault for member_a is UNREADABLE (test)"

    monkeypatch.setattr(
        conns, "credentials_for",
        lambda person, app, action=None, **kw: _G(),
    )
    with pytest.raises(RuntimeError) as e:
        slack_api._user_client("member_a@example.com")
    assert "UNREADABLE" in str(e.value)
    assert "Connect Slack" not in str(e.value)


def test_user_client_disconnected_message_directs_connect_card(
        conns, monkeypatch):
    from neo.channels.slack import slack_api
    monkeypatch.setattr(slack_api, "_user_token", lambda requester=None: None)

    class _G:
        deny_reason = None

    monkeypatch.setattr(
        conns, "credentials_for",
        lambda person, app, action=None, **kw: _G(),
    )
    with pytest.raises(RuntimeError) as e:
        slack_api._user_client("member_a@example.com")
    assert "CONNECT_CARD" in str(e.value)


# ---------------------------------------------------------------------------
# vault_acl — the repair stamps rX + default rX, as the right account
# ---------------------------------------------------------------------------

def test_turn_account_is_a_real_resolvable_name():
    from neo.core import vault_acl
    from neo.core import paths
    # The constant must never regress to a deleted legacy account: it is the
    # configured service user (NEO_USER, default "neo").
    assert vault_acl.TURN_ACCOUNT == paths.service_user()


def test_acl_read_user_constants_track_turn_account():
    from neo.core import vault_acl
    from neo.core import integrations_registry
    assert integrations_registry.ACL_READ_USER == vault_acl.TURN_ACCOUNT


def test_repair_invokes_recursive_and_default_acls(monkeypatch, tmp_path):
    from neo.core import vault_acl
    users = tmp_path / "users"
    (users / "member_a@example.com").mkdir(parents=True)
    calls: list[list[str]] = []

    class _P:
        returncode = 0
        stderr = b""

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return _P()

    monkeypatch.setattr(vault_acl.subprocess, "run", fake_run)
    monkeypatch.setattr(vault_acl.shutil, "which", lambda n: "/usr/bin/setfacl")
    out = vault_acl.repair(users, account="echo")
    assert out["ok"] is True
    flat = ["\x00".join(c) for c in calls]
    # recursive grant with BOTH the access and the default entry
    assert any("-R" in c and "u:echo:rX" in c and "d:u:echo:rX" in c
               and str(users) in c for c in calls), calls
    # the parent dir's default ACL is repaired too (it stamped the bad mask)
    assert any(str(tmp_path) in c and "d:u:echo:rX" in c and "-R" not in c
               for c in calls), flat


def test_repair_missing_dir_is_a_clean_no(monkeypatch, tmp_path):
    from neo.core import vault_acl
    out = vault_acl.repair(tmp_path / "absent", account="echo")
    assert out["ok"] is False


def test_repair_at_startup_skips_unprivileged(monkeypatch):
    from neo.core import vault_acl
    called = {"n": 0}
    monkeypatch.setattr(vault_acl, "repair", lambda *a, **k: called.__setitem__("n", 1))
    monkeypatch.setattr(vault_acl.os, "geteuid", lambda: 1000)
    vault_acl.repair_at_startup()
    assert called["n"] == 0
