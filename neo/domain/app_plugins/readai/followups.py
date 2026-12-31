"""Read.AI meeting follow-up scan for the hourly triage (triage-readai-followups).

The hourly triage scanned email but never surfaced Read.AI meetings that
ended since the last fire, and never cross-checked the primary user's
calendar for follow-up gaps.

This module is the deterministic, network-free core wired into triage.py. It:

  - pulls meetings ended since the last triage cursor (net-new only) from the
    local Read.AI cache via ReadAIClient.meetings_since (epoch *ms*),
  - extracts action items, participants, and transcript lines mentioning the
    mailbox owner (the org's primary user),
  - cross-references the next 7 days of calendar events to flag coverage gaps
    (an action item for the owner + a participant with no follow-up booked),
  - builds a follow-up draft *preview* (never sent — held for greenlight;
    Slack ping when the contact resolves to a known Slack user),
  - CCs the org's ops contact (org setting ``mail_triage_ops_cc``; unset = no
    CC) when the follow-up touches scheduling / docs / ops / signatures,
  - and reports the highest end_time_ms so triage can advance its cursor.

All the I/O seams (the Read.AI client, the calendar events, the clock, the
Slack-user resolver) are injected so the whole thing is unit-testable with no
network — see tests/test_triage_readai_followups.py.
"""
from __future__ import annotations

import datetime
import json
import os
from neo.core.config import setting
import re
import zoneinfo
from typing import Any, Callable

PT = zoneinfo.ZoneInfo("America/Los_Angeles")

MS_PER_DAY = 86_400_000
DEFAULT_LOOKBACK_DAYS = 7
CALENDAR_LOOKAHEAD_DAYS = 7


def owner_needles() -> tuple[str, ...]:
    """Owner + mention needles: the primary user owns the meetings, but action
    items and transcript turns refer to them by first name, by mailbox local
    part, or to the company. Derived from org data; empty when unconfigured
    (then nothing is attributed to the owner)."""
    from neo.domain import org_people
    out: list[str] = []
    email = org_people.primary_email()
    if email:
        out.append(email.split("@")[0].split(".")[0].lower())
        first = org_people.display_name(email).strip().lower()
        if first:
            out.append(first)
    org = org_people.setting("org_name").strip().lower()
    if org:
        out.append(org)
    return tuple(dict.fromkeys(n for n in out if len(n) >= 2))


def ops_cc() -> str:
    """The org's ops/scheduling contact to CC (org setting
    ``mail_triage_ops_cc``), '' when unset."""
    from neo.domain import org_people
    return org_people.setting("mail_triage_ops_cc")


# Substring triggers for CC'ing the ops contact: scheduling, doc sharing, ops
# follow-ups, signatures they'd execute on.
CC_KEYWORDS = (
    "schedul", "reschedul", "calendar", "invite", "doc", "deck", "slides",
    "share", "sign", "signature", "contract", "agreement", "ops",
    "follow up", "follow-up", "send over", "send the",
)


def _mentions_owner(text: Any, needles: tuple[str, ...] | None = None) -> bool:
    t = str(text or "").lower()
    if needles is None:
        needles = owner_needles()
    return any(n in t for n in needles)


def _coerce_list(raw: Any) -> list:
    """Read.AI fields arrive either as a JSON string (from the SQLite cache)
    or as a native list (from a fresh get_meeting_by_id). Normalize to list."""
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return []
    return raw if isinstance(raw, list) else []


# ---- extraction ----------------------------------------------------------


def extract_action_items(meeting: dict) -> list[dict]:
    """Normalize a meeting's action items to ``[{"text", "assignee"}, ...]``.

    Accepts string items, or dicts under a handful of Read.AI key spellings.
    Items with no text are dropped."""
    raw = meeting.get("action_items_json")
    if raw is None:
        raw = meeting.get("action_items")
    out: list[dict] = []
    for it in _coerce_list(raw):
        if isinstance(it, str):
            out.append({"text": it.strip(), "assignee": ""})
            continue
        if not isinstance(it, dict):
            continue
        text = (
            it.get("text") or it.get("action_item") or it.get("title")
            or it.get("description") or ""
        )
        assignee = (
            it.get("assignee") or it.get("owner")
            or it.get("assignee_name") or it.get("owner_name") or ""
        )
        if isinstance(assignee, dict):
            assignee = assignee.get("name") or assignee.get("email") or ""
        out.append({"text": str(text).strip(), "assignee": str(assignee).strip()})
    return [i for i in out if i["text"]]


def is_action_for_owner(item: dict) -> bool:
    """True if the action item belongs to the mailbox owner: the assignee
    names them, or (when no assignee is recorded) the item text names them or
    the company."""
    if _mentions_owner(item.get("assignee")):
        return True
    if not item.get("assignee") and _mentions_owner(item.get("text")):
        return True
    return False


def owner_action_items(action_items: list[dict]) -> list[dict]:
    return [i for i in action_items if is_action_for_owner(i)]


def extract_participants(meeting: dict) -> list[dict]:
    """Normalize participants to ``[{"name", "email"}, ...]`` (email lowercased)."""
    raw = meeting.get("participants_json")
    if raw is None:
        raw = meeting.get("participants")
    out: list[dict] = []
    for p in _coerce_list(raw):
        if isinstance(p, dict):
            out.append({
                "name": str(p.get("name") or "").strip(),
                "email": str(p.get("email") or "").strip().lower(),
            })
        elif isinstance(p, str):
            out.append({"name": p.strip(), "email": ""})
    return out


def _internal_domains() -> set[str]:
    try:
        from neo.core import org_config
        return {d.lower() for d in org_config.internal_email_domains() if d}
    except Exception:  # noqa: BLE001
        return set()


def external_participants(participants: list[dict]) -> list[dict]:
    """Participants who aren't the mailbox owner or a colleague (by email,
    the org's internal domains, or name)."""
    needles = owner_needles()
    internal = _internal_domains()

    def _internal(email: Any) -> bool:
        e = str(email or "").lower()
        return "@" in e and e.rsplit("@", 1)[1] in internal

    return [
        p for p in participants
        if not (_internal(p.get("email"))
                or _mentions_owner(p.get("email"), needles)
                or _mentions_owner(p.get("name"), needles))
    ]


def transcript_excerpts_mentioning_owner(
    transcript: str | None, *, limit: int = 3
) -> list[str]:
    """Transcript lines that name the owner / the company, capped at `limit`."""
    if not transcript:
        return []
    hits = [
        line.strip()
        for line in str(transcript).splitlines()
        if line.strip() and _mentions_owner(line)
    ]
    return hits[:limit]


# ---- calendar gap --------------------------------------------------------


def _event_emails(event: dict) -> set[str]:
    emails: set[str] = set()
    for a in event.get("attendees") or []:
        if isinstance(a, dict) and a.get("email"):
            emails.add(str(a["email"]).strip().lower())
        elif isinstance(a, str):
            emails.add(a.strip().lower())
    return emails


def participant_has_followup(email: str, calendar_events: list[dict]) -> bool:
    """True if any upcoming calendar event includes this participant email."""
    if not email:
        return False
    email = email.lower()
    return any(email in _event_emails(ev) for ev in (calendar_events or []))


def uncovered_participants(
    participants: list[dict], calendar_events: list[dict]
) -> list[dict]:
    """External participants with an email and no follow-up event booked."""
    return [
        p for p in external_participants(participants)
        if p.get("email") and not participant_has_followup(p["email"], calendar_events)
    ]


# ---- draft preview -------------------------------------------------------


def cc_for_followup(*texts: str) -> list[str]:
    """[harper@...] if any text triggers a scheduling/doc/ops/signature
    keyword, else []."""
    blob = " ".join(t for t in texts if t).lower()
    cc = ops_cc()
    return [cc] if cc and any(k in blob for k in CC_KEYWORDS) else []


def _format_date(end_time_ms: int | None, tz=PT) -> str:
    if not end_time_ms:
        return "recently"
    dt = datetime.datetime.fromtimestamp(end_time_ms / 1000, tz=tz)
    return dt.strftime("%a %b %-d")


def mailbox_owner_name(default: str = "") -> str:
    """Name these drafts sign with: the owner of the mailbox they go out
    from (the org's primary user), never a hardcoded person.

    ``ECHO_PRIMARY_USER`` wins (its local part, "alex.example" -> "Alex Example");
    otherwise the primary user's ``users.name`` / local part via org data;
    ``default`` when the org has no primary user configured.
    """
    local = (setting("PRIMARY_USER") or "").split("@")[0].strip()
    if local:
        parts = [p for p in re.split(r"[._\-]+", local) if p]
        return " ".join(p[:1].upper() + p[1:] for p in parts) or default
    from neo.domain import org_people
    email = org_people.primary_email()
    return org_people.display_name(email, first=False) if email else default


def build_draft(
    meeting: dict,
    items_for_owner: list[dict],
    participants: list[dict],
    *,
    tz=PT,
    slack_user_resolver: Callable[[str], str | None] | None = None,
) -> dict:
    """Build a follow-up draft *preview* (never sent). Body cites the meeting
    and the specific action item; CC follows the ops-contact heuristic; kind is
    'slack' when the recipient resolves to a known Slack user, else 'gmail'."""
    title = meeting.get("title") or "the meeting"
    date_str = _format_date(meeting.get("end_time_ms"), tz=tz)
    recipients = [p for p in external_participants(participants) if p.get("email")]
    to = recipients[0]["email"] if recipients else ""
    first_name = ""
    if recipients and recipients[0].get("name"):
        first_name = recipients[0]["name"].split()[0]
    greeting_name = first_name or "there"

    item_text = items_for_owner[0]["text"] if items_for_owner else ""
    item_texts = [i["text"] for i in items_for_owner]
    cc = cc_for_followup(title, *item_texts)

    body_lines = [
        f"Hi {greeting_name},",
        "",
        f"Following up from {title} on {date_str}.",
    ]
    if item_text:
        body_lines.append(f"On my side: {item_text}.")
    owner = mailbox_owner_name()
    body_lines += ["", "Thanks,"] + (["", owner] if owner else [])
    body = "\n".join(body_lines)

    kind = "gmail"
    slack_user = slack_user_resolver(to) if (to and slack_user_resolver) else None
    if slack_user:
        kind = "slack"

    return {
        "kind": kind,
        "to": to,
        "slack_user": slack_user,
        "cc": cc,
        "subject": f"Follow-up: {title}",
        "body": body,
        "action_item": item_text,
        "meeting_title": title,
        "auto_send": False,
    }


# ---- per-meeting analysis + orchestration --------------------------------


def analyze_meeting(
    meeting: dict,
    *,
    calendar_events: list[dict],
    tz=PT,
    slack_user_resolver: Callable[[str], str | None] | None = None,
) -> dict | None:
    """Analyze one meeting. Returns a populated block dict, or None when the
    meeting has no action items (skip — nothing to follow up on)."""
    action_items = extract_action_items(meeting)
    if not action_items:
        return None
    participants = extract_participants(meeting)
    for_owner = owner_action_items(action_items)
    uncovered = uncovered_participants(participants, calendar_events)
    # Coverage gap: meeting had an action item for the owner AND a participant has
    # no follow-up meeting booked in the next 7 days.
    calendar_gap = bool(for_owner and uncovered)
    draft = build_draft(
        meeting, for_owner, participants,
        tz=tz, slack_user_resolver=slack_user_resolver,
    )
    return {
        "id": meeting.get("id"),
        "title": meeting.get("title") or "(untitled meeting)",
        "end_time_ms": meeting.get("end_time_ms"),
        "date_str": _format_date(meeting.get("end_time_ms"), tz=tz),
        "action_items": action_items,
        "owner_action_items": for_owner,
        "participants": participants,
        "transcript_excerpts": transcript_excerpts_mentioning_owner(
            meeting.get("transcript")
        ),
        "calendar_gap": calendar_gap,
        "uncovered_participants": uncovered,
        "draft": draft,
    }


def _is_weekend(now: datetime.datetime) -> bool:
    # Monday=0 ... Saturday=5, Sunday=6.
    return now.weekday() >= 5


def scan_readai_followups(
    client,
    *,
    calendar_events: list[dict] | None,
    now: datetime.datetime,
    last_cursor_ts: int | None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    tz=PT,
    slack_user_resolver: Callable[[str], str | None] | None = None,
) -> dict:
    """Pull net-new Read.AI meetings since the last cursor, analyze each, and
    return blocks + the advanced cursor.

    Weekday gate: Saturday/Sunday fires are a noop (the Read.AI client is not
    even queried), honoring the weekdays-only triage rule.

    Cursor: ``last_cursor_ts`` is the highest meeting end_time_ms surfaced so
    far. We query strictly after it (``+1``) so meetings_since's inclusive
    ``>=`` doesn't re-surface the boundary meeting. First run (cursor None)
    looks back `lookback_days`. The returned ``new_cursor_ts`` is the max
    end_time_ms across all meetings evaluated this run (posted or skipped) so
    nothing is re-processed next fire.
    """
    calendar_events = calendar_events or []
    if _is_weekend(now):
        return {
            "ran": False,
            "skipped_reason": "weekend",
            "since_ts": None,
            "new_cursor_ts": last_cursor_ts,
            "meetings": [],
            "blocks": [],
            "skipped_no_action": [],
        }

    now_ms = int(now.timestamp() * 1000)
    if last_cursor_ts is not None:
        since_ts = last_cursor_ts + 1
    else:
        since_ts = now_ms - lookback_days * MS_PER_DAY

    meetings = client.meetings_since(since_ts) or []

    blocks: list[dict] = []
    skipped_no_action: list[str] = []
    max_end = last_cursor_ts
    for m in meetings:
        end = m.get("end_time_ms")
        if end is not None and (max_end is None or end > max_end):
            max_end = end
        analyzed = analyze_meeting(
            m, calendar_events=calendar_events, tz=tz,
            slack_user_resolver=slack_user_resolver,
        )
        if analyzed is None:
            skipped_no_action.append(m.get("id"))
            continue
        blocks.append(analyzed)

    return {
        "ran": True,
        "skipped_reason": None,
        "since_ts": since_ts,
        "new_cursor_ts": max_end,
        "meetings": blocks,
        "blocks": blocks,
        "skipped_no_action": skipped_no_action,
    }


# ---- Slack rendering -----------------------------------------------------


def render_meeting_block(block: dict) -> str:
    """Render one meeting follow-up as Slack mrkdwn (single-asterisk bold,
    bullet lines, no markdown tables/headers/fences)."""
    lines = [f"*{block['title']}* — {block['date_str']}"]

    ai = block["action_items"]
    if ai:
        lines.append("• Action items:")
        for it in ai:
            who = f" _({it['assignee']})_" if it.get("assignee") else ""
            lines.append(f"    ◦ {it['text']}{who}")

    for_owner = block["owner_action_items"]
    if for_owner:
        lines.append(f"• For: {mailbox_owner_name('you')} ({len(for_owner)} item{'s' if len(for_owner) != 1 else ''})")

    if block["calendar_gap"]:
        names = ", ".join(
            p.get("name") or p.get("email") for p in block["uncovered_participants"]
        )
        lines.append(
            f":warning: Calendar gap — no follow-up booked with {names} "
            "in the next 7 days"
        )

    draft = block["draft"]
    via = "Slack ping" if draft["kind"] == "slack" else "Gmail draft"
    lines.append(f"• Draft follow-up ({via}, preview — NOT sent):")
    if draft["kind"] == "slack" and draft.get("slack_user"):
        lines.append(f"    To: <@{draft['slack_user']}>")
    elif draft["to"]:
        lines.append(f"    To: {draft['to']}")
    if draft["cc"]:
        lines.append(f"    CC: {', '.join(draft['cc'])}")
    lines.append(f"    Subject: {draft['subject']}")
    for bl in draft["body"].splitlines():
        lines.append(f"    {bl}" if bl else "")
    return "\n".join(lines)


def render_followups_message(result: dict) -> str:
    """Render the full Read.AI follow-up section for the triage DM."""
    blocks = result.get("blocks") or []
    n = len(blocks)
    header = (
        f":calendar: *Read.AI meeting follow-ups — {n} since last triage*"
    )
    parts = [header]
    for b in blocks:
        parts.append("")
        parts.append(render_meeting_block(b))
    skipped = result.get("skipped_no_action") or []
    if skipped:
        parts.append("")
        parts.append(
            f"_Skipped {len(skipped)} meeting(s) with no action items._"
        )
    return "\n".join(parts)
