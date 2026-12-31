"""A compacting turn LABELS its status row instead of freezing.

A thread sat for three minutes on a frozen status
row with no beats — the CLI was auto-compacting context, which emits nothing
on the stream, so the drain had no message to re-render the row from and the
turn looked dead from Avery's phone. The PreCompact hook now tells the session
layer, which writes "Compacting context (step N · elapsed) — …" into the
CURRENT turn's row. These tests pin each link of that chain.
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from claude_agent_sdk import ToolUseBlock, AssistantMessage, ResultMessage  # noqa: E402

import neo.web.neo_session as es  # noqa: E402
from neo.core import engine  # noqa: E402

from neo.web.tests.test_neo_session import FakeClient, FakeStore, _task  # noqa: E402


def _precompact_hook(options):
    hooks = getattr(options, "hooks", None) or {}
    matchers = hooks.get("PreCompact") or []
    assert matchers, "PreCompact hook must be registered"
    return matchers[0].hooks[0]


def _tool(name: str) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolUseBlock(id="t1", name=name, input={"command": "ls"})],
        model="test-model",
    )


def _result(text: str = "done") -> ResultMessage:
    return ResultMessage(
        subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
        num_turns=1, session_id="s", result=text,
    )


# --------------------------------------------------------------------------- #
# engine seam                                                                  #
# --------------------------------------------------------------------------- #

def test_on_compact_registers_the_hook_even_with_compaction_policy_off(monkeypatch, tmp_path):
    """The CLI compacts whether or not OUR recycle policy is on — the label
    must not depend on ECHO_CONTEXT_COMPACT."""
    monkeypatch.delenv("ECHO_CONTEXT_COMPACT", raising=False)
    seen = []
    opts = engine.build_claude_options(
        workspace=tmp_path, system_job="triage", persistent=True, on_compact=seen.append,
    )
    hook = _precompact_hook(opts)
    out = asyncio.run(hook({"trigger": "auto"}, None, None))
    assert out == {}  # never a decision — compaction proceeds untouched
    assert seen == ["auto"]


def test_no_callback_and_policy_off_registers_nothing(monkeypatch, tmp_path):
    monkeypatch.delenv("ECHO_CONTEXT_COMPACT", raising=False)
    opts = engine.build_claude_options(workspace=tmp_path, system_job="triage", persistent=True)
    assert not (getattr(opts, "hooks", None) or {}).get("PreCompact")


def test_a_raising_callback_never_fails_the_hook(tmp_path):
    def boom(_trigger):
        raise RuntimeError("status write failed")

    hook = engine._precompact_logger(7, boom)
    assert asyncio.run(hook({"trigger": "auto"}, None, None)) == {}


# --------------------------------------------------------------------------- #
# session layer                                                                #
# --------------------------------------------------------------------------- #

@pytest.fixture()
def session_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.delenv("ECHO_CONTEXT_COMPACT", raising=False)
    monkeypatch.setattr(
        es, "_workspace_for",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    return tmp_path


async def _until(pred, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never held")


@pytest.mark.asyncio
async def test_compaction_mid_turn_labels_the_live_status_row(session_env):
    fake = FakeClient()  # no scripted reply: the turn stays open mid-run
    made = []

    def factory(options):
        made.append(options)
        return fake

    mgr = es.SessionManager(client_factory=factory)
    beats: list[str] = []
    await mgr.submit_turn(
        FakeStore(), _task(3687), "debug the filter", "SP",
        context_prompt="ctx", on_progress=beats.append,
    )
    fake.feed(_tool("Bash"))
    await _until(lambda: any("Working" in b for b in beats))

    # The CLI starts compacting: the hook the SESSION wired fires.
    await _precompact_hook(made[0])({"trigger": "auto"}, None, None)

    last = beats[-1]
    assert last.startswith("⏳ Compacting context (step 1 · "), last
    assert "resumes on its own" in last

    # The next real event re-renders the row as usual — nothing to clear.
    fake.feed(_tool("Read"))
    await _until(lambda: beats[-1].startswith("⏳ Working — step 2"))
    fake.feed(_result("done"))
    await _until(lambda: mgr.sessions[3687].current is None)


@pytest.mark.asyncio
async def test_compaction_between_turns_writes_nothing(session_env):
    fake = FakeClient(auto_replies=[[_result("hi")]])
    made = []
    mgr = es.SessionManager(client_factory=lambda o: (made.append(o), fake)[1])
    beats: list[str] = []
    await mgr.submit_turn(
        FakeStore(), _task(9), "hello", "SP", context_prompt="ctx",
        on_progress=beats.append,
    )
    await _until(lambda: mgr.sessions[9].state == "idle"
                 and mgr.sessions[9].current is None)
    before = list(beats)
    await _precompact_hook(made[0])({"trigger": "manual"}, None, None)
    assert beats == before
