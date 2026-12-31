"""One choke point for every direct Anthropic API call Neo makes.

WHY THIS EXISTS
---------------
Before this module there were four hand-copied ``_api_key()`` resolvers
(``topic_router``, ``thread_context``, ``neo/web/task_search``,
``neo/web/translate``), eight independent ``*_MODEL`` environment variables
that all defaulted to the same Haiku string, and two different transports
(the ``anthropic`` SDK in five places, raw ``urllib``/``httpx`` in two).
Changing which model Neo's fast paths run on meant finding and editing
eight files, and any one of them silently kept the old model when missed.

Everything that talks to the Messages API directly now goes through here.
The heavyweight agent paths (``runner.run``, the session worker, the voice
tiers) run through the Claude Agent SDK and are NOT in scope — they route
their model through ``spawn_options``.

WHAT CALLERS GET
----------------
``decision()``     who pays -- spawn_options.auth_env's Decision, THE router
``model_for()``    the resolved model id for a named purpose
``complete()``     prompt in, text out, ``None`` on any failure
``acomplete()``    the same, on an event loop

Callers keep their own prompts and their own parsing. This module owns
credentials, model choice, transport, timeouts and failure semantics —
nothing else.

NO EXCEPTIONS ESCAPE. Every helper degrades to ``None`` and logs, because
each call site here is an enhancement to a path that must still work when
the API is unreachable (a Slack ack, a triage sweep, a subtitle line).
"""
from __future__ import annotations

import logging
import os
from neo.core.config import env_get, setting
import time
import uuid
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("intelligence")

# --------------------------------------------------------------------------
# Tiers. Three names, so a model move is one edit here instead of eight.
# --------------------------------------------------------------------------
# FAST — classification, routing, ranking, summarization. Cheap and quick;
#   every caller has a working fallback when it fails or times out.
#   Haiku 5.5 (was Haiku 4.5): it thinks by default and rejects
#   sampling params / budget_tokens, so every fast call goes through
#   ``model_params`` below, which turns thinking off for it.
FAST_MODEL = "claude-haiku-5-5"
# STANDARD — the turn-taking brain (Slack, web, email, triage). Set in the
#   deployed triage unit as NEO_MODEL; Branch B moves that pin in here.
STANDARD_MODEL = "claude-sonnet-5-6"
# DEEP — reserved for work where correctness beats cost.
DEEP_MODEL = "claude-opus-5-6"

# Purpose -> the environment variable that overrode it before this module
# existed. These names are LOAD-BEARING: they are the documented knobs and
# may be set in a deployed unit or .env, so the per-purpose variable keeps
# winning over the new global one.
_LEGACY_ENV: dict[str, str] = {
    "sensitivity": "SENSITIVITY_MODEL",
    "recall_summary": "RECALL_SUMMARIZER_MODEL",
    "topic_router": "TOPIC_ROUTER_MODEL",
    "thread_summary": "ECHO_SUMMARY_MODEL",
    "email_addressing": "EMAIL_ADDRESSING_MODEL",
    "fast_lane": "VULCAN_FAST_MODEL",
    "task_search": "ECHO_SEARCH_MODEL",
    "translate": "ECHO_TRANSLATE_MODEL",
    # The voice fast layer. Latency-critical (1-3s ack on a live call), so
    # these two take client() + model_for() and keep their own asyncio
    # timeout structure rather than going through complete().
    "addressee": "ADDRESSEE_MODEL",
    "fast_brain": "FAST_BRAIN_MODEL",
    # Hourly inbox triage (classification + drafting — standard tier). The
    # neo-triage.service unit's Environment=NEO_MODEL pin NEVER took
    # effect: systemd's EnvironmentFile= overrides Environment= regardless of
    # order, so the instance env file's NEO_MODEL silently won and triage ran the
    # deep model for months. triage.py now pins its model here instead.
    "triage": "TRIAGE_MODEL",
    # The one-token liveness check a seat token gets when it is saved
    # (neo.core.seat_token). Any Claude model answers 401 the same way.
    "seat_validate": "NEO_SEAT_VALIDATE_MODEL",
}

# The right-pane browser pilot (neo.core.pane_pilot) checks EVERY login
# step, so it pins the fastest model rather than the fast tier's default.
# Re-routable as purpose ``pane_pilot``; NEO_PANE_PILOT_MODEL overrides.
PANE_PILOT_MODEL = "claude-haiku-5-5"
# When that model is down the pilot retries, then falls back to
# this one before reporting pilot_model_unavailable.
# NEO_PANE_PILOT_FALLBACK_MODEL overrides.
PANE_PILOT_FALLBACK_MODEL = "claude-sonnet-5-6"

# Purposes whose default is NOT their tier's: (setting name, default). Read by
# model_for, so the Models pane (model_routing.effective) shows what the call
# site actually runs — it used to show pane_pilot on the fast tier's Haiku 4.5
# while pane_pilot.model() ran PANE_PILOT_MODEL.
_PURPOSE_DEFAULTS: dict[str, tuple[str, str]] = {
    "pane_pilot": ("PANE_PILOT_MODEL", PANE_PILOT_MODEL),
}


# --------------------------------------------------------------------------
# Per-model request rules for the Claude 5.5 line-up (claude-api reference,
# cached 2026-10-06; Opus/Sonnet 5.6 added, same class as 5.5:
# adaptive thinking always on, default effort medium). One table, so a call site never hard-codes them:
#   * forced tool_choice (any/tool) is a 400 on Opus 5.5, Sonnet 5.5,
#     Fable 5.1/5.2 and Mythos 5.1;
#   * thinking is ON by default on every 5.x model. On a fast call with a
#     200-token budget that thinking can eat the whole reply, so a low-latency
#     call turns it off where the model allows it: Haiku 5.5 takes
#     {"type": "disabled"} (at its default effort), Sonnet 5.5 only
#     {"type": "between_tools"}, and Opus 5.5 / Fable can't disable it at
#     all — they get effort "low" instead;
#   * forced tool use with thinking on is refused, so a forced call on Haiku
#     5.5 needs thinking off too;
#   * temperature/top_p/top_k: non-default values are a 400 on every 5.x
#     model. No intelligence call sends them; anthropic_messages strips them.
# --------------------------------------------------------------------------
_NO_FORCED_TOOL = ("claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5", "claude-sonnet-5-6",
                   "claude-fable", "claude-mythos")
_THINKING_OFF: dict[str, dict] = {
    "claude-haiku-5-5": {"thinking": {"type": "disabled"}},
    "claude-sonnet-5-5": {"thinking": {"type": "between_tools"}},
    "claude-sonnet-5-6": {"thinking": {"type": "between_tools"}},
}
_EFFORT_LOW_ONLY = ("claude-opus-5-5", "claude-opus-5-6", "claude-fable", "claude-mythos")


def _bare(model: str) -> str:
    m = (model or "").strip().lower()
    return m[len("neo/"):] if m.startswith("neo/") else m


def _family(model: str, families: tuple[str, ...] | dict) -> Optional[str]:
    m = _bare(model)
    for f in sorted(families, key=len, reverse=True):
        if m == f or m.startswith(f + "-") or m.startswith(f + "["):
            return f
    return None


def rejects_forced_tool_choice(model: str) -> bool:
    """True for models that 400 on tool_choice any/tool."""
    return _family(model, _NO_FORCED_TOOL) is not None


def rejects_sampling_params(model: str) -> bool:
    """True for Claude 5.x models (non-default temperature/top_p is a 400)."""
    import re
    return bool(re.match(r"claude-[a-z]+-5(?:$|[-\[])", _bare(model)))


def model_params(model: str, *, low_latency: bool = True) -> dict:
    """Extra Messages-API kwargs ``model`` needs for a short, quick call.
    {} for models that run without thinking by default (Haiku 4.5)."""
    if not low_latency:
        return {}
    f = _family(model, _THINKING_OFF)
    if f:
        return {k: dict(v) for k, v in _THINKING_OFF[f].items()}
    if _family(model, _EFFORT_LOW_ONLY):
        return {"output_config": {"effort": "low"}}
    return {}


def _merge_params(kwargs: dict, model: str, *, low_latency: bool) -> dict:
    """``kwargs`` plus model_params, merging output_config (complete_json
    already sets output_config.format)."""
    for k, v in model_params(model, low_latency=low_latency).items():
        if k == "output_config" and isinstance(kwargs.get(k), dict):
            kwargs[k] = {**v, **kwargs[k]}
        else:
            kwargs[k] = v
    return kwargs


def tool_choice_for(model: str, tool_choice: dict, tools: list[dict]) -> tuple[dict, str]:
    """``(tool_choice, system_suffix)`` that ``model`` accepts. A forced
    choice on a model that rejects it becomes ``auto`` (keeping
    disable_parallel_tool_use) plus a system line naming the tool — the
    reference's replacement for forced tool use. A reply with no tool call
    is then possible; acall_tool returns None for it like any failure."""
    kind = (tool_choice or {}).get("type")
    if kind not in ("any", "tool") or not rejects_forced_tool_choice(model):
        return tool_choice, ""
    auto: dict = {"type": "auto"}
    if "disable_parallel_tool_use" in tool_choice:
        auto["disable_parallel_tool_use"] = tool_choice["disable_parallel_tool_use"]
    if kind == "tool":
        line = (f"Answer ONLY by calling the `{tool_choice.get('name')}` tool exactly "
                "once. Do not reply with text.")
    else:
        names = ", ".join(f"`{t.get('name')}`" for t in tools or [] if t.get("name"))
        line = (f"Answer ONLY by calling exactly one of these tools: {names}. "
                "Do not reply with text.")
    return auto, line

def decision(requester: str | None = None, *, system_job: str | None = None,
             store: Any = None):
    """The router's Decision for a direct Messages call made for
    ``requester``. Not chosen here: spawn_options.auth_env is the one router
    for every Claude credential. A ready seat PAYS on this
    transport (Bearer + the OAuth beta). With no requester the caller must
    have DECLARED a named ``system_job`` — a missing requester is never
    promoted to one here (round 3): no requester and no job is refused, and
    every helper below returns None for it."""
    from neo.core import spawn_options as so  # lazy: spawn_options imports us
    return so.auth_env({}, requester, store, system_job=system_job,
                       transport=so.TRANSPORT_MESSAGES)


def configured(requester: str | None = None, *, system_job: str | None = None,
               store: Any = None) -> bool:
    """True when the router authorises a payer for a direct call. Use this to
    skip work, not to report absence — a caller that says "no access" without
    having tried is a bug."""
    try:
        return decision(requester, system_job=system_job, store=store).authorized
    except Exception:  # noqa: BLE001
        return False


def _routed(purpose: str) -> Optional[str]:
    """The ``model_routes`` row for ``purpose`` (E4.1), or None. Fails open:
    no DB, no table, routing switched off — all mean "use the env/tier"."""
    try:
        from neo.domain import model_routing  # noqa: WPS433 — lazy: no DB at import

        return model_routing.route_for(purpose)
    except Exception:  # noqa: BLE001
        return None


def model_for(purpose: str, tier: str = "fast", *, consult_routes: bool = True) -> str:
    """Resolve the model id for ``purpose``.

    Precedence, most specific first:
      0. the ``model_routes`` table (E4.1) — what a super admin set in
         Settings > Models; a row set on purpose beats an env pin left in
         a unit file. ``consult_routes=False`` skips it (the pane uses that
         to show what the env/tier alone would pick).
      1. the purpose's own legacy variable (e.g. ``TOPIC_ROUTER_MODEL``)
      2. ``ECHO_FAST_MODEL`` / ``ECHO_STANDARD_MODEL`` / ``ECHO_DEEP_MODEL``
      3. ``FAST_BRAIN_MODEL`` (fast tier only — the pre-existing global)
      4. the tier default above

    Unknown purposes are fine: they just skip steps 0 and 1.
    """
    if consult_routes:
        routed = _routed(purpose)
        if routed:
            return routed
    legacy = _LEGACY_ENV.get(purpose)
    if legacy:
        val = (env_get(legacy, "") if legacy.startswith("ECHO_")
               else os.environ.get(legacy, "")).strip()
        if val:
            return val
    own = _PURPOSE_DEFAULTS.get(purpose)
    if own:
        return setting(own[0], "").strip() or own[1]
    tier = (tier or "fast").lower()
    if tier == "standard":
        return (
            setting("STANDARD_MODEL", "").strip()
            or os.environ.get("NEO_MODEL", "").strip()
            or STANDARD_MODEL
        )
    if tier == "deep":
        return setting("DEEP_MODEL", "").strip() or DEEP_MODEL
    return (
        setting("FAST_MODEL", "").strip()
        or os.environ.get("FAST_BRAIN_MODEL", "").strip()
        or FAST_MODEL
    )


# Clients are reused, keyed by (kind, credential fingerprint, timeout) — a
# hash, never the secret. Constructing one per call re-does TLS setup on a
# path the voice agent has 1-3 seconds to finish. PRIVATE: there is no bare
# client export (round 3) — every call goes through complete/complete_json/
# acomplete/acall_tool, which record what they spend.
_CLIENTS: dict[tuple[str, str, float | None], Any] = {}


def reset_clients() -> None:
    """Drop the cached clients. For tests, and for a key rotation."""
    _CLIENTS.clear()


def _cached(kind: str, timeout: float | None,
            requester: str | None = None, *, system_job: str | None = None,
            store: Any = None) -> tuple[Optional[Any], Any]:
    """``(client, decision)``; client None when the router authorised no
    payer (or the SDK is missing). Built only by
    spawn_options.new_anthropic_client from the Decision itself."""
    from neo.core import spawn_options as so
    d = decision(requester, system_job=system_job, store=store)
    if not d.authorized:
        if d.reason == so.REFUSE_UNKNOWN_PRINCIPAL:
            log.warning("intelligence: call with no requester and no declared "
                        "system_job refused")
        return None, d
    ck = (kind, d.credential_fingerprint(), timeout)
    got = _CLIENTS.get(ck)
    if got is None:
        try:
            got = so.new_anthropic_client(d, timeout, kind=kind)
        except ImportError:  # pragma: no cover - SDK is installed in every venv
            log.warning("anthropic SDK not importable")
            return None, d
        _CLIENTS[ck] = got
    return got, d


def _text(resp: Any) -> str:
    """Concatenate the text blocks of a Messages response.

    Tolerates both the SDK's objects and a plain dict, so a test can hand in
    a fake without importing the SDK.
    """
    out: list[str] = []
    blocks = getattr(resp, "content", None)
    if blocks is None and isinstance(resp, dict):
        blocks = resp.get("content")
    for b in blocks or []:
        kind = getattr(b, "type", None) or (b.get("type") if isinstance(b, dict) else None)
        if kind != "text":
            continue
        txt = getattr(b, "text", None)
        if txt is None and isinstance(b, dict):
            txt = b.get("text")
        if txt:
            out.append(txt)
    return "".join(out)


def _is_external(model: str) -> bool:
    """A model id that belongs to a non-Anthropic provider (E4.1)."""
    try:
        from neo.core import providers  # noqa: WPS433

        return bool(providers.is_external(model))
    except Exception:  # noqa: BLE001
        return False


def _record(purpose: str, model: str, resp: Any, started: float, *,
            engine: str = "api", provider: str = "anthropic",
            usage: Any = None, decision: Any = None,
            unpriced: bool = False) -> None:
    """One ``model_spend`` row for a call that reached the provider (E4.1),
    through spawn_options.record_api_spend — the ledger every Claude call
    shares, under the Decision's attempt id, payer and reason. No usage on
    the response = UNPRICED, never $0. Best effort; never fails the call."""
    if usage is None and resp is not None:
        usage = getattr(resp, "usage", None)
        if usage is None and isinstance(resp, dict):
            usage = resp.get("usage")
    from neo.core import spawn_options
    # One row per PAID RESPONSE: a caller may reuse one Decision for several
    # requests (thread_context's windows), and the ledger is keyed on
    # (attempt_id, model) — so each response gets its own sub-id under the
    # decision's attempt (as agent_loop does per submission).
    aid = getattr(decision, "attempt_id", None)
    spawn_options.record_api_spend(
        purpose=purpose, model=model, provider=provider, engine=engine,
        usage=usage, ms=int((time.monotonic() - started) * 1000),
        decision=decision, unpriced=unpriced or usage is None,
        attempt_id=f"{aid}:{uuid.uuid4().hex[:12]}" if aid else None)


def _maybe_served(e: BaseException) -> bool:
    """Could the provider have served (and billed) a request that raised?
    A 4xx status is a rejection — nothing was generated. Anything else (a
    timeout, a dropped connection, a 5xx mid-stream) may have been: it is
    ledgered UNPRICED so reconciliation can find it, rather than dropped."""
    status = getattr(e, "status_code", None)
    if status is None:
        status = getattr(e, "code", None)  # urllib.error.HTTPError
    return not (isinstance(status, int) and 400 <= status < 500)


def _external(prompt: str, *, purpose: str, model: str, max_tokens: int,
              system: str | None, timeout: float | None,
              schema: dict | None = None, requester: str | None = None,
              system_job: str | None = None, store: Any = None) -> Optional[str]:
    """Run a routed EXTERNAL model through the owned provider layer. Same
    ``None``-on-failure contract as :func:`complete`. A provider-prefixed
    Claude model still gets the ROUTER's Decision for this requester / job
    (providers.credential) — the same payer as the native path."""
    from neo.core import providers  # noqa: WPS433

    started = time.monotonic()
    prov = providers.provider_for(model) or "external"
    cred = None
    if prov != "external":
        cred = providers.credential(prov, requester, store, system_job=system_job)
    from neo.core import spawn_options as _so  # noqa: WPS433
    dec = cred if isinstance(cred, _so.Decision) else None
    try:
        text, usage = providers.complete_text(
            model=model, prompt=prompt, system=system, max_tokens=max_tokens,
            timeout=timeout, schema=schema, user=requester, cred=cred,
        )
    except Exception as e:  # noqa: BLE001 - see complete()
        log.warning("intelligence external failed purpose=%s model=%s: %s", purpose, model, e)
        if _maybe_served(e) and (cred is None or providers.usable(cred)):
            _record(purpose, model, None, started, engine="external",
                    provider=prov, decision=dec, unpriced=True)
        return None
    _record(purpose, model, None, started, engine="external",
            provider=prov, usage=usage, decision=dec)
    return text


def _seat_refused(dec: Any, e: BaseException) -> bool:
    """A SEAT-paid direct call the provider turned away: 429 (rate limited)
    or 401/403 (the seat bearer refused on this transport). Every
    direct call on a seat got 429 for days while its CLI turns kept working,
    and nothing noticed because a 4xx is not ledgered."""
    from neo.core import spawn_options as so
    if getattr(dec, "meter", None) != so.SEAT_METER:
        return False
    return getattr(e, "status_code", None) in (401, 403, 429)


def _request_id(e: BaseException) -> str:
    rid = getattr(e, "request_id", None)
    if not rid:
        resp = getattr(e, "response", None)
        headers = getattr(resp, "headers", None)
        try:
            rid = headers.get("request-id") if headers is not None else None
        except Exception:  # noqa: BLE001
            rid = None
    return str(rid or "-")


def _park_after_refusal(dec: Any, e: BaseException, purpose: str) -> None:
    """Park the seat for the Messages transport (only). The caller then asks
    THE ROUTER again (``_cached``): with the seat parked there, a seat-first
    requester gets the org key the same way a parked seat does (reason
    seat_parked); if it still says seat, or refuses, the caller re-raises."""
    from neo.core import spawn_options as so
    who = getattr(dec, "requester", None)
    so.park_seat_for_messages(who)
    log.warning("intelligence: seat refused on the Messages API for %s "
                "(purpose=%s status=%s request_id=%s); parked for direct calls, "
                "retrying once on the org key", who, purpose,
                getattr(e, "status_code", None), _request_id(e))


def _rerouted(dec: Any) -> bool:
    """True when the router's fresh decision is a usable non-seat payer."""
    from neo.core import spawn_options as so
    return dec is not None and getattr(dec, "meter", None) != so.SEAT_METER


def _create(cli: Any, dec: Any, purpose: str, model: str, kwargs: dict, *,
            timeout: float | None = None, store: Any = None) -> Any:
    """The ONE sync Messages call site. Ledgers the attempt on EVERY exit
    after submission: the response's usage when it came back, an unpriced
    row when the call raised after it may have been served. Re-raises.

    A seat-paid call the provider refused (429/401/403) parks the seat for
    direct calls and is retried ONCE on whatever the router then picks (the
    org key for a seat-first requester); the retry's own failure re-raises.
    A loop, not a recursive call: only complete/complete_json feed this sink."""
    for attempt in (1, 2):
        started = time.monotonic()
        try:
            resp = cli.messages.create(**kwargs)
        except Exception as e:  # noqa: BLE001
            if _maybe_served(e):
                _record(purpose, model, None, started, decision=dec, unpriced=True)
            if attempt > 1 or not _seat_refused(dec, e):
                raise
            _park_after_refusal(dec, e, purpose)
            cli, dec = _cached("sync", timeout, getattr(dec, "requester", None),
                               system_job=getattr(dec, "system_job", None), store=store)
            if cli is None or not _rerouted(dec):
                raise
            continue
        _record(purpose, model, resp, started, decision=dec)
        return resp
    raise AssertionError("unreachable")  # pragma: no cover


def complete(
    prompt: str,
    *,
    purpose: str,
    max_tokens: int,
    tier: str = "fast",
    system: str | None = None,
    timeout: float | None = None,
    model: str | None = None,
    requester: str | None = None,
    system_job: str | None = None,
    store: Any = None,
) -> Optional[str]:
    """One prompt, one response, text out. ``None`` on ANY failure.

    The call is FOR ``requester`` (their seat pays first), or for a named
    ``system_job`` its caller declared. Neither = refused = ``None``.

    ``None`` is the single failure signal: no key, no SDK, a network error, a
    rate limit, a refusal. Callers all have a non-AI fallback, so telling them
    apart would only spread error handling back out across eight files.
    """
    model = model or model_for(purpose, tier)
    if _is_external(model):
        return _external(prompt, purpose=purpose, model=model, max_tokens=max_tokens,
                         system=system, timeout=timeout, requester=requester,
                         system_job=system_job, store=store)
    cli, dec = _cached("sync", timeout, requester, system_job=system_job, store=store)
    if cli is None:
        return None
    kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if system:
        kwargs["system"] = system
    _merge_params(kwargs, model, low_latency=(tier or "fast").lower() == "fast")
    try:
        resp = _create(cli, dec, purpose, model, kwargs, timeout=timeout, store=store)
    except Exception as e:  # noqa: BLE001 - see docstring
        log.warning("intelligence.complete failed purpose=%s: %s", purpose, e)
        return None
    return _text(resp)


def complete_json(
    prompt: str,
    *,
    purpose: str,
    max_tokens: int,
    schema: dict,
    tier: str = "fast",
    system: str | None = None,
    timeout: float | None = None,
    model: str | None = None,
    requester: str | None = None,
    system_job: str | None = None,
    store: Any = None,
) -> Optional[Any]:
    """:func:`complete`, but the reply is CONSTRAINED to ``schema``.

    Returns the parsed JSON value, or ``None`` on any failure — same single
    failure signal as :func:`complete`, so callers keep one fallback path.

    WHY THIS EXISTS (cr-roadmap-36f900ec item 2B). Callers were
    regexing JSON back out of the model's prose. ``neo/web/task_search`` ran
    a bracketed-digit-list regex over the prose and returned ``[]`` when it
    missed — so a perfectly good answer in an unexpected wrapper became "no
    prior work on this", which is the most expensive wrong answer Neo can
    give. ``output_config.format`` makes the shape a server-side guarantee,
    so there is no wrapper to miss and no silent empty result.

    The schema is a JSON Schema object. Use ``additionalProperties: false``
    and list every key in ``required``; the API rejects loose schemas.
    """
    model = model or model_for(purpose, tier)
    if _is_external(model):
        raw = _external(prompt, purpose=purpose, model=model, max_tokens=max_tokens,
                        system=system, timeout=timeout, schema=schema,
                        requester=requester, system_job=system_job, store=store)
        if raw is None:
            return None
        import json as _json
        try:
            return _json.loads(raw)
        except (ValueError, TypeError) as e:
            log.warning("intelligence.complete_json unparseable purpose=%s: %s", purpose, e)
            return None
    cli, dec = _cached("sync", timeout, requester, system_job=system_job, store=store)
    if cli is None:
        return None
    kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
        "output_config": {"format": {"type": "json_schema", "schema": schema}},
    }
    if system:
        kwargs["system"] = system
    _merge_params(kwargs, model, low_latency=(tier or "fast").lower() == "fast")
    try:
        # _create ledgers the paid response BEFORE the stop_reason check
        # below can return early (round 3: a refused/truncated reply was
        # still paid for and used to skip the ledger).
        resp = _create(cli, dec, purpose, model, kwargs, timeout=timeout, store=store)
    except Exception as e:  # noqa: BLE001 - see docstring
        # Worth its own line in the log: a model pinned through one of the
        # *_MODEL variables that cannot do structured outputs degrades every
        # caller to its non-AI fallback, and that should be visible rather
        # than look like a quiet network blip.
        log.warning("intelligence.complete_json failed purpose=%s: %s", purpose, e)
        return None
    if getattr(resp, "stop_reason", None) in ("refusal", "max_tokens"):
        # Truncated or declined output is not schema-valid JSON however it
        # parses; treat it as a failure instead of handing back half an object.
        log.warning("intelligence.complete_json purpose=%s stop_reason=%s",
                    purpose, resp.stop_reason)
        return None
    import json as _json
    try:
        return _json.loads(_text(resp))
    except (ValueError, TypeError) as e:
        log.warning("intelligence.complete_json unparseable purpose=%s: %s", purpose, e)
        return None


async def acomplete(
    prompt: str,
    *,
    purpose: str,
    max_tokens: int,
    tier: str = "fast",
    system: str | None = None,
    timeout: float | None = None,
    model: str | None = None,
    requester: str | None = None,
    system_job: str | None = None,
    store: Any = None,
) -> Optional[str]:
    """The event-loop form of :func:`complete`. Same ``None``-on-failure rule."""
    model = model or model_for(purpose, tier)
    if _is_external(model):
        import asyncio as _asyncio

        return await _asyncio.to_thread(
            _external, prompt, purpose=purpose, model=model, max_tokens=max_tokens,
            system=system, timeout=timeout, requester=requester,
            system_job=system_job, store=store,
        )
    cli, dec = _cached("async", timeout, requester, system_job=system_job, store=store)
    if cli is None:
        return None
    kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    if system:
        kwargs["system"] = system
    _merge_params(kwargs, model, low_latency=(tier or "fast").lower() == "fast")
    try:
        resp = await _acreate(cli, kwargs, dec=dec, purpose=purpose, model=model,
                                    timeout=timeout, store=store)
    except Exception as e:  # noqa: BLE001 - see docstring
        log.warning("intelligence.acomplete failed purpose=%s: %s", purpose, e)
        return None
    return _text(resp)


async def _acreate(cli: Any, kwargs: dict, *, dec: Any, purpose: str,
                   model: str, timeout: float | None = None,
                   store: Any = None) -> Any:
    """The ONE async Messages call site (acomplete and acall_tool share it).
    Ledgers on every exit after submission, like _create; a cancelled call
    (the voice layer's asyncio timeout) is ledgered unpriced too. A refused
    seat falls back to the router's next payer once, as in _create."""
    for attempt in (1, 2):
        started = time.monotonic()
        try:
            resp = await cli.messages.create(**kwargs)
        except BaseException as e:  # noqa: BLE001 — CancelledError included
            if _maybe_served(e):
                _record(purpose, model, None, started, decision=dec, unpriced=True)
            if attempt > 1 or not isinstance(e, Exception) or not _seat_refused(dec, e):
                raise
            _park_after_refusal(dec, e, purpose)
            cli, dec = _cached("async", timeout, getattr(dec, "requester", None),
                               system_job=getattr(dec, "system_job", None), store=store)
            if cli is None or not _rerouted(dec):
                raise
            continue
        _record(purpose, model, resp, started, decision=dec)
        return resp
    raise AssertionError("unreachable")  # pragma: no cover


async def acall_tool(
    user: str,
    *,
    purpose: str,
    system: str,
    tools: list[dict],
    tool_choice: dict,
    max_tokens: int,
    timeout: float | None = None,
    model: str | None = None,
    requester: str | None = None,
    system_job: str | None = None,
    store: Any = None,
) -> Optional[tuple[str, dict]]:
    """One stateless tool-use request -> ``(tool_name, input)`` of the first
    tool_use block, or ``None`` on any failure (same rule as :func:`complete`).
    Anthropic models only: an external route returns ``None``, so a caller
    that must not guess stops instead. Spend is recorded under ``purpose``."""
    model = model or model_for(purpose)
    if _is_external(model):
        return None
    cli, dec = _cached("async", timeout, requester, system_job=system_job, store=store)
    if cli is None:
        return None
    # Claude 5.5 models 400 on a forced tool_choice: downgrade it to auto
    # plus a system instruction (tool_choice_for). A text-only reply then
    # falls through to the None below, which every caller already treats
    # as "no answer" (pane_pilot retries / falls back / stops).
    choice, suffix = tool_choice_for(model, tool_choice, tools)
    kwargs: dict[str, Any] = {
        "model": model, "max_tokens": max_tokens,
        "system": (system + "\n\n" + suffix) if suffix else system,
        "tools": tools, "tool_choice": choice,
        "messages": [{"role": "user", "content": user}]}
    # Tool calls here are single-shot and latency-bound; forced tool use
    # with thinking on is refused, so thinking goes off where it can.
    _merge_params(kwargs, model, low_latency=True)
    try:
        resp = await _acreate(cli, kwargs, dec=dec, purpose=purpose, model=model,
                                    timeout=timeout, store=store)
    except Exception as e:  # noqa: BLE001 - see docstring
        log.warning("intelligence.acall_tool failed purpose=%s: %s", purpose, type(e).__name__)
        return None
    for b in getattr(resp, "content", None) or []:
        if getattr(b, "type", None) == "tool_use":
            return str(b.name), dict(b.input or {})
    return None
