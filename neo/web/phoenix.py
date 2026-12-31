"""Phoenix: retire a poorly-performing thread and restart it from its ashes.

The phoenix button is a manual button on a poorly performing thread. One tap:

  1. reads the thread — messages, NOTES.md, thumbs feedback, armed reminders,
     pending approval cards, detached jobs;
  2. ranks the EMOTIONAL INTENT of every user message (one batched model call,
     cached per message in ``phoenix_emotions`` so nothing is scored twice);
  3. writes a post-mortem (one model call): where we are, what is blocked and
     on whom, "What upset you most" (with root cause + concrete resolution),
     "What you liked most" (with why it worked), do / don't / keep-doing rules;
  4. mints a FRESH task for the same owner whose first message is that
     post-mortem (posted as ``task:<old>`` so the brain knows it is a handoff,
     not the user talking) and whose first work item is resolving the top
     upset itself — never re-asking the user;
  5. copies NOTES.md into the new workspace under a handoff header carrying the
     priority list and the rules, RE-POINTS the old thread's armed reminders
     and job wakes (rows are updated, never duplicated), LISTS pending cards
     (they stay actionable in the old thread — never duplicated);
  6. retires the old thread: its worker is stopped, it is marked done, a
     final message links forward, it loses its star and is ARCHIVED; the new
     thread inherits the star, shares, model/runtime and self-driving setup. Live detached jobs are NOT killed — they are
     handed forward (named in the summary, their wakes re-pointed).

Deterministic sections (reminders, cards, jobs, feedback, ordering of the
upset/liked lists, the health score) never come from the model. The model only
writes prose: root causes, resolutions, the status narrative and rules. When
the model is unavailable every section still renders from the data.

PHASE 2 SEAMS (Avery's addenda D/H/I, not built yet): every Phoenix writes a
``phoenix_lineage`` row (parent -> child, generation, mode, fitness snapshot,
the post-mortem as structured JSON). The 3-hour sweep, ask-mode offers,
opt-in worst-10% auto mode, fitness-weighted lessons ledger and inheritance
all read from that table and from :func:`health` — ``mode`` is already a
column ('manual' today; 'offer' / 'auto' later).
"""
from __future__ import annotations

import json
import inspect
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable, Optional

from neo.core import safe_files
from neo.core.shared_prompts import PRONOUN_RULE

log = logging.getLogger("neo.web.phoenix")

# --------------------------------------------------------------------------- #
# Schema (lazy, idempotent — kept here so the feature is one module)           #
# --------------------------------------------------------------------------- #

_SCHEMA = """
CREATE TABLE IF NOT EXISTS phoenix_lineage (
    parent_task      INTEGER PRIMARY KEY,   -- one successor per thread (idempotency)
    child_task       INTEGER NOT NULL,
    generation       INTEGER NOT NULL,      -- 1 = first rebirth; child of gen N is N+1
    mode             TEXT NOT NULL,         -- manual (Phase 1) | offer | auto (Phase 2)
    requester        TEXT,
    parent_fitness   REAL,                  -- health score of the parent at Phoenix time
    postmortem_json  TEXT NOT NULL DEFAULT '{}',
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_phoenix_lineage_child ON phoenix_lineage(child_task);
CREATE TABLE IF NOT EXISTS phoenix_emotions (
    message_id   INTEGER PRIMARY KEY,       -- vulcan_thread_messages.id
    task_number  INTEGER NOT NULL,
    emotion      TEXT NOT NULL,
    intensity    REAL NOT NULL,
    scored_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_phoenix_emotions_task ON phoenix_emotions(task_number);
"""

_SCHEMA_DONE: set[str] = set()


def _base(store: Any) -> Any:
    return getattr(store, "_base", store)


def ensure_schema(store: Any) -> None:
    base = _base(store)
    key = str(getattr(base, "db_path", id(base)))
    if key in _SCHEMA_DONE:
        return
    with base._conn() as c:
        c.executescript(_SCHEMA)
    _SCHEMA_DONE.add(key)


# --------------------------------------------------------------------------- #
# Emotional intent                                                             #
# --------------------------------------------------------------------------- #

EMOTIONS = ("frustration", "anger", "disappointment", "impatience",
            "satisfaction", "delight", "neutral")
NEGATIVE = frozenset({"frustration", "anger", "disappointment", "impatience"})
POSITIVE = frozenset({"satisfaction", "delight"})
STRONG = 0.6  # intensity at/above which a moment is "strong"

_EMOTION_SCHEMA = {
    "type": "object",
    "properties": {
        "ratings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "emotion": {"type": "string", "enum": list(EMOTIONS)},
                    "intensity": {"type": "number"},
                },
                "required": ["id", "emotion", "intensity"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["ratings"],
    "additionalProperties": False,
}


def _model_json(prompt: str, *, purpose: str, schema: dict,
                max_tokens: int, requester: Optional[str] = None,
                store: Any = None) -> Optional[Any]:
    """The one door to the model (tests monkeypatch this). Same engine every
    other in-process summary uses: ``intelligence.complete_json``."""
    from neo.core import intelligence
    return intelligence.complete_json(
        prompt, purpose=purpose, max_tokens=max_tokens, schema=schema,
        timeout=45, requester=requester, store=store,
    )


# A None from the model is usually transient (an Anthropic 429 on a busy
# minute). If both Phoenix calls hit 429 the
# successor is born untitled with no "Where we are". Retry with backoff, but
# BOUNDED: never start another attempt once _RETRY_BUDGET_SECS have passed.
_RETRY_BACKOFF: tuple[float, ...] = (2.0, 6.0)  # sleeps between 3 attempts
_RETRY_BUDGET_SECS = 100.0
_sleep = time.sleep


def _model_for(requester: Optional[str], store: Any) -> Callable:
    """``_model_json`` bound to the person who asked for the Phoenix, with
    retries on a None result. Looked up at call time (tests patch it); a
    stand-in without ``requester`` just gets the call."""
    def once(prompt: str, **kw: Any) -> Optional[Any]:
        fn = _model_json
        try:
            takes = "requester" in inspect.signature(fn).parameters
        except (TypeError, ValueError):
            takes = False
        if takes:
            return fn(prompt, requester=requester, store=store, **kw)
        return fn(prompt, **kw)

    def call(prompt: str, **kw: Any) -> Optional[Any]:
        start = time.monotonic()
        out = once(prompt, **kw)
        for wait in _RETRY_BACKOFF:
            if out is not None:
                break
            if time.monotonic() - start + wait > _RETRY_BUDGET_SECS:
                break
            log.warning("phoenix model %s returned nothing; retrying in %.0fs",
                        kw.get("purpose"), wait)
            _sleep(wait)
            out = once(prompt, **kw)
        return out
    return call


def is_user_message(m: dict) -> bool:
    """A human's prose row: kind 'message' authored by an email. Neo writes as
    'echo'; cross-task agent posts as 'task:<n>'."""
    a = (m.get("author") or "").strip().lower()
    return (m.get("kind") or "message") == "message" and "@" in a and bool(
        (m.get("body") or "").strip())


def cached_emotions(store: Any, task_number: int) -> dict[int, dict]:
    ensure_schema(store)
    with _base(store)._conn() as c:
        rows = c.execute(
            "SELECT message_id, emotion, intensity FROM phoenix_emotions "
            "WHERE task_number = ?", (int(task_number),)).fetchall()
    return {int(r[0]): {"emotion": r[1], "intensity": float(r[2])} for r in rows}


def rank_emotions(store: Any, task_number: int, messages: list[dict], *,
                  model: Callable = None, now: int | None = None) -> dict[int, dict]:
    """Emotional intent for every user message, ``{message_id: {emotion,
    intensity}}``. Cached rows are reused; only unscored messages go to the
    model, in ONE batched call. A model failure leaves those messages
    unscored (absent) rather than guessing."""
    model = model or _model_for(None, store)
    have = cached_emotions(store, task_number)
    todo = [m for m in messages if is_user_message(m) and int(m["id"]) not in have]
    if todo:
        listing = "\n".join(
            f"[{m['id']}] {(m.get('body') or '').strip()[:600]}" for m in todo[-80:])
        prompt = (
            "Rate the EMOTIONAL INTENT of each user message below, written to "
            "an AI assistant in a work thread. For each id pick one of "
            f"{', '.join(EMOTIONS)} and an intensity from 0 (barely) to 1 "
            "(very strong). Judge the writer's feeling toward the assistant's "
            "work, not the topic. Rate every id.\n\n" + listing)
        data = model(prompt, purpose="phoenix_emotions", schema=_EMOTION_SCHEMA,
                     max_tokens=4000)
        wanted = {int(m["id"]) for m in todo}
        ts = int(now if now is not None else time.time())
        rows = []
        for r in (data or {}).get("ratings") or [] if isinstance(data, dict) else []:
            try:
                mid = int(r.get("id"))
                emo = str(r.get("emotion") or "").lower()
                inten = max(0.0, min(1.0, float(r.get("intensity") or 0)))
            except (TypeError, ValueError, AttributeError):
                continue
            if mid in wanted and emo in EMOTIONS:
                rows.append((mid, int(task_number), emo, inten, ts))
                have[mid] = {"emotion": emo, "intensity": inten}
        if rows:
            with _base(store)._conn() as c:
                c.executemany(
                    "INSERT OR REPLACE INTO phoenix_emotions "
                    "(message_id, task_number, emotion, intensity, scored_at) "
                    "VALUES (?, ?, ?, ?, ?)", rows)
    return have


# --------------------------------------------------------------------------- #
# Health (fitness) score                                                       #
# --------------------------------------------------------------------------- #

# A "correction": the user pushing back or repeating themselves. Heuristic and
# documented as such — it only nudges the score, it never decides anything.
_CORRECTION_RE = re.compile(
    r"^\s*(no[,.! ]|nope|wrong|that'?s (not|wrong)|not what i|i (said|asked)|"
    r"again[,.! ]|still (not|doesn'?t|isn'?t|broken)|why (did|didn'?t|is|isn'?t)|"
    r"stop |you (didn'?t|forgot|missed))", re.I)
_ERROR_RE = re.compile(r"(turn (died|failed|errored)|⚠️|error:|traceback|"
                       r"timed out|run stopped)", re.I)

POOR = 50  # the button glows at or below this
NEUTRAL = 80  # a thread with no signals either way


def health(messages: list[dict], feedback: list[dict], emotions: dict[int, dict],
           jobs: list[dict] | None = None) -> dict:
    """Deterministic 0-100 FITNESS score for a thread, plus its reasons.

    Calibrated so the WORST signals dominate (a thread with a
    thumbs-down and "This is wrong again" must not score 85 because a later
    thumbs-up and "Perfect" bought it all back).

    score = NEUTRAL (80) - penalty + min(bonus, recovery cap), clamped 0..100

    Penalty:
      - 15 per thumbs-down (max 5 counted)
      - NEGATIVE emotion (frustration/anger/disappointment/impatience) on a
        user message:  weak (< STRONG 0.6):  10 x intensity
                       strong (>= 0.6):      20 + 20 x intensity,
                       x1.25 when it is among the last 3 user messages
      - 6 per human correction ("no,", "I said", "still broken", ...), max 5
      - 8 per errored / died / stopped Neo row, max 4
      - 5 per detached job in an unknown (stalled) state
      - 1 per user message since Neo's last reply (if > 1), max 15
    Bonus (positive signals, Addendum G.5 — they still count):
      + 5 per thumbs-up, + 5 x intensity per POSITIVE emotion
        (satisfaction/delight)
    Recovery cap: with no penalty the bonus is capped at 20 (a delighted
    thread reaches 100); with ANY penalty positives buy back at most
    min(10, penalty / 4) — praise cannot paper over a bad moment.

    Anchors (pinned in tests): a neutral thread scores 80; an all-positive
    thread >= 80; one strong negative (>= 0.7) + one thumbs-down is < 50 (the
    button glows) even with a thumbs-up and a delighted message after it.
    """
    penalty = 0.0
    bonus = 0.0
    reasons: list[str] = []
    downs = sum(1 for f in feedback if f.get("verdict") == "down")
    ups = sum(1 for f in feedback if f.get("verdict") == "up")
    if downs:
        penalty += 15 * min(downs, 5)
        reasons.append(f"{downs} thumbs-down")
    if ups:
        bonus += 5 * ups
        reasons.append(f"{ups} thumbs-up")
    user_ids = [int(m["id"]) for m in messages
                if is_user_message(m) and m.get("id") is not None]
    recent = set(user_ids[-3:])
    neg = pos = 0.0
    strong_neg = 0
    for mid, e in emotions.items():
        i = float(e.get("intensity") or 0.0)
        if e.get("emotion") in NEGATIVE:
            if i >= STRONG:
                strong_neg += 1
                neg += (20 + 20 * i) * (1.25 if int(mid) in recent else 1.0)
            else:
                neg += 10 * i
        elif e.get("emotion") in POSITIVE:
            pos += 5 * i
    if neg:
        penalty += neg
        reasons.append(f"negative emotion in user messages (-{neg:.0f}"
                       + (f", {strong_neg} strong" if strong_neg else "") + ")")
    if pos:
        bonus += pos
        reasons.append(f"positive emotion in user messages (+{pos:.0f})")
    users = [m for m in messages if is_user_message(m)]
    corrections = sum(1 for m in users if _CORRECTION_RE.search(m.get("body") or ""))
    if corrections:
        penalty += 6 * min(corrections, 5)
        reasons.append(f"{_n(corrections, 'correction')} / repeated asks")
    errors = sum(1 for m in messages if (m.get("author") == "echo")
                 and _ERROR_RE.search((m.get("body") or "")[:400]))
    if errors:
        penalty += 8 * min(errors, 4)
        reasons.append(f"{_n(errors, 'errored/died/stopped turn')}")
    stalled = sum(1 for j in jobs or [] if j.get("state") == "unknown")
    if stalled:
        penalty += 5 * stalled
        reasons.append(f"{_n(stalled, 'stalled job')}")
    tail = 0
    for m in reversed(messages):
        if m.get("author") == "echo" and (m.get("kind") or "message") == "message":
            break
        if is_user_message(m):
            tail += 1
    if tail > 1:
        penalty += min(tail, 15)
        reasons.append(f"{tail} user messages without a reply")
    cap = min(10.0, penalty / 4) if penalty else 20.0
    bought = min(bonus, cap)
    if bonus > bought:
        reasons.append(f"recovery from positives capped at +{bought:.0f}")
    score = max(0.0, min(100.0, NEUTRAL - penalty + bought))
    return {"score": round(score), "poor": score <= POOR, "reasons": reasons}


# --------------------------------------------------------------------------- #
# Gathering the thread                                                         #
# --------------------------------------------------------------------------- #

def _workspace(task: dict) -> Optional[Path]:
    try:
        from neo.web.routes.tasks import _resolve_workspace
        return _resolve_workspace(task)
    except Exception:  # noqa: BLE001
        return None


def _jobs(ws: Optional[Path]) -> list[dict]:
    try:
        from neo.web.mid_turn_responder import _detached_jobs
        return _detached_jobs(ws, time.time())
    except Exception:  # noqa: BLE001
        return []


def _pending_cards(rows: list[dict]) -> list[dict]:
    try:
        from neo.web.routes.api import _pending_action_rows
        cards = _pending_action_rows(rows)
    except Exception:  # noqa: BLE001
        return []
    out = []
    for m in cards:
        try:
            meta = json.loads(m.get("draft_meta_json") or "{}")
        except Exception:  # noqa: BLE001
            meta = {}
        meta = meta if isinstance(meta, dict) else {}
        title = (meta.get("title") or meta.get("subject") or meta.get("label")
                 or meta.get("name") or m.get("draft_id") or m.get("action_id") or "card")
        out.append({"message_id": m.get("id"), "kind": m.get("kind"),
                    "id": m.get("draft_id") or m.get("action_id"),
                    "type": meta.get("type") or m.get("kind"),
                    "title": str(title)[:120]})
    return out


def _armed_reminders(store: Any, task_number: int) -> list[dict]:
    with _base(store)._conn() as c:
        rows = c.execute(
            "SELECT id, text, next_at, repeat_rule, status, user_email FROM reminders "
            "WHERE task_number = ? AND status IN ('pending','paused') ORDER BY next_at",
            (int(task_number),)).fetchall()
    return [{"id": r[0], "text": r[1], "next_at": r[2], "repeat_rule": r[3],
             "status": r[4], "user_email": r[5]} for r in rows]


def _armed_wakes(store: Any, task_number: int) -> list[dict]:
    try:
        with _base(store)._conn() as c:
            rows = c.execute(
                "SELECT id, directive, deadline_at FROM task_continuations "
                "WHERE task_number = ? AND status = 'pending'",
                (int(task_number),)).fetchall()
    except Exception:  # noqa: BLE001 — table may not exist on an old DB
        return []
    return [{"id": r[0], "directive": r[1], "deadline_at": r[2]} for r in rows]


def _feedback(store: Any, task_number: int, by_id: dict[int, dict]) -> list[dict]:
    rows = _base(store).list_message_feedback(task_number=task_number, limit=500)
    out = []
    for f in reversed(rows):  # oldest first
        snap = f.get("message_snapshot") or (by_id.get(f.get("message_id") or -1) or {}).get("body") or ""
        out.append({"message_id": f.get("message_id"), "verdict": f.get("verdict"),
                    "comment": f.get("comment") or "", "rater": f.get("rater"),
                    "snapshot": snap[:600]})
    return out


def gather(store: Any, task: dict) -> dict:
    """Everything deterministic about the thread. No model calls."""
    tn = int(task["task_number"])
    base = _base(store)
    msgs = base.list_vulcan_messages(tn, since_id=0)
    by_id = {int(m["id"]): m for m in msgs}
    ws = _workspace(task)
    notes = ""
    if ws is not None:
        notes = safe_files.text(ws / "NOTES.md")
    jobs = _jobs(ws)
    return {
        "task_number": tn, "task": task, "messages": msgs, "by_id": by_id,
        "workspace": ws, "notes": notes, "jobs": jobs,
        "live_jobs": [j for j in jobs if j.get("state") in ("running", "queued", "unknown")],
        "reminders": _armed_reminders(store, tn), "wakes": _armed_wakes(store, tn),
        "cards": _pending_cards(msgs), "feedback": _feedback(store, tn, by_id),
    }


def thread_health(store: Any, task: dict) -> dict:
    """The button's tooltip: score from CACHED emotions only (no model call on
    a read path)."""
    g = gather(store, task)
    emo = cached_emotions(store, g["task_number"])
    return health(g["messages"], g["feedback"], emo, g["jobs"])


# --------------------------------------------------------------------------- #
# Moments: what upset you / what you liked — ordering is deterministic         #
# --------------------------------------------------------------------------- #

def _n(count: int, noun: str) -> str:
    """'1 pending card' / '2 pending cards'."""
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _quote(text: str, n: int = 160) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def moments(g: dict, emotions: dict[int, dict]) -> tuple[list[dict], list[dict]]:
    """(upset, liked), strongest first. A moment is a user message with strong
    negative (positive) emotion, or a thumbs-down (up) on a Neo message.
    Weight = intensity; a thumbs counts 0.85 — just under a very strong
    feeling in the user's own words (+ the comment, if any, is the
    quote). Ties break oldest-first so the order is stable."""
    upset: list[dict] = []
    liked: list[dict] = []
    for mid, e in emotions.items():
        m = g["by_id"].get(mid)
        if not m or e["intensity"] < STRONG:
            continue
        item = {"message_id": mid, "source": "emotion", "emotion": e["emotion"],
                "weight": round(e["intensity"], 2), "quote": _quote(m.get("body") or "")}
        if e["emotion"] in NEGATIVE:
            upset.append(item)
        elif e["emotion"] in POSITIVE:
            liked.append(item)
    for f in g["feedback"]:
        item = {"message_id": f["message_id"], "source": "thumbs",
                "emotion": "thumbs-" + str(f["verdict"]), "weight": 0.85,
                "quote": _quote(f["comment"] or f["snapshot"]),
                "rated_message": _quote(f["snapshot"], 120)}
        (upset if f["verdict"] == "down" else liked).append(item)
    key = lambda x: (-x["weight"], x["message_id"] or 0)  # noqa: E731
    upset.sort(key=key)
    liked.sort(key=key)
    return upset[:5], liked[:5]


# --------------------------------------------------------------------------- #
# The post-mortem (one model call)                                             #
# --------------------------------------------------------------------------- #

_PM_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "where_we_are": {"type": "string"},
        "done": {"type": "array", "items": {"type": "string"}},
        "blocked": {"type": "array", "items": {
            "type": "object",
            "properties": {"item": {"type": "string"}, "on_whom": {"type": "string"}},
            "required": ["item", "on_whom"], "additionalProperties": False}},
        "upset": {"type": "array", "items": {
            "type": "object",
            "properties": {"message_id": {"type": "integer"},
                           "root_cause": {"type": "string"},
                           "resolution": {"type": "string"}},
            "required": ["message_id", "root_cause", "resolution"],
            "additionalProperties": False}},
        "liked": {"type": "array", "items": {
            "type": "object",
            "properties": {"message_id": {"type": "integer"},
                           "why": {"type": "string"}},
            "required": ["message_id", "why"], "additionalProperties": False}},
        "went_wrong": {"type": "array", "items": {"type": "string"}},
        "went_right": {"type": "array", "items": {"type": "string"}},
        "do_differently": {"type": "array", "items": {"type": "string"}},
        "dont": {"type": "array", "items": {"type": "string"}},
        "keep_doing": {"type": "array", "items": {"type": "string"}},
        "first_work_item": {"type": "string"},
    },
    "required": ["title", "where_we_are", "done", "blocked", "upset", "liked",
                 "went_wrong", "went_right", "do_differently", "dont",
                 "keep_doing", "first_work_item"],
    "additionalProperties": False,
}


def _transcript(msgs: list[dict], limit_chars: int = 24000) -> str:
    lines: list[str] = []
    for m in msgs:
        kind = m.get("kind") or "message"
        if kind not in ("message", "draft"):
            continue
        who = "USER" if is_user_message(m) else (
            "NEO" if m.get("author") == "echo" else str(m.get("author") or "?"))
        body = (m.get("body") or "").strip()
        if kind == "draft":
            body = "[card " + str(m.get("draft_id") or "") + "]"
        if body:
            lines.append(f"[{m['id']}] {who}: {body[:900]}")
    text = "\n".join(lines)
    return text[-limit_chars:]


def postmortem(g: dict, emotions: dict[int, dict], upset: list[dict],
               liked: list[dict], *, model: Callable = None) -> dict:
    """Structured post-mortem. Model prose merged onto deterministic moments;
    falls back to a data-only version when the model is unavailable."""
    model = model or _model_for(None, None)
    task = g["task"]
    fb = "\n".join(f"- {f['verdict']} on [{f['message_id']}] "
                   f"\"{_quote(f['snapshot'], 200)}\""
                   + (f" — comment: {f['comment'][:300]}" if f["comment"] else "")
                   for f in g["feedback"]) or "(none)"
    mom = lambda xs: "\n".join(  # noqa: E731
        f"- [{x['message_id']}] {x['emotion']} {x['weight']}: \"{x['quote']}\"" for x in xs) or "(none)"
    prompt = (
        "You are writing the hand-off for a work thread between a user and Neo "
        "(an AI assistant) that is being RESTARTED because it performed poorly. "
        "A fresh thread will continue the work. Be concrete and short; no fluff.\n\n"
        f"Thread title: {task.get('ai_title') or task.get('summary') or ''}\n\n"
        f"NOTES.md (Neo's working notes):\n{(g['notes'] or '(none)')[:6000]}\n\n"
        f"Thumbs feedback:\n{fb}\n\n"
        f"Moments that UPSET the user most (strongest first):\n{mom(upset)}\n\n"
        f"Moments the user LIKED most:\n{mom(liked)}\n\n"
        f"Transcript (oldest first, [id] WHO: text):\n{_transcript(g['messages'])}\n\n"
        "Fill every field:\n"
        "- where_we_are: 2-4 sentences, the real state of the work.\n"
        "- done: what is finished/live. blocked: what is stuck and ON WHOM "
        "(the user, a named person, Neo, an external system).\n"
        "- upset: for EACH upset moment id above, the root cause (what Neo did "
        "wrong) and the CONCRETE resolution the new thread will deliver.\n"
        "- liked: for EACH liked moment id, WHY it worked.\n"
        "- went_wrong / went_right / do_differently / dont / keep_doing: "
        "short imperative rules the new thread will follow.\n"
        "- first_work_item: the first thing the new thread does ITSELF to "
        "resolve the top upset — an action, never a question to the user.\n"
        "- title: 3-6 word title for the new thread.\n"
        # This text seeds the new thread, so a guessed he/she here
        # is inherited by every turn after it (no RULEBOOK on this call).
        + PRONOUN_RULE)
    data = model(prompt, purpose="phoenix_postmortem", schema=_PM_SCHEMA,
                 max_tokens=4000)
    data = data if isinstance(data, dict) else {}
    pm: dict = {k: data.get(k) for k in _PM_SCHEMA["properties"]}
    for k in ("done", "blocked", "went_wrong", "went_right", "do_differently",
              "dont", "keep_doing"):
        pm[k] = [x for x in (pm.get(k) or []) if x][:8]
    by_up = {int(x.get("message_id") or 0): x for x in data.get("upset") or [] if isinstance(x, dict)}
    by_like = {int(x.get("message_id") or 0): x for x in data.get("liked") or [] if isinstance(x, dict)}
    pm["upset"] = [{**u, "root_cause": (by_up.get(u["message_id"] or 0) or {}).get("root_cause") or "",
                    "resolution": (by_up.get(u["message_id"] or 0) or {}).get("resolution") or ""}
                   for u in upset]
    pm["liked"] = [{**x, "why": (by_like.get(x["message_id"] or 0) or {}).get("why") or ""}
                   for x in liked]
    if not pm.get("first_work_item") and upset:
        pm["first_work_item"] = ("Resolve what caused: \"" + upset[0]["quote"] + "\"")
    pm["model_ok"] = bool(data)
    return pm


# --------------------------------------------------------------------------- #
# Rendering                                                                    #
# --------------------------------------------------------------------------- #

def _fmt_ts(ts: int | None) -> str:
    if not ts:
        return "?"
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(ts)))


def render_summary(old_tn: int, g: dict, pm: dict, h: dict) -> str:
    L: list[str] = [f"🔥 **Phoenixed from #{old_tn}** — fresh thread, same work. "
                    f"Old thread health: {h['score']}/100."]
    if pm.get("where_we_are"):
        L += ["", "**Where we are**", pm["where_we_are"]]
    if pm.get("done"):
        L += ["", "**Done / live**"] + [f"- {x}" for x in pm["done"]]
    if pm.get("blocked"):
        L += ["", "**Blocked**"] + [f"- {b.get('item')} — on {b.get('on_whom')}"
                                    for b in pm["blocked"] if isinstance(b, dict)]
    if pm.get("upset"):
        L += ["", "**What upset you most**"]
        for i, u in enumerate(pm["upset"], 1):
            line = f"{i}. \"{u['quote']}\" ({u['emotion']})"
            if u.get("root_cause"):
                line += f"\n   - Cause: {u['root_cause']}"
            if u.get("resolution"):
                line += f"\n   - Resolution: {u['resolution']}"
            L.append(line)
    if pm.get("liked"):
        L += ["", "**What you liked most**"]
        for i, x in enumerate(pm["liked"], 1):
            line = f"{i}. \"{x['quote']}\" ({x['emotion']})"
            if x.get("why"):
                line += f"\n   - Why it worked: {x['why']}"
            L.append(line)
    if pm.get("went_wrong") or pm.get("went_right") or pm.get("do_differently"):
        L += ["", "**Post-mortem**"]
        L += [f"- ✗ {x}" for x in pm.get("went_wrong") or []]
        L += [f"- ✓ {x}" for x in pm.get("went_right") or []]
        L += [f"- → {x}" for x in pm.get("do_differently") or []]
    if g["live_jobs"]:
        L += ["", "**Running jobs (handed forward, not killed)**"]
        L += [f"- `{j['name']}` — {j['state']}" for j in g["live_jobs"]]
    if g["cards"]:
        L += ["", f"**Waiting on your approval in #{old_tn}** (still live there)"]
        L += [f"- {c['title']} ({c['type']})" for c in g["cards"]]
    if g["reminders"] or g["wakes"]:
        L += ["", "**Reminders moved here**"]
        L += [f"- {r['text'][:120]} — next {_fmt_ts(r['next_at'])}"
              + (f" ({r['repeat_rule']})" if r.get("repeat_rule") else "")
              for r in g["reminders"]]
        L += [f"- job wake: {w['directive'][:120]}" for w in g["wakes"]]
    if pm.get("first_work_item"):
        L += ["", f"**First, without asking:** {pm['first_work_item']}"]
    if pm.get("model_ok") is False:
        L += ["", "_The post-mortem model call failed, so this hand-off is "
                  "data-only (no Where-we-are or root causes)._"]
    return "\n".join(L)


def render_notes(old_tn: int, g: dict, pm: dict) -> str:
    L = [f"# PHOENIX HANDOFF from task {old_tn} ({_fmt_ts(int(time.time()))})", "",
         "This thread replaces a poorly-performing one. Follow these rules; they "
         "come from the user's own feedback.", ""]
    if pm.get("upset"):
        L.append("## Priority list (resolve in order, top one FIRST, without asking)")
        for i, u in enumerate(pm["upset"], 1):
            L.append(f"{i}. {u.get('resolution') or 'Fix: ' + u['quote']}"
                     + (f"  (cause: {u['root_cause']})" if u.get("root_cause") else ""))
        L.append("")
    if pm.get("first_work_item"):
        L += [f"FIRST WORK ITEM: {pm['first_work_item']}", ""]
    for head, key in (("## Do", "do_differently"), ("## Don't", "dont"),
                      ("## Keep doing", "keep_doing")):
        items = list(pm.get(key) or [])
        if key == "keep_doing":
            items += [x["why"] for x in pm.get("liked") or [] if x.get("why")]
        if items:
            L.append(head)
            L += [f"- {x}" for x in dict.fromkeys(items)]
            L.append("")
    if g["live_jobs"]:
        L.append("## Inherited running jobs (in the OLD workspace)")
        ws = g.get("workspace")
        L += [f"- {j['name']} ({j['state']}) — {ws}/.echo-jobs/{j['name']}" for j in g["live_jobs"]]
        L.append("")
    if g["cards"]:
        L.append(f"## Pending cards still live in task {old_tn} (do NOT re-create)")
        L += [f"- {c['title']} ({c['type']}, id {c['id']})" for c in g["cards"]]
        L.append("")
    L += ["---", f"# Previous NOTES.md (task {old_tn})", "", g["notes"] or "(none)"]
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- #
# Lineage                                                                      #
# --------------------------------------------------------------------------- #

def successor_of(store: Any, task_number: int) -> Optional[dict]:
    ensure_schema(store)
    with _base(store)._conn() as c:
        r = c.execute("SELECT child_task, generation, mode, created_at FROM phoenix_lineage "
                      "WHERE parent_task = ?", (int(task_number),)).fetchone()
    return {"task_number": r[0], "generation": r[1], "mode": r[2], "created_at": r[3]} if r else None


def parent_of(store: Any, task_number: int) -> Optional[dict]:
    ensure_schema(store)
    with _base(store)._conn() as c:
        r = c.execute("SELECT parent_task, generation, mode, created_at FROM phoenix_lineage "
                      "WHERE child_task = ?", (int(task_number),)).fetchone()
    return {"task_number": r[0], "generation": r[1], "mode": r[2], "created_at": r[3]} if r else None


def postmortem_for_child(store: Any, child: int) -> Optional[dict]:
    ensure_schema(store)
    with _base(store)._conn() as c:
        r = c.execute("SELECT postmortem_json FROM phoenix_lineage WHERE child_task = ?",
                      (int(child),)).fetchone()
    try:
        return json.loads(r[0]) if r else None
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# The operation                                                                #
# --------------------------------------------------------------------------- #

def _first_turn(*, app: Any, store: Any, task: dict, body: str, author: str) -> None:
    """Post the summary as the new thread's first message and start the brain
    on it. Separate function so tests replace it (no real turn)."""
    from neo.web.routes.tasks import _run_composer_message
    _run_composer_message(app=app, store=store, task=task, body=body,
                          author=author, run_brain=True)


def _stop_old_worker(store: Any, tn: int) -> dict:
    """The common stop step for a thread that leaves the live list. Its live
    detached jobs are handed forward, so those keep running."""
    from neo.web import task_lifecycle
    out = task_lifecycle.stop_task_work(
        store, _base(store).get_task(tn) or {"task_number": tn}, grace=3.0, keep_jobs=True)
    try:
        _base(store).clear_turn_inflight(tn)
    except Exception:  # noqa: BLE001
        pass
    return out


def _stop_note(stopped: dict) -> str:
    """What the person has to know about the stop, as one more sentence."""
    said = []
    n = (stopped.get("clocks") or {}).get("scheduled_sends")
    if n:
        said.append(f"{_n(n, 'scheduled send')} from this thread {'was' if n == 1 else 'were'} "
                    "canceled and not sent. Schedule again from the card here.")
    said += [stopped[k] for k in ("still_queued", "not_stopped") if stopped.get(k)]
    return "".join(" " + s for s in said)


def _inherit(base: Any, task: dict, old: int, new: int, ts: int) -> dict:
    """Carry what the USER chose about the old thread onto the successor
    (Avery: "the new thread should inherit the star and
    anything else"): the star, everyone it was shared with, its model pin and
    runtime, and its self-driving setup (an autonomous thread stays autonomous
    after its rebirth). Each piece is independent: one failure never blocks
    the rest or the Phoenix itself."""
    out: dict = {}
    if task.get("starred"):
        try:
            base.set_task_starred(new, True)
            out["starred"] = True
        except Exception as e:  # noqa: BLE001
            log.warning("phoenix %s->%s: star inherit failed: %r", old, new, e)
    try:
        with base._conn() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO task_shares (task_number, email, shared_by, via, created_at) "
                "SELECT ?, email, shared_by, via, ? FROM task_shares WHERE task_number = ?",
                (new, ts, old))
            out["shares"] = cur.rowcount
    except Exception as e:  # noqa: BLE001
        log.warning("phoenix %s->%s: share inherit failed: %r", old, new, e)
    cols = ["model", "runtime", "self_driving", "self_driving_mins",
            "self_driving_max_streak", "self_driving_persona",
            "self_driving_prompt", "self_driving_prompt_edited",
            "self_driving_auto_commit"]
    try:
        with base._conn() as c:
            have = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
            use = [k for k in cols if k in have]
            if use:
                c.execute(
                    f"UPDATE tasks SET ({', '.join(use)}) = "
                    f"(SELECT {', '.join(use)} FROM tasks WHERE task_number = ?) "
                    "WHERE task_number = ?", (old, new))
                out["settings"] = use
    except Exception as e:  # noqa: BLE001
        log.warning("phoenix %s->%s: settings inherit failed: %r", old, new, e)
    return out


# The real steps of ``phoenix()``, in order. ``progress(key)`` is called as
# each one STARTS, so a client can tick off the previous one. The two model
# calls live in "read" (emotion ranking) and "postmortem"; those are the slow
# ones (seconds each), the rest is SQLite + the first turn's spawn.
STAGES: list[tuple[str, str]] = [
    ("read", "Reading the thread"),
    ("postmortem", "Writing the post-mortem"),
    ("carry", "Carrying notes, reminders and fixes"),
    ("start", "Starting the new thread"),
]


def successor_title(old_tn: int, task: dict, pm: dict) -> str:
    """The successor is NEVER unnamed: the model's title, else the old
    thread's, else 'Phoenix of #<old>'. Always prefixed with the fire."""
    t = (str(pm.get("title") or "").strip()
         or str(task.get("ai_title") or "").strip().lstrip("🔥").strip()
         or str(task.get("summary") or "").strip()
         or f"Phoenix of #{old_tn}")
    return f"🔥 {t}"[:120]


def _tick(progress: Optional[Callable[[str], None]], key: str) -> None:
    """Report a stage. A broken reporter never breaks the Phoenix."""
    if progress is None:
        return
    try:
        progress(key)
    except Exception as e:  # noqa: BLE001
        log.warning("phoenix progress(%s) failed: %r", key, e)


def phoenix(store: Any, task: dict, *, requester: str, app: Any = None,
            dry_run: bool = False, model: Callable = None,
            first_turn: Callable = None, now: int | None = None,
            progress: Optional[Callable[[str], None]] = None) -> dict:
    """Run the Phoenix on ``task`` (access already checked). Idempotent: a
    second call on a phoenixed thread returns the existing successor.
    ``progress`` gets each ``STAGES`` key as that step starts."""
    ensure_schema(store)
    base = _base(store)
    old = int(task["task_number"])
    existing = successor_of(store, old)
    if existing:
        return {"ok": True, "already": True, "old_task": old,
                "new_task": existing["task_number"], "generation": existing["generation"]}
    # Both model calls below are FOR the person who asked for the Phoenix.
    model = model or _model_for(requester, store)
    _tick(progress, "read")
    g = gather(store, task)
    emotions = rank_emotions(store, old, g["messages"], model=model, now=now)
    h = health(g["messages"], g["feedback"], emotions, g["jobs"])
    upset, liked = moments(g, emotions)
    _tick(progress, "postmortem")
    pm = postmortem(g, emotions, upset, liked, model=model)
    summary = render_summary(old, g, pm, h)
    plan = {
        "reminders_to_repoint": [r["id"] for r in g["reminders"]],
        "wakes_to_repoint": [w["id"] for w in g["wakes"]],
        "cards_listed": g["cards"],
        "jobs_handed_forward": [j["name"] for j in g["live_jobs"]],
        "notes_bytes": len(g["notes"].encode()),
        "retire": {"task_number": old, "status": "done"},
    }
    result = {"ok": True, "old_task": old, "health": h, "postmortem": pm,
              "summary": summary, "plan": plan, "dry_run": dry_run}
    if dry_run:
        return result

    _tick(progress, "carry")
    ts = int(now if now is not None else time.time())
    owner = (task.get("owner_email") or requester or "").strip().lower()
    from neo.web.routes.tasks import create_web_task
    new = create_web_task(store, owner, origin="phoenix")
    parent = parent_of(store, old)
    gen = (parent["generation"] + 1) if parent else 1
    # Claim the lineage row FIRST: the PK on parent_task makes a racing double
    # tap lose here instead of minting a second successor.
    try:
        with base._conn() as c:
            c.execute(
                "INSERT INTO phoenix_lineage (parent_task, child_task, generation, mode, "
                "requester, parent_fitness, postmortem_json, created_at) "
                "VALUES (?, ?, ?, 'manual', ?, ?, ?, ?)",
                (old, new, gen, requester, h["score"],
                 json.dumps({**pm, "health": h, "plan": plan}), ts))
    except Exception:  # noqa: BLE001 — lost the race
        _stop_old_worker(store, new)
        base.soft_delete_task(new)
        won = successor_of(store, old)
        return {"ok": True, "already": True, "old_task": old,
                "new_task": won["task_number"] if won else None}
    try:
        base.lock_title(new, successor_title(old, task, pm))
    except Exception:  # noqa: BLE001
        log.warning("phoenix %s->%s: title lock failed", old, new, exc_info=True)
    new_task = base.get_task(new) or {"task_number": new}
    # NOTES.md handoff.
    nws = _workspace(new_task)
    if nws is not None:
        try:
            nws.mkdir(parents=True, exist_ok=True)
            safe_files.put(nws, "NOTES.md", render_notes(old, g, pm))
        except OSError as e:
            log.warning("phoenix %s->%s: NOTES copy failed: %r", old, new, e)
    # Re-point clocks (UPDATE, never duplicate). Before retiring the old
    # thread, so nothing that cancels its clocks can reach them.
    with base._conn() as c:
        c.execute("UPDATE reminders SET task_number = ? WHERE task_number = ? "
                  "AND status IN ('pending','paused')", (new, old))
        try:
            c.execute("UPDATE task_continuations SET task_number = ? WHERE task_number = ? "
                      "AND status = 'pending'", (new, old))
        except Exception:  # noqa: BLE001
            pass
        try:        # an answer to a mail of the old thread is news for the new one
            c.execute("UPDATE email_reply_watches SET task_number = ? WHERE task_number = ? "
                      "AND active = 1", (new, old))
        except Exception:  # noqa: BLE001
            pass
    # Before the stop, which ends the old thread's self-driving.
    inherited = _inherit(base, task, old, new, ts)
    # Retire the old thread.
    stopped = _stop_old_worker(store, old)
    base.append_vulcan_message(
        task_number=old, author="echo", source="vulcan", kind="message",
        body=(f"🔥 **This thread was Phoenixed into #{new}.** It is retired here "
              f"(health {h['score']}/100). The work, notes, reminders and a "
              f"post-mortem of what went wrong and right continue in #{new}."
              + (f" {_n(len(g['cards']), 'pending card')} "
                 f"{'stays' if len(g['cards']) == 1 else 'stay'} live here."
                 if g["cards"] else "") + _stop_note(stopped)),
        now=ts)
    base.update_task(old, status="done", now=ts)
    # A bot's home / team thread: the successor takes over the bot role.
    try:
        from neo.domain import bots as _bots
        inherited["bot_rows"] = _bots.follow_phoenix(store, old, new)
    except Exception as e:  # noqa: BLE001 — never blocks the Phoenix
        log.warning("phoenix %s->%s: bot repoint failed: %r", old, new, e)
    # Avery: the old thread loses its star and is
    # archived automatically, so the list shows only the live successor.
    # archive_task also turns self_driving off. Its pending cards stay
    # actionable via the forward link and are listed in the new summary.
    try:
        base.set_task_starred(old, False)
    except Exception:  # noqa: BLE001
        pass
    base.archive_task(old, now=ts)
    # First message in the new thread (and the turn that works the top item).
    _tick(progress, "start")
    (first_turn or _first_turn)(app=app, store=store, task=new_task, body=summary,
                                author=f"task:{old}")
    log.info("phoenix: %s -> %s gen=%s score=%s by=%s", old, new, gen, h["score"], requester)
    result.update({"new_task": new, "generation": gen, "stopped": stopped,
                   "inherited": inherited, "archived_old": True})
    return result
