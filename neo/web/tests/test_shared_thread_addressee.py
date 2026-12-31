"""Shared-thread addressee.

A task is owned by one person and shared with a guest. The owner writes, and
Neo answers "<guest>, I've opened a new thread..." -- addressed to the GUEST.
Then a detach start-check reminder is stored under the guest's EMAIL, so the
thread shows a machine message as if the guest had typed it, and the next turn
talks about the owner in the third person.

Three causes, one rule ("the reply addresses the author of the newest HUMAN
message; reminders / agent posts / system wakes are never attributed to a
human and never change who the requester is"):

  1. The warm per-task session is built for ONE requester (CLAUDE.md, turn
     token, guard, OS user) at create. A different person's message was
     injected into it as "[Follow-up from the requester ...]" -- naming nobody,
     so the model inferred the speaker from history. A requester switch now
     rebuilds the session, and every warm header names the speaker.
  2. The session worker built the system prompt for the task OWNER, not the
     turn's requester, so a guest's session carried the owner's
     "THIS TASK'S REQUESTER" block.
  3. A fired reminder was authored with the setter's email whenever the
     setter was not the owner. It is now always authored 'reminder', and
     turn_requester skips machine authors instead of falling back to the
     owner.

Cases covered: (a) guest writes then owner writes -> the owner is
the requester; (b) a reminder/wake after the owner's message does not change
the requester and is not stored under a human; (c) owner then guest -> guest.
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[3]
for _p in (str(REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock  # noqa: E402

import neo.web.neo_session as es  # noqa: E402
import neo.web.session_worker as sw  # noqa: E402
from neo.core.storage import Store  # noqa: E402
from neo.core.workspace_guard import turn_requester  # noqa: E402

OWNER = "owner@example.com"     # the task owner / super admin
GUEST = "member@example.net"     # the member the thread is shared with
TN = 101


# --------------------------------------------------------------------------- #
# 1. turn_requester: newest HUMAN author; machine rows never count             #
# --------------------------------------------------------------------------- #

class _Rows:
    """Minimal store: the thread rows turn_requester walks."""

    def __init__(self, rows):
        self.rows = [dict(r, kind=r.get("kind", "message"),
                          source=r.get("source", "web")) for r in rows]

    def list_vulcan_messages(self, task_number, since_id=0):
        return list(self.rows)

    def resolve_alias(self, email):
        return None


TASK = {"task_number": TN, "owner_email": OWNER}


def test_a_guest_then_owner_makes_the_owner_the_requester():
    st = _Rows([{"author": GUEST}, {"author": "echo"}, {"author": OWNER}])
    assert turn_requester(st, TASK) == OWNER


def test_c_owner_then_guest_makes_the_guest_the_requester():
    st = _Rows([{"author": OWNER}, {"author": "echo"}, {"author": GUEST}])
    assert turn_requester(st, TASK) == GUEST


@pytest.mark.parametrize("machine", ["reminder", "task:202"])
def test_b_a_machine_row_after_a_human_never_changes_the_requester(machine):
    """The owner spoke last; a wake / agent post after it keeps the owner."""
    st = _Rows([{"author": GUEST}, {"author": OWNER}, {"author": "echo"},
                {"author": machine}])
    assert turn_requester(st, TASK) == OWNER
    # ...and the same for a guest who spoke last: a machine row must not
    # hand the turn to the OWNER either (the old fallback did exactly that).
    st = _Rows([{"author": OWNER}, {"author": GUEST}, {"author": machine}])
    assert turn_requester(st, TASK) == GUEST


# --------------------------------------------------------------------------- #
# 2. The session worker builds the prompt for the REQUESTER, not the owner     #
# --------------------------------------------------------------------------- #

@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "state.db")


@pytest.fixture()
def worker(store, tmp_path, monkeypatch):
    w = sw.SessionWorker(store=store, manager=MagicMock(),
                         sock_path=str(tmp_path / "x.sock"))
    monkeypatch.setattr(w._es, "_workspace_for", lambda task: tmp_path / "ws",
                        raising=False)
    from neo.core import shared_prompts
    monkeypatch.setattr(shared_prompts, "build_web_prompt",
                        lambda **kw: f"REQUESTER={kw.get('user')}")
    monkeypatch.setattr(shared_prompts, "current_time_block",
                        lambda **kw: f"CLOCK-FOR={kw.get('user')}")
    return w


def _shared_task(store, authors) -> dict:
    tn, _ = store.get_or_create_task(
        thread_ts="web-shared-thread", session_uuid="u1", conversation_id=None,
        local_task_id=None, user_message="hi", now=1, owner_email=OWNER,
    )
    for i, a in enumerate(authors):
        store.append_vulcan_message(task_number=tn, author=a, source="vulcan",
                                    body=f"msg {i}", now=2 + i)
    return dict(store.get_task(tn))


def test_a_worker_prompt_names_the_owner_after_guest_then_owner(worker, store):
    task = _shared_task(store, [GUEST, "echo", OWNER])
    built = worker._build_turn(task, "msg")
    assert built["system_prompt"]() == f"REQUESTER={OWNER}"
    assert built["time_note"].endswith(f"CLOCK-FOR={OWNER}")


def test_c_worker_prompt_names_the_guest_after_owner_then_guest(worker, store):
    task = _shared_task(store, [OWNER, "echo", GUEST])
    built = worker._build_turn(task, "msg")
    assert built["system_prompt"]() == f"REQUESTER={GUEST}"
    assert built["time_note"].endswith(f"CLOCK-FOR={GUEST}")


def test_b_worker_prompt_ignores_a_reminder_after_the_owner(worker, store):
    task = _shared_task(store, [GUEST, OWNER, "echo", "reminder"])
    built = worker._build_turn(task, "⏰ **Reminder:** START CHECK FAILED")
    assert built["system_prompt"]() == f"REQUESTER={OWNER}"


# --------------------------------------------------------------------------- #
# 3. The warm session: a requester switch rebuilds it; headers name the speaker#
# --------------------------------------------------------------------------- #

def _assistant(text):
    return AssistantMessage(content=[TextBlock(text=text)], model="claude-test")


def _result(text=""):
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                         is_error=False, num_turns=1, session_id="s",
                         total_cost_usd=0.0, usage={}, result=text)


class _Client:
    def __init__(self):
        self.queries, self.interrupts = [], 0
        self.disconnected = False
        self._q: asyncio.Queue = asyncio.Queue()

    async def connect(self):
        pass

    async def disconnect(self):
        self.disconnected = True
        self._q.put_nowait(None)

    async def query(self, prompt, session_id="default"):
        self.queries.append(prompt)

    def reply(self, text):
        self._q.put_nowait(_assistant(text))
        self._q.put_nowait(_result(text))

    async def interrupt(self):
        self.interrupts += 1
        self._q.put_nowait(_result("(interrupted)"))

    async def receive_messages(self):
        while True:
            m = await self._q.get()
            if m is None:
                return
            yield m


class _ThreadStore:
    """A shared thread the test writes into, like the real one."""

    def __init__(self):
        self.rows: list[dict] = []

    def say(self, author):
        self.rows.append({"author": author, "kind": "message", "source": "vulcan"})

    def list_vulcan_messages(self, task_number, since_id=0):
        return list(self.rows)

    def resolve_alias(self, email):
        return None

    def append_vulcan_message(self, **kw):
        self.rows.append(dict(kw, kind=kw.get("kind", "message")))
        return len(self.rows)

    def update_vulcan_message_body(self, *a, **kw):
        pass

    def update_task(self, *a, **kw):
        pass

    def get_user(self, email):
        return {"email": email,
                "role": "super_admin" if email == OWNER else "member"}

    def get_user_settings(self, email):
        return {}

    def get_seat_token(self, email):
        return None

    def seat_status(self, email):
        return {}


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-test-session")
    monkeypatch.setattr(es, "_workspace_for",
                        lambda task: tmp_path / f"task-{task['task_number']}")
    clients: list[_Client] = []

    def factory(_opts):
        c = _Client()
        clients.append(c)
        return c
    return es.SessionManager(client_factory=factory), clients, tmp_path


async def _turn(mgr, st, who, text, clients, reply="ok"):
    st.say(who)
    out: list = []
    task = {"task_number": TN, "thread_ts": None, "owner_email": OWNER}
    await mgr.submit_turn(
        st, task, text,
        # The builder runs only on a COLD turn (session create) -- exactly
        # like session_worker's -- and names the turn's requester.
        lambda: f"REQUESTER={turn_requester(st, task)}",
        context_prompt="CTX", on_turn_complete=out.append,
        requester_email=turn_requester(st, task),
    )
    clients[-1].reply(reply)
    deadline = time.time() + 2
    while time.time() < deadline and not out:
        await asyncio.sleep(0.005)
    return out


def _claude_md(tmp_path) -> str:
    return (tmp_path / f"task-{TN}" / "CLAUDE.md").read_text()


@pytest.mark.asyncio
async def test_a_owner_after_guest_gets_a_session_built_for_the_owner(env):
    mgr, clients, tmp = env
    st = _ThreadStore()
    await _turn(mgr, st, GUEST, "add the apps", clients)
    assert mgr.sessions[TN].requester == GUEST
    assert f"REQUESTER={GUEST}" in _claude_md(tmp)

    await _turn(mgr, st, OWNER, "No apps adding is working, take this to a new thread",
                clients)
    # NOT injected into the guest's warm session: rebuilt for the owner.
    assert len(clients) == 2, "the owner's message rode the guest's session"
    assert clients[0].disconnected
    assert mgr.sessions[TN].requester == OWNER
    assert f"REQUESTER={OWNER}" in _claude_md(tmp)
    assert not clients[1].queries[0].startswith(es.WARM_HEADER)

    # A warm follow-up from the owner names the owner -- never a bare
    # "the requester" the model has to resolve from history.
    await _turn(mgr, st, OWNER, "thanks", clients)
    assert len(clients) == 2
    warm = clients[1].queries[-1]
    assert OWNER in warm.split("]")[0] and "address them" in warm


@pytest.mark.asyncio
async def test_c_guest_after_owner_gets_a_session_built_for_the_guest(env):
    mgr, clients, tmp = env
    st = _ThreadStore()
    await _turn(mgr, st, OWNER, "set it up", clients)
    await _turn(mgr, st, GUEST, "now mine", clients)
    assert len(clients) == 2
    assert mgr.sessions[TN].requester == GUEST
    assert f"REQUESTER={GUEST}" in _claude_md(tmp)


@pytest.mark.asyncio
async def test_b_a_reminder_wake_after_the_owner_keeps_the_owners_session(env):
    mgr, clients, tmp = env
    st = _ThreadStore()
    await _turn(mgr, st, GUEST, "add the apps", clients)
    await _turn(mgr, st, OWNER, "take this to a new thread", clients)
    assert len(clients) == 2
    await _turn(mgr, st, "reminder",
                "⏰ **Reminder:** START CHECK FAILED", clients)
    # Same session, same requester; the header says no person typed it.
    assert len(clients) == 2
    assert mgr.sessions[TN].requester == OWNER
    wake = clients[1].queries[-1]
    head = wake.split("]")[0]
    assert "NOT typed by any person" in head and OWNER in head
    assert GUEST not in head


def test_warm_header_never_names_a_person_for_a_machine_body():
    h = es.warm_header("🔁 **Continuation** of the job", OWNER)
    assert "NOT typed by any person" in h and OWNER in h
    h = es.warm_header("hi", GUEST)
    assert GUEST in h and "requester for THIS turn" in h
    assert es.warm_header("hi", None) == es.WARM_HEADER
