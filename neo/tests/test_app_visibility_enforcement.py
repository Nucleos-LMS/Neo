"""A private app is private BELOW the UI, not just on the list page.

Found while planning R3: visibility was enforced only on the
surfaces that *list* apps. ``get_integration`` resolved unscoped, so any
signed-in person who knew a private app's slug could address it through
``/api/integrations/{slug}/status|refresh|disconnect|key|pause|enable`` — and
``credentials_for`` would resolve an org-mode record's shared token for them
with no visibility check at all.

Two fixes, tested here:

* ``get_integration(slug, viewer=...)`` — request handlers opt in. The default
  stays UNSCOPED on purpose: ``connections`` internals must resolve any slug
  regardless of who asks, and making viewer mandatory would silently
  fail-close ``identity_mode`` to "personal" at any missed call site, making
  org apps un-shareable with no error. That is a worse bug than the one being
  fixed.
* ``credentials_for`` refuses a record the person cannot see, with a reason.
"""
from __future__ import annotations

import importlib
import sqlite3 as _sq
import sys
import time as _t
import uuid as _u
from pathlib import Path

import pytest



@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "vis.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    (tmp_path / "creds").mkdir(parents=True, exist_ok=True)
    from neo.core import connections
    from neo.core import integrations_registry
    from neo.domain import org_apps
    importlib.reload(org_apps)
    importlib.reload(integrations_registry)
    importlib.reload(connections)
    return org_apps, integrations_registry, connections


def _seed_user(apps, email, role="member", primary=False):
    conn = _sq.connect(apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (_u.uuid4().hex, email, role, int(primary), int(_t.time())),
    )
    conn.commit()
    conn.close()


def _private_app(apps, owner="alex@example.com"):
    apps.add_app({
        "slug": "acme_expense", "display_name": "Acme Expense",
        "kind": "api_key", "identity_mode": "org",
        "api_base_url": "https://api.acme.com",
    }, created_by=owner)


# --- resolution ---------------------------------------------------------------

def test_a_private_record_is_invisible_to_another_person(env):
    apps, reg, _ = env
    _seed_user(apps, "alex@example.com", "super_admin", primary=True)
    _seed_user(apps, "harper@example.com", "member")
    _private_app(apps)
    assert reg.get_integration("acme_expense", viewer="alex@example.com")
    assert reg.get_integration("acme_expense", viewer="harper@example.com") is None, (
        "knowing the slug must not be enough to address someone's private app"
    )


def test_sharing_to_the_org_makes_it_resolvable(env):
    apps, reg, _ = env
    _seed_user(apps, "alex@example.com", "super_admin", primary=True)
    _seed_user(apps, "harper@example.com", "member")
    _private_app(apps)
    apps.set_visibility("acme_expense", "org", actor="alex@example.com")
    assert reg.get_integration("acme_expense", viewer="harper@example.com")


def test_the_default_stays_unscoped_on_purpose(env):
    """connections internals resolve ANY slug. If viewer were mandatory, a
    missed call site would silently fail-close identity_mode to 'personal' and
    make org apps un-shareable with no error — worse than the original bug."""
    apps, reg, _ = env
    _seed_user(apps, "alex@example.com", "super_admin", primary=True)
    _private_app(apps)
    assert reg.get_integration("acme_expense") is not None


def test_builtins_are_unaffected(env):
    apps, reg, _ = env
    _seed_user(apps, "harper@example.com", "member")
    assert reg.get_integration("ms_graph", viewer="harper@example.com")


# --- the credential choke point ----------------------------------------------

def test_choke_point_refuses_an_invisible_record_with_a_reason(env):
    apps, _, conn = env
    _seed_user(apps, "alex@example.com", "super_admin", primary=True)
    _seed_user(apps, "harper@example.com", "member")
    _private_app(apps)
    grant = conn.credentials_for("harper@example.com", "acme_expense")
    assert grant.source == "none"
    assert grant.token_path is None
    assert grant.deny_reason and "private" in grant.deny_reason.lower(), (
        "the caller needs a reason it can show, not a silent empty grant"
    )


def test_choke_point_allows_the_owner(env):
    apps, _, conn = env
    _seed_user(apps, "alex@example.com", "super_admin", primary=True)
    _private_app(apps)
    assert conn._app_hidden_from("alex@example.com", "acme_expense") is None


def test_choke_point_ignores_builtins(env):
    """Built-ins belong to the deployment, not to a person — there is no
    visibility to check, and inventing one would break every connection."""
    apps, _, conn = env
    _seed_user(apps, "harper@example.com", "member")
    assert conn._app_hidden_from("harper@example.com", "ms_graph") is None


def test_choke_point_fails_open_when_the_record_store_is_broken(env, monkeypatch):
    """A database hiccup must not lock everyone out of every connection. The
    identity_mode dispatch is still the real wall."""
    apps, _, conn = env
    monkeypatch.setattr(apps, "list_specs",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))
    assert conn._app_hidden_from("harper@example.com", "acme_expense") is None


def test_org_membership_is_required_for_org_visibility(env):
    """An unknown email is not an org member, so 'shared with the org' does not
    include someone the users table has never seen. Fail closed."""
    apps, _, conn = env
    _seed_user(apps, "alex@example.com", "super_admin", primary=True)
    _private_app(apps)
    apps.set_visibility("acme_expense", "org", actor="alex@example.com")
    assert conn._app_hidden_from("stranger@example.com", "acme_expense")


# --- the endpoints ------------------------------------------------------------

def test_every_action_endpoint_scopes_by_viewer():
    """Six handlers resolve an app by slug and then act on it. Every one must
    pass the caller, or the fix is only half applied."""
    src = (Path(__file__).resolve().parents[2] / "neo" / "web" / "routes" / "api.py").read_text()
    unscoped = [
        ln.strip() for ln in src.splitlines()
        if "get_integration(slug)" in ln and not ln.lstrip().startswith("#")
    ]
    assert not unscoped, f"unscoped get_integration call(s): {unscoped}"
    assert src.count("viewer=_integrations_canon(request)") >= 6
