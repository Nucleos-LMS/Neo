"""``POST /internal/turn/store``: the loopback store a turn reads from once it
cannot open ``state.db`` (tenant boundary phase 3).

The token is the identity. A turn minted for Harp reads Harp's tasks and
nothing else; a super admin's token reads the super admin's — the same one
scope, no ``all_owners``. No token is a refusal even
when the broker's enforcement is relaxed. And ``tools/neo_turn_store.py``
uses this transport whenever ECHO_TURN_STORE_URL is set, so the CLI a turn
runs is the thing under test too.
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
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.core import turn_principal as tp  # noqa: E402
from neo.web.routes import turn_store as R  # noqa: E402

ALEX = "alex@example.com"
HARP = "person13@example.com"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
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


def test_the_token_is_the_scope_and_a_super_admin_gets_the_same_one_scope():
    st, tn1, tn2 = _store()
    code, out = _call(st, {"cmd": "search", "topic": "quillfern"}, tp.mint(tn2, HARP))
    assert code == 200 and [r["task_number"] for r in out["result"]] == [tn2]
    code, out = _call(st, {"cmd": "task", "task_number": tn1}, tp.mint(tn2, HARP))
    assert code == 200 and out["result"] is None
    code, out = _call(st, {"cmd": "messages", "task_number": tn1}, tp.mint(tn2, HARP))
    assert code == 200 and out["result"] is None
    code, out = _call(st, {"cmd": "search", "topic": "quillfern"}, tp.mint(tn1, ALEX))
    assert code == 200 and [r["task_number"] for r in out["result"]] == [tn1]
    code, out = _call(st, {"cmd": "whoami"}, tp.mint(tn2, HARP))
    assert code == 200 and out["result"]["requester"] == HARP and out["result"]["task_number"] == tn2


def test_all_owners_is_refused_for_everyone_and_audited():
    st, tn1, tn2 = _store()
    code, out = _call(st, {"cmd": "search", "topic": "quillfern", "all_owners": True}, tp.mint(tn1, ALEX))
    assert code == 403 and out["error"] == "all_owners_not_available"
    assert st.list_turn_audit(event="all_owners_refused")[0]["requester"] == ALEX


def test_no_token_is_refused_even_with_enforcement_relaxed(monkeypatch):
    st, tn1, tn2 = _store()
    code, out = _call(st, {"cmd": "search", "topic": "quillfern"})
    assert code == 403 and out["error"] == "turn_token_required"
    monkeypatch.setenv("ECHO_TURN_TOKEN_ENFORCE", "0")
    code, out = _call(st, {"cmd": "search", "topic": "quillfern"})
    assert code == 403 and out["error"] == "turn_token_required"
    assert st.list_turn_audit(event="turn_store_no_principal")
    code, out = _call(st, {"cmd": "search", "topic": "quillfern"}, "v1.not.atoken")
    assert code == 403 and out["error"] == "turn_token_invalid"


def test_not_loopback_and_bad_commands_are_refused():
    st, tn1, tn2 = _store()
    code, out = _call(st, {"cmd": "search", "topic": "x"}, tp.mint(tn2, HARP), host="10.0.0.9")
    assert code == 403 and out["error"] == "loopback_only"
    code, out = _call(st, {"cmd": "search", "topic": "x"}, tp.mint(tn2, HARP),
                      headers={"x-forwarded-for": "1.2.3.4"})
    assert code == 403
    code, out = _call(st, {"cmd": "drop"}, tp.mint(tn2, HARP))
    assert code == 400 and out["error"] == "unknown_cmd"
    code, out = _call(st, {"cmd": "task", "task_number": "abc"}, tp.mint(tn2, HARP))
    assert code == 400 and out["error"] == "bad_args"


# --- the CLI uses this transport when told to ---------------------------------

class _Handler(BaseHTTPRequestHandler):
    store = None
    seen: list = []

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(n) or b"{}")
        req = _Req(self.store, payload, self.headers.get(tp.HEADER))
        self.seen.append((payload, self.headers.get(tp.HEADER)))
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


def test_the_cli_reads_over_loopback_and_never_opens_the_database_file():
    st, tn1, tn2 = _store()
    _Handler.store, _Handler.seen = st, []
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/internal/turn/store"
        env = {**os.environ, "NEO_TURN_TOKEN": tp.mint(tn2, HARP), "ECHO_TURN_STORE_URL": url,
               "VULCAN_SESSION_SECRET": "test-secret-not-prod", "ECHO_ALLOW_ANY_BRANCH": "1",
               # Pointing the CLI at a database that DOES NOT EXIST proves the
               # file is never opened on this path.
               "NEO_STATE_DB": "/nonexistent/turn-store.db"}
        cli = [sys.executable, str(ROOT / "tools" / "neo_turn_store.py")]
        out = subprocess.run([*cli, "search", "quillfern"], capture_output=True, text=True, env=env, timeout=60)
        assert out.returncode == 0, out.stderr
        assert [json.loads(l)["task_number"] for l in out.stdout.splitlines() if l.strip()] == [tn2]
        out = subprocess.run([*cli, "task", str(tn1)], capture_output=True, text=True, env=env, timeout=60)
        assert out.returncode == 0 and out.stdout.strip() == "null"
        out = subprocess.run([*cli, "messages", str(tn2)], capture_output=True, text=True, env=env, timeout=60)
        assert out.returncode == 0, out.stderr
        assert _Handler.seen and all(tok == env["NEO_TURN_TOKEN"] for _, tok in _Handler.seen)
        assert not Path("/nonexistent/turn-store.db").exists()
    finally:
        srv.shutdown()


def test_the_route_is_registered_in_the_app():
    src = (ROOT / "neo" / "web" / "app.py").read_text()
    assert "register_turn_store_router" in src
