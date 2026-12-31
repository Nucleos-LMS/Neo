"""GET /api/home/snapshot — one response per Home panel, each in a health
envelope.

Three properties, one per section below:

1. ISOLATION. A source that fails comes back ``ok: false`` and every OTHER
   source in the same response still carries live data. One bad panel cannot
   blank the dashboard.

2. A TIMED-OUT SOURCE IS NOT AN EMPTY ONE. This is the bug the envelope
   exists for: a timed-out /api/home returns ``tasks_in_flight: 0``, which is
   indistinguishable from a genuinely empty queue — a confident zero when the
   truth is "we could not find out". After this change both still report a
   zero count, but only the healthy one reports ``ok: true``.

3. NO CACHE OF ITS OWN. The snapshot composes each source's existing cache
   instead of adding one global TTL on top.

Reuses the TestClient + _FakeOAuth login fixtures from test_api_chat.py so the
session-cookie auth path is exercised end-to-end.
"""
from __future__ import annotations

import time

import pytest

from neo.web.routes import api as api_mod

from .route_paths import mounted_paths
from .test_api_chat import (  # noqa: F401  (fixtures)
    app,
    client,
    store,
    vulcan_env,
    _login,
)

ALL_SOURCES = {"home", "meetings", "triage", "inbox"}


# ---------------------------------------------------------------------------
# Fakes — patch the UNDERLYING fetchers, never the gatherers, so the envelope
# code itself is what these tests actually exercise.
# ---------------------------------------------------------------------------


@pytest.fixture
def sources(monkeypatch):
    """Every external fetcher stubbed to something deterministic and fast.

    Returns a mutable dict of knobs the tests tweak: set ``knobs['X_fails']``
    to make source X raise, ``knobs['home_sleep']`` to make Home hang.
    """
    # Meetings are the VIEWER's own calendar. Pin the primary to
    # the login identity, and give the viewer their own Graph client so the
    # widget fetches whether or not VULCAN_MULTI_USER is on.
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex@example.com")
    monkeypatch.setattr(api_mod, "_scoped_graph_client", lambda request: object())
    knobs: dict = {
        "home_sleep": 0.0,
        "meetings_fail": False,
        "calls": {"meetings": 0},
    }

    import neo.web.neo_aggregator as agg
    from neo.core import connections

    def fake_home_summary(*, store, user_email):
        if knobs["home_sleep"]:
            time.sleep(knobs["home_sleep"])
        return {
            "tasks_in_flight": 3, "drafts_pending": 1, "meetings_today": 2,
            "new_since_triage": 0, "recent": [], "meetings": [],
        }

    def fake_meetings(base, *viewer_args):
        knobs["calls"]["meetings"] += 1
        if knobs["meetings_fail"]:
            raise RuntimeError("calendar down")
        return [{"subject": "Standup"}]

    monkeypatch.setattr(agg, "home_summary", fake_home_summary)
    monkeypatch.setattr(api_mod, "_fetch_today_meetings", fake_meetings)
    # No mailbox connected → the inbox widget's connect affordance, which is a
    # healthy empty, not a failure.
    monkeypatch.setattr(connections, "token_path", lambda *a, **k: None)
    # The meetings cache is module state; never leak a stub across tests.
    monkeypatch.setitem(api_mod._MEETINGS_CACHE, "at", 0.0)
    monkeypatch.setitem(api_mod._MEETINGS_CACHE, "data", None)
    monkeypatch.setitem(api_mod._MEETINGS_CACHE, "who", "")
    return knobs


def _snapshot(client, **params):
    r = client.get("/api/home/snapshot", params=params,
                   headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------------
# Mounting + auth
# ---------------------------------------------------------------------------


def test_snapshot_route_is_mounted(app):
    assert "/api/home/snapshot" in mounted_paths(app)


def test_snapshot_401_when_anonymous(client):
    r = client.get("/api/home/snapshot", headers={"accept": "application/json"})
    assert r.status_code == 401
    assert r.json()["error"] == "unauthenticated"


def test_snapshot_covers_every_home_panel(client, app, sources):
    _login(client, app)
    body = _snapshot(client)
    assert set(body["sources"]) == ALL_SOURCES
    for name, env in body["sources"].items():
        assert set(env) >= {"ok", "stale_secs", "error", "data"}, name


def test_sources_param_fetches_a_subset(client, app, sources):
    _login(client, app)
    body = _snapshot(client, sources="triage,inbox")
    assert set(body["sources"]) == {"triage", "inbox"}
    assert sources["calls"]["meetings"] == 0  # not asked for, not fetched


# ---------------------------------------------------------------------------
# 1. One failing source does not take the others down
# ---------------------------------------------------------------------------


def test_failing_source_is_isolated_from_the_rest(client, app, sources):
    _login(client, app)
    sources["meetings_fail"] = True
    body = _snapshot(client)
    srcs = body["sources"]

    # The broken one says so, by name.
    assert srcs["meetings"]["ok"] is False
    assert srcs["meetings"]["error"] == "fetch_failed"
    assert body["degraded"] == ["meetings"]

    # ...and every other source still carries LIVE data in the same response.
    assert srcs["home"]["ok"] is True
    assert srcs["home"]["data"]["tasks_in_flight"] == 3
    assert srcs["inbox"]["ok"] is True
    assert srcs["triage"]["ok"] is True


# ---------------------------------------------------------------------------
# 2. A timed-out source is distinguishable from an empty one
# ---------------------------------------------------------------------------


def test_timed_out_source_is_not_reported_as_an_empty_one(client, app, sources,
                                                          monkeypatch):
    _login(client, app)
    # Home hangs past the snapshot's per-source deadline.
    monkeypatch.setattr(api_mod, "_SNAPSHOT_SOURCE_TIMEOUT", 0.2)
    sources["home_sleep"] = 1.5

    srcs = _snapshot(client)["sources"]
    home, triage = srcs["home"], srcs["triage"]

    # Both panels show a zero/empty count...
    assert home["data"]["tasks_in_flight"] == 0
    assert triage["data"]["items"] == []

    # ...but ONLY the genuinely-empty one claims to be telling the truth.
    # Without this the two are the same response and the user reads "0" as a
    # fact in both cases.
    assert home["ok"] is False
    assert home["error"] == "timed_out"
    assert triage["ok"] is True

    # The guarantee stated generally: a zero count with ok=true must mean we
    # actually looked.
    assert not (home["data"]["tasks_in_flight"] == 0 and home["ok"])


def test_degraded_source_reports_no_stale_age_when_it_has_no_data(
    client, app, sources, monkeypatch,
):
    """stale_secs is None (not 0) when nothing real is being served — 0 would
    read as "fresh"."""
    _login(client, app)
    sources["meetings_fail"] = True
    meetings = _snapshot(client)["sources"]["meetings"]
    assert meetings["ok"] is False
    assert meetings["stale_secs"] is None


# ---------------------------------------------------------------------------
# 3. No snapshot-wide cache
# ---------------------------------------------------------------------------


def test_snapshot_adds_no_cache_of_its_own(client, app, sources):
    """Two snapshots in a row must each consult the per-source caches, not a
    snapshot-wide one — otherwise a single global TTL creeps back in."""
    _login(client, app)
    _snapshot(client)
    _snapshot(client)
    # Meetings has a 120s cache of its own, so the SECOND call is served from
    # it: one upstream fetch, not two, and not a snapshot-level cache.
    assert sources["calls"]["meetings"] == 1
    # Age that one cache past its TTL and only then does it refetch.
    from neo.web.routes import api as api_mod
    api_mod._MEETINGS_CACHE["at"] = time.time() - api_mod._MEETINGS_CACHE_TTL - 1
    _snapshot(client)
    assert sources["calls"]["meetings"] == 2
