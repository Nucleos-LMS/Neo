"""Layer 2 — claude_agent_sdk called for real (no mocks).

test_runner_sdk.py exhaustively covers the SDK→RunResult *mapping* with a
canned async iterator. This test closes the gap that mapping test can't:
that a REAL ``claude_agent_sdk.query()`` against the real backend actually
streams ToolUseBlocks. That is the exact thing the false-fixed
incident missed — the component "worked" in a mocked check while the live
path produced zero tool calls.

Forces a tool call with a deterministic ask ("run a bash echo"), so we can
assert ``≥1 tool call happened`` without depending on any external data
source being in a particular state.

Skips unless the SDK can authenticate (creds file or real token).
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from . import _util

MARKER = "phase3_sdk_marker_8421"


async def _drive(prompt: str, workspace: Path, timeout_sec: float = 120.0):
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ResultMessage,
        TextBlock,
        ToolUseBlock,
        query,
    )

    options = ClaudeAgentOptions(
        cwd=str(workspace),
        permission_mode="bypassPermissions",
    )

    tool_calls: list[dict] = []
    text_parts: list[str] = []
    final_text = ""
    errored: str | None = None

    async def _run():
        nonlocal final_text, errored
        async for evt in query(prompt=prompt, options=options):
            if isinstance(evt, AssistantMessage):
                for block in evt.content or []:
                    if isinstance(block, ToolUseBlock):
                        tool_calls.append({"name": block.name, "input": block.input})
                    elif isinstance(block, TextBlock):
                        text_parts.append(block.text)
            elif isinstance(evt, ResultMessage):
                final_text = (evt.result or "") or final_text
                if evt.is_error:
                    errored = "; ".join(str(e) for e in (evt.errors or [])) or "sdk error"

    await asyncio.wait_for(_run(), timeout=timeout_sec)
    return tool_calls, "".join(text_parts), final_text, errored


def test_real_sdk_query_makes_a_tool_call(tmp_path):
    _util.require_sdk_auth()

    prompt = (
        f"Use the Bash tool to run exactly: echo {MARKER}\n"
        "Then reply with only the command's output."
    )

    def _once():
        # A fresh workspace per attempt: a retry must not read the previous
        # attempt's leftovers and call that a pass.
        ws = tmp_path / f"attempt-{len(list(tmp_path.iterdir()))}"
        ws.mkdir()
        try:
            out = asyncio.run(_drive(prompt, ws))
        except BaseException as e:  # noqa: BLE001 — classified, then re-raised
            _util.raise_if_transient(e, context="SDK run")
            raise
        _util.raise_if_transient(out[3], context="SDK run")
        return out

    tool_calls, streamed_text, final_text, errored = _util.live_attempt(
        _once, context="test_real_sdk_query_makes_a_tool_call")

    assert errored is None, f"SDK run returned an error: {errored}"
    assert len(tool_calls) >= 1, (
        "real SDK run produced ZERO tool calls — this is the "
        "false-fixed failure mode: the component looks alive "
        "but never actually invokes a tool. Streamed text was: "
        f"{streamed_text!r}"
    )
    assert any("bash" in tc["name"].lower() for tc in tool_calls), (
        f"expected a Bash tool call; got {[tc['name'] for tc in tool_calls]!r}"
    )
    assert MARKER in (final_text + streamed_text), (
        f"echo output {MARKER!r} not reflected back; final_text={final_text!r}"
    )
    _util.assert_no_anti_patterns(final_text, context="SDK final_text")
