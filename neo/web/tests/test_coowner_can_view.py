"""A co-owner can OPEN the app they manage.

Why it exists: ``org_apps.add_owner`` makes someone a co-owner, and
``can_manage`` honours that, so they could edit, share and archive the record.
But ``can_view`` (the rule behind the app list, the UI-token mint and every
request on the app's own host) checked only the owner column, so the same
person was bounced to a login page the moment they tried to OPEN the app.

The rule now: whoever ``can_manage`` an app can also see it. Revoking the
co-owner takes both away again.
"""
from __future__ import annotations

import importlib
import os
import sqlite3
import sys
import time
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from starlette.testclient import TestClient  # noqa: E402

from neo.web.app import create_app  # noqa: E402

OWNER = "blair@example.com"
COOWNER = "casey@example.com"
STRANGER = "drew@example.com"
HOST_TPL = "{slug}.apps.echo.test"
ECHO_HOST = "echo.test"
APP = "ledger_view"
SPEC = {"slug": APP, "display_name": "Ledger View", "kind": "app",
        "identity_mode": "org", "category": "Finance"}


def _seed_user(org_apps, email: str, role: str = "member") -> None:
    conn = sqlite3.connect(org_apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
        " VALUES (?, ?, ?, 0, ?)",
        (uuid.uuid4().hex, email, role, int(time.time())),
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "coowner.db"))
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", HOST_TPL)
    monkeypatch.setenv("VULCAN_PUBLIC_URL", f"https://{ECHO_HOST}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-for-coowner-view")

    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.domain import app_ui as app_ui_mod
    importlib.reload(app_ui_mod)
    import neo.web.routes.app_ui as ui_routes
    importlib.reload(ui_routes)

    for email in (OWNER, COOWNER, STRANGER):
        _seed_user(org_apps, email)
    # PRIVATE: no visibility, no shares, no groups. The co-owner row is the
    # ONLY thing that can let COOWNER in.
    org_apps.add_app(dict(SPEC), created_by=OWNER)
    org_apps.add_owner(APP, COOWNER, actor=OWNER)
    app_ui_mod.put_file(APP, "index.html", b"<!doctype html><p>ledger-home",
                        actor=OWNER)

    who = {"email": None}
    monkeypatch.setattr(ui_routes, "_user_from_session",
                        lambda req: dict(who) if who.get("email") else None)
    client = TestClient(create_app(), base_url=f"https://{ECHO_HOST}")

    class Env:
        apps = org_apps

        @staticmethod
        def as_user(email):
            who["email"] = email
            return client

    return Env


def test_setup_is_private_and_coowner_manages(env):
    oa = env.apps
    assert oa._visibility_of(APP) == "private"
    assert oa.list_shares(APP) == []
    assert oa.list_owners(APP) == [COOWNER]
    assert oa.can_manage(APP, COOWNER)
    assert not oa.can_manage(APP, STRANGER)


def test_coowner_can_view_what_they_manage(env):
    oa = env.apps
    assert oa.can_view(APP, COOWNER)
    assert oa.can_view(APP, OWNER)
    assert not oa.can_view(APP, STRANGER)


def test_coowner_sees_the_app_in_their_list(env):
    oa = env.apps
    assert APP in [s["slug"] for s in oa.list_specs(viewer=COOWNER)]
    assert APP not in [s["slug"] for s in oa.list_specs(viewer=STRANGER)]


def test_visibility_facts_carry_coowners(env):
    facts = env.apps.visibility_facts(APP)
    assert facts["co_owners"] == [COOWNER]


def test_coowner_actually_opens_the_app(env):
    """The user-level path: mint the launch URL, then load the app's page."""
    client = env.as_user(COOWNER)
    r = client.post(f"/api/apps/{APP}/ui/token")
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    page = client.get(url.rstrip("/") + "/index.html", follow_redirects=False)
    assert page.status_code == 200, (page.status_code, page.text[:200])
    assert "ledger-home" in page.text


def test_stranger_still_cannot_open_it(env):
    client = env.as_user(STRANGER)
    assert client.post(f"/api/apps/{APP}/ui/token").status_code == 404


def test_removing_the_coowner_takes_view_away_too(env):
    oa = env.apps
    oa.remove_owner(APP, COOWNER, actor=OWNER)
    assert not oa.can_manage(APP, COOWNER)
    assert not oa.can_view(APP, COOWNER)
    client = env.as_user(COOWNER)
    assert client.post(f"/api/apps/{APP}/ui/token").status_code == 404


def test_visible_to_rule_honours_coowners():
    """The pure rule, independent of the database."""
    from neo.domain import org_apps
    assert org_apps.visible_to(COOWNER, owner=OWNER, visibility="private",
                               shares=[], co_owners=[COOWNER])
    assert not org_apps.visible_to(COOWNER, owner=OWNER, visibility="private",
                                   shares=[])
