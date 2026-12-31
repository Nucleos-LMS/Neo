"""Per-TURN model routing: a Fable-pinned thread pays Fable prices only for
the turns that need Fable.

The costliest model is worth it for complex bugs, but short follow-ups
("ok, what else?") do not need it: a cheaper model answers them the same.
A pin on the TASK was the only

The rule is small and deterministic first, model second:

* ``classify(prompt)`` — ``"heavy"`` when the message carries an error, a
  stack trace, a branch/commit/file/URL, code, or asks to fix / debug /
  build / change / investigate / explain-why; ``"light"`` when it is short
  and carries none of that; the ambiguous middle asks the fast model
  (Haiku, the tier that already runs per turn) for one word. Every
  decision returns its reason.
* ``route(task, prompt, store)`` — applies the policy: a task pinned to a
  Fable model routes a light turn to the org default
  (``spawn_options.resolve_model(None)``) and a heavy turn to the pin. A
  task not pinned to Fable is NEVER touched. ``ECHO_TURN_ROUTING=0`` turns
  the whole thing off. Audited as ``turn_routed`` (class, model, reason).

The session layer keeps one warm session per task on one model, and a
routed override NEVER tears one down (cold-only routing: the
original per-turn recreate flip-flopped Fable<->Opus, cold-starting the
session each time — the thread lost its tool state and the rebuild cost
more than the cheaper model saved; audited ``turn_route_kept_warm`` when a
route loses to a warm session). The router chooses a model only when the
session is created; a user's PIN change still recreates as before. The
spend ledger already names the model per turn, so the choice is visible
where the cost is.
"""
from __future__ import annotations

import logging
import os
from neo.core.config import env_get
import re
from typing import Any, Optional

log = logging.getLogger("neo.core.turn_router")

FLAG = "NEO_TURN_ROUTING"
HEAVY = "heavy"
LIGHT = "light"
EV_ROUTED = "turn_routed"
EV_RECREATE = "turn_route_recreate"
EV_KEPT_WARM = "turn_route_kept_warm"

LIGHT_MAX_WORDS = 25

_HEAVY_WORDS = re.compile(
    r"\b(fix|debug|build|implement|investigate|diagnose|refactor|rewrite|"
    r"change|patch|deploy|ship|promote|migrate|why (does|is|did|won't|doesn't|isn't)|"
    r"error|exception|traceback|stack ?trace|failing|fails|failed|broken|crash|"
    r"regression|bug|timeout|500|403|404)\b",
    re.I,
)
# Things that only show up when someone is handing over technical material.
_HEAVY_SHAPES = re.compile(
    r"(https?://\S+|\b[a-z0-9_./-]+\.(py|ts|tsx|js|sh|md|json|yml|yaml|sql)\b|"
    r"\bselfmod/|\b[0-9a-f]{7,40}\b|```|\bdef |\bclass |\$ |Traceback|\bat line \d+)",
    re.I,
)


def enabled() -> bool:
    return (env_get(FLAG) or "1").strip().lower() not in ("0", "off", "false", "no")


def is_fable(model: Optional[str]) -> bool:
    return "fable" in (model or "").lower()


def classify(prompt: str, *, ask: Any = None) -> tuple[str, str]:
    """``(class, reason)``. ``ask`` is the fast-model fallback: a callable
    taking the prompt and returning "heavy"/"light"/None; None or a failure
    means heavy (the expensive mistake is the cheap model on a hard turn).
    """
    text = (prompt or "").strip()
    if not text:
        return LIGHT, "empty"
    if _HEAVY_SHAPES.search(text):
        return HEAVY, "technical material (path, url, sha, code or trace)"
    m = _HEAVY_WORDS.search(text)
    if m:
        return HEAVY, f"asks to {m.group(0).lower()}"
    words = len(text.split())
    if words <= LIGHT_MAX_WORDS:
        return LIGHT, f"short ({words} words), nothing technical"
    if ask is None:
        return HEAVY, "long and unclassified; no fast model"
    try:
        verdict = (ask(text) or "").strip().lower()
    except Exception as e:  # noqa: BLE001 — a routing failure must not fail the turn
        log.warning("turn router fast-model call failed: %s", e)
        verdict = ""
    if verdict.startswith("light"):
        return LIGHT, "fast model: light"
    return HEAVY, "fast model: heavy" if verdict else "fast model unavailable → heavy"


def _default_ask(text: str, *, requester: Optional[str],
                 store: Any = None) -> Optional[str]:
    """One word from the fast tier. Imported lazily: intelligence pulls the
    Anthropic client, which a unit test never wants."""
    try:
        from neo.core import intelligence  # noqa: WPS433
    except Exception:  # noqa: BLE001
        return None
    try:
        return intelligence.complete(
            "Classify the following request for an AI assistant as LIGHT (a short "
            "follow-up, acknowledgement, scheduling, summary, or a question answerable "
            "from the conversation) or HEAVY (debugging, code or infrastructure work, "
            "multi-step investigation, anything needing tools). Answer with exactly one "
            "word: LIGHT or HEAVY.\n\nRequest:\n" + text[:2000],
            purpose="turn_router", max_tokens=3, tier="fast", timeout=8.0,
            requester=requester, store=store,
        )
    except Exception:  # noqa: BLE001
        return None


def default_model() -> Optional[str]:
    try:
        from neo.core import spawn_options as so  # noqa: WPS433

        return so.resolve_model(None)
    except Exception:  # noqa: BLE001
        return None


def route(task: dict, prompt: str, store: Any = None, *, ask: Any = _default_ask,
          requester: Optional[str] = None) -> dict:
    """``{"routed": bool, "model": str|None, "class": str|None, "reason": str}``.

    ``model`` is the model THIS turn should run on: the pin, or the org
    default for a light turn on a Fable-pinned task. ``routed`` is True only
    when the policy changed something — a non-Fable task always comes back
    ``routed=False, model=<its pin>``.
    """
    pin = (task or {}).get("model") or None
    out = {"routed": False, "model": pin, "class": None, "reason": ""}
    if not enabled():
        out["reason"] = "routing off"
        return out
    if not is_fable(pin):
        out["reason"] = "task not pinned to Fable"
        return out
    if ask is _default_ask:
        # The classify call is FOR the person whose turn is being routed.
        def ask(t: str, _a=ask) -> Optional[str]:  # noqa: F811
            return _a(t, requester=requester, store=store)
    cls, why = classify(prompt, ask=ask)
    out["class"] = cls
    if cls == LIGHT:
        alt = default_model()
        if alt and not is_fable(alt):
            out.update(routed=True, model=alt, reason=why)
        else:
            out["reason"] = f"{why}; default is Fable too, keeping pin"
    else:
        out["reason"] = why
    _audit(store, task, out, pin)
    return out


def _audit(store: Any, task: dict, out: dict, pin: Optional[str]) -> None:
    if store is None:
        return
    try:
        store.log_turn_audit(
            EV_ROUTED, task_number=(task or {}).get("task_number"),
            requester=(task or {}).get("owner_email"),
            detail=f"{out['class']} -> {out['model']} (pin {pin}): {out['reason']}"[:400],
        )
    except Exception:  # noqa: BLE001 — audit never fails a turn
        pass


def audit_recreate(store: Any, task_number: Optional[int], *, from_model: Optional[str],
                   to_model: Optional[str]) -> None:
    if store is None:
        return
    try:
        store.log_turn_audit(EV_RECREATE, task_number=task_number,
                             detail=f"{from_model} -> {to_model}")
    except Exception:  # noqa: BLE001
        pass


def audit_kept_warm(store: Any, task_number: Optional[int], *,
                    session_model: Optional[str],
                    routed_model: Optional[str]) -> None:
    """A routed override lost to a live warm session (routing is cold-only):
    record that the turn stayed on the session's model."""
    if store is None:
        return
    try:
        store.log_turn_audit(EV_KEPT_WARM, task_number=task_number,
                             detail=f"kept {session_model}, routed {routed_model}")
    except Exception:  # noqa: BLE001
        pass
