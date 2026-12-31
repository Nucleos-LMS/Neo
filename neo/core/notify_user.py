"""User notifications with per-user channel preferences.

An @mention in Neo web must notify the mentioned user. Notification channels
are configurable by type. The default is email, with Slack as fallback,
depending on which connections are available: if there is only one communication
connection, that is the default.

Preferences live in ``user_settings`` (already exposed via GET/PATCH
/api/me), under::

    {"notify": {"mention": "email" | "slack" | "none"}}

Channel resolution, in order:
  1. an explicit preference wins — but only if that channel is actually
     AVAILABLE for this user (a pref for a channel they can't receive on
     falls through rather than dropping the notification);
  2. no pref → email when the org mailbox can send and they have an address;
  3. slack as the fallback, or the DEFAULT when it is the only channel that
     can reach them.

Every send passes env_guard.assert_can_send — staging never notifies anyone
for real. Failures are logged, never raised: a notification must not break
the message post that triggered it.
"""
from __future__ import annotations

import html as _html
import logging
import os
from pathlib import Path
from typing import Any
from neo.core.branding import assistant_name as _brand

log = logging.getLogger("notify_user")

VALID_CHANNELS = ("email", "slack", "none")


def _email_available(to_email: str) -> bool:
    """Can the shared mailbox send to this address at all?"""
    if not to_email or "@" not in to_email:
        return False
    try:
        from neo.domain import email_app  # noqa: WPS433
        email_app.AppOnlyGraphClient()  # raises when unconfigured
        return True
    except Exception:  # noqa: BLE001
        return False


def _slack_available(to_email: str) -> bool:
    try:
        from neo.channels.slack import slack_api  # noqa: WPS433
        return bool(slack_api.resolve_user(to_email))
    except Exception:  # noqa: BLE001
        return False


def _channel_enabled(store: Any, to_email: str, channel: str) -> bool:
    """Whole-account on/off for a delivery channel (Settings -> Channels).
    Missing/unknown channel keys default True, so a user who never opened
    Settings still gets every channel they're reachable on."""
    try:
        base = store._base if hasattr(store, "_base") else store
        prefs = (base.get_user_settings(to_email) or {}).get("notify_channels") or {}
        return bool(prefs.get(channel, True))
    except Exception:  # noqa: BLE001
        return True


def _event_enabled(store: Any, to_email: str, kind: str) -> bool:
    """Whole-account on/off for a notification TYPE (Settings -> What to
    notify me about), independent of which channel would carry it. Missing/
    unknown kinds default True."""
    try:
        base = store._base if hasattr(store, "_base") else store
        prefs = (base.get_user_settings(to_email) or {}).get("notify_events") or {}
        return bool(prefs.get(kind, True))
    except Exception:  # noqa: BLE001
        return True


# THE BELL IS SIGNAL, NOT A LOG. It rings for an open card waiting for the
# person's approval, a reminder that is for them (not a build or worker
# poll), or a long-running thread blocked on a decision only they can make.
# Before this the bell wrote a "reply" row
# on EVERY turn and an "approval" row per turn for ANY card — navigation
# thread cards and browser-run cards included — and nothing ever closed. That
# left hundreds of approval rows for a few dozen real cards and a permanent
# "99+". Only these kinds ring now; anything else handed to persist_inapp is
# dropped (it still reaches the thread / push / email it always did).
#   approval — an actionable card waiting on the person's tap; closes itself
#              when the card is sent, dismissed, superseded, or the branch
#              ships (reconcile_open).
#   reminder — a reminder the person asked for; Neo's own build/worker
#              check-ins (audience 'agent') never ring.
#   blocked  — a thread that cannot move without the person's decision;
#              closes when they write in that thread.
#   mention  — a teammate @-mentioned them (a person asking them directly).
#   request  — another person's agent filed a request that only THIS person
#              can answer (access, co-ownership, a thread, a vault entry, a
#              decision). Card-backed like approval; closes the same way.
SIGNAL_KINDS = ("approval", "reminder", "blocked", "mention", "request")

# Card types that actually wait on a human's tap. A "thread" (navigate) card,
# a "browser" live-run card, "progress", "app" and "otp" are informational —
# they made up most of the approval noise and never need approving.
ACTIONABLE_CARD_TYPES = frozenset({
    "email", "schedule", "slack", "teams", "imessage", "calendar", "buffer",
    "youtube", "cart", "selfmod", "social_delete", "share", "access_request",
})


def persist_inapp(store: Any, *, to_email: str, kind: str, title: str,
                  body: str = "", url: str = "", task_number: int | None = None,
                  channels: list[str] | None = None,
                  ref: str | None = None) -> bool:
    """Write a bell row (the `notifications` table) for `to_email`, honoring
    the event-type and in-app-channel toggles. Never raises: a bell write
    must not break the action that triggered it (same discipline as every
    notify_* send below). ``ref`` names the thing the row is about (card id,
    branch, reminder id) so an open row is reused rather than duplicated and
    can close itself later."""
    if kind not in SIGNAL_KINDS:
        log.debug("persist_inapp: %s is not a bell kind; dropped", kind)
        return False
    if not _event_enabled(store, to_email, kind):
        return False
    if not _channel_enabled(store, to_email, "inapp"):
        return False
    try:
        import time as _time
        base = store._base if hasattr(store, "_base") else store
        base.add_notification(
            user_email=to_email, kind=kind, title=title, body=body, url=url,
            task_number=task_number, channels=list(channels or []),
            now=int(_time.time()), ref=ref,
        )
        return True
    except Exception:  # noqa: BLE001
        log.warning("persist_inapp failed for %s/%s", to_email, kind, exc_info=True)
        return False


def channels_for(store: Any, to_email: str, kind: str = "mention") -> list[str]:
    """Ordered EXTERNAL channels (email/slack) to try for this user +
    notification kind. The in-app bell is separate (see persist_inapp) --
    it doesn't need "availability" the way email/Slack do."""
    if not _event_enabled(store, to_email, kind):
        return []
    pref = None
    try:
        base = store._base if hasattr(store, "_base") else store
        pref = ((base.get_user_settings(to_email) or {})
                .get("notify") or {}).get(kind)
    except Exception:  # noqa: BLE001
        pref = None
    if pref == "none":
        return []
    avail = []
    if _channel_enabled(store, to_email, "email") and _email_available(to_email):
        avail.append("email")
    if _channel_enabled(store, to_email, "slack") and _slack_available(to_email):
        avail.append("slack")
    if not avail:
        return []
    if pref in avail:
        # Preference first, anything else available as fallback.
        return [pref] + [c for c in avail if c != pref]
    return avail  # email-first by construction; slack alone = slack default


def notify_mention(store: Any, *, to_email: str, from_name: str,
                   task_number: int, task_title: str, excerpt: str,
                   base_url: str) -> str | None:
    """Deliver a mention notification. Returns the channel used, or None."""
    from neo.core.env_guard import assert_can_send  # noqa: WPS433

    url = f"{base_url.rstrip('/')}/app/tasks/{task_number}"
    title = (task_title or f"Task #{task_number}")[:90]
    snippet = (excerpt or "").strip()
    if len(snippet) > 240:
        snippet = snippet[:239] + "…"

    sent_channel = None
    for channel in channels_for(store, to_email, "mention"):
        try:
            assert_can_send(channel if channel == "email" else "slack")
            if channel == "email":
                from neo.domain import email_app  # noqa: WPS433
                email_app.AppOnlyGraphClient().send_mail(
                    to=[to_email],
                    subject=f"{from_name} mentioned you: {title}",
                    body_html=(
                        f"<p><b>{_html.escape(from_name)}</b> mentioned you in the {_brand()} "
                        f"thread <b>{_html.escape(title)}</b>:</p>"
                        f"<blockquote>{_html.escape(snippet)}</blockquote>"
                        f"<p>Reply here: <a href=\"{url}\">{url}</a></p>"
                        f"<p style=\"color:#6b7280;font-size:12px\">&mdash; "
                        f"{_brand()} &middot; you can change mention notifications "
                        f"in Settings.</p>"
                    ),
                )
            else:
                from neo.channels.slack import slack_api  # noqa: WPS433
                slack_api.send_dm(
                    to_email,
                    f"*{from_name}* mentioned you in *{title}*:\n"
                    f"> {snippet}\n{url}",
                )
            log.info("notify_mention: %s -> %s via %s (task=%s)",
                     from_name, to_email, channel, task_number)
            sent_channel = channel
            break
        except Exception as e:  # noqa: BLE001 — includes env_guard on staging
            log.info("notify_mention: %s channel unavailable for %s: %s",
                     channel, to_email, e)
    persist_inapp(
        store, to_email=to_email, kind="mention",
        title=f"{from_name} mentioned you", body=f"{title}: {snippet}" if snippet else title,
        url=url, task_number=task_number,
        channels=[sent_channel] if sent_channel else [],
    )
    return sent_channel


def notify_reply(store: Any, *, to_email: str, task_number: int,
                 task_title: str, excerpt: str, base_url: str) -> bool:
    """Bell-only: tell the task owner Neo posted a new reply.

    Deliberately does NOT also email/Slack-DM them the way notify_mention
    does -- doing that for every single turn would duplicate whatever
    channel the conversation is already happening on (Slack thread, email
    thread, the open web tab) and turn into a message for every message.
    Browser Web Push (neo/web/routes/push.py, already wired into the same
    turn-complete hook) covers "tell me even when I'm not looking"; this is
    the bell/history record of it, gated only by the "reply" event-type
    toggle in Settings -> What to notify me about.
    """
    # RETIRED: a row per turn was the bell's main noise source
    # (see SIGNAL_KINDS). Web Push still covers "Neo replied"; this stays
    # as a no-op so existing callers need no change.
    return False


def _card_label(card_type: str, card: dict | None = None) -> str:
    """One human line naming what is waiting: 'Email to Jordan Reed' rather
    than 'A email card is waiting'."""
    c = card or {}
    t = (card_type or "").strip().lower()
    to = c.get("to")
    if isinstance(to, list):
        to = ", ".join(str(x) for x in to[:2]) + (" +" if len(to) > 2 else "")
    subject = str(c.get("subject") or c.get("title") or "").strip()
    if t == "selfmod":
        return f"Approve & ship: {subject or c.get('branch') or 'a Neo change'}"
    if t == "email":
        return f"Email to {to}: {subject}" if to else f"Email: {subject or 'draft'}"
    if t in ("slack", "teams", "imessage"):
        dest = to or c.get("channel") or ""
        return f"{t.capitalize()} message" + (f" to {dest}" if dest else "")
    if t == "share":
        from neo.domain.share_cards import label_of
        return label_of(c)
    if t == "access_request":
        return (f"Access request: {c.get('requester') or 'someone'} wants "
                f"{c.get('label') or c.get('id') or 'access'}")
    if t == "connect":
        return f"Connect {c.get('display_name') or c.get('slug') or 'an account'}"
    if t == "secret":
        return f"Enter {c.get('label') or c.get('title') or 'a credential'}"
    names = {"calendar": "Calendar hold", "schedule": "Proposed times",
             "buffer": "Social post", "youtube": "Video upload",
             "cart": "Cart ready to check out", "social_delete": "Delete post"}
    base = names.get(t, "Card")
    return f"{base}: {subject}" if subject else base


def notify_approval(store: Any, *, to_email: str, task_number: int,
                    task_title: str, card_type: str, base_url: str,
                    card_id: str | None = None,
                    card: dict | None = None) -> bool:
    """Bell-only: tell the task owner a card is waiting on their tap.

    ONE row per card (``ref`` = the card id), reused while it stays open, so a
    card re-emitted across five turns is one notification, and closed by
    reconcile_open the moment the card is sent / dismissed / superseded or
    its branch ships. Informational card types (thread navigation, a live
    browser run, progress) are not approvals and never ring.
    (notify_promotion_waiting additionally emails/Slacks a super admin for
    the self-mod gate, which can go quiet unattended for days.)"""
    t = (card_type or "").strip().lower()
    if t not in ACTIONABLE_CARD_TYPES and t not in ("connect", "secret"):
        return False
    url = f"{base_url.rstrip('/')}/app/tasks/{task_number}"
    title = (task_title or f"Task #{task_number}")[:90]
    return persist_inapp(
        store, to_email=to_email, kind="approval",
        title=_card_label(t, card)[:120],
        body=title, url=url, task_number=task_number, channels=[],
        ref=(f"card:{card_id}" if card_id else None),
    )


# Neo's own wake-ups, recognised by TEXT for rows written before the
# reminders.audience column existed and for any caller that forgets to pass
# audience='agent'. These are the "ten minute build poll or worker poll".
_AGENT_REMINDER_PREFIXES = (
    "check-in on detached job", "detached job '", "detached job \"",
)
_AGENT_REMINDER_MARKERS = ("tools/detach.py", "detach.py status", "neo detach",
                           ".echo-jobs/")


def _request_summary(row: dict, meta: dict) -> tuple[str, str]:
    """(title, one-line body) for a cross-user request, plain text."""
    who = row.get("requester") or "Someone"
    items = meta.get("items") or []
    if row.get("resource") == "decision":
        q = (items[0].get("question") if items else "") or row.get("reason") or row.get("label") or ""
        return f"{who} needs your decision", str(q)
    if len(items) > 1:
        names = "; ".join(str(i.get("label") or i.get("id")) for i in items)
        return f"{who} is asking you for {len(items)} things", names
    what = {"app_owner": "co-ownership of", "thread": "your thread",
            "vault": "your vault entry", "device": "your device",
            "app": "your app", "connection": "your shared sign-in"}.get(str(row.get("resource")), "")
    return (f"{who} is asking for {what} {row.get('label') or row.get('rid')}".strip(),
            str(row.get("reason") or ""))


def notify_request(store: Any, *, to_email: str, row: dict, meta: dict,
                   base_url: str) -> list[str]:
    """Another person's agent filed a request only ``to_email`` can answer
    (neo/domain/access_requests.py). Such a request once went out as a bare Slack
    DM with no bell, no email and no push. Now the recipient hears on EVERY channel they
    have on, each with a link straight to the card in their own inbox thread:

      * the bell (kind "request", one row per card, closes with the card)
        plus Web Push -- both gated by the in-app channel toggle;
      * email and Slack DM -- every one channels_for() allows (the event
        toggle + per-channel toggles + reachability), not just the first.

    The "request" event toggle turns ALL of it off. Returns the channels that
    went out ("inapp", "push", "email", "slack"). Never raises."""
    import html as _html
    out: list[str] = []
    if not _event_enabled(store, to_email, "request"):
        return out
    inbox = int(row.get("inbox_task") or 0)
    rel = f"/app/tasks/{inbox}" if inbox else "/app"
    url = f"{base_url.rstrip('/')}{rel}" if base_url else rel
    title, line = _request_summary(row, meta)
    title, line = title[:120], line[:240]
    card_id = row.get("draft_id")
    if persist_inapp(store, to_email=to_email, kind="request", title=title,
                     body=line or "Open the card to decide", url=rel,
                     task_number=inbox or None, channels=[],
                     ref=(f"card:{card_id}" if card_id else None)):
        out.append("inapp")
    if _channel_enabled(store, to_email, "inapp"):
        try:
            from neo.web.routes import push as _push  # noqa: WPS433
            base = store._base if hasattr(store, "_base") else store
            if _push.notify_user(base, to_email, title[:90], line[:140], url=rel) > 0:
                out.append("push")
        except Exception:  # noqa: BLE001
            log.debug("notify_request: push skipped for %s", to_email, exc_info=True)
    for channel in channels_for(store, to_email, "request"):
        try:
            from neo.core.env_guard import assert_can_send  # noqa: WPS433
            assert_can_send(channel if channel == "email" else "slack")
            if channel == "email":
                from neo.domain import email_app  # noqa: WPS433
                email_app.AppOnlyGraphClient().send_mail(
                    to=[to_email],
                    subject=title,
                    body_html=(
                        f"<p>{_html.escape(title)}.</p>"
                        + (f"<blockquote>{_html.escape(line)}</blockquote>" if line else "")
                        + f"<p>Approve or deny it in {_brand()}: "
                        f"<a href=\"{_html.escape(url)}\">{_html.escape(url)}</a></p>"
                        f"<p style=\"color:#6b7280;font-size:12px\">&mdash; {_brand()} "
                        f"&middot; turn off request notifications in Settings.</p>"),
                )
            else:
                from neo.channels.slack import slack_api  # noqa: WPS433
                def _esc(t: str) -> str:
                    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                safe = _esc(line)
                slack_api.send_dm(
                    to_email,
                    f"*{_esc(title)}*" + (f"\n> {safe}" if safe else "")
                    + f"\nApprove or deny in {_brand()}: {url}")
            out.append(channel)
            log.info("notify_request: %s -> %s via %s", row.get("id"), to_email, channel)
        except Exception as e:  # noqa: BLE001 — includes env_guard on staging
            log.info("notify_request: %s unavailable for %s: %s", channel, to_email, e)
    return out


def is_agent_reminder(row: dict) -> bool:
    """True when a reminder is Neo checking on its own work, not something
    the person asked to be reminded of."""
    if (row.get("audience") or "").strip().lower() == "agent":
        return True
    text = (row.get("text") or "").strip().lower()
    if text.startswith(_AGENT_REMINDER_PREFIXES):
        return True
    return any(m in text for m in _AGENT_REMINDER_MARKERS)


def notify_reminder(store: Any, *, row: dict, base_url: str) -> bool:
    """A reminder the person asked for just fired: ring the bell. Agent
    check-ins are filtered out here (they still fire as a turn)."""
    if is_agent_reminder(row):
        return False
    email = (row.get("user_email") or "").strip().lower()
    if not email:
        return False
    tn = row.get("task_number")
    text = (row.get("text") or "").strip()
    url = (f"{base_url.rstrip('/')}/app/tasks/{int(tn)}" if tn
           else f"{base_url.rstrip('/')}/app/notifications?kind=reminder")
    return persist_inapp(
        store, to_email=email, kind="reminder",
        title=text[:120] or "Reminder", body="",
        url=url, task_number=int(tn) if tn else None, channels=[],
        ref=f"reminder:{row.get('id')}",
    )


def notify_blocked(store: Any, *, to_email: str, task_number: int,
                   task_title: str, reason: str, base_url: str) -> bool:
    """A thread cannot move without this person's decision. One open row per
    thread; closes when they write in it (reconcile_open)."""
    url = f"{base_url.rstrip('/')}/app/tasks/{task_number}"
    return persist_inapp(
        store, to_email=to_email, kind="blocked",
        title=(reason or "Waiting on your decision").strip()[:160],
        body=(task_title or f"Task #{task_number}")[:90],
        url=url, task_number=task_number, channels=[],
        ref=f"blocked:{task_number}",
    )


# How long an approval with no resolvable outcome stays open before it is
# closed as stale. A card nobody acted on in a week is not a live ask.
APPROVAL_STALE_SECS = 7 * 86400

_CARD_DONE_STATUSES = frozenset({"done", "sent", "approved", "scheduled",
                                 "canceled", "cancelled", "dismissed",
                                 "declined", "shipped", "promoted"})


# A selfmod ledger row that ENDS the ask the card made: the human already
# answered (approved), or the branch reached an outcome nobody is waiting on.
# Same terminal set the pending-cards strip uses (api._SELFMOD_TERMINAL_STATUSES)
# so the bell and the strip agree on when a selfmod card is no longer an ask.
_SELFMOD_CLOSING_STATUSES = frozenset({
    "approved", "promoted", "rolled_back", "retired", "refused", "superseded",
    "killed"})


def _sha_match(a: str, b: str) -> bool:
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    if len(a) < 7 or len(b) < 7:
        return False
    return a.startswith(b) or b.startswith(a)


_REPO_ROOT = Path(__file__).resolve().parents[2]
_ON_DEPLOY_CACHE: dict[str, tuple[bool, float]] = {}
_ON_DEPLOY_NEG_TTL = 120.0


def _deploy_branch() -> str:
    from neo.core.config import deploy_branch
    return deploy_branch(str(_REPO_ROOT))


def _sha_on_deploy(sha: str) -> bool:
    """Is ``sha`` already part of the deploy branch? True means the change
    shipped even if its OWN branch never got a 'promoted' row — a batch
    candidate, a catch-up merge, or another selfmod branch carried it in.
    A yes is cached for good (a commit never leaves the deploy branch's
    history); a no for two minutes. Any git failure is a no (fail open:
    show the row, never hide a live ask)."""
    import subprocess
    import time as _time
    sha = (sha or "").strip()
    if len(sha) < 7 or not all(ch in "0123456789abcdefABCDEF" for ch in sha):
        return False
    hit = _ON_DEPLOY_CACHE.get(sha)
    if hit and (hit[0] or _time.time() - hit[1] < _ON_DEPLOY_NEG_TTL):
        return hit[0]
    branch = _deploy_branch()
    ok = False
    for ref in (f"origin/{branch}", branch):
        try:
            r = subprocess.run(
                ["git", "-C", str(_REPO_ROOT), "merge-base", "--is-ancestor",
                 sha, ref],
                capture_output=True, timeout=5, check=False)
        except Exception:  # noqa: BLE001
            break
        if r.returncode == 0:
            ok = True
            break
    _ON_DEPLOY_CACHE[sha] = (ok, _time.time())
    return ok


def _selfmod_closed_reason(base: Any, meta: dict, card_at: int) -> str | None:
    """Why a selfmod approval card is no longer waiting, or None.

    Owner: "When the promotion card ships healthily or has
    approval or is unblocked ... it should auto mark as read". Until then
    the card closed only when its branch's LATEST ledger row said
    'promoted', so an approved-but-shipping card, a branch shipped inside a
    batch, and a branch whose last row was a stray re-check all rang on."""
    branch = str(meta.get("branch") or "")
    card_sha = str(meta.get("sha") or "")
    ledger = base.promotion_ledger(branch) if branch else []

    def _after_card(r: dict) -> bool:
        return int(r.get("decided_at") or r.get("created_at") or 0) >= card_at

    # Shipped: a 'promoted' row for this exact commit, or one decided after
    # the card was posted (a branch's later commits get a NEW card).
    for r in ledger:
        if r["status"] == "promoted" and (
                not card_sha or _sha_match(r["sha"], card_sha) or _after_card(r)):
            return "shipped"
    # Approved: the super admin's tap is on record for this commit (or, for
    # a card that names no sha, after it was posted). The approval row moves
    # on to promoted/refused/superseded; any of those still means "answered".
    for r in ledger:
        if r["status"] in _SELFMOD_CLOSING_STATUSES and r["status"] != "refused" \
                and card_sha and _sha_match(r["sha"], card_sha):
            return "approved"
    # Otherwise the latest decided row, if it came after the card: approved,
    # rolled back, retired, refused (the refusal is its own bell row and the
    # card offers Ask Neo to resolve), superseded.
    decided = [r for r in ledger if r["status"] != "asked"]
    if decided:
        last = decided[-1]
        if last["status"] in _SELFMOD_CLOSING_STATUSES and _after_card(last):
            return "approved" if last["status"] == "approved" else last["status"]
    # Merged into the deploy branch some other way (a batch, a catch-up).
    if card_sha and _sha_on_deploy(card_sha):
        return "shipped"
    return None


def _card_closed_reason(base: Any, row: dict,
                        info: dict | None = None) -> str | None:
    """Why an open approval row is no longer waiting, or None if it is.
    ``info`` (optional) receives the card's selfmod branch + posted time so
    reconcile_open can retire older cards for the same branch."""
    ref = str(row.get("ref") or "")
    tn = row.get("task_number")
    if ref.startswith("held-send:"):
        from neo.core import service_send
        return service_send.closed_as(base, ref[len("held-send:"):])
    if not ref.startswith("card:") or not tn:
        return None
    card_id = ref[5:]
    st = base.card_row_state(int(tn), card_id)
    if st is None:
        return "gone"
    meta = st.get("meta") or {}
    if meta.get("sent") or meta.get("sent_at"):
        return "sent"
    if meta.get("dismissed"):
        return "dismissed"
    if meta.get("superseded_by"):
        return "superseded"
    if (meta.get("booked") or meta.get("buffer_scheduled")
            or meta.get("youtube_video_id")):
        return "done"
    status = str(meta.get("status") or "").strip().lower()
    if status in _CARD_DONE_STATUSES:
        return status
    if st.get("confirmed"):
        return "done"
    if (meta.get("type") == "selfmod") and meta.get("branch"):
        card_at = int(st.get("created_at") or row.get("created_at") or 0)
        if info is not None:
            info["branch"] = str(meta["branch"])
            info["card_at"] = card_at
        return _selfmod_closed_reason(base, meta, card_at)
    return None


def _blocked_closed_reason(base: Any, row: dict) -> str | None:
    """Why an open 'blocked' row is no longer blocking, or None."""
    ref = str(row.get("ref") or "")
    born = int(row.get("created_at") or 0)
    if ref == "auth-outage":
        # Raised by the promotion gate when its live-SDK tests cannot
        # authenticate. A later promotion passed those same tests.
        return "cleared" if base.promoted_since(born) else None
    if ref.startswith("selfmod-refused:"):
        # Auto-ship refused a branch: unblocked once that branch is approved
        # again or ships (or someone answered in the thread, below).
        for r in base.promotion_ledger(ref[len("selfmod-refused:"):]):
            when = int(r.get("decided_at") or r.get("created_at") or 0)
            if when > born and r["status"] in ("promoted", "approved"):
                return "shipped" if r["status"] == "promoted" else "approved"
    if row.get("task_number") and base.human_posted_since(
            int(row["task_number"]), born):
        return "answered"
    return None


def _is_informational(row: dict) -> bool:
    """A row that only TELLS (a reminder fired, a mention, a thread-less
    alert): once seen, it is done. An approval or a thread's blocker is an
    ASK and stays open until the thing itself is done."""
    kind = row.get("kind")
    return kind in ("reminder", "mention") or (
        kind == "blocked" and not row.get("task_number"))


def close_seen(store: Any, to_email: str, *, ids: list[int] | None = None,
               now: int | None = None) -> int:
    """Close informational rows the user just read — at mark-read time, not
    at the next reconcile, so a tapped reminder leaves every list at once.
    ``ids`` None = every read informational row. Returns rows closed."""
    import time as _time
    ts = int(now if now is not None else _time.time())
    try:
        base = store._base if hasattr(store, "_base") else store
        rows = base.list_open_notifications(to_email, limit=500)
        want = None if ids is None else {int(i) for i in ids}
        seen = [int(r["id"]) for r in rows
                if r.get("read_at") and _is_informational(r)
                and (want is None or int(r["id"]) in want)]
        return base.resolve_notifications(to_email, ids=seen, reason="seen",
                                          now=ts) if seen else 0
    except Exception:  # noqa: BLE001
        log.warning("close_seen failed for %s", to_email, exc_info=True)
        return 0


def reconcile_open(store: Any, to_email: str, *,
                   now: int | None = None) -> int:
    """Close every open bell row whose underlying thing is done. Called on
    each bell read (and so by the 15s poll), which keeps the badge honest
    whichever path did the sending — a card tap, a Slack button, a scheduled
    send, a promotion from the terminal. Closing also marks the row read
    (resolve_notifications). Returns rows closed. Never raises."""
    import time as _time
    ts = int(now if now is not None else _time.time())
    try:
        base = store._base if hasattr(store, "_base") else store
        rows = base.list_open_notifications(to_email)
    except Exception:  # noqa: BLE001
        log.warning("reconcile_open: list failed for %s", to_email, exc_info=True)
        return 0
    by_reason: dict[str, list[int]] = {}
    # branch -> [(card posted at, row id)] for selfmod cards still open, so
    # only the NEWEST card per branch keeps ringing.
    selfmod_open: dict[str, list[tuple[int, int]]] = {}
    for r in rows:
        reason = None
        try:
            kind = r.get("kind")
            if kind not in SIGNAL_KINDS:
                reason = "retired"
            elif kind in ("approval", "request") and not r.get("ref"):
                # Written before cards carried an id (the older
                # one-row-per-turn backlog): nothing to check it against, and
                # the card it named has long since moved on. Clear it once.
                reason = "legacy"
            elif kind in ("approval", "request") and r.get("ref"):
                info: dict = {}
                reason = _card_closed_reason(base, r, info)
                if reason is None and ts - int(r.get("created_at") or ts) > APPROVAL_STALE_SECS:
                    reason = "stale"
                if reason is None and info.get("branch"):
                    selfmod_open.setdefault(info["branch"], []).append(
                        (int(info.get("card_at") or 0), int(r["id"])))
            elif kind == "blocked" and (r.get("task_number")
                                        or r.get("ref") == "auth-outage"):
                reason = _blocked_closed_reason(base, r)
            if reason is None and r.get("read_at") and _is_informational(r):
                # Informational: once seen, it is done.
                reason = "seen"
        except Exception:  # noqa: BLE001 — one bad row never blocks the rest
            log.debug("reconcile_open: row %s skipped", r.get("id"), exc_info=True)
        if reason:
            by_reason.setdefault(reason, []).append(int(r["id"]))
    for cards in selfmod_open.values():
        if len(cards) > 1:
            cards.sort()
            by_reason.setdefault("superseded", []).extend(i for _, i in cards[:-1])
    closed = 0
    for reason, ids in by_reason.items():
        try:
            closed += base.resolve_notifications(to_email, ids=ids,
                                                 reason=reason, now=ts)
        except Exception:  # noqa: BLE001
            log.warning("reconcile_open: resolve failed", exc_info=True)
    return closed


# --- Shared reconcile for the bell poll -----------
# GET /api/notifications ran reconcile_open on EVERY call. Every open tab polls
# every 15s, and one reconcile is a connect+query per open row (66 on the owner's
# bell, ~0.25s). Concurrent polls also serialized behind each other: loopback
# measured c=10 p50 4.0s, c=30 p50 15.3s, while /api/tasks stayed under 0.4s.
# So the poll path now goes through reconcile_open_shared:
#   * SINGLE-FLIGHT per (store, user): one thread runs the reconcile. Polls that
#     arrive while it runs WAIT for it and then reuse its result. They never
#     count the badge off a half-finished pass, and they never run a second pass.
#   * a short TTL: a pass that finished less than RECONCILE_TTL_SECS ago is
#     still fresh, so a rapid re-poll (another tab, a remount) skips the work.
# The badge stays honest. Mark-read (close_seen) is still immediate and drops
# the TTL. Any path that resolves rows directly is unaffected. The only thing
# deferred is noticing a change made elsewhere (a card sent from Slack, a
# promotion run from the terminal), by at most one TTL, which is close to the
# 15s poll interval anyway. reconcile_open itself is unchanged.
import threading as _threading
import time as _time_mod

_RECONCILE_GUARD = _threading.Lock()
_RECONCILE_LOCKS: dict[tuple, _threading.Lock] = {}
_RECONCILE_DONE_AT: dict[tuple, float] = {}


def _reconcile_ttl() -> float:
    from neo.core.config import setting
    try:
        return max(0.0, float(setting("NOTIF_RECONCILE_TTL_SECS", "20")))
    except (TypeError, ValueError):
        return 20.0


def _reconcile_key(store: Any, to_email: str) -> tuple:
    base = store._base if hasattr(store, "_base") else store
    where = getattr(base, "db_path", None) or id(base)
    return (str(where), (to_email or "").strip().lower())


def invalidate_reconcile(store: Any, to_email: str) -> None:
    """Make the next reconcile_open_shared call run a real pass (the user
    just acted on their bell)."""
    with _RECONCILE_GUARD:
        _RECONCILE_DONE_AT.pop(_reconcile_key(store, to_email), None)


def reconcile_open_shared(store: Any, to_email: str, *,
                          ttl: float | None = None) -> int:
    """reconcile_open behind a per-user single-flight lock and a short TTL.
    Returns rows closed by THIS call (0 when it reused a fresh/in-flight
    pass). Never raises."""
    key = _reconcile_key(store, to_email)
    window = _reconcile_ttl() if ttl is None else max(0.0, float(ttl))
    with _RECONCILE_GUARD:
        lock = _RECONCILE_LOCKS.setdefault(key, _threading.Lock())

    def _fresh() -> bool:
        done = _RECONCILE_DONE_AT.get(key)
        return done is not None and _time_mod.monotonic() - done < window

    if _fresh():
        return 0
    with lock:  # waiters block here until the in-flight pass finishes
        if _fresh():
            return 0
        try:
            return reconcile_open(store, to_email)
        except Exception:  # noqa: BLE001 — reconcile_open never raises; belt
            log.warning("reconcile_open_shared failed", exc_info=True)
            return 0
        finally:
            with _RECONCILE_GUARD:
                _RECONCILE_DONE_AT[key] = _time_mod.monotonic()


def notify_meter_change(store: Any, *, to_email: str, meter: str,
                        previous: str, resets_at: int = 0) -> str | None:
    """Tell someone their Claude work just changed which meter pays for it.

    WHY THIS EXISTS (owner decision): a user is told when a connected AI
    system doing their work moves off the seat, and when it moves back. Seat-first billing is deliberately
    invisible: an exhausted seat re-runs the turn on the org API key and the
    answer arrives unchanged. That is right for the work and wrong for the
    person paying — the first they would otherwise know is the invoice.

    Only ever sent on a TRANSITION, and only to someone who has a seat
    connected: see ``Store.note_meter_change``, which is the compare-and-set
    that decides. Routed through ``channels_for`` under its own kind, so
    ``{"notify": {"seat": "none"}}`` in user settings turns it off without
    touching @mentions.

    Returns the channel used, or None.
    """
    from neo.core.env_guard import assert_can_send  # noqa: WPS433

    off_seat = meter != "seat"
    when = ""
    if off_seat and resets_at:
        import datetime as _dt
        from zoneinfo import ZoneInfo  # noqa: WPS433
        try:
            when = (" Your seat frees up around "
                    + _dt.datetime.fromtimestamp(
                        int(resets_at), ZoneInfo("America/Los_Angeles"),
                    ).strftime("%-I:%M %p %Z") + ".")
        except Exception:  # noqa: BLE001 — a bad stamp must not eat the notice
            when = ""
    if off_seat:
        subject = "Your Claude work moved off your seat"
        line = (f"Your Claude seat hit its limit, so {_brand()} is running your "
                "turns on the organization's API key instead." + when +
                " Nothing you asked for was interrupted.")
    else:
        subject = "You're back on your Claude seat"
        line = (f"Your Claude seat is available again. {_brand()} has moved your "
                "turns back onto it, so they stop billing the organization's "
                "API key.")

    for channel in channels_for(store, to_email, "seat"):
        try:
            assert_can_send(channel if channel == "email" else "slack")
            if channel == "email":
                from neo.domain import email_app  # noqa: WPS433
                email_app.AppOnlyGraphClient().send_mail(
                    to=[to_email], subject=subject,
                    body_html=f"<p>{_html.escape(line)}</p>",
                )
            else:
                from neo.channels.slack import slack_api  # noqa: WPS433
                slack_api.send_dm(to_email, f"*{subject}*\n{line}")
            log.info("meter-change: told %s about %s -> %s via %s",
                     to_email, previous, meter, channel)
            return channel
        except Exception as e:  # noqa: BLE001 — try the next channel
            log.warning("meter-change: %s via %s failed: %s",
                        to_email, channel, e)
    return None


def notify_app_suggestion(store: Any, *, to_email: str, from_email: str,
                          slug: str, note: str, base_url: str) -> str | None:
    """Tell an app's owner that someone proposed a change to it.

    Reuses the mention routing (channels_for), so it lands wherever that
    person actually reads things rather than in a place we picked. Returns the
    channel used, or None if nothing was available.

    Why this exists: only an owner may edit their app, and a plain
    "you can't edit this" is a dead end that pushes people into making
    divergent copies. This is the other half of that refusal.
    """
    from neo.core.env_guard import assert_can_send  # noqa: WPS433

    who = (from_email or "someone").split("@")[0]
    snippet = (note or "").strip()
    if len(snippet) > 400:
        snippet = snippet[:399] + "…"
    url = f"{base_url.rstrip('/')}/app/integrations"

    # RING THE BELL TOO. A suggestion used to be an email or a Slack DM and
    # nothing else, and four from one member about one app sat unread among
    # other "N fixes waiting" mail. A teammate asking an
    # app owner for something IS a person asking them directly, the bell's
    # "mention" kind. One open row per (app, suggester): a four-part request
    # is one notification, not four.
    persist_inapp(
        store, to_email=to_email, kind="mention",
        title=f"{who} suggested a change to {slug}"[:120],
        body=snippet, url=url,
        ref=f"suggest:{slug}:{(from_email or '').strip().lower()}",
    )

    for channel in channels_for(store, to_email, "mention"):
        try:
            assert_can_send(channel if channel == "email" else "slack")
            if channel == "email":
                from neo.domain import email_app  # noqa: WPS433
                email_app.AppOnlyGraphClient().send_mail(
                    to=[to_email],
                    subject=f"{who} suggested a change to {slug}",
                    body_html=(
                        f"<p><b>{_html.escape(who)}</b> suggested a change to your app "
                        f"<b>{_html.escape(slug)}</b>:</p><blockquote>{_html.escape(snippet)}</blockquote>"
                        f'<p><a href="{url}">Open your apps</a></p>'
                    ),
                )
            else:
                from neo.channels.slack import slack_api  # noqa: WPS433
                slack_api.send_dm(
                    to_email,
                    f"*{who}* suggested a change to your app `{slug}`:\n"
                    f"> {snippet}\n<{url}|Open your apps>",
                )
            log.info("app-suggestion: notified %s about %s via %s",
                     to_email, slug, channel)
            return channel
        except Exception as e:  # noqa: BLE001 — try the next channel
            log.warning("app-suggestion via %s failed: %s", channel, e)
    return None


def notify_ops_alert(store: Any, *, to_email: str, cause: str, text: str,
                     base_url: str = "") -> str | None:
    """Tell a super admin that Neo is struggling RIGHT NOW (a
    busy event loop or a pile of slow requests), so nobody has to report the
    slowness by hand. Slack DM first, email second —
    the same routing as @mentions. Returns the channel used, or None."""
    from neo.core.env_guard import assert_can_send  # noqa: WPS433

    title = {"loop_busy": "Neo's event loop is saturated",
             "slow_requests": "Neo is answering slowly",
             "os_patch": "Neo's server needs security-update attention"}.get(cause, f"Neo ops alert: {cause}")
    link = f"{base_url.rstrip('/')}/healthz" if base_url else "/healthz"
    for channel in channels_for(store, to_email, "mention"):
        try:
            assert_can_send(channel if channel == "email" else "slack")
            if channel == "email":
                from neo.domain import email_app  # noqa: WPS433
                email_app.AppOnlyGraphClient().send_mail(
                    to=[to_email], subject=f"{_brand()}: {title}",
                    body_html=f"<p><b>{_html.escape(title)}</b></p><p>{_html.escape(text)}</p>"
                              f'<p><a href="{link}">Health probe</a></p>',
                )
            else:
                from neo.channels.slack import slack_api  # noqa: WPS433
                slack_api.send_dm(to_email, f"*{title}*\n{text}\nHealth probe: {link}")
            log.info("ops-alert: notified %s about %s via %s", to_email, cause, channel)
            return channel
        except Exception as e:  # noqa: BLE001 — try the next channel
            log.warning("ops-alert: %s via %s failed: %s", to_email, channel, e)
    log.warning("ops-alert: NO channel available for %s (%s)", to_email, cause)
    return None


def notify_promotion_waiting(store: Any, *, to_email: str, branch: str,
                             sha: str, commits: list[str],
                             base_url: str) -> str | None:
    """Tell a super admin that Neo has a fix waiting for their approval.

    THE MISSING HALF OF THE GATE (owner decision): a refusal must alert someone.
    The approval gate worked — it refused, correctly — but nothing
    ever told the one person who can clear it. The refusal text even claimed
    "Approve it in the app (Neo posts the card)" while no card was ever
    posted and no notification of any kind existed. A gate nobody is told
    about is indistinguishable from a system that has silently stopped.

    Reuses channels_for (the @mention routing), so it lands wherever that
    person actually reads things. Returns the channel used, or None.
    """
    from neo.core.env_guard import assert_can_send  # noqa: WPS433

    n = len(commits)
    subjects = "\n".join(f"  • {s}" for s in commits[:8])
    more = f"\n  …and {n - 8} more" if n > 8 else ""
    from neo.core import paths as _paths  # noqa: WPS433
    cmd = (f"{_paths.venv_cmd('python')} tools/neo_promote.py "
           f"--branch {branch} --record-approval {to_email}")

    for channel in channels_for(store, to_email, "mention"):
        try:
            assert_can_send(channel if channel == "email" else "slack")
            if channel == "email":
                from neo.domain import email_app  # noqa: WPS433
                html_list = "".join(f"<li>{_html.escape(s)}</li>" for s in commits[:8])
                email_app.AppOnlyGraphClient().send_mail(
                    to=[to_email],
                    subject=f"{_brand()} has {n} fix{'es' if n != 1 else ''} waiting "
                            f"for your approval",
                    body_html=(
                        f"<p>{_brand()} has <b>{n}</b> commit{'s' if n != 1 else ''} "
                        f"on <code>{_html.escape(branch)}</code> that cannot ship without a "
                        f"super admin's approval.</p><ul>{html_list}</ul>"
                        f"<p>Approve and ship:<br><code>{_html.escape(cmd)}</code></p>"
                        f'<p><a href="{base_url.rstrip("/")}/app">Open {_brand()}</a></p>'
                    ),
                )
            else:
                from neo.channels.slack import slack_api  # noqa: WPS433
                slack_api.send_dm(
                    to_email,
                    f"*{_brand()} has {n} fix{'es' if n != 1 else ''} waiting for "
                    f"your approval* on `{branch}`:\n{subjects}{more}\n\n"
                    f"Approve and ship:\n```{cmd}```",
                )
            log.info("promotion-waiting: notified %s about %s via %s",
                     to_email, branch, channel)
            return channel
        except Exception as e:  # noqa: BLE001 — try the next channel
            log.warning("promotion-waiting: %s via %s failed: %s",
                        to_email, channel, e)
    log.warning("promotion-waiting: NO channel available for %s — the gate is "
                "silent and %s will never hear about %s", to_email, to_email, branch)
    return None


def notify_promotion_shipped(store: Any, *, to_email: str, branch: str,
                             sha: str, commits: list[str], approver: str,
                             base_url: str, rolled_back: bool = False,
                             detail: str = "") -> str | None:
    """Tell a super admin that an approved change actually SHIPPED (or rolled
    back) — the far side of notify_promotion_waiting.

    THE OTHER SILENT HALF (owner decision): all super admins are
    notified of every approved change. The gate told one admin a change
    was WAITING, then nothing. A promotion that landed on prod, restarted
    every service and pushed the deploy branch left no trace outside
    ``_audit`` — so an admin who did not personally tap Approve had no way to
    know Neo's code had changed under them. A rollback was quieter still.

    Sent to EVERY super admin, including the approver (who gets the
    confirmation their tap worked). Same channel routing as the rest.
    Returns the channel used, or None.
    """
    from neo.core.env_guard import assert_can_send  # noqa: WPS433

    n = len(commits)
    subjects = "\n".join(f"  \u2022 {s}" for s in commits[:8])
    more = f"\n  \u2026and {n - 8} more" if n > 8 else ""
    url = f"{base_url.rstrip('/')}/app"
    what = "ROLLED BACK" if rolled_back else "shipped to production"
    head = (f"{_brand()} change {what}: {branch}")

    for channel in channels_for(store, to_email, "mention"):
        try:
            assert_can_send(channel if channel == "email" else "slack")
            if channel == "email":
                from neo.domain import email_app  # noqa: WPS433
                html_list = "".join(f"<li>{_html.escape(s)}</li>" for s in commits[:8])
                email_app.AppOnlyGraphClient().send_mail(
                    to=[to_email],
                    subject=head,
                    body_html=(
                        f"<p><b>{n}</b> commit{'s' if n != 1 else ''} on "
                        f"<code>{_html.escape(branch)}</code> ({sha[:12]}), approved by "
                        f"<b>{_html.escape(approver or '')}</b>, {what}.</p>"
                        f"<ul>{html_list}</ul>"
                        + (f"<p>{_html.escape(detail)}</p>" if detail else "")
                        + f'<p><a href="{url}">Open {_brand()}</a></p>'
                    ),
                )
            else:
                from neo.channels.slack import slack_api  # noqa: WPS433
                slack_api.send_dm(
                    to_email,
                    f"*{head}*\n{n} commit{'s' if n != 1 else ''} "
                    f"(`{sha[:12]}`), approved by {approver}:\n"
                    f"{subjects}{more}"
                    + (f"\n\n{detail}" if detail else "")
                    + f"\n\n{url}",
                )
            log.info("promotion-shipped: notified %s about %s via %s",
                     to_email, branch, channel)
            return channel
        except Exception as e:  # noqa: BLE001 — try the next channel
            log.warning("promotion-shipped: %s via %s failed: %s",
                        to_email, channel, e)
    log.warning("promotion-shipped: NO channel available for %s — %s will not "
                "hear that %s %s", to_email, to_email, branch, what)
    return None


def notify_change_request_filed(store: Any, *, to_email: str, requester: str,
                                summary: str, request_id: str,
                                base_url: str) -> str | None:
    """Tell a super admin that someone FILED a change request against Neo.

    The other half of what notify_promotion_waiting fixed: a member's request used to be invisible until a branch was
    pushed — which for a guarded turn is never. The super admin now hears
    about the ask when it is MADE, not only when code exists.

    Same channel routing as the promotion notice. Returns the channel used.
    """
    from neo.core.env_guard import assert_can_send  # noqa: WPS433

    url = f"{base_url.rstrip('/')}/app"
    for channel in channels_for(store, to_email, "mention"):
        try:
            assert_can_send(channel if channel == "email" else "slack")
            if channel == "email":
                from neo.domain import email_app  # noqa: WPS433
                email_app.AppOnlyGraphClient().send_mail(
                    to=[to_email],
                    subject=f"{_brand()} change request from {requester}",
                    body_html=(
                        f"<p><b>{_html.escape(requester)}</b> asked for a change to {_brand()} "
                        f"(<code>{request_id}</code>):</p>"
                        f"<p>{_html.escape(summary)}</p>"
                        f"<p>Review it under Settings &rarr; {_brand()} updates: "
                        f'<a href="{url}">Open {_brand()}</a></p>'
                    ),
                )
            else:
                from neo.channels.slack import slack_api  # noqa: WPS433
                slack_api.send_dm(
                    to_email,
                    f"*{_brand()} change request* `{request_id}` from {requester}:\n"
                    f"{summary}\n\nReview it in the app under Settings → "
                    f"{_brand()} updates: {url}",
                )
            log.info("change-request: notified %s about %s via %s",
                     to_email, request_id, channel)
            return channel
        except Exception as e:  # noqa: BLE001 — try the next channel
            log.warning("change-request: %s via %s failed: %s",
                        to_email, channel, e)
    log.warning("change-request: NO channel available for %s — %s will not "
                "hear about %s", to_email, to_email, request_id)
    return None


def notify_auth_outage(store: Any, *, to_email: str, detail: str) -> str | None:
    """Tell a super admin the box's Claude auth is BROKEN and needs them.

    Fired by the promotion gate when the live-SDK tests fail with an auth
    signature (see neo/tests/integration/_util.AUTH_OUTAGE_MARKER):
    with the org ANTHROPIC_API_KEY auto-resolved for every run, an auth
    failure means the credential itself is dead — every gate will refuse
    until a human runs `claude setup-token` or restores the key. Skipping
    the tests instead of raising this alarm would leave the
    refusals unexplained; the admin is told when re-auth is needed. Bell row always; email/Slack via channels_for.
    """
    from neo.core.env_guard import assert_can_send  # noqa: WPS433

    persist_inapp(store, to_email=to_email, kind="blocked",
                  title=f"{_brand()} gate blocked: Claude re-auth needed",
                  body=detail, ref="auth-outage")
    cure = ("Run `claude setup-token` on the box (or restore "
            "ANTHROPIC_API_KEY in the instance env file). Until then the promotion "
            "gate refuses every branch.")
    for channel in channels_for(store, to_email, "mention"):
        try:
            assert_can_send(channel if channel == "email" else "slack")
            if channel == "email":
                from neo.domain import email_app  # noqa: WPS433
                email_app.AppOnlyGraphClient().send_mail(
                    to=[to_email],
                    subject=f"{_brand()} needs a Claude re-auth — promotion gate blocked",
                    body_html=f"<p>{_html.escape(detail)}</p><p>{cure}</p>",
                )
            else:
                from neo.channels.slack import slack_api  # noqa: WPS433
                slack_api.send_dm(
                    to_email,
                    f":rotating_light: *{_brand()} needs a Claude re-auth* — "
                    f"{detail}\n{cure}",
                )
            log.error("auth-outage: notified %s via %s", to_email, channel)
            return channel
        except Exception as e:  # noqa: BLE001 — try the next channel
            log.warning("auth-outage: %s via %s failed: %s", to_email, channel, e)
    log.warning("auth-outage: NO channel available for %s", to_email)
    return None


def notify_guard_breach(store, *, to_email: str, requester: str | None,
                        task_number, changes: list[str]) -> str | None:
    """Tell a super admin that something Neo owns changed during a GUARDED
    turn — the tripwire in runner._guard_tripwire.

    This is the alarm, not the lock. It fires on drift regardless of HOW the
    drift happened, so it can also catch a concurrent promotion; the message
    says so rather than accusing anyone.
    """
    from neo.core.env_guard import assert_can_send  # noqa: WPS433

    what = "; ".join(changes)
    for channel in channels_for(store, to_email, "mention"):
        try:
            assert_can_send(channel if channel == "email" else "slack")
            if channel == "email":
                from neo.domain import email_app  # noqa: WPS433
                email_app.AppOnlyGraphClient().send_mail(
                    to=[to_email],
                    subject=f"{_brand()} guard tripwire: {_brand()}'s own files changed",
                    body_html=(
                        f"<p>During task <b>#{task_number}</b> (requester "
                        f"<b>{_html.escape(requester or 'unknown')}</b>, who is NOT a super "
                        f"admin), this changed:</p><p>{_html.escape(what)}</p>"
                        "<p>If a promotion was running at the same time this "
                        "is expected. Otherwise it is a guard escape worth "
                        "reading the turn for.</p>"
                    ),
                )
            else:
                from neo.channels.slack import slack_api  # noqa: WPS433
                slack_api.send_dm(
                    to_email,
                    f":rotating_light: *{_brand()} guard tripwire* — during task "
                    f"#{task_number} (requester {requester or 'unknown'}, not "
                    f"a super admin): {what}\nIf a promotion was running at "
                    f"the same time this is expected; otherwise read that turn.",
                )
            log.error("tripwire: notified %s via %s (task=%s)", to_email,
                      channel, task_number)
            return channel
        except Exception as e:  # noqa: BLE001 — try the next channel
            log.warning("tripwire: %s via %s failed: %s", to_email, channel, e)
    return None


def find_mentions(body: str, candidates: dict[str, str]) -> list[str]:
    """Emails of the users @mentioned in ``body``.

    ``candidates`` maps email -> display name (task participants + org
    users). Deliberately conservative: an @token matches on the full email,
    the email's local part, the first name, or the full name with the space
    dropped or kept — and a FIRST-NAME match must be unambiguous among the
    candidates, or nobody is notified (wrongly pinging the wrong person is
    worse than missing a ping).
    """
    import re
    hits: set[str] = set()
    tokens = re.findall(r"@([A-Za-z0-9._-]+(?:\s+[A-Z][A-Za-z'-]+)?)", body or "")
    for raw in tokens:
        t = raw.strip().lower()
        t_first = t.split()[0] if t else ""
        first_matches: list[str] = []
        for email, name in candidates.items():
            e = email.lower()
            n = (name or "").strip().lower()
            local = e.split("@")[0]
            if t in (e, local) or (n and t == n) or (n and t == n.replace(" ", ".")):
                hits.add(email)
                break
            if n and t_first and t_first == n.split()[0]:
                first_matches.append(email)
        else:
            if len(first_matches) == 1:
                hits.add(first_matches[0])
    return sorted(hits)
