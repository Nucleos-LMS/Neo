"""The org default Home template — and the daily
brief it replaced is gone.

Regression: a new member saw org tiles on Home: the daily brief was ONE org-wide summary pinned on every Home. It is removed
end to end; in its place an admin may save an ORG DEFAULT Home layout that a
never-customized user (user_settings.home_cards NULL) gets instead of the
built-in [hello].

Pinned here:
* GET /api/org/home-template is open to any signed-in user but FILTERED per
  viewer: a guest is never handed an app:<slug> they can't view.
* PUT is admin/super_admin only — guest and member get 403 and nothing is
  stored. App cards not visible org-wide are dropped on save.
* Saving a template never rewrites anybody's own layout; a NULL-layout user
  still reads NULL (the SPA then uses the template), a customized user keeps
  theirs.
* /api/home/brief 404s and the automations tick no longer runs a brief pass.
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

SUPER = "blair@example.com"
ADMIN = "avery@example.com"
MEMBER = "drew@example.com"
GUEST = "guest@ext.example"


def _seed_user(db_path: Path, email: str, role: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO users (id, email, role, is_primary,"
        " created_at) VALUES (?, ?, ?, 0, ?)",
        (uuid.uuid4().hex, email, role, int(time.time())),
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def api(monkeypatch, tmp_path):
    db = tmp_path / "home_template.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setenv("VULCAN_MULTI_USER", "true")
    from neo.domain import org_apps
    importlib.reload(org_apps)

    for email, role in ((SUPER, "super_admin"), (ADMIN, "admin"),
                        (MEMBER, "member"), (GUEST, "guest")):
        _seed_user(db, email, role)

    import neo.web.routes.api as api_mod
    import neo.web.routes.org as org_mod

    who = {"email": SUPER}

    def _session(req):
        return dict(who) if who.get("email") else None

    monkeypatch.setattr(api_mod, "_user_from_session", _session)
    monkeypatch.setattr(org_mod, "_user_from_session", _session)

    app = create_app()
    client = TestClient(app)
    store = app.state.store
    base = store._base if hasattr(store, "_base") else store

    def as_user(email: str | None):
        who["email"] = email
        return client

    return type("Api", (), {"as_user": staticmethod(as_user),
                            "store": base, "apps": org_apps})


FULL = [{"id": "hello"}, {"id": "activity", "size": "lg"}, {"id": "triage"},
        {"id": "inbox"}]


def _ids(r) -> list[str]:
    return [c["id"] for c in r.json()["cards"]]


# ---- the brief is gone -------------------------------------------------------

def test_home_brief_route_is_gone(api):
    r = api.as_user(SUPER).get("/api/home/brief")
    assert r.status_code == 404
    from .route_paths import mounted_paths
    assert "/api/home/brief" not in mounted_paths(create_app())
    assert "/api/org/home-template" in mounted_paths(create_app())


def test_brief_job_and_module_are_gone():
    from neo.web.app import AUTOMATION_TICK_MODES
    assert "brief" not in AUTOMATION_TICK_MODES
    assert not (_ROOT / "neo" / "domain" / "daily_brief.py").exists()
    from neo.core.storage import Store
    assert not hasattr(Store, "latest_daily_brief")
    assert not hasattr(Store, "record_daily_brief")
    from neo.domain import model_routing
    assert "daily_brief" not in model_routing.PURPOSE_SLUGS


# ---- GET ---------------------------------------------------------------------

def test_unset_template_is_the_builtin_hello(api):
    for who in (SUPER, MEMBER, GUEST):
        r = api.as_user(who).get("/api/org/home-template")
        assert r.status_code == 200
        assert r.json() == {"cards": [{"id": "hello"}], "set": False}


def test_get_requires_a_session(api):
    assert api.as_user(None).get("/api/org/home-template").status_code == 401


def test_a_template_with_nothing_for_this_guest_still_greets_them(api, monkeypatch):
    api.store.set_org_home_template([{"id": "app:acme_dash"}])
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "can_view", lambda slug, viewer: False)
    r = api.as_user(GUEST).get("/api/org/home-template")
    assert r.json() == {"cards": [{"id": "hello"}], "set": True}
    assert "acme_dash" not in r.text


def test_a_removed_tile_in_a_stored_template_is_dropped(api):
    """A template saved before a tile left the product must not hand out its id."""
    import json
    with api.store._conn() as c:
        c.execute("UPDATE org_settings SET default_home_cards = ? WHERE id = 1",
                  (json.dumps([{"id": "gone_tile"}, {"id": "inbox"}]),))
    r = api.as_user(MEMBER).get("/api/org/home-template")
    assert _ids(r) == ["inbox"]


def test_get_drops_an_app_card_the_viewer_cannot_view(api, monkeypatch):
    # The stored template is the admin's; visibility can change after it was
    # saved (an app made private later) — GET re-checks every time.
    api.store.set_org_home_template([{"id": "hello"}, {"id": "app:acme_dash"}])
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "can_view",
                        lambda slug, viewer: viewer == MEMBER)
    assert _ids(api.as_user(MEMBER).get("/api/org/home-template")) == [
        "hello", "app:acme_dash"]
    assert _ids(api.as_user(GUEST).get("/api/org/home-template")) == ["hello"]


# ---- PUT auth ----------------------------------------------------------------

@pytest.mark.parametrize("who", [GUEST, MEMBER])
def test_guest_and_member_put_is_refused(api, who):
    r = api.as_user(who).put("/api/org/home-template", json={"cards": FULL})
    assert r.status_code == 403
    assert api.store.get_org_home_template() is None
    r = api.as_user(who).put("/api/org/home-template", json={"cards": None})
    assert r.status_code == 403


def test_unauthenticated_put_is_refused(api):
    r = api.as_user(None).put("/api/org/home-template", json={"cards": FULL})
    assert r.status_code == 401
    assert api.store.get_org_home_template() is None


@pytest.mark.parametrize("who", [ADMIN, SUPER])
def test_admin_put_saves_and_reset_clears(api, who):
    r = api.as_user(who).put("/api/org/home-template", json={"cards": FULL})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["set"] is True
    assert body["cards"] == FULL
    assert api.store.get_org_home_template() == FULL

    r = api.as_user(who).put("/api/org/home-template", json={"cards": None})
    assert r.status_code == 200
    assert r.json()["set"] is False
    assert api.store.get_org_home_template() is None
    assert api.as_user(MEMBER).get("/api/org/home-template").json() == {
        "cards": [{"id": "hello"}], "set": False}


def test_put_validates_and_drops_app_cards_not_visible_org_wide(api, monkeypatch):
    from neo.web.routes import org as org_mod
    monkeypatch.setattr(org_mod, "_app_is_org_wide",
                        lambda oa, slug: slug == "shared_app")
    r = api.as_user(SUPER).put("/api/org/home-template", json={"cards": [
        {"id": "hello"}, {"id": "app:shared_app"}, {"id": "app:my_private"},
        {"id": "NOT A TILE"}, "junk", {"id": "hello"}]})
    assert r.status_code == 200
    body = r.json()
    assert body["cards"] == [{"id": "hello"}, {"id": "app:shared_app"}]
    assert body["dropped"] == ["app:my_private"]
    assert api.as_user(SUPER).put("/api/org/home-template",
                                  json={"cards": "x"}).status_code == 400
    assert api.as_user(SUPER).put("/api/org/home-template",
                                  json={}).status_code == 400


def test_a_private_app_is_not_org_wide(api):
    """The real visibility rule (no monkeypatch): a default-private app is
    dropped from the template, an org-visible one is kept."""
    api.apps.add_app({"slug": "priv_dash", "display_name": "Priv",
                      "kind": "api_key", "identity_mode": "org"},
                     created_by=SUPER)
    api.apps.add_app({"slug": "org_dash", "display_name": "Org",
                      "kind": "api_key", "identity_mode": "org"},
                     created_by=SUPER, visibility="org")
    r = api.as_user(SUPER).put("/api/org/home-template", json={"cards": [
        {"id": "app:priv_dash"}, {"id": "app:org_dash"}]})
    assert r.status_code == 200, r.text
    assert r.json()["cards"] == [{"id": "app:org_dash"}]
    assert r.json()["dropped"] == ["app:priv_dash"]


# ---- never overwrites a layout -------------------------------------------------

def test_null_layout_user_gets_the_template_customized_user_unaffected(api):
    st = api.store
    # A member who joins AFTER boot (the one-time legacy stamp already ran
    # for the seeded ones): never customized, home_cards NULL.
    newbie = "newbie@example.com"
    _seed_user(Path(os.environ["NEO_STATE_DB"]), newbie, "member")
    custom = [{"id": "inbox"}, {"id": "meetings", "size": "lg"}]
    st.set_user_settings(ADMIN, {"home_cards": custom}, now=int(time.time()))
    assert st.get_user_settings(newbie).get("home_cards") is None

    assert api.as_user(SUPER).put("/api/org/home-template",
                                  json={"cards": FULL}).status_code == 200

    # The never-customized member's own layout stays NULL (so the SPA uses
    # the template) and the template is what they are served.
    assert st.get_user_settings(newbie).get("home_cards") is None
    assert _ids(api.as_user(newbie).get("/api/org/home-template")) == [
        c["id"] for c in FULL]
    # The customized user's layout is untouched — saving or resetting.
    assert st.get_user_settings(ADMIN).get("home_cards") == custom
    api.as_user(SUPER).put("/api/org/home-template", json={"cards": None})
    assert st.get_user_settings(ADMIN).get("home_cards") == custom


def test_storage_round_trip_and_corrupt_row_reads_unset(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "s.db"))
    from neo.core.storage import Store
    st = Store(tmp_path / "s.db")
    assert st.get_org_home_template() is None
    assert st.set_org_home_template([{"id": "inbox", "size": "huge"}]) == [
        {"id": "inbox"}]
    assert st.get_org_home_template() == [{"id": "inbox"}]
    with st._conn() as c:
        c.execute("UPDATE org_settings SET default_home_cards = '{not json'")
    assert st.get_org_home_template() is None
