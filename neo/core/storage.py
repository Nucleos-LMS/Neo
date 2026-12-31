"""SQLite-backed mapping: Slack thread_ts -> Claude session UUID.

One row per Slack thread. We keep the session UUID stable across messages in
a thread so `claude --resume <uuid>` continues the same conversation.
"""
from __future__ import annotations


import json
import logging
import os
from neo.core.config import setting
import re
import sqlite3
import sys
import time
import uuid

from neo.core import db_telemetry as _db_telemetry
from neo.core import removed_members as _removed_members
from neo.core import deleted_accounts as _deleted_accounts

# Almost nothing here logs: only best-effort side effects, which must report a
# failure somewhere rather than swallow it silently.
log = logging.getLogger("neo.core.storage")

# Per-echo-user settings defaults. draft_confirm_channels is the PRIORITY order
# of chat channels Neo uses to confirm an email draft with the requester; email
# is the implicit fallback when the user has none of these. Only these keys are
# accepted/persisted (unknown keys are ignored).
# vault:<id> pins a vault entry to the Apps page; the tile only
# resolves for its owner, since the entry list is owner-scoped.
_PINNED_APP_ID_RE_SRC = r"^(builtin|neo|conn|vault):[a-z0-9][a-z0-9_.-]{0,79}$"
_PINNED_APPS_MAX = 48

DEFAULT_USER_SETTINGS: dict = {
    # Per-user phone connection (owner decision): the user's claimed Neo
    # number, primary callback number, and allowed inbound callers.
    "phone": {},
    "draft_confirm_channels": ["web", "slack", "teams"],
    # Federated contacts typeahead sources for draft-card address fields. The
    # default is the full contacts-capable slug set (the keys of the API layer's
    # ``_CONTACT_SOURCES`` — ms_graph/slack real, hubspot/google_primary stubbed).
    # Hardcoded here to keep storage import-light (no registry import). The UI
    # intersects this with actually-connected apps before showing toggles.
    "contacts_apps": ["ms_graph", "slack", "hubspot", "google_primary"],
    # Apps grid pins, shown in the very top section. Ordered tile ids: "builtin:<key>",
    # "neo:<app slug>", "conn:<catalog id>". Layout only — the grid re-checks
    # that each pinned app still exists and is visible to this person.
    "pinned_apps": [],
    # Mirror-by-default: when a new thread is created, auto-connect it to these
    # channels so it mirrors there without connecting per-thread. Stored +
    # surfaced now; auto-connect-on-create enforcement is a backend follow-up.
    "mirror_default_slack": False,
    "mirror_default_teams": False,
    # Keep echo@ on the Cc of emails Neo drafts FOR this user. OFF by default
    # (owner decision): every drafted reply carried a bot address onto a
    # human thread nobody had asked to add it to. Turning it ON restores the
    # old behavior — echo@ rides along so its inbound monitoring sees replies.
    "email_cc_echo": False,
    # PER-PROVIDER EMAIL FOOTERS (owner decision): a
    # signature appended to mail Neo drafts/sends FROM this person's own
    # accounts. {"m365": html, "google_<slug>": html}. Never added to mail
    # sent as Neo. Validated + sanitized in set_user_settings
    # (neo/domain/email_footer.py); a partial dict merges, "" deletes a key.
    "email_footers": {},
    # IANA zone this person's wall-clock times mean (reminders today; any
    # future "at 9am" feature should read the same key). Empty = fall back to
    # reminders.DEFAULT_TZ. NEVER the server's zone: this box runs UTC, which
    # is already the next calendar day for a Pacific user every evening.
    "timezone": "",
    # Where the app lands on a fresh open. "" = Home. "tab:<route>" for a
    # built-in surface (validated against _VALID_HOMEPAGE_TABS), "app:<slug>"
    # for a user app (slug-shape validated here; the SPA resolves it and falls
    # back to Home when the app isn't visible to this user anymore).
    "homepage": "",
    # NEW-THREAD DEFAULTS (owner decision): the per-thread model picker and
    # the steering wheel both started every thread at the server default, so
    # anyone who always wanted Sonnet, or always wanted self-driving on, had
    # to set it again on every single thread. These two are what a NEW thread
    # this person starts is born with.
    #   default_model: "" = whatever spawn_options.resolve_model() resolves to;
    #     otherwise a model id the picker offers, pinned on the task at birth.
    #   default_self_driving: arm the steering wheel on a thread at birth.
    "default_model": "",
    "default_self_driving": False,
    # HOME DASHBOARD layout (owner decision): the ordered cards on this
    # person's Home grid, so the layout follows them across devices instead
    # of living in one browser's localStorage. None = never customized (the
    # SPA shows its default built-in set); a list = exactly these cards in
    # this order. Each entry: {"id": <built-in id or "app:<slug>">,
    # "size": "md"|"lg"}. Validated in set_user_settings. This list is a
    # LAYOUT, never an authorization: an app card the viewer can no longer
    # see renders as a removable "unavailable" tile, because visibility is
    # re-checked at the app layer on every request, not by this stored list.
    "home_cards": None,
    # HELLO TILE config (owner decision: the greeting splits from the org
    # stats and becomes "deletable and configurable"). None = defaults; else
    # {"name": "<what the greeting calls you>", "show_next": bool (the
    # Next-meeting line), "show_chips": bool (the Needs-you strip)}.
    "hello_card": None,
    # PINNED CARDS (owner decision: "pin cards I want to keep seeing
    # ... right side collapsible dashboard"). A pin is a POINTER
    # {"task": <n>, "card_id": <draft_id/action_id>, "kind": <card kind>,
    # "pinned_at": <epoch>} — never a copy of the card. None = never pinned
    # anything. Like home_cards this list is LAYOUT, never an authorization:
    # the pins API re-resolves every pointer against the viewer's own access
    # on every read, so a pin to a task they can no longer see renders as
    # unavailable, not as that task's content.
    "pinned_cards": None,
    # HANDS-FREE ("auto") GATE (owner decision): autonomous sends in the
    # owner's own voice are OFF per user until they opt in from Settings →
    # Threads with an explicit risk acknowledgment. The per-thread wheel can
    # only arm "auto" while this is on, and the poller downgrades an armed
    # thread whose owner has it off. selfdrive_full_ack_at is stamped
    # SERVER-SIDE by the settings route when the acknowledgment lands — a
    # client-supplied value is dropped there.
    "selfdrive_full_enabled": False,
    "selfdrive_full_ack_at": 0,
    # AUTO-SHIP MY PROMOTIONS (owner decision): a super
    # admin who prefers automatic approval can have Neo approve the OPEN selfmod cards in threads
    # THEY OWN as soon as the gate check has passed. Off by default; the
    # settings route refuses to turn it on for anyone who is not a super
    # admin, and the poller re-checks the role on every tick. Every engine
    # gate (tests, Authorized-By, fast-forward, health + rollback) still runs.
    "auto_ship_own_promotions": False,
    # PER-THREAD SPEND BADGE (owner decision): the running dollar amount on
    # the thread header and every task-list row is OFF unless this person asks
    # for it. It is a diagnostic, not something everyone wants reading over
    # their shoulder on every row, so the default is False and the toggle
    # lives in Settings -> Threads. Display only: the number is still
    # accumulated and still served, the UI just doesn't paint it.
    "show_thread_cost": False,
    # MEETING PREP THREADS: ON = the calendar scan
    # mints a thread for each upcoming meeting and the PREP pass briefs it.
    # OFF = no NEW meeting threads for this owner and PREP skips their
    # existing ones. POST recaps (Read.AI follow-ups) and existing tasks are
    # untouched. Read by neo.domain.meeting_scan + neo.web.automations via
    # meeting_prep_enabled().
    "meeting_prep_threads": True,
    # THIN TASK LIST (owner decision: "an option to toggle on thin
    # mode where each thread line in the tasks list is like only as tall as a
    # Gmail email in the list view"). One ~40px line per thread. Stored here
    # so it follows the person across devices; the SPA mirrors it in
    # localStorage for an instant first paint.
    "task_list_thin": False,
    # HIDE BOT TASKS (hidden on the top level, not while searching). When on, threads that belong to a
    # bot drop out of the root task list; a search still finds them. Display
    # only, per person, OFF by default; the SPA mirrors it in localStorage.
    "task_list_hide_bots": False,
    # HANDS-FREE CROSS-THREAD ALERTS (owner decision): while
    # hands-free is on in one thread, Neo briefly says when it replied or
    # posted a card in another of YOUR threads ("New in an earlier task ...").
    # ON by default; the toggle lives in Settings -> Notifications.
    "handsfree_thread_alerts": True,
    # AUTO-SEND IN MIC MODE. When on, a plain composer
    # dictation (the mic button, not hands-free) that ends counts down on the
    # Send ring and sends, exactly like hands-free's auto-send. OFF by default;
    # the toggle lives in Settings -> General -> Hands-free voice. Never
    # applies to the task-search mic (search never sends).
    "dictation_auto_send": False,
    # KEEP LISTENING AFTER AUTO-SEND (like hands-free mode, but only for
    # listening, not playing back). With
    # dictation_auto_send ALSO on, the composer mic starts a new take after
    # each auto-send; never reads replies aloud. Inert (value kept) while
    # auto-send is off. OFF by default; toggle sits under "Auto-send in mic
    # mode" in Settings -> General -> Hands-free voice.
    "dictation_keep_listening": False,
    # VOICE MEDIA HOOKS: while hands-free is
    # speaking, tell the person's own apps that subscribed to voice events
    # (an app action with "on": [...] and the voice_events permission) so a
    # media app can duck its music. OFF by default; Settings -> General ->
    # Hands-free voice. Server: neo/domain/voice_hooks.py; SPA: lib/voiceHooks.ts.
    "voice_media_hooks": False,
    # "SENT" CHIME: the short two-note sound when a
    # message goes without a tap — every hands-free send (spoken "send", the
    # silence auto-send, Send) and a mic-mode auto-send / spoken "Send.".
    # ON by default; Settings -> General -> Hands-free voice ->
    # "Play a sound when a message sends". SPA: lib/sentChime.ts.
    "sent_chime": True,
    # COLLAPSE REMINDERS.
    # A fired reminder chip in a thread shows a one-line preview and expands
    # on tap. ON by default; the toggle lives in Settings -> Threads.
    "collapse_reminders": True,
    # RAINBOW ROAD: the
    # rolling rainbow behind a Full Autopilot thread's messages is a sub-
    # setting of Full Autopilot, OFF by default. The rainbow steering wheel
    # and task-list dot still mark the mode; only the road is opt-in.
    "rainbow_road": False,
    # SEAT-FIRST BILLING (owner decision). When this is
    # on AND this person has stored their own Anthropic seat token, their turns
    # authenticate with THAT token — billing the seat's included allowance —
    # and fall back to the org API key the moment the seat is rate-limited.
    # OFF by default and per-user: a seat is sold to a person, so only that
    # person can volunteer it. The token itself NEVER lives here (settings are
    # served to the browser); it lives in user_seat_auth, which no GET returns.
    "seat_first": False,
    # FIRST-RUN TOUR: how this person left it ("done" | "skipped"), "" until
    # then. Kept here, not in the browser, so Skip holds on every device.
    "onboarding_tour": "",
    # NOTIFICATION BELL (owner decision: "ability to set their notification
    # settings, default is to use all channels, but can be turned off").
    # notify_channels: whole-account on/off per DELIVERY channel -- "inapp" is
    # the bell itself (always true in the UI today, no toggle offered yet);
    # "email"/"slack" gate those sends in notify_user.channels_for on top of
    # per-kind preference + availability. Missing/unknown keys default True
    # (see set_user_settings) so a fresh user starts with everything on.
    "notify_channels": {},
    # notify_events: whether a given KIND of thing notifies you AT ALL, before
    # channel routing is even considered. Same missing-key-defaults-True rule.
    "notify_events": {},
    # MESSAGE REACTION FREQUENCY (owner decision): {emoji: {"count", "last_used"}}
    # — how the reaction picker's "Frequently used" row is account-scoped
    # rather than per-browser. Written ONLY by Store.bump_emoji_usage, never
    # via the generic PATCH /settings path (see the explicit refusal below) —
    # a client-supplied blob here would let an arbitrary dict grow unbounded.
    "emoji_usage": {},
    # HANDS-FREE SESSION RECORDER (for debugging, per account). When True the SPA records
    # mic + Neo's TTS + an event timeline + DOM snapshots while hands-free is
    # on, and POSTs them to /api/voice-sessions. Default OFF. Written ONLY by
    # Store.set_voice_debug_recording (super-admin route / tools command) —
    # the generic PATCH /settings path refuses it (see set_user_settings), so
    # nobody can opt themselves or anyone else in from the browser.
    "voice_debug_recording": False,
}
# "Not passed" for update methods where None is itself a meaningful value
# (a reminder's repeat_rule of None means one-off, not "leave unchanged").
_UNSET = object()

_VALID_CONFIRM_CHANNELS = ("web", "slack", "teams")
_VALID_HOMEPAGE_TABS = ("/", "/tasks", "/skills", "/integrations",
                        "/organization")
_HOMEPAGE_APP_RE_SRC = r"^app:[a-z0-9_]{1,64}$"
_BOOL_SETTING_KEYS = ("mirror_default_slack", "mirror_default_teams",
                      "email_cc_echo", "default_self_driving",
                      "selfdrive_full_enabled", "show_thread_cost",
                      "handsfree_thread_alerts", "dictation_auto_send",
                      "dictation_keep_listening", "collapse_reminders",
                      "voice_media_hooks",
                      "sent_chime",
                      "rainbow_road", "auto_ship_own_promotions",
                      "task_list_thin", "task_list_hide_bots",
                      "meeting_prep_threads")
# A new-thread default model is SHAPE-checked here and vocabulary-checked at
# the route (neo/web/routes/api.py owns the offered list and 400s an id it does
# not offer — the same check the per-task pin already makes). Naming the ids
# here too would both duplicate the catalogue and re-hardcode a model this
# repo deliberately refuses to name outside the picker. "" = server default.
_MODEL_ID_RE_SRC = r"^claude-[a-z0-9][a-z0-9.\-]{0,47}$"
# Home dashboard cards: the built-in widget ids the SPA ships, or an app card
# ("app:<slug>", slug shape matching org_apps._SLUG_RE). Kept in lockstep with
# web/src/pages/HomePage.tsx BUILTIN_CARD_META and
# org_apps.HOME_TILES.
_HOME_CARD_ID_RE_SRC = (r"^(hello|triage|inbox|meetings|activity|devices"
                        r"|app:[a-z][a-z0-9_]{1,40})$")
_HOME_CARD_SIZES = ("md", "lg")
# Bell + settings. "inapp" is always on in practice (the UI
# never offers a toggle for it — see D11 mock) but is stored so a future
# surface could honor it; email/slack are the only real toggles today
# because they're the only channels notify_user.py can actually reach.
# Keep in lockstep with web/src/pages/SettingsPage.tsx CHANNEL_KEYS.
_NOTIFY_CHANNEL_KEYS = ("inapp", "email", "slack")
# Event TYPES a notification can be about -- gates whether it fires at ALL,
# across every channel. Keep in lockstep with SettingsPage.tsx EVENT_KEYS.
_NOTIFY_EVENT_KEYS = ("approval", "reminder", "blocked", "mention", "request")
_HOME_CARDS_MAX = 40


def clean_home_cards(v: list) -> list[dict]:
    """The well-formed subset of a Home layout: closed id vocabulary +
    app-slug shape, deduped by id, capped at _HOME_CARDS_MAX, sizes from
    _HOME_CARD_SIZES. A malformed item is dropped, never stored for the SPA
    to choke on. Shared by user_settings.home_cards and the org default
    Home template (org_settings.default_home_cards) so the two can't drift."""
    cards: list[dict] = []
    seen_ids: set = set()
    for item in (v or [])[:_HOME_CARDS_MAX]:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "").strip().lower()
        if not re.match(_HOME_CARD_ID_RE_SRC, cid) or cid in seen_ids:
            continue
        card: dict = {"id": cid}
        if item.get("size") in _HOME_CARD_SIZES:
            card["size"] = item["size"]
        seen_ids.add(cid)
        cards.append(card)
    return cards

# Pinned-cards shape: the four thread card kinds the panel can render, and a
# cap that keeps the per-poll resolution work (one task read per pin) bounded.
# "message" = any chat message (card_id "msg:<row id>"); "pane" = the thread's
# right-pane browser (card_id "pane", carries url/platform/runtime so it can be
# reopened after a reload).
_PINNED_CARD_KINDS = frozenset({"draft", "connect", "secret", "action_confirm",
                                "message", "pane"})
_PANE_PIN_SLUG_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")
_PINNED_CARDS_MAX = 30
from pathlib import Path
from typing import Any, Iterable, Optional


# Stop-words intentionally tiny — closer to "noise filler" than an
# English-NLP stoplist. Keeps the Jaccard score signal-heavy when the
# recall path scores a fresh prompt against a prior task's summary.
_STOP_WORDS = frozenset({
    "the", "a", "an", "and", "or", "of", "to", "for", "in", "on",
    "at", "by", "with", "from", "is", "are", "was", "were", "be",
    "been", "being", "do", "does", "did", "doing", "i", "you", "he",
    "she", "it", "we", "they", "my", "your", "his", "her", "our",
    "their", "this", "that", "these", "those", "what", "which",
    "who", "whom", "whose", "if", "then", "else", "so", "as", "but",
    "not", "no", "yes", "about", "into", "out", "up", "down", "over",
    "under", "again", "just", "very", "any", "some", "all", "more",
    "most", "other", "such", "than", "too", "now",
})

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _multi_user_enabled() -> bool:
    """Local mirror of neo.web.flags.multi_user_enabled() (storage.py must not
    import the web app — wrong direction). The flag's OFF state is the byte-for-byte
    single-tenant back-compat guarantee; this gates ONLY the additive
    bootstrap-seed of the primary users row in Store.__init__."""
    return os.environ.get("VULCAN_MULTI_USER", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _tokenize_for_match(text: str) -> set[str]:
    """Lowercase, split on non-alphanumeric, drop stop-words. Returns a
    set for Jaccard scoring. Single-char tokens are dropped — they're
    almost always noise (a, i) and don't add discriminative signal."""
    if not text:
        return set()
    return {
        tok for tok in _TOKEN_RE.findall(text.lower())
        if tok not in _STOP_WORDS and len(tok) > 1
    }


_READAI_COLS = (
    "id", "title", "start_time_ms", "end_time_ms", "owner_email",
    "participants_json", "summary", "action_items_json", "transcript",
    "report_url", "fetched_at", "indexed_at",
)


def _readai_row_to_dict(row: tuple) -> dict:
    return dict(zip(_READAI_COLS, row))


def _excerpt_around(haystack: str, tokens: list[str], *, width: int = 80) -> str:
    """Return a short window of `haystack` centered on the earliest token
    match, so search results can show why a meeting matched. `haystack` is
    already lowercased; we slice it directly (good enough for v1 — the
    caller wants a why-it-matched hint, not a faithful-case quote)."""
    first = min(
        (haystack.find(tok) for tok in tokens if haystack.find(tok) != -1),
        default=-1,
    )
    if first == -1:
        return haystack[:width].strip()
    start = max(0, first - width // 2)
    end = min(len(haystack), first + width // 2)
    snippet = haystack[start:end].strip()
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(haystack) else ""
    return f"{prefix}{snippet}{suffix}"


SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    thread_ts          TEXT PRIMARY KEY,
    session_uuid       TEXT NOT NULL,
    channel_id         TEXT NOT NULL,
    user_id            TEXT NOT NULL,
    created_at         INTEGER NOT NULL,
    last_seen_at       INTEGER NOT NULL,
    msg_count          INTEGER NOT NULL DEFAULT 0,
    claude_json_mtime  REAL NOT NULL DEFAULT 0,
    -- One-line summary of the current topic of this thread, refreshed each
    -- turn. Used by topic_router to semantically match a new DM against
    -- open threads without having to re-fetch full history from Slack.
    last_topic_summary TEXT,
    -- task_kind: differentiate threads by origin so
    -- recall, reaper, and retention can apply per-kind policies. Default
    -- 'unknown' keeps backfill failures from crashing the bot per the
    -- ticket guidance; writers pass an explicit kind.
    thread_kind        TEXT NOT NULL DEFAULT 'unknown'
        CHECK (thread_kind IN (
            'echo_dm', 'voice_call', 'shared_channel', 'mpim',
            'test', 'unknown'
        ))
);

-- Globally unique task numbers. Each task = one logical Neo job
-- (an ask_neo invocation that started fresh, not a poll-resume).
-- task_number is the auto-increment ID the super admin and the voice agent reference verbally.
-- thread_ts is the Slack thread the task lives in (voice or DM).
-- session_uuid is the Claude session continuing that task.
-- summary is a one-line description so we can list tasks back ("task 47:
-- draft Frank Example follow-up").
CREATE TABLE IF NOT EXISTS tasks (
    task_number       INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_ts         TEXT NOT NULL,
    session_uuid      TEXT NOT NULL,
    conversation_id   TEXT,
    local_task_id     TEXT,
    user_message      TEXT NOT NULL,
    summary           TEXT,
    status            TEXT NOT NULL DEFAULT 'pending',
    started_at        INTEGER NOT NULL,
    last_active_at    INTEGER NOT NULL,
    completed_at      INTEGER,
    -- task_kind: voice bg_tasks, DM Claude runs,
    -- triage fires, continuation flushes and tests have different
    -- recall/reaper/retention semantics. Default 'unknown' so a row
    -- inserted before the writer was updated doesn't break the CHECK
    -- (the ticket explicitly wants the constraint permissive).
    task_kind         TEXT NOT NULL DEFAULT 'unknown'
        CHECK (task_kind IN (
            'voice_bg', 'dm_claude', 'triage', 'continuation_flush',
            'test', 'unknown'
        )),
    -- Detached-worker reaper fields. When the parent process
    -- (the Slack channel or the voice service) is restarted mid-run, the Claude child
    -- in its own process group keeps writing to result_jsonl_path. On
    -- next boot, the reaper scans tasks WHERE status='running' AND
    -- result_jsonl_path IS NOT NULL, tails the file for the final
    -- `result` event, posts to slack_channel + thread_ts, marks done.
    slack_channel     TEXT,
    result_jsonl_path TEXT,
    -- Pending verbal delivery.
    -- When an auto-callback is placed because the call dropped before the
    -- bg_task answer could be spoken, we stash the answer here. If the
    -- callback hits voicemail (Neo HANGs UP on R0/R0b voicemail-detected
    -- classification), the answer stays parked here. On the NEXT inbound
    -- call from the same thread_ts/user, server._on_connected reads any
    -- pending answers, speaks them after the greeting, and clears the
    -- field. pending_since is the unix timestamp it was stamped so we
    -- can age stale rows out (default: 24h).
    pending_callback_answer TEXT,
    pending_since           INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tasks_thread_ts ON tasks(thread_ts);
CREATE INDEX IF NOT EXISTS idx_tasks_local ON tasks(conversation_id, local_task_id);
CREATE INDEX IF NOT EXISTS idx_tasks_last_active ON tasks(last_active_at DESC);

-- Task sharing (multi-user): when Neo sends an email/invite on a task, the
-- recipients (To/Cc/attendees) are granted access to that task. A shared user
-- who can sign in (invited or on an allowed domain) then sees the task via the
-- web link, and it appears in their task list. One row per (task, email).
CREATE TABLE IF NOT EXISTS task_shares (
    task_number INTEGER NOT NULL,
    email       TEXT NOT NULL,        -- lowercased recipient email
    shared_by   TEXT,                 -- owner email that shared it (or 'auto')
    via         TEXT,                 -- 'email' | 'calendar' | 'manual'
    created_at  INTEGER NOT NULL,
    PRIMARY KEY (task_number, email)
);
CREATE INDEX IF NOT EXISTS idx_task_shares_email ON task_shares(email);

-- "Anyone with the link" grants for ONE thread attachment (owner decision).
-- Thread artifacts are login-gated and visible to thread members
-- by default; a signed ?sig= URL authorizes a viewer WITHOUT a session only
-- while a row here exists and is unexpired. The sig binds created_at, so
-- unsharing (row deleted) and re-sharing (new created_at) both kill every
-- earlier link. One row per (task, filename).
CREATE TABLE IF NOT EXISTS attachment_public_shares (
    task_number INTEGER NOT NULL,
    filename    TEXT NOT NULL,        -- the attachment's basename
    created_by  TEXT,                 -- who made it public (email)
    created_at  INTEGER NOT NULL,
    expires_at  INTEGER,              -- NULL = until unshared
    PRIMARY KEY (task_number, filename)
);

-- Per-user read state for task threads (unread indicator). A thread is UNREAD
-- for a user when it has a message newer than their last_read_id authored by
-- someone else (Neo or another participant). Opening the thread advances
-- last_read_id to the newest message, clearing the indicator.
CREATE TABLE IF NOT EXISTS task_reads (
    user_email   TEXT NOT NULL,
    task_number  INTEGER NOT NULL,
    last_read_id INTEGER NOT NULL DEFAULT 0,
    read_at      INTEGER NOT NULL,
    PRIMARY KEY (user_email, task_number)
);
CREATE INDEX IF NOT EXISTS idx_task_reads_user ON task_reads(user_email);

-- Connection-sharing grants (Phase 3): an OWNER approves letting a BORROWER use
-- their provider connection (e.g. one user lets another use their calendar). A read path
-- only uses a borrowed connection when an 'active' grant exists here. Revocable.
CREATE TABLE IF NOT EXISTS connection_sharing (
    slug        TEXT PRIMARY KEY,
    policy      TEXT NOT NULL DEFAULT 'approve',   -- personal | approve | org
    set_by      TEXT,
    updated_at  INTEGER NOT NULL DEFAULT 0
);

-- Which browser runtime a connection should use by DEFAULT. The
-- picker existed but was per-sign-in state, so a site that MUST run on a real
-- device (some sites refuse datacenter addresses) had to be re-chosen
-- every single time, and forgetting meant a confusing failure rather than a
-- clear one. 'auto' = prefer the freshest desktop bridge, else the cloud.
CREATE TABLE IF NOT EXISTS connection_runtime (
    slug        TEXT PRIMARY KEY,
    runtime     TEXT NOT NULL DEFAULT 'auto',   -- auto | vps | <device label>
    set_by      TEXT,
    updated_at  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS connection_grants (
    owner_email    TEXT NOT NULL,     -- whose connection is shared
    borrower_email TEXT NOT NULL,     -- who may use it
    provider       TEXT NOT NULL,     -- 'ms_graph' | 'google_*' | ...
    status         TEXT NOT NULL DEFAULT 'active',  -- 'active' | 'revoked'
    granted_by     TEXT,              -- who approved (usually owner_email)
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL,
    app_mark       TEXT,              -- which registration of the app (org_apps._stamp_mark)
    PRIMARY KEY (owner_email, borrower_email, provider)
);
CREATE INDEX IF NOT EXISTS idx_connection_grants_borrower
    ON connection_grants(borrower_email, provider);
-- Borrow-with-approval inbox: a teammate ASKS to use an owner's connection;
-- the owner approves/denies. This table is the pending/audit inbox;
-- connection_grants (above) is the effective permission written on approve.
-- A request NEVER holds a token — only the fact of the ask.
CREATE TABLE IF NOT EXISTS connection_borrow_requests (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    requester_email TEXT NOT NULL,     -- who is asking to borrow
    owner_email     TEXT NOT NULL,     -- whose connection they want
    slug            TEXT NOT NULL,     -- provider/connection slug
    reason          TEXT,              -- optional human note
    status          TEXT NOT NULL DEFAULT 'pending',  -- pending|approved|denied
    created_at      INTEGER NOT NULL,
    resolved_at     INTEGER,
    resolved_by     TEXT               -- owner_email that approved/denied
);
CREATE INDEX IF NOT EXISTS idx_borrow_requests_owner
    ON connection_borrow_requests(owner_email, status);
CREATE INDEX IF NOT EXISTS idx_borrow_requests_requester
    ON connection_borrow_requests(requester_email, status);
-- One live pending ask per (requester, owner, slug) — enforces idempotency.
CREATE UNIQUE INDEX IF NOT EXISTS idx_borrow_requests_pending_unique
    ON connection_borrow_requests(requester_email, owner_email, slug)
    WHERE status='pending';
-- task_kind / thread_kind indexes are added after the ALTER TABLE
-- migration block below — they reference columns that don't exist on
-- pre-arch-4 databases yet.

-- Multi-channel thread sync: remember how to post BACK into a Teams
-- thread from another surface (web/Slack), so a reply composed in Neo mirrors
-- to the connected Teams thread. Keyed by the task's thread_ts
-- ("vulcan-teams-<conversationId>"). conversation_id is the ANCHORED id (carries
-- the thread root), reply_to_id is the thread root message id.
CREATE TABLE IF NOT EXISTS teams_thread_ctx (
    thread_ts       TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    service_url     TEXT NOT NULL,
    reply_to_id     TEXT,
    updated_at      INTEGER NOT NULL
);

-- Multi-channel threads (Phase 2): explicit set of channels connected
-- to a thread, so one thread can span slack + teams + web and messages fan out to
-- all of them. kind ∈ slack|teams|web; address_json holds the per-kind reply
-- address (slack: {channel,thread_ts}; teams: {conversation_id,service_url,
-- reply_to_id}; web: {task_number}). Legacy links (tasks.slack_task_thread_ts,
-- teams_thread_ctx) are merged in by connected_channels() so no backfill needed.
CREATE TABLE IF NOT EXISTS thread_channels (
    thread_key   TEXT NOT NULL,   -- the task's thread_ts (stable per thread)
    kind         TEXT NOT NULL,   -- 'slack' | 'teams' | 'web'
    address_json TEXT NOT NULL DEFAULT '{}',
    added_by     TEXT,
    created_at   INTEGER NOT NULL,
    PRIMARY KEY (thread_key, kind)
);

-- Group confirm-and-refine: when a user asks Neo for something in a
-- GROUP channel, Neo drafts + refines with that user PRIVATELY in a 1:1 thread,
-- and only the approved result posts back to the group. One confirmation thread
-- per (group thread × requesting user), created on demand and REUSED — so the
-- next group reply on the same thread continues in the same private DM. The
-- private surface is the user's own (teams 1:1, slack DM, or web); address_json
-- holds how to reach it per surface.
CREATE TABLE IF NOT EXISTS confirmation_threads (
    group_thread_key TEXT NOT NULL,   -- the group thread this confirm is for
    requester_id     TEXT NOT NULL,   -- canonical user (email or aadObjectId)
    surface          TEXT NOT NULL,   -- 'teams' | 'slack' | 'web'
    address_json     TEXT NOT NULL DEFAULT '{}',
    created_at       INTEGER NOT NULL,
    PRIMARY KEY (group_thread_key, requester_id)
);

-- Schedule-send: a draft card can defer its send to a future time.
-- The background poller fires due rows through the SAME _send_task_draft path a
-- manual Send uses. It fires only what was approved: a person's own edit renews
-- ``approved``, a change by anyone else cancels the send.
-- One pending schedule per draft (re-scheduling overwrites).
CREATE TABLE IF NOT EXISTS scheduled_draft_sends (
    task_number  INTEGER NOT NULL,
    draft_id     TEXT NOT NULL,
    send_at      INTEGER NOT NULL,   -- epoch secs
    status       TEXT NOT NULL DEFAULT 'pending',  -- pending|sent|canceled
    created_by   TEXT,
    created_at   INTEGER NOT NULL,
    approved     TEXT,               -- what was approved (neo/web/card_seen.py)
    PRIMARY KEY (task_number, draft_id)
);

-- Per-viewer draft cards: in a shared thread the SAME card is a
-- different thing to each person who can send it (owner decision: "for everyone who
-- would see said draft card and could conceivably have the permissions to
-- send it from their account, it's their own draft, in their own voice").
-- The thread row stays the shared PROPOSAL (recipients, subject, canonical
-- body); a materialization is one viewer's version of it.
--
-- Two halves, both lazy, for different reasons:
--   body             -- rewritten in THEIR voice. Not a name swap: a body
--                       written for the super admin can say "I spoke with a member last week",
--                       and re-signing that for a member has her claiming his
--                       actions. See neo/web/draft_voice.py.
--   provider_draft_id -- a real draft in THEIR OWN mailbox. Required, not
--                       polish: a card backed by the super admin's Outlook draft cannot
--                       be sent by a member's token at all. Created on send,
--                       never on view, or one card litters five mailboxes.
--
-- source_hash pins the materialization to the canonical body it was made
-- from, so an edit to the proposal invalidates a stale re-voice instead of
-- silently sending last version's text.
CREATE TABLE IF NOT EXISTS draft_materializations (
    task_number       INTEGER NOT NULL,
    draft_id          TEXT NOT NULL,
    viewer_email      TEXT NOT NULL,
    body              TEXT,              -- this viewer's body, NULL until written
    voice             TEXT,              -- how `body` was produced: relay | revoiced
    provider_draft_id TEXT,              -- their own mailbox draft, NULL until sent
    source_hash       TEXT,              -- hash of the canonical body it came from
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL,
    PRIMARY KEY (task_number, draft_id, viewer_email)
);

-- Reminders: one-off and repeating "tell me this, then". Neo could
-- already defer a DRAFT's send but had no way to schedule ITSELF, so the only
-- workaround was putting a meeting on a day that has no meeting.
-- `tz` is stored alongside `next_at` ON PURPOSE: a reminder is a WALL CLOCK
-- promise, so every recurrence is recomputed in the zone it was made in and
-- 11am survives a DST change. The zone defaults to the REQUESTER's, never the
-- server's (this box runs UTC, already tomorrow for a Pacific user each
-- evening). See neo/core/reminders.py for the recurrence math.
CREATE TABLE IF NOT EXISTS reminders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_email    TEXT NOT NULL,      -- who gets reminded
    task_number   INTEGER,            -- thread to deliver into (NULL = notify only)
    text          TEXT NOT NULL,
    next_at       INTEGER NOT NULL,   -- epoch secs of the next firing
    tz            TEXT NOT NULL,      -- IANA zone the wall clock is anchored in
    repeat_rule   TEXT,               -- NULL=one-off | daily|weekdays|weekly|
                                      -- monthly|yearly | every:<N><m|h|d|w>
    status        TEXT NOT NULL DEFAULT 'pending',  -- pending|done|canceled
    created_by    TEXT,
    created_at    INTEGER NOT NULL,
    last_fired_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_reminders_due
    ON reminders(status, next_at);
CREATE INDEX IF NOT EXISTS idx_reminders_user
    ON reminders(user_email, status, next_at);

-- Task continuations: "end me now, wake me when my background work
-- is done". The cap-wrapup build fixed how a turn ENDS near the
-- 30-minute cap — detach and reply instead of dying — but an answered thread
-- was invisible to every poller, so detached work completed into silence
-- (a regression run was stranded mid-wave with nobody to collect it).
-- A continuation is a turn-registered wake: when a PID exits, a file appears,
-- or a deadline passes (always set, as the backstop), the sweep re-enters the
-- thread as a real turn carrying a short directive. One firing per row — the
-- woken turn registers the NEXT wake itself, so a chain is a series of
-- deliberate, budgeted steps, never an open loop. `trigger` records what
-- actually woke it (pid|file|deadline) for the audit trail.
CREATE TABLE IF NOT EXISTS task_continuations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_email    TEXT NOT NULL,      -- the requester the woken turn acts for
    task_number   INTEGER NOT NULL,   -- thread the wake re-enters
    directive     TEXT NOT NULL,      -- what the woken turn should do
    deadline_at   INTEGER NOT NULL,   -- epoch secs: fire by this time regardless
    wait_pid      INTEGER,            -- fire early when this process exits
    wait_file     TEXT,               -- fire early when this path exists
    status        TEXT NOT NULL DEFAULT 'pending',
                                      -- pending|fired|canceled
    trigger       TEXT,               -- pid|file|deadline (set when fired)
    created_by    TEXT,
    created_at    INTEGER NOT NULL,
    fired_at      INTEGER
);
CREATE INDEX IF NOT EXISTS idx_continuations_due
    ON task_continuations(status, deadline_at);
CREATE INDEX IF NOT EXISTS idx_continuations_task
    ON task_continuations(task_number, status);

-- Notifications: the in-app bell (owner decision: "ability to @mention
-- someone ... a user should be able to set their notification settings").
-- One row per thing a user should see rung -- a mention, a new reply, a
-- card needing their approval. Read state is per-row (read_at NULL =
-- unread) so the bell badge is a plain COUNT(*). `channels` records which
-- OTHER channels (email/slack) this same notification also went out on, for
-- display only. The only writer is neo/core/notify_user.py::persist_inapp.
CREATE TABLE IF NOT EXISTS notifications (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_email    TEXT NOT NULL,
    kind          TEXT NOT NULL,       -- approval | reminder | blocked | mention
    title         TEXT NOT NULL,
    body          TEXT NOT NULL DEFAULT '',
    url           TEXT NOT NULL DEFAULT '',
    task_number   INTEGER,
    channels      TEXT NOT NULL DEFAULT '[]',
    created_at    INTEGER NOT NULL,
    read_at       INTEGER
);
CREATE INDEX IF NOT EXISTS idx_notifications_user
    ON notifications(user_email, created_at);

-- Live-progress: ONE rewritable status message per long-running
-- turn, per surface (web row id / Slack ts / Teams activity id), so progress
-- updates EDIT in place instead of appending a log of "still on it" spam.
-- Keyed by task; started_at distinguishes runs (a new turn starts fresh).
CREATE TABLE IF NOT EXISTS progress_notes (
    task_number       INTEGER PRIMARY KEY,
    started_at        INTEGER NOT NULL,
    vulcan_msg_id     INTEGER,
    slack_channel     TEXT,
    slack_ts          TEXT,
    teams_activity_id TEXT,
    updated_at        INTEGER NOT NULL
);

-- Live preview: the PROVISIONAL scrubbed streamed text of the
-- task's running turn (flag ECHO_STREAM_PREVIEW, default off). One row per
-- task, rewritten in place and deleted at turn end — never a message row: a
-- preview must not count as "Neo replied" (reaper masking), and since-polls
-- only see new rows anyway. Only scrubber-released text is ever written here
-- (neo/core/live_preview.py).
CREATE TABLE IF NOT EXISTS live_previews (
    task_number INTEGER PRIMARY KEY,
    body        TEXT NOT NULL,
    started_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);

-- Local index of which user_ids are in which Slack
-- channels Neo can see, so "is there already a private channel /
-- MPIM with exactly {the super admin, a member, Bot}?" is an O(1) hash lookup
-- instead of a conversations.list + conversations.members walk on every
-- message. Slack is the source of truth — these rows are a cache,
-- refreshed at boot and on channel-membership events.
CREATE TABLE IF NOT EXISTS channel_membership (
    channel_id  TEXT NOT NULL,
    user_id     TEXT NOT NULL,
    added_at    INTEGER NOT NULL,
    added_by    TEXT,  -- Slack user_id who initiated the add (NULL = unknown / sync)
    PRIMARY KEY (channel_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_channel_membership_user
    ON channel_membership(user_id);

-- Pending share-thread decisions.
-- When the super admin says "@neo add @harper to this thread", the bot posts a
-- numbered prompt (reuse/link/cancel or create/no-forward/cancel) and parks
-- the decision state here until a button under that prompt is pressed. One
-- pending decision per (channel, thread) — a new share request supersedes
-- any prior pending one for the same thread.
CREATE TABLE IF NOT EXISTS pending_shares (
    channel             TEXT NOT NULL,
    thread_ts           TEXT NOT NULL,
    target_set_json     TEXT NOT NULL,
    existing_channel_id TEXT,
    initiator           TEXT NOT NULL,
    created_at          INTEGER NOT NULL,
    prompt_ts           TEXT NOT NULL DEFAULT '',   -- the message with the buttons
    PRIMARY KEY (channel, thread_ts)
);
CREATE INDEX IF NOT EXISTS idx_pending_shares_created
    ON pending_shares(created_at);

CREATE TABLE IF NOT EXISTS channel_member_set (
    members_hash    TEXT PRIMARY KEY,
    channel_id      TEXT NOT NULL UNIQUE,
    channel_type    TEXT,  -- 'im' | 'mpim' | 'private_channel'
    channel_name    TEXT,
    last_active_at  INTEGER
);

-- When bot.py posts the
-- "(Claude returned no final text)" placeholder for a run that returned
-- empty AND made zero tool calls, stash the posted message ts here.
-- bg_task_runner._post_completion checks this table before posting a
-- separate completion message; if a placeholder exists within the 10-min
-- window, the continuation's text is delivered via chat.update on the
-- placeholder ts (one coherent reply instead of "error then success").
-- One pending placeholder per (channel, thread) — newer placeholders
-- supersede older ones for the same thread.
CREATE TABLE IF NOT EXISTS pending_placeholders (
    channel     TEXT NOT NULL,
    thread_ts   TEXT NOT NULL,
    message_ts  TEXT NOT NULL,
    posted_at   INTEGER NOT NULL,
    PRIMARY KEY (channel, thread_ts)
);

-- Shared dedup ledger keyed on
-- (channel_id, event_ts). Both socket-mode and dm-poll consult this before
-- dispatching `_process`, and the first ingest path to land claims the row
-- atomically via INSERT OR IGNORE. The second ingest path sees the prior
-- row and logs a dedup-skip instead of spawning a duplicate Claude run.
-- Rows older than 1h are pruned by the boot-time reaper so the table stays
-- bounded; 1h is well past any realistic socket-mode replay window.
CREATE TABLE IF NOT EXISTS processed_events (
    channel_id    TEXT NOT NULL,
    event_ts      TEXT NOT NULL,
    ingest_path   TEXT NOT NULL,
    processed_at  INTEGER NOT NULL,
    PRIMARY KEY (channel_id, event_ts)
);
CREATE INDEX IF NOT EXISTS idx_processed_events_processed_at
    ON processed_events(processed_at DESC);

-- Local cache of Read.AI meetings so the
-- bot / triage can search across call content (Read.AI's API exposes no
-- semantic search — only list_meetings + get_meeting_by_id). tools/readai_sync.py
-- pages list_meetings, fetches each meeting's summary/transcript/action_items
-- via get_meeting_by_id, and upserts here keyed by the Read.AI meeting ULID.
-- Additive: CREATE TABLE IF NOT EXISTS means a pre-existing state.db without
-- this table just gets it added on the next Store() init, no data loss.
CREATE TABLE IF NOT EXISTS readai_meetings (
    id                 TEXT PRIMARY KEY,
    title              TEXT,
    start_time_ms      INTEGER,
    end_time_ms        INTEGER,
    owner_email        TEXT,
    participants_json  TEXT,
    summary            TEXT,
    action_items_json  TEXT,
    transcript         TEXT,
    report_url         TEXT,
    fetched_at         INTEGER,
    indexed_at         INTEGER
);
CREATE INDEX IF NOT EXISTS idx_readai_meetings_end_time
    ON readai_meetings(end_time_ms DESC);
CREATE INDEX IF NOT EXISTS idx_readai_meetings_owner
    ON readai_meetings(owner_email);

-- One row per hourly triage fire that
-- surfaced Read.AI meeting follow-ups. readai_cursor_ts is the most recent
-- meeting end_time_ms (epoch *ms*) that was included in that triage post.
-- The next fire pulls meetings ended strictly after MAX(readai_cursor_ts)
-- so each meeting is only surfaced once (net-new). Additive: a pre-existing
-- state.db just gets this table on the next Store() init, no data loss.
CREATE TABLE IF NOT EXISTS triage_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at            INTEGER NOT NULL,
    readai_cursor_ts  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_triage_runs_cursor
    ON triage_runs(readai_cursor_ts DESC);

-- When topic_router matches a
-- new DM against an open thread, bot.py posts a Haiku-generated recap of the
-- old thread INTO the new thread and keeps the conversation there. The two
-- additive tables below track the chain so (a) the task->thread pointer can
-- move forward to the new thread without losing the old one, and (b) a
-- later "full review" reply / :mag: reaction on the summary message can
-- find the right old_thread_ts to load.
--
-- pending_recall_summaries: one row per posted summary message. The bot
-- consults this when (a) a follow-up arrives that matches the full-review
-- phrase patterns, or (b) a :mag:/:mag_right: reaction lands on the summary
-- ts. PK on (channel, new_thread_ts) — one pending summary per (channel,
-- new thread); a fresh summary on the same thread supersedes the prior one.
CREATE TABLE IF NOT EXISTS pending_recall_summaries (
    channel             TEXT NOT NULL,
    new_thread_ts       TEXT NOT NULL,
    summary_message_ts  TEXT NOT NULL,
    old_channel_id      TEXT NOT NULL,
    old_thread_ts       TEXT NOT NULL,
    summary_text        TEXT,
    created_at          INTEGER NOT NULL,
    PRIMARY KEY (channel, new_thread_ts)
);
CREATE INDEX IF NOT EXISTS idx_pending_recall_summaries_msg_ts
    ON pending_recall_summaries(summary_message_ts);
CREATE INDEX IF NOT EXISTS idx_pending_recall_summaries_created
    ON pending_recall_summaries(created_at DESC);

-- thread_recall_history: the immutable chain row appended each time a task
-- moves from old_thread_ts → new_thread_ts via the recall-summary path.
-- The threads table's pointer always names the LATEST thread for a task;
-- this sidecar preserves every prior thread the task lived in so future
-- topic-router matches can still hit the old thread's history. Additive,
-- no migration — old state.db files just gain the table on next boot.
CREATE TABLE IF NOT EXISTS thread_recall_history (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    old_thread_ts     TEXT NOT NULL,
    new_thread_ts     TEXT NOT NULL,
    old_channel_id    TEXT,
    new_channel_id    TEXT,
    created_at        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_thread_recall_history_old
    ON thread_recall_history(old_thread_ts);
CREATE INDEX IF NOT EXISTS idx_thread_recall_history_new
    ON thread_recall_history(new_thread_ts);

-- Per-user Web Push
-- subscriptions. One row per (user_email, endpoint) — a single the super admin-on-
-- iPhone + the super admin-on-laptop is two rows, both reachable by the bot when it
-- needs to fan out a notification. p256dh + auth are the JWK-style keys
-- the push service needs to encrypt the payload; they're returned by the
-- browser's pushManager.subscribe() and stored as-is. ua is the user
-- agent at subscribe time so the dashboard can show "iPhone 15 Pro,
-- subscribed 6/5" rather than an opaque endpoint URL. PK on endpoint
-- because each endpoint is globally unique (it's effectively a UUID
-- inside the push provider's URL space); a user re-subscribing on the
-- same device gets the same endpoint and an UPSERT does the right thing.
CREATE TABLE IF NOT EXISTS push_subscriptions (
    endpoint        TEXT PRIMARY KEY,
    user_email      TEXT NOT NULL,
    p256dh          TEXT NOT NULL,
    auth            TEXT NOT NULL,
    ua              TEXT,
    created_at      INTEGER NOT NULL,
    last_seen_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_push_subscriptions_user
    ON push_subscriptions(user_email);

-- Sensitivity-gate held replies awaiting the data owner's approval.
-- When Neo's classifier returns "ask_owner" for a non-owner
-- requester, the drafted reply is parked here instead of posted. The owner
-- approves/denies via a signed magic-link (web app /approve|/deny) delivered
-- to their channel of choice; the Slack channel approval-poller watches for
-- resolved-but-unposted rows and posts the released reply (or a refusal) to
-- the original thread. status: pending -> approved|denied -> posted.
CREATE TABLE IF NOT EXISTS pending_approvals (
    request_id    TEXT PRIMARY KEY,
    task_number   INTEGER,          -- the web/Teams task this is held on;
                                    -- NULL for Slack-born rows (no task)
    channel_id    TEXT NOT NULL,
    thread_ts     TEXT NOT NULL,
    requester_id  TEXT NOT NULL,
    owner_id      TEXT NOT NULL,
    request_text  TEXT,
    held_reply    TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',
    created_at    INTEGER NOT NULL,
    resolved_at   INTEGER,
    resolved_by   TEXT
);
CREATE INDEX IF NOT EXISTS idx_pending_approvals_status
    ON pending_approvals(status, created_at);

-- What a turn asked the service to send, frozen, and how it ended
-- (neo/core/service_send.py, the only reader and writer).
-- status: pending -> sending -> sent|failed|unknown, or denied|expired.
CREATE TABLE IF NOT EXISTS held_sends (
    id            TEXT PRIMARY KEY,
    task_number   INTEGER NOT NULL,
    requester     TEXT NOT NULL,        -- the only person whose yes counts
    path          TEXT NOT NULL,
    digest        TEXT NOT NULL,        -- over everything shown and sent
    seal          TEXT NOT NULL,        -- the digest under the service's key
    same          TEXT NOT NULL,        -- equal for two equal requests
    frozen        TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',
    no_yes        INTEGER NOT NULL DEFAULT 0,
    created_at    INTEGER NOT NULL,
    expires_at    INTEGER NOT NULL,
    decided_at    INTEGER,
    decided_by    TEXT,
    via           TEXT,
    result        TEXT,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS idx_held_sends_status ON held_sends(status, requester);
CREATE TABLE IF NOT EXISTS held_send_files (
    send_id       TEXT NOT NULL,
    idx           INTEGER NOT NULL,
    name          TEXT NOT NULL,
    data          BLOB NOT NULL,        -- deleted once the send is settled
    PRIMARY KEY (send_id, idx)
);

-- Self-improvement / "improve_myself" change requests. The
-- live Neo (the sandboxed service user) files a change it can't make itself; a
-- root-privileged executor drafts a diff, the super admin approves it (always), then it
-- is applied. status flow: filed -> drafting -> awaiting_approval ->
-- approved -> applied | failed | denied.
CREATE TABLE IF NOT EXISTS change_requests (
    request_id    TEXT PRIMARY KEY,
    requester_id  TEXT NOT NULL,
    channel_id    TEXT,
    thread_ts     TEXT,
    summary       TEXT NOT NULL,
    details       TEXT,
    status        TEXT NOT NULL DEFAULT 'filed',
    diff          TEXT,
    result        TEXT,
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER,
    filed_by      TEXT              -- 'turn': no person said yes to the text
);
CREATE INDEX IF NOT EXISTS idx_change_requests_status
    ON change_requests(status, created_at);

-- Outbound email replies awaiting the super admin's Slack approval.
-- the super admin's rule: Neo must NEVER auto-send an email. EVERY outbound email
-- reply (when sensitivity is NOT block) is parked here instead of sent.
-- A short top-level Slack message + a threaded full-draft reply are posted
-- to the super admin's DM with Approve/Deny magic-links (the SAME signed-token backend
-- as pending_approvals). The email-send poller watches for approved-unsent
-- rows, sends via the app-only Graph client, then posts "sent" in the Slack
-- thread; denied rows get a "discarded" note. to/cc/bcc are JSON arrays.
-- status: pending -> approved|denied -> sent|discarded (terminal).
CREATE TABLE IF NOT EXISTS pending_email_sends (
    request_id        TEXT PRIMARY KEY,
    channel_id        TEXT NOT NULL,   -- Slack channel to post results in
    thread_ts         TEXT,            -- parent ts of the top-level approval msg
    to_json           TEXT NOT NULL,   -- JSON list of To addrs
    cc_json           TEXT,            -- JSON list of Cc addrs
    bcc_json          TEXT,            -- JSON list of Bcc addrs
    subject           TEXT,
    body              TEXT NOT NULL,   -- the full draft reply body (plain text)
    reply_message_id  TEXT,            -- Graph message id to reply_to (in-thread)
    web_link          TEXT,            -- OWA/webLink to original for review
    requester         TEXT,            -- original email sender
    owner             TEXT NOT NULL,   -- Slack user id of the approving super admin
    status            TEXT NOT NULL DEFAULT 'pending',
    created_at        INTEGER NOT NULL,
    resolved_at       INTEGER,
    resolved_by       TEXT,
    sent_at           INTEGER
);
CREATE INDEX IF NOT EXISTS idx_pending_email_sends_status
    ON pending_email_sends(status, created_at);

-- Web app chat display-history. The brain's own memory lives in Claude's
-- --resume session jsonl; this table is the UI transcript so a browser
-- reload repaints the conversation. Scoped by user_id (signed-in email) so
-- one user can never read another's chats. role='assistant' rows start
-- status='pending' and flip to 'done'/'error' when the async run resolves.
CREATE TABLE IF NOT EXISTS chat_messages (
    id            TEXT PRIMARY KEY,        -- uuid4 hex
    thread_ts     TEXT NOT NULL,           -- vulcan-chat-<conversation_id>
    user_id       TEXT NOT NULL,           -- signed-in user email (scopes the convo)
    role          TEXT NOT NULL CHECK (role IN ('user','assistant')),
    status        TEXT NOT NULL DEFAULT 'done'
        CHECK (status IN ('pending','done','error')),
    text          TEXT NOT NULL DEFAULT '',
    session_uuid  TEXT,                     -- filled once the run resolves
    created_at    INTEGER NOT NULL,
    updated_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_messages_thread
    ON chat_messages(thread_ts, created_at);
CREATE INDEX IF NOT EXISTS idx_chat_messages_user
    ON chat_messages(user_id, updated_at DESC);

-- Per-user skill toggle.
-- A row here means "this skill is disabled for this user" — when the
-- bot/voice runner composes its system prompt for that user, the
-- shared_prompts.MCP_TOOL_ACCESS section is filtered to drop the
-- disabled tools. Absence = enabled (default). PK on (user_email,
-- skill_name) so toggling is idempotent. Source/category are mirrored
-- from the web app /skills surface so the row is self-describing for
-- audits (which skill bucket did this come from?).
CREATE TABLE IF NOT EXISTS skills_disabled (
    user_email   TEXT NOT NULL,
    skill_name   TEXT NOT NULL,
    source       TEXT,
    disabled_at  INTEGER NOT NULL,
    PRIMARY KEY (user_email, skill_name)
);

-- Last-used timestamps per skill. The web app's /skills surface renders
-- "Last used: 5m ago" from this table. Writers (claude_tools, runner)
-- upsert on each invocation; readers query the most recent row per
-- skill_name.
CREATE TABLE IF NOT EXISTS skills_usage (
    skill_name   TEXT PRIMARY KEY,
    source       TEXT,
    last_used_at INTEGER NOT NULL
);
-- NOTE: pending_approvals is defined above (HEAD) with an identical schema;
-- the master-side duplicate here was dropped during the merge to avoid a
-- redundant CREATE. Both sides agreed on its columns.

-- Per-task message log that
-- backs the /tasks/<n> chat detail view. This is the canonical web-app-
-- side thread for a task; voice transcripts, Slack DM replies, and
-- triage hits all get ingested into here with their `source` tagged so
-- the detail view can render every surface in one time-ordered thread.
-- The composer POST appends rows with source='vulcan'. Tool calls and
-- drafts are first-class rows (kind='tool_call' / 'draft') so the
-- renderer can collapse them by default and show Send/Edit/Cancel
-- buttons inline. `id` is monotonic per row so the polling endpoint
-- (/tasks/<n>/since/<id>) can return the strict tail since the
-- client's last-seen id.
CREATE TABLE IF NOT EXISTS vulcan_thread_messages (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    task_number       INTEGER NOT NULL,
    author            TEXT NOT NULL,
    source            TEXT NOT NULL,
    kind              TEXT NOT NULL DEFAULT 'message',
    body              TEXT NOT NULL DEFAULT '',
    tool_name         TEXT,
    tool_args_json    TEXT,
    tool_output       TEXT,
    draft_id          TEXT,
    draft_meta_json   TEXT,
    action_id         TEXT,
    confirmed         INTEGER NOT NULL DEFAULT 0,
    created_at        INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vulcan_msg_task
    ON vulcan_thread_messages(task_number, id ASC);
CREATE INDEX IF NOT EXISTS idx_vulcan_msg_draft
    ON vulcan_thread_messages(task_number, draft_id);
CREATE INDEX IF NOT EXISTS idx_vulcan_msg_action
    ON vulcan_thread_messages(task_number, action_id);
-- Home's drafts_pending count asks "does ANY row for this
-- draft_id say sent?" — a NOT EXISTS keyed on draft_id ALONE. The three
-- indexes above all lead with task_number, so that probe could not use any
-- of them: SQLite ran a CORRELATED SCALAR SUBQUERY that SCANNED all 25k
-- rows (with a LIKE on the JSON blob) once per candidate draft, ~51M row
-- reads. The query took 29s against the route's 12s budget, so
-- /api/home/snapshot returned `home: {ok: false, error: "timed_out"}` with
-- zero-filled counts and Home rendered its empty first-run state — the
-- "Home won't load" report. Leading with draft_id turns that SCAN into a
-- SEARCH: 28.98s -> 0.04s, same answer (566).
CREATE INDEX IF NOT EXISTS idx_vulcan_msg_draftid_kind
    ON vulcan_thread_messages(draft_id, kind);

-- Message reactions (the emoji "tapback" row, not the thumbs-up/
-- down feedback widget). `reactor` is a lowercased user email, or the
-- literal 'echo' for a reaction Neo itself adds. One row per
-- (message, reactor, emoji) tuple; a repeat toggles it off (see
-- Store.toggle_reaction) rather than accumulating duplicates.
CREATE TABLE IF NOT EXISTS message_reactions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id    INTEGER NOT NULL,
    task_number   INTEGER NOT NULL,
    reactor       TEXT NOT NULL,
    emoji         TEXT NOT NULL,
    created_at    INTEGER NOT NULL,
    UNIQUE(message_id, reactor, emoji)
);
CREATE INDEX IF NOT EXISTS idx_message_reactions_message
    ON message_reactions(message_id);
CREATE INDEX IF NOT EXISTS idx_message_reactions_task
    ON message_reactions(task_number, id);

-- Message edits: a person can edit a message they sent,
-- anywhere in the thread. vulcan_thread_messages.body holds the CURRENT text;
-- each edit appends one row here keeping the text it replaced, so the
-- "edited" marker can show every prior version. `note_consumed_at` NULL =
-- Neo has not been told yet: the next turn's prompt carries the note
-- (neo/core/message_edits.py) and stamps it, so each edit is told once.
-- A new table is the whole migration: CREATE IF NOT EXISTS on every boot.
CREATE TABLE IF NOT EXISTS message_edits (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id        INTEGER NOT NULL,
    task_number       INTEGER NOT NULL,
    editor            TEXT NOT NULL,      -- lowercased email of the author
    old_body          TEXT NOT NULL,      -- stored body BEFORE this edit
    new_body          TEXT NOT NULL,      -- stored body AFTER this edit
    edited_at         INTEGER NOT NULL,
    material          INTEGER NOT NULL DEFAULT 0,
    note_consumed_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_message_edits_message
    ON message_edits(message_id, id);
CREATE INDEX IF NOT EXISTS idx_message_edits_task
    ON message_edits(task_number, id);

-- Message feedback (the thumbs-up/down DEBUGGING widget — distinct
-- from the message_reactions emoji tapbacks above). One row per
-- (message, rater): rating again replaces the verdict, repeating the same
-- verdict clears it (web toggle); the Slack path sets/clears absolutely so a
-- duplicate socket+poll delivery can't un-record a vote. `message_snapshot`
-- freezes the rated text AT RATING TIME so the planned weekly feedback
-- reviewer reads what the user actually saw, even if the thread moves on.
-- Web rows key on message_id; Slack rows key on (slack_channel, slack_ts)
-- with message_id NULL — uniqueness per rater is enforced in
-- Store.set_message_feedback, not by the schema, because the key differs
-- by channel.
CREATE TABLE IF NOT EXISTS message_feedback (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id       INTEGER,            -- vulcan_thread_messages.id (web); NULL for Slack-only
    task_number      INTEGER,            -- owning task when known
    rater            TEXT NOT NULL,      -- lowercased email
    verdict          TEXT NOT NULL,      -- 'up' | 'down'
    comment          TEXT NOT NULL DEFAULT '',
    channel          TEXT NOT NULL DEFAULT 'web',   -- web | slack
    slack_channel    TEXT,
    slack_ts         TEXT,
    message_snapshot TEXT NOT NULL DEFAULT '',
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_message_feedback_message
    ON message_feedback(message_id);
CREATE INDEX IF NOT EXISTS idx_message_feedback_task
    ON message_feedback(task_number, id);
CREATE INDEX IF NOT EXISTS idx_message_feedback_rater
    ON message_feedback(rater, id);
CREATE INDEX IF NOT EXISTS idx_message_feedback_slack
    ON message_feedback(slack_channel, slack_ts);

-- Multi-tenant design (ADDITIVE, flag-gated by VULCAN_MULTI_USER).
-- One row per person who has logged into the web app. Created idempotently via
-- CREATE TABLE IF NOT EXISTS on every Store() boot — no migration is run
-- against the live DB. Nothing on the flag-OFF (single-tenant the super admin) hot path
-- reads or writes this table, so its mere existence is inert. The
-- `is_primary` row (owner decision) is the anchor that legacy NULL-owner data attaches
-- to once the flag is turned ON. A future phase adds `tenant_id` here via the
-- existing PRAGMA table_info + ALTER TABLE block (forward-compatible).
CREATE TABLE IF NOT EXISTS users (
    id            TEXT PRIMARY KEY,            -- uuid4 hex
    email         TEXT NOT NULL UNIQUE,        -- canonical login email, lowercased
    name          TEXT,
    provider      TEXT,                        -- google | microsoft (last login provider)
    role          TEXT NOT NULL DEFAULT 'member', -- owner | admin | member (future use)
    is_primary    INTEGER NOT NULL DEFAULT 0,  -- 1 for the bootstrap primary-user row
    created_at    INTEGER NOT NULL,
    last_seen_at  INTEGER
);
CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);

-- IDENTITY LAYER (ownership audit): one person, many addresses.
-- Maps a NON-canonical address someone appears as (Slack workspace profile,
-- alternate work domain, personal address) to their canonical `users.email`.
-- Additive CREATE TABLE IF NOT EXISTS — a pre-existing state.db just gains
-- the table on next Store() boot; known aliases are seeded idempotently in
-- Store.__init__ (INSERT OR IGNORE). Consumers: identity.resolve_identity /
-- connections.canonical_user (owner stamping), workspace_guard.turn_requester.
CREATE TABLE IF NOT EXISTS user_aliases (
    alias      TEXT PRIMARY KEY,   -- lowercased non-canonical address
    canonical  TEXT NOT NULL,      -- lowercased canonical email (users.email)
    source     TEXT,               -- where we learned it (e.g. 'ownership-audit')
    added_at   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_user_aliases_canonical ON user_aliases(canonical);

-- IDENTITY/GATING: attribution audit for the credential choke point
-- (connections.credentials_for). One row per resolved credential use:
-- WHO (requester) used WHICH app, in which identity_mode, from which source
-- ("own" personal vault vs "org" shared credential), doing WHAT (action),
-- on which task. Additive CREATE TABLE IF NOT EXISTS; the writer in
-- connections.log_connection_use also creates it lazily so non-Store
-- consumers (web app process, subprocess turns) never race the schema.
CREATE TABLE IF NOT EXISTS connection_use_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL,
    requester   TEXT,              -- canonical email (NULL = unresolved/primary-default)
    app         TEXT NOT NULL,     -- integration slug
    mode        TEXT,              -- identity_mode: personal | org | split
    source      TEXT,              -- own | org
    action      TEXT,              -- e.g. slack_send_as_user, email_send
    task_number INTEGER
);
CREATE INDEX IF NOT EXISTS idx_connection_use_log_app ON connection_use_log(app, ts);

-- Device identity: desktop-bridge boxes are PERSONAL-mode
-- resources — owned by whoever registered them, default private, shareable
-- per-person. neo/core/devices.py owns the read/write helpers (lazy CREATE
-- there too, so the web app + subprocesses never race the schema); declared here
-- additively for parity. Presence (cdp_url/last_seen) lives in the bridge
-- runtime file, NOT here.
CREATE TABLE IF NOT EXISTS devices (
    device_id   TEXT PRIMARY KEY,
    label       TEXT,
    owner_email TEXT NOT NULL,      -- canonicalized at registration; never
                                    -- changed by a heartbeat
    created_at  INTEGER,
    last_seen   INTEGER
);
CREATE TABLE IF NOT EXISTS device_shares (
    device_id   TEXT NOT NULL,
    email       TEXT NOT NULL,      -- grantee (guests allowed by design)
    shared_by   TEXT,
    created_at  INTEGER,
    PRIMARY KEY (device_id, email)
);

-- Tenant-scope telemetry. A scope violation used to exist ONLY as
-- a log line, which made the Phase 3 soak unreadable from inside the product:
-- the journal needs adm/systemd-journal membership that the `echo` service
-- user does not have, and journald rotation drops the ACL anyway. Worse, the
-- raise-mode refusal is invisible wherever the caller wraps the store call in
-- `try/except pass` — which is exactly how Store.reset_redispatch delegated
-- unscoped ~30 times over 9 days before anyone noticed. So every flag is also
-- recorded HERE, deduped per (method, kind, mode, call site) with a hit
-- counter, and surfaced as a 24h count on /healthz.
CREATE TABLE IF NOT EXISTS scope_violations (
    method      TEXT NOT NULL,
    kind        TEXT NOT NULL,      -- unknown | pending | system
    mode        TEXT NOT NULL,      -- warn | raise (the mode it was seen in)
    where_from  TEXT NOT NULL,      -- "<file>:<line>" of the calling frame
    owner_email TEXT,               -- last principal that tripped it
    hits        INTEGER NOT NULL DEFAULT 0,
    first_seen  INTEGER NOT NULL,
    last_seen   INTEGER NOT NULL,
    PRIMARY KEY (method, kind, mode, where_from)
);
CREATE INDEX IF NOT EXISTS idx_scope_violations_last_seen
    ON scope_violations(last_seen DESC);
"""

# Identity aliases live ONLY in the ``user_aliases`` table: an org's own
# aliases arrive through ``add_alias`` (admin action) or its seed bundle
# (``tools/org_seed.py``). Two forms are stored:
#   * email-form - an alternate address mapped to the canonical one;
#   * NAME-form (no '@') - a person's spoken/written name mapped to their
#     canonical email for OUTBOUND resolution (a Slack draft to a
#     full name failed the name scan because the profile held only a first
#     name). Name aliases store lowercased with whitespace collapsed.
SEED_ALIASES: tuple[tuple[str, str, str], ...] = ()


def _primary_email(db=None) -> str:
    """The instance's primary user (env NEO_/ECHO_PRIMARY_USER, then org
    settings); '' when unset or unreadable - never another org's address."""
    try:
        from neo.core import org_config as _oc
        return (_oc.primary_user_email(db=db) or "").strip().lower()
    except Exception:  # noqa: BLE001 - a lookup must never break storage
        return (os.environ.get("NEO_PRIMARY_USER")
                or setting("PRIMARY_USER") or "").strip().lower()


def _norm_alias_key(alias: str) -> str:
    """Normalize an alias for storage/lookup: lowercase + collapse runs of
    whitespace ('  Alex   Example ' → 'alex example'). Email aliases are
    unaffected beyond lowercasing (emails contain no spaces)."""
    return " ".join((alias or "").split()).lower()


# Mailboxes that can never be a real person's: RFC 2606 / 6761 reserved
# names. The test suites pin their org to these.
_RESERVED_MAIL_DOMAINS = ("example.com", "example.net", "example.org")
_RESERVED_MAIL_TLDS = (".test", ".example", ".invalid", ".localhost")


def _is_reserved_email(email: str) -> bool:
    d = (email or "").rsplit("@", 1)[-1].strip().lower().rstrip(".")
    if not d or "@" not in (email or ""):
        return False
    if any(d == r or d.endswith("." + r) for r in _RESERVED_MAIL_DOMAINS):
        return True
    return any(d.endswith(t) or d == t[1:] for t in _RESERVED_MAIL_TLDS)


def _refuse_live_db_under_test(db_path) -> None:
    """A test process never opens a LIVE database.

    Active only while the test guard's marker (NEO_LIVE_DB_GUARD, set by the
    conftests) or PYTEST_CURRENT_TEST is in the environment, so a service
    never pays for it. Child processes a test starts inherit both, which
    covers code that opens the deployed DB by hardcoded path (the detach
    worker's trusted store, the promotion engine's REPO)."""
    if not (os.environ.get("NEO_LIVE_DB_GUARD") or os.environ.get("PYTEST_CURRENT_TEST")):
        return
    from neo.core import live_db_guard as _g
    if _g.is_protected(str(db_path)):
        _g.refuse(db_path, "Store()")


def _norm_principal(v) -> str | None:
    """A principal/audience value as stored: lowercased email or None."""
    v = (v or "").strip().lower() if isinstance(v, str) else None
    return v or None


def row_visible_to(row: dict, viewer: str | None) -> bool:
    """MULTI-USER AUDIENCE RULE. A thread row with no audience is
    conversation everyone on the thread sees; a row with an audience (a card
    for one person) is visible ONLY to that person. No viewer (an internal
    reader) sees everything; a viewer who is not the audience does not."""
    aud = _norm_principal((row or {}).get("audience"))
    if not aud:
        return True
    if viewer is None:
        return True
    return _norm_principal(viewer) == aud

class InTurnUnscopedStore(PermissionError):
    """A bare ``Store(...)`` was opened INSIDE a Neo turn.

    A turn carries a principal token (NEO_TURN_TOKEN); its reads must go
    through that principal's scoped view — ``tools/neo_turn_store.py`` —
    never an unscoped store that sees every owner's rows. Daemons, tests and
    shells carry no token and are unaffected."""


# Org setting app_scratch_max_mb: the size= cap, in MB, of each
# tmpfs scratch path a private-network service app declares. RAM-backed, so
# this is a guard on host memory. Mirrored (and parity-tested) in
# org_apps and app_private_net_launcher, which cannot import this module.
APP_SCRATCH_DEFAULT_MB = 256
APP_SCRATCH_MIN_MB = 64
APP_SCRATCH_MAX_MB = 4096


def _app_scratch_mb_or_default(v) -> int:
    try:
        v = int(v)
    except (TypeError, ValueError):
        return APP_SCRATCH_DEFAULT_MB
    return v if APP_SCRATCH_MIN_MB <= v <= APP_SCRATCH_MAX_MB else APP_SCRATCH_DEFAULT_MB


def _create_private(db_path: Path) -> None:
    """Create a NEW state database as 0600 before sqlite touches it.

    The DB holds seat tokens, session ids and every user's threads; sqlite
    would otherwise create it with the process umask (0644 on a stock box,
    so world-readable). SQLite gives the -wal / -shm files the same mode as
    the main file, so this covers them too. An EXISTING file is never
    chmod-ed: prod's state.db is shared between two service users through
    ACLs, and tightening it here would lock one of them out."""
    try:
        fd = os.open(str(db_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    except OSError:
        return  # read-only mount etc. — sqlite will report the real error
    os.close(fd)



# Database files whose schema this process has already migrated (see
# Store.__init__). Keyed (realpath, st_dev, st_ino) like org_apps._schema_ready.
_SCHEMA_READY: set = set()
import threading as _threading
_SCHEMA_READY_LOCK = _threading.Lock()


def _schema_key(db_path) -> Optional[tuple]:
    """None = do not trust the memo: no file yet, or an EMPTY one (just
    created, possibly on a recycled inode, nothing written)."""
    try:
        real = os.path.realpath(str(db_path))
        st = os.stat(real)
    except OSError:
        return None
    if st.st_size == 0:
        return None
    return (real, st.st_dev, st.st_ino)


def _reset_schema_memo() -> None:
    """Forget which files were migrated (tests that need the migration to
    run again on a file this process already opened)."""
    with _SCHEMA_READY_LOCK:
        _SCHEMA_READY.clear()


def _adopt_sidecars(db_path) -> None:
    """Hand a root-created ``-wal`` / ``-shm`` back to the database's owner.

    SQLite gives the WAL side files the main file's MODE but the creating
    process's OWNER, and the last connection to close deletes them. Once every
    connection closes (``_ClosingConn``), the root-run web app is
    usually the next opener, so the side files came back as root:root 0640 and
    the service user's services got ``unable to open database file`` until the next
    time root happened to close them all.
    A root process that sees sidecars it owns hands them to the db's owner; a
    non-root process cannot and does not try. Two lstats per close."""
    if os.geteuid() != 0:
        return
    try:
        st = os.stat(db_path)
    except OSError:
        return
    for suffix in ("-wal", "-shm"):
        side = f"{db_path}{suffix}"
        try:
            sst = os.lstat(side)
        except OSError:
            continue
        if sst.st_uid != st.st_uid or sst.st_gid != st.st_gid:
            try:
                os.chown(side, st.st_uid, st.st_gid)
            except OSError:
                pass


class _ClosingConn:
    """A connection that CLOSES when its ``with`` block ends.

    ``sqlite3.Connection``'s own context manager commits or rolls back but
    never closes, and on Python 3.12 an unclosed connection is freed only by
    the cyclic garbage collector (its statement cache references it back),
    not by refcount. Every ``with store._conn() as c:`` therefore left its
    database, WAL and shm handles open until the next full collection. The
    web app opens ~650 connections per task-list call; once, it hit
    its 1024-handle soft limit about ten minutes after every start, logged
    ``unable to open database file`` and wedged, three times in an hour.
    Measured: 300 unclosed connections = ~90 open handles; closed = 0.

    ``__enter__`` hands back the real connection, so callers are unchanged.
    Attribute access is proxied so the rare ``store._conn().execute(...)``
    keeps working (and keeps its old lifetime); the ``with`` form is the
    one every production call site uses, and it now closes.
    """

    __slots__ = ("_c", "_db_path")

    def __init__(self, conn: sqlite3.Connection, db_path=None) -> None:
        self._c = conn
        self._db_path = db_path

    def __enter__(self) -> sqlite3.Connection:
        return self._c.__enter__()

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self._c.__exit__(exc_type, exc, tb)   # commit, or roll back on error
        finally:
            if self._db_path is not None:
                _adopt_sidecars(self._db_path)
            self._c.close()

    def __getattr__(self, name):
        return getattr(self._c, name)


# turn_timings per-engine phase columns —
# additive, nullable; written from TurnClock.row(). Order is the migration
# order, never reorder.
_TURN_TIMING_PHASE_COLS = (
    ("engine", "TEXT"),
    ("model", "TEXT"),
    ("total_ms", "INTEGER"),
    ("context_built_ms", "INTEGER"),
    ("first_token_ms", "INTEGER"),
    ("first_tool_ms", "INTEGER"),
    ("model_ms", "INTEGER"),
    ("tool_ms", "INTEGER"),
    ("round_trips", "INTEGER"),
    ("input_tokens", "INTEGER"),
    ("cache_read_tokens", "INTEGER"),
)
_TURN_TIMING_PHASE_NAMES = frozenset(n for n, _ in _TURN_TIMING_PHASE_COLS)


class _IdempotentDDL:
    """The migration block's view of its connection: ``ALTER TABLE ... ADD
    COLUMN`` that loses a race is a no-op, everything else passes through.

    The migrations below are check-then-act (``PRAGMA table_info``, then
    ``ALTER`` when the column is absent). Two openers of the same fresh DB
    (a test app's startup threads, two services booting together) can both
    see the column missing; the loser's ALTER raises ``duplicate column
    name`` and Store() dies. CI hit exactly that (a setup ERROR
    in test_home_tiles, refusing a landing branch that never touched
    storage). The column being there is the state the ALTER wanted."""

    __slots__ = ("_c",)

    def __init__(self, conn) -> None:
        self._c = conn

    def execute(self, sql, *args, **kwargs):
        try:
            return self._c.execute(sql, *args, **kwargs)
        except sqlite3.OperationalError as e:
            head = sql.lstrip()[:11].upper() if isinstance(sql, str) else ""
            if head == "ALTER TABLE" and "duplicate column name" in str(e).lower():
                return self._c.execute("SELECT 1")
            raise

    def __getattr__(self, name):
        return getattr(self._c, name)


class Store:
    def __init__(self, db_path: Path, *, _system_context: bool = False):
        if not _system_context and setting("TURN_TOKEN"):
            raise InTurnUnscopedStore(
                "This process is a Neo turn: open the store through "
                "`neo store …` (tools/neo_turn_store.py, scoped to "
                "the turn's requester), not Store(...)."
            )
        _refuse_live_db_under_test(db_path)
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        _create_private(self.db_path)
        # Schema migration, the one-shot backfills and the Home-layout stamps
        # run ONCE per process per database file (burst1145_diag
        # section 2). Each of them takes state.db's write lock: every fresh
        # Store re-ran them and held it for 270-530ms, and model_routing's 30s
        # cache, the promotion gate's super-admin check and a cold Home load
        # all build fresh Stores, stalling every other handler that writes.
        # The schema only grows, so once per process is enough. The key holds
        # the inode, so a file replaced under the same path is migrated again.
        _ready_key = _schema_key(self.db_path)
        _ready = _ready_key is not None and _ready_key in _SCHEMA_READY
        _brand_new_db = False
        if not _ready:
            _brand_new_db = self._migrate_schema()

        # multi-tenant-DESIGN: bootstrap the primary users
        # row. STRICTLY guarded by VULCAN_MULTI_USER — when the flag is unset
        # (single-tenant the super admin, today's default) this is a no-op and the users
        # table stays empty / unread. Idempotent: seed_primary_user only
        # inserts if the row is absent. We read the flag + primary email from
        # the environment to avoid a storage->vulcan import cycle (the same
        # ECHO_PRIMARY_USER default as connections.PRIMARY_USER).
        if _brand_new_db:
            try:
                from neo.core import org_config as _org_config
                _org_config.ensure_table(self.db_path)  # no users yet -> "fresh"
            except Exception:  # noqa: BLE001 — settings must never block boot
                pass
            # A brand-new database has no pre-split layouts to preserve, so
            # the one-time legacy stamp is already "done" — and must be
            # marked so BEFORE the primary is seeded below. Otherwise the
            # stamp sees that freshly seeded first admin as an existing user
            # and hands a new instance the old fixed dashboard (hello,
            # triage...).
            try:
                with self._conn() as c:
                    self._ensure_org_tables(c)
                    c.execute(
                        "UPDATE org_settings SET home_cards_stamped = 1 "
                        "WHERE id = 1"
                    )
            except Exception:  # noqa: BLE001 — never block boot
                pass
        if _multi_user_enabled():
            # The primary comes from env, then org settings; with neither set
            # nothing is seeded - a fresh install never seeds another org's
            # owner (its first admin is created by /setup).
            primary = _primary_email(self.db_path)
            if primary:
                try:
                    self.seed_primary_user(primary)
                except Exception:
                    # A seed failure must never block boot — the flag-OFF
                    # contract is unaffected and the flag-ON callback will
                    # upsert the row on first login anyway.
                    pass

        # The greeting everyone HAD in the Home header became a grid tile,
        # and the never-customized default
        # became just the hello tile (new users start blank). Without this
        # one-time stamp, every existing user's Home would empty out to a lone
        # greeting on deploy. Stamps each existing user's EFFECTIVE layout
        # once (flagged in org_settings), then never runs again — so future
        # users genuinely get the new blank-plus-hello default.
        if _ready:
            return
        _done = True
        try:
            self._stamp_legacy_home_layouts()
        except Exception:
            _done = False
            pass  # a stamp failure must never block boot
        if _done:  # a failed stamp is retried by the next Store, as before
            _ready_key = _schema_key(self.db_path)
            if _ready_key is not None:
                with _SCHEMA_READY_LOCK:
                    _SCHEMA_READY.add(_ready_key)

    def _migrate_schema(self) -> bool:
        """CREATE/ALTER/backfill the whole schema. Idempotent. Returns True
        when the file had no tables at all (a brand-new install). Called by
        __init__ once per process per database file."""
        with self._conn() as c:
            c = _IdempotentDDL(c)
            # WAL: readers NEVER block on a writer (and vice versa). In the
            # default rollback-journal mode, one worker holding a write
            # transaction across slow work locked out every reader in every
            # service — /login and all of /api hung for 30s+ and the whole app
            # read as down (prod outage). WAL is a persistent
            # database property, so this is a one-time flip per db file; it
            # requires no concurrent writer at the moment of the flip, which
            # first-connection-at-boot satisfies.
            try:
                c.execute("PRAGMA journal_mode=WAL")
            except sqlite3.Error:
                pass  # e.g. read-only mount — never block startup on this
            # A database with no tables at all is a NEW INSTALL (Neo
            # distribution): recorded below so org_config
            # classifies it "fresh" before anything (the primary-user seed)
            # can make it look like an existing install.
            try:
                _brand_new_db = c.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
                ).fetchone()[0] == 0
            except sqlite3.Error:
                _brand_new_db = False
            c.executescript(SCHEMA)
            # Idempotent migration: add claude_json_mtime to pre-existing
            # `threads` rows. CREATE TABLE IF NOT EXISTS won't add columns
            # to a table that already exists, so we ALTER TABLE here.
            # Default 0 = "stale" so existing sessions get refreshed once.
            cols = {row[1] for row in c.execute("PRAGMA table_info(threads)").fetchall()}
            if "claude_json_mtime" not in cols:
                c.execute(
                    "ALTER TABLE threads ADD COLUMN claude_json_mtime REAL NOT NULL DEFAULT 0"
                )
            # thread-as-task migration: topic summary per thread
            # so the topic_router can match new DMs against open threads
            # without re-fetching full Slack history each time.
            # SIGNAL BELL: the bell must stay current and quiet enough to carry
            # useful signal. A notification now points at the THING it
            # is about (`ref`: a card id, a branch, a reminder id) so it can
            # be deduped while open and CLOSED by itself once that thing is
            # done (email sent, promotion shipped) — resolved_at/_reason.
            # reminders.audience: 'user' (rings the bell) | 'agent' (Neo's own
            # build/worker check-in — runs the turn, never rings).
            _ncols = {row[1] for row in c.execute(
                "PRAGMA table_info(notifications)").fetchall()}
            for _ncol, _ntype in (("ref", "TEXT"), ("resolved_at", "INTEGER"),
                                  ("resolved_reason", "TEXT")):
                if _ncol not in _ncols:
                    c.execute(f"ALTER TABLE notifications ADD COLUMN {_ncol} {_ntype}")
            # A CLOSED row is a READ row. resolve_notifications has stamped
            # read_at since it existed, but rows closed before that (or by a
            # hand UPDATE) could still read as unread history. Idempotent.
            c.execute("UPDATE notifications SET read_at = resolved_at "
                      "WHERE resolved_at IS NOT NULL AND read_at IS NULL")
            if "prompt_ts" not in {row[1] for row in c.execute(
                    "PRAGMA table_info(pending_shares)").fetchall()}:
                c.execute("ALTER TABLE pending_shares ADD COLUMN prompt_ts TEXT "
                          "NOT NULL DEFAULT ''")
            _rcols = {row[1] for row in c.execute(
                "PRAGMA table_info(reminders)").fetchall()}
            if "audience" not in _rcols:
                c.execute("ALTER TABLE reminders ADD COLUMN audience TEXT "
                          "NOT NULL DEFAULT 'user'")
            if "last_topic_summary" not in cols:
                c.execute("ALTER TABLE threads ADD COLUMN last_topic_summary TEXT")
            # Idempotent migration: reaper columns on tasks table.
            task_cols = {
                row[1] for row in c.execute("PRAGMA table_info(tasks)").fetchall()
            }
            if "slack_channel" not in task_cols:
                c.execute("ALTER TABLE tasks ADD COLUMN slack_channel TEXT")
            if "result_jsonl_path" not in task_cols:
                c.execute("ALTER TABLE tasks ADD COLUMN result_jsonl_path TEXT")
            # voicemail-callback-retry migration: parked answers.
            if "pending_callback_answer" not in task_cols:
                c.execute(
                    "ALTER TABLE tasks ADD COLUMN pending_callback_answer TEXT"
                )
            if "pending_since" not in task_cols:
                c.execute("ALTER TABLE tasks ADD COLUMN pending_since INTEGER")
            # task-gets-own-thread migration: when a bg_task fires
            # from a voice call, bg_task_runner opens a NEW top-level Slack
            # thread for that task and stashes its ts here. All result /
            # progress posts for the task land in this thread; the call
            # thread keeps only the live transcript. One-task-one-thread.
            if "slack_task_thread_ts" not in task_cols:
                c.execute(
                    "ALTER TABLE tasks ADD COLUMN slack_task_thread_ts TEXT"
                )
            # arch-4 task_kind migration: add task_kind /
            # thread_kind so recall, reaper, and retention can apply
            # per-kind policies. SQLite supports ALTER ADD COLUMN with
            # CHECK + NOT NULL DEFAULT — existing rows fill with the
            # default 'unknown' atomically.
            if "task_kind" not in task_cols:
                c.execute(
                    "ALTER TABLE tasks ADD COLUMN task_kind TEXT NOT NULL "
                    "DEFAULT 'unknown' CHECK (task_kind IN ("
                    "'voice_bg', 'dm_claude', 'triage', "
                    "'continuation_flush', 'test', 'unknown'))"
                )
            if "thread_kind" not in cols:
                c.execute(
                    "ALTER TABLE threads ADD COLUMN thread_kind TEXT NOT NULL "
                    "DEFAULT 'unknown' CHECK (thread_kind IN ("
                    "'echo_dm', 'voice_call', 'shared_channel', "
                    "'mpim', 'test', 'unknown'))"
                )
            # per-task model override: a task may pin a
            # specific model (Fable/Opus/…); NULL falls back to NEO_MODEL.
            if "model" not in task_cols:
                c.execute("ALTER TABLE tasks ADD COLUMN model TEXT")
            # per-thread runtime override (testing only):
            # NULL/"" = Neo's loop (the default for every new AND existing
            # thread — absent means Neo, so no backfill); "claude_code" runs
            # that one thread on the old Claude Code harness.
            if "runtime" not in task_cols:
                c.execute("ALTER TABLE tasks ADD COLUMN runtime TEXT")
            # The org app this thread builds/belongs
            # to. NULL = none. When set, the task wears that app's tile icon
            # for viewers who can see the app (org_logos.task_icon_ref).
            if "app_slug" not in task_cols:
                c.execute("ALTER TABLE tasks ADD COLUMN app_slug TEXT")
            # Reaper re-dispatch counter — a task that keeps dying
            # mid-work (times out before delivering) must not restart forever.
            if "redispatch_count" not in task_cols:
                c.execute("ALTER TABLE tasks ADD COLUMN redispatch_count INTEGER NOT NULL DEFAULT 0")
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_kind_active "
                "ON tasks(task_kind, last_active_at DESC)"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_threads_kind "
                "ON threads(thread_kind)"
            )
            # multi-tenant-DESIGN (ADDITIVE, flag-gated by
            # VULCAN_MULTI_USER). Nullable owner_email partitioning column on
            # the domain tables. Added via the proven idempotent
            # PRAGMA table_info + ALTER TABLE ADD COLUMN mechanism above — same
            # discipline as task_kind / thread_kind / slack_channel. NULL =
            # legacy / the super admin (pre-migration rows stay NULL, no backfill). With
            # the flag OFF, writers never set this column, so every new row is
            # NULL too and reads are never filtered on it — byte-identical to
            # today. `task_cols` / `cols` were read above.
            if "owner_email" not in task_cols:
                c.execute("ALTER TABLE tasks ADD COLUMN owner_email TEXT")
            if "owner_email" not in cols:
                c.execute("ALTER TABLE threads ADD COLUMN owner_email TEXT")
            # Tools-used strip + sticky AI summary (additive, same mechanism):
            #  tools_used    — JSON array of app keys Neo declared via [TOOLS:],
            #                  accumulated (union) across turns.
            #  summary_locked — 1 once a human edits the summary, so later AI
            #                  summaries never overwrite their wording.
            if "tools_used" not in task_cols:
                c.execute("ALTER TABLE tasks ADD COLUMN tools_used TEXT")
            if "summary_locked" not in task_cols:
                c.execute(
                    "ALTER TABLE tasks ADD COLUMN summary_locked INTEGER NOT NULL DEFAULT 0"
                )
            #  ai_title — a SHORT (3-6 word) generated name for the whole
            #  thread, distinct from the one-line `summary` subtitle and from
            #  the raw first message. Displayed as the task's bold title.
            #  title_locked — 1 once a human renames the thread, so the
            #  regenerating namer never overwrites their wording.
            if "ai_title" not in task_cols:
                c.execute("ALTER TABLE tasks ADD COLUMN ai_title TEXT")
            if "title_locked" not in task_cols:
                c.execute(
                    "ALTER TABLE tasks ADD COLUMN title_locked INTEGER NOT NULL DEFAULT 0"
                )
            #  ai_title_upto — message count the ai_title was last generated at,
            #  so the namer refreshes only every few turns (topic drift) rather
            #  than every message.
            if "ai_title_upto" not in task_cols:
                c.execute(
                    "ALTER TABLE tasks ADD COLUMN ai_title_upto INTEGER NOT NULL DEFAULT 0"
                )
            # starred tasks: a user can star/unstar a task from
            # the list or detail page. Starred tasks are pinned to the top of the
            # (non-search) task list; search ranking never reads this column.
            if "starred" not in task_cols:
                c.execute(
                    "ALTER TABLE tasks ADD COLUMN starred INTEGER NOT NULL DEFAULT 0"
                )
            # meeting-prep automation (ADDITIVE — same idempotent
            # PRAGMA table_info + ALTER ADD COLUMN pattern as owner_email/
            # ai_title). A calendar meeting gets its own task with a prep →
            # verify-Read.AI → post-meeting lifecycle. Meetings are identified
            # durably by `meeting_event_id IS NOT NULL` (NOT a new task_kind —
            # that would need a live-DB CHECK rebuild; same compromise
            # neo/web/automations.py::process_meeting already makes). Driven by
            # neo/domain/triage.py (creation) + neo/web/automations.py `meetings`
            # mode (the brain lifecycle). See skills/global/meeting-prep.md.
            #   meeting_event_id — stable calendar id (iCalUId|id) for dedup
            #   meeting_start_ms/meeting_end_ms — scheduled window (epoch ms)
            #   meeting_join_url — onlineMeeting.joinUrl (Read.AI verify)
            #   meeting_stage    — 'prep' | 'verified' | 'post' | 'done'
            #   meeting_due_at   — epoch secs the POST step is due (end+delay);
            #                      NULL once fired
            #   meeting_readai_id — matched Read.AI meeting id (post-hoc)
            # SELF-DRIVING (owner decision): a thread can drive itself —
            # after each Neo reply, Neo drafts the human's BEST next message
            # and parks it as an approval card, re-checking every
            # self_driving_mins minutes. The toggle is the steering wheel in
            # the thread header. self_driving_checked_at is the last tick, so
            # a restart never re-fires the same beat.
            # SPEND (owner decision): every turn's cost, accumulated on the
            # task so the thread and the task list can show what it has cost
            # so far. The number comes from the CLI's own per-turn
            # ``modelUsage[...].costUSD`` — already computed for a turn we
            # already paid for, so the badge itself costs ZERO extra tokens.
            for _mcol, _mtype in (
                ("self_driving", "INTEGER NOT NULL DEFAULT 0"),
                ("self_driving_mins", "INTEGER NOT NULL DEFAULT 2"),
                ("self_driving_checked_at", "INTEGER NOT NULL DEFAULT 0"),
                # AUTOPILOT SETTINGS, PER THREAD (owner decision: "I want it
                # per thread ... you put in or confirm settings and access it
                # again by pressing full autopilot again"). Everything the
                # wheel's panel writes lives here, NOT in user_settings: two
                # threads armed at once are usually armed for different work,
                # so one account-wide cadence/persona would be wrong in at
                # least one of them.
                #   max_streak  autonomous sends before it pauses for a human;
                #               0 = inherit the global ceiling.
                #   on_seat     only drive while the owner's own Anthropic
                #               SEAT is paying, never the org API key (see
                #               spawn_options.seat_gate_state). The super admin:
                #               "it means on the anthropic seat
                #               billing as opposed to api billing".
                #   resume      come back BY ITSELF when the seat's cooldown
                #               ends and it pays again.
                #   suspended   off-seat RIGHT NOW: armed, visibly paused,
                #               not sending. A real state rather than a
                #               silently skipped tick, because "quietly doing
                #               nothing" is indistinguishable from "Neo died"
                #               (owner decision: "auto on seat resume and
                #               shut off").
                #   persona     posture preset slug (steady/assertive/...).
                #   prompt      the drafting prompt, auto-generated from the
                #               persona and then freely editable.
                #   prompt_edited  a human touched it, so a persona change
                #               must ASK before overwriting their words.
                ("self_driving_max_streak", "INTEGER NOT NULL DEFAULT 0"),
                ("self_driving_on_seat", "INTEGER NOT NULL DEFAULT 0"),
                ("self_driving_resume", "INTEGER NOT NULL DEFAULT 1"),
                ("self_driving_suspended", "INTEGER NOT NULL DEFAULT 0"),
                ("self_driving_persona", "TEXT NOT NULL DEFAULT ''"),
                ("self_driving_prompt", "TEXT NOT NULL DEFAULT ''"),
                ("self_driving_prompt_edited", "INTEGER NOT NULL DEFAULT 0"),
                # WAITING, NOT FINISHED (owner decision: "it should wait in
                # these situations for time mentioned and then check back to
                # make sure things are on track ... instead it disengages").
                # A thread that is mid-wait — Neo is watching a running job,
                # a reply is expected, the thread named a time — has nothing
                # to say RIGHT NOW and everything to say in ten minutes. That
                # used to read as DONE and turn the wheel off for good.
                #   wait_until  epoch secs to stay quiet until; 0 = not
                #               waiting. The poller skips the thread entirely
                #               until then, and the tick that follows is told
                #               the wait elapsed so it writes the check-in.
                #   waits       consecutive waits, reset by any real message.
                #               Lets the prompt say "you have held twice
                #               already" instead of holding forever.
                ("self_driving_wait_until", "INTEGER NOT NULL DEFAULT 0"),
                ("self_driving_waits", "INTEGER NOT NULL DEFAULT 0"),
                # AUTO-APPROVE COMMITS (owner decision): Full Autopilot
                # ("auto") can no longer send a message in the owner's voice
                # (G1), but approving Neo's OWN code change is not that —
                # it is a real action in Neo's own name, gated on the exact
                # same super-admin check a human tap goes through, on the
                # strength of a setting the owner explicitly turned on. Off
                # by default. Only consulted when mode is "auto"; the card
                # still renders and the thread is told plainly it was
                # "committed by autopilot" rather than implying a human tap.
                ("self_driving_auto_commit", "INTEGER NOT NULL DEFAULT 0"),
                ("cost_usd", "REAL NOT NULL DEFAULT 0"),
                ("cost_turns", "INTEGER NOT NULL DEFAULT 0"),
                # Thread lifecycle (owner decision: "if I delete it it
                # should kill all its workers"). Three states, derived, not a
                # fourth status value: deleted_at > 0 is the soft-delete bin
                # (auto-purged after 30 days), archived_at > 0 is out of the
                # way but kept forever, and 0/0 is a live thread. status is
                # left alone on archive so a finished thread still reads
                # "done" when it comes back; status_before remembers what it
                # was before a soft delete overwrote it with 'deleted', which
                # is the only reason restore can put it back honestly.
                ("archived_at", "INTEGER NOT NULL DEFAULT 0"),
                ("deleted_at", "INTEGER NOT NULL DEFAULT 0"),
                ("status_before", "TEXT"),
            ):
                if _mcol not in task_cols:
                    c.execute(f"ALTER TABLE tasks ADD COLUMN {_mcol} {_mtype}")
            # self_driving is a MODE, not a bool: 0 off · 1 drafts (a tap
            # sends) · 2 hands-free (suggestions auto-send as the owner —
            # The super admin's experimental "rainbow road" tier). The old
            # =1 partial index would hide hands-free threads from the poller
            # roster, so it is replaced by a >=1 predicate.
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_deleted_at "
                "ON tasks(deleted_at) WHERE deleted_at > 0"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_archived_at "
                "ON tasks(archived_at) WHERE archived_at > 0"
            )
            c.execute("DROP INDEX IF EXISTS idx_tasks_self_driving")
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_self_driving2 "
                "ON tasks(self_driving) WHERE self_driving >= 1"
            )
            for _mcol, _mtype in (
                ("meeting_event_id", "TEXT"),
                ("meeting_start_ms", "INTEGER"),
                ("meeting_end_ms", "INTEGER"),
                ("meeting_join_url", "TEXT"),
                ("meeting_stage", "TEXT"),
                ("meeting_due_at", "INTEGER"),
                ("meeting_readai_id", "TEXT"),
            ):
                if _mcol not in task_cols:
                    c.execute(f"ALTER TABLE tasks ADD COLUMN {_mcol} {_mtype}")
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_meeting_due "
                "ON tasks(meeting_due_at) WHERE meeting_due_at IS NOT NULL"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_meeting_event "
                "ON tasks(meeting_event_id)"
            )
            # Per-reply tools footer (additive, same mechanism): JSON array of
            # app keys Neo used on THIS message's turn — distinct from
            # tasks.tools_used (the accumulated union). Lets the chat render a
            # per-reply "N tools" footer like Slack's, not just the header strip.
            vmsg_cols = {
                row[1]
                for row in c.execute(
                    "PRAGMA table_info(vulcan_thread_messages)"
                ).fetchall()
            }
            if "turn_tools" not in vmsg_cols:
                c.execute(
                    "ALTER TABLE vulcan_thread_messages ADD COLUMN turn_tools TEXT"
                )
            # MULTI-USER PHASE 1. Two facts a shared
            # thread needs per row, which ``author`` was overloaded to carry:
            #   principal - the HUMAN this row acts for. A human row's own
            #               email; a reminder/wake's person (the author stays
            #               'reminder'); a Neo reply's turn requester.
            #   audience  - who may SEE and TAP this row. NULL = everyone on
            #               the thread (conversation); an email = that person
            #               only (a connect/secret/draft card for them).
            if "principal" not in vmsg_cols:
                c.execute(
                    "ALTER TABLE vulcan_thread_messages ADD COLUMN principal TEXT"
                )
            if "app_mark" not in {r[1] for r in c.execute("PRAGMA table_info(connection_grants)")}:
                c.execute("ALTER TABLE connection_grants ADD COLUMN app_mark TEXT")
            if "audience" not in vmsg_cols:
                c.execute(
                    "ALTER TABLE vulcan_thread_messages ADD COLUMN audience TEXT"
                )
            # reminder re-attribution (owner decision: "Neo should be asking
            # and responding to its own reminders"): fired reminders used to be
            # authored as the USER, so watch pings rendered under their name.
            # New rows use author='reminder'; flip the legacy rows so old
            # threads read right too. Idempotent (flipped rows no longer
            # match). Only rows authored by the task's own owner are touched —
            # a cross-user reminder keeps its email author on purpose (the
            # workspace guard derives the requester from it).
            c.execute(
                "UPDATE vulcan_thread_messages SET author = 'reminder' "
                "WHERE kind = 'message' AND body LIKE '⏰ **Reminder:**%' "
                "AND author NOT IN ('echo', 'vulcan', 'reminder', '') "
                "AND author = (SELECT t.owner_email FROM tasks t "
                "              WHERE t.task_number = vulcan_thread_messages.task_number)"
            )
            # Teams approval hold: a held Teams send/act reply
            # carries the surface it came from + the Bot Framework post context
            # (service_url / conversation_id / reply_to_id) so the background
            # poller can post it out-of-band once approved.
            pa_cols = {
                row[1]
                for row in c.execute(
                    "PRAGMA table_info(pending_approvals)"
                ).fetchall()
            }
            if "surface" not in pa_cols:
                c.execute("ALTER TABLE pending_approvals ADD COLUMN surface TEXT")
            if "post_ctx_json" not in pa_cols:
                c.execute("ALTER TABLE pending_approvals ADD COLUMN post_ctx_json TEXT")
            # tenant scope: owner_id is NOT a tenant key — it holds
            # an email on the web path, the literal "avery" on the Teams path
            # and a Slack user id from bot.py. The TASK is the only honest key
            # for the rows a signed-in session can reach, so carry it.
            # Existing rows stay NULL and remain system-context only.
            if "task_number" not in pa_cols:
                c.execute(
                    "ALTER TABLE pending_approvals ADD COLUMN task_number INTEGER")
            # add-to-channel: to add a member to the team behind a
            # Teams channel we need the team's M365 group id (aadGroupId) — the
            # conversation_id is only the channel thread. Captured from the
            # incoming activity's channelData.team when Neo sees a message, so
            # any live channel has it; older rows fill in on the next message.
            tctx_cols = {
                row[1]
                for row in c.execute(
                    "PRAGMA table_info(teams_thread_ctx)"
                ).fetchall()
            }
            if "team_group_id" not in tctx_cols:
                c.execute("ALTER TABLE teams_thread_ctx ADD COLUMN team_group_id TEXT")
            # Per-Teams-channel approval settings. '*' is the global default row.
            c.execute(
                "CREATE TABLE IF NOT EXISTS teams_channel_approvals ("
                "  conversation_id TEXT PRIMARY KEY,"
                "  name TEXT,"
                "  require_approval INTEGER NOT NULL DEFAULT 1,"
                "  deliver_link INTEGER NOT NULL DEFAULT 1,"
                "  deliver_card INTEGER NOT NULL DEFAULT 0,"
                "  updated_at INTEGER"
                ")"
            )
            c.execute(
                "INSERT INTO teams_channel_approvals "
                "(conversation_id, name, require_approval, deliver_link, "
                " deliver_card, updated_at) "
                "VALUES ('*', 'Default (all group channels)', 1, 1, 0, 0) "
                "ON CONFLICT(conversation_id) DO NOTHING"
            )
            # Per-echo-user settings (channel prefs etc.), keyed by canonical
            # email. settings_json is a merged-over-defaults dict; see
            # get_user_settings / set_user_settings.
            c.execute(
                "CREATE TABLE IF NOT EXISTS user_settings ("
                "  user_email TEXT PRIMARY KEY,"
                "  settings_json TEXT NOT NULL DEFAULT '{}',"
                "  updated_at INTEGER NOT NULL DEFAULT 0"
                ")"
            )
            # identity layer: seed the audit-confirmed aliases.
            # INSERT OR IGNORE = idempotent; a hand-edited/removed row is
            # never resurrected against an admin's intent because removal
            # isn't a supported flow yet — re-seeding keeps the map whole.
            for _alias, _canon, _src in SEED_ALIASES:
                c.execute(
                    "INSERT OR IGNORE INTO user_aliases "
                    "(alias, canonical, source, added_at) VALUES (?, ?, ?, ?)",
                    (_alias, _canon, _src, int(time.time())),
                )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_owner "
                "ON tasks(owner_email)"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS idx_threads_owner "
                "ON threads(owner_email)"
            )
            # Backfill — idempotent: only updates rows still tagged as
            # 'unknown'. Each pass narrows the unknown set further.
            # Continuation flushes are stamped by bg_task_runner with a
            # 'continuation flush' summary_label; backfill catches the
            # summary text directly. Test rows are heuristic: synthetic
            # conversation_ids (CAtest_*) and pytest-style thread_ts.
            c.execute(
                "UPDATE tasks SET task_kind = 'continuation_flush' "
                "WHERE task_kind = 'unknown' "
                "AND (summary LIKE '%continuation flush%' "
                "OR user_message LIKE '%continuation flush%')"
            )
            c.execute(
                "UPDATE tasks SET task_kind = 'test' "
                "WHERE task_kind = 'unknown' "
                "AND (conversation_id LIKE 'CAtest_%' "
                "OR thread_ts LIKE 'pytest-%' "
                "OR thread_ts LIKE 'test-%')"
            )
            c.execute(
                "UPDATE threads SET thread_kind = 'voice_call' "
                "WHERE thread_kind = 'unknown' "
                "AND thread_ts LIKE 'voice-CA%'"
            )
            c.execute(
                "UPDATE threads SET thread_kind = 'test' "
                "WHERE thread_kind = 'unknown' "
                "AND (thread_ts LIKE 'pytest-%' "
                "OR thread_ts LIKE 'test-%')"
            )
            # Real Slack thread_ts is a numeric string like
            # '1700003000.003100'. GLOB pattern below matches it.
            c.execute(
                "UPDATE threads SET thread_kind = 'echo_dm' "
                "WHERE thread_kind = 'unknown' "
                "AND thread_ts GLOB '[0-9]*.*[0-9]*'"
            )
        return _brand_new_db

    # The pre-split default Home layout (what home_cards = NULL used to mean),
    # with the greeting the old fixed header carried. Stamped once by
    # _stamp_legacy_home_layouts; new code's default is just ["hello"].
    _LEGACY_HOME_CARDS = (
        {"id": "hello"}, {"id": "triage"}, {"id": "inbox"}, {"id": "meetings"},
        {"id": "activity", "size": "lg"},
    )

    def _stamp_legacy_home_layouts(self) -> None:
        """One-time: freeze every EXISTING user's Home layout from when the
        greeting became a tile (see __init__). Org members with no
        customization get the old default spelled out; customized layouts
        gain the greeting up front."""
        with self._conn() as c:
            self._ensure_org_tables(c)
            row = c.execute(
                "SELECT home_cards_stamped FROM org_settings WHERE id = 1"
            ).fetchone()
            if row and row[0]:
                return
            try:
                users = c.execute(
                    "SELECT email, role, is_primary FROM users"
                ).fetchall()
            except sqlite3.OperationalError:
                users = []  # no users table: nothing to stamp
        now = int(time.time())
        org_roles = ("member", "admin", "super_admin", "owner")
        for email, role, is_primary in users:
            email = (email or "").strip().lower()
            if not email:
                continue
            member = bool(is_primary) or (role or "member").lower() in org_roles
            current = self.get_user_settings(email).get("home_cards")
            if current is None:
                new = list(self._LEGACY_HOME_CARDS) if member else None
            else:
                header = [{"id": "hello"}]
                have = {c2.get("id") for c2 in current if isinstance(c2, dict)}
                new = [h for h in header if h["id"] not in have] + list(current)
            if new is not None and new != current:
                self.set_user_settings(email, {"home_cards": new}, now=now)
        with self._conn() as c:
            c.execute(
                "UPDATE org_settings SET home_cards_stamped = 1, "
                "updated_at = ? WHERE id = 1", (now,),
            )

    def _use(self, conn=None):
        """``with self._use(conn) as c:`` — the caller's open connection when
        one is passed (NOT closed here: its owner closes it), else a fresh
        ``_conn()`` exactly as before. This is how a hot route reads many
        things on ONE connection instead of paying a connect + PRAGMA + close
        per query (slow_diag6)."""
        if conn is None:
            return self._conn()
        import contextlib
        return contextlib.nullcontext(conn)

    def _conn(self) -> "_ClosingConn":
        # timeout + busy_timeout: a writer mid-transaction makes others WAIT
        # (up to 15s) instead of instantly raising "database is locked". The
        # outage was a storm of instant-fail lock errors from every
        # service while one worker held a long transaction.
        # factory: writer-lock telemetry (neo/core/db_telemetry.py) — logs who
        # held state.db's write lock, and for how long, past NEO_DB_LOCK_LOG_MS.
        conn = sqlite3.connect(self.db_path, timeout=15,
                               factory=_db_telemetry.factory())
        try:
            conn.execute("PRAGMA busy_timeout=15000")
        except sqlite3.Error:
            pass
        return _ClosingConn(conn, self.db_path)

    def get_session(self, thread_ts: str) -> Optional[str]:
        with self._conn() as c:
            row = c.execute(
                "SELECT session_uuid FROM threads WHERE thread_ts = ?",
                (thread_ts,),
            ).fetchone()
        return row[0] if row else None

    def save_session(
        self,
        thread_ts: str,
        session_uuid: str,
        channel_id: str,
        user_id: str,
        now: int,
        claude_json_mtime: float | None = None,
        thread_kind: str = "unknown",
        owner_email: str | None = None,
    ) -> None:
        # `owner_email` multi-tenant partition stamp. Defaults to the PRIMARY
        # user when omitted (all current thread creators act as the super admin), so no
        # NULL-owner rows are created — the scoped read predicate treats NULL
        # as visible-to-all, so NULL rows would leak across users. On CONFLICT
        # we never downgrade a previously-set owner back to NULL.
        mtime = float(claude_json_mtime) if claude_json_mtime is not None else 0.0
        owner = (
            (owner_email or "").strip().lower()
            or _primary_email(self.db_path)
        )
        with self._conn() as c:
            # ON CONFLICT preserves a previously-stamped kind unless the
            # incoming caller is upgrading from 'unknown' to a real kind.
            # Downgrading to 'unknown' is ignored so an older path can't
            # erase a kind the new writer set.
            c.execute(
                """
                INSERT INTO threads (thread_ts, session_uuid, channel_id, user_id, created_at, last_seen_at, msg_count, claude_json_mtime, thread_kind, owner_email)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(thread_ts) DO UPDATE SET
                    last_seen_at = excluded.last_seen_at,
                    msg_count = msg_count + 1,
                    claude_json_mtime = CASE
                        WHEN excluded.claude_json_mtime > 0 THEN excluded.claude_json_mtime
                        ELSE threads.claude_json_mtime
                    END,
                    thread_kind = CASE
                        WHEN excluded.thread_kind != 'unknown' THEN excluded.thread_kind
                        ELSE threads.thread_kind
                    END,
                    owner_email = CASE
                        WHEN excluded.owner_email IS NOT NULL THEN excluded.owner_email
                        ELSE threads.owner_email
                    END
                """,
                (thread_ts, session_uuid, channel_id, user_id, now, now, mtime, thread_kind, owner),
            )

    def touch(self, thread_ts: str, now: int) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE threads SET last_seen_at = ?, msg_count = msg_count + 1 WHERE thread_ts = ?",
                (now, thread_ts),
            )

    # --- rolling thread-context summary (shared by every surface) ------------
    # Backs neo.core.thread_context.rolling_summary: a cached summary of the
    # older turns of a thread, keyed by an opaque thread_key (web: task number;
    # Slack: thread_ts). Regenerated only every few turns, so long threads don't
    # pay a summarization cost each message.
    @staticmethod
    def _ensure_thread_summaries(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS thread_summaries ("
            "thread_key TEXT PRIMARY KEY, summary TEXT NOT NULL, "
            "upto_count INTEGER NOT NULL, updated_at INTEGER NOT NULL)"
        )

    def get_thread_summary(self, thread_key: str) -> Optional[dict]:
        with self._conn() as c:
            self._ensure_thread_summaries(c)
            row = c.execute(
                "SELECT summary, upto_count FROM thread_summaries WHERE thread_key = ?",
                (str(thread_key),),
            ).fetchone()
        return {"summary": row[0], "upto_count": row[1]} if row else None

    def set_thread_summary(
        self, thread_key: str, summary: str, upto_count: int, now: int,
    ) -> None:
        with self._conn() as c:
            self._ensure_thread_summaries(c)
            c.execute(
                "INSERT INTO thread_summaries (thread_key, summary, upto_count, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(thread_key) DO UPDATE SET "
                "summary = excluded.summary, upto_count = excluded.upto_count, "
                "updated_at = excluded.updated_at",
                (str(thread_key), summary, int(upto_count), int(now)),
            )

    # ---- Turn tool log (per-turn instrumentation + working-state backing) --
    # Every stateless Neo turn re-derives its context from scratch, so it can
    # re-read files/URLs it already read on a prior turn (measured ~4% dup
    # Reads, ~800K re-ingested tokens on a long coding task). This log
    # records each turn's tool calls (name + normalized target) so we can
    # (a) measure that re-ingestion and (b) inject a compact "already read /
    # already edited" block into the next turn's prompt (work_state.py).
    # --- turn timings (Goal 2) -------------------------------
    # One row per delivered turn: how long from the user's send to the reply
    # landing, whether the session was COLD (context rebuilt + CLI spawned)
    # and how long that rebuild took. Until this existed "Neo is slow" was
    # a feeling and a journal grep; /healthz now carries p50/p95 of the last
    # 200 turns so the speed goal has a number to move.
    @staticmethod
    def _ensure_turn_timings(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS turn_timings ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  task_number INTEGER NOT NULL,"
            "  started_at INTEGER NOT NULL,"
            "  delivered_at INTEGER NOT NULL,"
            "  cold INTEGER NOT NULL DEFAULT 0,"
            "  context_ms INTEGER,"
            "  partials INTEGER NOT NULL DEFAULT 0,"
            "  created_at INTEGER NOT NULL)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_turn_timings_at "
            "ON turn_timings(delivered_at)"
        )
        # Did the cold context come from cache (no summary
        # refresh in front of the turn)? NULL on warm turns and old rows.
        cols = {r[1] for r in c.execute("PRAGMA table_info(turn_timings)")}
        if "context_cache_hit" not in cols:
            c.execute("ALTER TABLE turn_timings ADD COLUMN context_cache_hit INTEGER")
        # accepted → FIRST thing the requester could
        # see (first streamed beat, activity line or preview), in ms. The
        # delivery number above can be minutes on a healthy long turn; this
        # is the one that measures "Neo went silent". NULL on old rows and
        # turns that streamed nothing before the final.
        if "first_visible_ms" not in cols:
            c.execute("ALTER TABLE turn_timings ADD COLUMN first_visible_ms INTEGER")
        # "Match Claude Code's speed": WHICH
        # harness ran the turn and where its time went, so Neo's loop can be
        # judged against Claude Code on numbers. All additive + nullable; old
        # rows read as engine "unknown". See neo/core/turn_clock.py.
        for name, decl in _TURN_TIMING_PHASE_COLS:
            if name not in cols:
                c.execute(f"ALTER TABLE turn_timings ADD COLUMN {name} {decl}")

    def log_turn_timing(
        self, task_number: int, *, started_at: int, delivered_at: int,
        cold: bool, context_ms: Optional[int] = None, partials: int = 0,
        context_cache_hit: Optional[bool] = None,
        first_visible_ms: Optional[int] = None,
        **phases: Any,
    ) -> None:
        """One delivered turn. ``phases`` are the optional per-engine columns
        (``_TURN_TIMING_PHASE_COLS``: engine, model, total_ms,
        context_built_ms, first_token_ms, first_tool_ms, model_ms, tool_ms,
        round_trips, input_tokens, cache_read_tokens) — normally
        ``TurnClock.row()``. Unknown names are ignored, never an error."""
        extra = {k: v for k, v in phases.items()
                 if k in _TURN_TIMING_PHASE_NAMES and v is not None}
        cols = ["task_number", "started_at", "delivered_at", "cold",
                "context_ms", "partials", "created_at", "context_cache_hit",
                "first_visible_ms"]
        vals: list = [
            int(task_number), int(started_at), int(delivered_at),
            1 if cold else 0, None if context_ms is None else int(context_ms),
            int(partials), int(time.time()),
            None if context_cache_hit is None else (1 if context_cache_hit else 0),
            None if first_visible_ms is None else int(first_visible_ms)]
        for k, v in extra.items():
            cols.append(k)
            vals.append(str(v)[:120] if k in ("engine", "model") else int(v))
        with self._conn() as c:
            self._ensure_turn_timings(c)
            c.execute(
                f"INSERT INTO turn_timings ({', '.join(cols)}) "
                f"VALUES ({','.join('?' * len(cols))})", vals,
            )

    def turn_latency_summary(self, limit: int = 200) -> dict:
        """p50/p95 seconds from send to delivery over the last ``limit``
        turns, split cold/warm, plus the median cold context build."""
        with self._conn() as c:
            self._ensure_turn_timings(c)
            rows = c.execute(
                "SELECT started_at, delivered_at, cold, context_ms, context_cache_hit, "
                "first_visible_ms "
                "FROM turn_timings ORDER BY id DESC LIMIT ?", (int(limit),),
            ).fetchall()

        def pct(vals: list, p: float):
            if not vals:
                return None
            s = sorted(vals)
            return s[min(len(s) - 1, int(round((len(s) - 1) * p)))]

        out: dict = {"n": len(rows)}
        for label, want in (("warm", 0), ("cold", 1)):
            secs = [max(0, int(r[1]) - int(r[0])) for r in rows if int(r[2]) == want]
            out[label] = {"n": len(secs), "p50_s": pct(secs, 0.5), "p95_s": pct(secs, 0.95)}
        ctx = [int(r[3]) for r in rows if r[3] is not None]
        out["cold_context_p50_ms"] = pct(ctx, 0.5)
        # Split by whether the context came from cache: the cold-start work
        # is judged by the miss→hit shift of this number.
        hits = [int(r[3]) for r in rows if r[3] is not None and r[4] == 1]
        misses = [int(r[3]) for r in rows if r[3] is not None and r[4] == 0]
        out["cold_context"] = {
            "hits": len(hits), "misses": len(misses),
            "hit_p50_ms": pct(hits, 0.5), "miss_p50_ms": pct(misses, 0.5),
        }
        # Lane 5.2: time to FIRST VISIBLE output (accepted → first streamed
        # beat / activity line). p90 rather than p95 to match the latency
        # budget's target metric.
        fv = [int(r[5]) for r in rows if r[5] is not None]
        out["first_visible"] = {
            "n": len(fv), "p50_ms": pct(fv, 0.5), "p90_ms": pct(fv, 0.9),
        }
        # Goal 3: the same numbers PER ENGINE, so "is Neo's loop
        # as fast as Claude Code" is read off /healthz, not argued. Rows from
        # before the engine column read as "unknown".
        with self._conn() as c:
            prow = c.execute(
                "SELECT engine, started_at, delivered_at, total_ms, "
                "first_visible_ms, first_token_ms, first_tool_ms, model_ms, "
                "tool_ms, round_trips, input_tokens, cache_read_tokens "
                "FROM turn_timings ORDER BY id DESC LIMIT ?", (int(limit),),
            ).fetchall()
        groups: dict = {}
        for r in prow:
            groups.setdefault(r[0] or "unknown", []).append(r)
        by_engine: dict = {}
        for eng, rs in sorted(groups.items()):
            e2e = [int(r[3]) if r[3] is not None
                   else max(0, int(r[2]) - int(r[1])) * 1000 for r in rs]

            def col(i: int, _rs=rs) -> list:
                return [int(r[i]) for r in _rs if r[i] is not None]

            fvs, ftok, ftool = col(4), col(5), col(6)
            mms, tms, rts = col(7), col(8), col(9)
            inp, cached = col(10), col(11)
            by_engine[eng] = {
                "n": len(rs),
                "e2e_p50_ms": pct(e2e, 0.5), "e2e_p95_ms": pct(e2e, 0.95),
                "first_visible_p50_ms": pct(fvs, 0.5),
                "first_visible_p90_ms": pct(fvs, 0.9),
                "first_token_p50_ms": pct(ftok, 0.5),
                "first_tool_p50_ms": pct(ftool, 0.5),
                "model_p50_ms": pct(mms, 0.5), "tool_p50_ms": pct(tms, 0.5),
                "round_trips_p50": pct(rts, 0.5),
                "cache_read_share": (round(sum(cached) / sum(inp), 3)
                                     if inp and sum(inp) else None),
            }
        out["by_engine"] = by_engine
        return out

    # ------------------------------------------------------------------
    # E4.1: which model each purpose runs on (model_routes) and what every
    # call cost (model_spend). Org-level product data with no owner on the
    # row; see neo/domain/model_routing.py.
    # ------------------------------------------------------------------
    @staticmethod
    def _ensure_model_routes(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS model_routes ("
            "  purpose TEXT PRIMARY KEY,"
            "  model TEXT NOT NULL,"
            "  updated_by TEXT,"
            "  updated_at INTEGER NOT NULL)"
        )

    def list_model_routes(self) -> dict:
        """purpose -> {model, updated_by, updated_at} for every pinned row."""
        with self._conn() as c:
            self._ensure_model_routes(c)
            rows = c.execute(
                "SELECT purpose, model, updated_by, updated_at FROM model_routes"
            ).fetchall()
        return {r[0]: {"model": r[1], "updated_by": r[2], "updated_at": r[3]} for r in rows}

    def set_model_route(self, purpose: str, model: str, *, actor: str,
                        now: Optional[int] = None) -> None:
        """Pin ``purpose`` to ``model``; an empty model deletes the row."""
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            self._ensure_model_routes(c)
            if not (model or "").strip():
                c.execute("DELETE FROM model_routes WHERE purpose = ?", (purpose,))
                return
            c.execute(
                "INSERT INTO model_routes (purpose, model, updated_by, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(purpose) DO UPDATE SET "
                "model = excluded.model, updated_by = excluded.updated_by, "
                "updated_at = excluded.updated_at",
                (purpose, model.strip(), actor, ts),
            )

    @staticmethod
    def _ensure_model_spend(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS model_spend ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  at INTEGER NOT NULL,"
            "  purpose TEXT NOT NULL,"
            "  model TEXT NOT NULL,"
            "  provider TEXT NOT NULL,"
            "  engine TEXT NOT NULL,"
            "  task_number INTEGER,"
            "  input_tokens INTEGER NOT NULL DEFAULT 0,"
            "  output_tokens INTEGER NOT NULL DEFAULT 0,"
            "  cache_read_tokens INTEGER NOT NULL DEFAULT 0,"
            "  usd REAL,"
            "  ms INTEGER)"
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_model_spend_at ON model_spend(at)")
        # One row per PAID ATTEMPT: the router's Decision
        # mints an attempt id, and a settle that runs twice for the same
        # attempt+model is a no-op instead of a double charge. ``payer`` is
        # "seat:<email>" / "org" — who the router said pays.
        # ``reason`` / ``system_job`` (round 3): WHY the router chose that
        # payer (seat_ready, seat_parked, system_job, ...) and, for work no
        # person asked for, WHICH named job — so a row answers "who decided
        # the org pays, and on what ground" without a second log.
        cols = {r[1] for r in c.execute("PRAGMA table_info(model_spend)").fetchall()}
        for col in ("attempt_id", "payer", "reason", "system_job"):
            if col not in cols:
                c.execute(f"ALTER TABLE model_spend ADD COLUMN {col} TEXT")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_model_spend_attempt "
                  "ON model_spend(attempt_id, model) WHERE attempt_id IS NOT NULL")

    def log_model_spend(
        self, *, purpose: str, model: str, provider: str, engine: str,
        input_tokens: int = 0, output_tokens: int = 0, cache_read_tokens: int = 0,
        usd: Optional[float] = None, ms: Optional[int] = None,
        task_number: Optional[int] = None, now: Optional[int] = None,
        attempt_id: Optional[str] = None, payer: Optional[str] = None,
        reason: Optional[str] = None, system_job: Optional[str] = None,
        task_usd: Optional[float] = None,
        task_turns: int = 1,
    ) -> bool:
        """One finished model call. ``usd`` None = unpriced (tokens kept).
        Returns False when ``attempt_id`` + ``model`` was already settled
        (idempotent settle), True when the row was written.

        ``task_usd``: also add this much to ``task_number``'s running total —
        IN THE SAME TRANSACTION, and only when the row was new. A crash can
        no longer keep the row and lose the increment, and a re-settle of the
        same attempt can no longer add it twice.

        ``task_turns``: how many TURNS that increment counts as (default 1).
        A tool-loop turn makes many model calls; only its first priced call
        counts the turn, the rest pass 0 so ``cost_turns`` means user turns,
        not model calls."""
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            self._ensure_model_spend(c)
            cur = c.execute(
                "INSERT OR IGNORE INTO model_spend (at, purpose, model, provider, engine, "
                "task_number, input_tokens, output_tokens, cache_read_tokens, usd, ms, "
                "attempt_id, payer, reason, system_job) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ts, purpose, model, provider, engine,
                 None if task_number is None else int(task_number),
                 int(input_tokens or 0), int(output_tokens or 0), int(cache_read_tokens or 0),
                 None if usd is None else float(usd), None if ms is None else int(ms),
                 attempt_id or None, payer or None, reason or None, system_job or None),
            )
            fresh = bool(cur.rowcount)
            if fresh and task_number is not None and task_usd and float(task_usd) > 0:
                c.execute(
                    "UPDATE tasks SET cost_usd = cost_usd + ?, "
                    "cost_turns = cost_turns + ? WHERE task_number = ?",
                    (float(task_usd), max(0, int(task_turns)), int(task_number)),
                )
            return fresh

    def model_spend_summary(self, *, since: int) -> dict:
        """Spend since ``since`` folded by engine, model and purpose."""
        with self._conn() as c:
            self._ensure_model_spend(c)
            tot = c.execute(
                "SELECT COUNT(*), COALESCE(SUM(usd), 0), SUM(CASE WHEN usd IS NULL THEN 1 ELSE 0 END), "
                "COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0) "
                "FROM model_spend WHERE at >= ?", (int(since),),
            ).fetchone()

            def fold(col: str) -> list:
                rows = c.execute(
                    f"SELECT {col}, COUNT(*), COALESCE(SUM(usd), 0), "
                    "SUM(CASE WHEN usd IS NULL THEN 1 ELSE 0 END), "
                    "COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0) "
                    f"FROM model_spend WHERE at >= ? GROUP BY {col} ORDER BY 3 DESC, 2 DESC",
                    (int(since),),
                ).fetchall()
                return [{"key": r[0], "calls": int(r[1]), "usd": round(float(r[2]), 6),
                         "unpriced_calls": int(r[3] or 0),
                         "input_tokens": int(r[4]), "output_tokens": int(r[5])} for r in rows]

            return {
                "since": int(since),
                "calls": int(tot[0] or 0),
                "usd": round(float(tot[1] or 0), 6),
                "unpriced_calls": int(tot[2] or 0),
                "input_tokens": int(tot[3] or 0),
                "output_tokens": int(tot[4] or 0),
                "by_engine": fold("engine"),
                "by_model": fold("model"),
                "by_purpose": fold("purpose"),
            }

    def model_spend_groups(self, *, since: int,
                           until: Optional[int] = None) -> list:
        """The ledger grouped by the facts that say WHO a call was for. One dict per group:
        ``payer`` ("seat:<email>" / "org" / None), ``owner_email`` (the
        row's task owner via tasks.owner_email, None when the task has no
        owner or there is no task), ``has_task``, ``system_job``, and the
        calls / usd / unpriced_calls / token sums. Cross-owner by design —
        it names every member's spend — so it is SCOPE_SYSTEM_ONLY: an
        app reads it through the granted ``usage`` read (domain/app_reads.py)."""
        hi = int(until) if until is not None else 2 ** 62
        with self._conn() as c:
            self._ensure_model_spend(c)
            rows = c.execute(
                "SELECT s.payer, t.owner_email, (s.task_number IS NOT NULL), "
                "s.system_job, COUNT(*), COALESCE(SUM(s.usd), 0), "
                "SUM(CASE WHEN s.usd IS NULL THEN 1 ELSE 0 END), "
                "COALESCE(SUM(s.input_tokens), 0), COALESCE(SUM(s.output_tokens), 0) "
                "FROM model_spend s LEFT JOIN tasks t ON t.task_number = s.task_number "
                "WHERE s.at >= ? AND s.at < ? "
                "GROUP BY 1, 2, 3, 4",
                (int(since), hi),
            ).fetchall()
        return [{"payer": r[0], "owner_email": r[1], "has_task": bool(r[2]),
                 "system_job": r[3], "calls": int(r[4]), "usd": float(r[5] or 0),
                 "unpriced_calls": int(r[6] or 0), "input_tokens": int(r[7]),
                 "output_tokens": int(r[8])} for r in rows]

    # ------------------------------------------------------------------
    # Turns in flight. A row exists from the moment the session
    # worker ACCEPTS a turn until its reply is delivered. Whatever is still
    # here when the worker starts was interrupted — by a promotion restart,
    # a reboot, a crash — and the worker resumes it by itself. Before this,
    # 12 turns in one day ended with "say continue and I'll pick up where I
    # left off" (owner decision: "a real in-work thread should have restarted after
    # the reboots and kept going without user intervention").
    # ------------------------------------------------------------------
    @staticmethod
    def _ensure_inflight_turns(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS inflight_turns ("
            "  task_number INTEGER PRIMARY KEY,"
            "  prompt TEXT NOT NULL,"
            "  requester TEXT,"
            "  started_at INTEGER NOT NULL,"
            "  attempts INTEGER NOT NULL DEFAULT 0)"
        )

    def mark_turn_inflight(self, task_number: int, prompt: str, *,
                           requester: Optional[str] = None,
                           now: Optional[int] = None) -> None:
        """Record that ``task_number`` has a turn running for ``prompt``. A
        second mark for the same task (a steer folded into the running turn)
        appends the text so a resume carries the whole ask."""
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            self._ensure_inflight_turns(c)
            row = c.execute(
                "SELECT prompt, attempts FROM inflight_turns WHERE task_number = ?",
                (int(task_number),),
            ).fetchone()
            if row and (row[0] or "").strip() and prompt.strip() not in row[0]:
                merged = (row[0].rstrip() + "\n\n" + prompt.strip())[:20000]
                c.execute(
                    "UPDATE inflight_turns SET prompt = ?, requester = COALESCE(?, requester), "
                    "started_at = ? WHERE task_number = ?",
                    (merged, requester, ts, int(task_number)),
                )
                return
            c.execute(
                "INSERT INTO inflight_turns (task_number, prompt, requester, started_at, attempts) "
                "VALUES (?,?,?,?,0) ON CONFLICT(task_number) DO UPDATE SET "
                "prompt = excluded.prompt, requester = COALESCE(excluded.requester, requester), "
                "started_at = excluded.started_at",
                (int(task_number), prompt[:20000], requester, ts),
            )

    def clear_turn_inflight(self, task_number: int) -> None:
        with self._conn() as c:
            self._ensure_inflight_turns(c)
            c.execute("DELETE FROM inflight_turns WHERE task_number = ?", (int(task_number),))

    def get_turn_inflight(self, task_number: int) -> Optional[dict]:
        """The in-flight row for one task, or None. The external (Neo) loop
        keys its step checkpoint on this row's prompt + requester, so a
        resumed turn finds the checkpoint its killed predecessor wrote."""
        with self._conn() as c:
            self._ensure_inflight_turns(c)
            cur = c.execute(
                "SELECT task_number, prompt, requester, started_at, attempts FROM inflight_turns "
                "WHERE task_number = ?", (int(task_number),),
            )
            rows = self._dicts(cur)
        return rows[0] if rows else None

    def bump_turn_inflight(self, task_number: int) -> int:
        """Count one resume attempt; returns the new count."""
        with self._conn() as c:
            self._ensure_inflight_turns(c)
            c.execute("UPDATE inflight_turns SET attempts = attempts + 1 WHERE task_number = ?",
                      (int(task_number),))
            row = c.execute("SELECT attempts FROM inflight_turns WHERE task_number = ?",
                            (int(task_number),)).fetchone()
        return int(row[0]) if row else 0

    def list_inflight_turns(self, *, max_age_secs: int = 6 * 3600,
                            now: Optional[int] = None) -> list[dict]:
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            self._ensure_inflight_turns(c)
            cur = c.execute(
                "SELECT task_number, prompt, requester, started_at, attempts FROM inflight_turns "
                "WHERE started_at >= ? ORDER BY started_at", (ts - int(max_age_secs),),
            )
            return self._dicts(cur)

    # ------------------------------------------------------------------
    # Turn-principal audit: every time the host refused or
    # specially allowed something on the strength of a turn's token —
    # a task the caller named that is not the token's, a super admin
    # reaching across owners — one row here. Org-level ops data.
    # ------------------------------------------------------------------
    @staticmethod
    def _ensure_turn_audit(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS turn_audit ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  at INTEGER NOT NULL,"
            "  event TEXT NOT NULL,"
            "  task_number INTEGER,"
            "  requester TEXT,"
            "  detail TEXT)"
        )

    def log_turn_audit(self, event: str, *, task_number: Optional[int] = None,
                       requester: Optional[str] = None, detail: str = "",
                       now: Optional[int] = None) -> None:
        with self._conn() as c:
            self._ensure_turn_audit(c)
            c.execute(
                "INSERT INTO turn_audit (at, event, task_number, requester, detail) VALUES (?,?,?,?,?)",
                (int(now if now is not None else time.time()), str(event),
                 None if task_number is None else int(task_number),
                 (requester or None), str(detail or "")[:1000]),
            )

    # -- turn users (tenant boundary phase 3) --------------------------------
    # One pool OS account per requester, pinned forever. Org-level ops data
    # (SCOPE_SAFE): a row says which uid runs whose turns, nothing about the
    # turns themselves.

    @staticmethod
    def _ensure_turn_users(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS turn_users ("
            "  requester TEXT PRIMARY KEY,"
            "  username TEXT NOT NULL UNIQUE,"
            "  assigned_at INTEGER NOT NULL)"
        )

    def turn_user_for(self, requester: str) -> Optional[str]:
        who = (requester or "").strip().lower()
        if not who:
            return None
        with self._conn() as c:
            self._ensure_turn_users(c)
            row = c.execute("SELECT username FROM turn_users WHERE requester = ?", (who,)).fetchone()
            return str(row[0]) if row else None

    def assign_turn_user(self, requester: str, username: str, *,
                         now: Optional[int] = None) -> bool:
        """Pin ``username`` to ``requester``. False when either side is
        already taken (UNIQUE on both columns) — the caller picks another."""
        who = (requester or "").strip().lower()
        if not who or not username:
            return False
        with self._conn() as c:
            self._ensure_turn_users(c)
            try:
                c.execute("INSERT INTO turn_users (requester, username, assigned_at) VALUES (?,?,?)",
                          (who, str(username), int(now if now is not None else time.time())))
            except sqlite3.IntegrityError:
                return False
            return True

    def list_turn_users(self) -> list[dict]:
        with self._conn() as c:
            self._ensure_turn_users(c)
            cur = c.execute("SELECT requester, username, assigned_at FROM turn_users ORDER BY username")
            return [dict(zip(("requester", "username", "assigned_at"), r)) for r in cur.fetchall()]

    def open_task_threads(self) -> list[dict]:
        """Number and thread of every task that is neither archived nor
        deleted, whoever owns it. For the server itself only."""
        with self._conn() as c:
            return [{"task_number": int(r[0]), "thread_ts": r[1]} for r in c.execute(
                "SELECT task_number, thread_ts FROM tasks WHERE status != 'deleted' "
                "AND COALESCE(archived_at, 0) = 0")]

    def threads_handed_on(self) -> list[dict]:
        """Every thread another one took over (Phoenix), with that one's
        number. For the server itself only."""
        with self._conn() as c:
            if not c.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                             "AND name = 'phoenix_lineage'").fetchone():
                return []
            return [{"task_number": int(r[0]), "thread_ts": r[1], "next": int(r[2])}
                    for r in c.execute(
                        "SELECT t.task_number, t.thread_ts, l.child_task FROM tasks t "
                        "JOIN phoenix_lineage l ON l.parent_task = t.task_number "
                        "WHERE t.status != 'deleted'")]

    def turn_users_of_task(self, task_number: int) -> list[str]:
        """Every pool account a turn of this thread ever ran as, whoever has
        that account or a part in the thread now."""
        with self._conn() as c:
            self._ensure_turn_audit(c)
            return [str(r[0]) for r in c.execute(
                "SELECT DISTINCT detail FROM turn_audit "
                "WHERE event = 'turn_user_assigned' AND task_number = ? ORDER BY detail",
                (int(task_number),))]

    # -- app-bound threads ("Ask Neo" inside an app) ------------
    # ONE thread per (viewer, app). Both entry points — the panel inside the
    # app page and the Ask Neo button on a Home card — resolve through here,
    # so they always land in the same conversation. SCOPE_SYSTEM_ONLY: the
    # route authorizes the viewer (can_view) and passes the session email;
    # the turn reads the binding by task number on the base store.

    @staticmethod
    def _ensure_app_threads(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS app_threads ("
            "  viewer TEXT NOT NULL,"
            "  slug TEXT NOT NULL,"
            "  task_number INTEGER NOT NULL,"
            "  created_at INTEGER NOT NULL,"
            "  PRIMARY KEY (viewer, slug))"
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_app_threads_task "
                  "ON app_threads(task_number)")

    def app_thread_for(self, viewer: str, slug: str) -> Optional[int]:
        who = (viewer or "").strip().lower()
        if not who or not slug:
            return None
        with self._conn() as c:
            self._ensure_app_threads(c)
            row = c.execute("SELECT task_number FROM app_threads WHERE viewer = ? AND slug = ?",
                            (who, str(slug))).fetchone()
            return int(row[0]) if row else None

    def bind_app_thread(self, viewer: str, slug: str, task_number: int, *,
                        now: Optional[int] = None) -> None:
        """Point (viewer, slug) at ``task_number``, replacing a stale binding
        (the old thread was deleted)."""
        who = (viewer or "").strip().lower()
        if not who or not slug:
            raise ValueError("viewer and slug are required")
        with self._conn() as c:
            self._ensure_app_threads(c)
            c.execute("INSERT OR REPLACE INTO app_threads (viewer, slug, task_number, created_at) "
                      "VALUES (?,?,?,?)",
                      (who, str(slug), int(task_number),
                       int(now if now is not None else time.time())))

    def app_binding_for_task(self, task_number: int) -> Optional[dict]:
        """The (viewer, slug) a task is bound to, or None for an ordinary task."""
        try:
            n = int(task_number)
        except (TypeError, ValueError):
            return None
        with self._conn() as c:
            self._ensure_app_threads(c)
            row = c.execute("SELECT viewer, slug FROM app_threads WHERE task_number = ? LIMIT 1",
                            (n,)).fetchone()
            return {"viewer": str(row[0]), "slug": str(row[1])} if row else None

    def list_turn_audit(self, *, limit: int = 100, event: Optional[str] = None,
                        since: Optional[int] = None) -> list[dict]:
        with self._conn() as c:
            self._ensure_turn_audit(c)
            where, params = [], []
            if event:
                where.append("event = ?")
                params.append(event)
            if since is not None:
                where.append("at >= ?")
                params.append(int(since))
            clause = (" WHERE " + " AND ".join(where)) if where else ""
            cur = c.execute("SELECT id, at, event, task_number, requester, detail FROM turn_audit"
                            + clause + " ORDER BY id DESC LIMIT ?", (*params, int(limit)))
            return self._dicts(cur)

    # Lazy CREATE TABLE IF NOT EXISTS — same discipline as thread_summaries.
    @staticmethod
    def _ensure_turn_tool_log(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS turn_tool_log ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  task_number INTEGER NOT NULL,"
            "  session_uuid TEXT,"
            "  turn_at INTEGER NOT NULL,"
            "  tool_name TEXT NOT NULL,"
            "  target TEXT,"
            "  input_hash TEXT,"
            "  created_at INTEGER NOT NULL)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_turn_tool_log_task "
            "ON turn_tool_log(task_number, turn_at)"
        )

    def log_turn_tools(
        self, task_number: int, session_uuid: Optional[str], turn_at: int,
        rows: list[dict],
    ) -> None:
        """Append one turn's tool calls. ``rows``: list of
        ``{tool_name, target, input_hash}``. No-op on empty."""
        if not rows:
            return
        now = int(time.time())
        with self._conn() as c:
            self._ensure_turn_tool_log(c)
            c.executemany(
                "INSERT INTO turn_tool_log (task_number, session_uuid, turn_at, "
                "tool_name, target, input_hash, created_at) VALUES (?,?,?,?,?,?,?)",
                [
                    (int(task_number), session_uuid, int(turn_at),
                     r.get("tool_name"), r.get("target"), r.get("input_hash"), now)
                    for r in rows
                ],
            )

    def list_turn_tools(self, task_number: int, limit: int = 2000) -> list[dict]:
        """All logged tool calls for a task, oldest first (insertion order)."""
        with self._conn() as c:
            self._ensure_turn_tool_log(c)
            rows = c.execute(
                "SELECT tool_name, target, input_hash, turn_at, session_uuid "
                "FROM turn_tool_log WHERE task_number = ? ORDER BY id ASC LIMIT ?",
                (int(task_number), int(limit)),
            ).fetchall()
        return [
            {"tool_name": r[0], "target": r[1], "input_hash": r[2],
             "turn_at": r[3], "session_uuid": r[4]}
            for r in rows
        ]

    # ---- Web calls (the voice TRANSPORT over a normal web task) ----------
    # "One thread, many transports" phase 1. A call is NOT its own kind of
    # conversation: it is a normal web task that a voice transport drives. So
    # nothing about the transcript lives here — the turns are ordinary
    # vulcan_thread_messages rows, which is the whole point (a call replays in
    # the thread UI because it IS a thread).
    #
    # What DOES live here is the per-call envelope the thread cannot express:
    # which task a live call is attached to, when it started/ended, and the
    # latency samples the staging soak is meant to measure. Deliberately
    # separate tables so dropping this feature never touches a transcript.
    # Lazy CREATE TABLE IF NOT EXISTS — same discipline as turn_tool_log.
    @staticmethod
    def _ensure_web_calls(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS web_calls ("
            "  call_id TEXT PRIMARY KEY,"
            "  task_number INTEGER NOT NULL,"
            "  owner_email TEXT,"
            "  transport TEXT NOT NULL DEFAULT 'web',"
            "  minted INTEGER NOT NULL DEFAULT 0,"
            "  started_at INTEGER NOT NULL,"
            "  ended_at INTEGER,"
            "  end_reason TEXT,"
            "  created_at INTEGER NOT NULL)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_web_calls_task "
            "ON web_calls(task_number, started_at)"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS web_call_turns ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  call_id TEXT NOT NULL,"
            "  task_number INTEGER NOT NULL,"
            "  message_id INTEGER,"
            "  chars INTEGER,"
            "  asr_ms INTEGER,"
            "  post_ms INTEGER,"
            "  reply_ms INTEGER,"
            "  created_at INTEGER NOT NULL)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_web_call_turns_call "
            "ON web_call_turns(call_id, id)"
        )

    def start_web_call(
        self, *, call_id: str, task_number: int, owner_email: Optional[str],
        transport: str = "web", minted: bool = False, now: int,
    ) -> dict:
        """Open a call envelope over an existing task. Idempotent on call_id:
        re-starting a known call returns the row unchanged, so a client that
        retries a dropped POST does not fork a second call over one task."""
        with self._conn() as c:
            self._ensure_web_calls(c)
            existing = c.execute(
                "SELECT call_id FROM web_calls WHERE call_id = ?", (call_id,),
            ).fetchone()
            if not existing:
                c.execute(
                    "INSERT INTO web_calls (call_id, task_number, owner_email, "
                    "transport, minted, started_at, created_at) VALUES (?,?,?,?,?,?,?)",
                    (call_id, int(task_number), owner_email, transport,
                     1 if minted else 0, int(now), int(now)),
                )
        return self.get_web_call(call_id) or {}

    def get_web_call(self, call_id: str) -> Optional[dict]:
        with self._conn() as c:
            self._ensure_web_calls(c)
            r = c.execute(
                "SELECT call_id, task_number, owner_email, transport, minted, "
                "started_at, ended_at, end_reason FROM web_calls WHERE call_id = ?",
                (call_id,),
            ).fetchone()
        if not r:
            return None
        return {
            "call_id": r[0], "task_number": r[1], "owner_email": r[2],
            "transport": r[3], "minted": bool(r[4]), "started_at": r[5],
            "ended_at": r[6], "end_reason": r[7],
        }

    def end_web_call(
        self, call_id: str, *, reason: Optional[str], now: int,
    ) -> Optional[dict]:
        """Close the envelope. Also idempotent: the FIRST end wins, so the
        duration cannot be stretched by a late duplicate (the browser sends an
        end on both hangup and unload, and both legitimately fire)."""
        with self._conn() as c:
            self._ensure_web_calls(c)
            c.execute(
                "UPDATE web_calls SET ended_at = ?, end_reason = ? "
                "WHERE call_id = ? AND ended_at IS NULL",
                (int(now), (reason or "hangup")[:60], call_id),
            )
        return self.get_web_call(call_id)

    def log_web_call_turn(
        self, *, call_id: str, task_number: int, message_id: Optional[int],
        chars: Optional[int] = None, asr_ms: Optional[int] = None,
        post_ms: Optional[int] = None, now: int,
    ) -> int:
        """Record one spoken turn's latency sample. ``reply_ms`` is stamped
        later by :meth:`stamp_web_call_reply` — at post time the reply does
        not exist yet (the brain runs off-request)."""
        with self._conn() as c:
            self._ensure_web_calls(c)
            cur = c.execute(
                "INSERT INTO web_call_turns (call_id, task_number, message_id, "
                "chars, asr_ms, post_ms, created_at) VALUES (?,?,?,?,?,?,?)",
                (call_id, int(task_number), message_id, chars, asr_ms,
                 post_ms, int(now)),
            )
            return int(cur.lastrowid)

    def stamp_web_call_reply(
        self, call_id: str, turn_row_id: int, reply_ms: int,
    ) -> None:
        """Fill in how long the reply took, once it has landed.

        Keyed on the CALL as well as the row so a turn can only ever be
        stamped by the call it belongs to — every method here takes a call_id,
        which is what lets the owner-scoped view gate all of them the same way.
        Only ever set once (``reply_ms IS NULL``) so a re-render cannot
        overwrite the real first-reply latency with a later, larger one.
        """
        with self._conn() as c:
            self._ensure_web_calls(c)
            c.execute(
                "UPDATE web_call_turns SET reply_ms = ? "
                "WHERE id = ? AND call_id = ? AND reply_ms IS NULL",
                (int(reply_ms), int(turn_row_id), call_id),
            )

    def web_call_turn_rows(self, call_id: str) -> list[dict]:
        """Raw per-turn samples for one call, oldest first. Used by the
        end-of-call backfill and by anything inspecting a soak run."""
        with self._conn() as c:
            self._ensure_web_calls(c)
            rows = c.execute(
                "SELECT id, message_id, chars, asr_ms, post_ms, reply_ms, created_at "
                "FROM web_call_turns WHERE call_id = ? ORDER BY id ASC",
                (call_id,),
            ).fetchall()
        return [
            {"id": r[0], "message_id": r[1], "chars": r[2], "asr_ms": r[3],
             "post_ms": r[4], "reply_ms": r[5], "created_at": r[6]}
            for r in rows
        ]

    def web_call_stats(self, call_id: str) -> dict:
        """Turn count and latency percentiles for one call — what the soak
        reads. Medians, not means: one 40s tool turn should not characterize
        a call of otherwise-2s turns."""
        with self._conn() as c:
            self._ensure_web_calls(c)
            rows = c.execute(
                "SELECT asr_ms, post_ms, reply_ms FROM web_call_turns "
                "WHERE call_id = ? ORDER BY id ASC", (call_id,),
            ).fetchall()

        def _median(vals: list[int]) -> Optional[int]:
            vals = sorted(v for v in vals if v is not None)
            if not vals:
                return None
            mid = len(vals) // 2
            if len(vals) % 2:
                return int(vals[mid])
            return int((vals[mid - 1] + vals[mid]) / 2)

        return {
            "turns": len(rows),
            "asr_ms_median": _median([r[0] for r in rows]),
            "post_ms_median": _median([r[1] for r in rows]),
            "reply_ms_median": _median([r[2] for r in rows]),
            "reply_ms_max": max([r[2] for r in rows if r[2] is not None], default=None),
        }

    def list_web_calls(self, task_number: int) -> list[dict]:
        """Every call ever held over one task, oldest first."""
        with self._conn() as c:
            self._ensure_web_calls(c)
            rows = c.execute(
                "SELECT call_id FROM web_calls WHERE task_number = ? "
                "ORDER BY started_at ASC, rowid ASC", (int(task_number),),
            ).fetchall()
        return [self.get_web_call(r[0]) or {} for r in rows]

    def active_web_call_for_task(self, task_number: int) -> Optional[dict]:
        """The task's still-open call, if one is live. Used to refuse a second
        concurrent call over the same thread (two transports talking into one
        thread at once is the interleaved-transcript bug, not a feature)."""
        with self._conn() as c:
            self._ensure_web_calls(c)
            r = c.execute(
                "SELECT call_id FROM web_calls WHERE task_number = ? "
                "AND ended_at IS NULL ORDER BY started_at DESC LIMIT 1",
                (int(task_number),),
            ).fetchone()
        return self.get_web_call(r[0]) if r else None

    # ---- Triage inbox (persisted, prioritized triage items) --------------
    # Backs the Neo web home "Triage" section. The hourly triage run
    # (neo/domain/triage.py) emits a machine block of structured items which are
    # written here; the web API reads/dismisses/keeps them. Items auto-expire
    # 30 days after creation unless the user marks them `keep`. Lazy
    # CREATE TABLE IF NOT EXISTS (same discipline as thread_summaries) so a
    # pre-existing state.db just gains the table on first accessor call — no
    # migration, no ALTER/DROP, no touch of any other table.
    @staticmethod
    def _ensure_triage_items(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS triage_items ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  owner_email TEXT,"
            "  priority TEXT,"       # high | medium | low
            "  title TEXT,"
            "  summary TEXT,"
            "  source_kind TEXT,"    # email | task | calendar | readai | drive | other
            "  source_ref TEXT,"     # url or id or /tasks/N
            "  conversation_key TEXT,"  # thread identity (email conversationId)
            "  created_at INTEGER,"
            "  expires_at INTEGER,"
            "  keep INTEGER NOT NULL DEFAULT 0,"
            "  dismissed INTEGER NOT NULL DEFAULT 0"
            ")"
        )
        # Per-message source_refs made every reply in one email
        # thread a NEW item (one report fanned out to 3+ tasks). Items now
        # carry the thread's conversationId and dedupe on it.
        try:
            c.execute("ALTER TABLE triage_items ADD COLUMN conversation_key TEXT")
        except Exception:  # noqa: BLE001 — column already exists
            pass
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_triage_items_owner_open "
            "ON triage_items(owner_email, dismissed)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_triage_items_conversation "
            "ON triage_items(conversation_key)"
        )

    # Owner-scope read predicate, mirroring ScopedStore's convention: a row is
    # visible to `owner_email` if it's that owner's, plus — for the PRIMARY
    # user only — legacy NULL-owner rows.
    #
    # A NULL-owner row is NOT "everyone's". Triage items are per-mailbox by
    # construction (neo/domain/triage.py scans each member's own inbox) and each
    # carries an email subject + summary, so a NULL owner means a legacy
    # pre-ownership row, which belongs to the primary user — exactly the rule
    # ScopedStore already applies to tasks. Scoping it that way keeps an
    # invited member from inheriting the single-tenant backlog (hardening:
    # state.db had 0 NULL-owner rows at audit time, so nothing leaks today).
    # Emitted as a SQL fragment + params tuple.
    @staticmethod
    def _triage_owner_pred(owner_email: str | None) -> tuple[str, tuple]:
        e = (owner_email or "").strip().lower() or None
        if e is None:
            return ("1=1", ())
        primary = _primary_email()
        if primary and e == primary:
            return ("(owner_email = ? OR owner_email IS NULL)", (e,))
        return ("owner_email = ?", (e,))

    _VALID_TRIAGE_PRIORITIES = ("high", "medium", "low")

    def add_triage_item(
        self,
        *,
        owner_email: str | None,
        priority: str,
        title: str,
        summary: str,
        source_kind: str,
        source_ref: str,
        now: int,
        conversation_key: str | None = None,
    ) -> int:
        """Insert (or update-in-place) a triage item. IDEMPOTENT two ways:
        an open item with the same ``conversation_key`` (thread identity —
        every reply in an email thread shares it) OR the same (owner_email,
        source_ref) is refreshed instead of duplicated. Conversation wins:
        per-message refs differ across replies, which is exactly the fan-out
        this prevents (one report → 3 items). Sets expires_at =
        now + 30 days. Returns the row id."""
        pri = (priority or "").strip().lower()
        if pri not in self._VALID_TRIAGE_PRIORITIES:
            pri = "low"
        owner = (owner_email or "").strip().lower() or None
        expires_at = int(now) + 30 * 86400
        ref = (source_ref or "").strip()
        conv = (conversation_key or "").strip() or None
        with self._conn() as c:
            self._ensure_triage_items(c)
            owner_pred = "owner_email IS NULL" if owner is None else "owner_email = ?"
            owner_args: tuple = () if owner is None else (owner,)
            existing = None
            # 1. Thread identity first — same conversation, one item.
            if conv:
                existing = c.execute(
                    f"SELECT id FROM triage_items WHERE dismissed = 0 "
                    f"AND {owner_pred} AND conversation_key = ? "
                    f"ORDER BY id DESC LIMIT 1",
                    (*owner_args, conv),
                ).fetchone()
            # 2. Exact source_ref (non-email kinds / no conversation known).
            if existing is None and ref:
                existing = c.execute(
                    f"SELECT id FROM triage_items WHERE dismissed = 0 "
                    f"AND {owner_pred} AND source_ref = ? "
                    f"ORDER BY id DESC LIMIT 1",
                    (*owner_args, ref),
                ).fetchone()
            if existing:
                c.execute(
                    "UPDATE triage_items SET priority = ?, title = ?, "
                    "summary = ?, source_kind = ?, source_ref = ?, "
                    "conversation_key = COALESCE(?, conversation_key), "
                    "expires_at = CASE WHEN keep = 1 THEN NULL ELSE ? END "
                    "WHERE id = ?",
                    (pri, title, summary, source_kind, ref, conv,
                     expires_at, existing[0]),
                )
                return int(existing[0])
            cur = c.execute(
                "INSERT INTO triage_items "
                "(owner_email, priority, title, summary, source_kind, "
                " source_ref, conversation_key, created_at, expires_at, "
                " keep, dismissed) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0)",
                (owner, pri, title, summary, source_kind, ref, conv,
                 int(now), expires_at),
            )
            return int(cur.lastrowid)

    def list_triage_items(
        self, owner_email: str | None, *, include_dismissed: bool = False,
    ) -> list[dict]:
        """Open triage items for this owner, newest first. Open = not
        dismissed and (kept OR not past expiry). include_dismissed=True drops
        both filters (for debugging/audits)."""
        pred, params = self._triage_owner_pred(owner_email)
        now = int(time.time())
        where = [pred]
        vals: list = list(params)
        if not include_dismissed:
            where.append("dismissed = 0")
            # kept rows never expire; otherwise hide past-expiry rows.
            where.append(
                "(keep = 1 OR expires_at IS NULL OR expires_at >= ?)"
            )
            vals.append(now)
        with self._conn() as c:
            self._ensure_triage_items(c)
            rows = c.execute(
                "SELECT id, owner_email, priority, title, summary, "
                "source_kind, source_ref, created_at, expires_at, keep, "
                "dismissed FROM triage_items "
                f"WHERE {' AND '.join(where)} ORDER BY id DESC",
                vals,
            ).fetchall()
        return [
            {
                "id": r[0], "owner_email": r[1], "priority": r[2],
                "title": r[3], "summary": r[4], "source_kind": r[5],
                "source_ref": r[6], "created_at": r[7], "expires_at": r[8],
                "keep": r[9], "dismissed": r[10],
            }
            for r in rows
        ]

    def triage_priority_counts(self, owner_email: str | None) -> dict:
        """{"high":N,"medium":N,"low":N} over this owner's OPEN items."""
        counts = {"high": 0, "medium": 0, "low": 0}
        for item in self.list_triage_items(owner_email):
            pri = item.get("priority")
            if pri in counts:
                counts[pri] += 1
        return counts

    def scope_violations(
        self, *, since: int | None = None, limit: int = 200,
    ) -> list[dict]:
        """Recorded tenant-scope violations, most-recently-seen first.

        The read side of ScopedStore._record_violation. Tenant-NEUTRAL by
        construction: this is service telemetry about the scoping machinery
        itself, not any owner's data, which is why it is audited into
        SCOPE_SAFE rather than given an owner-scoped variant. ``since`` is a
        unix-seconds floor on last_seen.
        """
        where, params = ["1=1"], []
        if since is not None:
            where.append("last_seen >= ?"); params.append(int(since))
        with self._conn() as c:
            try:
                rows = c.execute(
                    "SELECT method, kind, mode, where_from, owner_email, hits,"
                    "       first_seen, last_seen "
                    f"FROM scope_violations WHERE {' AND '.join(where)} "
                    "ORDER BY last_seen DESC LIMIT ?",
                    (*params, int(limit)),
                ).fetchall()
            except sqlite3.Error:
                return []  # table not yet created on an old db file
        return [
            {"method": r[0], "kind": r[1], "mode": r[2], "where_from": r[3],
             "owner_email": r[4], "hits": r[5], "first_seen": r[6],
             "last_seen": r[7]}
            for r in rows
        ]

    def count_scope_violations(self, *, since: int | None = None) -> int:
        """How many DISTINCT (method, kind, mode, site) violations since
        ``since``. The number /healthz carries: 0 is the only healthy value
        once ECHO_SCOPE_ENFORCE is "raise"."""
        with self._conn() as c:
            try:
                if since is None:
                    row = c.execute(
                        "SELECT COUNT(*) FROM scope_violations").fetchone()
                else:
                    row = c.execute(
                        "SELECT COUNT(*) FROM scope_violations "
                        "WHERE last_seen >= ?", (int(since),)).fetchone()
            except sqlite3.Error:
                return 0
        return int(row[0] if row else 0)

    # ---- email reply watches -------------------------------------------
    # A task that sent an email watches its Outlook conversation for replies.
    # The web app background loop polls each active watch against the owner's
    # mailbox; a new inbound message triggers a Neo follow-up turn on the
    # task. last_seen_at is the receivedDateTime (epoch) of the newest message
    # already handled — only strictly-newer inbound messages fire.
    @staticmethod
    def _ensure_email_reply_watches(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS email_reply_watches ("
            "  conversation_id TEXT PRIMARY KEY,"
            "  task_number INTEGER NOT NULL,"
            "  owner_email TEXT,"
            "  subject TEXT,"
            "  created_at INTEGER NOT NULL,"
            "  last_seen_at INTEGER NOT NULL,"
            "  active INTEGER NOT NULL DEFAULT 1"
            ")"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_email_watch_active "
            "ON email_reply_watches(active, created_at)"
        )

    def add_email_reply_watch(
        self, *, conversation_id: str, task_number: int,
        owner_email: str | None, subject: str, now: int,
    ) -> None:
        """Start (or refresh) watching a conversation for replies. Keyed on
        conversation_id so re-sending in the same thread updates the existing
        watch. last_seen_at seeds to now — only replies that arrive AFTER the
        send fire a follow-up."""
        cid = (conversation_id or "").strip()
        if not cid:
            return
        with self._conn() as c:
            self._ensure_email_reply_watches(c)
            c.execute(
                "INSERT INTO email_reply_watches "
                "(conversation_id, task_number, owner_email, subject, "
                " created_at, last_seen_at, active) "
                "VALUES (?, ?, ?, ?, ?, ?, 1) "
                "ON CONFLICT(conversation_id) DO UPDATE SET "
                "  task_number=excluded.task_number, "
                "  owner_email=excluded.owner_email, "
                "  subject=excluded.subject, "
                "  last_seen_at=excluded.last_seen_at, active=1",
                (cid, int(task_number), (owner_email or "").strip().lower() or None,
                 (subject or "")[:300], int(now), int(now)),
            )

    def list_active_email_reply_watches(
        self, *, now: int, max_age_secs: int = 14 * 86400, limit: int = 50,
    ) -> list[dict]:
        """Active watches not older than max_age_secs (oldest-checked first).
        Expired ones are deactivated in-place so the list stays small."""
        with self._conn() as c:
            self._ensure_email_reply_watches(c)
            cutoff = int(now) - int(max_age_secs)
            c.execute(
                "UPDATE email_reply_watches SET active = 0 "
                "WHERE active = 1 AND created_at < ?",
                (cutoff,),
            )
            rows = c.execute(
                "SELECT conversation_id, task_number, owner_email, subject, "
                "  created_at, last_seen_at FROM email_reply_watches "
                "WHERE active = 1 ORDER BY last_seen_at ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            {
                "conversation_id": r[0], "task_number": r[1],
                "owner_email": r[2], "subject": r[3],
                "created_at": r[4], "last_seen_at": r[5],
            }
            for r in rows
        ]

    def email_reply_watch_for_task(self, task_number: int) -> dict | None:
        """The watch row a task's email send registered, active or not.

        Watches deactivate after two weeks, but the conversation they record
        is the only durable handle on a card's sent message once Graph has
        consumed the draft id — so this ignores ``active`` on purpose.
        """
        with self._conn() as c:
            self._ensure_email_reply_watches(c)
            r = c.execute(
                "SELECT conversation_id, task_number, owner_email, subject, "
                "  created_at, last_seen_at, active FROM email_reply_watches "
                "WHERE task_number = ? ORDER BY created_at DESC LIMIT 1",
                (int(task_number),),
            ).fetchone()
        if not r:
            return None
        return {
            "conversation_id": r[0], "task_number": r[1], "owner_email": r[2],
            "subject": r[3], "created_at": r[4], "last_seen_at": r[5],
            "active": bool(r[6]),
        }

    def touch_email_reply_watch(self, conversation_id: str, *, last_seen_at: int) -> None:
        """Advance a watch's last_seen_at after handling a reply."""
        with self._conn() as c:
            self._ensure_email_reply_watches(c)
            c.execute(
                "UPDATE email_reply_watches SET last_seen_at = ? "
                "WHERE conversation_id = ?",
                (int(last_seen_at), (conversation_id or "").strip()),
            )

    def deactivate_email_reply_watch(self, conversation_id: str) -> None:
        with self._conn() as c:
            self._ensure_email_reply_watches(c)
            c.execute(
                "UPDATE email_reply_watches SET active = 0 WHERE conversation_id = ?",
                ((conversation_id or "").strip(),),
            )

    # ---- Teams per-channel approval settings ---------------------------
    _TEAMS_CH_COLS = (
        "conversation_id", "name", "require_approval", "deliver_link",
        "deliver_card", "updated_at",
    )

    def _teams_ch_row(self, r) -> dict:
        d = dict(zip(self._TEAMS_CH_COLS, r))
        for k in ("require_approval", "deliver_link", "deliver_card"):
            d[k] = bool(d[k])
        return d

    def get_teams_channel_approval(self, conversation_id: str) -> dict:
        """Approval settings for a channel, falling back to the '*' default row.
        Always returns a dict (require_approval/deliver_link/deliver_card)."""
        cid = (conversation_id or "").strip()
        with self._conn() as c:
            row = c.execute(
                f"SELECT {', '.join(self._TEAMS_CH_COLS)} FROM teams_channel_approvals "
                "WHERE conversation_id = ?", (cid,),
            ).fetchone()
            if row is None:
                row = c.execute(
                    f"SELECT {', '.join(self._TEAMS_CH_COLS)} FROM "
                    "teams_channel_approvals WHERE conversation_id = '*'",
                ).fetchone()
        # Hard default if even '*' is somehow missing.
        if row is None:
            return {"conversation_id": cid or "*", "name": None,
                    "require_approval": True, "deliver_link": True,
                    "deliver_card": False, "updated_at": None}
        return self._teams_ch_row(row)

    def list_teams_channels(self) -> list[dict]:
        """All known channels (default '*' first, then by name)."""
        with self._conn() as c:
            rows = c.execute(
                f"SELECT {', '.join(self._TEAMS_CH_COLS)} FROM teams_channel_approvals "
                "ORDER BY (conversation_id = '*') DESC, name ASC"
            ).fetchall()
        return [self._teams_ch_row(r) for r in rows]

    def remember_teams_channel(self, conversation_id: str, name: str | None,
                               now: int | None = None) -> None:
        """Seed a channel row the first time Neo sees it (inherits defaults) so
        it appears in settings. Never clobbers existing settings; refreshes name."""
        cid = (conversation_id or "").strip()
        if not cid or cid == "*":
            return
        import time as _t
        ts = int(now) if now is not None else int(_t.time())
        d = self.get_teams_channel_approval("*")  # inherit current default
        with self._conn() as c:
            c.execute(
                "INSERT INTO teams_channel_approvals (conversation_id, name, "
                " require_approval, deliver_link, deliver_card, updated_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(conversation_id) DO UPDATE SET "
                "  name = COALESCE(excluded.name, teams_channel_approvals.name)",
                (cid, (name or None), int(d["require_approval"]),
                 int(d["deliver_link"]), int(d["deliver_card"]), ts),
            )

    def set_teams_channel_approval(self, conversation_id: str, *,
                                   require_approval=None, deliver_link=None,
                                   deliver_card=None, name=None,
                                   now: int | None = None) -> dict:
        """Update a channel's approval settings (or the '*' default). Creates the
        row if missing. Only provided fields change."""
        cid = (conversation_id or "").strip() or "*"
        import time as _t
        ts = int(now) if now is not None else int(_t.time())
        cur = self.get_teams_channel_approval(cid)
        ra = cur["require_approval"] if require_approval is None else bool(require_approval)
        dl = cur["deliver_link"] if deliver_link is None else bool(deliver_link)
        dc = cur["deliver_card"] if deliver_card is None else bool(deliver_card)
        nm = cur.get("name") if name is None else name
        with self._conn() as c:
            c.execute(
                "INSERT INTO teams_channel_approvals (conversation_id, name, "
                " require_approval, deliver_link, deliver_card, updated_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(conversation_id) DO UPDATE SET "
                "  name = COALESCE(excluded.name, teams_channel_approvals.name), "
                "  require_approval = excluded.require_approval, "
                "  deliver_link = excluded.deliver_link, "
                "  deliver_card = excluded.deliver_card, "
                "  updated_at = excluded.updated_at",
                (cid, nm, int(ra), int(dl), int(dc), ts),
            )
        return self.get_teams_channel_approval(cid)

    def get_triage_item(self, item_id: int) -> dict | None:
        """One triage item by id (for opening it into a task)."""
        with self._conn() as c:
            self._ensure_triage_items(c)
            r = c.execute(
                "SELECT id, owner_email, priority, title, summary, source_kind, "
                "source_ref, created_at, expires_at, keep, dismissed "
                "FROM triage_items WHERE id = ?",
                (int(item_id),),
            ).fetchone()
        if not r:
            return None
        return {
            "id": r[0], "owner_email": r[1], "priority": r[2], "title": r[3],
            "summary": r[4], "source_kind": r[5], "source_ref": r[6],
            "created_at": r[7], "expires_at": r[8], "keep": r[9], "dismissed": r[10],
        }

    def dismiss_triage_item(self, item_id: int) -> None:
        with self._conn() as c:
            self._ensure_triage_items(c)
            c.execute(
                "UPDATE triage_items SET dismissed = 1 WHERE id = ?",
                (int(item_id),),
            )

    def dismiss_all_triage_items(
        self, owner_email: str | None, priorities: list[str] | None = None,
    ) -> int:
        """Dismiss every OPEN triage item for this owner in one stroke —
        optionally only the given priorities (the Home 'clear all' respects
        whatever priority chips are selected). Mirrors list_triage_items'
        visibility predicate so it clears exactly what the user sees.
        Returns the number of items dismissed."""
        pred, params = self._triage_owner_pred(owner_email)
        now = int(time.time())
        where = [pred, "dismissed = 0",
                 "(keep = 1 OR expires_at IS NULL OR expires_at >= ?)"]
        vals: list = list(params) + [now]
        clean = [p for p in (priorities or [])
                 if p in ("high", "medium", "low")]
        if clean:
            qs = ",".join("?" for _ in clean)
            where.append(f"priority IN ({qs})")
            vals.extend(clean)
        with self._conn() as c:
            self._ensure_triage_items(c)
            cur = c.execute(
                f"UPDATE triage_items SET dismissed = 1 WHERE {' AND '.join(where)}",
                vals,
            )
            return int(cur.rowcount or 0)

    def keep_triage_item(self, item_id: int, now: int) -> None:
        """Mark an item kept — it no longer auto-expires (expires_at NULL).
        `now` is accepted for signature parity / future auditing."""
        with self._conn() as c:
            self._ensure_triage_items(c)
            c.execute(
                "UPDATE triage_items SET keep = 1, expires_at = NULL "
                "WHERE id = ?",
                (int(item_id),),
            )

    def sweep_expired_triage_items(self, now: int) -> int:
        """Hard-delete dismissed rows and un-kept rows past their expiry.
        Returns the number of rows deleted. Cheap self-heal — called by both
        the hourly triage run and (defensively) the /api/triage read."""
        where = ("dismissed = 1 "
                 "OR (keep = 0 AND expires_at IS NOT NULL AND expires_at < ?)")
        with self._conn() as c:
            self._ensure_triage_items(c)
            # LOOK before taking the write lock. A DELETE must
            # acquire state.db's single writer lock even when it matches no
            # rows, so this "cheap" self-heal on every Home read queued behind
            # whichever process was writing, for up to the 15s busy_timeout.
            # A read never waits on a writer in WAL mode; the DELETE now runs
            # only when there is something to delete.
            if c.execute(f"SELECT 1 FROM triage_items WHERE {where} LIMIT 1",
                         (int(now),)).fetchone() is None:
                return 0
            cur = c.execute(f"DELETE FROM triage_items WHERE {where}",
                            (int(now),))
            return cur.rowcount

    def get_claude_json_mtime(self, thread_ts: str) -> float:
        """Return stored mtime for the session's claude.json snapshot.

        0.0 if the row is unknown or pre-migration (treat as stale)."""
        with self._conn() as c:
            row = c.execute(
                "SELECT claude_json_mtime FROM threads WHERE thread_ts = ?",
                (thread_ts,),
            ).fetchone()
        return float(row[0]) if row and row[0] is not None else 0.0

    def set_claude_json_mtime(self, thread_ts: str, mtime: float) -> None:
        """Stamp the session with the current claude.json mtime.

        Called after each successful run so the next resume comparison
        is against the latest known-good state."""
        with self._conn() as c:
            c.execute(
                "UPDATE threads SET claude_json_mtime = ? WHERE thread_ts = ?",
                (float(mtime), thread_ts),
            )

    # ---- Task registry ---------------------------------------------------

    def get_or_create_task(
        self,
        *,
        thread_ts: str,
        session_uuid: str,
        conversation_id: str | None,
        local_task_id: str | None,
        user_message: str,
        now: int,
        task_kind: str = "unknown",
        owner_email: str | None = None,
    ) -> tuple[int, bool]:
        """Return (task_number, was_created).

        Lookup priority:
        1. (conversation_id, local_task_id) — same call's "task 1" reuses #N
        2. otherwise mint a new task_number

        For polling re-fires (same conversation+local_task) we resume
        the same task_number. For brand-new tasks we mint.

        `task_kind` defaults to 'unknown' so older call sites keep working
        while the audit lands; writers should pass an explicit kind so
        recall / reaper / retention can route correctly.

        `owner_email` (multi-tenant) is stamped on INSERT only
        (a poll-resume never rewrites it). When a caller omits it, we default
        to the PRIMARY user — every current server-side creator (Slack surface,
        triage, voice) acts as the super admin, so their rows are owned by the super admin rather
        than left NULL. This closes the multi-user leak: the scoped read
        predicate is `owner = ? OR owner IS NULL`, so NULL rows would be
        visible to every signed-in user. No NULL rows = no leak. Future
        per-user web creation passes the session user's email explicitly.
        """
        owner = (
            (owner_email or "").strip().lower()
            or _primary_email(self.db_path)
        )
        with self._conn() as c:
            if conversation_id and local_task_id:
                row = c.execute(
                    """
                    SELECT task_number, task_kind FROM tasks
                    WHERE conversation_id = ? AND local_task_id = ?
                    ORDER BY task_number DESC LIMIT 1
                    """,
                    (conversation_id, local_task_id),
                ).fetchone()
                if row:
                    # Upgrade a stale 'unknown' kind on resume if the
                    # current caller provided a real one; otherwise keep
                    # the existing kind so downgrades are impossible.
                    if row[1] == "unknown" and task_kind != "unknown":
                        c.execute(
                            "UPDATE tasks SET last_active_at = ?, "
                            "task_kind = ? WHERE task_number = ?",
                            (now, task_kind, row[0]),
                        )
                    else:
                        c.execute(
                            "UPDATE tasks SET last_active_at = ? "
                            "WHERE task_number = ?",
                            (now, row[0]),
                        )
                    return row[0], False

            cur = c.execute(
                """
                INSERT INTO tasks
                  (thread_ts, session_uuid, conversation_id, local_task_id,
                   user_message, status, started_at, last_active_at, task_kind,
                   owner_email)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                """,
                (thread_ts, session_uuid, conversation_id, local_task_id,
                 user_message[:500], now, now, task_kind, owner),
            )
            return int(cur.lastrowid), True

    # ------------------------------------------------------------------
    # Meeting-prep automation (a task per calendar meeting)
    # ------------------------------------------------------------------
    def create_meeting_task(
        self, *, event_id: str, subject: str, start_ms: int, end_ms: int,
        join_url: str | None, owner_email: str | None, now: int, due_at: int,
    ) -> tuple[int, bool]:
        """Idempotently create the task for one calendar meeting instance.

        Keyed on ``event_id`` (a stable iCalUId/id) via the same
        thread_ts=conversation_id=local_task_id trick get_or_create_task dedups
        on, so a repeated triage scan of the same 7-day window returns the
        existing task (``was_created=False``) instead of duplicating. Stamps the
        meeting_* columns on first insert only.
        """
        key = f"meeting-{event_id}"
        tn, created = self.get_or_create_task(
            thread_ts=key, session_uuid=key,
            conversation_id=key, local_task_id=key,
            user_message=(subject or "Meeting")[:500], now=now,
            task_kind="dm_claude", owner_email=owner_email,
        )
        if created:
            with self._conn() as c:
                c.execute(
                    "UPDATE tasks SET meeting_event_id=?, meeting_start_ms=?, "
                    "meeting_end_ms=?, meeting_join_url=?, meeting_stage='prep', "
                    "meeting_due_at=? WHERE task_number=?",
                    (event_id, start_ms, end_ms, join_url, due_at, tn),
                )
        return tn, created

    def find_meeting_task(self, event_id: str) -> int | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT task_number FROM tasks WHERE meeting_event_id=? "
                "ORDER BY task_number DESC LIMIT 1",
                (event_id,),
            ).fetchone()
        return row[0] if row else None

    def update_meeting_times(
        self, task_number: int, *, start_ms: int, end_ms: int, due_at: int,
    ) -> None:
        """A calendar event moved — update its window and recompute the
        post-meeting due time, but leave meeting_due_at alone once the POST step
        has already run/completed (stage post|done)."""
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET meeting_start_ms=?, meeting_end_ms=?, "
                "meeting_due_at=CASE WHEN meeting_stage IN ('post','done') "
                "THEN meeting_due_at ELSE ? END WHERE task_number=?",
                (start_ms, end_ms, due_at, task_number),
            )

    def cancel_meeting_task(self, task_number: int) -> None:
        """Event cancelled: stop the lifecycle (keep any prep already done)."""
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET meeting_stage='done', meeting_due_at=NULL, "
                "status='done', completed_at=? WHERE task_number=?",
                (int(time.time()), task_number),
            )

    def set_meeting_stage(
        self, task_number: int, stage: str, *,
        readai_id: str | None = None, clear_due: bool = False,
    ) -> None:
        with self._conn() as c:
            if clear_due:
                c.execute(
                    "UPDATE tasks SET meeting_stage=?, meeting_due_at=NULL "
                    "WHERE task_number=?",
                    (stage, task_number),
                )
            else:
                c.execute(
                    "UPDATE tasks SET meeting_stage=? WHERE task_number=?",
                    (stage, task_number),
                )
            if readai_id:
                c.execute(
                    "UPDATE tasks SET meeting_readai_id=? WHERE task_number=?",
                    (readai_id, task_number),
                )

    def list_due_meeting_tasks(self, now_secs: int) -> list[int]:
        """Meeting tasks whose POST-meeting step is now due (end+delay passed)
        and hasn't already run."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT task_number FROM tasks WHERE meeting_due_at IS NOT NULL "
                "AND meeting_due_at <= ? AND status != 'deleted' "
                "AND (meeting_stage IS NULL OR meeting_stage NOT IN ('post','done')) "
                "ORDER BY meeting_due_at ASC",
                (now_secs,),
            ).fetchall()
        return [r[0] for r in rows]

    def list_meeting_tasks_for_prep(self, now_ms: int, lookahead_ms: int) -> list[int]:
        """Meeting tasks still at the 'prep' stage that start within the
        lookahead window — the ones due for the PREP + VERIFY-Read.AI run."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT task_number FROM tasks WHERE meeting_stage='prep' "
                "AND meeting_start_ms IS NOT NULL AND meeting_start_ms >= ? "
                "AND meeting_start_ms <= ? AND status != 'deleted' "
                "ORDER BY meeting_start_ms ASC",
                (now_ms, now_ms + lookahead_ms),
            ).fetchall()
        return [r[0] for r in rows]

    def bump_redispatch(self, task_number: int) -> int:
        """Increment + return the task's reaper re-dispatch count."""
        with self._conn() as c:
            c.execute("UPDATE tasks SET redispatch_count = redispatch_count + 1 "
                      "WHERE task_number = ?", (int(task_number),))
            row = c.execute("SELECT redispatch_count FROM tasks WHERE task_number = ?",
                            (int(task_number),)).fetchone()
            return int(row[0]) if row else 0

    def reset_redispatch(self, task_number: int) -> None:
        with self._conn() as c:
            c.execute("UPDATE tasks SET redispatch_count = 0 WHERE task_number = ?",
                      (int(task_number),))

    def set_task_model(self, task_number: int, model: str | None) -> None:
        """Pin (or clear, model=None) the per-task model override."""
        m = (model or "").strip() or None
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET model = ? WHERE task_number = ?",
                (m, int(task_number)),
            )

    def set_task_runtime(self, task_number: int, runtime: str | None) -> None:
        """Pin (or clear, runtime=None) the per-thread runtime override.
        NULL/"" = Neo's loop (the default everywhere); "claude_code" is the
        testing-only escape hatch onto the old harness."""
        r = (runtime or "").strip().lower() or None
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET runtime = ? WHERE task_number = ?",
                (r, int(task_number)),
            )

    def set_task_app_slug(self, task_number: int, app_slug: str | None) -> None:
        """Link (or clear, app_slug=None) the org app this task belongs to."""
        a = (app_slug or "").strip() or None
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET app_slug = ? WHERE task_number = ?",
                (a, int(task_number)),
            )

    def set_task_starred(self, task_number: int, starred: bool) -> None:
        """Star or unstar a task. Starred tasks are pinned to the top of the
        task list, but never affect search ranking (task_search.py never
        reads this column)."""
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET starred = ? WHERE task_number = ?",
                (1 if starred else 0, int(task_number)),
            )

    _TASK_COLS = """task_number, thread_ts, session_uuid, conversation_id,
                       local_task_id, user_message, summary, status,
                       started_at, last_active_at, completed_at,
                       slack_task_thread_ts, task_kind, owner_email,
                       tools_used, summary_locked,
                       ai_title, title_locked, ai_title_upto,
                       result_jsonl_path,
                       meeting_event_id, meeting_start_ms, meeting_end_ms,
                       meeting_join_url, meeting_stage, meeting_due_at,
                       meeting_readai_id, model,
                       self_driving, self_driving_mins, self_driving_checked_at,
                       self_driving_max_streak, self_driving_on_seat,
                       self_driving_resume, self_driving_suspended,
                       self_driving_persona, self_driving_prompt,
                       self_driving_prompt_edited,
                       self_driving_wait_until, self_driving_waits,
                       self_driving_auto_commit,
                       cost_usd, cost_turns,
                       archived_at, deleted_at, status_before, starred,
                       runtime, app_slug"""

    def get_task(self, task_number: int, *, conn=None) -> dict | None:
        with self._use(conn) as c:
            row = c.execute(
                f"SELECT {self._TASK_COLS} FROM tasks WHERE task_number = ?",
                (task_number,),
            ).fetchone()
        if not row:
            return None
        return self._task_row(row)

    def get_tasks(self, task_numbers, *, conn=None) -> dict[int, dict]:
        """Many tasks in ONE connection: ``{task_number: get_task(n)}`` for
        the numbers that exist. Same columns and dict as get_task.

        WHY: the task list called get_task ~240 times
        per load, and on this database the first statement on every new
        connection re-parses a ~46KB schema (137 tables, 172 indexes): ~2ms
        each, so ~0.5s of every GET /api/tasks was schema parsing, not reads.
        """
        nums = list(dict.fromkeys(int(n) for n in task_numbers if n is not None))
        out: dict[int, dict] = {}
        if not nums:
            return out
        with self._use(conn) as c:
            for i in range(0, len(nums), 500):
                chunk = nums[i:i + 500]
                q = ",".join("?" * len(chunk))
                for row in c.execute(
                    f"SELECT {self._TASK_COLS} FROM tasks WHERE task_number IN ({q})",
                    chunk,
                ).fetchall():
                    out[int(row[0])] = self._task_row(row)
        return out

    @staticmethod
    def _task_row(row) -> dict:
        return {
            "task_number": row[0], "thread_ts": row[1], "session_uuid": row[2],
            "conversation_id": row[3], "local_task_id": row[4],
            "user_message": row[5], "summary": row[6], "status": row[7],
            "started_at": row[8], "last_active_at": row[9], "completed_at": row[10],
            "slack_task_thread_ts": row[11], "task_kind": row[12],
            "owner_email": row[13],
            "tools_used": row[14], "summary_locked": row[15],
            "ai_title": row[16], "title_locked": row[17],
            "ai_title_upto": row[18], "result_jsonl_path": row[19],
            "meeting_event_id": row[20], "meeting_start_ms": row[21],
            "meeting_end_ms": row[22], "meeting_join_url": row[23],
            "meeting_stage": row[24], "meeting_due_at": row[25],
            "meeting_readai_id": row[26], "model": row[27],
            "self_driving": row[28], "self_driving_mins": row[29],
            "self_driving_checked_at": row[30],
            "self_driving_max_streak": row[31] or 0,
            "self_driving_on_seat": bool(row[32]),
            "self_driving_resume": bool(row[33]),
            "self_driving_suspended": bool(row[34]),
            "self_driving_persona": row[35] or "",
            "self_driving_prompt": row[36] or "",
            "self_driving_prompt_edited": bool(row[37]),
            "self_driving_wait_until": row[38] or 0,
            "self_driving_waits": row[39] or 0,
            "self_driving_auto_commit": bool(row[40]),
            "cost_usd": row[41] or 0.0, "cost_turns": row[42] or 0,
            "archived_at": row[43] or 0, "deleted_at": row[44] or 0,
            "status_before": row[45], "starred": bool(row[46]),
            "runtime": row[47] or "",
            "app_slug": row[48] or None,
        }

    # Alias spelled the way the task-recall ticket requested. Same payload as
    # get_task; kept as a separate symbol so callers reading the recall code
    # don't have to know we already had a generic getter.
    def get_task_by_number(self, n: int) -> dict | None:
        return self.get_task(n)

    def get_task_by_thread_ts(self, thread_ts: str) -> dict | None:
        """The task for a thread key (e.g. an email thread 'email-{convId}'),
        newest wins. Used to open an email link in Neo's own app instead of
        OWA. Returns None if no task exists for the thread yet."""
        if not thread_ts:
            return None
        with self._conn() as c:
            row = c.execute(
                "SELECT task_number FROM tasks WHERE thread_ts = ? "
                "ORDER BY task_number DESC LIMIT 1",
                (thread_ts,),
            ).fetchone()
        return self.get_task(row[0]) if row else None

    # Kinds the recall path is willing to route into. Triage / test /
    # continuation_flush tasks aren't user-facing referents — a phrase
    # like "the Acme draft" is always either a DM Claude run or a voice
    # bg_task. arch-4 acceptance criterion.
    _RECALL_KINDS = ("voice_bg", "dm_claude")

    def find_tasks_by_recent_summary(
        self,
        query: str,
        *,
        max_age_days: int = 7,
        min_overlap: float = 0.5,
    ) -> list[tuple[int, str, str]]:
        """Token-overlap (Jaccard) match between `query` and recent tasks'
        `summary`. Returns `(task_number, summary, slack_task_thread_ts)`
        sorted by score desc.

        Only tasks within `max_age_days` (by last_active_at), with a
        non-null `slack_task_thread_ts`, AND of a recallable kind
        (voice_bg / dm_claude) are considered — the recall path needs an
        existing task thread to re-route into and must not match
        triage/test/flush rows.
        """
        q_tokens = _tokenize_for_match(query)
        if not q_tokens:
            return []
        cutoff_secs = max_age_days * 86400
        kind_placeholders = ",".join("?" * len(self._RECALL_KINDS))
        with self._conn() as c:
            rows = c.execute(
                f"""
                SELECT task_number, summary, slack_task_thread_ts
                FROM tasks
                WHERE summary IS NOT NULL
                  AND slack_task_thread_ts IS NOT NULL
                  AND task_kind IN ({kind_placeholders})
                  AND last_active_at > (strftime('%s','now') - ?)
                ORDER BY last_active_at DESC
                """,
                (*self._RECALL_KINDS, cutoff_secs),
            ).fetchall()
        scored: list[tuple[float, int, str, str]] = []
        for task_number, summary, thread_ts in rows:
            s_tokens = _tokenize_for_match(summary or "")
            if not s_tokens:
                continue
            inter = q_tokens & s_tokens
            union = q_tokens | s_tokens
            score = len(inter) / len(union) if union else 0.0
            if score >= min_overlap:
                scored.append((score, task_number, summary, thread_ts))
        scored.sort(key=lambda r: r[0], reverse=True)
        return [(tn, summ, ts) for _, tn, summ, ts in scored]

    def set_teams_ctx(
        self, thread_ts: str, conversation_id: str, service_url: str,
        *, reply_to_id: str | None = None, team_group_id: str | None = None,
        now: int | None = None,
    ) -> None:
        """Remember how to post back into a Teams thread (so a reply composed in
        web/Slack mirrors to Teams). Idempotent upsert keyed by thread_ts.
        ``team_group_id`` (the channel's parent team, from channelData) is kept
        for member-management (add-to-channel) — only overwritten when a real
        value arrives, so a message lacking channelData won't null it out."""
        if not (thread_ts and conversation_id and service_url):
            return
        ts = int(now if now is not None else time.time())
        with self._conn() as c:
            c.execute(
                "INSERT INTO teams_thread_ctx "
                "(thread_ts, conversation_id, service_url, reply_to_id, "
                " team_group_id, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(thread_ts) DO UPDATE SET "
                "conversation_id=excluded.conversation_id, "
                "service_url=excluded.service_url, "
                "reply_to_id=excluded.reply_to_id, "
                "team_group_id=COALESCE(excluded.team_group_id, "
                "                       teams_thread_ctx.team_group_id), "
                "updated_at=excluded.updated_at",
                (thread_ts, conversation_id, service_url, reply_to_id,
                 team_group_id, ts),
            )

    def get_teams_ctx(self, thread_ts: str) -> dict | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT conversation_id, service_url, reply_to_id, team_group_id "
                "FROM teams_thread_ctx WHERE thread_ts = ?",
                (thread_ts,),
            ).fetchone()
        if not row:
            return None
        return {"conversation_id": row[0], "service_url": row[1],
                "reply_to_id": row[2], "team_group_id": row[3]}

    def list_teams_ctx(self) -> list[dict]:
        """All known Teams thread contexts — used by the trash-reaction
        reconciler to scan each connected channel for 🗑️ reactions it missed
        while restarting. [{conversation_id, service_url, team_group_id}]."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT conversation_id, service_url, team_group_id "
                "FROM teams_thread_ctx"
            ).fetchall()
        return [{"conversation_id": r[0], "service_url": r[1],
                 "team_group_id": r[2]} for r in rows]

    def any_teams_service_url(self) -> str | None:
        """Most recently seen Teams service_url. It's tenant/region-constant,
        so a web-born draft posting to a channel Neo was never @mentioned in
        can reuse it (channel name → ids come from Graph; the connector still
        needs a service_url to post)."""
        with self._conn() as c:
            row = c.execute(
                "SELECT service_url FROM teams_thread_ctx "
                "ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        return row[0] if row else None

    def latest_teams_draft_channel(self, task_number: int) -> str | None:
        """Target channel DISPLAY NAME from the newest Teams draft on a task
        (draft meta['channel']). Web-born tasks carry their destination only
        there — no thread→Teams ctx exists until something resolves it."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT draft_meta_json FROM vulcan_thread_messages "
                "WHERE task_number = ? AND kind = 'draft' "
                "ORDER BY id DESC LIMIT 20",
                (task_number,),
            ).fetchall()
        for (mj,) in rows:
            try:
                meta = json.loads(mj or "{}")
            except (ValueError, TypeError):
                continue
            if (meta.get("type") or "").lower() == "teams" and meta.get("channel"):
                return str(meta["channel"])
        return None

    # --- Group confirm-and-refine: per-(group thread × user) private DM --------
    def get_confirmation_thread(
        self, group_thread_key: str, requester_id: str,
    ) -> dict | None:
        """The private confirmation DM for a (group thread, requester), or None.
        {surface, address, created_at}."""
        if not (group_thread_key and requester_id):
            return None
        with self._conn() as c:
            row = c.execute(
                "SELECT surface, address_json, created_at FROM confirmation_threads "
                "WHERE group_thread_key = ? AND requester_id = ?",
                (group_thread_key, (requester_id or "").strip().lower()),
            ).fetchone()
        if not row:
            return None
        try:
            address = json.loads(row[1] or "{}")
        except Exception:  # noqa: BLE001
            address = {}
        return {"surface": row[0], "address": address, "created_at": row[2]}

    def set_confirmation_thread(
        self, group_thread_key: str, requester_id: str, surface: str,
        address: dict, *, now: int | None = None,
    ) -> None:
        """Create/update the private confirmation DM mapping for a (group thread,
        requester). Idempotent upsert — reused across confirms on the thread."""
        if not (group_thread_key and requester_id and surface):
            return
        ts = int(now if now is not None else time.time())
        with self._conn() as c:
            c.execute(
                "INSERT INTO confirmation_threads "
                "(group_thread_key, requester_id, surface, address_json, created_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(group_thread_key, requester_id) DO UPDATE SET "
                "surface=excluded.surface, address_json=excluded.address_json",
                (group_thread_key, (requester_id or "").strip().lower(), surface,
                 json.dumps(address or {}), ts),
            )

    def find_confirmation_thread_by_address(
        self, surface: str, match: dict,
    ) -> dict | None:
        """Reverse lookup: given an inbound DM (surface + address key/value), find
        which (group thread, requester) it's the confirmation thread for — so a
        refine message in the DM maps back to the pending group draft. `match` is
        a subset of address fields that must all be present + equal.
        Returns {group_thread_key, requester_id, surface, address} or None."""
        if not (surface and match):
            return None
        with self._conn() as c:
            rows = c.execute(
                "SELECT group_thread_key, requester_id, address_json "
                "FROM confirmation_threads WHERE surface = ?",
                (surface,),
            ).fetchall()
        for gtk, rid, addr_json in rows:
            try:
                addr = json.loads(addr_json or "{}")
            except Exception:  # noqa: BLE001
                continue
            if all(addr.get(k) == v for k, v in match.items()):
                return {"group_thread_key": gtk, "requester_id": rid,
                        "surface": surface, "address": addr}
        return None

    # --- Schedule-send: defer a draft card's send to a future time -------------
    def schedule_draft_send(
        self, task_number: int, draft_id: str, send_at: int,
        *, created_by: str | None = None, now: int | None = None,
        approved: str | None = None,
    ) -> None:
        """Schedule (or re-schedule) a draft to send at `send_at` (epoch secs)."""
        if not (task_number and draft_id and send_at):
            return
        ts = int(now if now is not None else time.time())
        with self._conn() as c:
            c.execute(
                "INSERT INTO scheduled_draft_sends "
                "(task_number, draft_id, send_at, status, created_by, created_at, approved) "
                "VALUES (?, ?, ?, 'pending', ?, ?, ?) "
                "ON CONFLICT(task_number, draft_id) DO UPDATE SET "
                "send_at=excluded.send_at, status='pending', "
                "created_by=excluded.created_by, created_at=excluded.created_at, "
                "approved=excluded.approved",
                (int(task_number), draft_id, int(send_at), created_by, ts, approved),
            )

    def get_scheduled_draft_send(self, task_number: int, draft_id: str) -> dict | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT send_at, status, created_by, approved FROM scheduled_draft_sends "
                "WHERE task_number = ? AND draft_id = ?",
                (int(task_number), draft_id),
            ).fetchone()
        if not row:
            return None
        return {"send_at": row[0], "status": row[1], "created_by": row[2], "approved": row[3]}

    def cancel_scheduled_draft_send(self, task_number: int, draft_id: str) -> bool:
        with self._conn() as c:
            cur = c.execute(
                "UPDATE scheduled_draft_sends SET status='canceled' "
                "WHERE task_number = ? AND draft_id = ? AND status='pending'",
                (int(task_number), draft_id),
            )
            return cur.rowcount > 0

    def list_due_scheduled_sends(self, now: int | None = None) -> list[dict]:
        """Pending scheduled sends whose time has arrived — for the poller."""
        ts = int(now if now is not None else time.time())
        with self._conn() as c:
            rows = c.execute(
                "SELECT task_number, draft_id, send_at, created_by, approved "
                "FROM scheduled_draft_sends "
                "WHERE status='pending' AND send_at <= ? ORDER BY send_at",
                (ts,),
            ).fetchall()
        # created_by rides along so the deferred send goes out as the person
        # who approved it, not as the task owner (owner decision).
        return [{"task_number": r[0], "draft_id": r[1], "send_at": r[2],
                 "created_by": r[3], "approved": r[4]} for r in rows]

    def mark_scheduled_send(self, task_number: int, draft_id: str, status: str) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE scheduled_draft_sends SET status=? "
                "WHERE task_number = ? AND draft_id = ?",
                (status, int(task_number), draft_id),
            )

    # --- Per-viewer draft materializations -----------------------------------
    # See the draft_materializations schema note. The thread row is the shared
    # proposal; these are one person's version of it.

    @staticmethod
    def draft_body_hash(body: str | None) -> str:
        """Pin a materialization to the canonical body it was derived from.

        An edit to the proposal must not leave a stale re-voice in place to be
        sent as if it were current.
        """
        import hashlib
        return hashlib.sha256((body or "").encode("utf-8", "replace")).hexdigest()[:32]

    def get_draft_materialization(
        self, task_number: int, draft_id: str, viewer_email: str,
    ) -> dict | None:
        who = (viewer_email or "").strip().lower()
        if not (task_number and draft_id and who):
            return None
        with self._conn() as c:
            row = c.execute(
                "SELECT body, voice, provider_draft_id, source_hash, updated_at "
                "FROM draft_materializations "
                "WHERE task_number = ? AND draft_id = ? AND viewer_email = ?",
                (int(task_number), draft_id, who),
            ).fetchone()
        if not row:
            return None
        return {"body": row[0], "voice": row[1], "provider_draft_id": row[2],
                "source_hash": row[3], "updated_at": row[4]}

    def put_draft_materialization(
        self, task_number: int, draft_id: str, viewer_email: str, *,
        body: str | None = None, voice: str | None = None,
        provider_draft_id: str | None = None,
        source_hash: str | None = None, now: int | None = None,
    ) -> None:
        """Upsert one viewer's version. Passing None for a column LEAVES IT —
        the body and the provider draft are written at different moments (a
        re-voice on open, a mailbox draft on send) and neither may erase the
        other."""
        who = (viewer_email or "").strip().lower()
        if not (task_number and draft_id and who):
            return
        ts = int(now if now is not None else time.time())
        with self._conn() as c:
            c.execute(
                "INSERT INTO draft_materializations "
                "(task_number, draft_id, viewer_email, body, voice, "
                " provider_draft_id, source_hash, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(task_number, draft_id, viewer_email) DO UPDATE SET "
                "body=COALESCE(excluded.body, draft_materializations.body), "
                "voice=COALESCE(excluded.voice, draft_materializations.voice), "
                "provider_draft_id=COALESCE(excluded.provider_draft_id, "
                "                           draft_materializations.provider_draft_id), "
                "source_hash=COALESCE(excluded.source_hash, "
                "                     draft_materializations.source_hash), "
                "updated_at=excluded.updated_at",
                (int(task_number), draft_id, who, body, voice, provider_draft_id,
                 source_hash, ts, ts),
            )

    def list_draft_materializations(
        self, task_number: int, draft_id: str,
    ) -> list[dict]:
        """Every viewer's version of one card — for settling after a send."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT viewer_email, body, voice, provider_draft_id FROM "
                "draft_materializations WHERE task_number = ? AND draft_id = ?",
                (int(task_number), draft_id),
            ).fetchall()
        return [{"viewer_email": r[0], "body": r[1], "voice": r[2],
                 "provider_draft_id": r[3]} for r in rows]

    def clear_draft_materializations(
        self, task_number: int, draft_id: str, *, keep_email: str | None = None,
    ) -> None:
        """Drop the unused versions once one person has sent. The winner's row
        is kept so the thread can say what actually went out, by whom."""
        keep = (keep_email or "").strip().lower()
        with self._conn() as c:
            if keep:
                c.execute(
                    "DELETE FROM draft_materializations WHERE task_number = ? "
                    "AND draft_id = ? AND viewer_email <> ?",
                    (int(task_number), draft_id, keep),
                )
            else:
                c.execute(
                    "DELETE FROM draft_materializations "
                    "WHERE task_number = ? AND draft_id = ?",
                    (int(task_number), draft_id),
                )

    # --- Reminders: one-off + repeating, anchored to the user's timezone -----
    # The recurrence math lives in neo/core/reminders.py; this layer only
    # persists. `tz` travels with every row because a reminder is a wall-clock
    # promise, not an instant (see the table comment).
    # --- scheduled jobs (E1) ---------------------------------
    # Neo's own business schedules as rows: see neo/domain/scheduled_jobs.
    # Org-level ops data, tenant-neutral (SCOPE_SAFE).
    @staticmethod
    def _ensure_scheduled_jobs(c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS scheduled_jobs ("
            "  slug TEXT PRIMARY KEY,"
            "  display_name TEXT NOT NULL,"
            "  argv_json TEXT NOT NULL,"
            "  cwd TEXT NOT NULL DEFAULT '.',"
            "  every_secs INTEGER NOT NULL,"
            "  active_days TEXT,"
            "  active_hours TEXT,"
            "  tz TEXT,"
            "  timeout_secs INTEGER NOT NULL DEFAULT 1800,"
            "  origin TEXT,"
            "  enabled INTEGER NOT NULL DEFAULT 1,"
            "  next_run_at INTEGER,"
            "  last_run_at INTEGER,"
            "  last_status TEXT,"
            "  last_duration_ms INTEGER,"
            "  last_error TEXT,"
            "  updated_by TEXT,"
            "  updated_at INTEGER)"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS scheduled_job_runs ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  slug TEXT NOT NULL,"
            "  started_at INTEGER NOT NULL,"
            "  duration_ms INTEGER NOT NULL,"
            "  status TEXT NOT NULL,"
            "  error TEXT,"
            "  created_at INTEGER NOT NULL)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_scheduled_job_runs_slug "
            "ON scheduled_job_runs(slug, id)"
        )

    @staticmethod
    def _dicts(cur) -> list[dict]:
        """Rows as dicts whatever the connection's row factory is."""
        cols = [d[0] for d in (cur.description or [])]
        return [r if isinstance(r, dict) else dict(zip(cols, tuple(r))) for r in cur.fetchall()]

    @staticmethod
    def _job_row(r) -> dict:
        d = dict(r) if not isinstance(r, tuple) else r  # rows arrive as dicts (see _dicts)
        try:
            d["argv"] = json.loads(d.pop("argv_json") or "[]")
        except Exception:  # noqa: BLE001
            d["argv"] = []
        d["enabled"] = bool(d.get("enabled", 1))
        return d

    def list_scheduled_jobs(self) -> list[dict]:
        with self._conn() as c:
            self._ensure_scheduled_jobs(c)
            cur = c.execute("SELECT * FROM scheduled_jobs ORDER BY every_secs, slug")
            rows = self._dicts(cur)
        return [self._job_row(r) for r in rows]

    def get_scheduled_job(self, slug: str) -> Optional[dict]:
        with self._conn() as c:
            self._ensure_scheduled_jobs(c)
            cur = c.execute("SELECT * FROM scheduled_jobs WHERE slug = ?", (slug,))
            rows = self._dicts(cur)
        return self._job_row(rows[0]) if rows else None

    def upsert_scheduled_job(self, job: dict) -> bool:
        """Insert a job definition, or refresh its DEFINITION fields on an
        existing row. Never touches enabled / next_run / last_* — those are
        the operator's and the clock's. Returns True when inserted."""
        now = int(time.time())
        with self._conn() as c:
            self._ensure_scheduled_jobs(c)
            exists = c.execute("SELECT 1 FROM scheduled_jobs WHERE slug = ?",
                               (job["slug"],)).fetchone()
            fields = (job.get("display_name") or job["slug"], json.dumps(list(job.get("argv") or [])),
                      job.get("cwd") or ".", int(job.get("every_secs") or 0),
                      job.get("active_days"), job.get("active_hours"), job.get("tz"),
                      int(job.get("timeout_secs") or 1800), job.get("origin"))
            if exists:
                c.execute(
                    "UPDATE scheduled_jobs SET display_name=?, argv_json=?, cwd=?, every_secs=?, "
                    "active_days=?, active_hours=?, tz=?, timeout_secs=?, origin=? WHERE slug=?",
                    (*fields, job["slug"]))
                return False
            c.execute(
                "INSERT INTO scheduled_jobs (display_name, argv_json, cwd, every_secs, active_days, "
                "active_hours, tz, timeout_secs, origin, slug, enabled, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (*fields, job["slug"], 1 if job.get("enabled", True) else 0, now))
            return True

    def set_scheduled_job_enabled(self, slug: str, enabled: bool, *, actor: Optional[str] = None) -> bool:
        with self._conn() as c:
            self._ensure_scheduled_jobs(c)
            cur = c.execute(
                "UPDATE scheduled_jobs SET enabled=?, updated_by=?, updated_at=? WHERE slug=?",
                (1 if enabled else 0, actor, int(time.time()), slug))
            return cur.rowcount > 0

    def record_scheduled_job_run(self, slug: str, *, started_at: int, duration_ms: int,
                                 status: str, error: Optional[str], next_run_at: int) -> None:
        now = int(time.time())
        with self._conn() as c:
            self._ensure_scheduled_jobs(c)
            c.execute(
                "UPDATE scheduled_jobs SET last_run_at=?, last_status=?, last_duration_ms=?, "
                "last_error=?, next_run_at=? WHERE slug=?",
                (int(started_at), status, int(duration_ms), error, int(next_run_at), slug))
            c.execute(
                "INSERT INTO scheduled_job_runs (slug, started_at, duration_ms, status, error, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (slug, int(started_at), int(duration_ms), status, error, now))
            # Keep the ledger bounded: the last 200 runs per job.
            c.execute(
                "DELETE FROM scheduled_job_runs WHERE slug=? AND id NOT IN "
                "(SELECT id FROM scheduled_job_runs WHERE slug=? ORDER BY id DESC LIMIT 200)",
                (slug, slug))

    def list_scheduled_job_runs(self, slug: str, limit: int = 20) -> list[dict]:
        with self._conn() as c:
            self._ensure_scheduled_jobs(c)
            cur = c.execute(
                "SELECT * FROM scheduled_job_runs WHERE slug=? ORDER BY id DESC LIMIT ?",
                (slug, int(limit)))
            rows = self._dicts(cur)
        return rows

    def create_reminder(
        self, *, user_email: str, text: str, next_at: int, tz: str,
        repeat_rule: str | None = None, task_number: int | None = None,
        created_by: str | None = None, now: int, audience: str = "user",
        retry_since: int | None = None,
    ) -> int:
        """Insert a pending reminder. Returns its id. ``audience`` 'agent'
        marks Neo's own check-in (a build/worker poll): it still fires as a
        turn, but never rings the person's notification bell.

        ``retry_since``: this is a RETRY of an agent wake first sent then,
        whose answer was lost. If that first copy landed it may have fired
        already, so a fired copy created since then counts as this one."""
        aud = "agent" if (audience or "").strip().lower() == "agent" else "user"
        with self._conn() as c:
            if aud == "agent" and not repeat_rule and task_number:
                # One pending copy of the same agent wake per task (
                # identical check-ins stacked up, each one a full turn). The
                # same text names the same job, so a later cancel of either
                # caller's id is a cancel of the one wake both meant.
                dup = c.execute(
                    "SELECT id FROM reminders WHERE (status='pending' "
                    "OR (? IS NOT NULL AND status<>'canceled' AND created_at>=?)) "
                    "AND audience='agent' AND repeat_rule IS NULL "
                    "AND task_number=? AND user_email=? AND text=? "
                    "ORDER BY status='pending' DESC, next_at LIMIT 1",
                    (retry_since, retry_since,
                     int(task_number), user_email.strip().lower(), text),
                ).fetchone()
                if dup is not None:
                    return int(dup[0])
            cur = c.execute(
                "INSERT INTO reminders "
                "(user_email, task_number, text, next_at, tz, repeat_rule, "
                " status, created_by, created_at, audience) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)",
                (user_email.strip().lower(),
                 int(task_number) if task_number else None,
                 text, int(next_at), tz, repeat_rule,
                 (created_by or user_email or "").strip().lower() or None,
                 int(now), aud),
            )
            return int(cur.lastrowid)

    def get_reminder(self, reminder_id: int) -> dict | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT id, user_email, task_number, text, next_at, tz, "
                "repeat_rule, status, created_by, created_at, last_fired_at, audience "
                "FROM reminders WHERE id = ?", (int(reminder_id),),
            ).fetchone()
        return self._reminder_row(row)

    def list_reminders(
        self, *, user_email: str | None = None,
        status: str | tuple | list | None = "pending",
        limit: int = 50,
    ) -> list[dict]:
        sql = ("SELECT id, user_email, task_number, text, next_at, tz, "
               "repeat_rule, status, created_by, created_at, last_fired_at, audience "
               "FROM reminders WHERE 1=1")
        args: list = []
        if user_email:
            sql += " AND user_email = ?"
            args.append(user_email.strip().lower())
        if status:
            # A single status or several — the Scheduled tab shows paused rows
            # alongside pending ones, so callers may ask for both at once.
            statuses = [status] if isinstance(status, str) else list(status)
            sql += (" AND status IN (" +
                    ",".join("?" for _ in statuses) + ")")
            args.extend(statuses)
        sql += " ORDER BY next_at LIMIT ?"
        args.append(int(limit))
        with self._conn() as c:
            rows = c.execute(sql, tuple(args)).fetchall()
        return [r for r in (self._reminder_row(x) for x in rows) if r]

    def list_due_reminders(self, now: int | None = None,
                           limit: int = 200) -> list[dict]:
        """Pending reminders whose time has arrived — for the poller."""
        ts = int(now if now is not None else time.time())
        with self._conn() as c:
            rows = c.execute(
                "SELECT id, user_email, task_number, text, next_at, tz, "
                "repeat_rule, status, created_by, created_at, last_fired_at, audience "
                "FROM reminders WHERE status='pending' AND next_at <= ? "
                "ORDER BY next_at LIMIT ?", (ts, int(limit)),
            ).fetchall()
        return [r for r in (self._reminder_row(x) for x in rows) if r]

    def advance_reminder(self, reminder_id: int, *, next_at: int,
                         fired_at: int) -> None:
        """A repeating reminder fired: move it to its next slot, stay pending."""
        with self._conn() as c:
            c.execute(
                "UPDATE reminders SET next_at = ?, last_fired_at = ? "
                "WHERE id = ?",
                (int(next_at), int(fired_at), int(reminder_id)),
            )

    def complete_reminder(self, reminder_id: int, *, fired_at: int) -> None:
        """A one-off fired (or a repeat that can't advance): retire it."""
        with self._conn() as c:
            c.execute(
                "UPDATE reminders SET status='done', last_fired_at = ? "
                "WHERE id = ?", (int(fired_at), int(reminder_id)),
            )

    def cancel_reminder(self, reminder_id: int,
                        user_email: str | None = None) -> bool:
        """Cancel a live (pending or paused) reminder. When ``user_email`` is
        given the row must belong to them — a reminder id is guessable, and one
        person must not be able to cancel another's."""
        sql = ("UPDATE reminders SET status='canceled' "
               "WHERE id = ? AND status IN ('pending','paused')")
        args: list = [int(reminder_id)]
        if user_email:
            sql += " AND user_email = ?"
            args.append(user_email.strip().lower())
        with self._conn() as c:
            return c.execute(sql, tuple(args)).rowcount > 0

    def update_reminder(
        self, reminder_id: int, *, user_email: str | None = None,
        text: str | None = None, next_at: int | None = None,
        tz: str | None = None, repeat_rule: object = _UNSET,
        status: str | None = None,
    ) -> bool:
        """Edit a live (pending or paused) reminder in place.

        Only the fields actually passed change; ``repeat_rule`` uses a
        sentinel because None is a meaningful value there (one-off). Done and
        canceled rows are history and stay immutable. Ownership rides in the
        WHERE like cancel_reminder — a guessed id must be a no-op, never an
        edit of someone else's schedule.
        """
        sets: list[str] = []
        args: list = []
        if text is not None:
            sets.append("text = ?")
            args.append(text)
        if next_at is not None:
            sets.append("next_at = ?")
            args.append(int(next_at))
        if tz is not None:
            sets.append("tz = ?")
            args.append(tz)
        if repeat_rule is not _UNSET:
            sets.append("repeat_rule = ?")
            args.append(repeat_rule)
        if status is not None:
            if status not in ("pending", "paused"):
                return False
            sets.append("status = ?")
            args.append(status)
        if not sets:
            return False
        sql = ("UPDATE reminders SET " + ", ".join(sets) +
               " WHERE id = ? AND status IN ('pending','paused')")
        args.append(int(reminder_id))
        if user_email:
            sql += " AND user_email = ?"
            args.append(user_email.strip().lower())
        with self._conn() as c:
            return c.execute(sql, tuple(args)).rowcount > 0

    @staticmethod
    def _reminder_row(row) -> dict | None:
        if not row:
            return None
        return {"id": row[0], "user_email": row[1], "task_number": row[2],
                "text": row[3], "next_at": row[4], "tz": row[5],
                "repeat_rule": row[6], "status": row[7], "created_by": row[8],
                "created_at": row[9], "last_fired_at": row[10],
                "audience": (row[11] if len(row) > 11 else None) or "user"}

    # --- task continuations (see neo/core/continuations.py) ----------------

    _CONT_COLS = ("id, user_email, task_number, directive, deadline_at, "
                  "wait_pid, wait_file, status, trigger, created_by, "
                  "created_at, fired_at")

    def create_continuation(
        self, *, user_email: str, task_number: int, directive: str,
        deadline_at: int, wait_pid: int | None = None,
        wait_file: str | None = None, created_by: str | None = None,
        now: int,
    ) -> int:
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO task_continuations "
                "(user_email, task_number, directive, deadline_at, wait_pid, "
                " wait_file, status, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (user_email.strip().lower(), int(task_number), directive,
                 int(deadline_at),
                 int(wait_pid) if wait_pid else None,
                 wait_file or None,
                 (created_by or user_email or "").strip().lower() or None,
                 int(now)),
            )
            return int(cur.lastrowid)

    def get_continuation(self, cont_id: int) -> dict | None:
        with self._conn() as c:
            row = c.execute(
                f"SELECT {self._CONT_COLS} FROM task_continuations "
                "WHERE id = ?", (int(cont_id),)).fetchone()
        return self._continuation_row(row)

    def list_continuations(
        self, *, task_number: int | None = None,
        user_email: str | None = None,
        status: str | tuple | list | None = "pending",
        limit: int = 100,
    ) -> list[dict]:
        sql = (f"SELECT {self._CONT_COLS} FROM task_continuations WHERE 1=1")
        args: list = []
        if task_number is not None:
            sql += " AND task_number = ?"
            args.append(int(task_number))
        if user_email:
            sql += " AND user_email = ?"
            args.append(user_email.strip().lower())
        if status:
            statuses = [status] if isinstance(status, str) else list(status)
            sql += " AND status IN (" + ",".join("?" for _ in statuses) + ")"
            args.extend(statuses)
        sql += " ORDER BY deadline_at LIMIT ?"
        args.append(int(limit))
        with self._conn() as c:
            rows = c.execute(sql, tuple(args)).fetchall()
        return [r for r in (self._continuation_row(x) for x in rows) if r]

    # A PERSON's row in a thread: not Neo, a reminder/wake, another task's
    # agent post, or a bot/automation source. One definition for both
    # human_posted_since and the stuck-pickup check below.
    _HUMAN_MSG_SQL = (
        "kind = 'message' "
        "AND author NOT IN ('echo', 'neo', 'reminder', 'system', 'swarm', 'agent') "
        "AND author NOT LIKE 'task:%' "
        "AND source NOT IN ('bot', 'swarm', 'automation', 'readai')")

    def last_human_message_at(self, task_number: int) -> int:
        """created_at of the newest PERSON-authored message in the thread, 0
        when none. Read server-side from the thread table; nothing a turn
        says or registers can move it."""
        with self._conn() as c:
            row = c.execute(
                "SELECT MAX(created_at) FROM vulcan_thread_messages "
                f"WHERE task_number = ? AND {self._HUMAN_MSG_SQL}",
                (int(task_number),)).fetchone()
        return int(row[0] or 0) if row else 0

    def stalled_pickups(self, task_number: int, n: int, is_status=None) -> bool:
        """True when the last ``n`` finished pickups since the last human
        message each achieved nothing. A pickup's window runs from its fire
        time to the next pickup's, and counts as progress if the thread got
        any row in it that is not a progress bar or a status note
        (``is_status(body)``). The newest pickup is still running, so it is
        never judged. Anything that cannot be read counts as progress."""
        try:
            since = self.last_human_message_at(task_number)
            with self._conn() as c:
                fired = [int(r[0]) for r in c.execute(
                    "SELECT COALESCE(fired_at, created_at) AS t "
                    "FROM task_continuations WHERE task_number = ? "
                    "AND status NOT IN ('pending', 'canceled') "
                    "AND COALESCE(fired_at, created_at) >= ? "
                    "ORDER BY t, id", (int(task_number), since)).fetchall()]
                if n < 1 or len(fired) < n + 1:
                    return False
                for lo, hi in zip(fired[-n - 1:-1], fired[-n:]):
                    rows = c.execute(
                        "SELECT body FROM vulcan_thread_messages "
                        "WHERE task_number = ? AND created_at >= ? "
                        "AND created_at < ? AND kind != 'progress'",
                        (int(task_number), lo, hi)).fetchall()
                    if any(not is_status or not is_status(r[0] or "")
                           for r in rows):
                        return False
            return True
        except Exception:  # noqa: BLE001 - cannot judge: keep going
            return False

    def mark_continuation(self, cont_id: int, *, status: str,
                          trigger: str | None = None,
                          fired_at: int | None = None) -> bool:
        """One-way transition out of pending; fired rows are history."""
        if status not in ("fired", "canceled"):
            return False
        with self._conn() as c:
            return c.execute(
                "UPDATE task_continuations SET status = ?, trigger = ?, "
                "fired_at = ? WHERE id = ? AND status = 'pending'",
                (status, trigger, fired_at, int(cont_id))).rowcount > 0

    def cancel_continuation(self, cont_id: int,
                            user_email: str | None = None) -> bool:
        """Ownership rides in the WHERE like cancel_reminder — a guessed id
        must be a no-op, never a cancel of someone else's wake."""
        sql = ("UPDATE task_continuations SET status='canceled' "
               "WHERE id = ? AND status = 'pending'")
        args: list = [int(cont_id)]
        if user_email:
            sql += " AND user_email = ?"
            args.append(user_email.strip().lower())
        with self._conn() as c:
            return c.execute(sql, tuple(args)).rowcount > 0

    @staticmethod
    def _continuation_row(row) -> dict | None:
        if not row:
            return None
        return {"id": row[0], "user_email": row[1], "task_number": row[2],
                "directive": row[3], "deadline_at": row[4],
                "wait_pid": row[5], "wait_file": row[6], "status": row[7],
                "trigger": row[8], "created_by": row[9],
                "created_at": row[10], "fired_at": row[11]}

    _NOTIF_COLS = ("id, user_email, kind, title, body, url, task_number, "
                   "channels, created_at, read_at, ref, resolved_at, "
                   "resolved_reason")

    def add_notification(
        self, *, user_email: str, kind: str, title: str, body: str = "",
        url: str = "", task_number: int | None = None,
        channels: list[str] | None = None, now: int, ref: str | None = None,
    ) -> int:
        """Insert an in-app notification (the bell). Returns its id.

        With a ``ref`` this is an UPSERT on the OPEN row for the same
        (user, kind, task, ref): a card re-emitted across turns, or a
        reminder that fires again before it was read, is ONE waiting thing,
        not a new row per turn (the bell carried 673 approval rows on
        Several per card). The existing row keeps its created_at
        and read state; only the text refreshes."""
        import json
        email = user_email.strip().lower()
        tn = int(task_number) if task_number else None
        with self._conn() as c:
            if ref:
                row = c.execute(
                    "SELECT id FROM notifications WHERE user_email = ? "
                    "AND kind = ? AND ref = ? AND resolved_at IS NULL "
                    "AND COALESCE(task_number, 0) = COALESCE(?, 0) "
                    "ORDER BY id DESC LIMIT 1",
                    (email, kind, str(ref), tn),
                ).fetchone()
                if row:
                    c.execute(
                        "UPDATE notifications SET title = ?, body = ?, url = ? "
                        "WHERE id = ?",
                        ((title or "")[:200], (body or "")[:1000], url or "",
                         int(row[0])),
                    )
                    return int(row[0])
            cur = c.execute(
                "INSERT INTO notifications "
                "(user_email, kind, title, body, url, task_number, channels, "
                " created_at, ref) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (email, kind, (title or "")[:200],
                 (body or "")[:1000], url or "", tn,
                 json.dumps(list(channels or [])), int(now),
                 str(ref) if ref else None),
            )
            return int(cur.lastrowid)

    def list_notifications(
        self, user_email: str, *, limit: int = 50,
        kinds: list[str] | tuple | None = None, state: str | None = None,
        order: str = "newest",
    ) -> list[dict]:
        """For the bell + the notifications page. ``kinds`` filters by type;
        ``state`` 'unread' (open AND not yet read — what the bell lists:
        a read row drops out) | 'open' (unresolved) |
        'closed' (resolved) | None (everything, the history);
        ``order`` 'newest' | 'oldest'."""
        sql = (f"SELECT {self._NOTIF_COLS} FROM notifications "
               "WHERE user_email = ?")
        args: list = [user_email.strip().lower()]
        if kinds:
            ks = [str(k) for k in kinds]
            sql += " AND kind IN (" + ",".join("?" for _ in ks) + ")"
            args.extend(ks)
        if state == "unread":
            sql += " AND resolved_at IS NULL AND read_at IS NULL"
        elif state == "open":
            sql += " AND resolved_at IS NULL"
        elif state == "closed":
            sql += " AND resolved_at IS NOT NULL"
        direction = "ASC" if order == "oldest" else "DESC"
        sql += f" ORDER BY created_at {direction}, id {direction} LIMIT ?"
        args.append(int(limit))
        with self._conn() as c:
            rows = c.execute(sql, tuple(args)).fetchall()
        return [r for r in (self._notification_row(x) for x in rows) if r]

    def list_open_notifications(
        self, user_email: str, *, kinds: list[str] | tuple | None = None,
        limit: int = 200,
    ) -> list[dict]:
        """Unresolved rows, oldest first — the reconcile pass's work list."""
        return self.list_notifications(user_email, limit=limit, kinds=kinds,
                                       state="open", order="oldest")

    def count_unread_notifications(
        self, user_email: str, *, kinds: list[str] | tuple | None = None,
    ) -> int:
        """The badge: unread AND still open. A resolved row (the email went
        out, the branch shipped) never counts, read or not."""
        sql = ("SELECT COUNT(*) FROM notifications WHERE user_email = ? "
               "AND read_at IS NULL AND resolved_at IS NULL")
        args: list = [user_email.strip().lower()]
        if kinds:
            ks = [str(k) for k in kinds]
            sql += " AND kind IN (" + ",".join("?" for _ in ks) + ")"
            args.extend(ks)
        with self._conn() as c:
            row = c.execute(sql, tuple(args)).fetchone()
        return int(row[0]) if row else 0

    def mark_notifications_read(
        self, user_email: str, *, ids: list[int] | None = None, now: int,
    ) -> int:
        """Mark specific ids read, or ALL of this user's unread when ``ids``
        is None. Returns the number of rows touched."""
        sql = ("UPDATE notifications SET read_at = ? "
               "WHERE user_email = ? AND read_at IS NULL")
        args: list = [int(now), user_email.strip().lower()]
        if ids is not None:
            if not ids:
                return 0
            sql += " AND id IN (" + ",".join("?" for _ in ids) + ")"
            args.extend(int(i) for i in ids)
        with self._conn() as c:
            return c.execute(sql, tuple(args)).rowcount

    def resolve_notifications(
        self, user_email: str, *, ids: list[int], reason: str, now: int,
    ) -> int:
        """Close open rows: the thing they pointed at is done. Also marks
        them read, so a closed row can never hold the badge up."""
        if not ids:
            return 0
        sql = ("UPDATE notifications SET resolved_at = ?, resolved_reason = ?, "
               "read_at = COALESCE(read_at, ?) WHERE user_email = ? "
               "AND resolved_at IS NULL AND id IN ("
               + ",".join("?" for _ in ids) + ")")
        args = [int(now), (reason or "")[:40], int(now),
                user_email.strip().lower()] + [int(i) for i in ids]
        with self._conn() as c:
            return c.execute(sql, tuple(args)).rowcount

    def card_row_state(self, task_number: int, card_id: str) -> dict | None:
        """The NEWEST thread row carrying this card id (draft_id or
        action_id): its kind, confirmed flag and parsed meta. None when no
        row carries it (task deleted, card never posted)."""
        import json
        with self._conn() as c:
            row = c.execute(
                "SELECT kind, confirmed, draft_meta_json, created_at "
                "FROM vulcan_thread_messages WHERE task_number = ? "
                "AND (draft_id = ? OR action_id = ?) ORDER BY id DESC LIMIT 1",
                (int(task_number), str(card_id), str(card_id)),
            ).fetchone()
        if not row:
            return None
        try:
            meta = json.loads(row[2]) if row[2] else {}
        except (ValueError, TypeError):
            meta = {}
        return {"kind": row[0], "confirmed": bool(row[1]),
                "meta": meta if isinstance(meta, dict) else {},
                "created_at": row[3]}

    def latest_promotion_status(self, branch: str) -> dict | None:
        """Newest selfmod_promotions row for a branch: {status, sha,
        created_at}. None when the branch never reached the engine."""
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT status, sha, created_at FROM selfmod_promotions "
                    "WHERE branch = ? AND status != 'asked' "
                    "ORDER BY id DESC LIMIT 1", (str(branch),),
                ).fetchone()
        except Exception:  # noqa: BLE001 — table absent on a fresh box
            return None
        if not row:
            return None
        return {"status": row[0], "sha": row[1], "created_at": row[2]}

    def promotion_ledger(self, branch: str) -> list[dict]:
        """Every selfmod_promotions row for a branch, oldest first:
        {status, sha, created_at, decided_at}. [] when the table is absent
        (a fresh box) or the branch never reached the engine."""
        try:
            with self._conn() as c:
                rows = c.execute(
                    "SELECT status, sha, created_at, decided_at FROM "
                    "selfmod_promotions WHERE branch = ? ORDER BY id",
                    (str(branch),),
                ).fetchall()
        except Exception:  # noqa: BLE001 — table absent on a fresh box
            return []
        return [{"status": str(r[0] or "").lower(), "sha": str(r[1] or ""),
                 "created_at": int(r[2] or 0),
                 "decided_at": int(r[3]) if r[3] is not None else None}
                for r in rows]

    def promoted_since(self, since: int) -> bool:
        """Has ANY branch shipped (a 'promoted' ledger row) after ``since``?
        A promotion means every gate passed — including the live-SDK tests
        whose auth failure raises the auth-outage alarm — so it is the proof
        that alarm's condition has cleared."""
        try:
            with self._conn() as c:
                row = c.execute(
                    "SELECT 1 FROM selfmod_promotions WHERE status = 'promoted' "
                    "AND COALESCE(decided_at, created_at) > ? LIMIT 1",
                    (int(since),),
                ).fetchone()
        except Exception:  # noqa: BLE001 — table absent on a fresh box
            return False
        return bool(row)

    def human_posted_since(self, task_number: int, since: int) -> bool:
        """Has a PERSON written in this thread since ``since``? (Neo,
        reminders and other agents' cross-posts don't count.) That is the
        answer to a blocked-on-your-decision notification."""
        with self._conn() as c:
            row = c.execute(
                "SELECT 1 FROM vulcan_thread_messages WHERE task_number = ? "
                f"AND created_at > ? AND {self._HUMAN_MSG_SQL} "
                "LIMIT 1",
                (int(task_number), int(since)),
            ).fetchone()
        return bool(row)

    @staticmethod
    def _notification_row(row) -> dict | None:
        if not row:
            return None
        import json
        try:
            channels = json.loads(row[7]) if row[7] else []
        except (ValueError, TypeError):
            channels = []
        out = {"id": row[0], "user_email": row[1], "kind": row[2],
               "title": row[3], "body": row[4], "url": row[5],
               "task_number": row[6], "channels": channels,
               "created_at": row[8], "read_at": row[9]}
        if len(row) > 10:
            out.update({"ref": row[10], "resolved_at": row[11],
                        "resolved_reason": row[12]})
        return out

    # --- Multi-channel threads (Phase 2): a thread's connected channels --------
    def connect_channel(
        self, thread_key: str, kind: str, address: dict | None = None,
        *, added_by: str | None = None, now: int | None = None,
    ) -> None:
        """Connect a channel (slack|teams|web) to a thread. Idempotent upsert.
        ``address`` is the per-kind reply address (slack {channel,thread_ts};
        teams {conversation_id,service_url,reply_to_id}; web {task_number})."""
        k = (kind or "").strip().lower()
        if not (thread_key and k in ("slack", "teams", "web")):
            return
        ts = int(now if now is not None else time.time())
        with self._conn() as c:
            c.execute(
                "INSERT INTO thread_channels "
                "(thread_key, kind, address_json, added_by, created_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(thread_key, kind) DO UPDATE SET "
                "address_json=excluded.address_json, added_by=excluded.added_by",
                (thread_key, k, json.dumps(address or {}), added_by, ts),
            )

    def disconnect_channel(self, thread_key: str, kind: str) -> bool:
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM thread_channels WHERE thread_key=? AND kind=?",
                (thread_key, (kind or "").strip().lower()),
            )
            return cur.rowcount > 0

    def list_thread_channels(self, thread_key: str) -> list[dict]:
        """Explicitly-connected channels for a thread (NOT the legacy-derived
        ones — callers merge those separately via connected_channels())."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT kind, address_json, added_by, created_at "
                "FROM thread_channels WHERE thread_key=? ORDER BY created_at",
                (thread_key,),
            ).fetchall()
        out = []
        for r in rows:
            try:
                addr = json.loads(r[1] or "{}")
            except (ValueError, TypeError):
                addr = {}
            out.append({"kind": r[0], "address": addr, "added_by": r[2], "created_at": r[3]})
        return out

    # ---- Full-text task retrieval (FTS5) ---------------------------------
    # WHY (cr-roadmap-36f900ec item 2C). "Semantic task search"
    # was a RERANK, not retrieval: search_tasks_by_topic below matches ANY
    # token with LIKE and then orders by ``last_active_at DESC LIMIT 200``.
    # Relevance never enters the candidate selection, so on a 1,483-task
    # corpus the window fills with whatever is NEWEST among the loose token
    # matches, and a genuinely-matching older thread is evicted before the
    # model ever sees it. No amount of reranking recovers a row that was not
    # in the candidate set.
    #
    # FTS5 ships with SQLite — no new service, no embedding store — and ranks
    # by BM25, so the candidate set becomes "best matches" instead of "newest
    # loose matches". The index is EXTERNAL-CONTENT (content='tasks'): it
    # stores only the inverted index and reads columns back from `tasks`, so
    # it cannot drift out of sync with the row text it indexes.
    #
    # Everything here degrades to [] rather than raising. Callers union these
    # results with the LIKE pool, so a box whose SQLite lacks FTS5 keeps
    # exactly today's behaviour instead of losing search.
    @staticmethod
    def _ensure_tasks_fts(c) -> None:
        # ai_title JOINED THE INDEX. A task titled "Quarterly
        # plan" was unfindable by "quarterly": its user_message was the
        # literal "New conversation" (voice/blank openers) and its rolling
        # summary had drifted to the latest sub-topic — the sticky thread
        # title was the ONLY field carrying the topic, and nothing indexed
        # it. An existing two-column index is migrated in place: drop + the
        # rebuild below repopulate from `tasks`, so the upgrade is one
        # reindex, not a schema risk.
        cols = {r[1] for r in c.execute("PRAGMA table_info(tasks_fts)")}
        if cols and "ai_title" not in cols:
            for trg in ("tasks_fts_ai", "tasks_fts_ad", "tasks_fts_au"):
                c.execute(f"DROP TRIGGER IF EXISTS {trg}")
            c.execute("DROP TABLE tasks_fts")
        c.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS tasks_fts USING fts5("
            "  user_message, summary, ai_title,"
            "  content='tasks', content_rowid='task_number')"
        )
        # `tasks.task_number` is INTEGER PRIMARY KEY, i.e. the rowid alias —
        # which is what content_rowid needs to join back.
        #
        # UPDATE OF the indexed columns — NOT a bare AFTER UPDATE. `tasks`
        # is written on every turn (status, last_active_at); re-indexing on
        # those would churn the index for text that did not change. ai_title
        # MUST be in the OF list: titles are set turns after the INSERT
        # (set_ai_title), so without it the index would never hold most
        # titles.
        c.execute(
            "CREATE TRIGGER IF NOT EXISTS tasks_fts_ai AFTER INSERT ON tasks BEGIN"
            "  INSERT INTO tasks_fts(rowid, user_message, summary, ai_title)"
            "  VALUES (new.task_number, new.user_message, new.summary, new.ai_title);"
            " END"
        )
        c.execute(
            "CREATE TRIGGER IF NOT EXISTS tasks_fts_ad AFTER DELETE ON tasks BEGIN"
            "  INSERT INTO tasks_fts(tasks_fts, rowid, user_message, summary, ai_title)"
            "  VALUES ('delete', old.task_number, old.user_message, old.summary,"
            "          old.ai_title);"
            " END"
        )
        c.execute(
            "CREATE TRIGGER IF NOT EXISTS tasks_fts_au"
            " AFTER UPDATE OF user_message, summary, ai_title ON tasks BEGIN"
            "  INSERT INTO tasks_fts(tasks_fts, rowid, user_message, summary, ai_title)"
            "  VALUES ('delete', old.task_number, old.user_message, old.summary,"
            "          old.ai_title);"
            "  INSERT INTO tasks_fts(rowid, user_message, summary, ai_title)"
            "  VALUES (new.task_number, new.user_message, new.summary, new.ai_title);"
            " END"
        )
        # One-time backfill for the existing corpus: the triggers only catch
        # writes from here on, so an empty index over a non-empty `tasks` is
        # the first-run case, not a healthy one.
        #
        # ASK THE INDEX, NOT THE TABLE. On an external-content table
        # `SELECT count(*) FROM tasks_fts` reads `tasks` — it reported all
        # 1,745 rows while the index held nothing, so the first version of
        # this check skipped the rebuild and every MATCH returned zero.
        # fts5vocab is the supported way to see the index itself, and it
        # makes the backfill self-healing: an index left empty by a process
        # that died mid-create is rebuilt on the next call rather than
        # staying silently broken.
        c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.tasks_fts_vocab "
                  "USING fts5vocab(main, tasks_fts, 'row')")
        indexed = c.execute("SELECT 1 FROM temp.tasks_fts_vocab LIMIT 1").fetchone()
        if not indexed and c.execute("SELECT 1 FROM tasks LIMIT 1").fetchone():
            c.execute("INSERT INTO tasks_fts(tasks_fts) VALUES('rebuild')")

    @staticmethod
    def _ensure_msgs_fts(c) -> None:
        # FULL THREAD TEXT joined the search (owner decision:
        # "it should be based on full text of entire thread"). tasks_fts
        # above covers only the thread's HEADER (first message, rolling
        # summary, title); everything actually said across the conversation
        # lives in vulcan_thread_messages and was invisible to search. This
        # second external-content index covers message bodies, keyed by the
        # message row id so a single task can match on any of its turns.
        #
        # Triggers fire on the TABLE's writes (insert / UPDATE OF body /
        # delete), so every code path that touches a body — append, the
        # live-progress rewrite, redaction deletes — keeps the index true
        # without knowing it exists.
        c.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS msgs_fts USING fts5("
            "  body, content='vulcan_thread_messages', content_rowid='id')"
        )
        c.execute(
            "CREATE TRIGGER IF NOT EXISTS msgs_fts_ai"
            " AFTER INSERT ON vulcan_thread_messages BEGIN"
            "  INSERT INTO msgs_fts(rowid, body) VALUES (new.id, new.body);"
            " END"
        )
        c.execute(
            "CREATE TRIGGER IF NOT EXISTS msgs_fts_ad"
            " AFTER DELETE ON vulcan_thread_messages BEGIN"
            "  INSERT INTO msgs_fts(msgs_fts, rowid, body)"
            "  VALUES ('delete', old.id, old.body);"
            " END"
        )
        c.execute(
            "CREATE TRIGGER IF NOT EXISTS msgs_fts_au"
            " AFTER UPDATE OF body ON vulcan_thread_messages BEGIN"
            "  INSERT INTO msgs_fts(msgs_fts, rowid, body)"
            "  VALUES ('delete', old.id, old.body);"
            "  INSERT INTO msgs_fts(rowid, body) VALUES (new.id, new.body);"
            " END"
        )
        # Same self-healing backfill as tasks_fts: ask the INDEX (fts5vocab),
        # not the table, whether anything is indexed, and rebuild from the
        # content table when the corpus predates the index.
        c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.msgs_fts_vocab "
                  "USING fts5vocab(main, msgs_fts, 'row')")
        indexed = c.execute("SELECT 1 FROM temp.msgs_fts_vocab LIMIT 1").fetchone()
        if not indexed and c.execute(
                "SELECT 1 FROM vulcan_thread_messages LIMIT 1").fetchone():
            c.execute("INSERT INTO msgs_fts(msgs_fts) VALUES('rebuild')")

    @staticmethod
    def _fts_match(query: str) -> str:
        """User text -> an FTS5 MATCH expression, or "" if there is nothing
        to search for.

        Every token is QUOTED, which makes it a literal string to FTS5. Raw
        user text otherwise reaches the query parser, where a stray quote, a
        hyphen, `*`, or the bare word NEAR/AND/OR is either a syntax error or
        silently changes the query's meaning.
        """
        toks = [t for t in re.split(r"\W+", (query or "").lower()) if len(t) >= 2]
        # 24 is a ceiling on parser work for a pathological paste, not a
        # semantic choice; real queries are a handful of words.
        return " OR ".join(f'"{t}"' for t in toks[:24])

    _FTS_SELECT = (
        "SELECT t.task_number, t.user_message, t.summary, t.last_active_at,"
        "       t.task_kind, t.ai_title "
        "FROM tasks_fts f JOIN tasks t ON t.task_number = f.rowid "
        "WHERE tasks_fts MATCH ? AND t.status != 'deleted'"
    )

    # One row per matching MESSAGE, best match first — Python dedupes to one
    # row per task in _merge_fts_rows, keeping the FIRST (strongest) snippet.
    # Not GROUP BY min(bm25(...)): FTS5 auxiliary functions (bm25, snippet)
    # refuse to run inside an aggregate ("unable to use function bm25 in the
    # requested context"), and hiding them in a subquery dies the same way
    # once the query flattener inlines it. The row LIMIT is therefore padded
    # by the caller (one chatty thread may own several of the top rows).
    _MSG_FTS_SELECT = (
        "SELECT t.task_number, t.user_message, t.summary, t.last_active_at,"
        "       t.task_kind, t.ai_title,"
        "       snippet(msgs_fts, 0, '', '', ' … ', 16) "
        "FROM msgs_fts JOIN vulcan_thread_messages m ON m.id = msgs_fts.rowid "
        "JOIN tasks t ON t.task_number = m.task_number "
        "WHERE msgs_fts MATCH ? AND t.status != 'deleted'"
    )
    _MSG_FTS_TAIL = " ORDER BY bm25(msgs_fts) LIMIT ?"

    @staticmethod
    def _fts_rows(rows) -> list[dict]:
        return [
            {"task_number": r[0], "user_message": r[1], "summary": r[2],
             "last_active_at": r[3], "task_kind": r[4], "ai_title": r[5]}
            for r in rows
        ]

    @staticmethod
    def _merge_fts_rows(head_rows, msg_rows) -> list[dict]:
        """Union header matches (title/first-message/summary) with full-text
        message matches. Header hits keep their order and gain the thread's
        best ``match_snippet`` when its body also matched; tasks found ONLY
        by a mid-thread message are appended with the snippet as evidence —
        the ranker does the real ordering, retrieval just must not drop them.
        """
        out = Store._fts_rows(head_rows)
        by_num = {r["task_number"]: r for r in out}
        for r in msg_rows:
            d = by_num.get(r[0])
            if d is None:
                d = {"task_number": r[0], "user_message": r[1], "summary": r[2],
                     "last_active_at": r[3], "task_kind": r[4], "ai_title": r[5]}
                by_num[r[0]] = d
                out.append(d)
            snip = (r[6] or "").strip()
            if snip and not d.get("match_snippet"):
                d["match_snippet"] = snip
        return out

    def search_tasks_fts(
        self,
        query: str,
        *,
        limit: int = 200,
        owner_email: str | None = None,
        all_owners: bool = False,
    ) -> list[dict]:
        """BM25-ranked task search over the FULL THREAD, best match first.

        Two indexes are consulted: tasks_fts (title + first message + rolling
        summary) and msgs_fts (every message body in the thread), so a thread
        is findable by anything said in it, not just how it started. Rows
        matched through a message carry ``match_snippet`` — the matching
        excerpt — so downstream ranking can see WHY the thread matched.

        Returns [] on an empty query or any FTS failure — callers union this
        with the LIKE pool, so [] costs recall but never correctness.

        SCOPE IS MANDATORY, exactly as in ``search_tasks_by_topic``: pass
        ``owner_email`` (that owner's rows, plus legacy NULL-owner rows for
        the primary user) or an explicit ``all_owners=True``. Neither raises
        ValueError, before anything else, so a caller that forgot finds out
        on its first call.
        """
        owner = (owner_email or "").strip().lower() or None
        if not all_owners and owner is None:
            raise ValueError(
                "search_tasks_fts is owner-scoped: pass "
                "owner_email=<this turn's owner> (normal case) or "
                "all_owners=True to deliberately span every user's tasks."
            )
        match = self._fts_match(query)
        if not match:
            return []
        owner_sql, owner_params = "", ()
        if not all_owners:
            owner_sql = (
                " AND (t.owner_email = ? OR t.owner_email IS NULL)"
                if owner == _primary_email(self.db_path)
                else " AND t.owner_email = ?"
            )
            owner_params = (owner,)
        try:
            with self._conn() as c:
                self._ensure_tasks_fts(c)
                self._ensure_msgs_fts(c)
                head = c.execute(
                    # bm25() is more negative for a better match, so plain
                    # ascending order puts the best row first.
                    f"{self._FTS_SELECT}{owner_sql} "
                    "ORDER BY bm25(tasks_fts) LIMIT ?",
                    (match, *owner_params, int(limit)),
                ).fetchall()
                msgs = c.execute(
                    f"{self._MSG_FTS_SELECT}{owner_sql}{self._MSG_FTS_TAIL}",
                    # x5: message-level rows, several may belong to one task.
                    (match, *owner_params, int(limit) * 5),
                ).fetchall()
            return self._merge_fts_rows(head, msgs)
        except sqlite3.Error as e:
            log.warning("search_tasks_fts failed: %s", str(e)[:200])
            return []

    def recent_human_message_heads(
        self, task_numbers: list[int], *, per_task: int = 3, width: int = 160,
    ) -> dict[int, list[str]]:
        """First line of each task's most recent HUMAN-authored messages (oldest
        first), for the topic router's candidate digest. Human rows are the ones
        whose author is an email address (agents author as 'echo', 'reminder',
        'task:N'). One query for the whole set, truncated in SQL, so it never
        drags tool_output blobs into memory. Callers pass task numbers they
        already scoped; this method does not widen scope on its own."""
        nums = sorted({int(n) for n in task_numbers if n is not None})
        if not nums:
            return {}
        qs = ",".join("?" * len(nums))
        try:
            with self._conn() as c:
                rows = c.execute(
                    f"SELECT task_number, substr(body, 1, {int(width) * 4}) FROM ("
                    " SELECT task_number, body, id, row_number() OVER ("
                    "   PARTITION BY task_number ORDER BY id DESC) AS rn"
                    " FROM vulcan_thread_messages"
                    f" WHERE task_number IN ({qs}) AND kind = 'message'"
                    "   AND author LIKE '%@%' AND body != '')"
                    f" WHERE rn <= {int(per_task)} ORDER BY task_number, id ASC",
                    nums,
                ).fetchall()
        except sqlite3.Error as e:
            log.warning("recent_human_message_heads failed: %s", str(e)[:200])
            return {}
        out: dict[int, list[str]] = {}
        for n, body in rows:
            head = (body or "").strip().splitlines()[0:1]
            if head and head[0].strip():
                out.setdefault(n, []).append(head[0].strip()[:width])
        return out

    def search_tasks_by_topic(
        self,
        query: str,
        *,
        limit: int = 15,
        owner_email: str | None = None,
        all_owners: bool = False,
    ) -> list[dict]:
        """Keyword search over prior tasks (any age, any kind) by their
        user_message + summary — for the brain's "gather background / any
        previous tasks about X" asks. Broader than find_tasks_by_recent_summary
        (which is the 7-day routing recall): this spans the full history so Neo
        can surface prior work instead of answering "no prior tasks" from the
        current thread alone. Matches ANY significant token (OR) for recall.

        SCOPE IS MANDATORY AND EXPLICIT.
        This method used to default to EVERY owner's tasks, and PRIOR_WORK_POLICY
        tells every turn to call it — so an unscoped read could put one owner's
        private tasks into another owner's thread. There is no
        safe default: a turn that forgets to scope must FAIL, not leak.

          * ``owner_email`` — the turn's owner. Restricted to that owner's rows,
            plus legacy NULL-owner rows when they are the primary user (same
            rule ScopedStore applies: single-tenant history belongs to the super admin).
          * ``all_owners=True`` — the explicit cross-user flag, for the
            deliberately global callers (the ranked /tasks/search pool, whose
            scoping its caller owns by passing a ScopedStore).

        Passing neither raises ValueError."""
        if not all_owners and not (owner_email or "").strip():
            raise ValueError(
                "search_tasks_by_topic is owner-scoped: pass "
                "owner_email=<this turn's owner> (normal case) or "
                "all_owners=True to deliberately span every user's tasks."
            )
        toks = [t for t in re.split(r"\W+", (query or "").lower()) if len(t) >= 2]
        if not toks:
            return []
        clause = " OR ".join(
            "lower(user_message) LIKE ? OR lower(summary) LIKE ?"
            " OR lower(coalesce(ai_title,'')) LIKE ?" for _ in toks
        )
        owner = (owner_email or "").strip().lower() or None
        params: list = []
        owner_sql = ""
        if owner is not None and not all_owners:
            # Legacy NULL-owner rows (the single-tenant era's history)
            # belong to the PRIMARY user only — a member must not inherit them.
            primary = _primary_email(self.db_path)
            if primary and owner == primary:
                owner_sql = "(owner_email = ? OR owner_email IS NULL) AND "
            else:
                owner_sql = "owner_email = ? AND "
            params.append(owner)
        for t in toks:
            params += [f"%{t}%", f"%{t}%", f"%{t}%"]
        with self._conn() as c:
            rows = c.execute(
                f"SELECT task_number, user_message, summary, last_active_at,"
                f" task_kind, ai_title "
                f"FROM tasks WHERE {owner_sql}status != 'deleted' AND ({clause}) "
                f"ORDER BY last_active_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [
            {"task_number": r[0], "user_message": r[1], "summary": r[2],
             "last_active_at": r[3], "task_kind": r[4], "ai_title": r[5]}
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Self-driving threads (owner decision)
    # ------------------------------------------------------------------
    # A thread with the steering wheel ON keeps itself moving: once Neo has
    # had the last word, a poller asks the fast model for the single best
    # thing the human would say next and parks it as an approval card. The
    # human still taps — iteration one drafts, it never sends (that is the
    # whole point of "first iteration every self driving response is a draft").
    SELF_DRIVING_DEFAULT_MINS = 2
    SELF_DRIVING_MIN_MINS = 1
    SELF_DRIVING_MAX_MINS = 1440

    def _clamp_self_driving_mins(self, minutes) -> int | None:
        try:
            m = int(minutes)
        except (TypeError, ValueError):
            return None
        return max(self.SELF_DRIVING_MIN_MINS, min(self.SELF_DRIVING_MAX_MINS, m))

    # How many autonomous sends in a row before hands-free pauses for a human.
    # 0 means "inherit the global ceiling" so a thread armed before this
    # setting existed keeps the behaviour it was armed with.
    SELF_DRIVING_MIN_STREAK = 1
    SELF_DRIVING_MAX_STREAK = 50

    def _clamp_self_driving_streak(self, streak) -> int | None:
        try:
            n = int(streak)
        except (TypeError, ValueError):
            return None
        if n <= 0:
            return 0  # inherit
        return max(self.SELF_DRIVING_MIN_STREAK,
                   min(self.SELF_DRIVING_MAX_STREAK, n))

    # Posture presets. The slug is all the store keeps; the prose that goes
    # into the drafting prompt lives with the prompt that uses it
    # (neo/web/routes/tasks.py), because a persona is prompt text, not data.
    SELF_DRIVING_PERSONAS = ("steady", "assertive", "cautious", "bold",
                             "terse", "custom")

    def _clean_self_driving_persona(self, persona) -> str | None:
        p = str(persona or "").strip().lower()
        if not p:
            return None
        return p if p in self.SELF_DRIVING_PERSONAS else None

    # A prompt longer than this is not a posture, it is a document; the
    # drafting call has a 400-token ceiling and the thread tail has to fit
    # beside it.
    SELF_DRIVING_PROMPT_MAX = 2000

    # self_driving column values. DRAFTS parks each suggestion as a card the
    # human taps. AUTO ("Full Autopilot") sends a message suggestion hands-free
    # when no other card is open in the thread (G1, briefly
    # removed the autonomous send, then reinstated with scrub_selfdrive_claims and
    # the other-open-card check; see poll_self_driving). AUTO is also the only
    # mode that will even consider ``self_driving_auto_commit``, which lets
    # the thread approve its OWN selfmod cards without a tap (owner decision).
    SELF_DRIVING_OFF = 0
    SELF_DRIVING_DRAFTS = 1
    SELF_DRIVING_AUTO = 2

    def set_self_driving(
        self, task_number: int, *, enabled: bool,
        minutes: int | None = None, mode: str | None = None,
        max_streak: int | None = None, on_seat: bool | None = None,
        resume: bool | None = None, suspended: bool | None = None,
        persona: str | None = None, prompt: str | None = None,
        prompt_edited: bool | None = None, auto_commit: bool | None = None,
        now: int | None = None,
    ) -> dict:
        """Flip a thread's self-driving mode (and optionally its cadence).

        ``mode`` is "drafts" (default) or "auto" (Full Autopilot). Enabling
        without a mode is always drafts — auto is opt-in per call, never
        sticky, so a plain re-arm can't silently resume the autonomous tier.

        Turning it ON zeroes ``self_driving_checked_at`` on purpose: the
        toggle is pressed on a thread already waiting on the human, so the
        first draft should land on the next tick rather than one full interval
        later. Turning it OFF leaves the cadence alone so re-arming keeps it.
        """
        level = self.SELF_DRIVING_OFF
        if enabled:
            level = (self.SELF_DRIVING_AUTO if (mode or "").lower() == "auto"
                     else self.SELF_DRIVING_DRAFTS)
        sets = ["self_driving = ?"]
        vals: list = [level]
        mins = self._clamp_self_driving_mins(minutes) if minutes is not None else None
        if mins is not None:
            sets.append("self_driving_mins = ?")
            vals.append(mins)
        # Every panel field is OPTIONAL and junk-tolerant, the same way the
        # cadence already is: an unparseable value leaves the stored one
        # alone rather than erroring or silently writing a zero.
        streak = (self._clamp_self_driving_streak(max_streak)
                  if max_streak is not None else None)
        if streak is not None:
            sets.append("self_driving_max_streak = ?")
            vals.append(streak)
        if on_seat is not None:
            sets.append("self_driving_on_seat = ?")
            vals.append(1 if on_seat else 0)
        if resume is not None:
            sets.append("self_driving_resume = ?")
            vals.append(1 if resume else 0)
        if suspended is not None:
            sets.append("self_driving_suspended = ?")
            vals.append(1 if suspended else 0)
        who = self._clean_self_driving_persona(persona) if persona is not None else None
        if who is not None:
            sets.append("self_driving_persona = ?")
            vals.append(who)
        if prompt is not None:
            sets.append("self_driving_prompt = ?")
            vals.append(str(prompt or "")[:self.SELF_DRIVING_PROMPT_MAX])
        if prompt_edited is not None:
            sets.append("self_driving_prompt_edited = ?")
            vals.append(1 if prompt_edited else 0)
        if auto_commit is not None:
            sets.append("self_driving_auto_commit = ?")
            vals.append(1 if auto_commit else 0)
        # Arming always clears the off-seat pause: the human just pressed the
        # button, so they are manifestly at the keyboard, and leaving the flag
        # set would park the thread again on the very next sweep.
        if enabled and suspended is None:
            sets.append("self_driving_suspended = ?")
            vals.append(0)
        sets.append("self_driving_checked_at = ?")
        vals.append(0 if enabled else int(now or time.time()))
        # Flipping the wheel ends any hold. Arming is a human pressing the
        # button, and disarming is the thread being over — neither should
        # come back to a timer set before the person touched it.
        sets.append("self_driving_wait_until = ?")
        vals.append(0)
        sets.append("self_driving_waits = ?")
        vals.append(0)
        vals.append(task_number)
        with self._conn() as c:
            c.execute(
                f"UPDATE tasks SET {', '.join(sets)} WHERE task_number = ?", vals
            )
        return self.get_self_driving(task_number)

    @classmethod
    def _self_driving_mode_name(cls, level) -> str | None:
        lvl = int(level or 0)
        if lvl >= cls.SELF_DRIVING_AUTO:
            return "auto"
        if lvl == cls.SELF_DRIVING_DRAFTS:
            return "drafts"
        return None

    def set_self_driving_suspended(self, task_number: int, suspended: bool) -> None:
        """Pause/unpause an ARMED thread without touching its mode or cadence.

        The off-seat gate uses this rather than set_self_driving(): the thread
        is still armed and still shows its wheel, it is simply not sending
        while the owner is away. Disarming instead would lose the mode, and
        re-arming it on their return would be a lie about what they chose."""
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET self_driving_suspended = ? WHERE task_number = ?",
                (1 if suspended else 0, task_number),
            )

    def get_self_driving(self, task_number: int) -> dict:
        """Everything the thread's autopilot panel needs for one task — mode,
        cadence and every per-thread setting (a missing task reads as off, so
        callers never have to branch on None)."""
        with self._conn() as c:
            row = c.execute(
                "SELECT self_driving, self_driving_mins, self_driving_max_streak,"
                " self_driving_on_seat, self_driving_resume,"
                " self_driving_suspended, self_driving_persona,"
                " self_driving_prompt, self_driving_prompt_edited,"
                " self_driving_wait_until, self_driving_waits,"
                " self_driving_auto_commit FROM tasks "
                "WHERE task_number = ?",
                (task_number,),
            ).fetchone()
        if not row:
            return {"enabled": False, "minutes": self.SELF_DRIVING_DEFAULT_MINS,
                    "mode": None, "max_streak": 0, "on_seat": False,
                    "resume": True, "suspended": False, "persona": "",
                    "prompt": "", "prompt_edited": False,
                    "wait_until": 0, "waits": 0, "auto_commit": False}
        return {
            "enabled": bool(row[0]),
            "minutes": int(row[1] or self.SELF_DRIVING_DEFAULT_MINS),
            "mode": self._self_driving_mode_name(row[0]),
            "max_streak": int(row[2] or 0),
            "on_seat": bool(row[3]),
            "resume": bool(row[4]),
            "suspended": bool(row[5]),
            "persona": row[6] or "",
            "prompt": row[7] or "",
            "prompt_edited": bool(row[8]),
            "wait_until": int(row[9] or 0),
            "waits": int(row[10] or 0),
            "auto_commit": bool(row[11]),
        }

    def list_users_with_setting_on(self, key: str) -> list[str]:
        """Emails whose stored settings carry ``key`` == true. Reads the JSON
        in Python rather than LIKE-matching it, so spacing never matters."""
        import json
        out: list[str] = []
        with self._conn() as c:
            rows = c.execute(
                "SELECT user_email, settings_json FROM user_settings"
            ).fetchall()
        for email, raw in rows:
            try:
                d = json.loads(raw or "{}")
            except (ValueError, TypeError):
                continue
            if isinstance(d, dict) and d.get(key) is True and email:
                out.append(str(email).strip().lower())
        return out

    def list_tasks_with_selfmod_cards(self, owner_email: str, *, since: int,
                                      limit: int = 20) -> list[int]:
        """Tasks OWNED by ``owner_email`` that carry a selfmod card posted at
        or after ``since``, newest card first. A candidate list only: whether
        the card is still open is decided by the caller."""
        owner = (owner_email or "").strip().lower()
        if not owner:
            return []
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT m.task_number, MAX(m.id) AS newest
                FROM vulcan_thread_messages m
                JOIN tasks t ON t.task_number = m.task_number
                WHERE m.kind = 'draft' AND m.draft_meta_json LIKE '%selfmod%'
                  AND lower(t.owner_email) = ? AND m.created_at >= ?
                GROUP BY m.task_number ORDER BY newest DESC LIMIT ?
                """,
                (owner, int(since), int(limit)),
            ).fetchall()
        return [int(r[0]) for r in rows]

    def list_self_driving_tasks(self, *, limit: int = 50) -> list[dict]:
        """Every task with the wheel on, most recently active first."""
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT task_number, owner_email, self_driving_mins,
                       self_driving_checked_at, last_active_at, status,
                       self_driving, self_driving_max_streak,
                       self_driving_on_seat, self_driving_resume,
                       self_driving_suspended, self_driving_persona,
                       self_driving_prompt, self_driving_wait_until,
                       self_driving_waits, self_driving_auto_commit
                FROM tasks WHERE self_driving >= 1
                ORDER BY last_active_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "task_number": r[0], "owner_email": r[1],
                "minutes": int(r[2] or self.SELF_DRIVING_DEFAULT_MINS),
                "checked_at": int(r[3] or 0), "last_active_at": r[4],
                "status": r[5],
                "mode": self._self_driving_mode_name(r[6]),
                "max_streak": int(r[7] or 0),
                "on_seat": bool(r[8]),
                "resume": bool(r[9]),
                "suspended": bool(r[10]),
                "persona": r[11] or "",
                "prompt": r[12] or "",
                "wait_until": int(r[13] or 0),
                "waits": int(r[14] or 0),
                "auto_commit": bool(r[15]),
            }
            for r in rows
        ]

    # A hold longer than this is not a wait, it is an abandoned thread: the
    # person gets no signal for hours while the wheel still reads "on". The
    # model may ask for any delay it likes; it lands inside these bounds.
    SELF_DRIVING_WAIT_MAX_MINS = 180

    def set_self_driving_wait(self, task_number: int, *, until: int,
                              now: int | None = None) -> int:
        """Hold this thread's autopilot until ``until`` (epoch secs).

        The thread stays ARMED — that is the whole point. A wait says "there
        is nothing useful to say until the thing the thread is watching has
        had time to move", which is a completely different claim from the
        DONE that turns the wheel off. Returns the stamped deadline, clamped
        to SELF_DRIVING_WAIT_MAX_MINS so a parsed-wrong "WAIT 9999" can't
        park a live thread until tomorrow.
        """
        ref = int(now or time.time())
        cap = ref + self.SELF_DRIVING_WAIT_MAX_MINS * 60
        deadline = max(ref, min(int(until or 0), cap))
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET self_driving_wait_until = ?,"
                " self_driving_waits = self_driving_waits + 1 "
                "WHERE task_number = ?",
                (deadline, task_number),
            )
        return deadline

    def clear_self_driving_wait(self, task_number: int) -> None:
        """End the hold (the thread moved, or the wait produced its message).

        Zeroing the streak with it matters: ``waits`` counts CONSECUTIVE
        holds, and it is what stops a thread from holding its way through an
        afternoon without ever saying anything."""
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET self_driving_wait_until = 0,"
                " self_driving_waits = 0 WHERE task_number = ?",
                (task_number,),
            )

    def mark_self_driving_checked(self, task_number: int, *, now: int) -> None:
        """Stamp a tick. Called whether or not the tick produced a draft, so a
        thread the model has nothing to add to is reconsidered on cadence
        instead of being re-asked every 90 seconds."""
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET self_driving_checked_at = ? WHERE task_number = ?",
                (int(now), task_number),
            )

    def update_task(
        self,
        task_number: int,
        *,
        summary: str | None = None,
        status: str | None = None,
        completed_at: int | None = None,
        now: int | None = None,
        slack_task_thread_ts: str | None = None,
        user_message: str | None = None,
    ) -> None:
        sets, vals = [], []
        if summary is not None:
            sets.append("summary = ?"); vals.append(summary[:500])
        if user_message is not None:
            # The task TITLE (bold line). Web-native threads are minted with a
            # "New conversation" placeholder; the first real message replaces it
            # so the title reads like the Slack model (the originating message).
            sets.append("user_message = ?"); vals.append(user_message[:500])
        if status is not None:
            sets.append("status = ?"); vals.append(status)
        if completed_at is not None:
            sets.append("completed_at = ?"); vals.append(completed_at)
        if now is not None:
            sets.append("last_active_at = ?"); vals.append(now)
        if slack_task_thread_ts is not None:
            sets.append("slack_task_thread_ts = ?"); vals.append(slack_task_thread_ts)
        if not sets:
            return
        vals.append(task_number)
        with self._conn() as c:
            c.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE task_number = ?", vals)

    # Thread titles get REVIEWED at these message counts (taking the whole
    # thread into account each time). Early turns refine a rough first name
    # into an accurate one as the topic clarifies. Past the last fixed
    # checkpoint the review continues at DOUBLING counts (40, 80, 160, …):
    # a title used to freeze at 20, and a 2,800-message thread was still
    # named after its 20th message (owner decision: "maybe for the first
    # turn, but then you don't update it"). Doubling keeps a long thread's
    # name current while renaming it only a handful of times in its life.
    TITLE_CHECKPOINTS = (1, 3, 5, 10, 20)

    @classmethod
    def title_checkpoint(cls, msg_count: int) -> int:
        """The highest checkpoint at or below ``msg_count`` (0 = none yet)."""
        n = int(msg_count)
        reached = max([c0 for c0 in cls.TITLE_CHECKPOINTS if c0 <= n], default=0)
        step = cls.TITLE_CHECKPOINTS[-1] * 2
        while step <= n:
            reached = step
            step *= 2
        return reached

    def set_ai_title(
        self, task_number: int, title: str, *, msg_count: int,
        now: Optional[int] = None, force: bool = False,
    ) -> None:
        """Persist the brain-generated thread title at a checkpoint. The title
        is (re)generated only when the thread crosses a new TITLE_CHECKPOINTS
        boundary since it was last titled, then left alone after the final
        checkpoint. A human lock (title_locked) always blocks the auto-namer;
        ``force`` bypasses the checkpoint gate (used by manual rename paths)."""
        title = (title or "").strip()
        if not any(ch.isalnum() for ch in title):
            return  # empty, or names nothing ("…", "...", "-")
        with self._conn() as c:
            row = c.execute(
                "SELECT title_locked, ai_title_upto FROM tasks WHERE task_number = ?",
                (task_number,),
            ).fetchone()
            if not row or bool(row[0]):
                return
            last_upto = int(row[1] or 0)
            if force:
                reached = int(msg_count)
            else:
                reached = self.title_checkpoint(msg_count)
                if reached <= last_upto:
                    return  # no new checkpoint crossed → leave the title as-is
            c.execute(
                "UPDATE tasks SET ai_title = ?, ai_title_upto = ? WHERE task_number = ?",
                (title[:120], reached, task_number),
            )

    def set_provisional_title(self, task_number: int, title: str) -> None:
        """First-seconds title from the fast namer (Haiku, fired right when a
        new conversation's opening message lands — complex first turns can
        take minutes, and the list showed "New conversation" the whole time).
        Fills an EMPTY slot only and does NOT advance ai_title_upto, so the
        real turn-end namer (checkpoint 1) still replaces it with a
        better-informed title. A human lock always wins."""
        title = (title or "").strip()
        if not any(ch.isalnum() for ch in title):
            return  # empty, or names nothing ("…", "...", "-")
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET ai_title = ? WHERE task_number = ? "
                "AND (ai_title IS NULL OR ai_title = '') AND title_locked = 0",
                (title[:120], task_number),
            )

    def lock_title(self, task_number: int, title: str) -> None:
        """A human renamed the thread: store it and lock out the auto-namer."""
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET ai_title = ?, title_locked = 1 WHERE task_number = ?",
                (title[:120], task_number),
            )

    def apply_turn_meta(
        self, task_number: int, *,
        tools: list[str] | None = None, summary: str | None = None,
        now: int | None = None,
    ) -> None:
        """After a Neo turn: UNION new tools into tools_used (never shrinks),
        and refresh the AI summary UNLESS a human has locked it."""
        import json as _json
        with self._conn() as c:
            row = c.execute(
                "SELECT tools_used, summary_locked FROM tasks WHERE task_number = ?",
                (task_number,),
            ).fetchone()
            if not row:
                return
            try:
                existing = _json.loads(row[0]) if row[0] else []
            except Exception:  # noqa: BLE001
                existing = []
            locked = bool(row[1])
            sets, vals = [], []
            if tools:
                merged = list(dict.fromkeys([*existing, *tools]))  # ordered union
                sets.append("tools_used = ?"); vals.append(_json.dumps(merged))
            if summary and not locked:
                sets.append("summary = ?"); vals.append(summary[:500])
            if now is not None:
                sets.append("last_active_at = ?"); vals.append(now)
            if not sets:
                return
            vals.append(task_number)
            c.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE task_number = ?", vals)

    # ---- per-user settings (channel preferences, etc.) -----------------
    def get_user_settings(self, user_email: str | None) -> dict:
        """Return the user's settings merged over DEFAULT_USER_SETTINGS, keyed by
        canonical email. Always returns a full dict (defaults when unset)."""
        import copy
        import json
        # Deep-copy: the list()-only copy shared the NESTED DICT defaults
        # (emoji_usage, phone, notify_*) across every caller, so an in-place
        # writer like bump_emoji_usage mutated the module-global default and
        # one account's habits leaked into every row-less account.
        merged = copy.deepcopy(DEFAULT_USER_SETTINGS)
        if not user_email:
            return merged
        with self._conn() as c:
            row = c.execute(
                "SELECT settings_json FROM user_settings WHERE user_email = ?",
                (user_email.strip().lower(),),
            ).fetchone()
        if row and row[0]:
            try:
                stored = json.loads(row[0])
                if isinstance(stored, dict):
                    merged.update(stored)
            except (ValueError, TypeError):
                pass
        return merged

    def set_user_settings(
        self, user_email: str | None, settings: dict, *, now: int
    ) -> dict:
        """Merge validated `settings` into the user's stored settings; returns the
        merged result. Only DEFAULT_USER_SETTINGS keys are accepted;
        draft_confirm_channels is filtered to valid channels (order preserved)."""
        import json
        merged = self.get_user_settings(user_email)
        if not user_email:
            return merged
        for k, v in (settings or {}).items():
            if k not in DEFAULT_USER_SETTINGS:
                continue
            if k == "draft_confirm_channels":
                seen: list = []
                for ch in (v or []):
                    c2 = str(ch).strip().lower()
                    if c2 in _VALID_CONFIRM_CHANNELS and c2 not in seen:
                        seen.append(c2)
                merged[k] = seen
            elif k == "contacts_apps":
                # Free-form slug list (no fixed vocabulary — new sources may be
                # added). Lowercase/strip/dedupe, preserve order.
                seen = []
                for slug in (v or []):
                    s = str(slug).strip().lower()
                    if s and s not in seen:
                        seen.append(s)
                merged[k] = seen
            elif k == "timezone":
                # Refuse a zone we can't load rather than storing a typo that
                # would silently reinterpret every future "9am" as UTC.
                name = str(v or "").strip()
                if not name:
                    merged[k] = ""
                    continue
                try:
                    from zoneinfo import ZoneInfo
                    ZoneInfo(name)
                except Exception:  # noqa: BLE001
                    continue  # leave the prior value in place
                merged[k] = name
            elif k == "homepage":
                # Refuse anything that isn't a known tab or an app-slug shape
                # rather than storing a value the SPA would bounce on forever.
                val = str(v or "").strip()
                if not val:
                    merged[k] = ""
                elif (val.startswith("tab:")
                        and val[4:] in _VALID_HOMEPAGE_TABS):
                    merged[k] = val
                elif re.match(_HOMEPAGE_APP_RE_SRC, val):
                    merged[k] = val
                # else: leave the prior value in place (same as timezone)
            elif k == "default_model":
                # A junk id would pin EVERY future thread to a model the
                # spawner refuses — leave the prior value rather than store it
                # (same fail-safe as timezone/homepage above).
                mid = str(v or "").strip()
                if not mid:
                    merged[k] = ""
                elif re.match(_MODEL_ID_RE_SRC, mid):
                    merged[k] = mid
            elif k == "home_cards":
                # None resets to the default layout. Otherwise keep only the
                # well-formed entries (closed id vocabulary + app-slug shape),
                # dedupe by id, cap the count — a malformed item is dropped,
                # never stored for the SPA to choke on. Storing an app id is
                # layout only; the app layer re-checks visibility per request.
                if v is None:
                    merged[k] = None
                    continue
                if not isinstance(v, list):
                    continue  # leave the prior value in place
                merged[k] = clean_home_cards(v)
            elif k == "pinned_apps":
                # Closed prefix vocabulary + slug shape, deduped, capped. A
                # malformed id is dropped; a non-list leaves the prior value.
                if v is None:
                    merged[k] = []
                    continue
                if not isinstance(v, list):
                    continue
                kept: list = []
                for item in v:
                    pid = str(item or "").strip().lower()
                    if re.match(_PINNED_APP_ID_RE_SRC, pid) and pid not in kept:
                        kept.append(pid)
                    if len(kept) >= _PINNED_APPS_MAX:
                        break
                merged[k] = kept
            elif k == "pinned_cards":
                # None resets (nothing pinned). Otherwise keep only well-formed
                # pointers — positive task number + non-empty card id — dedupe
                # by (task, card_id), cap the count. A malformed item is
                # dropped, never stored for the SPA to choke on. Storing a
                # pointer is layout only; the pins API re-checks task access
                # per request.
                if v is None:
                    merged[k] = None
                    continue
                if not isinstance(v, list):
                    continue  # leave the prior value in place
                pins: list = []
                seen_pins: set = set()
                for item in v[:_PINNED_CARDS_MAX]:
                    if not isinstance(item, dict):
                        continue
                    try:
                        tn = int(item.get("task") or 0)
                    except (TypeError, ValueError):
                        continue
                    cid = str(item.get("card_id") or "").strip()
                    if tn <= 0 or not cid or (tn, cid) in seen_pins:
                        continue
                    pin: dict = {"task": tn, "card_id": cid[:256]}
                    if item.get("kind") in _PINNED_CARD_KINDS:
                        pin["kind"] = item["kind"]
                    if pin.get("kind") == "pane":
                        # A browser-pane pin is only useful with a URL to
                        # reopen; an unusable one is dropped, never stored.
                        url = str(item.get("url") or "").strip()
                        if (not url.lower().startswith(("http://", "https://"))
                                or len(url) > 2048):
                            continue
                        pin["url"] = url
                        for f in ("platform", "runtime"):
                            fv = str(item.get(f) or "").strip()
                            if fv and _PANE_PIN_SLUG_RE.match(fv):
                                pin[f] = fv
                    try:
                        pin["pinned_at"] = int(item.get("pinned_at") or 0)
                    except (TypeError, ValueError):
                        pin["pinned_at"] = 0
                    seen_pins.add((tn, cid))
                    pins.append(pin)
                merged[k] = pins
            elif k == "email_footers":
                # PARTIAL MERGE: saving one provider's footer must not wipe the
                # others. Keys are a closed shape (m365 | google_<slug>); values
                # are sanitized HTML; "" (or None) deletes that provider's
                # footer; an unusable value (oversize) keeps the prior one.
                if v is None:
                    merged[k] = {}
                    continue
                if not isinstance(v, dict):
                    continue  # leave the prior value in place
                from neo.domain.email_footer import (
                    PROVIDER_KEY_RE as _FOOT_KEY_RE, sanitize_footer as _san_foot,
                )
                cur = merged.get(k) if isinstance(merged.get(k), dict) else {}
                cur = dict(cur)
                for pk, pv in v.items():
                    key = str(pk or "").strip().lower()
                    if not _FOOT_KEY_RE.match(key):
                        continue
                    clean = _san_foot(pv)
                    if clean is None:
                        continue
                    if clean == "":
                        cur.pop(key, None)
                    else:
                        cur[key] = clean
                merged[k] = cur
            elif k == "hello_card":
                # None resets to defaults; otherwise keep only the known
                # fields, shape-checked, so the SPA never chokes on junk.
                if v is None:
                    merged[k] = None
                    continue
                if not isinstance(v, dict):
                    continue  # leave the prior value in place
                cfg: dict = {}
                name = str(v.get("name") or "").strip()
                if name:
                    cfg["name"] = name[:60]
                for flag in ("show_next", "show_chips"):
                    if flag in v:
                        cfg[flag] = bool(v[flag])
                merged[k] = cfg
            elif k in ("notify_channels", "notify_events"):
                # Dict of known-key -> bool. Unknown keys dropped (a stray
                # key would just sit there unread forever); junk values
                # coerced to bool rather than rejecting the whole update.
                if not isinstance(v, dict):
                    continue  # leave the prior value in place
                vocab = (_NOTIFY_CHANNEL_KEYS if k == "notify_channels"
                         else _NOTIFY_EVENT_KEYS)
                merged[k] = {kk: bool(vv) for kk, vv in v.items() if kk in vocab}
            elif k == "selfdrive_full_ack_at":
                # Epoch seconds; junk leaves the prior value (same fail-safe
                # as timezone/homepage above).
                try:
                    merged[k] = int(v or 0)
                except (TypeError, ValueError):
                    continue
            elif k == "onboarding_tour":
                if v in ("", "done", "skipped"):
                    merged[k] = v
            elif k in _BOOL_SETTING_KEYS:
                merged[k] = bool(v)  # clean bool, not a truthy string/int
            elif k == "emoji_usage":
                continue  # internal only — see Store.bump_emoji_usage
            elif k == "voice_debug_recording":
                continue  # super-admin only — see Store.set_voice_debug_recording
            else:
                merged[k] = v
        with self._conn() as c:
            c.execute(
                "INSERT INTO user_settings (user_email, settings_json, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(user_email) DO UPDATE SET "
                "settings_json = excluded.settings_json, updated_at = excluded.updated_at",
                (user_email.strip().lower(), json.dumps(merged), now),
            )
        return merged

    def has_owner_tasks(self, user_email: str | None) -> bool:
        """True if this email owns any task — a proxy for 'uses the web app', so
        the channel resolver knows a web draft-confirmation would be seen.

        Email-thread mirror tasks (thread_ts 'email-…') don't count: the email
        channel creates one for EVERY brain turn (pre-turn task resolve,
        The turn token needs a task number), so owning one proves
        the person emailed Neo, not that they ever open the web app. Counting
        them routed a first-time emailer's ask_owner confirmation into a web
        task an unregistered/external sender cannot even sign in to see.
        Registered users keep web availability via the is_registered check in
        the resolver."""
        if not user_email:
            return False
        with self._conn() as c:
            row = c.execute(
                "SELECT 1 FROM tasks WHERE lower(owner_email) = ? "
                "AND (thread_ts IS NULL OR thread_ts NOT LIKE 'email-%') LIMIT 1",
                (user_email.strip().lower(),),
            ).fetchone()
        return row is not None

    def set_summary_human(self, task_number: int, summary: str) -> None:
        """Human edit of the summary — store it and LOCK it so later AI
        summaries don't overwrite the wording."""
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET summary = ?, summary_locked = 1 WHERE task_number = ?",
                (summary[:500], task_number),
            )

    def set_task_reaper_fields(
        self,
        task_number: int,
        *,
        slack_channel: str | None = None,
        result_jsonl_path: str | None = None,
    ) -> None:
        """Stamp the reaper fields on a task row before the Claude run starts.

        Called from bot.py / bg_task_runner.py right before run_claude so
        that if the parent dies mid-run, the next-boot reaper has enough
        info to recover the final summary message.
        """
        sets, vals = [], []
        if slack_channel is not None:
            sets.append("slack_channel = ?"); vals.append(slack_channel)
        if result_jsonl_path is not None:
            sets.append("result_jsonl_path = ?"); vals.append(result_jsonl_path)
        if not sets:
            return
        vals.append(task_number)
        with self._conn() as c:
            c.execute(
                f"UPDATE tasks SET {', '.join(sets)} WHERE task_number = ?", vals
            )

    # ---- Pending verbal delivery (voicemail-callback-retry) -------------
    #
    # When bg_task_runner places an auto-callback (because the original
    # call dropped mid-task), the callback may go to voicemail. Neo
    # detects voicemail and HANGs UP — but the answer never reaches the super admin.
    # Stamping the answer here means the next inbound call can pick it up
    # and deliver verbally instead of letting the super admin perceive "I never got a
    # callback." Cleared by clear_pending_callback_answer once delivered.
    def mark_task_pending_callback(
        self, task_number: int, answer: str, now: int
    ) -> None:
        """Stamp answer + pending_since on a task so the next call can
        deliver it verbally if this callback didn't reach the super admin."""
        with self._conn() as c:
            c.execute(
                """
                UPDATE tasks
                SET pending_callback_answer = ?, pending_since = ?
                WHERE task_number = ?
                """,
                (answer, now, task_number),
            )

    def list_pending_callback_answers_for_thread(
        self, thread_ts: str, *, max_age_secs: int = 86400,
    ) -> list[dict]:
        """Return any tasks parked with pending_callback_answer for this
        thread_ts, freshest last (so the speaker reads them in
        chronological order: oldest first). Older than max_age_secs are
        excluded — stale answers (>24h by default) shouldn't be replayed
        out of context.
        """
        if not thread_ts:
            return []
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT task_number, pending_callback_answer, pending_since,
                       summary, user_message
                FROM tasks
                WHERE thread_ts = ?
                  AND pending_callback_answer IS NOT NULL
                  AND pending_since IS NOT NULL
                  AND pending_since > (strftime('%s','now') - ?)
                ORDER BY pending_since ASC
                """,
                (thread_ts, max_age_secs),
            ).fetchall()
        return [
            {
                "task_number": r[0],
                "pending_callback_answer": r[1],
                "pending_since": r[2],
                "summary": r[3],
                "user_message": r[4],
            }
            for r in rows
        ]

    def clear_pending_callback_answer(self, task_number: int) -> None:
        """Null out the pending answer fields once it's been spoken."""
        with self._conn() as c:
            c.execute(
                """
                UPDATE tasks
                SET pending_callback_answer = NULL, pending_since = NULL
                WHERE task_number = ?
                """,
                (task_number,),
            )

    # Default per-kind reaper timeouts (arch-4). Voice bg_tasks have a
    # 150s budget so 180s is "definitely hung"; DM Claude runs can take
    # many minutes; triage runs span up to 15 min; test rows should
    # never sit running for more than 30 s.
    DEFAULT_KIND_TIMEOUTS_SECS: dict[str, int] = {
        "voice_bg": 180,
        "dm_claude": 600,
        "triage": 900,
        "continuation_flush": 180,
        "test": 30,
        "unknown": 30,
    }

    def list_orphaned_running_tasks(
        self,
        *,
        older_than_secs: int = 30,
        kind_timeouts: dict[str, int] | None = None,
    ) -> list[dict]:
        """Return tasks that look like they were running when the parent
        died: status in ('pending', 'running'), result_jsonl_path is set,
        last_active_at is older than the cutoff (so we don't reap a task
        that's actively running RIGHT NOW under a freshly-started parent).

        When `kind_timeouts` is supplied, each row is filtered against
        the timeout for its `task_kind` instead of the global
        `older_than_secs`. Kinds missing from the dict fall back to
        `older_than_secs` so a stray kind never escapes the reaper.

        Returns enough fields for the reaper to post the final summary,
        including `task_kind` for per-kind log lines.
        """
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT task_number, thread_ts, slack_channel, result_jsonl_path,
                       status, last_active_at, started_at, task_kind
                FROM tasks
                WHERE status IN ('pending', 'running')
                  AND result_jsonl_path IS NOT NULL
                ORDER BY task_number ASC
                """,
            ).fetchall()
        now = int(time.time())
        result: list[dict] = []
        for r in rows:
            kind = r[7] or "unknown"
            if kind_timeouts is not None:
                cutoff = kind_timeouts.get(kind, older_than_secs)
            else:
                cutoff = older_than_secs
            if (now - r[5]) < cutoff:
                continue
            result.append({
                "task_number": r[0], "thread_ts": r[1], "slack_channel": r[2],
                "result_jsonl_path": r[3], "status": r[4],
                "last_active_at": r[5], "started_at": r[6], "task_kind": kind,
            })
        return result

    def delete_test_tasks_older_than(self, *, max_age_secs: int = 86400) -> int:
        """Sweep `task_kind = 'test'` rows older than `max_age_secs`
        (default 24h) so test fixtures don't pollute the super admin's task list
        forever. Returns the number of rows deleted.

        Real tasks ('voice_bg', 'dm_claude', 'triage', etc.) are NEVER
        touched — only 'test' rows are eligible. arch-4 retention split.
        """
        with self._conn() as c:
            cur = c.execute(
                """
                DELETE FROM tasks
                WHERE task_kind = 'test'
                  AND last_active_at < (strftime('%s','now') - ?)
                """,
                (max_age_secs,),
            )
            return cur.rowcount

    def set_last_topic_summary(self, thread_ts: str, summary: str) -> None:
        """Stamp the thread's current topic summary. Called each turn after
        a Claude run so the topic_router has a fresh one-line description
        to match against incoming DMs."""
        if not thread_ts:
            return
        with self._conn() as c:
            c.execute(
                "UPDATE threads SET last_topic_summary = ? WHERE thread_ts = ?",
                ((summary or "")[:500], thread_ts),
            )

    def get_last_topic_summary(self, thread_ts: str) -> str | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT last_topic_summary FROM threads WHERE thread_ts = ?",
                (thread_ts,),
            ).fetchone()
        if not row:
            return None
        return row[0]

    def list_open_threads_for_user(
        self,
        user_id: str,
        *,
        max_age_secs: int = 86400,
        limit: int = 5,
        exclude_thread_ts: str | None = None,
    ) -> list[dict]:
        """Return the user's recent thread rows for the topic router.

        "Open" here means active within max_age_secs (default 24h). The
        caller's brand-new DM is filtered out so we never match a thread
        against itself. Returned freshest-first so the router can pick a
        manageable candidate set.
        """
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT thread_ts, channel_id, last_seen_at, last_topic_summary, msg_count
                FROM threads
                WHERE user_id = ?
                  AND last_seen_at > (strftime('%s','now') - ?)
                  AND (? IS NULL OR thread_ts != ?)
                ORDER BY last_seen_at DESC
                LIMIT ?
                """,
                (user_id, max_age_secs, exclude_thread_ts, exclude_thread_ts, limit),
            ).fetchall()
        return [
            {
                "thread_ts": r[0],
                "channel_id": r[1],
                "last_seen_at": r[2],
                "last_topic_summary": r[3],
                "msg_count": r[4],
            }
            for r in rows
        ]

    def get_most_recent_thread_for_user(
        self, user_id: str, *, max_age_secs: int = 86400,
    ) -> tuple[str | None, str | None]:
        """Return (thread_ts, channel_id) for the user's most recently
        active thread, or (None, None) if no thread within max_age_secs.

        Used by voice (server.py) when an INBOUND call has no thread_ts
        in the URL — we inherit the caller's freshest Slack working
        context instead of generating a synthetic 'voice-<call_sid>'
        ID that has no prior history. This gives the voice agent
        real thread context on inbound calls.

        Default max_age = 24h. Older threads are stale enough that the
        synthetic-thread fallback is safer than re-injecting day-old
        context unrelated to whatever the caller is dialing about.
        """
        with self._conn() as c:
            row = c.execute(
                """
                SELECT thread_ts, channel_id, last_seen_at
                FROM threads
                WHERE user_id = ?
                  AND last_seen_at > (strftime('%s','now') - ?)
                ORDER BY last_seen_at DESC LIMIT 1
                """,
                (user_id, max_age_secs),
            ).fetchone()
        if not row:
            return (None, None)
        return (row[0], row[1])

    # ---- Channel-membership index (share-1) -----------------------------
    #
    # Cached "which users are in which channel Neo sees" + a
    # member-set hash → channel lookup. Refreshed at boot (and on
    # channel_*/member_* Slack events) by channel_membership.py; used by
    # the share-thread / forward-thread judgment flow to detect that a
    # channel with exactly {the super admin, a member, Bot} already exists before
    # offering to create a new one.

    def get_channel_by_member_hash(self, members_hash: str) -> dict | None:
        """Return cached channel info for an exact member-set hash, or None."""
        if not members_hash:
            return None
        with self._conn() as c:
            row = c.execute(
                """
                SELECT channel_id, channel_type, channel_name,
                       last_active_at, members_hash
                FROM channel_member_set
                WHERE members_hash = ?
                """,
                (members_hash,),
            ).fetchone()
        if not row:
            return None
        return {
            "channel_id": row[0],
            "channel_type": row[1],
            "channel_name": row[2],
            "last_active_at": row[3],
            "members_hash": row[4],
        }

    def upsert_channel_member_set(
        self,
        *,
        channel_id: str,
        channel_type: str | None,
        channel_name: str | None,
        members_hash: str,
        last_active_at: int,
        member_ids: set[str] | None = None,
        added_by: str | None = None,
    ) -> None:
        """Atomic upsert of (channel → member-set hash) plus per-user rows.

        If `member_ids` is provided, the channel_membership table is
        replaced for this channel_id in the same transaction — so a
        member leaving / joining is reflected as a fresh row set rather
        than stale leftovers. Stale rows in channel_member_set bound to
        the same channel_id under a previous hash are deleted before the
        upsert to honor the UNIQUE(channel_id) constraint.
        """
        with self._conn() as c:
            # Drop any prior member-set row for this channel (member set
            # may have changed → new hash). Keeping UNIQUE(channel_id)
            # means we always store the *current* hash per channel.
            c.execute(
                "DELETE FROM channel_member_set WHERE channel_id = ?",
                (channel_id,),
            )
            c.execute(
                """
                INSERT INTO channel_member_set
                  (members_hash, channel_id, channel_type, channel_name, last_active_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(members_hash) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    channel_type = excluded.channel_type,
                    channel_name = excluded.channel_name,
                    last_active_at = excluded.last_active_at
                """,
                (
                    members_hash, channel_id, channel_type,
                    channel_name, last_active_at,
                ),
            )
            if member_ids is not None:
                c.execute(
                    "DELETE FROM channel_membership WHERE channel_id = ?",
                    (channel_id,),
                )
                c.executemany(
                    """
                    INSERT INTO channel_membership
                      (channel_id, user_id, added_at, added_by)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(channel_id, user_id) DO UPDATE SET
                        added_at = excluded.added_at,
                        added_by = COALESCE(excluded.added_by, channel_membership.added_by)
                    """,
                    [
                        (channel_id, uid, last_active_at, added_by)
                        for uid in member_ids
                    ],
                )

    def upsert_channel_membership(
        self,
        channel_id: str,
        user_id: str,
        *,
        added_by: str | None = None,
        added_at: int | None = None,
    ) -> None:
        """Add one (channel, user) pair. Used by event handlers when a
        single member joins/leaves; bulk indexing goes through
        upsert_channel_member_set with member_ids set."""
        import time as _time
        ts = added_at if added_at is not None else int(_time.time())
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO channel_membership
                  (channel_id, user_id, added_at, added_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(channel_id, user_id) DO UPDATE SET
                    added_at = excluded.added_at,
                    added_by = COALESCE(excluded.added_by, channel_membership.added_by)
                """,
                (channel_id, user_id, ts, added_by),
            )

    def remove_channel_membership(self, channel_id: str, user_id: str) -> None:
        """Drop one (channel, user) row. Called on member_left_channel."""
        with self._conn() as c:
            c.execute(
                "DELETE FROM channel_membership WHERE channel_id = ? AND user_id = ?",
                (channel_id, user_id),
            )

    def forget_channel(self, channel_id: str) -> None:
        """Drop all cached rows for a channel (bot left, channel archived)."""
        with self._conn() as c:
            c.execute(
                "DELETE FROM channel_membership WHERE channel_id = ?",
                (channel_id,),
            )
            c.execute(
                "DELETE FROM channel_member_set WHERE channel_id = ?",
                (channel_id,),
            )

    def list_channel_members(self, channel_id: str) -> set[str]:
        """Return the cached member user_ids for a channel (empty if unknown)."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT user_id FROM channel_membership WHERE channel_id = ?",
                (channel_id,),
            ).fetchall()
        return {r[0] for r in rows}

    def lookup_channels_containing(self, user_id: str) -> list[dict]:
        """Return cached channels that include this user_id.

        Used by the share/forward flow to answer "what channels do I
        already share with a member?" without a Slack round-trip."""
        if not user_id:
            return []
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT s.channel_id, s.channel_type, s.channel_name,
                       s.last_active_at
                FROM channel_membership m
                JOIN channel_member_set s ON s.channel_id = m.channel_id
                WHERE m.user_id = ?
                ORDER BY COALESCE(s.last_active_at, 0) DESC
                """,
                (user_id,),
            ).fetchall()
        return [
            {
                "channel_id": r[0],
                "channel_type": r[1],
                "channel_name": r[2],
                "last_active_at": r[3],
            }
            for r in rows
        ]

    def get_recent_tasks_by_thread(
        self, thread_ts: str, *, limit: int = 5,
    ) -> list[dict]:
        """Return the most recent task rows for this thread_ts, freshest first.

        Used by bg_task_runner's continuation-flush merge (arch-1) to find
        the parent task that buffered continuations should be appended to,
        without minting a new task_number for each flush. thread_ts-keyed so
        the lookup works across call_sids (auto-callback inherits thread_ts
        but mints a fresh call_sid).
        """
        if not thread_ts:
            return []
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT task_number, thread_ts, session_uuid, conversation_id,
                       local_task_id, user_message, summary, status,
                       started_at, last_active_at, completed_at,
                       slack_task_thread_ts
                FROM tasks WHERE thread_ts = ?
                ORDER BY last_active_at DESC LIMIT ?
                """,
                (thread_ts, limit),
            ).fetchall()
        return [
            {
                "task_number": r[0], "thread_ts": r[1], "session_uuid": r[2],
                "conversation_id": r[3], "local_task_id": r[4],
                "user_message": r[5], "summary": r[6], "status": r[7],
                "started_at": r[8], "last_active_at": r[9], "completed_at": r[10],
                "slack_task_thread_ts": r[11],
            }
            for r in rows
        ]

    def list_recent_tasks(self, limit: int = 20, *, conn=None) -> list[dict]:
        with self._use(conn) as c:
            rows = c.execute(
                """
                SELECT task_number, thread_ts, user_message, summary, status,
                       started_at, last_active_at,
                       task_kind, meeting_start_ms, meeting_end_ms, meeting_stage,
                       ai_title
                FROM tasks WHERE status != 'deleted' AND archived_at = 0
                ORDER BY last_active_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "task_number": r[0], "thread_ts": r[1], "user_message": r[2],
                "summary": r[3], "status": r[4],
                "started_at": r[5], "last_active_at": r[6],
                "task_kind": r[7], "meeting_start_ms": r[8],
                "meeting_end_ms": r[9], "meeting_stage": r[10],
                "ai_title": r[11],
            }
            for r in rows
        ]

    def add_task_cost(self, task_number: int, usd: float, turns: int = 1) -> None:
        """Add one turn's spend to a task's running total.

        Called from the turn-finalize path with the cost the CLI already
        reported for that turn (see ``intelligence.turn_cost_usd``), so this
        never makes an API call and never spends a token of its own. The
        UPDATE is relative (``cost_usd + ?``) so concurrent workers on the
        same task accumulate instead of clobbering — stacked workers are a
        real condition here, not a hypothetical.

        Silently no-ops on a non-positive cost or an unknown task: spend
        accounting must never be able to fail a turn that already succeeded.
        """
        try:
            if not usd or usd <= 0:
                return
            with self._conn() as c:
                c.execute(
                    "UPDATE tasks SET cost_usd = cost_usd + ?, "
                    "cost_turns = cost_turns + ? WHERE task_number = ?",
                    (float(usd), int(turns), int(task_number)),
                )
        except Exception:  # noqa: BLE001 — never break a delivered turn
            pass

    def set_task_cost(self, task_number: int, usd: float, turns: int = 0) -> None:
        """Overwrite a task's spend total (the backfill path, which computes
        the whole history from the session transcripts). Use add_task_cost
        for live accumulation."""
        with self._conn() as c:
            c.execute(
                "UPDATE tasks SET cost_usd = ?, cost_turns = ? WHERE task_number = ?",
                (float(usd), int(turns), int(task_number)),
            )

    # ------------------------------------------------------------------
    # Thread lifecycle: active -> archived | deleted -> purged
    # ------------------------------------------------------------------
    # The super admin: "I delete it but it keeps coming back. If I delete it
    # it should kill all its workers etc." Deleting used to be a one-line
    # UPDATE that hid the row from one list query and nothing else, so every
    # background clock attached to the thread — its reminders, its self-
    # driving poller, its running worker — went on firing and re-surfaced it.
    # The row state lives here; stopping the work lives in
    # neo/web/task_lifecycle.py, and the API calls both.

    PURGE_AFTER_DAYS = 30

    def soft_delete_task(self, task_number: int, *, now: int | None = None) -> bool:
        """Move a task to the Deleted bin: reversible for PURGE_AFTER_DAYS,
        then hard-deleted by the purge sweep. Keeps the row and the messages.

        Records the pre-delete status so restore can put the thread back as
        what it actually was instead of guessing 'done'. Re-deleting an
        already-deleted task does NOT re-stamp deleted_at — otherwise the
        30-day clock would restart on a no-op and a thread could sit in the
        bin forever."""
        ts = int(now if now is not None else time.time())
        with self._conn() as c:
            cur = c.execute(
                "UPDATE tasks SET status_before = "
                "  CASE WHEN status = 'deleted' THEN status_before ELSE status END, "
                "status = 'deleted', deleted_at = "
                "  CASE WHEN deleted_at > 0 THEN deleted_at ELSE ? END, "
                "archived_at = 0, self_driving = 0 "
                "WHERE task_number = ?",
                (ts, task_number),
            )
            return cur.rowcount > 0

    def archive_task(self, task_number: int, *, now: int | None = None) -> bool:
        """Move a task to the Archive: out of the thread list, kept forever,
        never auto-purged. status is deliberately untouched — an archived
        thread that finished still reads 'done' when it is restored."""
        ts = int(now if now is not None else time.time())
        with self._conn() as c:
            cur = c.execute(
                "UPDATE tasks SET archived_at = ?, deleted_at = 0, "
                "status = CASE WHEN status = 'deleted' "
                "              THEN COALESCE(status_before, 'done') ELSE status END, "
                "self_driving = 0 "
                "WHERE task_number = ?",
                (ts, task_number),
            )
            return cur.rowcount > 0

    def restore_task(self, task_number: int) -> bool:
        """Bring a thread back from Archived or Deleted to the live list.

        Does NOT restart anything: the workers were killed on the way out and
        self_driving stays off. A restored thread is a readable thread, and
        the next message is what makes it run again."""
        with self._conn() as c:
            cur = c.execute(
                "UPDATE tasks SET archived_at = 0, deleted_at = 0, "
                "status = CASE WHEN status = 'deleted' "
                "              THEN COALESCE(status_before, 'done') ELSE status END, "
                "status_before = NULL "
                "WHERE task_number = ? AND (archived_at > 0 OR deleted_at > 0)",
                (task_number,),
            )
            return cur.rowcount > 0

    # Every table that keys rows to a task, and what happens to it on a hard
    # delete. connection_use_log is deliberately ABSENT: it is the audit trail
    # of which credential was used for what, and a security record that any
    # user can erase from a UI button is not an audit trail.
    PURGE_TABLES = (
        "vulcan_thread_messages",
        "app_runs",
        "progress_notes",
        "live_previews",
        "reminders",
        "scheduled_draft_sends",
        "selfmod_branch_tasks",
        "task_reads",
        "task_shares",
        "draft_materializations",
        "email_reply_watches",
        "turn_tool_log",
        "pending_approvals",
        "web_call_turns",
        "web_calls",
    )

    def purge_task(self, task_number: int) -> dict:
        """HARD delete: the row, its messages, and every task-keyed row with
        it. Irreversible by design — this is what the Deleted bin empties to.

        Returns {table: rows_removed} so the caller can report what went. The
        FTS mirrors are maintained by the existing AFTER DELETE triggers on
        tasks and vulcan_thread_messages, so they need no handling here.

        Does NOT touch the filesystem — the workspace is removed by
        neo.web.task_lifecycle, which is also what stops the processes that
        might still be writing into it."""
        removed: dict = {}
        with self._conn() as c:
            row = c.execute(
                "SELECT thread_ts FROM tasks WHERE task_number = ?",
                (task_number,),
            ).fetchone()
            if not row:
                return removed
            thread_ts = row[0]
            for table in self.PURGE_TABLES:
                try:
                    cur = c.execute(
                        f"DELETE FROM {table} WHERE task_number = ?",  # noqa: S608 — fixed tuple
                        (task_number,),
                    )
                    if cur.rowcount:
                        removed[table] = cur.rowcount
                except sqlite3.OperationalError:
                    continue  # table not present in this schema version
            if thread_ts:
                try:
                    cur = c.execute(
                        "DELETE FROM chat_messages WHERE thread_ts = ?",
                        (thread_ts,),
                    )
                    if cur.rowcount:
                        removed["chat_messages"] = cur.rowcount
                except sqlite3.OperationalError:
                    pass
            cur = c.execute("DELETE FROM tasks WHERE task_number = ?", (task_number,))
            removed["tasks"] = cur.rowcount
        return removed

    def list_lifecycle_tasks(self, state: str, *, limit: int = 200,
                             conn=None) -> list[dict]:
        """Rows in the Archived ('archived') or Deleted ('deleted') bin,
        newest-binned first. The live list is list_recent_tasks."""
        return self._lifecycle_rows(state, limit=limit, owner_pred=None, params=(),
                                    conn=conn)

    def _lifecycle_rows(self, state: str, *, limit: int, owner_pred, params,
                        conn=None) -> list[dict]:
        col = "deleted_at" if state == "deleted" else "archived_at"
        if state not in ("deleted", "archived"):
            raise ValueError(f"unknown lifecycle state: {state!r}")
        where = f"{col} > 0"
        if owner_pred:
            where = f"{owner_pred} AND {where}"
        with self._use(conn) as c:
            rows = c.execute(
                f"""
                SELECT task_number, thread_ts, user_message, summary, status,
                       started_at, last_active_at,
                       task_kind, meeting_start_ms, meeting_end_ms, meeting_stage,
                       ai_title, archived_at, deleted_at
                FROM tasks
                WHERE {where}
                ORDER BY {col} DESC LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
        return [
            {
                "task_number": r[0], "thread_ts": r[1], "user_message": r[2],
                "summary": r[3], "status": r[4],
                "started_at": r[5], "last_active_at": r[6],
                "task_kind": r[7], "meeting_start_ms": r[8],
                "meeting_end_ms": r[9], "meeting_stage": r[10],
                "ai_title": r[11], "archived_at": r[12], "deleted_at": r[13],
            }
            for r in rows
        ]

    def tasks_due_for_purge(self, *, now: int | None = None,
                            after_days: int | None = None) -> list[int]:
        """Task numbers whose soft delete is older than the retention window.
        System-context only — this is the auto-purge sweep, deliberately
        cross-owner."""
        ts = int(now if now is not None else time.time())
        days = self.PURGE_AFTER_DAYS if after_days is None else int(after_days)
        cutoff = ts - days * 86400
        with self._conn() as c:
            return [r[0] for r in c.execute(
                "SELECT task_number FROM tasks "
                "WHERE deleted_at > 0 AND deleted_at <= ? ORDER BY deleted_at",
                (cutoff,),
            ).fetchall()]


    # ------------------------------------------------------------------
    # Web app chat display-history (chat_messages)
    # ------------------------------------------------------------------
    def add_chat_message(
        self,
        *,
        message_id: str,
        thread_ts: str,
        user_id: str,
        role: str,
        text: str = "",
        status: str = "done",
        session_uuid: str | None = None,
        now: int,
    ) -> str:
        """Append a chat message row. Returns its id.

        Assistant rows are created with status='pending' and an empty body,
        then filled in by ``update_chat_message`` when the async run resolves.
        """
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO chat_messages
                    (id, thread_ts, user_id, role, status, text,
                     session_uuid, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (message_id, thread_ts, user_id, role, status, text,
                 session_uuid, now, now),
            )
        return message_id

    def _chat_message_owner(self, message_id: str) -> str | None:
        """Signed-in email that owns one chat row, or None.

        Private on purpose, exactly like ``_task_number_for_message``: it
        exists so ScopedStore can gate ``update_chat_message`` — which is
        keyed by message id ALONE — and a public "whose message is this?"
        probe is the thing being closed, not a new capability.
        """
        with self._conn() as c:
            row = c.execute(
                "SELECT user_id FROM chat_messages WHERE id = ?",
                (str(message_id),),
            ).fetchone()
        if not row:
            return None
        return (row[0] or "").strip().lower() or None

    def update_chat_message(
        self,
        *,
        message_id: str,
        text: str | None = None,
        status: str | None = None,
        session_uuid: str | None = None,
        now: int,
    ) -> None:
        """Patch a pending assistant row in place once the brain returns."""
        sets = ["updated_at = ?"]
        params: list = [now]
        if text is not None:
            sets.append("text = ?")
            params.append(text)
        if status is not None:
            sets.append("status = ?")
            params.append(status)
        if session_uuid is not None:
            sets.append("session_uuid = ?")
            params.append(session_uuid)
        params.append(message_id)
        with self._conn() as c:
            c.execute(
                f"UPDATE chat_messages SET {', '.join(sets)} WHERE id = ?",
                params,
            )

    def list_chat_messages(self, *, thread_ts: str, user_id: str) -> list[dict]:
        """Transcript for one conversation, oldest-first.

        Scoped by user_id so a member can never read another user's chat by
        guessing a conversation id.
        """
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT id, role, status, text, session_uuid, created_at, updated_at
                FROM chat_messages
                WHERE thread_ts = ? AND user_id = ?
                ORDER BY created_at ASC
                """,
                (thread_ts, user_id),
            ).fetchall()
        return [
            {
                "id": r[0], "role": r[1], "status": r[2], "text": r[3],
                "session_uuid": r[4], "created_at": r[5], "updated_at": r[6],
            }
            for r in rows
        ]

    def list_chat_conversations(
        self, *, user_id: str, prefix: str, limit: int = 100,
    ) -> list[dict]:
        """Conversation list for the sidebar, most-recently-active first.

        One row per distinct thread_ts (scoped to this user + the web-chat
        prefix), summarised by its first user message.
        """
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT thread_ts,
                       MAX(updated_at) AS last_active,
                       (SELECT text FROM chat_messages m2
                        WHERE m2.thread_ts = m1.thread_ts AND m2.user_id = m1.user_id
                          AND m2.role = 'user'
                        ORDER BY created_at ASC LIMIT 1) AS first_user_text
                FROM chat_messages m1
                WHERE user_id = ? AND thread_ts LIKE ?
                GROUP BY thread_ts
                ORDER BY last_active DESC
                LIMIT ?
                """,
                (user_id, prefix + "%", limit),
            ).fetchall()
        return [
            {
                "thread_ts": r[0],
                "last_active_at": r[1],
                "summary": (r[2] or "New chat")[:80],
            }
            for r in rows
        ]

    def set_pending_share_decision(
        self,
        *,
        channel: str,
        thread_ts: str,
        target_set: list[str],
        existing_channel_id: str | None,
        initiator: str,
        created_at: int,
        prompt_ts: str = "",
    ) -> None:
        """Park a share decision until a button on message ``prompt_ts`` is pressed.

        Replaces any prior pending decision for the same (channel, thread)
        so a fresh share request doesn't have to live behind an abandoned
        one.
        """
        import json as _json
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO pending_shares
                  (channel, thread_ts, target_set_json, existing_channel_id,
                   initiator, created_at, prompt_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel, thread_ts) DO UPDATE SET
                    target_set_json = excluded.target_set_json,
                    existing_channel_id = excluded.existing_channel_id,
                    initiator = excluded.initiator,
                    created_at = excluded.created_at,
                    prompt_ts = excluded.prompt_ts
                """,
                (
                    channel, thread_ts, _json.dumps(sorted(target_set)),
                    existing_channel_id, initiator, created_at, prompt_ts,
                ),
            )


    def get_pending_share_decision(
        self, *, channel: str, thread_ts: str,
    ) -> dict | None:
        """Return the pending share decision for this (channel, thread)
        or None. Target set is returned as a list."""
        import json as _json
        with self._conn() as c:
            row = c.execute(
                """
                SELECT channel, thread_ts, target_set_json,
                       existing_channel_id, initiator, created_at
                FROM pending_shares
                WHERE channel = ? AND thread_ts = ?
                """,
                (channel, thread_ts),
            ).fetchone()
        if not row:
            return None
        return {
            "channel": row[0],
            "thread_ts": row[1],
            "target_set": _json.loads(row[2]),
            "existing_channel_id": row[3],
            "initiator": row[4],
            "created_at": row[5],
        }


    def pending_share_by_prompt(self, *, channel: str, prompt_ts: str) -> dict | None:
        """The pending share whose buttons are on this message, or None."""
        if not (channel and prompt_ts):
            return None
        with self._conn() as c:
            row = c.execute(
                "SELECT thread_ts FROM pending_shares "
                "WHERE channel = ? AND prompt_ts = ?", (channel, prompt_ts)).fetchone()
        return self.get_pending_share_decision(
            channel=channel, thread_ts=row[0]) if row else None

    def claim_pending_share(self, *, channel: str, prompt_ts: str) -> bool:
        """Take the decision off the table. True for ONE caller only, so two
        presses can not both act."""
        with self._conn() as c:
            return bool(prompt_ts) and c.execute(
                "DELETE FROM pending_shares WHERE channel = ? AND prompt_ts = ?",
                (channel, prompt_ts)).rowcount == 1

    def clear_pending_share_decision(
        self, *, channel: str, thread_ts: str,
    ) -> None:
        with self._conn() as c:
            c.execute(
                "DELETE FROM pending_shares WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            )


    def list_expired_pending_shares(self, *, now: int, timeout_secs: int) -> list[dict]:
        """Return pending shares older than `timeout_secs`. Caller iterates
        and clears each one (posting "cancelled — the super admin didn't respond")."""
        import json as _json
        cutoff = now - timeout_secs
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT channel, thread_ts, target_set_json,
                       existing_channel_id, initiator, created_at
                FROM pending_shares
                WHERE created_at < ?
                """,
                (cutoff,),
            ).fetchall()
        return [
            {
                "channel": r[0],
                "thread_ts": r[1],
                "target_set": _json.loads(r[2]),
                "existing_channel_id": r[3],
                "initiator": r[4],
                "created_at": r[5],
            }
            for r in rows
        ]

    # ---- Empty-placeholder tracking (bg-task-suppress-empty-placeholder) -----
    #
    # bot.py records the ts of any "(Claude returned no final text)" /
    # "(Claude run failed: ...)" placeholder it posts. A later continuation
    # completion in bg_task_runner can then edit the placeholder in-place
    # via chat.update instead of posting a separate message, so the super admin sees
    # one coherent reply rather than "error then success" crossed wires.

    def record_empty_placeholder(
        self, *, channel: str, thread_ts: str, message_ts: str, now: int,
    ) -> None:
        """Stash the ts of an empty/error placeholder so a later continuation
        on the same thread can edit it instead of posting again."""
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO pending_placeholders
                  (channel, thread_ts, message_ts, posted_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(channel, thread_ts) DO UPDATE SET
                    message_ts = excluded.message_ts,
                    posted_at  = excluded.posted_at
                """,
                (channel, thread_ts, message_ts, now),
            )

    def get_recent_empty_placeholder(
        self, *, channel: str, thread_ts: str, max_age_secs: int = 600,
        now: int | None = None,
    ) -> dict | None:
        """Return the most recent placeholder for this (channel, thread)
        if posted within `max_age_secs`, else None. Used by bg_task_runner
        to decide chat.update vs chat.postMessage on completion."""
        import time as _time
        cutoff = (now if now is not None else int(_time.time())) - max_age_secs
        with self._conn() as c:
            row = c.execute(
                """
                SELECT channel, thread_ts, message_ts, posted_at
                FROM pending_placeholders
                WHERE channel = ? AND thread_ts = ? AND posted_at >= ?
                """,
                (channel, thread_ts, cutoff),
            ).fetchone()
        if not row:
            return None
        return {
            "channel": row[0], "thread_ts": row[1],
            "message_ts": row[2], "posted_at": row[3],
        }

    def clear_empty_placeholder(self, *, channel: str, thread_ts: str) -> None:
        """Remove the placeholder record after a continuation has consumed
        it (or it's aged out / been superseded)."""
        with self._conn() as c:
            c.execute(
                "DELETE FROM pending_placeholders WHERE channel = ? AND thread_ts = ?",
                (channel, thread_ts),
            )

    # ---- Cross-ingest dedup ledger (dm-poll-dedup-with-socket-mode) -----
    #
    # Both socket-mode and dm-poll deliver the same Slack message under
    # rare-but-real conditions (socket-mode races dm-poll's 60s tick).
    # claim_event() is the single atomic primitive that picks a winner:
    # the first caller for a given (channel_id, event_ts) inserts the
    # row and gets None back ("you proceed"); the second caller sees the
    # prior row and gets it back ("you skip"). INSERT OR IGNORE handles
    # the race in one SQLite statement so even truly simultaneous
    # arrivals can't both spawn `_process`.

    def claim_event(
        self,
        *,
        channel_id: str,
        event_ts: str,
        ingest_path: str,
        now: int,
    ) -> dict | None:
        """Atomically try to mark this (channel, event_ts) as processed.

        Returns None when the claim succeeds (caller is first; proceed
        with dispatch). Returns the prior row dict
        ``{channel_id, event_ts, ingest_path, processed_at}`` when the
        event was already claimed by an earlier ingestion path (caller
        should log dedup-skip and skip dispatch).

        The cheap INSERT OR IGNORE keeps the check + write in one
        statement so two ingest paths firing in the same millisecond
        can't both win.
        """
        if not channel_id or not event_ts:
            return None
        with self._conn() as c:
            cur = c.execute(
                """
                INSERT OR IGNORE INTO processed_events
                  (channel_id, event_ts, ingest_path, processed_at)
                VALUES (?, ?, ?, ?)
                """,
                (channel_id, event_ts, ingest_path or "unknown", now),
            )
            if cur.rowcount == 1:
                # We claimed the row — caller is first to deliver.
                return None
            row = c.execute(
                """
                SELECT channel_id, event_ts, ingest_path, processed_at
                FROM processed_events
                WHERE channel_id = ? AND event_ts = ?
                """,
                (channel_id, event_ts),
            ).fetchone()
        if not row:
            return None
        return {
            "channel_id": row[0],
            "event_ts": row[1],
            "ingest_path": row[2],
            "processed_at": row[3],
        }

    def release_event(self, *, channel_id: str, event_ts: str) -> bool:
        """Remove a previously-claimed event from the dedup ledger.

        Used by reaction handlers when the downstream action (chat.delete /
        full-review arm) failed or rejected — leaving a stale claim would
        block legitimate retries (the user removes + re-adds the reaction
        and nothing happens because the ledger thinks it was already
        processed). Returns True if a row was deleted.
        """
        if not channel_id or not event_ts:
            return False
        with self._conn() as c:
            cur = c.execute(
                """
                DELETE FROM processed_events
                WHERE channel_id = ? AND event_ts = ?
                """,
                (channel_id, event_ts),
            )
            return cur.rowcount > 0

    def get_processed_event(
        self, *, channel_id: str, event_ts: str,
    ) -> dict | None:
        """Read-only lookup — does NOT claim. Returns the existing ledger
        row or None. Used by tests that want to observe ledger state
        without mutating it."""
        if not channel_id or not event_ts:
            return None
        with self._conn() as c:
            row = c.execute(
                """
                SELECT channel_id, event_ts, ingest_path, processed_at
                FROM processed_events
                WHERE channel_id = ? AND event_ts = ?
                """,
                (channel_id, event_ts),
            ).fetchone()
        if not row:
            return None
        return {
            "channel_id": row[0],
            "event_ts": row[1],
            "ingest_path": row[2],
            "processed_at": row[3],
        }

    # The email channel polls a 24h inbox window and relies on this ledger to
    # not re-run the brain on the same message; pruning its claims at the 1h
    # Slack-replay horizon made every inbound email re-draft + re-park an
    # approval every few hours (196 duplicate pending_email_sends rows by
    # one count). Long-retention channels keep their claims past the poll
    # window; everything else keeps the short cutoff.
    _LONG_RETENTION_CHANNELS = ("email-channel",)
    _LONG_RETENTION_SECS = 3 * 24 * 3600

    def prune_processed_events(
        self,
        *,
        older_than_secs: int = 3600,
        now: int | None = None,
    ) -> int:
        """Drop ledger rows older than the cutoff (default 1h). Called
        from the boot-time reaper so the table stays small even after
        long uptime. Returns the number of rows deleted."""
        import time as _time
        ts = now if now is not None else int(_time.time())
        cutoff = ts - older_than_secs
        long_cutoff = ts - self._LONG_RETENTION_SECS
        marks = ",".join("?" for _ in self._LONG_RETENTION_CHANNELS)
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM processed_events WHERE "
                f"(processed_at < ? AND channel_id NOT IN ({marks})) "
                "OR processed_at < ?",
                (cutoff, *self._LONG_RETENTION_CHANNELS, long_cutoff),
            )
            return cur.rowcount

    # ---- Atomic session selection (dm-poll-dedup-with-socket-mode) ------
    #
    # When two ingest paths race past the dedup ledger (different event_ts
    # but same thread_ts — e.g. two distinct messages in the same thread
    # processed concurrently), the first one to enter `_process` minted a
    # fresh UUID and the second saw `get_session() -> None` and minted a
    # SECOND UUID — Claude would then run with resume=False, no history.
    # `get_or_create_session` claims the thread → session_uuid mapping
    # atomically so the second caller picks up the first's UUID and gets
    # resume=True naturally.

    def get_or_create_session(
        self,
        thread_ts: str,
        *,
        channel_id: str,
        user_id: str,
        now: int,
        default_session_uuid: str,
        thread_kind: str = "unknown",
    ) -> tuple[str, bool]:
        """Atomically select-or-insert the session_uuid for `thread_ts`.

        Returns ``(session_uuid, was_created)``. If a row already exists
        for this thread, returns the existing session_uuid and
        ``was_created=False`` (caller should `claude --resume` against
        it). If no row exists, inserts ``default_session_uuid`` and
        returns it with ``was_created=True``.

        INSERT OR IGNORE makes the select-or-insert atomic so two
        concurrent first-arrivals on the same thread converge on the
        same session UUID.
        """
        with self._conn() as c:
            c.execute(
                """
                INSERT OR IGNORE INTO threads
                  (thread_ts, session_uuid, channel_id, user_id,
                   created_at, last_seen_at, msg_count,
                   claude_json_mtime, thread_kind)
                VALUES (?, ?, ?, ?, ?, ?, 0, 0.0, ?)
                """,
                (
                    thread_ts, default_session_uuid, channel_id, user_id,
                    now, now, thread_kind,
                ),
            )
            row = c.execute(
                "SELECT session_uuid FROM threads WHERE thread_ts = ?",
                (thread_ts,),
            ).fetchone()
        if not row:
            # Shouldn't happen — INSERT OR IGNORE either inserted or a row
            # already existed. Return the default so callers don't crash.
            return default_session_uuid, True
        existing_uuid = row[0]
        return existing_uuid, (existing_uuid == default_session_uuid)

    # ---- Read.AI meeting cache (readai-search-wrapper) -------------------
    #
    # Read.AI exposes no semantic search — only list_meetings +
    # get_meeting_by_id. We mirror each meeting's summary / transcript /
    # action_items into readai_meetings so search_meetings / meetings_since
    # can answer "find the call ~6 months ago where we discussed X" locally.

    def has_readai_meeting(self, meeting_id: str) -> bool:
        """True if this Read.AI meeting id is already cached. The sync uses
        this to stop paging once it hits a meeting it has already seen."""
        if not meeting_id:
            return False
        with self._conn() as c:
            row = c.execute(
                "SELECT 1 FROM readai_meetings WHERE id = ?", (meeting_id,)
            ).fetchone()
        return row is not None

    def upsert_readai_meeting(
        self,
        *,
        id: str,
        title: str | None,
        start_time_ms: int | None,
        end_time_ms: int | None,
        owner_email: str | None,
        participants_json: str | None,
        summary: str | None,
        action_items_json: str | None,
        transcript: str | None,
        report_url: str | None,
        fetched_at: int,
        indexed_at: int,
    ) -> None:
        """Insert or replace a cached meeting keyed by the Read.AI ULID."""
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO readai_meetings
                  (id, title, start_time_ms, end_time_ms, owner_email,
                   participants_json, summary, action_items_json, transcript,
                   report_url, fetched_at, indexed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    title = excluded.title,
                    start_time_ms = excluded.start_time_ms,
                    end_time_ms = excluded.end_time_ms,
                    owner_email = excluded.owner_email,
                    participants_json = excluded.participants_json,
                    summary = excluded.summary,
                    action_items_json = excluded.action_items_json,
                    transcript = excluded.transcript,
                    report_url = excluded.report_url,
                    fetched_at = excluded.fetched_at,
                    indexed_at = excluded.indexed_at
                """,
                (
                    id, title, start_time_ms, end_time_ms, owner_email,
                    participants_json, summary, action_items_json, transcript,
                    report_url, fetched_at, indexed_at,
                ),
            )

    def get_readai_meeting(self, meeting_id: str) -> dict | None:
        with self._conn() as c:
            row = c.execute(
                """
                SELECT id, title, start_time_ms, end_time_ms, owner_email,
                       participants_json, summary, action_items_json,
                       transcript, report_url, fetched_at, indexed_at
                FROM readai_meetings WHERE id = ?
                """,
                (meeting_id,),
            ).fetchone()
        if not row:
            return None
        return _readai_row_to_dict(row)

    def readai_meetings_since(self, ts: int) -> list[dict]:
        """Return cached meetings whose end_time_ms >= ts, freshest first.

        `ts` is a unix epoch in *milliseconds* to match Read.AI's
        end_time_ms. Used by triage to surface follow-ups since the last
        run."""
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT id, title, start_time_ms, end_time_ms, owner_email,
                       participants_json, summary, action_items_json,
                       transcript, report_url, fetched_at, indexed_at
                FROM readai_meetings
                WHERE end_time_ms IS NOT NULL AND end_time_ms >= ?
                ORDER BY end_time_ms DESC
                """,
                (ts,),
            ).fetchall()
        return [_readai_row_to_dict(r) for r in rows]

    def search_readai_meetings(
        self, query: str, *, limit: int = 10, since_ts: int | None = None,
    ) -> list[dict]:
        """Search the local cache for meetings whose title / summary /
        action_items / transcript contain the query terms.

        Ranking is occurrence-count based (BM25-ish for v1): the query is
        tokenized, and each meeting's score is the total number of times any
        query token appears across its searchable text. Meetings with score
        0 are dropped; results are sorted by score desc. Each result carries
        a short `excerpt` around the first match so the caller can show why
        it matched. `since_ts` (end_time_ms epoch-ms lower bound) narrows the
        candidate set before scoring.
        """
        tokens = [t for t in _TOKEN_RE.findall(query.lower()) if t]
        if not tokens:
            return []
        sql = (
            "SELECT id, title, start_time_ms, end_time_ms, owner_email, "
            "participants_json, summary, action_items_json, transcript, "
            "report_url, fetched_at, indexed_at FROM readai_meetings"
        )
        params: tuple = ()
        if since_ts is not None:
            sql += " WHERE end_time_ms IS NOT NULL AND end_time_ms >= ?"
            params = (since_ts,)
        with self._conn() as c:
            rows = c.execute(sql, params).fetchall()
        scored: list[tuple[int, dict, str]] = []
        for r in rows:
            d = _readai_row_to_dict(r)
            haystack = " ".join(
                str(part) for part in (
                    d["title"], d["summary"], d["action_items_json"],
                    d["transcript"],
                ) if part
            ).lower()
            if not haystack:
                continue
            score = sum(haystack.count(tok) for tok in tokens)
            if score <= 0:
                continue
            scored.append((score, d, _excerpt_around(haystack, tokens)))
        scored.sort(key=lambda x: x[0], reverse=True)
        out: list[dict] = []
        for score, d, excerpt in scored[: max(0, limit)]:
            d = dict(d)
            d["score"] = score
            d["excerpt"] = excerpt
            out.append(d)
        return out

    # ---- Triage Read.AI follow-up cursor (triage-readai-followups) -------
    #
    # Each hourly triage fire that surfaces Read.AI meeting follow-ups
    # records the most recent meeting end_time_ms it included. The next
    # fire reads MAX(readai_cursor_ts) so meetings_since() only returns
    # net-new meetings (ended strictly after the last surfaced one).

    def get_triage_readai_cursor(self) -> int | None:
        """Return the highest Read.AI meeting end_time_ms (epoch ms) included
        in any prior triage post, or None if no triage has surfaced a meeting
        yet (first run → caller defaults to a 7-day lookback)."""
        with self._conn() as c:
            row = c.execute(
                "SELECT MAX(readai_cursor_ts) FROM triage_runs"
            ).fetchone()
        return row[0] if row and row[0] is not None else None

    def record_triage_run(self, ran_at: int, readai_cursor_ts: int | None) -> None:
        """Record a triage fire and the most recent meeting end_time_ms it
        surfaced. One row per fire; the cursor is read back via MAX()."""
        with self._conn() as c:
            c.execute(
                "INSERT INTO triage_runs (ran_at, readai_cursor_ts) VALUES (?, ?)",
                (ran_at, readai_cursor_ts),
            )

    # ---- Recall-summary (task-recall-summary-in-new-thread) --------------
    #
    # When topic_router matches a new DM against an open thread, bot.py
    # posts a Haiku summary of the old thread INTO the new thread and keeps
    # the conversation there. The two helpers below back the chain:
    #
    #   record_pending_recall_summary / get_pending_recall_summary /
    #   clear_pending_recall_summary  — track which summary message a later
    #     "full review" reply or :mag: reaction can match against.
    #
    #   record_thread_recall_chain / list_old_threads_for_new_thread /
    #   move_task_thread_pointer / revert_task_thread_pointer — preserve
    #     the task -> threads chain so the task row points at the current
    #     thread without losing the prior one.

    def record_pending_recall_summary(
        self,
        *,
        channel: str,
        new_thread_ts: str,
        summary_message_ts: str,
        old_channel_id: str,
        old_thread_ts: str,
        summary_text: str | None,
        now: int,
    ) -> None:
        """Stamp a row tying (channel, new_thread_ts) → the posted summary
        message + the old-thread coordinates. A fresh summary on the same
        new thread overwrites the prior one (the new summary supersedes).
        """
        if not channel or not new_thread_ts or not summary_message_ts:
            return
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO pending_recall_summaries
                  (channel, new_thread_ts, summary_message_ts,
                   old_channel_id, old_thread_ts, summary_text, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(channel, new_thread_ts) DO UPDATE SET
                    summary_message_ts = excluded.summary_message_ts,
                    old_channel_id     = excluded.old_channel_id,
                    old_thread_ts      = excluded.old_thread_ts,
                    summary_text       = excluded.summary_text,
                    created_at         = excluded.created_at
                """,
                (
                    channel, new_thread_ts, summary_message_ts,
                    old_channel_id, old_thread_ts,
                    (summary_text or "")[:4000], now,
                ),
            )

    def get_pending_recall_summary(
        self, channel: str, new_thread_ts: str,
        *, max_age_secs: int = 86400,
    ) -> dict | None:
        """Return the pending recall-summary row for this (channel, new
        thread), or None when no pending entry exists or it has aged out.

        max_age_secs defaults to 24h so an old summary message can't
        trigger a misdirected full-review run a week later. Callers can
        pass a larger window for tests.
        """
        if not channel or not new_thread_ts:
            return None
        with self._conn() as c:
            row = c.execute(
                """
                SELECT summary_message_ts, old_channel_id, old_thread_ts,
                       summary_text, created_at
                FROM pending_recall_summaries
                WHERE channel = ? AND new_thread_ts = ?
                  AND created_at > (strftime('%s','now') - ?)
                """,
                (channel, new_thread_ts, max_age_secs),
            ).fetchone()
        if not row:
            return None
        return {
            "summary_message_ts": row[0],
            "old_channel_id": row[1],
            "old_thread_ts": row[2],
            "summary_text": row[3] or "",
            "created_at": row[4],
        }

    def get_pending_recall_summary_by_message_ts(
        self, channel: str, summary_message_ts: str,
        *, max_age_secs: int = 86400,
    ) -> dict | None:
        """Look up a pending row by the summary message ts. Used by the
        reaction_added handler — a :mag: reaction on the summary message
        carries the message ts, not the new-thread ts, so we need an
        index lookup the other way."""
        if not channel or not summary_message_ts:
            return None
        with self._conn() as c:
            row = c.execute(
                """
                SELECT new_thread_ts, old_channel_id, old_thread_ts,
                       summary_text, created_at
                FROM pending_recall_summaries
                WHERE channel = ? AND summary_message_ts = ?
                  AND created_at > (strftime('%s','now') - ?)
                """,
                (channel, summary_message_ts, max_age_secs),
            ).fetchone()
        if not row:
            return None
        return {
            "new_thread_ts": row[0],
            "old_channel_id": row[1],
            "old_thread_ts": row[2],
            "summary_text": row[3] or "",
            "created_at": row[4],
        }

    def clear_pending_recall_summary(
        self, channel: str, new_thread_ts: str,
    ) -> None:
        """Drop the pending row once the override (full-review or
        respond-in-old) has been honored. Idempotent — missing row is
        a no-op."""
        if not channel or not new_thread_ts:
            return
        with self._conn() as c:
            c.execute(
                """
                DELETE FROM pending_recall_summaries
                WHERE channel = ? AND new_thread_ts = ?
                """,
                (channel, new_thread_ts),
            )

    def record_thread_recall_chain(
        self,
        *,
        old_thread_ts: str,
        new_thread_ts: str,
        old_channel_id: str | None,
        new_channel_id: str | None,
        now: int,
    ) -> None:
        """Append a (old_thread_ts → new_thread_ts) hop to the chain.

        Idempotent on the exact same hop: if a row with the same
        old/new pair already exists, no duplicate is added (avoids
        double-stamping when the same DM is reprocessed via dm-poll
        and socket-mode)."""
        if not old_thread_ts or not new_thread_ts:
            return
        with self._conn() as c:
            existing = c.execute(
                """
                SELECT 1 FROM thread_recall_history
                WHERE old_thread_ts = ? AND new_thread_ts = ?
                LIMIT 1
                """,
                (old_thread_ts, new_thread_ts),
            ).fetchone()
            if existing:
                return
            c.execute(
                """
                INSERT INTO thread_recall_history
                  (old_thread_ts, new_thread_ts,
                   old_channel_id, new_channel_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    old_thread_ts, new_thread_ts,
                    old_channel_id, new_channel_id, now,
                ),
            )

    def list_old_threads_for_new_thread(
        self, new_thread_ts: str,
    ) -> list[dict]:
        """Return every old thread that was rolled into `new_thread_ts`
        via the recall-summary path, freshest hop first."""
        if not new_thread_ts:
            return []
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT old_thread_ts, old_channel_id, created_at
                FROM thread_recall_history
                WHERE new_thread_ts = ?
                ORDER BY created_at DESC
                """,
                (new_thread_ts,),
            ).fetchall()
        return [
            {
                "old_thread_ts": r[0],
                "old_channel_id": r[1],
                "created_at": r[2],
            }
            for r in rows
        ]

    def move_task_thread_pointer(
        self,
        *,
        old_thread_ts: str,
        new_thread_ts: str,
        now: int,
    ) -> int:
        """Move every task currently anchored on `old_thread_ts` over to
        `new_thread_ts` so future matches against this task land on the
        new thread. Returns the number of task rows updated. The
        thread_recall_history chain is what preserves the old thread_ts
        — this method just updates the forward pointer."""
        if not old_thread_ts or not new_thread_ts:
            return 0
        with self._conn() as c:
            cur = c.execute(
                """
                UPDATE tasks
                SET thread_ts = ?, last_active_at = ?
                WHERE thread_ts = ?
                """,
                (new_thread_ts, now, old_thread_ts),
            )
            return cur.rowcount

    def revert_task_thread_pointer(
        self,
        *,
        from_thread_ts: str,
        to_thread_ts: str,
        now: int,
    ) -> int:
        """Mirror of move_task_thread_pointer for the "respond in old
        thread" override. Drops the recall-summary mapping back to the
        original old_thread_ts so future matches go there instead."""
        return self.move_task_thread_pointer(
            old_thread_ts=from_thread_ts,
            new_thread_ts=to_thread_ts,
            now=now,
        )

    # ------------------------------------------------------------------
    # Web Push subscriptions (ticket cross-platform-pwa-then-native)
    # ------------------------------------------------------------------
    def upsert_push_subscription(
        self,
        *,
        user_email: str,
        endpoint: str,
        p256dh: str,
        auth: str,
        ua: str | None,
        now: int,
    ) -> None:
        """Insert or refresh a Web Push subscription for `user_email`.

        Re-subscribing the same browser yields the same endpoint, so the
        unique key is the endpoint. The user_email is updated on conflict
        because in theory a previously-different user account may have
        owned the same browser session before sign-out → sign-in.
        """
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO push_subscriptions (
                    endpoint, user_email, p256dh, auth, ua,
                    created_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    user_email   = excluded.user_email,
                    p256dh       = excluded.p256dh,
                    auth         = excluded.auth,
                    ua           = excluded.ua,
                    last_seen_at = excluded.last_seen_at
                """,
                (endpoint, user_email, p256dh, auth, ua, now, now),
            )

    def list_push_subscriptions_for_user(self, user_email: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT endpoint, user_email, p256dh, auth, ua,
                       created_at, last_seen_at
                FROM push_subscriptions
                WHERE user_email = ?
                ORDER BY last_seen_at DESC
                """,
                (user_email,),
            ).fetchall()
        return [
            {
                "endpoint": r[0],
                "user_email": r[1],
                "p256dh": r[2],
                "auth": r[3],
                "ua": r[4],
                "created_at": r[5],
                "last_seen_at": r[6],
            }
            for r in rows
        ]

    def delete_push_subscription(self, endpoint: str) -> int:
        """Remove a subscription by its endpoint. Returns deleted count.

        Used when the browser unsubscribes (returned 410 Gone from the
        push service, or user-initiated revoke). Idempotent — a missing
        endpoint returns 0.
        """
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM push_subscriptions WHERE endpoint = ?",
                (endpoint,),
            )
            return cur.rowcount

    # ----- Sensitivity-gate pending approvals -----------------
    # These were duplicated earlier in the class until recently. The note
    # there claimed the two copies were byte-identical and therefore inert;
    # they were not. The earlier copy predated task_number, so it wrote
    # approvals that could not be routed back to a thread, and only Python's
    # last-binding-wins rule kept the working copy in play. The dead copy is
    # gone -- this is the one definition.

    _APPROVAL_COLS = (
        "request_id", "channel_id", "thread_ts", "requester_id", "owner_id",
        "request_text", "held_reply", "status", "created_at", "resolved_at",
        "resolved_by", "surface", "post_ctx_json", "task_number",
    )

    def create_pending_approval(
        self, *, request_id, channel_id, thread_ts, requester_id, owner_id,
        request_text, held_reply, now, surface=None, post_ctx_json=None,
        task_number=None,
    ):
        """Park a held reply awaiting owner approval. ``surface`` +
        ``post_ctx_json`` let a non-Slack surface (Teams) post it out-of-band
        after approval."""
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO pending_approvals "
                "(request_id, channel_id, thread_ts, requester_id, owner_id, "
                " request_text, held_reply, status, created_at, surface, "
                " post_ctx_json, task_number) "
                "VALUES (?,?,?,?,?,?,?,'pending',?,?,?,?)",
                (request_id, channel_id, thread_ts, requester_id, owner_id,
                 request_text, held_reply, now, surface, post_ctx_json,
                 int(task_number) if task_number is not None else None),
            )

    def get_pending_approval(self, request_id):
        with self._conn() as c:
            r = c.execute(
                f"SELECT {', '.join(self._APPROVAL_COLS)} FROM pending_approvals "
                "WHERE request_id = ?", (request_id,),
            ).fetchone()
        return dict(zip(self._APPROVAL_COLS, r)) if r else None

    def resolve_pending_approval(self, request_id, decision, resolved_by, now):
        """Flip pending -> approved|denied, single-use. Returns True only if it
        was pending (so a re-clicked magic-link is a harmless no-op)."""
        # A denied reply is never sent, so its text goes in the same statement.
        # An approved one stays until mark_approval_posted: the pollers read it
        # from here and retry a failed post.
        if decision not in ("approved", "denied"):
            raise ValueError(decision)
        with self._conn() as c:
            cur = c.execute(
                "UPDATE pending_approvals SET status=?, resolved_at=?, resolved_by=?, "
                "held_reply = CASE WHEN ? = 'denied' THEN '' ELSE held_reply END "
                "WHERE request_id=? AND status='pending'",
                (decision, now, resolved_by, decision, request_id),
            )
            return cur.rowcount > 0

    def list_resolved_unposted_approvals(self):
        """Rows the Slack channel poller still needs to act on (approved or denied,
        not yet posted to the thread)."""
        with self._conn() as c:
            rows = c.execute(
                f"SELECT {', '.join(self._APPROVAL_COLS)} FROM pending_approvals "
                "WHERE status IN ('approved','denied') ORDER BY resolved_at ASC"
            ).fetchall()
        return [dict(zip(self._APPROVAL_COLS, r)) for r in rows]

    def mark_approval_posted(self, request_id):
        with self._conn() as c:
            c.execute(
                "UPDATE pending_approvals SET status='posted', held_reply='' WHERE request_id=?",
                (request_id,),
            )

    def expire_old_pending_approvals(self, older_than_epoch):
        """Drop stale 'pending' rows whose magic-links have expired. Also
        clears the text of rows decided before decisions did that themselves.
        Returns the expired count only."""
        with self._conn() as c:
            c.execute(
                "UPDATE pending_approvals SET held_reply='' "
                "WHERE status IN ('denied','posted') AND held_reply != ''"
            )
            cur = c.execute(
                "DELETE FROM pending_approvals WHERE status='pending' AND created_at < ?",
                (older_than_epoch,),
            )
            return cur.rowcount

    # ----- Outbound email-send approvals ----------------------
    # Every outbound email reply is parked here for the super admin's Slack approval;
    # Neo never auto-sends an email. Mirrors the pending_approvals methods so
    # the same signed-token / poller patterns apply, plus a terminal "sent"
    # state once the approved email actually goes out.

    _EMAIL_SEND_COLS = (
        "request_id", "channel_id", "thread_ts", "to_json", "cc_json",
        "bcc_json", "subject", "body", "reply_message_id", "web_link",
        "requester", "owner", "status", "created_at", "resolved_at",
        "resolved_by", "sent_at",
    )

    @staticmethod
    def _row_to_email_send(row):
        import json as _json
        rec = dict(zip(Store._EMAIL_SEND_COLS, row))
        # Decode the JSON address columns to plain lists for callers.
        for k in ("to_json", "cc_json", "bcc_json"):
            try:
                rec[k[:-5]] = _json.loads(rec.get(k) or "[]")
            except Exception:
                rec[k[:-5]] = []
        return rec

    def create_pending_email_send(
        self, *, request_id, channel_id, thread_ts, to, cc, bcc, subject,
        body, reply_message_id, web_link, requester, owner, now,
    ):
        """Park an outbound email reply awaiting the super admin's approval. ``to``/``cc``/
        ``bcc`` are lists; stored as JSON. Returns nothing (single source of
        truth is the row, fetched via get_pending_email_send)."""
        import json as _json
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO pending_email_sends "
                "(request_id, channel_id, thread_ts, to_json, cc_json, bcc_json, "
                " subject, body, reply_message_id, web_link, requester, owner, "
                " status, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'pending',?)",
                (request_id, channel_id, thread_ts,
                 _json.dumps(to or []), _json.dumps(cc or []),
                 _json.dumps(bcc or []), subject, body, reply_message_id,
                 web_link, requester, owner, now),
            )

    def get_pending_email_send(self, request_id):
        with self._conn() as c:
            r = c.execute(
                f"SELECT {', '.join(self._EMAIL_SEND_COLS)} "
                "FROM pending_email_sends WHERE request_id = ?", (request_id,),
            ).fetchone()
        return self._row_to_email_send(r) if r else None

    def resolve_pending_email_send(self, request_id, decision, resolved_by, now):
        """Flip pending -> approved|denied, single-use. Returns True only if it
        was pending (so a re-clicked magic-link is a harmless no-op)."""
        if decision not in ("approved", "denied"):
            raise ValueError(decision)
        with self._conn() as c:
            cur = c.execute(
                "UPDATE pending_email_sends SET status=?, resolved_at=?, "
                "resolved_by=? WHERE request_id=? AND status='pending'",
                (decision, now, resolved_by, request_id),
            )
            return cur.rowcount > 0

    def list_resolved_unsent_email_sends(self):
        """Rows the email-send poller still needs to act on: approved (need to
        send) or denied (need to post the 'discarded' note)."""
        with self._conn() as c:
            rows = c.execute(
                f"SELECT {', '.join(self._EMAIL_SEND_COLS)} "
                "FROM pending_email_sends WHERE status IN ('approved','denied') "
                "ORDER BY resolved_at ASC"
            ).fetchall()
        return [self._row_to_email_send(r) for r in rows]

    def mark_email_send_sent(self, request_id, now):
        """Terminal: the approved email actually went out."""
        with self._conn() as c:
            c.execute(
                "UPDATE pending_email_sends SET status='sent', sent_at=? "
                "WHERE request_id=?",
                (now, request_id),
            )

    def mark_email_send_discarded(self, request_id):
        """Terminal: a denied email reply was discarded (note posted)."""
        with self._conn() as c:
            c.execute(
                "UPDATE pending_email_sends SET status='discarded' "
                "WHERE request_id=?",
                (request_id,),
            )

    def expire_old_pending_email_sends(self, older_than_epoch):
        """Drop stale 'pending' rows whose magic-links have expired."""
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM pending_email_sends WHERE status='pending' "
                "AND created_at < ?",
                (older_than_epoch,),
            )
            return cur.rowcount

    # ----- Self-improvement change requests -------------------

    _CHANGE_COLS = (
        "request_id", "requester_id", "channel_id", "thread_ts", "summary",
        "details", "status", "diff", "result", "created_at", "updated_at",
    )

    def create_change_request(
        self, *, request_id, requester_id, channel_id, thread_ts, summary,
        details, now, turn_limit=None,
    ) -> bool:
        """``turn_limit``: set when a turn files it. True while fewer than that
        many of this person's requests came from a turn in the last hour. The
        count and the insert are one step, for every process on this file."""
        by = None if turn_limit is None else "turn"
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            before = c.execute(
                "SELECT COUNT(*) FROM change_requests WHERE requester_id = ? "
                "AND filed_by = 'turn' AND created_at > ?",
                (requester_id, int(now) - 3600)).fetchone()[0] if by else 0
            c.execute(
                "INSERT OR REPLACE INTO change_requests "
                "(request_id, requester_id, channel_id, thread_ts, summary, "
                " details, status, created_at, updated_at, filed_by) "
                "VALUES (?,?,?,?,?,?,'filed',?,?,?)",
                (request_id, requester_id, channel_id, thread_ts, summary,
                 details, now, now, by),
            )
            c.execute("COMMIT")
        return by is None or before < turn_limit

    def get_change_request(self, request_id):
        with self._conn() as c:
            r = c.execute(
                f"SELECT {', '.join(self._CHANGE_COLS)} FROM change_requests "
                "WHERE request_id = ?", (request_id,),
            ).fetchone()
        return dict(zip(self._CHANGE_COLS, r)) if r else None

    def list_change_requests(self, status=None, requester=None):
        q = f"SELECT {', '.join(self._CHANGE_COLS)} FROM change_requests"
        where, args = [], []
        if status:
            where.append("status = ?"); args.append(status)
        if requester:
            where.append("requester_id = ?"); args.append(requester)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY created_at ASC"
        args = tuple(args)
        with self._conn() as c:
            rows = c.execute(q, args).fetchall()
        return [dict(zip(self._CHANGE_COLS, r)) for r in rows]

    def update_change_request(self, request_id, *, status=None, diff=None,
                              result=None, now=None):
        sets, args = [], []
        if status is not None:
            sets.append("status = ?"); args.append(status)
        if diff is not None:
            sets.append("diff = ?"); args.append(diff)
        if result is not None:
            sets.append("result = ?"); args.append(result)
        sets.append("updated_at = ?"); args.append(now or int(__import__("time").time()))
        args.append(request_id)
        with self._conn() as c:
            c.execute(
                f"UPDATE change_requests SET {', '.join(sets)} WHERE request_id = ?",
                args,
            )

    # ---- Thread-as-task surface (echo-object-architecture) -------
    #
    # The web app's unified /tasks view treats every bot DM / shared_channel
    # thread as a Task row alongside ClickUp tickets, Read.AI follow-ups,
    # and calendar action items. This method returns the raw thread rows
    # the unified view paints as "source=slack" entries.

    def list_thread_tasks(
        self, *, limit: int = 50, max_age_secs: int = 14 * 86400,
    ) -> list[dict]:
        """Return recent threads usable as task entries.

        Returns the freshest threads (by last_seen_at) within max_age_secs,
        regardless of user — the web app is single-tenant (owner decision). The unified
        tasks view labels each row source=slack and renders the topic
        summary (or a "thread <ts>" stub when none was persisted yet).
        """
        with self._conn() as c:
            rows = c.execute(
                """
                SELECT thread_ts, channel_id, user_id, last_seen_at,
                       last_topic_summary, msg_count, thread_kind
                FROM threads
                WHERE thread_kind IN ('echo_dm', 'shared_channel', 'mpim')
                  AND last_seen_at > (strftime('%s','now') - ?)
                ORDER BY last_seen_at DESC
                LIMIT ?
                """,
                (max_age_secs, limit),
            ).fetchall()
        return [
            {
                "thread_ts": r[0],
                "channel_id": r[1],
                "user_id": r[2],
                "last_seen_at": r[3],
                "last_topic_summary": r[4],
                "msg_count": r[5],
                "thread_kind": r[6],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Web app canonical thread (ticket task-chat-detail-view)
    # ------------------------------------------------------------------
    #
    # The /tasks/<n> chat detail view treats the web app as the canonical
    # surface for a task's conversation. Voice transcripts, Slack DM
    # replies, triage hits, and direct web composer posts all land
    # here with their source tagged so the detail view can render every
    # surface in one time-ordered thread. Tool calls and drafts are
    # first-class rows so the renderer can collapse them by default and
    # show inline Send/Edit/Cancel buttons.

    def append_vulcan_message(
        self,
        *,
        task_number: int,
        author: str,
        source: str,
        body: str = "",
        kind: str = "message",
        tool_name: str | None = None,
        tool_args_json: str | None = None,
        tool_output: str | None = None,
        draft_id: str | None = None,
        draft_meta_json: str | None = None,
        action_id: str | None = None,
        turn_tools: str | None = None,
        principal: str | None = None,
        audience: str | None = None,
        now: int,
    ) -> int:
        """Append one row to the task's canonical web thread. Returns
        the auto-incremented row id so the caller (typically the polling
        endpoint) can use it as the cursor for subsequent fetches.

        ``turn_tools`` is a JSON array of app keys Neo used on THIS turn
        (for the per-reply tools footer); None for user rows / tool rows.
        """
        with self._conn() as c:
            cur = c.execute(
                """
                INSERT INTO vulcan_thread_messages
                  (task_number, author, source, kind, body,
                   tool_name, tool_args_json, tool_output,
                   draft_id, draft_meta_json, action_id,
                   turn_tools, principal, audience, confirmed, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    task_number, author, source, kind, body or "",
                    tool_name, tool_args_json, tool_output,
                    draft_id, draft_meta_json, action_id, turn_tools,
                    _norm_principal(principal), _norm_principal(audience), now,
                ),
            )
            return int(cur.lastrowid)

    def _task_number_for_message(self, msg_id: int, *, conn=None) -> int | None:
        """Owning task of one thread row. Private on purpose: it exists so
        ScopedStore can gate the two message-id-keyed writers below, and a
        public "whose message is this" probe is exactly what we are closing."""
        with self._use(conn) as c:
            row = c.execute(
                "SELECT task_number FROM vulcan_thread_messages WHERE id = ?",
                (msg_id,),
            ).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def set_message_turn_tools(self, msg_id: int, turn_tools_json: str) -> None:
        """Stamp the per-reply tools footer onto an existing message row —
        used by multi-message turns, where the prose streamed out before the
        [TOOLS:] trailer arrived."""
        with self._conn() as c:
            c.execute(
                "UPDATE vulcan_thread_messages SET turn_tools = ? WHERE id = ?",
                (turn_tools_json or None, int(msg_id)),
            )

    def update_vulcan_message_body(self, msg_id: int, body: str) -> None:
        """Rewrite one thread row's body in place (live-progress notes edit
        their single status message instead of appending a log)."""
        with self._conn() as c:
            c.execute(
                "UPDATE vulcan_thread_messages SET body = ? WHERE id = ?",
                (body or "", int(msg_id)),
            )

    # -- live-progress notes: one rewritable status message per run ---------

    def get_progress_note(self, task_number: int) -> dict | None:
        with self._conn() as c:
            row = c.execute(
                "SELECT task_number, started_at, vulcan_msg_id, slack_channel,"
                " slack_ts, teams_activity_id, updated_at"
                " FROM progress_notes WHERE task_number = ?",
                (task_number,),
            ).fetchone()
        if not row:
            return None
        return {
            "task_number": row[0], "started_at": row[1],
            "vulcan_msg_id": row[2], "slack_channel": row[3],
            "slack_ts": row[4], "teams_activity_id": row[5],
            "updated_at": row[6],
        }

    def set_progress_note(
        self, task_number: int, *, started_at: int,
        vulcan_msg_id: int | None = None, slack_channel: str | None = None,
        slack_ts: str | None = None, teams_activity_id: str | None = None,
        now: int,
    ) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO progress_notes (task_number, started_at,"
                " vulcan_msg_id, slack_channel, slack_ts, teams_activity_id,"
                " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(task_number) DO UPDATE SET started_at=excluded.started_at,"
                " vulcan_msg_id=excluded.vulcan_msg_id,"
                " slack_channel=excluded.slack_channel, slack_ts=excluded.slack_ts,"
                " teams_activity_id=excluded.teams_activity_id,"
                " updated_at=excluded.updated_at",
                (task_number, started_at, vulcan_msg_id, slack_channel,
                 slack_ts, teams_activity_id, now),
            )

    def touch_progress_note(self, task_number: int, now: int) -> None:
        with self._conn() as c:
            c.execute(
                "UPDATE progress_notes SET updated_at = ? WHERE task_number = ?",
                (now, task_number),
            )

    def clear_progress_note(self, task_number: int) -> None:
        with self._conn() as c:
            c.execute(
                "DELETE FROM progress_notes WHERE task_number = ?",
                (task_number,),
            )

    # -- live preview: scrubbed streaming text for the running turn ----------

    def set_live_preview(
        self, task_number: int, body: str, *, started_at: int, now: int,
    ) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO live_previews (task_number, body, started_at,"
                " updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(task_number) DO UPDATE SET body=excluded.body,"
                " started_at=excluded.started_at, updated_at=excluded.updated_at",
                (task_number, body or "", started_at, now),
            )

    def get_live_preview(self, task_number: int, *, conn=None) -> dict | None:
        with self._use(conn) as c:
            row = c.execute(
                "SELECT task_number, body, started_at, updated_at"
                " FROM live_previews WHERE task_number = ?",
                (task_number,),
            ).fetchone()
        if not row:
            return None
        return {
            "task_number": row[0], "body": row[1],
            "started_at": row[2], "updated_at": row[3],
        }

    def clear_live_preview(self, task_number: int) -> None:
        with self._conn() as c:
            c.execute(
                "DELETE FROM live_previews WHERE task_number = ?",
                (task_number,),
            )

    _VULCAN_MSG_COLS = """id, task_number, author, source, kind, body,
                       tool_name, tool_args_json, tool_output,
                       draft_id, draft_meta_json, action_id,
                       confirmed, created_at, turn_tools,
                       principal, audience"""

    @staticmethod
    def _vulcan_msg_dict(r) -> dict:
        return {
            "id": r[0], "task_number": r[1], "author": r[2],
            "source": r[3], "kind": r[4], "body": r[5],
            "tool_name": r[6], "tool_args_json": r[7],
            "tool_output": r[8], "draft_id": r[9],
            "draft_meta_json": r[10], "action_id": r[11],
            "confirmed": bool(r[12]), "created_at": r[13],
            "turn_tools": r[14],
            "principal": r[15] if len(r) > 15 else None,
            "audience": r[16] if len(r) > 16 else None,
        }

    def list_vulcan_messages(
        self,
        task_number: int,
        *,
        since_id: int = 0,
        conn=None,
    ) -> list[dict]:
        """Return rows for `task_number` with id > since_id, oldest first.

        The detail view fetches everything with since_id=0; the polling
        endpoint passes the client's last-seen id to get just the tail.
        """
        with self._use(conn) as c:
            rows = c.execute(
                f"""
                SELECT {self._VULCAN_MSG_COLS}
                FROM vulcan_thread_messages
                WHERE task_number = ? AND id > ?
                ORDER BY created_at ASC, id ASC
                """,
                (task_number, since_id),
            ).fetchall()
        return [self._vulcan_msg_dict(r) for r in rows]

    # BOUNDED READS: opening a 5,700-row thread with
    # ?tail=60 loaded, dict-built and then discarded every row (~50 ms of
    # SQLite + Python per open, more per scroll-back page and per live poll).
    # These return exactly the rows the old full-read-then-slice produced:
    # same columns, same (created_at, id) order — NOT id order, the two
    # disagree on real threads — just without reading the rest.

    def list_vulcan_messages_tail(
        self,
        task_number: int,
        limit: int,
        *,
        before_id: int = 0,
    ) -> list[dict]:
        """The newest ``limit`` non-progress rows (optionally only rows with
        id < before_id), oldest first. Equal to
        ``[m for m in list_vulcan_messages(n) if kind != 'progress'
        (and id < before_id)][-limit:]``."""
        limit = max(0, int(limit))
        if not limit:
            return []
        where = "task_number = ? AND COALESCE(kind, '') != 'progress'"
        params: list = [task_number]
        if before_id and int(before_id) > 0:
            where += " AND id < ?"
            params.append(int(before_id))
        with self._conn() as c:
            rows = c.execute(
                f"SELECT {self._VULCAN_MSG_COLS} FROM vulcan_thread_messages "
                f"WHERE {where} ORDER BY created_at DESC, id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        return [self._vulcan_msg_dict(r) for r in reversed(rows)]

    def list_vulcan_messages_of_kinds(
        self, task_number: int, kinds,
    ) -> list[dict]:
        """Every row whose kind is in ``kinds``, oldest first (created_at, id).
        Equal to ``[m for m in list_vulcan_messages(n) if kind in kinds]``."""
        kinds = [k for k in (kinds or ()) if k]
        if not kinds:
            return []
        marks = ",".join("?" * len(kinds))
        with self._conn() as c:
            rows = c.execute(
                f"SELECT {self._VULCAN_MSG_COLS} FROM vulcan_thread_messages "
                f"WHERE task_number = ? AND kind IN ({marks}) "
                f"ORDER BY created_at ASC, id ASC",
                (task_number, *kinds),
            ).fetchall()
        return [self._vulcan_msg_dict(r) for r in rows]

    def newest_vulcan_message(
        self, task_number: int, *, kind: str, author: str | None = None,
        conn=None,
    ) -> dict | None:
        """The newest row (by created_at, id) of ``kind`` — optionally also
        by ``author``, case-insensitive — or None. Equal to the first match of
        ``reversed(list_vulcan_messages(n))``."""
        where = "task_number = ? AND kind = ?"
        params: list = [task_number, kind]
        if author is not None:
            where += " AND lower(author) = ?"
            params.append(author.lower())
        with self._use(conn) as c:
            r = c.execute(
                f"SELECT {self._VULCAN_MSG_COLS} FROM vulcan_thread_messages "
                f"WHERE {where} ORDER BY created_at DESC, id DESC LIMIT 1",
                params,
            ).fetchone()
        return self._vulcan_msg_dict(r) if r else None

    def newest_vulcan_card(
        self, task_number: int, card_id: str, *, kinds, conn=None,
    ) -> dict | None:
        """The newest row (by created_at, id) whose kind is in ``kinds`` and
        whose card identity -- ``draft_id`` when set, else ``action_id`` --
        equals ``card_id``. Equal to the LAST row of
        ``[m for m in list_vulcan_messages(n) if m["kind"] in kinds and
        (m["draft_id"] or m["action_id"]) == card_id]``.

        WHY: GET /api/pins found each pinned card by
        reading and dict-building the WHOLE thread (up to 5,800 rows) to keep
        one. Two indexed arms (idx_vulcan_msg_draft, idx_vulcan_msg_action),
        disjoint by construction, and LIMIT 1."""
        kinds = [k for k in (kinds or ()) if k]
        card_id = "" if card_id is None else str(card_id)
        if not kinds or not card_id:
            return None
        marks = ",".join("?" * len(kinds))
        with self._use(conn) as c:
            r = c.execute(
                f"SELECT * FROM ("
                f" SELECT {self._VULCAN_MSG_COLS} FROM vulcan_thread_messages"
                f" WHERE task_number = ? AND draft_id = ? AND kind IN ({marks})"
                f" UNION ALL"
                f" SELECT {self._VULCAN_MSG_COLS} FROM vulcan_thread_messages"
                f" WHERE task_number = ? AND action_id = ?"
                f" AND (draft_id IS NULL OR draft_id = '') AND kind IN ({marks})"
                f") ORDER BY created_at DESC, id DESC LIMIT 1",
                (task_number, card_id, *kinds, task_number, card_id, *kinds),
            ).fetchone()
        return self._vulcan_msg_dict(r) if r else None

    def vulcan_message_in_task(
        self, task_number: int, message_id: int, *, kinds, conn=None,
    ) -> dict | None:
        """Row ``message_id`` of ``task_number`` when its kind is in
        ``kinds``, else None. One primary-key lookup."""
        kinds = [k for k in (kinds or ()) if k]
        if not kinds:
            return None
        marks = ",".join("?" * len(kinds))
        with self._use(conn) as c:
            r = c.execute(
                f"SELECT {self._VULCAN_MSG_COLS} FROM vulcan_thread_messages"
                f" WHERE id = ? AND task_number = ? AND kind IN ({marks})",
                (int(message_id), task_number, *kinds),
            ).fetchone()
        return self._vulcan_msg_dict(r) if r else None

    # ---- Message reactions (the emoji tapback) ---------------------------
    #
    # Task-scoped, not user-scoped: the routes gate access the way the message
    # routes do (get_task + _can_access) and then call these on the unwrapped
    # BASE store, exactly as they do for list_vulcan_messages /
    # append_vulcan_message. Those two are ALSO overridden on ScopedStore, and
    # so are these: a reaction row carries the reactor's EMAIL, so a scoped
    # caller must never read one out of a task it cannot see. See
    # ScopedStore.toggle_reaction and friends.

    def toggle_reaction(
        self, *, message_id: int, task_number: int, reactor: str, emoji: str,
        now: int,
    ) -> tuple[bool, list[dict]]:
        """Add the (message_id, reactor, emoji) reaction if absent, else
        remove it. Returns (added, aggregated reactions for this message)."""
        reactor = (reactor or "").strip().lower()
        with self._conn() as c:
            existing = c.execute(
                "SELECT id FROM message_reactions "
                "WHERE message_id = ? AND reactor = ? AND emoji = ?",
                (message_id, reactor, emoji),
            ).fetchone()
            if existing:
                c.execute("DELETE FROM message_reactions WHERE id = ?", (existing[0],))
                added = False
            else:
                c.execute(
                    "INSERT INTO message_reactions "
                    "(message_id, task_number, reactor, emoji, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (message_id, task_number, reactor, emoji, int(now)),
                )
                added = True
        return added, self.get_reactions_for_messages([message_id]).get(message_id, [])

    def get_reactions_for_messages(
        self, message_ids: list[int], *, task_number: int | None = None,
        conn=None,
    ) -> dict[int, list[dict]]:
        """Aggregated {message_id: [{emoji, count, reactors}, ...]}, in the
        order each emoji was first used on that message.

        Pass ``task_number`` whenever the caller has one: message ids arrive
        from the client, so without it a viewer of task A can ask for a
        message id belonging to task B and learn who reacted to it (the rows
        carry reactor emails). The batch-refresh route passes it."""
        ids = [int(i) for i in message_ids]
        if not ids:
            return {}
        with self._use(conn) as c:
            placeholders = ",".join("?" for _ in ids)
            where = f"message_id IN ({placeholders})"
            params: tuple = tuple(ids)
            if task_number is not None:
                where += " AND task_number = ?"
                params = params + (int(task_number),)
            rows = c.execute(
                f"SELECT message_id, emoji, reactor FROM message_reactions "
                f"WHERE {where} ORDER BY id ASC",
                params,
            ).fetchall()
        grouped: dict[int, dict[str, list[str]]] = {}
        for mid, emoji, reactor in rows:
            grouped.setdefault(mid, {}).setdefault(emoji, []).append(reactor)
        return {
            mid: [{"emoji": e, "count": len(reactors), "reactors": reactors}
                  for e, reactors in emojis.items()]
            for mid, emojis in grouped.items()
        }

    def add_reaction(
        self, *, message_id: int, task_number: int, reactor: str, emoji: str,
        now: int,
    ) -> bool:
        """ADD-only twin of toggle_reaction, for Neo's own reactions
        (neo/core/quick_react): re-adding an emoji that is already there is a
        no-op, never a removal. True when a row was inserted."""
        reactor = (reactor or "").strip().lower()
        with self._conn() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO message_reactions "
                "(message_id, task_number, reactor, emoji, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (int(message_id), int(task_number), reactor, emoji, int(now)),
            )
            return bool(cur.rowcount)

    def get_vulcan_message(self, message_id: int) -> dict | None:
        """One thread row by id (task_number, author, kind, body, created_at)."""
        with self._conn() as c:
            r = c.execute(
                "SELECT id, task_number, author, kind, body, created_at "
                "FROM vulcan_thread_messages WHERE id = ?",
                (int(message_id),),
            ).fetchone()
        if not r:
            return None
        return {"id": r[0], "task_number": r[1], "author": r[2],
                "kind": r[3], "body": r[4], "created_at": r[5]}

    def list_task_reactions_since(
        self, task_number: int, since_ts: int, *,
        exclude_reactor: str | None = None, limit: int = 20,
    ) -> list[dict]:
        """Reactions standing on this task's messages that were added after
        ``since_ts``, oldest first, each joined to the message it sits on.
        Feeds the next turn's prompt (quick_react.reactions_digest)."""
        where = "r.task_number = ? AND r.created_at > ?"
        params: list = [int(task_number), int(since_ts)]
        if exclude_reactor:
            where += " AND r.reactor != ?"
            params.append(exclude_reactor.strip().lower())
        with self._conn() as c:
            rows = c.execute(
                "SELECT r.message_id, r.reactor, r.emoji, r.created_at, "
                "       m.author, m.body "
                "FROM message_reactions r "
                "JOIN vulcan_thread_messages m ON m.id = r.message_id "
                f"WHERE {where} ORDER BY r.id ASC LIMIT ?",
                (*params, int(limit)),
            ).fetchall()
        return [
            {"message_id": r[0], "reactor": r[1], "emoji": r[2],
             "created_at": r[3], "message_author": (r[4] or "").strip().lower(),
             "message_body": r[5] or ""}
            for r in rows
        ]

    def reactions_version(self, task_number: int, *, conn=None) -> int:
        """Monotonic counter (the max reaction row id for this task) a poller
        can compare turn-to-turn to notice a reaction changed on a message
        it already has, which a plain since-id message poll never re-sends
        (toggling a reaction writes no vulcan_thread_messages row)."""
        with self._use(conn) as c:
            row = c.execute(
                "SELECT COALESCE(MAX(id), 0) FROM message_reactions "
                "WHERE task_number = ?",
                (task_number,),
            ).fetchone()
        return int(row[0]) if row else 0

    # ---- Message edits ----------------------------------------
    #
    # Task-scoped like reactions: the route gates with get_task + _can_access
    # and the author check; ScopedStore overrides these too (an edit row holds
    # message text and the editor's email).

    def edit_vulcan_message(
        self, *, message_id: int, task_number: int, editor: str,
        new_body: str, material: bool = False, now: int,
    ) -> dict | None:
        """Replace one message's body and keep what it replaced. Returns the
        edit row ({id, message_id, old_body, new_body, edited_at, ...}), or
        None when the row is missing / belongs to another task / is not a
        plain message, or the text did not change. Authorship is the
        caller's gate (the route); this only refuses rows that are not
        editable at all."""
        editor = (editor or "").strip().lower()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                "SELECT task_number, kind, body FROM vulcan_thread_messages "
                "WHERE id = ?", (int(message_id),),
            ).fetchone()
            if (not row or int(row[0]) != int(task_number)
                    or (row[1] or "message") != "message"):
                c.execute("ROLLBACK")
                return None
            old_body = row[2] or ""
            if old_body == (new_body or ""):
                c.execute("ROLLBACK")
                return None
            c.execute(
                "UPDATE vulcan_thread_messages SET body = ? WHERE id = ?",
                (new_body or "", int(message_id)),
            )
            cur = c.execute(
                "INSERT INTO message_edits (message_id, task_number, editor, "
                "old_body, new_body, edited_at, material) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (int(message_id), int(task_number), editor, old_body,
                 new_body or "", int(now), 1 if material else 0),
            )
            edit_id = int(cur.lastrowid)
            c.execute("COMMIT")
        return {"id": edit_id, "message_id": int(message_id),
                "task_number": int(task_number), "editor": editor,
                "old_body": old_body, "new_body": new_body or "",
                "edited_at": int(now), "material": bool(material)}

    def get_message_edits(
        self, message_ids: list[int], *, task_number: int,
        conn=None,
    ) -> dict[int, list[dict]]:
        """{message_id: [edit rows oldest first]} for the ids that have any.
        ``task_number`` is required: ids come from the client."""
        ids = [int(i) for i in message_ids or []]
        if not ids:
            return {}
        with self._use(conn) as c:
            rows = c.execute(
                "SELECT id, message_id, editor, old_body, new_body, edited_at "
                "FROM message_edits WHERE task_number = ? AND message_id IN "
                f"({','.join('?' for _ in ids)}) ORDER BY id ASC",
                (int(task_number), *ids),
            ).fetchall()
        out: dict[int, list[dict]] = {}
        for r in rows:
            out.setdefault(int(r[1]), []).append(
                {"id": r[0], "message_id": r[1], "editor": r[2],
                 "old_body": r[3], "new_body": r[4], "edited_at": r[5]})
        return out

    def edits_version(self, task_number: int, *, conn=None) -> int:
        """MAX(edit id) for this task — the poll's signal that a message the
        client already holds changed text (an edit writes no new row)."""
        with self._use(conn) as c:
            row = c.execute(
                "SELECT COALESCE(MAX(id), 0) FROM message_edits "
                "WHERE task_number = ?", (int(task_number),),
            ).fetchone()
        return int(row[0]) if row else 0

    def edit_note_pending(self, edit_id: int, *, task_number: int) -> bool:
        """True while Neo has not been told about this edit yet."""
        with self._conn() as c:
            row = c.execute(
                "SELECT note_consumed_at IS NULL FROM message_edits "
                "WHERE id = ? AND task_number = ?",
                (int(edit_id), int(task_number)),
            ).fetchone()
        return bool(row and row[0])

    def take_pending_edit_notes(self, task_number: int, *, now: int,
                                limit: int = 20) -> list[dict]:
        """Claim every edit Neo has not been told about yet, oldest first,
        joined to the message's created_at and author. Claiming stamps
        note_consumed_at in the same statement (RETURNING), so two turns
        racing on one task never both receive the note."""
        with self._conn() as c:
            claimed = c.execute(
                "UPDATE message_edits SET note_consumed_at = ? "
                "WHERE id IN (SELECT id FROM message_edits WHERE task_number = ? "
                "AND note_consumed_at IS NULL ORDER BY id ASC LIMIT ?) "
                "RETURNING id",
                (int(now), int(task_number), int(limit)),
            ).fetchall()
            ids = [int(r[0]) for r in claimed]
            if not ids:
                return []
            rows = c.execute(
                "SELECT e.id, e.message_id, e.editor, e.old_body, e.new_body, "
                "       e.edited_at, e.material, m.created_at, m.author "
                "FROM message_edits e "
                "LEFT JOIN vulcan_thread_messages m ON m.id = e.message_id "
                f"WHERE e.id IN ({','.join('?' for _ in ids)}) ORDER BY e.id ASC",
                tuple(ids),
            ).fetchall()
        return [
            {"id": r[0], "message_id": r[1], "editor": r[2], "old_body": r[3],
             "new_body": r[4], "edited_at": r[5], "material": bool(r[6]),
             "created_at": r[7] or r[5], "author": (r[8] or "").lower()}
            for r in rows
        ]

    # ---- Message feedback (the thumbs-up/down debugging widget) -----------
    #
    # Same access model as reactions: the routes gate with get_task +
    # _can_access and call the unwrapped base; ScopedStore overrides hold for
    # any later caller that reaches these through a per-user view (a feedback
    # row carries the rater's EMAIL and a snapshot of Neo's reply).

    _FEEDBACK_SNAPSHOT_MAX = 4000  # chars of rated text kept for the reviewer

    def set_message_feedback(
        self, *, rater: str, verdict: str | None, now: int,
        message_id: int | None = None, task_number: int | None = None,
        comment: str | None = None, channel: str = "web",
        slack_channel: str | None = None, slack_ts: str | None = None,
        snapshot: str | None = None, toggle: bool = True,
        clear_only_verdict: str | None = None,
    ) -> dict | None:
        """Record (or clear) one rater's thumbs verdict on one Neo message.

        Web rows key on ``message_id``; Slack rows key on
        ``(slack_channel, slack_ts)``. With ``toggle=True`` (the web button)
        repeating the stored verdict clears it; with ``toggle=False`` (the
        Slack reaction path) the same verdict is an idempotent re-set, so a
        duplicate socket+poll delivery can't un-record a vote.
        ``verdict=None`` always clears. Returns the row now standing for this
        (message, rater) — {rater, verdict, comment} — or None when cleared.
        """
        rater = (rater or "").strip().lower()
        if message_id is not None:
            key_where, key_params = "message_id = ?", (int(message_id),)
        elif slack_channel and slack_ts:
            key_where = "slack_channel = ? AND slack_ts = ?"
            key_params = (slack_channel, slack_ts)
        else:
            raise ValueError("set_message_feedback needs message_id or slack keys")
        if verdict is not None and verdict not in ("up", "down"):
            raise ValueError(f"bad feedback verdict: {verdict!r}")

        snap = snapshot
        if snap is None and message_id is not None:
            with self._conn() as c:
                row = c.execute(
                    "SELECT body FROM vulcan_thread_messages WHERE id = ?",
                    (int(message_id),),
                ).fetchone()
            snap = (row[0] or "") if row else ""
        snap = (snap or "")[: self._FEEDBACK_SNAPSHOT_MAX]

        with self._conn() as c:
            existing = c.execute(
                f"SELECT id, verdict FROM message_feedback "
                f"WHERE {key_where} AND rater = ?",
                key_params + (rater,),
            ).fetchone()
            if verdict is None or (
                toggle and existing and existing[1] == verdict
                and comment is None
            ):
                # clear_only_verdict: the Slack remove path — un-reacting 👍
                # must not erase a vote that a later 👎 already replaced.
                if existing and (
                    clear_only_verdict is None
                    or existing[1] == clear_only_verdict
                ):
                    c.execute("DELETE FROM message_feedback WHERE id = ?",
                              (existing[0],))
                return None
            if existing:
                c.execute(
                    "UPDATE message_feedback SET verdict = ?, "
                    "comment = COALESCE(?, comment), updated_at = ? "
                    "WHERE id = ?",
                    (verdict, comment, int(now), existing[0]),
                )
            else:
                c.execute(
                    "INSERT INTO message_feedback "
                    "(message_id, task_number, rater, verdict, comment, channel,"
                    " slack_channel, slack_ts, message_snapshot, created_at,"
                    " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (message_id, task_number, rater, verdict, comment or "",
                     channel, slack_channel, slack_ts, snap, int(now), int(now)),
                )
        return {"rater": rater, "verdict": verdict, "comment": comment or ""}

    def get_feedback_for_messages(
        self, message_ids: list[int], *, task_number: int | None = None,
        conn=None,
    ) -> dict[int, list[dict]]:
        """{message_id: [{rater, verdict}, ...]} for web-keyed rows. Pass
        ``task_number`` whenever the caller has one — ids arrive from the
        client, so without it a viewer of task A could probe who rated a
        message in task B (same shape as get_reactions_for_messages)."""
        ids = [int(i) for i in message_ids]
        if not ids:
            return {}
        with self._use(conn) as c:
            placeholders = ",".join("?" for _ in ids)
            where = f"message_id IN ({placeholders})"
            params: tuple = tuple(ids)
            if task_number is not None:
                where += " AND task_number = ?"
                params = params + (int(task_number),)
            rows = c.execute(
                f"SELECT message_id, rater, verdict FROM message_feedback "
                f"WHERE {where} ORDER BY id ASC",
                params,
            ).fetchall()
        out: dict[int, list[dict]] = {}
        for mid, rater, verdict in rows:
            out.setdefault(int(mid), []).append(
                {"rater": rater, "verdict": verdict})
        return out

    def list_message_feedback(
        self, *, rater: str | None = None, task_number: int | None = None,
        since: int | None = None, limit: int = 200,
    ) -> list[dict]:
        """Recent feedback rows, newest first — the debugging/review feed
        (and what the planned weekly feedback-reviewer bot will consume)."""
        where, params = ["1=1"], []
        if rater:
            where.append("rater = ?")
            params.append((rater or "").strip().lower())
        if task_number is not None:
            where.append("task_number = ?")
            params.append(int(task_number))
        if since is not None:
            where.append("created_at >= ?")
            params.append(int(since))
        with self._conn() as c:
            rows = c.execute(
                "SELECT id, message_id, task_number, rater, verdict, comment,"
                " channel, slack_channel, slack_ts, message_snapshot,"
                " created_at, updated_at FROM message_feedback "
                f"WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",
                (*params, max(1, min(int(limit), 1000))),
            ).fetchall()
        cols = ("id", "message_id", "task_number", "rater", "verdict",
                "comment", "channel", "slack_channel", "slack_ts",
                "message_snapshot", "created_at", "updated_at")
        return [dict(zip(cols, r)) for r in rows]

    _EMOJI_USAGE_TRACKED = 30  # prune beyond this so one user's spree can't bloat settings

    def bump_emoji_usage(self, user_email: str | None, emoji: str, *, now: int) -> None:
        """Record a use of `emoji` for the per-account 'frequently used' row.
        Read-modify-write directly on settings_json (bypassing the generic
        set_user_settings allowlist path — see its emoji_usage branch)."""
        import json
        if not user_email or not emoji:
            return
        email = user_email.strip().lower()
        settings = self.get_user_settings(email)
        usage = settings.get("emoji_usage")
        if not isinstance(usage, dict):
            usage = {}
        entry = usage.get(emoji)
        count = int(entry.get("count", 0)) + 1 if isinstance(entry, dict) else 1
        usage[emoji] = {"count": count, "last_used": int(now)}
        if len(usage) > self._EMOJI_USAGE_TRACKED:
            # Prune the least-used (ties broken by staleness) down to the cap.
            ordered = sorted(
                usage.items(),
                key=lambda kv: (kv[1].get("count", 0), kv[1].get("last_used", 0)),
                reverse=True,
            )
            usage = dict(ordered[: self._EMOJI_USAGE_TRACKED])
        settings["emoji_usage"] = usage
        with self._conn() as c:
            c.execute(
                "INSERT INTO user_settings (user_email, settings_json, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(user_email) DO UPDATE SET "
                "settings_json = excluded.settings_json, updated_at = excluded.updated_at",
                (email, json.dumps(settings), int(now)),
            )

    def set_voice_debug_recording(self, user_email: str | None, on: bool,
                                  *, now: int) -> bool:
        """Turn the hands-free session recorder on/off for one account.
        Bypasses the generic set_user_settings path ON PURPOSE (that path
        refuses the key): the only callers are the super-admin route
        POST /api/voice-sessions/optin and tools/voice_session.py optin.
        Returns the stored value."""
        import json
        if not user_email:
            return False
        email = user_email.strip().lower()
        settings = self.get_user_settings(email)
        settings["voice_debug_recording"] = bool(on)
        with self._conn() as c:
            c.execute(
                "INSERT INTO user_settings (user_email, settings_json, updated_at) "
                "VALUES (?, ?, ?) ON CONFLICT(user_email) DO UPDATE SET "
                "settings_json = excluded.settings_json, updated_at = excluded.updated_at",
                (email, json.dumps(settings), int(now)),
            )
        return bool(on)

    def top_emojis(self, user_email: str | None, *, limit: int = 10) -> list[str]:
        """This account's most-used emoji, most-used first (recency breaks
        ties). Empty for a user who has never reacted — the UI falls back to
        a default quick-reaction set."""
        if not user_email:
            return []
        usage = self.get_user_settings(user_email).get("emoji_usage")
        if not isinstance(usage, dict) or not usage:
            return []
        ordered = sorted(
            usage.items(),
            key=lambda kv: (kv[1].get("count", 0), kv[1].get("last_used", 0))
            if isinstance(kv[1], dict) else (0, 0),
            reverse=True,
        )
        return [emoji for emoji, _ in ordered[:limit]]

    # ---- Skills toggle + usage (echo-object-architecture) --------
    #
    # The /skills view lets the super admin disable specific tools (e.g. "don't
    # auto-draft Slack messages") without revoking the underlying
    # integration. The spawned bot reads the disabled set when composing
    # its system prompt and omits the dropped tools from the MCP/tool
    # listing — see shared_prompts.filter_disabled_skills.

    def list_disabled_skills(self, user_email: str) -> set[str]:
        """Return the set of skill_name values currently disabled for user."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT skill_name FROM skills_disabled WHERE user_email = ?",
                (user_email,),
            ).fetchall()
        return {r[0] for r in rows}

    def set_skill_disabled(
        self,
        *,
        user_email: str,
        skill_name: str,
        disabled: bool,
        source: str | None = None,
        now: int | None = None,
    ) -> None:
        """Idempotently toggle a skill on/off for the given user."""
        import time as _time
        ts = int(_time.time()) if now is None else int(now)
        with self._conn() as c:
            if disabled:
                c.execute(
                    """
                    INSERT INTO skills_disabled
                        (user_email, skill_name, source, disabled_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_email, skill_name) DO UPDATE SET
                        source = COALESCE(excluded.source, skills_disabled.source),
                        disabled_at = excluded.disabled_at
                    """,
                    (user_email, skill_name, source, ts),
                )
            else:
                c.execute(
                    "DELETE FROM skills_disabled WHERE user_email = ? AND skill_name = ?",
                    (user_email, skill_name),
                )

    def record_skill_use(
        self,
        skill_name: str,
        *,
        source: str | None = None,
        now: int | None = None,
    ) -> None:
        """Stamp a skill's last_used_at. Caller is the bot's tool dispatcher."""
        import time as _time
        ts = int(_time.time()) if now is None else int(now)
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO skills_usage (skill_name, source, last_used_at)
                VALUES (?, ?, ?)
                ON CONFLICT(skill_name) DO UPDATE SET
                    source = COALESCE(excluded.source, skills_usage.source),
                    last_used_at = excluded.last_used_at
                """,
                (skill_name, source, ts),
            )

    def get_skill_last_used(self) -> dict[str, int]:
        """Return {skill_name: last_used_at} across every recorded skill."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT skill_name, last_used_at FROM skills_usage"
            ).fetchall()
        return {r[0]: int(r[1]) for r in rows}

    def get_vulcan_draft(
        self, task_number: int, draft_id: str,
    ) -> dict | None:
        """Find the row that originated a draft preview card. Returns the
        most recent matching row (a re-issued draft with the same id
        supersedes prior ones)."""
        if not draft_id:
            return None
        with self._conn() as c:
            row = c.execute(
                """
                SELECT id, task_number, author, source, kind, body,
                       tool_name, tool_args_json, tool_output,
                       draft_id, draft_meta_json, action_id,
                       confirmed, created_at, principal, audience
                FROM vulcan_thread_messages
                WHERE task_number = ? AND draft_id = ?
                  AND kind = 'draft'
                ORDER BY id DESC LIMIT 1
                """,
                (task_number, draft_id),
            ).fetchone()
        if not row:
            return None
        return {
            "id": row[0], "task_number": row[1], "author": row[2],
            "source": row[3], "kind": row[4], "body": row[5],
            "tool_name": row[6], "tool_args_json": row[7],
            "tool_output": row[8], "draft_id": row[9],
            "draft_meta_json": row[10], "action_id": row[11],
            "confirmed": bool(row[12]), "created_at": row[13],
            "principal": row[14], "audience": row[15],
        }

    def claimed_sent_message_ids(self, task_number: int) -> set[str]:
        """Provider message-ids already attributed to a draft card on this task.

        Exists because one sent message was being claimed by SEVERAL cards.
        A thread carries one subject and many drafts, so the "did this send?"
        probe — which matched on normalised SUBJECT alone — attributed a
        single real send to every same-subject draft whose provider id had
        vanished, so an old draft nobody sent was also marked sent. A sent message belongs to exactly one card.
        """
        out: set[str] = set()
        with self._conn() as c:
            rows = c.execute(
                "SELECT draft_meta_json FROM vulcan_thread_messages"
                " WHERE task_number = ? AND kind = 'draft'"
                "   AND draft_meta_json LIKE '%sent_message_id%'",
                (task_number,),
            ).fetchall()
        for (blob,) in rows:
            try:
                mid = (json.loads(blob or "{}") or {}).get("sent_message_id")
            except (ValueError, TypeError):
                continue
            if mid:
                out.add(str(mid))
        return out

    def cards_without_an_answer(self) -> list[tuple[int, str]]:
        """Cards of every task that were on their way out (``*_unknown``)."""
        with self._conn() as c:
            return [(r[0], r[1]) for r in c.execute(
                "SELECT DISTINCT task_number, draft_id FROM vulcan_thread_messages"
                " WHERE kind = 'draft' AND (draft_meta_json LIKE '%\"buffer_unknown\"%'"
                " OR draft_meta_json LIKE '%\"youtube_unknown\"%')").fetchall()]

    def update_vulcan_draft(
        self,
        task_number: int,
        draft_id: str,
        *,
        draft_meta_json: str | None = None,
        body: str | None = None,
        now: int | None = None,
    ) -> bool:
        """Update an existing draft row IN PLACE. Returns True if a row was
        updated.

        This is the editable-artifact (B2) write path: editing a draft card
        must mutate the SAME row ``get_vulcan_draft`` resolves — never append
        a new draft row — so the thread shows one canonical draft, not a
        growing pile of revisions. We target the most-recent matching row by
        id (matching ``get_vulcan_draft``'s "latest wins" semantics) so a
        re-issued draft and its edits stay on the one live card.

        Only the fields passed are written; ``None`` leaves the column
        untouched. ``now`` (when given) re-stamps ``created_at`` so the edited
        card sorts as freshly-touched — pass it to mirror the "last edit
        wins" ordering, omit it to preserve original placement."""
        if not draft_id:
            return False
        sets: list[str] = []
        params: list = []
        if draft_meta_json is not None:
            sets.append("draft_meta_json = ?")
            params.append(draft_meta_json)
        if body is not None:
            sets.append("body = ?")
            params.append(body)
        if now is not None:
            sets.append("created_at = ?")
            params.append(int(now))
        if not sets:
            return False
        with self._conn() as c:
            # Resolve the target row id first (latest matching draft), then
            # UPDATE by primary key. This guarantees the write hits exactly
            # one row even if (defensively) more than one row ever shared the
            # same draft_id — and that it's the same row get_vulcan_draft
            # returns.
            target = c.execute(
                """
                SELECT id FROM vulcan_thread_messages
                WHERE task_number = ? AND draft_id = ? AND kind = 'draft'
                ORDER BY id DESC LIMIT 1
                """,
                (task_number, draft_id),
            ).fetchone()
            if not target:
                return False
            params.append(target[0])
            cur = c.execute(
                f"UPDATE vulcan_thread_messages SET {', '.join(sets)} WHERE id = ?",
                params,
            )
            return cur.rowcount > 0

    def settle_matching_draft_cards(
        self,
        task_number: int,
        *,
        card_type: str,
        body: str,
        updates: dict | None = None,
        sent: bool = True,
        now: int | None = None,
        unless: Iterable[str] = (),
        skipped: list | None = None,
    ) -> list[str]:
        """Mark every UNSENT card of ``card_type`` on this task whose body is
        the text that just went out as sent, merging ``updates`` into its meta.
        Returns the settled draft ids.

        Exists because Neo can perform the outward action ITSELF during a turn
        — the human says "go ahead, post it" mid-thread and the turn publishes
        directly through the wrapper instead of waiting for the card's button.
        Nothing then told the card, so it sat in the thread still armed; a
        tap on Publish for an already-published post then got the network's
        duplicate rejection rendered as a red failure. The card should simply
        have reported itself as sent.

        Matching is on the card's own body text, deliberately narrow: the
        words must be identical (whitespace runs normalised, so a reflowed
        newline still matches). A different post leaves its card armed — the
        old behaviour — rather than risking a card labelled published over
        something else that went out.

        ``sent=False`` merges ``updates`` without flipping the card to sent —
        for an action that is QUEUED rather than done (a Buffer post scheduled
        with the provider). The fields still land, which is what the send
        path's re-entry guards read, so a later tap no-ops instead of
        double-posting.

        A card that has one of the ``unless`` fields is left as it is, and its
        id goes into ``skipped``.
        """
        if not body or not body.strip():
            return []
        want = " ".join(body.split())
        want_type = (card_type or "").strip().lower()
        ts = int(time.time()) if now is None else int(now)
        settled: list[str] = []
        for row in self.list_vulcan_messages(task_number):
            if (row.get("kind") or "") != "draft":
                continue
            did = str(row.get("draft_id") or "").strip()
            if not did:
                continue
            try:
                meta = json.loads(row.get("draft_meta_json") or "{}") or {}
            except (ValueError, TypeError):
                continue
            if (meta.get("type") or "").strip().lower() != want_type:
                continue
            if meta.get("sent") or meta.get("superseded_by"):
                continue
            if " ".join(str(meta.get("body") or "").split()) != want:
                continue
            if any(meta.get(key) for key in unless):
                if skipped is not None:
                    skipped.append(did)
                continue
            meta.update(updates or {})
            if sent:
                meta["sent"] = True
                meta["sent_at"] = ts
                # WHO settled it. The card reads as published either way, but
                # the thread can say the turn did it rather than a tap.
                meta.setdefault("sent_by", "echo")
            if self.update_vulcan_draft(
                task_number, did, draft_meta_json=json.dumps(meta),
            ):
                settled.append(did)
        return settled

    def delete_vulcan_draft(self, task_number: int, draft_id: str) -> bool:
        """Remove a draft card from the thread (discard). Deletes every row for
        this (task, draft_id, kind='draft') so the card disappears from the
        thread poll. Returns True if any row was removed. The provider-side
        draft delete (Outlook) is the caller's responsibility."""
        if not draft_id:
            return False
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM vulcan_thread_messages "
                "WHERE task_number = ? AND draft_id = ? AND kind = 'draft'",
                (task_number, draft_id),
            )
            return cur.rowcount > 0

    def confirm_vulcan_action(
        self, task_number: int, action_id: str,
    ) -> bool:
        """Mark a destructive-action confirm card as confirmed. Returns
        True if a row was updated. Idempotent — re-confirming a
        previously-confirmed action stays True without flipping state.
        """
        if not action_id:
            return False
        with self._conn() as c:
            cur = c.execute(
                """
                UPDATE vulcan_thread_messages
                SET confirmed = 1
                WHERE task_number = ? AND action_id = ?
                  AND kind = 'action_confirm'
                  AND COALESCE(draft_meta_json, '') NOT LIKE '%"dismissed": true%'
                """,
                (task_number, action_id),
            )
            return cur.rowcount > 0

    def get_vulcan_secret_card(
        self, task_number: int, card_id: str,
    ) -> dict | None:
        """Return the stored SECRET_CARD row (as a dict) for ``card_id`` on
        this task, or None. The row's ``draft_meta_json`` holds the (value-
        free) descriptor whose ``target`` is the server-side source of truth
        for where a submitted value gets written."""
        if not card_id:
            return None
        with self._conn() as c:
            row = c.execute(
                """
                SELECT id, task_number, author, source, kind, body,
                       draft_id, draft_meta_json, confirmed, created_at,
                       principal, audience
                FROM vulcan_thread_messages
                WHERE task_number = ? AND draft_id = ? AND kind = 'secret'
                ORDER BY id DESC LIMIT 1
                """,
                (task_number, card_id),
            ).fetchone()
        if not row:
            return None
        # Explicit column mapping — the connection has no sqlite3.Row factory,
        # so dict(row) on the raw tuple TypeErrored and 500'd every submit.
        return {
            "id": row[0], "task_number": row[1], "author": row[2],
            "source": row[3], "kind": row[4], "body": row[5],
            "draft_id": row[6], "draft_meta_json": row[7],
            "confirmed": bool(row[8]), "created_at": row[9],
        }

    def confirm_vulcan_secret(self, task_number: int, card_id: str) -> bool:
        """Mark a SECRET_CARD as submitted (confirmed=1) so it renders as
        saved. Returns True if a row was updated. Idempotent."""
        if not card_id:
            return False
        with self._conn() as c:
            cur = c.execute(
                """
                UPDATE vulcan_thread_messages
                SET confirmed = 1
                WHERE task_number = ? AND draft_id = ? AND kind = 'secret'
                """,
                (task_number, card_id),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # multi-tenant-DESIGN: users registry (ADDITIVE, flag-gated).
    #
    # These methods are pure additions. Nothing on the flag-OFF
    # (single-tenant the super admin) hot path calls them, so they are inert until
    # VULCAN_MULTI_USER is deliberately turned on. They never touch the
    # tasks / threads tables or any token file.
    # ------------------------------------------------------------------
    @staticmethod
    def _user_row_to_dict(row: tuple) -> dict:
        return {
            "id": row[0], "email": row[1], "name": row[2],
            "provider": row[3], "role": row[4],
            "is_primary": bool(row[5]),
            "created_at": row[6], "last_seen_at": row[7],
        }

    def upsert_user(
        self,
        email: str,
        name: str | None = None,
        provider: str | None = None,
        now: int | None = None,
    ) -> dict:
        """Insert (or update on email conflict) a users row; return it.

        Email is canonicalized lowercase. On conflict we refresh name,
        provider, and last_seen_at but never touch id / created_at /
        is_primary / role (so the bootstrap the super admin row keeps is_primary=1 and
        role='owner' across re-logins). Idempotent.

        Raises ``MemberRemoved`` instead of making a new row for somebody an
        admin removed; only the installer on the server may."""
        e = (email or "").strip().lower()
        if not e:
            raise ValueError("email required")
        ts = int(now) if now is not None else int(time.time())
        new_id = uuid.uuid4().hex
        with self._conn() as c:
            if provider in _deleted_accounts.FORGIVING:
                _deleted_accounts.forgive(c, e)
            elif _deleted_accounts.is_tombstoned(c, e) and not c.execute(
                    "SELECT 1 FROM users WHERE email = ?", (e,)).fetchone():
                raise _deleted_accounts.AccountDeleted("account deleted")
            c.execute(
                """
                INSERT INTO users (id, email, name, provider, role,
                                   is_primary, created_at, last_seen_at)
                VALUES (?, ?, ?, ?, 'member', 0, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    name = COALESCE(excluded.name, users.name),
                    provider = COALESCE(excluded.provider, users.provider),
                    last_seen_at = excluded.last_seen_at
                """,
                (new_id, e, name, provider, ts, ts),
            )
            row = c.execute(
                "SELECT id, email, name, provider, role, is_primary, "
                "created_at, last_seen_at FROM users WHERE email = ?",
                (e,),
            ).fetchone()
            if provider == "installer":
                _removed_members.lift(c, e)
            elif row[0] == new_id and _removed_members.listed(c, e):
                raise _removed_members.MemberRemoved()   # undoes the insert
        return self._user_row_to_dict(row)

    def get_user(self, email: str, *, conn=None) -> dict | None:
        """Look up a users row by canonical (lowercased) email."""
        e = (email or "").strip().lower()
        if not e:
            return None
        with self._use(conn) as c:
            row = c.execute(
                "SELECT id, email, name, provider, role, is_primary, "
                "created_at, last_seen_at FROM users WHERE email = ?",
                (e,),
            ).fetchone()
        return self._user_row_to_dict(row) if row else None

    # Alias spelled the way the design doc requested.
    def get_user_by_email(self, email: str) -> dict | None:
        return self.get_user(email)

    def list_users(self) -> list[dict]:
        """All known users, newest-seen first."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT id, email, name, provider, role, is_primary, "
                "created_at, last_seen_at FROM users "
                "ORDER BY COALESCE(last_seen_at, created_at) DESC"
            ).fetchall()
        return [self._user_row_to_dict(r) for r in rows]

    _VALID_USER_ROLES = ("super_admin", "owner", "admin", "member", "guest")

    def is_org_domain_email(self, email: str) -> bool:
        """True when the address belongs to a registered org domain
        (org_domains — e.g. example.com, example.org)."""
        dom = (email or "").rsplit("@", 1)[-1].strip().lower()
        if not dom or "@" in dom:
            return False
        with self._conn() as c:
            self._ensure_org_tables(c)
            row = c.execute(
                "SELECT 1 FROM org_domains WHERE domain = ?", (dom,)
            ).fetchone()
        return bool(row)

    def add_invited_user(
        self, email: str, role: str = "member", now: int | None = None,
        *, allow_external_elevated: bool = False, readmit: bool = False,
    ) -> dict:
        """Add a user to the org WITHOUT a login yet (last_seen_at NULL ->
        status 'invited'). Idempotent: if the email already exists, leave it
        untouched (don't clobber an active member's role/last_seen) and return
        it. Returns the row.

        EXTERNAL ADDRESSES DEFAULT TO GUEST: an email outside the
        org domains gets role='guest' (shared-threads-only, no task creation)
        no matter what role the caller asked for.
        Pass allow_external_elevated=True ONLY from a super-admin-gated path
        (the Org UI) to invite an external as a real member.

        Somebody an admin REMOVED is refused with ``MemberRemoved`` unless
        ``readmit=True``, which only an admin's own invite may pass."""
        e = (email or "").strip().lower()
        if not e:
            raise ValueError("email required")
        r = (role or "member").strip().lower()
        if r not in self._VALID_USER_ROLES:
            r = "member"
        if not self.is_org_domain_email(e) and not allow_external_elevated:
            r = "guest"
        ts = int(now) if now is not None else int(time.time())
        new_id = uuid.uuid4().hex
        with self._conn() as c:
            _deleted_accounts.forgive(c, e)  # somebody asked them back
            c.execute(
                "INSERT INTO users (id, email, name, provider, role, "
                "is_primary, created_at, last_seen_at) "
                "VALUES (?, ?, NULL, NULL, ?, 0, ?, NULL) "
                "ON CONFLICT(email) DO NOTHING",
                (new_id, e, r, ts),
            )
            row = c.execute(
                "SELECT id, email, name, provider, role, is_primary, "
                "created_at, last_seen_at FROM users WHERE email = ?",
                (e,),
            ).fetchone()
            if readmit:
                _removed_members.lift(c, e)
            elif row[0] == new_id and _removed_members.listed(c, e):
                raise _removed_members.MemberRemoved()   # undoes the insert
        return self._user_row_to_dict(row)

    def set_user_role(self, email: str, role: str) -> dict | None:
        """Set a user's role (owner|admin|member). Returns the updated row or
        None if the email is unknown. Callers enforce policy (e.g. never demote
        the last owner)."""
        e = (email or "").strip().lower()
        r = (role or "").strip().lower()
        if r not in self._VALID_USER_ROLES:
            raise ValueError(f"invalid role: {role}")
        with self._conn() as c:
            c.execute("UPDATE users SET role = ? WHERE email = ?", (r, e))
            row = c.execute(
                "SELECT id, email, name, provider, role, is_primary, "
                "created_at, last_seen_at FROM users WHERE email = ?",
                (e,),
            ).fetchone()
        return self._user_row_to_dict(row) if row else None

    def remove_user(self, email: str, *, unless_super: bool = False,
                    slack_ids: Iterable[str] = ()) -> bool:
        """Delete a user from the org. Returns True if a row was removed.
        They stay out, whatever their email domain, until an admin invites
        them back (neo/core/removed_members.py).
        Callers must refuse to remove the primary/owner bootstrap row.
        ``unless_super`` leaves the row alone if it is a super admin's.
        ``slack_ids`` stay out with them."""
        e = (email or "").strip().lower()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if unless_super and self._is_super_row(c, e):
                return False
            if not c.execute("DELETE FROM users WHERE email = ?", (e,)).rowcount:
                return False
            _removed_members.record(c, e, slack_ids)
            return True

    def change_member_role(self, email: str, role: str, *, actor: str) -> str | None:
        """An admin changes somebody's role. Returns None when done, else why
        not (and nothing changed). Everything is read and decided inside one
        write transaction, so two admins acting at once cannot leave the org
        without a super admin."""
        e, a = (email or "").strip().lower(), (actor or "").strip().lower()
        r = (role or "").strip().lower()
        if r not in self._VALID_USER_ROLES:
            raise ValueError(f"invalid role: {role}")
        supers = ("super_admin", "owner")
        configured = _primary_email(self)
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT role, is_primary FROM users WHERE email = ?",
                            (e,)).fetchone()
            if row is None:
                return "not_found"
            if (r in supers or row[0] in supers) and not self._is_super_row(c, a):
                return "super_admin_required"
            if row[0] in supers and r not in supers:
                if row[1]:
                    return "cannot_demote_primary_owner"
                if not self._another_super(c, e, configured):
                    return "last_super_admin"
            c.execute("UPDATE users SET role = ? WHERE email = ?", (r, e))
        return None

    @staticmethod
    def _another_super(c, email: str, configured: str) -> bool:
        """Is there a super admin besides ``email`` who can really sign in?
        Not somebody who was invited and never came, nor a primary row that
        was seeded for an address nobody configured and never used."""
        return c.execute(
            "SELECT 1 FROM users WHERE email != ? "
            "AND role IN ('super_admin', 'owner') AND last_seen_at IS NOT NULL "
            "AND NOT (is_primary = 1 AND name IS NULL AND provider IS NULL "
            "         AND last_seen_at = created_at AND email != ?) LIMIT 1",
            (email, configured or "")).fetchone() is not None

    # ---- a leftover test "primary" row ----------------------
    # A stray test open once seeded a reserved address (alex@example.com) as
    # owner + primary in a live database, where it got super-admin notices and
    # no route could remove it. These three let a super admin remove exactly
    # that kind of row, keep a full copy, and put it back.

    _USER_COLS = ("id, email, name, provider, role, is_primary, "
                  "created_at, last_seen_at")

    def _stray_primary_refusal(self, c, email: str, configured: str) -> str | None:
        """None when ``email``'s row is a never-used, test-seeded primary and
        the real primary stays a super admin without it; else the reason."""
        row = c.execute(f"SELECT {self._USER_COLS} FROM users WHERE email = ?",
                        (email,)).fetchone()
        if row is None:
            return "not_found"
        u = self._user_row_to_dict(row)
        if not configured or email == configured:
            return "configured_primary_or_unknown"
        if not (u["is_primary"] and u["role"] == "owner" and _is_reserved_email(email)):
            return "not_a_test_seeded_primary"
        # seed_primary_user writes both NULL and one timestamp; every sign-in
        # and invite sets a provider and/or moves last_seen_at.
        if (u["name"] is not None or u["provider"] is not None
                or u["created_at"] is None or u["last_seen_at"] != u["created_at"]):
            return "row_has_been_used"
        real = c.execute("SELECT role, is_primary FROM users WHERE email = ?",
                         (configured,)).fetchone()
        if not real or real[0] not in ("super_admin", "owner") or not real[1]:
            return "configured_primary_not_super_admin"
        return None

    @staticmethod
    def _is_super_row(c, email: str) -> bool:
        r = c.execute("SELECT role FROM users WHERE email = ?", (email,)).fetchone()
        return bool(r) and r[0] in ("super_admin", "owner")

    def stray_primaries(self) -> dict:
        """{"removable": [emails], "removed": [emails that can be put back]}."""
        configured = _primary_email(self)
        with self._conn() as c:
            emails = [r[0] for r in c.execute(
                "SELECT email FROM users WHERE is_primary = 1")]
            removable = [e for e in emails
                         if self._stray_primary_refusal(c, e, configured) is None]
            try:
                removed = [r[0] for r in c.execute(
                    "SELECT email FROM removed_stray_primaries "
                    "WHERE restored_at IS NULL ORDER BY removed_at")]
            except sqlite3.OperationalError:  # nothing was ever removed
                removed = []
        return {"removable": removable, "removed": removed}

    def remove_stray_primary(self, email: str, *, actor: str) -> str | None:
        """Back up and delete one stray primary row, in one transaction.
        Returns None when removed, else why not (and nothing changed)."""
        e, a = (email or "").strip().lower(), (actor or "").strip().lower()
        configured = _primary_email(self)
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if a == e or not self._is_super_row(c, a):
                return "super_admin_required"
            why = self._stray_primary_refusal(c, e, configured)
            if why:
                return why
            row = c.execute(f"SELECT {self._USER_COLS} FROM users WHERE email = ?",
                            (e,)).fetchone()
            c.execute(
                "CREATE TABLE IF NOT EXISTS removed_stray_primaries ("
                "user_id TEXT PRIMARY KEY, email TEXT NOT NULL, "
                "row_json TEXT NOT NULL, removed_by TEXT NOT NULL, "
                "removed_at INTEGER NOT NULL, restored_by TEXT, "
                "restored_at INTEGER)")
            c.execute(
                "INSERT OR REPLACE INTO removed_stray_primaries "
                "(user_id, email, row_json, removed_by, removed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (row[0], e, json.dumps(list(row)), a, int(time.time())))
            c.execute("DELETE FROM users WHERE email = ? AND id = ?", (e, row[0]))
        return None

    def restore_stray_primary(self, email: str, *, actor: str) -> str | None:
        """Undo remove_stray_primary: the same row, every column as it was."""
        e, a = (email or "").strip().lower(), (actor or "").strip().lower()
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            if a == e or not self._is_super_row(c, a):
                return "super_admin_required"
            try:
                kept = c.execute(
                    "SELECT user_id, row_json FROM removed_stray_primaries "
                    "WHERE email = ? AND restored_at IS NULL "
                    "ORDER BY removed_at DESC LIMIT 1", (e,)).fetchone()
            except sqlite3.OperationalError:
                kept = None
            if not kept:
                return "not_found"
            if c.execute("SELECT 1 FROM users WHERE email = ?", (e,)).fetchone():
                return "address_exists_again"
            c.execute(f"INSERT INTO users ({self._USER_COLS}) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", json.loads(kept[1]))
            c.execute("UPDATE removed_stray_primaries SET restored_by = ?, "
                      "restored_at = ? WHERE user_id = ?",
                      (a, int(time.time()), kept[0]))
        return None

    # ---- identity aliases (identity layer) -------------------
    # One person, many addresses: Slack workspace profiles, old-employer
    # domains, and personal gmails all map to ONE canonical users.email so
    # ownership/sharing/guard decisions land on the person, not the address.

    def add_alias(
        self, alias: str, canonical: str, *,
        source: str | None = None, now: int | None = None,
    ) -> bool:
        """Map ``alias`` → ``canonical``. Idempotent; returns True when a NEW
        row was written.

        The alias may be an EMAIL-form address or a
        NAME-form string ("alex example" — lowercased, whitespace collapsed)
        used by outbound Slack resolution. The canonical side must always be
        an email; self-maps and empties are refused (fail closed — a bad
        alias silently corrupts attribution/routing)."""
        a = _norm_alias_key(alias)
        c_email = (canonical or "").strip().lower()
        if not a or not c_email or a == c_email or "@" not in c_email:
            return False
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO user_aliases "
                "(alias, canonical, source, added_at) VALUES (?, ?, ?, ?)",
                (a, c_email, source, ts),
            )
            return cur.rowcount > 0

    def resolve_alias(self, alias: str) -> str | None:
        """Canonical email for ``alias`` (email-form or name-form) if
        registered, else None (the caller keeps its input — an unknown
        value is not an error, it's just already canonical as far as we
        know)."""
        a = _norm_alias_key(alias)
        if not a:
            return None
        with self._conn() as c:
            row = c.execute(
                "SELECT canonical FROM user_aliases WHERE alias = ?", (a,)
            ).fetchone()
        return row[0] if row else None

    def list_aliases(self, canonical: str | None = None) -> list[dict]:
        """All alias rows (optionally only those of one canonical email)."""
        q = ("SELECT alias, canonical, source, added_at FROM user_aliases")
        args: tuple = ()
        if canonical:
            q += " WHERE canonical = ?"
            args = ((canonical or "").strip().lower(),)
        q += " ORDER BY alias"
        with self._conn() as c:
            rows = c.execute(q, args).fetchall()
        return [
            {"alias": r[0], "canonical": r[1], "source": r[2], "added_at": r[3]}
            for r in rows
        ]

    # ---- org settings + allowed domains --------------------------------
    @staticmethod
    def _ensure_org_tables(c) -> None:
        first = Store._is_first_start(c)
        c.execute(
            "CREATE TABLE IF NOT EXISTS org_settings ("
            "  id INTEGER PRIMARY KEY CHECK (id = 1),"
            "  allow_all_signins INTEGER NOT NULL DEFAULT 0,"
            "  updated_at INTEGER"
            ")"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS org_domains ("
            "  domain TEXT PRIMARY KEY,"       # lowercased bare domain, e.g. example.com
            "  added_by TEXT,"
            "  added_at INTEGER"
            ")"
        )
        c.execute(
            "INSERT INTO org_settings (id, allow_all_signins, updated_at) "
            "VALUES (1, 0, NULL) ON CONFLICT(id) DO NOTHING"
        )
        # Org-wide new-thread defaults (the super admin: model default is org
        # policy, autopilot off by default for the org). ALTER is the only way
        # to grow an existing table; "duplicate column" means already migrated.
        for ddl in (
            "ALTER TABLE org_settings ADD COLUMN default_model TEXT NOT NULL DEFAULT ''",
            "ALTER TABLE org_settings ADD COLUMN default_self_driving INTEGER NOT NULL DEFAULT 0",
            # Which models the org permits at all (JSON list of model ids;
            # '' means the server default row). Empty list = no restriction,
            # which is the migration-safe reading of an un-set column.
            "ALTER TABLE org_settings ADD COLUMN allowed_models TEXT NOT NULL DEFAULT ''",
            # The hello/pulse split's one-time layout stamp ran
            # (see Store._stamp_legacy_home_layouts). 0 on a fresh db.
            "ALTER TABLE org_settings ADD COLUMN home_cards_stamped INTEGER NOT NULL DEFAULT 0",
            # Where the promotion gate runs its suites: '' (unset — the
            # engine falls back to ECHO_PROMOTE_SUITES_ON, then local),
            # 'github' or 'local'. Settings → Self-mod owns this.
            "ALTER TABLE org_settings ADD COLUMN selfmod_suites_on TEXT NOT NULL DEFAULT ''",
            # The most RAM (MB) one scratch path of a
            # private-network service app may hold (its tmpfs size= cap).
            # 0 = unset -> APP_SCRATCH_DEFAULT_MB, which is what every app
            # got before this existed.
            "ALTER TABLE org_settings ADD COLUMN app_scratch_max_mb INTEGER NOT NULL DEFAULT 0",
            # The ORG DEFAULT Home layout an admin
            # saved — what a user whose own home_cards is NULL sees. JSON
            # list in the home_cards shape; NULL = the built-in default
            # (just the hello tile). Never seeded: NULL until an admin saves.
            "ALTER TABLE org_settings ADD COLUMN default_home_cards TEXT",
            # Settings > Storage (JSON, see neo/core/storage_settings.py);
            # NULL = nobody saved one. storage_fresh: this server was installed
            # with that page, so the quiet-thread rule is on from the start.
            "ALTER TABLE org_settings ADD COLUMN storage_policy TEXT",
            "ALTER TABLE org_settings ADD COLUMN storage_fresh INTEGER NOT NULL DEFAULT 0",
        ):
            try:
                c.execute(ddl)
            except sqlite3.OperationalError:
                pass
        if first:
            c.execute("UPDATE org_settings SET storage_fresh = 1 WHERE id = 1")

    @staticmethod
    def _is_first_start(c) -> bool:
        """No org settings yet and no task yet: a new installation."""
        names = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('org_settings', 'tasks')")}
        if "org_settings" in names:
            return False
        return ("tasks" not in names
                or c.execute("SELECT 1 FROM tasks LIMIT 1").fetchone() is None)

    def get_storage_policy(self) -> dict | None:
        """What is saved under Settings > Storage; None = nothing."""
        with self._conn() as c:
            self._ensure_org_tables(c)
            row = c.execute("SELECT storage_policy FROM org_settings "
                            "WHERE id = 1").fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def set_storage_policy(self, policy: dict) -> None:
        with self._conn() as c:
            self._ensure_org_tables(c)
            c.execute("UPDATE org_settings SET storage_policy = ?, updated_at = ? "
                      "WHERE id = 1", (json.dumps(policy), int(time.time())))

    def get_org_settings(self) -> dict:
        """Org-wide settings: the allow-all-signins switch plus new-thread
        defaults (default_model: '' = server default; default_self_driving:
        whether new threads arm autopilot when the creator has no own
        preference)."""
        with self._conn() as c:
            self._ensure_org_tables(c)
            row = c.execute(
                "SELECT allow_all_signins, updated_at, default_model, "
                "default_self_driving, allowed_models, selfmod_suites_on, "
                "app_scratch_max_mb "
                "FROM org_settings WHERE id = 1"
            ).fetchone()
        allowed: list[str] = []
        if row and (row[4] or "").strip():
            try:
                parsed = json.loads(row[4])
                if isinstance(parsed, list):
                    allowed = [str(x) for x in parsed]
            except Exception:  # noqa: BLE001 — a corrupt row must not 500 the org page
                allowed = []
        return {
            "allow_all_signins": bool(row[0]) if row else False,
            "updated_at": row[1] if row else None,
            "default_model": (row[2] or "") if row else "",
            "default_self_driving": bool(row[3]) if row else False,
            # [] = every model the server offers. A non-empty list is the
            # closed set this org may pick from; the picker and every default
            # are validated against it.
            "allowed_models": allowed,
            # '' = unset: the promotion engine falls back to its env, then
            # local. Otherwise 'github' | 'local'.
            "selfmod_suites_on": (row[5] or "").strip() if row else "",
            # Effective cap (MB) per scratch path of a private-network app.
            # An unset (0) or out-of-range stored value reads as the default,
            # never as something the setter would have refused.
            "app_scratch_max_mb": _app_scratch_mb_or_default(row[6] if row else 0),
        }

    def set_app_scratch_max_mb(self, mb, now: int | None = None) -> dict:
        """The org-wide cap on one private-network scratch path (MB). An
        integer in APP_SCRATCH_MIN_MB..APP_SCRATCH_MAX_MB, else ValueError:
        scratch is RAM-backed tmpfs, so this is the guard on host memory."""
        if isinstance(mb, bool) or not isinstance(mb, int) \
                or not (APP_SCRATCH_MIN_MB <= mb <= APP_SCRATCH_MAX_MB):
            raise ValueError(f"app_scratch_max_mb must be an integer "
                             f"{APP_SCRATCH_MIN_MB}..{APP_SCRATCH_MAX_MB}, "
                             f"not {mb!r}")
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            self._ensure_org_tables(c)
            c.execute(
                "UPDATE org_settings SET app_scratch_max_mb = ?, updated_at = ? "
                "WHERE id = 1",
                (mb, ts),
            )
        return self.get_org_settings()

    def set_selfmod_suites_on(self, value: str, now: int | None = None) -> dict:
        """Where the promotion gate runs its suites: '' (unset), 'github' or
        'local'. Anything else is refused here so a typo can never silently
        become 'local' at the engine's read site."""
        value = (value or "").strip().lower()
        if value not in ("", "github", "local"):
            raise ValueError(f"selfmod_suites_on must be '', 'github' or "
                             f"'local', not {value!r}")
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            self._ensure_org_tables(c)
            c.execute(
                "UPDATE org_settings SET selfmod_suites_on = ?, updated_at = ? "
                "WHERE id = 1",
                (value, ts),
            )
        return self.get_org_settings()

    def set_org_defaults(
        self,
        *,
        default_model: str | None = None,
        default_self_driving: bool | None = None,
        allowed_models: list | None = None,
        now: int | None = None,
    ) -> dict:
        """Update org-wide new-thread defaults; None leaves a field unchanged."""
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            self._ensure_org_tables(c)
            if default_model is not None:
                c.execute(
                    "UPDATE org_settings SET default_model = ?, updated_at = ? "
                    "WHERE id = 1",
                    ((default_model or "").strip(), ts),
                )
            if default_self_driving is not None:
                c.execute(
                    "UPDATE org_settings SET default_self_driving = ?, "
                    "updated_at = ? WHERE id = 1",
                    (1 if default_self_driving else 0, ts),
                )
            if allowed_models is not None:
                # Stored as JSON so the empty list ("no restriction") and a
                # one-element list are distinguishable; de-duped and order-
                # preserved so the Models pane round-trips what was saved.
                seen: list[str] = []
                for m in allowed_models:
                    m = str(m).strip()
                    if m not in seen:
                        seen.append(m)
                c.execute(
                    "UPDATE org_settings SET allowed_models = ?, "
                    "updated_at = ? WHERE id = 1",
                    (json.dumps(seen) if seen else "", ts),
                )
        return self.get_org_settings()

    def get_org_home_template(self) -> list[dict] | None:
        """The admin-set org default Home layout, or None when unset (the
        SPA's built-in default applies). UNFILTERED: the route filters it per
        viewer (org_apps.can_view) before handing it out. A
        corrupt row reads as unset rather than 500ing Home."""
        try:
            with self._conn() as c:
                self._ensure_org_tables(c)
                row = c.execute(
                    "SELECT default_home_cards FROM org_settings WHERE id = 1"
                ).fetchone()
        except sqlite3.Error:
            return None
        if not row or not row[0]:
            return None
        try:
            parsed = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        return clean_home_cards(parsed) if isinstance(parsed, list) else None

    def set_org_home_template(self, cards: list | None,
                              now: int | None = None) -> list[dict] | None:
        """Store the org default Home layout (None = back to the built-in
        default). Validated with the same rule as a user's home_cards; the
        stored value is returned. Never touches any user's own layout."""
        ts = int(now) if now is not None else int(time.time())
        val = None if cards is None else clean_home_cards(cards)
        with self._conn() as c:
            self._ensure_org_tables(c)
            c.execute(
                "UPDATE org_settings SET default_home_cards = ?, updated_at = ? "
                "WHERE id = 1",
                (None if val is None else json.dumps(val), ts),
            )
        return val

    def set_allow_all_signins(self, on: bool, now: int | None = None) -> dict:
        """Toggle open registration (anyone who authenticates gets in)."""
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            self._ensure_org_tables(c)
            c.execute(
                "UPDATE org_settings SET allow_all_signins = ?, updated_at = ? "
                "WHERE id = 1",
                (1 if on else 0, ts),
            )
        return self.get_org_settings()

    # ----------------------------------------------------------------- #
    # SEAT-FIRST BILLING (owner decision)                              #
    # ----------------------------------------------------------------- #
    #
    # Neo bills the ORG API KEY for every turn. A Claude seat already buys
    # an included allowance that sits idle while we pay per token for the
    # same work. The super admin: "runs their personal workload through the Claude seat
    # first, and then only jumps to api as needed."
    #
    # Two tables, and the split between them is the point:
    #   user_seat_auth  — the volunteered token + its cooldown. WRITE-ONLY
    #     from the outside: no route returns the token, and get_seat_token is
    #     called only in-process at spawn.
    #   seat_meter_log  — one row per finished turn saying WHICH METER paid.
    #     This is the instrument, not bookkeeping: Anthropic publishes seat
    #     limits in hours/usage and never in tokens, so the only way to learn
    #     a seat's real included tier is to run load through one and watch
    #     where it stops. Every table in the analysis was
    #     sensitivity; these rows are measurement.

    def _ensure_seat_tables(self, c) -> None:
        c.execute(
            "CREATE TABLE IF NOT EXISTS user_seat_auth ("
            "  user_email TEXT PRIMARY KEY,"
            "  token TEXT NOT NULL,"
            "  label TEXT,"
            "  added_at INTEGER,"
            "  exhausted_until INTEGER NOT NULL DEFAULT 0,"
            "  last_error TEXT"
            ")"
        )
        c.execute(
            "CREATE TABLE IF NOT EXISTS seat_meter_log ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  ts INTEGER NOT NULL,"
            "  user_email TEXT,"
            "  task_number INTEGER,"
            "  source TEXT,"
            "  meter TEXT NOT NULL,"
            "  input_tokens INTEGER NOT NULL DEFAULT 0,"
            "  cost_usd REAL NOT NULL DEFAULT 0,"
            "  rate_limited INTEGER NOT NULL DEFAULT 0,"
            "  detail TEXT"
            ")"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_seat_meter_ts "
            "ON seat_meter_log (user_email, ts)"
        )
        # WHICH METER THIS PERSON WAS LAST SEEN ON. Not bookkeeping: it is the
        # compare-and-set that makes "you moved off your seat" fire ONCE on
        # the transition instead of once per turn (owner decision: "notify a
        # user when any connected AI system ... moves off of seat load, and
        # when it moves back"). It lives on user_seat_auth rather than its own
        # table because the row IS the question: no seat connected, no row, no
        # transition to announce.
        try:
            c.execute("ALTER TABLE change_requests ADD COLUMN filed_by TEXT")
        except Exception:  # noqa: BLE001 — already there
            pass
        try:
            c.execute("ALTER TABLE scheduled_draft_sends ADD COLUMN approved TEXT")
        except Exception:  # noqa: BLE001 — already there
            pass
        try:
            c.execute("ALTER TABLE user_seat_auth ADD COLUMN last_meter TEXT")
        except Exception:  # noqa: BLE001 — already there
            pass
        if not getattr(self, "_seat_tokens_sealed", False):
            self._seal_plaintext_seat_tokens(c)

    def _seal_plaintext_seat_tokens(self, c) -> int:
        """One-shot, idempotent: encrypt any seat token still stored as
        plaintext (rows written before tokens were sealed at rest). Runs once
        per Store instance. A row is only rewritten when sealing actually
        produced ciphertext, so a box with no usable vault key keeps working
        on plaintext and is re-tried by the next Store (next start). Returns rows sealed."""
        from neo.core import seat_token as _st
        # Once per instance whatever happens: _ensure_seat_tables runs on
        # every seat read, and a keyless box must not log on each one.
        self._seat_tokens_sealed = True
        n = 0
        try:
            rows = c.execute(
                "SELECT user_email, token FROM user_seat_auth "
                "WHERE token NOT LIKE ?", (_st.SEALED_PREFIX + "%",)
            ).fetchall()
            for email, tok in rows:
                if not tok:
                    continue
                sealed = _st.seal(tok)
                if not _st.is_sealed(sealed):
                    break  # no key: leave every row as it is
                c.execute(
                    "UPDATE user_seat_auth SET token = ? "
                    "WHERE user_email = ? AND token = ?", (sealed, email, tok))
                n += 1
        except Exception as e:  # noqa: BLE001 — never block a read on this
            log.error("sealing plaintext seat tokens failed: %s",
                      type(e).__name__)
            return n
        if n:
            log.info("sealed %d plaintext seat token(s) at rest", n)
        return n

    def set_seat_token(self, user_email: str, token: str,
                       label: str | None = None,
                       now: int | None = None,
                       validator: object = "live") -> dict:
        """Store this person's own Anthropic seat token. Replaces any prior
        one and CLEARS the cooldown — a fresh token is a fresh seat.

        THE choke point for seat tokens: every write path lands here, so the
        cleaning / shape / live-check rule lives in exactly one place
        (neo.core.seat_token.prepare) and the token is sealed with the vault
        key before it touches the table. Raises seat_token.SeatTokenError
        (a ValueError; its message is safe to show) for a token that must
        not be stored. ``validator``: "live" (default) checks with Anthropic
        once; None skips the live check (the caller already ran it this
        request); a callable is used as-is (tests)."""
        from neo.core import seat_token as _st
        email = (user_email or "").strip().lower()
        if not email:
            raise ValueError("seat token needs a user and a token")
        tok, outcome = _st.prepare(
            token,
            validator=_st.validate_live if validator == "live" else validator)
        ts = int(now) if now is not None else int(time.time())
        stored = _st.seal(tok)
        with self._conn() as c:
            self._ensure_seat_tables(c)
            c.execute(
                "INSERT INTO user_seat_auth "
                "  (user_email, token, label, added_at, exhausted_until, last_error) "
                "VALUES (?, ?, ?, ?, 0, NULL) "
                "ON CONFLICT(user_email) DO UPDATE SET "
                "  token = excluded.token, label = excluded.label, "
                "  added_at = excluded.added_at, exhausted_until = 0, "
                "  last_error = NULL",
                (email, stored, (label or "").strip() or None, ts),
            )
        status = self.seat_status(email)
        status["verified"] = outcome == _st.OK
        status["verify_note"] = _st.note_for(outcome)
        return status

    def clear_seat_token(self, user_email: str) -> bool:
        email = (user_email or "").strip().lower()
        with self._conn() as c:
            self._ensure_seat_tables(c)
            cur = c.execute(
                "DELETE FROM user_seat_auth WHERE user_email = ?", (email,)
            )
        return bool(cur.rowcount)

    def get_seat_token(self, user_email: str) -> str | None:
        """The raw token, for the spawn path ONLY. Returns None when there is
        none stored or the seat is inside its cooldown — so a caller cannot
        accidentally route a turn at an exhausted seat."""
        email = (user_email or "").strip().lower()
        if not email:
            return None
        with self._conn() as c:
            self._ensure_seat_tables(c)
            row = c.execute(
                "SELECT token, exhausted_until FROM user_seat_auth "
                "WHERE user_email = ?", (email,)
            ).fetchone()
        if not row:
            return None
        if int(row[1] or 0) > int(time.time()):
            return None
        from neo.core import seat_token as _st
        tok = _st.unseal(row[0])
        if tok is None and row[0]:
            # A row we cannot decrypt (key rotated / lost, corrupt value) is
            # NO SEAT: the turn falls through to the next meter instead of
            # crashing the spawn. Logged without the value.
            log.error("seat token for %s could not be decrypted with the "
                      "vault key; treating the seat as not connected", email)
        return tok or None

    def seat_status(self, user_email: str) -> dict:
        """What a UI may see: that a seat is connected, and whether it is
        currently rate-limited. NEVER the token."""
        email = (user_email or "").strip().lower()
        with self._conn() as c:
            self._ensure_seat_tables(c)
            row = c.execute(
                "SELECT label, added_at, exhausted_until, last_error "
                "FROM user_seat_auth WHERE user_email = ?", (email,)
            ).fetchone()
        if not row:
            return {"connected": False, "label": None, "added_at": None,
                    "exhausted_until": 0, "exhausted": False,
                    "last_error": None}
        until = int(row[2] or 0)
        return {
            "connected": True,
            "label": row[0],
            "added_at": row[1],
            "exhausted_until": until,
            "exhausted": until > int(time.time()),
            "last_error": row[3],
        }

    def mark_seat_exhausted(self, user_email: str, until: int,
                            error: str | None = None) -> None:
        """Park this seat until ``until`` (epoch). Called when a spawn comes
        back rate-limited; the next spawn silently takes the API key."""
        email = (user_email or "").strip().lower()
        with self._conn() as c:
            self._ensure_seat_tables(c)
            c.execute(
                "UPDATE user_seat_auth SET exhausted_until = ?, last_error = ? "
                "WHERE user_email = ?",
                (int(until), (error or "")[:400] or None, email),
            )

    def note_meter_change(self, user_email: str | None,
                          meter: str) -> str | None:
        """Record which meter this person is on; return the PREVIOUS one when
        it just changed, else ``None``.

        A TRANSITION IS AN EVENT, A METER IS A STATE. Every finished turn
        calls this, so the only safe way to announce "your work moved off
        your seat" exactly once is to make the write itself the test: the
        UPDATE matches only when the stored value differs, so of two turns
        finishing in the same instant exactly one sees the change.

        Returns ``None`` — meaning "say nothing" — when there is no seat row
        for this person. Someone who never connected a seat has no "moved
        off" to hear about, and that is a property of the data, not a
        special case in the caller.
        """
        email = (user_email or "").strip().lower()
        meter = (meter or "").strip()
        if not email or not meter:
            return None
        try:
            with self._conn() as c:
                self._ensure_seat_tables(c)
                row = c.execute(
                    "SELECT last_meter FROM user_seat_auth WHERE user_email = ?",
                    (email,),
                ).fetchone()
                if row is None:
                    return None
                prev = (row[0] or "").strip()
                # THE GUARD IN THE WHERE CLAUSE IS THE LOCK. Two turns
                # finishing on the same meter both read the same `prev`, but
                # only the one that actually moves the stored value matches a
                # row — so the announcement cannot double-fire without adding
                # a transaction statement that this connection style would
                # have to fight the driver over.
                cur = c.execute(
                    "UPDATE user_seat_auth SET last_meter = ? "
                    "WHERE user_email = ? AND IFNULL(last_meter, '') <> ?",
                    (meter, email, meter),
                )
                changed = cur.rowcount == 1
            # The FIRST meter ever seen is not a change — there is no
            # "moved off" without a before.
            return prev if (changed and prev) else None
        except Exception:  # noqa: BLE001 — metering never breaks a turn
            return None

    def log_seat_turn(self, *, user_email: str | None, task_number: int | None,
                      source: str | None, meter: str,
                      input_tokens: int = 0, cost_usd: float = 0.0,
                      rate_limited: bool = False, detail: str | None = None,
                      now: int | None = None) -> None:
        """One row per finished turn. Never raises: accounting must not break
        a turn that already succeeded."""
        try:
            ts = int(now) if now is not None else int(time.time())
            with self._conn() as c:
                self._ensure_seat_tables(c)
                c.execute(
                    "INSERT INTO seat_meter_log (ts, user_email, task_number, "
                    "  source, meter, input_tokens, cost_usd, rate_limited, detail) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (ts, (user_email or "").strip().lower() or None,
                     int(task_number) if task_number else None,
                     source, meter, int(input_tokens or 0),
                     float(cost_usd or 0.0), 1 if rate_limited else 0,
                     (detail or "")[:400] or None),
                )
        except Exception:  # noqa: BLE001
            pass

    def seat_meter_rollup(self, user_email: str | None = None,
                          since: int | None = None) -> dict:
        """What the experiment actually measures: tokens and dollars by meter,
        plus every rate-limit event, so the seat's included tier can be read
        off real load instead of guessed."""
        since = int(since or 0)
        where = "ts >= ?"
        args: list = [since]
        if user_email:
            where += " AND user_email = ?"
            args.append(user_email.strip().lower())
        with self._conn() as c:
            self._ensure_seat_tables(c)
            rows = c.execute(
                f"SELECT meter, COUNT(*), SUM(input_tokens), SUM(cost_usd), "
                f"SUM(rate_limited) FROM seat_meter_log WHERE {where} "
                f"GROUP BY meter", args
            ).fetchall()
            limits = c.execute(
                f"SELECT ts, user_email, task_number, detail FROM seat_meter_log "
                f"WHERE {where} AND rate_limited = 1 ORDER BY ts DESC LIMIT 50",
                args
            ).fetchall()
        by_meter = {
            r[0]: {"turns": r[1], "input_tokens": int(r[2] or 0),
                   "cost_usd": round(float(r[3] or 0.0), 4),
                   "rate_limited": int(r[4] or 0)}
            for r in rows
        }
        return {
            "since": since,
            "by_meter": by_meter,
            "rate_limit_events": [
                {"ts": r[0], "user_email": r[1], "task_number": r[2],
                 "detail": r[3]} for r in limits
            ],
        }

    def list_org_domains(self) -> list[dict]:
        with self._conn() as c:
            self._ensure_org_tables(c)
            rows = c.execute(
                "SELECT domain, added_by, added_at FROM org_domains "
                "ORDER BY domain ASC"
            ).fetchall()
        return [{"domain": r[0], "added_by": r[1], "added_at": r[2]} for r in rows]

    def add_org_domain(self, domain: str, *, added_by: str | None = None,
                       now: int | None = None) -> None:
        d = (domain or "").strip().lower().lstrip("@")
        if not d or "." not in d:
            raise ValueError("invalid domain")
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            self._ensure_org_tables(c)
            c.execute(
                "INSERT INTO org_domains (domain, added_by, added_at) "
                "VALUES (?, ?, ?) ON CONFLICT(domain) DO NOTHING",
                (d, (added_by or "").strip().lower() or None, ts),
            )

    def remove_org_domain(self, domain: str) -> bool:
        d = (domain or "").strip().lower().lstrip("@")
        with self._conn() as c:
            self._ensure_org_tables(c)
            cur = c.execute("DELETE FROM org_domains WHERE domain = ?", (d,))
            return cur.rowcount > 0

    def email_allowed_by_db(self, email: str) -> bool:
        """DB-backed access check (additive to the env allowlist): allowed if
        open registration is on, OR the email is a known user, OR its domain is
        an enabled org domain. Best-effort; False on error."""
        e = (email or "").strip().lower()
        if not e:
            return False
        try:
            # OPEN REGISTRATION IS DEAD. Left on, the toggle silently
            # admitted ANY Google/MS account. The DB flag is ignored permanently — admission is invite or org-domain ONLY.
            # Re-enabling requires a deliberate CODE change reviewed by the
            # super admin, not a settings flip.
            if False and self.get_org_settings().get("allow_all_signins"):
                return True
            if self.get_user(e) is not None:
                return True
            if _removed_members.refused(self, e):
                return False
            if _deleted_accounts.refused(self, e):
                return False  # deleted their account; an open domain is no way back
            domain = e.rsplit("@", 1)[-1] if "@" in e else ""
            if domain and any(d["domain"] == domain for d in self.list_org_domains()):
                return True
        except Exception:
            return False
        return False

    def domain_is_allowed_org(self, email_or_domain: str) -> bool:
        """Is this email/domain part of an APPROVED partner org (org_domains)?
        Gates pulling external people into channels as guests. Deliberately does
        NOT honor allow_all_signins: open registration lets people sign IN, but it
        must not authorize inviting arbitrary outsiders into a team. Only domains
        an admin explicitly added (e.g. example.com, example.org) qualify."""
        v = (email_or_domain or "").strip().lower()
        domain = v.rsplit("@", 1)[-1] if "@" in v else v
        if not domain:
            return False
        try:
            return any(d["domain"] == domain for d in self.list_org_domains())
        except Exception:  # noqa: BLE001
            return False

    # --- Connection sharing policy (owner decision) --------------------
    # Per-connection knob for multiplayer: 'personal' (owner only),
    # 'approve' (participants may borrow, each use needs owner approval),
    # 'org' (any org member resolves it freely).

    def get_connection_sharing(self, slug: str) -> str:
        with self._conn() as c:
            row = c.execute(
                "SELECT policy FROM connection_sharing WHERE slug = ?", (slug,)
            ).fetchone()
            # Default 'approve' = the pre-policy behavior (borrowing existed
            # but every use needed the owner's approval).
            return (row[0] if row else "approve") or "approve"

    def set_connection_sharing(self, slug: str, policy: str, *, set_by: str) -> None:
        if policy not in ("personal", "approve", "org"):
            raise ValueError(f"bad sharing policy: {policy}")
        import time as _t
        with self._conn() as c:
            c.execute(
                "INSERT INTO connection_sharing (slug, policy, set_by, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(slug) DO UPDATE SET "
                "policy=excluded.policy, set_by=excluded.set_by, "
                "updated_at=excluded.updated_at",
                (slug, policy, set_by, int(_t.time())),
            )
            if policy == "personal":
                # "Only me" takes back every yes: going back to "ask me first"
                # later must not quietly let the same people in again.
                c.execute(
                    "UPDATE connection_grants SET status='revoked', updated_at=? "
                    "WHERE provider=? AND status='active'",
                    (int(_t.time()), (slug or "").strip().lower()))

    # --- Default browser runtime per connection -------------

    def get_connection_runtime(self, slug: str) -> str:
        with self._conn() as c:
            row = c.execute(
                "SELECT runtime FROM connection_runtime WHERE slug = ?", (slug,)
            ).fetchone()
            return (row[0] if row else "auto") or "auto"

    def set_connection_runtime(self, slug: str, runtime: str, *,
                               set_by: str) -> None:
        """Remember which runtime this connection should use.

        Deliberately NOT validated against a device list: labels come and go
        as boxes are paired and retired, and a stale label must degrade to
        "that device isn't reachable, pick another" at connect time rather
        than being rejected here. Only the shape is checked.
        """
        r = (runtime or "auto").strip()
        if not r or len(r) > 80 or "\n" in r or "\r" in r:
            raise ValueError(f"bad runtime: {runtime!r}")
        import time as _t
        with self._conn() as c:
            c.execute(
                "INSERT INTO connection_runtime (slug, runtime, set_by, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(slug) DO UPDATE SET "
                "runtime=excluded.runtime, set_by=excluded.set_by, "
                "updated_at=excluded.updated_at",
                (slug, r, set_by, int(_t.time())),
            )

    def all_connection_runtime(self) -> dict:
        with self._conn() as c:
            return {r[0]: r[1] for r in c.execute(
                "SELECT slug, runtime FROM connection_runtime")}

    def all_connection_sharing(self) -> dict:
        with self._conn() as c:
            return {r[0]: r[1] for r in c.execute(
                "SELECT slug, policy FROM connection_sharing")}

    # --- Task sharing (multi-user) --------------------------------------
    def share_task(
        self, task_number: int, email: str, *,
        shared_by: str | None = None, via: str = "manual", now: int | None = None,
        invite: bool = False,
    ) -> bool:
        """Grant a person access to a task by email (idempotent). Returns True
        if a new share row was written (False if it already existed).

        ``invite=True`` ALSO gives them a way in. A share row alone does not
        admit anyone: the login gate (``email_allowed_by_db``) accepts an org
        domain or a ``users`` row, and nothing else. So an external who was
        deliberately invited to a thread — and emailed "sign in with this
        address" — hit "You're not on the guest list" and could never read the
        thread they were invited to: added to a shared thread, then bounced at
        sign-in.

        Pass ``invite=True`` from the HUMAN invite paths only (the Share card,
        the in-app participant add) — not from the passive harvesters that
        record whoever happened to be on an email/Slack/Teams thread, which
        would grow the roster off a CC line. The role follows the usual domain
        rule in ``add_invited_user``: org domain -> member, anyone else ->
        guest (shared threads only, cannot open tasks)."""
        e = (email or "").strip().lower()
        if not e or not task_number:
            return False
        import time as _t
        ts = int(now if now is not None else _t.time())
        with self._conn() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO task_shares "
                "(task_number, email, shared_by, via, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (int(task_number), e, (shared_by or None), via, ts),
            )
            fresh = cur.rowcount > 0
        if invite:
            # Idempotent + never clobbers an existing member's role, so it is
            # safe on a repeat share. Outside the `with` block: add_invited_user
            # opens its own connection.
            try:
                self.add_invited_user(e, role="member", now=ts)
            except Exception as exc:  # noqa: BLE001 — the share stands either way
                import sys as _sys
                print(f"share_task: guest provisioning failed for {e}: {exc}",
                      file=_sys.stderr)
        return fresh

    def unshare_task(self, task_number: int, email: str) -> bool:
        e = (email or "").strip().lower()
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM task_shares WHERE task_number = ? AND email = ?",
                (int(task_number), e),
            )
            return cur.rowcount > 0

    def list_task_shares(self, task_number: int) -> list[dict]:
        """Who a task is shared with (for the owner's 'Shared with' UI)."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT email, shared_by, via, created_at FROM task_shares "
                "WHERE task_number = ? ORDER BY created_at",
                (int(task_number),),
            ).fetchall()
        return [
            {"email": r[0], "shared_by": r[1], "via": r[2], "created_at": r[3]}
            for r in rows
        ]

    def task_shares_for(self, task_numbers, *, conn=None) -> dict[int, list[dict]]:
        """{task_number: [{"email", "name"}]} for a whole page of tasks in ONE
        query (the task list's "shared with" chip) — never an N+1
        over the visible rows. ``name`` is the sharee's ``users.name`` when they
        have signed in, else None. Ordered by when each share was made. Tasks
        with no shares are absent. The caller passes only task numbers the
        viewer can already see; this reads nothing else."""
        tns = sorted({int(t) for t in (task_numbers or []) if t})
        if not tns:
            return {}
        out: dict[int, list[dict]] = {}
        # SQLite caps bound parameters (999 on old builds): chunk to be safe.
        with self._use(conn) as c:
            for i in range(0, len(tns), 500):
                chunk = tns[i:i + 500]
                ph = ",".join("?" for _ in chunk)
                rows = c.execute(
                    f"SELECT s.task_number, s.email, u.name FROM task_shares s "
                    f"LEFT JOIN users u ON u.email = s.email "
                    f"WHERE s.task_number IN ({ph}) "
                    f"ORDER BY s.task_number, s.created_at, s.email",
                    chunk,
                ).fetchall()
                for tn, email, name in rows:
                    nm = (name or "").strip() or None
                    out.setdefault(int(tn), []).append({"email": email, "name": nm})
        return out

    def task_shared_with(self, task_number: int, email: str, *, conn=None) -> bool:
        """True if the task is shared with this email (access check)."""
        e = (email or "").strip().lower()
        if not e or not task_number:
            return False
        with self._use(conn) as c:
            return c.execute(
                "SELECT 1 FROM task_shares WHERE task_number = ? AND email = ? LIMIT 1",
                (int(task_number), e),
            ).fetchone() is not None

    # --- Attachment "anyone with the link" shares -----------
    def share_attachment_public(
        self, task_number: int, filename: str, *, created_by: str | None = None,
        expires_at: int | None = None, now: int | None = None,
    ) -> dict:
        """Make ONE attachment openable without a session (idempotent).

        An existing unexpired row is kept as-is (so links already handed out
        keep working); an expired one is replaced (a fresh created_at, so the
        old links stay dead). Returns the live row. The CALLER authorizes
        (owner / super admin, or the approved publish path)."""
        import time as _t
        ts = int(now if now is not None else _t.time())
        fn = (filename or "").strip()
        if not task_number or not fn or "/" in fn or "\\" in fn:
            raise ValueError("task_number and a bare filename are required")
        cur = self.attachment_public_share(task_number, fn, now=ts)
        if cur is not None:
            return cur
        with self._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO attachment_public_shares "
                "(task_number, filename, created_by, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (int(task_number), fn, (created_by or None), ts,
                 (int(expires_at) if expires_at else None)),
            )
        return {"task_number": int(task_number), "filename": fn,
                "created_by": created_by or None, "created_at": ts,
                "expires_at": int(expires_at) if expires_at else None}

    def unshare_attachment_public(self, task_number: int, filename: str) -> bool:
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM attachment_public_shares "
                "WHERE task_number = ? AND filename = ?",
                (int(task_number), (filename or "").strip()),
            )
            return cur.rowcount > 0

    def attachment_public_share(
        self, task_number: int, filename: str, *, now: int | None = None,
    ) -> dict | None:
        """The LIVE share row for one attachment, or None (absent or expired).
        Fails CLOSED: a lookup error is "not shared"."""
        import time as _t
        ts = int(now if now is not None else _t.time())
        try:
            with self._conn() as c:
                r = c.execute(
                    "SELECT task_number, filename, created_by, created_at, "
                    "expires_at FROM attachment_public_shares "
                    "WHERE task_number = ? AND filename = ? LIMIT 1",
                    (int(task_number), (filename or "").strip()),
                ).fetchone()
        except Exception:  # noqa: BLE001 — never let a broken table open a door
            return None
        if not r:
            return None
        if r[4] is not None and int(r[4]) <= ts:
            return None
        return {"task_number": int(r[0]), "filename": r[1], "created_by": r[2],
                "created_at": int(r[3]),
                "expires_at": int(r[4]) if r[4] is not None else None}

    def list_attachment_public_shares(
        self, task_number: int, *, now: int | None = None,
    ) -> dict:
        """{filename: live share row} for one task (expired rows omitted)."""
        import time as _t
        ts = int(now if now is not None else _t.time())
        try:
            with self._conn() as c:
                rows = c.execute(
                    "SELECT task_number, filename, created_by, created_at, "
                    "expires_at FROM attachment_public_shares "
                    "WHERE task_number = ?",
                    (int(task_number),),
                ).fetchall()
        except Exception:  # noqa: BLE001
            return {}
        out = {}
        for r in rows:
            if r[4] is not None and int(r[4]) <= ts:
                continue
            out[r[1]] = {"task_number": int(r[0]), "filename": r[1],
                         "created_by": r[2], "created_at": int(r[3]),
                         "expires_at": int(r[4]) if r[4] is not None else None}
        return out

    def shared_task_numbers(self, email: str, *, conn=None) -> list[int]:
        """Task numbers shared with this email — so they surface in the
        recipient's task list alongside their own."""
        e = (email or "").strip().lower()
        if not e:
            return []
        with self._use(conn) as c:
            rows = c.execute(
                "SELECT task_number FROM task_shares WHERE email = ?", (e,),
            ).fetchall()
        return [int(r[0]) for r in rows]

    # --- Connection-sharing grants (Phase 3) ----------------------------
    def grant_connection(
        self, owner_email: str, borrower_email: str, provider: str, *,
        granted_by: str | None = None, now: int | None = None,
        app_mark: str | None = None,
    ) -> None:
        """Record an APPROVED borrow: borrower may use owner's provider
        connection. Idempotent; re-activates a revoked grant. ``app_mark``: the
        registration that was approved; without it an app that has a number
        does not honour the grant."""
        o = (owner_email or "").strip().lower()
        b = (borrower_email or "").strip().lower()
        p = (provider or "").strip().lower()
        if not (o and b and p) or o == b:
            return
        import time as _t
        ts = int(now if now is not None else _t.time())
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO connection_grants
                    (owner_email, borrower_email, provider, status, granted_by,
                     created_at, updated_at, app_mark)
                VALUES (?, ?, ?, 'active', ?, ?, ?, ?)
                ON CONFLICT(owner_email, borrower_email, provider) DO UPDATE SET
                    status='active', granted_by=excluded.granted_by,
                    updated_at=excluded.updated_at, app_mark=excluded.app_mark
                """,
                (o, b, p, (granted_by or o), ts, ts, app_mark),
            )

    def revoke_connection_grant(self, owner_email: str, borrower_email: str, provider: str) -> bool:
        o = (owner_email or "").strip().lower()
        b = (borrower_email or "").strip().lower()
        p = (provider or "").strip().lower()
        import time as _t
        with self._conn() as c:
            cur = c.execute(
                "UPDATE connection_grants SET status='revoked', updated_at=? "
                "WHERE owner_email=? AND borrower_email=? AND provider=?",
                (int(_t.time()), o, b, p),
            )
            return cur.rowcount > 0

    def connection_granted(self, borrower_email: str, owner_email: str, provider: str) -> bool:
        """True if ``borrower`` has an ACTIVE grant to use ``owner``'s
        ``provider`` connection."""
        b = (borrower_email or "").strip().lower()
        o = (owner_email or "").strip().lower()
        p = (provider or "").strip().lower()
        if not (b and o and p):
            return False
        with self._conn() as c:
            return c.execute(
                "SELECT 1 FROM connection_grants WHERE owner_email=? AND "
                "borrower_email=? AND provider=? AND status='active' LIMIT 1",
                (o, b, p),
            ).fetchone() is not None

    def list_connection_grants(self, *, owner_email: str | None = None,
                               borrower_email: str | None = None) -> list[dict]:
        """Active grants, filtered by owner and/or borrower (for the UI)."""
        where = ["status='active'"]
        params: list = []
        if owner_email:
            where.append("owner_email=?"); params.append(owner_email.strip().lower())
        if borrower_email:
            where.append("borrower_email=?"); params.append(borrower_email.strip().lower())
        with self._conn() as c:
            rows = c.execute(
                "SELECT owner_email, borrower_email, provider, granted_by, created_at "
                "FROM connection_grants WHERE " + " AND ".join(where),
                params,
            ).fetchall()
        return [
            {"owner_email": r[0], "borrower_email": r[1], "provider": r[2],
             "granted_by": r[3], "created_at": r[4]}
            for r in rows
        ]

    # --- Borrow-with-approval request lifecycle -------------------------
    # The pending/audit inbox on top of connection_grants: a teammate asks to
    # borrow an owner's connection; the owner approves (→ grant_connection) or
    # denies. A request never holds a token — only the fact of the ask.
    _BORROW_COLS = (
        "id, requester_email, owner_email, slug, reason, status, "
        "created_at, resolved_at, resolved_by"
    )

    @staticmethod
    def _borrow_row_to_dict(r) -> dict:
        return {
            "id": r[0], "requester_email": r[1], "owner_email": r[2],
            "slug": r[3], "reason": r[4], "status": r[5],
            "created_at": r[6], "resolved_at": r[7], "resolved_by": r[8],
        }

    def create_borrow_request(
        self, requester: str, owner: str, slug: str,
        reason: str | None = None, *, now: int | None = None,
    ) -> dict:
        """Create (or return the existing) PENDING borrow request for
        (requester, owner, slug). Idempotent: a second call while one is still
        pending returns the same row rather than stacking a duplicate."""
        rq = (requester or "").strip().lower()
        ow = (owner or "").strip().lower()
        sl = (slug or "").strip().lower()
        if not (rq and ow and sl):
            raise ValueError("requester, owner, and slug are required")
        if rq == ow:
            raise ValueError("cannot borrow from yourself")
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            existing = c.execute(
                f"SELECT {self._BORROW_COLS} FROM connection_borrow_requests "
                "WHERE requester_email=? AND owner_email=? AND slug=? "
                "AND status='pending' LIMIT 1",
                (rq, ow, sl),
            ).fetchone()
            if existing is not None:
                return self._borrow_row_to_dict(existing)
            cur = c.execute(
                "INSERT INTO connection_borrow_requests "
                "(requester_email, owner_email, slug, reason, status, created_at) "
                "VALUES (?, ?, ?, ?, 'pending', ?)",
                (rq, ow, sl, (reason or None), ts),
            )
            row = c.execute(
                f"SELECT {self._BORROW_COLS} FROM connection_borrow_requests WHERE id=?",
                (cur.lastrowid,),
            ).fetchone()
        return self._borrow_row_to_dict(row)

    def get_borrow_request(self, request_id: int) -> dict | None:
        with self._conn() as c:
            row = c.execute(
                f"SELECT {self._BORROW_COLS} FROM connection_borrow_requests WHERE id=?",
                (int(request_id),),
            ).fetchone()
        return self._borrow_row_to_dict(row) if row else None

    def list_borrow_requests_for_owner(
        self, owner_email: str, status: str | None = "pending",
    ) -> list[dict]:
        """Requests where ``owner_email`` is the OWNER (their approval inbox)."""
        o = (owner_email or "").strip().lower()
        if not o:
            return []
        q = (f"SELECT {self._BORROW_COLS} FROM connection_borrow_requests "
             "WHERE owner_email=?")
        params: list = [o]
        if status:
            q += " AND status=?"; params.append(status)
        q += " ORDER BY created_at DESC"
        with self._conn() as c:
            rows = c.execute(q, params).fetchall()
        return [self._borrow_row_to_dict(r) for r in rows]

    def list_borrow_requests_by(
        self, requester_email: str, status: str | None = None,
    ) -> list[dict]:
        """Requests the given user MADE (to track their status)."""
        rq = (requester_email or "").strip().lower()
        if not rq:
            return []
        q = (f"SELECT {self._BORROW_COLS} FROM connection_borrow_requests "
             "WHERE requester_email=?")
        params: list = [rq]
        if status:
            q += " AND status=?"; params.append(status)
        q += " ORDER BY created_at DESC"
        with self._conn() as c:
            rows = c.execute(q, params).fetchall()
        return [self._borrow_row_to_dict(r) for r in rows]

    def resolve_borrow_request(
        self, request_id: int, status: str, by_email: str, *,
        now: int | None = None,
    ) -> dict | None:
        """Mark a pending request approved|denied. Returns the updated row, or
        None if it doesn't exist / isn't pending. Does NOT write a grant — the
        approve endpoint calls grant_connection so authorization lives in one
        place."""
        st = (status or "").strip().lower()
        if st not in ("approved", "denied"):
            raise ValueError("status must be 'approved' or 'denied'")
        ts = int(now) if now is not None else int(time.time())
        by = (by_email or "").strip().lower() or None
        with self._conn() as c:
            cur = c.execute(
                "UPDATE connection_borrow_requests "
                "SET status=?, resolved_at=?, resolved_by=? "
                "WHERE id=? AND status='pending'",
                (st, ts, by, int(request_id)),
            )
            if cur.rowcount == 0:
                return None
            row = c.execute(
                f"SELECT {self._BORROW_COLS} FROM connection_borrow_requests WHERE id=?",
                (int(request_id),),
            ).fetchone()
        return self._borrow_row_to_dict(row) if row else None

    # --- Per-user thread read-state (unread indicator) ------------------
    def mark_task_read(
        self, user_email: str, task_number: int, last_read_id: int,
        now: int | None = None,
    ) -> None:
        """Advance a user's last-read marker for a task to ``last_read_id``
        (never decreases). Opening a thread calls this with the newest message
        id, clearing the unread indicator."""
        u = (user_email or "").strip().lower()
        if not u or not task_number:
            return
        import time as _t
        ts = int(now if now is not None else _t.time())
        with self._conn() as c:
            c.execute(
                """
                INSERT INTO task_reads (user_email, task_number, last_read_id, read_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_email, task_number) DO UPDATE SET
                    last_read_id = MAX(task_reads.last_read_id, excluded.last_read_id),
                    read_at = excluded.read_at
                """,
                (u, int(task_number), int(last_read_id or 0), ts),
            )

    def last_reads_for(self, user_email: str, *, conn=None) -> dict[int, int]:
        """{task_number: last_read_id} for a user — one query for the list."""
        u = (user_email or "").strip().lower()
        if not u:
            return {}
        with self._use(conn) as c:
            rows = c.execute(
                "SELECT task_number, last_read_id FROM task_reads WHERE user_email = ?",
                (u,),
            ).fetchall()
        return {int(r[0]): int(r[1]) for r in rows}

    def newest_messages(self, task_numbers: list[int], *, conn=None) -> dict[int, dict]:
        """{task_number: {"id", "author"}} for the newest REAL message per
        task — one windowed query, for the unread computation on the task list.

        "Real" is load-bearing (owner decision: "False over 10 waiting for
        reply or next step"). Without the filter the newest ROW won — so a
        ``progress`` stamp ("Done - worked 18 min"), an empty ``draft``/card
        row, or a ``reminder`` tick all lit the unread ring on threads where
        nothing had been said to anyone."""
        tns = [int(t) for t in (task_numbers or []) if t]
        if not tns:
            return {}
        ph = ",".join("?" for _ in tns)
        with self._use(conn) as c:
            rows = c.execute(
                f"""
                SELECT task_number, id, author FROM (
                    SELECT task_number, id, author,
                           ROW_NUMBER() OVER (PARTITION BY task_number ORDER BY id DESC) rn
                    FROM vulcan_thread_messages
                    WHERE task_number IN ({ph})
                      AND kind = 'message'
                      AND trim(body) <> ''
                      AND author <> 'reminder'
                ) WHERE rn = 1
                """,
                tns,
            ).fetchall()
        return {int(r[0]): {"id": int(r[1]), "author": (r[2] or "")} for r in rows}

    def newest_cards(self, task_numbers: list[int], *, conn=None) -> dict[int, list[dict]]:
        """{task_number: [card rows]} — the newest row per card identity
        (kind + draft_id/action_id) across many tasks in ONE windowed query.

        The same supersede rule ``get_vulcan_draft`` uses, batched: the caller
        decides which of these still want a human (``_card_is_pending``). Used
        by the task list to answer "does this thread need you?" without an
        N+1 read of every thread's whole message history."""
        tns = [int(t) for t in (task_numbers or []) if t]
        if not tns:
            return {}
        ph = ",".join("?" for _ in tns)
        with self._use(conn) as c:
            rows = c.execute(
                f"""
                SELECT task_number, kind, draft_meta_json, confirmed FROM (
                    SELECT task_number, kind, draft_meta_json, confirmed,
                           ROW_NUMBER() OVER (
                               PARTITION BY task_number, kind,
                                   COALESCE(NULLIF(draft_id, ''),
                                            NULLIF(action_id, ''),
                                            'row-' || id)
                               ORDER BY id DESC) rn
                    FROM vulcan_thread_messages
                    WHERE task_number IN ({ph})
                      AND kind IN ('draft', 'connect', 'secret', 'action_confirm')
                ) WHERE rn = 1
                """,
                tns,
            ).fetchall()
        out: dict[int, list[dict]] = {}
        for r in rows:
            out.setdefault(int(r[0]), []).append(
                {"kind": r[1] or "", "draft_meta_json": r[2], "confirmed": r[3] or 0}
            )
        return out

    def seed_primary_user(self, email: str, now: int | None = None) -> dict:
        """Idempotently ensure the bootstrap (primary) user row exists with
        is_primary=1 / role='owner'. This is the row legacy NULL-owner data
        attaches to once the flag is ON. Called from __init__ ONLY when
        VULCAN_MULTI_USER is set, so it is a no-op on the flag-OFF path."""
        e = (email or "").strip().lower()
        if not e:
            raise ValueError("email required")
        # A reserved test mailbox (example.com, *.test, ...) is never made the
        # owner of a LIVE database. The suites pin their primary to one, and
        # three stray opens of prod's state.db seeded it there as owner and
        # primary, where it got super-admin notices. Temp test
        # databases are unaffected.
        if _is_reserved_email(e):
            from neo.core import live_db_guard as _g
            if _g.is_protected(str(self.db_path)):
                raise ValueError(
                    f"refusing to seed reserved test address {e!r} as the "
                    f"primary owner of the live database {self.db_path}")
        ts = int(now) if now is not None else int(time.time())
        with self._conn() as c:
            existing = c.execute(
                "SELECT id, email, name, provider, role, is_primary, "
                "created_at, last_seen_at FROM users WHERE email = ?",
                (e,),
            ).fetchone()
            if existing is None:
                c.execute(
                    "INSERT INTO users (id, email, name, provider, role, "
                    "is_primary, created_at, last_seen_at) "
                    "VALUES (?, ?, ?, ?, 'owner', 1, ?, ?)",
                    (uuid.uuid4().hex, e, None, None, ts, ts),
                )
            elif not (existing[5] == 1 and existing[4] == "owner"):
                # Ensure an existing row is marked primary/owner without
                # disturbing the rest. Idempotent re-run safety. Skipped when
                # it already is: Store() calls this on every init with the
                # multi-user flag on, and a no-op UPDATE still takes the
                # write lock.
                c.execute(
                    "UPDATE users SET is_primary = 1, role = 'owner' "
                    "WHERE email = ?",
                    (e,),
                )
            row = c.execute(
                "SELECT id, email, name, provider, role, is_primary, "
                "created_at, last_seen_at FROM users WHERE email = ?",
                (e,),
            ).fetchone()
        return self._user_row_to_dict(row)

    def for_owner(self, owner_email: str | None) -> "Store":
        """Return a read-scoped view of this Store.

        `owner_email` None (flag OFF, or no scope) -> returns `self`, an
        UNFILTERED passthrough: every read returns every row, byte-identical
        to today. A non-None owner -> a ScopedStore whose owner-scoped reads
        are AND-ed with (owner_email = ? OR owner_email IS NULL), so the
        owner sees their own rows plus the legacy NULL-owner rows (no
        backfill needed). Writes pass through unchanged to the underlying
        Store."""
        e = (owner_email or "").strip().lower() or None
        if e is None:
            return self
        return ScopedStore(self, e)

    @classmethod
    def system(cls, db_path: Path, *, reason: str) -> "Store":
        """An EXPLICITLY unscoped Store for daemons, workers and pollers.

        Tenant-scope enforcement distinguishes two legitimate
        stores: a principal-bound ScopedStore on request paths, and this —
        a declared system context (reaper, triage sweep, watchdog) that
        genuinely operates across owners. Constructing via `Store.system`
        instead of bare `Store(...)` makes every unscoped context greppable
        and lets a later lint refuse undeclared ones. `reason` is recorded
        on the instance for diagnostics; behavior is identical to Store."""
        s = cls(db_path, _system_context=True)
        s._system_reason = reason
        return s


class AdminContextRequired(PermissionError):
    """An owner-scoped store was asked to perform org ADMINISTRATION.

    Membership, roles and removal are not tenant operations: the routes that
    do them are admin-gated and run on the system store (Store.system). A
    ScopedStore is the per-user view — the model's store — so it refuses
    rather than delegating, in every mode. Unlike UnscopedReadError this is
    not a migration signal; it is the permanent answer."""

    def __init__(self, what: str, owner: str | None = None):
        super().__init__(
            f"scoped store for {owner or '?'} cannot {what}: that is an "
            "admin-context action — run it on Store.system(...) behind an "
            "admin-gated route."
        )


class UnscopedReadError(RuntimeError):
    """A ScopedStore was asked for a Store method nobody has classified.

    Raised only when ECHO_SCOPE_ENFORCE=raise (Phase 3). Until then the
    call is delegated unchanged and logged once per method (warn mode), so
    an unclassified method is visible but never breaks production."""

    def __init__(self, method: str):
        super().__init__(
            f"Store.{method} is not classified for tenant scoping: add it to "
            "ScopedStore.SCOPE_SAFE (audited tenant-neutral) or override it "
            "with an owner-scoped variant. See docs/tenant-scope-triage.md."
        )
        self.method = method


class SystemContextRequired(UnscopedReadError):
    """A BACKGROUND method was reached through a per-user view.

    Pollers, reapers and expiry sweeps are not tenant operations: they run
    over every owner's rows on purpose, from a job that has no principal.
    They are therefore not part of the Phase 2 burn-down — "scoping" them
    would be wrong, not merely unwritten — so they live in their own
    registry and this is the permanent answer rather than a migration
    signal. Subclasses UnscopedReadError so raise-mode callers that already
    catch that keep working.
    """

    def __init__(self, name: str):
        RuntimeError.__init__(
            self,
            f"Store.{name} is a system-context method (poller / reaper / "
            "expiry sweep) and cannot be reached through a per-user scoped "
            "store. Run it on Store.system(..., reason=...)."
        )


# The shape get_self_driving returns for a thread that is off — reused for
# "not yours", so no caller can tell "not visible" from "not armed".
_SELF_DRIVING_OFF_SHAPE = {
    "enabled": False, "minutes": 2, "mode": None, "max_streak": 0,
    "on_seat": False, "resume": True, "suspended": False,
    "persona": "", "prompt": "", "prompt_edited": False,
}


class ScopedStore:
    """Owner-scoped read wrapper around a Store (multi-tenant).

    Constructed only via `Store.for_owner(<non-None email>)`, which only
    happens on the flag-ON path. It overrides the handful of list/read
    methods that should partition by owner, AND-ing each query with
    (owner_email = ? OR owner_email IS NULL). Every other attribute (all
    writers, all unrelated reads) is delegated unchanged to the wrapped
    Store via __getattr__, so this is a thin, additive overlay — it cannot
    affect behavior unless something asks for it by owner."""

    def __init__(self, base: "Store", owner_email: str):
        self._base = base
        self._owner = owner_email
        # Legacy NULL-owner rows (the single-tenant era's data) belong to
        # the PRIMARY user only. A newly-invited member must NOT inherit them —
        # they start on a clean slate. Non-primary members see strictly their
        # own rows. (Without this, turning multi-user on would expose every
        # existing task to every invited tester.)
        primary = _primary_email(getattr(base, "db_path", None))
        self._is_primary = bool(owner_email and primary) and owner_email == primary

    # ------------------------------------------------------------------ #
    # Tenant-scope classification registries (Phase 1).        #
    #                                                                      #
    # Every public Store method lives in exactly one of three places:      #
    #   - overridden here (owner-scoped variant),                          #
    #   - SCOPE_SAFE: audited tenant-neutral (org config, channel maps,    #
    #     event dedupe, service telemetry) — delegates silently,           #
    #   - SCOPE_PENDING: known but not yet migrated — delegates with a     #
    #     once-per-method warning so production telemetry shows which      #
    #     unscoped methods request paths actually hit,                     #
    #   - SCOPE_SYSTEM_ONLY: deliberately cross-owner background work      #
    #     (pollers, reapers, expiry sweeps) that no per-user view should   #
    #     ever call. Classified, NOT pending: it is never getting an       #
    #     owner-scoped variant, so it must not be counted as burn-down     #
    #     debt. Raise mode refuses it as SystemContextRequired.            #
    # A test asserts the union is exhaustive and disjoint, so a NEW Store  #
    # method fails CI until its author classifies it. Phase 3 flips        #
    # ECHO_SCOPE_ENFORCE to "raise", at which point PENDING must be empty  #
    # and an unclassified delegation becomes UnscopedReadError.            #
    # ------------------------------------------------------------------ #
    SCOPE_SAFE: frozenset = frozenset()      # populated below the class body
    SCOPE_PENDING: frozenset = frozenset()   # populated below the class body
    SCOPE_SYSTEM_ONLY: frozenset = frozenset()  # populated below the class body
    _unscoped_seen: set = set()              # process-wide warn-once memory
    _violation_tally: dict = {}              # (method,kind,mode,site) -> (hits, last_write)
    _VIOLATION_FLUSH_SECS = 60               # see _record_violation

    def __getattr__(self, name):
        # Anything not explicitly overridden delegates to the real Store —
        # but delegation of an unclassified method is telemetry (warn mode)
        # or an error (raise mode), never a silent unscoped read.
        val = getattr(self._base, name)
        if name.startswith("_") or not callable(val) or name in self.SCOPE_SAFE:
            return val
        if name in self.SCOPE_SYSTEM_ONLY:
            self._flag_unscoped(name, kind="system")
        elif name in self.SCOPE_PENDING:
            self._flag_unscoped(name, kind="pending")
        else:
            self._flag_unscoped(name, kind="unknown")
        return val

    @staticmethod
    def _scope_mode() -> str:
        """"warn" (delegate + log once) | "raise" (refuse) | "off".

        Phase 3 is the flip of this default, and the tempting version of it —
        default "raise" everywhere except ``VULCAN_ENV=prod`` — is a trap.
        VULCAN_ENV is set on exactly ONE of the five prod units (neo-web);
        neo-sessions, neo-slack, neo-email-send and neo-voice all run
        without it, so an env-keyed default would read four PRODUCTION
        services as non-prod and fail them closed. That is the same class of
        accident this workstream exists to remove, so the default stays
        "warn" in code and the flip is an explicit env var on the unit, set
        on STAGING first:

            ECHO_SCOPE_ENFORCE=raise    # staging soak, then prod

        The vulcan suite already runs in raise mode (neo/web/tests/conftest.py),
        so CI is strict even while deployments are not.
        """
        return (setting("SCOPE_ENFORCE") or "warn").strip().lower()

    def _flag_unscoped(self, name: str, *, kind: str) -> None:
        """kind: "unknown" (unclassified) | "pending" (burn-down debt) |
        "system" (background-only, permanent). Warn mode delegates and logs
        once either way — the soak must not change behaviour — so the kinds
        differ only in the message and in which error raise mode throws.

        Every flag is ALSO recorded in the scope_violations table before the
        log/raise, because a log line is not a product surface: reading the
        journal needs adm/systemd-journal membership the service user does
        not have, and a raise-mode refusal is invisible wherever the caller
        wraps the store call in try/except. The recording is best-effort and
        can never change the caller's outcome."""
        mode = self._scope_mode()
        if mode == "off":
            return
        try:
            f = sys._getframe(3)  # caller of the delegated method lookup
            where = f"{f.f_code.co_filename}:{f.f_lineno}"
        except Exception:  # noqa: BLE001
            where = "?"
        self._record_violation(name, kind=kind, mode=mode, where=where)
        if mode == "raise":
            if kind == "system":
                raise SystemContextRequired(name)
            raise UnscopedReadError(name)
        if name in ScopedStore._unscoped_seen:
            return
        ScopedStore._unscoped_seen.add(name)
        log.warning(
            "scope: %s Store.%s delegated UNSCOPED for owner=%s from %s",
            {"unknown": "UNCLASSIFIED", "pending": "pending",
             "system": "SYSTEM-ONLY"}.get(kind, kind),
            name, self._owner, where,
        )

    def _record_violation(
        self, name: str, *, kind: str, mode: str, where: str
    ) -> None:
        """Best-effort upsert into scope_violations. NEVER raises.

        Throttled per (method, kind, mode, call site): the FIRST hit always
        writes immediately — presence must never be lost, that is the whole
        point — and subsequent hits accumulate in memory and flush at most
        once a minute, so a hot unscoped read in a request loop cannot turn
        telemetry into a write storm. Pending hits are lost if the process
        exits mid-window; the row and its last_seen are not, and an exact
        count was never the signal."""
        key = (name, kind, mode, where)
        now = int(time.time())
        tally = ScopedStore._violation_tally
        pending, last_write = tally.get(key, (0, 0.0))
        pending += 1
        if last_write and (now - last_write) < ScopedStore._VIOLATION_FLUSH_SECS:
            tally[key] = (pending, last_write)
            return
        tally[key] = (0, now)
        try:
            with self._base._conn() as c:
                c.execute(
                    """INSERT INTO scope_violations
                           (method, kind, mode, where_from, owner_email,
                            hits, first_seen, last_seen)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(method, kind, mode, where_from) DO UPDATE SET
                           hits        = hits + excluded.hits,
                           owner_email = excluded.owner_email,
                           last_seen   = excluded.last_seen""",
                    (name, kind, mode, where, self._owner, pending, now, now),
                )
        except Exception:  # noqa: BLE001
            # Telemetry must never break the call it is describing — a
            # read-only db, a missing table on an old file, a locked write:
            # all of them lose the datapoint and nothing else.
            tally[key] = (pending, last_write)

    def for_owner(self, owner_email: str | None) -> "Store | ScopedStore":
        return self._base.for_owner(owner_email)

    def get_task(self, task_number, *, conn=None):
        """Owner-gated single-task read. Without this, ScopedStore delegates
        get_task to the base Store via __getattr__, letting a signed-in user
        reach another owner's task by number (the /api/tasks/{n}, draft-send,
        and confirm endpoints all call get_task). Restrict to this owner, a
        legacy NULL-owner row, or a task SHARED with this owner; return None
        (→ 404) otherwise.

        Shares resolve here (owner decision) so a shared task is visible
        through EVERY scoped read uniformly, instead of only on the handful of
        routes that happen to run their own ``task_shared_with`` check beside
        the scoped store. That check (api.py ``_can_access``, tasks.py
        ``_can_touch``) already grants a sharee full post/send/confirm access,
        so honoring it here matches the product's existing semantics rather
        than widening them — it closes the gap where the same task resolved on
        a route and vanished through the model's store."""
        task = self._base.get_task(task_number, conn=conn)
        if not task:
            return None
        return task if self._may_see(task, task_number) else None

    def get_tasks(self, task_numbers, *, conn=None) -> dict[int, dict]:
        """Batched get_task: one connection for the rows, then EXACTLY
        get_task's gate per row (owner, legacy NULL-owner for the primary,
        or a share). A number get_task would 404 is simply absent."""
        if conn is None:
            found = self._base.get_tasks(task_numbers)
            return {n: t for n, t in found.items() if self._may_see(t, n)}
        found = self._base.get_tasks(task_numbers, conn=conn)
        return {n: t for n, t in found.items() if self._may_see(t, n, conn=conn)}

    def _may_see(self, task: dict, task_number, conn=None) -> bool:
        owner = (task.get("owner_email") or "").strip().lower() or None
        if owner == self._owner:
            return True
        if owner is None and self._is_primary:  # legacy rows → primary only
            return True
        return self._shared_with_me(task.get("task_number", task_number), conn=conn)

    def _owns_task(self, task_number) -> bool:
        """Owner-column check ONLY — ignores task_shares. Used by the share
        writers, where "can see it" must not imply "can grant it"."""
        task = self._base.get_task(task_number)
        if not task:
            return False
        return self._owns_row(task.get("owner_email"))

    def _shared_with_me(self, task_number, conn=None) -> bool:
        """True when a task_shares row grants this principal access.

        Fail CLOSED: a share lookup that errors denies rather than grants, so
        a broken/missing shares table can never become an open door."""
        if not task_number:
            return False
        try:
            if conn is not None:
                return bool(self._base.task_shared_with(task_number, self._owner,
                                                        conn=conn))
            return bool(self._base.task_shared_with(task_number, self._owner))
        except Exception:  # noqa: BLE001
            return False

    def list_recent_tasks(self, limit: int = 20, *, conn=None) -> list[dict]:
        """Owner-scoped variant of Store.list_recent_tasks. Same columns and
        ordering; rows restricted to this owner OR legacy NULL-owner rows."""
        # Primary user also sees legacy NULL-owner rows; others see only theirs.
        owner_pred = (
            "(owner_email = ? OR owner_email IS NULL)"
            if self._is_primary else "owner_email = ?"
        )
        with self._base._use(conn) as c:
            rows = c.execute(
                f"""
                SELECT task_number, thread_ts, user_message, summary, status,
                       started_at, last_active_at,
                       task_kind, meeting_start_ms, meeting_end_ms, meeting_stage,
                       ai_title
                FROM tasks
                WHERE {owner_pred}
                  AND status != 'deleted'
                  AND archived_at = 0
                ORDER BY last_active_at DESC LIMIT ?
                """,
                (self._owner, limit),
            ).fetchall()
        return [
            {
                "task_number": r[0], "thread_ts": r[1], "user_message": r[2],
                "summary": r[3], "status": r[4],
                "started_at": r[5], "last_active_at": r[6],
                "task_kind": r[7], "meeting_start_ms": r[8],
                "meeting_end_ms": r[9], "meeting_stage": r[10],
                "ai_title": r[11],
            }
            for r in rows
        ]

    def search_tasks_fts(
        self,
        query: str,
        *,
        limit: int = 200,
        owner_email: str | None = None,
        all_owners: bool = False,
    ) -> list[dict]:
        """Owner-scoped BM25 search. The tenant predicate is applied IN THE
        SQL, next to the MATCH — a full-text index is exactly the place a
        cross-tenant leak would hide, because the ranking makes another
        user's task look like the best answer.

        ``owner_email`` / ``all_owners`` are accepted so a caller can hand
        either store the same call, but this view NEVER widens: all_owners is
        ignored, and an owner_email naming somebody else returns nothing."""
        other = (owner_email or "").strip().lower() or None
        if other is not None and other != self._owner:
            return []
        match = self._base._fts_match(query)
        if not match:
            return []
        owner_pred = (
            "(t.owner_email = ? OR t.owner_email IS NULL)"
            if self._is_primary else "t.owner_email = ?"
        )
        try:
            with self._base._conn() as c:
                self._base._ensure_tasks_fts(c)
                self._base._ensure_msgs_fts(c)
                head = c.execute(
                    f"{self._base._FTS_SELECT} AND {owner_pred} "
                    "ORDER BY bm25(tasks_fts) LIMIT ?",
                    (match, self._owner, int(limit)),
                ).fetchall()
                # Message bodies too — the tenant predicate rides on the
                # JOINED tasks row, so another user's thread can't surface
                # however well one of its messages matches.
                msgs = c.execute(
                    f"{self._base._MSG_FTS_SELECT} AND {owner_pred}"
                    f"{self._base._MSG_FTS_TAIL}",
                    # x5: message-level rows, several may belong to one task.
                    (match, self._owner, int(limit) * 5),
                ).fetchall()
            return self._base._merge_fts_rows(head, msgs)
        except sqlite3.Error as e:
            log.warning("search_tasks_fts (scoped) failed: %s", str(e)[:200])
            return []

    def search_tasks_by_topic(
        self,
        query: str,
        *,
        limit: int = 15,
        owner_email: str | None = None,
        all_owners: bool = False,
    ) -> list[dict]:
        """Owner-scoped variant: keyword search across THIS owner's tasks only
        (+ legacy NULL-owner rows for the primary), so a tenant's topic search
        never matches another user's tasks.

        The base method's ``owner_email`` / ``all_owners`` arguments are
        accepted so a caller can hand either store the same call, but a
        ScopedStore NEVER widens: ``all_owners=True`` is ignored (this view is
        bound to one owner by construction) and an ``owner_email`` naming
        somebody else returns nothing rather than that person's rows."""
        other = (owner_email or "").strip().lower() or None
        if other is not None and other != self._owner:
            return []
        toks = [t for t in re.split(r"\W+", (query or "").lower()) if len(t) >= 2]
        if not toks:
            return []
        clause = " OR ".join(
            "lower(user_message) LIKE ? OR lower(summary) LIKE ?"
            " OR lower(coalesce(ai_title,'')) LIKE ?" for _ in toks
        )
        owner_pred = (
            "(owner_email = ? OR owner_email IS NULL)"
            if self._is_primary else "owner_email = ?"
        )
        params: list = []
        for t in toks:
            params += [f"%{t}%", f"%{t}%", f"%{t}%"]
        with self._base._conn() as c:
            rows = c.execute(
                f"SELECT task_number, user_message, summary, last_active_at,"
                f" task_kind, ai_title "
                f"FROM tasks WHERE {owner_pred} AND status != 'deleted' AND ({clause}) "
                f"ORDER BY last_active_at DESC LIMIT ?",
                (self._owner, *params, limit),
            ).fetchall()
        return [
            {"task_number": r[0], "user_message": r[1], "summary": r[2],
             "last_active_at": r[3], "task_kind": r[4], "ai_title": r[5]}
            for r in rows
        ]

    def list_vulcan_messages(self, task_number: int, **kwargs) -> list[dict]:
        """Owner-gated transcript read. Finding a prior task and READING it are
        two steps, and only the first was scoped: the prior-work routine goes
        search -> list_vulcan_messages(task_number), so an unscoped transcript
        read hands over the other owner's message bodies even when the search
        behaved. Reuse this view's owner-gated get_task as the gate; a task
        this owner cannot see has no messages."""
        if not self.get_task(task_number, conn=kwargs.get("conn")):
            return []
        return self._base.list_vulcan_messages(task_number, **kwargs)

    def list_vulcan_messages_tail(self, task_number: int, limit: int, **kwargs) -> list[dict]:
        """Owner-gated like list_vulcan_messages."""
        if not self.get_task(task_number):
            return []
        return self._base.list_vulcan_messages_tail(task_number, limit, **kwargs)

    def list_vulcan_messages_of_kinds(self, task_number: int, kinds) -> list[dict]:
        """Owner-gated like list_vulcan_messages."""
        if not self.get_task(task_number):
            return []
        return self._base.list_vulcan_messages_of_kinds(task_number, kinds)

    def newest_vulcan_message(self, task_number: int, **kwargs) -> dict | None:
        """Owner-gated like list_vulcan_messages."""
        if not self.get_task(task_number, conn=kwargs.get("conn")):
            return None
        return self._base.newest_vulcan_message(task_number, **kwargs)

    def newest_vulcan_card(self, task_number: int, card_id: str, **kwargs) -> dict | None:
        """Owner-gated like list_vulcan_messages: a task this owner cannot
        see has no cards. (The pins route calls the unwrapped base after its
        own access check; a scoped caller gets the gate here.)"""
        if not self.get_task(task_number, conn=kwargs.get("conn")):
            return None
        return self._base.newest_vulcan_card(task_number, card_id, **kwargs)

    def vulcan_message_in_task(self, task_number: int, message_id: int, **kwargs) -> dict | None:
        """Owner-gated like list_vulcan_messages."""
        if not self.get_task(task_number, conn=kwargs.get("conn")):
            return None
        return self._base.vulcan_message_in_task(task_number, message_id, **kwargs)

    def recent_human_message_heads(self, task_numbers, **kwargs) -> dict[int, list[str]]:
        """Owner-gated: heads come back only for tasks this owner can see
        (owned or shared). A task number the caller cannot see is dropped
        before the query, so message text never crosses owners."""
        visible = self.get_tasks([n for n in task_numbers if n is not None])
        return self._base.recent_human_message_heads(sorted(visible), **kwargs)

    def readai_meetings_since(self, ts: int) -> list[dict]:
        """Owner-scoped variant: a teammate must NOT see another user's Read.AI
        meetings (titles, summaries, transcripts, action items) through the home
        / tasks aggregator. Legacy NULL-owner rows belong to the primary user."""
        owner_pred = (
            "(owner_email = ? OR owner_email IS NULL)"
            if self._is_primary else "owner_email = ?"
        )
        with self._base._conn() as c:
            rows = c.execute(
                f"""
                SELECT id, title, start_time_ms, end_time_ms, owner_email,
                       participants_json, summary, action_items_json,
                       transcript, report_url, fetched_at, indexed_at
                FROM readai_meetings
                WHERE end_time_ms IS NOT NULL AND end_time_ms >= ?
                  AND {owner_pred}
                ORDER BY end_time_ms DESC
                """,
                (ts, self._owner),
            ).fetchall()
        return [_readai_row_to_dict(r) for r in rows]

    # ---- Web calls: a call is visible exactly when its THREAD is ---------
    # Every method on the base keys off call_id or task_number, so one gate
    # covers all of them: resolve the call's task through this view's own
    # owner-gated get_task. A call over somebody else's thread does not exist
    # here — reads come back empty and writes are dropped, rather than raising,
    # so a stale call_id behaves like a closed call instead of a 500.
    def _web_call_visible(self, call_id: str) -> bool:
        row = self._base.get_web_call(call_id)
        return bool(row and self.get_task(row["task_number"]))

    def get_web_call(self, call_id: str):
        row = self._base.get_web_call(call_id)
        if not row or not self.get_task(row["task_number"]):
            return None
        return row

    def start_web_call(self, *, call_id, task_number, owner_email,
                       transport="web", minted=False, now):
        if not self.get_task(task_number):
            return {}
        return self._base.start_web_call(
            call_id=call_id, task_number=task_number, owner_email=owner_email,
            transport=transport, minted=minted, now=now,
        )

    def end_web_call(self, call_id: str, *, reason, now):
        if not self._web_call_visible(call_id):
            return None
        return self._base.end_web_call(call_id, reason=reason, now=now)

    def log_web_call_turn(self, *, call_id, task_number, message_id,
                          chars=None, asr_ms=None, post_ms=None, now):
        if not self.get_task(task_number):
            return 0
        return self._base.log_web_call_turn(
            call_id=call_id, task_number=task_number, message_id=message_id,
            chars=chars, asr_ms=asr_ms, post_ms=post_ms, now=now,
        )

    def stamp_web_call_reply(self, call_id: str, turn_row_id: int, reply_ms: int):
        if not self._web_call_visible(call_id):
            return None
        return self._base.stamp_web_call_reply(call_id, turn_row_id, reply_ms)

    def web_call_stats(self, call_id: str) -> dict:
        if not self._web_call_visible(call_id):
            return {"turns": 0, "asr_ms_median": None, "post_ms_median": None,
                    "reply_ms_median": None, "reply_ms_max": None}
        return self._base.web_call_stats(call_id)

    def web_call_turn_rows(self, call_id: str) -> list:
        if not self._web_call_visible(call_id):
            return []
        return self._base.web_call_turn_rows(call_id)

    def list_web_calls(self, task_number: int) -> list:
        if not self.get_task(task_number):
            return []
        return self._base.list_web_calls(task_number)

    def active_web_call_for_task(self, task_number: int):
        if not self.get_task(task_number):
            return None
        return self._base.active_web_call_for_task(task_number)

    def list_thread_tasks(self, *args, **kwargs) -> list[dict]:
        """The ``threads`` table predates multi-user and has no owner column, so
        the base method returns every Slack thread. To avoid leaking another
        user's thread metadata, a NON-primary user gets none; the primary user
        keeps the legacy full view."""
        if not self._is_primary:
            return []
        return self._base.list_thread_tasks(*args, **kwargs)

    # ------------------------------------------------------------------ #
    # Phase 2 tranche 1: task-keyed content, gated through    #
    # this view's owner-checked get_task. These tables carry no owner     #
    # column — message bodies, draft cards, shares, tool logs belong to   #
    # whichever task they hang off, so the task gate IS the tenant        #
    # predicate. A task this owner cannot see has no content.             #
    # ------------------------------------------------------------------ #

    def get_task_by_number(self, n: int):
        # The base wrapper calls base.get_task internally, silently
        # bypassing the owner gate — re-dispatch through this view.
        return self.get_task(n)

    def get_task_by_thread_ts(self, thread_ts: str):
        task = self._base.get_task_by_thread_ts(thread_ts)
        if not task:
            return None
        owner = (task.get("owner_email") or "").strip().lower() or None
        if owner == self._owner or (owner is None and self._is_primary):
            return task
        return None

    def get_vulcan_draft(self, task_number: int, draft_id: str):
        if not self.get_task(task_number):
            return None
        return self._base.get_vulcan_draft(task_number, draft_id)

    def get_vulcan_secret_card(self, task_number: int, card_id: str):
        if not self.get_task(task_number):
            return None
        return self._base.get_vulcan_secret_card(task_number, card_id)

    def update_vulcan_draft(self, task_number: int, draft_id: str, **kwargs) -> bool:
        if not self.get_task(task_number):
            return False
        return self._base.update_vulcan_draft(task_number, draft_id, **kwargs)

    def settle_matching_draft_cards(self, task_number: int, **kwargs) -> list[str]:
        if not self.get_task(task_number):
            return []
        return self._base.settle_matching_draft_cards(task_number, **kwargs)

    # The per-viewer draft body (neo/web/draft_voice.py). Two keys, so two
    # gates: the task must be visible to this owner, and the viewer is the
    # PRINCIPAL -- a scoped view asking for (or writing) somebody else's
    # rewrite of a shared proposal is the cross-viewer read this class
    # exists to refuse, not a request to honor. The request path reaches
    # these through an explicitly unwrapped ``_base`` (routes/tasks.py) and
    # the send path through Store.system, so neither changes behaviour here.
    def get_draft_materialization(
        self, task_number: int, draft_id: str, viewer_email: str,
    ):
        if (viewer_email or "").strip().lower() != self._owner:
            return None
        if not self.get_task(task_number):
            return None
        return self._base.get_draft_materialization(
            task_number, draft_id, viewer_email)

    def put_draft_materialization(
        self, task_number: int, draft_id: str, viewer_email: str, **kwargs
    ) -> None:
        if (viewer_email or "").strip().lower() != self._owner:
            raise UnscopedReadError(
                "ScopedStore.put_draft_materialization: refusing to write a "
                f"draft body for {viewer_email!r} as {self._owner!r}"
            )
        if not self.get_task(task_number):
            return None
        return self._base.put_draft_materialization(
            task_number, draft_id, viewer_email, **kwargs)

    def list_task_shares(self, task_number: int) -> list[dict]:
        if not self.get_task(task_number):
            return []
        return self._base.list_task_shares(task_number)

    def list_turn_tools(self, task_number: int, limit: int = 2000) -> list[dict]:
        if not self.get_task(task_number):
            return []
        return self._base.list_turn_tools(task_number, limit)

    def newest_messages(self, task_numbers: list[int]) -> dict[int, dict]:
        visible = [n for n in (task_numbers or []) if self.get_task(n)]
        return self._base.newest_messages(visible) if visible else {}

    def newest_cards(self, task_numbers: list[int]) -> dict[int, list[dict]]:
        visible = [n for n in (task_numbers or []) if self.get_task(n)]
        return self._base.newest_cards(visible) if visible else {}

    # ------------------------------------------------------------------ #
    # Phase 2 tranche 2: rows keyed by a guessable integer    #
    # id (triage_items, reminders, push_subscriptions,                    #
    # connection_borrow_requests). Reads return None/[] for a row this    #
    # owner cannot see; writers ASSERT the row's owner first and no-op /  #
    # refuse on a mismatch rather than filtering, so a guessed id can     #
    # never mutate someone else's row. Writers that take an explicit      #
    # owner argument raise on a cross-owner value — a scoped view acting  #
    # "as" somebody else is a caller bug, not a request to honor.         #
    # ------------------------------------------------------------------ #

    def _owns_row(self, owner_value: str | None) -> bool:
        owner = (owner_value or "").strip().lower() or None
        if owner == self._owner:
            return True
        return owner is None and self._is_primary

    def _require_self(self, email: str | None, what: str) -> str:
        e = (email or "").strip().lower() or None
        if e is not None and e != self._owner:
            raise ValueError(
                f"scoped store for {self._owner} cannot {what} for {e}")
        return self._owner

    # --- triage_items (owner col: owner_email; NULL -> primary) --------

    def add_triage_item(self, *, owner_email=None, **kwargs) -> int:
        owner = self._require_self(owner_email, "add a triage item")
        return self._base.add_triage_item(owner_email=owner, **kwargs)

    def list_triage_items(self, owner_email=None, **kwargs) -> list[dict]:
        # The base treats a None owner as "everything" — a scoped view never
        # widens, so None means this owner here.
        try:
            owner = self._require_self(owner_email, "list triage items")
        except ValueError:
            return []
        return self._base.list_triage_items(owner, **kwargs)

    def get_triage_item(self, item_id: int) -> dict | None:
        row = self._base.get_triage_item(item_id)
        if row and self._owns_row(row.get("owner_email")):
            return row
        return None

    def dismiss_triage_item(self, item_id: int) -> None:
        if self.get_triage_item(item_id):
            self._base.dismiss_triage_item(item_id)

    def keep_triage_item(self, item_id: int, now: int) -> None:
        if self.get_triage_item(item_id):
            self._base.keep_triage_item(item_id, now)

    def dismiss_all_triage_items(self, owner_email=None, priorities=None) -> int:
        try:
            owner = self._require_self(owner_email, "dismiss triage items")
        except ValueError:
            return 0
        return self._base.dismiss_all_triage_items(owner, priorities)

    # --- reminders (owner col: user_email) ------------------------------

    def create_reminder(self, *, user_email=None, **kwargs) -> int:
        owner = self._require_self(user_email, "create a reminder")
        return self._base.create_reminder(user_email=owner, **kwargs)

    def get_reminder(self, reminder_id: int) -> dict | None:
        row = self._base.get_reminder(reminder_id)
        if row and self._owns_row(row.get("user_email")):
            return row
        return None

    def list_reminders(self, *, user_email=None, **kwargs) -> list[dict]:
        try:
            owner = self._require_self(user_email, "list reminders")
        except ValueError:
            return []
        return self._base.list_reminders(user_email=owner, **kwargs)

    def list_due_reminders(self, now=None, limit: int = 200) -> list[dict]:
        # The poller runs on Store.system; a scoped view sees only its own.
        rows = self._base.list_due_reminders(now, limit)
        return [r for r in rows if self._owns_row(r.get("user_email"))]

    def advance_reminder(self, reminder_id: int, **kwargs) -> None:
        if self.get_reminder(reminder_id):
            self._base.advance_reminder(reminder_id, **kwargs)

    def complete_reminder(self, reminder_id: int, **kwargs) -> None:
        if self.get_reminder(reminder_id):
            self._base.complete_reminder(reminder_id, **kwargs)

    def cancel_reminder(self, reminder_id: int, user_email=None) -> bool:
        try:
            owner = self._require_self(user_email, "cancel a reminder")
        except ValueError:
            return False
        return self._base.cancel_reminder(reminder_id, owner)

    def update_reminder(self, reminder_id: int, *, user_email=None, **kwargs) -> bool:
        try:
            owner = self._require_self(user_email, "update a reminder")
        except ValueError:
            return False
        return self._base.update_reminder(reminder_id, user_email=owner, **kwargs)

    # --- task_continuations (owner col: user_email) ----------------------
    # The sweep (fire_due / mark_continuation / stalled_pickups)
    # runs on Store.system; the scoped surface is registration + self-service
    # reads only, mirroring reminders. Task visibility is enforced where the
    # token is — neo/web/routes/turn_store.py — a wake may only target the
    # turn's own task.

    def create_continuation(self, *, user_email=None, **kwargs) -> int:
        owner = self._require_self(user_email, "create a continuation")
        return self._base.create_continuation(user_email=owner, **kwargs)

    def get_continuation(self, cont_id: int) -> dict | None:
        row = self._base.get_continuation(cont_id)
        if row and self._owns_row(row.get("user_email")):
            return row
        return None

    def list_continuations(self, *, user_email=None, **kwargs) -> list[dict]:
        try:
            owner = self._require_self(user_email, "list continuations")
        except ValueError:
            return []
        return self._base.list_continuations(user_email=owner, **kwargs)

    def cancel_continuation(self, cont_id: int, user_email=None) -> bool:
        try:
            owner = self._require_self(user_email, "cancel a continuation")
        except ValueError:
            return False
        return self._base.cancel_continuation(cont_id, owner)

    # --- notifications (owner col: user_email) ---------------------------
    # NOTE: the writer (neo/core/notify_user.py::persist_inapp) always calls
    # Store.add_notification on the UNSCOPED base, same as notify_mention
    # already does for email/slack -- it's writing a row for the NOTIFIED
    # user, who is almost never the acting request's own identity. The
    # wrapper below exists for symmetry / any future self-service caller,
    # not as the live write path.

    def add_notification(self, *, user_email=None, **kwargs) -> int:
        owner = self._require_self(user_email, "add a notification")
        return self._base.add_notification(user_email=owner, **kwargs)

    def list_notifications(self, user_email, **kwargs) -> list[dict]:
        try:
            owner = self._require_self(user_email, "list notifications")
        except ValueError:
            return []
        return self._base.list_notifications(owner, **kwargs)

    def count_unread_notifications(self, user_email, **kwargs) -> int:
        try:
            owner = self._require_self(user_email, "count notifications")
        except ValueError:
            return 0
        return self._base.count_unread_notifications(owner, **kwargs)

    def mark_notifications_read(self, user_email, **kwargs) -> int:
        try:
            owner = self._require_self(user_email, "mark notifications read")
        except ValueError:
            return 0
        return self._base.mark_notifications_read(owner, **kwargs)

    def list_open_notifications(self, user_email, **kwargs) -> list[dict]:
        try:
            owner = self._require_self(user_email, "list notifications")
        except ValueError:
            return []
        return self._base.list_open_notifications(owner, **kwargs)

    def resolve_notifications(self, user_email, **kwargs) -> int:
        try:
            owner = self._require_self(user_email, "resolve notifications")
        except ValueError:
            return 0
        return self._base.resolve_notifications(owner, **kwargs)

    # --- push_subscriptions (owner col: user_email; key: endpoint) ------

    def upsert_push_subscription(self, *, user_email=None, **kwargs) -> None:
        owner = self._require_self(user_email, "register a push subscription")
        return self._base.upsert_push_subscription(user_email=owner, **kwargs)

    def list_push_subscriptions_for_user(self, user_email=None) -> list[dict]:
        try:
            owner = self._require_self(user_email, "list push subscriptions")
        except ValueError:
            return []
        return self._base.list_push_subscriptions_for_user(owner)

    def delete_push_subscription(self, endpoint: str) -> int:
        # Keyed by endpoint, not id — look the row's owner up before deleting.
        with self._base._conn() as c:
            row = c.execute(
                "SELECT user_email FROM push_subscriptions WHERE endpoint = ?",
                (endpoint,),
            ).fetchone()
        if row is not None and not self._owns_row(row[0]):
            return 0
        return self._base.delete_push_subscription(endpoint)

    # --- connection_borrow_requests (two-party rows) ---------------------
    # The requester and the credential owner may each see the row; only the
    # requester creates it and only the owner resolves it.

    def create_borrow_request(self, requester=None, owner=None, slug=None,
                              reason=None, *, now=None) -> dict:
        rq = self._require_self(requester, "create a borrow request")
        return self._base.create_borrow_request(rq, owner, slug, reason, now=now)

    def get_borrow_request(self, request_id: int) -> dict | None:
        row = self._base.get_borrow_request(request_id)
        if not row:
            return None
        parties = {(row.get("requester_email") or "").strip().lower(),
                   (row.get("owner_email") or "").strip().lower()}
        return row if self._owner in parties else None

    def list_borrow_requests_for_owner(self, owner_email=None, status="pending") -> list[dict]:
        try:
            owner = self._require_self(owner_email, "list borrow requests")
        except ValueError:
            return []
        return self._base.list_borrow_requests_for_owner(owner, status)

    def list_borrow_requests_by(self, requester_email=None, status=None) -> list[dict]:
        try:
            owner = self._require_self(requester_email, "list borrow requests")
        except ValueError:
            return []
        return self._base.list_borrow_requests_by(owner, status)

    def resolve_borrow_request(self, request_id: int, status: str,
                               by_email=None, *, now=None) -> dict | None:
        row = self._base.get_borrow_request(request_id)
        if not row or (row.get("owner_email") or "").strip().lower() != self._owner:
            return None  # only the credential owner approves or denies
        return self._base.resolve_borrow_request(
            request_id, status, self._owner, now=now)

    # ------------------------------------------------------------------ #
    # Phase 2 tranche 3: connection_grants (two-party rows)   #
    # and user_aliases. A grant is written by its owner's tap, never from #
    # here; either party may see or relinquish it. Alias writes           #
    # may only point at the principal — an alias aimed at someone else's  #
    # canonical email redirects THEIR routing/attribution.                #
    # connection_sharing / connection_runtime stay PENDING: they are      #
    # keyed by slug with no owner column, so scoping them needs the       #
    # Phase J connection-ownership join.                                  #
    # ------------------------------------------------------------------ #

    def grant_connection(self, owner_email=None, borrower_email=None,
                         provider=None, *, granted_by=None, now=None) -> None:
        """Refused. A grant lets somebody act through the owner's sign-in, and
        the owner says so with a tap (access_requests.decide, on the base
        store). This view is what a task gets, and a task is not the owner."""
        raise ValueError("a connection is shared by its owner's tap, "
                         "not by a task")

    def revoke_connection_grant(self, owner_email=None, borrower_email=None,
                                provider=None) -> bool:
        o = (owner_email or "").strip().lower()
        b = (borrower_email or "").strip().lower()
        if self._owner not in (o, b):  # owner revokes; borrower relinquishes
            return False
        return self._base.revoke_connection_grant(o, b, provider)

    def connection_granted(self, borrower_email=None, owner_email=None,
                           provider=None) -> bool:
        b = (borrower_email or "").strip().lower()
        o = (owner_email or "").strip().lower()
        if self._owner not in (b, o):
            return False
        return self._base.connection_granted(b, o, provider)

    def list_connection_grants(self, *, owner_email=None,
                               borrower_email=None) -> list[dict]:
        o = (owner_email or "").strip().lower() or None
        b = (borrower_email or "").strip().lower() or None
        if o is None and b is None:
            # No filter: both sides of the principal's own world, deduped.
            rows = self._base.list_connection_grants(owner_email=self._owner)
            seen = {(r["owner_email"], r["borrower_email"], r["provider"])
                    for r in rows}
            for r in self._base.list_connection_grants(
                    borrower_email=self._owner):
                key = (r["owner_email"], r["borrower_email"], r["provider"])
                if key not in seen:
                    rows.append(r)
            return rows
        if self._owner not in (o, b):
            return []
        return self._base.list_connection_grants(
            owner_email=o, borrower_email=b)

    def add_alias(self, alias=None, canonical=None, **kwargs) -> bool:
        if (canonical or "").strip().lower() != self._owner:
            return False  # fail closed: never redirect someone else's routing
        return self._base.add_alias(alias, self._owner, **kwargs)

    def list_aliases(self, canonical=None) -> list[dict]:
        try:
            owner = self._require_self(canonical, "list aliases")
        except ValueError:
            return []
        return self._base.list_aliases(owner)

    # ------------------------------------------------------------------ #
    # Phase 2 tranche 4: the long tail of task-keyed writers  #
    # and readers, gated through this view's owner-checked get_task —     #
    # titles, summaries, meeting lifecycle, progress notes, scheduled     #
    # sends, confirm cards, reply watches, shares, read markers — plus    #
    # the readai_meetings reads (owner column on the row). Writers no-op  #
    # (or return their falsy value) on an invisible task; a guessed task  #
    # number can neither read nor mutate.                                 #
    # ------------------------------------------------------------------ #

    def _visible(self, task_number, conn=None) -> bool:
        return bool(task_number) and self.get_task(task_number, conn=conn) is not None

    # task-gated writers (None return)
    def log_turn_tools(self, task_number, *args, **kwargs) -> None:
        if self._visible(task_number):
            self._base.log_turn_tools(task_number, *args, **kwargs)

    def update_meeting_times(self, task_number, **kwargs) -> None:
        if self._visible(task_number):
            self._base.update_meeting_times(task_number, **kwargs)

    def cancel_meeting_task(self, task_number) -> None:
        if self._visible(task_number):
            self._base.cancel_meeting_task(task_number)

    def set_meeting_stage(self, task_number, stage, **kwargs) -> None:
        if self._visible(task_number):
            self._base.set_meeting_stage(task_number, stage, **kwargs)

    def set_task_model(self, task_number, model) -> None:
        if self._visible(task_number):
            self._base.set_task_model(task_number, model)

    def set_task_runtime(self, task_number, runtime) -> None:
        if self._visible(task_number):
            self._base.set_task_runtime(task_number, runtime)

    def set_task_app_slug(self, task_number, app_slug) -> None:
        if self._visible(task_number):
            self._base.set_task_app_slug(task_number, app_slug)

    def set_task_starred(self, task_number, starred) -> None:
        if self._visible(task_number):
            self._base.set_task_starred(task_number, starred)

    def update_task(self, task_number, **kwargs) -> None:
        if self._visible(task_number):
            self._base.update_task(task_number, **kwargs)

    def reset_redispatch(self, task_number) -> None:
        # Every web composer turn resets the reaper's re-dispatch budget for
        # the thread it posts into, so this is a per-task request-path write
        # like update_task above — not SYSTEM-ONLY background work. It sat in
        # SCOPE_SYSTEM_ONLY until recently, which made it the last warn-mode
        # delegation prod logged; in raise mode the composer's defensive
        # except would have silently skipped the reset instead.
        if self._visible(task_number):
            self._base.reset_redispatch(task_number)

    def set_ai_title(self, task_number, title, **kwargs) -> None:
        if self._visible(task_number):
            self._base.set_ai_title(task_number, title, **kwargs)

    def set_provisional_title(self, task_number, title) -> None:
        if self._visible(task_number):
            self._base.set_provisional_title(task_number, title)

    def lock_title(self, task_number, title) -> None:
        if self._visible(task_number):
            self._base.lock_title(task_number, title)

    def set_summary_human(self, task_number, summary) -> None:
        if self._visible(task_number):
            self._base.set_summary_human(task_number, summary)

    def schedule_draft_send(self, task_number, draft_id, send_at, *,
                            created_by=None, now=None, approved=None) -> None:
        if self._visible(task_number):
            self._base.schedule_draft_send(
                task_number, draft_id, send_at,
                created_by=self._owner, now=now, approved=approved)

    def set_progress_note(self, task_number, **kwargs) -> None:
        if self._visible(task_number):
            self._base.set_progress_note(task_number, **kwargs)

    def touch_progress_note(self, task_number, now) -> None:
        if self._visible(task_number):
            self._base.touch_progress_note(task_number, now)

    def clear_progress_note(self, task_number) -> None:
        if self._visible(task_number):
            self._base.clear_progress_note(task_number)

    def set_live_preview(self, task_number, body, **kwargs) -> None:
        if self._visible(task_number):
            self._base.set_live_preview(task_number, body, **kwargs)

    def clear_live_preview(self, task_number) -> None:
        if self._visible(task_number):
            self._base.clear_live_preview(task_number)

    def add_email_reply_watch(self, *, conversation_id, task_number,
                              owner_email=None, subject, now) -> None:
        owner = self._require_self(owner_email, "add a reply watch")
        if self._visible(task_number):
            self._base.add_email_reply_watch(
                conversation_id=conversation_id, task_number=task_number,
                owner_email=owner, subject=subject, now=now)

    # task-gated writers/readers with falsy refusals
    def append_vulcan_message(self, *, task_number, **kwargs):
        if not self._visible(task_number):
            return None  # not written — never into another owner's thread
        return self._base.append_vulcan_message(
            task_number=task_number, **kwargs)

    # ---- Message reactions ---------------------------------------------- #
    #
    # The reaction routes call these on the unwrapped base after their own
    # get_task + _can_access check, so these overrides are not that gate —
    # they are the one that holds when some LATER caller reaches a reaction
    # through a per-user view. A reaction row names the reactor by EMAIL, so
    # an unscoped read of another owner's message ids is a disclosure of who
    # was in that thread, which is exactly the cross-owner read this gate
    # exists to prevent.
    # Task-keyed reads gate on the owner-checked get_task (as the message
    # rows they decorate do); the per-account emoji habits gate on self (as
    # get_user_settings does).

    def toggle_reaction(self, *, task_number, reactor=None, **kwargs):
        if not self._visible(task_number):
            return (False, [])  # never a reaction into another owner's thread
        return self._base.toggle_reaction(
            task_number=task_number,
            reactor=self._require_self(reactor, "react as another user"),
            **kwargs)

    def get_reactions_for_messages(self, message_ids, *, task_number=None, **kwargs):
        if task_number is not None:
            if not self._visible(task_number, conn=kwargs.get("conn")):
                return {}
            return self._base.get_reactions_for_messages(
                message_ids, task_number=task_number, **kwargs)
        # No task named: resolve each id's task off the reaction rows and keep
        # only the ones this owner can see. Ids with no reactions drop out
        # here anyway — they have nothing to return.
        ids = [int(i) for i in (message_ids or [])]
        if not ids:
            return {}
        with self._base._conn() as c:
            rows = c.execute(
                "SELECT DISTINCT message_id, task_number FROM message_reactions "
                f"WHERE message_id IN ({','.join('?' for _ in ids)})",
                tuple(ids),
            ).fetchall()
        seen: dict = {}
        allowed = []
        for mid, tnum in rows:
            if tnum not in seen:
                seen[tnum] = self._visible(tnum)
            if seen[tnum]:
                allowed.append(int(mid))
        if not allowed:
            return {}
        return self._base.get_reactions_for_messages(allowed, **kwargs)

    def add_reaction(self, *, task_number, **kwargs):
        # Neo's own reactor id is the only one this writes; it is not a
        # user, so there is no _require_self here — the task gate is the gate.
        if not self._visible(task_number):
            return False
        return self._base.add_reaction(task_number=task_number, **kwargs)

    def get_vulcan_message(self, message_id):
        row = self._base.get_vulcan_message(message_id)
        if not row or not self._visible(row["task_number"]):
            return None
        return row

    def list_task_reactions_since(self, task_number, since_ts, **kwargs):
        if not self._visible(task_number):
            return []
        return self._base.list_task_reactions_since(task_number, since_ts, **kwargs)

    def reactions_version(self, task_number, conn=None):
        if not self._visible(task_number, conn=conn):
            return 0  # an invisible task never looks like it changed
        return self._base.reactions_version(task_number, conn=conn)

    # ---- Message edits (same disclosure shape: text + editor email) ------ #

    def edit_vulcan_message(self, *, task_number, editor=None, **kwargs):
        if not self._visible(task_number):
            return None  # never an edit into another owner's thread
        return self._base.edit_vulcan_message(
            task_number=task_number,
            editor=self._require_self(editor, "edit as another user"),
            **kwargs)

    def get_message_edits(self, message_ids, *, task_number, **kwargs):
        if not self._visible(task_number, conn=kwargs.get("conn")):
            return {}
        return self._base.get_message_edits(
            message_ids, task_number=task_number, **kwargs)

    def edits_version(self, task_number, conn=None):
        if not self._visible(task_number, conn=conn):
            return 0
        return self._base.edits_version(task_number, conn=conn)

    def edit_note_pending(self, edit_id, *, task_number):
        if not self._visible(task_number):
            return False
        return self._base.edit_note_pending(edit_id, task_number=task_number)

    def take_pending_edit_notes(self, task_number, **kwargs):
        if not self._visible(task_number):
            return []
        return self._base.take_pending_edit_notes(task_number, **kwargs)

    # ---- Message feedback (same disclosure shape as reactions) ----------- #

    def set_message_feedback(self, *, task_number=None, rater=None, **kwargs):
        if task_number is not None and not self._visible(task_number):
            return None  # never a vote into another owner's thread
        return self._base.set_message_feedback(
            task_number=task_number,
            rater=self._require_self(rater, "rate a message as another user"),
            **kwargs)

    def get_feedback_for_messages(self, message_ids, *, task_number=None, **kwargs):
        if task_number is not None:
            if not self._visible(task_number, conn=kwargs.get("conn")):
                return {}
            return self._base.get_feedback_for_messages(
                message_ids, task_number=task_number, **kwargs)
        # No task named: resolve each id's task off the feedback rows and keep
        # only the ones this owner can see (as get_reactions_for_messages does).
        ids = [int(i) for i in (message_ids or [])]
        if not ids:
            return {}
        with self._base._conn() as c:
            rows = c.execute(
                "SELECT DISTINCT message_id, task_number FROM message_feedback "
                f"WHERE message_id IN ({','.join('?' for _ in ids)})",
                tuple(ids),
            ).fetchall()
        seen: dict = {}
        allowed = []
        for mid, tnum in rows:
            if tnum not in seen:
                seen[tnum] = self._visible(tnum)
            if seen[tnum]:
                allowed.append(int(mid))
        if not allowed:
            return {}
        return self._base.get_feedback_for_messages(allowed, **kwargs)

    def list_message_feedback(self, *, rater=None, **kwargs):
        # A scoped caller only ever reads its own votes; the super-admin
        # review feed goes through the unwrapped base (the route gates role).
        return self._base.list_message_feedback(
            rater=self._require_self(rater, "read another user's feedback"),
            **kwargs)

    def bump_emoji_usage(self, user_email, emoji, **kwargs):
        return self._base.bump_emoji_usage(
            self._require_self(user_email, "record emoji usage"),
            emoji, **kwargs)

    def top_emojis(self, user_email=None, **kwargs):
        e = (user_email or "").strip().lower() or None
        if e is not None and e != self._owner:
            return []  # another account's habits are not this viewer's to read
        return self._base.top_emojis(self._owner, **kwargs)

    def soft_delete_task(self, task_number, *, now=None) -> bool:
        return self._visible(task_number) and \
            self._base.soft_delete_task(task_number, now=now)

    # Lifecycle writers are task-keyed, so they take the same visibility gate
    # as every other task write: a scoped store must never be able to archive,
    # restore or PURGE somebody else's thread. purge_task especially — it is
    # the one irreversible call in this file.
    def archive_task(self, task_number, *, now=None) -> bool:
        return self._visible(task_number) and \
            self._base.archive_task(task_number, now=now)

    def restore_task(self, task_number) -> bool:
        return self._visible(task_number) and \
            self._base.restore_task(task_number)

    def purge_task(self, task_number) -> dict:
        if not self._visible(task_number):
            return {}
        return self._base.purge_task(task_number)

    def list_lifecycle_tasks(self, state: str, *, limit: int = 200,
                             conn=None) -> list[dict]:
        """Owner-scoped Archived / Deleted bin. Same predicate as
        list_recent_tasks: this owner, plus the legacy NULL-owner rows for the
        primary user only."""
        owner_pred = (
            "(owner_email = ? OR owner_email IS NULL)"
            if self._is_primary else "owner_email = ?"
        )
        return self._base._lifecycle_rows(
            state, limit=limit, owner_pred=owner_pred, params=(self._owner,),
            conn=conn)

    # Spend accounting is task-keyed, so it gets the same visibility gate as
    # every other task write: a scoped store must not be able to move the
    # dollar counter on somebody else's thread (owner decision). The
    # turn-finalize path passes the task it is actually running, so this is
    # a guard against a future caller, not a live condition.
    def add_task_cost(self, task_number, usd, turns: int = 1) -> None:
        if not self._visible(task_number):
            return None
        return self._base.add_task_cost(task_number, usd, turns)

    def set_task_cost(self, task_number, usd, turns: int = 0) -> None:
        if not self._visible(task_number):
            return None
        return self._base.set_task_cost(task_number, usd, turns)

    def cancel_scheduled_draft_send(self, task_number, draft_id) -> bool:
        return self._visible(task_number) and \
            self._base.cancel_scheduled_draft_send(task_number, draft_id)

    def delete_vulcan_draft(self, task_number, draft_id) -> bool:
        return self._visible(task_number) and \
            self._base.delete_vulcan_draft(task_number, draft_id)

    def confirm_vulcan_action(self, task_number, action_id) -> bool:
        return self._visible(task_number) and \
            self._base.confirm_vulcan_action(task_number, action_id)

    def confirm_vulcan_secret(self, task_number, card_id) -> bool:
        return self._visible(task_number) and \
            self._base.confirm_vulcan_secret(task_number, card_id)

    def get_progress_note(self, task_number):
        if not self._visible(task_number):
            return None
        return self._base.get_progress_note(task_number)

    def get_live_preview(self, task_number, conn=None):
        if not self._visible(task_number, conn=conn):
            return None
        return self._base.get_live_preview(task_number, conn=conn)

    def get_scheduled_draft_send(self, task_number, draft_id):
        if not self._visible(task_number):
            return None
        return self._base.get_scheduled_draft_send(task_number, draft_id)

    def email_reply_watch_for_task(self, task_number):
        if not self._visible(task_number):
            return None
        return self._base.email_reply_watch_for_task(task_number)

    # shares: only a task this owner can see is theirs to manage; the one
    # exception is acting on YOURSELF (checking / leaving a share).
    def share_task(self, task_number, email, *, shared_by=None,
                   via="manual", now=None, invite=False) -> bool:
        """Only the task's OWNER may grant access, and ``shared_by`` is forced
        to the principal so a share can't be attributed to someone else.

        Deliberately ``_owns_task`` and not ``_visible``: since get_task honors
        task_shares, a sharee can SEE the task — letting them re-share it would
        turn one grant into an open invite list the owner never approved.

        ``invite`` is forwarded so the in-app participant-add route can call
        THIS scoped writer (instead of unwrapping to ``base`` and bypassing the
        owner check) while still provisioning the recipient's way in."""
        if not self._owns_task(task_number):
            return False
        return self._base.share_task(task_number, email,
                                     shared_by=self._owner, via=via, now=now,
                                     invite=invite)

    def unshare_task(self, task_number, email) -> bool:
        """Owner revokes anyone; a sharee may only remove THEMSELVES."""
        e = (email or "").strip().lower()
        if e != self._owner and not self._owns_task(task_number):
            return False
        return self._base.unshare_task(task_number, e)

    def task_shares_for(self, task_numbers, *, conn=None) -> dict[int, list[dict]]:
        visible = [n for n in (task_numbers or []) if n and self._visible(n, conn=conn)]
        return self._base.task_shares_for(visible, conn=conn) if visible else {}

    def task_shared_with(self, task_number, email) -> bool:
        e = (email or "").strip().lower()
        if e != self._owner and not self._visible(task_number):
            return False
        return self._base.task_shared_with(task_number, e)

    def shared_task_numbers(self, email=None) -> list[int]:
        try:
            owner = self._require_self(email, "list shared tasks")
        except ValueError:
            return []
        return self._base.shared_task_numbers(owner)

    # read markers are per-user rows: pin them to the principal.
    def mark_task_read(self, user_email, task_number, last_read_id,
                       now=None) -> None:
        owner = self._require_self(user_email, "mark a task read")
        self._base.mark_task_read(owner, task_number, last_read_id, now)

    def last_reads_for(self, user_email=None) -> dict:
        try:
            owner = self._require_self(user_email, "read task markers")
        except ValueError:
            return {}
        return self._base.last_reads_for(owner)

    # readai_meetings carry owner_email on the row.
    def get_readai_meeting(self, meeting_id):
        row = self._base.get_readai_meeting(meeting_id)
        if row and self._owns_row(row.get("owner_email")):
            return row
        return None

    def has_readai_meeting(self, meeting_id) -> bool:
        return self.get_readai_meeting(meeting_id) is not None

    def search_readai_meetings(self, query, **kwargs) -> list[dict]:
        return [m for m in self._base.search_readai_meetings(query, **kwargs)
                if self._owns_row(m.get("owner_email"))]

    def upsert_readai_meeting(self, *, owner_email=None, **kwargs):
        owner = self._require_self(owner_email, "write a Read.AI meeting")
        return self._base.upsert_readai_meeting(owner_email=owner, **kwargs)

    # ------------------------------------------------------------------ #
    # users / org directory (tranche 5, policy call by the super admin).             #
    #                                                                      #
    # READS are ORG-SHARED: a member may see who is in the org — the same  #
    # list they already see in Gmail's composer, and the list the Home/Org #
    # UI renders. What they get for SOMEONE ELSE is a DIRECTORY VIEW:      #
    # id, email, name, role, is_primary. Audited against                   #
    # _user_row_to_dict, the stripped fields are ``provider`` (which IdP   #
    # the person signs in with — an auth detail, not directory data) and   #
    # ``last_seen_at`` (an activity signal: who is working when). The row  #
    # carries no token and no settings, so nothing credential-bearing is   #
    # reachable here. The principal's OWN row comes back complete.         #
    #                                                                      #
    # Per-user SETTINGS are private and pin to the principal — asking for  #
    # someone else's settings returns the defaults, never their row.       #
    #                                                                      #
    # WRITES are ADMIN-CONTEXT-ONLY: membership, roles and removal are     #
    # org administration, gated at the route (`_require_admin` in          #
    # neo/web/routes/org.py) and executed on the SYSTEM store. A scoped     #
    # view — the model's store — has no business minting a member or       #
    # changing a role, so it refuses rather than delegating.               #
    # ------------------------------------------------------------------ #

    _DIRECTORY_FIELDS = ("id", "email", "name", "role", "is_primary")

    def _directory_view(self, row: dict | None) -> dict | None:
        """Another member's row, reduced to directory fields."""
        if not row:
            return None
        return {k: row.get(k) for k in self._DIRECTORY_FIELDS}

    def _own_row(self, row: dict | None) -> bool:
        return bool(row) and (row.get("email") or "").strip().lower() == self._owner

    def _admin_only(self, what: str):
        raise AdminContextRequired(what, self._owner)

    def get_user(self, email: str) -> dict | None:
        row = self._base.get_user(email)
        if self._own_row(row):
            return row
        return self._directory_view(row)

    def get_user_by_email(self, email: str) -> dict | None:
        # The base spells this as an alias for get_user; re-dispatch through
        # SELF so the alias cannot become a way around the directory view.
        return self.get_user(email)

    def list_users(self) -> list[dict]:
        out = []
        for row in self._base.list_users():
            out.append(row if self._own_row(row) else self._directory_view(row))
        return out

    # --- per-user settings: private, pinned to the principal -----------

    def get_user_settings(self, user_email: str | None) -> dict:
        e = (user_email or "").strip().lower() or None
        if e is not None and e != self._owner:
            # Defaults, not their row — a scoped reader never learns another
            # person's timezone, confirm channels or homepage.
            return self._base.get_user_settings(None)
        return self._base.get_user_settings(self._owner)

    def set_user_settings(self, user_email: str | None, settings: dict, **kwargs) -> dict:
        owner = self._require_self(user_email, "write user settings")
        return self._base.set_user_settings(owner, settings, **kwargs)

    # --- Seat-first billing ---------------------------------- #
    #
    # A seat is licensed to a PERSON, so every one of these is scoped to the
    # owner exactly like their settings row above: a scoped reader can learn
    # whether THEY have a seat and what THEIR turns cost, never anybody
    # else's. The spawn path deliberately runs on the base store (see
    # spawn_options._base_store) because it acts for whichever requester it
    # was handed — that is infrastructure, not a user-facing read, and it is
    # the same split the per-turn cost writers use.

    def set_seat_token(self, user_email: str, *a, **kw) -> dict:
        owner = self._require_self(user_email, "store a seat token")
        return self._base.set_seat_token(owner, *a, **kw)

    def clear_seat_token(self, user_email: str) -> bool:
        owner = self._require_self(user_email, "remove a seat token")
        return self._base.clear_seat_token(owner)

    def get_seat_token(self, user_email: str) -> str | None:
        owner = self._require_self(user_email, "read a seat token")
        return self._base.get_seat_token(owner)

    def seat_status(self, user_email: str) -> dict:
        e = (user_email or "").strip().lower() or None
        if e is not None and e != self._owner:
            # "No seat" rather than their row — whether a colleague has
            # volunteered a seat is their business, not this reader's.
            return self._base.seat_status(self._owner)
        return self._base.seat_status(self._owner)

    def mark_seat_exhausted(self, user_email: str, *a, **kw) -> None:
        owner = self._require_self(user_email, "park a seat")
        return self._base.mark_seat_exhausted(owner, *a, **kw)

    def note_meter_change(self, user_email: str | None = None,
                          meter: str = "") -> str | None:
        return self._base.note_meter_change(self._owner, meter)

    def log_seat_turn(self, *, user_email: str | None = None, **kw) -> None:
        # Mis-attributing a turn would corrupt the very measurement this
        # table exists for, so a scoped writer can only write its own.
        return self._base.log_seat_turn(user_email=self._owner, **kw)

    def seat_meter_rollup(self, user_email: str | None = None,
                          since: int | None = None) -> dict:
        return self._base.seat_meter_rollup(user_email=self._owner, since=since)

    def has_owner_tasks(self, user_email: str | None) -> bool:
        # Whether somebody else uses the web app is their activity, not org
        # directory data.
        try:
            owner = self._require_self(user_email, "test task ownership")
        except ValueError:
            return False
        return self._base.has_owner_tasks(owner)

    # --- membership writes: administration, not a tenant action --------

    def upsert_user(self, email: str, *args, **kwargs):
        self._admin_only("create or update a user row")

    def add_invited_user(self, email: str, *args, **kwargs):
        self._admin_only("invite a user into the org")

    def set_user_role(self, email: str, role: str):
        self._admin_only("change a user's role")

    def remove_user(self, email: str, *, unless_super: bool = False,
                    slack_ids: Iterable[str] = ()) -> bool:
        self._admin_only("remove a user from the org")

    def change_member_role(self, email: str, role: str, *, actor: str):
        self._admin_only("change a user's role")

    def stray_primaries(self) -> dict:
        self._admin_only("look for leftover test primary rows")

    def remove_stray_primary(self, email: str, *, actor: str):
        self._admin_only("remove a leftover test primary row")

    def restore_stray_primary(self, email: str, *, actor: str):
        self._admin_only("put back a leftover test primary row")

    def seed_primary_user(self, email: str, now: int | None = None):
        self._admin_only("seed the primary user")

    # ------------------------------------------------------------------ #
    # Tranche 7: the task-keyed leftovers, change requests, skills.       #
    # Same shapes as tranche 4 — reads filter, writers no-op on a task    #
    # this principal cannot see, and an explicit cross-owner argument     #
    # raises rather than being silently rewritten.                        #
    # ------------------------------------------------------------------ #

    # --- task-keyed writers: invisible task -> no-op -------------------

    def apply_turn_meta(self, task_number: int, **kwargs) -> None:
        if not self._visible(task_number):
            return None
        return self._base.apply_turn_meta(task_number, **kwargs)

    def mark_scheduled_send(self, task_number: int, draft_id: str,
                            status: str) -> None:
        if not self._visible(task_number):
            return None
        return self._base.mark_scheduled_send(task_number, draft_id, status)

    def mark_task_pending_callback(self, task_number: int, answer: str,
                                   now: int) -> None:
        if not self._visible(task_number):
            return None
        return self._base.mark_task_pending_callback(task_number, answer, now)

    def clear_pending_callback_answer(self, task_number: int) -> None:
        if not self._visible(task_number):
            return None
        return self._base.clear_pending_callback_answer(task_number)

    def get_self_driving(self, task_number: int) -> dict:
        """Another owner's thread reads as OFF — the same answer the base
        gives for a task that does not exist, so no caller learns the
        difference between "not yours" and "not there"."""
        if not self._visible(task_number):
            return dict(_SELF_DRIVING_OFF_SHAPE,
                        minutes=self._base.SELF_DRIVING_DEFAULT_MINS)
        return self._base.get_self_driving(task_number)

    def set_self_driving(self, task_number: int, **kwargs) -> dict:
        if not self._visible(task_number):
            return dict(_SELF_DRIVING_OFF_SHAPE,
                        minutes=self._base.SELF_DRIVING_DEFAULT_MINS)
        return self._base.set_self_driving(task_number, **kwargs)

    def set_self_driving_suspended(self, task_number: int, suspended: bool) -> None:
        if not self._visible(task_number):
            return None
        return self._base.set_self_driving_suspended(task_number, suspended)

    # --- message-id-keyed writers: resolve the task, then gate ---------

    def set_message_turn_tools(self, msg_id: int, turn_tools_json: str) -> None:
        tn = self._base._task_number_for_message(msg_id)
        if tn is None or not self._visible(tn):
            return None
        return self._base.set_message_turn_tools(msg_id, turn_tools_json)

    def update_vulcan_message_body(self, msg_id: int, body: str) -> None:
        """A bare row id is a guessable integer: without the task lookup this
        is a one-line rewrite of any message in anyone's thread."""
        tn = self._base._task_number_for_message(msg_id)
        if tn is None or not self._visible(tn):
            return None
        return self._base.update_vulcan_message_body(msg_id, body)

    # --- meeting tasks --------------------------------------------------

    def create_meeting_task(self, *, owner_email: str | None = None, **kwargs):
        owner = self._require_self(owner_email, "create a meeting task")
        return self._base.create_meeting_task(owner_email=owner, **kwargs)

    def find_meeting_task(self, event_id: str) -> int | None:
        tn = self._base.find_meeting_task(event_id)
        if tn is None or not self._visible(tn):
            return None
        return tn

    def get_or_create_task(self, *, owner_email: str | None = None, **kwargs):
        """A task minted through a scoped store belongs to that principal —
        including when the caller passes owner_email=None, which on the base
        store means a legacy NULL-owner row."""
        owner = self._require_self(owner_email, "create a task")
        tn, created = self._base.get_or_create_task(owner_email=owner, **kwargs)
        if not created and not self._visible(tn):
            # The base RESUMES by (conversation_id, local_task_id) without
            # consulting the owner column, so a guessed conversation key would
            # otherwise hand this principal somebody else's thread to append
            # to. Forcing owner_email only fixes the mint path, not this one.
            raise ValueError(
                f"scoped store for {self._owner} cannot resume task {tn}: "
                "it belongs to another owner")
        return tn, created

    # --- recall helpers: filter to what this principal can see ---------

    def find_tasks_by_recent_summary(self, query: str, **kwargs):
        return [row for row in self._base.find_tasks_by_recent_summary(query, **kwargs)
                if self._visible(row[0])]

    def get_recent_tasks_by_thread(self, thread_ts: str, **kwargs) -> list[dict]:
        # The base row carries no owner_email column, so gate on the task.
        return [t for t in self._base.get_recent_tasks_by_thread(thread_ts, **kwargs)
                if self._visible(t.get("task_number"))]

    # --- triage roll-up -------------------------------------------------

    def triage_priority_counts(self, owner_email: str | None = None) -> dict:
        try:
            owner = self._require_self(owner_email, "count triage items")
        except ValueError:
            return {"high": 0, "medium": 0, "low": 0}
        return self._base.triage_priority_counts(owner)

    # --- change requests: requester_id IS the tenant key ----------------
    #
    # 29 of 34 live rows carry an email there; the five that carry a Slack
    # user id are legacy Slack-filed CRs, and they stay invisible to a scoped
    # caller rather than being guessed at — fail closed, and the Slack path
    # that owns them runs on the system store anyway.

    def create_change_request(self, *, requester_id=None, **kwargs):
        owner = self._require_self(requester_id, "file a change request")
        return self._base.create_change_request(requester_id=owner, **kwargs)

    def get_change_request(self, request_id):
        cr = self._base.get_change_request(request_id)
        if not cr or not self._owns_row(cr.get("requester_id")):
            return None
        return cr

    def list_change_requests(self, status=None, requester=None):
        if requester is not None:
            self._require_self(requester, "list another user's change requests")
        return self._base.list_change_requests(status=status,
                                               requester=self._owner)

    def update_change_request(self, request_id, **kwargs):
        if self.get_change_request(request_id) is None:
            return None
        return self._base.update_change_request(request_id, **kwargs)

    # --- per-user skill toggles ----------------------------------------

    def list_disabled_skills(self, user_email: str | None = None) -> set:
        try:
            owner = self._require_self(user_email, "read disabled skills")
        except ValueError:
            return set()
        return self._base.list_disabled_skills(owner)

    def set_skill_disabled(self, *, user_email: str | None = None, **kwargs) -> None:
        owner = self._require_self(user_email, "toggle a skill")
        return self._base.set_skill_disabled(user_email=owner, **kwargs)

    # ------------------------------------------------------------------ #
    # Tranche 9: Teams context + connected channels.                      #
    #                                                                      #
    # These rows are keyed by thread_key, which IS the task's thread_ts    #
    # (see the thread_channels schema comment), so the tenant key is the   #
    # thread's task. Which Teams channel someone's thread mirrors into is  #
    # their data, not infrastructure — hence real overrides here rather    #
    # than a SYSTEM_ONLY classification, even though every caller today    #
    # reaches them through an unwrapped ``base``.                          #
    # ------------------------------------------------------------------ #

    def _visible_thread(self, thread_key: str | None) -> bool:
        """True when any task anchored on this thread is visible to us.

        Fails CLOSED on an unknown thread: a thread with no task behind it
        has no owner to inherit, and guessing a thread_ts must not create
        one."""
        if not thread_key:
            return False
        try:
            rows = self._base.get_recent_tasks_by_thread(thread_key, limit=20)
        except Exception:  # noqa: BLE001
            return False
        return any(self._visible(r.get("task_number")) for r in rows)

    def connect_channel(self, thread_key: str, kind: str, *args, **kwargs):
        if not self._visible_thread(thread_key):
            return None
        return self._base.connect_channel(thread_key, kind, *args, **kwargs)

    def disconnect_channel(self, thread_key: str, kind: str) -> bool:
        if not self._visible_thread(thread_key):
            return False
        return self._base.disconnect_channel(thread_key, kind)

    def list_thread_channels(self, thread_key: str) -> list[dict]:
        if not self._visible_thread(thread_key):
            return []
        return self._base.list_thread_channels(thread_key)

    def get_teams_ctx(self, thread_ts: str) -> dict | None:
        """The conversation_id + service_url here are enough to POST into
        that Teams conversation, so this is a send capability, not a label."""
        if not self._visible_thread(thread_ts):
            return None
        return self._base.get_teams_ctx(thread_ts)

    def set_teams_ctx(self, thread_ts: str, *args, **kwargs):
        if not self._visible_thread(thread_ts):
            return None
        return self._base.set_teams_ctx(thread_ts, *args, **kwargs)

    def latest_teams_draft_channel(self, task_number: int) -> str | None:
        if not self._visible(task_number):
            return None
        return self._base.latest_teams_draft_channel(task_number)

    # ------------------------------------------------------------------ #
    # Tranche 10: pending approvals, now that the row carries its task.   #
    #                                                                      #
    # These two are the only members of the approval family a per-user     #
    # session reaches (api.py hands a SCOPED store to                      #
    # _confirm_task_action for the Teams confirm card), which is why they  #
    # could not simply be refused as system context in tranche 6. A row    #
    # with no task_number is Slack-born and stays invisible here — the     #
    # bot resolves those on the system store.                              #
    # ------------------------------------------------------------------ #

    def get_pending_approval(self, request_id):
        rec = self._base.get_pending_approval(request_id)
        if not rec or not self._visible(rec.get("task_number")):
            return None
        return rec

    def resolve_pending_approval(self, request_id, *args, **kwargs):
        """Approving releases a held reply into a Teams group. Resolving one
        you cannot see is a send on someone else's behalf, so this refuses
        rather than returning a cheerful False-as-already-resolved."""
        if self.get_pending_approval(request_id) is None:
            return False
        return self._base.resolve_pending_approval(request_id, *args, **kwargs)

    # ------------------------------------------------------------------ #
    # Tranche 11: the web-chat transcript (chat_messages).                 #
    #                                                                      #
    # ``user_id`` on this table is the SIGNED-IN EMAIL, not a Slack id —   #
    # the column comment says so and the three keyed methods already take  #
    # it as an argument, so scoping three of the four is just refusing to  #
    # answer for somebody else. The fourth is the actual hole:             #
    # ``update_chat_message`` is keyed by message id alone, so anything    #
    # holding an id could rewrite the body of a message in another         #
    # person's conversation — the same shape as the message-id writers     #
    # closed in tranche 7.                                                 #
    # ------------------------------------------------------------------ #

    def _owns_chat_message(self, message_id) -> bool:
        """Fails CLOSED on an unknown row: a chat id we cannot resolve has no
        owner to inherit, so it is never ours (note this deliberately does
        NOT route through ``_owns_row``'s NULL-means-primary rule, which is
        for legacy task rows, not for a row that simply is not there)."""
        try:
            owner = self._base._chat_message_owner(message_id)
        except Exception:  # noqa: BLE001
            return False
        if owner is None:
            return False
        return self._owns_row(owner)

    def add_chat_message(self, *, user_id=None, **kwargs):
        owner = self._require_self(user_id, "add a chat message")
        return self._base.add_chat_message(user_id=owner, **kwargs)

    def list_chat_messages(self, *, thread_ts, user_id=None) -> list[dict]:
        try:
            owner = self._require_self(user_id, "read the chat transcript")
        except ValueError:
            return []
        return self._base.list_chat_messages(thread_ts=thread_ts, user_id=owner)

    def list_chat_conversations(self, *, user_id=None, **kwargs) -> list[dict]:
        try:
            owner = self._require_self(user_id, "list chat conversations")
        except ValueError:
            return []
        return self._base.list_chat_conversations(user_id=owner, **kwargs)

    def update_chat_message(self, *, message_id, **kwargs):
        """No-op on a row that is not ours — the same answer a guessed
        triage/reminder id gets, rather than reporting whether it exists."""
        if not self._owns_chat_message(message_id):
            return None
        return self._base.update_chat_message(message_id=message_id, **kwargs)

    # ------------------------------------------------------------------ #
    # Tranche 12: per-app connection policy (sharing + default runtime).   #
    #                                                                      #
    # These two tables are keyed by SLUG with no owner column, which is    #
    # why they sat in PENDING — but the ownership they need already        #
    # exists outside the schema: ``org_apps.can_manage`` is what the       #
    # /integrations routes gate on today, so the join is a function call,  #
    # not a migration. Two populations share the tables:                   #
    #                                                                      #
    #   * no org_apps record  -> a platform integration every deployment   #
    #     ships with (ms_graph, clickup). Its policy is deployment config: #
    #     readable like the rest of SCOPE_SAFE, writable only by someone   #
    #     org_apps calls a manager, which for an ownerless slug means a    #
    #     super admin.                                                     #
    #   * an org_apps record  -> somebody's app, DEFAULT-PRIVATE, so the   #
    #     policy follows the record: visible to whoever may view the app,  #
    #     writable by whoever may manage it.                               #
    #                                                                      #
    # Unknown ownership stays CLOSED, the same posture the route takes.    #
    # ------------------------------------------------------------------ #

    def _app_policy_scope(self, slug: str) -> tuple[bool, bool]:
        """(may_read, may_write) for one slug's connection policy."""
        s = (slug or "").strip()
        if not s:
            return (False, False)
        try:
            from neo.domain import org_apps as _oa  # noqa: WPS433 — lazy: no import cycle, and
            #                        storage must import without the apps DB.
            has_record = _oa.get_spec(s) is not None
            may_write = bool(_oa.can_manage(s, self._owner))
            may_read = may_write or (not has_record) or bool(
                _oa.can_view(s, self._owner))
            return (may_read, may_write)
        except Exception:  # noqa: BLE001 — unknown ownership stays closed
            return (False, False)

    def _require_app_manager(self, slug: str, what: str) -> None:
        if not self._app_policy_scope(slug)[1]:
            raise ValueError(
                f"scoped store for {self._owner} cannot {what} {slug!r}")

    def get_connection_sharing(self, slug: str) -> str:
        """A policy you cannot see can never be the reason you are allowed to
        borrow somebody's credential, so an invisible slug reports the most
        restrictive value rather than the table's permissive default."""
        if not self._app_policy_scope(slug)[0]:
            return "personal"
        return self._base.get_connection_sharing(slug)

    def set_connection_sharing(self, slug: str, policy: str,
                               *, set_by: str | None = None) -> None:
        """Widening an app from 'personal' to 'org' opens its owner's
        credential to the whole org — governance, not a label. ``set_by`` is
        forced to the principal so the audit line cannot be spoofed."""
        self._require_app_manager(slug, "change the sharing policy of")
        return self._base.set_connection_sharing(slug, policy, set_by=self._owner)

    def get_connection_runtime(self, slug: str) -> str:
        """Hidden slugs report the default. The stored value is often a
        DEVICE LABEL ("the super admin's MacBook"), so this is not only a policy read."""
        if not self._app_policy_scope(slug)[0]:
            return "auto"
        return self._base.get_connection_runtime(slug)

    def set_connection_runtime(self, slug: str, runtime: str,
                               *, set_by: str | None = None) -> None:
        self._require_app_manager(slug, "change the default runtime of")
        return self._base.set_connection_runtime(slug, runtime, set_by=self._owner)

    def all_connection_runtime(self) -> dict:
        return {k: v for k, v in self._base.all_connection_runtime().items()
                if self._app_policy_scope(k)[0]}

    def all_connection_sharing(self) -> dict:
        return {k: v for k, v in self._base.all_connection_sharing().items()
                if self._app_policy_scope(k)[0]}



# Populated OUTSIDE the class body so the sets read as data, not code.
# SCOPE_SAFE: audited tenant-neutral methods (org domains/settings, event
# dedupe, channel registries, service telemetry) — reviewed
# against docs/tenant-scope-triage.md. SCOPE_PENDING: the Phase 2 burn-down
# list; shrink it by moving names to SCOPE_SAFE (with an audit) or by
# overriding them on ScopedStore. Never add to it except for a new method.
ScopedStore.SCOPE_SAFE = frozenset({
    # Which pool OS account runs whose turns (tenant boundary phase 3);
    # the worker pins and reads these with whatever store it holds.
    "turn_user_for",
    "assign_turn_user",
    "turn_users_of_task",
    "list_turn_users",
    # Per-turn latency telemetry (Goal 2): aggregates only reach the
    # unauthenticated probe; the rows carry no owner data.
    "log_turn_timing",
    "turn_latency_summary",
    # Neo's own scheduled jobs: which jobs THIS DEPLOYMENT runs and how
    # they went — org-level ops data with no owner or task on the row (E1).
    "list_scheduled_jobs",
    "get_scheduled_job",
    "upsert_scheduled_job",
    "set_scheduled_job_enabled",
    "record_scheduled_job_run",
    "list_scheduled_job_runs",
    # E4.1: which model each purpose runs on, and what every call cost —
    # org-level, no owner on the row; the routes are super-admin-written.
    "list_model_routes",
    "set_model_route",
    # Pure arithmetic on a message count — no row, no owner.
    "title_checkpoint",
    # Turns in flight: the worker's own bookkeeping, keyed by task; read and
    # written only by the daemon that runs the turns.
    "mark_turn_inflight",
    "clear_turn_inflight",
    # Turn-principal audit: host decisions about turns, no owner on the row.
    "log_turn_audit",
    "list_turn_audit",
    "bump_turn_inflight",
    "get_turn_inflight",
    "list_inflight_turns",
    "log_model_spend",
    "model_spend_summary",
    "add_org_domain",
    "any_teams_service_url",
    "claim_event",
    "count_scope_violations",
    "domain_is_allowed_org",
    "draft_body_hash",
    "email_allowed_by_db",
    "forget_channel",
    "get_channel_by_member_hash",
    "get_org_settings",
    "get_processed_event",
    "get_skill_last_used",
    "get_storage_policy",
    "get_teams_channel_approval",
    "get_triage_readai_cursor",
    "is_org_domain_email",
    "list_channel_members",
    "list_org_domains",
    "list_teams_channels",
    "lookup_channels_containing",
    "prune_processed_events",
    "scope_violations",
    "record_skill_use",
    "record_triage_run",
    "release_event",
    "remember_teams_channel",
    "remove_channel_membership",
    "remove_org_domain",
    "resolve_alias",
    "set_allow_all_signins",
    "set_org_defaults",
    "set_storage_policy",
    # The org default Home layout: one org_settings column, no
    # owner data; the route filters it per viewer and gates the write.
    "get_org_home_template",
    "set_org_home_template",
    "set_selfmod_suites_on",
    "set_app_scratch_max_mb",
    "set_teams_channel_approval",
    "upsert_channel_member_set",
    "upsert_channel_membership",
})
# NOT TENANT OPERATIONS. Two kinds live here, and neither is burn-down debt
# because neither has an owner-scoped variant worth writing:
#
#   1. Cross-owner background work — pollers, reapers, expiry sweeps, the
#      schedulers that scan every owner for what is due. Running over
#      everybody's rows from a job with no principal IS the job.
#   2. Per-surface plumbing that runs on the process-wide store — the Slack /
#      voice / email session and thread bookkeeping, the recall-summary chain,
#      the share-decision handshake, and the approval rows keyed by Slack user
#      id rather than by an owner email (no tenant key to scope on).
#
# Every caller was audited to run on Store.system or app.state.store; the only
# two files that build a ScopedStore — neo/web/routes/api.py and
# neo/web/routes/tasks.py — reach these only through an explicitly unwrapped
# ``base``. In raise mode a scoped caller gets SystemContextRequired, which is
# the correct answer forever, not a TODO.
ScopedStore.SCOPE_SYSTEM_ONLY = frozenset({
    # Names every member's model spend: read on the unwrapped base only,
    # through the granted ``usage`` app read.
    "model_spend_groups",
    "open_task_threads",         # which folders still belong to a thread
    "threads_handed_on",         # and the ones whose jobs another thread has now
    # Auto-ship: the sweep reads the roster of people who opted
    # in (every user's settings row) and each one's selfmod-card tasks, on the
    # unwrapped base -- cross-owner by design, never a per-user view's call.
    "list_users_with_setting_on",
    "list_tasks_with_selfmod_cards",
    # Writes ANOTHER account's hands-free recorder flag: super-admin route
    # POST /api/voice-sessions/optin and tools/voice_session.py, both on base.
    "set_voice_debug_recording",
    # Signal bell: notify_user.reconcile_open checks whether an
    # open bell row's card was sent / its branch shipped / its thread was
    # answered. It runs on the unwrapped base from the bell route, scoped by
    # the bell row it is reconciling (already the viewer's own).
    "card_row_state",
    "latest_promotion_status",
    "human_posted_since",
    # Promotion ledger reads (org-level ops data: a branch's selfmod_promotions
    # rows, no owner or task on them; the same class as latest_promotion_status).
    "promotion_ledger",
    "promoted_since",
    # newest_vulcan_card, vulcan_message_in_task and recent_human_message_heads
    # are owner-gated ScopedStore overrides (they return message text by task number).
    # App-bound threads (Ask Neo): the /api/org/apps/{slug}/ask
    # route authorizes the viewer with org_apps.can_view and passes the
    # session email; the turn resolves the binding by task number. Both run
    # on app.state.store / the unwrapped base.
    "app_thread_for",
    "bind_app_thread",
    "app_binding_for_task",
    # "Anyone with the link" attachment grants. Authorized by the
    # ROUTE (task owner or super admin) or verified with no principal at all
    # (a signed link opened logged-out), so every caller holds ``base``. A
    # per-user view has no business minting or reading them.
    "share_attachment_public",
    "unshare_attachment_public",
    "attachment_public_share",
    "list_attachment_public_shares",
    "bump_redispatch",
    # The 30-day auto-purge sweep over the Deleted bin: cross-owner by
    # definition, and never reachable from a per-user view.
    "tasks_due_for_purge",
    "claimed_sent_message_ids",
    "clear_draft_materializations",
    "clear_empty_placeholder",
    "clear_pending_recall_summary",
    "claim_pending_share",
    "clear_pending_share_decision",
    # The autopilot HOLD, set and cleared only by poll_self_driving — the
    # same cross-owner sweep that owns list_self_driving_tasks and
    # mark_self_driving_checked, and never reachable from a per-user view.
    "clear_self_driving_wait",
    # The stuck-pickup read and the sweep's one-way fired transition: both
    # run unwrapped (continuations._base) on the system store. The per-user
    # surface is create/get/list/cancel, overridden above — see the
    # task_continuations override block.
    "stalled_pickups",
    "create_pending_approval",
    "create_pending_email_send",
    "deactivate_email_reply_watch",
    "delete_test_tasks_older_than",
    "expire_old_pending_approvals",
    "expire_old_pending_email_sends",
    "find_confirmation_thread_by_address",
    "get_claude_json_mtime",
    "get_confirmation_thread",
    "get_last_topic_summary",
    "get_most_recent_thread_for_user",
    "get_or_create_session",
    "get_pending_email_send",
    "get_pending_recall_summary",
    "get_pending_recall_summary_by_message_ts",
    "get_pending_share_decision",
    "get_recent_empty_placeholder",
    "get_session",
    "get_thread_summary",
    "list_active_email_reply_watches",
    "list_draft_materializations",
    "list_due_meeting_tasks",
    "list_due_scheduled_sends",
    "cards_without_an_answer",
    "list_expired_pending_shares",
    "list_meeting_tasks_for_prep",
    # Helper of stalled_pickups (the "since the last human message" anchor);
    # runs on the system store with the sweep.
    "last_human_message_at",
    "list_old_threads_for_new_thread",
    "list_open_threads_for_user",
    "list_orphaned_running_tasks",
    "list_pending_callback_answers_for_thread",
    "list_resolved_unposted_approvals",
    "list_resolved_unsent_email_sends",
    "list_self_driving_tasks",
    "list_teams_ctx",
    "mark_approval_posted",
    # Sweep-side twin of stalled_pickups (see that entry).
    "mark_continuation",
    "mark_email_send_discarded",
    "mark_email_send_sent",
    "mark_self_driving_checked",
    "move_task_thread_pointer",
    "record_empty_placeholder",
    "record_pending_recall_summary",
    "record_thread_recall_chain",
    "resolve_pending_email_send",
    "revert_task_thread_pointer",
    "save_session",
    "set_claude_json_mtime",
    "set_confirmation_thread",
    "set_last_topic_summary",
    "pending_share_by_prompt",
    "set_pending_share_decision",
    "set_self_driving_wait",
    "set_task_reaper_fields",
    "set_thread_summary",
    "sweep_expired_triage_items",
    "touch",
    "touch_email_reply_watch",
})


# EMPTY as of tranche 12 — every public Store method is now
# either overridden with an owner-scoped variant, audited into SCOPE_SAFE, or
# declared SCOPE_SYSTEM_ONLY. The burn-down is the Phase 3 gate: flipping
# ECHO_SCOPE_ENFORCE to "raise" is only honest when nothing is silently
# delegating, so this set staying empty is enforced by a test, not by
# etiquette. A NEW method lands in neither registry and fails the ratchet,
# which is the intended way to notice it.
ScopedStore.SCOPE_PENDING = frozenset()

# --------------------------------------------------------------------------- #
# Turn context: which task is this code running inside?                        #
# --------------------------------------------------------------------------- #
#
# A wrapper Neo calls from a turn (buffer.publish, and anything that follows
# it) has to be able to find the thread it is acting for, so the outward action
# can settle its own card. Two signals, in order:
#
#   1. ``ECHO_TASK_NUMBER`` — stamped into every session's environment by
#      neo_session/runner. This is the reliable one: it survives the ``cd
#      <code dir>`` that every documented snippet opens with.
#   2. The working directory, when it IS a task workspace. Covers a turn that
#      never cd'd, and anything run by hand from inside a workspace.
#
# The workspace directory name is NOT the task number (CLAUDE.md: workspace
# "thread-triage-254" was another task) — it carries the thread_ts, which is what
# the tasks table is keyed on.

def default_state_db() -> str:
    """Path to state.db, honouring the test override (NEO_STATE_DB)."""
    from neo.core.paths import state_db_path
    return state_db_path()


def open_default_store():
    """The Store on the default state.db, or None if it isn't reachable.

    Fail-open by design: callers use this for best-effort bookkeeping on the
    side of real work (settling a card after a post went out), and that work
    must never break because the DB is missing — notably in the app sandbox,
    which has no DB at all.
    """
    try:
        db = default_state_db()
        if not os.path.exists(db):
            return None
        from pathlib import Path as _Path

        return Store.system(_Path(db), reason="best-effort turn bookkeeping (open_default_store)")
    except Exception:  # noqa: BLE001
        return None


def task_number_for_workspace(path) -> int | None:
    """Resolve a task workspace directory (or a path inside one) to the GLOBAL
    task number, or None when it isn't one."""
    try:
        from pathlib import Path as _Path

        ws = _Path(path).resolve()
        for cand in (ws, *ws.parents):
            name = cand.name
            if not name.startswith("thread-"):
                continue
            thread_ts = name[len("thread-"):]
            if not thread_ts:
                return None
            store = open_default_store()
            if store is None:
                return None
            row = store.get_task_by_thread_ts(thread_ts)
            return int(row["task_number"]) if row else None
        return None
    except Exception:  # noqa: BLE001
        return None


def current_task_number() -> int | None:
    """The task this code is running inside, or None when that's unknowable."""
    raw = (setting("TASK_NUMBER") or "").strip()
    if raw.isdigit():
        return int(raw)
    try:
        return task_number_for_workspace(os.getcwd())
    except Exception:  # noqa: BLE001
        return None
