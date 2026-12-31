"""Tests for the claude_agent_sdk-backed runner path.

Real failure being addressed (bugs/runner-claude-agent-sdk-migration.md):
the legacy ``claude --print`` subprocess does NOT load
claude.ai-hosted MCP connectors even when the same OAuth account has
them authed interactively. ``runner.run()`` now dispatches to the
``claude_agent_sdk.query()`` in-process backend when
``RUNNER_BACKEND=sdk`` so all 12 connectors load reliably.

These tests are unit tests on the dispatcher + a mocked SDK iterator.
We don't shell out to a real ``claude`` binary or hit the network —
the SDK module is monkey-patched per test with a canned async iterator
so the SDK→RunResult mapping can be asserted deterministically.
"""
from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest


from neo.core import runner  # noqa: E402


@pytest.fixture(autouse=True)
def _claude_code_fallback(monkeypatch):
    """This file unit-tests the SDK/CLI backend machinery itself.

    Since the kill-claude-code cutover those branches exist only behind the
    operator break-glass env; without it, decide() routes every Claude turn
    to the external Neo loop and none of the mocked paths fire.
    """
    monkeypatch.setenv("ECHO_CLAUDE_CODE_FALLBACK", "1")


# --------------------------------------------------------------------------- #
# Fake SDK message types — shape-compatible with claude_agent_sdk             #
# --------------------------------------------------------------------------- #
# The runner's _drain_sdk_query uses isinstance() on the real SDK classes,
# so we patch the SDK imports inside _drain_sdk_query to point at these
# fakes. Test-only — no real SDK runtime is touched.

@dataclass
class FakeTextBlock:
    text: str


@dataclass
class FakeToolUseBlock:
    id: str
    name: str
    input: dict


@dataclass
class FakeAssistantMessage:
    content: list


@dataclass
class FakeSystemMessage:
    subtype: str
    data: dict


@dataclass
class FakeResultMessage:
    subtype: str = "success"
    is_error: bool = False
    session_id: str = ""
    result: str | None = ""
    errors: list | None = None


def _patch_sdk_module(events: list[Any]):
    """Return a contextmanager-ish patch that makes the runner's
    in-function ``from claude_agent_sdk import …`` resolve to our fakes
    AND replaces ``query()`` with an async iterator over ``events``.

    Returns a list of ``patch`` objects the caller wraps with ExitStack
    so each test can compose its own setup.
    """
    async def fake_query(*, prompt, options):  # noqa: ARG001
        for evt in events:
            yield evt

    # The runner imports inside _drain_sdk_query and _build_sdk_options.
    # Patching the module-level claude_agent_sdk symbols is the cleanest
    # way to inject fakes — sys.modules['claude_agent_sdk'] is already
    # the real package, so we patch attributes on it.
    import claude_agent_sdk as real_sdk

    return [
        patch.object(real_sdk, "AssistantMessage", FakeAssistantMessage),
        patch.object(real_sdk, "SystemMessage", FakeSystemMessage),
        patch.object(real_sdk, "ResultMessage", FakeResultMessage),
        patch.object(real_sdk, "TextBlock", FakeTextBlock),
        patch.object(real_sdk, "ToolUseBlock", FakeToolUseBlock),
        patch.object(real_sdk, "query", fake_query),
    ]


# --------------------------------------------------------------------------- #
# Acceptance criterion 1: SDK path returns final_text + tool_calls            #
# --------------------------------------------------------------------------- #

def test_sdk_path_returns_final_text_and_tool_calls(tmp_path, monkeypatch):
    """A successful SDK run must populate RunResult.final_text from the
    terminal ResultMessage and RunResult.tool_calls from each
    AssistantMessage's ToolUseBlocks — matches the legacy CLI contract."""
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    events = [
        FakeSystemMessage(
            subtype="init",
            data={
                "session_id": "sess-abc",
                "mcp_servers": [
                    {"name": "claude.ai Gmail", "status": "connected"},
                ],
            },
        ),
        FakeAssistantMessage(content=[
            FakeToolUseBlock(
                id="t1", name="mcp__claude_ai_Gmail__search_threads",
                input={"q": "from:acme"},
            ),
        ]),
        FakeAssistantMessage(content=[
            FakeTextBlock(text="Drafted the reply."),
        ]),
        FakeResultMessage(
            subtype="success", is_error=False,
            session_id="sess-abc", result="Drafted the reply to Acme.",
        ),
    ]
    patches = _patch_sdk_module(events)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = runner.run(system_job="triage", prompt="hi", workspace=tmp_path)

    assert result.error is None, f"unexpected error: {result.error}"
    assert result.final_text == "Drafted the reply."
    assert result.session_id == "sess-abc"
    assert len(result.tool_calls) == 1
    assert result.tool_calls[0]["name"] == "mcp__claude_ai_Gmail__search_threads"
    assert result.tool_calls[0]["id"] == "t1"


# --------------------------------------------------------------------------- #
# Acceptance criterion 2: SDK MCP visibility                                  #
# --------------------------------------------------------------------------- #

def test_sdk_path_does_not_starve_when_mcp_servers_populated(tmp_path, monkeypatch):
    """When the SDK init reports a non-empty mcp_servers list,
    ``mcp_starved`` must stay False — this is the success signal that
    the migration's core failure mode is fixed (12 connectors load,
    not zero)."""
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    mcps = [
        {"name": "claude.ai Gmail", "status": "connected"},
        {"name": "claude.ai Superhuman", "status": "connected"},
        {"name": "claude.ai ClickUp", "status": "connected"},
        {"name": "claude.ai Notion", "status": "connected"},
        {"name": "claude.ai Read.AI", "status": "connected"},
        {"name": "claude.ai Slack", "status": "connected"},
        {"name": "claude.ai Webflow", "status": "connected"},
        {"name": "claude.ai Figma", "status": "connected"},
        {"name": "claude.ai HubSpot", "status": "connected"},
        {"name": "claude.ai Google_Calendar", "status": "connected"},
        {"name": "claude.ai Google_Drive", "status": "connected"},
        {"name": "claude.ai Intuit_QuickBooks", "status": "connected"},
    ]
    events = [
        FakeSystemMessage(
            subtype="init",
            data={"session_id": "s1", "mcp_servers": mcps},
        ),
        FakeResultMessage(session_id="s1", result="done"),
    ]
    patches = _patch_sdk_module(events)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = runner.run(system_job="triage", prompt="status", workspace=tmp_path)

    assert result.mcp_starved is False, (
        "12 connectors reported as connected at init; mcp_starved must "
        "stay False — flipping True would (a) misrepresent the SDK's "
        "actual loadout and (b) trigger downstream retry paths that "
        "the SDK is supposed to make unnecessary"
    )


def test_sdk_path_flags_starvation_when_mcp_servers_empty(tmp_path, monkeypatch):
    """If the SDK ever DOES come up with zero MCPs (e.g. transient
    claude.ai connector outage), the mcp_starved flag must flip so
    monitoring can detect it — same contract as the CLI path."""
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    events = [
        FakeSystemMessage(subtype="init", data={"session_id": "s", "mcp_servers": []}),
        FakeResultMessage(session_id="s", result=""),
    ]
    patches = _patch_sdk_module(events)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = runner.run(system_job="triage", prompt="x", workspace=tmp_path)
    assert result.mcp_starved is True


def test_a_resume_without_connectors_is_kept(tmp_path, monkeypatch):
    """No turn has connectors, so their absence must not cost the conversation."""
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    calls = {"n": 0}

    async def fake_query(*, prompt, options):  # noqa: ARG001
        calls["n"] += 1
        assert options.strict_mcp_config is True
        yield FakeSystemMessage(subtype="init", data={"session_id": "mine", "mcp_servers": []})
        yield FakeAssistantMessage(content=[FakeTextBlock(text="Here is your mail.")])
        yield FakeResultMessage(session_id="mine", result="Here is your mail.")

    import claude_agent_sdk as real_sdk
    from contextlib import ExitStack
    with ExitStack() as es:
        es.enter_context(patch.object(real_sdk, "AssistantMessage", FakeAssistantMessage))
        es.enter_context(patch.object(real_sdk, "SystemMessage", FakeSystemMessage))
        es.enter_context(patch.object(real_sdk, "ResultMessage", FakeResultMessage))
        es.enter_context(patch.object(real_sdk, "TextBlock", FakeTextBlock))
        es.enter_context(patch.object(real_sdk, "ToolUseBlock", FakeToolUseBlock))
        es.enter_context(patch.object(real_sdk, "query", fake_query))
        result = runner.run(system_job="triage", prompt="x", workspace=tmp_path,
                            session_uuid="mine", resume=True)
    assert calls["n"] == 1 and result.final_text == "Here is your mail."
    assert result.session_id == "mine"


def test_sdk_resume_connected_with_tools_does_not_retry(tmp_path, monkeypatch):
    """Negative control: a resume whose init carries a non-empty mcp_servers
    list AND at least one mcp__ tool is healthy — it must NOT abort or retry,
    otherwise the broadened check would force a needless fresh session every
    turn."""
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    calls = {"n": 0}

    async def fake_query(*, prompt, options):  # noqa: ARG001
        calls["n"] += 1
        yield FakeSystemMessage(subtype="init", data={
            "session_id": "healthy-resume",
            "tools": ["Bash", "mcp__claude_ai_Gmail__search_threads"],
            "mcp_servers": [{"name": "claude.ai Gmail", "status": "connected"}],
        })
        yield FakeResultMessage(session_id="healthy-resume", result="ok")

    import claude_agent_sdk as real_sdk
    from contextlib import ExitStack
    with ExitStack() as es:
        es.enter_context(patch.object(real_sdk, "AssistantMessage", FakeAssistantMessage))
        es.enter_context(patch.object(real_sdk, "SystemMessage", FakeSystemMessage))
        es.enter_context(patch.object(real_sdk, "ResultMessage", FakeResultMessage))
        es.enter_context(patch.object(real_sdk, "TextBlock", FakeTextBlock))
        es.enter_context(patch.object(real_sdk, "ToolUseBlock", FakeToolUseBlock))
        es.enter_context(patch.object(real_sdk, "query", fake_query))
        result = runner.run(
            system_job="triage", prompt="x", workspace=tmp_path,
            session_uuid="healthy-resume", resume=True,
        )

    assert calls["n"] == 1, "healthy resume must not retry"
    assert result.mcp_starved is False
    assert result.session_id == "healthy-resume"


def test_sdk_fresh_starved_does_not_retry(tmp_path, monkeypatch):
    """A FRESH (non-resume) session that comes up starved must NOT trigger
    the fresh-retry loop — there's nothing to recover to, and looping would
    burn turns. It flags mcp_starved for monitoring and returns as-is.
    """
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    calls = {"n": 0}

    async def fake_query(*, prompt, options):  # noqa: ARG001
        calls["n"] += 1
        yield FakeSystemMessage(subtype="init",
                                data={"session_id": "s", "mcp_servers": []})
        yield FakeResultMessage(session_id="s", result="")

    import claude_agent_sdk as real_sdk
    from contextlib import ExitStack
    with ExitStack() as es:
        es.enter_context(patch.object(real_sdk, "AssistantMessage", FakeAssistantMessage))
        es.enter_context(patch.object(real_sdk, "SystemMessage", FakeSystemMessage))
        es.enter_context(patch.object(real_sdk, "ResultMessage", FakeResultMessage))
        es.enter_context(patch.object(real_sdk, "TextBlock", FakeTextBlock))
        es.enter_context(patch.object(real_sdk, "ToolUseBlock", FakeToolUseBlock))
        es.enter_context(patch.object(real_sdk, "query", fake_query))
        result = runner.run(system_job="triage", prompt="x", workspace=tmp_path)  # resume defaults False

    assert calls["n"] == 1, "fresh starved session must not retry"
    assert result.mcp_starved is True


# --------------------------------------------------------------------------- #
# Acceptance criterion 3: Fallback to CLI when RUNNER_BACKEND=cli             #
# --------------------------------------------------------------------------- #

def test_run_dispatches_to_cli_when_backend_is_cli(tmp_path, monkeypatch):
    """RUNNER_BACKEND=cli must route to the legacy run_claude path —
    that's the explicit escape hatch in the ticket for the bake period."""
    monkeypatch.setenv("RUNNER_BACKEND", "cli")
    called: dict[str, Any] = {}

    def fake_run_claude(**kwargs):
        called.update(kwargs)
        return runner.RunResult(final_text="cli-path-took-it", session_id="cli-sid")

    monkeypatch.setattr(runner, "run_claude", fake_run_claude)
    # Also block the SDK path so a misroute would crash loudly instead
    # of silently passing.
    monkeypatch.setattr(runner, "_run_via_sdk", lambda **kw: pytest.fail(
        "SDK path was called with RUNNER_BACKEND=cli"))

    result = runner.run(system_job="triage", prompt="hi", workspace=tmp_path, session_uuid="u1")
    assert result.final_text == "cli-path-took-it"
    assert called["session_uuid"] == "u1"


def test_run_dispatches_to_sdk_when_backend_is_sdk(tmp_path, monkeypatch):
    """RUNNER_BACKEND=sdk routes to _run_via_sdk and bypasses the
    subprocess path entirely."""
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    called: dict[str, Any] = {}

    def fake_sdk(**kwargs):
        called.update(kwargs)
        return runner.RunResult(final_text="sdk-path-took-it")

    monkeypatch.setattr(runner, "_run_via_sdk", fake_sdk)
    monkeypatch.setattr(runner, "run_claude", lambda **kw: pytest.fail(
        "CLI path was called with RUNNER_BACKEND=sdk"))

    result = runner.run(system_job="triage", prompt="x", workspace=tmp_path)
    assert result.final_text == "sdk-path-took-it"


def test_run_backend_kwarg_overrides_env(tmp_path, monkeypatch):
    """Explicit backend= must override the env var (so SDK-path tests
    can opt in without polluting other tests)."""
    monkeypatch.setenv("RUNNER_BACKEND", "cli")
    monkeypatch.setattr(
        runner, "_run_via_sdk",
        lambda **kw: runner.RunResult(final_text="sdk-via-kwarg"),
    )
    monkeypatch.setattr(runner, "run_claude", lambda **kw: pytest.fail(
        "CLI path was called but backend=sdk was passed explicitly"))
    result = runner.run(system_job="triage", prompt="x", workspace=tmp_path, backend="sdk")
    assert result.final_text == "sdk-via-kwarg"


def test_run_default_backend_is_sdk(tmp_path, monkeypatch):
    """Per ticket: default is sdk on prod (the Slack service env sets
    it explicitly; an unset env should still take the SDK path so a
    forgotten config doesn't silently revert to the broken CLI)."""
    monkeypatch.delenv("RUNNER_BACKEND", raising=False)
    monkeypatch.setattr(
        runner, "_run_via_sdk",
        lambda **kw: runner.RunResult(final_text="sdk-default"),
    )
    monkeypatch.setattr(runner, "run_claude", lambda **kw: pytest.fail(
        "CLI path taken when RUNNER_BACKEND was unset; default must be sdk"))
    result = runner.run(system_job="triage", prompt="x", workspace=tmp_path)
    assert result.final_text == "sdk-default"


# --------------------------------------------------------------------------- #
# Acceptance criterion 4: Streaming tool_call events fire on_tool_call        #
# --------------------------------------------------------------------------- #

def test_sdk_path_fires_on_tool_call_callback(tmp_path, monkeypatch):
    """The on_tool_call callback must fire for each ToolUseBlock as
    they stream in — bg_task_runner uses this for heartbeats and the
    Slack progress posts; regressing it would silence those."""
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    captured: list[dict] = []

    def on_tc(tc):
        captured.append(tc)

    events = [
        FakeSystemMessage(subtype="init", data={"session_id": "s", "mcp_servers": [{"name": "x"}]}),
        FakeAssistantMessage(content=[
            FakeToolUseBlock(id="a", name="ToolSearch", input={"q": "gmail"}),
        ]),
        FakeAssistantMessage(content=[
            FakeToolUseBlock(
                id="b", name="mcp__claude_ai_Gmail__list_drafts", input={},
            ),
        ]),
        FakeResultMessage(session_id="s", result="ok"),
    ]
    patches = _patch_sdk_module(events)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = runner.run(
            system_job="triage", prompt="check inbox", workspace=tmp_path, on_tool_call=on_tc,
        )

    assert len(captured) == 2
    assert captured[0]["name"] == "ToolSearch"
    assert captured[1]["name"] == "mcp__claude_ai_Gmail__list_drafts"
    assert len(result.tool_calls) == 2


def test_sdk_path_fires_on_text_chunk_callback(tmp_path, monkeypatch):
    """Streaming text chunks must fire on_text_chunk for live-mirror
    use cases (Slack typing indicator equivalents)."""
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    chunks: list[str] = []

    events = [
        FakeSystemMessage(subtype="init", data={"session_id": "s", "mcp_servers": [{"name": "x"}]}),
        FakeAssistantMessage(content=[FakeTextBlock(text="hello ")]),
        FakeAssistantMessage(content=[FakeTextBlock(text="world")]),
        FakeResultMessage(session_id="s", result="hello world"),
    ]
    patches = _patch_sdk_module(events)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        runner.run(
            system_job="triage", prompt="say hi", workspace=tmp_path,
            on_text_chunk=lambda t: chunks.append(t),
        )

    assert chunks == ["hello ", "world"]


# --------------------------------------------------------------------------- #
# Resume / session id semantics                                               #
# --------------------------------------------------------------------------- #

def test_sdk_options_pass_resume_session_uuid(tmp_path):
    """The SDK options builder must thread session_uuid into the resume=
    kwarg when resume=True. Ticket mapping: --resume <uuid> →
    options.resume (NOT options.session_id, which is for new sessions)."""
    opts = runner._build_sdk_options(
        system_job="triage", session_uuid="sess-XYZ", resume=True,
        extra_flags=None, workspace=tmp_path,
    )
    assert getattr(opts, "resume", None) == "sess-XYZ"
    assert getattr(opts, "session_id", None) is None


def test_sdk_options_pin_new_session_id_when_not_resuming(tmp_path):
    """resume=False but a UUID provided → options.session_id pins the
    fresh session id so the caller can resume it next turn. Matches the
    legacy --session-id behavior."""
    opts = runner._build_sdk_options(
        system_job="triage", session_uuid="fresh-uuid", resume=False,
        extra_flags=None, workspace=tmp_path,
    )
    assert getattr(opts, "session_id", None) == "fresh-uuid"
    assert getattr(opts, "resume", None) is None


def test_sdk_options_translate_append_system_prompt(tmp_path):
    """--append-system-prompt VALUE in extra_flags → SDK preset with
    append=VALUE. Voice + Slack callers pass the system prompt this way."""
    opts = runner._build_sdk_options(
        system_job="triage", session_uuid=None, resume=False,
        extra_flags=["--append-system-prompt", "you are Neo"],
        workspace=tmp_path,
    )
    sp = getattr(opts, "system_prompt", None)
    assert isinstance(sp, dict)
    assert sp.get("type") == "preset"
    assert sp.get("preset") == "claude_code"
    assert sp.get("append") == "you are Neo"


def test_sdk_options_strip_oauth_token_from_env(tmp_path, monkeypatch):
    """The SDK path must strip CLAUDE_CODE_OAUTH_TOKEN from the env it
    hands to the spawned helper for the same reason the CLI path does —
    env-var auth bypasses the file-based session that holds the
    claude.ai connector grants. Without this strip, the SDK would
    inherit the env var and we'd repeat the 8h debugging cycle from
    before, where ALL connectors came back empty."""
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "leaked-token-should-be-stripped")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "sends-so-it-is-withheld")
    monkeypatch.setenv("NEO_SOME_SETTING", "should-pass-through")
    opts = runner._build_sdk_options(
        system_job="triage", session_uuid=None, resume=False,
        extra_flags=None, workspace=tmp_path,
    )
    env = getattr(opts, "env", {}) or {}
    # BLANKED, not merely absent: the SDK merges options.env over
    # the parent's os.environ, so an absent key lets the leaked token through
    # while an empty value overrides it.
    assert env.get("CLAUDE_CODE_OAUTH_TOKEN", None) == "", (
        "CLAUDE_CODE_OAUTH_TOKEN must be stripped from SDK env — see "
        "test_oauth_token_env_strip.py for the failure history"
    )
    # A key that sends stays with the service too.
    assert env.get("SLACK_BOT_TOKEN") == ""
    # And surgical: other vars pass through.
    assert env.get("NEO_SOME_SETTING", "should-pass-through") == "should-pass-through"


# --------------------------------------------------------------------------- #
# Error surface                                                               #
# --------------------------------------------------------------------------- #

def test_sdk_path_surfaces_result_message_errors(tmp_path, monkeypatch):
    """An is_error=True ResultMessage must populate RunResult.error so
    callers (bg_task_runner._post_completion, bot.py) take the same
    error branches they take for CLI failures."""
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    events = [
        FakeSystemMessage(subtype="init", data={"session_id": "s", "mcp_servers": [{"name": "x"}]}),
        FakeResultMessage(
            subtype="error", is_error=True, session_id="s",
            result=None, errors=["rate limited"],
        ),
    ]
    patches = _patch_sdk_module(events)
    with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
        result = runner.run(system_job="triage", prompt="x", workspace=tmp_path)
    assert result.error and "rate limited" in result.error


def test_sdk_path_timeout_sets_error(tmp_path, monkeypatch):
    """A long-running SDK iterator must time out at timeout_sec and
    surface the deadline as result.error — matches the CLI path's
    'claude run exceeded Ns timeout' contract."""
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")

    async def slow_query(*, prompt, options):  # noqa: ARG001
        await asyncio.sleep(2.0)
        yield FakeResultMessage(session_id="s", result="never reached")

    import claude_agent_sdk as real_sdk
    with patch.object(real_sdk, "query", slow_query), \
            patch.object(real_sdk, "AssistantMessage", FakeAssistantMessage), \
            patch.object(real_sdk, "SystemMessage", FakeSystemMessage), \
            patch.object(real_sdk, "ResultMessage", FakeResultMessage), \
            patch.object(real_sdk, "TextBlock", FakeTextBlock), \
            patch.object(real_sdk, "ToolUseBlock", FakeToolUseBlock):
        result = runner.run(system_job="triage", prompt="hangs", workspace=tmp_path, timeout_sec=1)

    assert result.error and "exceeded" in result.error and "timeout" in result.error


# --------------------------------------------------------------------------- #
# Helper: --append-system-prompt extraction                                   #
# --------------------------------------------------------------------------- #

def test_split_system_prompt_extracts_value():
    sp, rest = runner._split_system_prompt_from_flags(
        ["--append-system-prompt", "hi there"]
    )
    assert sp == "hi there"
    assert rest == []


def test_split_system_prompt_handles_none():
    sp, rest = runner._split_system_prompt_from_flags(None)
    assert sp is None
    assert rest == []


def test_split_system_prompt_preserves_unknown_flags():
    sp, rest = runner._split_system_prompt_from_flags(
        ["--append-system-prompt", "x", "--other", "y"]
    )
    assert sp == "x"
    assert rest == ["--other", "y"]


# --------------------------------------------------------------------------- #
# Regression: resume crash falls back to fresh session                        #
# The failure (a voice call): bg_task tried to resume a session that          #
# didn't exist in ~/.claude/projects/; the SDK exited with                    #
# "No conversation found with session ID: ..." and the entire                 #
# voice bg_task crashed silently. Fix: catch the resume failure and retry     #
# once with resume=False (fresh session).                                     #
# --------------------------------------------------------------------------- #

def test_sdk_resume_crash_falls_back_to_fresh_session(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    import claude_agent_sdk as real_sdk

    call_count = {"n": 0}

    async def flaky_query(*, prompt, options):  # noqa: ARG001
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise real_sdk.ProcessError(  # type: ignore[attr-defined]
                "Command failed with exit code 1 (exit code: 1)\n"
                "Error output: No conversation found with session ID: 016ff1ab",
                exit_code=1,
            )
        # Second (fresh) attempt: succeed with a fresh session id
        yield FakeSystemMessage(
            subtype="init",
            data={"session_id": "fresh-sess", "mcp_servers": [{"x": "y"}]},
        )
        yield FakeResultMessage(
            subtype="success", session_id="fresh-sess",
            result="recovered after fresh restart",
        )

    with (
        patch.object(real_sdk, "AssistantMessage", FakeAssistantMessage),
        patch.object(real_sdk, "SystemMessage", FakeSystemMessage),
        patch.object(real_sdk, "ResultMessage", FakeResultMessage),
        patch.object(real_sdk, "TextBlock", FakeTextBlock),
        patch.object(real_sdk, "ToolUseBlock", FakeToolUseBlock),
        patch.object(real_sdk, "query", flaky_query),
    ):
        result = runner._run_via_sdk(
            system_job="triage",
            prompt="check the Acme proposal",
            workspace=tmp_path,
            session_uuid="11111111-1111-1111-1111-111111111111",
            resume=True,
        )

    assert call_count["n"] == 2, "fresh-session retry must fire on resume crash"
    assert result.final_text == "recovered after fresh restart"
    assert result.session_id == "fresh-sess"
    assert not result.error, f"fresh retry should clear error, got {result.error!r}"


def test_sdk_no_retry_when_resume_false(tmp_path, monkeypatch):
    """If we were NOT resuming, a crash is a real crash — don't blindly retry
    (would mask genuine errors and double the latency on every failed call)."""
    monkeypatch.setenv("RUNNER_BACKEND", "sdk")
    import claude_agent_sdk as real_sdk

    call_count = {"n": 0}

    async def always_crash(*, prompt, options):  # noqa: ARG001
        call_count["n"] += 1
        raise real_sdk.ProcessError(  # type: ignore[attr-defined]
            "Command failed with exit code 1 (exit code: 1)", exit_code=1,
        )
        yield  # noqa: PIE790 — keep async-iter shape

    with (
        patch.object(real_sdk, "AssistantMessage", FakeAssistantMessage),
        patch.object(real_sdk, "SystemMessage", FakeSystemMessage),
        patch.object(real_sdk, "ResultMessage", FakeResultMessage),
        patch.object(real_sdk, "TextBlock", FakeTextBlock),
        patch.object(real_sdk, "ToolUseBlock", FakeToolUseBlock),
        patch.object(real_sdk, "query", always_crash),
    ):
        result = runner._run_via_sdk(
            system_job="triage",
            prompt="hi", workspace=tmp_path, resume=False,
        )

    assert call_count["n"] == 1, "must not retry when resume=False"
    assert result.error and "crashed" in result.error
