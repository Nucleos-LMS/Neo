"""Automations: trigger → Neo task. First automation = recorded meetings.

For each meeting the org's meeting app recorded (app_capabilities.meeting_source), Neo creates a task (recap + follow-up tasks +
suggested actions). The task is dated to WHEN THE MEETING OCCURRED so it sorts
into the timeline by meeting time, not processing time.

Run AS THE SERVICE USER (the CLI brain backend needs that user's home + PATH;
HOME defaults to paths.service_home()):
  python -m neo.web.automations backfill --days 7
  python -m neo.web.automations poll            # net-new since cursor

Idempotent: a meeting that already has a Neo reply is skipped, so backfill /
poll can re-run safely.
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from neo.core import app_capabilities
from neo.core import paths as _neo_paths  # instance layout (NEO_DATA)

REPO = Path(__file__).resolve().parent.parent.parent



def _run_batch(runner, **kw):
    """``runner.run`` for a batch turn nobody is waiting on (meeting
    follow-ups, logo lookups): exempt from the foreground limit
    (neo.core.foreground_budget), which exists to keep a conversation
    responsive, and has no conversation to protect here."""
    from neo.core import foreground_budget
    with foreground_budget.exempt("automation"):
        return runner.run(**kw)


def _primary() -> str:
    """The instance's primary user (org setting primary_user_email; env
    ECHO_PRIMARY_USER overrides). '' when unconfigured."""
    from .org_settings import primary_user_email
    return primary_user_email()

# The app that records meetings. Its id is stored: in the thread id and source
# of every recap. With no such app nothing is recapped (see _run).
_MEETINGS = app_capabilities.meeting_source()
SOURCE = _MEETINGS.source if _MEETINGS else "meetings"
THREAD_PREFIX = f"{SOURCE}-"
RECORDER = _MEETINGS.label if _MEETINGS else "meeting recorder"
TASK_KIND = "dm_claude"  # allowed by the task_kind CHECK


def _setup_env() -> None:
    from neo.core.paths import service_home as _svc_home
    os.environ.setdefault("HOME", _svc_home())
    os.environ["PATH"] = _svc_home() + "/.local/bin:" + os.environ.get("PATH", "")


def _cards_out(store, task_number: int, reply: str, when: int) -> str:
    """Split the card markers out of an automation reply into real card rows.

    An automation turn goes straight into the thread — there is no request
    path between the model and the bubble — so without this the markers
    rendered as raw JSON and the Connect/Send button never existed.
    Best-effort: on any failure the reply is returned untouched."""
    try:
        from neo.core.claude_tools import persist_cards  # type: ignore
        return persist_cards(store, task_number, reply, source=SOURCE, now=when)
    except Exception as e:  # noqa: BLE001 — a card must never cost the reply
        print(f"  #{task_number}: card persist skipped ({e})")
        return reply


def _human_when(end_ms: int) -> str:
    if not end_ms:
        return "(unknown time)"
    return datetime.fromtimestamp(end_ms / 1000, tz=timezone.utc).strftime(
        "%a %b %-d, %Y %H:%M UTC"
    )


def _meeting_prompt(m: dict) -> str:
    ai = m.get("action_items_json")
    try:
        ai = json.loads(ai) if ai else []
    except Exception:  # noqa: BLE001
        ai = []
    parts = m.get("participants_json")
    try:
        parts = json.loads(parts) if parts else []
    except Exception:  # noqa: BLE001
        parts = []
    transcript = (m.get("transcript") or "")[:6000]
    return (
        f"Automated meeting follow-up. A {RECORDER} meeting was recorded — turn it "
        "into a useful follow-up. Be concise and skimmable, no preamble.\n\n"
        f"Title: {m.get('title')}\n"
        f"When: {_human_when(int(m.get('end_time_ms') or 0))}\n"
        f"Participants: {parts}\n\n"
        f"Summary:\n{m.get('summary') or '(none captured)'}\n\n"
        f"Action items (raw from {RECORDER}): {ai}\n\n"
        f"Transcript excerpt:\n{transcript}\n\n"
        "Output exactly three sections:\n"
        "*Recap* — 2-3 sentences.\n"
        "*Follow-up tasks* — bullets: who owes what, with a due date if stated.\n"
        "*Suggested actions* — concrete next steps you (Neo) could take "
        "(draft an email, create ClickUp tasks, book a follow-up)."
    )


def share_recap_with_attendees(
    store, task_number: int, meeting: dict, *, apply: bool = True,
) -> list[str]:
    """AUTO-SHARE a recap task with the meeting's attendees who are
    REGISTERED ORG USERS (identity layer). Owner unchanged —
    the recap stays owned by the automation's account (the primary user);
    this only grants the people who were in the room access to their own
    meeting's recap (otherwise recaps are visible ONLY to the primary).

    Eligibility: attendee email → alias-mapped canonical → has a users-table
    row whose role is not 'guest' (external guests keep meeting-report access
    via the meeting app itself; Neo's task list is org-members-only). Idempotent —
    share_task is INSERT OR IGNORE. Returns the emails NEWLY shared.

    ``apply=False`` = dry-run (tools/backfill_task_owners.py --share-recaps):
    returns the emails that WOULD be newly shared, writes nothing."""
    parts = meeting.get("participants")
    if parts is None:
        try:
            parts = json.loads(meeting.get("participants_json") or "[]")
        except Exception:  # noqa: BLE001
            parts = []
    try:
        from neo.core import identity
    except ImportError:
        _setup_env()
        from neo.core import identity
    shared: list[str] = []
    for p in parts or []:
        raw = (p.get("email") if isinstance(p, dict) else None) or ""
        canon = identity.resolve_email(raw, store=store)
        if not canon or canon == _primary():
            continue  # the primary already owns the task; unresolvable → skip
        try:
            u = store.get_user(canon)
        except Exception:  # noqa: BLE001
            u = None
        if not u or (u.get("role") or "").strip().lower() == "guest":
            continue
        if not apply:
            if not store.task_shared_with(task_number, canon) and canon not in shared:
                shared.append(canon)
            continue
        if store.share_task(task_number, canon, shared_by="echo",
                            via=f"{SOURCE}-attendee"):
            shared.append(canon)
    return shared


def process_meeting(store, runner, build_prompt, client, m: dict) -> tuple[int, bool]:
    """Create/refresh the task for one meeting. Returns (task_number, did_run)."""
    mid = str(m.get("id"))
    thread_ts = f"{THREAD_PREFIX}{mid}"

    # Many cached rows were stored before the app finished transcribing, so they
    # have no summary/transcript (and a null end_time). Re-fetch the full meeting
    # so the brain has real content to work from, and refresh the cache.
    thin = not ((m.get("summary") or "").strip() or (m.get("transcript") or "").strip())
    if thin and client is not None and _MEETINGS:
        try:
            full = client.get_meeting(mid)
            row = _MEETINGS.to_row(full, now=int(time.time()))
            store.upsert_readai_meeting(**row)
            m = {**m, **row}
        except Exception as e:  # noqa: BLE001
            print(f"  (could not re-fetch {mid}: {e})")

    # DON'T recap a meeting the app hasn't finalized yet. Post-call transcription
    # + summarization lags the meeting by minutes-to-hours, and until it's done
    # the record has end_time_ms == null and no content. Recapping now produces an
    # empty "done" task that is never revisited (the idempotent skip below fires
    # forever after). Skip while unfinalized; poll's 2-day lookback re-checks it
    # each fire until content lands. (If end_time_ms stays null for >2 days it
    # likely never recorded — bot no-show — and correctly gets no recap.)
    if not m.get("end_time_ms"):
        print(f"  skip ({RECORDER} still processing / not finalized): {(m.get('title') or '')[:50]}")
        return 0, False

    # Date the task to the meeting time → timeline ranking. Fall back to start.
    ms = int(m.get("end_time_ms") or 0) or int(m.get("start_time_ms") or 0)
    when = int(ms / 1000) if ms else int(time.time())
    title = (m.get("title") or "Meeting").strip()

    # OWNERSHIP POLICY (identity layer): automation-spawned
    # tasks are owned by the AUTOMATION'S ACCOUNT — recaps stay owned
    # by the primary user ON PURPOSE (this is not the audit's misattribution
    # bug; do not "fix" this to readai_meetings.owner_email). Access for the
    # people in the meeting comes from the attendee AUTO-SHARE below, which
    # shares the task (via='<source>-attendee') with every attendee who is a
    # registered org user — owner unchanged.
    task_number, _ = store.get_or_create_task(
        thread_ts=thread_ts,
        session_uuid=str(uuid.uuid4()),
        conversation_id=thread_ts,
        local_task_id=thread_ts,
        user_message=title[:200],
        now=when,  # date the task to the meeting time → timeline ranking
        task_kind=TASK_KIND,
        owner_email=_primary() or None,
    )
    # Attendee auto-share — every run (idempotent), so a re-poll of a meeting
    # whose participants filled in late still grants access.
    try:
        shared = share_recap_with_attendees(store, task_number, m)
        if shared:
            print(f"  shared recap task #{task_number} with: {', '.join(shared)}")
    except Exception as e:  # noqa: BLE001 — sharing never blocks the recap
        print(f"  (attendee share failed for task #{task_number}: {e})")

    # Idempotent: skip if we already produced a follow-up for this meeting.
    msgs = store.list_vulcan_messages(task_number)
    if any((x.get("author") or "").lower() == "echo" for x in msgs):
        return task_number, False

    ws = _neo_paths.workspace_base() / f"ra-{uuid.uuid4().hex[:10]}"
    ws.mkdir(parents=True, exist_ok=True)
    result = _run_batch(runner,
        prompt=_meeting_prompt(m),
        workspace=ws,
        session_uuid=str(uuid.uuid4()),
        resume=False,
        extra_flags=["--append-system-prompt", build_prompt()],
        store=store,
        thread_ts=thread_ts,
        task_number=task_number,
        backend="cli",  # stable backend (same as Teams/web)
    )
    reply = (getattr(result, "final_text", None) or "").strip()
    if not reply:
        return task_number, False

    # Strip + record the tools-used + AI summary tags Neo declared.
    try:
        from neo.web import turn_meta  # type: ignore
        reply, tools, summary, _title = turn_meta.extract(reply)
    except Exception:  # noqa: BLE001
        tools, summary = [], None
    reply = _cards_out(store, task_number, reply, when)
    # Append at the MEETING time so last_active stays anchored to the timeline
    # (the reconciler bumps last_active to the newest message's created_at).
    store.append_vulcan_message(
        task_number=task_number, author="echo", source=SOURCE, body=reply, now=when,
    )
    store.update_task(task_number, status="done", completed_at=when, now=when)
    # tools_used (union) + AI summary subtitle (title stays = meeting title).
    store.apply_turn_meta(task_number, tools=tools, summary=summary)
    # Warm the client-logo cache for this meeting (network ok here, off the
    # request path) so the task list can serve the icon instantly.
    try:
        from neo.web import org_logos  # type: ignore

        org_logos.logo_for_meeting_task(store, thread_ts, fetch=True)
    except Exception:  # noqa: BLE001
        pass
    return task_number, True


import re as _re

_LOGO_URL_RE = _re.compile(r"LOGO_URL:\s*<?([^\s<>]+)", _re.I)


def smart_logo(store, runner, domain: str, context: str = "",
               requester: str | None = None) -> str | None:
    """Clever tier: ask Neo to find the org's REAL logo (web search + fetch
    their official site / a clean image), then fetch + cache it. Returns the
    cached data URI or None. Skips if a brain-sourced logo is already cached."""
    from neo.web import org_logos  # type: ignore

    domain = org_logos.normalize_domain(domain)
    if not domain:
        return None
    if org_logos.cached_source(store, domain) == "brain":
        return None  # already have a good one

    prompt = (
        f"Find the official logo image for the organization at domain '{domain}'."
        + (f" Context: {context}." if context else "")
        + " Use web search and/or fetch their official website (look for og:image, "
        "an apple-touch-icon, or a header <img> whose name/alt says 'logo'). "
        "Return a SMALL raster image — a PNG around 128-256px is ideal (app "
        "icons / favicons / thumbnails are fine); a transparent background is a "
        "plus. AVOID large full-size SVGs (>100KB). For Wikimedia/Wikipedia "
        "images, use the RENDERED THUMBNAIL PNG url (the "
        "'/thumb/.../128px-Name.svg.png' form), never the raw .svg. A reputable "
        "source is fine for public entities. Verify it really is their logo. "
        "Return ONLY one line:\n"
        "LOGO_URL: <direct https url to the small logo image>\n"
        "or 'LOGO_URL: none' if you cannot find a real one. No other text."
    )
    found = _smart_logo_lookup(store, runner, domain, prompt, requester)
    if found is None:
        org_logos.brain_miss_put(store, domain)  # don't pay for this again for 7 days
    return found


def _smart_logo_lookup(store, runner, domain, prompt, requester):
    from neo.web import org_logos  # type: ignore

    try:
        r = _run_batch(runner,
            prompt=prompt,
            workspace=Path(_neo_paths.workspace_base()) / f"logo-{uuid.uuid4().hex[:8]}",
            session_uuid=str(uuid.uuid4()),
            resume=False,
            extra_flags=[],
            backend="cli",
            # The task's requester pays (router decides). None =
            # unknown principal = the router refuses, and the favicon wins.
            requester_email=requester,
        )
    except Exception:  # noqa: BLE001
        return None
    text = getattr(r, "final_text", "") or ""
    m = _LOGO_URL_RE.search(text)
    url = m.group(1).strip().strip("<>\"'") if m else None
    if not url or url.lower() == "none" or not url.startswith("http"):
        return None
    got = org_logos._fetch(url)
    if not got:
        return None
    import base64

    data, ctype = got
    data_uri = f"data:{ctype};base64," + base64.b64encode(data).decode()
    org_logos.cache_put(store, domain, data_uri, "brain")
    return data_uri


MAX_CLAUDE_LOGO_LOOKUPS_PER_POLL = 3  # each is a paid Claude turn


def warm_icons(store, runner=None, limit: int = 80) -> int:
    """Resolve + cache org-logo icons for recent tasks (network ok here, off the
    request path). Per unique client domain: try the clever brain resolver
    first (real logo), then favicon. Returns #domains resolved."""
    from neo.web import org_logos  # type: ignore

    n = 0
    lookups = 0
    seen: set[str] = set()
    for recent in store.list_recent_tasks(limit=limit):
        num = recent.get("task_number")
        task = store.get_task(num) if num is not None else None
        if not task:
            continue
        domain = org_logos.task_domain(store, task)
        if not domain or domain in seen:
            continue
        seen.add(domain)
        try:
            url = None
            if (runner is not None
                    and lookups < MAX_CLAUDE_LOGO_LOOKUPS_PER_POLL
                    and org_logos.cached_source(store, domain) != "brain"
                    and not org_logos.brain_miss_fresh(store, domain)):
                lookups += 1
                url = smart_logo(store, runner, domain,
                                 context=task.get("user_message") or "",
                                 requester=task.get("owner_email"))
            if not url:
                url = org_logos.resolve(store, domain, fetch=True)  # favicon fallback
            if url:
                n += 1
        except Exception:  # noqa: BLE001
            pass
    return n


def warm_app_icons(store) -> int:
    """Cache the org-logo for every known tool/app (turn_meta.KNOWN_APPS) so the
    tools-used chips always render a real logo, never a letter-badge fallback.
    Cache-first: only missing domains hit the network. Runs off the request path.
    Fixes intermittently-missing chip icons (e.g. ClickUp, Outlook)."""
    from neo.web import org_logos, turn_meta  # type: ignore

    n = 0
    for _key, (_label, domain, _aliases) in turn_meta.KNOWN_APPS.items():
        try:
            if org_logos.resolve(store, domain, fetch=False):
                continue  # already cached
            if org_logos.resolve(store, domain, fetch=True):
                n += 1
        except Exception:  # noqa: BLE001 — never let a logo fetch break the poll
            pass
    return n


def _meetings_since(store, since_ms: int) -> list[dict]:
    """Cached meetings whose start OR end is >= since_ms, freshest first.
    Unlike ``readai_meetings_since`` (end_time_ms only) this COALESCEs to
    start_time_ms, so meetings with a null end (129 of 210 in the cache) are
    still picked up and dated correctly."""
    cols = [
        "id", "title", "start_time_ms", "end_time_ms", "owner_email",
        "participants_json", "summary", "action_items_json", "transcript",
    ]
    with store._conn() as c:
        rows = c.execute(
            f"""SELECT {', '.join(cols)} FROM readai_meetings
                WHERE COALESCE(end_time_ms, start_time_ms, 0) >= ?
                ORDER BY COALESCE(end_time_ms, start_time_ms, 0) DESC""",
            (since_ms,),
        ).fetchall()
    return [dict(zip(cols, r)) for r in rows]


# ---- Task-per-meeting brain lifecycle ------------------------
#
# neo/domain/triage.py creates the meeting tasks (DB-only). This module drives
# the brain: a PREP+VERIFY pass (research + auto-ensure the notetaker
# on online meetings) for meetings starting within 48h, and a POST pass
# (recap / follow-ups / suggested actions from the transcript) once the
# meeting's due time has passed. Both run on the same 15-min cadence as the
# recorded-meeting `poll`, dispatched via `python -m neo.web.automations meetings`.
#
# Model for these runs — passed to runner.run via the same model= kwarg
# process_meeting relies on the runner to plumb into the CLI --model flag /
# SDK options.model.
#
# None means "whatever spawn_options.resolve_model() resolves to", so meeting
# automations follow the org default instead of pinning their own. It was
# pinned to claude-fable-5; the owner dropped Fable as the default,
# and there is no reason meeting synthesis should differ from everything else.

MEETING_MODEL = None
PREP_LOOKAHEAD_MS = 48 * 3600 * 1000
# POST match window around the scheduled meeting: [start-15m, end+3h].
POST_MATCH_PRE_MS = 15 * 60 * 1000
POST_MATCH_POST_MS = 3 * 3600 * 1000


def _meeting_online(task: dict) -> bool:
    return bool((task.get("meeting_join_url") or "").strip())


def _fmt_meeting_when(start_ms: int | None, end_ms: int | None) -> str:
    def _one(ms):
        if not ms:
            return "(unknown)"
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).strftime(
            "%a %b %-d, %Y %H:%M UTC"
        )
    return f"{_one(start_ms)} – {_one(end_ms)}"


def _prep_prompt(task: dict) -> str:
    subject = (task.get("user_message") or "Meeting").strip()
    join_url = task.get("meeting_join_url") or ""
    online = _meeting_online(task)
    when = _fmt_meeting_when(task.get("meeting_start_ms"), task.get("meeting_end_ms"))
    if _MEETINGS:
        verify = f" + VERIFY-{RECORDER.upper()} branches"
        capture = (f"2. If this meeting is ONLINE (has a join URL), ensure the {RECORDER} "
                   f"notetaker will join by {_MEETINGS.capture_step}.")
    else:
        verify = " branch"
        capture = "2. No meeting recorder is installed: say nobody will take notes for them."
    return (
        "Automated meeting PREP. STAGE=PREP.\n"
        "An upcoming calendar meeting needs a prep brief. Follow the "
        f"meeting-prep skill's PREP{verify}. Be concise and "
        "skimmable, no preamble.\n\n"
        f"Meeting: {subject}\n"
        f"When: {when}\n"
        f"Online: {'yes' if online else 'no (in-person / no join URL)'}\n"
        f"Join URL: {join_url or '(none)'}\n\n"
        "Do two things:\n"
        "1. Research the attendees + their company (web + CRM if "
        "available) and pull related prior Neo tasks / emails / past "
        f"{f'{RECORDER} ' if _MEETINGS else ''}calls. Produce a skimmable brief: attendees, company one-liner, open "
        "threads, talking points.\n"
        f"{capture} If it's in-person / has no join URL, FLAG clearly that a "
        "notetaker can't auto-join."
    )


def _post_prompt(task: dict, meeting: dict | None) -> str:
    subject = (task.get("user_message") or "Meeting").strip()
    when = _fmt_meeting_when(task.get("meeting_start_ms"), task.get("meeting_end_ms"))
    if meeting:
        transcript = (meeting.get("transcript") or "")[:6000]
        summary = meeting.get("summary") or "(none captured)"
        ai = meeting.get("action_items_json")
        try:
            ai = json.loads(ai) if ai else []
        except Exception:  # noqa: BLE001
            ai = []
        parts = meeting.get("participants_json")
        try:
            parts = json.loads(parts) if parts else []
        except Exception:  # noqa: BLE001
            parts = []
        body = (
            f"Summary:\n{summary}\n\n"
            f"Action items (raw from {RECORDER}): {ai}\n\n"
            f"Participants: {parts}\n\n"
            f"Transcript excerpt:\n{transcript}\n\n"
        )
    else:
        body = (
            f"No {RECORDER} transcript was captured for this meeting (the notetaker "
            "may not have joined, or it was in-person). Say so plainly and offer "
            "to follow up.\n\n"
        )
    return (
        "Automated meeting POST-mortem. STAGE=POST.\n"
        "The meeting has ended. Turn it into a useful follow-up per the "
        "meeting-prep skill's POST branch. Be concise and skimmable, no "
        "preamble.\n\n"
        f"Meeting: {subject}\n"
        f"When: {when}\n\n"
        f"{body}"
        "Output exactly three sections:\n"
        "*Recap* — 2-3 sentences.\n"
        "*Follow-up tasks* — bullets: who owes what, with a due date if stated.\n"
        "*Suggested actions* — concrete next steps you (Neo) could take "
        "(draft — never send — a follow-up email, propose ClickUp tasks, book "
        "a follow-up)."
    )


def _match_recorded_meeting(store, task: dict) -> dict | None:
    """Find a recorded meeting overlapping this task's window [start-15m,
    end+3h], scored by time overlap + title/participant token overlap. Reuses
    _meetings_since to pull candidates from the cache."""
    from neo.core.storage import _tokenize_for_match  # type: ignore

    start_ms = int(task.get("meeting_start_ms") or 0)
    end_ms = int(task.get("meeting_end_ms") or 0)
    if not start_ms:
        return None
    win_lo = start_ms - POST_MATCH_PRE_MS
    win_hi = (end_ms or start_ms) + POST_MATCH_POST_MS

    candidates = _meetings_since(store, win_lo)
    subj_tokens = _tokenize_for_match(task.get("user_message") or "")

    best = None
    best_score = 0.0
    for m in candidates:
        m_start = int(m.get("start_time_ms") or 0)
        m_end = int(m.get("end_time_ms") or 0) or m_start
        if not m_start:
            continue
        # Require the recorded meeting to START inside the window (a call that
        # started 3h+ after the scheduled end is a different meeting).
        if m_start < win_lo or m_start > win_hi:
            continue
        # Time proximity: closeness of starts, normalized to the window width.
        span = max(1, win_hi - win_lo)
        time_score = 1.0 - min(1.0, abs(m_start - start_ms) / span)
        # Title/participant token overlap.
        m_tokens = _tokenize_for_match(m.get("title") or "")
        parts = m.get("participants_json")
        try:
            parts = json.loads(parts) if parts else []
        except Exception:  # noqa: BLE001
            parts = []
        for p in parts:
            if isinstance(p, str):
                m_tokens |= _tokenize_for_match(p)
            elif isinstance(p, dict):
                m_tokens |= _tokenize_for_match(
                    " ".join(str(v) for v in p.values() if isinstance(v, str))
                )
        overlap = 0.0
        if subj_tokens and m_tokens:
            inter = subj_tokens & m_tokens
            union = subj_tokens | m_tokens
            overlap = len(inter) / len(union) if union else 0.0
        score = 0.6 * time_score + 0.4 * overlap
        if score > best_score:
            best_score, best = score, m
    return best


def _spawn_meeting_turn(store, runner, build_prompt, task, *, prompt, stage):
    """Spawn the brain for one meeting task turn, reusing process_meeting's
    owner/session/runner wiring. Appends the reply as the task's echo message
    and returns the stripped reply text ('' on empty/failure)."""
    tn = task["task_number"]
    thread_ts = task.get("thread_ts") or f"meeting-{task.get('meeting_event_id')}"
    owner = task.get("owner_email") or _primary()
    ws = _neo_paths.workspace_base() / f"mtg-{uuid.uuid4().hex[:10]}"
    ws.mkdir(parents=True, exist_ok=True)
    result = _run_batch(runner,
        prompt=prompt,
        workspace=ws,
        session_uuid=str(uuid.uuid4()),
        resume=False,
        extra_flags=["--append-system-prompt", build_prompt(user=owner)],
        store=store,
        thread_ts=thread_ts,
        task_number=tn,
        backend="cli",  # stable backend (same as process_meeting)
        model=MEETING_MODEL,  # None -> the org default
    )
    reply = (getattr(result, "final_text", None) or "").strip()
    if not reply:
        print(f"  #{tn} {stage}: empty reply")
        return ""
    try:
        from neo.web import turn_meta  # type: ignore
        reply, tools, summary, _title = turn_meta.extract(reply)
    except Exception:  # noqa: BLE001
        tools, summary = [], None
    now = int(time.time())
    reply = _cards_out(store, tn, reply, now)
    store.append_vulcan_message(
        task_number=tn, author="echo", source=SOURCE, body=reply, now=now,
    )
    try:
        store.apply_turn_meta(tn, tools=tools, summary=summary)
    except Exception:  # noqa: BLE001
        pass
    return reply


def process_meeting_prep(store, runner, build_prompt, task) -> bool:
    """PREP + VERIFY-the-recorder for one meeting task. Skips if an echo message
    already exists (idempotent). Advances stage 'prep' -> 'verified'."""
    tn = task["task_number"]
    msgs = store.list_vulcan_messages(tn)
    if any((x.get("author") or "").lower() == "echo" for x in msgs):
        # Already prepped — just advance the stage so we stop re-listing it.
        store.set_meeting_stage(tn, "verified")
        return False
    reply = _spawn_meeting_turn(
        store, runner, build_prompt, task,
        prompt=_prep_prompt(task), stage="PREP",
    )
    store.set_meeting_stage(tn, "verified")
    return bool(reply)


def process_meeting_post(store, runner, build_prompt, task) -> bool:
    """POST pass for one due meeting task. Matches a recorded meeting in the
    window, spawns the brain, appends the recap, advances stage -> 'post'
    (clearing the due time). Runs even with no transcript match."""
    tn = task["task_number"]
    meeting = None
    try:
        meeting = _match_recorded_meeting(store, task)
    except Exception as e:  # noqa: BLE001
        print(f"  #{tn} POST: match failed ({e})")
    reply = _spawn_meeting_turn(
        store, runner, build_prompt, task,
        prompt=_post_prompt(task, meeting), stage="POST",
    )
    readai_id = str(meeting.get("id")) if meeting and meeting.get("id") else None
    store.set_meeting_stage(tn, "post", readai_id=readai_id, clear_due=True)
    return bool(reply)


def process_meetings(store, runner, build_prompt) -> tuple[int, int]:
    """Run the PREP+VERIFY and POST passes. Returns (prepped, posted)."""
    now_ms = int(time.time() * 1000)
    now_secs = int(time.time())

    prepped = 0
    prep_nums = store.list_meeting_tasks_for_prep(now_ms, PREP_LOOKAHEAD_MS)
    print(f"automations(meetings): {len(prep_nums)} task(s) for PREP")
    from neo.domain.meeting_scan import meeting_prep_enabled  # type: ignore
    prep_on: dict = {}  # owner -> setting, read once per pass
    for tn in prep_nums:
        task = store.get_task(tn)
        if not task:
            continue
        # Settings -> "Meeting prep threads" OFF: skip PREP for this owner's
        # tasks. Leave the stage alone (no advance, no cancel) so the task is
        # untouched; POST below still runs for it.
        owner = (task.get("owner_email") or "").strip().lower()
        if owner not in prep_on:
            prep_on[owner] = meeting_prep_enabled(store, owner)
        if not prep_on[owner]:
            print(f"  #{tn} PREP skipped: meeting prep threads off for {owner}")
            continue
        try:
            if process_meeting_prep(store, runner, build_prompt, task):
                prepped += 1
                print(f"  #{tn} PREP done: {(task.get('user_message') or '')[:50]}")
        except Exception as e:  # noqa: BLE001
            print(f"  FAILED prep #{tn}: {e}")

    posted = 0
    due_nums = store.list_due_meeting_tasks(now_secs)
    print(f"automations(meetings): {len(due_nums)} task(s) due for POST")
    for tn in due_nums:
        task = store.get_task(tn)
        if not task:
            continue
        # Only POST meetings that actually exist as meeting tasks (defensive:
        # list_due_meeting_tasks keys on meeting_due_at which is meeting-only).
        if not task.get("meeting_event_id"):
            continue
        try:
            if process_meeting_post(store, runner, build_prompt, task):
                posted += 1
                print(f"  #{tn} POST done: {(task.get('user_message') or '')[:50]}")
        except Exception as e:  # noqa: BLE001
            print(f"  FAILED post #{tn}: {e}")

    print(f"automations(meetings): prepped {prepped}, posted {posted}")
    return prepped, posted


def _run_meetings() -> int:
    _setup_env()
    from neo.core import runner  # type: ignore
    from neo.core.shared_prompts import build_slack_prompt  # type: ignore
    from neo.core.storage import Store  # type: ignore

    db = os.environ.get("NEO_STATE_DB") or _neo_paths.state_db_path()
    store = Store.system(Path(db), reason="automation runner")

    # Reconcile the calendar FIRST, so a meeting that just entered the 36-hour
    # creation window gets its task AND its prep brief in this same pass.
    #
    # This poll runs every 15 min, 7 days a week; the scan used to ride the
    # Mon..Fri email-triage timer, which meant a Monday 8am meeting (in-window
    # from ~Saturday 8pm PT) was only minted at Monday 07:07 and briefed
    # minutes before it started. Idempotent + fail-open, so a 15-minute
    # cadence is safe and a calendar hiccup cannot stop the lifecycle below.
    try:
        from neo.domain.meeting_scan import scan_and_create_meeting_tasks  # type: ignore

        counts = scan_and_create_meeting_tasks(store)
        # print(), not log.info(): this module configures no logging, so an
        # INFO record is dropped and the scan would be invisible in
        # data/automations.log -- unverifiable in prod.
        if counts is None:
            print("automations(meetings): calendar scan FAILED (see warning)")
        else:
            print(
                "automations(meetings): calendar scan "
                f"{counts['created']} created / {counts['updated']} updated "
                f"/ {counts['cancelled']} cancelled"
            )
    except Exception as e:  # noqa: BLE001 — never block the lifecycle
        print(f"automations(meetings): calendar scan failed: {e}")

    process_meetings(store, runner, build_slack_prompt)
    return 0


def _run(days: int | None, mode: str) -> int:
    _setup_env()
    from neo.core import runner  # type: ignore
    from neo.core.shared_prompts import build_slack_prompt  # type: ignore
    from neo.core.storage import Store  # type: ignore

    db = os.environ.get("NEO_STATE_DB") or _neo_paths.state_db_path()
    store = Store.system(Path(db), reason="automation runner")
    try:
        client = _MEETINGS.open_client(store) if _MEETINGS else None
    except Exception:  # noqa: BLE001 — re-fetch is best-effort
        client = None

    if mode == "backfill":
        since = int((time.time() - (days or 7) * 86400) * 1000)
    else:  # poll: last 2 days, idempotent skip handles the overlap
        since = int((time.time() - 2 * 86400) * 1000)

    # Recaps are filed under the meeting app's id: without the app, meetings
    # left in the cache must not be recapped again under another id.
    meetings = _meetings_since(store, since) if _MEETINGS else []
    print(f"automations: {len(meetings)} meetings since cursor ({mode})")
    ran = 0
    for m in meetings:
        try:
            tn, did = process_meeting(store, runner, build_slack_prompt, client, m)
            print(f"  #{tn} {'created' if did else 'skip (done)'}: {(m.get('title') or '')[:50]}")
            ran += 1 if did else 0
        except Exception as e:  # noqa: BLE001
            print(f"  FAILED {m.get('id')}: {e}")
    print(f"automations: created {ran} new meeting tasks")
    warmed = warm_icons(store, runner)
    print(f"automations: warmed {warmed} task icons")
    app_warmed = warm_app_icons(store)
    print(f"automations: warmed {app_warmed} app/tool icons")
    return 0


# ---------------------------------------------------------------------------
# Scheduled app automations — a RUNTIME capability, not a feature per card.
#
# An app lives as a record in the database and the runtime environment, never in
# the platform's git tree. Changing an app must not need a platform change: one
# org's card (its credential path, its API, its JSON shape) is not hardcoded
# here.
#
# The record already carried the script (app_automations) and the sandbox
# already ran it (app_runner). Only two things were missing, and NEITHER is
# about any particular app: nothing ran a script on a cadence, and a script's
# return value had nowhere to land. So that is all this adds. A card that
# refreshes itself is now a record with a `schedule` on it — data, live the
# moment it is written, no commit, no deploy, no restart.
#
# What stays OUT of the repo as a result: which app, which API, which key,
# which card, how often. Adding the next one is an add_app() call.
# ---------------------------------------------------------------------------


def _due_apps(now: float) -> list[tuple[dict, dict]]:
    """(spec, schedule) for every app whose cadence has elapsed.

    Due-ness is read from the app_runs table rather than a new column, so a
    run recorded by ANY path — the tick, a turn, the CLI — counts. A slug that
    has never run is due immediately.
    """
    from neo.domain import app_automations, app_pins  # type: ignore
    from neo.domain import org_apps  # type: ignore

    out: list[tuple[dict, dict]] = []
    for spec in org_apps.list_specs(viewer=None):
        if spec.get("_archived"):
            continue
        try:                    # a schedule runs as the owner, so in the owner's version
            pin = app_pins.resolve(spec["slug"], org_apps._owner_of(spec["slug"]))
        except app_pins.PinBroken as e:
            if isinstance(spec.get("schedule"), dict):
                print(f"  {spec['slug']}: not run: {e}")
            continue
        if pin is not None:
            spec = pin.spec
        sched = spec.get("schedule")
        if not isinstance(sched, dict):
            continue
        period = org_apps.SCHEDULE_EVERY.get(sched.get("every"))
        if not period:
            continue
        runs = app_automations.recent_runs(spec["slug"], limit=1)
        last = (runs[0].get("started_at") or 0) if runs else 0
        if now - float(last) >= period:
            out.append((spec, sched))
    return out


def merge_result_into_card(writes: dict, owner: str | None, result) -> str:
    """Merge a run's result into the target app's data store.

    MERGE, not replace: two sources can feed one card on different clocks
    (a 15-minute API pull beside a monthly one), and a replacing write would
    make each refresh silently delete the other's figure.
    """
    from neo.domain import app_ui  # type: ignore

    if not isinstance(result, dict):
        return "result was not an object — nothing merged"
    slug = writes["app"]
    key = writes["key"]
    scope = writes.get("scope", "user")
    viewer = (writes.get("viewer") or owner or "").strip().lower() or None
    try:
        existing = json.loads(app_ui.data_get(slug, key, scope=scope, viewer=viewer) or "{}")
    except (ValueError, TypeError):
        existing = {}
    if not isinstance(existing, dict):
        existing = {}
    merged = dict(existing)
    for field, value in result.items():
        if field == "sources" and isinstance(value, dict):
            srcs = dict(merged.get("sources") or {})
            srcs.update(value)
            merged["sources"] = srcs
        else:
            merged[field] = value
    app_ui.data_put(slug, key, json.dumps(merged), scope=scope, viewer=viewer)
    return f"merged into {slug}/{key} ({scope})"


def landing_facts(slug: str, runner: str | None = None) -> tuple:
    """What decides where a run's result goes and what makes it: the record,
    its schedule and its script, in the version ``runner`` gets (default: the
    owner), and that version. Taken before the run, compared after it."""
    from neo.domain import app_pins, org_apps  # type: ignore

    stamp = org_apps.record_stamp(slug)
    try:
        spec, auto, pin = app_pins.effective(slug, runner or org_apps._owner_of(slug))
    except app_pins.PinBroken as e:
        return stamp, None, None, f"unusable {e.version}"
    return (stamp, json.dumps((spec or {}).get("schedule"), sort_keys=True, default=str),
            (auto or {}).get("sha256"), pin.version if pin else None)


def land_result(slug: str, stamp, fallback_owner: str | None, result) -> str:
    """Put a finished run's result in the card its record writes to.

    ``stamp`` is landing_facts(slug) from BEFORE the run. A person may have
    said yes to a schedule and the script shown with it while an older script
    was still running: that run's result is not what they saw. Both ends are
    checked against the live records, because either name can have been deleted
    and registered by someone else: the result must not go where the new owner
    of the script's name points, nor into a stranger's app that took the
    card's name.

    The card is the owner's, so it takes only what the owner's version makes:
    somebody fixed to another version sees their result, and it is not stored.
    """
    from neo.domain import app_leftovers, app_pins, app_ui, org_apps  # type: ignore

    owner = org_apps._owner_of(slug)
    try:
        sched = (app_pins.effective(slug, owner)[0] or {}).get("schedule")
    except app_pins.PinBroken as e:
        return f"result not stored: {e}"
    writes = sched.get("writes") if isinstance(sched, dict) else None
    if not isinstance(writes, dict):
        return ""
    now = landing_facts(slug)
    if now[0] != stamp[0]:
        return "result not stored: the app was deleted during the run"
    if now[:3] != stamp[:3] and now[3] != stamp[3]:
        return "result not stored: this run used another version of the app than its owner's"
    if now[:3] != stamp[:3]:
        return "result not stored: the app's schedule or script changed during the run"
    card = writes["app"]
    # `viewer` is the author's own text: without this a member's record could
    # change what the card shows any person they name.
    if (owner and writes.get("scope", "user") != "shared"
            and str(writes.get("viewer") or owner).strip().lower() != owner
            and not org_apps.can_manage(card, owner)):
        return f"result not stored: only the managers of '{card}' may fill it for someone else"
    if org_apps.get_spec(card) is None:
        if not app_leftovers.is_shipped(card):
            return f"result not stored: there is no app '{card}'"
    elif owner and not org_apps.can_view(card, owner):
        return f"result not stored: {owner} cannot see '{card}'"
    elif not app_ui.data_allowed(org_apps.get_spec(card), str(writes.get("key") or ""), "write",
                                 scope=writes.get("scope", "user"),
                                 is_manager=lambda: org_apps.can_manage(card, owner)):
        return f"result not stored: only the managers of '{card}' may change '{writes.get('key')}'"
    return merge_result_into_card(writes, owner or fallback_owner, result)


def _run_app_automations() -> int:
    """Run every app automation that is due. Costs no model tokens: this
    executes the record's own script in the sandbox, it does not open a turn."""
    _setup_env()
    from neo.core import removed_members  # type: ignore
    from neo.domain import app_runner  # type: ignore
    from neo.domain import org_apps  # type: ignore

    now = time.time()
    due = _due_apps(now)
    print(f"automations: {len(due)} app automation(s) due")
    for spec, _sched in due:
        slug = spec["slug"]
        stamp = landing_facts(slug)
        owner = org_apps._owner_of(slug)
        try:
            if removed_members.refused_here(owner):
                print(f"  {slug}: skipped, its owner was removed")
                continue
            res = app_runner.run(slug, requester=owner)
        except Exception as e:  # noqa: BLE001 — one bad app must not stop the rest
            print(f"  {slug}: FAILED to launch: {e}")
            continue
        if not getattr(res, "ok", False):
            print(f"  {slug}: run failed: {getattr(res, 'error', None)}")
            continue
        try:
            note = land_result(slug, stamp, owner, getattr(res, "result", None))
        except Exception as e:  # noqa: BLE001
            note = f"result not stored: {e}"
        print(f"  {slug}: ok {note}")
    return 0


def _run_spend() -> int:
    """Refresh the spend monitor's transcript-derived half.

    Costs no model tokens and opens no turn: it reads the bytes appended to
    Claude Code's own transcripts since the last pass and republishes the
    card. Everything an API can answer -- the invoice, the daily/hourly
    series, the minute-level burn trace -- comes from the `anthropic_cost`
    APP RECORD on the `apps` tick instead, because that needs no repo code.
    What is left here is only what no endpoint exposes: seat (OAuth) spend,
    which never reaches the org report at all, and per-Neo-thread
    attribution, which the report cannot group by.

    Lives on this tick rather than in its own unit for one reason: a card on
    Home must not freeze quietly, and the loop that spawns this already has
    Restart=always and the stall watchdog behind it. A second always-on
    process would have been a second thing that can die unnoticed -- plus a
    root install step -- to buy a cadence nobody steers on.
    """
    _setup_env()
    sys.path.insert(0, str(REPO / "tools"))
    try:
        import spendmon  # type: ignore
    except Exception as e:  # noqa: BLE001
        print(f"automations(spend): monitor unavailable: {e}")
        return 0
    try:
        out = spendmon.once()
    except Exception as e:  # noqa: BLE001 -- never let one pass kill the tick
        print(f"automations(spend): pass FAILED: {e}")
        return 0
    print(f"automations(spend): {out['responses']} new response(s), "
          f"published={out['pushed']}")
    return 0


def main() -> int:
    args = sys.argv[1:]
    mode = args[0] if args else "poll"
    days = None
    if "--days" in args:
        try:
            days = int(args[args.index("--days") + 1])
        except (ValueError, IndexError):
            days = 7
    if mode == "meetings":
        return _run_meetings()
    if mode == "apps":
        return _run_app_automations()
    if mode == "spend":
        return _run_spend()
    if mode == "warm-icons":
        _setup_env()
        from neo.core import runner  # type: ignore
        from neo.core.storage import Store  # type: ignore

        db = os.environ.get("NEO_STATE_DB") or _neo_paths.state_db_path()
        store = Store.system(Path(db), reason="automation runner")
        print(f"automations: warmed {warm_icons(store, runner)} task icons")
        return 0
    return _run(days, "backfill" if mode == "backfill" else "poll")


if __name__ == "__main__":
    raise SystemExit(main())
