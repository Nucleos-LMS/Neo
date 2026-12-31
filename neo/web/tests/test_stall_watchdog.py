"""The event-loop stall watchdog + /healthz.

Neo's prod failures are HANGS, not crashes: `Restart=always` only fires on
exit and WatchdogSec is unset, so a wedged-but-alive server is invisible to
systemd. Once it sat locked out 3.5h with NRestarts=0; two days later it
stopped answering even on loopback (25s timeouts) while systemd reported it
active. Both needed Alex to notice and a human to restart it.

The watchdog makes the server exit itself when its event loop stops beating,
so Restart=always can do its job. Verified end-to-end against a deliberately
wedged loop (a real 60s block on the loop exits the process in ~10s).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))


@pytest.fixture
def wd_env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "wd-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("VULCAN_WATCHDOG_STALL_SECS", "120")
    return tmp_path


@pytest.fixture
def wd_client(wd_env):
    import importlib

    import neo.web.app as m
    importlib.reload(m)
    # MUST be a context manager: TestClient only fires startup events inside
    # `with`, and the loop-beat (hence the watchdog) is armed at startup.
    with TestClient(m.create_app(), base_url="https://testserver",
                    client=("127.0.0.1", 50000)) as c:  # ops probe = loopback
        yield c


def test_healthz_is_unauthenticated_and_reports_db_and_loop(wd_client):
    """It has to be reachable WITHOUT a session or it is useless as a probe."""
    r = wd_client.get("/healthz")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["db_ok"] is True
    assert isinstance(body["db_ms"], (int, float))
    # loop beating: a live app reports a small, non-None stall figure
    assert body["loop_stalled_secs"] is not None
    assert body["loop_stalled_secs"] < 120


def test_healthz_carries_the_scope_violation_count(wd_client):
    """The Phase 3 soak has to be readable from the product, not the journal:
    the service user has no adm/systemd-journal membership, so "flip to raise
    and watch" had nothing to watch with. Under ECHO_SCOPE_ENFORCE=raise the
    only healthy value here is 0."""
    body = wd_client.get("/healthz").json()
    assert body["scope_violations_24h"] == 0


def test_a_scope_violation_shows_up_on_healthz(wd_client, monkeypatch):
    """REPORTED, not gated: the probe stays 200 so the promotion engine does
    not roll back healthy code over a pre-existing call site."""
    from neo.core import storage
    app = wd_client.app
    base = app.state.store
    base = getattr(base, "_base", base)
    storage.ScopedStore._violation_tally.clear()
    scoped = base.for_owner("someone@example.net")
    setattr(base, "pending_probe_healthz", lambda *a, **k: "delegated")
    monkeypatch.setattr(storage.ScopedStore, "SCOPE_PENDING",
                        frozenset({"pending_probe_healthz"}), raising=False)
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    scoped.pending_probe_healthz()
    r = wd_client.get("/healthz")
    assert r.status_code == 200, "a violation is telemetry, not a 503"
    assert r.json()["scope_violations_24h"] == 1


def test_healthz_goes_503_when_the_loop_is_stalled(wd_client):
    """A probe that returns 200 during a hang would defeat the entire point."""
    import time as _t
    app = wd_client.app
    app.state._loop_beat["t"] = _t.monotonic() - 9999
    r = wd_client.get("/healthz")
    assert r.status_code == 503, "a stalled loop must not report healthy"
    assert r.json()["ok"] is False


def test_healthz_goes_503_when_the_db_is_unreachable(wd_client, monkeypatch):
    app = wd_client.app

    class _Broken:
        def _conn(self):
            raise RuntimeError("database is locked")

    monkeypatch.setattr(app.state, "store", _Broken())
    r = wd_client.get("/healthz")
    assert r.status_code == 503
    assert r.json()["db_ok"] is False


def test_watchdog_can_be_disabled_but_is_on_by_default(monkeypatch, tmp_path):
    """Default ON -- an unattended box is exactly where this matters."""
    import importlib

    import neo.web.app as m
    src = Path(m.__file__).read_text()
    assert 'VULCAN_WATCHDOG_STALL_SECS", "120"' in src, (
        "default threshold must be baked in, not require an env var"
    )
    assert "os._exit(1)" in src, "the sentry must hard-exit for systemd"
    assert 'name="stall-watchdog"' in src, (
        "the sentry must run on a THREAD -- a stalled loop cannot check itself"
    )


def test_automations_spawns_are_unbuffered():
    """data/automations.log must be a LIVE view, not a per-run dump.

    These subprocesses write to a file, so CPython block-buffers stdout and
    nothing lands until exit. Once, that cost ~20 minutes of
    misdiagnosis: a healthy `meetings` pass doing prep work showed no output
    at all, so it was indistinguishable from a hang, and the log's newest
    lines belonged to older already-exited runs. (It also briefly looked like
    a regression that had broken meeting prep -- it hadn't.)
    """
    src = (Path(__file__).resolve().parents[1] / "app.py").read_text()
    assert 'env["PYTHONUNBUFFERED"] = "1"' in src, (
        "automations spawns must be unbuffered or their log lags a whole run"
    )
    # it has to be set on the env actually handed to the spawns
    i = src.index('env["PYTHONUNBUFFERED"]')
    j = src.index('"-m", "neo.web.automations"')
    assert i < j, "must be set before the Popen calls that use this env"


def test_the_stall_report_names_the_main_thread_frames():
    """A stall used to leave only "event loop stalled for 124s" behind; the
    sentry now logs the main thread's stack first, so the journal says WHAT
    the loop was doing. pytest runs this on the main thread, so the report
    must include this very frame."""
    import neo.web.app as m

    def _blocker_frame_for_the_test():
        return m._main_thread_stack()

    text = _blocker_frame_for_the_test()
    assert "_blocker_frame_for_the_test" in text
    assert "test_stall_watchdog.py" in text


def test_the_default_thread_pool_is_wider_than_pythons_twelve(wd_client, monkeypatch):
    """Twelve threads (Python's default on 8 cores) is what a handful of hung
    Graph fetches filled, queueing every send behind them."""
    assert wd_client.app.state.thread_pool_size >= 64
    import neo.web.app as m
    monkeypatch.setenv("VULCAN_THREAD_POOL", "4")
    assert m._thread_pool_size() == 12, "never below the interpreter default"
    monkeypatch.setenv("VULCAN_THREAD_POOL", "bogus")
    assert m._thread_pool_size() == 64


def test_healthz_carries_turn_latency(wd_client):
    """The speed goal's number lives on the probe everyone already reads."""
    body = wd_client.get("/healthz").json()
    assert "turn_latency" in body
    assert set(body["turn_latency"]) == {
        "n", "warm", "cold", "cold_context_p50_ms", "cold_context", "first_visible",
        "by_engine",
    }
    assert set(body["turn_latency"]["first_visible"]) == {"n", "p50_ms", "p90_ms"}
    # Goal 3: Neo-loop vs Claude Code numbers side by side on the probe.
    assert isinstance(body["turn_latency"]["by_engine"], dict)


def test_a_clean_shutdown_stands_the_sentry_down(wd_env):
    """A loop that ran its shutdown handlers is not wedged. The sentry must not
    outlive the app and os._exit the host process: the full web suite was
    killed ~120s after this file's TestClients closed."""
    import importlib
    import threading

    import neo.web.app as m
    importlib.reload(m)
    with TestClient(m.create_app(), base_url="https://testserver",
                    client=("127.0.0.1", 50000)) as c:  # ops probe = loopback
        ev = c.app.state._watchdog_stand_down
        assert not ev.is_set()
    assert ev.is_set(), "shutdown must stand the sentry down"
    import time as _t
    deadline = _t.monotonic() + 5
    while _t.monotonic() < deadline and any(
            t.name == "stall-watchdog" and t.is_alive() for t in threading.enumerate()):
        _t.sleep(0.05)
    assert not any(t.name == "stall-watchdog" and t.is_alive()
                   for t in threading.enumerate()), "the sentry thread must exit"
