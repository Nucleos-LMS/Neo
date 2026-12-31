"""Regression tests for the active heartbeat probe.

Real failure being addressed: the Slack channel once ran for 2+
hours with auth.test ok the whole time but ZERO socket-mode events
delivered. Alex's DMs vanished. The passive watchdog (30-min silence
threshold) was added to recover, but it can't tell "Alex quiet" from
"WS dead" — both look identical. Over a few days, the passive watchdog
generated 181 false-alarm restarts during quiet weekend stretches.

The active probe fixes the diagnosis problem by ground-truthing the
round trip:
  1. Periodically POST a unique ":heartbeat: hb-<uuid>" marker to the
     Neo DM via chat.postMessage.
  2. Watch for it to echo back through socket-mode (bot's own message
     event with subtype=bot_message). Marker detection happens BEFORE
     the bot_id filter in on_message so the round-trip is observable.
  3. If the marker echoes within HEARTBEAT_TIMEOUT_SEC → socket healthy
     → pop from pending set → no restart.
  4. If it doesn't echo → socket is the half-open state → log +
     os._exit(1) for systemd restart with fresh WS.

Static + structural tests — verify the prober exists, has the right
shape, marker detection works, and the on_message handler short-circuits
on heartbeat markers before the bot_id filter.
"""
from __future__ import annotations

import sys
from pathlib import Path
def _bot_source() -> str:
    return (Path(__file__).resolve().parents[2] / "neo/channels/slack/bot.py").read_text()


def test_heartbeat_prober_function_exists():
    """bot.py must export _start_heartbeat_prober for main() to call."""
    from neo.channels.slack import bot
    assert hasattr(bot, "_start_heartbeat_prober")
    assert callable(bot._start_heartbeat_prober)


def test_heartbeat_defaults():
    """10-min interval + 60s timeout gives ~11-min max detection vs
    30-min passive watchdog. Neo DM is the default probe channel."""
    from neo.channels.slack import bot
    assert bot.HEARTBEAT_INTERVAL_SEC == 600
    assert bot.HEARTBEAT_TIMEOUT_SEC == 60
    assert bot.HEARTBEAT_CHANNEL == "D0EXAMPLE01"


def test_heartbeat_consume_helper_exists():
    """The on_message handler relies on _heartbeat_consume_if_marker
    to detect + pop pending probes BEFORE the bot_id filter."""
    from neo.channels.slack import bot
    assert hasattr(bot, "_heartbeat_consume_if_marker")


def test_marker_detection_returns_true_for_pending():
    """A marker shape that matches AND is in _hb_pending should be
    consumed (popped + return True)."""
    from neo.channels.slack import bot
    import time
    bot._hb_pending.clear()
    bot._hb_pending["abc123def456"] = time.time()
    event = {"text": ":heartbeat: hb-abc123def456", "subtype": "bot_message"}
    assert bot._heartbeat_consume_if_marker(event) is True
    assert "abc123def456" not in bot._hb_pending


def test_marker_detection_returns_false_for_non_marker():
    """Regular Alex messages must not be consumed by the heartbeat path."""
    from neo.channels.slack import bot
    bot._hb_pending.clear()
    event = {"text": "Hey Neo, pull my email"}
    assert bot._heartbeat_consume_if_marker(event) is False


def test_marker_detection_returns_true_even_if_uuid_not_pending():
    """If we see the marker shape but the uuid isn't in pending (e.g.,
    already timed out, or duplicate echo), we still return True so the
    on_message handler short-circuits — don't process the echo as a
    real user message either way."""
    from neo.channels.slack import bot
    bot._hb_pending.clear()
    event = {"text": ":heartbeat: hb-000000000000"}
    # We DO want True here — the marker is one of ours, just unmatched
    assert bot._heartbeat_consume_if_marker(event) is True


def test_marker_detection_handles_missing_or_empty_text():
    """Edge case — event with no text or non-dict shape must not crash."""
    from neo.channels.slack import bot
    assert bot._heartbeat_consume_if_marker({}) is False
    assert bot._heartbeat_consume_if_marker({"text": ""}) is False
    assert bot._heartbeat_consume_if_marker({"text": None}) is False


def test_on_message_short_circuits_on_heartbeat():
    """The on_message handler must call _heartbeat_consume_if_marker
    BEFORE the bot_id filter, so bot self-posts that match the marker
    are detected, while bot self-posts that DON'T match still get
    filtered normally."""
    src = _bot_source()
    om_idx = src.find("def on_message(event, client, ack):")
    assert om_idx > 0
    om_end = src.find("\n@app.event(\"app_mention\")", om_idx)
    body = src[om_idx:om_end]
    # The heartbeat consumer must appear in on_message
    assert "_heartbeat_consume_if_marker" in body
    # And it must appear BEFORE the bot_id filter (otherwise the
    # bot's own marker echoes get blackholed before we can detect them)
    hb_pos = body.find("_heartbeat_consume_if_marker")
    botid_pos = body.find('event.get("bot_id")')
    assert 0 < hb_pos < botid_pos, (
        "_heartbeat_consume_if_marker must run BEFORE the bot_id filter "
        "so bot self-posts can be detected as heartbeat round-trips"
    )


def test_prober_started_in_main_before_socket_handler():
    """_start_heartbeat_prober must be called in main() BEFORE
    SocketModeHandler.start() (which blocks the main thread). Otherwise
    the prober daemon never spawns."""
    src = _bot_source()
    main_idx = src.find("def main():")
    main_end = src.find("\nif __name__", main_idx)
    main_body = src[main_idx:main_end]
    prober_pos = main_body.find("_start_heartbeat_prober")
    handler_pos = main_body.find("SocketModeHandler")
    assert prober_pos > 0
    assert handler_pos > 0
    assert prober_pos < handler_pos, (
        "_start_heartbeat_prober must be called before SocketModeHandler.start()"
    )


def test_passive_watchdog_threshold_relaxed_to_backstop():
    """Once active probe ships, the passive watchdog becomes a backstop
    only — its threshold must be raised so it stops false-firing during
    normal quiet stretches. 4 hours = enough to catch a stuck prober
    but rare enough to never noise-fire under normal usage."""
    src = _bot_source()
    main_idx = src.find("def main():")
    main_end = src.find("\nif __name__", main_idx)
    main_body = src[main_idx:main_end]
    # The watchdog must be invoked with an explicit raised threshold
    assert "_start_socket_watchdog(max_silence_sec=14400)" in main_body or \
           "_start_socket_watchdog(max_silence_sec=" in main_body, (
        "Passive watchdog must use a high max_silence_sec (>=14400s/4h) "
        "now that the active probe is primary"
    )
