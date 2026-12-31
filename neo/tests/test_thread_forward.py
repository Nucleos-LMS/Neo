"""Tests for the share-flow forward-with-redaction pipeline.

Covers ticket `share-3-forward-thread-with-redaction`. Acceptance
criteria pinned here:

  1. `classify_channel` returns correct posture given member list
     ('self', 'internal', 'external', 'mixed')
  2. For 'external' posture, the forward output has no $-figure > 5
     digits (regex-verifiable)
  3. For 'internal' posture, all message text is preserved verbatim
     except obvious credentials
  4. Final post in target channel uses the task-thread opener format
     (`📋 Forwarded context: <title>`)
  5. Source-thread footer message links to the new target thread

These tests use a fake Slack client that records every call so we can
make crisp assertions without hitting Slack.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path


from neo.core.privacy_posture import classify_channel  # noqa: E402
from neo.channels.thread_forward import (  # noqa: E402
    ForwardResult,
    forward_thread,
    redact_message_text,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeUsersClient:
    """Just enough surface for classify_channel."""

    def __init__(self, emails: dict[str, str]):
        self.emails = emails
        self.calls: list[str] = []

    def users_info(self, *, user: str) -> dict:
        self.calls.append(user)
        email = self.emails.get(user, "")
        return {"user": {"profile": {"email": email}}}


class _FakeSlack:
    """Records every Slack call forward_thread makes.

    `replies` is the pre-canned conversations_replies result. Every
    chat_postMessage is appended to `posts` with the kwargs we passed.
    Permalinks are returned from `permalinks` keyed by (channel, ts);
    missing keys yield "" so we can test the no-permalink path.
    """

    def __init__(
        self,
        *,
        replies: list[dict],
        emails: dict[str, str] | None = None,
        members: dict[str, list[str]] | None = None,
        permalinks: dict[tuple[str, str], str] | None = None,
    ):
        self.replies = replies
        self.emails = emails or {}
        self.members = members or {}
        self.permalinks = permalinks or {}
        self.posts: list[dict] = []
        self._next_ts = 1_000_000_000

    def _new_ts(self) -> str:
        self._next_ts += 1
        return f"{self._next_ts}.000100"

    def conversations_replies(self, *, channel, ts, limit=100):
        return {"messages": list(self.replies)}

    def chat_postMessage(self, **kwargs):
        new_ts = self._new_ts()
        record = dict(kwargs)
        record["ts"] = new_ts
        self.posts.append(record)
        return {"ok": True, "ts": new_ts}

    def chat_getPermalink(self, *, channel, message_ts):
        link = self.permalinks.get((channel, message_ts), "")
        return {"ok": bool(link), "permalink": link}

    def conversations_members(self, *, channel, limit=200):
        return {"members": list(self.members.get(channel, []))}

    def users_info(self, *, user):
        email = self.emails.get(user, "")
        name = email.split("@")[0] if email else user
        return {"user": {"profile": {"email": email, "display_name": name}}}


# ---------------------------------------------------------------------------
# 1. classify_channel
# ---------------------------------------------------------------------------


ALEX = "UOWNER"
BOT = "UBOT"


def test_classify_channel_self_internal_external_mixed():
    """All four posture branches return the expected label."""
    # 'self' — Alex + bot only, no users_info call needed.
    c = _FakeUsersClient({})
    assert classify_channel(
        {ALEX, BOT}, c, primary_user_id=ALEX, bot_user_id=BOT,
    ) == "self"
    assert c.calls == []

    # 'internal' — Alex + bot + a example.com person.
    drew = "U0EXAMPLE3"
    c = _FakeUsersClient({drew: "drew@example.com"})
    assert classify_channel(
        {ALEX, BOT, drew}, c, primary_user_id=ALEX, bot_user_id=BOT,
    ) == "internal"

    # 'external' — Alex + bot + a non-exampleco person.
    member_e = "UMEMBERE"
    c = _FakeUsersClient({member_e: "member_e@example.org"})
    assert classify_channel(
        {ALEX, BOT, member_e}, c, primary_user_id=ALEX, bot_user_id=BOT,
    ) == "external"

    # 'mixed' — Alex + bot + one internal + one external.
    c = _FakeUsersClient({
        drew: "drew@example.com",
        member_e: "member_e@example.org",
    })
    assert classify_channel(
        {ALEX, BOT, drew, member_e}, c,
        primary_user_id=ALEX, bot_user_id=BOT,
    ) == "mixed"


def test_classify_channel_treats_no_email_as_external():
    """A user with no profile email is treated as external.

    Fail loud: we'd rather over-redact than leak. This is the rule the
    privacy_posture module documents and downstream relies on.
    """
    stranger = "USTRANGE"
    c = _FakeUsersClient({stranger: ""})
    assert classify_channel(
        {ALEX, BOT, stranger}, c, primary_user_id=ALEX, bot_user_id=BOT,
    ) == "external"


def test_classify_channel_users_info_failure_falls_to_external():
    """If users_info raises, we still classify (no crash), as external."""

    class _Broken:
        def users_info(self, *, user):
            raise RuntimeError("slack down")

    assert classify_channel(
        {ALEX, BOT, "U_X"}, _Broken(),
        primary_user_id=ALEX, bot_user_id=BOT,
    ) == "external"


# ---------------------------------------------------------------------------
# 2. External-posture redaction
# ---------------------------------------------------------------------------


_5_PLUS_DIGITS_RE = re.compile(r"\$\s*\d{1,3}(?:,\d{3}){2,}|\$\s*\d{5,}")


def test_forward_strips_dollar_figures_external_posture():
    """No $-figure > 5 digits in any text posted to the target channel.

    Covers the "regex-verifiable" acceptance criterion. We seed the
    source thread with $10K, $50,000, $1,000,000, $123456, and "2.5
    million" — none of those should survive into the target posts.
    """
    target = "CTARGET"
    src = "CSRC"
    replies = [
        {"user": ALEX, "ts": "1700000000.000001",
         "text": "Deal at $50,000 with discount option for $1,000,000."},
        {"user": ALEX, "ts": "1700000001.000002",
         "text": "Other contract is $123456 and the big one is 2.5 million."},
        {"user": ALEX, "ts": "1700000002.000003",
         "text": "Small numbers like 2026 or 5060 should survive."},
    ]
    slack = _FakeSlack(
        replies=replies,
        members={target: [ALEX, BOT, "UMEMBERE"]},
        permalinks={
            (src, "1700000000.000000"): "https://slack.example/src",
        },
    )

    result = forward_thread(
        source_channel=src,
        source_thread_ts="1700000000.000000",
        target_channel=target,
        posture="external",
        client=slack,
        primary_user_id=ALEX,
        bot_user_id=BOT,
        target_channel_name="alex-member_e",
    )

    assert isinstance(result, ForwardResult)

    # Every post to the TARGET channel must be free of >=5-digit $-figures
    # AND of "million"/"billion" phrasings.
    target_posts = [p for p in slack.posts if p["channel"] == target]
    assert target_posts, "expected at least the opener in target channel"
    for p in target_posts:
        text = p["text"]
        assert not _5_PLUS_DIGITS_RE.search(text), (
            f"posted text leaked a large $-figure: {text!r}"
        )
        assert "million" not in text.lower(), (
            f"posted text leaked 'million': {text!r}"
        )
        assert "billion" not in text.lower(), (
            f"posted text leaked 'billion': {text!r}"
        )

    # Reasonable small-number context should be preserved (year, port).
    body_blob = "\n".join(p["text"] for p in target_posts)
    assert "2026" in body_blob
    assert "5060" in body_blob


def test_redact_message_text_handles_various_dollar_shapes():
    """Spot-check the regex for the common $-figure shapes in chat."""
    cases = [
        "We saw $10,000 in deal value",
        "Just $50000 this quarter",
        "Try $1.2M before EOY",
        "Big one is $1,234,567.89",
        "Quote was $100K firm",
        "2.5 million in pipeline",
    ]
    for raw in cases:
        out = redact_message_text(raw, "external")
        assert not _5_PLUS_DIGITS_RE.search(out), out
        assert "million" not in out.lower(), out
        assert "[redacted-figure]" in out, (
            f"didn't redact figure in {raw!r}: {out!r}"
        )


# ---------------------------------------------------------------------------
# 3. Internal posture preserves text verbatim (except credentials)
# ---------------------------------------------------------------------------


def test_forward_preserves_internal_posture():
    """Internal posture keeps $-figures, deal stages, names verbatim."""
    target = "CINT"
    src = "CSRC"
    body = (
        "HubSpot deal stage update: closed-won at $100,000 with "
        "Acme. Drew, can you log this?"
    )
    replies = [
        {"user": ALEX, "ts": "1700000000.000001", "text": body},
    ]
    slack = _FakeSlack(
        replies=replies,
        members={target: [ALEX, BOT, "U0EXAMPLE3"]},
    )

    forward_thread(
        source_channel=src,
        source_thread_ts="1700000000.000000",
        target_channel=target,
        posture="internal",
        client=slack,
        primary_user_id=ALEX,
        bot_user_id=BOT,
        target_channel_name="alex-drew",
    )

    target_posts = [p for p in slack.posts if p["channel"] == target]
    blob = "\n".join(p["text"] for p in target_posts)
    # The verbatim parts — name + figure + deal stage — must survive.
    assert "$100,000" in blob
    assert "Drew" in blob
    assert "closed-won" in blob
    assert "[redacted-figure]" not in blob


def test_internal_posture_still_strips_obvious_credentials():
    """Internal posture isn't a free pass for OAuth tokens, SSNs, etc."""
    secret = "sk-ant-abcdefghij0123456789klmnop"
    text = f"Token: {secret} (don't share)"
    out = redact_message_text(text, "internal")
    assert secret not in out
    assert "[redacted-token]" in out

    ssn = "Alex's SSN is 123-45-6789 fyi"
    out2 = redact_message_text(ssn, "internal")
    assert "123-45-6789" not in out2
    assert "[redacted-ssn]" in out2


# ---------------------------------------------------------------------------
# 4. Task-thread opener format in target
# ---------------------------------------------------------------------------


def test_forward_posts_to_target_with_task_thread_format():
    """Opener is the literal '📋 *Forwarded context: <title>*' line."""
    target = "CTARG"
    src = "CSRC"
    replies = [
        {"user": ALEX, "ts": "1700000000.000001",
         "text": "Q2 roadmap review with Drew. Three priorities."},
        {"user": ALEX, "ts": "1700000001.000002",
         "text": "Action items follow."},
    ]
    slack = _FakeSlack(
        replies=replies,
        members={target: [ALEX, BOT, "U0EXAMPLE3"]},
        permalinks={
            (src, "1700000000.000000"): "https://slack.example/source-thread",
        },
    )

    result = forward_thread(
        source_channel=src,
        source_thread_ts="1700000000.000000",
        target_channel=target,
        posture="internal",
        client=slack,
        primary_user_id=ALEX,
        bot_user_id=BOT,
        target_channel_name="alex-drew",
    )

    # First target post is the opener; it must match the task-thread shape.
    target_posts = [p for p in slack.posts if p["channel"] == target]
    assert target_posts, "expected at least one post in target channel"
    opener = target_posts[0]
    # No thread_ts — it's a TOP-LEVEL message.
    assert "thread_ts" not in opener or opener.get("thread_ts") in (None, "")
    assert opener["text"].startswith("📋 *Forwarded context:")
    assert opener["text"].endswith("*") or "\n_From <" in opener["text"]
    # The source permalink is linked in the opener footer.
    assert "https://slack.example/source-thread" in opener["text"]
    # The opener's ts is returned as the target_thread_ts.
    assert result.target_thread_ts == opener["ts"]

    # Subsequent target posts are threaded under the opener.
    follow_ups = target_posts[1:]
    assert follow_ups, "expected redacted history under the opener"
    for fp in follow_ups:
        assert fp.get("thread_ts") == opener["ts"]


# ---------------------------------------------------------------------------
# 5. Source-thread footer links to new target thread
# ---------------------------------------------------------------------------


def test_source_thread_gets_footer_link():
    """After forwarding, the source thread gets a 'Forwarded to ...' reply
    that links to the new target thread permalink."""
    target = "CTARG2"
    src = "CSRC2"
    src_thread = "1700000000.000000"
    replies = [
        {"user": ALEX, "ts": "1700000000.000001",
         "text": "Forwarding this conversation now."},
    ]
    slack = _FakeSlack(
        replies=replies,
        members={target: [ALEX, BOT, "U0EXAMPLE3"]},
    )
    # Permalink for whichever target ts we end up assigning to the
    # opener. The fake assigns sequential ts; pre-seed the *first* ts.
    expected_opener_ts = f"{slack._next_ts + 1}.000100"
    slack.permalinks[(target, expected_opener_ts)] = \
        "https://slack.example/target-thread"

    result = forward_thread(
        source_channel=src,
        source_thread_ts=src_thread,
        target_channel=target,
        posture="internal",
        client=slack,
        primary_user_id=ALEX,
        bot_user_id=BOT,
        target_channel_name="alex-drew",
    )

    assert result.target_thread_ts == expected_opener_ts

    # Find the source-channel footer post (the only one to SRC with
    # the correct thread_ts).
    src_posts = [
        p for p in slack.posts
        if p["channel"] == src and p.get("thread_ts") == src_thread
    ]
    assert src_posts, "expected exactly one footer reply in source thread"
    footer = src_posts[-1]
    assert "Forwarded to" in footer["text"]
    assert "alex-drew" in footer["text"]
    assert "https://slack.example/target-thread" in footer["text"]
    assert "continues there" in footer["text"]
    assert result.source_footer_ts == footer["ts"]
