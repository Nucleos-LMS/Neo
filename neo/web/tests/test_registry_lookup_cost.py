"""The rest of the per-query convoy (second night-half).

With the credential check fixed the sweeps still convoyed:
571k context switches/s during a gate. Profile: every Metabase query still
re-resolved its credential, and that funnels through
integrations_registry.get_integration -> all_integrations ->
org_apps.custom_integrations, whose cache expired every 3s and was refilled
by every thread at once (list_specs: 1 + 3N SQLite opens, in a herd).

Three properties pinned here, each with its mutation:
  * a built-in slug never touches org_apps (drop the REGISTRY loop in
    get_integration and the first test's AssertionError fires);
  * the org_apps cache survives past 3s within a process, and a sentinel
    touched by ANOTHER process invalidates it on the next read (drop the
    version check and the third assertion in the second test fails);
  * the metabase app builds ONE client per 60s, not one per query (drop
    _client() and the third test counts two constructions).
"""
from __future__ import annotations

import importlib
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

OWNER = "alex@example.com"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "cost.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.delenv("ORG_APPS_CACHE_TTL", raising=False)
    from neo.domain import org_apps
    from neo.core import integrations_registry as reg
    importlib.reload(org_apps)
    importlib.reload(reg)
    org_apps.add_app({
        "slug": "acme_portal", "display_name": "Acme Portal",
        "kind": "api_key", "identity_mode": "org",
        "category": "Finance", "icon": "acme",
    }, created_by=OWNER)
    return org_apps, reg


def test_a_builtin_slug_never_touches_org_apps(world, monkeypatch):
    org_apps, reg = world
    real = org_apps.custom_integrations

    def _boom(*a, **k):
        raise AssertionError("a built-in lookup reached org_apps")

    monkeypatch.setattr(org_apps, "custom_integrations", _boom)
    assert reg.get_integration("metabase") is not None
    assert reg.get_integration("clickup", viewer="someone@example.com") is not None
    monkeypatch.setattr(org_apps, "custom_integrations", real)
    # A runtime record still resolves — through org_apps, as before.
    assert reg.get_integration("acme_portal", viewer=OWNER) is not None


def test_the_cache_outlives_three_seconds_but_not_another_processs_write(world, monkeypatch):
    org_apps, _ = world
    org_apps.custom_integrations(viewer=OWNER)  # cold fill
    real_conn = org_apps._conn

    def _no_db(*a, **k):
        raise AssertionError("warm read reached SQLite")

    monkeypatch.setattr(org_apps, "_conn", _no_db)
    # Older than the OLD 3s TTL: still served from cache.
    monkeypatch.setattr(org_apps, "_REGISTRY_CACHE_TTL_S", 60.0)
    stale_at = time.monotonic() - 10.0
    k = ("default", OWNER)
    at, gen, rows, ver = org_apps._registry_cache[k]
    org_apps._registry_cache[k] = (stale_at, gen, rows, ver)
    assert [i.slug for i in org_apps.custom_integrations(viewer=OWNER)] == ["acme_portal"]
    # Another PROCESS registers an app: it touches the sentinel. We must
    # re-read on the very next call, TTL or not.
    p = org_apps._registry_version_path()
    p.touch()
    import os
    os.utime(p, ns=(ver + 2_000_000, ver + 2_000_000))
    with pytest.raises(AssertionError, match="reached SQLite"):
        org_apps.custom_integrations(viewer=OWNER)
    monkeypatch.setattr(org_apps, "_conn", real_conn)
    assert [i.slug for i in org_apps.custom_integrations(viewer=OWNER)] == ["acme_portal"]


def test_same_process_writes_still_invalidate_instantly(world):
    org_apps, _ = world
    assert [i.slug for i in org_apps.custom_integrations(viewer=OWNER)] == ["acme_portal"]
    org_apps.add_app({
        "slug": "beta_portal", "display_name": "Beta", "kind": "api_key",
        "identity_mode": "org", "category": "Finance", "icon": "beta",
    }, created_by=OWNER)
    assert "beta_portal" in [i.slug for i in org_apps.custom_integrations(viewer=OWNER)]


def test_metabase_builds_one_client_per_window(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "mb.db"))
    from neo.domain.app_plugins.metabase import client as mb
    importlib.reload(mb)
    built = []

    class Fake:
        def __init__(self):
            built.append(1)

        def run_native_query(self, db_id, sql):
            if sql == "AUTH":
                raise mb.MetabaseAuthError("expired")
            return {"rows": [[db_id]]}

    monkeypatch.setattr(mb, "MetabaseClient", Fake)
    mb._drop_client()
    assert mb.run_native_query(1, "SELECT 1")["rows"] == [[1]]
    assert mb.run_native_query(2, "SELECT 2")["rows"] == [[2]]
    assert len(built) == 1, "a second query re-resolved the credential"
    with pytest.raises(mb.MetabaseAuthError):
        mb.run_native_query(3, "AUTH")
    mb.run_native_query(4, "SELECT 4")
    assert len(built) == 2, "an auth error must drop the cached client"
