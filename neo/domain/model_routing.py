"""Which model each of Neo's PURPOSES runs on, and what every call cost.

E4.1. Before this, the only way to move the topic router or
the inbox triage to a different model was an environment variable in a unit
file and a restart — operator work, invisible to the product. Now:

* ``model_routes`` is a table: purpose -> model id, edited by a super admin
  in Settings > Models (or ``PUT /api/model-routes/<purpose>``). It beats
  the env pins in ``intelligence.model_for`` — a row someone set on purpose
  must not be silently ignored because ``TOPIC_ROUTER_MODEL`` is still in
  the .env from 2025. An EXPLICIT ``model=`` argument from a caller still
  wins over everything: that is the caller saying "this one, specifically".
* a routed model may be an EXTERNAL id (``gpt-6.3-astra``, ``openrouter/...``):
  ``intelligence.complete*`` then runs the call through
  ``providers.complete_text`` instead of the Anthropic client. The caller
  does not know or care.
* ``model_spend`` is a ledger: one row per completed call — purpose, model,
  provider, engine (``api`` = one-shot through intelligence, ``external`` =
  an OpenAI-compatible provider, ``agent`` = a full Claude agent turn),
  tokens, and USD from ``neo.core.model_prices`` (NULL when unpriced).
  ``model_spend_summary`` folds it by engine / model / purpose for the
  Models pane and ``/healthz``.

Reads are cached for ``ECHO_MODEL_ROUTES_TTL`` seconds (30) per process: the
router is consulted on every fast-tier call, several per turn, and the
freeze storm was exactly "a SQLite open per hot-path lookup".
A write invalidates its own process's cache; other processes see it within
the TTL. Everything here fails OPEN — no DB, no table, no permission → the
engine's env/tier default, exactly as before.
"""
from __future__ import annotations

import logging
import os
from neo.core.config import env_get, setting
import threading
import time
from typing import Any, Optional

log = logging.getLogger("model_routing")

# The purposes Neo routes, with the tier each caller asks for. This is the
# list the Models pane shows BEFORE any call has happened, so a new
# deployment can set its routes on day one. A purpose that calls the engine
# but is not listed here still routes (the table is keyed by slug) — it
# just does not appear in the pane until it is added. Keep ``tier`` in step
# with the call site: it is what the "default" column means.
PURPOSES: tuple[dict[str, str], ...] = (
    {"slug": "agent_turn", "label": "Agent turn", "tier": "deep",
     "where": "Every full Neo turn (the main agent; a per-task pin wins)"},
    {"slug": "topic_router", "label": "Topic router", "tier": "fast",
     "where": "Which thread a message belongs to"},
    {"slug": "turn_router", "label": "Turn router", "tier": "fast",
     "where": "Light or heavy turn on a Fable-pinned thread (only the ambiguous middle asks)"},
    {"slug": "task_search", "label": "Task search", "tier": "fast",
     "where": "Prior-work lookup before a turn"},
    {"slug": "fast_lane", "label": "Fast lane", "tier": "fast",
     "where": "Instant answers that need no tools"},
    {"slug": "mention_gate", "label": "Mention gate", "tier": "fast",
     "where": "Is this message for Neo?"},
    {"slug": "message_edit", "label": "Message edit", "tier": "fast",
     "where": "Does an edit to an earlier message change Neo's reply?"},
    {"slug": "sensitivity", "label": "Sensitivity", "tier": "fast",
     "where": "Classify a message as sensitive"},
    {"slug": "recall_summary", "label": "Recall summary", "tier": "fast",
     "where": "Summarise a thread for recall"},
    {"slug": "thread_summary", "label": "Thread summary", "tier": "fast",
     "where": "The rolling thread summary"},
    {"slug": "email_addressing", "label": "Email addressing", "tier": "fast",
     "where": "Pick recipients for a draft"},
    {"slug": "approval_resolver", "label": "Approval resolver", "tier": "fast",
     "where": "Read a yes/no out of a reply"},
    {"slug": "translate", "label": "Translate", "tier": "fast",
     "where": "Translate a message"},
    {"slug": "draft_revoice", "label": "Draft re-voice", "tier": "standard",
     "where": "Rewrite a draft in the sender's voice"},
    {"slug": "self_driving", "label": "Self-driving", "tier": "standard",
     "where": "Draft the human's next message on autopilot"},
    {"slug": "self_driving_persona", "label": "Self-driving persona", "tier": "standard",
     "where": "The autopilot persona pass"},
    {"slug": "triage", "label": "Inbox triage", "tier": "standard",
     "where": "Hourly inbox classification and drafting"},
    {"slug": "addressee", "label": "Voice addressee", "tier": "fast",
     "where": "Live call: who is being spoken to"},
    {"slug": "fast_brain", "label": "Voice fast brain", "tier": "fast",
     "where": "Live call: the 1-3 s acknowledgement"},
    {"slug": "pane_pilot", "label": "Pane pilot", "tier": "fast",
     "where": "Right-pane browser: checks every login-macro step, drives when it can't"},
    {"slug": "mid_turn_responder", "label": "Mid-turn responder", "tier": "fast",
     "where": "Answers a message sent while the thread's turn is still running (no tools)"},
    {"slug": "quick_react", "label": "Quick react", "tier": "fast",
     "where": "Neo's instant emoji ack on a message, and whether to react back"},
    {"slug": "handsfree_intent", "label": "Hands-free intent", "tier": "fast",
     "where": "Hands-free mode: what a spoken utterance asks for"},
    {"slug": "bots_wizard", "label": "Bots wizard", "tier": "standard",
     "where": "The conversational bot builder's next question and draft"},
    {"slug": "app_logo", "label": "App logo", "tier": "standard",
     "where": "Generate an SVG logo for an app"},
    {"slug": "phoenix_emotions", "label": "Phoenix emotions", "tier": "fast",
     "where": "Phoenix: rate how the person felt in each message"},
    {"slug": "phoenix_postmortem", "label": "Phoenix postmortem", "tier": "fast",
     "where": "Phoenix: what went right and wrong before a fresh thread starts"},
)

PURPOSE_SLUGS = frozenset(p["slug"] for p in PURPOSES)

# Claude models a route may name. Ids from the Anthropic line-up
# (the same reference model_prices.py is built from). Older ids stay
# listed so a route already pinned to one still shows its label and can be
# re-picked; the "default" subs follow intelligence's tier constants.
# ``legacy`` marks every row that is NOT one of the four current models: both
# pickers fold those under a collapsed "More models" section.
# Mythos 5.2 is folded too: it is current, but only verified orgs can run it.
# Externals come from providers.selectable_models for the signed-in user.
CLAUDE_OPTIONS: tuple[dict[str, Any], ...] = (
    # Oldest -> newest WITHIN each family: bots.model_id() takes the LAST id
    # of a family as "the newest". Previous ids stay so pinned routes resolve.
    {"id": "claude-haiku-4-5", "label": "Haiku 4.5", "sub": "Previous fast", "legacy": True},
    {"id": "claude-haiku-5-5", "label": "Haiku 5.5", "sub": "Fast tier default"},
    {"id": "claude-sonnet-4-6", "label": "Sonnet 4.6", "sub": "Previous standard", "legacy": True},
    {"id": "claude-sonnet-5", "label": "Sonnet 5", "sub": "Previous standard", "legacy": True},
    {"id": "claude-sonnet-5-5", "label": "Sonnet 5.5", "sub": "Previous standard", "legacy": True},
    {"id": "claude-sonnet-5-6", "label": "Sonnet 5.6", "sub": "Standard tier default"},
    {"id": "claude-opus-4-6", "label": "Opus 4.6", "sub": "Previous deep", "legacy": True},
    {"id": "claude-opus-4-7", "label": "Opus 4.7", "sub": "Previous deep", "legacy": True},
    {"id": "claude-opus-4-8", "label": "Opus 4.8", "sub": "Previous deep", "legacy": True},
    {"id": "claude-opus-5", "label": "Opus 5", "sub": "Previous deep", "legacy": True},
    {"id": "claude-opus-5-5", "label": "Opus 5.5", "sub": "Previous deep", "legacy": True},
    {"id": "claude-opus-5-6", "label": "Opus 5.6", "sub": "Deep tier default"},
    {"id": "claude-fable-5", "label": "Fable 5", "sub": "Previous Fable", "legacy": True},
    {"id": "claude-fable-5-1", "label": "Fable 5.1", "sub": "Previous Fable", "legacy": True},
    {"id": "claude-fable-5-2", "label": "Fable 5.2", "sub": "Most capable, pricier"},
    # Limited availability (verified orgs only): listed so an org that has
    # access can route to it; a call from an org without access fails.
    {"id": "claude-mythos-5", "label": "Mythos 5 (limited access)", "sub": "Previous Mythos", "legacy": True},
    {"id": "claude-mythos-5-1", "label": "Mythos 5.1 (limited access)", "sub": "Previous Mythos", "legacy": True},
    {"id": "claude-mythos-5-2", "label": "Mythos 5.2 (limited access)", "sub": "Limited access, verified orgs", "legacy": True},
)

# Retired id -> the current model that replaced it. Every value must be a
# SELECTABLE_MODELS id (routes/api.py re-exports this map for the org
# allowlist). Mythos has no entry: its successor is not one every org can run.
_SUCCESSOR = {
    "claude-opus-4-6": "claude-opus-5-6",
    "claude-opus-4-7": "claude-opus-5-6",
    "claude-opus-4-8": "claude-opus-5-6",
    "claude-opus-5": "claude-opus-5-6",
    "claude-opus-5-5": "claude-opus-5-6",
    "claude-sonnet-4-6": "claude-sonnet-5-6",
    "claude-sonnet-5": "claude-sonnet-5-6",
    "claude-sonnet-5-5": "claude-sonnet-5-6",
    "claude-haiku-4-5": "claude-haiku-5-5",
    "claude-fable-5": "claude-fable-5-2",
    "claude-fable-5-1": "claude-fable-5-2",
}

# When the ids above were retired (unix, 2026-12-24T00:00Z: the current line-up
# landed 2026-12-23). A route pinned BEFORE this chose what was then the newest
# model, so it moves to the successor. A route pinned AFTER it was picked out of
# "More models" on purpose, so it is kept: otherwise the picker would offer a
# model the route then silently refuses to run. When a later refresh retires
# another id, give that id its own entry in _RETIRED_AT_BY_ID.
_RETIRED_AT = 1_798_070_400
_RETIRED_AT_BY_ID: dict[str, int] = {}


def current_id(model: str, pinned_at: Any = None) -> str:
    """``model``, or its successor when it was retired after ``pinned_at``
    (unix seconds). No date means "unknown, assume an old pin"."""
    nxt = _SUCCESSOR.get(model)
    if not nxt:
        return model
    try:
        at = float(pinned_at or 0)
    except (TypeError, ValueError):
        at = 0.0
    return nxt if at < _RETIRED_AT_BY_ID.get(model, _RETIRED_AT) else model


_FAMILY_ORDER = ("opus", "sonnet", "haiku", "fable", "mythos")


def picker_options() -> list[dict]:
    """CLAUDE_OPTIONS in the order a picker shows them: the current models,
    then the ``legacy`` ones, by family and newest first."""
    rows = [dict(o) for o in reversed(CLAUDE_OPTIONS)]
    rows.sort(key=lambda o: (bool(o.get("legacy")),
                             _FAMILY_ORDER.index(o["id"].split("-")[1])))
    return rows


def _ttl() -> float:
    try:
        return float(setting("MODEL_ROUTES_TTL", "30"))
    except ValueError:
        return 30.0


def enabled() -> bool:
    """``ECHO_MODEL_ROUTES=0`` turns the table off (env/tier only)."""
    return setting("MODEL_ROUTES", "1").strip().lower() not in ("0", "off", "false", "no")


_cache: dict[str, Any] = {"at": 0.0, "routes": {}, "upgraded": {}}
_cache_lock = threading.Lock()


def _default_store():
    try:
        from neo.core import storage  # noqa: WPS433 — lazy: the engine must import without a DB

        return storage.open_default_store()
    except Exception:  # noqa: BLE001
        return None


def invalidate() -> None:
    with _cache_lock:
        _cache["at"] = 0.0


def routes(store: Any = None, *, fresh: bool = False) -> dict[str, str]:
    """purpose -> model for every row, cached per process for the TTL.

    A row pinned to an id that has since been retired reads as its successor
    (``current_id``); the stored row is left alone, and ``upgraded_from`` says
    what it holds."""
    now = time.monotonic()
    with _cache_lock:
        if not fresh and now - _cache["at"] < _ttl():
            return dict(_cache["routes"])
    st = store if store is not None else _default_store()
    out: dict[str, str] = {}
    upgraded: dict[str, str] = {}
    if st is not None:
        try:
            for slug, row in (st.list_model_routes() or {}).items():
                model = (row.get("model") or "").strip()
                if model:
                    out[slug] = current_id(model, row.get("updated_at"))
                    if out[slug] != model:
                        upgraded[slug] = model
        except Exception as e:  # noqa: BLE001 — fail open to env/tier
            log.debug("model_routing: list failed: %s", e)
            return dict(_cache["routes"])
    with _cache_lock:
        _cache["routes"] = dict(out)
        _cache["upgraded"] = upgraded
        _cache["at"] = now
    return out


def route_for(purpose: str, store: Any = None) -> Optional[str]:
    """The routed model for ``purpose``, or None (= engine default)."""
    if not enabled() or not purpose:
        return None
    return routes(store).get(purpose) or None


def upgraded_from(purpose: str) -> Optional[str]:
    """The retired id stored for ``purpose`` when its route was auto-upgraded
    (as of the last ``routes`` read), else None."""
    with _cache_lock:
        return _cache["upgraded"].get(purpose)


def set_route(store: Any, purpose: str, model: str, *, actor: str) -> dict:
    """Pin ``purpose`` to ``model`` ("" clears). Returns the effective row."""
    slug = (purpose or "").strip()
    if not slug:
        raise ValueError("purpose required")
    store.set_model_route(slug, (model or "").strip(), actor=actor)
    invalidate()
    return effective(slug, store=store)


def effective(purpose: str, store: Any = None) -> dict:
    """What ``purpose`` runs on right now and WHY: route / env / default."""
    from neo.core import intelligence  # noqa: WPS433 — lazy, avoids an import cycle

    routed = route_for(purpose, store)
    spec = next((p for p in PURPOSES if p["slug"] == purpose), None)
    tier = (spec or {}).get("tier", "fast")
    if routed:
        old = upgraded_from(purpose)
        return {"purpose": purpose, "model": routed, "source": "route", "tier": tier,
                **({"upgraded_from": old} if old else {})}
    model = intelligence.model_for(purpose, tier, consult_routes=False)
    legacy = intelligence._LEGACY_ENV.get(purpose)
    pinned = bool(legacy and (env_get(legacy, "") if legacy.startswith("ECHO_")
                              else os.environ.get(legacy, "")).strip())
    own = intelligence._PURPOSE_DEFAULTS.get(purpose)
    if not pinned and own:
        pinned = bool(setting(own[0], "").strip())
    elif not pinned:
        tier_var = {"fast": "ECHO_FAST_MODEL", "standard": "ECHO_STANDARD_MODEL",
                    "deep": "ECHO_DEEP_MODEL"}.get(tier, "ECHO_FAST_MODEL")
        pinned = bool((env_get(tier_var) or "").strip()
                      or (tier == "fast" and os.environ.get("FAST_BRAIN_MODEL", "").strip())
                      or (tier == "standard" and os.environ.get("NEO_MODEL", "").strip()))
    return {"purpose": purpose, "model": model,
            "source": "env" if pinned else "default", "tier": tier}


def table(store: Any = None) -> list[dict]:
    """Every known purpose (plus any routed slug not in PURPOSES) with its
    effective model — the rows the Models pane renders."""
    rows: list[dict] = []
    known = {p["slug"] for p in PURPOSES}
    current = routes(store, fresh=True)
    for p in PURPOSES:
        e = effective(p["slug"], store)
        rows.append({**p, **e})
    for slug in sorted(set(current) - known):
        rows.append({"slug": slug, "label": slug, "where": "", **effective(slug, store)})
    return rows


# --------------------------------------------------------------------------
# The ledger
# --------------------------------------------------------------------------

def _usage_field(usage: Any, *names: str) -> int:
    for n in names:
        v = usage.get(n) if isinstance(usage, dict) else getattr(usage, n, None)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                continue
    return 0


def normalize_usage(usage: Any) -> Optional[dict]:
    """One provider usage block in the ledger's terms, or None when it
    carries no token counts at all (then the call is UNPRICED, never $0).

    Returns ``{input_tokens, output_tokens, cache_read_tokens,
    cache_write_tokens}`` where ``input_tokens`` is the UNCACHED input only:

    * Anthropic-style blocks (``input_tokens`` / ``cache_read_input_tokens`` /
      ``cache_creation_input_tokens``, or the CLI's camelCase) already
      reports the three disjointly.
    * OpenAI-compatible (OpenAI, Gemini's compat endpoint, Groq, OpenRouter)
      reports ``prompt_tokens`` INCLUDING the cached part
      (``prompt_tokens_details.cached_tokens``), so the cached share is split
      out and billed at the cache rate instead of the full input rate.
      ``completion_tokens`` is the output; when ``total_tokens`` exceeds
      prompt + completion the gap is reasoning/thinking tokens a provider
      left out of ``completion_tokens`` (Gemini's thoughts) — billed as
      output, which is how the vendors bill them."""
    if usage is None:
        return None

    def g(name: str) -> Any:
        return usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)

    def n(v: Any) -> int:
        try:
            return max(0, int(v or 0))
        except (TypeError, ValueError):
            return 0

    if g("input_tokens") is not None or g("inputTokens") is not None \
            or g("output_tokens") is not None or g("outputTokens") is not None:
        return {
            "input_tokens": _usage_field(usage, "input_tokens", "inputTokens"),
            "output_tokens": _usage_field(usage, "output_tokens", "outputTokens"),
            "cache_read_tokens": _usage_field(usage, "cache_read_input_tokens",
                                              "cacheReadInputTokens"),
            "cache_write_tokens": _usage_field(usage, "cache_creation_input_tokens",
                                               "cacheCreationInputTokens"),
        }
    if g("prompt_tokens") is None and g("completion_tokens") is None:
        return None
    prompt = n(g("prompt_tokens"))
    completion = n(g("completion_tokens"))
    details = g("prompt_tokens_details")
    cached = 0
    if isinstance(details, dict):
        cached = n(details.get("cached_tokens"))
    elif details is not None:
        cached = n(getattr(details, "cached_tokens", 0))
    cached = min(cached, prompt)
    total = n(g("total_tokens"))
    if total > prompt + completion:
        completion = total - prompt
    return {"input_tokens": prompt - cached, "output_tokens": completion,
            "cache_read_tokens": cached, "cache_write_tokens": 0}


def price_usage(model: str, usage: Any) -> Optional[float]:
    """USD for one call's ``usage`` on ``model`` (model_prices), or None when
    the usage carries no token counts or the model has no known rate."""
    u = normalize_usage(usage)
    if u is None:
        return None
    from neo.core import model_prices  # noqa: WPS433

    return model_prices.usd_for(model, u["input_tokens"], u["output_tokens"],
                                u["cache_read_tokens"], u["cache_write_tokens"])


def record_spend(
    *,
    purpose: str,
    model: str,
    provider: str,
    engine: str,
    usage: Any = None,
    usd: Optional[float] = None,
    ms: Optional[int] = None,
    task_number: Optional[int] = None,
    store: Any = None,
    attempt_id: Optional[str] = None,
    payer: Optional[str] = None,
    unpriced: bool = False,
    reason: Optional[str] = None,
    system_job: Optional[str] = None,
    add_to_task: bool = False,
    strict: bool = False,
    task_turns: int = 1,
) -> Optional[float]:
    """One row in ``model_spend``. Prices the call from the usage block when
    ``usd`` is not given. A call whose usage was never seen (``usage`` None)
    is UNPRICED — usd NULL — never priced as zero tokens. Never raises: spend
    accounting rides on the side of real work. Returns the USD recorded
    (None = unpriced). ``add_to_task`` adds the priced USD to the task's
    running total in the same transaction as a NEW row (never on a repeat);
    ``task_turns`` is how many turns that increment counts (0 for the 2nd+
    model call of one tool-loop turn). Usage in either dialect — Anthropic
    or OpenAI-compatible, cached tokens split out (normalize_usage)."""
    try:
        norm = normalize_usage(usage)
        if norm is None and usd is None:
            unpriced = True   # no usage, or a usage block with no token counts
        norm = norm or {}
        inp = int(norm.get("input_tokens") or 0)
        out = int(norm.get("output_tokens") or 0)
        cache_r = int(norm.get("cache_read_tokens") or 0)
        cache_w = int(norm.get("cache_write_tokens") or 0)
        if usd is None and not unpriced:
            from neo.core import model_prices  # noqa: WPS433

            usd = model_prices.usd_for(model, inp, out, cache_r, cache_w)
        st = store if store is not None else _default_store()
        if st is None or not hasattr(st, "log_model_spend"):
            return usd
        st.log_model_spend(
            purpose=purpose, model=model, provider=provider, engine=engine,
            input_tokens=inp, output_tokens=out, cache_read_tokens=cache_r,
            usd=usd, ms=ms, task_number=task_number,
            **{k: v for k, v in (("attempt_id", attempt_id), ("payer", payer),
                                 ("reason", reason), ("system_job", system_job))
               if v},
            **({"task_usd": usd} if (add_to_task and usd and task_number is not None) else {}),
            **({"task_turns": int(task_turns)}
               if (add_to_task and usd and task_number is not None and int(task_turns) != 1)
               else {}),
        )
        return usd
    except Exception as e:  # noqa: BLE001
        if strict:   # the router's ledger writer reports a lost row
            raise
        log.debug("model_routing: spend not recorded (%s)", e)
        return None


def spend_summary(store: Any = None, *, days: float = 7) -> dict:
    st = store if store is not None else _default_store()
    if st is None:
        return {"days": days, "calls": 0, "usd": 0.0, "unpriced_calls": 0,
                "by_engine": [], "by_model": [], "by_purpose": []}
    since = int(time.time() - days * 86400)
    out = st.model_spend_summary(since=since)
    out["days"] = days
    return out
