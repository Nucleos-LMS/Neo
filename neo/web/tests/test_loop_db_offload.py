"""No SQLite on the event loop.

When the loop is blocked, the Home fan-out endpoints go slow TOGETHER, with
identical durations: one shared blocking point. It was synchronous state.db
work on the event loop thread, worst of all a "cheap self-heal" DELETE on
every /api/triage + /api/home/snapshot read. A DELETE needs the database's
single writer lock even when it matches nothing, so whenever any process was
writing, the loop sat in busy_timeout and every in-flight request finished at
the same moment.

The detector: every sqlite3 connection opened during a request gets a trace
callback; a statement whose callback finds a RUNNING EVENT LOOP on its thread
ran on the loop (threadpool workers have none). Each named route below must
execute zero statements that way. If one regresses, the failure names the
route and the innermost repo frames that did it.
"""
from __future__ import annotations

import asyncio
import collections
import os
import re
import sqlite3
import time
import traceback
from pathlib import Path

import pytest

from .test_api_chat import (  # noqa: F401  (fixtures)
    app,
    client,
    store,
    vulcan_env,
    _login,
)

REPO = str(Path(__file__).resolve().parents[3])
_orig_connect = sqlite3.connect
# The ONE accepted on-loop read: org_config's settings cache refill. It is a
# single SELECT over a mode=ro connection at most once per 5s (_CACHE_TTL),
# and a WAL reader never waits on a writer. Anything else is a regression.
ALLOWED = re.compile(r"neo/core/org_config\.py:\d+ (_connect|_load) ")


class _OnLoop:
    def __init__(self):
        self.hits: collections.Counter = collections.Counter()

    def _site(self) -> str:
        frames = [f"{fs.filename[len(REPO) + 1:]}:{fs.lineno} {fs.name}"
                  for fs in traceback.extract_stack()[:-2]
                  if fs.filename.startswith(REPO + os.sep + "neo")
                  and os.sep + "tests" + os.sep not in fs.filename]
        return " <- ".join(reversed(frames[-4:])) or "<no repo frame>"

    def trace(self, _stmt):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # a worker thread: fine
        site = self._site()
        if ALLOWED.match(site):
            return
        self.hits[site] += 1

    def connect(self, *a, **k):
        c = _orig_connect(*a, **k)
        try:
            c.set_trace_callback(self.trace)
        except Exception:  # noqa: BLE001
            pass
        return c

    def report(self) -> str:
        return "\n".join(f"{n:4d}  {s}" for s, n in self.hits.most_common(8))


@pytest.fixture
def on_loop(monkeypatch):
    d = _OnLoop()
    monkeypatch.setattr(sqlite3, "connect", d.connect)
    return d


def _seed_triage(store, *, expired: bool = False):
    base = store._base if hasattr(store, "_base") else store
    now = int(time.time()) - (40 * 86400 if expired else 0)
    return base.add_triage_item(
        owner_email="alex@example.com", priority="high", title="t",
        summary="s", source_kind="email",
        source_ref=f"ref-{expired}-{time.monotonic_ns()}", now=now)


JSON = {"accept": "application/json"}

# The Home fan-out and the sites the loop sampler / probe found on the loop.
ROUTES = [
    "/api/triage",
    "/api/home/snapshot",
    "/api/home/tiles",
    "/api/org/home-template",
    "/api/inbox",
    "/api/meetings",
    "/api/change-requests",
    "/api/neo/updates",
    "/api/neo/releases/key",
    "/api/vault",
    "/files",
    "/api/tasks/search?q=12",
]


@pytest.mark.parametrize("path", ROUTES)
def test_route_runs_no_sql_on_the_event_loop(client, app, store, on_loop, path):
    _login(client, app)
    _seed_triage(store)
    _seed_triage(store, expired=True)  # makes the sweep actually DELETE
    on_loop.hits.clear()
    client.get(path, headers=JSON)
    assert not on_loop.hits, f"{path} ran SQL on the event loop:\n{on_loop.report()}"


def _thread_name():
    try:
        asyncio.get_running_loop()
        return "loop"
    except RuntimeError:
        return "thread"


def test_desktop_register_heartbeat_runs_no_sql_on_the_loop(client, app, on_loop, monkeypatch):
    """Every desktop bridge heartbeats here (11s)."""
    _login(client, app)
    tok = client.post("/api/desktop/pair", json={"label": "Mac"}).json()
    on_loop.hits.clear()
    r = client.post("/api/desktop/register", json={
        "secret": tok["token"], "cdp_url": "https://t.example/cdp", "label": "Mac"})
    assert r.status_code == 200, r.text
    from neo.web.routes import browser_session
    real_auth, where = browser_session._auth_device, []

    def recording_auth(secret):  # devices-file read: not SQL, so record the thread
        where.append(_thread_name())
        return real_auth(secret)

    monkeypatch.setattr(browser_session, "_auth_device", recording_auth)
    r = client.post("/api/desktop/commands/poll", json={"secret": tok["token"], "wait": False})
    assert r.status_code == 200, r.text
    assert where == ["thread"], where
    assert not on_loop.hits, f"desktop heartbeat ran SQL on the loop:\n{on_loop.report()}"


def test_imessage_relay_polls_run_no_sql_on_the_loop(client, app, on_loop, monkeypatch):
    """The Mac relay polls /outbox; pending_outbound was a loop-sampler hot frame."""
    from neo.web.routes import browser_session
    from neo.web.routes import imessage
    # The relay only serves the iMessage owner's own device.
    monkeypatch.setattr(imessage, "_imessage_owner", lambda: "alex@example.com")
    monkeypatch.setattr(browser_session, "_auth_device",
                        lambda secret: {"device_id": "d1", "owner": "alex@example.com"})
    on_loop.hits.clear()
    r = client.post("/api/desktop/imessage/outbox", json={"secret": "s"})
    assert r.status_code == 200, r.text
    client.post("/api/desktop/imessage/inbound", json={"secret": "s", "messages": []})
    assert not on_loop.hits, f"imessage relay ran SQL on the loop:\n{on_loop.report()}"


def test_app_data_runs_auth_and_store_off_the_loop(client, app, on_loop, monkeypatch):
    """/t/{token}/_echo/data/* took ~21s: auth + data_get/put are SQLite."""
    from neo.web.routes import app_ui
    where = []

    def fake_authorized(request, token):
        where.append(_thread_name())
        return ("probe_app", "alex@example.com", {"slug": "probe_app"})

    monkeypatch.setattr(app_ui, "_authorized", fake_authorized)
    # Called directly: the route only matches on an app's own hostname, and
    # what is pinned here is the handler's threading, not host routing.
    from starlette.requests import Request

    def _req(method, body=b""):
        sent = []

        async def receive():
            if sent:
                return {"type": "http.disconnect"}
            sent.append(1)
            return {"type": "http.request", "body": body, "more_body": False}
        return Request({"type": "http", "method": method, "path": "/",
                        "headers": [(b"content-length", str(len(body)).encode())],
                        "query_string": b"", "app": app}, receive)

    on_loop.hits.clear()

    async def go():
        await app_ui.app_data("tok", "k", _req("PUT", b'{"a": 1}'))
        await app_ui.app_data("tok", "k", _req("GET"))
    asyncio.run(go())
    assert where and set(where) == {"thread"}, where
    assert not on_loop.hits, f"app data ran SQL on the loop:\n{on_loop.report()}"


def test_login_upsert_runs_off_the_loop(client, app, on_loop, monkeypatch):
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    _login(client, app)
    assert not on_loop.hits, f"sign-in ran SQL on the loop:\n{on_loop.report()}"


def test_turn_token_middleware_resolves_and_audits_off_the_loop(client, app, monkeypatch):
    """resolve() reads users and _audit() INSERTs: both must leave the loop.
    TestClient is not loopback, so the real resolve() would bail before the
    store — the stand-ins record which thread they were called on instead."""
    from neo.web import turn_auth

    seen = {}

    def _where():
        try:
            asyncio.get_running_loop()
            return "loop"
        except RuntimeError:
            return "thread"

    def fake_resolve(scope):
        seen["resolve"] = _where()
        return {"email": "alex@example.com", "role": "member",
                turn_auth.INJECTED_MARK: 1}

    def fake_audit(scope, user):
        seen["audit"] = _where()

    monkeypatch.setattr(turn_auth, "resolve", fake_resolve)
    monkeypatch.setattr(turn_auth, "_audit", fake_audit)
    client.get("/api/tasks", headers={**JSON, "X-Neo-Turn-Token": "t"})
    assert seen == {"resolve": "thread", "audit": "thread"}, seen


def test_no_token_header_never_calls_resolve(client, app, monkeypatch):
    """Every browser request skips the thread hop entirely."""
    from neo.web import turn_auth

    called = []
    monkeypatch.setattr(turn_auth, "resolve", lambda scope: called.append(1))
    client.get("/api/tasks", headers=JSON)
    assert called == []


# --- the triage sweep never asks for the writer lock for nothing --------------

def test_triage_sweep_does_not_wait_on_a_writer_when_nothing_expired(store):
    base = store._base if hasattr(store, "_base") else store
    _seed_triage(store)  # fresh: nothing to sweep
    holder = _orig_connect(str(base.db_path), timeout=0, isolation_level=None)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("BEGIN IMMEDIATE")  # another process is writing
    try:
        t = time.monotonic()
        n = base.sweep_expired_triage_items(int(time.time()))
        took = time.monotonic() - t
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert n == 0
    assert took < 1.0, f"sweep waited {took:.2f}s on the writer lock"


def test_triage_sweep_still_deletes_expired_rows(store):
    base = store._base if hasattr(store, "_base") else store
    _seed_triage(store, expired=True)
    keep = _seed_triage(store)
    assert base.sweep_expired_triage_items(int(time.time())) == 1
    assert base.get_triage_item(keep) is not None


# --- org_apps: schema bootstrap once per process per database file ------------

def _count_stmts(fn):
    n = [0]
    real = sqlite3.connect

    def counting(*a, **k):
        c = real(*a, **k)
        c.set_trace_callback(lambda s: n.__setitem__(0, n[0] + 1))
        return c

    sqlite3.connect = counting
    try:
        fn()
    finally:
        sqlite3.connect = real
    return n[0]


@pytest.fixture
def apps_db(tmp_path, monkeypatch):
    from neo.domain import org_apps
    db = tmp_path / "apps.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setattr(org_apps, "_db_path", lambda: db)
    monkeypatch.setattr(org_apps, "_schema_ready", set())
    return db


def test_org_apps_bootstraps_once_per_file(apps_db):
    from neo.domain import org_apps
    first = _count_stmts(lambda: org_apps._conn().close())
    again = _count_stmts(lambda: org_apps._conn().close())
    assert first > 3, "first connection must create/migrate the schema"
    assert again == 1, f"later connections must skip the bootstrap (ran {again} statements)"


def test_org_apps_rebootstraps_a_replaced_file(apps_db):
    from neo.domain import org_apps
    org_apps._conn().close()
    apps_db.unlink()
    for p in apps_db.parent.glob(apps_db.name + "-*"):
        p.unlink()
    c = org_apps._conn()
    try:  # a fresh file must get its tables, not a stale memo
        c.execute("SELECT slug FROM org_apps").fetchall()
    finally:
        c.close()


def test_org_apps_tolerates_another_process_adding_a_column_first(apps_db):
    """Two processes migrating at once: losing the ALTER race is not an error."""
    from neo.domain import org_apps
    c = _orig_connect(str(apps_db))
    c.execute("CREATE TABLE org_apps (slug TEXT PRIMARY KEY, org TEXT NOT NULL DEFAULT 'default',"
              " spec_json TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created_by TEXT,"
              " created_at INTEGER)")
    c.commit()
    c.close()
    org_apps._add_column(_orig_connect(str(apps_db)),
                         "ALTER TABLE org_apps ADD COLUMN owner_email TEXT")
    # the same ALTER again = the other process got there first
    org_apps._add_column(_orig_connect(str(apps_db)),
                         "ALTER TABLE org_apps ADD COLUMN owner_email TEXT")
    org_apps._conn().close()  # full bootstrap over a half-migrated table
    with pytest.raises(sqlite3.OperationalError):
        org_apps._add_column(_orig_connect(str(apps_db)), "ALTER TABLE nope ADD COLUMN x")
