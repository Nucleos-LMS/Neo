"""D2/S5 — a share request is approved by a TAP, by the OWNER, once.

The share veto was an emoji on a DM, polled by the turn's worker thread for
up to 60 seconds. Three properties were missing and are pinned here:

  1. AUTHORITY. Whoever could react in that DM was the approver. Now the row
     names the owner and the handler checks it: a teammate who can see the
     card cannot approve a share of someone else's thread.
  2. A RECORD. The decision lived in one thread's memory; a restart lost it.
     Now it is a ``pending_approvals`` row, resolved exactly once — a second
     tap on the same card does nothing.
  3. CONTINUITY. On approve the flow resumes where it stopped (the numbered
     prompt + the parked decision); on deny the source thread is told.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[2]

from neo.core.storage import Store  # noqa: E402

ALEX = "UEXAMPLE01"
DREW = "UHARPER001"
MEMBER_E = "UMEMBERE45"
CTX = {"initiator": DREW, "target_user_ids": [MEMBER_E],
       "source_channel": "C_TEAM", "source_thread": "6.0"}


@pytest.fixture()
def bot(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    monkeypatch.setenv("NEO_SLACK_PRIMARY_USER_ID", ALEX)
    import importlib
    return importlib.import_module("neo.channels.slack.bot")


@pytest.fixture()
def wired(bot, tmp_path, monkeypatch):
    store = Store(tmp_path / "state.db")
    monkeypatch.setattr(bot, "store", store)
    monkeypatch.setattr(bot, "_is_allowed", lambda uid, *a, **k: uid in (ALEX, DREW))
    monkeypatch.setattr(bot, "_resolve_requester_email",
                        lambda uid: {ALEX: "alex@example.com",
                                     DREW: "drew@example.com"}.get(uid))
    replies: list[dict] = []
    monkeypatch.setattr(
        bot.slack_transmit, "post",
        lambda **kw: (replies.append(kw), {"ok": True, "ts": "1.0"})[1],
    )
    updates: list[dict] = []
    monkeypatch.setattr(
        bot.slack_api, "update_message",
        lambda ch, ts, text, blocks=None: (
            updates.append({"text": text, "blocks": blocks}) or True),
    )
    resumed: list[dict] = []
    from neo.channels import share_handler
    monkeypatch.setattr(share_handler, "continue_share_after_approval",
                        lambda client, store_, ctx, **kw: resumed.append(ctx))

    rid = "req-abc"
    store.create_pending_approval(
        request_id=rid, channel_id="C_TEAM", thread_ts="6.0",
        requester_id=DREW, owner_id=ALEX,
        request_text="share thread", held_reply="", now=int(time.time()),
        surface="slack_share", post_ctx_json=json.dumps(CTX),
    )
    return type("W", (), {"store": store, "rid": rid, "replies": replies,
                          "updates": updates, "resumed": resumed})


def _payload(rid, user):
    return {
        "user": {"id": user},
        "channel": {"id": "D_OWNER"},
        "message": {"ts": "50.0", "text": "Share request",
                    "blocks": [{"type": "actions", "elements": []}]},
        "actions": [{"action_id": "echo_share_approve", "value": rid}],
    }


def test_the_owner_approving_resumes_the_share(bot, wired):
    bot._resolve_share_approval(_payload(wired.rid, ALEX), MagicMock(),
                                approve=True)
    assert wired.resumed == [CTX]
    row = wired.store.get_pending_approval(wired.rid)
    assert row["status"] == "posted" and row["resolved_by"] == "alex@example.com"
    assert "Approved by alex@example.com" in json.dumps(wired.updates)
    assert not any(b.get("type") == "actions"
                   for b in wired.updates[0]["blocks"])


def test_denying_tells_the_source_thread_and_shares_nothing(bot, wired):
    bot._resolve_share_approval(_payload(wired.rid, ALEX), MagicMock(),
                                approve=False)
    assert wired.resumed == []
    assert wired.store.get_pending_approval(wired.rid)["status"] == "posted"
    assert any(r.get("channel") == "C_TEAM" and "Not sharing" in r.get("text", "")
               for r in wired.replies)


def test_a_non_owner_cannot_approve(bot, wired):
    bot._resolve_share_approval(_payload(wired.rid, DREW), MagicMock(),
                                approve=True)
    assert wired.resumed == [], "the requester must not approve their own share"
    assert wired.store.get_pending_approval(wired.rid)["status"] == "pending"
    assert any("Only the thread owner" in r.get("text", "")
               for r in wired.replies)


def test_a_second_tap_does_nothing(bot, wired):
    bot._resolve_share_approval(_payload(wired.rid, ALEX), MagicMock(),
                                approve=True)
    bot._resolve_share_approval(_payload(wired.rid, ALEX), MagicMock(),
                                approve=True)
    assert len(wired.resumed) == 1, "single-use: the row is the record"


def test_an_unknown_or_foreign_request_is_ignored(bot, wired):
    bot._resolve_share_approval(_payload("nope", ALEX), MagicMock(),
                                approve=True)
    assert wired.resumed == []

    # A row of a different surface is not a share request.
    wired.store.create_pending_approval(
        request_id="gate-1", channel_id="C", thread_ts="1.0",
        requester_id=DREW, owner_id=ALEX, request_text="", held_reply="x",
        now=int(time.time()), surface="slack_gate",
    )
    bot._resolve_share_approval(_payload("gate-1", ALEX), MagicMock(),
                                approve=True)
    assert wired.resumed == []
    assert wired.store.get_pending_approval("gate-1")["status"] == "pending"


def test_an_incomplete_interaction_is_dropped(bot, wired):
    bot._resolve_share_approval({"actions": [{"value": wired.rid}]},
                                MagicMock(), approve=True)
    assert wired.resumed == [] and wired.replies == []


# --------------------------------------------------------------------------
# The two properties S5 is really about
# --------------------------------------------------------------------------

def test_no_slack_path_blocks_a_worker_thread_on_a_human():
    """The share flow must not wait. It used to sleep up to 60 seconds inside
    the turn, polling reactions.get — so a teammate's share request pinned a
    worker thread for a minute and then denied by default."""
    import ast

    src = (REPO / "neo" / "channels" / "share_handler.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    sleeps = [
        n.lineno for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and (getattr(n.func, "attr", "") == "sleep"
             or getattr(n.func, "id", "") == "sleep")
    ]
    assert not sleeps, f"share_handler sleeps at lines {sleeps}"
    assert "poll_for_decision" not in src, (
        "the emoji poll is gone: approval is a row plus a tap"
    )
    assert "VETO_TIMEOUT_SECS" not in src


def test_the_emoji_control_surface_survives():
    """🗑 delete and 🔍 full-review have no web or card equivalent, Alex uses
    them, and he asked for them to stay. Keeping them means
    keeping the reaction poller that serves them — this is the guard against
    a later cleanup taking the utility controls out with the approvals."""
    src = (REPO / "neo/channels/slack/bot.py").read_text(encoding="utf-8")
    for marker in ("on_reaction_added", "on_reaction_removed",
                   "_start_reaction_poller", "FULL_REVIEW_ARMED"):
        assert marker in src, f"{marker} must survive D2 — Alex uses it"


def test_a_press_on_the_choice_goes_through_with_what_slack_stamped(bot, wired, monkeypatch):
    from neo.channels import share_handler
    seen: list[dict] = []
    monkeypatch.setattr(share_handler, "answer_share_press",
                        lambda client, store, **kw: (seen.append(kw), answer)[1])
    tap = {"user": {"id": DREW}, "channel": {"id": "C_TEAM"},
           "message": {"ts": "50.0", "thread_ts": "6.0", "text": "q", "blocks": []},
           "actions": [{"action_id": "neo_share_pick_1", "value": "forward",
                        "text": {"type": "plain_text", "text": "1. Forward it there"}}]}
    answer = ""
    bot._answer_share_pick(tap, MagicMock())
    assert seen == [dict(channel="C_TEAM", prompt_ts="50.0", user_id=DREW,
                         decision="forward", edited=False)]
    assert len(wired.updates) == 1 and not wired.replies
    answer = "Only the person who asked can choose here."
    tap["message"]["edited"] = {"user": DREW}
    bot._answer_share_pick(tap, MagicMock())
    assert seen[1]["edited"] is True
    assert len(wired.updates) == 1 and len(wired.replies) == 1   # refused: buttons stay
