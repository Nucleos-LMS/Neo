#!/usr/bin/env python3
"""J6 — Send-to-Neo shortcut (~20s, $0.02).

Synthetic shortcut payload → ``message_shortcut.handle_send_to_neo_shortcut``
→ DM post.

Assert (per ticket):
  * the framing DM contains ## Sender, ## Channel, ## Surrounding context
  * forwarded_from hint propagated to the Claude run
  * Claude's response cites the sender by name

Deterministic mode wires the real shortcut handler to the real
``bot._process`` (the production ``dispatch``). The stubbed ``run_claude``
only emits the sender's name if it actually found the resolved name in the
appended system prompt — so the "cites sender" assertion genuinely tests
the shortcut → event.forwarded_from → build_slack_prompt propagation chain.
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

JOURNEY = "j6"

AVERY = "U0EXAMPLE1"
SENDER = "U0EXAMPLE2"
SENDER_NAME = "Finley Example"
_REQUIRED_BLOCKS = ("## Sender", "## Channel", "## Surrounding context")


class _ShortcutSlack(StubSlack):
    """StubSlack + the member/user/channel lookups the shortcut handler needs
    to resolve a 1:1 DM's other party into ``forwarded_from``."""

    def conversations_members(self, **kwargs):
        return {"ok": True, "members": [AVERY, SENDER]}

    def users_info(self, user=None, **kwargs):
        uid = user or kwargs.get("user", "")
        if uid == SENDER:
            return {
                "ok": True,
                "user": {
                    "id": SENDER,
                    "name": "finley",
                    "is_bot": False,
                    "profile": {
                        "display_name": SENDER_NAME,
                        "real_name": SENDER_NAME,
                        "email": "member@example.com",
                    },
                },
            }
        return {"ok": True, "user": {"id": uid, "name": uid, "profile": {}}}

    def conversations_info(self, **kwargs):
        return {
            "ok": True,
            "channel": {"id": kwargs.get("channel", ""), "is_im": True},
        }

    def conversations_history(self, **kwargs):
        # ±24h window around the anchor — two messages so the
        # "## Surrounding context" block renders.
        return {
            "ok": True,
            "has_more": False,
            "messages": [
                {"user": SENDER, "ts": "1700003900.000100",
                 "text": "Hey, quick scheduling question for next week."},
                {"user": SENDER, "ts": "1700004000.000100",
                 "text": "Can we move the Acme sync to Thursday?"},
            ],
        }


def evaluate(
    *, dm_text: str, dispatched_event: dict | None, claude_reply: str
) -> JourneyOutcome:
    aps = scan_anti_patterns(dm_text, claude_reply)
    if aps:
        return JourneyOutcome(False, aps, f"anti-patterns: {aps}")
    missing = [b for b in _REQUIRED_BLOCKS if b not in (dm_text or "")]
    if missing:
        return JourneyOutcome(False, [], f"DM missing block(s): {missing}")
    if not dispatched_event:
        return JourneyOutcome(False, [], "handler never dispatched to the Claude run")
    if dispatched_event.get("forwarded_from") != SENDER_NAME:
        return JourneyOutcome(
            False,
            [],
            f"forwarded_from not propagated: {dispatched_event.get('forwarded_from')!r}",
        )
    if SENDER_NAME not in (claude_reply or ""):
        return JourneyOutcome(
            False, [], f"Claude reply did not cite sender {SENDER_NAME!r}: {claude_reply[:80]!r}"
        )
    return JourneyOutcome(True, [], f"3 blocks + forwarded_from + cited {SENDER_NAME}")


def run(live: bool = False) -> JourneyResult:
    start = time.monotonic()
    import os

    channel = resolve_test_channel()
    os.environ["NEO_SLACK_PRIMARY_USER_ID"] = AVERY
    bootstrap_slack_bot()

    if live:  # pragma: no cover
        raise NotImplementedError("J6 --live posts a real DM + real Claude run")

    from neo.channels.slack import bot  # type: ignore
    from neo.channels import message_shortcut  # type: ignore

    slack = _ShortcutSlack()

    captured = {"event": None, "reply": ""}

    # The stubbed Claude run cites the sender ONLY if the resolved name made
    # it into the appended system prompt — that's the propagation test.
    orig_run_claude = bot.run_claude

    def fake_run_claude(**kw):
        flags = " ".join(str(x) for x in kw.get("extra_flags", []))
        cited = SENDER_NAME if SENDER_NAME in flags else "(unknown sender)"
        return make_run_result(
            final_text=f"On it — I'll draft a reply to {cited}'s note.",
            tool_calls=[{"name": "Bash"}],
        )

    # D2/S2: _process has no injected ``say`` — its posts leave through the
    # one Slack door, so the journey intercepts there.
    door_posts: list[str] = []

    def _door(*, channel=None, text="", thread_ts=None, **_kw):
        door_posts.append(text)
        return {"ok": True, "ts": "1.0"}

    def dispatch(event, client):
        captured["event"] = event
        bot.run_claude = fake_run_claude  # type: ignore[assignment]
        orig_post = bot.slack_transmit.post
        bot.slack_transmit.post = _door  # type: ignore[assignment]
        try:
            bot._process(event, client)
        finally:
            bot.run_claude = orig_run_claude  # type: ignore[assignment]
            bot.slack_transmit.post = orig_post  # type: ignore[assignment]
        # The real reply is the first non-footer post.
        for txt in door_posts:
            if txt and not txt.startswith("_(") and "draft a reply" in txt:
                captured["reply"] = txt
                break

    payload = {
        "user": {"id": AVERY},
        "message": {
            "user": SENDER,
            "text": "Can we move the Acme sync to Thursday?",
            "ts": "1700004000.000100",
        },
        "channel": {"id": "D_FINLEY_DM"},
    }

    ok = message_shortcut.handle_send_to_neo_shortcut(
        payload, slack, dispatch=dispatch, dm_channel=channel,
    )

    # The framing DM is the first post to the target channel.
    dm_text = ""
    for p in slack.posts:
        if p.get("channel") == channel and p.get("text"):
            dm_text = p["text"]
            break

    outcome = evaluate(
        dm_text=dm_text,
        dispatched_event=captured["event"],
        claude_reply=captured["reply"],
    )
    if not ok and outcome.passed:
        outcome = JourneyOutcome(False, [], "handler returned False (ACL/post failure)")
    return finalize(JOURNEY, start=start, outcome=outcome, cost_usd=0.02)


def main() -> int:
    return run_main(JOURNEY, run)


if __name__ == "__main__":
    raise SystemExit(main())
