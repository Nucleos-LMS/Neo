"""The slow-request alert ignores endpoints that are slow BY DESIGN.

The false alarm: "Neo is answering slowly" mailed every 30 minutes because the
desktop bridge's 25s command long-poll counted as a slow request. /healthz at
04:20Z showed 66 slow in five minutes, 24 of them POST
/api/desktop/commands/poll. A long-poll's duration is its hold, not Neo's speed.
"""
from __future__ import annotations

from neo.web import app as vulcan_app_mod


def test_a_25s_desktop_poll_is_not_a_slow_request():
    rec = vulcan_app_mod._SlowRequests(threshold_ms=1000, window=300)
    for i in range(40):
        assert rec.record("POST", "/api/desktop/commands/poll", 25231, now=float(i)) is False
    snap = rec.snapshot(now=50.0)["slow_requests_5m"]
    assert snap["n"] == 0
    assert snap["top"] == []
    assert snap["long_poll_excluded"] == 40  # still visible, just not "slow"


def test_a_slow_task_list_still_counts():
    rec = vulcan_app_mod._SlowRequests(threshold_ms=1000, window=300)
    rec.record("POST", "/api/desktop/commands/poll", 25000, now=1.0)
    rec.record("GET", "/api/tasks", 1100, now=2.0)
    snap = rec.snapshot(now=3.0)["slow_requests_5m"]
    assert snap["n"] == 1
    assert snap["top"][0]["path"] == "GET /api/tasks"
    assert snap["long_poll_excluded"] == 1


def test_only_the_long_hold_shape_is_excluded():
    """Same path, other method; neighbouring paths: still timed as slow."""
    rec = vulcan_app_mod._SlowRequests(threshold_ms=1000, window=300)
    rec.record("GET", "/api/desktop/commands/poll", 5000, now=1.0)
    rec.record("POST", "/api/desktop/commands/report", 5000, now=1.0)
    rec.record("GET", "/api/tts/stream/abc123", 9000, now=1.0)       # streamed audio: excluded
    rec.record("GET", "/api/tts/stream/abc123/extra", 9000, now=1.0)  # not the stream route
    snap = rec.snapshot(now=2.0)["slow_requests_5m"]
    assert snap["n"] == 3
    assert snap["long_poll_excluded"] == 1


def test_excluded_holds_fall_off_with_the_window():
    rec = vulcan_app_mod._SlowRequests(threshold_ms=1000, window=300)
    rec.record("POST", "/api/desktop/commands/poll", 25000, now=0.0)
    assert rec.snapshot(now=1000.0)["slow_requests_5m"]["long_poll_excluded"] == 0


def test_every_long_hold_entry_says_why():
    for key, why in vulcan_app_mod.LONG_HOLD_ENDPOINTS.items():
        method, path = key.split(" ", 1)
        assert method in ("GET", "POST") and path.startswith(("/api/", "/internal/"))
        assert why.strip(), key


def test_long_hold_keys_name_real_routes():
    """An entry for a route that no longer exists would exclude nothing; a
    renamed route would silently start tripping the alert again."""
    from fastapi.routing import APIRoute
    app = vulcan_app_mod.create_app()
    routes = {(m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods}
    for key in vulcan_app_mod.LONG_HOLD_ENDPOINTS:
        method, path = key.split(" ", 1)
        assert (method, path) in routes, key


def test_the_alert_threshold_cannot_be_reached_by_polls_alone():
    """What the sentry reads: 30+ polls in five minutes must not alert."""
    rec = vulcan_app_mod._SlowRequests(threshold_ms=1000, window=300)
    for i in range(vulcan_app_mod.OPS_ALERT_SLOW_N + 20):
        rec.record("POST", "/api/desktop/commands/poll", 25000, now=float(i))
    assert rec.snapshot(now=100.0)["slow_requests_5m"]["n"] < vulcan_app_mod.OPS_ALERT_SLOW_N


def test_vm_steps_are_long_hold_but_status_is_not():
    """`neo vm` steps are a round trip to a Mac; a status read is not."""
    k = vulcan_app_mod._long_hold_key
    assert k("POST", "/api/vm/4227/act") == "POST /api/vm/{task}/act"
    assert k("POST", "/api/vm/4227/lease") == "POST /api/vm/{task}/lease"
    assert k("GET", "/api/vm/4227") is None


def test_an_app_automation_run_is_long_hold_not_slow():
    """POST /internal/apps/run awaits the whole automation by design (
    406,804ms counted as slow)."""
    rec = vulcan_app_mod._SlowRequests(threshold_ms=1000, window=300)
    assert rec.record("POST", "/internal/apps/run", 400000, now=1.0) is False
    snap = rec.snapshot(now=2.0)["slow_requests_5m"]
    assert snap["n"] == 0
    assert snap["long_poll_excluded"] == 1
    # Only that shape: a GET there, or a neighbouring path, still counts.
    rec.record("GET", "/internal/apps/run", 5000, now=1.0)
    rec.record("POST", "/internal/apps/runs", 5000, now=1.0)
    assert rec.snapshot(now=2.0)["slow_requests_5m"]["n"] == 2
