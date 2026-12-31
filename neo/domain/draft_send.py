"""Shared draft dispatch for the web app's approve-card Send button.

A draft-card (kind='draft' row, ``draft_meta_json``) is turned into an actual
send here, dispatched by the draft's ``type``. This is the SINGLE outbound path
the web Send button uses (``_send_task_draft`` in the web app → ``bot.send_draft``).

Why this exists: sending a Slack message to a THIRD PARTY is an irreversible,
outward-facing action. The honed rule (see ``shared_prompts`` email policy) is
that Neo never fires those on a guess — it drafts, and a human approves. This
module is the approve→send half for Slack, mirroring the email draft-only
discipline. Nothing is sent until Avery taps Send.

Kept dependency-light (no slack_bolt) so ``bot.py`` can re-export ``send_draft``
without dragging the whole Slack app into the web app's import graph.
"""
from __future__ import annotations


def _neo_oc():
    """org_config, importable from both the repo root and neo/core on sys.path
    (deployment identity: owner, mailbox, domains, public URL)."""
    from neo.core import org_config
    return org_config

import hashlib
import json
import logging
import re
from neo.core import paths as _neo_paths  # instance layout (NEO_DATA)

from neo.core.env_guard import assert_can_send

log = logging.getLogger("neo.draft_send")


class DraftSendError(Exception):
    """Raised when a draft can't be sent — surfaced to the UI as the failure.

    ``connect_slug`` (optional): set when the failure means "the requester's
    credential for <slug> is missing/expired/not-theirs" — the web layer then
    renders a one-tap CONNECT CARD for that integration instead of a dead-end
    error: a correct refusal should still offer the way to fix it.

    ``refused``: the card itself cannot go out as it is, so trying again
    changes nothing. A planned send is then called off, and says so."""

    def __init__(self, message: str, *, connect_slug: str | None = None,
                 refused: bool = False):
        super().__init__(message)
        self.connect_slug = connect_slug
        self.refused = refused


SEEN = "_files_seen"


def file_marks(rows) -> list[list]:
    """What identifies each file on a draft: the mailbox's own id (or, for a
    Google draft, a digest of the bytes), the name and the size."""
    return sorted([str(r.get("mark") or r.get("id") or ""), str(r.get("name") or "attachment"),
                   int(r.get("size") or 0)] for r in rows or [])


def _same_files(meta: dict, rows) -> None:
    """Refuse a draft whose files are not the ones the person was shown."""
    if SEEN not in meta:
        return  # a caller that never showed a card (it has no files to compare)
    now, seen = file_marks(rows), sorted(list(x) for x in meta[SEEN] or [])
    if now != seen:
        names = ", ".join(m[1] for m in now if m not in seen) or "a file was removed"
        raise DraftSendError(
            "Nothing was sent. The files on this draft are not the ones you were shown "
            f"({names}). Look at the card again in Neo, then press Send.", refused=True)


def _in_the_text(f: dict) -> bool:
    """A picture shown inside the mail's text; every other file has a chip."""
    return bool(f.get("isInline")) and str(f.get("contentType") or "").lower().startswith("image/")


def _only_these_people(meta: dict, on_draft: list) -> None:
    """Refuse a draft that would reach, or send replies to, someone the card does not name."""
    from email.utils import getaddresses
    card = {a.strip().lower() for k in ("to", "cc", "bcc") for _n, a in getaddresses(
        [str(x) for x in _addresses(meta.get(k))])}
    extra = sorted({a.strip().lower() for _n, a in getaddresses([str(x) for x in on_draft if x])}
                   - card - {""})
    own = (meta.get("_sender_email") or "").strip().lower()
    extra = [a for a in extra if a != own]
    if extra:
        raise DraftSendError(
            "Nothing was sent. The draft also goes to, or sends replies to, "
            f"{', '.join(extra)}, and the card does not show that. "
            "Add them on the card or remove them from the draft, then press Send.",
            refused=True)


def _graph_draft_now(g, draft_id: str) -> tuple[dict, list]:
    """(the draft, its files) as the mailbox holds them. Raises when unreadable."""
    import urllib.parse as _u
    at = f"/me/messages/{_u.quote(draft_id, safe='')}"
    msg = g._graph_call(
        "GET", at + "?$select=isDraft,subject,toRecipients,ccRecipients,bccRecipients,replyTo") or {}
    got = g._graph_call("GET", at + "/attachments?$select=id,name,contentType,size,isInline&$top=200") or {}
    if "value" not in got or got.get("@odata.nextLink"):
        raise DraftSendError("Nothing was sent. The files on this draft could not be read.")
    return msg, got["value"]


def _meta(draft: dict) -> dict:
    raw = draft.get("draft_meta_json") or "{}"
    try:
        m = json.loads(raw)
    except (ValueError, TypeError):
        m = {}
    return m if isinstance(m, dict) else {}


def resolve_send_as(meta: dict) -> str:
    """THE single rule for email send identity — must match the card's From
    selector (EditableEmailDraftCard.asSendAs) EXACTLY:

        send_as == "echo"  -> "echo"   (From: the assistant mailbox)
        anything else/unset -> "user"  (From: the requester)

    The card shows "You" for everything except an explicit "echo", so the send
    MUST do the same or the From line would be wrong.
    One function, used by every send path — no per-type or per-path defaults.

    EXACT match on "echo" (no strip/lower) to be byte-identical to the shipped
    card's asSendAs(); every writer stores a clean lowercase "echo"/"user"."""
    return "echo" if meta.get("send_as") == "echo" else "user"


def _as_list(value) -> list:
    """Coerce a recipient field to a list of address strings. Drafts persist
    ``to``/``cc`` as a SCALAR string for single-recipient replies; the send
    helpers below do ``for a in meta['to']`` which, on a bare string, iterates
    CHARACTERS and sends to garbage addresses. Always normalize first."""
    if value is None:
        return []
    if isinstance(value, str):
        return [s.strip() for s in value.split(",") if s.strip()]
    if isinstance(value, dict):
        s = str(value.get("email") or value.get("name") or "").strip()
        return [s] if s else []
    if isinstance(value, (list, tuple)):
        out = []
        for v in value:
            if isinstance(v, dict):
                s = str(v.get("email") or v.get("name") or "").strip()
            else:
                s = str(v).strip()
            if s:
                out.append(s)
        return out
    s = str(value).strip()
    return [s] if s else []


def _addresses(value) -> list:
    """The bare addresses of a recipient field, as a mailbox wants them:
    'Jordan <j@example.com>' is j@example.com, and a comma inside a quoted name splits
    nothing. A field that cannot be read that way is left as it is."""
    from email.utils import getaddresses
    whole = [value] if isinstance(value, str) else _as_list(value)
    found = [a.strip() for _n, a in getaddresses(whole)]
    return found if found and all("@" in a for a in found) else _as_list(value)


def _viewer_body(task: dict, draft: dict, clicker: str) -> str | None:
    """This clicker's own version of the draft body, if one was materialized.

    Advisory: any failure returns None and the shared body is used, because a
    send must not be lost over a cache row. See ``neo/web/draft_voice.py`` for
    why the per-viewer body exists at all.
    """
    tn = task.get("task_number") or _meta(draft).get("task_number")
    did = draft.get("draft_id") or _meta(draft).get("draft_id")
    if not (tn and did and clicker):
        return None
    try:
        from pathlib import Path as _P
        from neo.core.paths import state_db_path
        from neo.core.storage import Store  # noqa: WPS433 — local, keeps import cost off idle paths
        db = state_db_path()
        row = Store.system(
            _P(db), reason="draft send: this clicker's materialized body",
        ).get_draft_materialization(int(tn), str(did), clicker)
    except Exception:  # noqa: BLE001
        return None
    made_from = (row or {}).get("source_hash")
    if made_from and made_from != Store.draft_body_hash(_meta(draft).get("body")):
        return None  # written from an older text: nobody was shown this one
    return (row or {}).get("body") or None


def _user_footer(meta: dict) -> str:
    """The sender's per-provider email footer for this card, "" if none or if
    the card sends as Neo. Advisory: a settings read must never block a send."""
    try:
        from neo.domain.email_footer import footer_for_meta
        return footer_for_meta(meta)
    except Exception as e:  # noqa: BLE001
        log.warning("email footer lookup failed: %s", e)
        return ""


def send_draft(*, task: dict, draft: dict, sender_email: str | None = None) -> None:
    """Dispatch an approved draft by type. Raises DraftSendError on failure.

    Signature matches the mockable seam the web app's ``_send_task_draft`` expects
    (``bot.send_draft(task=..., draft=...)``).

    ``sender_email`` is WHO TAPPED SEND, and it wins. A card goes out as the
    person who approved it, never as the thread's owner.

    Until now ``_sender_email`` was the task OWNER, so a teammate — or a
    guest — tapping Send on a card in the owner's thread transmitted from
    the owner's mailbox using the owner's delegated token. The choke point underneath
    was already right: ``_delegated_token_path`` resolves the sender's OWN
    ms_graph credential through ``connections.credentials_for`` and accepts
    only ``source == "own"``, refusing to fall back to anyone else's token.
    It was simply being handed the wrong identity. Feeding it the clicker
    makes the two reachable outcomes "send as yourself" and "send as Neo",
    which is the whole rule.

    None (a surface with no session identity — Slack, voice, the legacy
    callers) keeps the previous owner-based behavior.
    """
    assert_can_send("draft")
    # The files this person was shown. Only the service says so
    # (tasks._send_task_draft): a card is written by a turn.
    meta = {k: v for k, v in _meta(draft).items() if k != SEEN}
    if SEEN in draft:
        meta[SEEN] = draft[SEEN]
    # Carry the task identity so channel sends can link the web thread back
    # (multiplayer footer) and send-as-user paths resolve the
    # right person's mailbox token (see _delegated_token_path).
    if task.get("task_number") and not meta.get("task_number"):
        meta["task_number"] = task.get("task_number")
    clicker = (sender_email or "").strip().lower()
    if clicker:
        # The clicker OVERRIDES a stored _sender_email: a card drafted for the
        # owner must not transmit as the owner just because the draft row says
        # so. That stored value is a default for the no-identity surfaces.
        meta = {**meta, "_sender_email": clicker}
        # WHAT THEY READ IS WHAT SENDS. A card in a shared thread renders in
        # the viewer's own voice (neo/web/draft_voice.py writes that body down
        # per viewer at render time); sending the shared proposal instead would
        # transmit text this person never saw, in a first person that isn't
        # theirs. Absent a materialization -- a surface that never rendered one,
        # an older card -- the canonical body stands.
        _mine = _viewer_body(task, draft, clicker)
        if _mine:
            meta = {**meta, "body": _mine}
    elif not (meta.get("_sender_email") or "").strip():
        # A stored EMPTY sender is no sender: it means the task owner, never
        # "the instance's primary user" downstream (multi-user phase 2).
        meta = {**meta, "_sender_email": (task.get("owner_email") or "")}
    dtype = (meta.get("type") or "email").lower()
    if dtype == "slack":
        _send_slack(meta)
        return
    if dtype in ("email", "email_reply"):
        # In-app send is enabled (Avery opted in). A plain web-composer
        # 'email' draft is consented AS-YOU on the card (the Send confirm shows
        # "goes out as you <you@>"), and the requester's delegated Graph token already
        # carries Mail.Send — so default it to the delegated (send-as-user) path.
        # Explicit 'email_reply' drafts keep whatever send_as they carry (the
        # requester-gated flow uses echo@ app-only), so only fill the blank.
        if dtype == "email" and not meta.get("send_as"):
            meta = {**meta, "send_as": "user"}
        _send_email_reply(meta)
        return
    if dtype in ("calendar", "meeting", "invite", "event"):
        _send_calendar(meta)
        return
    if dtype in ("social_delete", "social-delete"):
        _send_social_delete(meta)
        return
    if dtype == "imessage":
        _send_imessage(meta)
        return
    if dtype == "cart":
        _send_cart(meta)
        return
    if dtype == "access_request":
        # The resource OWNER's Approve (neo/domain/access_requests.py). Scope
        # is the card's ("run" unless the owner picked a standing share); the
        # requesting task is woken by the access-request sweep.
        from neo.domain import access_requests as _ar
        try:
            _ar.decide(str(meta.get("request_id") or ""), clicker=clicker or None,
                       decision="approve", scope=meta.get("scope") or "run")
        except _ar.AccessRequestError as e:
            raise DraftSendError(str(e)) from e
        except PermissionError as e:
            raise DraftSendError("Only the owner can approve this.") from e
        return
    if dtype == "share":
        # The SHARER's tap, and only theirs (neo/domain/share_cards.py). The
        # owner fallback above is deliberately not good enough: a surface with
        # no clicker identity cannot approve a share.
        from neo.domain import share_cards
        try:
            share_cards.execute(meta, clicker or None, asked_at=draft.get("created_at"))
        except share_cards.ShareCardError as e:
            raise DraftSendError(str(e)) from e
        except PermissionError as e:
            raise DraftSendError("Only the owner can share this.") from e
        return
    if dtype == "schedule":
        # A schedule card is booked by PICKING a slot (POST
        # /api/tasks/{n}/schedule/{row}/book), never by a bare Send. Slack no
        # longer renders a Send on one; this covers older cards still live.
        raise DraftSendError(
            "A proposed-times card is booked by picking a slot — open the "
            "card in the app and tap the time you want."
        )
    raise DraftSendError(
        f"Sending '{dtype}' drafts from the web app isn't supported yet."
    )


def _send_imessage(meta: dict) -> None:
    """Queue an approved iMessage for the desktop bridge to deliver via
    Messages.app. This is the ONLY brain-reachable path that texts a third
    party — inbound texts never auto-reply; Avery's Send tap on the card is
    the authorization (mirrors the Slack outbound policy)."""
    body = _plain_text(str(meta.get("body") or ""))
    if not body.strip():
        raise DraftSendError("iMessage draft has an empty body.")
    from neo.domain import imessages  # lazy: the iMessage store/outbox (desktop bridge drains it)

    denied = imessages.send_denial(meta.get("_sender_email"))
    if denied:
        raise DraftSendError(denied)
    # The same reading the card draws its destination from.
    chat_guid, handle = imessages.destination(meta)
    if not (chat_guid or handle):
        raise DraftSendError(
            "This text names no phone number, email address or conversation to "
            "send to, so nothing was sent."
        )
    row_id = imessages.queue_outbound(
        body=body, chat_guid=chat_guid or None, handle=handle or None,
    )
    log.info("imessage draft queued outbox_id=%s handle=%s chat=%s",
             row_id, handle, chat_guid)


def _plain_text(body: str) -> str:
    """Coerce a draft body to PLAIN TEXT before send. Neo (or an older stored
    draft) may carry HTML (<br>, <p>); left as-is, _text_to_html would escape it
    to literal '&lt;br&gt;' in the delivered mail. Convert breaks to
    newlines and strip tags."""
    if not body:
        return body or ""
    import re
    import html as _html
    s = re.sub(r"(?i)<\s*br\s*/?>", "\n", str(body))
    s = re.sub(r"(?i)</\s*p\s*>", "\n\n", s)
    s = re.sub(r"(?i)<\s*p[^>]*>", "", s)
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\n{3,}", "\n\n", _html.unescape(s)).strip()


def _text_to_html(text: str) -> str:
    """Plain/markdown body → HTML for the sent mail. Escapes first (safe), then
    turns markdown [label](url) AND bare URLs into real <a> anchors so the
    delivered email has working hyperlinks (the card carries links as markdown;
    a plain escape would send dead link text)."""
    import html as _html
    import re

    escaped = _html.escape(text or "")

    def _repl(m: "re.Match") -> str:
        if m.group(1) is not None:  # markdown [label](url)
            return f'<a href="{m.group(2)}">{m.group(1)}</a>'
        u = m.group(3)  # bare url — trim trailing punctuation / unbalanced ')'
        tail = ""
        while u and (u[-1] in ".,;:!?" or (u[-1] == ")" and u.count("(") < u.count(")"))):
            tail = u[-1] + tail
            u = u[:-1]
        return f'<a href="{u}">{u}</a>{tail}'

    # Markdown URLs tolerate BALANCED parens (SharePoint paths carry literal
    # ones); [^)\s]+ truncated the href at the first ')' (gotcha).
    # Keep in lockstep with ms_graph.plain_to_html.
    linked = re.sub(
        # mailto: only with a well-formed address (Outlook @mentions are
        # mailto anchors; they mirror to [@Name](mailto:...) and were sent
        # back as literal markdown). Never javascript: etc.
        r"\[([^\]\n]+)\]\((https?://[^()\s]*(?:\([^()\s]*\)[^()\s]*)*"
        r"|mailto:[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,})\)"
        r"|(https?://[^\s<]+)",
        _repl,
        escaped,
    )
    return linked.replace("\n", "<br>")


def _norm_subject(s) -> str:
    """Normalize a subject for thread matching: strip leading Re:/Fw:/Fwd:
    prefixes (repeated) and lowercase. '' if empty."""
    import re
    if not s:
        return ""
    out = str(s).strip()
    while True:
        stripped = re.sub(r"^(re|fw|fwd)\s*:\s*", "", out, flags=re.I)
        if stripped == out:
            break
        out = stripped
    return out.strip().lower()


# Timezone-abbreviation → IANA name. Covers the US zones Neo drafts in; both
# the standard/daylight forms map to the same IANA zone (it resolves DST).
_TZ_ABBREV = {
    "PT": "America/Los_Angeles", "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles",
    "MT": "America/Denver", "MST": "America/Denver", "MDT": "America/Denver",
    "CT": "America/Chicago", "CST": "America/Chicago", "CDT": "America/Chicago",
    "ET": "America/New_York", "EST": "America/New_York", "EDT": "America/New_York",
}


def _parse_when(date_s: str, time_s: str):
    """Parse a draft's ``date`` ('2026-07-14') + ``time`` ('10:00 CT' / '2 PM ET'
    / '15:00') into (start_iso 'YYYY-MM-DDTHH:MM:SS', iana_timezone). Defaults to
    Pacific when no zone is given. Raises DraftSendError on an unparseable date."""
    import re

    date_s = (date_s or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_s):
        raise DraftSendError(f"Calendar invite has an unusable date: {date_s!r}")

    t = (time_s or "").strip().upper()
    # Pull off a trailing timezone abbreviation if present.
    tz = "America/Los_Angeles"
    m = re.search(r"\b([PMCE][SD]?T)\b\s*$", t)
    if m:
        tz = _TZ_ABBREV.get(m.group(1), tz)
        t = t[: m.start()].strip()
    # Time: HH[:MM] with optional AM/PM.
    hh, mm = 9, 0
    tm = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?$", t)
    if tm:
        hh = int(tm.group(1))
        mm = int(tm.group(2) or 0)
        ap = tm.group(3)
        if ap == "PM" and hh < 12:
            hh += 12
        elif ap == "AM" and hh == 12:
            hh = 0
    return f"{date_s}T{hh:02d}:{mm:02d}:00", tz


# The video links an invitation can carry; a card that names none gets the first,
# which is the one it shows selected.
VIDEO_KINDS = ("teams", "meet")


def _send_calendar(meta: dict) -> None:
    """Create a calendar event with attendees — Graph emails the invites — from
    Avery's own calendar (delegated). The card was web-only until now (its
    draft_id is a local slug, not a provider id), so sending = create the event.
    """
    # The calendar card draws these same facts, so what it shows is what is sent.
    from neo.core.card_view import event_facts
    facts = event_facts(meta, VIDEO_KINDS)
    if facts["problem"]:
        raise DraftSendError(
            f"The invitation was not sent: {facts['problem']}.", refused=True)
    title, dur = facts["title"], facts["minutes"]
    attendees = [p["address"] for p in facts["attendees"]]

    start_iso, tz = _parse_when(meta.get("date"), meta.get("time"))
    from datetime import datetime, timedelta
    end_iso = (datetime.fromisoformat(start_iso) + timedelta(minutes=dur)).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )

    # Both calendars read this as HTML: escaped, so the words on the card arrive
    # as those words.
    body = _text_to_html(facts["text"])
    location = facts["location"]

    # Which video link (if any) to attach. The card's `video_provider` selector
    # drives this: one of VIDEO_KINDS, or "none".
    vp = facts["video"]

    sender = (meta.get("_sender_email") or "").strip().lower()
    primary = _neo_oc().primary_user_email().strip().lower()
    if vp == "meet":
        # The Meet path books on the PRIMARY user's Google calendar. Anyone
        # else would be sending an invite from someone else's calendar.
        if sender != primary and not _failopen():
            raise DraftSendError(
                f"Google Meet invites can only be sent from the instance "
                f"owner's calendar right now, not {sender or 'an unknown sender'}. "
                f"Switch the card's video link to Teams or none.")
        _create_google_meet_event(
            title=title, start_iso=start_iso, end_iso=end_iso, tz=tz,
            attendees=attendees, body=body, location=location,
        )
        return

    # Teams (or no link) via the SENDER's own delegated M365 calendar.
    _tp = _delegated_token_path(meta)
    try:
        from neo.domain import ms_graph  # lazy: delegated Graph client
        g = ms_graph.GraphClient(token_path=_tp) if _tp else ms_graph.GraphClient()
        g.create_event(
            subject=title,
            start=start_iso,
            end=end_iso,
            attendees=attendees,
            body=(body or None),
            location=(location or None),
            time_zone=tz,
            is_online_meeting=(vp == "teams"),
        )
    except DraftSendError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DraftSendError(
            f"Couldn't send the calendar invite — check your Microsoft sign-in: {e}"
        ) from e


def _create_google_meet_event(*, title, start_iso, end_iso, tz, attendees, body, location):
    """Create a Google Calendar event WITH a Google Meet link and email invites
    (from Avery's Google Workspace calendar). Used when the card's video_provider
    is 'meet'. Raises DraftSendError with a clear message if Google Calendar
    isn't connected with calendar scope."""
    import json as _json
    import uuid as _uuid
    from pathlib import Path as _Path

    from neo.core.paths import creds_dir as _neo_creds_dir
    creds_dir = _neo_creds_dir()
    try:
        tok = _json.loads((creds_dir / "oauth_tokens_gmail.json").read_text())
        cli = _json.loads((creds_dir / "oauth_client.json").read_text())["installed"]
    except Exception as e:  # noqa: BLE001
        raise DraftSendError(
            "Google Meet needs Google Calendar connected — couldn't read the "
            f"Google token: {e}"
        ) from e
    scopes = (tok.get("scope") or "").split()
    if not any("calendar" in s for s in scopes):
        raise DraftSendError(
            "Google Calendar is connected but without calendar scope, so a Meet "
            "link can't be created. Reconnect Google with calendar access, or "
            "pick Microsoft Teams instead."
        )
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        creds = Credentials(
            token=tok["access_token"], refresh_token=tok.get("refresh_token"),
            token_uri=cli["token_uri"], client_id=cli["client_id"],
            client_secret=cli["client_secret"], scopes=scopes,
        )
        svc = build("calendar", "v3", credentials=creds, cache_discovery=False)
        event = {
            "summary": title,
            "start": {"dateTime": start_iso, "timeZone": tz},
            "end": {"dateTime": end_iso, "timeZone": tz},
            "attendees": [{"email": a} for a in attendees if a],
            "conferenceData": {
                "createRequest": {
                    "requestId": _uuid.uuid4().hex,
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                }
            },
        }
        if body:
            event["description"] = body
        if location:
            event["location"] = location
        svc.events().insert(
            calendarId="primary", body=event,
            conferenceDataVersion=1, sendUpdates="all",
        ).execute()
    except DraftSendError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DraftSendError(f"Couldn't create the Google Meet invite: {e}") from e


def _failopen() -> bool:
    try:
        from neo.core import connections as _c
        return bool(_c.failopen_enabled())
    except Exception:  # noqa: BLE001 — no switch readable = closed
        return False


def _delegated_token_path(meta: dict):
    """Resolve WHOSE delegated mailbox a send-as-user email goes out from.

    send_as='user' means "send from the human who owns this task." Returns:
      * None  → the primary user (Avery): use ms_graph's DEFAULT_TOKEN_PATH.
      * Path  → a non-primary user who has their OWN connected mailbox.
    Raises DraftSendError for a non-primary sender with NO own mailbox — we must
    NEVER fall back to the primary user's token there, or a teammate's send would
    go out AS Avery (impersonation — the review swarm's CRITICAL finding).
    """
    import os as _os
    sender = (meta.get("_sender_email") or "").strip().lower()
    primary = _neo_oc().primary_user_email().strip().lower()
    if not sender:
        # Phase I-0 telemetry (docs/IDENTITY_V2_PLAN.md): an OWNERLESS task
        # silently means "send from the primary user" here. Storage stamps
        # owner_email on creation, so an empty sender is a corruption signal
        # rather than a normal case — but Phase I-1 only gets to raise on it
        # once we have seen whether anything real depends on it. Record and
        # keep today's behaviour.
        try:
            from neo.core import connections as _c
            _c.log_principal_failopen(
                "draft_send._delegated_token_path", person=sender,
                app="ms_graph", task_number=meta.get("task_number"))
        except Exception:  # noqa: BLE001 — telemetry never breaks a send
            pass
        if not _failopen():
            # Multi-user phase 2: no sender is not "the primary user".
            raise DraftSendError(
                "Can't tell whose mailbox this goes out from (the card has no "
                "sender). Reopen the card and tap Send again.")
        return None  # NEO_PRINCIPAL_FAILOPEN=1 rollback: primary → default token
    if sender == primary:
        return None  # primary → default token
    # THE choke point (Rule 2): the sender's OWN delegated mailbox credential
    # or nothing. credentials_for only ever returns source="own" for the
    # personal leg, so a teammate can never ride another person's mailbox.
    try:
        from neo.core import connections as _conn
        grant = _conn.credentials_for(
            sender, "ms_graph",
            action="email_send_as_user", task_number=meta.get("task_number"),
        )
    except Exception:  # noqa: BLE001 — connections layer unavailable
        grant = None
    if grant and grant.source == "own" and grant.token_path:
        return grant.token_path
    raise DraftSendError(
        f"Can't send this as {sender} — that account has no Microsoft mailbox "
        f"connected. Connect it below, or send it as Neo instead.",
        connect_slug="ms_graph",
    )


def _gmail_client(meta: dict, slug: str):
    """Build a Gmail API client for the task owner's OWN connected Google
    account named by the card's ``send_via`` (a connection slug, e.g.
    ``google_personal``). Own connection only — a borrowed teammate's
    token would send AS that teammate (same impersonation rule as
    _delegated_token_path), so there is deliberately no borrow fallback."""
    import json as _json

    from neo.core import connections as _conn

    sender = (meta.get("_sender_email") or "").strip().lower() or None
    if sender is None and not _failopen():
        # Multi-user phase 2: None here would resolve to the primary user's
        # Google files. No sender, no account.
        raise DraftSendError(
            f"Can't tell whose Google account ({slug}) to send from — the card "
            f"has no sender. Reopen the card and tap Send again.")
    fp = _conn.flag_path(sender, slug)
    if fp is not None and not fp.exists():
        raise DraftSendError(
            f"That Google account ({slug}) is disabled — enable it under "
            f"Settings → Integrations, or switch the card's From to Neo."
        )
    tp = _conn.token_path(sender, slug)
    if not tp.exists():
        raise DraftSendError(
            f"Can't send from that Google account — {slug} isn't connected "
            f"for {sender or 'the task owner'}. Connect it below, or switch "
            f"the card's From to Neo.",
            connect_slug=slug,
        )
    tok = _json.loads(tp.read_text())
    # Refresh must use the client that ISSUED the refresh_token — it's embedded
    # in the token file; oauth_client.json is only a legacy-token fallback.
    cli = {}
    if not (tok.get("client_id") and tok.get("client_secret")):
        try:
            raw = _json.loads((tp.parent / "oauth_client.json").read_text())
            cli = raw.get("installed") or raw.get("web") or {}
        except Exception:  # noqa: BLE001 — fall through to token-only fields
            cli = {}
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials(
        token=tok.get("access_token"),
        refresh_token=tok.get("refresh_token"),
        token_uri=tok.get("token_uri") or cli.get("token_uri")
        or "https://oauth2.googleapis.com/token",
        client_id=tok.get("client_id") or cli.get("client_id"),
        client_secret=tok.get("client_secret") or cli.get("client_secret"),
        scopes=(tok.get("scope") or "").split() or None,
    )
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _gmail_fetch_draft(svc, draft_id: str) -> dict:
    """The REAL Gmail draft, parsed: text, headers, and — critically — its
    attachment MIME parts, kept as parts so they can be re-attached verbatim.

    Exists because the send/update paths used to rebuild the message from the
    card's text alone and ``drafts().update`` REPLACES the whole MIME — every
    attachment on the real draft was silently destroyed in the moment before
    sending."""
    import base64 as _b64
    import email as _email
    from email import policy as _policy

    d = svc.users().drafts().get(userId="me", id=draft_id, format="raw").execute()
    msg_meta = (d or {}).get("message") or {}
    raw = msg_meta.get("raw") or ""
    msg = _email.message_from_bytes(
        _b64.urlsafe_b64decode(raw.encode()), policy=_policy.default)

    text = ""
    html = ""
    attachments = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        fname = part.get_filename()
        cd = str(part.get("Content-Disposition") or "")
        if fname or cd.lower().startswith("attachment"):
            attachments.append(part)
        elif part.get_content_type() == "text/plain" and not text:
            try:
                text = part.get_content()
            except Exception:  # noqa: BLE001
                text = part.get_payload(decode=True).decode("utf-8", "replace")
        elif part.get_content_type() == "text/html" and not html:
            # Kept so a sent card shows the tables/lists that went out.
            try:
                html = part.get_content()
            except Exception:  # noqa: BLE001
                html = part.get_payload(decode=True).decode("utf-8", "replace")
    if not text and not msg.is_multipart():
        try:
            text = msg.get_content()
        except Exception:  # noqa: BLE001
            text = ""

    headers = {}
    for h in ("In-Reply-To", "References", "Subject", "To", "Cc", "Bcc", "Reply-To"):
        if msg.get(h):
            headers[h] = str(msg.get(h))
    return {
        "threadId": msg_meta.get("threadId"),
        "text": (text or "").strip(),
        "html": html or "",
        "headers": headers,
        "attachment_parts": attachments,
        "attachments": [
            {
                # Index into this draft's parts — the download route re-fetches
                # and pulls the Nth part. Stable while the draft is unchanged
                # (the card re-renders ids on every ~5s poll anyway).
                "id": f"gmail:{i}",
                "name": p.get_filename() or "attachment",
                "size": len(p.get_payload(decode=True) or b""),
                "mark": hashlib.sha256(p.get_payload(decode=True) or b"").hexdigest()[:24],
                "contentType": p.get_content_type(),
                "inline": str(p.get("Content-Disposition") or "").lower()
                          .startswith("inline"),
            }
            for i, p in enumerate(attachments)
        ],
    }


def gmail_attachment_content(meta: dict, att_id: str):
    """(name, content_type, bytes) for a Gmail draft attachment chip.

    att_id is the "gmail:<index>" the card carries; we re-fetch the draft and
    return the Nth attachment part. Raises KeyError if the index is stale
    (draft changed) so the route can 404 cleanly.
    """
    slug = str(meta.get("send_via") or "").strip()
    draft_id = str(meta.get("draft_id") or "").strip()
    svc = _gmail_client(meta, slug)
    fetched = _gmail_fetch_draft(svc, draft_id)
    parts = fetched.get("attachment_parts") or []
    try:
        idx = int(str(att_id).split(":", 1)[1])
        part = parts[idx]
    except (ValueError, IndexError):
        raise KeyError(att_id)
    payload = part.get_payload(decode=True) or b""
    return (part.get_filename() or "attachment",
            part.get_content_type() or "application/octet-stream",
            payload)


def _gmail_compose(*, body: str, subject: str | None, to: list, cc: list,
                   original: dict | None, footer: str = "",
                   html: str | None = None, bcc: list | None = None) -> dict:
    """Build the update/send payload, PRESERVING the original draft's
    attachments and reply-threading headers. Text+html alternative as before;
    when the original carries attachments the whole thing nests in
    multipart/mixed with the original parts re-attached verbatim."""
    import base64 as _b64
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    # ``footer`` = the sender's per-provider email footer (send time only;
    # card edits mirrored by gmail_update_draft never pass one).
    from neo.domain.email_footer import apply_footer, apply_footer_text
    alt = MIMEMultipart("alternative")
    # The plain part is read from the same rich body, so a mail program that
    # shows plain text shows the words the person approved, not another text.
    from neo.domain.email_html import html_to_text
    alt.attach(MIMEText(apply_footer_text(html_to_text(html) if html else body, footer), "plain"))
    # ``html`` = the card's pinned rich body (email_html.rich_html), sent
    # as-is instead of re-rendering the plain text — tables survive.
    alt.attach(MIMEText(apply_footer(html or _text_to_html(body), footer), "html"))

    parts = (original or {}).get("attachment_parts") or []
    msg = alt
    if parts:
        mixed = MIMEMultipart("mixed")
        mixed.attach(alt)
        for part in parts:
            mixed.attach(part)
        msg = mixed

    if to:
        msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    if subject:
        msg["Subject"] = str(subject)
    for h in ("In-Reply-To", "References"):
        v = ((original or {}).get("headers") or {}).get(h)
        if v:
            msg[h] = v
    payload = {"raw": _b64.urlsafe_b64encode(msg.as_bytes()).decode()}
    tid = (original or {}).get("threadId")
    if tid:
        payload["threadId"] = tid
    return payload


def gmail_update_draft(meta: dict, *, body=None, subject=None,
                       to=None, cc=None, html=None, bcc=None) -> dict:
    """Push a card edit onto the REAL Gmail draft, in place, bidirectionally.

    Pull-before-push (owner decision): the remote draft is fetched FIRST and
    any field the card did NOT edit keeps the REMOTE value — so editing the
    Cc on the card can never clobber a body the person polished in the Gmail app a
    minute earlier. Attachments always survive (they ride from the fetched
    original). Returns the post-update state {text, attachments} so the
    caller can mirror remote reality back onto the card row.
    """
    slug = str(meta.get("send_via") or "").strip()
    draft_id = str(meta.get("draft_id") or "").strip()
    if not slug or not draft_id:
        raise DraftSendError("Not a Gmail-backed draft.")
    svc = _gmail_client(meta, slug)
    original = _gmail_fetch_draft(svc, draft_id)

    new_body = body if body is not None else original["text"]
    new_subject = subject if subject is not None else (
        original["headers"].get("Subject") or meta.get("subject"))
    from neo.core.card_view import mail_list
    new_to = mail_list(to) if to is not None else mail_list(
        original["headers"].get("To") or meta.get("to"))
    new_cc = mail_list(cc) if cc is not None else mail_list(
        original["headers"].get("Cc") or meta.get("cc"))

    new_bcc = mail_list(bcc) if bcc is not None else mail_list(
        original["headers"].get("Bcc") or meta.get("bcc"))

    # ``html`` = a rich-body edit from the card, sanitized again
    # here so nothing outside the allowlist reaches the Gmail draft.
    if html:
        from neo.domain import email_html as _eh
        html = _eh.sanitize_html(html) or None
    payload = _gmail_compose(body=_plain_text(new_body or ""),
                             subject=new_subject, to=new_to, cc=new_cc,
                             original=original, html=html, bcc=new_bcc)
    svc.users().drafts().update(
        userId="me", id=draft_id, body={"message": payload}).execute()
    return {"text": new_body, "attachments": original["attachments"]}


def _gmail_account_email(meta: dict) -> str | None:
    """The connected Google account's own address (its token 'email' claim)."""
    try:
        import json as _json
        from neo.core import connections as _conn
        slug = str(meta.get("send_via") or "").strip()
        sender = (meta.get("_sender_email") or "").strip().lower() or None
        if sender is None:
            return None      # no sender = no account to read (never the primary's)
        tp = _conn.token_path(sender, slug)
        tok = _json.loads(tp.read_text())
        e = (tok.get("email") or tok.get("account") or "").strip().lower()
        return e or None
    except Exception:  # noqa: BLE001
        return None


def _plain_recipients(meta: dict) -> None:
    """Put the bare addresses the card shows into ``meta``, for every way a mail
    leaves. An entry that could be read as two different people stops the send."""
    from neo.core.card_view import mail_list, unreadable_people
    unclear = unreadable_people(meta.get("to"), meta.get("cc"), meta.get("bcc"))
    if unclear:
        raise DraftSendError(
            "Nothing was sent. It is not clear which address this is: "
            f"{', '.join(unclear)}. Remove it, add the plain address and press Send.",
            refused=True)
    for key in ("to", "cc", "bcc"):
        if meta.get(key) is not None:
            meta[key] = mail_list(meta[key])


def _send_gmail(meta: dict) -> None:
    """Send an email card whose From is a connected GOOGLE account (the card's
    ``send_via`` names the connection slug). Mirrors the ms_graph in-place
    path: WYSIWYG-sync the card's (possibly edited) content onto the real
    Gmail draft, then send THAT draft; a synthetic id composes fresh."""
    svc = _gmail_client(meta, str(meta.get("send_via") or "").strip())
    # Mark this as OURS. A reply draft inherits the counterparty's address in
    # meta.from from the source message, which made the card read "Received"
    # after we sent it. The sending account is the real
    # From — stamp it so the card classifies the message as sent, not received.
    _acct = _gmail_account_email(meta)
    if _acct:
        meta["from"] = _acct

    body = _plain_text((meta.get("body") or "").strip())
    if not body:
        raise DraftSendError("Email draft has no body to send.", refused=True)
    from neo.domain import email_html as _eh
    rich = _eh.rich_html(meta)  # None once the human edited the plain body
    to = _addresses(meta.get("to"))
    cc = _addresses(meta.get("cc"))

    draft_id = str(meta.get("draft_id") or "").strip()
    real = bool(draft_id) and not draft_id.startswith(
        ("emailreply-", "cal-", "draft-", "web-", "slack-", "teams-")
    )
    # Fetch the REAL draft first: its attachments and reply-threading headers
    # must survive the WYSIWYG sync. The old code rebuilt a bare text+html
    # message and drafts().update REPLACED the whole MIME — attachments were
    # destroyed in the instant before sending.
    original = None
    if real:
        try:
            original = _gmail_fetch_draft(svc, draft_id)
        except Exception as e:  # noqa: BLE001 — a send without its files is not the approved one
            raise DraftSendError(
                "Couldn't read your Google draft, so nothing was sent. Try again, "
                f"or check the connection under Settings → Integrations: {e}"
            ) from e
        head = original.get("headers") or {}
        _only_these_people(meta, [head.get("Bcc"), head.get("Reply-To")])
        _same_files(meta, original.get("attachments"))
        # A draft may name people the card left out; the card's list is what sends.
        if "to" not in meta:
            to = _addresses(head.get("To"))
        if "cc" not in meta:
            cc = _addresses(head.get("Cc"))
        _only_these_people(meta, [*to, *cc])
    message = _gmail_compose(body=body, subject=meta.get("subject"),
                             to=to, cc=cc, original=original, bcc=_addresses(meta.get("bcc")),
                             footer=_user_footer(meta), html=rich)
    try:
        if real:
            # The message itself rides along: what goes out is the copy checked
            # above, whatever the draft holds by now.
            svc.users().drafts().send(
                userId="me", body={"id": draft_id, "message": message}).execute()
        else:
            if not to:
                raise DraftSendError("No recipients — add someone to 'To' first.", refused=True)
            svc.users().messages().send(userId="me", body=message).execute()
    except DraftSendError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DraftSendError(
            f"Couldn't send from your Google account — check its connection "
            f"under Settings → Integrations: {e}"
        ) from e


# Graph's simple /attachments POST tops out near 3 MB per file, and sendMail
# caps the whole (base64-inflated) request near 4 MB. Refuse above these rather
# than let Graph 413 halfway through.
_ATTACH_MAX_BYTES = 3 * 1024 * 1024
_ATTACH_MAX_TOTAL = 3 * 1024 * 1024


def _gmail_staging_attachments(draft_id: str, meta: dict) -> list[dict]:
    """``_staging_attachments`` for a draft that lives in a connected Google
    account. Same fail-loud contract and the same size ceilings — only the
    store differs, so an as-Neo send off a Gmail-backed card carries exactly
    the files the human saw on it."""
    try:
        svc = _gmail_client(meta, str(meta.get("send_via") or "").strip())
        fetched = _gmail_fetch_draft(svc, draft_id)
    except Exception as e:  # noqa: BLE001
        raise DraftSendError(
            "Couldn't read the attachments on your Google draft, so Neo won't "
            f"send it without them — try sending from your own address instead: {e}"
        ) from e
    _same_files(meta, fetched.get("attachments"))
    out: list[dict] = []
    total = 0
    for part in (fetched.get("attachment_parts") or []):
        name = part.get_filename() or "attachment"
        raw = part.get_payload(decode=True) or b""
        if not raw:
            raise DraftSendError(
                f"“{name}” came back empty from your draft, so Neo won't send "
                "without it — send from your own address instead."
            )
        if len(raw) > _ATTACH_MAX_BYTES:
            raise DraftSendError(
                f"“{name}” is too large to send as Neo ({len(raw) // (1024 * 1024)} MB; "
                "the limit is 3 MB). Send it from your own address instead — that "
                "sends your draft itself, with no size limit."
            )
        total += len(raw)
        out.append({
            "name": name,
            "contentType": part.get_content_type() or "application/octet-stream",
            "content": raw,
        })
    if total > _ATTACH_MAX_TOTAL:
        raise DraftSendError(
            f"Those attachments total {total // (1024 * 1024)} MB, over the 3 MB "
            "Neo can send. Send from your own address instead — that sends your "
            "draft itself, with no size limit."
        )
    return out


def _staging_attachments(draft_id: str, meta: dict) -> list[dict]:
    """Bytes of every file on the mailbox draft backing an as-Neo card.

    Sending as Neo does NOT send the approved draft — it composes a fresh
    message from echo@'s own mailbox and deletes the staging draft. The card's
    text and recipients carried over; its FILES did not, so a card showing two
    attachment chips delivered an email with none, and the draft holding them
    was then destroyed. The Gmail path already had exactly this fix; this
    path did not.

    Raises DraftSendError rather than returning a short list: dropping a file
    the human approved is the bug, so a send that cannot carry them all must
    fail loudly instead of quietly succeeding."""
    if not draft_id:
        return []
    # The backing draft may live in a connected GOOGLE account rather than the
    # M365 mailbox (the card's send_via says which). Reading a Gmail draft id
    # through Graph just fails, so "send as Neo" on such a card could never
    # work — it died at the attachment read. Same contract,
    # different store.
    if str(meta.get("send_via") or "").lower().startswith("google"):
        return _gmail_staging_attachments(draft_id, meta)
    from neo.domain import ms_graph  # lazy: delegated Graph client (task owner's mailbox)
    _tp = _delegated_token_path(meta)
    try:
        g = ms_graph.GraphClient(token_path=_tp) if _tp else ms_graph.GraphClient()
        listed = g.list_attachments(draft_id)
    except Exception as e:  # noqa: BLE001
        raise DraftSendError(
            "Couldn't read the attachments on your draft, so Neo won't send it "
            f"without them — try sending from your own address instead: {e}"
        ) from e
    # list_attachments is best-effort by design (returns [] on error) so it can
    # never break a thread render. Here [] is indistinguishable from a failure,
    # which is fine: no files listed means nothing to carry.
    listed = [a for a in listed if not _in_the_text(a)]
    _same_files(meta, listed)
    out: list[dict] = []
    total = 0
    for a in listed:
        name = a.get("name") or "attachment"
        size = int(a.get("size") or 0)
        if size > _ATTACH_MAX_BYTES:
            raise DraftSendError(
                f"“{name}” is too large to send as Neo ({size // (1024 * 1024)} MB; "
                "the limit is 3 MB). Send it from your own address instead — that "
                "sends your draft itself, with no size limit."
            )
        try:
            _name, ctype, raw = g.get_attachment_content(draft_id, a.get("id") or "")
        except Exception as e:  # noqa: BLE001
            raise DraftSendError(
                f"Couldn't read “{name}” off your draft, so Neo won't send without "
                f"it — send from your own address instead: {e}"
            ) from e
        if not raw:
            raise DraftSendError(
                f"“{name}” came back empty from your draft, so Neo won't send "
                "without it — send from your own address instead."
            )
        total += len(raw)
        out.append({"name": _name or name, "contentType": ctype, "content": raw})
    if total > _ATTACH_MAX_TOTAL:
        raise DraftSendError(
            f"Those attachments total {total // (1024 * 1024)} MB, over the 3 MB "
            "Neo can send. Send from your own address instead — that sends your "
            "draft itself, with no size limit."
        )
    return out


def _send_checked_draft(g, draft_id: str) -> None:
    try:
        g.send_draft(draft_id)
    except DraftSendError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DraftSendError(
            f"Couldn't send your draft — check your Microsoft sign-in is "
            f"connected: {e}"
        ) from e


def _send_email_reply(meta: dict) -> None:
    """Send an approved email-reply draft from the shared echo@ mailbox (app-only
    Graph), dispatched by reply_mode: reply_all (default) / reply (sender only) /
    new (fresh mail). The requester already approved via their channel; this is
    the one irreversible step and only runs on that approval."""
    from neo.domain import email_app  # lazy: app-only Graph client (reads MICROSOFT_* creds)

    body = _plain_text((meta.get("body") or "").strip())
    if not body:
        raise DraftSendError("Email reply has no body to send.", refused=True)
    _plain_recipients(meta)
    # RICH BODY: a card that carries body_html (tables) sends THAT
    # — the card rendered it, so flattening it through _text_to_html would
    # transmit something the human never saw, and overwrite an Outlook draft
    # that has tables with plain text. rich_html is None the moment the plain
    # body no longer matches the one the HTML was emitted with: a human edit
    # always wins (neo/domain/email_html.py).
    from neo.domain import email_html as _eh
    body_html = _eh.rich_html(meta) or _text_to_html(body)
    send_as = resolve_send_as(meta)  # THE single identity rule (matches the card)
    # FROM = a connected GOOGLE account: the person can choose
    # between Neo sending and a connected account. The card's send_via
    # names the connection slug; an explicit From=Neo on the card still wins.
    if send_as != "echo" and str(meta.get("send_via") or "").lower().startswith("google"):
        _send_gmail(meta)
        return
    # PER-USER FOOTER: the sender's own "m365"
    # footer rides every send FROM their mailbox (in-place draft + send_mail).
    # Never on Neo-voiced mail — that signs as Neo. Idempotent: a footer the
    # draft broker already put on the Outlook draft, mirrored back into the
    # card body, is not added twice.
    if send_as != "echo":
        from neo.domain.email_footer import apply_footer
        body_html = apply_footer(body_html, _user_footer(meta))
    # MULTIPLAYER FOOTER: every as-echo thread reply carries
    # the web-thread link at the end, so everyone on the chain can follow and
    # reply in Neo — the link IS the invite for email-channel participants.
    if send_as == "echo" and meta.get("task_number"):
        import os as _os
        _base = _neo_oc().public_base_url().rstrip("/")
        _url = f"{_base}/app/tasks/{meta['task_number']}"
        body_html += (
            '<p style="color:#6b7280;font-size:12px;margin-top:16px">&mdash;<br>'
            f'Follow this thread with Neo: <a href="{_url}">{_url}</a></p>'
        )

    # SEND-AS decides the path:
    #   send_as='user' (or unset) with a real mailbox draft → send THAT draft in
    #     place (delegated, from the user's mailbox, correctly threaded, all recipients).
    #   send_as='echo' → fall through to the echo@ app-only path below, which
    #     sends literally From: the assistant mailbox to the full reply-all list (a
    #     fresh message, threaded by subject). The super admin chose this as the as-assistant
    #     default. (An earlier build sent the user's own draft even for
    #     'echo' — that's why "as the assistant" went out from the user; fixed here.)
    draft_id = str(meta.get("draft_id") or "").strip()
    # A synthetic slug (emailreply-…/cal-…) is NOT a real mailbox draft — the
    # message is composed here at send time — so it can't be sent-in-place; it
    # must fall through to the compose paths below (send_mail from the user's mailbox or the
    # echo@ path). Only a REAL provider draft id sends in place.
    _real_draft = bool(draft_id) and not draft_id.startswith(
        ("emailreply-", "cal-", "draft-", "web-", "slack-", "teams-")
    )
    if _real_draft and send_as != "echo":
        from neo.domain import ms_graph  # lazy: delegated Graph client (task owner's mailbox)
        _tp = _delegated_token_path(meta)
        g = ms_graph.GraphClient(token_path=_tp) if _tp else ms_graph.GraphClient()
        from neo.core.service_send import NotSent
        from neo.domain.held_common import drafts_held
        try:
            with drafts_held():  # no other write to a draft between the check and the send
                # WYSIWYG: put the card's content on the draft, then read back what
                # would really go out. Anything the card does not show stops it. A Cc or
                # Bcc the card has, even an empty one, is what the draft gets.
                try:
                    g.update_draft(
                        draft_id,
                        body=body_html,
                        body_is_html=True,  # already HTML (rich body or _text_to_html); don't re-escape
                        subject=(str(meta["subject"] or "") if "subject" in meta else None),
                        to=(_addresses(meta.get("to")) or None),
                        cc=(None if meta.get("cc") is None else _addresses(meta["cc"])),
                        **({} if meta.get("bcc") is None else {"bcc": _addresses(meta["bcc"])}),
                    )
                    now, files = _graph_draft_now(g, draft_id)
                except DraftSendError:
                    raise
                except Exception as e:  # noqa: BLE001
                    raise DraftSendError(
                        "Couldn't bring your Outlook draft up to date with this card, so "
                        f"nothing was sent. Try again: {e}"
                    ) from e
                if now.get("subject") and "subject" not in meta:
                    raise DraftSendError(
                        "Nothing was sent. The draft has a subject the card does not show: "
                        f"{now['subject']}. Put it on the card, then press Send.", refused=True)
                _only_these_people(meta, [
                    (r.get("emailAddress") or {}).get("address")
                    for k in ("toRecipients", "ccRecipients", "bccRecipients", "replyTo")
                    for r in now.get(k) or []])
                _same_files(meta, [f for f in files if not _in_the_text(f)])
                _send_checked_draft(g, draft_id)
        except NotSent as e:
            raise DraftSendError(f"Nothing was sent. {e}") from e
        return

    # No mailbox draft backing this card → identity-specific compose paths.
    # SEND AS YOU (delegated) — a fresh mail from Avery's mailbox.
    if send_as == "user":
        from neo.domain import ms_graph  # lazy: delegated Graph client (task owner's mailbox)
        to = _addresses(meta.get("to"))
        cc = _addresses(meta.get("cc"))
        bcc = _addresses(meta.get("bcc"))
        if not to:
            raise DraftSendError("No recipients — add someone to 'To' first.", refused=True)
        _tp = _delegated_token_path(meta)
        try:
            client = ms_graph.GraphClient(token_path=_tp) if _tp else ms_graph.GraphClient()
            client.send_mail(
                to=to, cc=cc, subject=(meta.get("subject") or ""), html=body_html,
                **({"bcc": bcc} if bcc else {}),
            )
        except DraftSendError:
            raise
        except Exception as e:  # noqa: BLE001
            raise DraftSendError(
                f"Couldn't send as you — check your Microsoft sign-in is connected: {e}"
            ) from e
        return

    # SEND AS ECHO — the shared echo@ mailbox (app-only, from the assistant mailbox).
    # Needs the Mail.Send Application grant (403 until then, surfaced below).
    #
    # THREADING (the clean fix): echo@ can only reply INSIDE a thread
    # whose message is in ITS OWN mailbox. So:
    #   * If echo@ already has this thread (it was cc'd on a prior turn, or was on
    #     the original) → find it by subject and do a TRUE in-thread reply-all.
    #   * Otherwise → send fresh. The sent mail lies in echo@'s Sent Items, which
    #     the search below reads too, so the NEXT turn threads.
    if _addresses(meta.get("bcc")):
        raise DraftSendError(
            "Neo's own mailbox can't send to Bcc, so nothing was sent. Take the "
            "Bcc addresses off, or send it from your own account.", refused=True
        )
    # Carry the approved draft's FILES across before anything is sent — and
    # before the staging draft is deleted below. Raises rather than dropping.
    atts = _staging_attachments(draft_id if _real_draft else "", meta)

    try:
        g = email_app.AppOnlyGraphClient()
    except Exception as e:  # noqa: BLE001 — missing creds etc.
        raise DraftSendError(f"Email send unavailable: {e}") from e

    to = _addresses(meta.get("to"))
    cc = _addresses(meta.get("cc"))
    subj = meta.get("subject") or ""
    # ANCHOR RULE: reply-all inherits its
    # recipient set from the message it anchors on. On a group thread the
    # NEWEST message may be the requester's private follow-up, so anchoring
    # there sends the "reply-all" to the requester alone. The group-bearing
    # anchor persisted at draft time (group_anchor_message_id) always wins.
    mid = meta.get("group_anchor_message_id") or meta.get("reply_message_id")
    if not mid:
        sn = _norm_subject(subj)
        if sn:
            # Scan the inbox AND echo@'s own sent mail: a thread Neo itself
            # started lives only in Sent Items, and an inbox-only scan made
            # every same-subject follow-up open a brand-new thread.
            for _lister in (
                lambda: g.list_inbox(top=50),
                lambda: g.list_sent(top=50),
            ):
                try:
                    for m in _lister():
                        if _norm_subject(m.get("subject")) == sn:
                            mid = m.get("id")
                            break
                except Exception:  # noqa: BLE001 — lookup is best-effort
                    pass
                if mid:
                    break

    try:
        if mid:
            # In-thread, but only to THE PEOPLE ON THE CARD. replyAll by itself
            # takes its recipients from whatever copy of the thread echo@ holds,
            # which is not what the human saw and approved. No one is added on
            # the way either: who wants a copy stands in Cc, where the card
            # shows it.
            if not to:
                raise DraftSendError("Nothing was sent. The card names no recipient; "
                                     "add someone to 'To' first.", refused=True)
            g.reply_all_to_message(
                mid, body_html=body_html,
                cc=cc or None,
                to=to,
                attachments=atts,
            )
        else:
            if not to:
                raise DraftSendError("New email has no recipients.", refused=True)
            # Nobody is added here, not Neo's own mailbox either: the card is
            # the only place where a person sees who gets the mail.
            g.send_mail(
                to=to, subject=subj, body_html=body_html, cc=cc, attachments=atts,
            )
        # Delete the staging draft so it doesn't linger — in whichever store it
        # actually lives (a Google-backed card's draft is in Gmail, and deleting
        # that id through Graph is a no-op that leaves the draft behind).
        if draft_id:
            try:
                if str(meta.get("send_via") or "").lower().startswith("google"):
                    _gmail_client(
                        meta, str(meta.get("send_via") or "").strip()
                    ).users().drafts().delete(userId="me", id=draft_id).execute()
                else:
                    from neo.domain import ms_graph
                    _tp = _delegated_token_path(meta)  # the sender's own mailbox, nobody else's
                    (ms_graph.GraphClient(token_path=_tp) if _tp
                     else ms_graph.GraphClient()).delete_message(draft_id)
            except Exception:  # noqa: BLE001 — best-effort cleanup
                pass
    except DraftSendError:
        raise
    except Exception as e:  # noqa: BLE001 — Graph HTTP errors
        status = getattr(e, "status", None)
        if status == 403:
            raise DraftSendError(
                "Neo's mailbox app can read/draft but can't SEND yet — it's "
                "missing the Mail.Send permission. Grant 'Mail.Send' (Application) "
                "to your Neo app registration in Azure and "
                "admin-consent it, same as Mail.ReadWrite. Then Send will work."
            ) from e
        raise DraftSendError(f"Email send failed: {e}") from e


def _markdown_to_mrkdwn(text: str) -> str:
    """Convert the Markdown Neo drafts in to Slack mrkdwn so it renders.

    Without this, a card body with ``[Plan v1](https://…)`` and
    ``**bold**`` posts verbatim and Slack shows the raw brackets/stars. Slack wants ``<url|text>`` and
    ``*bold*``. Only these two constructs are translated — everything else in
    the approved body passes through untouched."""
    # [text](url) → <url|text>  (skip bodies already in <url|text> form)
    text = re.sub(
        r"\[([^\]\n]+)\]\(<?(https?://[^)\s>]+|mailto:[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,})>?\)",
        lambda m: f"<{m.group(2)}|{m.group(1)}>",
        text,
    )
    # **bold** → *bold*
    text = re.sub(r"\*\*([^*\n](?:[^*\n]*[^*\n])?)\*\*", r"*\1*", text)
    return text


def _send_slack(meta: dict) -> None:
    """Send a Slack DM/message. By default it goes from the Neo account and
    the prompt phrases it so the recipient knows it's on the requester's behalf.
    When the card carries ``send_as`` = user/avery/me, route it through the
    REQUESTER's own Slack user token so it posts as THEM (their own DM), not
    the app — this needs the ``chat:write`` user scope, which
    ``can_send_as_user(requester)`` gates on.

    IDENTITY (Rule 2): the user token loads through
    ``connections.credentials_for(requester, "slack")`` — the requester's own
    vault only. A requester without their own connected Slack can NEVER send
    via someone else's token; they get a connect-your-Slack error instead.

    The body is exactly what the requester approved on the card (they can edit
    it before sending), so we don't mangle it."""
    from neo.channels.slack import slack_api  # lazy: reads SLACK_BOT_TOKEN only when actually sending

    # WHAT THE CARD SHOWS IS WHAT SENDS: the destination and the body
    # come from the same resolution the card renderer uses, and a card the
    # renderer would not arm (two destinations, none, or no message) is
    # refused here too — a stale button or a direct API call must not get
    # past what the card itself refused to offer.
    from neo.core import card_view

    meta = {**meta, "type": meta.get("type") or "slack"}
    problem = card_view.send_problem(meta)
    if problem:
        raise DraftSendError(f"This Slack card can't be sent: {problem}.")
    body = card_view.body_of(meta)
    if not body:
        raise DraftSendError("Slack draft has no body to send.")

    # WHO is sending: the task's resolved sender identity (same field the
    # delegated email path keys on). Empty/unset = the primary user.
    requester = (meta.get("_sender_email") or "").strip().lower() or None

    as_user = str(meta.get("send_as") or "").strip().lower() in ("user", "avery", "me")
    if as_user and not slack_api.can_send_as_user(requester):
        who = requester or "you"
        raise DraftSendError(
            f"This message is set to send from {who}'s own Slack account, but "
            "that account has no connected Slack user token that can post "
            "(missing, or missing the chat:write scope). Connect Slack below, "
            "or switch the card to send from the Neo account. Neo never "
            "sends through someone else's Slack.",
            connect_slug="slack",
        )
    if as_user:
        # BELT on top of the per-user vault: even with the
        # requester's own vault token loaded, prove the token IS theirs before
        # posting as them — auth.test identity must match the requester. A
        # mis-migrated or mis-stamped vault file must fail loudly, never
        # impersonate.
        ident = slack_api.user_token_identity(requester) or {}
        token_email = (ident.get("email") or "").strip().lower()
        expect = requester or ""
        if token_email and expect and token_email != expect:
            # POSITIVE mismatch → refuse. (An unverifiable identity — auth.test
            # unreachable — is allowed through: the per-user vault already
            # guarantees the token was loaded from the requester's own slot;
            # the belt exists to catch a mis-stamped/mis-migrated vault file,
            # not to make sends depend on a live Slack round-trip.)
            raise DraftSendError(
                "This message is set to send from your own Slack account, but "
                f"the connected Slack user token isn't yours (it belongs to "
                f"{ident.get('email')}). Reconnect Slack below from your own "
                "account, or switch the card to send from the Neo account.",
                connect_slug="slack",
            )
        if not token_email:
            log.warning(
                "send-as-user: token identity unverifiable for %s — proceeding "
                "on the vault guarantee", expect or "(primary)",
            )

    # Plain '@name' tokens become real pings where they resolve (Avery kept
    # getting dead-text mentions; unresolvable ones are left as typed).
    body = slack_api.resolve_mentions_in_text(body)
    # Markdown links/bold → mrkdwn so they render instead of showing raw [](…).
    body = _markdown_to_mrkdwn(body)

    target = card_view.target_of(meta)
    if not target:
        raise DraftSendError("Slack draft is missing a recipient (to/channel).")

    # A real Slack channel/DM id (C…/G…/D…) → post directly.
    if target.startswith(("C", "G", "D")) and target[1:].isalnum() and target.isupper():
        slack_api.post_message(target, body, as_user=as_user, requester=requester)
        return
    # '#channel' (or any channel-name target) → post to the CHANNEL — this
    # used to fall into the DM resolver and fail ("Could not resolve
    # '#engineering' to a Slack user").
    if target.startswith("#"):
        cid = slack_api.resolve_channel(target)
        if not cid:
            raise DraftSendError(
                f"Could not find Slack channel {target!r} (the bot may not "
                f"be a member of it)."
            )
        slack_api.post_message(cid, body, as_user=as_user, requester=requester)
        return
    # Person by name/email → DM; if that fails, try the name as a channel
    # before giving up (people write "engineering" without the #).
    try:
        slack_api.send_dm(target, body, as_user=as_user, requester=requester)
    except ValueError:
        cid = slack_api.resolve_channel(target)
        if not cid:
            raise
        slack_api.post_message(cid, body, as_user=as_user, requester=requester)



def _task_attachments_dir(task_number) -> "object | None":
    """``<workspace>/attachments`` for a task, or None.

    Lets a card-tap bridge run (the cart's open-checkout) record onto the
    TASK's own player card: without this the auto-recorder lands in the
    server process's cwd — frames nobody can reach, no card, and the person
    who tapped "open" has no live view of what happened.
    """
    import os
    from pathlib import Path
    try:
        from neo.domain import browser_recorder
        store = browser_recorder._store()
        t = store.get_task(int(task_number)) if store else None
        ts = (t or {}).get("thread_ts")
        if not ts:
            return None
        base = str(_neo_paths.workspace_base())
        d = Path(base) / f"thread-{str(ts).replace('.', '_')}" / "attachments"
        return d if d.parent.is_dir() else None
    except Exception:  # noqa: BLE001 — no workspace = run simply unrecorded
        return None


def _send_cart(meta: dict) -> None:
    """Put a staged cart's checkout page on the requester's OWN browser.

    A cart card is the shopping analogue of an email draft: Neo fills the
    cart, the human completes the purchase. This handler does NOT place an
    order and must never grow the ability to — it opens the merchant's
    checkout in the Chrome on the person's paired device, where their address
    and payment already live, and stops. Their click on the merchant's own
    "place order" is the purchase.

    It exists because a plain link is not always enough: some merchants
    block this server's IP, and the session that holds the cart is the one in
    THEIR browser. The card also carries a normal link for
    whatever device they are actually holding; this is the "and put it on my
    desktop" half.

    Card shape:
      {"type":"cart","merchant":"Acme Store","checkout_url":"https://…",
       "items":[{"title":…,"price":"$5.00","qty":1,"url":…}],
       "subtotal":"$10.00","draft_id":"cart-…"}
    """
    url = str(meta.get("checkout_url") or meta.get("url") or "").strip()
    if not url.lower().startswith("https://"):
        raise DraftSendError(
            "cart draft needs an https checkout_url to open."
        )
    requester = (meta.get("_sender_email") or "").strip().lower() or None

    try:
        from neo.domain import social_browser
        from playwright.sync_api import sync_playwright
    except Exception as e:  # noqa: BLE001 — playwright absent on this box
        raise DraftSendError(
            "The desktop bridge isn't available on this server, so I can't "
            "open the checkout page on your machine. Use the Check out link "
            "on the card instead."
        ) from e

    # Record onto the TASK's own player card. The tap happens inside the
    # server process, whose cwd is not the workspace, so without an explicit
    # attachments dir the auto-recorder writes frames nobody can reach and the
    # person who tapped "open" gets no live view. run_id is
    # left unset on purpose: _auto_recorder then RESUMES the task's newest run
    # rather than opening a second card for the same piece of work.
    att = _task_attachments_dir(meta.get("task_number"))

    with sync_playwright() as pw:
        sess = social_browser.open_bridge(
            pw, requester=requester,
            attachments_dir=att,
            title=f"Checkout on {meta.get('merchant') or 'the merchant'}",
        )
        if sess is None:
            raise DraftSendError(
                "No connected device to open this on — the Neo desktop app "
                "isn't reachable right now. Use the Check out link on the "
                "card instead."
            )
        try:
            page = sess.context.new_page()
            # Deliberately NOT minimized: every other bridge run hides its
            # window so it can't steal focus, but this one
            # is the person asking for the window — a checkout page they
            # cannot see is the whole failure. bring_to_front alone is not
            # enough: an earlier automation run on the same profile may have
            # left the WINDOW minimized, and switching the active tab inside a
            # minimized window looks like nothing happened, so restore the
            # window first.
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            # This tab IS the deliverable — the one case a run's tab outlives
            # the run. keep() exempts it from the session's tab cleanup
            # (finish/close_bridge close everything else the run opened).
            sess.keep(page)
            try:
                social_browser.restore_page_window(page)
            except Exception:  # noqa: BLE001 — best effort, the tab is open
                log.debug("cart: restore_page_window failed", exc_info=True)
        except DraftSendError:
            raise
        except Exception as e:  # noqa: BLE001
            raise DraftSendError(
                f"Couldn't open the checkout page on your device: {e}"
            ) from e
        finally:
            # End the recording segment so the card stops reading "live".
            # The kept checkout tab survives; a tab from a FAILED goto was
            # never kept, so finish() sweeps it instead of leaking it.
            try:
                sess.finish(outcome="done")
            except Exception:  # noqa: BLE001 — atexit backstop closes it
                log.debug("cart: recorder finish failed", exc_info=True)
            social_browser.close_bridge(sess, None)


def _send_social_delete(meta: dict) -> None:
    """Delete a live social post (LinkedIn / X) via the logged-in browser
    session in ``social_browser.py``. This is the ONE consented transmit path:
    the card's Send is the human approval, so we drive commit_delete with
    confirm=True. Deleting a live post is outward + effectively irreversible,
    which is exactly why it only ever fires from an approved card, never
    autonomously.

    Card shape:
      {"type":"social_delete","platform":"linkedin"|"x",
       "post_url":"https://…","draft_id":"social-…"}
    """
    from neo.domain import social_browser

    platform = str(meta.get("platform") or "").strip().lower()
    # Tolerate common aliases so the card author can't accidentally mis-slug it.
    platform = {"twitter": "x", "linkedin.com": "linkedin"}.get(platform, platform)
    if platform not in social_browser.PLATFORMS:
        raise DraftSendError(
            f"social_delete draft has an unknown platform {meta.get('platform')!r} "
            f"(expected one of {list(social_browser.PLATFORMS)})."
        )

    post_url = str(meta.get("post_url") or meta.get("url") or "").strip()
    if not post_url:
        raise DraftSendError("social_delete draft is missing the post_url to delete.")

    draft = social_browser.draft_delete(platform, post_url, note=str(meta.get("note") or ""))
    # WHO tapped Send decides whose device and whose session the run uses —
    # never the primary user's by default (see social_browser.open_bridge).
    requester = (meta.get("_sender_email") or "").strip().lower() or None
    try:
        with social_browser.SocialBrowserClient(platform, requester=requester) as client:
            result = client.commit_delete(draft, confirm=True)
    except social_browser.SocialBrowserDisabled as e:
        # Flag/session missing (not captured yet) or a guardrail tripped.
        raise DraftSendError(str(e)) from e
    except social_browser.SocialBrowserNotInstalled as e:
        raise DraftSendError(str(e)) from e

    status = (result or {}).get("status")
    if status == "not_found":
        # The post wasn't there to delete — treat as a soft success (it's gone
        # either way) but say so plainly rather than claiming we deleted it.
        raise DraftSendError(
            f"Couldn't find that {social_browser.PLATFORMS[platform]['label']} "
            f"post to delete — it may already be removed. URL: {post_url}"
        )
    if status != "deleted":
        raise DraftSendError(
            f"{social_browser.PLATFORMS[platform]['label']} delete returned an "
            f"unexpected result: {result!r}"
        )
