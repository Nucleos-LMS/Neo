"""Layer 2 — runner.run() end-to-end on the real SDK backend (no mocks).

test_runner_sdk.py drives runner.run() with a monkeypatched SDK. This
test drives the *real* backend through the public ``runner.run(...,
backend="sdk")`` entrypoint that bot.py / triage.py and the web session worker
all funnel through, and asserts the structured RunResult contract those
callers depend on:

  - final_text: non-empty str
  - tool_calls: list[dict] each with name / id / input
  - session_id: non-empty (so the next turn can --resume it)
  - mcp_starved / error: the health signals callers branch on

Skips unless the SDK can authenticate.
"""
from __future__ import annotations


import pytest

from . import _util

MARKER = "phase3_runner_marker_5310"


def test_runner_run_real_sdk_returns_structured_result(tmp_path):
    _util.require_sdk_auth()
    from neo.core import runner  # noqa: E402

    seen_tool_calls: list[dict] = []

    def _once():
        # Fresh workspace + callback list per attempt, so a retry never
        # inherits a half-finished run's state.
        ws = tmp_path / f"attempt-{len(list(tmp_path.iterdir()))}"
        ws.mkdir()
        seen: list[dict] = []
        try:
            res = runner.run(
                system_job="triage", prompt=(
                    f"Use the Bash tool to run exactly: echo {MARKER}\n"
                    "Then reply with only the command's output."
                ),
                workspace=ws,
                backend="sdk",
                timeout_sec=120,
                on_tool_call=seen.append,
            )
        except BaseException as e:  # noqa: BLE001 — classified, then re-raised
            _util.raise_if_transient(e, context="neo.core.runner.run")
            raise
        _util.raise_if_transient(res.error, context="neo.core.runner.run")
        return res, seen

    result, seen_tool_calls = _util.live_attempt(
        _once, context="test_runner_run_real_sdk_returns_structured_result")

    # ---- structured shape ------------------------------------------------
    assert isinstance(result, runner.RunResult)
    assert result.error is None, f"runner reported error: {result.error}"
    assert isinstance(result.final_text, str) and result.final_text.strip(), (
        "RunResult.final_text empty — callers post this to Slack / inject it "
        "into the live call; an empty string is a user-visible dead air"
    )
    assert isinstance(result.tool_calls, list)
    assert len(result.tool_calls) >= 1, (
        "real runner.run produced zero tool calls — see the false-fixed "
        "incident in bugs/test-framework-production-grade.md"
    )
    for tc in result.tool_calls:
        assert {"name", "id", "input"} <= set(tc), f"tool_call missing keys: {tc!r}"
    assert result.session_id, "RunResult.session_id empty — next turn can't --resume"

    # ---- the streaming callback fired in lockstep with tool_calls --------
    assert len(seen_tool_calls) == len(result.tool_calls), (
        "on_tool_call callback count diverged from RunResult.tool_calls; "
        "heartbeat/progress posts rely on this parity"
    )

    # ---- behavioural sanity ----------------------------------------------
    assert MARKER in result.final_text, (
        f"echo output {MARKER!r} not reflected in final_text={result.final_text!r}"
    )
    assert any("bash" in tc["name"].lower() for tc in result.tool_calls)
    _util.assert_no_anti_patterns(result.final_text, context="runner final_text")
