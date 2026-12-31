"""A task linked to an org app wears that app's tile icon.

Avery: the thread where an app is being built should show the SAME
icon as the app tile ("use the same canopy icon"). App-agnostic: ANY task with
``app_slug`` set wears the tile icon of THAT app — but only for a viewer who
can see the app. The ref names the slug, so leaking it would reveal the app.

Pinned here:
  * tier order — the app icon beats the client-domain logo,
  * the visibility gate — a viewer without can_view (or no viewer at all)
    falls through to the domain tiers, silently,
  * the setter (PATCH /tasks/{n}/app) — unknown/hidden slug rejected, a
    non-owner non-admin rejected, clearing always works.
"""
from __future__ import annotations

import asyncio
import importlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core.storage import Store  # noqa: E402

OWNER = "blair@example.com"
OTHER = "drew@example.com"
ADMIN = "root@example.com"

APP = {
    "slug": "canopy",
    "display_name": "Canopy",
    "kind": "api_key",
    "identity_mode": "org",
    "category": "Ops",
}
APP_REF = "/api/org/apps/canopy/icon?v=1.abc123"


@pytest.fixture()
def env(monkeypatch, tmp_path):
    """A throwaway org-apps DB holding one PRIVATE app owned by OWNER, a
    throwaway task store with one task owned by OWNER whose text names a
    client domain (so the domain tier has something to offer), and the app
    icon resolver stubbed to a fixed ref (icon art is app_icons' concern)."""
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "apps.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    monkeypatch.setattr(org_apps, "_is_org_member", lambda e: True)
    org_apps.add_app(dict(APP), created_by=OWNER)

    from neo.web import app_icons, org_logos
    monkeypatch.setattr(app_icons, "icon_ref",
                        lambda store, spec: f"/api/org/apps/{spec['slug']}/icon?v=1.abc123")
    # The domain tier without the database/network: the task names globex.
    monkeypatch.setattr(org_logos, "task_domain", lambda store, task, **k: "example.com")

    st = Store(tmp_path / "state.db")
    tn, _ = st.get_or_create_task(
        thread_ts="web-app-icon", session_uuid="u1", conversation_id=None,
        local_task_id="web-app-icon", user_message="Build Canopy for jo@example.com",
        now=1000, task_kind="dm_claude", owner_email=OWNER,
    )
    return SimpleNamespace(store=st, tn=tn, org_apps=org_apps, org_logos=org_logos)


# --- storage -------------------------------------------------------------------

def test_app_slug_defaults_to_none_and_round_trips(env):
    st, tn = env.store, env.tn
    assert st.get_task(tn)["app_slug"] is None
    st.set_task_app_slug(tn, "canopy")
    assert st.get_task(tn)["app_slug"] == "canopy"
    assert st.get_tasks([tn])[tn]["app_slug"] == "canopy"
    st.set_task_app_slug(tn, None)
    assert st.get_task(tn)["app_slug"] is None


# --- the icon tier ---------------------------------------------------------------

def test_app_icon_beats_the_domain_logo(env):
    st, tn = env.store, env.tn
    task = st.get_task(tn)
    # Unlinked: the domain tier answers.
    assert env.org_logos.task_icon_ref(st, task, OWNER).startswith("/api/logo/example.com")
    st.set_task_app_slug(tn, "canopy")
    task = st.get_task(tn)
    assert env.org_logos.task_icon_ref(st, task, OWNER) == APP_REF


def test_a_viewer_who_cannot_see_the_app_falls_through(env):
    """The app is private to OWNER: OTHER gets the domain logo, never a ref
    that names the app."""
    st, tn = env.store, env.tn
    st.set_task_app_slug(tn, "canopy")
    task = st.get_task(tn)
    for viewer in (OTHER, None, ""):
        ref = env.org_logos.task_icon_ref(st, task, viewer)
        assert ref and "canopy" not in ref
        assert ref.startswith("/api/logo/example.com")
    # Shared with OTHER → now they see it.
    env.org_apps.share_app("canopy", OTHER, actor=OWNER)
    assert env.org_logos.task_icon_ref(st, task, OTHER) == APP_REF


def test_a_deleted_or_failing_app_falls_through(env, monkeypatch):
    st, tn = env.store, env.tn
    st.set_task_app_slug(tn, "no_such_app")
    task = st.get_task(tn)
    assert env.org_logos.task_icon_ref(st, task, OWNER).startswith("/api/logo/example.com")

    st.set_task_app_slug(tn, "canopy")
    task = st.get_task(tn)

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(env.org_apps, "can_view", boom)
    assert env.org_logos.task_icon_ref(st, task, OWNER).startswith("/api/logo/example.com")


def test_enrich_header_passes_the_viewer_through(env):
    from neo.web.routes import api
    st, tn = env.store, env.tn
    st.set_task_app_slug(tn, "canopy")
    task = st.get_task(tn)
    assert api._enrich_header({}, task, st, OWNER)["icon_url"] == APP_REF
    assert "canopy" not in (api._enrich_header({}, task, st, OTHER)["icon_url"] or "")
    # No viewer (a caller that never says who is looking) fails closed.
    assert "canopy" not in (api._enrich_header({}, task, st)["icon_url"] or "")


# --- the setter ----------------------------------------------------------------

class _Req:
    def __init__(self, store, body):
        self.app = SimpleNamespace(state=SimpleNamespace(store=store))
        self._body = body
        self.query_params = {}
        self.headers = {}

    async def json(self):
        return self._body


@pytest.fixture()
def patch_app(env, monkeypatch):
    from neo.core import workspace_guard
    from neo.web.routes import api
    who = {"email": OWNER}
    monkeypatch.setattr(api, "_user_from_session", lambda req: {"email": who["email"]})
    monkeypatch.setattr(api, "_scope", lambda req: None)  # access gate: open
    monkeypatch.setattr(workspace_guard, "requester_is_super_admin",
                        lambda email, store: email == ADMIN)

    def call(email, body):
        who["email"] = email
        r = asyncio.run(api.api_task_app(env.tn, _Req(env.store, body)))
        import json
        return r.status_code, json.loads(r.body)
    return call


def test_owner_links_a_visible_app(env, patch_app):
    code, body = patch_app(OWNER, {"app_slug": "canopy"})
    assert code == 200 and body["app_slug"] == "canopy"
    assert env.store.get_task(env.tn)["app_slug"] == "canopy"


def test_unknown_slug_is_rejected(env, patch_app):
    code, body = patch_app(OWNER, {"app_slug": "no_such_app"})
    assert code == 400 and body["error"] == "unknown_app"
    assert env.store.get_task(env.tn)["app_slug"] is None


def test_a_hidden_app_is_rejected_like_an_unknown_one(env, patch_app):
    """OWNER may edit the task, but "secret" is private to OTHER — the answer
    is byte-for-byte the one for a slug that does not exist, so the setter
    can't be used to probe for apps."""
    env.org_apps.add_app({**APP, "slug": "secret", "display_name": "Secret"},
                         created_by=OTHER)
    assert not env.org_apps.can_view("secret", OWNER)
    code, body = patch_app(OWNER, {"app_slug": "secret"})
    assert code == 400 and body["error"] == "unknown_app"
    _, unknown = patch_app(OWNER, {"app_slug": "nope"})
    assert body["detail"].replace("secret", "X") == unknown["detail"].replace("nope", "X")
    assert env.store.get_task(env.tn)["app_slug"] is None


def test_non_owner_non_admin_is_rejected(env, patch_app):
    env.org_apps.share_app("canopy", OTHER, actor=OWNER)  # can see the app...
    code, body = patch_app(OTHER, {"app_slug": "canopy"})  # ...but not the task
    assert code == 403 and body["error"] == "forbidden"
    assert env.store.get_task(env.tn)["app_slug"] is None


def test_super_admin_may_set_and_clear(env, patch_app, monkeypatch):
    monkeypatch.setattr(env.org_apps, "can_view", lambda slug, v: slug == "canopy")
    code, _ = patch_app(ADMIN, {"app_slug": "canopy"})
    assert code == 200
    code, body = patch_app(ADMIN, {"app_slug": ""})
    assert code == 200 and body["app_slug"] is None


def test_clear_always_works(env, patch_app):
    env.store.set_task_app_slug(env.tn, "no_such_app")  # e.g. the app was deleted
    for body in ({"app_slug": ""}, {"app_slug": None}, {}):
        env.store.set_task_app_slug(env.tn, "no_such_app")
        code, out = patch_app(OWNER, body)
        assert code == 200 and out["app_slug"] is None
        assert env.store.get_task(env.tn)["app_slug"] is None
