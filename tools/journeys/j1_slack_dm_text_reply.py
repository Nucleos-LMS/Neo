#!/usr/bin/env python3
"""J1 — Slack DM text reply (~30s, $0.02).

Mock a Slack message event → ``bot._process`` → assert a reply was posted
to the TEST channel with non-empty ``final_text`` and no anti-patterns.

Deterministic mode (default) drives the real ``bot._process`` with a stub
Claude runner + ``StubSlack`` so it runs offline. ``--live`` would post a
real DM and spawn a real Claude run (needs creds).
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

JOURNEY = "j1"

# Representative good Claude reply for the deterministic run.
_SAMPLE_TEXT = "It's 10:32 PM in Tokyo right now (JST, UTC+9)."
_SAMPLE_TOOL_CALLS = [{"name": "Bash", "input": {"command": "TZ=Asia/Tokyo date"}}]


def evaluate(*, final_text: str, tool_calls: list[dict]) -> JourneyOutcome:
    """Assert the user-visible contract for a Slack DM text reply."""
    aps = scan_anti_patterns(final_text)
    if aps:
        return JourneyOutcome(False, aps, f"anti-patterns in reply: {aps}")
    if not (final_text or "").strip():
        return JourneyOutcome(False, [], "empty final_text — bot posted nothing")
    if not tool_calls:
        return JourneyOutcome(
            False, [], "no tool calls — expected ≥1 (ticket J1 / production-grade)"
        )
    return JourneyOutcome(True, [], f"reply posted: {final_text[:60]!r}")


def run(live: bool = False) -> JourneyResult:
    start = time.monotonic()
    channel = resolve_test_channel()
    bootstrap_slack_bot()

    if live:  # pragma: no cover — needs creds + network
        raise NotImplementedError(
            "J1 --live posts a real DM + real Claude run; run from prod host"
        )

    from neo.channels.slack import bot  # type: ignore

    msg_ts = "1700002000.000100"
    event = {
        "type": "message",
        "channel": channel,
        "channel_type": "im",
        "user": "U0EXAMPLE1",
        "text": "@Neo what time is it in Tokyo?",
        "ts": msg_ts,
        # thread_ts set == ts so the topic router (a network path) is skipped.
        "thread_ts": msg_ts,
    }

    slack = StubSlack(history=[{"text": event["text"], "ts": msg_ts}])

    captured: list[tuple[str, str | None]] = []

    # D2/S2: _process no longer takes a ``say`` — every post leaves through
    # the one Slack door, so that is what a journey intercepts.
    def _door(*, channel=None, text="", thread_ts=None, **_kw):
        captured.append((text, thread_ts))
        return {"ok": True, "ts": "1.0"}

    orig_post = bot.slack_transmit.post
    bot.slack_transmit.post = _door  # type: ignore[assignment]
    orig_run_claude = bot.run_claude
    bot.run_claude = lambda **kw: make_run_result(  # type: ignore[assignment]
        final_text=_SAMPLE_TEXT, tool_calls=_SAMPLE_TOOL_CALLS
    )
    try:
        bot._process(event, slack)
    finally:
        bot.run_claude = orig_run_claude  # type: ignore[assignment]
        bot.slack_transmit.post = orig_post  # type: ignore[assignment]

    # The final reply is the first non-empty post that isn't the tool-count
    # footer (which starts with "_(").
    replies = [t for t, _ in captured if t and not t.startswith("_(")]
    final_text = replies[0] if replies else ""

    outcome = evaluate(final_text=final_text, tool_calls=_SAMPLE_TOOL_CALLS)
    return finalize(JOURNEY, start=start, outcome=outcome, cost_usd=0.02)


def main() -> int:
    return run_main(JOURNEY, run)


if __name__ == "__main__":
    raise SystemExit(main())
