"""neo.channels.slack_host: the Slack intake hosted inside the session worker.

Pins the gates (flag off / tokens absent / import failure ⇒ never starts,
never raises), the single-start latch, and the supervisor's reconnect-not-
os._exit handling of the half-open-websocket pattern.
"""
import sys
import threading
import time
import types
from pathlib import Path

import pytest


from neo.channels import slack_host  # noqa: E402


class FakeClient:
    def __init__(self, auth_ok=True, auth_raises=False):
        self.auth_ok = auth_ok
        self.auth_raises = auth_raises
        self.calls = 0

    def auth_test(self):
        self.calls += 1
        if self.auth_raises:
            raise RuntimeError("boom")
        return {"ok": self.auth_ok}


class FakeApp:
    def __init__(self, **kw):
        self.client = FakeClient(**kw)


def _fake_bot(**client_kw):
    mod = types.SimpleNamespace()
    mod.app = FakeApp(**client_kw)
    mod._LAST_EVENT_TIME = 0.0

    def _stamp():
        mod._LAST_EVENT_TIME = time.time()

    mod._stamp_event_received = _stamp
    return mod


class FakeHandler:
    def __init__(self, app, token):
        self.app = app
        self.token = token
        self.connected = False
        self.closed = False

    def connect(self):
        self.connected = True

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _reset_latch(monkeypatch):
    monkeypatch.setattr(slack_host, "_started", False)


def _good_tokens(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")


# --- gates --------------------------------------------------------------------

def test_flag_off_means_no_start_and_no_import(monkeypatch):
    monkeypatch.delenv(slack_host.FLAG_ENV, raising=False)
    _good_tokens(monkeypatch)
    imported = []

    def _record():
        # Raising here would be swallowed by the containment except, so the
        # assertion is on the record, not the raise.
        imported.append(1)
        return _fake_bot()

    assert slack_host.start_in_thread(import_bot=_record) is False
    assert imported == [], "bot must not be imported when the flag is off"


def test_missing_bot_token_means_no_start(monkeypatch):
    monkeypatch.setenv(slack_host.FLAG_ENV, "1")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    assert slack_host.start_in_thread(import_bot=lambda: _fake_bot()) is False


def test_wrong_shape_app_token_means_no_start(monkeypatch):
    monkeypatch.setenv(slack_host.FLAG_ENV, "1")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xoxb-not-an-app-token")
    assert slack_host.start_in_thread(import_bot=lambda: _fake_bot()) is False


def test_import_failure_is_contained(monkeypatch):
    """A broken neo.channels.slack.bot must not raise out of start_in_thread — the
    session worker's web/email service continues regardless."""
    monkeypatch.setenv(slack_host.FLAG_ENV, "1")
    _good_tokens(monkeypatch)

    def _broken():
        raise ImportError("no slack_bolt here")

    assert slack_host.start_in_thread(import_bot=_broken) is False
    assert slack_host._started is False


# --- start + latch --------------------------------------------------------------

def test_starts_supervisor_thread_once(monkeypatch):
    monkeypatch.setenv(slack_host.FLAG_ENV, "1")
    _good_tokens(monkeypatch)
    bot = _fake_bot()
    made = []
    done = threading.Event()

    def factory(app, token):
        h = FakeHandler(app, token)
        made.append(h)
        done.set()
        return h

    # Bound supervisor so the daemon thread finishes quickly.
    orig = slack_host._supervise

    def bounded(bot_mod, f, **kw):
        kw.setdefault("max_cycles", 1)
        kw.setdefault("sleep", lambda s: None)
        orig(bot_mod, f, **kw)

    monkeypatch.setattr(slack_host, "_supervise", bounded)

    assert slack_host.start_in_thread(
        import_bot=lambda: bot, handler_factory=factory
    ) is True
    assert done.wait(5)
    assert made[0].token == "xapp-test"
    assert made[0].connected is True
    # Second start is refused while the first is running.
    assert slack_host.start_in_thread(
        import_bot=lambda: bot, handler_factory=factory
    ) is False


# --- half-open-WS handling -------------------------------------------------------

def test_ws_dead_requires_silence_and_healthy_auth():
    bot = _fake_bot(auth_ok=True)
    bot._LAST_EVENT_TIME = 1000.0
    dead_time = 1000.0 + slack_host.MAX_SILENCE_SEC + 1
    assert slack_host._ws_dead(bot, now=dead_time) is True
    # Recent event: alive, and auth is not even consulted.
    bot2 = _fake_bot(auth_ok=True)
    bot2._LAST_EVENT_TIME = 1000.0
    assert slack_host._ws_dead(bot2, now=1000.0 + 10) is False
    assert bot2.app.client.calls == 0
    # Silence with failing auth = Slack-side trouble: hold, don't thrash.
    bot3 = _fake_bot(auth_ok=False)
    bot3._LAST_EVENT_TIME = 1000.0
    assert slack_host._ws_dead(bot3, now=dead_time) is False
    bot4 = _fake_bot(auth_raises=True)
    bot4._LAST_EVENT_TIME = 1000.0
    assert slack_host._ws_dead(bot4, now=dead_time) is False


def test_supervisor_reconnects_instead_of_exiting(monkeypatch):
    """Dead WS ⇒ close the handler and open a fresh one, in-process."""
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    bot = _fake_bot(auth_ok=True)
    made = []

    def factory(app, token):
        h = FakeHandler(app, token)
        made.append(h)
        return h

    # Force the dead-WS branch: every check sees silence past the threshold.
    monkeypatch.setattr(
        slack_host, "_ws_dead", lambda bot_mod, now: True
    )
    slack_host._supervise(
        bot, factory, sleep=lambda s: None, max_cycles=2,
    )
    assert len(made) == 2
    assert all(h.connected for h in made)
    assert all(h.closed for h in made)


def test_supervisor_survives_connect_errors(monkeypatch):
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    bot = _fake_bot()
    attempts = []

    def factory(app, token):
        attempts.append(1)
        raise RuntimeError("connect refused")

    # Must not raise; must retry each cycle.
    slack_host._supervise(
        bot, factory, sleep=lambda s: None, max_cycles=3,
    )
    assert len(attempts) == 3
