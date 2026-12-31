"""The 'app' card: a Neo app, resumable from the thread it came out of.

An app that lives on an app record needs a card in the thread, so the person
can resume it and see its current version number.

What these tests pin down, in the order the mistakes would hurt:

 1. NOTHING STALE IS STORED. An app is edited in place — every push bumps its
    version — so the card holds a slug, and the version/updated/file count are
    read live. A version written into a chat message is a lie by the next sync.
 2. THE POINTER IS NOT A READ PRIMITIVE. The summary endpoint answers 404 (not
    403) for an app this viewer may not see, and the ingest-time fill copies
    the display name in only when the THREAD's owner may see the app — a card
    pasted into a thread must not reveal that an app exists.
 3. A CARD PER APP, NOT PER MENTION. The id is derived from the slug, so
    re-emitting refreshes one card instead of stacking rows.
 4. IT IS A LAUNCHER, NOT AN ASK. An app card must never count as a pending
    approval — it would sit "needs you" forever in every hub thread card.
"""
from __future__ import annotations

import importlib
import os
import sys
import time
import uuid
import sqlite3
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)
os.environ.setdefault("VULCAN_ENV", "dev")

pytest.importorskip("authlib")

from starlette.testclient import TestClient  # noqa: E402

from neo.web.app import create_app  # noqa: E402
from neo.web.routes.api import _card_is_pending  # noqa: E402
from neo.web.routes.tasks import _fill_app_card  # noqa: E402
from neo.core.claude_tools import parse_draft_cards  # noqa: E402

OWNER = "blair@example.com"
STRANGER = "mallory@example.com"
HOST_TPL = "{slug}.apps.echo.test"
ECHO_HOST = "echo.test"
APP = "team_review"
SPEC = {"slug": APP, "display_name": "Team Review", "kind": "app",
        "identity_mode": "personal", "category": "Other", "icon": "users"}
PAGE = b"<!doctype html><title>Deck</title><h1>deck</h1>"


def _seed_user(org_apps, email: str) -> None:
    conn = sqlite3.connect(org_apps._db_path())
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
        " VALUES (?, ?, 'member', 0, ?)",
        (uuid.uuid4().hex, email, int(time.time())),
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def api(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "appcard.db"))
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", HOST_TPL)
    monkeypatch.setenv("VULCAN_PUBLIC_URL", f"https://{ECHO_HOST}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-for-app-card")

    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.domain import app_ui as app_ui_mod
    importlib.reload(app_ui_mod)
    import neo.web.routes.app_ui as ui_routes
    importlib.reload(ui_routes)

    for email in (OWNER, STRANGER):
        _seed_user(org_apps, email)
    org_apps.add_app(dict(SPEC), created_by=OWNER)
    app_ui_mod.put_file(APP, "index.html", PAGE, actor=OWNER)

    who = {"email": OWNER}
    monkeypatch.setattr(ui_routes, "_user_from_session",
                        lambda req: dict(who) if who.get("email") else None)
    client = TestClient(create_app(), base_url=f"https://{ECHO_HOST}")

    def as_user(email):
        who["email"] = email
        return client

    return type("Api", (), {"as_user": staticmethod(as_user), "client": client,
                            "apps": org_apps, "ui": app_ui_mod})


# --- 1. the marker ---------------------------------------------------------


def test_marker_gets_its_id_from_the_slug():
    """No provider draft to borrow an id from — the app IS the identity, so a
    re-emit updates one card instead of stacking a second row for the app."""
    text = 'Deck is live:\n[DRAFT_CARD: {"type":"app","slug":"team_review","note":"12 cards"}]\n'
    clean, drafts = parse_draft_cards(text)
    assert len(drafts) == 1
    assert drafts[0]["draft_id"] == "app-team_review"
    assert drafts[0]["slug"] == "team_review"
    assert "[DRAFT_CARD:" not in clean


def test_marker_without_a_slug_is_refused():
    """Nothing to point at renders nothing — leave the marker visible rather
    than persist a card that can only show an error."""
    _clean, drafts = parse_draft_cards('[DRAFT_CARD: {"type":"app","note":"x"}]')
    assert drafts == []


def test_slug_is_normalised_and_an_explicit_id_wins():
    _clean, drafts = parse_draft_cards(
        '[DRAFT_CARD: {"type":"app","slug":"  Team_Review ","draft_id":"app-x"}]')
    assert drafts[0]["slug"] == "team_review"
    assert drafts[0]["draft_id"] == "app-x"


# --- 2. the ingest-time fill ----------------------------------------------


def test_fill_stamps_the_name_for_an_owner_who_may_see_the_app(api):
    d = {"type": "app", "slug": APP}
    _fill_app_card(d, {"owner_email": OWNER})
    assert d["draft_id"] == f"app-{APP}"
    assert d["display_name"] == "Team Review"
    # The VERSION is deliberately absent: it is read live, never frozen here.
    assert "version" not in d


def test_fill_never_names_an_app_the_thread_owner_cannot_see(api):
    """The meta is served to whoever can see the THREAD. A name leaking in
    would make a pasted card an existence oracle for someone else's app."""
    d = {"type": "app", "slug": APP}
    _fill_app_card(d, {"owner_email": STRANGER})
    assert d["draft_id"] == f"app-{APP}"
    assert "display_name" not in d


def test_fill_on_an_unknown_app_still_leaves_a_renderable_card(api):
    d = {"type": "app", "slug": "no_such_app"}
    _fill_app_card(d, {"owner_email": OWNER})
    assert d["draft_id"] == "app-no_such_app"
    assert "display_name" not in d


# --- 3. the live read ------------------------------------------------------


def test_summary_reports_the_current_version_and_moves_with_a_push(api):
    r = api.as_user(OWNER).get(f"/api/apps/{APP}/summary")
    assert r.status_code == 200
    first = r.json()
    assert first["slug"] == APP
    assert first["display_name"] == "Team Review"
    assert first["entry"] == "index.html"
    assert first["can_open"] is True
    assert first["files"] == 1
    assert first["updated_at"]

    api.ui.put_file(APP, "index.html", PAGE + b"<p>v2</p>", actor=OWNER)
    second = api.as_user(OWNER).get(f"/api/apps/{APP}/summary").json()
    assert second["version"] > first["version"], "a push must move the version"


def test_summary_is_404_for_someone_the_app_is_not_shared_with(api):
    r = api.as_user(STRANGER).get(f"/api/apps/{APP}/summary")
    assert r.status_code == 404
    assert "Team Review" not in r.text


def test_summary_requires_a_session(api):
    r = api.as_user("").get(f"/api/apps/{APP}/summary")
    assert r.status_code == 401


# --- 4. a launcher is not an approval --------------------------------------


def test_an_app_card_never_counts_as_a_pending_approval():
    assert _card_is_pending("draft", {"type": "app", "slug": APP}, 0) is False
    # and the ordinary case still does, so the filter stayed narrow
    assert _card_is_pending("draft", {"type": "email", "body": "hi"}, 0) is True
