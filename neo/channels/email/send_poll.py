#!/usr/bin/env python3
"""Resolver poller for outbound email-send approvals.

Avery's rule: Neo must NEVER auto-send an email. Every outbound email reply is
parked in ``pending_email_sends`` and posted to Avery's Slack DM with
Approve/Deny magic-links (handled by ``email_channel._request_send_approval``).
This poller closes the loop:

  1. Find rows the owner resolved via magic-link (status approved|denied,
     not yet sent/discarded) -> ``Store.list_resolved_unsent_email_sends``.
  2. approved -> send the reply in-thread via the app-only Graph client
     (``AppOnlyGraphClient.reply_all_to_message`` to the parked To/Cc; falls back to
     send_mail if there's no reply_message_id), then mark sent + post
     "sent" under the Slack approval thread.
  3. denied  -> mark discarded + post a one-line "won't send" note under the
     Slack approval thread.
  4. Periodically expire stale 'pending' rows whose magic-links timed out.

One-shot, systemd-timer driven (mirrors email_poll.py). Fails GRACEFULLY: a
Graph 403 (before Mail.Send admin consent) leaves the row 'approved' so a
later run retries once consent lands; we log + exit 0.

NOT enabled — the operator reviews + enables the timer.
"""
from __future__ import annotations

import logging
import os
import sys
import time
from pathlib import Path

from neo.core import paths  # noqa: E402

# See triage.py: never read the instance env file under pytest.
if "pytest" not in sys.modules:
    paths.load_env()

from neo.domain.email_app import AppOnlyGraphClient, GraphAppCredentialError, GraphAppError  # noqa: E402
from neo.core.storage import Store  # noqa: E402
from neo.core.env_guard import assert_can_send  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s email-send-poll | %(message)s",
)
log = logging.getLogger("email_send_poll")

DB_PATH = Path(paths.state_db_path())


def _to_html(text: str) -> str:
    import html as _html
    return _html.escape(text or "").replace("\n", "<br>")


def _recipients(rec) -> tuple[list[str], list[str]]:
    """The parked To/Cc, minus the assistant's own addresses (no-CC-Neo)."""
    try:
        from neo.domain.email_addressing import echo_addresses
        echo = {a.lower() for a in echo_addresses()}
    except Exception:  # noqa: BLE001
        echo = set()
    to = [a for a in (rec.get("to") or []) if a and a.lower() not in echo]
    cc = [a for a in (rec.get("cc") or [])
          if a and a.lower() not in echo and a.lower() not in {t.lower() for t in to}]
    return to, cc


def _slack_client():
    from neo.channels.slack import apps as _slack_apps  # noqa: WPS433
    token = _slack_apps.working_bot_token(who="email-send-poll outcomes")
    if not token:
        log.warning("email-send-poll: no working Slack app token; outcomes not posted")
        return None
    try:
        from slack_sdk import WebClient
        return WebClient(token=token)
    except Exception:
        log.exception("email-send-poll: slack_sdk unavailable")
        return None


def _post(slack, rec, text):
    if slack is None:
        return
    try:
        slack.chat_postMessage(
            channel=rec["channel_id"], thread_ts=rec.get("thread_ts"), text=text,
        )
    except Exception:
        log.exception("email-send-poll: slack post failed req=%s",
                      rec.get("request_id"))


def _mirror_sent(store, graph, rec) -> None:
    """Mirror a released send into the REQUESTER's own email-thread task
    (same thread key as email_channel), so the exchange lives on their record
    and counts as THEIR request — per-request traffic involves only the
    requester. Best-effort; never blocks the send result."""
    try:
        from neo.channels import email_channel as ec
        from neo.domain.email_app import addr_of, addrs_of
        mid = rec.get("reply_message_id") or ""
        msg = graph.get_message(mid) if mid else {}
        ctx = ec.EmailContext(
            message_id=mid or rec["request_id"],
            conversation_id=msg.get("conversationId") or "",
            internet_message_id=msg.get("internetMessageId") or "",
            subject=rec.get("subject") or msg.get("subject") or "",
            body=msg.get("bodyPreview") or "",
            from_addr=addr_of(msg.get("from")) or (rec.get("requester") or ""),
            to_addrs=addrs_of(msg.get("toRecipients")),
            cc_addrs=addrs_of(msg.get("ccRecipients")),
            is_draft=False,
        )
        tn = ec._mirror_sent_reply(
            ctx, store=store,
            requester_email=rec.get("requester") or ctx.from_addr,
            body=rec.get("body") or "",
        )
        log.info("email-send-poll: mirrored sent reply into task #%s req=%s",
                 tn, rec.get("request_id"))
    except Exception:
        log.exception("email-send-poll: sent-reply mirror failed req=%s",
                      rec.get("request_id"))


def process_one(rec, *, graph, store, slack) -> str:
    """Act on a single resolved row. Returns "sent" | "discarded" | "retry"."""
    rid = rec["request_id"]
    if rec["status"] == "denied":
        store.mark_email_send_discarded(rid)
        _post(slack, rec, ":wastebasket: Won't send \u2014 discarded the draft reply.")
        log.info("email-send-poll: discarded req=%s", rid)
        return "discarded"

    # approved -> actually send the email.
    assert_can_send("email")
    body_html = _to_html(rec["body"])
    try:
        to, cc = _recipients(rec)
        if rec.get("reply_message_id"):
            # Threaded, to EXACTLY the To/Cc the approver saw (a forward's
            # original thread, the inbound Cc; the sender alone on a 1:1).
            # The old /reply narrowed every approved send to the sender —
            # silently dropping everyone else on the thread.
            graph.reply_all_to_message(
                rec["reply_message_id"], body_html=body_html,
                to=to or [rec.get("requester") or ""], cc=cc,
            )
        else:
            graph.send_mail(
                to=to,
                cc=cc or None,
                subject=rec.get("subject") or "",
                body_html=body_html,
            )
    except (GraphAppError, GraphAppCredentialError) as e:
        # Expected 403 until Mail.Send admin-consented; leave 'approved' to retry.
        log.warning("email-send-poll: send failed (will retry) req=%s: %s", rid, e)
        return "retry"
    except Exception:
        log.exception("email-send-poll: unexpected send error (will retry) req=%s", rid)
        return "retry"

    store.mark_email_send_sent(rid, int(time.time()))
    _mirror_sent(store, graph, rec)
    _post(slack, rec, ":white_check_mark: Sent \u2713")
    log.info("email-send-poll: sent req=%s", rid)
    return "sent"


def main() -> int:
    store = Store.system(DB_PATH, reason="outbound email send poller")
    slack = _slack_client()
    try:
        graph = AppOnlyGraphClient()
    except GraphAppCredentialError as e:
        log.error("email-send-poll: missing app credentials: %s", e)
        graph = None

    rows = store.list_resolved_unsent_email_sends()
    log.info("email-send-poll: %d resolved row(s) to act on", len(rows))
    for rec in rows:
        try:
            if rec["status"] == "approved" and graph is None:
                log.warning("email-send-poll: approved row but no Graph client; "
                            "skipping req=%s", rec.get("request_id"))
                continue
            process_one(rec, graph=graph, store=store, slack=slack)
        except Exception:
            log.exception("email-send-poll: row crashed req=%s", rec.get("request_id"))

    # Expire stale pending rows whose magic-links timed out.
    try:
        from neo.core.approvals import TOKEN_TTL_SEC
        n = store.expire_old_pending_email_sends(int(time.time()) - TOKEN_TTL_SEC)
        if n:
            log.info("email-send-poll: expired %d stale pending row(s)", n)
    except Exception:
        log.exception("email-send-poll: expire failed")

    return 0


if __name__ == "__main__":
    sys.exit(main())
