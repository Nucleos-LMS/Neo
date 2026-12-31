"""Mid-turn activity line (Lane 5.1): the thread shows what Neo is doing
RIGHT NOW — current tool call with its argument, step count, elapsed time —
updated the moment a tool call starts, replaced by the final message.

Unit half covers neo.core.activity_line (describe/scrub/format); the
integration half drives the real drain loop with the shared FakeClient and
asserts what actually reaches the progress channel.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT), str(Path(__file__).parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo.web.neo_session as es  # noqa: E402
from neo.core.activity_line import (  # noqa: E402
    ActivityLine,
    DETAIL_MAX,
    describe_tool,
    pretty_tool_name,
)

from claude_agent_sdk import AssistantMessage, TextBlock, ToolUseBlock  # noqa: E402

# Shared fakes live with the session tests — one FakeClient, not two that
# drift apart. Fixtures are NOT importable, so session_env is redefined below.
from test_neo_session import (  # noqa: E402
    FakeClient,
    FakeStore,
    _assistant,
    _drain,
    _result,
    _task,
)


@pytest.fixture()
def session_env(monkeypatch, tmp_path):
    """Flag on + workspaces under tmp_path (never touch the live dirs)."""
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setattr(
        es, "_workspace_for",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    return tmp_path


def _tool_call(name: str, tool_input: dict | None = None) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolUseBlock(id="t1", name=name, input=tool_input or {})],
        model="test-model",
    )


# --------------------------------------------------------------------------- #
# describe_tool: the argument the human cares about, never the input dump      #
# --------------------------------------------------------------------------- #

def test_read_shows_a_shortened_path():
    label = describe_tool("Read", {"file_path": "/srv/anyrepo/neo/web/neo_session.py"})
    assert label == "Read: web/neo_session.py"


def test_bash_prefers_the_description_over_the_command():
    label = describe_tool(
        "Bash", {"command": "git status --porcelain", "description": "Show tree status"}
    )
    assert label == "Bash: Show tree status"


def test_bash_falls_back_to_the_command_first_line():
    label = describe_tool("Bash", {"command": "git status\n&& rm nothing"})
    assert label == "Bash: git status"


def test_webfetch_shows_the_url_and_unknown_tools_show_the_bare_name():
    assert describe_tool("WebFetch", {"url": "https://example.com/x"}) == \
        "WebFetch: https://example.com/x"
    assert describe_tool("SomethingNew", {"whatever": "ignored"}) == "SomethingNew"
    assert describe_tool("Read", None) == "Read"


def test_mcp_names_are_prettified():
    assert pretty_tool_name("mcp__claude_ai_Gmail__search_threads") == \
        "Gmail search threads"
    label = describe_tool("mcp__claude_ai_Gmail__search_threads", {"query": "x"})
    assert label == "Gmail search threads"


def test_tool_detail_is_scrubbed_and_capped():
    # A Bash command carrying a Slack token must never reach the thread.
    token = "xoxb-" + "1234567890" * 2
    label = describe_tool("Bash", {"command": f"curl -H 'Authorization: {token}'"})
    assert token not in label
    assert "Bash:" in label

    long = describe_tool("Grep", {"pattern": "a" * 500})
    # "Grep: " prefix + capped detail — nothing near the raw 500 chars.
    assert len(long) <= len("Grep: ") + DETAIL_MAX


# --------------------------------------------------------------------------- #
# ActivityLine: steps + clock + current line                                    #
# --------------------------------------------------------------------------- #

def test_steps_count_tool_calls_and_show_in_the_line():
    act = ActivityLine(now=100.0)
    assert act.line(now=105.0) == "5s — thinking"  # no step prefix before a tool
    first = act.on_tool("Read", {"file_path": "/a/b/c.py"}, now=130.0)
    assert first == "step 1 · 30s — Read: b/c.py"
    second = act.on_tool("Bash", {"command": "ls"}, now=230.0)
    assert second == "step 2 · 2m 10s — Bash: ls"


def test_text_updates_the_doing_line_but_not_the_step_count():
    act = ActivityLine(now=0.0)
    act.on_tool("Bash", {"command": "ls"}, now=1.0)
    line = act.on_text("Checking the gate output now\nsecond line", now=2.0)
    # the model's own words are posted as a message; the line never repeats them
    assert line == "step 1 · 2s — writing a reply"


def test_elapsed_formats_hours():
    act = ActivityLine(now=0.0)
    assert act.line(now=3900.0) == "1h 05m — thinking"


# --------------------------------------------------------------------------- #
# Drain-loop integration: what actually reaches the progress channel           #
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_a_tool_call_emits_immediately_with_step_and_detail(session_env):
    """A new tool call must NOT wait for the interval tick: with the interval
    set absurdly high, the only way the line reaches the channel is the
    immediate-emit path (mutating that path away fails this test)."""
    fake = FakeClient(auto_replies=[[
        # The text block first: it absorbs the one free interval tick
        # (last_progress starts at 0.0), so the tool line below can ONLY
        # arrive through the immediate-emit path.
        _assistant("warming up"),
        _tool_call("Bash", {"command": "git status", "description": "Show tree status"}),
        _assistant("done looking"),
        _result("all clean"),
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=9999.0)
    store, lines = FakeStore(), []
    await mgr.submit_turn(
        store, _task(21), "hi", "SYS", context_prompt="CTX",
        on_progress=lines.append, on_turn_complete=lambda t: None,
    )
    await _drain(mgr, 21)

    tool_lines = [l for l in lines if "Bash: Show tree status" in l]
    assert tool_lines, f"no tool activity line reached the channel: {lines}"
    assert "step 1" in tool_lines[0]
    assert tool_lines[0].startswith("⏳ Working — ")


@pytest.mark.asyncio
async def test_step_count_resets_between_turns(session_env):
    """The counter is per-TURN: the second turn's first tool call says
    step 1 again, not step 2."""
    fake = FakeClient(auto_replies=[
        [_tool_call("Read", {"file_path": "/x/y.py"}), _result("ok")],
        [_tool_call("Grep", {"pattern": "needle"}), _result("ok")],
    ])
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=9999.0)
    store, lines = FakeStore(), []
    for prompt in ("first", "second"):
        await mgr.submit_turn(
            store, _task(22), prompt, "SYS", context_prompt="CTX",
            on_progress=lines.append, on_turn_complete=lambda t: None,
        )
        await _drain(mgr, 22)

    grep_lines = [l for l in lines if "Grep: needle" in l]
    assert grep_lines and "step 1" in grep_lines[0], lines


@pytest.mark.asyncio
async def test_progress_row_is_still_one_row_finalized_on_delivery(session_env):
    """The richer line keeps the existing contract: one rewritable
    kind='progress' row per turn, stamped Done when the reply lands."""
    fake = FakeClient(auto_replies=[[
        _tool_call("Bash", {"command": "ls"}),
        _assistant("the answer"),
        _result("the answer"),
    ]])
    mgr = es.SessionManager(client_factory=lambda o: fake, progress_interval=0.0)
    store = FakeStore()
    await mgr.submit_turn(store, _task(23), "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await _drain(mgr, 23)

    progress = [m for m in store.messages if m.get("kind") == "progress"]
    assert len(progress) == 1
    assert progress[0]["body"] == "✅ Done."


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
