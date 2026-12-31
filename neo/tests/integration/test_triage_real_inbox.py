"""Layer 2 — triage against the real inbox, posted to a TEST channel.

This is the test that would have caught the "triage broken for
6h" failure: a real triage spawn (real claude run, real Gmail + Read.AI
MCP connectors) whose Slack post is read back and checked for the exact
user-visible failure phrases ("MCP starvation", "I don't have access to",
"permission denied"...). A mocked test passed while production posted
those strings for 6h — so here NOTHING is mocked except the destination
channel.

Safety
======
- Posts ONLY to ``TEST_SLACK_CHANNEL`` — we monkeypatch
  ``triage.NEO_DM_CHANNEL`` so a real run can never reach Alex's DM.
- Runs a READ-ONLY variant of the triage prompt. The production prompt
  drafts replies (``gmail_create_draft`` — a write to Alex's real Gmail);
  an automated test must not create real drafts on every CI run, so we
  override ``triage._primary_triage_prompt`` with one that pulls + categorizes + Read.AI
  reads but is explicitly forbidden from writing. The code path under
  test (spawn → run_claude → Slack post → ``_split_and_post_triage``
  parse) is identical to production.
- Skips unless real Slack + SDK auth + a test channel are configured.
"""
from __future__ import annotations


import pytest

from . import _util


READ_ONLY_TRIAGE_PROMPT = """Run a READ-ONLY inbox status check for Alex.

This is an automated integration test. You MUST NOT create, update, send,
or delete any email, draft, calendar event, or Slack message. Read-only
tool calls only.

Steps:
1. Pull unread Superhuman/Gmail INBOX threads from the last 75 minutes
   (use a Gmail or Superhuman read tool — ToolSearch for it first).
2. Check Read.AI for any recent meetings in the window
   (ToolSearch "select:mcp__claude_ai_Read_AI__list_meetings").
3. Categorize what you find: actionable / FYI / noise. Do NOT draft
   anything.

Reply with a Slack-ready summary as your FINAL assistant message. The
FIRST character of your reply must be `:` (start of `:robot_face:`), never
a backtick. Use Slack mrkdwn (single *asterisks* for bold). Example:

:robot_face: *Inbox status check* — <N actionable, M FYI, P noise>. <one
short clause on what's most urgent, or "nothing urgent">

If the inbox is empty, reply exactly:
:white_check_mark: All clear (no new inbox in the last hour)
"""


def _test_channel() -> str:
    channel = _util.real_value("TEST_SLACK_CHANNEL")
    if not channel:
        pytest.skip("TEST_SLACK_CHANNEL not set; skipping live triage test")
    if channel.startswith("D"):
        pytest.fail(
            f"TEST_SLACK_CHANNEL={channel!r} is a DM id; triage test must not "
            "post to a DM"
        )
    return channel


def test_triage_real_inbox_posts_clean_to_test_channel(monkeypatch):
    _util.require("SLACK_BOT_TOKEN")
    _util.require_sdk_auth()
    channel = _test_channel()

    from neo.domain import triage

    # Redirect every post to the test channel + make the run unconditional.
    monkeypatch.setattr(triage, "NEO_DM_CHANNEL", channel)
    monkeypatch.setattr(triage, "HOURS_RANGE", "0-23")
    monkeypatch.setattr(triage, "_primary_triage_prompt", lambda _primary: READ_ONLY_TRIAGE_PROMPT)
    # Force the full spawn instead of the cheap pre-flight all-clear, so the
    # real MCP loadout is actually exercised (the pre-flight uses a plain
    # OAuth REST call, not the connector path that broke).
    monkeypatch.setattr(triage, "_count_unread_recent_emails", lambda: None)

    # Capture the real RunResult while still calling through to the real
    # run_claude — lets us assert ≥1 tool call + no error on the spawn.
    real_run_claude = triage.run_claude
    captured: dict = {}

    def _recording_run_claude(*args, **kwargs):
        res = real_run_claude(*args, **kwargs)
        captured["result"] = res
        return res

    monkeypatch.setattr(triage, "run_claude", _recording_run_claude)

    # Capture what actually got posted to Slack so we can parse it.
    posts: list[str] = []
    real_post = triage._post_slack

    def _recording_post(text, *, thread_ts=None):
        posts.append(text)
        return real_post(text, thread_ts=thread_ts)

    monkeypatch.setattr(triage, "_post_slack", _recording_post)

    rc = triage.main()

    result = captured.get("result")
    if result is not None:
        # Check for an auth/quota outage BEFORE the rc assert — a dead live
        # backend makes main() exit nonzero too, and that must skip, not fail.
        _util.guard_live_outage(result.error)
    assert rc == 0, f"neo.domain.triage.main() exited {rc} (expected 0)"
    assert result is not None, "run_claude was never invoked — triage skipped the spawn"
    assert result.error is None, f"triage spawn errored: {result.error}"
    assert result.mcp_starved is False, (
        "triage spawn came up with an EMPTY MCP loadout (mcp_starved=True) — "
        "this is the connector-starvation failure that posted 'MCP "
        "starvation' to Alex's DM for 6h on 2026-05-26"
    )
    assert len(result.tool_calls) >= 1, (
        "triage made zero tool calls — it couldn't reach Gmail/Read.AI; "
        f"final_text={result.final_text!r}"
    )

    assert posts, "triage posted nothing to Slack"
    joined = "\n".join(posts)
    _util.assert_no_anti_patterns(joined, context="triage Slack post")
    # The post must be a real triage artifact: either a categorized summary
    # or the explicit all-clear — never an empty/garbled message.
    head = posts[0].lstrip()
    assert head.startswith((":robot_face:", ":white_check_mark:")), (
        f"triage top-level post not in the expected format; got {posts[0]!r}"
    )
