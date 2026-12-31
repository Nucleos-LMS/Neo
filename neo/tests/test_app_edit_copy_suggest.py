"""R4 backend — edit your app, copy someone else's, or ask them to change it.

``add_app`` upserts a WHOLE spec, so before this "change the API address"
meant re-sending every field, and getting one wrong silently rewrote it.
There was no partial edit at all.

The three affordances exist together on purpose. Only an owner may edit, and
a bare "you can't edit this" is a dead end that pushes people into making
divergent copies of shared config. So a non-owner gets two honest options
instead: **make my own copy**, or **suggest a change** (which routes to the
owner through the same notification path as an @mention).

Renaming is free and never costs a reconnect, which is why Alex's "sure why
not" needed no tradeoff: the ``slug`` is the permanent identifier credentials
are filed under and is immutable, while ``display_name`` is a pure label. The
UI only ever shows the label.
"""
from __future__ import annotations

import importlib
import sqlite3 as _sq
import sys
import time as _t
import uuid as _u
from pathlib import Path

import pytest


OWNER = "alex@example.com"
OTHER = "harper@example.com"
GUEST = "outsider@example.com"


@pytest.fixture()
def apps(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "r4.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    for email, role in ((OWNER, "super_admin"), (OTHER, "member")):
        _seed_user(org_apps, email, role, primary=(email == OWNER))
    return org_apps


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


def _app(apps, **over):
    spec = {
        "slug": "acme_x", "display_name": "Acme", "kind": "api_key",
        "identity_mode": "org", "category": "Finance",
        "api_base_url": "https://api.acme.com", "note": "keep me",
    }
    spec.update(over)
    apps.add_app(spec, created_by=OWNER)
    return spec


# --- partial edit -------------------------------------------------------------

def test_editing_one_field_leaves_the_rest_alone(apps):
    """The actual bug: a full-spec upsert meant an omitted field was wiped."""
    _app(apps)
    out = apps.update_app("acme_x", {"display_name": "Acme Expense"}, actor=OWNER)
    assert out["display_name"] == "Acme Expense"
    assert out["api_base_url"] == "https://api.acme.com"
    assert out["category"] == "Finance"
    assert out["note"] == "keep me"


def test_renaming_never_moves_the_credential(apps):
    """display_name is a label; slug is where credentials are filed. So a
    rename is cosmetic by construction rather than a managed tradeoff."""
    _app(apps)
    before = apps.get_spec("acme_x")["token_file"]
    out = apps.update_app("acme_x", {"display_name": "Totally New Name"},
                          actor=OWNER)
    assert out["slug"] == "acme_x"
    assert out["token_file"] == before


def test_the_identifier_itself_cannot_change(apps):
    _app(apps)
    with pytest.raises(ValueError, match="identifier"):
        apps.update_app("acme_x", {"slug": "something_else"}, actor=OWNER)


def test_kind_cannot_change(apps):
    """A key and a browser sign-in store different credentials, so switching
    would leave the record pointing at the wrong thing."""
    _app(apps)
    with pytest.raises(ValueError, match="kind"):
        apps.update_app("acme_x", {"kind": "browser_session"}, actor=OWNER)


def test_validation_still_applies_on_edit(apps):
    """The wall isn't only at creation — an edit is the same trust boundary."""
    _app(apps)
    for bad in ("http://api.acme.com", "https://169.254.169.254",
                "https://localhost/x"):
        with pytest.raises(ValueError):
            apps.update_app("acme_x", {"api_base_url": bad}, actor=OWNER)


def test_unknown_fields_are_refused_on_edit_too(apps):
    _app(apps)
    with pytest.raises(ValueError, match="unknown fields"):
        apps.update_app("acme_x", {"start_route": "/evil"}, actor=OWNER)


def test_only_the_owner_can_edit_and_the_error_offers_a_way_forward(apps):
    _app(apps)
    with pytest.raises(ValueError) as e:
        apps.update_app("acme_x", {"display_name": "Mine now"}, actor=OTHER)
    msg = str(e.value)
    assert OWNER in msg
    assert "copy" in msg and "suggest" in msg, (
        "a refusal without an alternative pushes people into divergent copies"
    )


def test_a_super_admin_can_edit_anyones_app(apps):
    apps.add_app({"slug": "hers", "display_name": "Hers", "kind": "api_key",
                  "identity_mode": "org", "api_base_url": "https://api.h.com"},
                 created_by=OTHER)
    out = apps.update_app("hers", {"display_name": "Renamed"}, actor=OWNER)
    assert out["display_name"] == "Renamed"


# --- copy ---------------------------------------------------------------------

def test_copy_is_private_and_owned_by_the_copier(apps):
    _app(apps)
    apps.set_visibility("acme_x", "org", actor=OWNER)
    clone = apps.copy_app("acme_x", actor=OTHER)
    assert clone["slug"] == "acme_x_copy"
    assert "(copy)" in clone["display_name"]
    assert apps._owner_of("acme_x_copy") == OTHER
    assert apps._visibility_of("acme_x_copy") == "private"


def test_copy_carries_config_but_not_credentials(apps):
    """Copying config is safe; copying a credential would not be. The clone is
    a fresh app the copier connects themselves."""
    _app(apps)
    apps.set_visibility("acme_x", "org", actor=OWNER)
    clone = apps.copy_app("acme_x", actor=OTHER)
    assert clone["api_base_url"] == "https://api.acme.com"
    assert clone["token_file"] == "acme_x_copy_token.json", (
        "the clone must file its own credential, not point at the original's"
    )


def test_cannot_copy_an_app_not_shared_with_you(apps):
    _app(apps)   # stays private
    with pytest.raises(ValueError, match="shared"):
        apps.copy_app("acme_x", actor=OTHER)


def test_copy_refuses_a_name_already_taken(apps):
    _app(apps)
    apps.set_visibility("acme_x", "org", actor=OWNER)
    apps.copy_app("acme_x", actor=OTHER)
    with pytest.raises(ValueError, match="already exists"):
        apps.copy_app("acme_x", actor=OTHER)


def test_copy_accepts_a_chosen_identifier(apps):
    _app(apps)
    apps.set_visibility("acme_x", "org", actor=OWNER)
    clone = apps.copy_app("acme_x", actor=OTHER, new_slug="my_acme")
    assert clone["slug"] == "my_acme"


# --- suggest a change ---------------------------------------------------------

def test_suggestion_notifier_exists_and_reuses_mention_routing(apps):
    """It must land wherever that person actually reads things, rather than a
    channel we picked."""
    from neo.core import notify_user
    import inspect
    assert hasattr(notify_user, "notify_app_suggestion")
    src = inspect.getsource(notify_user.notify_app_suggestion)
    assert "channels_for(" in src, "reuse the mention channel resolution"
    assert "assert_can_send" in src, (
        "outbound must still respect the send-isolation guard on staging"
    )


def test_suggestion_rings_the_bell_once_per_suggester(monkeypatch):
    """Email alone sat unread for three days (device_lab). The
    owner's bell must ring, and a multi-part request must be ONE open row."""
    from neo.core import notify_user
    rows = []

    class _Store:
        def add_notification(self, **kw):
            rows.append(kw)

    monkeypatch.setattr(notify_user, "channels_for", lambda *a, **k: [])
    monkeypatch.setattr(notify_user, "_event_enabled", lambda *a, **k: True)
    monkeypatch.setattr(notify_user, "_channel_enabled", lambda *a, **k: True)
    for part in ("1/2 bind the agent", "2/2 issue a token"):
        notify_user.notify_app_suggestion(
            _Store(), to_email="owner@x.com", from_email="Skyler@X.com",
            slug="device_lab", note=part, base_url="https://neo.example")
    assert len(rows) == 2
    assert {r["kind"] for r in rows} == {"mention"}
    assert rows[0]["user_email"] == "owner@x.com"
    assert rows[0]["ref"] == rows[1]["ref"] == "suggest:device_lab:skyler@x.com"
    assert "device_lab" in rows[0]["title"]
    assert rows[1]["body"] == "2/2 issue a token"


def test_suggestion_route_refuses_the_dead_ends():
    """404 for an app you can't see, 400 for one you already own — neither
    should silently succeed."""
    src = (Path(__file__).resolve().parents[2] / "neo" / "web" / "routes" / "org.py").read_text()
    body = src[src.index('@router.post("/apps/{slug}/suggest")'):]
    body = body[:body.index("@router.patch")] if "@router.patch" in body else body
    assert "not_shared_with_you" in body
    assert "you_own_this" in body
    assert "note_required" in body


def test_routes_exist():
    import neo.web.routes.org as org
    paths = {(r.path, tuple(sorted(r.methods))) for r in org.router.routes
             if hasattr(r, "methods")}
    assert ("/api/org/apps/{slug}", ("PATCH",)) in paths
    assert ("/api/org/apps/{slug}/copy", ("POST",)) in paths
    assert ("/api/org/apps/{slug}/suggest", ("POST",)) in paths
