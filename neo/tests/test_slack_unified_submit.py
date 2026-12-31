"""D2/S3 — bot.py hands the turn to the session daemon (behind a flag).

The transport's job ends at "who is asking, in which thread, with what text".
Everything after that — context, the brain, cards, delivery — is the same code
the web composer runs. This pins the HANDOVER, in both directions:

  * flag OFF (the default) is today's path, untouched: nothing is submitted
    and ``run_claude`` runs exactly as before. A wedged daemon must cost Slack
    nothing until a box has soaked the new path.
  * flag ON and the daemon accepts ⇒ bot.py does NOT run the brain, keeps
    the reaction pulse cycling until the turn leaves 'pending' (a watcher
    stops it — nothing downstream would), and stamps the thread's topic summary
    (the legacy path does that after its run; the topic router degrades
    silently without it).
  * flag ON and the daemon is unreachable or refuses ⇒ legacy path, unchanged.
    "Accepted" is a real handover; anything else is not.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO = Path(__file__).resolve().parents[2]

from neo.core.storage import Store  # noqa: E402

TS = "1790000000.000400"
CHANNEL = "D0EXAMPLE01"


@pytest.fixture()
def bot(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    import importlib
    return importlib.import_module("neo.channels.slack.bot")


def _run_result(final_text="the answer"):
    return SimpleNamespace(
        final_text=final_text, tool_calls=[], error=None, raw_lines=[],
        session_id="sess-1", was_refreshed=False,
    )


def _wait_for(cond, secs=3.0):
    import time as _t
    end = _t.monotonic() + secs
    while _t.monotonic() < end:
        if cond():
            return
        _t.sleep(0.02)
    raise AssertionError("condition never became true")


@pytest.fixture()
def turn(bot, tmp_path, monkeypatch):
    """One inbound Slack DM, with every network edge of _process stubbed."""
    store = Store(tmp_path / "state.db")
    monkeypatch.setattr(bot, "store", store)
    monkeypatch.setattr(bot, "WORKSPACE_BASE", tmp_path / "ws")
    monkeypatch.setattr(bot, "_extract_text_from_event",
                        lambda e: e.get("text", ""))
    monkeypatch.setattr(bot, "_strip_mentions", lambda t: t)
    monkeypatch.setattr(bot, "_download_slack_image_files", lambda *a, **k: [])
    monkeypatch.setattr(bot, "_resolve_requester_email",
                        lambda uid: "alex@example.com")
    monkeypatch.setattr(bot, "_safe_react", lambda *a, **k: None)
    monkeypatch.setattr(bot, "record_bot_turn", lambda *a, **k: None)
    monkeypatch.setattr(bot, "_connect_slack_channel", lambda *a, **k: True)
    monkeypatch.setattr(bot, "render_tool_section", lambda: "")
    monkeypatch.setattr(bot, "build_slack_prompt", lambda **kw: "SYS")
    monkeypatch.setattr(bot.slack_transmit, "post",
                        MagicMock(return_value={"ok": True, "ts": "1.0"}))

    from neo.channels import share_handler
    monkeypatch.setattr(share_handler, "consume_share_decision_reply",
                        lambda *a, **k: False)

    class _Pulse:
        stopped = False

        def __init__(self, *a, **k):
            pass

        def start(self):
            pass

        def stop(self):
            type(self).stopped = True

    _Pulse.stopped = False
    monkeypatch.setattr(bot, "_StatusPulse", _Pulse)
    monkeypatch.setattr(bot, "PULSE_WATCH_POLL_SEC", 0.02)

    runs: list[dict] = []
    monkeypatch.setattr(
        bot, "run_claude",
        lambda **kw: (runs.append(kw), _run_result())[1],
    )
    # The legacy context build reaches Slack for prior turns.
    monkeypatch.setattr(bot, "_fetch_thread_messages", lambda *a, **k: [])

    from neo.web import neo_session_client
    submits: list[tuple] = []

    event = {
        "type": "message", "channel": CHANNEL, "channel_type": "im",
        "user": "UEXAMPLE01", "text": "what's on my calendar?",
        "ts": TS, "thread_ts": TS,
    }
    return SimpleNamespace(
        bot=bot, store=store, event=event, client=MagicMock(),
        runs=runs, submits=submits, client_mod=neo_session_client,
        pulse=_Pulse,
    )


def _wire_daemon(turn, monkeypatch, *, available=True, accepted=True):
    monkeypatch.setattr(turn.client_mod, "available", lambda: available)
    monkeypatch.setattr(
        turn.client_mod, "submit",
        lambda tn, body: (turn.submits.append((tn, body)), accepted)[1],
    )


def test_flag_off_is_todays_path(turn, monkeypatch):
    monkeypatch.delenv(turn.bot.SLACK_UNIFIED_ENV, raising=False)
    _wire_daemon(turn, monkeypatch)
    turn.bot._process(turn.event, turn.client)
    assert turn.submits == [], "the daemon must not be asked while the flag is off"
    assert len(turn.runs) == 1, "the legacy brain must still run"


def test_flag_on_hands_the_turn_over(turn, monkeypatch):
    monkeypatch.setenv(turn.bot.SLACK_UNIFIED_ENV, "1")
    _wire_daemon(turn, monkeypatch)
    turn.bot._process(turn.event, turn.client)

    assert len(turn.submits) == 1
    tn, body = turn.submits[0]
    assert body == "what's on my calendar?", (
        "the daemon gets the CLEAN message — it builds context from the "
        "store, so handing it the assembled legacy prompt would double it"
    )
    assert turn.runs == [], "bot.py must not also run the brain"
    # The pulse keeps cycling while the daemon works (the web app's cycling
    # status emoji, on Slack) and stops once delivery flips the task.
    assert not turn.pulse.stopped, "the pulse must keep cycling while the turn runs"
    turn.store.update_task(tn, status="done", now=1)
    _wait_for(lambda: turn.pulse.stopped)
    # The turn is a real task, mirrored inbound, with its topic stamped.
    task = turn.store.get_task(tn)
    assert task is not None
    bodies = [m["body"] for m in turn.store.list_vulcan_messages(tn)]
    assert "what's on my calendar?" in bodies
    assert (turn.store.get_last_topic_summary(TS) or "").startswith(
        "what's on my calendar?")


@pytest.mark.parametrize("available,accepted", [(False, True), (True, False)])
def test_daemon_unavailable_or_refusing_falls_back(
    turn, monkeypatch, available, accepted,
):
    monkeypatch.setenv(turn.bot.SLACK_UNIFIED_ENV, "1")
    _wire_daemon(turn, monkeypatch, available=available, accepted=accepted)
    turn.bot._process(turn.event, turn.client)
    assert len(turn.runs) == 1, "a daemon that did not take the turn must not lose it"


def test_a_crashing_client_falls_back(turn, monkeypatch):
    monkeypatch.setenv(turn.bot.SLACK_UNIFIED_ENV, "1")

    def _boom():
        raise RuntimeError("socket gone")

    monkeypatch.setattr(turn.client_mod, "available", _boom)
    turn.bot._process(turn.event, turn.client)
    assert len(turn.runs) == 1


@pytest.mark.parametrize("value,on", [
    ("1", True), ("true", True), ("ON", True), ("yes", True),
    ("0", False), ("", False), ("off", False),
])
def test_flag_parsing(bot, monkeypatch, value, on):
    monkeypatch.setenv(bot.SLACK_UNIFIED_ENV, value)
    assert bot._slack_unified_enabled() is on


# --------------------------------------------------------------------------
# "yes, send it" — the card comes back with its button; no turn (D2/S5)
# --------------------------------------------------------------------------

def test_a_typed_approval_skips_the_turn_entirely(turn, monkeypatch):
    posts: list = []
    monkeypatch.setattr(
        turn.bot, "_post_internal",
        lambda path, payload, **kw: (
            posts.append((path, payload)),
            {"ok": False, "needs_button": True, "draft_id": "AAMk-1", "text": "Draft",
             "blocks": [{"type": "actions", "elements": []}]},
        )[1],
    )
    _wire_daemon(turn, monkeypatch)
    turn.event["text"] = "yes, send it"
    turn.bot._process(turn.event, turn.client)

    assert posts and posts[0][0] == "/internal/slack/freetext-approval"
    assert turn.runs == [] and turn.submits == [], (
        "the card was shown — running the brain would re-answer a message "
        "that has been dealt with"
    )
    assert turn.pulse.stopped
    # …and the task must not be left showing "working" forever: the run start
    # flipped it to pending and nothing else is going to flip it back.
    tn = posts[0][1]["task_number"]
    assert turn.store.get_task(tn)["status"] == "done"
    # The person sees the draft's button, is told why, and the thread keeps their words.
    shown = turn.bot.slack_transmit.post.call_args.kwargs
    assert "Nothing has been sent yet" in shown["text"]
    assert [b["type"] for b in shown["blocks"]] == ["section", "actions"]
    assert any("yes, send it" in (m["body"] or "") for m in turn.store.list_vulcan_messages(tn, since_id=0))


def test_an_older_service_that_says_it_sent_is_not_believed(turn, monkeypatch):
    monkeypatch.setattr(turn.bot, "_post_internal",
                        lambda path, payload, **kw: {"ok": True, "approval_resolved": "AAMk-1"})
    _wire_daemon(turn, monkeypatch)
    turn.event["text"] = "yes, send it"
    turn.bot._process(turn.event, turn.client)
    assert len(turn.runs) == 1


def test_an_ordinary_message_never_asks(turn, monkeypatch):
    """The local looks_approvalish filter keeps the round trip off the hot
    path: an ordinary question must not pay for an HTTP call."""
    posts: list = []
    monkeypatch.setattr(
        turn.bot, "_post_internal",
        lambda path, payload, **kw: (posts.append(path), {"ok": False})[1],
    )
    _wire_daemon(turn, monkeypatch)
    turn.bot._process(turn.event, turn.client)
    assert posts == []
    assert len(turn.submits) == 0 and len(turn.runs) == 1


def test_a_refused_approval_falls_through_to_the_turn(turn, monkeypatch):
    monkeypatch.setattr(turn.bot, "_post_internal",
                        lambda path, payload, **kw: {"ok": False,
                                                     "reason": "no_match"})
    _wire_daemon(turn, monkeypatch)
    turn.event["text"] = "yes, send it"
    turn.bot._process(turn.event, turn.client)
    assert len(turn.submits) == 0 and len(turn.runs) == 1


# --------------------------------------------------------------------------
# slack_unified_enabled — the switch moves to the DATA layer.
# Tri-state: unset follows ECHO_SLACK_UNIFIED; an explicit True/False wins
# over env either way; a broken settings read falls back to env, never wider.
# --------------------------------------------------------------------------

from neo.core import org_config  # noqa: E402


@pytest.fixture()
def org_db(tmp_path, monkeypatch):
    p = tmp_path / "org.db"
    p.touch()
    monkeypatch.delenv("ECHO_SLACK_UNIFIED", raising=False)
    org_config.configure(p)
    org_config.ensure_table(p)
    yield p
    org_config.configure(None)


def test_org_key_registered_admin_only_tristate():
    typ, default, _desc, admin_only = org_config.REGISTRY["slack_unified_enabled"]
    assert typ is bool and default is None and admin_only is True


def test_org_true_turns_on_without_env(bot, org_db):
    org_config.set("slack_unified_enabled", True, by="admin@example.com", db=org_db)
    org_config._clear_cache()
    assert bot._slack_unified_enabled() is True


def test_org_false_overrides_env(bot, org_db, monkeypatch):
    monkeypatch.setenv(bot.SLACK_UNIFIED_ENV, "1")
    org_config.set("slack_unified_enabled", False, by="admin@example.com", db=org_db)
    org_config._clear_cache()
    assert bot._slack_unified_enabled() is False


def test_org_null_returns_to_env(bot, org_db, monkeypatch):
    org_config.set("slack_unified_enabled", True, by="admin@example.com", db=org_db)
    org_config.set("slack_unified_enabled", None, by="admin@example.com", db=org_db)
    org_config._clear_cache()
    assert bot._slack_unified_enabled() is False
    monkeypatch.setenv(bot.SLACK_UNIFIED_ENV, "yes")
    assert bot._slack_unified_enabled() is True


def test_org_settings_read_failure_falls_back_to_env(bot, org_db, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db gone")
    monkeypatch.setattr(org_config, "get", boom)
    assert bot._slack_unified_enabled() is False
    monkeypatch.setenv(bot.SLACK_UNIFIED_ENV, "1")
    assert bot._slack_unified_enabled() is True


def test_org_true_hands_a_real_turn_over(turn, org_db, monkeypatch):
    """The whole _process path, driven by the DATA-layer switch alone."""
    monkeypatch.delenv(turn.bot.SLACK_UNIFIED_ENV, raising=False)
    org_config.set("slack_unified_enabled", True, by="admin@example.com", db=org_db)
    org_config._clear_cache()
    _wire_daemon(turn, monkeypatch)
    turn.bot._process(turn.event, turn.client)
    assert len(turn.submits) == 1
    assert turn.runs == [], "bot.py must not also run the brain"


# --------------------------------------------------------------------------
# The status pulse outlives the handover (Avery: "it lost the
# status icon cycle in slack like we have in the web")
# --------------------------------------------------------------------------

class _RecPulse:
    def __init__(self):
        self.stopped = False

    def stop(self):
        self.stopped = True


def test_pulse_watcher_waits_for_the_turn_to_leave_pending(bot, monkeypatch):
    state = {"status": "pending"}

    class _S:
        def get_task(self, n):
            return dict(state)

    monkeypatch.setattr(bot, "store", _S())
    monkeypatch.setattr(bot, "PULSE_WATCH_POLL_SEC", 0.02)
    p = _RecPulse()
    t = bot._stop_pulse_when_turn_ends(p, 7)
    import time as _t
    _t.sleep(0.15)
    assert not p.stopped, "a turn still pending keeps the pulse alive"
    state["status"] = "done"
    t.join(2)
    assert p.stopped


def test_pulse_watcher_has_a_hard_cap(bot, monkeypatch):
    class _S:
        def get_task(self, n):
            return {"status": "pending"}

    monkeypatch.setattr(bot, "store", _S())
    monkeypatch.setattr(bot, "PULSE_WATCH_POLL_SEC", 0.01)
    monkeypatch.setattr(bot, "PULSE_WATCH_MAX_SEC", 0.1)
    p = _RecPulse()
    bot._stop_pulse_when_turn_ends(p, 1).join(2)
    assert p.stopped, "a lost turn must never cycle forever"


def test_pulse_watcher_treats_a_store_error_as_still_running(bot, monkeypatch):
    calls = {"n": 0}

    class _S:
        def get_task(self, n):
            calls["n"] += 1
            if calls["n"] < 4:
                raise RuntimeError("database is locked")
            return {"status": "done"}

    monkeypatch.setattr(bot, "store", _S())
    monkeypatch.setattr(bot, "PULSE_WATCH_POLL_SEC", 0.01)
    p = _RecPulse()
    bot._stop_pulse_when_turn_ends(p, 1).join(2)
    assert p.stopped and calls["n"] >= 4
