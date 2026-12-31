"""Unit tests for the persistent-session layer (``neo.web.neo_session``).

Everything runs against a FakeClient — no real SDK spawns, no network. The
fake feeds plain claude_agent_sdk dataclasses (TextBlock/AssistantMessage/
ResultMessage) through ``receive_response`` so the pump's duck-typed
classification is exercised against the real message shapes.
"""
from __future__ import annotations

import logging
import asyncio
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
    UserMessage,
)

import neo.web.neo_session as es


# --------------------------------------------------------------------------- #
# Fakes                                                                        #
# --------------------------------------------------------------------------- #

def _assistant(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="test-model")


def _tool(name: str) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolUseBlock(id="t1", name=name, input={})], model="test-model"
    )


def _result(text: str = "", is_error: bool = False) -> ResultMessage:
    return ResultMessage(
        subtype="success" if not is_error else "error_during_execution",
        duration_ms=1, duration_api_ms=1, is_error=is_error, num_turns=1,
        session_id="sess-1", result=text,
    )


def _user(text: str) -> UserMessage:
    return UserMessage(content=text)


class FakeClient:
    """Scriptable stand-in for ClaudeSDKClient over ONE message stream
    (mirrors receive_messages(): the CLI echoes every queued user message —
    ours AND auto-enqueued strays — then that turn's output).

    ``auto_replies`` holds one message-list per upcoming query(); a query with
    no scripted reply leaves the stream OPEN (mid-run) until the test calls
    ``feed(...)`` or ``interrupt()`` lands a terminal ResultMessage.
    """

    def __init__(self, auto_replies: list[list] | None = None):
        self.auto_replies: list[list] = list(auto_replies or [])
        self.queries: list[str] = []
        self.interrupts = 0
        self.connected = False
        self.disconnected = False
        self._stream: asyncio.Queue = asyncio.Queue()

    async def connect(self):
        self.connected = True

    async def disconnect(self):
        self.disconnected = True
        self._stream.put_nowait(None)  # sentinel: stream ends

    async def query(self, prompt, session_id="default"):
        self.queries.append(prompt)
        # The CLI echoes the queued user message into the stream first.
        self._stream.put_nowait(_user(prompt))
        if self.auto_replies:
            for m in self.auto_replies.pop(0):
                self._stream.put_nowait(m)

    async def interrupt(self):
        self.interrupts += 1
        # The real client's in-flight turn terminates with a ResultMessage
        # right after an interrupt.
        self._stream.put_nowait(_result("(interrupted)"))

    def feed(self, *msgs):
        for m in msgs:
            self._stream.put_nowait(m)

    async def receive_messages(self):
        while True:
            m = await self._stream.get()
            if m is None:
                return
            yield m


class FakeStore:
    def __init__(self):
        self.messages: list[dict] = []
        self.task_updates: list[tuple] = []

    def append_vulcan_message(self, **kw) -> int:
        self.messages.append(dict(kw))
        return len(self.messages)

    def update_vulcan_message_body(self, msg_id: int, body: str) -> None:
        self.messages[msg_id - 1]["body"] = body

    def update_task(self, task_number, **kw) -> None:
        self.task_updates.append((task_number, kw))

    # The router (spawn_options.auth_env) asks the store about the
    # requester's seat; a store that cannot answer is REFUSED, so the fake
    # answers "no seat connected" — which authorises the org key.
    def get_user(self, email):  # the router checks the requester is a user
        return {"email": email}

    def get_user_settings(self, email):
        return {}

    def get_seat_token(self, email):
        return None

    def seat_status(self, email):
        return {}


# --------------------------------------------------------------------------- #
# Fixtures                                                                     #
# --------------------------------------------------------------------------- #

@pytest.fixture()
def session_env(monkeypatch, tmp_path):
    """Flag on + workspaces under tmp_path (never touch the live dirs)."""
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    # A usable org key, so a requester with no seat is authorised.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-test-session")
    monkeypatch.setattr(
        es, "_workspace_for",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    # Options building imports the real SDK types (installed in the venv) but
    # never spawns anything — the FakeClient replaces the transport entirely.
    return tmp_path


def _task(n: int) -> dict:
    # A task always has a principal: the router refuses an unknown one.
    return {"task_number": n, "thread_ts": None, "owner_email": "owner@example.com"}


async def _drain(mgr: es.SessionManager, task_number: int, timeout: float = 2.0):
    """Wait until the session is quiescent (resident drain has delivered every
    dispatched turn). The drain task itself never ends while the session
    lives, so we poll state instead of awaiting the task."""
    sess = mgr.sessions[task_number]
    deadline = time.time() + timeout
    while time.time() < deadline:
        if sess.state == "idle" and sess.current is None and not sess.owners:
            return
        await asyncio.sleep(0.005)
    raise AssertionError(f"session {task_number} never went idle")


# --------------------------------------------------------------------------- #
# Tests                                                                        #
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_flag_off_raises_session_unavailable(monkeypatch):
    monkeypatch.delenv("ECHO_SESSION_WORKER", raising=False)
    mgr = es.SessionManager(client_factory=lambda o: FakeClient())
    with pytest.raises(es.SessionUnavailable):
        await mgr.submit_turn(FakeStore(), _task(1), "hi", "SYS")
    assert not mgr.sessions


@pytest.mark.asyncio
async def test_warm_turn_reuses_session_and_sends_only_new_message(session_env):
    fake = FakeClient(auto_replies=[
        [_assistant("first answer"), _result("first answer")],
        [_assistant("second answer"), _result("second answer")],
    ])
    made = []

    def factory(options):
        made.append(options)
        return fake

    mgr = es.SessionManager(client_factory=factory)
    store = FakeStore()
    replies: list[str] = []

    await mgr.submit_turn(
        store, _task(42), "opening ask", "SYSPROMPT " * 5,
        context_prompt="=== FULL THREAD CONTEXT ===\nopening ask",
        on_turn_complete=replies.append,
    )
    await _drain(mgr, 42)

    # Cold turn: one client, full context prompt, system prompt via CLAUDE.md.
    assert len(made) == 1 and fake.connected
    assert fake.queries[0] == "=== FULL THREAD CONTEXT ===\nopening ask"
    claude_md = (session_env / "task-42" / "CLAUDE.md").read_text(encoding="utf-8")
    assert claude_md.startswith("# Session instructions")
    assert "SYSPROMPT" in claude_md
    assert replies == ["first answer"]

    await mgr.submit_turn(
        store, _task(42), "follow-up ask", "SYSPROMPT " * 5,
        context_prompt="=== FULL THREAD CONTEXT ===\nfollow-up ask",
        on_turn_complete=replies.append,
    )
    await _drain(mgr, 42)

    # Warm turn: same client (no second factory call), only the new message
    # under the warm header — NOT the full context prompt.
    assert len(made) == 1
    assert fake.queries[1] == (es.warm_header("follow-up ask", mgr.sessions[42].requester)
                               + "follow-up ask")
    assert "FULL THREAD CONTEXT" not in fake.queries[1]
    assert replies == ["first answer", "second answer"]
    assert mgr.sessions[42].state == "idle"


@pytest.mark.asyncio
async def test_multiblock_reply_accumulates_not_last_block(session_env):
    """Regression: the model streams its reply and the
    [SUMMARY]/[TITLE] trailer as SEPARATE assistant blocks, and the SDK's
    terminal result is empty. The pump must deliver the FULL accumulated text
    (reply + trailer), not just the last block (which was only the trailer —
    so the real answer vanished and card JSON leaked)."""
    fake = FakeClient(auto_replies=[[
        _assistant("Yes — Acme has your documents under Documents."),
        _assistant("[SUMMARY: Sample order — document next][TITLE: Sample Order]"),
        _result(""),  # empty result → forces the accumulate fallback
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    replies: list[str] = []
    await mgr.submit_turn(
        store=FakeStore(), task=_task(7), prompt="get it from acme?",
        system_prompt="SP", context_prompt="ctx",
        on_turn_complete=replies.append,
    )
    await _drain(mgr, 7)
    assert len(replies) == 1
    # The real answer survived (not discarded for the trailer) AND the trailer
    # is still present for downstream turn_meta.extract to strip.
    assert "Acme has your documents" in replies[0]
    assert "[SUMMARY:" in replies[0]


@pytest.mark.asyncio
async def test_trailer_only_sdk_result_falls_back_to_accumulated(session_env):
    """Regression: the SDK's terminal ``result`` echoes
    only the LAST assistant message. When a tool call splits the turn (reply →
    Write → trailer block), that last message is the bare [SUMMARY]/[TITLE]
    trailer — NON-empty, so it beat the accumulate fallback, the real reply
    was thrown away, and the user saw the one-line summary as Neo's whole
    answer. A trailer-only result must be treated as empty."""
    trailer = "[SUMMARY: Intro chat — overview][TITLE: Neo Introduction]"
    fake = FakeClient(auto_replies=[[
        _assistant("Welcome aboard! I'm Neo — here's what I can do."),
        _tool("Write"),
        _assistant(trailer),
        _result(trailer),  # result = last message = trailer only
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    replies: list[str] = []
    await mgr.submit_turn(
        store=FakeStore(), task=_task(8), prompt="introduce yourself",
        system_prompt="SP", context_prompt="ctx",
        on_turn_complete=replies.append,
    )
    await _drain(mgr, 8)
    assert len(replies) == 1
    assert "Welcome aboard" in replies[0]


@pytest.mark.asyncio
async def test_multi_message_turn_streams_blocks_as_partials(session_env):
    """Multi-message turns: plain text blocks post as their
    own messages the moment they stream (Claude-Code beats); card/meta blocks
    are held for the final delivery; the final delivery receives ONLY what
    wasn't streamed, so nothing posts twice."""
    trailer = "[SUMMARY: scoped the report work][TITLE: Report Scoping]"
    fake = FakeClient(auto_replies=[[
        _assistant("Got it — let me pull the project context first."),
        _tool("Bash"),
        _assistant("Found it. Here's the scoping."),
        _assistant('[DRAFT_CARD: {"type":"email","draft_id":"d1"}] please review'),
        _assistant(trailer),
        _result(trailer),
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    partials: list[str] = []
    finals: list[str] = []
    await mgr.submit_turn(
        store=FakeStore(), task=_task(9), prompt="scope the report",
        system_prompt="SP", context_prompt="ctx",
        on_turn_complete=finals.append, on_partial=partials.append,
    )
    await _drain(mgr, 9)
    # The two plain blocks streamed out as separate messages, in order.
    assert partials == [
        "Got it — let me pull the project context first.",
        "Found it. Here's the scoping.",
    ]
    # The final delivery got ONLY the held blocks: card marker + trailer.
    assert len(finals) == 1
    assert "DRAFT_CARD" in finals[0] and "[SUMMARY:" in finals[0]
    assert "let me pull" not in finals[0]  # nothing delivered twice


@pytest.mark.asyncio
async def test_errored_turn_delivers_streamed_content_with_snag_note(session_env):
    """A turn dying mid-work (ede_diagnostic) blanked the
    delivery — the payload written before the crash vanished.
    Streamed content must survive an errored end, with an honest snag
    note; the pure-auth-error-text case stays blanked (previous test)."""
    fake = FakeClient(auto_replies=[[
        _assistant("Here are the commands:\n\n```bash\nmkdir -p ~/Downloads/Screenshots\n```"),
        _tool("Bash"),
        _result("", is_error=True),
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    replies: list[str] = []
    await mgr.submit_turn(
        store=FakeStore(), task=_task(14), prompt="commands please",
        system_prompt="SP", context_prompt="ctx", on_turn_complete=replies.append,
    )
    await _drain(mgr, 14)
    assert len(replies) == 1
    assert "mkdir -p" in replies[0]          # the payload survived
    assert "hit a snag" in replies[0]         # and the ending is honest


@pytest.mark.asyncio
async def test_a_followup_midturn_steers_the_running_turn(session_env):
    """THE BUG'S SHAPE. Three messages in 27 s; each one interrupted
    the turn before it and threw its tool progress away, so the card was
    never made. A continuation now rides INTO the running turn: no
    interrupt, one result, one delivery — to the turn that was running."""
    fake = FakeClient(auto_replies=[[_assistant("working on v1…")]])  # no result → stays open
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    first: list[str] = []
    second: list[str] = []

    await mgr.submit_turn(
        store, _task(7), "build the thing", "SYS",
        context_prompt="CTX", on_turn_complete=first.append,
        requester_email="alex@example.com",
    )
    await asyncio.sleep(0.05)
    assert mgr.sessions[7].state == "streaming"

    await mgr.submit_turn(
        store, _task(7), "with the PNGs attached", "SYS",
        on_turn_complete=second.append, requester_email="alex@example.com",
    )
    assert fake.interrupts == 0, "a continuation must not kill the running turn"
    assert fake.queries[1] == es.STEER_PREFIX + "with the PNGs attached"
    assert len(mgr.sessions[7].owners) == 0, "no second owner waits for a result"

    fake.feed(_assistant("done, PNGs on it"), _result("done, PNGs on it"))
    await _drain(mgr, 7)

    # Delivery joins every block the turn streamed (stream_drain policy), so
    # the running turn's earlier text and the steered continuation arrive
    # together, once, on the FIRST message's callback.
    assert first == ["working on v1…\n\ndone, PNGs on it"], "the RUNNING turn delivers"
    assert second == [], "the folded-in message has no delivery of its own"
    assert mgr.sessions[7].state == "idle"


@pytest.mark.asyncio
async def test_try_steer_skips_the_build_when_a_turn_is_running(session_env):
    fake = FakeClient(auto_replies=[[_assistant("working…")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    assert await mgr.try_steer(_task(7), "hi") is False, "nothing running yet"

    await mgr.submit_turn(store, _task(7), "build", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await asyncio.sleep(0.05)
    assert await mgr.try_steer(_task(7), "also blue") is True
    assert fake.queries[-1] == es.STEER_PREFIX + "also blue"
    assert await mgr.try_steer(_task(7), "stop, never mind") is False, "explicit stop"

    fake.feed(_result("ok"))
    await _drain(mgr, 7)
    assert await mgr.try_steer(_task(7), "again") is False, "idle → full turn"


@pytest.mark.asyncio
async def test_an_explicit_stop_still_interrupts_and_redirects(session_env):
    fake = FakeClient(auto_replies=[[_assistant("working on v1…")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    first: list[str] = []
    second: list[str] = []

    await mgr.submit_turn(
        store, _task(7), "build the thing", "SYS",
        context_prompt="CTX", on_turn_complete=first.append,
    )
    await asyncio.sleep(0.05)
    await mgr.submit_turn(
        store, _task(7), "Stop — make it blue instead", "SYS",
        on_turn_complete=second.append,
    )
    # The redirect interrupted and re-queried the SAME session.
    assert fake.interrupts == 1
    assert fake.queries[1] == es.INJECT_PREFIX + "Stop — make it blue instead"

    fake.feed(_assistant("done, it's blue"), _result("done, it's blue"))
    await _drain(mgr, 7)

    # The superseded turn delivered nothing; the redirected turn delivered.
    assert first == []
    assert second == ["done, it's blue"]
    assert mgr.sessions[7].state == "idle"


@pytest.mark.asyncio
async def test_a_different_requester_never_steers_someone_elses_turn(session_env):
    """A guest's message must not ride inside a super admin's turn -- not as
    a steer and not as an inject either: the super admin's
    process is interrupted and closed, and the guest gets a cold session of
    their own, built for the guest."""
    fake = FakeClient(auto_replies=[[_assistant("working…")]])
    guest = FakeClient(auto_replies=[[_result("ok")]])
    made = [fake, guest]
    mgr = es.SessionManager(client_factory=lambda o: made.pop(0))
    store = FakeStore()
    await mgr.submit_turn(store, _task(7), "build", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None,
                          requester_email="alex@example.com")
    await asyncio.sleep(0.05)
    await mgr.submit_turn(store, _task(7), "also do mine", "SYS",
                          context_prompt="CTX2",
                          on_turn_complete=lambda t: None,
                          requester_email="guest@example.net")
    assert fake.interrupts == 1
    assert fake.disconnected
    assert len(fake.queries) == 1, fake.queries
    assert guest.queries[0].startswith("CTX2")
    await _drain(mgr, 7)
    assert mgr.sessions[7].requester == "guest@example.net"


@pytest.mark.parametrize("text,redirect", [
    ("stop", True), ("Stop — make it blue instead", True), ("never mind", True),
    ("nevermind, skip it", True), ("scratch that", True), ("cancel", True),
    ("don't send it yet", True), ("start over with Drew's version", True),
    ("with the PNGs attached", False), ("make the card", False),
    ("also cc Emery", False), ("wait, also add the sheet", False),
    ("Does it stop at 10?", False), ("", False),
])
def test_redirect_detection(text, redirect):
    assert bool(es._REDIRECT_RE.match(text)) is redirect, text


@pytest.mark.asyncio
async def test_lru_cap_evicts_oldest_idle_session(session_env):
    clients: dict[int, FakeClient] = {}

    def factory(options):
        fake = FakeClient(auto_replies=[[_result(f"ok-{len(clients)}")]])
        clients[len(clients)] = fake
        return fake

    mgr = es.SessionManager(client_factory=factory, max_sessions=2)
    store = FakeStore()
    for n in (1, 2):
        await mgr.submit_turn(store, _task(n), "hi", "SYS", context_prompt="CTX",
                              on_turn_complete=lambda t: None)
        await _drain(mgr, n)
        await asyncio.sleep(0.01)  # distinct last_used ordering

    assert set(mgr.sessions) == {1, 2}

    await mgr.submit_turn(store, _task(3), "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await _drain(mgr, 3)

    # Task 1 was least-recently-used → disconnected and dropped.
    assert set(mgr.sessions) == {2, 3}
    assert clients[0].disconnected
    assert not clients[1].disconnected


@pytest.mark.asyncio
async def test_lru_cap_refuses_when_all_slots_streaming(session_env):
    def factory(options):
        return FakeClient(auto_replies=[[_assistant("busy…")]])  # never completes

    mgr = es.SessionManager(client_factory=factory, max_sessions=1)
    store = FakeStore()
    await mgr.submit_turn(store, _task(1), "go", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await asyncio.sleep(0.05)
    assert mgr.sessions[1].state == "streaming"

    # A NEW task can't evict live work → SessionUnavailable (caller falls
    # back to the subprocess path); the streaming session is untouched.
    with pytest.raises(es.SessionUnavailable):
        await mgr.submit_turn(store, _task(2), "hi", "SYS", context_prompt="CTX")
    assert set(mgr.sessions) == {1}
    assert mgr.sessions[1].state == "streaming"
    # Unwedge so the pump task doesn't outlive the test loop.
    mgr.sessions[1].client.feed(_result("done"))
    await _drain(mgr, 1)


@pytest.mark.asyncio
async def test_idle_reap_closes_stale_sessions(session_env):
    fake = FakeClient(auto_replies=[[_result("done")]])
    mgr = es.SessionManager(client_factory=lambda o: fake, idle_ttl=600)
    store = FakeStore()
    await mgr.submit_turn(store, _task(9), "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await _drain(mgr, 9)

    # Fresh session survives a sweep…
    assert await mgr.reap_idle() == 0
    assert 9 in mgr.sessions

    # …but one idle past the TTL is disconnected and dropped.
    mgr.sessions[9].last_used = time.time() - 601
    assert await mgr.reap_idle() == 1
    assert not mgr.sessions
    assert fake.disconnected


@pytest.mark.asyncio
async def test_create_failure_raises_session_unavailable(session_env):
    def factory(options):
        raise RuntimeError("no claude binary here")

    mgr = es.SessionManager(client_factory=factory)
    with pytest.raises(es.SessionUnavailable):
        await mgr.submit_turn(FakeStore(), _task(5), "hi", "SYS", context_prompt="CTX")
    assert not mgr.sessions  # nothing half-created left behind


@pytest.mark.asyncio
async def test_query_failure_tears_down_and_raises(session_env):
    class BrokenQuery(FakeClient):
        async def query(self, prompt, session_id="default"):
            raise BrokenPipeError("subprocess died")

    fake = BrokenQuery()
    mgr = es.SessionManager(client_factory=lambda o: fake)
    with pytest.raises(es.SessionUnavailable):
        await mgr.submit_turn(FakeStore(), _task(6), "hi", "SYS", context_prompt="CTX")
    assert not mgr.sessions
    assert fake.disconnected  # the broken session was closed, not leaked


@pytest.mark.asyncio
async def test_default_progress_writes_one_rewritable_row(session_env):
    fake = FakeClient(auto_replies=[[
        _tool("mcp__Gmail__search_threads"),
        _assistant("found the thread"),
        _result("here's the summary"),
    ]])
    # progress_interval=0 → every streamed message may tick the line.
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=0.0)
    store = FakeStore()
    await mgr.submit_turn(store, _task(11), "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await _drain(mgr, 11)

    progress = [m for m in store.messages if m.get("kind") == "progress"]
    # One row, rewritten in place (never a growing log), finalized on delivery.
    assert len(progress) == 1
    assert progress[0]["body"] == "✅ Done."


@pytest.mark.asyncio
async def test_no_callback_defaults_to_store_delivery(session_env):
    fake = FakeClient(auto_replies=[[_assistant("the answer"), _result("the answer")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    await mgr.submit_turn(store, _task(12), "hi", "SYS", context_prompt="CTX")
    await _drain(mgr, 12)

    replies = [m for m in store.messages
               if m.get("kind", "message") == "message" and m.get("author") == "echo"]
    assert len(replies) == 1 and replies[0]["body"] == "the answer"
    assert ("done" in {kw.get("status") for _, kw in store.task_updates})


@pytest.mark.asyncio
async def test_error_result_leaves_task_pending(session_env):
    fake = FakeClient(auto_replies=[[
        _assistant("Failed to authenticate"), _result("", is_error=True),
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    await mgr.submit_turn(store, _task(13), "hi", "SYS", context_prompt="CTX")
    await _drain(mgr, 13)

    # An errored run must NOT persist a bogus reply or flip 'done' — leave
    # 'pending' so the reaper re-dispatches (same contract as the legacy path).
    replies = [m for m in store.messages
               if m.get("kind", "message") == "message" and m.get("author") == "echo"]
    assert replies == []
    assert store.task_updates[-1][1].get("status") == "pending"


# --------------------------------------------------------------------------- #
# Resident drain: stray CLI-enqueued turns                                     #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_stray_cli_turn_posts_and_does_not_steal_next_delivery(session_env):
    """Regression: a background subagent's
    <task-notification> is auto-enqueued by the CLI and runs a turn NOBODY
    dispatched. The old per-turn pump consumed that stray turn's result as if
    it were the next dispatched turn's, then exited — the real reply
    (SharePoint links + the email Send card) streamed into a dead pipe and
    was silently reaped. The resident drain must: (a) post the stray turn's
    content instead of losing it, (b) never ingest the notification text as
    Neo prose, (c) deliver the NEXT dispatched turn's own content."""
    fake = FakeClient(auto_replies=[[_assistant("turn A answer"), _result("")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    replies: list[str] = []
    await mgr.submit_turn(
        store, _task(23), "first ask", "SYS",
        context_prompt="CTX first ask", on_turn_complete=replies.append,
    )
    await _drain(mgr, 23)
    assert replies == ["turn A answer"]

    # CLI auto-enqueues a notification: an UNOWNED turn streams + completes.
    fake.feed(
        _user("<task-notification>research agent finished</task-notification>"),
        _assistant("The competitor picture is in — three real rivals."),
        _result(""),
    )
    # (a) its content posted to the thread (default post-only delivery)…
    stray: list[dict] = []
    for _ in range(400):
        stray = [m for m in store.messages
                 if "competitor picture" in (m.get("body") or "")]
        if stray:
            break
        await asyncio.sleep(0.005)
    assert len(stray) == 1 and stray[0]["author"] == "echo"
    # (b) …the notification text itself never posted as Neo prose…
    assert not any("task-notification" in (m.get("body") or "")
                   for m in store.messages)
    # …and no status flip for a turn no user asked for.
    assert all(kw.get("status") != "done" for _, kw in store.task_updates)

    # (c) The NEXT dispatched turn delivers ITS OWN reply — the bug was this
    # delivery consuming the stray result and dropping the card below.
    replies2: list[str] = []
    await mgr.submit_turn(
        store, _task(23), "put it together and share", "SYS",
        on_turn_complete=replies2.append,
    )
    fake.feed(
        _assistant('[DRAFT_CARD: {"type":"email","draft_id":"d9"}] '
                   "Docs are in the [Acme folder](https://sp.example)."),
        _result(""),
    )
    await _drain(mgr, 23)
    assert len(replies2) == 1
    assert "DRAFT_CARD" in replies2[0] and "Acme folder" in replies2[0]


@pytest.mark.asyncio
async def test_no_prompt_echo_stream_still_attributes_owner(session_env):
    """Some CLI versions never echo the dispatched prompt into the stream —
    a turn then opens directly with assistant output. That turn belongs to
    the oldest dispatched owner, not to a stray."""
    class NoEchoClient(FakeClient):
        async def query(self, prompt, session_id="default"):
            self.queries.append(prompt)
            # No user-message echo — straight to the scripted reply.
            if self.auto_replies:
                for m in self.auto_replies.pop(0):
                    self._stream.put_nowait(m)

    fake = NoEchoClient(auto_replies=[
        [_assistant("answer one"), _result("")],
        [_assistant("answer two"), _result("")],
    ])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    replies: list[str] = []
    await mgr.submit_turn(store, _task(31), "ask one", "SYS",
                          context_prompt="CTX", on_turn_complete=replies.append)
    await _drain(mgr, 31)
    await mgr.submit_turn(store, _task(31), "ask two", "SYS",
                          on_turn_complete=replies.append)
    await _drain(mgr, 31)
    assert replies == ["answer one", "answer two"]


# --------------------------------------------------------------------------- #
# A dying turn must be SEEN, and every turn recorded                           #
# --------------------------------------------------------------------------- #

class _ErrorOnInterruptClient(FakeClient):
    """Like FakeClient, but an interrupt lands an ERROR result — the real
    shape of the bug, where two turns errored (ede_diagnostic, stop_reason=
    tool_use) in the seconds before the user's next message superseded them."""

    async def interrupt(self):
        self.interrupts += 1
        self._stream.put_nowait(_result("", is_error=True))


@pytest.mark.asyncio
async def test_a_superseded_turn_that_died_still_gets_reported(session_env):
    """The superseded path dropped the errored turn's partial result — right,
    the redirected turn owns the ANSWER — and with it the snag note, so the
    death vanished entirely. Two did in one thread, and it carried on as if
    the work had happened. The answer is still dropped; the failure is not."""
    fake = _ErrorOnInterruptClient(auto_replies=[[_assistant("pulling the draft…")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    first: list[str] = []
    second: list[str] = []

    await mgr.submit_turn(store, _task(18), "make the card", "SYS",
                          context_prompt="CTX", on_turn_complete=first.append)
    await asyncio.sleep(0.05)
    assert mgr.sessions[18].state == "streaming"

    # An explicit redirect — a plain continuation would now STEER instead.
    await mgr.submit_turn(store, _task(18), "stop — use the PNGs instead", "SYS",
                          on_turn_complete=second.append)
    fake.feed(_assistant("here it is"), _result("here it is"))
    await _drain(mgr, 18)

    assert first == [], "the superseded turn's partial answer is still dropped"
    assert second == ["here it is"]
    notes = [m["body"] for m in store.messages if "failed mid-work" in m.get("body", "")]
    assert len(notes) == 1, "the DEATH must be reported exactly once"
    assert "nothing from it was delivered" in notes[0]


@pytest.mark.asyncio
async def test_a_superseded_turn_that_did_not_die_stays_silent(session_env):
    """Only failures get the note. An ordinary redirect must not spam."""
    fake = FakeClient(auto_replies=[[_assistant("v1…")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    await mgr.submit_turn(store, _task(19), "a", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await asyncio.sleep(0.05)
    await mgr.submit_turn(store, _task(19), "stop, do b", "SYS", on_turn_complete=lambda t: None)
    fake.feed(_assistant("done"), _result("done"))
    await _drain(mgr, 19)
    assert not any("failed mid-work" in m.get("body", "") for m in store.messages)


@pytest.mark.asyncio
async def test_every_turn_leaves_a_record_with_its_raw_blocks(session_env):
    """The session path persisted NOTHING, so when a turn announced a card that
    never rendered there was no way to tell whether the model emitted the
    marker or only said it had. The legacy path keeps task_N.jsonl; the
    session path now keeps session_turns.jsonl beside it."""
    import json
    fake = FakeClient(auto_replies=[[
        _assistant("Let me pull the live draft."),
        _tool("Bash"),
        _assistant('[DRAFT_CARD: {"type":"email","draft_id":"d-2818"}] Here\'s the card.'),
        _result("ok"),
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await mgr.submit_turn(FakeStore(), _task(20), "make the card", "SYS",
                          context_prompt="CTX", on_turn_complete=lambda t: None)
    await _drain(mgr, 20)

    rec_path = session_env / "task-20" / "session_turns.jsonl"
    assert rec_path.exists(), "one jsonl per task, next to where the legacy path keeps its own"
    recs = [json.loads(l) for l in rec_path.read_text().splitlines() if l.strip()]
    assert len(recs) == 1
    r = recs[0]
    assert r["task"] == 20 and r["error"] is False and r["superseded"] is False
    # A COLD turn dispatches the full context prompt, not the raw message, so
    # attribution (prompt_head) records what was actually sent — "CTX" here.
    # That is the existing contract, and the record must not pretend otherwise.
    assert r["prompt_head"] == "CTX"
    assert any("[DRAFT_CARD" in b for b in r["blocks"]), (
        "the marker — the one thing the bug report needed and could not recover"
    )
    assert "Let me pull the live draft." in r["blocks"][0]


@pytest.mark.asyncio
async def test_a_failed_turn_is_recorded_as_failed(session_env):
    import json
    fake = FakeClient(auto_replies=[[_assistant("working…"), _tool("Bash"),
                                     _result("", is_error=True)]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await mgr.submit_turn(FakeStore(), _task(21), "x", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await _drain(mgr, 21)
    recs = [json.loads(l) for l in
            (session_env / "task-21" / "session_turns.jsonl").read_text().splitlines()]
    assert recs[-1]["error"] is True


# --------------------------------------------------------------------------- #
# A stray turn's CARD must still become a card                                #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_stray_turn_delivers_through_the_full_pipeline(session_env):
    """Regression: the unowned branch appended the model's text RAW.
    A background job finishing is what wakes a stray turn, so "run the gate in
    the background, post the approval card when it lands" reliably published
    a visible `[DRAFT_CARD: {...}]` blob and a leaked `[SUMMARY:]` trailer —
    a card that announced itself and never rendered.

    A stray turn now goes through the integrator's post-only deliverer (card
    parse, meta strip, mirror) — and still must not flip task status, because
    no user turn is waiting on it."""
    fake = FakeClient(auto_replies=[[_assistant("turn A answer"), _result("")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    replies: list[str] = []
    stray_texts: list[str] = []
    await mgr.submit_turn(
        store, _task(77), "run the gate", "SYS", context_prompt="CTX",
        on_turn_complete=replies.append, on_stray_turn=stray_texts.append,
    )
    await _drain(mgr, 77)
    assert replies == ["turn A answer"]

    marker = ('Gate is green.\n\n[DRAFT_CARD: {"type":"selfmod",'
              '"draft_id":"selfmod--x"}]\n\n[SUMMARY: gate green]')
    fake.feed(
        _user("<task-notification>gate finished</task-notification>"),
        _assistant(marker),
        _result(""),
    )
    for _ in range(400):
        if stray_texts:
            break
        await asyncio.sleep(0.005)
    # The stray turn's text reached the pipeline that parses markers...
    assert stray_texts == [marker]
    # ...and was NOT appended raw alongside it.
    assert not any("DRAFT_CARD" in (m.get("body") or "") for m in store.messages)
    # Still no status flip for a turn no user asked for.
    assert all(kw.get("status") != "done" for _, kw in store.task_updates)


@pytest.mark.asyncio
async def test_stray_turn_without_a_deliverer_still_posts_raw(session_env):
    """The fallback must survive: an integrator that supplies no stray
    deliverer (tests, a standalone manager) still has the content posted
    rather than dropped — losing it silently is the older, worse bug."""
    fake = FakeClient(auto_replies=[[_assistant("answer"), _result("")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    await mgr.submit_turn(store, _task(78), "ask", "SYS",
                          context_prompt="CTX", on_turn_complete=lambda t: None)
    await _drain(mgr, 78)

    fake.feed(
        _user("<task-notification>done</task-notification>"),
        _assistant("the background job says hello"),
        _result(""),
    )
    for _ in range(400):
        if any("background job says hello" in (m.get("body") or "")
               for m in store.messages):
            break
        await asyncio.sleep(0.005)
    assert any("background job says hello" in (m.get("body") or "")
               for m in store.messages)


# --------------------------------------------------------------------------- #
# Seat → API failover: the thread keeps going without a gap                    #
# --------------------------------------------------------------------------- #
#
# A seat's included allowance can run out mid-thread. That is the WRONG METER,
# not a broken turn, so the turn is re-dispatched on the org API key and the
# person gets their answer. The runner path has always re-run in place; the
# session path used to park the seat, close the session and leave the turn to
# the reaper — minutes of silence, and the answer only arrived if the reaper
# happened to pick it up.


class SeatStore(FakeStore):
    """A store with a live seat that goes into cooldown when parked — the
    shape spawn_options.seat_token_for actually reads."""

    def __init__(self):
        super().__init__()
        self.exhausted_until = 0
        self.meter_log: list[dict] = []

    def get_user_settings(self, email):
        return {"seat_first": True}

    def get_seat_token(self, email):
        # The cooldown IS the switch: inside it, no token is handed out, so
        # the next spawn takes the org API key without being told to.
        return None if time.time() < self.exhausted_until else "sk-ant-oat01-seat-token-xyz"

    def seat_status(self, email):
        # connected; parked while the cooldown runs (the router reads this
        # to tell "parked" from "connected but undecryptable").
        return {"connected": True, "exhausted_until": self.exhausted_until}

    def mark_seat_exhausted(self, email, until, detail=None):
        self.exhausted_until = until

    def log_seat_turn(self, **kw):
        self.meter_log.append(dict(kw))


_ORG_KEY = "sk-org-key-sentinel"


@pytest.fixture()
def org_api_key(monkeypatch):
    """Pin the org key to a KNOWN value for the billing assertions.

    Withholding is an empty value, not a missing one (spawn_options.auth_env),
    so "the key was withheld" and "the key was inherited empty" look
    identical to a test that only compares against ``""``. They are not the
    same thing, and the difference is exactly the environment a seat-billed
    Neo CHILD session runs in: its parent set ANTHROPIC_API_KEY="" on
    purpose, so an ``!= ""`` assertion failed when the suite ran from inside
    Neo and passed everywhere else. Comparing against a sentinel the fixture
    put there asserts the real invariant — the api path leaves the key ALONE
    — and does it the same way whatever the ambient env holds.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", _ORG_KEY)
    return _ORG_KEY


def _seat_task(n: int) -> dict:
    return {"task_number": n, "thread_ts": None, "owner_email": "alex@example.com"}


def _rate_limited() -> ResultMessage:
    """What the CLI returns when the seat is out of allowance: a FAILED turn
    whose words say so (markers in spawn_options._RATE_LIMIT_MARKERS)."""
    return ResultMessage(
        subtype="error_during_execution", duration_ms=1, duration_api_ms=1,
        is_error=True, num_turns=1, session_id="sess-x",
        result="Claude usage limit reached. Your limit will reset at 1am.",
    )


class _ClientQueue:
    """One FakeClient per session created, in order."""

    def __init__(self, *clients):
        self.clients = list(clients)
        self.made: list[FakeClient] = []

    def __call__(self, options):
        client = self.clients.pop(0)
        client.options = options
        self.made.append(client)
        return client


@pytest.mark.asyncio
async def test_an_exhausted_seat_reruns_the_same_turn_on_the_api_key(
    session_env, org_api_key,
):
    seat = FakeClient(auto_replies=[[_rate_limited()]])
    api = FakeClient(auto_replies=[[_assistant("the answer"), _result("")]])
    factory = _ClientQueue(seat, api)
    mgr = es.SessionManager(client_factory=factory)
    store = SeatStore()
    delivered: list[str] = []

    await mgr.submit_turn(
        store, _seat_task(40), "what's the status?", "SYS",
        context_prompt="CTX", on_turn_complete=delivered.append,
        requester_email="alex@example.com",
    )
    # The failover closes the exhausted session and builds a new one, so wait
    # for the SECOND session to go quiet rather than the first.
    deadline = time.time() + 3.0
    while time.time() < deadline and len(factory.made) < 2:
        await asyncio.sleep(0.005)
    assert len(factory.made) == 2, "the turn was never re-dispatched"
    await _drain(mgr, 40)

    # The person gets exactly one answer, and it is the real one.
    assert delivered == ["the answer"]
    # The first session spent the seat; the second does not even hold a token.
    assert seat.options.env.get("CLAUDE_CODE_OAUTH_TOKEN") == "sk-ant-oat01-seat-token-xyz"
    assert not api.options.env.get("CLAUDE_CODE_OAUTH_TOKEN")
    # The seat session WITHHELD the org key by value; the re-run left it
    # exactly as the parent had it, which is what makes the re-run bill.
    assert seat.options.env.get("ANTHROPIC_API_KEY") == ""
    assert api.options.env.get("ANTHROPIC_API_KEY") == org_api_key
    # …because the seat was parked before the re-dispatch, not because any
    # caller passed a "use the api" flag.
    assert store.exhausted_until > time.time()
    assert mgr.sessions[40].meter == "api"
    # The re-run is cold, so it carries the full thread context, not a bare
    # follow-up header.
    assert api.queries[0].startswith("CTX")


@pytest.mark.asyncio
async def test_a_seat_turn_that_already_answered_is_not_re_run(session_env):
    """Half an answer is still an answer: re-running would post it twice."""
    seat = FakeClient(auto_replies=[[
        _assistant("Here's part one."), _assistant("And part two."),
        _rate_limited(),
    ]])
    factory = _ClientQueue(seat)
    mgr = es.SessionManager(client_factory=factory)
    store = SeatStore()
    delivered: list[str] = []

    await mgr.submit_turn(
        store, _seat_task(41), "go", "SYS", context_prompt="CTX",
        on_turn_complete=delivered.append, requester_email="alex@example.com",
    )
    # The seat is disconnected (retired) BEFORE the answer is delivered: the
    # epilogue + on_turn_complete run after _retire_seat_session, off-loop. So
    # wait for BOTH; stopping at the disconnect raced delivery and failed
    # whenever the epilogue's lazy import was cold (first run, fresh worktree).
    deadline = time.time() + 5.0
    while time.time() < deadline and not (seat.disconnected and delivered):
        await asyncio.sleep(0.005)

    assert len(factory.made) == 1, "a delivered turn must never be re-run"
    assert len(delivered) == 1 and "part one" in delivered[0]
    # The seat is still parked and the session retired, so the NEXT turn
    # rebuilds on the org key.
    assert store.exhausted_until > time.time()
    assert 41 not in mgr.sessions


@pytest.mark.asyncio
async def test_beats_posted_do_not_veto_the_seat_failover(
    session_env, org_api_key,
):
    """A turn hit the seat's spend limit AFTER beat
    lines had posted. 'Something was delivered' vetoed the org-key re-run, so
    the thread got the raw limit notice plus a 'say "continue"' ask instead of
    the answer. Posted beats are progress lines, not the answer — the re-run
    owns delivery, and the limit prose never reaches the thread."""
    seat = FakeClient(auto_replies=[[
        _assistant("Checking the calendar…"), _rate_limited(),
    ]])
    api = FakeClient(auto_replies=[[_assistant("the real answer"), _result("")]])
    factory = _ClientQueue(seat, api)
    mgr = es.SessionManager(client_factory=factory)
    store = SeatStore()
    finals: list[str] = []
    partials: list[str] = []

    await mgr.submit_turn(
        store, _seat_task(44), "go", "SYS", context_prompt="CTX",
        on_turn_complete=finals.append, on_partial=partials.append,
        requester_email="alex@example.com",
    )
    deadline = time.time() + 3.0
    while time.time() < deadline and len(factory.made) < 2:
        await asyncio.sleep(0.005)
    assert len(factory.made) == 2, "posted beats must not veto the org-key re-run"
    await _drain(mgr, 44)

    assert any("Checking the calendar" in p for p in partials), \
        "the beat must have reached the thread before the seat died"
    everything = "\n".join(finals + partials).lower()
    assert "limit" not in everything, "the spend-limit notice is never delivered"
    assert 'say "continue"' not in everything
    assert any("the real answer" in t for t in finals + partials)
    # The re-run billed the org key, not the parked seat.
    assert api.options.env.get("ANTHROPIC_API_KEY") == org_api_key


@pytest.mark.asyncio
async def test_the_failover_cannot_chain(session_env):
    """The re-run carries seat_retry=1, so even a second rate-limit verdict
    cannot start another failover (the real guard is that the seat is parked,
    this is the belt to that brace)."""
    seat = FakeClient(auto_replies=[[_rate_limited()]])
    api = FakeClient(auto_replies=[[_rate_limited()]])
    factory = _ClientQueue(seat, api)
    mgr = es.SessionManager(client_factory=factory)
    store = SeatStore()

    await mgr.submit_turn(
        store, _seat_task(42), "go", "SYS", context_prompt="CTX",
        requester_email="alex@example.com",
    )
    deadline = time.time() + 3.0
    while time.time() < deadline and len(factory.made) < 2:
        await asyncio.sleep(0.005)
    await asyncio.sleep(0.2)  # a third session would have been built by now
    assert len(factory.made) == 2


@pytest.mark.asyncio
async def test_an_api_turn_keeps_no_retry_recipe(session_env):
    """The failover recipe pins the task dict and the whole system prompt, so
    it is captured ONLY on a session that can actually run out."""
    # No scripted reply, so the turn stays IN FLIGHT and its owner is still
    # on the session when we look — the assertion can't pass vacuously.
    fake = FakeClient()
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()  # no seat at all

    await mgr.submit_turn(store, _task(43), "hi", "SYS" * 1000,
                          context_prompt="CTX")
    sess = mgr.sessions[43]
    assert sess.meter == "api"
    deadline = time.time() + 2.0
    while time.time() < deadline and sess.current is None:
        await asyncio.sleep(0.005)
    assert sess.current is not None, "the turn never took the session"
    assert sess.current.retry_kw is None
    fake.feed(_result(""))
    await _drain(mgr, 43)


# --------------------------------------------------------------------------- #
# F1 live preview (stage 2): StreamEvent deltas → scrubbed provisional row     #
# --------------------------------------------------------------------------- #

class LiveFakeStore(FakeStore):
    """FakeStore + the live_previews surface the pump writes through."""

    def __init__(self):
        super().__init__()
        self.live: dict[int, dict] = {}
        self.live_writes: list[str] = []
        self.live_clears = 0

    def set_live_preview(self, task_number, body, *, started_at, now):
        self.live[task_number] = {
            "body": body, "started_at": started_at, "updated_at": now,
        }
        self.live_writes.append(body)

    def get_live_preview(self, task_number):
        return self.live.get(task_number)

    def clear_live_preview(self, task_number):
        self.live.pop(task_number, None)
        self.live_clears += 1


def _stream_event(event: dict, parent: str | None = None):
    """Duck-typed StreamEvent: the pump classifies by shape (has ``event``
    dict, no ``model``, no ``is_error``, no ``content``), so a namespace
    object exercises the same branch without pinning an SDK constructor."""
    from types import SimpleNamespace
    return SimpleNamespace(
        event=event, parent_tool_use_id=parent, uuid="u1", session_id="s1",
    )


_HEAD = (
    "Here is the first beat of a perfectly ordinary streamed answer that is "
    "long enough to clear the preview head gate without trouble.\n"
)


@pytest.mark.asyncio
async def test_stream_preview_writes_then_result_clears(session_env, monkeypatch):
    """Flag ON: a text delta becomes a provisional row mid-turn; the
    ResultMessage deletes it — the row never outlives its turn."""
    monkeypatch.setenv("ECHO_STREAM_PREVIEW", "1")
    fake = FakeClient(auto_replies=[[]])  # stream stays open mid-turn
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = LiveFakeStore()
    replies: list[str] = []

    await mgr.submit_turn(store, _task(71), "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=replies.append)
    fake.feed(
        _stream_event({"type": "content_block_start", "index": 0,
                       "content_block": {"type": "text"}}),
        _stream_event({"type": "content_block_delta", "index": 0,
                       "delta": {"type": "text_delta", "text": _HEAD}}),
    )
    deadline = time.time() + 2.0
    while time.time() < deadline and 71 not in store.live:
        await asyncio.sleep(0.005)
    assert 71 in store.live, "no provisional row appeared for the delta"
    assert store.live[71]["body"].startswith("Here is the first beat")

    fake.feed(
        _stream_event({"type": "content_block_stop", "index": 0}),
        _assistant(_HEAD + "And the close."),
        _result(""),
    )
    await _drain(mgr, 71)
    assert 71 not in store.live and store.live_clears >= 1
    assert mgr.sessions[71].live is None
    assert replies and "first beat" in replies[0]


@pytest.mark.asyncio
async def test_stream_preview_flag_off_by_default(session_env, monkeypatch):
    """Flag unset (the default): StreamEvents are ignored — no writer, no
    writes, and the turn delivers exactly as before."""
    monkeypatch.delenv("ECHO_STREAM_PREVIEW", raising=False)
    fake = FakeClient(auto_replies=[[]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = LiveFakeStore()
    replies: list[str] = []

    await mgr.submit_turn(store, _task(72), "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=replies.append)
    fake.feed(
        _stream_event({"type": "content_block_start", "index": 0,
                       "content_block": {"type": "text"}}),
        _stream_event({"type": "content_block_delta", "index": 0,
                       "delta": {"type": "text_delta", "text": _HEAD}}),
        _stream_event({"type": "content_block_stop", "index": 0}),
        _assistant("the real answer"),
        _result(""),
    )
    await _drain(mgr, 72)
    assert store.live_writes == [] and store.live == {}
    assert mgr.sessions[72].live is None
    assert replies == ["the real answer"]


@pytest.mark.asyncio
async def test_stream_preview_skips_subagent_deltas(session_env, monkeypatch):
    """Deltas carrying parent_tool_use_id are tool internals, never the
    reply — they must not preview even with the flag on."""
    monkeypatch.setenv("ECHO_STREAM_PREVIEW", "1")
    fake = FakeClient(auto_replies=[[]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = LiveFakeStore()

    await mgr.submit_turn(store, _task(73), "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    fake.feed(
        _stream_event({"type": "content_block_start", "index": 0,
                       "content_block": {"type": "text"}}, parent="toolu_1"),
        _stream_event({"type": "content_block_delta", "index": 0,
                       "delta": {"type": "text_delta", "text": _HEAD}},
                      parent="toolu_1"),
        _assistant("done"),
        _result(""),
    )
    await _drain(mgr, 73)
    assert store.live_writes == [] and mgr.sessions[73].live is None


def test_build_options_requests_partials_only_behind_the_flag(monkeypatch, tmp_path):
    """include_partial_messages: absent by default, set on the persistent
    shape when ECHO_STREAM_PREVIEW is on, never on the one-shot shape."""
    from neo.core import engine

    monkeypatch.delenv("ECHO_STREAM_PREVIEW", raising=False)
    # No principal here: a named system job, or the router refuses to build.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-test-partials")
    # A system job still needs a store (identity + ledger) or nothing pays.
    from neo.core import storage
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    st = storage.Store(tmp_path / "state.db")
    monkeypatch.setattr(storage, "open_default_store", lambda: st)
    off = engine.build_claude_options(workspace=tmp_path, persistent=True,
                                      system_job="service_helper")
    assert not getattr(off, "include_partial_messages", False)

    monkeypatch.setenv("ECHO_STREAM_PREVIEW", "1")
    on = engine.build_claude_options(workspace=tmp_path, persistent=True, system_job="service_helper")
    assert on.include_partial_messages is True

    oneshot = engine.build_claude_options(workspace=tmp_path, persistent=False, system_job="service_helper")
    assert not getattr(oneshot, "include_partial_messages", False)


# --------------------------------------------------------------------------- #
# F4 context recycle (ECHO_CONTEXT_COMPACT)                                    #
# --------------------------------------------------------------------------- #
#
# The policy: at an IDLE turn boundary with nothing queued, a session whose
# context has grown past ECHO_COMPACT_AT_PCT is CLOSED, so the next turn cold-
# rebuilds through the shaped context builder. Closing is safe by the module's
# own invariant (the context prompt rebuilds the thread from the store) and it
# is the only moment compaction is free — the alternative is the CLI
# auto-compacting mid-turn, on its own schedule, keeping what it chooses.
#
# Everything here must FAIL OPEN: an unknown usage number, a wedged
# get_context_usage, a turn landing mid-check — none of those may cost a warm
# session, and none may cost a reply.


class UsageClient(FakeClient):
    """FakeClient that also reports context usage, like the real SDK client."""

    def __init__(self, *a, percentage=None, hang=False, boom=False, **kw):
        super().__init__(*a, **kw)
        self.percentage = percentage
        self.hang = hang
        self.boom = boom
        self.usage_calls = 0

    async def get_context_usage(self):
        self.usage_calls += 1
        if self.boom:
            raise RuntimeError("control request failed")
        if self.hang:
            await asyncio.sleep(30)
        return {"totalTokens": 1, "maxTokens": 2, "percentage": self.percentage}


async def _settle(mgr, task_number, timeout=2.0):
    """Wait for the drain to go idle AND any recycle task to finish."""
    if task_number in mgr.sessions:
        await _drain(mgr, task_number, timeout)
    deadline = time.time() + timeout
    while time.time() < deadline and mgr._recycles:
        await asyncio.sleep(0.005)


async def _one_turn(mgr, store, n, client_made, *, text="answer"):
    replies: list[str] = []
    await mgr.submit_turn(store, _task(n), "ask", "SYS",
                          context_prompt="CTX", on_turn_complete=replies.append)
    await _settle(mgr, n)
    return replies


@pytest.mark.asyncio
async def test_no_recycle_when_the_flag_is_off(session_env, monkeypatch):
    monkeypatch.delenv("ECHO_CONTEXT_COMPACT", raising=False)
    fake = UsageClient(auto_replies=[[_assistant("a"), _result("a")]],
                       percentage=99.0)
    mgr = es.SessionManager(client_factory=lambda o: fake)
    replies = await _one_turn(mgr, FakeStore(), 1, fake)

    assert replies == ["a"]
    assert 1 in mgr.sessions            # session kept
    assert fake.usage_calls == 0        # and never even asked — no task spawned
    assert fake.disconnected is False


@pytest.mark.asyncio
async def test_recycle_closes_the_session_over_threshold(session_env, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_COMPACT_AT_PCT", "60")
    fake = UsageClient(auto_replies=[[_assistant("a"), _result("a")],
                                     [_assistant("b"), _result("b")]],
                       percentage=40.0)        # turn 1 = the baseline
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    await _one_turn(mgr, store, 2, fake)
    assert 2 in mgr.sessions
    fake.percentage = 72.5
    replies = await _one_turn(mgr, store, 2, fake)

    # The REPLY still happened — recycling is a turn-boundary act, never a
    # delivery decision.
    assert replies == ["b"]
    assert 2 not in mgr.sessions
    assert fake.disconnected is True


@pytest.mark.asyncio
async def test_recycle_does_not_touch_task_status_or_post_anything(
        session_env, monkeypatch):
    # The failure to avoid: a recycle that looks like a drain crash. That path
    # re-pends the task for the reaper and flushes a note into the thread —
    # here the turn ALREADY delivered, so either would be a duplicate answer.
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    fake = UsageClient(auto_replies=[[_assistant("a"), _result("a")]],
                       percentage=99.0)
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    before = len(store.messages)
    await _one_turn(mgr, store, 3, fake)

    assert store.task_updates == []
    assert len(store.messages) == before + 1   # the one delivered reply


@pytest.mark.asyncio
async def test_no_recycle_under_threshold(session_env, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_COMPACT_AT_PCT", "60")
    fake = UsageClient(auto_replies=[[_assistant("a"), _result("a")]],
                       percentage=12.0)
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await _one_turn(mgr, FakeStore(), 4, fake)

    assert 4 in mgr.sessions
    assert fake.usage_calls == 1        # asked, and answered "not yet"
    assert fake.disconnected is False


# -- baseline floor: a threshold under the session's own post-boot
# footprint recycled after EVERY turn on prod (ECHO_COMPACT_AT_PCT=25 vs a
# ~40% fresh-session baseline), so every hands-free turn started cold.

def _two_turn_client(first, second):
    return UsageClient(auto_replies=[[_assistant("a"), _result("a")],
                                     [_assistant("b"), _result("b")]],
                       percentage=first), second


async def _baseline_then(mgr, fake, n, second):
    store = FakeStore()
    await _one_turn(mgr, store, n, fake)
    fake.percentage = second
    await _one_turn(mgr, store, n, fake)


@pytest.mark.asyncio
async def test_threshold_below_baseline_does_not_recycle_every_turn(
        session_env, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_COMPACT_AT_PCT", "25")
    monkeypatch.delenv("NEO_COMPACT_AT_PCT", raising=False)
    fake, second = _two_turn_client(40.0, 45.0)
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await _baseline_then(mgr, fake, 41, second)

    assert 41 in mgr.sessions and fake.disconnected is False
    assert mgr.sessions[41].baseline_pct == 40.0
    assert fake.usage_calls == 2


@pytest.mark.asyncio
async def test_usage_past_baseline_plus_margin_recycles(session_env, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_COMPACT_AT_PCT", "25")
    monkeypatch.setenv("NEO_COMPACT_BASELINE_MARGIN", "15")
    fake, second = _two_turn_client(40.0, 56.0)      # > 40 + 15
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await _baseline_then(mgr, fake, 42, second)

    assert 42 not in mgr.sessions and fake.disconnected is True


@pytest.mark.asyncio
async def test_margin_is_configurable(session_env, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_COMPACT_AT_PCT", "25")
    monkeypatch.setenv("NEO_COMPACT_BASELINE_MARGIN", "30")
    fake, second = _two_turn_client(40.0, 56.0)      # < 40 + 30
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await _baseline_then(mgr, fake, 43, second)

    assert 43 in mgr.sessions and fake.disconnected is False


@pytest.mark.asyncio
async def test_hard_ceiling_recycles_even_with_a_high_baseline(
        session_env, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_COMPACT_AT_PCT", "25")
    monkeypatch.delenv("NEO_COMPACT_CEILING_PCT", raising=False)
    monkeypatch.delenv("ECHO_COMPACT_CEILING_PCT", raising=False)
    fake, second = _two_turn_client(80.0, 86.0)      # baseline+15 = 95
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await _baseline_then(mgr, fake, 44, second)

    assert 44 not in mgr.sessions and fake.disconnected is True


@pytest.mark.asyncio
async def test_normal_threshold_60_is_unchanged(session_env, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setenv("ECHO_COMPACT_AT_PCT", "60")
    # Under 60 with a 40 baseline: kept (60 < 40 + 15 would NOT matter here).
    fake, second = _two_turn_client(40.0, 59.0)
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await _baseline_then(mgr, fake, 45, second)
    assert 45 in mgr.sessions
    # At 60 — under baseline+margin (55 < 60 anyway) — recycles exactly as before.
    fake2, second2 = _two_turn_client(40.0, 60.0)
    mgr2 = es.SessionManager(client_factory=lambda o: fake2)
    await _baseline_then(mgr2, fake2, 46, second2)
    assert 46 not in mgr2.sessions and fake2.disconnected is True


def test_threshold_below_baseline_warns_once(monkeypatch, caplog):
    from neo.core import context_compact as cc
    monkeypatch.setattr(cc, "_warned_below_baseline", False)
    monkeypatch.delenv("NEO_COMPACT_BASELINE_MARGIN", raising=False)
    monkeypatch.delenv("ECHO_COMPACT_BASELINE_MARGIN", raising=False)
    with caplog.at_level(logging.WARNING, logger="neo.core.context_compact"):
        assert cc.effective_threshold(25.0, 40.0) == 55.0
        assert cc.effective_threshold(25.0, 41.0) == 56.0
        assert cc.effective_threshold(60.0, 40.0) == 60.0
    hits = [r for r in caplog.records if "below the session" in r.getMessage()]
    assert len(hits) == 1


@pytest.mark.asyncio
async def test_unknown_usage_fails_open_and_keeps_the_session(
        session_env, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    fake = UsageClient(auto_replies=[[_assistant("a"), _result("a")]],
                       percentage=None)
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await _one_turn(mgr, FakeStore(), 5, fake)

    assert 5 in mgr.sessions and fake.disconnected is False


@pytest.mark.asyncio
async def test_erroring_usage_call_fails_open(session_env, monkeypatch):
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    fake = UsageClient(auto_replies=[[_assistant("a"), _result("a")]],
                       boom=True)
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await _one_turn(mgr, FakeStore(), 6, fake)

    assert 6 in mgr.sessions and fake.disconnected is False


@pytest.mark.asyncio
async def test_wedged_usage_call_times_out_and_fails_open(
        session_env, monkeypatch):
    # A client that never answers must not wedge the recycle task too — the
    # recycle is an optimization, not a second place a session can hang.
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    monkeypatch.setattr(es, "_USAGE_TIMEOUT_SECS", 0.05)
    fake = UsageClient(auto_replies=[[_assistant("a"), _result("a")]],
                       hang=True)
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await _one_turn(mgr, FakeStore(), 7, fake)

    assert 7 in mgr.sessions and fake.disconnected is False


@pytest.mark.asyncio
async def test_a_turn_landing_mid_check_cancels_the_recycle(
        session_env, monkeypatch):
    # Failure mode 3 from the design: a turn arrives between the usage call
    # and the close. Closing then would strand it, so the re-check under the
    # guard must refuse.
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    fake = UsageClient(auto_replies=[[_assistant("a"), _result("a")]],
                       percentage=99.0)
    mgr = es.SessionManager(client_factory=lambda o: fake)
    await mgr.submit_turn(FakeStore(), _task(8), "ask", "SYS",
                          context_prompt="CTX")
    await _drain(mgr, 8)
    sess = mgr.sessions.get(8) or es.Session(task_number=8, client=fake,
                                             workspace=session_env)

    # Simulate the race directly on the predicate's inputs.
    sess.state = "streaming"
    assert await mgr._recycle_if_bloated(sess) is False
    sess.state = "idle"
    sess.owners.append(object())
    assert await mgr._recycle_if_bloated(sess) is False


@pytest.mark.asyncio
async def test_recycle_leaves_a_client_without_usage_support_alone(
        session_env, monkeypatch):
    # An SDK too old to expose get_context_usage must degrade to "no recycle",
    # not to an AttributeError inside the drain.
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    fake = FakeClient(auto_replies=[[_assistant("a"), _result("a")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    replies = await _one_turn(mgr, FakeStore(), 9, fake)

    assert replies == ["a"]
    assert 9 in mgr.sessions and fake.disconnected is False


@pytest.mark.asyncio
async def test_next_turn_after_a_recycle_cold_starts(session_env, monkeypatch):
    # The point of recycling: the following turn rebuilds from the store with
    # the FULL context prompt, exactly like any other cold turn.
    monkeypatch.setenv("ECHO_CONTEXT_COMPACT", "1")
    clients: list[UsageClient] = []

    def factory(options):
        c = UsageClient(auto_replies=[[_assistant("a"), _result("a")]],
                        percentage=99.0)
        clients.append(c)
        return c

    mgr = es.SessionManager(client_factory=factory)
    store = FakeStore()
    await mgr.submit_turn(store, _task(10), "first", "SYS",
                          context_prompt="=== FULL CONTEXT === first")
    await _settle(mgr, 10)
    assert 10 not in mgr.sessions and len(clients) == 1

    await mgr.submit_turn(store, _task(10), "second", "SYS",
                          context_prompt="=== FULL CONTEXT === second")
    await _settle(mgr, 10)
    assert len(clients) == 2                       # a NEW session
    assert clients[1].queries[0] == "=== FULL CONTEXT === second"
    assert es.WARM_HEADER not in clients[1].queries[0]


# --------------------------------------------------------------------------- #
# Warmth policy: hours warm, RAM is the limiter                   #
# --------------------------------------------------------------------------- #

def test_the_defaults_keep_a_session_warm_for_hours(monkeypatch):
    """600s idle made nearly every turn Alex typed after reading a reply a
    COLD one (~53s before the first word). Hours, and a count cap that is a
    backstop rather than the policy."""
    assert es.IDLE_TTL_SECS >= 3600
    assert es.MAX_SESSIONS >= 12
    assert es.mem_floor_mb() >= 3072


@pytest.mark.asyncio
async def test_memory_pressure_reaps_lru_idle_sessions_to_clear_the_deficit(session_env):
    avail = {"mb": 10_000}
    mgr = es.SessionManager(client_factory=lambda o: FakeClient(auto_replies=[[_result("done")]]),
                            idle_ttl=10**9,
                            mem_available=lambda: avail["mb"],
                            mem_floor=lambda: 4_000, session_mb=400)
    store = FakeStore()
    for n in (1, 2, 3):
        await mgr.submit_turn(store, _task(n), "hi", "SYS", context_prompt="CTX",
                              on_turn_complete=lambda t: None)
        await _drain(mgr, n)
        mgr.sessions[n].last_used = time.time() - (100 - n)  # 1 is the LRU
    assert await mgr.reap_idle() == 0, "comfortable box: nothing reaped"
    avail["mb"] = 3_300  # 700 MB under the floor → ceil(700/400) = 2 sessions
    assert await mgr.reap_idle() == 2
    assert sorted(mgr.sessions) == [3], "the two least-recently-used went first"


@pytest.mark.asyncio
async def test_no_meminfo_means_no_memory_policy(session_env):
    fake = FakeClient(auto_replies=[[_result("done")]])
    mgr = es.SessionManager(client_factory=lambda o: fake, idle_ttl=10**9,
                            mem_available=lambda: None, mem_floor=lambda: 99_999)
    await mgr.submit_turn(FakeStore(), _task(4), "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await _drain(mgr, 4)
    assert await mgr.reap_idle() == 0
    assert 4 in mgr.sessions


@pytest.mark.asyncio
async def test_under_the_floor_a_new_session_evicts_an_idle_one_but_never_refuses(session_env):
    mgr = es.SessionManager(client_factory=lambda o: FakeClient(auto_replies=[[_result("done")]]),
                            max_sessions=10,
                            idle_ttl=10**9, mem_available=lambda: 1_000,
                            mem_floor=lambda: 4_000)
    store = FakeStore()
    await mgr.submit_turn(store, _task(7), "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await _drain(mgr, 7)
    # Under the floor: the idle session is evicted to make room, far below the count cap.
    await mgr.submit_turn(store, _task(8), "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await _drain(mgr, 8)
    assert sorted(mgr.sessions) == [8]
    # With nothing idle to evict, memory pressure alone still admits the turn.
    mgr.sessions[8].state = "streaming"
    await mgr.submit_turn(store, _task(9), "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    mgr.sessions[8].state = "idle"
    assert 9 in mgr.sessions


# --- Claude Code kill ---------------------------------
# This file unit-tests the warm Claude SESSION layer (neo_session and the
# machinery over it). Since the kill, engine.decide routes every Claude turn
# — the default included — to Neo's own loop, and submit_turn correctly
# DECLINES it; the session layer only runs behind the operator break-glass
# env. Pinning it here keeps the recovery path tested without weakening the
# cutover: no production code reads this, and the cutover's own contract is
# pinned in test_engine_seam / test_model_picker / test_neo_claude_provider.
import pytest as _pytest


@_pytest.fixture(autouse=True)
def _claude_code_break_glass(monkeypatch):
    monkeypatch.setenv("ECHO_CLAUDE_CODE_FALLBACK", "1")


# --------------------------------------------------------------------------- #
# Turn-token renewal: the NEO_TURN_TOKEN is baked                             #
# into the session env at create and lives 6h; a warm session must be         #
# retired BETWEEN turns before it hands a turn a dead token.                  #
# --------------------------------------------------------------------------- #

def _token_factory(clients: list, made: list, *, open_first: bool = False):
    def factory(options):
        made.append(options)
        replies = [] if (open_first and not clients) else [
            [_assistant("a"), _result("a")], [_assistant("b"), _result("b")]]
        c = FakeClient(auto_replies=replies)
        clients.append(c)
        return c
    return factory


@pytest.mark.asyncio
async def test_a_fresh_turn_token_keeps_the_warm_session(session_env):
    clients, made = [], []
    mgr = es.SessionManager(client_factory=_token_factory(clients, made))
    store = FakeStore()
    await mgr.submit_turn(store, _task(77), "first", "SYS", context_prompt="CTX first")
    await _drain(mgr, 77)
    sess = mgr.sessions[77]
    # The expiry is read off the env the session was ACTUALLY created with.
    from neo.core import turn_principal as tp
    assert sess.token_expires_at == tp.verify(made[0].env[tp.ENV])["expires_at"]
    assert sess.token_expires_at - time.time() > es.TOKEN_RENEW_MARGIN_SECS

    await mgr.submit_turn(store, _task(77), "second", "SYS", context_prompt="CTX second")
    await _drain(mgr, 77)
    assert len(clients) == 1 and mgr.sessions[77] is sess
    assert clients[0].queries[1] == (es.warm_header("second", sess.requester)
                                    + "second")


@pytest.mark.parametrize("left", [3600, -60])  # near expiry, already expired
@pytest.mark.asyncio
async def test_a_turn_token_near_expiry_recycles_before_the_turn(
        session_env, caplog, left):
    clients, made = [], []
    mgr = es.SessionManager(client_factory=_token_factory(clients, made))
    store = FakeStore()
    await mgr.submit_turn(store, _task(78), "first", "SYS", context_prompt="CTX first")
    await _drain(mgr, 78)
    old = mgr.sessions[78]
    old.token_expires_at = int(time.time()) + left

    with caplog.at_level(logging.INFO, logger=es.log.name):
        await mgr.submit_turn(store, _task(78), "second", "SYS",
                              context_prompt="CTX second")
    await _drain(mgr, 78)
    # Retired, rebuilt cold (full context) on a NEW client with a NEW token.
    assert clients[0].disconnected
    assert len(clients) == 2 and mgr.sessions[78] is not old
    assert clients[1].queries == ["CTX second"]
    from neo.core import turn_principal as tp
    fresh = tp.verify(made[1].env[tp.ENV])
    assert fresh and fresh["task_number"] == 78
    assert mgr.sessions[78].token_expires_at - time.time() > es.TOKEN_RENEW_MARGIN_SECS
    assert any("turn-token-recycled task=78" in r.getMessage()
               and "token_age=" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_session_mid_reply_is_never_recycled_for_its_token(session_env):
    clients, made = [], []
    mgr = es.SessionManager(
        client_factory=_token_factory(clients, made, open_first=True))
    store = FakeStore()
    await mgr.submit_turn(store, _task(79), "long job", "SYS", context_prompt="CTX")
    sess = mgr.sessions[79]
    deadline = time.time() + 2
    while sess.state != "streaming" and time.time() < deadline:
        await asyncio.sleep(0.005)
    assert sess.state == "streaming"
    sess.token_expires_at = int(time.time()) - 60  # dead token, but mid-reply

    await mgr.submit_turn(store, _task(79), "and also this", "SYS",
                          context_prompt="CTX 2")
    # Same session, still running: the follow-up steered the live turn.
    assert len(clients) == 1 and not clients[0].disconnected
    assert mgr.sessions[79] is sess
    assert clients[0].queries[-1] == es.STEER_PREFIX + "and also this"
    clients[0].feed(_assistant("done"), _result("done"))
    await _drain(mgr, 79)
