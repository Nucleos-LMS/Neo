"""No test-created app may leave the stall watchdog armed.

The full web suite died at ~98% with exit 1 and NO pytest summary, every run.
create_app() arms a daemon thread that os._exit(1)s the process when the
event-loop beat is stale for VULCAN_WATCHDOG_STALL_SECS; under pytest the
process is pytest. test_tts_stream.py opened two nested TestClients on ONE
app: the second startup overwrote app.state._watchdog_stand_down, shutdown set
only the newest Event, and the first sentry -- its loop gone, its beat stale --
killed the run 120s later, during whatever test was running then.

Three layers, each pinned here:
  1. app.py: one sentry per app (a newer startup stands the older one down),
     and armed_stall_sentries() lets a harness ask what is still armed.
  2. conftest.py: the watchdog is OFF for tests unless a test opts in, and an
     autouse guard fails any test that leaves a sentry armed.
  3. test_tts_stream.py: one lifespan per app.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "sentry.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    return tmp_path


def test_the_suite_runs_with_the_watchdog_off_by_default(env):
    assert os.environ.get("VULCAN_WATCHDOG_STALL_SECS") == "0", (
        "conftest must default the stall watchdog OFF: an armed sentry kills pytest")
    import neo.web.app as m
    with TestClient(m.create_app(), base_url="https://testserver"):
        assert m.armed_stall_sentries() == []


def test_two_lifespans_on_one_app_leave_no_sentry_armed(env, monkeypatch):
    """The exact shape that killed the suite: nested TestClients, one app."""
    monkeypatch.setenv("VULCAN_WATCHDOG_STALL_SECS", "120")
    import neo.web.app as m
    app = m.create_app()
    with TestClient(app, base_url="https://testserver"):
        assert len(m.armed_stall_sentries()) == 1
        with TestClient(app, base_url="https://testserver"):
            assert len(m.armed_stall_sentries()) == 1, "one sentry per app"
    assert m.armed_stall_sentries() == [], (
        "a sentry outlived its app and will os._exit the process")


def test_an_open_lifespan_is_reported_as_armed(env, monkeypatch):
    """The conftest guard is only as good as armed_stall_sentries(): a startup
    with no shutdown yet MUST show up, and its shutdown must clear it."""
    monkeypatch.setenv("VULCAN_WATCHDOG_STALL_SECS", "120")
    import neo.web.app as m
    c = TestClient(m.create_app(), base_url="https://testserver")
    c.__enter__()
    try:
        assert len(m.armed_stall_sentries()) == 1
    finally:
        c.__exit__(None, None, None)
    assert m.armed_stall_sentries() == []
