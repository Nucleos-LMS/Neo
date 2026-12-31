"""The always-free mid-turn responder on SLACK (t3710 item 3).

A Slack message landing while the thread's session turn is still streaming
gets a quick, honest answer (neo.web.mid_turn_responder, the same logic as
the web composer) on its own thread; the submit to the session daemon is
unchanged, so the running turn still receives the message. Pinned here:

* idle / unknown / disabled → no responder;
* streaming → a reply via the Slack door AND the web thread, no status change;
* "stop" → nothing posted (the daemon's interrupt owns the halt);
* never raises;
* wiring: _process starts it on the unified path BEFORE the submit.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

HERE = Path(__file__).resolve().parent


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    monkeypatch.setenv("ALLOWED_SLACK_USER_IDS", "UEXAMPLE01")
    import importlib
    return importlib.import_module("neo.channels.slack.bot")


class _Store:
    def __init__(self):
        self.appended = []
        self.updates = []

    def get_turn_inflight(self, tn):
        return {"started_at": 0, "prompt": "run the suite"}

    def list_vulcan_messages(self, tn, since_id=0):
        return [{"kind": "progress", "body": "Working — running tests"}]

    def append_vulcan_message(self, **kw):
        self.appended.append(kw)

    def update_task(self, *a, **kw):  # must never be called
        self.updates.append((a, kw))


@pytest.fixture
def wired(bot, monkeypatch):
    from neo.web import neo_session_client as esc
    from neo.web import mid_turn_responder as mtr
    monkeypatch.delenv("NEO_MID_TURN_RESPONDER", raising=False)
    monkeypatch.delenv("ECHO_MID_TURN_RESPONDER", raising=False)
    state = {"status": "streaming", "avail": True}
    monkeypatch.setattr(esc, "available", lambda: state["avail"])
    monkeypatch.setattr(esc, "status", lambda tn: state["status"])
    monkeypatch.setattr(mtr, "compose",
                        lambda store, task, body, st, **k:
                        ("Still on the tests; it has your message.", False, "model"))
    mtr._last_reply_at.clear()
    store = _Store()
    monkeypatch.setattr(bot, "store", store)
    reply = MagicMock()
    return bot, state, store, reply


def _go(bot, reply, body="how's it going?"):
    return bot._maybe_slack_mid_turn_respond(4040, body, reply=reply,
                                             thread_ts="1700011000.011100",
                                             sync=True)


def test_streaming_turn_gets_a_reply_on_slack_and_web(wired):
    bot, _, store, reply = wired
    assert _go(bot, reply) is True
    reply.assert_called_once()
    assert reply.call_args.kwargs["text"] == "Still on the tests; it has your message."
    assert reply.call_args.kwargs["thread_ts"] == "1700011000.011100"
    assert store.appended and store.appended[0]["author"] == "echo"
    assert store.appended[0]["task_number"] == 4040
    assert store.updates == []          # never changes the task's status


@pytest.mark.parametrize("status", ["idle", None, "done"])
def test_no_running_turn_means_no_responder(wired, status):
    bot, state, store, reply = wired
    state["status"] = status
    assert _go(bot, reply) is False
    reply.assert_not_called()
    assert store.appended == []


def test_daemon_unavailable_means_no_responder(wired):
    bot, state, _, reply = wired
    state["avail"] = False
    assert _go(bot, reply) is False
    reply.assert_not_called()


def test_disabled_means_no_responder(wired, monkeypatch):
    bot, _, _, reply = wired
    monkeypatch.setenv("NEO_MID_TURN_RESPONDER", "0")
    assert _go(bot, reply) is False
    reply.assert_not_called()


def test_hard_stop_posts_nothing(wired):
    """The message still goes to the daemon, whose interrupt halts the turn;
    the responder must not claim a stop it cannot perform."""
    bot, _, store, reply = wired
    assert _go(bot, reply, body="stop") is True
    reply.assert_not_called()
    assert store.appended == []


def test_never_raises(wired, monkeypatch):
    bot, _, _, reply = wired
    from neo.web import neo_session_client as esc
    def boom(tn):
        raise RuntimeError("socket gone")

    monkeypatch.setattr(esc, "status", boom)
    assert _go(bot, reply) is False


def test_process_starts_it_before_the_submit_on_the_unified_path(bot):
    import inspect
    src = inspect.getsource(bot._process)
    call = src.index("_maybe_slack_mid_turn_respond(")
    submit = src.index("_submit_to_session_daemon(")
    assert call < submit
    # gated on the unified path, not on the legacy one
    gate = src.rindex("if _unified:", 0, call)
    assert src[gate:call].count("\n") <= 5
