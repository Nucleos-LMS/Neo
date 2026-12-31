"""The HTTP contract for sharing an app with NAMED people.

The model layer's sharing rules are covered in
``neo/tests/test_org_apps_runtime.py``. What is pinned HERE is the part
the Skills & Apps surface actually calls, because the UI renders one chip per
address and takes the new list from the RESPONSE rather than re-fetching:

* share/unshare answer with the authoritative ``shared_with`` list — if they
  ever stopped, the chips would blank out after a successful share,
* an address survives the round trip through a URL path segment (``@`` and
  ``.`` are in there),
* only the owner may change who can see it — a non-owner gets 403, not a
  silent no-op,
* revoking really removes the app from that person's list, which is the whole
  point of the control.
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
OTHER = "drew@example.com"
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
    """An app whose org-apps layer points at a throwaway DB, with a
    swappable signed-in identity."""
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "shares.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)

    import neo.web.routes.org as org_routes
    monkeypatch.setattr(org_routes, "_org_apps_mod", lambda: org_apps)

    for email, role in ((OWNER, "member"), (OTHER, "member"), (GUEST, "guest")):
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
                            "apps": org_apps})


def test_share_routes_are_mounted(api):
    from .route_paths import mounted_paths
    paths = mounted_paths(create_app())
    assert "/api/org/apps/{slug}/share" in paths
    assert "/api/org/apps/{slug}/share/{email}" in paths


def test_share_and_unshare_answer_with_the_new_list(api):
    c = api.as_user(OWNER)
    r = c.post("/api/org/apps/acme_expense/share", json={"email": OTHER})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert r.json()["shared_with"] == [OTHER]

    r = c.post("/api/org/apps/acme_expense/share", json={"email": GUEST})
    assert sorted(r.json()["shared_with"]) == sorted([OTHER, GUEST])

    r = c.request("DELETE", f"/api/org/apps/acme_expense/share/{OTHER}")
    assert r.status_code == 200
    assert r.json()["shared_with"] == [GUEST]


def test_a_named_person_sees_the_app_and_stops_on_revoke(api):
    api.as_user(OWNER).post("/api/org/apps/acme_expense/share",
                            json={"email": OTHER})

    c = api.as_user(OTHER)
    listed = c.get("/api/org/apps").json()["apps"]
    assert [a["slug"] for a in listed] == ["acme_expense"]
    assert listed[0]["_shared_with"] == [OTHER]

    api.as_user(OWNER).request(
        "DELETE", f"/api/org/apps/acme_expense/share/{OTHER}")
    assert api.as_user(OTHER).get("/api/org/apps").json()["apps"] == []


def test_a_non_owner_cannot_share_or_unshare(api):
    c = api.as_user(OTHER)
    r = c.post("/api/org/apps/acme_expense/share", json={"email": GUEST})
    assert r.status_code == 403
    assert r.json()["error"] == "owner_only"
    assert api.apps.list_shares("acme_expense") == []

    api.as_user(OWNER).post("/api/org/apps/acme_expense/share",
                            json={"email": GUEST})
    r = api.as_user(OTHER).request(
        "DELETE", f"/api/org/apps/acme_expense/share/{GUEST}")
    assert r.status_code == 403
    # The refusal changed nothing.
    assert api.apps.list_shares("acme_expense") == [GUEST]


def test_sharing_requires_a_signed_in_person(api):
    c = api.as_user(None)
    assert c.post("/api/org/apps/acme_expense/share",
                  json={"email": GUEST}).status_code == 401
    assert c.request(
        "DELETE", f"/api/org/apps/acme_expense/share/{GUEST}").status_code == 401
    assert c.get("/api/org/apps").status_code == 401


def test_a_bad_address_is_refused_not_stored(api):
    c = api.as_user(OWNER)
    for bad in ("", "   ", "not-an-email"):
        r = c.post("/api/org/apps/acme_expense/share", json={"email": bad})
        assert r.status_code == 400, bad
    assert api.apps.list_shares("acme_expense") == []
