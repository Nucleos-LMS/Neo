"""Tests for the session-worker daemon (``neo.web.session_worker``) and its
sync client shim (``neo.web.neo_session_client``).

The daemon runs REAL — asyncio unix-socket server on a background thread —
but the SessionManager is faked (no SDK clients, no subprocess spawns), the
store is a dict, and the legacy-fallback spawn is recorded instead of
executed. The client shim is exercised over the real socket.
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo.web.neo_session as es
import neo.web.neo_session_client as client
import neo.web.session_worker as sw


# --------------------------------------------------------------------------- #
# Fakes                                                                        #
# --------------------------------------------------------------------------- #

class FakeStore:
    def __init__(self, tasks: dict | None = None):
        self.tasks = dict(tasks or {})
        self.messages: list[dict] = []
        self.task_updates: list[tuple] = []

    def get_task(self, n):
        return self.tasks.get(n)

    def append_vulcan_message(self, **kw) -> int:
        self.messages.append(dict(kw))
        return len(self.messages)

    def update_vulcan_message_body(self, msg_id, body):
        self.messages[msg_id - 1]["body"] = body

    def update_task(self, task_number, **kw):
        self.task_updates.append((task_number, kw))


class FakeManager:
    """Stands in for neo_session.SessionManager: records submits, exposes a
    sessions dict for status/heartbeat, optionally raises."""

    def __init__(self):
        self.sessions: dict[int, SimpleNamespace] = {}
        self.calls: list[dict] = []
        self.steers: list[dict] = []
        self.steer = False          # True = pretend a turn is running and take the message
        self.raise_unavailable = False
        self.closed = False

    async def try_steer(self, task, prompt, *, requester_email=None):
        if self.steer:
            self.steers.append({"task_number": task["task_number"], "prompt": prompt,
                                "requester_email": requester_email})
            return True
        return False

    async def submit_turn(self, store, task, prompt, system_prompt, **kw):
        if self.raise_unavailable:
            raise es.SessionUnavailable("no slots")
        self.calls.append({
            "task_number": task["task_number"], "prompt": prompt,
            "system_prompt": system_prompt, **kw,
        })

    async def close_all(self, *, reason=""):
        self.closed = True


def _fake_session(workspace: Path, state: str = "streaming") -> SimpleNamespace:
    return SimpleNamespace(state=state, workspace=workspace)


# --------------------------------------------------------------------------- #
# Fixture: real daemon on a background-thread event loop                       #
# --------------------------------------------------------------------------- #

@pytest.fixture()
def daemon(tmp_path, monkeypatch):
    sock = str(tmp_path / "esw.sock")
    monkeypatch.setenv("ECHO_SESSIONS_SOCK", sock)
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    client._reset_available_cache()

    store = FakeStore({42: {"task_number": 42, "thread_ts": None}})
    manager = FakeManager()
    worker = sw.SessionWorker(store=store, manager=manager, sock_path=sock)
    # Prompt building imports the full routes module + hits the store with the
    # real thread-context builder — not this test's subject. Stub it.
    monkeypatch.setattr(
        worker, "_build_turn",
        lambda task, prompt: {
            "system_prompt": "SYS", "context_prompt": "CTX:" + prompt,
            "deliver": lambda text: None,
        },
    )
    spawned: list[tuple] = []
    monkeypatch.setattr(
        worker, "_spawn_legacy", lambda tn, prompt: spawned.append((tn, prompt))
    )

    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(worker.start())
        ready.set()
        loop.run_forever()

    t = threading.Thread(target=_run, daemon=True, name="daemon-loop")
    t.start()
    assert ready.wait(5), "daemon failed to start"
    try:
        yield SimpleNamespace(
            worker=worker, manager=manager, store=store, sock=sock,
            spawned=spawned, loop=loop,
        )
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(3)
        loop.close()


def _wait_for(cond, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


def _raw_request(sock_path: str, line: bytes) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(3)
        s.connect(sock_path)
        s.sendall(line)
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.decode("utf-8"))


# --------------------------------------------------------------------------- #
# Protocol round-trips                                                         #
# --------------------------------------------------------------------------- #

def test_ping_and_available(daemon, monkeypatch):
    # available() hard-refuses under pytest (prod-socket leak guard) — lift
    # the sentinel for this one test so the real flag+ping logic runs.
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert client.available() is True
    # Flag off → unavailable regardless of the (cached) live ping.
    monkeypatch.setenv("ECHO_SESSION_WORKER", "0")
    assert client.available() is False


def test_turn_roundtrip_dispatches_to_manager(daemon):
    assert client.submit(42, "hello session") is True
    assert _wait_for(lambda: daemon.manager.calls)
    call = daemon.manager.calls[0]
    assert call["task_number"] == 42
    assert call["prompt"] == "hello session"
    assert call["system_prompt"] == "SYS"
    assert call["context_prompt"] == "CTX:hello session"
    assert callable(call["on_turn_complete"])
    assert daemon.spawned == []  # no fallback on the happy path


def test_a_followup_while_streaming_steers_and_skips_the_build(daemon, monkeypatch):
    """Three messages in 27 s each interrupted the turn before it. A
    message that arrives while the task's turn is streaming is handed to the
    running turn — no context build, no second submit, no legacy fallback."""
    daemon.manager.steer = True
    built: list[str] = []
    monkeypatch.setattr(
        daemon.worker, "_build_turn",
        lambda task, prompt: built.append(prompt) or {
            "system_prompt": "SYS", "context_prompt": "CTX", "deliver": lambda t: None},
    )
    assert client.submit(42, "with the PNGs attached") is True
    assert _wait_for(lambda: daemon.manager.steers)
    assert daemon.manager.steers[0]["prompt"] == "with the PNGs attached"
    time.sleep(0.1)
    assert built == [], "a steer must not rebuild the 146KB context"
    assert daemon.manager.calls == [], "no second turn is submitted"
    assert daemon.spawned == []


def test_turn_unknown_task_is_rejected_synchronously(daemon):
    assert client.submit(999, "hi") is False
    time.sleep(0.1)
    assert daemon.manager.calls == []
    assert daemon.spawned == []


def test_turn_requires_prompt(daemon):
    resp = _raw_request(daemon.sock, b'{"op": "turn", "task_number": 42}\n')
    assert resp["ok"] is False


def test_session_unavailable_falls_back_to_legacy_spawn(daemon):
    daemon.manager.raise_unavailable = True
    # Still accepted — recovery is the daemon's job once it says yes.
    assert client.submit(42, "do the thing") is True
    assert _wait_for(lambda: daemon.spawned)
    assert daemon.spawned == [(42, "do the thing")]


def test_status_op(daemon, tmp_path):
    daemon.manager.sessions[42] = _fake_session(tmp_path / "ws-42", "streaming")
    assert client.status(42) == "streaming"
    daemon.manager.sessions[42].state = "idle"
    assert client.status(42) == "idle"
    assert client.status(7) == "none"


def test_bad_json_and_unknown_op(daemon):
    assert _raw_request(daemon.sock, b"not json at all\n")["ok"] is False
    resp = _raw_request(daemon.sock, b'{"op": "explode"}\n')
    assert resp["ok"] is False and "unknown op" in resp["error"]


# --------------------------------------------------------------------------- #
# Client shim failure modes                                                    #
# --------------------------------------------------------------------------- #

def test_client_no_daemon_returns_false(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_SESSIONS_SOCK", str(tmp_path / "nobody-home.sock"))
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    client._reset_available_cache()
    assert client.submit(1, "hi") is False
    assert client.status(1) is None
    assert client.available() is False


def test_client_timeout_returns_false(tmp_path, monkeypatch):
    """A daemon that accepts but never replies must not hang the composer:
    the shim gives up at its 2s timeout and returns False."""
    sock_path = str(tmp_path / "wedged.sock")
    monkeypatch.setenv("ECHO_SESSIONS_SOCK", sock_path)
    monkeypatch.setattr(client, "TIMEOUT_SECS", 0.3)  # keep the test quick

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen(1)
    stop = threading.Event()

    def _wedged():
        try:
            conn, _ = srv.accept()
            stop.wait(2)  # read nothing, reply nothing
            conn.close()
        except OSError:
            pass

    t = threading.Thread(target=_wedged, daemon=True)
    t.start()
    try:
        start = time.monotonic()
        assert client.submit(1, "hi") is False
        assert time.monotonic() - start < 1.5
    finally:
        stop.set()
        srv.close()
        t.join(3)


# --------------------------------------------------------------------------- #
# Heartbeat file lifecycle                                                     #
# --------------------------------------------------------------------------- #

def test_heartbeat_stamp_lifecycle(tmp_path):
    manager = FakeManager()
    worker = sw.SessionWorker(
        store=FakeStore(), manager=manager, sock_path=str(tmp_path / "x.sock")
    )
    ws = tmp_path / "ws-9"
    manager.sessions[9] = _fake_session(ws, "streaming")

    worker.sweep_heartbeats()
    stamp = ws / sw.HEARTBEAT_NAME
    assert stamp.exists()

    # Re-sweep while still streaming: mtime advances (liveness signal).
    m1 = stamp.stat().st_mtime_ns
    time.sleep(0.02)
    worker.sweep_heartbeats()
    assert stamp.stat().st_mtime_ns >= m1

    # Stream goes idle → the stamp is removed on the next sweep.
    manager.sessions[9].state = "idle"
    worker.sweep_heartbeats()
    assert not stamp.exists()

    # Session vanishing entirely (reaped) also clears a lingering stamp.
    manager.sessions[9].state = "streaming"
    worker.sweep_heartbeats()
    assert stamp.exists()
    del manager.sessions[9]
    worker.sweep_heartbeats()
    assert not stamp.exists()


def test_deliver_callback_unstamps_and_uses_routes_deliverer(tmp_path, monkeypatch):
    store = FakeStore()
    worker = sw.SessionWorker(
        store=store, manager=FakeManager(), sock_path=str(tmp_path / "x.sock")
    )
    ws = tmp_path / "ws-5"
    ws.mkdir()
    hb = ws / sw.HEARTBEAT_NAME
    hb.touch()

    delivered: list[dict] = []

    def fake_deliver_echo_reply(store_, task_, final_text, *, status_refs,
                                partials_posted=0,
                                group_kinds, turn_started_at):
        delivered.append({
            "text": final_text, "status_refs": status_refs,
            "group_kinds": group_kinds, "turn_started_at": turn_started_at,
        })

    # The parallel refactor lands _deliver_neo_reply on routes.tasks;
    # raising=False keeps this test valid before AND after it exists.
    import neo.web.routes.tasks as tasks_mod
    monkeypatch.setattr(
        tasks_mod, "_deliver_neo_reply", fake_deliver_echo_reply, raising=False
    )

    cb = worker._make_deliver(
        {"task_number": 5}, status_refs={"teams": {"activity_id": "a1"}},
        group_kinds={"teams"}, turn_started_at=1234, hb_path=hb,
    )
    cb("the final answer")

    assert not hb.exists()  # stamp cleared before delivery
    assert delivered == [{
        "text": "the final answer",
        "status_refs": {"teams": {"activity_id": "a1"}},
        "group_kinds": {"teams"},
        "turn_started_at": 1234,
    }]
    # Full post-processing owned the reply — no minimal-delivery double write.
    assert store.messages == []


def test_stray_deliverer_parses_cards_but_leaves_status_alone(tmp_path, monkeypatch):
    """The stray (unowned-turn) deliverer runs the SAME
    _deliver_neo_reply — otherwise a card marker posts as raw JSON. What it
    must NOT do: flip the task done, or re-post attachments the dispatched
    turn already shared (its snapshot predates that turn)."""
    store = FakeStore({7: {"task_number": 7, "status": "done"}})
    worker = sw.SessionWorker(
        store=store, manager=FakeManager(), sock_path=str(tmp_path / "x.sock")
    )
    hb = tmp_path / sw.HEARTBEAT_NAME

    seen: list[str] = []

    def fake_deliver_echo_reply(store_, task_, final_text, **kw):
        seen.append(final_text)
        return True

    import neo.web.routes.tasks as tasks_mod
    monkeypatch.setattr(
        tasks_mod, "_deliver_neo_reply", fake_deliver_echo_reply, raising=False
    )
    posted: list[tuple] = []
    monkeypatch.setattr(
        worker, "_post_unshared_attachments",
        lambda *a, **kw: posted.append(a), raising=False,
    )

    cb = worker._make_deliver(
        {"task_number": 7}, status_refs={}, group_kinds=set(),
        turn_started_at=1, hb_path=hb, attach_snapshot={},
        flip_status=False, attachment_backstop=False,
    )
    cb('[DRAFT_CARD: {"type":"selfmod","draft_id":"selfmod--x"}]')

    assert seen == ['[DRAFT_CARD: {"type":"selfmod","draft_id":"selfmod--x"}]']
    assert store.messages == []          # no raw double-write
    assert store.task_updates == []      # status untouched
    assert posted == []                  # no attachment re-post


def test_stray_deliverer_restores_a_status_the_reply_path_changed(tmp_path, monkeypatch):
    """_deliver_neo_reply flips to 'pending' itself when it judges the text
    unusable. On a stray turn that would re-arm the reaper against a task
    nobody is waiting on, so the post-only deliverer puts the status back."""
    store = FakeStore({8: {"task_number": 8, "status": "done"}})
    worker = sw.SessionWorker(
        store=store, manager=FakeManager(), sock_path=str(tmp_path / "x.sock")
    )

    def fake_deliver_echo_reply(store_, task_, final_text, **kw):
        store_.tasks[8]["status"] = "pending"
        store_.update_task(8, status="pending")
        return False

    import neo.web.routes.tasks as tasks_mod
    monkeypatch.setattr(
        tasks_mod, "_deliver_neo_reply", fake_deliver_echo_reply, raising=False
    )
    cb = worker._make_deliver(
        {"task_number": 8}, status_refs={}, group_kinds=set(),
        turn_started_at=1, hb_path=tmp_path / sw.HEARTBEAT_NAME,
        attach_snapshot={}, flip_status=False, attachment_backstop=False,
    )
    cb("Failed to authenticate. API Error: 401")

    assert store.task_updates[-1] == (8, {"status": "done", "now": store.task_updates[-1][1]["now"]})


def test_build_turn_hands_the_session_a_stray_deliverer(tmp_path, monkeypatch):
    """The wiring itself: without this key on the build, neo_session has
    nothing to deliver a stray turn through and falls back to the raw append
    that was."""
    store = FakeStore({11: {"task_number": 11, "status": "pending"}})
    worker = sw.SessionWorker(
        store=store, manager=FakeManager(), sock_path=str(tmp_path / "x.sock")
    )
    monkeypatch.setattr(
        worker._es, "_workspace_for", lambda task: tmp_path / "ws", raising=False
    )
    built = worker._build_turn({"task_number": 11, "owner_email": "n@x.com"}, "hi")
    assert callable(built.get("stray_deliver"))
    assert built["stray_deliver"] is not built["deliver"]


# --------------------------------------------------------------------------- #
# F4: what the COLD prompt is actually made of                                 #
# --------------------------------------------------------------------------- #
#
# _build_context_prompt is the one place every cold turn (legacy subprocess,
# session cold-create, reaper redispatch, email reply) gets its memory from.
# These pin the two F4 additions at THAT seam — not just in the pure helpers —
# because a correct builder wired up wrong is a no-op nobody notices.

class _ColdStore:
    """Enough store for _build_context_prompt: rows in, no summary cached."""

    def __init__(self, rows):
        self._rows = rows

    def list_vulcan_messages(self, task_number, **kw):
        return list(self._rows)

    def get_thread_summary(self, key):
        return None

    def set_thread_summary(self, *a, **kw):
        pass


def _cold_rows():
    return [
        {"kind": "message", "author": LEGACY_PRIMARY_AUTHOR, "body": "ORIGINAL SPEC: keep the themes"},
        {"kind": "message", "author": "echo", "body": "on it"},
        {"kind": "draft", "draft_id": "d-sent", "confirmed": 0,
         "draft_meta_json": json.dumps({"type": "email", "sent": True})},
        {"kind": "draft", "draft_id": "d-open", "confirmed": 0,
         "draft_meta_json": json.dumps({"type": "email"})},
    ]


def test_cold_prompt_is_unchanged_with_the_flag_off(monkeypatch):
    monkeypatch.delenv("ECHO_CONTEXT_COMPACT", raising=False)
    from neo.web.routes import tasks as tasks_mod

    out = tasks_mod._build_context_prompt(_ColdStore(_cold_rows()), 7, "what next?")
    assert "ORIGINAL SPEC: keep the themes" in out
    assert "what next?" in out
    assert "PINNED FACTS" not in out      # no shaping at all until the flag flips
    assert "d-open" not in out


def test_cold_prompt_pins_card_ids_and_what_awaits_a_tap(monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    from neo.web.routes import tasks as tasks_mod

    out = tasks_mod._build_context_prompt(_ColdStore(_cold_rows()), 7, "what next?")
    assert "PINNED FACTS" in out
    assert "- d-sent (email) — sent" in out
    assert "- d-open (email) — pending" in out
    assert "STILL AWAITING A TAP: d-open" in out
    # The original ask is pinned VERBATIM, not merely summarized somewhere.
    assert "ORIGINAL SPEC: keep the themes" in out
    assert "what next?" in out


def test_cold_prompt_emits_one_size_record_even_with_the_flag_off(
        monkeypatch, caplog):
    # The rollout soaks these numbers BEFORE the flag is ever turned on, so
    # the log line must not be gated behind the thing it is measuring.
    monkeypatch.delenv("ECHO_CONTEXT_COMPACT", raising=False)
    from neo.web.routes import tasks as tasks_mod

    with caplog.at_level("INFO", logger="neo.core.context_compact"):
        tasks_mod._build_context_prompt(_ColdStore(_cold_rows()), 7, "what next?")
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("context-built")]
    assert len(lines) == 1
    assert "task=7" in lines[0] and "msgs=2" in lines[0]
    assert "shaped=0" in lines[0]


def test_cold_prompt_builder_survives_a_store_that_cannot_pin(monkeypatch):
    # Pinning is ADDITIVE. A store that raises on the rows must cost the
    # pinned block, never the turn.
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    from neo.web.routes import tasks as tasks_mod

    class _Broken(_ColdStore):
        def list_vulcan_messages(self, task_number, **kw):
            raise RuntimeError("db gone")

    out = tasks_mod._build_context_prompt(_Broken([]), 7, "still answer me")
    assert out.strip().endswith("still answer me")
