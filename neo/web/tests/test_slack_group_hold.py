"""A Slack CHANNEL is an audience, so Neo asks before posting into it (D2/S3).

The group-post hold was Teams-only. That was safe only because Slack turns
never went through this pipeline — ``bot.py`` answered its own threads, so
``mirror_to_channels`` never had a Slack channel to fan out to in practice.
D2 makes Slack a connected channel like any other, and the moment it is, every
OTHER surface's turn becomes an auto-post into the room: private
steering typed on web would be posted into the room word for word. The Teams
hold in tasks.py guards against the same thing.

So the rule is now per-AUDIENCE, not per-vendor:
  1. ``group_channel_kinds`` reports a Slack ``C…``/``G…`` channel as a group;
     a ``D…`` DM (the person's private 1:1 with Neo) is not.
  2. ``mirror_to_channels`` never auto-posts to a Slack group, and
     ``open_status`` puts no "working…" placeholder there either.
  3. ``_hold_group_posts`` parks the reply as a ``surface='slack'`` approval
     plus an approval card in the web thread.
  4. ``poll_slack_group_approvals`` posts an APPROVED row through the one
     Slack door, armed by the human who resolved it; a DENIED row posts
     nothing; a failed post is left to retry.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[3]
for _p in (str(REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core.storage import Store  # noqa: E402
from neo.web.routes import tasks as tasks_mod  # noqa: E402

CHANNEL_TS = "1790000000.000200"


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "state.db")


def _task(store, *, channel: str, thread_ts: str = CHANNEL_TS) -> dict:
    tn, _ = store.get_or_create_task(
        thread_ts=thread_ts, session_uuid="u1", conversation_id=channel,
        local_task_id=thread_ts, user_message="what's the Q1 number?",
        now=1, task_kind="dm_claude", owner_email="alex@example.com",
    )
    store.connect_channel(
        thread_ts, "slack", {"channel": channel, "thread_ts": thread_ts},
        added_by="alex@example.com",
    )
    return dict(store.get_task(tn))


# --------------------------------------------------------------------------
# 1. Which Slack conversations are audiences
# --------------------------------------------------------------------------

@pytest.mark.parametrize("channel,is_group", [
    ("C0ONBOARDING", True),    # public channel
    ("G0PRIVATE", True),       # private channel / legacy mpim
    ("D0ALEXDMXYZ", False),    # the person's 1:1 DM with Neo
    ("X0WEIRD", True),         # unknown prefix fails CLOSED to "group"
])
def test_slack_group_detection(channel, is_group):
    assert tasks_mod._slack_is_group({"channel": channel}) is is_group


def test_a_missing_channel_is_not_a_group():
    assert tasks_mod._slack_is_group({}) is False


def test_group_channel_kinds_includes_a_slack_channel(store):
    task = _task(store, channel="C0ONBOARDING")
    assert tasks_mod.group_channel_kinds(store, task) == {"slack"}


def test_group_channel_kinds_excludes_a_slack_dm(store):
    task = _task(store, channel="D0ALEXDMXYZ")
    assert tasks_mod.group_channel_kinds(store, task) == set()


# --------------------------------------------------------------------------
# 2. Nothing auto-posts into a group
# --------------------------------------------------------------------------

def test_mirror_never_auto_posts_to_a_slack_group(store, monkeypatch):
    api = MagicMock()
    _fake_slack_api(monkeypatch, api)
    task = _task(store, channel="C0ONBOARDING")
    tasks_mod.mirror_to_channels(store, task, "the private steering", origin="web")
    api.post_message.assert_not_called()
    api.update_message.assert_not_called()


def _fake_slack_api(monkeypatch, api) -> None:
    """``from neo.channels.slack import slack_api`` returns the PACKAGE
    ATTRIBUTE when an earlier test already imported the real module, ignoring
    sys.modules — so patch both, or this test depends on which tests ran
    before it (it failed on CI once a new test file shifted the order).
    """
    monkeypatch.setitem(sys.modules, "neo.channels.slack.slack_api", api)
    pkg = sys.modules.get("neo.channels.slack")
    if pkg is not None:
        monkeypatch.setattr(pkg, "slack_api", api, raising=False)


def test_mirror_still_posts_to_a_slack_dm(store, monkeypatch):
    api = MagicMock()
    api.post_message = MagicMock(return_value={"ok": True, "ts": "2.0"})
    _fake_slack_api(monkeypatch, api)
    task = _task(store, channel="D0ALEXDMXYZ")
    tasks_mod.mirror_to_channels(store, task, "here you go", origin="web")
    api.post_message.assert_called_once()


def test_open_status_skips_held_group(store, monkeypatch):
    api = MagicMock()
    _fake_slack_api(monkeypatch, api)
    task = _task(store, channel="C0ONBOARDING")
    refs = tasks_mod.open_status(store, task, skip_kinds={"slack"})
    assert refs == {}
    api.post_message.assert_not_called()


# --------------------------------------------------------------------------
# 3. The hold itself
# --------------------------------------------------------------------------

def test_hold_parks_the_reply_and_cards_it(store):
    task = _task(store, channel="C0ONBOARDING")
    held = tasks_mod._hold_group_posts(store, task, "the answer")
    assert held == {"slack"}

    import json as _json
    tn = task["task_number"]
    msgs = [m for m in store.list_vulcan_messages(tn)
            if m.get("kind") == "action_confirm"]
    assert len(msgs) == 1
    assert "Post this to the Slack channel?" in msgs[0]["body"]
    assert "the answer" in msgs[0]["body"]
    rid = msgs[0]["action_id"]
    row = store.get_pending_approval(rid)
    assert row["surface"] == "slack"
    assert row["held_reply"] == "the answer"
    assert _json.loads(row["post_ctx_json"]) == {
        "channel": "C0ONBOARDING", "thread_ts": CHANNEL_TS,
    }


def test_hold_leaves_a_dm_alone(store):
    task = _task(store, channel="D0ALEXDMXYZ")
    assert tasks_mod._hold_group_posts(store, task, "the answer") == set()


# --------------------------------------------------------------------------
# 4. The poller releases it — armed by the human who approved
# --------------------------------------------------------------------------

def _held_request_id(store, task) -> str:
    tasks_mod._hold_group_posts(store, task, "the answer")
    msgs = [m for m in store.list_vulcan_messages(task["task_number"])
            if m.get("kind") == "action_confirm"]
    return msgs[0]["action_id"]


def test_approved_row_posts_through_the_one_door(store, monkeypatch):
    task = _task(store, channel="C0ONBOARDING")
    rid = _held_request_id(store, task)
    store.resolve_pending_approval(rid, "approved", "alex@example.com", 2)

    from neo.domain.app_plugins.slack import transmit as slack_transmit
    posts = MagicMock(return_value={"ok": True, "ts": "3.0"})
    monkeypatch.setattr(slack_transmit, "post", posts)

    app = SimpleNamespace(state=SimpleNamespace(store=store))
    assert tasks_mod.poll_slack_group_approvals(app) == 1

    kwargs = posts.call_args.kwargs
    assert kwargs["channel"] == "C0ONBOARDING"
    assert kwargs["thread_ts"] == CHANNEL_TS
    assert kwargs["text"] == "the answer"
    assert kwargs["armed_by"] == "alex@example.com"
    # Single-use: a second pass posts nothing.
    assert tasks_mod.poll_slack_group_approvals(app) == 0


def test_denied_row_posts_nothing(store, monkeypatch):
    task = _task(store, channel="C0ONBOARDING")
    rid = _held_request_id(store, task)
    store.resolve_pending_approval(rid, "denied", "alex@example.com", 2)

    from neo.domain.app_plugins.slack import transmit as slack_transmit
    posts = MagicMock()
    monkeypatch.setattr(slack_transmit, "post", posts)

    app = SimpleNamespace(state=SimpleNamespace(store=store))
    assert tasks_mod.poll_slack_group_approvals(app) == 0
    posts.assert_not_called()
    assert store.get_pending_approval(rid)["status"] == "posted"


def test_a_failed_post_is_retried_not_dropped(store, monkeypatch):
    task = _task(store, channel="C0ONBOARDING")
    rid = _held_request_id(store, task)
    store.resolve_pending_approval(rid, "approved", "alex@example.com", 2)

    from neo.domain.app_plugins.slack import transmit as slack_transmit
    monkeypatch.setattr(
        slack_transmit, "post",
        MagicMock(side_effect=RuntimeError("slack 500")),
    )
    app = SimpleNamespace(state=SimpleNamespace(store=store))
    assert tasks_mod.poll_slack_group_approvals(app) == 0
    assert store.get_pending_approval(rid)["status"] == "approved"

    posts = MagicMock(return_value={"ok": True, "ts": "3.0"})
    monkeypatch.setattr(slack_transmit, "post", posts)
    assert tasks_mod.poll_slack_group_approvals(app) == 1
    posts.assert_called_once()


def test_teams_hold_still_works_unchanged(store, monkeypatch):
    """The Teams branch is the thing this generalized — it must not move."""
    thread = "vulcan-teams-abc"
    tn, _ = store.get_or_create_task(
        thread_ts=thread, session_uuid="u2", conversation_id="conv",
        local_task_id=thread, user_message="x", now=1,
        owner_email="alex@example.com",
    )
    store.connect_channel(thread, "teams", {
        "conversation_id": "19:abc@thread.tacv2",
        "service_url": "https://smba.test/",
        "reply_to_id": "act-1",
    }, added_by="alex@example.com")
    task = dict(store.get_task(tn))
    monkeypatch.setattr(tasks_mod, "_teams_is_group", lambda addr: True)

    assert tasks_mod._hold_group_posts(store, task, "the answer") == {"teams"}
    msgs = [m for m in store.list_vulcan_messages(tn)
            if m.get("kind") == "action_confirm"]
    assert "Post this to the Teams group?" in msgs[0]["body"]
    assert store.get_pending_approval(msgs[0]["action_id"])["surface"] == "teams"


# --------------------------------------------------------------------------
# 5. The room that ASKED gets the answer
# --------------------------------------------------------------------------
# Avery @-mentioned Neo in a #product thread. The session worker exempted Slack
# from the group HOLD (the origin is never held), but mirror_to_channels had
# its own unconditional group skip, so the reply was dropped: the channel got
# the narration beats and a card, never the answer, and the "On it"
# placeholder — edited only inside the mirror — stayed forever.

def test_mirror_answers_the_slack_channel_the_turn_came_from(store, monkeypatch):
    api = MagicMock()
    api.update_message = MagicMock(return_value=True)
    _fake_slack_api(monkeypatch, api)
    task = _task(store, channel="C0PRODUCT")
    tasks_mod.mirror_to_channels(
        store, task, "the answer", origin="web",
        status_refs={"slack": {"channel": "C0PRODUCT", "ts": "9.9"}},
        answer_kinds={"slack"},
    )
    # The "On it" placeholder becomes the answer, in place.
    api.update_message.assert_called_once_with("C0PRODUCT", "9.9", "the answer")
    api.post_message.assert_not_called()


def test_deliver_with_slack_origin_posts_the_reply_into_the_channel(store, monkeypatch):
    api = MagicMock()
    api.post_message = MagicMock(return_value={"ok": True, "ts": "3.0"})
    _fake_slack_api(monkeypatch, api)
    monkeypatch.setattr(tasks_mod, "post_cards_to_slack", lambda *a, **k: None)
    task = _task(store, channel="C0PRODUCT")
    tasks_mod._deliver_neo_reply(
        store, task, "Jordan can grant GPU access.",
        group_kinds=set(), origin="slack",
    )
    posted = [c.kwargs.get("text") for c in api.post_message.call_args_list]
    assert any("Jordan can grant" in (t or "") for t in posted), posted


def test_deliver_from_another_surface_still_never_auto_posts_to_the_channel(store, monkeypatch):
    api = MagicMock()
    _fake_slack_api(monkeypatch, api)
    monkeypatch.setattr(tasks_mod, "post_cards_to_slack", lambda *a, **k: None)
    task = _task(store, channel="C0PRODUCT")
    tasks_mod._deliver_neo_reply(
        store, task, "private web steering", group_kinds={"slack"}, origin="web",
    )
    api.post_message.assert_not_called()
    api.update_message.assert_not_called()
