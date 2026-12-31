"""Slack intake hosted inside the session worker (neo-sessions).

Goal: retire ``neo-slack.service``. The TURN side is already unified — when
``slack_unified_enabled`` is on, ``neo/channels/slack/bot.py`` hands each Slack turn to
the session daemon (``_submit_to_session_daemon``) and everything downstream
is the same path the web composer runs. What still forces a separate process
is the INTAKE: the Socket Mode websocket and the Bolt handlers live in
``bot.py`` under ``neo-slack.service``. This module runs that same intake inside
the session worker, gated by ``ECHO_SLACK_IN_SESSIONS`` (default OFF, so a
box without the flag is byte-for-byte unchanged).

It reuses ``neo.channels.slack.bot`` wholesale: importing the module builds the fully
wired Bolt ``App`` (every ``@app.event`` / ``@app.action`` / ``@app.shortcut``
handler is registered by a module-level decorator), so the hosted intake and
``neo-slack.service`` are the SAME handlers, not a port. What it deliberately does
NOT bring over from ``bot.main()``:

  - the legacy-worker reaper and deferred re-reaper (session turns have their
    own restart recovery; the reaper belongs to the legacy spawn path),
  - the dm / app-mention / reaction pollers (rate-limited to death in this
    workspace — socket mode is the only working intake),
  - the approval poller (stays with ``neo-slack.service`` until the prod cutover
    decides where it lives),
  - the ``os._exit(1)`` watchdogs. Killing the process is correct for a
    dedicated unit with ``Restart=always``; here it would take every live web
    and email turn down with it. The half-open-websocket failure mode is
    handled by an IN-PROCESS reconnect instead: close the Socket Mode handler
    and open a fresh connection.

Rollout: flip ``ECHO_SLACK_IN_SESSIONS=1`` on STAGING first (staging has its
own Slack app + tokens and no ``neo-slack.service``), verify end to end, then on
prod stop ``neo-slack.service`` in the same change that sets the flag — two
connected Socket Mode clients on one app each receive a share of events, so
running both is a degraded state, survivable only because of the event-claim
ledger.
"""
from __future__ import annotations

import logging
import os
from neo.core.config import env_get
import threading
import time
from typing import Any, Callable, Optional

log = logging.getLogger("neo.slack_host")

FLAG_ENV = "NEO_SLACK_IN_SESSIONS"

# Passive-watchdog shape carried over from bot.py's _start_socket_watchdog
# (same thresholds), but the consequence is a reconnect, not os._exit.
CHECK_INTERVAL_SEC = 300
MAX_SILENCE_SEC = 14400


def enabled() -> bool:
    """Read per call so the flag can be flipped without editing code."""
    return (env_get(FLAG_ENV) or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _tokens_ok() -> bool:
    """Both Slack tokens present with the right shapes. Never logs values."""
    # Any ONE configured Slack app (either slot, vault or env) is enough;
    # EchoBot is not required.
    from neo.channels.slack import apps as _apps
    if _apps.usable():
        return True
    log.warning("slack-host: no Slack app with both a bot (xoxb-) and an "
                "app-level (xapp-) token - not starting")
    return False


def _import_bot() -> Any:
    """Import neo.channels.slack.bot (builds the wired Bolt App at import time)."""
    from neo.channels.slack import bot  # noqa: PLC0415 — deliberate lazy heavy import
    return bot


def _default_handler_factory(app: Any, app_token: str) -> Any:
    from slack_bolt.adapter.socket_mode import SocketModeHandler  # noqa: PLC0415
    return SocketModeHandler(app, app_token)


_started_lock = threading.Lock()
_started = False


def start_in_thread(
    *,
    import_bot: Optional[Callable[[], Any]] = None,
    handler_factory: Optional[Callable[[Any, str], Any]] = None,
) -> bool:
    """Start the hosted Slack intake. True ⇒ the supervisor thread is up.

    False on ANY doubt — flag off, tokens absent, import failed, already
    started — and it never raises: a Slack problem must not stop the session
    worker from serving web and email turns.
    """
    global _started
    if not enabled():
        return False
    if not _tokens_ok():
        return False
    with _started_lock:
        if _started:
            log.info("slack-host: already running — not starting a second intake")
            return False
        try:
            bot_mod = (import_bot or _import_bot)()
        except Exception:  # noqa: BLE001 — Slack must not break sessions
            log.exception("slack-host: neo.channels.slack.bot import failed — not starting")
            return False
        factory = handler_factory or _default_handler_factory
        t = threading.Thread(
            target=_supervise,
            args=(bot_mod, factory),
            daemon=True,
            name="slack-host",
        )
        t.start()
        _started = True
    log.info("slack-host: socket-mode intake started inside session worker")
    # The @neo app rides along: same handlers, its own in-process
    # supervisor (never os._exit). No neo tokens ⇒ nothing starts.
    start_extra = getattr(bot_mod, "start_extra_apps", None)
    if callable(start_extra):
        try:
            start_extra()
        except Exception:  # noqa: BLE001 — Slack must not break sessions
            log.exception("slack-host: neo intake failed to start — echo only")
    return True


def _ws_dead(bot_mod: Any, *, now: float) -> bool:
    """The May-5 half-open-websocket pattern: no events for MAX_SILENCE_SEC
    while auth.test still succeeds (so it is the WS, not the token or a Slack
    outage). Mirrors bot._start_socket_watchdog's logic exactly — silence
    with FAILING auth means Slack-side trouble, where reconnect-thrash only
    makes it worse, so that case holds steady."""
    last = float(getattr(bot_mod, "_LAST_EVENT_TIME", 0.0) or 0.0)
    if now - last < MAX_SILENCE_SEC:
        return False
    try:
        resp = bot_mod.app.client.auth_test()
        auth_ok = bool(resp.get("ok"))
    except Exception as e:  # noqa: BLE001
        log.warning("slack-host: auth.test errored during silence: %s", e)
        auth_ok = False
    return auth_ok


def _supervise(
    bot_mod: Any,
    handler_factory: Callable[[Any, str], Any],
    *,
    check_interval: float = CHECK_INTERVAL_SEC,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
    max_cycles: Optional[int] = None,
) -> None:
    """Own the Socket Mode connection forever: connect, watch, reconnect.

    ``max_cycles`` exists for tests only — production runs unbounded.
    """
    cycles = 0
    while max_cycles is None or cycles < max_cycles:
        cycles += 1
        handler = None
        try:
            # Fresh silence floor per connection so a reconnect doesn't
            # immediately re-trip on a stale timestamp.
            bot_mod._stamp_event_received()
            handler = handler_factory(
                bot_mod.app, (getattr(bot_mod, "_primary_app_token", None) or (lambda: os.environ["SLACK_APP_TOKEN"]))()
            )
            handler.connect()
            log.info("slack-host: socket-mode connected (cycle %d)", cycles)
            while True:
                sleep(check_interval)
                if _ws_dead(bot_mod, now=now()):
                    log.error(
                        "slack-host: socket silent %ds with auth ok — "
                        "half-open WS, reconnecting in-process",
                        MAX_SILENCE_SEC,
                    )
                    break
                if max_cycles is not None:
                    break  # tests: one check per cycle
        except Exception:  # noqa: BLE001 — the intake must outlive any error
            log.exception("slack-host: connection cycle failed — will reconnect")
        finally:
            if handler is not None:
                try:
                    handler.close()
                except Exception:  # noqa: BLE001
                    pass
        sleep(5)


__all__ = ["FLAG_ENV", "enabled", "start_in_thread"]
