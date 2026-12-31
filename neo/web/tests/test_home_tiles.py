"""Home's built-in tiles show the viewer's OWN data, for everyone.

* GET /api/home/tiles lists the same tiles for a member and a guest: each one
  reads the requester's own mail, calendar, devices and tasks, so there is
  nothing to gate. Anything that shows an organisation's data is an app card.
* ``dashboard.builtin`` (a record that once governed an org-wide tile) can't
  be set any more, but a record that carries it can still be edited, archived
  and removed.
* The one-time layout stamp from when the greeting became a tile: existing org
  members keep their dashboard, guests and future users start with the hello
  tile alone.
"""
from __future__ import annotations

import importlib
import json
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
MEMBER = "drew@example.com"
GUEST = "guest@ext.example"

TILES = {"hello", "inbox", "triage", "meetings", "activity", "devices"}


def _seed_user(db_path: Path, email: str, role: str,
               is_primary: int = 0) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, role, is_primary,"
        " created_at) VALUES (?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, email, role, is_primary, int(time.time())),
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def api(monkeypatch, tmp_path):
    """The web app over a throwaway org-apps DB, with a swappable
    signed-in identity."""
    db = tmp_path / "tiles.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    # Pin the flag rather than inherit it: dev shells export it, the promotion
    # gate's stripped engine env does not.
    monkeypatch.setenv("VULCAN_MULTI_USER", "true")
    from neo.domain import org_apps
    importlib.reload(org_apps)

    for email, role in ((OWNER, "super_admin"), (MEMBER, "member"),
                        (GUEST, "guest")):
        _seed_user(db, email, role)

    import neo.web.routes.api as api_mod

    who = {"email": OWNER}
    monkeypatch.setattr(api_mod, "_user_from_session",
                        lambda req: dict(who) if who.get("email") else None)

    client = TestClient(create_app())

    def as_user(email: str | None):
        who["email"] = email
        return client

    return type("Api", (), {"as_user": staticmethod(as_user),
                            "apps": org_apps})


def test_tiles_route_is_mounted(api):
    from .route_paths import mounted_paths
    paths = mounted_paths(create_app())
    assert "/api/home/tiles" in paths


def test_every_signed_in_person_gets_every_tile(api):
    for who in (OWNER, MEMBER, GUEST):
        r = api.as_user(who).get("/api/home/tiles")
        assert {x["id"] for x in r.json()["tiles"]} == TILES, who
    assert api.as_user(None).get("/api/home/tiles").status_code == 401


def test_a_record_can_no_longer_claim_a_built_in_tile(api):
    for dash in ({"mode": "builtin"}, {"builtin": "inbox"}, {"builtin": "anything"}):
        with pytest.raises(ValueError):
            api.apps.add_app(
                {"slug": "tile_x", "display_name": "X", "kind": "api_key",
                 "identity_mode": "org", "dashboard": dash},
                created_by=OWNER,
            )


def test_an_old_tile_record_can_still_be_managed(api):
    """A database from before may hold one: it must stay editable."""
    old = {"slug": "tile_old", "display_name": "Old", "kind": "app",
           "identity_mode": "org",
           "dashboard": {"mode": "builtin", "builtin": "gone"}}
    assert api.apps.validate_spec(old)                       # not as a new one
    assert api.apps.validate_spec(dict(old, display_name="Renamed"), old) == []
    assert api.apps.validate_spec(
        dict(old, dashboard={"mode": "builtin", "builtin": "other"}), old)


def test_legacy_layout_stamp_once_members_keep_guests_start_blank(tmp_path):
    from neo.core.storage import Store
    s = Store(tmp_path / "stamp.db")
    now = int(time.time())
    with s._conn() as c:
        for email, role, prim in ((OWNER, "super_admin", 1),
                                  (MEMBER, "member", 0),
                                  (GUEST, "guest", 0)):
            c.execute(
                "INSERT INTO users (email, name, role, is_primary,"
                " created_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?)",
                (email, email, role, prim, now, now),
            )
    # A member who already customized keeps their order, gaining the greeting
    # up front.
    s.set_user_settings(MEMBER, {"home_cards": [{"id": "inbox"}]}, now=now)
    with s._conn() as c:  # the boot-time stamp ran before the users existed
        c.execute("UPDATE org_settings SET home_cards_stamped = 0")
    s._stamp_legacy_home_layouts()

    owner_cards = [c["id"] for c in s.get_user_settings(OWNER)["home_cards"]]
    assert owner_cards == ["hello", "triage", "inbox", "meetings", "activity"]
    assert [c["id"] for c in s.get_user_settings(MEMBER)["home_cards"]] == [
        "hello", "inbox"]
    # Guests are NOT stamped: null = the new blank-plus-hello default.
    assert s.get_user_settings(GUEST)["home_cards"] is None
    # Idempotent: a second run (flag now set) changes nothing.
    s._stamp_legacy_home_layouts()
    assert [c["id"] for c in s.get_user_settings(MEMBER)["home_cards"]] == [
        "hello", "inbox"]


def test_a_brand_new_user_starts_on_the_hello_card_alone(tmp_path):
    """The default board for someone who has never customized: home_cards is
    NULL, which the SPA renders as DEFAULT_HOME_CARDS = [hello]. Everything
    else is one tap in the picker. Pinned because the legacy stamp writes a
    layout for users who existed when it shipped — a NEW row must not get one.
    """
    from neo.core.storage import Store
    s = Store(tmp_path / "newbie.db")
    now = int(time.time())
    s._stamp_legacy_home_layouts()           # the one-time migration, already run
    with s._conn() as c:                     # ...then a new teammate signs in
        c.execute(
            "INSERT INTO users (email, name, role, is_primary, created_at,"
            " last_seen_at) VALUES (?, ?, 'member', 0, ?, ?)",
            ("alicetest@example.com", "Member_a Test", now, now),
        )
    assert s.get_user_settings("alicetest@example.com")["home_cards"] is None
    s._stamp_legacy_home_layouts()           # a later boot must not stamp them
    assert s.get_user_settings("alicetest@example.com")["home_cards"] is None
