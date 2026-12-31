"""Tests for the per-user connection store foundation (connections.py)."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest



@pytest.fixture
def conns(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setenv("NEO_PRIMARY_USER", "alex@example.com")
    from neo.core import connections
    importlib.reload(connections)
    return connections


def test_primary_user_resolves_to_legacy_flat_path(conns, tmp_path):
    # Alex (primary) keeps the flat single-tenant path — zero breakage.
    p = conns.token_path("alex@example.com", "ms_graph")
    assert p == tmp_path / "ms_graph_token.json"
    # unknown/None user is treated as primary for back-compat
    assert conns.token_path(None, "ms_graph") == tmp_path / "ms_graph_token.json"


def test_other_user_resolves_to_per_user_namespace(conns, tmp_path):
    p = conns.token_path("member_a@example.com", "ms_graph")
    assert p == tmp_path / "users" / "member_a@example.com" / "ms_graph_token.json"


def test_identity_registry_maps_slack_and_phone(conns):
    conns.register_identity(
        "alex@example.com", slack_uid="UEXAMPLE01", phone="+15555550101"
    )
    assert conns.canonical_user(slack_uid="UEXAMPLE01") == "alex@example.com"
    assert conns.canonical_user(phone="+15555550101") == "alex@example.com"
    assert conns.canonical_user(email="Alex@Example.com") == "alex@example.com"
    assert conns.canonical_user(slack_uid="UNKNOWN") is None


def test_is_primary(conns):
    assert conns.is_primary("alex@example.com")
    assert not conns.is_primary(None)   # Phase I-1: nobody is not the primary
    assert not conns.is_primary("")
    assert not conns.is_primary("member_a@example.com")


def test_alias_of_primary_pools_to_legacy_paths(conns, tmp_path):
    """A person's SECONDARY login (e.g. adm-alex@) is a registered alias of
    the primary and must pool with the primary's connections — resolve to the
    legacy flat files and count as primary — NOT get its own empty namespace.
    (Regression guard for the fix: adm-alex@ showed "0 connected"
    because token_path compared the raw email to PRIMARY_USER without
    resolving aliases first.)"""
    conns.register_identity("alex@example.com", aliases=["adm-alex@example.com"])
    # alias → primary → legacy flat path (same file Alex uses)
    assert conns.token_path("adm-alex@example.com", "ms_graph") == tmp_path / "ms_graph_token.json"
    assert conns.flag_path("adm-alex@example.com", "ms_graph") == tmp_path / "ms_graph_enabled.flag"
    assert conns.is_primary("adm-alex@example.com")
    # a genuinely different (non-alias) user still gets their own namespace
    assert conns.token_path("member_a@example.com", "ms_graph") == tmp_path / "users" / "member_a@example.com" / "ms_graph_token.json"
    assert not conns.is_primary("member_a@example.com")


def test_register_identity_is_idempotent(conns):
    conns.register_identity("alex@example.com", slack_uid="UEXAMPLE01")
    conns.register_identity("alex@example.com", slack_uid="UEXAMPLE01")
    conns.register_identity("alex@example.com", phone="+1831")
    rec = conns._load_identity()["alex@example.com"]
    assert rec["slack_uids"] == ["UEXAMPLE01"]
    assert rec["phones"] == ["+1831"]


# ---------------------------------------------------------------------------
# P2b: per-user registry ACTIONS resolve through the connections namespace.
# A non-primary action must touch ONLY that user's files, never the primary's.
# ---------------------------------------------------------------------------


@pytest.fixture
def registry(monkeypatch, tmp_path):
    """integrations_registry sharing the same creds dir as ``conns``."""
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path))
    monkeypatch.setenv("NEO_PRIMARY_USER", "alex@example.com")
    from neo.core import integrations_registry
    importlib.reload(integrations_registry)
    # connections caches nothing, but reload it too so both modules agree on
    # the env-driven creds dir + primary user.
    from neo.core import connections
    importlib.reload(connections)
    return integrations_registry


def _clickup(registry):
    return registry.get_integration("clickup")


def test_nonprimary_pause_enable_touch_only_user_namespace(
    registry, conns, tmp_path,
):
    ig = _clickup(registry)
    primary_flag = conns.flag_path("alex@example.com", "clickup")
    member_a_flag = conns.flag_path("member_a@example.com", "clickup")

    # Seed BOTH the primary flag and member_a's flag so we can prove isolation.
    primary_flag.parent.mkdir(parents=True, exist_ok=True)
    primary_flag.touch()

    # Member_a enables → only her namespace gets a flag.
    registry.enable(ig, "member_a@example.com")
    assert member_a_flag.exists()
    assert member_a_flag == tmp_path / "users" / "member_a@example.com" / "clickup_enabled.flag"
    assert primary_flag.exists(), "primary flag must be untouched by member_a.enable"

    # Member_a pauses → only her flag is removed; primary's stays.
    registry.pause(ig, "member_a@example.com")
    assert not member_a_flag.exists()
    assert primary_flag.exists(), "primary flag must survive member_a.pause"


def test_nonprimary_disconnect_moves_only_user_files(registry, conns, tmp_path):
    ig = _clickup(registry)
    primary_token = conns.token_path("alex@example.com", "clickup")
    primary_flag = conns.flag_path("alex@example.com", "clickup")
    member_a_token = conns.token_path("member_a@example.com", "clickup")
    member_a_flag = conns.flag_path("member_a@example.com", "clickup")

    for p in (primary_token, primary_flag, member_a_token, member_a_flag):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}") if p.suffix == ".json" else p.touch()

    result = registry.disconnect(ig, user="member_a@example.com")

    # Member_a's files moved to .disconnected/, primary's are intact.
    assert not member_a_token.exists()
    assert not member_a_flag.exists()
    assert primary_token.exists(), "primary token must NOT be disconnected"
    assert primary_flag.exists(), "primary flag must NOT be disconnected"
    moved = {Path(m).name.split(".disconnected.")[0] for m in result["moved"]}
    assert moved == {"clickup_token.json", "clickup_enabled.flag"}


def test_primary_disconnect_is_byte_identical_to_legacy(registry, conns, tmp_path):
    ig = _clickup(registry)
    # Primary resolves to the flat legacy paths == integration.token_path.
    assert conns.token_path("alex@example.com", "clickup") == ig.token_path
    assert conns.flag_path("alex@example.com", "clickup") == ig.flag_path

    ig.token_path.write_text("{}")
    ig.flag_path.touch()

    # user=None and user=primary must both act on the legacy flat files.
    result = registry.disconnect(ig, user="alex@example.com")
    assert not ig.token_path.exists()
    assert not ig.flag_path.exists()
    assert len(result["moved"]) == 2


def test_status_round_trips_per_user(registry, conns):
    ig = _clickup(registry)
    # Member_a has nothing yet → disconnected.
    assert registry.status_for(ig, "member_a@example.com")["status"] == "disconnected"
    # Enable + seed a token in member_a's namespace → connected.
    tok = conns.token_path("member_a@example.com", "clickup")
    tok.parent.mkdir(parents=True, exist_ok=True)
    tok.write_text('{"api_key": "x"}')
    registry.enable(ig, "member_a@example.com")
    assert registry.status_for(ig, "member_a@example.com")["status"] == "connected"
    # Primary is independent and still sees nothing.
    assert registry.status_for(ig, "alex@example.com")["status"] == "disconnected"


# ---------------------------------------------------------------------------
# P3: cross-person connection resolution + borrow.
# Own = free; borrowed = needs owner approval; none = nothing to use.
# ---------------------------------------------------------------------------


def _seed(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"api_key": "x"}')


def test_resolve_uses_own_connection_no_approval(conns):
    _seed(conns.token_path("alex@example.com", "clickup"))
    r = conns.resolve_connection("alex@example.com", "clickup")
    assert r.source == "own"
    assert r.owner == "alex@example.com"
    assert r.requires_approval is False


def test_resolve_borrows_with_approval(conns):
    # Primary (alex@) has clickup; member_a does not -> member_a borrows, gated.
    _seed(conns.token_path("alex@example.com", "clickup"))
    r = conns.resolve_connection("member_a@example.com", "clickup")
    assert r.source == "borrowed"
    assert r.owner == "alex@example.com"
    assert r.requires_approval is True


def test_resolve_none_when_nobody_has_it(conns):
    r = conns.resolve_connection("member_a@example.com", "ms_graph")
    assert r.source == "none"
    assert r.owner is None


def test_resolve_pools_linked_accounts(conns):
    # adm-alex@ is an alias of alex@; alex@ has the connection -> it's "own".
    conns.register_identity("alex@example.com", aliases=["adm-alex@example.com"])
    _seed(conns.token_path("alex@example.com", "clickup"))
    r = conns.resolve_connection("adm-alex@example.com", "clickup")
    assert r.source == "own"
    assert r.owner == "alex@example.com"
    assert r.requires_approval is False


def test_org_policy_denies_guest_borrower(conns, tmp_path, monkeypatch):
    """GUEST EXCLUSION (identity layer): an 'org'-shared connection
    resolves freely for org MEMBERS only — a guest is denied outright with a
    friendly message, never silently granted the org's tokens."""
    from neo.core.storage import Store

    db = tmp_path / "guard-state.db"
    st = Store(db)
    st.add_org_domain("example.com")
    st.add_invited_user("mailbox1092@mail.example", "guest", 1)     # external → guest
    st.add_invited_user("member_a@example.com", "member", 1)
    st.set_connection_sharing("clickup", "org", set_by="alex@example.com")
    monkeypatch.setenv("NEO_STATE_DB", str(db))

    _seed(conns.token_path("alex@example.com", "clickup"))

    r = conns.resolve_connection("mailbox1092@mail.example", "clickup")
    assert r.source == "none"
    assert r.owner is None and r.token_path is None
    assert r.deny_reason and "guest" in r.deny_reason.lower()

    # An org member still resolves the org-shared connection freely…
    r2 = conns.resolve_connection("member_a@example.com", "clickup")
    assert r2.source == "borrowed"
    assert r2.requires_approval is False
    assert r2.deny_reason is None

    # …and 'approve'-policy borrowing is untouched for the guest (the owner's
    # explicit approval still gates each use — no policy change there).
    st.set_connection_sharing("clickup", "approve", set_by="alex@example.com")
    r3 = conns.resolve_connection("mailbox1092@mail.example", "clickup")
    assert r3.source == "borrowed"
    assert r3.requires_approval is True


def test_org_policy_denies_guest_borrower(conns, tmp_path, monkeypatch):
    """GUEST EXCLUSION (identity layer): an 'org'-shared connection
    resolves freely for org MEMBERS only -- a guest is denied outright with a
    friendly message, never silently granted the org's tokens."""
    from neo.core.storage import Store

    db = tmp_path / "guard-state.db"
    st = Store(db)
    st.add_org_domain("example.com")
    st.add_invited_user("mailbox1092@mail.example", "guest", 1)     # external -> guest
    st.add_invited_user("member_a@example.com", "member", 1)
    st.set_connection_sharing("clickup", "org", set_by="alex@example.com")
    monkeypatch.setenv("NEO_STATE_DB", str(db))

    _seed(conns.token_path("alex@example.com", "clickup"))

    r = conns.resolve_connection("mailbox1092@mail.example", "clickup")
    assert r.source == "none"
    assert r.owner is None and r.token_path is None
    assert r.deny_reason and "guest" in r.deny_reason.lower()

    # An org member still resolves the org-shared connection freely...
    r2 = conns.resolve_connection("member_a@example.com", "clickup")
    assert r2.source == "borrowed"
    assert r2.requires_approval is False
    assert r2.deny_reason is None

    # ...and 'approve'-policy borrowing is untouched for the guest (the
    # owner's explicit approval still gates each use -- no policy change).
    st.set_connection_sharing("clickup", "approve", set_by="alex@example.com")
    r3 = conns.resolve_connection("mailbox1092@mail.example", "clickup")
    assert r3.source == "borrowed"
    assert r3.requires_approval is True
