"""The ALWAYS-FREE RESPONDER: someone answers while the turn is working.

The problem. A message posted into a
thread while that thread's turn is still running waits. The session folds it
into the running turn as a steer, or the subprocess path queues it, and the
user hears nothing until the turn's next reply, which can be 10-25 minutes
later (13 silent minutes). "Keep me a conversational agent."

What this does. When the composer sees a message land mid-turn
(``routes/tasks._dispatch``), a thread runs this module alongside the
normal dispatch. The main turn still receives the message exactly as it did
before. Within a few seconds:

* **Stop.** A message that asks to stop the run triggers THE Stop path
  (``routes/api.stop_task_run``, the same function as the Stop button). A
  bare "stop" / "cancel" / "abort" is matched by :func:`is_hard_stop` with
  no model call. Looser phrasing ("ok stop, that's wrong") counts only when
  the model sets ``stop`` AND the message contains a stop word and no
  "don't stop". "Cancel the meeting with Bob" is a work order, not a stop.
* **Otherwise** one cheap model call (purpose ``mid_turn_responder``,
  fast tier, re-routable in Settings > Models) writes a 1-3 sentence reply
  from the thread's recent messages plus the running turn's LIVE STATUS:
  the progress row, the in-flight row, worker processes from /proc (the
  same scan as ``GET /tasks/{n}/workers``) and detached jobs. That reply
  posts as a normal Neo message.

Honesty rails, enforced in code as well as in the prompt:

* The model gets no tools. Its output is plain text, card markers are
  stripped, and any reply that still carries a ``[MARKER`` falls back.
* A reply that claims something is done, sent, fixed or shipped is
  replaced by the deterministic status line. The responder cannot see
  results, only the live status.
* If the model is unavailable, a deterministic, honest status line is
  posted instead, built only from the live status.
* At most one reply per task per ``NEO_MID_TURN_RESPONDER_COOLDOWN_S``
  (default 20s), so a burst of messages does not get a burst of replies.
  Stops are never rate-limited.
* Posting never flips task status. The turn is still running, and a
  'pending' task stays visible to the recovery reaper even with this
  message after the ask (see ``reap_unanswered_web_runs``).

``NEO_MID_TURN_RESPONDER=0`` turns it off.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from neo.core import safe_files
from neo.core.config import setting
from neo.core.shared_prompts import PRONOUN_RULE

log = logging.getLogger("neo.web.mid_turn_responder")

PURPOSE = "mid_turn_responder"
CONTEXT_MESSAGES = 12
CONTEXT_CLIP = 600
MAX_REPLY_CHARS = 700
DEFAULT_TIMEOUT_S = 6.0
DEFAULT_COOLDOWN_S = 20.0

# A message that is NOTHING BUT a request to stop the run. Short and
# anchored at both ends on purpose: "cancel the meeting" must never match.
_HARD_STOP_RE = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|no|hey|please|pls|neo|echo)[\s,!.]+)*"
    r"(?:stop|cancel|abort|halt|kill)"
    r"(?:\s+(?:it|that|this|now|please|pls|working|everything|the\s+run|"
    r"the\s+turn|what\s+you(?:'re|\s+are)\s+doing|right\s+now|immediately))*"
    r"[\s!.]*$",
    re.I,
)
_STOP_WORD_RE = re.compile(r"\b(?:stop|cancel|abort|halt|kill)\b", re.I)
_NEGATED_STOP_RE = re.compile(
    r"\b(?:don'?t|do\s+not|never|no\s+need\s+to|not)\s+(?:\w+\s+)?"
    r"(?:stop|cancel|abort|halt|kill)\b", re.I)

# Completion claims the responder can never back up (it sees status, not
# results). Any of these → the deterministic line instead.
_COMPLETION_CLAIM_RE = re.compile(
    r"\b(?:(?:i'?ve|i\s+have|we'?ve|it'?s|it\s+is|that'?s|has\s+been|have\s+been|"
    r"is\s+now|are\s+now|was|were)\s+(?:been\s+)?(?:all\s+)?"
    r"(?:done|finished|complete|completed|sent|fixed|shipped|deployed|merged|"
    r"pushed|resolved|passing|published|emailed)\b"
    r"|\ball\s+(?:done|set)\b|\btests?\s+(?:pass|passed)\b)",
    re.I,
)
_MARKER_RE = re.compile(r"\[[A-Z][A-Z_]{2,}[:\]][^\]]*\]?")

_SYSTEM = """You are <<A>>'s FRONT DESK for one task thread. <<A>>'s main agent \
is busy running a turn in this thread right now. The user just sent a message \
while it works. That message has ALREADY been passed to the main agent, which \
reads it at its next step. You cannot run tools, look anything up, create \
cards, send anything, or do any of the work.

Write a reply of 1-3 short sentences, plain prose, no headings, no markdown \
links, no [MARKERS]:
- Acknowledge the message in a natural way, and say the running turn has it.
- Say what the running turn is doing, using ONLY the LIVE STATUS block. Quote \
its step/elapsed time if it shows one. If LIVE STATUS shows nothing useful, \
say plainly that you can't see its progress from here.
- Answer the user directly ONLY if the answer is literally in the \
conversation text. Otherwise do not guess.
NEVER claim anything is done, finished, sent, fixed, passing, or shipped. You \
cannot see results, only the live status. NEVER promise times. NEVER describe \
what <<A>> can or cannot do.

Set "stop" to true ONLY if the user is asking to stop, cancel, or abort the \
CURRENT RUN itself (e.g. "stop", "cancel that", "ok stop, wrong file"). \
Asking to cancel some other thing (a meeting, an order, an email) is NOT a \
stop: that is work for the main agent, so stop=false."""
# No gendered pronoun from a first name (no RULEBOOK here).
_SYSTEM += "\n\n" + PRONOUN_RULE

_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "stop": {"type": "boolean"},
    },
    "required": ["reply", "stop"],
    "additionalProperties": False,
}

_last_reply_at: dict[int, float] = {}
_cooldown_lock = threading.Lock()


# --------------------------------------------------------------------------- #
# Config                                                                       #
# --------------------------------------------------------------------------- #

def enabled() -> bool:
    return (setting("MID_TURN_RESPONDER", "1") or "1").strip().lower() not in (
        "0", "off", "false", "no")


def _float(name: str, default: float) -> float:
    try:
        raw = (setting(name, "") or "").strip()
        return float(raw) if raw else default
    except (TypeError, ValueError):
        return default


def timeout_s() -> float:
    return _float("MID_TURN_RESPONDER_TIMEOUT_S", DEFAULT_TIMEOUT_S)


def cooldown_s() -> float:
    return _float("MID_TURN_RESPONDER_COOLDOWN_S", DEFAULT_COOLDOWN_S)


# --------------------------------------------------------------------------- #
# Stop detection                                                               #
# --------------------------------------------------------------------------- #

def _norm(body: str) -> str:
    return (body or "").replace("’", "'").replace("‘", "'").strip()


def is_hard_stop(body: str) -> bool:
    """True when the whole message is a request to stop the run."""
    b = _norm(body)
    return bool(b) and len(b) <= 60 and bool(_HARD_STOP_RE.match(b))


def stop_word_present(body: str) -> bool:
    """A stop word that isn't negated ("don't stop" is not a stop)."""
    b = _norm(body)
    return bool(_STOP_WORD_RE.search(b)) and not _NEGATED_STOP_RE.search(b)


# --------------------------------------------------------------------------- #
# Live status                                                                  #
# --------------------------------------------------------------------------- #

def _fmt_age(secs: Optional[float]) -> str:
    if secs is None or secs < 0:
        return "?"
    secs = int(secs)
    if secs < 90:
        return f"{secs}s"
    if secs < 5400:
        return f"{secs // 60}m"
    return f"{secs // 3600}h{(secs % 3600) // 60:02d}m"


def _detached_jobs(workspace: Optional[Path], now: float) -> list[dict]:
    """``.echo-jobs/<name>/`` under the workspace (tools/detach.py's layout):
    name, state, age. Read-only. Never raises."""
    out: list[dict] = []
    try:
        if not workspace:
            return out
        root = Path(workspace) / ".echo-jobs"
        if not root.is_dir():
            return out
        dirs = [d for d in root.iterdir()
                if d.is_dir() and (d / "job.json").exists()
                and not re.search(r"\.\d{9,}$", d.name)]
        dirs.sort(key=lambda d: (d / "job.json").stat().st_mtime, reverse=True)
        for d in dirs[:5]:
            age = now - (d / "job.json").stat().st_mtime
            if (d / "DONE").exists():
                code = ""
                try:
                    code = safe_files.text(d / "exit", 100).strip()[:8]
                except Exception:  # noqa: BLE001
                    pass
                state = f"finished (exit {code or '?'})"
            else:
                try:
                    job = json.loads(safe_files.text(d / "job.json") or "{}")
                except Exception:  # noqa: BLE001
                    job = {}
                state = str(job.get("state") or "") if isinstance(job, dict) else ""
                state = state if state in ("queued", "running") else "unknown"
            out.append({"name": d.name[:60], "state": state, "age_secs": int(age)})
    except Exception:  # noqa: BLE001
        log.debug("detached-job scan failed", exc_info=True)
    return out


def gather_status(store: Any, task: dict, *, session_state: Optional[str],
                  worker_ages: Optional[list], workspace: Optional[Path],
                  now: Optional[float] = None) -> dict:
    """Everything the responder may say about the running turn. Each field
    is None/empty when unknown, and the prompt treats unknown as unknown."""
    now = time.time() if now is None else now
    tn = int(task["task_number"])
    st: dict = {"session_state": session_state, "progress": None,
                "turn_age_secs": None, "turn_ask": None,
                "workers": None if worker_ages is None else
                [{"pid": p, "age_secs": a} for p, a in worker_ages],
                "jobs": _detached_jobs(workspace, now)}
    try:
        row = store.get_turn_inflight(tn) if hasattr(store, "get_turn_inflight") else None
        if row:
            st["turn_age_secs"] = int(now - int(row.get("started_at") or now))
            st["turn_ask"] = " ".join(str(row.get("prompt") or "").split())[:200] or None
    except Exception:  # noqa: BLE001
        log.debug("inflight read failed task=%s", tn, exc_info=True)
    try:
        rows = store.list_vulcan_messages(tn, since_id=0)
        prog = [m for m in rows if (m.get("kind") or "") == "progress"]
        if prog:
            body = " ".join(str(prog[-1].get("body") or "").split())
            if body and "Done." not in body:
                st["progress"] = body[:240]
    except Exception:  # noqa: BLE001
        log.debug("progress read failed task=%s", tn, exc_info=True)
    return st


def status_block(st: dict) -> str:
    lines = []
    if st.get("progress"):
        lines.append(f"Live status line: {st['progress']}")
    if st.get("turn_age_secs") is not None:
        lines.append(f"Turn running for: {_fmt_age(st['turn_age_secs'])}")
    if st.get("turn_ask"):
        lines.append(f"The turn is working on: {st['turn_ask']}")
    w = st.get("workers")
    if w:
        lines.append("Worker processes: " + ", ".join(
            f"pid {x['pid']} ({_fmt_age(x['age_secs'])})" for x in w[:4]))
    for j in st.get("jobs") or []:
        lines.append(f"Detached job {j['name']}: {j['state']}, started "
                     f"{_fmt_age(j['age_secs'])} ago")
    if not lines:
        return "(nothing visible: no status line, no worker or job details)"
    return "\n".join(lines)


def deterministic_reply(st: dict) -> str:
    """The honest fallback: only what the live status literally shows."""
    bits = []
    if st.get("progress"):
        prog = re.sub(r"^\W*(?:Working\s*[—-]\s*)?", "", st["progress"]).strip()
        bits.append(f"right now: {prog}")
    elif st.get("turn_age_secs") is not None:
        bits.append(f"it has been running for {_fmt_age(st['turn_age_secs'])}")
    running = [j for j in st.get("jobs") or [] if j["state"] == "running"]
    if running:
        bits.append("detached job" + ("s " if len(running) > 1 else " ")
                    + ", ".join(j["name"] for j in running) + " running")
    where = ("; ".join(bits)) if bits else "I can't see its progress from here"
    return ("Got your message. The turn that's still running has it and will "
            f"pick it up at its next step ({where}). Tap Stop or say \"stop\" "
            "to end the run.")


# --------------------------------------------------------------------------- #
# Compose                                                                      #
# --------------------------------------------------------------------------- #

def _conversation(store: Any, tn: int) -> str:
    try:
        rows = store.list_vulcan_messages(tn, since_id=0)
    except Exception:  # noqa: BLE001
        return ""
    conv = [m for m in rows if (m.get("kind") or "message") == "message"
            and (m.get("body") or "").strip()]
    out = []
    for m in conv[-CONTEXT_MESSAGES:]:
        who = "User" if m.get("author") not in ("echo", "reminder") else "Assistant"
        out.append(f"{who}: {(m.get('body') or '').strip()[:CONTEXT_CLIP]}")
    return "\n\n".join(out)


def _system() -> str:
    try:
        from neo.web import org_settings
        name = org_settings.assistant_name()
    except Exception:  # noqa: BLE001
        name = "Neo"
    return _SYSTEM.replace("<<A>>", name or "Neo")


def _clean(text: str) -> str:
    raw = (text or "").strip()
    try:
        from neo.web import turn_meta
        raw = turn_meta.extract(raw)[0]
    except Exception:  # noqa: BLE001
        pass
    raw = _MARKER_RE.sub("", raw)
    return "\n".join(l for l in raw.splitlines() if not l.lstrip().startswith("[")).strip()


def compose(store: Any, task: dict, body: str, st: dict, *,
            complete_json: Optional[Callable[..., Any]] = None,
            requester: Optional[str] = None) -> tuple[str, bool, str]:
    """(reply, stop, source). ``source`` is 'model' or 'fallback:<why>'."""
    if complete_json is None:
        from neo.core import intelligence

        # FOR the person who sent the mid-turn message.
        def complete_json(prompt, **kw):
            return intelligence.complete_json(prompt, requester=requester,
                                              store=store, **kw)
    tn = int(task["task_number"])
    prompt = ("Conversation so far (oldest first):\n\n" + _conversation(store, tn)
              + "\n\n---\nLIVE STATUS of the running turn:\n" + status_block(st)
              + "\n\n---\nNEWEST user message (sent while the turn runs):\n"
              + _norm(body)[:1500])
    try:
        out = complete_json(prompt, purpose="mid_turn_responder", max_tokens=300,
                            schema=_SCHEMA, system=_system(), timeout=timeout_s())
    except Exception:  # noqa: BLE001
        log.warning("mid-turn responder model call raised task=%s", tn, exc_info=True)
        out = None
    if not isinstance(out, dict):
        return deterministic_reply(st), False, "fallback:no-model"
    stop = bool(out.get("stop")) and stop_word_present(body)
    reply = _clean(str(out.get("reply") or ""))
    if stop:
        return reply, True, "model"
    if not reply:
        return deterministic_reply(st), False, "fallback:empty"
    if len(reply) > MAX_REPLY_CHARS:
        return deterministic_reply(st), False, "fallback:too-long"
    if "[" in reply and _MARKER_RE.search(reply):
        return deterministic_reply(st), False, "fallback:marker"
    if _COMPLETION_CLAIM_RE.search(reply):
        log.info("mid-turn responder REJECTED a completion claim task=%s", tn)
        return deterministic_reply(st), False, "fallback:completion-claim"
    return reply, False, "model"


# --------------------------------------------------------------------------- #
# Orchestrate                                                                  #
# --------------------------------------------------------------------------- #

def _claim_cooldown(tn: int, now: float) -> bool:
    cd = cooldown_s()
    with _cooldown_lock:
        last = _last_reply_at.get(tn)
        if last is not None and cd > 0 and now - last < cd:
            return False
        _last_reply_at[tn] = now
        return True


def respond(store: Any, task: dict, body: str, *,
            status: Callable[[], dict],
            post: Callable[[str], None],
            do_stop: Callable[[], Any],
            complete_json: Optional[Callable[..., Any]] = None,
            now: Optional[float] = None,
            requester: Optional[str] = None) -> dict:
    """Answer one mid-turn message. Returns what happened (for logs/tests):
    ``{"action": "stop"|"reply"|"skip", "source": ..., "reply": ...}``.
    Never raises."""
    t0 = time.monotonic()
    tn = int(task.get("task_number") or 0)
    try:
        if not enabled():
            return {"action": "skip", "source": "disabled"}
        if is_hard_stop(body):
            do_stop()
            log.info("mid-turn responder: hard STOP task=%s", tn)
            return {"action": "stop", "source": "hard"}
        now = time.time() if now is None else now
        st = status()
        reply, stop, source = compose(store, task, body, st,
                                      complete_json=complete_json,
                                      requester=requester)
        if stop:
            do_stop()
            log.info("mid-turn responder: model STOP task=%s", tn)
            return {"action": "stop", "source": "model"}
        if not _claim_cooldown(tn, now):
            log.info("mid-turn responder: cooldown, no reply task=%s", tn)
            return {"action": "skip", "source": "cooldown"}
        post(reply)
        log.info("mid-turn responder: replied task=%s source=%s ms=%d", tn,
                 source, int((time.monotonic() - t0) * 1000))
        return {"action": "reply", "source": source, "reply": reply}
    except Exception:  # noqa: BLE001 — the main turn is unaffected either way
        log.warning("mid-turn responder failed task=%s", tn, exc_info=True)
        return {"action": "skip", "source": "error"}


def summary_json(st: dict) -> str:
    """Compact status for a log line."""
    try:
        return json.dumps({k: v for k, v in st.items() if v}, default=str)[:500]
    except Exception:  # noqa: BLE001
        return "{}"
