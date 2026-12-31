"""The task list must not stall the box ("Neo server really slow").

Two facts, each measured on prod that morning:

* GET /api/tasks took 2 s server-side and every open device called it about
  five times a minute. 4.4 s of a 4.9 s profile was ``d in _INTERNAL`` —
  the org's internal-domain setting re-read from the database for every
  (task x logo row) pair, ~23,000 times per call.
* The handler was ``async def`` with no await, so those 2 s ran on the
  event loop and every other request queued behind them.
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def test_known_org_domain_reads_the_internal_domains_once_per_call(monkeypatch):
    from neo.web import org_logos, org_settings

    reads = {"n": 0}

    def fake_internal(db=None):
        reads["n"] += 1
        return {"org7.example"}

    monkeypatch.setattr(org_settings, "internal_domains", fake_internal)

    class _Conn:
        def execute(self, *_a, **_k):
            return self

        def fetchall(self):
            return [("org7.example",), ("globex.com",), ("acme.com",), ("initech.com",)]

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    class _Store:
        def _conn(self):
            return _Conn()

    monkeypatch.setattr(org_logos, "_ensure_table", lambda store: None)
    assert org_logos.known_org_domain(_Store(), "Weekly sync with Globex") == "globex.com"
    assert reads["n"] == 1, f"the internal-domain setting was read {reads['n']}x for one call"
    # Still live: a changed setting applies on the NEXT call, not after a TTL.
    monkeypatch.setattr(org_settings, "internal_domains", lambda db=None: {"globex.com"})
    assert org_logos.known_org_domain(_Store(), "Weekly sync with Globex") is None


def test_logo_domain_rows_are_read_once_per_page_and_forgotten_on_write(tmp_path, monkeypatch):
    """~180 identical SELECTs per list call, each on a fresh connection, were
    0.8 s of the page. One read per 2 s window; a local write clears it."""
    import sqlite3

    from neo.web import org_logos, org_settings

    monkeypatch.setattr(org_settings, "internal_domains", lambda db=None: set())
    org_logos._forget_ok_domains()
    org_logos._TABLE_READY.clear()
    db = tmp_path / "s.db"

    class _Store:
        db_path = db

        def _conn(self):
            c = sqlite3.connect(db)
            selects["n"] += 1
            return c

    selects = {"n": 0}
    store = _Store()
    org_logos.cache_put(store, "globex.com", "data:image/png;base64,AAAA", "test")
    selects["n"] = 0
    assert org_logos.known_org_domain(store, "Globex kickoff") == "globex.com"
    assert org_logos.known_org_domain(store, "Globex kickoff") == "globex.com"
    assert org_logos.known_org_domain(store, "Acme kickoff") is None
    assert selects["n"] == 1, f"three lookups opened {selects['n']} connections; expected one"
    # A write through this module is visible to the very next lookup.
    org_logos.cache_put(store, "acme.com", "data:image/png;base64,AAAA", "test")
    assert org_logos.known_org_domain(store, "Acme kickoff") == "acme.com"


def test_the_task_list_handler_runs_off_the_event_loop():
    from neo.web.routes import api

    assert not inspect.iscoroutinefunction(api.api_tasks), (
        "api_tasks awaits nothing and does seconds of work: as async def it "
        "blocks the event loop for every other request"
    )


def test_concurrent_task_list_polls_share_one_computation(monkeypatch):
    """Four devices polling inside one window = one computation, not four
    threads of SQLite in parallel (the 07:53 promotion)."""
    from neo.web.routes import api

    api._TASKS_FLIGHT.clear()
    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        return b'{"tasks": []}'

    for _ in range(4):
        assert api._single_flight("owner@example.com|", compute) == b'{"tasks": []}'
    assert calls["n"] == 1
    # Another viewer (or the archived bin) is its own flight.
    api._single_flight("alex@example.com|", compute)
    api._single_flight("owner@example.com|archived", compute)
    assert calls["n"] == 3
    # Past the window the list is recomputed.
    monkeypatch.setattr(api, "_TASKS_SINGLE_FLIGHT_SECS", 0.0)
    api._single_flight("owner@example.com|", compute)
    assert calls["n"] == 4


def test_healthz_reports_open_fds_and_threads(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from neo.web import app as vulcan_app_mod

    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "health-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")

    client = TestClient(vulcan_app_mod.create_app(), base_url="https://testserver",
                    client=("127.0.0.1", 50000))  # ops probe = loopback
    j = client.get("/healthz").json()
    assert isinstance(j.get("fds_open"), int) and j["fds_open"] > 0
    assert isinstance(j.get("threads"), int) and j["threads"] >= 1


def test_a_task_write_shows_on_the_very_next_list(monkeypatch):
    """The single-flight window must not hide a write this process made."""
    from neo.web.routes import api

    api._TASKS_FLIGHT.clear()
    calls = {"n": 0}

    def compute():
        calls["n"] += 1
        return b'{"tasks": []}'

    api._single_flight("owner@example.com|", compute)
    api._single_flight("owner@example.com|", compute)
    assert calls["n"] == 1

    @api._busts_task_list
    def purge():
        return "ok"

    assert purge() == "ok"
    api._single_flight("owner@example.com|", compute)
    assert calls["n"] == 2

    import asyncio

    @api._busts_task_list
    async def archive():
        return "ok"

    assert asyncio.run(archive()) == "ok"
    api._single_flight("owner@example.com|", compute)
    assert calls["n"] == 3
    for name in ("api_purge_task", "api_archive_task", "api_restore_task", "api_create_task",
                 "api_tasks_lifecycle", "api_delete_task", "api_task_star", "api_task_title"):
        assert getattr(getattr(api, name), "__wrapped__", None) is not None, name
