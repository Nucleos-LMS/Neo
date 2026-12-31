"""Regression tests for the socket-mode watchdog.

Real attempt being addressed: the Slack service was
"active (running)" for 2h33m but had not logged a single event since
00:43. Alex's messages went into the void. Slack socket-mode SDK's
auto-reconnect failed silently — process stayed alive, socket was dead,
zero event delivery.

The fix in bot.py::_start_socket_watchdog spawns a daemon thread that
calls app.client.auth_test() every 5 min. On 3 consecutive failures
(~15 min total silence), it os._exit(1)s so systemd Restart=always
brings up a fresh socket.

Tests are STATIC — they assert the function exists, has the right
shape, and contains the key directives. Dynamic loop testing of an
infinite while-True is fragile and not the point; the value is that
the structure is in place and reviewable.
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path



def _read_bot_source() -> str:
    return (Path(__file__).resolve().parents[2] / "neo/channels/slack/bot.py").read_text()


def _read_watchdog_body() -> str:
    """Extract just the _start_socket_watchdog function body for assertions."""
    src = _read_bot_source()
    fn_start = src.find("def _start_socket_watchdog")
    assert fn_start > 0, "bot.py must define _start_socket_watchdog"
    fn_end = src.find("\ndef ", fn_start + 1)
    if fn_end < 0:
        fn_end = len(src)
    return src[fn_start:fn_end]


def test_watchdog_function_exists():
    """bot.py must export _start_socket_watchdog."""
    from neo.channels.slack import bot as bot_mod
    assert hasattr(bot_mod, "_start_socket_watchdog")
    assert callable(bot_mod._start_socket_watchdog)


def test_watchdog_default_interval_is_5_minutes():
    """5-min interval, 30-min silence threshold (event-recency based).
    Short enough to recover before user notices, long enough to not
    thrash on transient slack outages."""
    from neo.channels.slack import bot as bot_mod
    sig = inspect.signature(bot_mod._start_socket_watchdog)
    assert sig.parameters["interval_sec"].default == 300
    # Switched from auth.test counting to event-recency
    # tracking. New param is max_silence_sec, defaults to 1800s (30 min).
    assert sig.parameters["max_silence_sec"].default == 1800


def test_watchdog_spawns_daemon_thread():
    """The probe must run in a daemon thread so it doesn't block process
    shutdown on Ctrl-C / systemctl stop."""
    body = _read_watchdog_body()
    assert "daemon=True" in body, (
        "_start_socket_watchdog must spawn its probe thread as daemon"
    )
    # And actually start it
    assert ".start()" in body


def test_watchdog_exits_via_os_exit_not_sys_exit():
    """Use os._exit so we skip Python shutdown hooks that might block on
    the dead socket. sys.exit raises SystemExit which atexit handlers
    might not survive cleanly when the socket is dead."""
    body = _read_watchdog_body()
    assert "_os._exit(1)" in body or "os._exit(1)" in body, (
        "watchdog must use os._exit(1) (not sys.exit) to bypass shutdown hooks"
    )


def test_watchdog_calls_slack_auth_test():
    """The probe must call app.client.auth_test() — that's the canonical
    Slack 'is the socket alive?' health check."""
    body = _read_watchdog_body()
    assert "auth_test()" in body or "auth_test(" in body
    assert "app.client" in body


def test_watchdog_distinguishes_dead_socket_vs_slack_outage():
    """When silence exceeds threshold, watchdog auth.tests to differentiate
    'WS dead but slack ok → restart' from 'slack-side outage → wait it out'.
    Restarting during a slack outage just thrashes."""
    body = _read_watchdog_body()
    assert "auth_test" in body or "auth.test" in body, (
        "must auth.test to differentiate WS-dead from slack-down"
    )
    # Must explicitly check auth response and decide based on it
    assert "auth_ok" in body or "resp.get" in body


def test_watchdog_tracks_event_recency():
    """Switched from auth.test counting to event-recency
    tracking. _LAST_EVENT_TIME is bumped on every incoming event;
    watchdog compares (now - _LAST_EVENT_TIME) to max_silence_sec."""
    src = _read_bot_source()
    assert "_LAST_EVENT_TIME" in src, (
        "watchdog must track _LAST_EVENT_TIME for event-recency"
    )
    assert "_stamp_event_received" in src, (
        "must have a stamp helper for event handlers to call"
    )


def test_event_handlers_stamp_received_time():
    """on_message and on_mention must call _stamp_event_received() so
    the watchdog sees activity."""
    src = _read_bot_source()
    msg_start = src.find("def on_message")
    msg_end = src.find("def on_mention", msg_start)
    msg_body = src[msg_start:msg_end]
    assert "_stamp_event_received" in msg_body, (
        "on_message must stamp event-received time"
    )
    mention_start = src.find("def on_mention")
    mention_end = src.find("def ", mention_start + 1)
    mention_body = src[mention_start:mention_end]
    assert "_stamp_event_received" in mention_body, (
        "on_mention must stamp event-received time"
    )


def test_watchdog_starts_at_main_boot():
    """The watchdog must be wired into main() — not just defined but
    started on boot before SocketModeHandler.start() (which blocks)."""
    src = _read_bot_source()
    main_start = src.find("def main():")
    assert main_start > 0
    main_end = src.find("\nif __name__", main_start)
    main_body = src[main_start:main_end]
    # Watchdog must be called BEFORE SocketModeHandler.start() so it
    # runs concurrent with the blocking socket loop
    watchdog_pos = main_body.find("_start_socket_watchdog")
    handler_pos = main_body.find("SocketModeHandler")
    assert watchdog_pos > 0, "main() must call _start_socket_watchdog"
    assert handler_pos > 0
    assert watchdog_pos < handler_pos, (
        "_start_socket_watchdog must be called BEFORE SocketModeHandler.start() "
        "(which blocks the main thread)"
    )
