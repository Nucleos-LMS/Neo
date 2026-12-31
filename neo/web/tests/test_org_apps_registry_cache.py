"""custom_integrations() cache — the fix for the outage.

Every registry lookup funnels through org_apps.custom_integrations():
get_integration() scans it, and connections.token_path()/flag_path() call
get_integration() up to four times per row of a status listing. Uncached,
one GET /api/integrations re-read the org_apps tables hundreds of times and
took 9-14s — served from an async handler that blocked the event loop, so
Skills & Apps, Connections and Home all read as "not loading".

These tests pin the two properties that make the cache safe:

* a warm call does NOT touch the database again (the actual speedup);
* every same-process write is visible IMMEDIATELY afterwards — staleness
  after a mutation is a correctness bug, not a performance trade.
"""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

OWNER = "blair@example.com"

CONN_SPEC = {"slug": "acme_portal", "display_name": "Acme Portal",
             "kind": "browser_session", "identity_mode": "org",
             "login_url": "https://portal.acme.com/login"}
CONN_SPEC_2 = {"slug": "beta_portal", "display_name": "Beta Portal",
               "kind": "api_key", "identity_mode": "org",
               "api_base_url": "https://api.beta.com/v1"}


@pytest.fixture()
def org_apps(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "cache.db"))
    from neo.domain import org_apps as mod
    importlib.reload(mod)
    mod.add_app(dict(CONN_SPEC), created_by=OWNER)
    return mod


def _slugs(rows):
    return sorted(i.slug for i in rows)


def test_warm_call_skips_the_database(org_apps, monkeypatch):
    org_apps.custom_integrations(viewer=OWNER)  # cold: fills the cache

    def _boom():
        raise AssertionError("warm custom_integrations() reopened the DB")

    monkeypatch.setattr(org_apps, "_conn", _boom)
    rows = org_apps.custom_integrations(viewer=OWNER)
    assert _slugs(rows) == ["acme_portal"]


def test_add_app_is_visible_immediately(org_apps):
    org_apps.custom_integrations(viewer=OWNER)  # warm
    org_apps.add_app(dict(CONN_SPEC_2), created_by=OWNER)
    assert "beta_portal" in _slugs(org_apps.custom_integrations(viewer=OWNER))


def test_remove_app_is_visible_immediately(org_apps):
    org_apps.custom_integrations(viewer=OWNER)  # warm
    assert org_apps.remove_app("acme_portal")
    assert _slugs(org_apps.custom_integrations(viewer=OWNER)) == []


def test_a_reused_slug_does_not_inherit_the_script_or_runs(org_apps):
    from neo.domain import app_automations as store
    store.set_automation("acme_portal", "def run(app):\n    return 1\n",
                         actor=OWNER, kind="python")
    store.record_run("acme_portal", version=1, requester=OWNER, task_number=None,
                     device=None, status="ok")
    assert org_apps.remove_app("acme_portal")
    assert store.get_automation("acme_portal") is None
    assert store.list_versions("acme_portal") == []
    assert store.recent_runs("acme_portal") == []


def test_share_and_visibility_invalidate(org_apps):
    other = "finley@example.com"
    # visibility="org" only applies to users-table members — seed the viewer.
    conn = org_apps._conn()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS users ("
                     " email TEXT PRIMARY KEY, role TEXT, is_primary INTEGER)")
        conn.execute("INSERT OR REPLACE INTO users (email, role, is_primary)"
                     " VALUES (?, 'member', 0)", (other,))
        conn.commit()
    finally:
        conn.close()
    # Private record: invisible to a non-owner, and that result is cached.
    assert _slugs(org_apps.custom_integrations(viewer=other)) == []
    org_apps.share_app("acme_portal", other, actor=OWNER)
    assert _slugs(org_apps.custom_integrations(viewer=other)) == ["acme_portal"]
    org_apps.revoke_share("acme_portal", other, actor=OWNER)
    assert _slugs(org_apps.custom_integrations(viewer=other)) == []
    org_apps.set_visibility("acme_portal", "org", actor=OWNER)
    assert _slugs(org_apps.custom_integrations(viewer=other)) == ["acme_portal"]


def test_viewers_do_not_share_cache_entries(org_apps):
    # Owner's warm entry must never leak a private row to another viewer.
    assert _slugs(org_apps.custom_integrations(viewer=OWNER)) == ["acme_portal"]
    assert _slugs(org_apps.custom_integrations(viewer="mallory@example.com")) == []


def test_caller_mutation_cannot_poison_the_cache(org_apps):
    rows = org_apps.custom_integrations(viewer=OWNER)
    rows.clear()
    assert _slugs(org_apps.custom_integrations(viewer=OWNER)) == ["acme_portal"]
