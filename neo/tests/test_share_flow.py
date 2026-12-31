"""Regression tests for the conversational share-thread flow.

Ticket: share-2-share-flow-conversational.

Pins the contract:
- `parse_share_intent` recognises add/share with/loop in/include phrasings
  and rejects unrelated messages.
- `handle_share_request` proposes the right numbered prompt when an
  existing channel is found vs. when one needs creation.
- `answer_share_press` executes the chosen branch and clears
  the pending state.
- A non-Alex initiator triggers a DM-veto to Alex before any channel
  activity (denial keeps the source thread in "checking with Alex" mode).
- The pending share state is swept after the 10-minute timeout and the
  user gets a "cancelled — Alex didn't respond" reply.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest


from neo.channels.share_intent import parse_share_intent, slack_channel_name  # noqa: E402
from neo.channels import share_handler  # noqa: E402
from neo.channels.share_handler import (  # noqa: E402
    answer_share_press,
    consume_share_decision_reply,
    expire_pending_shares,
    handle_share_request,
)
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


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class FakeSlack:
    """Records posts + dispenses canned read responses."""

    def __init__(
        self,
        *,
        reactions: list[dict[str, Any]] | None = None,
        replies: list[dict[str, Any]] | None = None,
        users: dict[str, str] | None = None,
        post_ts: str = "1700000000.000100",
    ) -> None:
        self.posts: list[dict[str, Any]] = []
        self._reactions = list(reactions or [])
        self._replies = list(replies or [])
        self._users = dict(users or {})
        self._post_ts = post_ts

    # write-side --------------------------------------------------------
    def chat_postMessage(self, **kwargs):
        self.posts.append(kwargs)
        return {"ok": True, "ts": self._post_ts, "channel": kwargs.get("channel")}

    # read-side ---------------------------------------------------------
    def reactions_get(self, **kwargs):
        return {"ok": True, "message": {"reactions": list(self._reactions)}}

    def conversations_replies(self, **kwargs):
        return {"ok": True, "messages": list(self._replies)}

    def users_info(self, user: str):
        name = self._users.get(user)
        if not name:
            return {"ok": False, "user": None}
        return {
            "ok": True,
            "user": {
                "id": user,
                "name": name,
                "profile": {"display_name": name, "real_name": name},
            },
        }


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


# ---------------------------------------------------------------------------
# 1. parse_share_intent
# ---------------------------------------------------------------------------


def test_parse_share_intent_recognizes_phrasings():
    """Add / share with / loop in / include all parse, single + multi user."""
    cases = {
        f"@neo add <@{DREW}> to this thread": [DREW],
        f"@neo share with <@{DREW}>": [DREW],
        f"@neo loop in <@{DREW}> and <@{MEMBER_E}>": [DREW, MEMBER_E],
        f"@neo include <@{DREW}>, <@{MEMBER_E}>": [DREW, MEMBER_E],
        # Bracketed mention form Slack actually delivers.
        f"<@{BOT}> add <@{DREW}> please": [DREW],
        # No-prefix form when the bot is already in the thread.
        f"neo, add <@{MEMBER_E}>": [MEMBER_E],
    }
    for text, expected in cases.items():
        assert parse_share_intent(text) == expected, f"failed for: {text}"


def test_parse_share_intent_returns_none_for_unrelated():
    """Non-share chatter (or share verbs without the bot-name anchor) → None."""
    rejected = [
        "",
        "let's add Drew to the doc",
        f"adding <@{DREW}> later",
        "share this with the team please",
        "what should I tell drew",
        "@neo what's the latest from drew",  # not a share verb
    ]
    for text in rejected:
        assert parse_share_intent(text) is None, f"should reject: {text}"


# ---------------------------------------------------------------------------
# 2. handle_share_request — branch selection
# ---------------------------------------------------------------------------


def test_handle_share_request_proposes_reuse_when_channel_exists(
    store: Store, monkeypatch
):
    """When find_channel_for_members returns a hit, prompt is reuse-shaped."""
    monkeypatch.setattr(
        share_handler, "_find_channel_for_members_safe",
        lambda *_a, **_kw: {"channel_id": "C_EXISTING", "channel_name": "alex-drew-bot"},
    )
    slack = FakeSlack(users={DREW: "Drew"})
    event = {"channel": "D_OWNER_DM", "ts": "1.0", "thread_ts": "1.0"}

    result = handle_share_request(
        event, slack, store,
        target_user_ids=[DREW], initiator=ALEX, now=100,
    )

    assert result == "proposed_reuse"
    assert len(slack.posts) == 1
    text = slack.posts[0]["text"]
    assert "Found existing channel" in text
    assert "alex-drew-bot" in text
    assert "1. Forward" in text
    assert "2. Share link" in text
    assert "3." in text

    pending = store.get_pending_share_decision(
        channel="D_OWNER_DM", thread_ts="1.0",
    )
    assert pending is not None
    assert pending["existing_channel_id"] == "C_EXISTING"
    assert ALEX in pending["target_set"]
    assert DREW in pending["target_set"]
    assert BOT in pending["target_set"]


def test_handle_share_request_proposes_create_when_no_channel(
    store: Store, monkeypatch
):
    monkeypatch.setattr(
        share_handler, "_find_channel_for_members_safe", lambda *_a, **_kw: None,
    )
    slack = FakeSlack(users={DREW: "Drew", MEMBER_E: "Member_E"})
    event = {"channel": "D_OWNER_DM", "ts": "2.0", "thread_ts": "2.0"}

    result = handle_share_request(
        event, slack, store,
        target_user_ids=[DREW, MEMBER_E], initiator=ALEX, now=200,
    )

    assert result == "proposed_create"
    text = slack.posts[0]["text"]
    assert "No matching channel found" in text
    assert "Drew" in text and "Member_E" in text
    assert "1. Create private channel" in text
    assert "2. Create the channel, no forward" in text
    assert "3. Cancel" in text

    pending = store.get_pending_share_decision(
        channel="D_OWNER_DM", thread_ts="2.0",
    )
    assert pending is not None
    assert pending["existing_channel_id"] is None


# ---------------------------------------------------------------------------
# 3. answer_share_press, and a typed answer that does nothing
# ---------------------------------------------------------------------------


PROMPT = "1700000000.000100"          # FakeSlack's ts for every post


def _open_prompt(store, monkeypatch, existing=None, initiator=ALEX, thread="3.0"):
    monkeypatch.setattr(share_handler, "_primary_user_id", lambda: ALEX)
    monkeypatch.setattr(share_handler, "_find_channel_for_members_safe",
                        lambda *_a, **_kw: existing)
    slack = FakeSlack(users={DREW: "Drew"})
    share_handler.continue_share_after_approval(slack, store, {
        "initiator": initiator, "target_user_ids": [DREW],
        "source_channel": "D_OWNER_DM", "source_thread": thread}, now=300)
    buttons = [e["value"] for b in slack.posts[-1]["blocks"]
               for e in b.get("elements", [])]
    slack.posts.clear()
    done: list[tuple] = []
    hooks = dict(forward_thread=lambda **kw: done.append(("forward", kw)),
                 post_permalink=lambda **kw: done.append(("link", kw)),
                 create_channel=lambda **kw: (done.append(("create", kw)),
                                              {"channel_id": "C_NEW"})[1])

    def press(decision, user=ALEX, ts=PROMPT, channel="D_OWNER_DM", **kw):
        return answer_share_press(slack, store, channel=channel, prompt_ts=ts,
                                  user_id=user, decision=decision, **hooks, **kw)
    return slack, buttons, done, press


EXISTING = {"channel_id": "C_EXISTING", "channel_name": "alex-drew-bot"}


def test_a_press_forwards_once(store: Store, monkeypatch):
    slack, buttons, done, press = _open_prompt(store, monkeypatch, EXISTING)
    assert buttons == ["forward", "link", "cancel"]
    assert press("forward") == ""
    assert [(k, d["target_channel_id"], d["source_thread"]) for k, d in done] == [
        ("forward", "C_EXISTING", "3.0")]
    assert any("Forwarded" in p["text"] for p in slack.posts)
    assert store.get_pending_share_decision(channel="D_OWNER_DM", thread_ts="3.0") is None
    assert press("forward") and len(done) == 1       # the second press finds nothing


def test_a_press_cancels(store: Store, monkeypatch):
    slack, buttons, done, press = _open_prompt(store, monkeypatch)
    assert buttons == ["create_forward", "create_only", "cancel"]
    assert press("cancel") == "" and done == []
    assert any("Cancelled" in p["text"] for p in slack.posts)


@pytest.mark.parametrize("text", ["1", "2", "3", "forward", "link please"])
@pytest.mark.parametrize("user", [ALEX, None, DREW])
def test_a_typed_answer_never_shares(store: Store, monkeypatch, text, user):
    """Text can come from a program holding someone's Slack access."""
    slack, _, _, _ = _open_prompt(store, monkeypatch, EXISTING)
    monkeypatch.setattr(share_handler, "_default_create_channel",
                        lambda *a, **k: pytest.fail("a typed answer acted"))
    handled = consume_share_decision_reply(
        {"channel": "D_OWNER_DM", "ts": "3.1", "thread_ts": "3.0",
         "user": user, "text": text}, slack, store)
    assert handled is (user == ALEX)
    assert [p["text"][:12] for p in slack.posts] == (["Please press"] if handled else [])
    assert store.get_pending_share_decision(channel="D_OWNER_DM", thread_ts="3.0")


@pytest.mark.parametrize("kw", [
    dict(user=DREW), dict(user=""), dict(ts="9.9"), dict(ts=""),
    dict(channel="C_OTHER"), dict(edited=True), dict(decision="create_only")])
def test_a_press_that_is_not_the_askers_on_that_message_does_nothing(
        store: Store, monkeypatch, kw):
    slack, _, done, press = _open_prompt(store, monkeypatch, EXISTING)
    assert press(kw.pop("decision", "forward"), **kw)
    assert done == [] and slack.posts == []
    assert store.get_pending_share_decision(channel="D_OWNER_DM", thread_ts="3.0")


def test_an_older_database_gets_the_new_column(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE pending_shares (channel TEXT NOT NULL, thread_ts TEXT NOT NULL, "
              "target_set_json TEXT NOT NULL, existing_channel_id TEXT, initiator TEXT NOT NULL, "
              "created_at INTEGER NOT NULL, PRIMARY KEY (channel, thread_ts))")
    c.execute("INSERT INTO pending_shares VALUES ('C','1.0','[]',NULL,'U',1)")
    c.commit()
    c.close()
    s = Store(db)
    assert s.get_pending_share_decision(channel="C", thread_ts="1.0")
    assert not s.claim_pending_share(channel="C", prompt_ts="")   # an old row can't be pressed


def test_consume_share_decision_reply_no_pending_returns_false(store: Store):
    """No pending state → return False so caller routes message normally."""
    slack = FakeSlack()
    handled = consume_share_decision_reply(
        {"channel": "D_OWNER_DM", "ts": "5.0", "thread_ts": "5.0",
         "user": ALEX, "text": "1"},
        slack, store,
    )
    assert handled is False
    assert slack.posts == []


# ---------------------------------------------------------------------------
# 4. Non-Alex initiator → DM-veto
# ---------------------------------------------------------------------------


def test_non_avery_initiator_asks_and_does_not_wait(store: Store, monkeypatch):
    """A non-owner's share request parks an APPROVAL and stops there.

    It used to DM Alex and then block the worker thread for up to 60 seconds
    polling for a ✅ — approval by emoji, from whoever could react in that DM,
    with silence meaning deny and a restart losing the whole decision. Now the
    ask is a row plus a card, nothing blocks, and no share state is parked
    until a human actually approves.
    """
    asks: list[dict] = []

    def fake_ask(client, store_, *, initiator, target_user_ids,
                 source_channel, source_thread, now=None):
        asks.append({"initiator": initiator, "targets": target_user_ids,
                     "channel": source_channel, "thread": source_thread})
        return "req-1"

    monkeypatch.setattr(share_handler, "request_share_approval", fake_ask)
    monkeypatch.setattr(
        share_handler, "_find_channel_for_members_safe", lambda *_a, **_kw: None,
    )
    slack = FakeSlack()
    event = {"channel": "C_TEAM", "ts": "6.0", "thread_ts": "6.0"}

    result = handle_share_request(
        event, slack, store,
        target_user_ids=[MEMBER_E], initiator=DREW, now=600,
    )

    assert result == "pending_approval"
    assert len(asks) == 1 and asks[0]["initiator"] == DREW
    # Nothing is parked as a share decision until the owner says yes.
    assert store.get_pending_share_decision(
        channel="C_TEAM", thread_ts="6.0",
    ) is None
    # The source thread is told, so nobody is left waiting on silence.
    assert any("approve" in p["text"].lower() for p in slack.posts)


def test_an_ask_that_cannot_be_made_is_not_claimed(store: Store, monkeypatch):
    """If the request could not be parked, the thread must not be told that
    an approval is pending — there would be nothing to approve."""
    monkeypatch.setattr(share_handler, "request_share_approval",
                        lambda *a, **kw: "")
    slack = FakeSlack()
    result = handle_share_request(
        {"channel": "C_TEAM", "ts": "6.5", "thread_ts": "6.5"},
        slack, store, target_user_ids=[MEMBER_E], initiator=DREW, now=650,
    )
    assert result == "vetoed"
    assert any("couldn't reach" in p["text"] for p in slack.posts)


def test_the_approval_tap_resumes_the_share(store: Store, monkeypatch):
    """The continuation is the SAME code the owner's own request runs — the
    numbered prompt plus the parked decision."""
    monkeypatch.setattr(
        share_handler, "_find_channel_for_members_safe", lambda *_a, **_kw: None,
    )
    slack = FakeSlack(users={MEMBER_E: "Member_E"})

    result = share_handler.continue_share_after_approval(
        slack, store,
        {"initiator": DREW, "target_user_ids": [MEMBER_E],
         "source_channel": "C_TEAM", "source_thread": "7.0"},
        now=700,
    )

    assert result == "proposed_create"
    assert store.get_pending_share_decision(
        channel="C_TEAM", thread_ts="7.0",
    ) is not None


def test_the_owner_is_never_asked_to_approve_their_own_share(
    store: Store, monkeypatch,
):
    monkeypatch.setattr(
        share_handler, "_find_channel_for_members_safe", lambda *_a, **_kw: None,
    )
    asked: list = []
    monkeypatch.setattr(share_handler, "request_share_approval",
                        lambda *a, **kw: asked.append(1) or "req")
    slack = FakeSlack(users={MEMBER_E: "Member_E"})

    result = handle_share_request(
        {"channel": "C_TEAM", "ts": "7.5", "thread_ts": "7.5"},
        slack, store, target_user_ids=[MEMBER_E], initiator=ALEX, now=750,
    )
    assert result == "proposed_create" and asked == []


# ---------------------------------------------------------------------------
# 5. Pending-state timeout
# ---------------------------------------------------------------------------


def test_pending_state_times_out(store: Store, monkeypatch):
    """A pending share older than 10 min gets swept + a cancel message posted."""
    monkeypatch.setattr(
        share_handler, "_find_channel_for_members_safe", lambda *_a, **_kw: None,
    )
    slack = FakeSlack(users={DREW: "Drew"})
    handle_share_request(
        {"channel": "D_OWNER_DM", "ts": "8.0", "thread_ts": "8.0"},
        slack, store,
        target_user_ids=[DREW], initiator=ALEX, now=1_000,
    )
    slack.posts.clear()

    # Just under timeout → no expiry.
    n = expire_pending_shares(slack, store, now=1_000 + 9 * 60, timeout_secs=600)
    assert n == 0
    assert store.get_pending_share_decision(
        channel="D_OWNER_DM", thread_ts="8.0",
    ) is not None

    # Past timeout → sweep, post cancel, clear.
    n = expire_pending_shares(slack, store, now=1_000 + 11 * 60, timeout_secs=600)
    assert n == 1
    assert store.get_pending_share_decision(
        channel="D_OWNER_DM", thread_ts="8.0",
    ) is None
    assert any(
        "didn't respond" in p["text"] or "cancelled" in p["text"].lower()
        for p in slack.posts
    )


# ---------------------------------------------------------------------------
# 6. Slack channel-name helper (acceptance criterion: alex-drew-bot form)
# ---------------------------------------------------------------------------


def test_slack_channel_name_format():
    assert slack_channel_name(["Alex", "Drew", "bot"]) == "alex-drew-bot"
    # Spaces + punctuation collapse to single hyphens, no leading/trailing.
    assert slack_channel_name(["Alex F.", "Drew  Example!", "bot"]) == (
        "alex-f-drew-example-bot"
    )
    # Must match Slack's allowed character set.
    import re as _re
    pat = _re.compile(r"^[a-z0-9_-]{1,80}$")
    assert pat.match(slack_channel_name(["Alex", "Drew", "bot"]))
