"""The turn-store route's reminder commands + the CLI's server-side verify.

Two universally-taught member snippets broke under phase-3 isolation:

  1. ``tools/neo_turn_store.py`` verified the token LOCALLY, but
     scrub_turn_env strips VULCAN_SESSION_SECRET from member turns, so
     every member CLI call exited 2. Now the server is the verifier: when
     ECHO_TURN_STORE_URL is set, ``principal()`` asks the route's whoami.
  2. ``reminders.schedule(turn_store(), ...)`` needs four store methods
     (get_user_settings / create_reminder / list_reminders /
     cancel_reminder). They now ride the same loopback route, every one
     bound to the TOKEN's requester — a payload-named user_email is
     ignored, and a task_number the requester cannot see is a 403.

Paths are relative to __file__ — the promotion gate runs this suite in a
detached worktree, and a hardcoded install path would test the
DEPLOYED tree instead of the candidate.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.core import reminders  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402
from neo.web.routes import turn_store as R  # noqa: E402

ALEX = "alex@example.com"
HARP = "person13@example.com"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.delenv("ECHO_TURN_STORE_URL", raising=False)
    monkeypatch.delenv("ECHO_TURN_TOKEN_ENFORCE", raising=False)
    monkeypatch.setenv("ECHO_TURN_USERS", "0")


class _Req:
    def __init__(self, store, payload, token=None, host="127.0.0.1", headers=None):
        self.app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
        self.client = types.SimpleNamespace(host=host)
        self.headers = {**({tp.HEADER: token} if token else {}), **(headers or {})}
        self.url = types.SimpleNamespace(path="/internal/turn/store")
        self._payload = payload

    async def json(self):
        return self._payload


def _store():
    from neo.core.storage import Store
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    tn1, _ = st.get_or_create_task(thread_ts="web-a", session_uuid="u1", conversation_id=None,
                                   local_task_id="web-a", user_message="alex's quillfern plan", now=1000,
                                   task_kind="dm_claude", owner_email=ALEX)
    tn2, _ = st.get_or_create_task(thread_ts="web-b", session_uuid="u2", conversation_id=None,
                                   local_task_id="web-b", user_message="harp's quillfern notes", now=1001,
                                   task_kind="dm_claude", owner_email=HARP)
    st.add_invited_user(ALEX, role="super_admin"); st.set_user_role(ALEX, "super_admin")
    st.add_invited_user(HARP, role="member"); st.set_user_role(HARP, "member")
    return st, tn1, tn2


def _call(st, payload, token=None, **kw):
    resp = asyncio.run(R.turn_store_call(_Req(st, payload, token, **kw)))
    if isinstance(resp, dict):
        return 200, resp
    return resp.status_code, json.loads(resp.body)


# --- the requester binding: the token names the user, the payload never does --

def test_create_reminder_binds_to_the_tokens_requester_not_the_payload():
    st, tn1, tn2 = _store()
    code, out = _call(st, {"cmd": "create_reminder", "user_email": ALEX,
                           "created_by": ALEX, "text": "call the bike shop",
                           "next_at": 2000, "tz": "America/Los_Angeles",
                           "now": 1500}, tp.mint(tn2, HARP))
    assert code == 200, out
    row = st.get_reminder(int(out["result"]))
    assert row["user_email"] == HARP, "a payload-named user_email must be ignored"
    assert row["created_by"] == HARP


def test_create_reminder_refuses_a_task_the_requester_cannot_see():
    st, tn1, tn2 = _store()
    code, out = _call(st, {"cmd": "create_reminder", "text": "x", "next_at": 2000,
                           "tz": "UTC", "now": 1500, "task_number": tn1},
                      tp.mint(tn2, HARP))
    assert code == 403 and out["error"] == "task_not_visible"
    assert st.list_reminders(user_email=HARP) == []
    assert st.list_turn_audit(event="turn_store_task_not_visible")
    # her own task is fine
    code, out = _call(st, {"cmd": "create_reminder", "text": "x", "next_at": 2000,
                           "tz": "UTC", "now": 1500, "task_number": tn2},
                      tp.mint(tn2, HARP))
    assert code == 200
    assert st.get_reminder(int(out["result"]))["task_number"] == tn2


def test_list_and_cancel_see_only_the_requesters_own_rows():
    st, tn1, tn2 = _store()
    alexs = st.create_reminder(user_email=ALEX, text="alex's", next_at=2000,
                               tz="UTC", now=1500)
    devons = st.create_reminder(user_email=HARP, text="harp's", next_at=2000,
                               tz="UTC", now=1500)
    code, out = _call(st, {"cmd": "list_reminders", "user_email": ALEX,
                           "status": ["pending", "paused"]}, tp.mint(tn2, HARP))
    assert code == 200
    assert [r["id"] for r in out["result"]] == [devons], \
        "a payload-named user_email must not widen the list"
    # cancel: someone else's id is a no-op False, her own id works
    code, out = _call(st, {"cmd": "cancel_reminder", "reminder_id": alexs},
                      tp.mint(tn2, HARP))
    assert code == 200 and out["result"] is False
    assert st.get_reminder(alexs)["status"] == "pending"
    code, out = _call(st, {"cmd": "cancel_reminder", "reminder_id": devons},
                      tp.mint(tn2, HARP))
    assert code == 200 and out["result"] is True
    assert st.get_reminder(devons)["status"] == "canceled"


def test_user_settings_answers_for_the_token_requester():
    st, tn1, tn2 = _store()
    st.set_user_settings(HARP, {"timezone": "Pacific/Honolulu"}, now=1500)
    st.set_user_settings(ALEX, {"timezone": "America/New_York"}, now=1500)
    code, out = _call(st, {"cmd": "user_settings", "user_email": ALEX},
                      tp.mint(tn2, HARP))
    assert code == 200 and out["result"].get("timezone") == "Pacific/Honolulu"


# --- the taught snippet, verbatim, over the wire -------------------------------

class _Handler(BaseHTTPRequestHandler):
    store = None

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(n) or b"{}")
        req = _Req(self.store, payload, self.headers.get(tp.HEADER))
        resp = asyncio.run(R.turn_store_call(req))
        if isinstance(resp, dict):
            code, body = 200, json.dumps(resp, default=str).encode()
        else:
            code, body = resp.status_code, resp.body
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # quiet
        pass


def _serve(st):
    _Handler.store = st
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}/internal/turn/store"


def test_the_reminders_snippet_works_against_the_remote_store(monkeypatch):
    st, tn1, tn2 = _store()
    st.set_user_settings(HARP, {"timezone": "Pacific/Honolulu"}, now=1500)
    srv, url = _serve(st)
    try:
        monkeypatch.setenv("ECHO_TURN_STORE_URL", url)
        monkeypatch.setenv(tp.ENV, tp.mint(tn2, HARP))
        import importlib
        import neo_turn_store as ets
        importlib.reload(ets)
        s = ets.turn_store()
        out = reminders.schedule(
            s, user_email=ets.principal()["requester"],
            text="water the plants", when_local="2026-12-01T09:00:00",
            task_number=tn2, now=1500)
        assert out["tz"] == "Pacific/Honolulu", "zone comes from HER settings"
        row = st.get_reminder(int(out["id"]))
        assert row["user_email"] == HARP and row["task_number"] == tn2
        ups = reminders.upcoming(s, HARP)
        assert [u["id"] for u in ups] == [out["id"]]
        assert reminders.cancel(s, out["id"], user_email=HARP) is True
        assert st.get_reminder(out["id"])["status"] == "canceled"
    finally:
        srv.shutdown()


# --- the CLI under scrub_turn_env: no local secret, the server verifies --------

def _cli_env(url, token):
    env = {**os.environ, "NEO_TURN_TOKEN": token, "ECHO_TURN_STORE_URL": url,
           "ECHO_ALLOW_ANY_BRANCH": "1",
           # a database that does not exist: the file is never opened here
           "NEO_STATE_DB": "/nonexistent/turn-store.db"}
    # the exact member-turn condition: scrub_turn_env stripped the secret
    env.pop("VULCAN_SESSION_SECRET", None)
    return env


def test_the_cli_works_without_a_local_secret_because_the_server_verifies():
    st, tn1, tn2 = _store()
    srv, url = _serve(st)
    try:
        env = _cli_env(url, tp.mint(tn2, HARP))
        cli = [sys.executable, str(ROOT / "tools" / "neo_turn_store.py")]
        out = subprocess.run([*cli, "whoami"], capture_output=True, text=True,
                             env=env, timeout=60)
        assert out.returncode == 0, out.stderr
        who = json.loads(out.stdout)
        assert who["requester"] == HARP and who["task_number"] == tn2
        out = subprocess.run([*cli, "search", "quillfern"], capture_output=True,
                             text=True, env=env, timeout=60)
        assert out.returncode == 0, out.stderr
        nums = [json.loads(l)["task_number"] for l in out.stdout.splitlines() if l.strip()]
        assert nums == [tn2]
        assert not Path("/nonexistent/turn-store.db").exists()
    finally:
        srv.shutdown()


def test_the_cli_still_refuses_a_bad_or_missing_token_without_a_secret():
    st, tn1, tn2 = _store()
    srv, url = _serve(st)
    try:
        cli = [sys.executable, str(ROOT / "tools" / "neo_turn_store.py")]
        env = _cli_env(url, "v1.not.atoken")
        out = subprocess.run([*cli, "whoami"], capture_output=True, text=True,
                             env=env, timeout=60)
        assert out.returncode == 2 and "REFUSED" in out.stderr
        env = _cli_env(url, "")
        env.pop("NEO_TURN_TOKEN", None)
        out = subprocess.run([*cli, "search", "x"], capture_output=True, text=True,
                             env=env, timeout=60)
        assert out.returncode == 2 and "REFUSED" in out.stderr
    finally:
        srv.shutdown()
