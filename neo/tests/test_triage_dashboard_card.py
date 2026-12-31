"""The hourly sweep as a Home card (triage._publish_dashboard_sweep).

Alex: "can we make this a dashboard app for hourly triage
currently in slack". The sweep's prose only ever existed in a Slack DM, so
each fire now also publishes a snapshot into the per-viewer store of the
runtime app record `hourly_triage`, whose UI renders it as a Home card.

What these pin, in the order it would hurt to get wrong:
  * the card is DATA — with no record registered, the publisher is a silent
    no-op, because a deployment that never asked for this card must not have
    rows written for it;
  * the snapshot is PER VIEWER — one person's sweep is never readable from
    another's token, which is the whole reason the card can run as whoever
    is looking at it;
  * it is FAIL-OPEN — a broken write returns False instead of raising into
    the fire, because the Slack post and the triage items are the product.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


ALEX = "alex@example.com"
OTHER = "quinn@example.com"


@pytest.fixture()
def tri(monkeypatch, tmp_path):
    """triage + the app layer, both pointed at a throwaway DB."""
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_DM_CHANNEL", "D-TEST")
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    import importlib

    from neo.domain import app_ui
    from neo.domain import org_apps
    from neo.domain import triage
    importlib.reload(org_apps)
    importlib.reload(app_ui)
    importlib.reload(triage)
    return triage, org_apps, app_ui


def _register(org_apps):
    org_apps.add_app({
        "slug": "hourly_triage", "display_name": "Hourly triage", "kind": "app",
        "identity_mode": "personal", "category": "Productivity",
        "dashboard": {"mode": "widget", "subtitle": "Your inbox sweep, every hour"},
    }, created_by=ALEX)


def _items(n: int = 3):
    pri = ["high", "medium", "low"]
    return [{"priority": pri[i % 3], "title": f"T{i}", "summary": f"S{i}",
             "source_kind": "email", "source_ref": f"https://example.com/{i}"}
            for i in range(n)]


def test_no_record_means_no_write(tri):
    triage, _org_apps, app_ui = tri
    assert triage._publish_dashboard_sweep("prose", _items()) is False
    assert app_ui.data_get("hourly_triage", "latest", scope="user", viewer=ALEX) is None


def test_publishes_prose_counts_and_items(tri):
    triage, org_apps, app_ui = tri
    _register(org_apps)
    assert triage._publish_dashboard_sweep("Two things landed.", _items()) is True
    snap = json.loads(app_ui.data_get("hourly_triage", "latest", scope="user", viewer=ALEX))
    assert snap["summary"] == "Two things landed."
    assert snap["counts"] == {"high": 1, "medium": 1, "low": 1}
    assert [i["title"] for i in snap["items"]] == ["T0", "T1", "T2"]
    assert snap["ran_at"] > 0 and snap["quiet"] is False


def test_snapshot_is_scoped_to_its_own_viewer(tri):
    triage, org_apps, app_ui = tri
    _register(org_apps)
    triage._publish_dashboard_sweep("", _items(1), owner_email=OTHER)
    assert app_ui.data_get("hourly_triage", "latest", scope="user", viewer=OTHER) is not None
    # Alex's token must not reach a sweep of Quinn's inbox.
    assert app_ui.data_get("hourly_triage", "latest", scope="user", viewer=ALEX) is None


def test_quiet_fire_still_publishes(tri):
    """An all-clear hour is news: the card must say so rather than keep
    showing an hours-old sweep as if it were current."""
    triage, org_apps, app_ui = tri
    _register(org_apps)
    assert triage._publish_dashboard_sweep("All clear.", [], quiet=True) is True
    snap = json.loads(app_ui.data_get("hourly_triage", "latest", scope="user", viewer=ALEX))
    assert snap["quiet"] is True and snap["items"] == []
    assert snap["counts"] == {"high": 0, "medium": 0, "low": 0}


def test_long_sweep_is_clamped_not_refused(tri):
    """The value store caps a value; prose is model output and the item list
    is unbounded, so both are clamped here rather than at the write."""
    triage, org_apps, app_ui = tri
    _register(org_apps)
    assert triage._publish_dashboard_sweep("x" * 50_000, _items(60)) is True
    snap = json.loads(app_ui.data_get("hourly_triage", "latest", scope="user", viewer=ALEX))
    assert len(snap["summary"]) == triage._DASH_MAX_SUMMARY
    assert len(snap["items"]) == triage._DASH_MAX_ITEMS
    assert snap["counts"]["high"] == 20  # counted over ALL items, not the clamped page


def test_a_broken_write_never_raises_into_the_fire(tri, monkeypatch):
    triage, org_apps, app_ui = tri
    _register(org_apps)

    def boom(*a, **k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(app_ui, "data_put", boom)
    assert triage._publish_dashboard_sweep("prose", _items()) is False
