"""F4 context compaction — bound what a turn carries, without losing facts.

Flag: ``ECHO_CONTEXT_COMPACT`` (env). DEFAULT OFF — with it unset every
shaping function here is an identity transform, so the prompts Neo builds
are byte-identical to today on every surface. Shaped like
``neo.core.live_preview``: a flag constant, ``enabled()`` re-read per call
(so a flip takes effect on the next turn with no restart), pure functions,
and fail-open behavior everywhere — a compaction bug must never cost a turn.

Three levers, one per execution path (see F4_DESIGN.md §2):

* **Cold path** (``thread_context.build_thread_context`` →
  ``neo.web.routes.tasks._build_context_prompt``): per-message elision of the
  16 verbatim recents, plus a PINNED block spliced between the summary and
  the recents. The pinned block is built from the STORE, never from a model:
  the original ask, every card/draft id with its status, which cards still
  await a tap, and a pointer to NOTES.md. The
  load-bearing facts survive by construction, not by summary luck.
* **Warm sessions** (``neo.web.neo_session``): ``should_recycle`` is the
  predicate the drain checks at an idle turn boundary. Recycling (closing
  the session so the next turn cold-rebuilds through the shaped builder)
  beats letting the CLI auto-compact mid-turn, where we control neither the
  timing, the model, nor what survives.
* **External loop** (``neo.core.agent_loop``): ``fold_external_messages``
  deterministically blanks the oldest tool RESULTS once the rendered
  transcript passes a char budget. Assistant ``tool_calls`` stubs are left
  alone so the transcript stays API-valid.

What is NEVER compacted, on any path: the latest message, the original ask,
card/draft ids and statuses, pending approvals, NOTES.md, the work-state
ledger. Everything else is recoverable from the thread or the workspace.

The ``context-built`` size log is deliberately NOT flag-gated: the rollout
plan is to soak the size numbers for a few days with shaping still off, and
you cannot soak a number you are not emitting.
"""
from __future__ import annotations

import json
import logging
import os
from neo.core.config import env_get, setting
from typing import Any, Iterable, Optional

from neo.core.stream_drain import HOLD_MARKERS

log = logging.getLogger("neo.core.context_compact")

FLAG = "NEO_CONTEXT_COMPACT"
# Warm-session recycle threshold, percent of the context window used.
PCT_ENV = "NEO_COMPACT_AT_PCT"
# External-loop in-turn fold budget, characters of rendered transcript.
EXTERNAL_CHARS_ENV = "NEO_EXTERNAL_CTX_CHARS"

# One oversized recent message keeps its head (where the ask and the shape of
# a pasted document live) and its tail (where conclusions and ids live). A
# message under the threshold is never touched — eliding 2,400 chars into
# 2,300 buys nothing and costs legibility.
ELIDE_HEAD_CHARS = 1800
ELIDE_TAIL_CHARS = 500
ELIDE_MIN_CHARS = 2500
# The original ask is PINNED verbatim up to this; beyond it, head-kept. An ask
# longer than this is a pasted brief, and its opening is the load-bearing part.
ORIGINAL_ASK_CAP = 2000

# 60 sits under the CLI's own autoCompactThreshold, which is the point: we
# recycle at an idle boundary (cost off the user's turn, our summary machinery,
# our pinned facts) so the CLI's mid-turn compaction stays a true backstop.
DEFAULT_COMPACT_AT_PCT = 60.0

# A FRESH session's own footprint (system prompt + tool schemas, before any
# conversation) is ~40% of the window on prod. A threshold below that recycles
# after EVERY turn — each one starts cold (13-21 s first block). So
# the session's first usage reading is kept as its baseline and the effective
# threshold never sits below baseline + this margin (percentage points).
BASELINE_MARGIN_SETTING = "COMPACT_BASELINE_MARGIN"   # NEO_ / ECHO_ prefix
DEFAULT_BASELINE_MARGIN = 15.0
# Overflow protection: at or over this, an idle session recycles no matter
# what the threshold or baseline says — the window is nearly gone.
CEILING_SETTING = "COMPACT_CEILING_PCT"               # NEO_ / ECHO_ prefix
DEFAULT_CEILING_PCT = 85.0

# ~100K tokens of transcript. A 30-step external turn resends the whole
# message list on every step, so an unfolded transcript is paid for N times.
DEFAULT_EXTERNAL_CTX_CHARS = 400_000
# How many trailing ASSISTANT turns (and their tool results) are off-limits to
# the fold — the model is mid-reasoning over those and blanking them would
# make it re-run the work it just did.
EXTERNAL_PROTECT_EXCHANGES = 4

_TRUE = {"1", "true", "yes", "on"}


def enabled() -> bool:
    """The F4 shaping flag. Read fresh every call — a flip takes effect on the
    next prompt build, with no restart and no session rebuild."""
    return (env_get(FLAG) or "").strip().lower() in _TRUE


def compact_at_pct() -> float:
    """Context-usage percentage at which an IDLE warm session is recycled."""
    try:
        return float(env_get(PCT_ENV) or DEFAULT_COMPACT_AT_PCT)
    except (TypeError, ValueError):
        return DEFAULT_COMPACT_AT_PCT


def _float_setting(name: str, default: float) -> float:
    try:
        v = setting(name)
        return default if v in (None, "") else float(v)
    except (TypeError, ValueError):
        return default


def baseline_margin() -> float:
    """Points above a session's own baseline before it may recycle."""
    v = _float_setting(BASELINE_MARGIN_SETTING, DEFAULT_BASELINE_MARGIN)
    return v if v >= 0 else DEFAULT_BASELINE_MARGIN


def ceiling_pct() -> float:
    """Usage at which an idle session recycles regardless of baseline."""
    v = _float_setting(CEILING_SETTING, DEFAULT_CEILING_PCT)
    return v if 0 < v <= 100 else DEFAULT_CEILING_PCT


_warned_below_baseline = False


def effective_threshold(threshold: float, baseline: Optional[float]) -> float:
    """The threshold actually applied to a session with this ``baseline``.

    A configured threshold AT OR ABOVE the baseline is used as-is (the normal
    case — 60 against a ~40 baseline is untouched). One BELOW the baseline
    can only ever mean "recycle after every turn", so it is lifted to
    ``baseline + margin`` and a warning is logged once per process so ops
    sees the bad value. Never above the ceiling: overflow protection wins."""
    global _warned_below_baseline
    if baseline is None or threshold >= baseline:
        return threshold
    if not _warned_below_baseline:
        _warned_below_baseline = True
        log.warning(
            "compact threshold %.1f%% (%s) is below the session's own "
            "post-boot baseline %.1f%% — it would recycle after every turn; "
            "using baseline+%.1f instead. Raise or unset the setting.",
            threshold, PCT_ENV, baseline, baseline_margin(),
        )
    return min(baseline + baseline_margin(), ceiling_pct())


def external_budget_chars() -> int:
    """Rendered-transcript char budget for the external agent loop."""
    try:
        v = int(env_get(EXTERNAL_CHARS_ENV) or DEFAULT_EXTERNAL_CTX_CHARS)
    except (TypeError, ValueError):
        return DEFAULT_EXTERNAL_CTX_CHARS
    return v if v > 0 else DEFAULT_EXTERNAL_CTX_CHARS


# ---------------------------------------------------------------------------
# Cold path 1: per-message elision of the verbatim recents
# ---------------------------------------------------------------------------

def _carries_marker(text: str) -> bool:
    """Does this region carry a card/meta marker? Cutting through one of those
    would strip a draft id out of the model's memory of its own card — so a
    message whose cut region holds any HOLD_MARKER is kept WHOLE instead."""
    return any(mark in text for mark in HOLD_MARKERS)


def elide_text(text: str) -> str:
    """Head+tail of one oversized message body, with an honest marker between.

    PURE. Returns ``text`` unchanged when it is short enough, when the region
    that would be cut carries a card/meta marker, or when the flag is off —
    the caller never has to ask which case it is in."""
    if not enabled():
        return text
    body = text or ""
    if len(body) <= ELIDE_MIN_CHARS:
        return body
    cut = body[ELIDE_HEAD_CHARS:len(body) - ELIDE_TAIL_CHARS]
    if _carries_marker(cut):
        return body
    return (
        body[:ELIDE_HEAD_CHARS]
        + f"\n\n[… {len(cut)} chars elided — full text in thread …]\n\n"
        + body[len(body) - ELIDE_TAIL_CHARS:]
    )


def elide_recents(
    messages: list[dict], *, protect_first: bool = False,
) -> list[dict]:
    """Apply :func:`elide_text` across the verbatim recent window.

    The NEWEST message is never elided (it is what the turn is answering to),
    and ``protect_first`` keeps the oldest one whole as well — set it when the
    window starts at the thread's opening, i.e. when message 0 IS the original
    ask. Never mutates the input; identity when the flag is off."""
    if not enabled() or not messages:
        return messages
    last = len(messages) - 1
    out: list[dict] = []
    for i, m in enumerate(messages):
        if i == last or (protect_first and i == 0):
            out.append(m)
            continue
        body = m.get("text") or ""
        shaped = elide_text(body)
        out.append(m if shaped == body else {**m, "text": shaped})
    return out


# ---------------------------------------------------------------------------
# Cold path 2: the deterministic PINNED block
# ---------------------------------------------------------------------------

# Card kinds that carry an id a later turn may need to name. Mirrors the card
# rows neo.web.routes.tasks projects (``kind == 'draft'`` and friends).
_CARD_KINDS = ("draft", "secret", "connect", "action_confirm")
# Card ``type``s that are viewers/launchers, never an approval. Kept in step
# with neo.web.routes.api._card_is_pending — the one place that decides whether
# a card still wants a human. Duplicated rather than imported because neo.core
# must not depend on the web layer (api.py pulls in FastAPI).
_NEVER_PENDING_TYPES = {"browser", "thread", "app", "progress", "status", "otp", "pane"}
# Most cards to name in the block. A thread with 200 cards does not need all
# of them pinned; the newest are the ones still in play.
_MAX_PINNED_CARDS = 40


def card_status(kind: str, meta: dict, confirmed: Any) -> str:
    """One word for where a card stands: sent / dismissed / superseded /
    booked / confirmed / <explicit status> / pending.

    ``pending`` means it still wants a human tap — the same question
    ``neo.web.routes.api._card_is_pending`` answers for the task-list ring."""
    if confirmed:
        return "confirmed"
    if not isinstance(meta, dict):
        meta = {}
    if meta.get("sent"):
        return "sent"
    if meta.get("dismissed"):
        return "dismissed"
    if meta.get("superseded_by"):
        return "superseded"
    if meta.get("booked"):
        return "booked"
    explicit = str(meta.get("status") or "").strip().lower()
    if explicit in {"ordered", "cancelled"}:
        return explicit
    if str(kind or "") == "draft" and \
            str(meta.get("type") or "").strip().lower() in _NEVER_PENDING_TYPES:
        return "informational"
    return "pending"


def _card_lines(rows: Iterable[dict]) -> tuple[list[str], list[str]]:
    """(one line per card, newest last) and (ids still awaiting a tap)."""
    newest: dict[str, dict] = {}
    for row in rows:
        if (row.get("kind") or "") not in _CARD_KINDS:
            continue
        cid = (row.get("draft_id") or row.get("action_id") or "").strip()
        if not cid:
            continue
        newest[cid] = row  # rows arrive oldest first → last write is newest
    lines, pending = [], []
    for cid, row in list(newest.items())[-_MAX_PINNED_CARDS:]:
        try:
            meta = json.loads(row.get("draft_meta_json") or "{}")
        except (ValueError, TypeError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        kind = row.get("kind") or ""
        status = card_status(kind, meta, row.get("confirmed"))
        label = str(meta.get("type") or "").strip() or kind
        lines.append(f"- {cid} ({label}) — {status}")
        if status == "pending":
            pending.append(cid)
    return lines, pending


def build_pinned_block(
    rows: Optional[list[dict]] = None,
    *,
    original_ask: str = "",
    notes_pointer: bool = True,
) -> str:
    """The PINNED block: facts a later turn must not have to rediscover.

    Built from ``rows`` (raw ``vulcan_thread_messages`` rows, oldest first) —
    deterministic, no model call, no network. Returns ``""`` when the flag is
    off or when there is nothing worth pinning, and the caller splices it
    between the rolling summary and the verbatim recents.

    Never raises: a malformed row costs that row, never the turn."""
    if not enabled():
        return ""
    parts: list[str] = []
    ask = (original_ask or "").strip()
    if ask:
        if len(ask) > ORIGINAL_ASK_CAP:
            ask = ask[:ORIGINAL_ASK_CAP] + "\n[… original ask truncated …]"
        parts.append("Original request (verbatim, never summarized):\n" + ask)
    try:
        lines, pending = _card_lines(rows or [])
    except Exception:  # noqa: BLE001 — pinning is additive, never fatal
        log.warning("context_compact: pinned card scan failed", exc_info=True)
        lines, pending = [], []
    if lines:
        parts.append("Cards this thread has emitted (id, kind, status):\n"
                     + "\n".join(lines))
    if pending:
        parts.append("STILL AWAITING A TAP: " + ", ".join(pending)
                     + " — do not re-emit these, they are already on screen.")
    if notes_pointer:
        parts.append(
            "Durable working notes for this task live in NOTES.md in your "
            "working directory (included below when present) — read it before "
            "re-discovering anything."
        )
    if not parts:
        return ""
    return (
        "PINNED FACTS (rebuilt from the record every turn — these are exact, "
        "the summary above is not):\n\n" + "\n\n".join(parts)
    )


# ---------------------------------------------------------------------------
# Observability: the size log every cold build emits
# ---------------------------------------------------------------------------

def log_context_built(
    task_number: Any, prompt: str, *, msgs: int = 0,
    summary_chars: int = 0, pinned_chars: int = 0,
) -> str:
    """Emit (and return) the one-line size record for a cold context build.

    UNGATED on purpose — the rollout soaks these numbers with shaping still
    off, so the flag must not silence them. Never raises."""
    line = (
        f"context-built task={task_number} chars={len(prompt or '')} "
        f"msgs={msgs} summary_chars={summary_chars} "
        f"pinned_chars={pinned_chars} shaped={int(enabled())}"
    )
    try:
        log.info("%s", line)
    except Exception:  # noqa: BLE001 — a log line cannot cost a turn
        pass
    return line


# ---------------------------------------------------------------------------
# Warm sessions: the recycle predicate
# ---------------------------------------------------------------------------

def should_recycle(
    *, state: str, owners: int, current: Any, pct: Optional[float],
    threshold: Optional[float] = None, baseline: Optional[float] = None,
) -> bool:
    """Should this warm session be closed so the next turn cold-rebuilds?

    PURE — the caller does the locking and the usage call; this only decides.
    True needs ALL of: the flag on, the session IDLE, no dispatched turns
    queued (``owners``), nothing currently streaming (``current``), and a
    known context usage at or over the threshold. ``pct`` of ``None`` is the
    fail-open case (the usage call wedged or errored) and never recycles —
    an unknown is not a reason to throw away a warm session.

    ``baseline`` is the session's own first usage reading; a threshold under
    it is lifted (see ``effective_threshold``). At or over ``ceiling_pct()``
    the session recycles regardless — that is the overflow guard."""
    if not enabled():
        return False
    if (state or "") != "idle" or owners or current is not None:
        return False
    if pct is None:
        return False
    try:
        p = float(pct)
        if p >= ceiling_pct():
            return True
        thr = float(threshold if threshold is not None else compact_at_pct())
        base = None if baseline is None else float(baseline)
        return p >= effective_threshold(thr, base)
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------------------------
# External loop: the in-turn fold
# ---------------------------------------------------------------------------

def _exit_note(content: Any) -> str:
    """The ``exit=N`` line a bash result opens with, when there is one — the
    one fact from a folded tool result worth keeping (did it work?)."""
    head = str(content or "").split("\n", 1)[0].strip()
    return head if head.startswith("exit=") and len(head) <= 24 else ""


FOLD_CALL_CHARS = 200


def _call_label(call: Optional[dict]) -> str:
    """``name {args}`` for the assistant tool_call a folded result answered,
    capped — the exact call to re-run. "" when it can't be named."""
    if not call:
        return ""
    fn = call.get("function") or {}
    name = str(fn.get("name") or "").strip()
    if not name:
        return ""
    args = str(fn.get("arguments") or "").strip()
    if len(args) > FOLD_CALL_CHARS:
        args = args[:FOLD_CALL_CHARS] + "…"
    return f"{name} {args}".strip()


def _call_key(call: Optional[dict]) -> str:
    """Identity of a call for "was it re-run?": name + canonical args."""
    fn = (call or {}).get("function") or {}
    raw = fn.get("arguments") or ""
    try:
        args = json.dumps(json.loads(raw), sort_keys=True) if raw else ""
    except (TypeError, ValueError):
        args = str(raw).strip()
    return f"{fn.get('name') or ''} {args}"


def pending_elided_calls(messages: list[dict], limit: int = 12) -> list[str]:
    """Labels of calls whose result is ELIDED and that the model has not
    re-issued since. Each call counts once: a re-run that later folds again
    is "recovered" (it was re-run), so a notice built from this can never
    send a model round in circles. Pure; [] on any error."""
    try:
        order: list[tuple[str, str]] = []      # (call id, key) in call order
        calls: dict[str, dict] = {}
        for m in messages:
            if (m.get("role") or "") == "assistant":
                for c in m.get("tool_calls") or []:
                    if isinstance(c, dict) and c.get("id"):
                        calls[c["id"]] = c
                        order.append((c["id"], _call_key(c)))
        pos = {cid: i for i, (cid, _k) in enumerate(order)}
        out: list[str] = []
        seen: set[str] = set()
        for m in messages:
            if (m.get("role") or "") != "tool":
                continue
            if "elided to fit the context budget" not in str(m.get("content") or ""):
                continue
            cid = m.get("tool_call_id")
            if cid not in pos:
                continue
            key = order[pos[cid]][1]
            # Issued more than once = already re-run at least once: never
            # re-announced, even when the re-run's own result folds later.
            if key in seen or sum(1 for _c, k in order if k == key) > 1:
                continue
            seen.add(key)
            label = _call_label(calls.get(cid))
            if label:
                out.append(label)
        return out[:limit]
    except Exception:  # noqa: BLE001
        return []


def _fold_marker(content: Any, call: Optional[dict] = None) -> str:
    """What a folded tool result becomes. It NAMES the call it answered
    (eval parity: gpt-5.4 and nemotron lost 4/8 folded facts on
    case 7 behind a bare "re-run if needed" — they could not tell what was
    gone or how to get it back; gemini, which re-read, passed) and says in so
    many words that the content is no longer visible."""
    note = _exit_note(content)
    tail = f" ({note})" if note else ""
    label = _call_label(call)
    if not label:
        return f"[tool output elided to fit the context budget — re-run if needed{tail}]"
    return ("[tool output elided to fit the context budget — its content is no "
            f"longer in your context{tail}. Before quoting anything from it, "
            f"re-run: {label}]")


def _protected_from(messages: list[dict]) -> int:
    """Index of the first message belonging to the last
    ``EXTERNAL_PROTECT_EXCHANGES`` assistant turns — everything from here on
    is off-limits to the fold."""
    assistants = [i for i, m in enumerate(messages)
                  if (m.get("role") or "") == "assistant"]
    if len(assistants) <= EXTERNAL_PROTECT_EXCHANGES:
        return assistants[0] if assistants else len(messages)
    return assistants[-EXTERNAL_PROTECT_EXCHANGES]


def rendered_size(messages: list[dict]) -> int:
    """Characters the transcript costs on the wire. Fails open to 0 — an
    unmeasurable transcript is never folded."""
    try:
        return len(json.dumps(messages))
    except Exception:  # noqa: BLE001
        return 0


def fold_external_messages(
    messages: list[dict], *, budget: Optional[int] = None,
) -> tuple[list[dict], int]:
    """Blank the OLDEST tool results until the transcript fits ``budget``.

    Returns ``(messages, folded_count)``. Deterministic and model-free. Never
    touches the system message, the user context prompt, an assistant message
    (its ``tool_calls`` stubs must keep matching their ``tool_call_id``s or
    the request is rejected), or anything inside the last
    ``EXTERNAL_PROTECT_EXCHANGES`` exchanges. Identity when the flag is off,
    when the transcript already fits, or on any error."""
    if not enabled() or not messages:
        return messages, 0
    cap = budget if budget is not None else external_budget_chars()
    size = rendered_size(messages)
    if size <= 0 or size <= cap:
        return messages, 0

    limit = _protected_from(messages)
    out = list(messages)
    folded = 0
    calls = {c.get("id"): c for m in messages if (m.get("role") or "") == "assistant"
             for c in (m.get("tool_calls") or []) if isinstance(c, dict)}
    # Index 0 is the system message and index 1 the user context prompt; both
    # are pinned by definition, and the loop starts past them anyway because
    # neither is a tool result.
    for i in range(min(limit, len(out))):
        if size <= cap:
            break
        m = out[i]
        if (m.get("role") or "") != "tool":
            continue
        content = m.get("content")
        if "elided to fit the context budget" in str(content or ""):
            continue  # already folded on an earlier step
        marker = _fold_marker(content, calls.get(m.get("tool_call_id")))
        before = len(str(content or ""))
        if before <= len(marker):
            continue  # already small — folding it would not pay for itself
        out[i] = {**m, "content": marker}
        size -= before - len(marker)
        folded += 1
    if folded:
        log.info("external-fold folded=%s chars_now=%s budget=%s",
                 folded, size, cap)
    return out, folded
