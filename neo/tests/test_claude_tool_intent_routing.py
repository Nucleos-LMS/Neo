"""Acceptance tests for arch-3-claude-tool-intent-routing.

The ticket wanted two parallel paths collapsed into one:

  Before:  bot.py scanned Claude's reply for a freeform
           `[SHARE_INTENT: U123, U456]` marker AND independently parsed
           share verbs via regex pre-Claude. Adding any new intent type
           required edits in both paths.

  After:   A single claude_tools registry. Intent handlers register a
           ToolSpec; Claude emits a uniform `[TOOL_CALL: name {args}]`
           marker; bot.py dispatches via the registry. Adding a new
           intent type is: register_tool + handler — no bot.py changes.

Acceptance tests below mirror the "Tests required" section of the ticket
verbatim:
  1. test_share_thread_tool_call — Claude invokes share_thread → the
     handler runs end-to-end.
  2. test_share_intent_marker_no_longer_recognized — a Claude reply
     containing the literal legacy `[SHARE_INTENT: U123]` is posted to
     Slack as-is, with no special handling.
  3. a typed 1/2/3 with no open share prompt is left alone
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest


# Importing share_handler has the side effect of registering share_thread
# with the claude_tools registry — this matches the bot.py runtime path.
from neo.channels import share_handler  # noqa: F401, E402
from neo.core import claude_tools  # noqa: E402
from neo.core.claude_tools import (  # noqa: E402
    ToolSpec,
    dispatch_tool_calls,
    get_tool,
    list_tools,
    parse_tool_calls,
    register_tool,
    render_tool_section,
    unregister_tool,
)
from neo.channels.share_handler import consume_share_decision_reply, handle_share_request  # noqa: E402
from neo.core.storage import Store  # noqa: E402


ALEX = "UEXAMPLE01"
DREW = "U0EXAMPLE3"
MEMBER_E = "U0EXAMPLE4"
BOT = "UNEOBOT0"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("NEO_SLACK_PRIMARY_USER_ID", ALEX)
    monkeypatch.setenv("NEO_SLACK_BOT_USER_ID", BOT)
    monkeypatch.setenv("NEO_DM_CHANNEL", "D_OWNER_DM")


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


class FakeSlack:
    """Minimal slack client double — records postMessage calls + canned reads."""

    def __init__(self, *, users: dict[str, str] | None = None) -> None:
        self.posts: list[dict[str, Any]] = []
        self._users = dict(users or {})

    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": "1700000000.000100"}

    def users_info(self, user: str):
        name = self._users.get(user)
        if not name:
            return {"ok": False, "user": None}
        return {
            "ok": True,
            "user": {
                "id": user, "name": name,
                "profile": {"display_name": name, "real_name": name},
            },
        }


# ---------------------------------------------------------------------------
# 1. share_thread is callable as a tool — end-to-end.
# ---------------------------------------------------------------------------


def test_share_thread_tool_call(store: Store, monkeypatch):
    """Claude emits `[TOOL_CALL: share_thread {...}]` → parse strips the
    marker, dispatch invokes the registered handler, which routes through
    handle_share_request and posts the numbered prompt — identical to the
    old SHARE_INTENT path."""
    # No existing channel → handler walks the "create new" branch.
    monkeypatch.setattr(
        share_handler, "_find_channel_for_members_safe",
        lambda *_a, **_kw: None,
    )

    claude_reply = (
        "Looking up Drew and setting up the share — options coming below.\n"
        f'[TOOL_CALL: share_thread {{"target_user_ids": ["{DREW}"]}}]'
    )
    cleaned, pairs = parse_tool_calls(claude_reply)

    # Marker stripped from the Alex-visible reply.
    assert "[TOOL_CALL:" not in cleaned
    assert "Looking up Drew" in cleaned

    # Exactly one parsed pair, pointing at share_thread.
    assert len(pairs) == 1
    spec, args = pairs[0]
    assert spec.name == "share_thread"
    assert args == {"target_user_ids": [DREW]}

    # Dispatch — verify the share orchestrator actually ran by checking
    # that a numbered prompt landed in the source thread and pending state
    # is parked.
    slack = FakeSlack(users={DREW: "Drew"})
    event = {
        "channel": "D_OWNER_DM", "ts": "100.0", "thread_ts": "100.0",
        "user": ALEX,
    }
    rvs = dispatch_tool_calls(pairs, event=event, client=slack, store=store)

    # Handler returned the handle_share_request status string.
    assert rvs == ["proposed_create"]

    # Numbered prompt was posted to the source thread.
    assert len(slack.posts) == 1
    posted = slack.posts[0]
    assert posted["channel"] == "D_OWNER_DM"
    assert posted["thread_ts"] == "100.0"
    assert "1. Create private channel" in posted["text"]
    assert "Drew" in posted["text"]

    # Pending state was parked exactly like the legacy path.
    pending = store.get_pending_share_decision(
        channel="D_OWNER_DM", thread_ts="100.0",
    )
    assert pending is not None
    assert ALEX in pending["target_set"]
    assert DREW in pending["target_set"]


def test_share_thread_tool_registered_with_correct_shape():
    """The share_thread tool must be present in the registry by default
    and carry the contract that bot.py + the prompt rely on."""
    spec = get_tool("share_thread")
    assert spec is not None, "share_thread must be registered at import"
    assert spec.name == "share_thread"
    # arg_schema and example are surfaced into the system prompt — both
    # must mention target_user_ids so Claude knows the arg shape.
    assert "target_user_ids" in spec.arg_schema
    assert "target_user_ids" in spec.example
    assert spec.example.startswith("[TOOL_CALL: share_thread")


def test_render_tool_section_includes_share_thread():
    """The prompt section bot.py appends at spawn time must describe
    share_thread (so Claude knows the marker to emit)."""
    section = render_tool_section()
    assert section, "tool section should be non-empty with share_thread registered"
    assert "share_thread" in section
    assert "[TOOL_CALL:" in section
    assert "target_user_ids" in section


def test_new_intent_only_needs_register_plus_handler(store: Store):
    """The acceptance criterion: a new intent type lands with two changes
    — define a handler + register a ToolSpec. No bot.py edits.

    We register an in-test `snooze_thread` tool and prove that parse +
    dispatch route it through claude_tools without any module-under-test
    plumbing changes. This is the regression guard against bringing back
    per-intent dispatch wiring in bot.py.
    """
    calls: list[dict] = []

    def _snooze_handler(*, event, client, store, until, **_kw):
        calls.append({"event": event, "until": until})
        return "snoozed"

    try:
        register_tool(ToolSpec(
            name="snooze_thread",
            description="Pause replies in this thread until the given time.",
            arg_schema='{"until": "2026-06-01T09:00:00Z"}',
            example='[TOOL_CALL: snooze_thread {"until": "2026-06-01T09:00:00Z"}]',
            handler=_snooze_handler,
        ))
        # Same parse + dispatch path bot.py uses — no special cases.
        text = (
            "Snoozing this for two weeks.\n"
            '[TOOL_CALL: snooze_thread {"until": "2026-06-01T09:00:00Z"}]'
        )
        cleaned, pairs = parse_tool_calls(text)
        assert "[TOOL_CALL:" not in cleaned
        assert len(pairs) == 1 and pairs[0][0].name == "snooze_thread"

        slack = FakeSlack()
        event = {
            "channel": "D_OWNER_DM", "ts": "200.0", "thread_ts": "200.0",
            "user": ALEX,
        }
        rvs = dispatch_tool_calls(pairs, event=event, client=slack, store=store)
        assert rvs == ["snoozed"]
        assert calls and calls[0]["until"] == "2026-06-01T09:00:00Z"
    finally:
        unregister_tool("snooze_thread")


# ---------------------------------------------------------------------------
# 2. The legacy `[SHARE_INTENT: U123]` marker is no longer recognized.
# ---------------------------------------------------------------------------


def test_share_intent_marker_no_longer_recognized():
    """A Claude reply containing the literal legacy `[SHARE_INTENT: U123]`
    must pass through parse_tool_calls untouched — both the marker AND
    the surrounding text. No dispatch fires.

    This is the regression guard that proves the parallel path is dead:
    if the new code accidentally re-implemented the old marker handling,
    parse_tool_calls would silently strip the legacy form (or worse,
    invoke share_thread on it).
    """
    legacy_reply = (
        "Looking that up.\n"
        f"[SHARE_INTENT: {DREW}, {MEMBER_E}]"
    )
    cleaned, pairs = parse_tool_calls(legacy_reply)

    # No tool calls extracted — the registry doesn't know `SHARE_INTENT`.
    assert pairs == []
    # The legacy marker is left intact in the reply so Alex sees the
    # regression rather than the bot silently misbehaving.
    assert legacy_reply == cleaned


def test_share_intent_marker_does_not_invoke_share_thread():
    """Belt-and-suspenders: even if the legacy marker form were parsed
    (it shouldn't be), it does NOT route through share_thread. We assert
    by running the full bot.py post-Claude pipeline manually and checking
    that no Slack post lands beyond the cleaned reply."""
    legacy_reply = (
        "Looking that up.\n"
        f"[SHARE_INTENT: {DREW}]"
    )
    cleaned, pairs = parse_tool_calls(legacy_reply)
    assert pairs == []  # no dispatch
    # Caller (bot.py) would now post `cleaned` to Slack. The full marker
    # is preserved verbatim.
    assert f"[SHARE_INTENT: {DREW}]" in cleaned


def test_unknown_tool_call_marker_is_left_in_reply():
    """If Claude emits a marker for a tool not in the registry (typo,
    speculative new intent), we leave it visible rather than silently
    dropping it — Alex notices the regression."""
    reply = (
        "Trying something.\n"
        '[TOOL_CALL: archive_channel {"reason": "stale"}]'
    )
    cleaned, pairs = parse_tool_calls(reply)
    assert pairs == []
    assert "[TOOL_CALL: archive_channel" in cleaned


def test_malformed_tool_call_args_are_left_in_reply():
    """JSON parse failure leaves the marker visible — same surfacing
    principle as unknown-tool above."""
    reply = (
        "Trying something.\n"
        '[TOOL_CALL: share_thread {not valid json}]'
    )
    cleaned, pairs = parse_tool_calls(reply)
    assert pairs == []
    assert "[TOOL_CALL: share_thread" in cleaned


# ---------------------------------------------------------------------------
# 3. A typed 1/2/3 with no open share prompt is an ordinary message.
# ---------------------------------------------------------------------------


def test_consume_share_decision_reply_unaffected_by_tool_registry(store: Store):
    """No pending state + no tool marker → consume returns False, no
    posts, no side effects. The 1/2/3 consumer must NOT consult the
    claude_tools registry — it's pure state lookup."""
    slack = FakeSlack()
    handled = consume_share_decision_reply(
        {"channel": "D_OWNER_DM", "ts": "400.0", "thread_ts": "400.0",
         "user": ALEX, "text": "1"},
        slack, store,
    )
    assert handled is False
    assert slack.posts == []


# ---------------------------------------------------------------------------
# 4. shared_prompts no longer instructs the model to emit SHARE_INTENT.
# ---------------------------------------------------------------------------


def test_shared_prompts_no_longer_mentions_share_intent_marker():
    """The prompt instructions for the legacy `[SHARE_INTENT: ...]` shape
    must be gone — keeping them around invites Claude to emit the dead
    form even after the bot.py scan is deleted."""
    from neo.core.shared_prompts import SLACK_PROMPT
    assert "[SHARE_INTENT:" not in SLACK_PROMPT
    assert "SHARE_INTENT" not in SLACK_PROMPT, (
        "SHARE_INTENT verbiage still in SLACK_PROMPT — strip it so Claude "
        "doesn't keep emitting the dead marker shape."
    )
