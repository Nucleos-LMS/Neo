#!/usr/bin/env python3
"""Dead-man watchdog for the echo@ email channel.

The outbound half of the email channel can go silently dead (send executor not
installed, approvals aging forever, duplicate drafts piling up) with nothing
alerting anyone. This watchdog makes the channel fail LOUDLY: it posts a Slack DM
alert the moment the queue shows any of the silent-death signatures.

Checks (each alerts at most once per state via a marker file):
  1. STUCK APPROVED — a row approved > 15 min ago but never sent means the
     neo-email-send executor is down or erroring.
  2. AGED PENDING — a confirmation nobody has acted on in > 24h (requester or
     owner never saw it, or the surface is broken).
  3. DUP EXPLOSION — > 3 pending rows for one inbound message means the dedup
     ledger is being wiped again (the bot.py reaper regression).

Loop-driven via neo-email-watchdog.service (same pattern as neo-email-send:
sudoers only allows installing echo-*.service files, not .timer units).
"""
from __future__ import annotations

import logging
import os
from neo.core.config import setting
import sys
import time
from pathlib import Path

from neo.core import paths  # noqa: E402

# See triage.py: never read the instance env file under pytest.
if "pytest" not in sys.modules:
    paths.load_env()

from neo.core.storage import Store  # noqa: E402

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s email-watchdog | %(message)s")
log = logging.getLogger("email_watchdog")

DB_PATH = Path(paths.state_db_path())
STATE_PATH = Path(os.environ.get("EMAIL_WATCHDOG_STATE",
                                 paths.data() / "state.email_watchdog"))
STUCK_APPROVED_SECS = 15 * 60
AGED_PENDING_SECS = 24 * 3600
DUP_THRESHOLD = 3


def _slack():
    from neo.channels.slack import apps as _slack_apps  # noqa: WPS433
    token = _slack_apps.working_bot_token(who="email watchdog alerts")
    if not token:
        log.warning("email-watchdog: no working Slack app token; alerts go to the log only")
        return None
    try:
        from slack_sdk import WebClient
        return WebClient(token=token)
    except Exception:
        return None


def _alert(slack, text: str) -> None:
    channel = os.environ.get("NEO_DM_CHANNEL") or setting("OWNER_USER_ID")
    log.warning("ALERT: %s", text)
    if slack is None or not channel:
        return
    try:
        slack.chat_postMessage(channel=channel, text=f":rotating_light: {text}")
    except Exception:
        log.exception("alert post failed")


def _fingerprint(store) -> tuple[str, list[str]]:
    """Return (state fingerprint, list of alert lines) for the current queue."""
    now = int(time.time())
    alerts: list[str] = []
    with store._conn() as c:
        stuck = c.execute(
            "SELECT COUNT(*) FROM pending_email_sends WHERE status='approved' "
            "AND resolved_at IS NOT NULL AND resolved_at < ?",
            (now - STUCK_APPROVED_SECS,),
        ).fetchone()[0]
        aged = c.execute(
            "SELECT COUNT(*) FROM pending_email_sends WHERE status='pending' "
            "AND created_at < ?",
            (now - AGED_PENDING_SECS,),
        ).fetchone()[0]
        dup = c.execute(
            "SELECT COALESCE(MAX(n),0) FROM (SELECT COUNT(*) n FROM "
            "pending_email_sends WHERE status='pending' GROUP BY reply_message_id)",
        ).fetchone()[0]
    if stuck:
        alerts.append(
            f"Email watchdog: {stuck} APPROVED reply(ies) unsent for >15 min — "
            "the neo-email-send executor looks dead "
            "(`systemctl status neo-email-send`).")
    if aged:
        alerts.append(
            f"Email watchdog: {aged} email confirmation(s) pending >24h — "
            "someone's request to echo@ is sitting unanswered.")
    if dup > DUP_THRESHOLD:
        alerts.append(
            f"Email watchdog: {dup} duplicate drafts for one inbound email — "
            "the dedup ledger is being wiped again (reaper regression).")
    return f"stuck={bool(stuck)} aged={bool(aged)} dup={dup > DUP_THRESHOLD}", alerts


def main() -> int:
    store = Store.system(DB_PATH, reason="email watchdog sweep")
    fp, alerts = _fingerprint(store)
    prev = STATE_PATH.read_text().strip() if STATE_PATH.exists() else ""
    if alerts and fp != prev:
        slack = _slack()
        for a in alerts:
            _alert(slack, a)
    if not alerts and prev and "True" in prev:
        log.info("recovered: queue healthy again")
    STATE_PATH.write_text(fp)
    log.info("check done: %s (%d alert(s))", fp, len(alerts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
