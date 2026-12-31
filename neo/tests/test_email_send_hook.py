"""Regression tests for the email-send pre-tool-use hook.

The failure being prevented: an automatic send to an external recipient that
nobody approved. Prompt-level "NEVER auto-send" guards are insufficient — the
model can ignore them and call `send_draft` anyway. This hook is the tool-level safety net.

These tests pin the contract:
- send-tool names trigger a Slack approval prompt + polling
- non-send tools pass through with zero Slack traffic
- the person's press of Approve → allow (exit 0); a typed yes or ✅ → no answer
- ✗ reaction / "no don't" / "deny" reply → block (exit 2)
- no response within timeout → block (exit 2)
- the Slack confirmation message is edited to show final outcome
- stderr on block mentions "user did not approve" so Claude redirects
  to create_or_update_draft
"""
from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest


from neo.core.hooks.pretooluse_email_send import (  # noqa: E402
    EXIT_ALLOW,
    EXIT_BLOCK,
    extract_preview,
    is_denial_text,
    is_send_tool,
    main,
    run,
)
from neo.core.send_questions import BOARD  # noqa: E402


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


ME = "UEXAMPLE01"   # the person asked


class _FakeClock:
    """Virtual monotonic clock — sleep() just advances time."""

    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


class _FakeSlackClient:
    """In-memory Slack client matching SlackClient's surface.

    `reactions_at` and `replies_at` are schedules — entries become
    visible to fetch_* once the test clock has advanced past their `t`.
    """

    def __init__(
        self,
        clock: _FakeClock,
        reactions_at: list[tuple[float, str]] | None = None,
        replies_at: list[tuple[float, str, str]] | None = None,
        post_fails: bool = False,
        press_at: float | None = None,
        press_by: str = ME,
    ) -> None:
        self._clock = clock
        self.reactions_at = reactions_at or []
        self.replies_at = replies_at or []
        self.post_fails = post_fails
        self.press_at, self.press_by, self.question = press_at, press_by, ""
        self.parent_ts = "1700000000.000100"
        self.posted: list[str] = []
        self.updates: list[tuple[str, str]] = []

    def post_message(self, text: str, question: str = "") -> str | None:
        if self.post_fails:
            return None
        self.question = question
        self.posted.append(text)
        return self.parent_ts

    def update_message(self, ts: str, text: str) -> None:
        self.updates.append((ts, text))

    def fetch_reactions(self, ts: str) -> list[dict]:
        now = self._clock.now()
        if self.press_at is not None and self.press_at <= now:
            BOARD.press(self.question, True, who=self.press_by, channel="", ts=ts)
        return [{"name": name, "users": [ME]} for (when, name) in self.reactions_at if when <= now]

    def fetch_replies(self, ts: str) -> list[dict]:
        now = self._clock.now()
        out: list[dict] = []
        for i, (when, user, text) in enumerate(self.replies_at):
            if when <= now:
                out.append(
                    {"ts": f"1700000000.001{i:03d}", "user": user, "text": text}
                )
        return out


SEND_PAYLOAD = {
    "tool_name": "mcp__claude_ai_Superhuman__send_draft",
    "tool_input": {
        "to": "jordan@example.org",
        "subject": "Re: Sample project",
        "body": "Hey Jordan,\n\nReport sent.",
        "draft_id": "r12345",
    },
}


# ---------------------------------------------------------------------------
# Reproducer — the failure that motivated the hook
# ---------------------------------------------------------------------------


def test_send_tool_blocked_without_approval():
    """The failure to prevent: send_draft fires with no human ack.

    With no reaction and no reply for the full timeout window, the hook
    MUST exit nonzero and emit a stderr message Claude will see.
    """
    clock = _FakeClock()
    client = _FakeSlackClient(clock)
    exit_code, stderr_msg = run(
        SEND_PAYLOAD,
        client,
        timeout_sec=60.0,
        poll_interval_sec=2.0,
        approver=ME,
        now=clock.now,
        sleep=clock.sleep,
    )
    assert exit_code != EXIT_ALLOW
    assert exit_code == EXIT_BLOCK
    assert "user did not approve" in stderr_msg
    assert "create_or_update_draft" in stderr_msg
    # Confirmation message was posted with the recipient + draft preview
    assert client.posted, "expected approval prompt to be posted"
    prompt = client.posted[0]
    assert "jordan@example.org" in prompt
    assert "Re: Sample project" in prompt
    assert "Report sent" in prompt
    assert "r12345" in prompt
    # And the message was edited to show the block
    assert client.updates, "expected status update on timeout"
    last_text = client.updates[-1][1]
    assert "Blocked" in last_text
    assert "timeout" in last_text.lower()


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_non_send_tool_passes_through_instantly():
    """Read/list/calendar/draft-create must NOT trigger Slack traffic."""
    clock = _FakeClock()
    client = _FakeSlackClient(clock)
    payload = {
        "tool_name": "mcp__claude_ai_Gmail__gmail_list_messages",
        "tool_input": {"q": "is:unread"},
    }
    exit_code, stderr_msg = run(
        payload,
        client,
        timeout_sec=60.0,
        poll_interval_sec=2.0,
        approver=ME,
        now=clock.now,
        sleep=clock.sleep,
    )
    assert exit_code == EXIT_ALLOW
    assert stderr_msg == ""
    assert client.posted == []
    assert client.updates == []
    # And the virtual clock never moved — no polling happened
    assert clock.t == 0.0


def test_a_check_mark_alone_does_not_send():
    """A program that holds the person's Slack key can set one."""
    clock = _FakeClock()
    client = _FakeSlackClient(clock, reactions_at=[(4.0, "white_check_mark")])
    assert run(SEND_PAYLOAD, client, timeout_sec=60.0, poll_interval_sec=2.0, approver=ME,
               now=clock.now, sleep=clock.sleep)[0] == EXIT_BLOCK


def test_approve_press_within_5s():
    clock = _FakeClock()
    client = _FakeSlackClient(clock, press_at=4.0)
    exit_code, stderr_msg = run(
        SEND_PAYLOAD,
        client,
        timeout_sec=60.0,
        poll_interval_sec=2.0,
        approver=ME,
        now=clock.now,
        sleep=clock.sleep,
    )
    assert exit_code == EXIT_ALLOW
    assert stderr_msg == ""
    # Final edit must announce send, not block
    assert client.updates, "expected the prompt to be edited to 'Approved'"
    final = client.updates[-1][1]
    assert "Approved" in final or "Sent" in final
    assert "jordan@example.org" in final


def test_deny_reaction_within_5s():
    clock = _FakeClock()
    client = _FakeSlackClient(clock, reactions_at=[(4.0, "x")])
    exit_code, stderr_msg = run(
        SEND_PAYLOAD,
        client,
        timeout_sec=60.0,
        poll_interval_sec=2.0,
        approver=ME,
        now=clock.now,
        sleep=clock.sleep,
    )
    assert exit_code == EXIT_BLOCK
    assert "user did not approve" in stderr_msg
    final = client.updates[-1][1]
    assert "Blocked" in final


def test_a_typed_yes_send_it_does_not_send():
    clock = _FakeClock()
    client = _FakeSlackClient(
        clock, replies_at=[(15.0, "UEXAMPLE01", "yes send it")]
    )
    exit_code, stderr_msg = run(
        SEND_PAYLOAD,
        client,
        timeout_sec=60.0,
        poll_interval_sec=2.0,
        approver=ME,
        now=clock.now,
        sleep=clock.sleep,
    )
    assert exit_code == EXIT_BLOCK
    assert "user did not approve" in stderr_msg


def test_reply_no_dont_within_30s():
    clock = _FakeClock()
    client = _FakeSlackClient(
        clock, replies_at=[(15.0, "UEXAMPLE01", "no don't")]
    )
    exit_code, stderr_msg = run(
        SEND_PAYLOAD,
        client,
        timeout_sec=60.0,
        poll_interval_sec=2.0,
        approver=ME,
        now=clock.now,
        sleep=clock.sleep,
    )
    assert exit_code == EXIT_BLOCK
    assert "user did not approve" in stderr_msg


def test_timeout_with_no_response():
    """No reaction, no reply, deadline hit → edited to 'Blocked (timeout)'."""
    clock = _FakeClock()
    client = _FakeSlackClient(clock)
    exit_code, stderr_msg = run(
        SEND_PAYLOAD,
        client,
        timeout_sec=10.0,
        poll_interval_sec=1.0,
        approver=ME,
        now=clock.now,
        sleep=clock.sleep,
    )
    assert exit_code == EXIT_BLOCK
    assert client.updates, "expected timeout edit"
    final = client.updates[-1][1]
    assert "Blocked" in final
    assert "timeout" in final.lower()
    # Roughly the timeout amount of virtual time elapsed
    assert clock.t >= 10.0


def test_post_failure_blocks_safely():
    """If Slack post fails (no parent_ts), hook MUST block, not allow."""
    clock = _FakeClock()
    client = _FakeSlackClient(clock, post_fails=True)
    exit_code, stderr_msg = run(
        SEND_PAYLOAD,
        client,
        timeout_sec=60.0,
        poll_interval_sec=2.0,
        approver=ME,
        now=clock.now,
        sleep=clock.sleep,
    )
    assert exit_code == EXIT_BLOCK
    assert "failed to post approval prompt" in stderr_msg


def test_no_slack_client_blocks_safely():
    """No SLACK_BOT_TOKEN configured → fail closed, not open."""
    exit_code, stderr_msg = run(
        SEND_PAYLOAD,
        client=None,
        timeout_sec=60.0,
        poll_interval_sec=2.0,
    )
    assert exit_code == EXIT_BLOCK
    assert "not configured" in stderr_msg


# ---------------------------------------------------------------------------
# Tool name matcher
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tool_name",
    [
        "mcp__claude_ai_Superhuman__send_draft",
        "mcp__claude_ai_Gmail__gmail_send_message",
        "gmail_send",
        "send_draft",
        "send_message",
        "superhuman_send",
        "some_namespace_send_draft_v2",
    ],
)
def test_is_send_tool_matches(tool_name):
    assert is_send_tool(tool_name)


@pytest.mark.parametrize(
    "tool_name",
    [
        "mcp__claude_ai_Gmail__gmail_list_messages",
        "mcp__claude_ai_Gmail__create_draft",
        "mcp__claude_ai_Superhuman__list_threads",
        "mcp__claude_ai_Superhuman__create_or_update_draft",
        "mcp__claude_ai_Google_Calendar__list_events",
        "mcp__claude_ai_Slack__slack_send_message",  # judged by pretooluse_shared_post
        "chat.postMessage",
        "Read",
        "Bash",
        "",
    ],
)
def test_is_send_tool_skips_non_email(tool_name):
    assert not is_send_tool(tool_name)


# ---------------------------------------------------------------------------
# Preview extraction
# ---------------------------------------------------------------------------


def test_extract_preview_superhuman_shape():
    p = extract_preview({
        "to": "jordan@example.org",
        "subject": "Re: Sample project",
        "body": "Hey Jordan,\n\nReport sent.",
        "draft_id": "r12345",
    })
    assert p["to"] == "jordan@example.org"
    assert p["subject"] == "Re: Sample project"
    assert "Report sent" in p["body_preview"]
    assert p["draft_id"] == "r12345"


def test_extract_preview_truncates_body():
    long_body = "x" * 5000
    p = extract_preview({"to": "a@b.com", "subject": "s", "body": long_body})
    assert len(p["body_preview"]) <= 200


def test_extract_preview_gmail_recipients_list():
    p = extract_preview({
        "toRecipients": ["member_a@example.com", "bob@example.com"],
        "subject": "S",
        "body": "B",
    })
    assert "member_a@example.com" in p["to"]


def test_extract_preview_missing_fields():
    p = extract_preview({})
    assert p["to"] == "<unknown>"
    assert p["subject"] == "<no subject>"
    assert p["body_preview"] == ""
    assert p["draft_id"] == ""


# ---------------------------------------------------------------------------
# Approval/denial text classifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["no", "no don't", "deny", "stop", "✗", "block this"],
)
def test_is_denial_text_positive(text):
    assert is_denial_text(text)


def test_ambiguous_text_denial_wins():
    """A reply with both approve and deny words is a no, and stops a press."""
    clock = _FakeClock()
    client = _FakeSlackClient(
        clock,
        press_at=5.0,
        replies_at=[(5.0, "UEXAMPLE01", "no don't send it")],
    )
    exit_code, _ = run(
        SEND_PAYLOAD,
        client,
        timeout_sec=60.0,
        poll_interval_sec=2.0,
        approver=ME,
        now=clock.now,
        sleep=clock.sleep,
    )
    assert exit_code == EXIT_BLOCK


def test_a_press_by_somebody_else_is_ignored():
    clock = _FakeClock()
    client = _FakeSlackClient(clock, press_at=5.0, press_by="UBOTSELF")
    assert run(SEND_PAYLOAD, client, timeout_sec=10.0, poll_interval_sec=1.0, approver=ME,
               now=clock.now, sleep=clock.sleep)[0] == EXIT_BLOCK


# ---------------------------------------------------------------------------
# main() — stdin + env wiring
# ---------------------------------------------------------------------------


def test_main_passes_through_non_send_tool_via_stdin():
    stdin = io.StringIO(json.dumps({
        "tool_name": "Read",
        "tool_input": {"file_path": "/foo"},
    }))
    stderr = io.StringIO()
    rc = main(stdin=stdin, stderr=stderr, env={})
    assert rc == EXIT_ALLOW
    assert stderr.getvalue() == ""


def test_main_handles_bad_stdin():
    """The hook is registered for send tools only, so a call it cannot read
    is a send it cannot judge: block and say why."""
    stdin = io.StringIO("not json")
    stderr = io.StringIO()
    rc = main(stdin=stdin, stderr=stderr, env={})
    assert rc == EXIT_BLOCK
    assert "bad stdin" in stderr.getvalue()


def test_main_send_tool_with_nobody_to_ask_blocks():
    """No turn token and no service secret → block (fail closed)."""
    stdin = io.StringIO(json.dumps(SEND_PAYLOAD))
    stderr = io.StringIO()
    rc = main(stdin=stdin, stderr=stderr, env={})
    assert rc == EXIT_BLOCK
    assert "no turn token" in stderr.getvalue()


# ---------------------------------------------------------------------------
# Hook script shape
# ---------------------------------------------------------------------------


def test_hook_script_exists_and_is_executable():
    """Acceptance criterion: shell hook exists and is executable."""
    p = (
        Path(__file__).resolve().parent.parent
        / "core" / "hooks"
        / "pretooluse_email_send.sh"
    )
    assert p.exists(), f"{p} missing"
    mode = p.stat().st_mode
    assert mode & stat.S_IXUSR, f"{p} not executable by owner"


def test_hook_python_script_exists():
    p = (
        Path(__file__).resolve().parent.parent
        / "core" / "hooks"
        / "pretooluse_email_send.py"
    )
    assert p.exists()


def test_settings_example_registers_send_matcher():
    """Acceptance criterion: hook is registered in settings.json such
    that it fires on any send-tool name. Pin the example registration
    block so it can't silently drift."""
    p = (
        Path(__file__).resolve().parent.parent
        / "core" / "hooks"
        / "settings.example.json"
    )
    data = json.loads(p.read_text())
    pre = data["hooks"]["PreToolUse"]
    assert isinstance(pre, list) and pre
    matcher = pre[0]["matcher"]
    # Must cover both the specific MCP tool names AND a defensive substring
    # match for future-renamed sends.
    assert "send_draft" in matcher
    assert "send_message" in matcher
    assert "gmail_send" in matcher
    cmd = pre[0]["hooks"][0]["command"]
    assert cmd.endswith("pretooluse_email_send.sh\" || exit 2")


# ---------------------------------------------------------------------------
# Subprocess smoke test — end-to-end via the actual shell wrapper
# ---------------------------------------------------------------------------


def test_hook_subprocess_skips_non_send_tool():
    """Run the actual shell wrapper as a subprocess with a non-send
    tool name on stdin and verify it exits 0 instantly with no work."""
    hook = (
        Path(__file__).resolve().parent.parent
        / "core" / "hooks"
        / "pretooluse_email_send.sh"
    )
    payload = json.dumps({
        "tool_name": "Read",
        "tool_input": {"file_path": "/etc/hostname"},
    })
    result = subprocess.run(
        [str(hook)],
        input=payload,
        capture_output=True,
        text=True,
        timeout=15,
        # Don't inherit SLACK_BOT_TOKEN — proves we never reach the
        # Slack-post path for non-send tools.
        env={**os.environ, "SLACK_BOT_TOKEN": ""},
    )
    assert result.returncode == EXIT_ALLOW, (
        f"non-send tool should exit 0, got {result.returncode}; "
        f"stderr={result.stderr!r}"
    )
