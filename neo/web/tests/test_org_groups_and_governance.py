"""App governance + org groups.

Three asks, pinned here as HTTP contracts:

* "option to archive or delete apps. Only app owner can delete, or super
  admin, or person the app creator gives owner permissions on app" — delete
  and archive gate on can_manage (owner / co-owner / super admin), and
  co-owner appointment gates on owner-or-super only.
* "admins can create groups and add users to groups" — the /api/org/groups
  family is admin-write, member-read.
* "share with either individuals or groups" — a group share makes the app
  visible to the group's members, live: joining grants, leaving revokes,
  deleting the group revokes.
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
COOWNER = "finley@example.com"
MEMBER = "drew@example.com"
ADMIN = "emery@example.com"
SUPER = "alex@example.com"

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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "gov.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    from neo.core import org_groups
    importlib.reload(org_groups)
    # The reloaded org_groups must talk to the reloaded org_apps (same DB,
    # same cache-bump), not the module from a previous test's environment.
    monkeypatch.setattr(org_groups, "org_apps", org_apps)

    import neo.web.routes.org as org_routes
    monkeypatch.setattr(org_routes, "_org_apps_mod", lambda: org_apps)
    monkeypatch.setattr(org_routes, "_org_groups_mod", lambda: org_groups)

    for email, role in ((OWNER, "member"), (COOWNER, "member"),
                        (MEMBER, "member"), (ADMIN, "admin"),
                        (SUPER, "super_admin")):
        _seed_user(org_apps, email, role)
    org_apps.add_app(dict(SPEC), created_by=OWNER)

    who = {"email": OWNER}
    monkeypatch.setattr(org_routes, "_user_from_session",
                        lambda req: dict(who) if who.get("email") else None)

    client = TestClient(create_app())

    def as_user(email: str | None):
        who["email"] = email
        return client

    return type("Api", (), {"as_user": staticmethod(as_user),
                            "apps": org_apps, "groups": org_groups})


def _my_slugs(api, email):
    return [a["slug"] for a in
            api.as_user(email).get("/api/org/apps").json()["apps"]]


# --- groups CRUD -------------------------------------------------------------


def test_groups_routes_are_mounted(api):
    from .route_paths import mounted_paths
    paths = mounted_paths(create_app())
    assert "/api/org/groups" in paths
    assert "/api/org/groups/{group_id}/members" in paths
    assert "/api/org/apps/{slug}/owners" in paths
    assert "/api/org/apps/{slug}/archive" in paths
    assert "/api/org/apps/{slug}/share-group/{group_id}" in paths


def test_admin_creates_group_and_manages_members(api):
    c = api.as_user(ADMIN)
    r = c.post("/api/org/groups", json={"name": "Hiring team"})
    assert r.status_code == 200, r.text
    gid = r.json()["group"]["id"]

    r = c.post(f"/api/org/groups/{gid}/members", json={"email": MEMBER})
    assert r.status_code == 200
    assert r.json()["group"]["members"] == [MEMBER]

    r = c.request("DELETE", f"/api/org/groups/{gid}/members/{MEMBER}")
    assert r.status_code == 200
    assert r.json()["group"]["members"] == []

    r = c.patch(f"/api/org/groups/{gid}", json={"name": "Recruiting"})
    assert r.status_code == 200
    assert r.json()["group"]["name"] == "Recruiting"


def test_members_read_groups_but_cannot_write_them(api):
    api.as_user(ADMIN).post("/api/org/groups", json={"name": "Hiring team"})
    c = api.as_user(MEMBER)
    listed = c.get("/api/org/groups").json()["groups"]
    assert [g["name"] for g in listed] == ["Hiring team"]
    gid = listed[0]["id"]

    assert c.post("/api/org/groups", json={"name": "Mine"}).status_code == 403
    assert c.post(f"/api/org/groups/{gid}/members",
                  json={"email": MEMBER}).status_code == 403
    assert c.request("DELETE", f"/api/org/groups/{gid}").status_code == 403


def test_duplicate_group_name_is_refused(api):
    c = api.as_user(ADMIN)
    assert c.post("/api/org/groups", json={"name": "Hiring team"}).status_code == 200
    r = c.post("/api/org/groups", json={"name": "hiring TEAM"})
    assert r.status_code == 400


# --- sharing with a group ----------------------------------------------------


def test_group_share_grants_and_leaving_revokes(api):
    gid = api.as_user(ADMIN).post(
        "/api/org/groups", json={"name": "Finance"}).json()["group"]["id"]
    api.as_user(ADMIN).post(f"/api/org/groups/{gid}/members",
                            json={"email": MEMBER})

    assert _my_slugs(api, MEMBER) == []
    r = api.as_user(OWNER).post("/api/org/apps/acme_expense/share",
                                json={"group_id": gid})
    assert r.status_code == 200, r.text
    assert r.json()["group_shares"] == [gid]
    assert _my_slugs(api, MEMBER) == ["acme_expense"]

    # Leaving the group revokes, with no per-app cleanup.
    api.as_user(ADMIN).request(
        "DELETE", f"/api/org/groups/{gid}/members/{MEMBER}")
    assert _my_slugs(api, MEMBER) == []


def test_deleting_a_group_revokes_its_shares(api):
    gid = api.as_user(ADMIN).post(
        "/api/org/groups", json={"name": "Finance"}).json()["group"]["id"]
    api.as_user(ADMIN).post(f"/api/org/groups/{gid}/members",
                            json={"email": MEMBER})
    api.as_user(OWNER).post("/api/org/apps/acme_expense/share",
                            json={"group_id": gid})
    assert _my_slugs(api, MEMBER) == ["acme_expense"]

    api.as_user(ADMIN).request("DELETE", f"/api/org/groups/{gid}")
    assert _my_slugs(api, MEMBER) == []
    assert api.apps.list_group_shares("acme_expense") == []


def test_unshare_group_route(api):
    gid = api.as_user(ADMIN).post(
        "/api/org/groups", json={"name": "Finance"}).json()["group"]["id"]
    api.as_user(OWNER).post("/api/org/apps/acme_expense/share",
                            json={"group_id": gid})
    r = api.as_user(OWNER).request(
        "DELETE", f"/api/org/apps/acme_expense/share-group/{gid}")
    assert r.status_code == 200
    assert r.json()["group_shares"] == []


# --- co-owners ---------------------------------------------------------------


def test_owner_appoints_coowner_who_can_then_manage(api):
    r = api.as_user(OWNER).post("/api/org/apps/acme_expense/owners",
                                json={"email": COOWNER})
    assert r.status_code == 200, r.text
    assert r.json()["owners"] == [COOWNER]

    # The co-owner manages: share, archive — like the owner.
    c = api.as_user(COOWNER)
    assert c.post("/api/org/apps/acme_expense/share",
                  json={"email": MEMBER}).status_code == 200
    assert c.post("/api/org/apps/acme_expense/archive",
                  json={"archived": True}).status_code == 200
    assert api.apps.is_archived("acme_expense")
    assert c.post("/api/org/apps/acme_expense/archive",
                  json={"archived": False}).status_code == 200

    # But a co-owner cannot mint more co-owners — delegation isn't delegable.
    assert c.post("/api/org/apps/acme_expense/owners",
                  json={"email": MEMBER}).status_code == 403


def test_non_owner_cannot_appoint_and_super_admin_can(api):
    assert api.as_user(MEMBER).post(
        "/api/org/apps/acme_expense/owners",
        json={"email": MEMBER}).status_code == 403
    assert api.as_user(SUPER).post(
        "/api/org/apps/acme_expense/owners",
        json={"email": COOWNER}).status_code == 200
    r = api.as_user(OWNER).request(
        "DELETE", f"/api/org/apps/acme_expense/owners/{COOWNER}")
    assert r.status_code == 200
    assert r.json()["owners"] == []


# --- archive + delete gating -------------------------------------------------


def test_archive_hides_from_the_gallery_but_keeps_the_record(api):
    api.as_user(OWNER).post("/api/org/apps/acme_expense/share",
                            json={"email": MEMBER})
    assert _my_slugs(api, MEMBER) == ["acme_expense"]

    api.as_user(OWNER).post("/api/org/apps/acme_expense/archive",
                            json={"archived": True})
    # Still listed (the record exists, shares intact) — stamped so the UI can
    # file it under Archived instead of the gallery.
    rows = api.as_user(MEMBER).get("/api/org/apps").json()["apps"]
    assert [a["slug"] for a in rows] == ["acme_expense"]
    assert rows[0]["_archived"] is True
    assert api.apps.get_spec("acme_expense") is not None


def test_delete_is_gated_on_can_manage(api):
    assert api.as_user(MEMBER).request(
        "DELETE", "/api/org/apps/acme_expense").status_code == 403
    assert api.apps.get_spec("acme_expense") is not None

    api.as_user(OWNER).post("/api/org/apps/acme_expense/owners",
                            json={"email": COOWNER})
    r = api.as_user(COOWNER).request("DELETE", "/api/org/apps/acme_expense")
    assert r.status_code == 200
    assert api.apps.get_spec("acme_expense") is None
    # Governance rows die with the record.
    assert api.apps.list_owners("acme_expense") == []
    assert api.apps.list_group_shares("acme_expense") == []


def test_model_layer_remove_app_refuses_a_non_manager(api):
    with pytest.raises(PermissionError):
        api.apps.remove_app("acme_expense", actor=MEMBER)
    assert api.apps.get_spec("acme_expense") is not None


def test_what_a_private_app_may_do_is_told_only_to_who_can_see_it(api):
    path = "/api/org/apps/acme_expense/permissions"
    assert api.as_user(OWNER).get(path).status_code == 200
    r = api.as_user(MEMBER).get(path)
    assert (r.status_code, r.json()) == (404, {"error": "no_such_app"})
