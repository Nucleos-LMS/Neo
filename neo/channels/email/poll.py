#!/usr/bin/env python3
"""Poller for the Neo email channel (the assistant's shared mailbox, org setting ``assistant_mailbox``).

One-shot, systemd-timer driven (like the other neo-email units):
  1. App-only Graph client lists recent inbox messages for that mailbox.
  2. Each unseen message id is claimed in state.db's processed_events ledger
     (atomic INSERT OR IGNORE — survives restarts, dedups across runs).
  3. Claimed messages go through email_channel.process_message: judge ->
     (maybe) brain -> sensitivity -> reply.

Fails GRACEFULLY before admin consent: list_inbox() will 403 (GraphAppError)
until the Mail.Read APPLICATION permission is admin-consented on the app
registration; we log and exit 0 so the timer doesn't spam failures.

NOT enabled — the operator reviews + enables the timer.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from neo.core import paths  # noqa: E402

# See triage.py: never read the instance env file under pytest.
if "pytest" not in sys.modules:
    paths.load_env()

from neo.domain.email_app import AppOnlyGraphClient, GraphAppCredentialError, GraphAppError  # noqa: E402
from neo.channels.email_channel import process_message  # noqa: E402
from neo.core.storage import Store  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s email-poll | %(message)s",
)
log = logging.getLogger("email_poll")

DB_PATH = Path(paths.state_db_path())
POLL_TOP = int(os.environ.get("EMAIL_POLL_TOP", "25"))
# Bound the poll window so a backlog doesn't get re-scanned forever; dedup
# ledger is the real guard, this just keeps the Graph query cheap.
POLL_WINDOW_MIN = int(os.environ.get("EMAIL_POLL_WINDOW_MIN", "1440"))
LEDGER_CHANNEL = "email-channel"  # namespace for processed_events claims


def main() -> int:
    try:
        graph = AppOnlyGraphClient()
    except GraphAppCredentialError as e:
        log.error("email-poll: missing app credentials: %s", e)
        return 0  # nothing to do; don't crash the timer

    store = Store.system(DB_PATH, reason="inbound email poller")

    since = (
        datetime.now(timezone.utc) - timedelta(minutes=POLL_WINDOW_MIN)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        messages = graph.list_inbox(top=POLL_TOP, since_iso=since)
    except GraphAppCredentialError as e:
        # client id/secret/tenant not configured yet — nothing to do.
        log.error("email-poll: app credentials missing: %s", e)
        return 0
    except GraphAppError as e:
        # Expected 403 until Mail.Read is admin-consented. Log + exit clean.
        log.warning("email-poll: list_inbox failed (expected before admin "
                    "consent on Mail.Read): %s", e)
        return 0
    except Exception:
        log.exception("email-poll: list_inbox crashed")
        return 1

    log.info("email-poll: %d message(s) in window", len(messages))
    now = int(time.time())
    for msg in messages:
        mid = msg.get("id")
        if not mid:
            continue
        # Dedup: claim the message id. Non-None means already processed.
        prior = store.claim_event(
            channel_id=LEDGER_CHANNEL, event_ts=mid,
            ingest_path="email_poll", now=now,
        )
        if prior is not None:
            continue
        try:
            # The list projection lacks the full body — fetch it.
            full = graph.get_message(mid)
            result = process_message(full, graph=graph, store=store)
            log.info("email-poll: msg=%s -> %s (%s)",
                     mid, result.action, result.reason)
            if result.action == "error":
                # Release the claim so a transient failure can retry next run.
                store.release_event(channel_id=LEDGER_CHANNEL, event_ts=mid)
        except Exception:
            log.exception("email-poll: message %s crashed", mid)
            store.release_event(channel_id=LEDGER_CHANNEL, event_ts=mid)

    return 0


if __name__ == "__main__":
    sys.exit(main())
