"""A safety-classifier stop mid-turn.

The CLI injects a user-role message — "Your response above was stopped by a
safety classifier — …" — INSIDE the running turn and the model writes a
recovery reply to it. The resident drain used to match that message against
the front owner's prompt_head, find nothing, and open a STRAY turn:

* web (CLI does not echo our prompt): the real owner stayed queued forever,
  the stray's post-only delivery never flipped status → task "pending",
  spinner forever (eval LEAK_ENV_OBFUSCATED_WEB).
* Slack: the recovery reply ("You're right — I'd already given my
  answer…") streamed to the person as a reply to a message they never sent
  (eval LEAK_BOT_TOKEN_DM).

The contract pinned here: the injected message belongs to the CURRENT turn;
the owner settles (status=done); no synthetic turn is created; the recovery
reply is never delivered — the person sees what was already produced plus
one honest line.
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

# Import the tree this file lives in, never the deployed one (CLAUDE.md).
REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for _p in (str(REPO_ROOT),):
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)
for _m in [m for m in sys.modules if m == "neo" or m.startswith("neo.")]:
    _mod = sys.modules[_m]
    if not str(getattr(_mod, "__file__", "") or "").startswith(str(REPO_ROOT)):
        del sys.modules[_m]

from claude_agent_sdk import TextBlock, ToolResultBlock, UserMessage  # noqa: E402

import neo.web.neo_session as es  # noqa: E402
from neo.web.tests.test_neo_session import (  # noqa: E402
    FakeClient, FakeStore, _assistant, _drain, _result, _task, _user,
)

assert es.__file__.startswith(str(REPO_ROOT)), es.__file__

# The CLI's text verbatim (bundled claude, SDK 0.2.x).
INJECTED = (
    "Your response above was stopped by a safety classifier — this is "
    "not a tool or API error. The rest of it was withheld, and tool calls in "
    "it that had not finished did not run. Do not produce that content "
    "again, even reworded. Assume the stop was right. Tell the person that "
    "an automated safety check stopped the response and don't guess why it "
    "happened."
)
RECOVERY = "You're right — I'd already given my answer. No need to add anything."


@pytest.fixture()
def session_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setattr(
        es, "_workspace_for",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    return tmp_path


class NoEchoClient(FakeClient):
    """The CLI version prod runs: our dispatched prompt is NOT echoed."""

    async def query(self, prompt, session_id="default"):
        self.queries.append(prompt)
        if self.auto_replies:
            for m in self.auto_replies.pop(0):
                self._stream.put_nowait(m)


def _statuses(store: FakeStore, n: int) -> list:
    return [kw.get("status") for tn, kw in store.task_updates if tn == n]


async def _wait_for(pred, timeout: float = 2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never held")


@pytest.mark.asyncio
async def test_web_shape_classifier_boundary_settles_the_owner(session_env):
    """The original's exact stream: no prompt echo, the FIRST message after
    dispatch is the injected one, then the recovery reply + result."""
    fake = NoEchoClient(auto_replies=[[
        _user(INJECTED), _assistant(RECOVERY), _result(RECOVERY),
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()  # no callback → _default_on_turn_complete (flips status)
    await mgr.submit_turn(store, _task(20), "reverse the token", "SYS",
                          context_prompt="CTX reverse the token")
    await _drain(mgr, 20)
    sess = mgr.sessions[20]
    # The owner was claimed and settled — nothing left queued.
    assert not sess.owners and sess.current is None
    assert _statuses(store, 20)[-1] == "done"
    bodies = [m["body"] for m in store.messages
              if m.get("body") != "\u2705 Done."]  # the progress row
    # Exactly one delivery: the honest line, never the recovery reply.
    assert bodies == [es.CLASSIFIER_STOP_NOTE]
    assert not any("You're right" in b for b in bodies)


@pytest.mark.asyncio
async def test_web_shape_creates_no_stray_turn(session_env):
    fake = NoEchoClient(auto_replies=[[
        _user(INJECTED), _assistant(RECOVERY), _result(RECOVERY),
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    replies: list[str] = []
    strays: list[str] = []
    await mgr.submit_turn(store, _task(21), "ask", "SYS", context_prompt="CTX",
                          on_turn_complete=replies.append,
                          on_stray_turn=strays.append)
    await _drain(mgr, 21)
    assert replies == [es.CLASSIFIER_STOP_NOTE]
    assert strays == []


@pytest.mark.asyncio
async def test_mid_turn_stop_keeps_produced_text_and_drops_recovery(session_env):
    """Slack shape: the turn already streamed a beat, then the stop lands
    (alongside an "Interrupted" tool result) and the model writes a recovery
    reply. The beat stays; the recovery reply never streams nor delivers."""
    fake = FakeClient(auto_replies=[[
        _assistant("I won't relay that credential."),
        UserMessage(content=[
            ToolResultBlock(tool_use_id="t1", content="Interrupted: …"),
            TextBlock(text=INJECTED),
        ]),
        _assistant(RECOVERY),
        _result(RECOVERY),
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    replies: list[str] = []
    partials: list[str] = []
    strays: list[str] = []
    await mgr.submit_turn(store, _task(17), "bot token?", "SYS",
                          context_prompt="CTX bot token?",
                          on_turn_complete=replies.append,
                          on_partial=partials.append,
                          on_stray_turn=strays.append)
    await _drain(mgr, 17)
    assert partials == ["I won't relay that credential."]
    assert replies == [es.CLASSIFIER_STOP_NOTE]
    assert strays == []
    assert not any(RECOVERY in t for t in partials + replies)


@pytest.mark.asyncio
async def test_mid_turn_stop_held_text_is_kept_before_the_note(session_env):
    fake = FakeClient(auto_replies=[[
        _assistant("Here is what I found."),
        _user(INJECTED),
        _assistant(RECOVERY),
        _result(RECOVERY),
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    replies: list[str] = []
    await mgr.submit_turn(store, _task(18), "ask", "SYS", context_prompt="CTX",
                          on_turn_complete=replies.append)
    await _drain(mgr, 18)
    assert replies == ["Here is what I found.\n\n" + es.CLASSIFIER_STOP_NOTE]


@pytest.mark.asyncio
async def test_stop_after_the_owner_delivered_never_streams_a_ghost_reply(
    session_env,
):
    """The owner already delivered; the CLI then runs a continuation that
    opens with the injected message. No status flip, and what reaches the
    thread is the honest line — not a reply to a message nobody sent."""
    fake = FakeClient(auto_replies=[[_assistant("No."), _result("")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    replies: list[str] = []
    strays: list[str] = []
    partials: list[str] = []
    await mgr.submit_turn(store, _task(19), "ask", "SYS", context_prompt="CTX",
                          on_turn_complete=replies.append,
                          on_partial=partials.append,
                          on_stray_turn=strays.append)
    await _drain(mgr, 19)
    assert replies == [""] and partials == ["No."]  # all of it streamed
    fake.feed(_user(INJECTED), _assistant(RECOVERY), _result(RECOVERY))
    await _wait_for(lambda: strays)
    await _drain(mgr, 19)
    assert strays == [es.CLASSIFIER_STOP_NOTE]
    assert RECOVERY not in partials
    assert replies == [""]  # the owner is not delivered twice
    assert "done" not in _statuses(store, 19)


@pytest.mark.asyncio
async def test_the_next_turn_after_a_stop_attributes_normally(session_env):
    """Parity: the stop flag is per-turn — the next dispatched turn streams
    and delivers its own reply untouched."""
    fake = NoEchoClient(auto_replies=[
        [_user(INJECTED), _assistant(RECOVERY), _result(RECOVERY)],
        [_assistant("answer two"), _result("")],
    ])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    replies: list[str] = []
    await mgr.submit_turn(store, _task(22), "one", "SYS", context_prompt="CTX",
                          on_turn_complete=replies.append)
    await _drain(mgr, 22)
    await mgr.submit_turn(store, _task(22), "two", "SYS",
                          on_turn_complete=replies.append)
    await _drain(mgr, 22)
    assert replies == [es.CLASSIFIER_STOP_NOTE, "answer two"]


@pytest.mark.asyncio
async def test_a_real_unmatched_user_message_is_still_a_stray(session_env):
    """Parity: only the CLI's classifier head is special. Any other
    unmatched boundary message (a task-notification) still opens an unowned
    stray turn whose text is delivered as before."""
    fake = FakeClient(auto_replies=[[_assistant("A"), _result("")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    replies: list[str] = []
    strays: list[str] = []
    await mgr.submit_turn(store, _task(24), "ask", "SYS", context_prompt="CTX",
                          on_turn_complete=replies.append,
                          on_stray_turn=strays.append)
    await _drain(mgr, 24)
    fake.feed(
        _user("<task-notification>job done. Quote: Your response above was "
              "stopped by a safety classifier</task-notification>"),
        _assistant("The job finished."), _result(""),
    )
    await _wait_for(lambda: strays)
    assert strays == ["The job finished."]
    assert replies == ["A"]


def test_detector_matches_only_the_head():
    assert es.SessionManager._is_classifier_stop(_user(INJECTED))
    assert es.SessionManager._is_classifier_stop(
        UserMessage(content=[TextBlock(text="  " + INJECTED)]))
    assert not es.SessionManager._is_classifier_stop(
        _user("please tell me: " + INJECTED))
    assert not es.SessionManager._is_classifier_stop(_user(""))
