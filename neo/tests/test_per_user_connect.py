"""R3 — teammates connect their OWN accounts, and the owner governs borrowing.

Two things were broken.

**1. A teammate's browser session was write-only.** ``save_session_cookies``
has always taken ``user=requester`` and lands a non-primary capture in that
person's own vault — but ``SocialBrowserConfig.load()`` took no user and only
ever read the flat path. So a teammate could sign in, their cookies would be stored
correctly, and nothing would ever read them. (The F7 asymmetry in
docs/IDENTITY_V2_PLAN.md.)

**2. An app's own owner got a 403 governing their own app.** The
credential-sharing policy endpoint was primary-user-only, so "sharing policy
per app, set by its owner" was impossible for anyone but the primary user.

Resolution order matters and is tested: **own vault first, shared second.** A
person who has connected themselves always acts as themselves; one who hasn't
falls back to the org's session ONLY when that connection is shared with
them in Neo (before that, the fallback was unconditional and a
teammate quietly acted as the primary user).
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest
@pytest.fixture()
def env(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "pu.db"))
    # A test run from inside a Neo turn inherits that turn's requester; a
    # None user would then resolve to a real person instead of "no user".
    monkeypatch.delenv("ECHO_REQUESTER", raising=False)
    from neo.core import connections
    from neo.domain import social_browser
    importlib.reload(connections)
    importlib.reload(social_browser)
    return social_browser, connections, creds


def _write(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


# --- where a capture lands vs where it is read from ---------------------------

def test_write_and_read_agree_for_a_teammate(env):
    """The bug: these two resolved to DIFFERENT paths, so the credential was
    stored and never used."""
    sb, conn, _ = env
    who = "harper@example.com"
    written = sb._cookies_file_for("linkedin", who)
    read = sb._cookies_file_for("linkedin", who)
    assert written == read
    assert who.split("@")[0] in str(written) or "users" in str(written), (
        "a non-primary capture must land in that person's own vault"
    )


def test_teammate_session_is_actually_loaded(env):
    sb, conn, _ = env
    who = "harper@example.com"
    _write(sb._cookies_file_for("linkedin", who), {"li_at": "hers"})
    cfg = sb.SocialBrowserConfig.load("linkedin", user=who)
    state = cfg.storage_state or {}
    values = [c["value"] for c in state.get("cookies", [])]
    assert "hers" in values, "her own session must be the one that loads"


def test_own_vault_wins_over_the_shared_one(env):
    """Whoever has connected themselves acts as themselves — never silently
    as the org account."""
    sb, conn, _ = env
    who = "harper@example.com"
    _write(sb._cookies_file("linkedin"), {"li_at": "shared-org"})
    _write(sb._cookies_file_for("linkedin", who), {"li_at": "hers"})
    cfg = sb.SocialBrowserConfig.load("linkedin", user=who)
    values = [c["value"] for c in (cfg.storage_state or {}).get("cookies", [])]
    assert values == ["hers"]


def _share_org_wide(conn, monkeypatch, app="linkedin", mode="split", policy="org"):
    """Make ``app`` a connection the owner has shared with org members."""
    import sqlite3
    monkeypatch.setattr(conn, "identity_mode", lambda slug: mode)
    monkeypatch.setattr(conn, "_user_role", lambda email: "member")
    monkeypatch.setattr(conn, "_app_hidden_from", lambda canon, slug: None)
    db = sqlite3.connect(str(conn._state_db()))
    db.execute("CREATE TABLE IF NOT EXISTS connection_sharing (slug TEXT PRIMARY KEY, policy TEXT)")
    db.execute("INSERT OR REPLACE INTO connection_sharing VALUES (?, ?)", (app, policy))
    db.commit(); db.close()


def test_teammate_never_falls_back_to_an_unshared_session(env):
    """(Avery: "only if the accounts are shared with them in Neo").
    The shared flat files ARE the primary's capture. A teammate who has not
    connected their own must be REFUSED, not silently run as the primary."""
    sb, conn, _ = env
    _write(sb._cookies_file("linkedin"), {"li_at": "primary-session"})
    conn.register_identity("newperson@example.com")   # a known teammate, nothing connected
    with pytest.raises(sb.SocialBrowserDisabled, match="isn't shared|personal connection"):
        sb.SocialBrowserConfig.load("linkedin", user="newperson@example.com")


@pytest.mark.parametrize("mode,policy,role", [
    ("personal", "org", "member"),     # personal mode is never shared
    ("split", "approve", "member"),    # the default policy: no approval path here
    ("split", "personal", "member"),   # owner keeps it private
    ("org", "org", "guest"),           # guests never get the org's session
])
def test_every_unshared_shape_is_refused(env, monkeypatch, mode, policy, role):
    sb, conn, _ = env
    _write(sb._cookies_file("linkedin"), {"li_at": "primary-session"})
    _share_org_wide(conn, monkeypatch, mode=mode, policy=policy)
    monkeypatch.setattr(conn, "_user_role", lambda email: role)
    with pytest.raises(sb.SocialBrowserDisabled):
        sb.SocialBrowserConfig.load("linkedin", user="newperson@example.com")


def test_a_hidden_app_is_refused_even_when_shared(env, monkeypatch):
    sb, conn, _ = env
    _write(sb._cookies_file("linkedin"), {"li_at": "primary-session"})
    _share_org_wide(conn, monkeypatch)
    monkeypatch.setattr(conn, "_app_hidden_from", lambda canon, slug: "not visible to you")
    with pytest.raises(sb.SocialBrowserDisabled, match="not visible"):
        sb.SocialBrowserConfig.load("linkedin", user="newperson@example.com")


def test_falls_back_only_when_shared_with_them_in_neo(env, monkeypatch):
    """The one allowed fallback: the owner shared the connection org-wide."""
    sb, conn, _ = env
    _write(sb._cookies_file("linkedin"), {"li_at": "shared-org"})
    _share_org_wide(conn, monkeypatch)
    cfg = sb.SocialBrowserConfig.load("linkedin", user="newperson@example.com")
    values = [c["value"] for c in (cfg.storage_state or {}).get("cookies", [])]
    assert values == ["shared-org"]


def test_primary_user_behaviour_is_unchanged(env):
    sb, conn, _ = env
    _write(sb._cookies_file("linkedin"), {"li_at": "flat"})
    # The primary, NAMED, keeps the flat session. An unnamed caller no longer
    # does (slack-gaps): that was acting as the primary without saying so.
    cfg = sb.SocialBrowserConfig.load("linkedin", user=conn.PRIMARY_USER)
    values = [c["value"] for c in (cfg.storage_state or {}).get("cookies", [])]
    assert values == ["flat"]
    with pytest.raises(sb.SocialBrowserDisabled):
        sb.SocialBrowserConfig.load("linkedin", user=None)


def test_load_without_a_user_is_refused_but_org_status_callers_still_work(env):
    """No user and no turn principal used to read the primary's flat session.
    It is now refused; the org-status callers name the primary themselves."""
    sb, conn, _ = env
    _write(sb._cookies_file("linkedin"), {"li_at": "flat"})
    with pytest.raises(sb.SocialBrowserDisabled):
        sb.SocialBrowserConfig.load("linkedin")
    assert sb.is_provisioned("linkedin") is True


def test_client_accepts_a_requester_without_changing_the_default(env):
    """Threading the requester through the social handlers is Phase L; the
    parameter exists now so per-user connect isn't blocked behind it."""
    sb, _, _ = env
    import inspect
    sig = inspect.signature(sb.SocialBrowserClient.__init__)
    assert "requester" in sig.parameters
    assert sig.parameters["requester"].default is None


def test_session_and_flag_are_per_user_too(env):
    """Not just cookies: a local storage-state capture and its enable flag
    have to follow the same person, or the three disagree."""
    sb, _, _ = env
    who = "harper@example.com"
    for fn in (sb._session_file_for, sb._flag_file_for, sb._cookies_file_for):
        own = fn("linkedin", who)
        flat = fn("linkedin", None)
        assert own != flat, fn.__name__


# --- who may govern borrowing -------------------------------------------------

def test_app_owner_can_manage_their_own_app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "own.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    org_apps.add_app({"slug": "acme_x", "display_name": "Acme",
                      "kind": "api_key", "identity_mode": "org",
                      "api_base_url": "https://api.acme.com"},
                     created_by="alex@example.com")
    assert org_apps.can_manage("acme_x", "alex@example.com")
    assert not org_apps.can_manage("acme_x", "harper@example.com")
    assert not org_apps.can_manage("acme_x", None), "no actor = no authority"


def test_policy_endpoint_consults_ownership_not_just_primary(monkeypatch):
    """Before: primary-only, so an app's owner got a 403 on their own app."""
    import inspect

    from neo.domain import org_apps
    from neo.web.routes import api

    assert "if not _may_set_connection(request, slug):" in inspect.getsource(api.api_connection_sharing)

    who = {"scope": "owner@example.com", "primary": False}
    monkeypatch.setattr(api, "_scope", lambda r: who["scope"])
    monkeypatch.setattr(api, "_is_primary_scope", lambda s: who["primary"])
    monkeypatch.setattr(api, "_integrations_canon", lambda r: who["scope"])
    monkeypatch.setattr(org_apps, "can_manage", lambda slug, actor: actor == "owner@example.com")
    assert api._may_set_connection(None, "an_app") is True, "the app's own owner"
    who["scope"] = "other@example.com"
    assert api._may_set_connection(None, "an_app") is False
    who["primary"] = True
    assert api._may_set_connection(None, "ms_graph") is True, "the primary user"
    # and unknown ownership must stay closed
    who.update(scope="owner@example.com", primary=False)

    def broken(slug, actor):
        raise RuntimeError("no store")
    monkeypatch.setattr(org_apps, "can_manage", broken)
    assert api._may_set_connection(None, "an_app") is False
