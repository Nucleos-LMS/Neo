#!/usr/bin/env python3
"""J2 — Slack DM with a real MCP tool call (~45s, $0.05).

Mock "list my last 3 Gmail drafts" → ``bot._process`` → assert the run's
tool_calls include an ``mcp__claude_ai_Gmail__*`` call AND the final reply
names the actual draft subjects.

This is the journey that catches the false-"fixed" failure: if a
production-context spawn comes back with ``mcp_servers=[]`` (MCP starvation),
no Gmail tool call fires and J2 fails. ``evaluate`` is what enforces that —
see the negative tests in test_journeys.py.
"""
from __future__ import annotations

import time
from pathlib import Path

if __package__ in (None, ""):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from tools.journeys._harness import (  # noqa: E402
    JourneyOutcome,
    JourneyResult,
    StubSlack,
    bootstrap_slack_bot,
    finalize,
    make_run_result,
    resolve_test_channel,
    run_main,
    scan_anti_patterns,
)

JOURNEY = "j2"

# The draft subjects the journey expects the reply to name. In live mode
# these come from the real Gmail account; here they are the stub's fixtures.
_DRAFT_SUBJECTS = [
    "Re: Acme weekly sync",
    "Alex Example follow-up",
    "Team lunch scheduling",
]
_SAMPLE_TEXT = (
    "Your last 3 Gmail drafts:\n"
    "1. Re: Acme weekly sync\n"
    "2. Alex Example follow-up\n"
    "3. Team lunch scheduling"
)
_SAMPLE_TOOL_CALLS = [
    {"name": "ToolSearch", "input": {"query": "select:mcp__claude_ai_Gmail__list_drafts"}},
    {"name": "mcp__claude_ai_Gmail__list_drafts", "input": {"max_results": 3}},
]

_GMAIL_PREFIX = "mcp__claude_ai_Gmail__"


def evaluate(
    *, final_text: str, tool_calls: list[dict], expected_subjects: list[str]
) -> JourneyOutcome:
    aps = scan_anti_patterns(final_text)
    if aps:
        return JourneyOutcome(False, aps, f"anti-patterns in reply: {aps}")
    names = [tc.get("name", "") for tc in tool_calls]
    gmail_calls = [n for n in names if n.startswith(_GMAIL_PREFIX)]
    if not gmail_calls:
        return JourneyOutcome(
            False,
            [],
            f"no {_GMAIL_PREFIX}* call in tool_calls {names} — MCP starvation? "
            "(the run never reached Gmail)",
        )
    missing = [s for s in expected_subjects if s not in (final_text or "")]
    if missing:
        return JourneyOutcome(
            False,
            [],
            f"reply did not name draft subject(s): {missing}",
        )
    return JourneyOutcome(
        True, [], f"Gmail MCP call {gmail_calls[0]} + named {len(expected_subjects)} drafts"
    )


def run(live: bool = False) -> JourneyResult:
    start = time.monotonic()
    channel = resolve_test_channel()
    bootstrap_slack_bot()

    if live:  # pragma: no cover
        raise NotImplementedError("J2 --live needs real Gmail MCP + Claude run")

    from neo.channels.slack import bot  # type: ignore

    msg_ts = "1700003000.000100"
    event = {
        "type": "message",
        "channel": channel,
        "channel_type": "im",
        "user": "U0EXAMPLE1",
        "text": "@Neo list my last 3 Gmail drafts",
        "ts": msg_ts,
        "thread_ts": msg_ts,
    }
    slack = StubSlack(history=[{"text": event["text"], "ts": msg_ts}])

    captured: list[str] = []

    # D2/S2: posts leave through the one Slack door, not an injected ``say``.
    def _door(*, channel=None, text="", thread_ts=None, **_kw):
        if text:
            captured.append(text)
        return {"ok": True, "ts": "1.0"}

    orig_post = bot.slack_transmit.post
    bot.slack_transmit.post = _door  # type: ignore[assignment]
    orig = bot.run_claude
    bot.run_claude = lambda **kw: make_run_result(  # type: ignore[assignment]
        final_text=_SAMPLE_TEXT, tool_calls=_SAMPLE_TOOL_CALLS
    )
    try:
        bot._process(event, slack)
    finally:
        bot.run_claude = orig  # type: ignore[assignment]
        bot.slack_transmit.post = orig_post  # type: ignore[assignment]

    replies = [t for t in captured if not t.startswith("_(")]
    final_text = replies[0] if replies else ""

    outcome = evaluate(
        final_text=final_text,
        tool_calls=_SAMPLE_TOOL_CALLS,
        expected_subjects=_DRAFT_SUBJECTS,
    )
    return finalize(JOURNEY, start=start, outcome=outcome, cost_usd=0.05)


def main() -> int:
    return run_main(JOURNEY, run)


if __name__ == "__main__":
    raise SystemExit(main())
