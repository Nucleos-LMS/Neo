"""D2/S3 — a Slack turn runs in the session daemon, as a Slack turn.

Slack was Neo's second brain: its own context build (40 messages from the
Slack API, each truncated to 1500 chars, every human rendered as "Alex"), its
own runner, its own reaper, no NOTES.md, no pinned model, no warm session. The
unified path already existed — it is what every web turn runs — and it already
knew how to reach Slack. What was missing is that Slack never asked it.

Three things have to be true for "the same question gives the same answer on
every surface" to survive the move:

  1. ``turn_origin`` answers WHICH SURFACE asked — per TURN, not per task (a
     task is reachable from several at once; that is the point of the bus).
  2. A Slack-origin turn gets the SLACK system prompt. The web prompt would
     produce a correct answer formatted for a browser: markdown headings and
     tables rendered as literal asterisks in a Slack thread.
  3. The surface a turn CAME FROM is never held for group approval. The hold
     stops OTHER surfaces' turns leaking into a room; it must not make Neo
     ask permission to answer the people standing in that room.
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from neo.web.tests.conftest import LEGACY_SINGLE_USER_LABEL

REPO = Path(__file__).resolve().parents[3]
for _p in (str(REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import neo.web.session_worker as sw  # noqa: E402
from neo.core.storage import Store  # noqa: E402
from neo.web.routes import tasks as tasks_mod  # noqa: E402

SLACK_TS = "1790000000.000300"


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "state.db")


def _slack_task(store, *, channel="D0ALEXDMXYZ", owner="alex@example.com") -> dict:
    tn, _ = store.get_or_create_task(
        thread_ts=SLACK_TS, session_uuid="u1", conversation_id=channel,
        local_task_id=SLACK_TS, user_message="what's on my calendar?", now=1,
        task_kind="dm_claude", owner_email=owner,
    )
    store.connect_channel(
        SLACK_TS, "slack", {"channel": channel, "thread_ts": SLACK_TS},
        added_by=owner,
    )
    store.append_vulcan_message(
        task_number=tn, author=LEGACY_PRIMARY_AUTHOR, source="slack",
        body="what's on my calendar?", now=2,
    )
    return dict(store.get_task(tn))


# --------------------------------------------------------------------------
# 1. Which surface asked
# --------------------------------------------------------------------------

def test_turn_origin_is_the_newest_humans_surface(store):
    task = _slack_task(store)
    assert tasks_mod.turn_origin(store, task) == "slack"

    # The same task, answered then asked again from the web composer.
    tn = task["task_number"]
    store.append_vulcan_message(task_number=tn, author="echo", source="slack",
                                body="here you go", now=3)
    store.append_vulcan_message(task_number=tn, author="alex@example.com",
                                source="vulcan", body="and tomorrow?", now=4)
    assert tasks_mod.turn_origin(store, task) == "web"


def test_turn_origin_ignores_echos_own_rows(store):
    task = _slack_task(store)
    store.append_vulcan_message(task_number=task["task_number"], author="echo",
                                source="vulcan", body="beat", now=3)
    assert tasks_mod.turn_origin(store, task) == "slack"


def test_turn_origin_fails_open_to_web(store):
    class _Broken:
        def list_vulcan_messages(self, *_a, **_kw):
            raise RuntimeError("db gone")

    assert tasks_mod.turn_origin(_Broken(), {"task_number": 1}) == "web"
    assert tasks_mod.turn_origin(store, {"task_number": 9999}) == "web"


# --------------------------------------------------------------------------
# 2. The Slack turn is built as a Slack turn
# --------------------------------------------------------------------------

@pytest.fixture()
def worker(store, tmp_path, monkeypatch):
    w = sw.SessionWorker(
        store=store, manager=MagicMock(), sock_path=str(tmp_path / "x.sock"),
    )
    monkeypatch.setattr(
        w._es, "_workspace_for", lambda task: tmp_path / "ws", raising=False,
    )
    return w


def test_a_slack_turn_gets_the_slack_system_prompt(worker, store, monkeypatch):
    from neo.core import shared_prompts

    monkeypatch.setattr(shared_prompts, "build_slack_prompt",
                        lambda **kw: f"SLACK-PROMPT include_time={kw.get('include_time')}")
    monkeypatch.setattr(shared_prompts, "build_web_prompt",
                        lambda **kw: "WEB-PROMPT")
    built = worker._build_turn(_slack_task(store), "what's on my calendar?")
    # Built lazily — a warm turn must not pay for a prompt it won't use.
    assert callable(built["system_prompt"])
    # …and WITHOUT the clock: this prompt is written once per session and
    # reused for hours, so a clock inside it would freeze while claiming to
    # be authoritative (the time ships per-turn as time_note).
    assert built["system_prompt"]() == "SLACK-PROMPT include_time=False"


def test_a_web_turn_still_gets_the_web_system_prompt(worker, store, monkeypatch):
    from neo.core import shared_prompts

    monkeypatch.setattr(shared_prompts, "build_slack_prompt",
                        lambda **kw: "SLACK-PROMPT")
    monkeypatch.setattr(shared_prompts, "build_web_prompt",
                        lambda **kw: "WEB-PROMPT")
    tn, _ = store.get_or_create_task(
        thread_ts="web-abc123", session_uuid="u2", conversation_id=None,
        local_task_id=None, user_message="hi", now=1,
        owner_email="alex@example.com",
    )
    store.append_vulcan_message(task_number=tn, author="alex@example.com",
                                source="vulcan", body="hi", now=2)
    built = worker._build_turn(dict(store.get_task(tn)), "hi")
    assert built["system_prompt"]() == "WEB-PROMPT"


# --------------------------------------------------------------------------
# 3. The origin surface is answered, not held
# --------------------------------------------------------------------------

def _group_kinds_for(worker, store, monkeypatch, task) -> set:
    seen: dict = {}
    real = worker._make_deliver

    def _spy(task_, **kw):
        # _build_turn makes TWO deliverers — the turn's, then the stray-turn
        # one (which gets no group kinds by design). Record the first.
        seen.setdefault("group_kinds", set(kw.get("group_kinds") or ()))
        return real(task_, **kw)

    monkeypatch.setattr(worker, "_make_deliver", _spy)
    monkeypatch.setattr(tasks_mod, "open_status", lambda *a, **kw: {})
    worker._build_turn(task, "what's on my calendar?")
    return seen["group_kinds"]


def test_a_slack_group_turn_is_not_held_against_its_own_channel(
    worker, store, monkeypatch,
):
    task = _slack_task(store, channel="C0ONBOARDING")
    assert tasks_mod.group_channel_kinds(store, task) == {"slack"}
    assert _group_kinds_for(worker, store, monkeypatch, task) == set(), (
        "the humans in that channel asked the question — holding the answer "
        "for the owner's approval would mean Neo never answers them"
    )


def test_a_slack_group_turn_hands_its_origin_to_delivery(worker, store, monkeypatch):
    """Not being HELD is not the same as being ANSWERED:
    the test above passed while a #channel @-mention got beats
    and a card and never the reply, because delivery did not know which room
    asked. The turn's deliverer must carry origin="slack" into
    _deliver_neo_reply so the mirror answers that channel."""
    task = _slack_task(store, channel="C0PRODUCT")
    monkeypatch.setattr(tasks_mod, "open_status", lambda *a, **kw: {})
    monkeypatch.setattr(worker, "_screen_for_slack", lambda *a, **kw: None)
    seen: dict = {}

    def _fake_deliver(store_, task_, text, **kw):
        seen.update(kw)
        return True

    monkeypatch.setattr(tasks_mod, "_deliver_neo_reply", _fake_deliver)
    built = worker._build_turn(task, "who can grant GPU access?")
    built["deliver"]("Jordan can.")
    assert seen.get("origin") == "slack", seen
    assert set(seen.get("group_kinds") or ()) == set()


def test_a_web_turn_into_a_slack_group_is_still_held(worker, store, monkeypatch):
    task = _slack_task(store, channel="C0ONBOARDING")
    store.append_vulcan_message(
        task_number=task["task_number"], author="alex@example.com",
        source="vulcan", body="frame it as a win", now=5,
    )
    assert tasks_mod.turn_origin(store, task) == "web"
    assert _group_kinds_for(worker, store, monkeypatch, task) == {"slack"}


def test_hold_respects_the_kinds_filter(store):
    """The filter is what carries the origin decision into the hold itself —
    _hold_group_posts re-scans the channels, so passing it an empty set must
    actually mean 'hold nothing'."""
    task = _slack_task(store, channel="C0ONBOARDING")
    assert tasks_mod._hold_group_posts(store, task, "answer", kinds=set()) == set()
    assert tasks_mod._hold_group_posts(
        store, task, "answer", kinds={"teams"}) == set()
    assert tasks_mod._hold_group_posts(
        store, task, "answer", kinds={"slack"}) == {"slack"}


# --------------------------------------------------------------------------
# 4. Mid-turn beats still reach the Slack thread
# --------------------------------------------------------------------------

def test_owner_beats_post_into_the_slack_thread(worker, store, monkeypatch):
    from neo.domain.app_plugins.slack import transmit as slack_transmit

    posts = MagicMock(return_value={"ok": True, "ts": "1.0"})
    monkeypatch.setattr(slack_transmit, "post_chunked", posts)
    monkeypatch.setattr(
        worker, "_requester_of", lambda task: "alex@example.com",
    )
    sink = worker._slack_beat_sink(_slack_task(store))
    assert sink is not None
    sink("on it — checking the calendar")
    kwargs = posts.call_args.kwargs
    assert kwargs["channel"] == "D0ALEXDMXYZ"
    assert kwargs["thread_ts"] == SLACK_TS
    assert kwargs["armed_by"] == "alex@example.com"


def test_non_owner_beats_are_screened_not_withheld(worker, store, monkeypatch):
    """Everyone sees working status — so every non-owner
    beat is screened on its way out, and what the gate will not release is
    dropped rather than held (the finished reply carries the hold)."""
    from neo.domain.app_plugins.slack import gate as slack_gate, transmit as slack_transmit

    posts = MagicMock(return_value={"ok": True, "ts": "1.0"})
    monkeypatch.setattr(slack_transmit, "post_chunked", posts)
    monkeypatch.setattr(worker, "_requester_of", lambda task: "blair@example.com")
    sink = worker._slack_beat_sink(_slack_task(store))
    assert sink is not None, "a non-owner requester still gets working status"

    monkeypatch.setattr(
        slack_gate, "screen",
        lambda *a, **kw: SimpleNamespace(action="post", reply="[redacted] on it",
                                         verdict="member"),
    )
    sink("on it, Alex's calendar says…")
    assert posts.call_args.kwargs["text"] == "[redacted] on it"

    posts.reset_mock()
    monkeypatch.setattr(
        slack_gate, "screen",
        lambda *a, **kw: SimpleNamespace(action="hold", reply="secret",
                                         verdict="ask_owner"),
    )
    sink("Alex's salary is…")
    posts.assert_not_called()

    posts.reset_mock()
    monkeypatch.setattr(
        slack_gate, "screen",
        lambda *a, **kw: SimpleNamespace(action="block", reply=None,
                                         verdict="block"),
    )
    sink("the API key is…")
    posts.assert_not_called()


def test_owner_beats_are_not_screened(worker, store, monkeypatch):
    """The owner asking about their own data pays no classifier call."""
    from neo.domain.app_plugins.slack import gate as slack_gate, transmit as slack_transmit

    monkeypatch.setattr(slack_transmit, "post_chunked",
                        MagicMock(return_value={"ok": True, "ts": "1.0"}))
    monkeypatch.setattr(worker, "_requester_of", lambda task: "alex@example.com")
    called = {"n": 0}

    def _boom(*a, **kw):
        called["n"] += 1
        raise AssertionError("the owner's beat must not be screened")

    monkeypatch.setattr(slack_gate, "evaluate", _boom, raising=False)
    worker._slack_beat_sink(_slack_task(store))("on it")
    assert called["n"] == 0


def test_no_beat_sink_without_a_slack_address(worker, store, monkeypatch):
    monkeypatch.setattr(worker, "_requester_of", lambda task: "alex@example.com")
    tn, _ = store.get_or_create_task(
        thread_ts="web-def456", session_uuid="u3", conversation_id=None,
        local_task_id=None, user_message="hi", now=1,
        owner_email="alex@example.com",
    )
    assert worker._slack_beat_sink(dict(store.get_task(tn))) is None


def test_on_partial_feeds_the_sink_and_the_store(worker, store, monkeypatch):
    task = _slack_task(store)
    beats: list[str] = []
    on_partial = worker._make_on_partial(
        task, partials=[], delivered_texts=[], beat_sink=beats.append,
    )
    on_partial("checking your calendar now")
    assert beats == ["checking your calendar now"]
    bodies = [m["body"] for m in store.list_vulcan_messages(task["task_number"])]
    assert "checking your calendar now" in bodies


# --------------------------------------------------------------------------
# 5. The point of the whole program: one brain
# --------------------------------------------------------------------------

def test_slack_and_web_turns_build_the_same_context(
    worker, store, monkeypatch, legacy_single_user_primary,
):
    """Same task, same question, same context — whichever surface asked.

    This is the acceptance criterion D2 exists for. Slack used to build its
    own: 40 messages from conversations.replies, each truncated to 1500
    chars, every human rendered as "Alex", summarised under a different cache
    key. Two surfaces, two memories, two answers to the same question. Now
    both read the store through _build_context_prompt, so the only thing a
    surface decides is how the ANSWER is formatted.
    """
    task = _slack_task(store, owner=legacy_single_user_primary)
    tn = task["task_number"]
    store.append_vulcan_message(task_number=tn, author="blair@example.com",
                                source="slack", body="mine too please", now=3)
    store.append_vulcan_message(task_number=tn, author="echo", source="slack",
                                body="You have three meetings.", now=4)
    store.append_vulcan_message(task_number=tn, author=LEGACY_PRIMARY_AUTHOR, source="slack",
                                body="and tomorrow?", now=5)

    monkeypatch.setattr(tasks_mod, "open_status", lambda *a, **kw: {})
    built_slack = worker._build_turn(dict(store.get_task(tn)), "and tomorrow?")

    # The same task, asked from the web composer instead.
    store.append_vulcan_message(task_number=tn, author=legacy_single_user_primary,
                                source="vulcan", body="and tomorrow?", now=6)
    built_web = worker._build_turn(dict(store.get_task(tn)), "and tomorrow?")

    assert built_slack["context_prompt"], "a cold turn must carry context"
    # Byte-identical up to the one row the web turn added — compare the
    # builder's own output for the same inputs instead of the live rows.
    direct = tasks_mod._build_context_prompt(store, tn, "and tomorrow?")
    assert direct in built_web["context_prompt"], (
        "the unified turn must use the SHARED builder, not a private one"
    )
    assert built_web["context_prompt"].startswith(direct)
    assert "TASK WORKING NOTES" in built_web["context_prompt"], (
        "NOTES.md was the thing a Slack turn never got"
    )
    # The blind spot D2 inherited and did NOT fix — the shared builder
    # rendering every human as "Alex" — is fixed.
    # Blair's question reads as Blair's. This store has no user row for her,
    # so she resolves to her email rather than a display name: honest, and the
    # thing that must never happen is her words being stamped with his name.
    assert "blair@example.com: mine too please" in built_slack["context_prompt"]
    assert f"{LEGACY_SINGLE_USER_LABEL}: mine too please" not in built_slack["context_prompt"]
    # The owner's own rows still read as the primary — including the legacy bare author label
    # that predates real emails, which has no user row to resolve either.
    assert f"{LEGACY_SINGLE_USER_LABEL}: what's on my calendar?" in built_slack["context_prompt"]
