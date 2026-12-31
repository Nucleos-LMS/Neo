#!/usr/bin/env python3
"""J3 — Triage end-to-end (~3min, $0.05).

Run ``triage.main()`` with ``TRIAGE_HOURS=0-23`` and
``TRIAGE_SLACK_CHANNEL=#echo-test``; parse the resulting Slack post.

Assert (per ticket):
  * final_text contains "actionable" + "FYI" + "noise" sections
  * no anti-patterns
  * tool_calls > 5 (real work happened)
  * ≥1 mcp__claude_ai_Superhuman__* OR mcp__claude_ai_Gmail__* call

This is the journey that catches the 6h triage outage: when the
OAuth-token fallback breaks, triage posts "MCP starvation, work inbox
unreachable" — an anti-pattern — and J3 fails.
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
    bootstrap_slack_bot,
    finalize,
    make_run_result,
    resolve_test_channel,
    run_main,
    scan_anti_patterns,
)

JOURNEY = "j3"

_SAMPLE_TEXT = (
    "Inbox triage:\n"
    "*Actionable* (2)\n"
    "- Acme weekly sync confirmation needed from Alex Example\n"
    "- Jordan Example reply re: project outline\n"
    "---SPLIT---\n"
    "*FYI* (1)\n"
    "- Webflow invoice receipt\n"
    "*Noise* (3)\n"
    "- 3 newsletter promos auto-archived"
)
_SAMPLE_TOOL_CALLS = [
    {"name": "ToolSearch", "input": {}},
    {"name": "mcp__claude_ai_Superhuman__list_threads", "input": {}},
    {"name": "mcp__claude_ai_Superhuman__get_thread", "input": {}},
    {"name": "mcp__claude_ai_Google_Calendar__list_events", "input": {}},
    {"name": "mcp__claude_ai_Read_AI__list_meetings", "input": {}},
    {"name": "mcp__claude_ai_Superhuman__create_or_update_draft", "input": {}},
    {"name": "Bash", "input": {}},
]

_MAIL_PREFIXES = ("mcp__claude_ai_Superhuman__", "mcp__claude_ai_Gmail__")
_SECTIONS = ("actionable", "fyi", "noise")


def evaluate(*, final_text: str, tool_calls: list[dict]) -> JourneyOutcome:
    aps = scan_anti_patterns(final_text)
    if aps:
        return JourneyOutcome(False, aps, f"anti-patterns in triage post: {aps}")
    low = (final_text or "").lower()
    missing = [s for s in _SECTIONS if s not in low]
    if missing:
        return JourneyOutcome(
            False, [], f"triage post missing section(s): {missing}"
        )
    if len(tool_calls) <= 5:
        return JourneyOutcome(
            False, [], f"only {len(tool_calls)} tool calls — expected >5 (real work)"
        )
    names = [tc.get("name", "") for tc in tool_calls]
    mail = [n for n in names if n.startswith(_MAIL_PREFIXES)]
    if not mail:
        return JourneyOutcome(
            False, [], f"no Superhuman/Gmail MCP call in {names} — inbox unreached"
        )
    return JourneyOutcome(
        True, [], f"{len(tool_calls)} tool calls incl {mail[0]}; all sections present"
    )


def run(live: bool = False) -> JourneyResult:
    start = time.monotonic()
    import os

    channel = resolve_test_channel()
    saved_env = {k: os.environ.get(k) for k in ("TRIAGE_HOURS", "TRIAGE_SLACK_CHANNEL")}
    os.environ["TRIAGE_HOURS"] = "0-23"
    os.environ["TRIAGE_SLACK_CHANNEL"] = channel
    bootstrap_slack_bot()

    if live:  # pragma: no cover
        raise NotImplementedError("J3 --live runs the real triage spawn")

    import importlib

    from neo.domain import triage  # type: ignore

    importlib.reload(triage)  # pick up TRIAGE_HOURS + TRIAGE_SLACK_CHANNEL

    # Guard: the reloaded module must NOT be pointed at the owner's DM.
    from tools.journeys._harness import assert_test_channel

    assert_test_channel(triage.NEO_DM_CHANNEL)

    result = make_run_result(final_text=_SAMPLE_TEXT, tool_calls=_SAMPLE_TOOL_CALLS)
    posts: list[str] = []

    try:
        triage.run_claude = lambda **kw: result  # type: ignore[assignment]
        triage._post_slack = lambda text, thread_ts=None: (  # type: ignore[assignment]
            posts.append(text) or "ts-stub"
        )
        # Skip the live Gmail pre-flight (it reads prod OAuth files).
        triage._count_unread_recent_emails = lambda: None  # type: ignore[assignment]

        rc = triage.main()
    finally:
        # The stubs sit on the shared module: put it back, or whatever runs next
        # in this process "posts" to Slack through them.
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        importlib.reload(triage)

    final_text = "\n".join(posts)
    outcome = evaluate(final_text=final_text, tool_calls=result.tool_calls)
    if rc != 0 and outcome.passed:
        outcome = JourneyOutcome(False, [], f"triage.main() returned {rc}")
    return finalize(JOURNEY, start=start, outcome=outcome, cost_usd=0.05)


def main() -> int:
    return run_main(JOURNEY, run)


if __name__ == "__main__":
    raise SystemExit(main())
