"""Opening a thread that already knows which app it is about.

the super admin: "every app should have an option to chat with thread about
app if you have edit or admin permissions on an app... I had to start a new
task and talk about the app just to work on one."

What is pinned here is the part that can silently rot:

* the gate is EDIT-OR-ADMIN (``can_manage``), not merely "shared with me" —
  someone who can only see the app gets 403 and is pointed at Suggest, and
  someone who cannot see it at all gets 404 rather than a 403 that would
  confirm a private app exists,
* a co-owner really can open one (``can_manage`` honours co-owners, while
  ``can_view`` historically did not — that asymmetry has bitten this codebase
  before),
* the thread comes back NAMED after the app. The title is set through
  ``lock_title``; ``update_task`` takes no title argument at all, so the
  first version of this route raised TypeError into an ``except`` and minted
  threads still called "New conversation". A test that only checked the
  status code would have passed.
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
COOWNER = "drew@example.com"
VIEWER = "gray@example.com"
STRANGER = "dana@example.com"
GUEST = "guest@ext.example"

SPEC = {
    "slug": "acme_expense",
    "display_name": "Acme Expense",
    "kind": "api_key",
    "identity_mode": "org",
    "category": "Finance",
}


def _seed_user(org_apps, email: str, role: str) -> None:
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
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "appchat.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)

    import neo.web.routes.org as org_routes
    monkeypatch.setattr(org_routes, "_org_apps_mod", lambda: org_apps)

    for email, role in ((OWNER, "member"), (COOWNER, "member"),
                        (VIEWER, "member"), (STRANGER, "member"),
                        (GUEST, "guest")):
        _seed_user(org_apps, email, role)
    org_apps.add_app(dict(SPEC), created_by=OWNER)
    # Private by default; VIEWER is named explicitly so "can see but cannot
    # edit" is a real state and not just an absence.
    org_apps.share_app("acme_expense", VIEWER, actor=OWNER)
    org_apps.add_owner("acme_expense", COOWNER, actor=OWNER)

    who = {"email": OWNER}
    monkeypatch.setattr(org_routes, "_user_from_session",
                        lambda req: dict(who) if who.get("email") else None)

    client = TestClient(create_app())

    def as_user(email: str | None):
        who["email"] = email
        return client

    return type("Api", (), {"as_user": staticmethod(as_user),
                            "apps": org_apps})


def test_chat_route_is_mounted():
    from .route_paths import mounted_paths
    assert "/api/org/apps/{slug}/chat" in mounted_paths(create_app())


def test_owner_opens_a_thread_named_after_the_app(api):
    r = api.as_user(OWNER).post("/api/org/apps/acme_expense/chat")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    task_number = body["task_number"]
    assert isinstance(task_number, int) and task_number > 0
    assert str(task_number) in body["url"]

    # THE TITLE IS THE POINT. A thread called "New conversation" is exactly
    # the problem this route exists to remove, so assert the stored name
    # rather than trusting the 200.
    from neo.web.app import create_app as _ca  # noqa: F401  (app already built)
    import neo.core.storage as storage_mod
    store = storage_mod.Store(Path(os.environ["NEO_STATE_DB"]))
    task = store.get_task(task_number)
    assert task["ai_title"] == "Acme Expense"
    assert task["title_locked"]


def test_the_opening_message_states_the_app(api):
    r = api.as_user(OWNER).post("/api/org/apps/acme_expense/chat")
    task_number = r.json()["task_number"]

    import neo.core.storage as storage_mod
    store = storage_mod.Store(Path(os.environ["NEO_STATE_DB"]))
    msgs = store.list_vulcan_messages(task_number)
    assert msgs, "the thread opened with no context message"
    body = msgs[0]["body"]
    # Facts off the record, so the next turn cannot guess the wrong app.
    assert "Acme Expense" in body
    assert "acme_expense" in body
    assert OWNER in body


def test_a_co_owner_may_open_one(api):
    # can_manage honours co-owners. can_view historically did not, which is
    # why this is asserted rather than assumed.
    r = api.as_user(COOWNER).post("/api/org/apps/acme_expense/chat")
    assert r.status_code == 200, r.text


def test_see_but_not_edit_is_refused_and_pointed_at_suggest(api):
    r = api.as_user(VIEWER).post("/api/org/apps/acme_expense/chat")
    assert r.status_code == 403
    assert r.json()["error"] == "not_your_app"
    assert "Suggest" in r.json()["detail"]


def test_someone_who_cannot_see_it_gets_404_not_403(api):
    # A 403 here would confirm that an app with this slug exists.
    r = api.as_user(STRANGER).post("/api/org/apps/acme_expense/chat")
    assert r.status_code == 404
    assert r.json()["error"] == "no_such_app"


def test_unknown_slug_is_404(api):
    r = api.as_user(OWNER).post("/api/org/apps/nope_not_here/chat")
    assert r.status_code == 404


def test_guests_cannot_start_threads(api):
    api.as_user(OWNER)
    api.apps.share_app("acme_expense", GUEST, actor=OWNER)
    r = api.as_user(GUEST).post("/api/org/apps/acme_expense/chat")
    assert r.status_code == 403
    assert r.json()["error"] == "guest_cannot_create"


def test_signed_out_is_401(api):
    r = api.as_user(None).post("/api/org/apps/acme_expense/chat")
    assert r.status_code == 401
