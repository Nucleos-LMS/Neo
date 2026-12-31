"""The "Create bot" chat wizard (POST /api/bots/draft).

The person describes the job in their own words; each turn the model reads
the whole conversation plus the current draft and returns a short reply and
a COMPLETE revised draft. The draft is then repaired into something
``bots.validate_new_charter`` accepts, so the preview the SPA shows is
always creatable. Nothing is created here: the wizard only drafts, and the
person taps Create (POST /api/bots).

With no model reachable the wizard still works: a deterministic draft is
built from the first message and the reply says to edit the fields directly.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from neo.domain import bots as B

log = logging.getLogger("neo.bots.wizard")

MAX_MESSAGES = 30
MAX_TEXT = 2000
_DASHES = re.compile("[‒–—―]")

_RHYTHM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["kind", "every", "at", "model", "signoff"],
    "properties": {
        "kind": {"type": "string"},
        "every": {"type": "string"},
        "at": {"type": "string"},
        "model": {"type": "string", "enum": list(B.MODEL_FAMILIES)},
        "signoff": {"type": "boolean"},
    },
}
DRAFT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["name", "job", "persona", "rules", "weekly_cap_usd", "autonomy", "rhythms"],
    "properties": {
        "name": {"type": "string"},
        "job": {"type": "string"},
        "persona": {"type": "string"},
        "rules": {"type": "array", "items": {"type": "string"}},
        "weekly_cap_usd": {"type": "number"},
        "autonomy": {"type": "string", "enum": list(B.AUTONOMY)},
        "rhythms": {"type": "array", "items": _RHYTHM_SCHEMA},
    },
}
REPLY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["reply", "ready", "draft"],
    "properties": {
        "reply": {"type": "string"},
        "ready": {"type": "boolean"},
        "draft": DRAFT_SCHEMA,
    },
}

SYSTEM = f"""You help a person hire a Neo bot: a standing AI teammate that owns one
ongoing job, keeps its own memory, and wakes up on a schedule ("rhythms") to
run a round. In a round it reviews its job, decides what to do, and starts
Neo work threads to do it. A bot NEVER sends, posts, publishes or spends on
its own: every outward effect becomes a card the owner taps. Rounds with
signoff=true end in a plan the owner must approve before anything executes.

You are running the setup conversation. Each turn, return:
- reply: what you say next. Two to four short sentences, plain and warm.
  Ask at most ONE question. Never use em dashes or en dashes.
- draft: the COMPLETE bot as it stands now (always fill every field, even
  on the first turn; make sensible choices and let the person correct them).
- ready: true once the job is clear enough that creating the bot now would
  be useful. Usually true from the second turn on. When ready, end the reply
  by telling them they can tap Create bot, or keep refining.

Draft fields:
- name: 1 to 3 words, Title Case, names the role ("Competitor Watch", "Hiring
  Coordinator"). No word "Bot".
- job: one or two sentences, the standing outcome it owns, written as an
  instruction ("Track ... and ...").
- persona: one sentence on who it is and how it works.
- rules: 0 to 6 hard rules specific to THIS job that the person stated or
  clearly implied. Do not add rules about never sending or posting (that is
  built in) or about dashes (also built in).
- weekly_cap_usd: model spend cap per week, $1 or more (no upper limit). Default 25; light
  monitoring jobs 10; heavy research 50.
- autonomy: "ask" (default; the bot asks before acting on its own team
  threads) or "auto" (only if the person says it may act without asking).
- rhythms: 1 to 5. kind is snake_case (weekly_plan, daily_work, morning_scan,
  monthly_review, ...). every is one of: min:N (N 5 to 1440), day (all
  seven days), weekdays (Monday to Friday), week:MON..week:SUN (that ONE
  day each week), month, quarter. at is 24 hour HH:MM in the owner's
  local time. model: haiku for cheap frequent checks, sonnet for most work,
  opus for monthly or quarterly strategy, fable only if they ask for the
  best. Use weekly_plan with signoff=true when the person should approve a
  plan each week. Avoid min:N unless they need near real time monitoring.
  The reply must describe exactly the schedule the rhythms encode: never
  say "Monday through Friday" over a week:MON rhythm.

Never invent facts about the person's company, clients or tools. If the job
depends on something you do not know (which accounts, which sources), ask.
"""


def _clean(s: Any, n: int) -> str:
    s = _DASHES.sub("-", str(s or "")).strip()
    return s[:n]


def _messages(raw) -> list[dict]:
    if not isinstance(raw, list):
        raise B.ValidationError("Send messages as a list.")
    out = []
    for m in raw[-MAX_MESSAGES:]:
        if not isinstance(m, dict):
            continue
        role = "neo" if m.get("role") in ("neo", "assistant") else "user"
        text = str(m.get("text") or "").strip()[:MAX_TEXT]
        if text:
            out.append({"role": role, "text": text})
    if not any(m["role"] == "user" for m in out):
        raise B.ValidationError("Tell me what the bot should do.")
    return out


def _title(words: str) -> str:
    stop = {"a", "an", "the", "to", "for", "and", "of", "my", "our", "that", "who", "me",
            "i", "want", "need", "bot", "should", "will", "can", "please", "make", "create"}
    picked = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9']*", words) if w.lower() not in stop][:2]
    return " ".join(w[:1].upper() + w[1:] for w in picked) or "New Bot"


def repair(draft: Any, *, fallback_job: str = "") -> dict:
    """Coerce any draft-ish dict into one validate_new_charter accepts.
    Never raises: a bad field falls back to its default."""
    d = draft if isinstance(draft, dict) else {}
    job = _clean(d.get("job"), 1000) or _clean(fallback_job, 1000) or "Describe the job."
    name = _clean(d.get("name"), 60) or _title(job)
    rules = []
    for r in d.get("rules") or []:
        r = _clean(r, 300)
        if r and len(rules) < 12:
            rules.append(r)
    try:
        cap = B.valid_cap(d.get("weekly_cap_usd", 25))
    except B.ValidationError:
        cap = 25.0
    autonomy = str(d.get("autonomy") or "ask").lower()
    rhythms, seen = [], set()
    for r in d.get("rhythms") or []:
        if not isinstance(r, dict) or len(rhythms) >= 12:
            continue
        kind = re.sub(r"[^a-z0-9_]+", "_", str(r.get("kind") or "").lower()).strip("_")[:40]
        if not B._KIND_RX.fullmatch(kind or "") or kind == "decision" or kind in seen:
            continue
        try:
            fixed = {"kind": kind, "every": B.valid_every(r.get("every")),
                     "at": B.valid_at(r.get("at") or "07:00"),
                     "model": B.valid_model(r.get("model") or "opus"),
                     "signoff": bool(r.get("signoff"))}
        except B.ValidationError:
            continue
        seen.add(kind)
        rhythms.append(fixed)
    return {
        "name": name,
        "job": job,
        "persona": _clean(d.get("persona"), 1000),
        "rules": rules,
        "weekly_cap_usd": cap,
        "autonomy": autonomy if autonomy in B.AUTONOMY else "ask",
        "rhythms": rhythms or [dict(r) for r in B.DEFAULT_RHYTHMS],
    }


def _prompt(messages: list[dict], draft: dict | None, tz: str) -> str:
    convo = "\n".join(f"{'PERSON' if m['role'] == 'user' else 'YOU'}: {m['text']}"
                      for m in messages)
    import json  # noqa: WPS433
    cur = json.dumps(draft, indent=1) if draft else "none yet"
    return (f"Owner's time zone: {tz}\n\nCURRENT DRAFT:\n{cur}\n\n"
            f"CONVERSATION SO FAR:\n{convo}\n\nReturn the next turn.")


def _fallback(messages: list[dict], draft: dict | None) -> dict:
    first = next(m["text"] for m in messages if m["role"] == "user")
    d = repair(draft or {"job": first}, fallback_job=first)
    return {"reply": ("Here is a starting draft built from what you wrote. Edit any field "
                      "in the preview, then tap Create bot."),
            "ready": True, "draft": d, "ai": False}


def turn(store, owner: str, body: Any, *, complete_json=None) -> dict:
    """One wizard turn: {"reply", "ready", "draft", "ai"}."""
    if not isinstance(body, dict):
        raise B.ValidationError("Send {\"messages\": [...]}.")
    messages = _messages(body.get("messages"))
    draft = repair(body["draft"]) if isinstance(body.get("draft"), dict) else None
    tz = B._owner_tz(store, owner, {})
    if complete_json is None:
        from neo.core import intelligence  # noqa: WPS433

        # The wizard turn is FOR the bot's owner (the signed-in person).
        def complete_json(prompt, **kw):  # noqa: F811
            return intelligence.complete_json(prompt, requester=owner,
                                              store=store, **kw)
    try:
        out = complete_json(_prompt(messages, draft, tz), purpose="bots_wizard",
                            tier="standard", max_tokens=2000, schema=REPLY_SCHEMA,
                            system=SYSTEM, timeout=45)
    except Exception as e:  # noqa: BLE001 — the wizard degrades, never 500s
        log.warning("bots wizard: model failed: %s", str(e)[:160])
        out = None
    if not isinstance(out, dict) or not isinstance(out.get("draft"), dict):
        return _fallback(messages, draft)
    first = next(m["text"] for m in messages if m["role"] == "user")
    return {"reply": _clean(out.get("reply"), 1200) or "Here is the draft.",
            "ready": bool(out.get("ready")),
            "draft": repair(out["draft"], fallback_job=first), "ai": True}
