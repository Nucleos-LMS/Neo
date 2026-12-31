"""Multi-provider inference — model-agnostic execution (owner decision).

Neo's tool layer is TEXT-MARKER based (claude_tools: the model emits
``[DRAFT_CARD: …]`` / ``[TOOL_CALL: …]`` / ``[SUMMARY: …]`` markers that the
delivery pipeline parses), NOT native provider function-calling. That makes
the whole stack provider-portable: any capable chat model can drive the same
tools by emitting the same markers. This module is the non-Claude execution
path — Claude models still run through claude_agent_sdk (the runner); a task
pinned to GPT/Gemini/Groq routes here instead.

Transport: OpenAI, Groq, and Gemini all expose an OpenAI-compatible
chat-completions endpoint, so ONE client shape covers all three — only the
base URL + key differ. Streaming deltas flow through the SAME
stream_drain.TurnAccumulator the Claude paths use, so beats / card parsing /
delivery are identical downstream.

Keys are BYOK and never pasted in chat. They are resolved env-first, then
from disk through the SAME path rule the connections flow writes through
(connections.token_path, which covers static registry rows and runtime app
records alike), then from the card-written <slug>_api_key.json. See _api_key
for the full order and why provider_keys.json survives at the bottom of it.

Honest scope: this path runs the model with the owned text-marker tools
described in the system prompt. The claude.ai MCP CONNECTORS (Gmail/Superhuman
etc. that only exist inside Claude's runtime) are NOT available here yet — a
task needing those should stay on a Claude model. The picker + this note make
that a visible choice, not a silent gap.
"""
from __future__ import annotations

import contextlib
import contextvars
import io
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from neo.core.spawn_options import ORG_CARD_FILE as _ORG_CARD_FILE

log = logging.getLogger("providers")

# model id prefix / exact -> (provider, base_url, key_name)
# Anthropic models are handled by the runner, never here.
# "slug" is the CONNECTION slug handed to connections.token_path() — the one
#   path rule the connections flow writes through.
# "card_keyfile" is the file a SECRET_CARD-pasted key lands in, read in place
#   (see _api_key); it is NOT a path, just a name in the creds dir.
PROVIDERS: dict[str, dict[str, str]] = {
    "openai": {
        "base": "https://api.openai.com/v1",
        "key": "OPENAI_API_KEY",
        "keyfile": "openai",
        "slug": "openai",
        "card_keyfile": "openai_api_key.json",
        # Wire-format quirks (max_completion_tokens, …) live in ADAPTERS
        # below, not here: this row is transport + credentials only.
    },
    "groq": {
        "base": "https://api.groq.com/openai/v1",
        "key": "GROQ_API_KEY",
        "keyfile": "groq",
        "slug": "groq",
        "card_keyfile": "groq_api_key.json",
    },
    "gemini": {
        "base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "key": "GEMINI_API_KEY",
        "keyfile": "gemini",
        "slug": "gemini",
        "card_keyfile": "gemini_api_key.json",
    },
    # OpenRouter is an OpenAI-compatible aggregator: one key, many vendors'
    # models. Its model ids are themselves "vendor/model" (e.g.
    # "meta-llama/llama-3.3-70b-instruct"), so Neo pins them with an
    # "openrouter/" prefix — provider_for routes on the prefix and
    # _strip_model_prefix removes it before the API sees the id.
    "openrouter": {
        "base": "https://openrouter.ai/api/v1",
        "key": "OPENROUTER_API_KEY",
        "keyfile": "openrouter",
        "slug": "openrouter",
        "card_keyfile": "openrouter_api_key.json",
    },
    # CLAUDE AS A PEER MODEL IN NEO'S OWN LOOP (Goal 2 step 5).
    # Every plain ``claude-*`` id still runs through claude_agent_sdk — this
    # row is reached ONLY by the distinct ``neo/claude-*`` ids, so pinning one
    # puts Claude behind Neo's choke points (tool loop, guards, read-first,
    # card parsing) exactly like GPT or Gemini, with no Claude Code harness.
    #
    # Transport: Anthropic's OpenAI-compatible endpoint, chosen from its docs
    # (platform.claude.com/docs/en/api/openai-sdk, read 2026-11-08): request
    # ``tools``, assistant ``tool_calls``, the ``tool`` role, ``stream``,
    # ``max_completion_tokens`` and the ``authorization`` header are all
    # "Fully supported", and a live probe streamed tool_call fragments in the
    # same index/arguments shape agent_loop._merge_tool_delta already folds.
    # So no adapter: one more row, same client. Known costs of that choice,
    # also from the doc: ``strict`` is ignored, prompt caching is NOT
    # available (the native Messages dialect — parity row 8, P4 — is the
    # production path), and Claude 5.5 models reject forced tool_choice
    # (the loop never sends one). The doc itself calls the layer a way "to
    # test and compare model capabilities", which is precisely this slice:
    # build and measure, hidden behind ECHO_NEO_CLAUDE until certified.
    "anthropic": {
        "base": "https://api.anthropic.com/v1",
        # NO env var name here on purpose: the Anthropic credential has ONE
        # router, spawn_options.auth_env (asked through credential() /
        # anthropic_decision with the requester and the messages_api
        # transport). There is NO raw-key export for it: _api_key returns ""
        # for anthropic, and every Anthropic request is built from the
        # Decision (auth_headers) — the seat's bearer or the org key.
        "key": "",
        "key_resolver": "intelligence",
        "keyfile": "anthropic",
        "slug": "anthropic",
        "card_keyfile": _ORG_CARD_FILE,  # the router's own card; never read here
        # Wire-format quirks (max_completion_tokens) live in ADAPTERS.
        # The LOOP (agent_loop._post_chat/_stream_chat) speaks this dialect
        # natively — /v1/messages with prompt caching — instead of the compat
        # endpoint, which caches nothing (NEO-SPEED-BASELINE.md).
        # ECHO_NEO_ANTHROPIC_NATIVE=0 sends the loop back to compat;
        # run_external (one-shot, no tool loop) stays on compat either way.
        "dialect": "anthropic_messages",
    },
}

# The prefix that marks a Claude model as a NEO-LOOP model rather than an SDK
# one. Without it ``claude-opus-5-5`` would be ambiguous between two harnesses;
# with it the SDK path never sees a changed id and this module never sees a
# plain one.
NEO_CLAUDE_PREFIX = "neo/"


# FORMAT ADAPTERS — per provider / model-family WIRE MECHANICS, nothing else.
#
# Models are hot-swappable (owner decision): behaviour is ONE rulebook
# (shared_prompts.RULEBOOK) plus code at Neo's choke points, and a model earns
# its place by passing certification (neo/web/tests/model_certify.py), not by a
# tuned prompt. So this table may only say HOW to talk to a model, never WHAT
# to tell it: every key is in ADAPTER_KEYS and every value is one of that
# key's closed set of tokens. test_model_adapters.py fails the build if an
# entry grows a key outside the set or a free-text value — that is the line
# between an adapter and a per-model prompt.
#
# Keys (all optional; ADAPTER_DEFAULTS fills the rest):
#   max_tokens_param  the output-cap parameter name. GPT-5-era OpenAI models
#                     REJECT max_tokens (400 unsupported_parameter) and want
#                     max_completion_tokens; the other compatible APIs differ.
#   system_placement  "system": a system-role message (the norm).
#                     "user_prefix": for a model whose endpoint rejects the
#                     system role — the system text is prepended to the first
#                     user message ON THE WIRE only (transcripts, folding and
#                     checkpoints never see the difference).
#   verbosity         None, or a wire value for an API's own output-length
#                     control ("low" | "medium" | "high"), sent as-is. A
#                     knob the API exposes — not prose.
#
# Lookup is provider row, then the LONGEST matching "<provider>:<model id
# prefix>" family row on top (model id with the routing prefix stripped).
ADAPTER_KEYS: dict[str, frozenset] = {
    "max_tokens_param": frozenset({"max_tokens", "max_completion_tokens"}),
    "system_placement": frozenset({"system", "user_prefix"}),
    "verbosity": frozenset({None, "low", "medium", "high"}),
}

ADAPTER_DEFAULTS: dict[str, Any] = {
    "max_tokens_param": "max_tokens",
    "system_placement": "system",
    "verbosity": None,
}

ADAPTERS: dict[str, dict[str, Any]] = {
    "openai": {"max_tokens_param": "max_completion_tokens"},
    "groq": {},
    "gemini": {},
    "openrouter": {},
    # Anthropic's OpenAI-compatible endpoint takes max_completion_tokens.
    "anthropic": {"max_tokens_param": "max_completion_tokens"},
}


def adapter_for(model: str) -> dict[str, Any]:
    """The resolved wire mechanics for ``model``: defaults ← provider row ←
    the longest matching ``provider:family`` row. Unknown models get the
    defaults (the OpenAI-compatible norm)."""
    out = dict(ADAPTER_DEFAULTS)
    provider = provider_for(model)
    if provider is None:
        return out
    out.update(ADAPTERS.get(provider) or {})
    bare = _strip_model_prefix(model or "").lower()
    families = sorted(
        (k.split(":", 1)[1] for k in ADAPTERS
         if k.startswith(provider + ":") and bare.startswith(k.split(":", 1)[1].lower())),
        key=len)
    for fam in families:
        out.update(ADAPTERS[f"{provider}:{fam}"])
    return out


def shape_payload(model: str, payload: dict) -> dict:
    """A chat-completions ``payload`` written in the neutral shape (a
    ``max_tokens`` key, a leading system message) rewritten for ``model``'s
    wire. Returns a NEW dict; never mutates the caller's payload or its
    message list, so a loop that keeps ``payload["messages"]`` as its live
    transcript is untouched."""
    a = adapter_for(model)
    out = dict(payload)
    if "max_tokens" in out and a["max_tokens_param"] != "max_tokens":
        out[a["max_tokens_param"]] = out.pop("max_tokens")
    if a["verbosity"] is not None:
        out["verbosity"] = a["verbosity"]
    msgs = out.get("messages")
    if a["system_placement"] == "user_prefix" and msgs:
        system = "\n\n".join(str(m.get("content") or "") for m in msgs
                              if m.get("role") == "system")
        rest = [dict(m) for m in msgs if m.get("role") != "system"]
        if system:
            for m in rest:
                if m.get("role") == "user":
                    m["content"] = system + "\n\n" + str(m.get("content") or "")
                    break
            else:
                rest.insert(0, {"role": "user", "content": system})
        out["messages"] = rest
    return out


# WHICH MODELS A CONNECTED PROVIDER OFFERS IN THE PICKER.
#
# Every id here was read from that provider's own /v1/models listing, not
# written from memory (OpenAI: 135 ids; refreshed 2026-12-13 from
# the live listings — OpenAI 94 ids, Gemini 70 — with the flagship / fast
# roles taken from the vendors' pricing pages). A model id nobody
# verified is a 404 on the first turn, and the person who picked it has no
# way to tell that from Neo being broken.
#
# A provider with an EMPTY tuple offers nothing. That is the honest state for
# one nobody has connected yet: its catalogue gets filled when there is a key
# to read it with. Adding a provider is a row here plus its PROVIDERS entry —
# no route and no front-end knows any model name.
MODEL_CATALOG: dict[str, tuple[dict[str, str], ...]] = {
    "openai": (
        # A thread pinned to gpt-5.4 / gpt-5.4-mini still runs (provider_for
        # routes on the prefix); they are just no longer offered.
        {"id": "gpt-6.3-astra", "label": "GPT-6.3 Astra", "sub": "OpenAI — flagship"},
        {"id": "gpt-6-luna", "label": "GPT-6 Luna", "sub": "OpenAI — fast and cheap"},
    ),
    "groq": (),
    # Scorecard 6/7 but the historical replays graded it 3/6: it restates thread history as a fact it just
    # checked (h1). Experimental until it passes the full certification —
    # scorecard AND replays — not hand-tuned back in.
    # The newest ids, NOT re-certified either — still experimental.
    "gemini": (
        {"id": "gemini-4-carbon", "label": "Gemini 4 Carbon",
         "sub": "Google — experimental, not yet replay-certified"},
        {"id": "gemini-3.8-flash", "label": "Gemini 3.8 Flash",
         "sub": "Google — experimental, not yet replay-certified"},
    ),
    # Same scorecard, 5/7 on the shared free pool — offered for hands-on
    # testing, labelled experimental until it certifies. The only id anyone
    # verified live; a funded account unlocks the paid lead (qwen3-coder).
    "openrouter": (
        {"id": "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free",
         "label": "Nemotron 3 Ultra (free)",
         "sub": "OpenRouter — experimental, free tier"},
    ),
    # EMPTY ON PURPOSE (owner decision): there is no
    # harness to pick, so there are no dual "(Neo loop)" Claude rows. The
    # standard Claude rows (the web app's SELECTABLE_MODELS) ARE Neo-loop models now
    # — engine.decide routes every Claude id there. A previously pinned
    # ``neo/claude-*`` id still routes (provider_for below); it just cannot
    # be offered or newly pinned.
    "anthropic": (),
}

# Providers whose rows stay out of every picker until their flag says so.
# (Empty since the Claude Code kill removed the last gate; the mechanism
# stays for the next experimental provider.)
_GATED_PROVIDERS: dict[str, Callable[[], bool]] = {}


def selectable_models(user: str | None = None) -> list[dict]:
    """The external models to OFFER this person, newest provider-first.

    A provider's rows appear only when a key for it actually resolves — env,
    this user's own connection, or the org keyfile, in the precedence
    ``_api_key`` defines. Offering a model with no key behind it produces a
    picker entry whose every turn fails, so an unconnected provider is absent
    rather than present-and-broken.
    """
    out: list[dict] = []
    for provider, rows in MODEL_CATALOG.items():
        if not rows:
            continue
        gate = _GATED_PROVIDERS.get(provider)
        if gate is not None and not gate():
            continue
        try:
            connected = has_key(provider, user)
        except Exception:  # noqa: BLE001 — a broken keyfile hides a row, never 500s the picker
            connected = False
        if connected:
            # provider tags each row so the picker can badge non-Anthropic
            # models as experimental without re-deriving it from the id.
            out.extend({**r, "provider": provider} for r in rows)
    return out


# Which provider a model id belongs to. Anything not matched here is a Claude
# model and must NOT reach this module (the runner owns it) — except the
# explicit ``neo/claude-*`` ids, which are Claude run in Neo's loop.
def provider_for(model: str) -> Optional[str]:
    m = (model or "").lower()
    # openrouter FIRST: its ids embed other vendors' names after the prefix
    # ("openrouter/meta-llama/llama-3.3-70b" would otherwise match groq's
    # "llama" rule below).
    if m.startswith("openrouter/"):
        return "openrouter"
    # neo/claude-* ALSO first: a Claude model run in Neo's loop. Plain
    # claude-* falls through every rule below to None — the SDK path, as ever.
    if m.startswith(NEO_CLAUDE_PREFIX + "claude-"):
        return "anthropic"
    if m.startswith("gpt-") or m.startswith("o1") or m.startswith("o3") or m.startswith("openai/"):
        return "openai"
    if m.startswith("gemini"):
        return "gemini"
    if m.startswith("groq/") or "llama" in m or "mixtral" in m or m.startswith("moonshot") or m.startswith("kimi"):
        return "groq"
    return None


def is_external(model: str) -> bool:
    return provider_for(model) is not None


def _creds_dir() -> Path:
    return __import__("neo.core.paths", fromlist=["creds_dir"]).creds_dir()


def _read_json(path: Path) -> dict:
    """A credentials file as a dict — {} for missing/unreadable/non-dict."""
    try:
        data = json.loads(path.read_text())
    except Exception:  # noqa: BLE001 — absent or corrupt reads as absent
        return {}
    return data if isinstance(data, dict) else {}


def _key_in(blob: dict) -> str:
    """The key out of a credentials blob.

    ``api_key`` then ``access_token`` — the same two fields, in the same
    order, that ``app_client`` uses to read an api_key app's credential. One
    convention, so a key that VALIDATES in the connections UI is the same
    bytes this module later SENDS.
    """
    return str(blob.get("api_key") or blob.get("access_token") or "").strip()


def _registry_key_path(provider: str, user: str | None) -> Optional[Path]:
    """Where the CONNECTIONS FLOW would put this provider's key, via the one
    path rule every writer already goes through.

    ``connections.token_path`` resolves (user, slug) against the full
    registry — static rows AND runtime app records — and applies the
    per-user namespacing rules (primary → the legacy flat file, everyone
    else → their own dir). Going through it rather than rebuilding the path
    here is what makes a key saved in the UI readable by this module the
    moment a record for the slug exists, with no second code change.

    Returns None when no registry row OWNS this slug yet, which is the case
    for all three providers today. That guard is not an optimisation: with no
    row, token_path has no filename to resolve and would both invent a
    `<slug>.json` that no writer ever creates AND log a principal_failopen
    for the absent user on every lookup — poisoning the telemetry that
    exists to find genuine missing-principal bugs. No row, no claim.

    Also returns None when connections can't be imported (a bare test env, a
    packaging change) so key lookup degrades instead of raising.
    """
    slug = PROVIDERS[provider]["slug"]
    try:
        from neo.core import connections  # noqa: WPS433 — lazy: avoids a cycle
        from neo.core import integrations_registry as registry  # noqa: WPS433

        row = registry.get_integration(slug)
        if row is None or row.token_file is None:
            return None
        return connections.token_path(user, slug)
    except Exception:  # noqa: BLE001
        return None


def _personal_state(user: str | None) -> Optional[bool]:
    """True for a free personal account, False otherwise, None when the
    marker cannot be read (callers must then refuse, never fall to org)."""
    u = (user or "").strip().lower()
    if not u:
        return False
    try:
        from neo.core import personal_accounts  # noqa: WPS433 — lazy
        return personal_accounts.is_personal(u)
    except Exception:  # noqa: BLE001
        return None


def _env_key(spec: dict) -> str:
    """Step 1 of _api_key: the operator/unit-file key for this provider.
    (The anthropic row never gets here — see _api_key.)"""
    name = spec.get("key") or ""
    return os.environ.get(name, "").strip() if name else ""


def _api_key(provider: str, user: str | None = None) -> str:
    """This provider's API key, or "" when no writer has left one.

    Resolution order, first non-empty wins:

    1. The process environment — an operator override, and how a unit file
       pins a key. Always outranks disk.
    2. The registry path rule (``connections.token_path``) — where the
       connections UI writes a key today via
       ``integrations_registry.rotate_api_key``, which stores it under the
       ``api_key`` field.
    3. The card-written file for this slug, READ IN PLACE. A key pasted
       through a SECRET_CARD lands in ``<slug>_api_key.json`` in the creds
       dir, which predates any registry row for these providers — the super admin's
       verified OpenAI key is exactly this case. Read, never migrated.
    4. ``provider_keys.json`` — the shape this module originally documented.
       NOTHING IN THE CODEBASE HAS EVER WRITTEN IT (verified), so
       it is kept only so an operator who hand-rolled one keeps working.

    ``user`` picks whose key: None = primary/legacy, matching every existing
    caller byte-for-byte.
    """
    spec = PROVIDERS[provider]
    if spec.get("key_resolver") == "intelligence":
        # ANTHROPIC: never a raw key (round 3). The router's Decision is the
        # credential — see credential() / auth_headers().
        return ""
    # A FREE PERSONAL ACCOUNT uses ITS OWN key and nothing else:
    # not the operator env key, not the org's card file, not provider_keys.
    # Any doubt about the marker answers "" (no key), never the org's.
    personal = _personal_state(user)
    if personal is None:
        return ""
    if personal:
        from neo.core import personal_accounts  # noqa: WPS433 — lazy
        return personal_accounts.byok_key(user, provider)

    env = _env_key(spec)
    if env:
        return env

    reg_path = _registry_key_path(provider, user)
    if reg_path is not None:
        key = _key_in(_read_json(reg_path))
        if key:
            return key

    # The orphan the SECRET_CARD flow wrote. Same creds dir, same `api_key`
    # field; only the filename differs from what a registry row would mint.
    card = _key_in(_read_json(_creds_dir() / spec["card_keyfile"]))
    if card:
        return card

    return str(
        _read_json(_creds_dir() / "provider_keys.json").get(spec["keyfile"])
        or ""
    ).strip()


def anthropic_decision(user: str | None, store: Any = None, *,
                       system_job: str | None = None):
    """The router's Decision for a direct Anthropic request for ``user``
    (spawn_options.auth_env, transport=messages_api). Not chosen here."""
    from neo.core import intelligence  # noqa: WPS433 — lazy: avoids a cycle
    return intelligence.decision(user, system_job=system_job, store=store)


def credential(provider: str, user: str | None = None, store: Any = None, *,
               system_job: str | None = None) -> Any:
    """What a request to ``provider`` authenticates with: the router's
    Decision for an Anthropic spec (seat or org, decided by auth_env), the resolved
    key string for every other provider. Check it with :func:`usable`, turn
    it into headers with :func:`auth_headers`."""
    if PROVIDERS[provider].get("key_resolver") == "intelligence":
        return anthropic_decision(user, store, system_job=system_job)
    key = _api_key(provider, user)
    from neo.core import ai_consent  # noqa: WPS433 — lazy: avoids a cycle
    if key and not ai_consent.allows_requester(user, provider, db=store):
        return NoPermission()
    return key


class NoPermission(str):
    """An empty key: one is connected, but this person has not agreed to the
    company (neo/core/ai_consent.py), so it is not handed out."""


def usable(cred: Any) -> bool:
    """Does ``cred`` (from :func:`credential`) authorise a request?"""
    from neo.core import spawn_options as _so  # noqa: WPS433
    if isinstance(cred, _so.Decision):
        return cred.authorized
    return bool(cred)


def auth_headers(spec: dict, cred: Any, *, native: bool = False) -> dict:
    """Auth headers for one request. An Anthropic spec REQUIRES a router
    Decision (its seat bearer + OAuth beta, or the org key) — a bare string
    is refused, so nothing can hand the Anthropic endpoints a key it picked.
    Other providers take their key as a bearer."""
    from neo.core import spawn_options as _so  # noqa: WPS433
    if isinstance(cred, _so.Decision):
        return cred.messages_headers()
    if (spec or {}).get("slug") == "anthropic" or (spec or {}).get("key_resolver") == "intelligence":
        raise TypeError("an Anthropic request takes a spawn_options Decision, not a key")
    return {"x-api-key": cred} if native else {"Authorization": f"Bearer {cred}"}


def refusal_text(provider: str, cred: Any, model: str) -> str:
    """The user-facing line for a credential that authorises nothing."""
    reason = getattr(cred, "reason", None)
    if isinstance(cred, NoPermission) or reason == "ai_permission":
        from neo.core import ai_consent  # noqa: WPS433
        return ai_consent.message(provider)
    if reason:
        return (f"{provider}: no authorized Claude credential for this turn "
                f"({reason}).")
    return (f"{provider} isn't connected — add its API key in Connections "
            f"before running a task on {model}.")


def has_key(provider: str, user: str | None = None) -> bool:
    """Is a key connected? Whether the person agreed to its use is asked when
    it is used (:func:`credential`), so the picker does not hide a model."""
    try:
        if PROVIDERS[provider].get("key_resolver") != "intelligence":
            return bool(_api_key(provider, user))
        return usable(credential(provider, user))
    except Exception:  # noqa: BLE001
        return False


def _strip_model_prefix(model: str) -> str:
    for pre in ("openai/", "groq/", "openrouter/", NEO_CLAUDE_PREFIX):
        if model.startswith(pre):
            return model[len(pre):]
    return model


# ---------------------------------------------------------------------------
# Spend: every provider's calls on the ONE ledger (model_spend + task total).
# ---------------------------------------------------------------------------
# Previously, only Anthropic calls were ledgered from Neo's own loop and
# the one-shot path, while runner.py marked every external result
# ``spend_ledgered`` so settle wrote nothing either: a thread on
# gemini-4-carbon or gpt-6.3-astra showed $0.00 and 0 turns forever.

# HOW a streamed request asks for its usage, per provider (transport, not
# format: kept out of ADAPTERS, whose keys are a guarded closed set).
# "stream_options": send ``stream_options: {"include_usage": true}`` —
# OpenAI sends NO usage on a stream unless asked, so without it every
# streamed step was UNPRICED; Gemini's compat endpoint, Groq, OpenRouter and
# Anthropic's compat endpoint accept it. None: never send it. A provider
# missing here gets the default; one that 400s on the field anyway is
# remembered below and retried without it.
STREAM_USAGE: dict[str, Optional[str]] = {
    "openai": "stream_options",
    "gemini": "stream_options",
    "groq": "stream_options",
    "openrouter": "stream_options",
    "anthropic": "stream_options",
}
STREAM_USAGE_DEFAULT: Optional[str] = "stream_options"

# Providers that 400'd on ``stream_options`` this process — asked once, then
# streamed without it (usage may then be missing: those calls go UNPRICED).
_STREAM_USAGE_REJECTED: set[str] = set()
_STREAM_USAGE_LOCK = threading.Lock()


def _provider_of_spec(spec: dict) -> str:
    return str((spec or {}).get("slug") or "")


def stream_body(spec: dict, body: dict) -> dict:
    """``body`` (already a copy, ``stream`` set by the caller) with the usage
    request added when this provider's adapter asks for it and the provider
    has not rejected it this process. Never overrides a caller's own
    ``stream_options``."""
    slug = _provider_of_spec(spec)
    mode = STREAM_USAGE.get(slug, STREAM_USAGE_DEFAULT)
    if mode == "stream_options" and slug not in _STREAM_USAGE_REJECTED:
        body.setdefault("stream_options", {"include_usage": True})
    return body


def stream_usage_rejected(spec: dict, body: dict, code: Any, detail: str) -> bool:
    """True when a streamed request carrying ``stream_options`` was REJECTED
    for it (HTTP 400/422 whose error names the field) — remembered, so the
    caller retries once without it and later requests never send it."""
    try:
        if "stream_options" not in body or int(code or 0) not in (400, 422):
            return False
    except (TypeError, ValueError):
        return False
    text = (detail or "").lower()
    if "stream_options" not in text and "include_usage" not in text:
        return False
    slug = _provider_of_spec(spec)
    with _STREAM_USAGE_LOCK:
        _STREAM_USAGE_REJECTED.add(slug)
    log.warning("provider %s rejected stream_options; streaming without usage "
                "from now on (those calls ledger UNPRICED)", slug)
    return True


def payer_for(provider: str, user: str | None) -> Optional[str]:
    """Who pays for a NON-Anthropic call: ``byok:<email>`` when the key came
    from that member's own connection (not the primary's org slot, not an
    operator env key), else ``org``. Anthropic's payer is the router
    Decision's — None here. Never raises (``org`` on any doubt)."""
    if provider not in PROVIDERS or PROVIDERS[provider].get("key_resolver"):
        return None
    try:
        spec = PROVIDERS[provider]
        u = (user or "").strip().lower()
        if u and _personal_state(u) is not False:
            # A personal account's call can only have used its own key.
            return f"byok:{u}"
        if _env_key(spec):
            return "org"
        if not u:
            return "org"
        from neo.core import connections  # noqa: WPS433 — lazy: avoids a cycle
        if connections.is_primary(u):
            return "org"
        path = _registry_key_path(provider, u)
        if path is not None and _key_in(_read_json(path)):
            return f"byok:{u}"
    except Exception:  # noqa: BLE001
        pass
    return "org"


class TurnSpend:
    """What ONE user turn spent across all its model calls. ``counted`` flips
    on the first priced call that moved the task total, so the task's
    ``cost_turns`` counts the turn once, not once per tool step."""

    __slots__ = ("usd", "priced_calls", "unpriced_calls", "counted", "payer")

    def __init__(self, payer: Optional[str] = None) -> None:
        self.usd = 0.0
        self.priced_calls = 0
        self.unpriced_calls = 0
        self.counted = False
        self.payer = payer


_TURN_SPEND: contextvars.ContextVar[Optional[TurnSpend]] = contextvars.ContextVar(
    "neo_turn_spend", default=None)


@contextlib.contextmanager
def turn_spend(payer: Optional[str] = None):
    """Scope one user turn: every ledger_call inside adds to the yielded
    TurnSpend and the task's turn counter moves once. Nested scopes reuse
    the outer one (a one-shot fallback inside a loop turn is the same
    turn)."""
    cur = _TURN_SPEND.get()
    if cur is not None:
        yield cur
        return
    ts = TurnSpend(payer)
    tok = _TURN_SPEND.set(ts)
    try:
        yield ts
    finally:
        _TURN_SPEND.reset(tok)


def current_turn_spend() -> Optional[TurnSpend]:
    return _TURN_SPEND.get()


def ledger_call(spec: dict, cred: Any, *, model: str, usage: Any,
                ms: Optional[int] = None, task_number: Optional[int] = None,
                purpose: str, engine: str, store: Any = None,
                attempt_id: Optional[str] = None,
                payer: Optional[str] = None) -> Optional[float]:
    """ONE ``model_spend`` row for one model call on ANY provider, its priced
    USD joined to the task total in the same transaction. Returns the USD
    (None = unpriced). ``usage`` None, or a block with no token counts, is
    UNPRICED — never $0. Anthropic rows carry the router Decision (payer,
    reason, attempt id); other providers carry ``payer`` (else the turn's,
    else ``org``). Inside a :func:`turn_spend` scope only the turn's first
    priced call increments ``cost_turns``. Never raises."""
    try:
        from neo.domain import model_routing  # noqa: WPS433 — lazy: no DB at import
        provider = _provider_of_spec(spec) or "unknown"
        ts = _TURN_SPEND.get()
        usd = model_routing.price_usage(model, usage)
        unpriced = usd is None
        turns = 1
        if ts is not None and ts.counted:
            turns = 0
        if provider == "anthropic" or (spec or {}).get("key_resolver") == "intelligence":
            from neo.core import spawn_options  # noqa: WPS433
            dec = cred if isinstance(cred, spawn_options.Decision) else None
            spawn_options.record_api_spend(
                purpose=purpose, model=model, engine=engine, usage=usage,
                usd=usd, ms=ms, task_number=task_number, store=store,
                decision=dec, attempt_id=attempt_id, unpriced=unpriced,
                add_to_task=True, task_turns=turns)
        else:
            model_routing.record_spend(
                purpose=purpose, model=model, provider=provider, engine=engine,
                usage=usage, usd=usd, ms=ms, task_number=task_number,
                store=store, attempt_id=attempt_id or f"{provider}:{uuid.uuid4().hex}",
                payer=payer or (ts.payer if ts is not None else None) or "org",
                unpriced=unpriced, add_to_task=True, task_turns=turns)
        if ts is not None:
            if usd is None:
                ts.unpriced_calls += 1
            else:
                ts.priced_calls += 1
                ts.usd += float(usd)
                if usd > 0 and task_number is not None:
                    ts.counted = True
        return usd
    except Exception:  # noqa: BLE001
        log.warning("model call not ledgered (%s)", purpose, exc_info=True)
        return None


def complete_text(
    *,
    model: str,
    prompt: str,
    system: str | None = None,
    max_tokens: int = 1024,
    timeout: float | None = None,
    schema: dict | None = None,
    user: str | None = None,
    cred: Any = None,
) -> tuple[str, dict]:
    """ONE prompt, one reply, no stream — the shape ``intelligence.complete``
    needs when a purpose is routed to an external model (E4.1).

    Returns ``(text, usage)`` where ``usage`` is the provider's usage block
    (``prompt_tokens`` / ``completion_tokens``) so the spend ledger can
    count tokens; RAISES on any failure, and the engine turns that into its
    single ``None`` signal. ``schema`` asks for a JSON-schema-constrained
    reply (OpenAI's ``response_format``); providers that ignore it still
    get the schema named in the system text, so the parse has a chance.
    """
    provider = provider_for(model)
    if provider is None:
        raise ValueError(f"no provider for model {model!r}")
    key = cred if cred is not None else credential(provider, user)
    if not usable(key):
        raise RuntimeError(refusal_text(provider, key, model))
    spec = PROVIDERS[provider]
    messages: list[dict] = []
    sys_text = system or ""
    if schema is not None:
        sys_text = (sys_text + "\n\n" if sys_text else "") + (
            "Reply with ONLY a JSON object matching this JSON Schema: "
            + json.dumps(schema, separators=(",", ":"))
        )
    if sys_text:
        messages.append({"role": "system", "content": sys_text})
    messages.append({"role": "user", "content": prompt})
    payload: dict = shape_payload(model, {
        "model": _strip_model_prefix(model),
        "messages": messages,
        "max_tokens": int(max_tokens),
    })
    if schema is not None:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "reply", "schema": schema, "strict": True},
        }
    if provider == "anthropic":
        # Claude rides the NATIVE Messages transport, whichever payer the
        # router chose (a seat bearer is a Messages credential).
        from neo.core import anthropic_messages as _am  # noqa: WPS433
        payload.pop("response_format", None)
        body = _am.post(spec, key, payload, int(timeout or 60))
        choice = (body.get("choices") or [{}])[0]
        text = ((choice.get("message") or {}).get("content") or "").strip()
        return text, dict(body.get("usage") or {})
    req = urllib.request.Request(
        spec["base"].rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={**auth_headers(spec, key), "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout or 60) as resp:
        body = json.loads(resp.read().decode("utf-8", "replace"))
    choice = (body.get("choices") or [{}])[0]
    text = ((choice.get("message") or {}).get("content") or "").strip()
    return text, dict(body.get("usage") or {})


def run_external(
    *,
    model: str,
    system_prompt: str,
    context_prompt: str,
    on_partial: Optional[Callable[[str], None]] = None,
    timeout_sec: int = 300,
    user: str | None = None,
    store: Any = None,
    task_number: Optional[int] = None,
) -> "Any":
    """Run one turn on a non-Claude provider. Returns a RunResult-shaped object
    (final_text / error / tool_calls / session_id) so callers are provider-
    blind. Streams deltas through stream_drain so beats + delivery match the
    Claude paths exactly."""
    from neo.core.runner import RunResult  # local import: shared shape
    from neo.core.stream_drain import TurnAccumulator

    provider = provider_for(model)
    result = RunResult()
    if provider is None:
        result.error = f"no provider for model {model!r}"
        return result
    # WHOSE key. _api_key resolves env > this user's own connection > the org
    # keyfile, and dropping ``user`` here would silently demote every BYOK
    # user to the org key — working for whoever set that one up and failing
    # for everyone else, which is the hardest version of this bug to see.
    # Anthropic: the router's Decision for THIS user (seat first), never a
    # key picked here.
    key = credential(provider, user, store)
    if not usable(key):
        result.error = refusal_text(provider, key, model)
        return result

    spec = PROVIDERS[provider]
    acc = TurnAccumulator(on_partial=on_partial)
    payload = shape_payload(model, {
        "model": _strip_model_prefix(model),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": context_prompt},
        ],
        "stream": True,
        "max_tokens": 4096,
    })
    started = time.time()
    # DELTAS ARE TOKENS; A TURN'S PARTIALS ARE BLOCKS. TurnAccumulator.add_text
    # posts each call as its own chat message, because on the Claude path it is
    # handed one TEXT BLOCK at a time. An OpenAI-style stream arrives a token at
    # a time instead -- ['A', ' promotion', ' gate', ...] -- so feeding deltas
    # straight in posted 89 separate messages for one two-paragraph answer
    # (measured). Buffer the deltas and release a block when the
    # model finishes a PARAGRAPH, which is the same unit the Claude path emits.
    pending = ""
    usage: dict = {}

    def _release(text: str, *, final: bool = False) -> str:
        """Hand over every COMPLETE paragraph in ``text``; return the rest."""
        while "\n\n" in text:
            block, text = text.split("\n\n", 1)
            acc.add_text(block)
        if final and text.strip():
            acc.add_text(text)
            return ""
        return text

    def _feed(chunk: str) -> None:
        nonlocal pending
        pending = _release(pending + chunk)

    def _ledger(seen_usage: Optional[dict]) -> None:
        """Spend on THE ledger on EVERY exit after submission, for EVERY
        provider (Claude: the Decision's attempt, payer and reason; others:
        org or the member's own key). Missing usage = unpriced, never $0."""
        usd = ledger_call(
            spec, key, model=_strip_model_prefix(model), usage=seen_usage,
            ms=int((time.time() - started) * 1000), task_number=task_number,
            purpose="external_turn", engine="external", store=store,
            attempt_id=(getattr(key, "attempt_id", None) or None)
            if provider == "anthropic" else None,
            payer=payer_for(provider, user))
        if usd:
            result.cost_usd = float(getattr(result, "cost_usd", 0.0) or 0.0) + float(usd)

    def _open(body: dict):
        req = urllib.request.Request(
            spec["base"].rstrip("/") + "/chat/completions",
            data=json.dumps(body).encode(),
            headers={**auth_headers(spec, key),
                     "Content-Type": "application/json"},
            method="POST",
        )
        return urllib.request.urlopen(req, timeout=timeout_sec)

    submitted = False
    try:
        if provider == "anthropic":
            # Claude rides the NATIVE Messages transport with the Decision.
            from neo.core import anthropic_messages as _am  # noqa: WPS433
            body = dict(payload)
            body.pop("stream", None)
            submitted = True
            data = _am.stream(spec, key, body, timeout_sec,
                              lambda chunk: _feed(chunk))
            usage = dict(data.get("usage") or {})
        else:
            body = stream_body(spec, dict(payload))
            submitted = True
            try:
                resp_cm = _open(body)
            except urllib.error.HTTPError as he:
                detail = ""
                try:
                    detail = he.read().decode("utf-8", "replace")[:600]
                except Exception:  # noqa: BLE001
                    pass
                if not stream_usage_rejected(spec, body, he.code, detail):
                    raise urllib.error.HTTPError(
                        he.url, he.code, he.msg, he.headers,
                        io.BytesIO(detail.encode("utf-8"))) from he
                body.pop("stream_options", None)
                resp_cm = _open(body)
            with resp_cm as resp:
                for raw in resp:
                    line = raw.decode("utf-8", "replace").strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[len("data:"):].strip()
                    if data == "[DONE]":
                        break
                    try:
                        evt = json.loads(data)
                        if isinstance(evt.get("usage"), dict):
                            usage = dict(evt["usage"])
                        delta = (evt.get("choices") or [{}])[0].get("delta") or {}
                        chunk = delta.get("content") or ""
                    except Exception:  # noqa: BLE001 — skip a malformed SSE frame
                        continue
                    if chunk:
                        _feed(chunk)
    except urllib.error.HTTPError as e:  # noqa: PERF203
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        result.error = f"{provider} API error {e.code}: {body}"
        log.warning("external run failed model=%s %s", model, result.error)
        if not (400 <= int(e.code or 0) < 500):
            _ledger(None)
        return result
    except Exception as e:  # noqa: BLE001
        result.error = f"{provider} run failed: {e}"
        log.warning("external run crashed model=%s err=%s", model, e)
        if submitted:
            _ledger(usage or None)   # may have been served: unpriced if no usage
        return result

    # Whatever did not end on a paragraph break is the last block.
    _release(pending, final=True)
    result.final_text = acc.finalize("")
    _ledger(usage or None)
    log.info("external run ok model=%s provider=%s %.1fs len=%d",
             model, provider, time.time() - started, len(result.final_text))
    return result
