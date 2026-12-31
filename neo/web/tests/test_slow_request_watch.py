"""Slow requests are timed, summarised on /healthz, logged once a minute per
path, and a saturated loop or a pile of slow requests tells a super admin
while it is happening.

It took most of a day to name the handlers that held the loop,
because nothing in the journal said how long any request took, and the owner
was the alerting system ("really slow right now").
"""
from __future__ import annotations

import logging
import time

import pytest
from neo.web.tests._modswap import modswap as _modswap  # noqa: E402

from neo.web import app as vulcan_app_mod


def test_paths_are_normalised_so_a_storm_is_one_line():
    n = vulcan_app_mod._norm_path
    assert n("/api/tasks/3691/messages") == "/api/tasks/{n}/messages"
    assert n("/t/WyJmbGV4X2ZsZWV0Il0.abc.def/_echo/authz") == "/t/{token}/_echo/authz"
    assert n("/api/org/apps/opsboard/icon") == "/api/org/apps/opsboard/icon"
    assert n("") == "/"


def test_slow_requests_are_kept_for_the_window_and_logged_once_a_minute(caplog):
    rec = vulcan_app_mod._SlowRequests(threshold_ms=1000, window=300)
    assert rec.record("GET", "/api/tasks", 20, now=0.0) is False  # fast: not kept
    with caplog.at_level(logging.WARNING, logger="neo.web.slow"):
        assert rec.record("GET", "/api/tasks/1/messages", 1500, now=1.0) is True
        assert rec.record("GET", "/api/tasks/2/messages", 2500, now=2.0) is False  # same path, <60s
        assert rec.record("GET", "/api/org/apps", 1200, now=3.0) is True
        assert rec.record("GET", "/api/tasks/3/messages", 1100, now=70.0) is True
    assert sum("slow request GET /api/tasks/{n}/messages" in r.message for r in caplog.records) == 2
    snap = rec.snapshot(now=100.0)["slow_requests_5m"]
    assert snap["n"] == 4
    assert snap["top"][0]["path"] == "GET /api/tasks/{n}/messages"
    assert snap["top"][0]["n"] == 3 and snap["top"][0]["max_ms"] == 2500
    # Past the window they fall off.
    assert rec.snapshot(now=1000.0)["slow_requests_5m"]["n"] == 0


@pytest.fixture()
def client(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    app = vulcan_app_mod.create_app()
    app.state.slow_requests.threshold_ms = 1.0  # everything this slow counts

    @app.get("/_test/slow")
    def _slow():
        time.sleep(0.02)
        return {"ok": True}

    return TestClient(app, base_url="https://testserver",
                    client=("127.0.0.1", 50000))  # ops probe = loopback


def test_every_request_is_timed_and_healthz_reports_the_slow_ones(client):
    client.get("/_test/slow")
    client.get("/_test/slow")
    j = client.get("/healthz").json()
    sr = j["slow_requests_5m"]
    assert sr["n"] >= 2
    assert any(t["path"] == "GET /_test/slow" for t in sr["top"])


def test_an_ops_alert_goes_to_every_super_admin_once_per_cooldown(monkeypatch):
    sent: list[tuple[str, str]] = []
    vulcan_app_mod._ops_alert_last.clear()

    class _App:
        class state:
            store = object()

    def notify(store, *, to_email, cause, text, base_url=""):
        sent.append((to_email, cause))

    admins = ["owner@example.com", "jordan@example.com"]
    assert vulcan_app_mod._ops_alert(_App, "loop_busy", "busy", now=0.0, notify=notify, admins=admins) is True
    assert sent == [("owner@example.com", "loop_busy"), ("jordan@example.com", "loop_busy")]
    # Same cause inside the cooldown: silent. Another cause: its own alert.
    assert vulcan_app_mod._ops_alert(_App, "loop_busy", "busy", now=600.0, notify=notify, admins=admins) is False
    assert vulcan_app_mod._ops_alert(_App, "slow_requests", "slow", now=600.0, notify=notify, admins=admins) is True
    assert len(sent) == 4
    # After the cooldown it speaks again.
    assert vulcan_app_mod._ops_alert(_App, "loop_busy", "busy", now=1801.0, notify=notify, admins=admins) is True


def test_a_failing_notifier_never_raises(monkeypatch):
    vulcan_app_mod._ops_alert_last.clear()

    class _App:
        class state:
            store = object()

    def boom(store, **kw):
        raise RuntimeError("slack down")

    assert vulcan_app_mod._ops_alert(_App, "loop_busy", "x", now=0.0, notify=boom, admins=["a@example.com"]) is True


def test_the_sentry_alert_thresholds_are_tunable_and_sane():
    assert 50 <= vulcan_app_mod.OPS_ALERT_BUSY_PCT <= 100
    assert vulcan_app_mod.OPS_ALERT_SLOW_N >= 10
    assert vulcan_app_mod.OPS_ALERT_COOLDOWN_SECS >= 600


def test_notify_ops_alert_prefers_slack_then_email(monkeypatch):
    import sys
    from pathlib import Path
    core = str(Path(vulcan_app_mod.__file__).resolve().parents[1] / "neo" / "core")
    if core not in sys.path:
        sys.path.insert(0, core)
    from neo.core import notify_user

    dms: list[tuple[str, str]] = []

    class _Slack:
        @staticmethod
        def send_dm(email, text):
            dms.append((email, text))

    monkeypatch.setattr(notify_user, "channels_for", lambda store, email, kind: ["slack", "email"])
    _modswap(monkeypatch, "slack_api", _Slack)
    from neo.core import env_guard
    monkeypatch.setattr(env_guard, "assert_can_send", lambda *a, **k: None)
    used = notify_user.notify_ops_alert(None, to_email="owner@example.com", cause="loop_busy",
                                        text="busy 80%", base_url="https://neo.example")
    assert used == "slack"
    assert dms and "saturated" in dms[0][1] and "https://neo.example/healthz" in dms[0][1]


def test_warm_apps_list_opens_no_database_connection(monkeypatch, tmp_path):
    """Budget pin for the fix: a warm apps list is a memory read."""
    import sqlite3
    import sys
    from pathlib import Path
    dom = str(Path(vulcan_app_mod.__file__).resolve().parents[1] / "neo" / "domain")
    if dom not in sys.path:
        sys.path.insert(0, dom)
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.domain import org_apps
    org_apps._bump_registry_cache()
    org_apps.add_app({"slug": "one", "display_name": "One", "kind": "service", "identity_mode": "org",
                      "category": "Support", "start_command": "node x.js", "health_path": "/healthz",
                      "db": "sqlite"}, created_by="alex@example.com")
    org_apps.list_specs(viewer="alex@example.com")  # warm
    opens = {"n": 0}
    real = sqlite3.connect

    def counted(*a, **kw):
        opens["n"] += 1
        return real(*a, **kw)

    monkeypatch.setattr(sqlite3, "connect", counted)
    rows = org_apps.list_specs(viewer="alex@example.com")
    assert [r["slug"] for r in rows] == ["one"]
    assert opens["n"] == 0, "a warm apps list must not touch sqlite"


def test_a_short_burst_shows_in_the_60s_window_and_then_leaves_it():
    """A 20-second burst sat in slow_requests_5m for five minutes
    and read as five minutes of slowness. slow_requests_60s (same shape) and
    last_slow_at say when it actually happened."""
    rec = vulcan_app_mod._SlowRequests(threshold_ms=1000, window=300)
    snap = rec.snapshot(now=0.0)
    assert snap["last_slow_at"] is None
    assert snap["slow_requests_60s"]["n"] == 0
    for i in range(20):
        rec.record("GET", f"/api/tasks/{i}/job-liveness", 2000, now=100.0 + i)
    rec.record("POST", "/api/desktop/commands/poll", 25000, now=110.0)  # long-hold
    s = rec.snapshot(now=125.0)
    assert s["slow_requests_60s"]["n"] == 20
    assert s["slow_requests_60s"]["long_poll_excluded"] == 1
    assert s["slow_requests_60s"]["top"][0]["path"] == "GET /api/tasks/{n}/job-liveness"
    assert set(s["slow_requests_60s"]) == set(s["slow_requests_5m"])
    # 3 minutes on: gone from the 60s window, still in the 5m window.
    s = rec.snapshot(now=300.0)
    assert s["slow_requests_60s"]["n"] == 0
    assert s["slow_requests_60s"]["long_poll_excluded"] == 0
    assert s["slow_requests_5m"]["n"] == 20
    # last_slow_at is wall-clock: the newest slow one was 181s before "now".
    assert abs((time.time() - s["last_slow_at"]) - 181.0) < 2.0
    # Past the 5m window too, last_slow_at still names the moment.
    s = rec.snapshot(now=1000.0)
    assert s["slow_requests_5m"]["n"] == 0
    assert s["last_slow_at"] is not None


def test_healthz_carries_the_60s_window_and_last_slow_at(client):
    client.get("/_test/slow")
    j = client.get("/healthz").json()
    assert j["slow_requests_60s"]["n"] >= 1
    assert any(t["path"] == "GET /_test/slow" for t in j["slow_requests_60s"]["top"])
    assert isinstance(j["last_slow_at"], float)
    assert abs(time.time() - j["last_slow_at"]) < 60
