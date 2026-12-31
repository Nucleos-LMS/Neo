"""Tests for the outbound email-send approval flow.

Policy: an outbound reply that could affect anyone other than the requester is
parked in ``pending_email_sends`` and posted to Alex's Slack DM as a SHORT
top-level approval message + a THREADED full-draft reply. It only goes out
after Alex approves (resolved via magic-link), which the ``email_send_poll``
resolver acts on.

The original rule was an absolute "Neo must NEVER auto-send".
Alex narrowed it: a "share"-verdict reply to an approved-domain
requester on a 1:1 thread now sends immediately, because that exchange is
between the requester and Neo alone. Everything with a third party in it —
"ask_owner", and "share" on a group thread — still parks for approval.

Pins:
- "share" + approved-domain requester + 1:1 thread -> AUTO-SENDS reply-all, no
  approval row (the carve-out).
- "ask_owner" creates a pending_email_send row and posts BOTH the top-level
  (short, with Approve/Deny buttons) and threaded (full draft) Slack messages.
  NO email is sent during processing.
- "block" sends NO email and NO approval row (just a Slack notice).
- A requester outside the approved corporate domains is skipped outright.
- approve -> the resolver sends the email in-thread + marks sent + posts "sent".
- deny -> the resolver sends NOTHING + marks discarded + posts "won't send".

NOTE: an earlier change added a corporate-requester pre-filter that
runs BEFORE the judge — Neo only acts on mail from an approved corporate
domain (ECHO_REQUESTER_DOMAINS, default example.com + example.org). The fixtures
below therefore send from ``ada@example.org``: an approved requester domain that is
NOT the org's own domain, so the first-touch onboarding branch stays out of the
way and the message reaches the approval gate these tests exist to pin. The
gate itself is pinned separately by
``test_non_corporate_requester_is_skipped_before_the_gate``.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest


from neo.domain import email_addressing  # noqa: E402
from neo.channels import email_channel  # noqa: E402
from neo.channels.email import send_poll as email_send_poll  # noqa: E402
from neo.core import env_guard  # noqa: E402
from neo.core import sensitivity  # noqa: E402
from neo.core import connections  # noqa: E402
from neo.core.storage import Store  # noqa: E402


OWNER_DM = "D_OWNER_DM"


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class FakeSlack:
    """Records chat.postMessage calls; hands back a parent ts so the channel
    can thread the full-draft reply under the top-level message."""

    def __init__(self, post_ts: str = "1700000000.000100"):
        self.posts: list[dict[str, Any]] = []
        self._post_ts = post_ts

    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": self._post_ts, "channel": kwargs.get("channel")}


class FakeGraph:
    """Records sends. reply_to_message / send_mail mirror AppOnlyGraphClient."""

    def reply_all_to_message(self, message_id, *, body_html, cc=None, to=None, attachments=None):
        # email_channel's internal-requester auto-send calls
        # reply_all_to_message; without it the call raised AttributeError and
        # the code fell back to approval routing, so these tests were passing
        # for the wrong reason.
        self.replies_all.append({"message_id": message_id, "body_html": body_html,
                                 "to": to, "cc": cc})

    def __init__(self):
        self.replies_all: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []
        self.sends: list[dict[str, Any]] = []

    def reply_to_message(self, message_id, *, body_html):
        self.replies.append({"message_id": message_id, "body_html": body_html})

    def send_mail(self, *, to, subject, body_html, cc=None, attachments=None):
        self.sends.append({"to": to, "subject": subject, "cc": cc})


class _Result:
    def __init__(self, text):
        self.final_text = text
        self.session_id = "sess-1"
        self.error = None


def _msg(**over):
    base = {
        "id": "MSG123",
        "conversationId": "CONV1",
        "internetMessageId": "<imid@x>",
        "subject": "Partnership question",
        "body": {"contentType": "text", "content": "Can you send the deck?"},
        "from": {"emailAddress": {"address": "ada@example.org"}},
        "internetMessageHeaders": [{"name": "X-MS-Exchange-Organization-AuthAs", "value": "Internal"}],
        "toRecipients": [{"emailAddress": {"address": "echo@example.com"}}],
        "ccRecipients": [],
        "isDraft": False,
        "webLink": "https://outlook.office.com/owa/?ItemID=MSG123",
    }
    base.update(over)
    return base


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


@pytest.fixture(autouse=True)
def _patch_pipeline(monkeypatch):
    """Force the judge to RESPOND, the brain to a canned draft, and the owner
    check to non-owner so the flow is deterministic and offline."""
    monkeypatch.setattr(
        email_addressing, "should_respond",
        lambda **_kw: type("D", (), {"respond": True, "reason": "addressed",
                                     "confidence": 0.9})(),
    )
    monkeypatch.setattr(connections, "canonical_user", lambda **_kw: "ada@example.org")
    monkeypatch.setattr(connections, "is_primary", lambda _u: False)
    monkeypatch.setenv("NEO_DM_CHANNEL", OWNER_DM)
    monkeypatch.setattr(email_channel, "NEO_DM_CHANNEL", OWNER_DM)


def _run_brain(**_kw):
    return _Result("Sure, here's the deck. Best,\n\nOwner")


# ---------------------------------------------------------------------------
# 1. share + internal requester + 1:1 thread -> AUTO-SENDS (no approval)
# ---------------------------------------------------------------------------


def test_share_reply_to_internal_requester_auto_sends(store, monkeypatch):
    """Pins the policy change, NOT the original never-auto-send rule.

    A "share" reply to an approved-domain requester on a 1:1 thread now goes out
    immediately via reply-all: the exchange is between that requester and Neo
    alone, so there is no third party to gate on. "ask_owner" (another user's
    data implicated) and group threads still park for approval — those are
    covered below and are what keeps the approval gate honest.
    """
    monkeypatch.setattr(sensitivity, "classify", lambda *_a, **_kw: "share")
    slack = FakeSlack()
    graph = FakeGraph()

    result = email_channel.process_message(
        _msg(), graph=graph, store=store, run_brain=_run_brain, slack=slack,
    )

    assert result.action == "sent"
    assert result.verdict == "share"
    # Sent reply-all on the original thread, exactly once.
    assert len(graph.replies_all) == 1
    assert graph.replies_all[0]["message_id"] == "MSG123"
    # It auto-sent, so nothing was parked for approval.
    with store._conn() as c:
        n = c.execute("SELECT COUNT(*) FROM pending_email_sends").fetchone()[0]
    assert n == 0


# ---------------------------------------------------------------------------
# 2. ask_owner -> parks row + posts top-level + threaded; sends NOTHING
# ---------------------------------------------------------------------------


def test_ask_owner_requests_approval_no_send(store, monkeypatch):
    monkeypatch.setattr(sensitivity, "classify", lambda *_a, **_kw: "ask_owner")
    # Approve/Deny links are built on the org's public URL (unset = no link).
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://neo.example.com")
    slack = FakeSlack()
    graph = FakeGraph()

    result = email_channel.process_message(
        _msg(), graph=graph, store=store, run_brain=_run_brain, slack=slack,
    )

    assert result.action == "held"
    assert result.verdict == "ask_owner"
    # NO email sent during processing — by any send method.
    assert graph.replies == [] and graph.sends == [] and graph.replies_all == []

    # Two Slack posts: top-level (with buttons) + threaded full draft.
    assert len(slack.posts) == 2
    top, threaded = slack.posts[0], slack.posts[1]
    assert "blocks" in top and "thread_ts" not in top
    assert ":email:" in top["text"] and "Partnership question" in top["text"]
    # Approve/Deny URL buttons present.
    actions = [b for b in top["blocks"] if b["type"] == "actions"][0]
    labels = {e["text"]["text"] for e in actions["elements"]}
    assert labels == {"Approve", "Deny"}
    assert all(e.get("url", "").startswith("http") for e in actions["elements"])
    # Threaded full draft under the top-level ts.
    assert threaded["thread_ts"] == "1700000000.000100"
    assert "Full draft reply" in threaded["text"]
    assert "*To:*" in threaded["text"] and "*Subject:*" in threaded["text"]
    assert "Open original:" in threaded["text"]

    # Exactly one pending row, status pending, threaded ts backfilled.
    rows = store.list_resolved_unsent_email_sends()
    assert rows == []  # none resolved yet
    # Fetch by scanning: there should be one pending row.
    with store._conn() as c:
        ids = [r[0] for r in c.execute(
            "SELECT request_id FROM pending_email_sends WHERE status='pending'"
        ).fetchall()]
    assert len(ids) == 1
    rec = store.get_pending_email_send(ids[0])
    assert rec["to"] == ["ada@example.org"]
    assert rec["thread_ts"] == "1700000000.000100"
    assert rec["reply_message_id"] == "MSG123"
    assert rec["owner"]  # Alex's slack id


# ---------------------------------------------------------------------------
# 3. block -> no email, no row, just a Slack notice
# ---------------------------------------------------------------------------


def test_block_sends_no_email_no_row(store, monkeypatch):
    monkeypatch.setattr(sensitivity, "classify", lambda *_a, **_kw: "block")
    slack = FakeSlack()
    graph = FakeGraph()

    result = email_channel.process_message(
        _msg(), graph=graph, store=store, run_brain=_run_brain, slack=slack,
    )
    assert result.action == "blocked"
    assert graph.replies == [] and graph.sends == []
    with store._conn() as c:
        n = c.execute("SELECT COUNT(*) FROM pending_email_sends").fetchone()[0]
    assert n == 0
    # A single notice posted, no buttons.
    assert len(slack.posts) == 1
    assert "Skipped" in slack.posts[0]["text"]


# ---------------------------------------------------------------------------
# 4. approve -> resolver sends in-thread + marks sent + posts "sent"
# ---------------------------------------------------------------------------


def test_approve_then_resolver_sends(store, monkeypatch):
    monkeypatch.setattr(sensitivity, "classify", lambda *_a, **_kw: "ask_owner")
    chan_slack = FakeSlack()
    email_channel.process_message(
        _msg(), graph=FakeGraph(), store=store, run_brain=_run_brain,
        slack=chan_slack,
    )
    with store._conn() as c:
        rid = c.execute(
            "SELECT request_id FROM pending_email_sends WHERE status='pending'"
        ).fetchone()[0]

    # Owner approves via magic-link (mimics the web app /approve).
    assert store.resolve_pending_email_send(rid, "approved", "link", now=10)

    # Resolver runs. email_send_poll.process_one opens with
    # env_guard.assert_can_send("email"), which correctly refuses off-prod —
    # this box is VULCAN_ENV=staging. Neutralize the guard for this test ONLY,
    # so the resolver's own logic (in-thread send, status, Slack notice) is
    # what's under test. Two things keep this honest: the send target is a
    # FakeGraph, so nothing can leave the box either way; and the assertion
    # below pins that the guard really is wired into this path, so removing it
    # from production still fails the suite. VULCAN_ENV is never set to prod.
    assert email_send_poll.assert_can_send is env_guard.assert_can_send
    monkeypatch.setattr(email_send_poll, "assert_can_send", lambda _kind: None)

    poll_slack = FakeSlack()
    graph = FakeGraph()
    rows = store.list_resolved_unsent_email_sends()
    assert len(rows) == 1
    res = email_send_poll.process_one(rows[0], graph=graph, store=store, slack=poll_slack)

    assert res == "sent"
    # Sent in-thread to the original message, addressed to exactly what the
    # approver saw (the sender alone on this 1:1) — never Graph's guess.
    assert len(graph.replies_all) == 1 and graph.replies == []
    assert graph.replies_all[0]["message_id"] == "MSG123"
    assert graph.replies_all[0]["to"] == ["ada@example.org"]
    assert graph.replies_all[0]["cc"] == []
    assert graph.sends == []
    rec = store.get_pending_email_send(rid)
    assert rec["status"] == "sent" and rec["sent_at"]
    assert any("Sent" in p["text"] for p in poll_slack.posts)
    assert poll_slack.posts[0]["thread_ts"] == "1700000000.000100"


# ---------------------------------------------------------------------------
# 5. deny -> resolver sends NOTHING + marks discarded + posts "won't send"
# ---------------------------------------------------------------------------


def test_deny_then_resolver_discards(store, monkeypatch):
    monkeypatch.setattr(sensitivity, "classify", lambda *_a, **_kw: "ask_owner")
    email_channel.process_message(
        _msg(), graph=FakeGraph(), store=store, run_brain=_run_brain,
        slack=FakeSlack(),
    )
    with store._conn() as c:
        rid = c.execute(
            "SELECT request_id FROM pending_email_sends WHERE status='pending'"
        ).fetchone()[0]

    assert store.resolve_pending_email_send(rid, "denied", "link", now=20)

    poll_slack = FakeSlack()
    graph = FakeGraph()
    rows = store.list_resolved_unsent_email_sends()
    res = email_send_poll.process_one(rows[0], graph=graph, store=store, slack=poll_slack)

    assert res == "discarded"
    assert graph.replies == [] and graph.sends == []
    rec = store.get_pending_email_send(rid)
    assert rec["status"] == "discarded"
    assert any("Won't send" in p["text"] or "discarded" in p["text"].lower()
               for p in poll_slack.posts)


# ---------------------------------------------------------------------------
# 6. resolve is single-use (re-clicked link is a harmless no-op)
# ---------------------------------------------------------------------------


def test_non_corporate_requester_is_skipped_before_the_gate(store, monkeypatch):
    """An outside sender can never direct Neo.

    This is the pre-filter that the fixtures above deliberately step around. It
    runs before the judge, so an outsider's mail produces NO draft, NO approval
    row, and NO outbound mail — a stricter outcome than the approval gate, not
    a weaker one.
    """
    monkeypatch.setattr(sensitivity, "classify", lambda *_a, **_kw: "share")
    slack = FakeSlack()
    graph = FakeGraph()

    result = email_channel.process_message(
        _msg(**{"from": {"emailAddress": {"address": "mailbox1101@mail.example"}}}),
        graph=graph, store=store, run_brain=_run_brain, slack=slack,
    )

    assert result.action == "skipped"
    assert "corporate domain" in result.reason
    assert graph.replies == [] and graph.sends == []
    assert slack.posts == []
    with store._conn() as c:
        n = c.execute("SELECT COUNT(*) FROM pending_email_sends").fetchone()[0]
    assert n == 0


def test_resolve_is_single_use(store, monkeypatch):
    monkeypatch.setattr(sensitivity, "classify", lambda *_a, **_kw: "ask_owner")
    email_channel.process_message(
        _msg(), graph=FakeGraph(), store=store, run_brain=_run_brain,
        slack=FakeSlack(),
    )
    with store._conn() as c:
        rid = c.execute(
            "SELECT request_id FROM pending_email_sends WHERE status='pending'"
        ).fetchone()[0]
    assert store.resolve_pending_email_send(rid, "approved", "link", now=1) is True
    assert store.resolve_pending_email_send(rid, "denied", "link", now=2) is False
