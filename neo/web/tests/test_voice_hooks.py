"""Voice-loop events -> the person's subscribed apps.

Pinned:
1. Subscription is generic: an app action with ``on: [event]`` from a closed
   set, plus the ``voice_events`` permission declared AND granted. Unknown
   events, executor actions with ``on`` and ungranted apps never run.
2. Per-user: only apps the viewer can see, only their OWN connection.
3. The request never waits on app code (202 first), a failing or slow app
   never blocks another, and bursts coalesce latest-wins per app.
4. Off by default (``voice_media_hooks``), enforced server-side too.
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import sys
from neo.web.tests._modswap import modswap as _modswap  # noqa: E402
import threading
import time
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

OWNER = "blair@example.com"
OTHER = "casey@example.com"
SLUG = "acme_tunes"
CONN = "acme_tunes"

HOOK_ACTIONS = {
    "duck": {"label": "Duck", "connection": CONN, "entry": "duck",
             "on": ["speak_start", "user_speech_start"]},
    "unduck": {"label": "Unduck", "connection": CONN, "entry": "unduck",
               "on": ["speak_end"]},
    "play": {"label": "Play", "connection": CONN, "entry": "play"},
}


def _spec(slug=SLUG, actions=None, permissions=("voice_events",)):
    return {"slug": slug, "display_name": slug.title(), "kind": "api_key",
            "identity_mode": "personal", "category": "Media",
            "app_actions": actions if actions is not None else HOOK_ACTIONS,
            "permissions": list(permissions)}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "vh.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("NEO_APP_HIDDEN_MEMO_SECS", "0")
    monkeypatch.setenv("ECHO_APP_HIDDEN_MEMO_SECS", "0")
    (tmp_path / "creds").mkdir()
    # Canonical names, never the bare shims: earlier tests in the full suite
    # (test_swarm_lanes) drop every neo.* entry from sys.modules, leaving the
    # bare ``org_apps`` / ``connections`` names bound to orphaned objects —
    # reloading that raises "module neo.domain.org_apps not in sys.modules"
    # (gate + CI), and voice_hooks would read a different module
    # than the one this fixture seeds. import_module re-imports a dropped
    # entry; the bare names are then pinned to the SAME objects voice_hooks
    # and app_actions.is_connected (``import connections``) resolve.
    org_apps = importlib.import_module("neo.domain.org_apps")
    importlib.reload(org_apps)
    _modswap(monkeypatch, "org_apps", org_apps)
    connections = importlib.import_module("neo.core.connections")
    _modswap(monkeypatch, "connections", connections)
    connections._hidden_memo.clear()
    voice_hooks = importlib.import_module("neo.domain.voice_hooks")
    voice_hooks._reset()
    db = sqlite3.connect(org_apps._db_path())
    db.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)")
    for e in (OWNER, OTHER):
        db.execute("INSERT OR REPLACE INTO users (id, email, role, is_primary,"
                   " created_at) VALUES (?, ?, 'member', 0, ?)",
                   (uuid.uuid4().hex, e, int(time.time())))
    db.commit()
    db.close()

    def add(spec, *, grant=True, visibility="private", owner=OWNER):
        org_apps.add_app(spec, created_by=owner, visibility=visibility)
        if grant:
            for p in spec.get("permissions") or []:
                org_apps.grant_permission(spec["slug"], p, actor=owner)

    def connect(viewer, slug=CONN):
        p = connections.token_path(viewer, slug)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"api_key": "k"}))
        connections._hidden_memo.clear()
        return p

    yield type("Env", (), {"apps": org_apps, "vh": voice_hooks,
                           "add": staticmethod(add), "connect": staticmethod(connect)})
    voice_hooks._reset()


class Recorder:
    def __init__(self, delay=0.0, fail_slug=None):
        self.calls: list[tuple[str, str, str]] = []
        self.delay = delay
        self.fail_slug = fail_slug
        self.done = threading.Event()

    def __call__(self, viewer, slug, action):
        if self.delay:
            time.sleep(self.delay)
        self.calls.append((viewer, slug, action))
        if slug == self.fail_slug:
            raise RuntimeError("app blew up")


def _wait(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


# --- validation ----------------------------------------------------------------

def test_on_is_validated_against_the_closed_set():
    from neo.domain import app_actions
    assert app_actions.validate_actions(HOOK_ACTIONS) == []
    bad = {"x1": {"connection": CONN, "entry": "x", "on": ["song_change"]}}
    assert any("unknown voice event" in e for e in app_actions.validate_actions(bad))
    assert app_actions.validate_actions(
        {"x1": {"connection": CONN, "entry": "x", "on": []}})
    assert app_actions.validate_actions(
        {"x1": {"connection": CONN, "entry": "x", "on": "speak_end"}})
    assert app_actions.validate_actions(
        {"x1": {"connection": CONN, "entry": "x", "on": ["speak_end", "speak_end"]}})
    ex = {"x1": {"connection": CONN, "executor": "google_admin",
                 "op": "orgunits.list", "on": ["speak_start"]}}
    assert any("script 'entry'" in e for e in app_actions.validate_actions(ex))


def test_permission_is_in_the_vocabulary_and_setting_defaults_off():
    from neo.core import storage
    from neo.domain import org_apps
    assert "voice_events" in org_apps.PERMISSIONS
    assert storage.DEFAULT_USER_SETTINGS["voice_media_hooks"] is False
    assert "voice_media_hooks" in storage._BOOL_SETTING_KEYS


# --- who gets run ----------------------------------------------------------------

def test_subscribers_need_grant_connection_and_matching_event(env):
    env.add(_spec())
    assert env.vh.subscribers(OWNER, "speak_start") == []        # not connected
    env.connect(OWNER)
    assert env.vh.subscribers(OWNER, "speak_start") == [(SLUG, "duck")]
    assert env.vh.subscribers(OWNER, "user_speech_start") == [(SLUG, "duck")]
    assert env.vh.subscribers(OWNER, "speak_end") == [(SLUG, "unduck")]
    assert env.vh.subscribers(OWNER, "bogus") == []


def test_declared_but_ungranted_permission_never_runs(env):
    env.add(_spec(), grant=False)
    env.connect(OWNER)
    assert env.vh.subscribers(OWNER, "speak_start") == []


def test_undeclared_permission_never_runs(env):
    env.add(_spec(permissions=()))
    env.connect(OWNER)
    assert env.vh.subscribers(OWNER, "speak_start") == []


def test_only_the_viewers_own_apps_and_connection(env):
    env.add(_spec())                       # private to OWNER
    env.connect(OWNER)
    env.connect(OTHER)                     # OTHER has a token but can't see it
    assert env.vh.subscribers(OTHER, "speak_start") == []
    # shared to the org: OTHER's events run OTHER's own connection only
    env.add(_spec(slug="org_tunes", actions={
        "duck": {"connection": "org_tunes", "entry": "duck", "on": ["speak_start"]}}),
        visibility="org")
    assert env.vh.subscribers(OTHER, "speak_start") == []        # not connected
    env.connect(OTHER, "org_tunes")
    assert env.vh.subscribers(OTHER, "speak_start") == [("org_tunes", "duck")]


def test_visibility_is_rechecked_even_if_the_list_were_wide(env, monkeypatch):
    """subscribers() asks can_view itself, not only the list's filter."""
    env.add(_spec())                       # private to OWNER
    env.connect(OTHER)
    everything = env.apps.list_specs(viewer=None)
    monkeypatch.setattr(env.apps, "list_specs", lambda **kw: everything)
    assert env.vh.subscribers(OTHER, "speak_start") == []
    env.connect(OWNER)
    assert env.vh.subscribers(OWNER, "speak_start") == [(SLUG, "duck")]


# --- dispatch ----------------------------------------------------------------------

def test_dispatch_returns_before_app_code_runs(env):
    """Causal, not a stopwatch: the app's code BLOCKS until the test releases
    it, and dispatch must still return. A dispatch that waited on app code
    would never come back. (A ``< 0.15s`` wall-clock budget used to stand in
    for this and failed on a loaded CI runner at 0.167s.)"""
    env.add(_spec())
    env.connect(OWNER)
    release = threading.Event()
    entered = threading.Event()
    rec = Recorder()

    def blocking_app(viewer, slug, action):
        entered.set()
        release.wait(10)
        rec(viewer, slug, action)

    out: list = []
    t = threading.Thread(
        target=lambda: out.append(env.vh.dispatch(OWNER, "speak_start", run=blocking_app)),
        daemon=True)
    try:
        t.start()
        t.join(5)
        assert not t.is_alive(), "dispatch waited on the app's code"
        assert out == [[SLUG]]
        assert rec.calls == []                 # app code had not finished
    finally:
        release.set()
    assert entered.wait(5)                     # ... and it did run, on the worker
    assert _wait(lambda: rec.calls == [(OWNER, SLUG, "duck")])


def test_burst_coalesces_latest_wins(env):
    env.add(_spec())
    env.connect(OWNER)
    rec = Recorder(delay=0.2)
    env.vh.dispatch(OWNER, "speak_start", run=rec)     # runs
    time.sleep(0.05)
    env.vh.dispatch(OWNER, "speak_end", run=rec)       # pending ...
    env.vh.dispatch(OWNER, "speak_start", run=rec)     # ... replaced
    env.vh.dispatch(OWNER, "speak_end", run=rec)       # ... replaced: latest
    assert _wait(lambda: len(rec.calls) == 2)
    time.sleep(0.3)
    assert [c[2] for c in rec.calls] == ["duck", "unduck"]
    # and the stale one never runs: end -> start leaves only the start
    rec2 = Recorder(delay=0.2)
    env.vh._reset()
    env.vh.dispatch(OWNER, "speak_start", run=rec2)
    time.sleep(0.05)
    env.vh.dispatch(OWNER, "speak_end", run=rec2)
    env.vh.dispatch(OWNER, "speak_start", run=rec2)
    assert _wait(lambda: len(rec2.calls) == 2)
    time.sleep(0.3)
    assert [c[2] for c in rec2.calls] == ["duck", "duck"]


def test_one_failing_app_does_not_block_another(env):
    env.add(_spec())
    env.add(_spec(slug="b_tunes", actions={
        "duck": {"connection": "b_tunes", "entry": "duck", "on": ["speak_start"]}}))
    env.connect(OWNER)
    env.connect(OWNER, "b_tunes")
    rec = Recorder(fail_slug="acme_tunes")
    assert sorted(env.vh.dispatch(OWNER, "speak_start", run=rec)) == ["acme_tunes", "b_tunes"]
    assert _wait(lambda: len(rec.calls) == 2)
    # the failed app's worker is still alive for the next event
    env.vh.dispatch(OWNER, "speak_end", run=rec)
    assert _wait(lambda: (OWNER, SLUG, "unduck") in rec.calls)


def test_default_runner_goes_through_perform_with_capped_timeout(env, monkeypatch):
    from neo.domain import app_runner
    env.add(_spec(actions={"duck": {"connection": CONN, "entry": "duck",
                                    "on": ["speak_start"], "timeout_s": 120}}))
    env.connect(OWNER)
    seen = []

    class R:
        ok, status, error, result, cards, log = True, "ok", None, {"ducked": True}, [], []

    def fake_run(slug, **kw):
        seen.append((slug, kw))
        return R()
    monkeypatch.setattr(app_runner, "run", fake_run)
    out = env.vh._perform(OWNER, SLUG, "duck")
    assert out.get("ok") is True
    slug, kw = seen[0]
    assert slug == SLUG and kw["requester"] == OWNER and kw["entry"] == "duck"
    assert kw["credential_slug"] == CONN
    assert kw["timeout_s"] <= env.vh.MAX_RUN_S
    assert kw["params"]["_voice_event"] is True and kw["params"]["_dry_run"] is False


# --- the route -----------------------------------------------------------------------

class FakeStore:
    def __init__(self, on):
        self.on = on

    def get_user(self, email):  # the router checks the requester is a user (4158 r3)
        return {"email": email}

    def seat_status(self, email):  # router seat lookup (4158 r3)
        return {"connected": False, "exhausted_until": 0}

    def get_user_settings(self, email):
        return {"voice_media_hooks": self.on}


@pytest.fixture
def client(env, monkeypatch):
    from starlette.testclient import TestClient
    from neo.web.app import create_app
    import neo.web.routes.voice_events as ve
    monkeypatch.setattr(ve, "_user_from_session",
                        lambda req: {"email": req.headers.get("x-test-user", "")} or None)
    c = TestClient(create_app())
    fired = []
    monkeypatch.setattr(ve.voice_hooks, "dispatch",
                        lambda email, ev: fired.append((email, ev)) or [SLUG])
    c.fired = fired
    return c


def test_route_is_off_by_default_and_on_when_set(client):
    client.app.state.store = FakeStore(False)
    r = client.post("/api/voice/events", json={"event": "speak_start"},
                    headers={"x-test-user": OWNER})
    assert r.status_code == 409 and r.json()["error"] == "disabled"
    assert client.fired == []
    client.app.state.store = FakeStore(True)
    r = client.post("/api/voice/events", json={"event": "speak_start"},
                    headers={"x-test-user": OWNER.upper()})
    assert r.status_code == 202 and r.json()["queued"] == [SLUG]
    assert client.fired == [(OWNER, "speak_start")]


def test_route_refuses_unknown_events_and_anonymous(client):
    client.app.state.store = FakeStore(True)
    r = client.post("/api/voice/events", json={"event": "rm -rf"},
                    headers={"x-test-user": OWNER})
    assert r.status_code == 400
    r = client.post("/api/voice/events", json={"event": "speak_start"})
    assert r.status_code == 401
    assert client.fired == []


def test_route_never_5xxs_on_a_dispatch_failure(client, monkeypatch):
    import neo.web.routes.voice_events as ve
    client.app.state.store = FakeStore(True)

    def boom(email, ev):
        raise RuntimeError("db gone")
    monkeypatch.setattr(ve.voice_hooks, "dispatch", boom)
    r = client.post("/api/voice/events", json={"event": "speak_end"},
                    headers={"x-test-user": OWNER})
    assert r.status_code == 202 and r.json()["queued"] == []
