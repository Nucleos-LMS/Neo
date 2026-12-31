"""THE spawn-options policy — one home for how Neo invokes Claude.

Unification item 2 (owner decision: one engine for everything). Three code
paths spawn Claude — the runner's CLI subprocess, the runner's SDK path,
and the persistent-session daemon — and each carried its own copy of the
same three decisions. Each copy has already caused a fix-it-three-times
incident (the E2BIG crash loop hit triage, voice, and web separately,
in one week). The decisions live HERE now:

  * resolve_model()          — NEO_MODEL default, one place.
  * deliver_system_prompt()  — the kernel-argv (E2BIG) guard: a single argv
    string is capped at 128KiB; prompts near the cliff are written to the
    workspace CLAUDE.md instead (claude loads cwd project memory natively).
  * sdk_env() / auth_env()   — WHICH METER a spawn bills to. Historically
    this was only a strip: CLAUDE_CODE_OAUTH_TOKEN was removed because
    env-var auth bypassed the file-based OAuth session carrying the
    claude.ai connector grants (the "MCP starvation" class).
    That reason expired — see auth_env — and the same choke point now also
    routes a turn to its requester's own seat when they have opted in.

Note: the session daemon deliberately ALWAYS delivers its system prompt via
CLAUDE.md (sessions are long-lived; file delivery survives warm turns) — it
shares resolve_model/sdk_env and the header constant, not the size gate.
"""
from __future__ import annotations

import logging
import os
import threading
from neo.core.config import setting, env_get
import re
import time
from pathlib import Path

from neo.core import intelligence as _ac
from neo.core import safe_files
from neo.core.safe_files import clear as _clear, own_dir as _own_dir

ARGV_SAFE_BYTES = 100_000
CLAUDE_MD_HEADER = (
    "# Session instructions (delivered via file; the prompt "
    "exceeds the kernel argv limit)\n\n"
)


def resolve_model(model: str | None = None) -> str:
    """The model every surface runs: explicit override, else NEO_MODEL,
    else the default below.

    Default is Opus 5 (an owner choice). Two concrete reasons: Fable 5 is
    $10/$50 per MTok against Opus 5's $5/$25 for the same 1M context, and the
    Fable narration-block bug — mid-turn text and [DRAFT_CARD]/[CONNECT_CARD]
    markers swallowed as empty thinking blocks — was never confirmed fixed
    across three SDK upgrades, and it silently ate replies.

    This function stays the one resolver every surface calls, but the id
    itself now lives in intelligence.py with the other two tiers — the
    docstring below used to claim this was the only hardcoded default in the
    codebase and it was not true (eight more copies of the fast model were
    scattered across the bot, the web app and the voice server). A test now
    enforces the claim.

    The ``model_routes`` row for ``agent_turn`` (the slug the spend ledger
    already files these calls under) sits between the two: an explicit
    override — a per-task pin — always wins, a route set in Settings >
    Models beats the env pin, and the env/tier default is the floor. Same
    precedence as every routed purpose, same fail-open (no DB, no table,
    ``ECHO_MODEL_ROUTES=0`` — the route step just vanishes).
    """
    if model:
        return model
    return _routed_agent_turn() or os.environ.get("NEO_MODEL", _ac.DEEP_MODEL)


def _routed_agent_turn() -> str | None:
    """The ``agent_turn`` route, or None. Fails open — a broken routes
    lookup must never stop a turn from spawning."""
    try:
        from neo.domain import model_routing  # noqa: WPS433 — lazy: no DB at import

        return model_routing.route_for("agent_turn") or None
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# WHICH METER PAYS (owner decision)                                          #
# --------------------------------------------------------------------------- #
#
# Every Neo turn authenticates with the org API key and is billed per token.
# A Claude seat already buys an included allowance that sits idle while we pay
# for the same work. The super admin: "every user is connecting their Claude account ...
# and runs their personal workload through the Claude seat first, and then
# only jumps to api as needed."
#
# The mechanism is one env var. CLAUDE_CODE_OAUTH_TOKEN outranks
# ANTHROPIC_API_KEY, so presenting the token and withholding the key bills the
# seat; the reverse bills the org.
#
# WHY THE OLD STRIP NO LONGER BINDS. Now this function removed
# the token unconditionally, because env-var auth bypassed the file-based
# OAuth session that held the claude.ai connector grants, and spawns came back
# with mcp_servers=[]. That cost was real then. It is now zero: 400 of 400
# sampled live sessions already report mcp_servers=0 under
# the API-key path, so there are no connector grants left to protect. The
# strip survives as the DEFAULT — unchanged for anyone who has not opted in —
# but it is no longer a reason nobody may ever take the other path.
#
# THREE INVARIANTS, each of which is a way this could go wrong:
#   1. OPT-IN, PER PERSON. A seat is sold to a human. Only that human can
#      volunteer theirs, from their own settings, and only for their own
#      turns. There is no org-wide switch that spends someone else's seat.
#   2. FAIL TO THE METER THAT WORKS. Any error reaching the decision — no
#      store, no token, a raising lookup — returns the API-key env. A billing
#      optimisation must never be able to stop a turn.
#   3. EXHAUSTION IS NOT FAILURE. A rate-limited seat is parked for a
#      cooldown and the next spawn takes the API key silently.

SEAT_METER = "seat"
API_METER = "api"

# Default park after a seat says no. Seat limits roll on a 5-hour window, so
# a shorter cooldown just re-tries into the same wall and pays for a rejected
# request first.
SEAT_COOLDOWN_SECS = 5 * 3600

# Substrings that mean "this seat is out of allowance", not "this turn broke".
# Matched case-insensitively against the serialized result.
_RATE_LIMIT_MARKERS = (
    "usage limit reached",
    "claude usage limit",
    "rate_limit_error",
    "rate limit exceeded",
    "exceeded your usage",
    "upgrade to increase your usage limit",
    "too many requests",
    # The CLI's newer wording: "You've hit your
    # individual spend limit" / "You've hit your monthly spend limit ... your
    # 5-hour limit resets 8:20pm (UTC)". None of the phrases above matched it,
    # so the seat was never parked, the turn was never re-run on the API key,
    # and the person saw the raw CLI error instead of an answer. Only consulted
    # on a turn that FAILED (looks_rate_limited's first gate), so a reply that
    # merely talks about spend limits cannot park a seat.
    "spend limit",
    "hit your limit",
    "limit resets",
)

# "429" IS ONLY A STATUS CODE WHEN IT STANDS ALONE. As a bare substring it
# lives inside duration_ms, token counts and dollar amounts on perfectly
# healthy turns, and the serialized result we search carries all of them --
# plus, for a RunResult, every raw line the model wrote. Once, a
# successful turn (duration_ms=1429034, text mentioning "rate-limited")
# matched and parked the super admin's seat for five hours nine minutes after he
# connected it. Require digit boundaries, and only on a turn that FAILED.
# A unit after it makes it a duration: "installed-e2e rc 0 429s"
# had a finished test job reported as stopped on a limit.
_STATUS_429 = re.compile(r"(?<![0-9.])429(?![0-9.a-z])", re.I)


def _turn_failed(result: object) -> bool | None:
    """Did this turn fail? None when the shape carries no verdict.

    Reads the three shapes that reach us: the SDK ResultMessage (is_error /
    subtype), a plain dict, and runner.RunResult (``error`` is set or None).
    """
    try:
        get = (result.get if isinstance(result, dict)
               else lambda k, d=None: getattr(result, k, d))
        err = get("is_error", None)
        if err is not None:
            return bool(err)
        sub = get("subtype", None)
        if isinstance(sub, str) and sub:
            return sub != "success"
        if isinstance(result, dict):
            if "error" in result or "errors" in result:
                return bool(result.get("error") or result.get("errors"))
        elif hasattr(result, "error") or hasattr(result, "errors"):
            return bool(get("error", None) or get("errors", None))
    except Exception:  # noqa: BLE001
        return None
    return None


def _base_store(store: object) -> object | None:
    """Unwrap a ScopedStore. Seat lookups are infrastructure, not user-visible
    data, so they go to the base store the way the cost writers do."""
    if store is None:
        return None
    return getattr(store, "_base", store)


# --------------------------------------------------------------------------- #
# THE SAME DECISION, READ AS A GATE (owner decision)                         #
# --------------------------------------------------------------------------- #
#
# auth_env() answers "which meter pays the turn I am about to spawn". A
# caller that wants to RUN ONLY WHILE THE SEAT PAYS needs the nos kept apart:
# a seat that is parked comes back on its own in a few hours, and a seat that
# was never connected never does. Waiting on the second one is waiting
# forever, which is the failure that reads as "Neo is broken".
SEAT_READY = "ready"
SEAT_PARKED = "parked"
SEAT_UNAVAILABLE = "unavailable"


def seat_gate_state(requester: str | None, store: object,
                    *, now: float | None = None) -> tuple[str, int]:
    """Which meter will pay this person's NEXT turn, as a gate can read it.

    Returns ``(state, resets_at)``:

      ``ready``        the seat is connected, opted in and not parked, so it
                       pays. ``resets_at`` is 0.
      ``parked``       the seat exists but came back rate-limited and is in
                       its cooldown until ``resets_at`` (epoch secs, 0 when
                       the store did not record one). Turns are billing the
                       org API key right now, and this ENDS BY ITSELF.
      ``unavailable``  there is no seat to be on — none connected, no token
                       stored, or seat-first switched off. Only the person
                       can change this, so a gate waiting on it waits
                       forever.

    Deliberately does NOT swallow its own exceptions: "the lookup broke" is
    not evidence about an allowance in either direction (auth_env refuses on
    it), and each caller has to pick which way it would rather
    be wrong.
    """
    who = (requester or "").strip().lower()
    base = _base_store(store)
    if not who or base is None:
        return SEAT_UNAVAILABLE, 0
    settings_getter = getattr(base, "get_user_settings", None)
    status_getter = getattr(base, "seat_status", None)
    token_getter = getattr(base, "get_seat_token", None)
    if settings_getter is None or status_getter is None or token_getter is None:
        return SEAT_UNAVAILABLE, 0  # older store (tests, stripped envs)
    status = status_getter(who) or {}
    if not status.get("connected"):
        return SEAT_UNAVAILABLE, 0
    # A CONNECTED SEAT NOBODY POINTED THEIR TURNS AT IS NOT A METER. With
    # seat_first off, auth_env hands back the org key on every single turn,
    # so a gate that treated "connected" as "ready" would be guarding spend
    # that is already going to the API key regardless.
    if not bool((settings_getter(who) or {}).get("seat_first")):
        return SEAT_UNAVAILABLE, 0
    # THE COOLDOWN IS READ BEFORE THE TOKEN, AND THAT ORDER IS THE WHOLE
    # POINT. get_seat_token deliberately returns None for a PARKED seat, so
    # that no caller can route a turn at an exhausted one — which means a
    # token check first would report a rate-limited seat as "no seat at all",
    # and the gate would CLEAR itself (and drive on the API key) at exactly
    # the moment it was built to pause.
    until = int(status.get("exhausted_until") or 0)
    if until > int(now or time.time()):
        return SEAT_PARKED, until
    if not token_getter(who):
        return SEAT_UNAVAILABLE, 0
    return SEAT_READY, 0


# --------------------------------------------------------------------------- #
# Per-turn weight: the CLI's auto-compact window                               #
# --------------------------------------------------------------------------- #
#
# Measured over 331 turns: context per API step p50 131k tokens,
# p90 627k, max 965k. Opus 5 has a 1M window, so a warm session's history is
# never compacted and every step of a turn re-reads all of it — a p90 turn
# read tens of millions of cached tokens. The bundled CLI honours
# CLAUDE_CODE_AUTO_COMPACT_WINDOW: the window it compacts AGAINST, i.e. the
# same summarisation Claude Code performs on its own sessions, just at a
# smaller size. The default here caps a session's working context near 200k
# tokens; ECHO_AUTO_COMPACT_WINDOW=0 turns the cap off, and an explicit
# CLAUDE_CODE_AUTO_COMPACT_WINDOW in the process env (an operator override)
# is left alone.
AUTO_COMPACT_ENV = "NEO_AUTO_COMPACT_WINDOW"
CLI_AUTO_COMPACT_ENV = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
DEFAULT_AUTO_COMPACT_WINDOW = 200_000


def compaction_env(env: dict) -> dict:
    """Set the CLI's auto-compact window on a child env (see above)."""
    out = dict(env)
    if (out.get(CLI_AUTO_COMPACT_ENV) or "").strip():
        return out  # operator pinned it explicitly
    raw = (env_get(AUTO_COMPACT_ENV) or "").strip().lower()
    if raw in ("0", "off", "false", "no"):
        return out
    try:
        window = int(raw) if raw else DEFAULT_AUTO_COMPACT_WINDOW
    except ValueError:
        window = DEFAULT_AUTO_COMPACT_WINDOW
    if window > 0:
        out[CLI_AUTO_COMPACT_ENV] = str(window)
    return out


# --------------------------------------------------------------------------- #
# ORG BILLING POLICY (Neo onboarding, workstream D)                #
# --------------------------------------------------------------------------- #
#
# ``ai_billing_policy`` is an org setting (org_config), one of:
#
#   seat_then_api_key  the historical behaviour above: a person who opted in
#                      bills their own seat, everyone else (and a parked seat)
#                      bills the org API key. The default, so every existing
#                      deployment is unchanged.
#   seat_only          NO API KEY, EVER — not the org's stored key, not an
#                      ANTHROPIC_API_KEY inherited from the service env. The
#                      requester's own seat pays (seat_first is implied: the
#                      org mandated it), and a requester with no usable seat
#                      gets NO TURN: the turn is parked with a reconnect-seat
#                      message instead. This is the one place invariant 2
#                      ("fail to the meter that works") is deliberately
#                      reversed, because the org said the key is not a meter.
#   api_key_only       never a seat, even for someone who opted in.
#
# A broken lookup reads as the default (seat_then_api_key): an unreadable
# settings table must not stop every turn on an instance that never chose
# seat_only. seat_only itself is enforced by the env built below AND by the
# callers' pre-flight (billing_block), so the CLI never starts without a
# credential the org allowed.
SEAT_REQUIRED_METER = "seat_required"
POLICY_SEAT_ONLY = "seat_only"
POLICY_SEAT_THEN_KEY = "seat_then_api_key"
POLICY_KEY_ONLY = "api_key_only"

# Every name an Anthropic credential can arrive under. seat_only BLANKS all of
# them (not pops: the SDK merges the parent env back under ours).
_KEY_ENV_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def billing_policy(store: object = None) -> str:
    """The org's ai_billing_policy; the legacy default when unreadable."""
    try:
        from neo.core import org_config as _oc
        val = _oc.get("ai_billing_policy", db=_base_store(store))
        if val in (POLICY_SEAT_ONLY, POLICY_SEAT_THEN_KEY, POLICY_KEY_ONLY):
            return val
    except Exception:  # noqa: BLE001
        pass
    return POLICY_SEAT_THEN_KEY


def _connected_seat(requester: str | None, store: object) -> str | None:
    """The requester's seat token regardless of seat_first (seat_only
    implies it). None when absent or parked (get_seat_token withholds a
    parked seat). Never raises."""
    try:
        who = (requester or "").strip().lower()
        base = _base_store(store)
        getter = getattr(base, "get_seat_token", None) if base is not None else None
        if not who or getter is None:
            return None
        tok = (getter(who) or "").strip()
        return tok if tok.startswith("sk-ant-oat") and not any(
            c.isspace() for c in tok) else None
    except Exception:  # noqa: BLE001
        return None


def billing_block(requester: str | None, store: object = None,
                  *, now: float | None = None,
                  model: str | None = None) -> dict | None:
    """Pre-flight for a turn: None when it may run, else why it may not.

    Only seat_only ever blocks. The returned dict is safe to show (no token):
    ``{"state": "seat_required", "reason": "no_seat"|"parked",
       "resets_at": <epoch|0>, "message": <markdown for the thread>}``.

    Then PERMISSION: a person who has not agreed to the AI company this turn
    would go to (``model``'s, else Claude's) gets a line saying where to
    choose. auth_env and providers.credential enforce it; this makes it
    readable.
    """
    try:
        personal = _is_personal(requester, store)
    except Exception:  # noqa: BLE001 — the router refuses on its own
        personal = False
    if personal:
        return (personal_block(requester, store, now=now)
                or _permission_block(requester, store, model))
    if billing_policy(store) != POLICY_SEAT_ONLY:
        return _permission_block(requester, store, model)
    if _connected_seat(requester, store):
        return _permission_block(requester, store, model)
    reason, resets_at = "no_seat", 0
    try:
        base = _base_store(store)
        status_getter = getattr(base, "seat_status", None)
        status = (status_getter((requester or "").strip().lower()) or {}
                  if status_getter else {})
        until = int(status.get("exhausted_until") or 0)
        if status.get("connected") and until > int(now or time.time()):
            reason, resets_at = "parked", until
    except Exception:  # noqa: BLE001
        pass
    return {"state": SEAT_REQUIRED_METER, "reason": reason,
            "resets_at": resets_at,
            "message": seat_required_message(reason, resets_at)}


def _permission_block(requester: str | None, store: object,
                      model: str | None) -> dict | None:
    """The person has not agreed to the AI company this turn goes to. None
    when they have, when nobody is asking, and when that company is not
    connected at all (the router then says so itself). Never raises."""
    if not (requester or "").strip():
        return None
    try:
        from neo.core import ai_consent, providers as _pv  # noqa: WPS433 — lazy
        db = _base_store(store)
        own = personal_byok_model(requester, store, model)
        service = _pv.provider_for(own or model or "") or ai_consent.ANTHROPIC
        if service == ai_consent.ANTHROPIC and not ai_consent.claude_connected(requester, db):
            return None
        return ai_consent.block(requester, service, db=db)
    except Exception:  # noqa: BLE001 — the router still refuses on its own
        logging.getLogger(__name__).warning("permission pre-flight failed", exc_info=True)
        return None


def _is_personal(requester: str | None, store: object) -> bool:
    """Is the requester a free personal account (no org membership)? Raises
    when the marker cannot be read (callers decide; the router refuses)."""
    who = (requester or "").strip().lower()
    if not who:
        return False
    from neo.core import personal_accounts as _pa  # noqa: WPS433 — lazy
    return _pa.is_personal(who, _base_store(store))


def seat_ready(requester: str | None, store: object = None) -> bool:
    """Does ``requester`` hold a usable (connected, not parked) seat? A bool
    for UI state only: the token never leaves the router."""
    return bool(_connected_seat(requester, store))


def personal_byok_model(requester: str | None, store: object = None,
                        model: str | None = None) -> str | None:
    """The model a personal account's turn runs on when it pays with its OWN
    provider key (no seat): the first catalog model of the first provider it
    added a key for. None for an org member, a personal account with a seat,
    or one with no key. Never raises."""
    try:
        if not _is_personal(requester, store) or _connected_seat(requester, store):
            return None
        from neo.core import personal_accounts as _pa, providers as _pv
        mine = _pa.byok_providers(requester, db=_base_store(store))
        if model and _pv.provider_for(model) in mine:
            return model                 # they picked a model their key runs
        for prov in mine:
            rows = _pv.MODEL_CATALOG.get(prov) or ()
            if rows:
                return rows[0]["id"]
    except Exception:  # noqa: BLE001
        return None
    return None


def personal_block(requester: str | None, store: object = None,
                   *, now: float | None = None) -> dict | None:
    """Pre-flight for a PERSONAL account: None when its own seat or its own
    provider key can pay, else the onboarding step (never an org key)."""
    if _connected_seat(requester, store) or personal_byok_model(requester, store):
        return None
    reason = "no_credential"
    try:
        base = _base_store(store)
        status = (getattr(base, "seat_status")((requester or "").strip().lower())
                  or {})
        if status.get("connected") and int(status.get("exhausted_until") or 0) > int(
                now or time.time()):
            reason = "parked"
    except Exception:  # noqa: BLE001
        pass
    return {"state": ONBOARDING_METER, "reason": reason, "resets_at": 0,
            "message": personal_onboarding_message(reason)}


def personal_onboarding_message(reason: str = "no_credential") -> str:
    """The reply a personal account's turn posts instead of an answer."""
    link = "[Get started](/app/onboarding)"
    if reason == "parked":
        return ("Your Claude seat has hit its usage limit. Your personal "
                "account runs only on your own AI account, so I can't run "
                "this turn on anything else. Try again once the limit resets, "
                "or add a provider key in %s." % link)
    return ("Your free Neo account needs an AI account before I can answer. "
            "Connect your Claude seat or add your own provider key, or join "
            "a workspace you've been invited to: %s." % link)


def seat_required_message(reason: str, resets_at: int = 0) -> str:
    """The reply a parked turn posts instead of an answer."""
    link = "[Settings → Claude seat](/app/settings/seat)"
    if reason == "parked":
        when = ""
        if resets_at:
            when = time.strftime(" (until about %H:%M UTC)", time.gmtime(resets_at))
        return ("Your Claude seat has hit its usage limit%s, and this "
                "organization runs on seats only, so I can't run this turn on "
                "an API key instead. Send your message again once the limit "
                "resets, or reconnect a different seat in %s." % (when, link))
    return ("This organization runs Neo on Claude seats only, and there is no "
            "seat connected for you yet, so I can't run this turn. Connect "
            "your Claude seat in %s, then send your message again." % link)


ORG_CARD_FILE = "anthropic_api_key.json"  # in the creds dir; written by store_org_api_key


def store_org_api_key(key: str) -> None:
    """Write the org API key card (the first-run wizard). The router owns the
    file it reads; nobody else names it. Raises secret_write's error."""
    from neo.core import secret_write as _sw
    _sw.apply_secret({"kind": "creds_file", "file": ORG_CARD_FILE},
                     {"api_key": key})


def org_api_key_problem(key: str) -> str:
    """Why ``key`` cannot be the org API key, or "". One rule for every place
    a person types it (first-run setup, Settings). Never echoes the key."""
    if key.startswith("sk-ant-oat"):
        return ("that is a Claude Code seat token, not an API key: "
                "an API key starts with sk-ant-api")
    if not key.startswith("sk-ant-") or any(c.isspace() for c in key):
        return "that does not look like an Anthropic API key"
    return ""


def org_api_key_source() -> str:
    """Where the org API key in use comes from: "server" (the service env,
    which wins), "card" (setup or Settings) or "" (none). Never the key."""
    if _usable_key(os.environ.get(KEY_ENV)) or service_env_value(KEY_ENV, valid=_usable_key):
        return "server"
    return "card" if org_card_api_key() else ""


def org_card_api_key() -> str:
    """The org API key the first-run wizard / SECRET_CARD stored in the creds
    dir (``anthropic_api_key.json``), or "". Read only to hand the CLI a key
    on an instance whose service env carries none — the case for every fresh
    Neo install. Never logged; a Claude Code OAuth token (sk-ant-oat) in that
    file is not an API key and reads as absent."""
    try:
        import json as _json
        from neo.core import secret_write as _sw
        path = _sw._creds_dir() / ORG_CARD_FILE
        if not path.is_file():
            return ""
        key = str((_json.loads(path.read_text()) or {}).get("api_key") or "").strip()
        if key.startswith("sk-ant-") and not key.startswith("sk-ant-oat"):
            return key
    except Exception:  # noqa: BLE001
        pass
    return ""


# --------------------------------------------------------------------------- #
# ONE ROUTER FOR THE WHOLE SYSTEM (owner decision)     #
# --------------------------------------------------------------------------- #
#
# "Why don't we have a single router that the whole system uses?" Every
# Claude call — a CLI spawn, an SDK session, a direct Messages request —
# gets its payer from auth_env() below and nowhere else. auth_env returns a
# Decision: the env to launch with, the meter that pays, and WHY. The why is
# the part round 1 lost: "unknown", "absent", "switched off" and "parked"
# used to collapse into one None and every one of them billed the org.
#
# Owner's rule: seat first; the org key ONLY when the seat
# is actually parked. The org key is authorised by exactly these reasons:
#
#   seat_parked          the requester's seat came back rate-limited and is
#                        inside its cooldown (note_turn_meter parked it).
#   no_seat_connected    a KNOWN requester, the store answered, and there is
#                        no seat connected for them — nothing to be first.
#   seat_first_off       a KNOWN requester whose seat_first setting is off —
#                        their own switch (opt-in by design: a seat is sold
#                        to a person, only that person can volunteer it).
#   policy_api_key_only  the org's own ai_billing_policy says "key only".
#   system_job           a job no person asked for, NAMED in SYSTEM_JOBS
#                        below and declared at its real entry point. An
#                        unnamed job is refused; a missing requester is NOT
#                        a system job.
#
# A READY seat pays on every transport — the CLI/SDK and the raw Messages API
# alike (Bearer + OAUTH_BETA; probed). There is no transport rule.
#
# Everything else is a REFUSAL, never the org: no requester and no named job
# (unknown_principal), a requester who is not a user here
# (unknown_requester), a store that cannot answer identity/seat or hold the
# ledger row (store_unavailable), a connected opted-in seat whose token will
# not decrypt (seat_unreadable), no usable org key (no_org_key), seat_only
# with no seat (seat_required). A refused Decision carries an env with every
# credential blanked and HOME/config pointed at a path that does not exist,
# and Decision.require() raises — so a caller that launches anyway still
# cannot reach the box's OAuth login file.
#
# The org key itself, in order: the process env (the units' EnvironmentFile
# and an operator pin), else the instance env file, else the card the
# first-run wizard stored. Every step is VALIDATED (_usable_key): an
# ``sk-ant-oat`` Claude Code OAuth token, a blank or a value with whitespace
# reads as absent and the next source is tried.
def _service_env_name() -> str:
    from neo.core.paths import env_file
    return env_file().name
KEY_ENV = "ANTHROPIC_API_KEY"
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
# Every env name that can carry a Claude credential — what a caller that
# must STRIP inherited credentials (tools/detach.py) removes, without naming
# any of them itself.
CREDENTIAL_ENV_NAMES = _KEY_ENV_NAMES + (TOKEN_ENV,)

TRANSPORT_CLI = "cli"                 # claude -p / ClaudeSDKClient / query
TRANSPORT_MESSAGES = "messages_api"   # anthropic SDK, /v1/messages, compat

REFUSED_METER = "refused"

REASON_SEAT_READY = "seat_ready"
REASON_SEAT_PARKED = "seat_parked"
REASON_NO_SEAT = "no_seat_connected"
REASON_SEAT_OFF = "seat_first_off"
REASON_POLICY_KEY_ONLY = "policy_api_key_only"
REASON_SYSTEM_JOB = "system_job"
ORG_REASONS = frozenset({REASON_SEAT_PARKED, REASON_NO_SEAT, REASON_SEAT_OFF,
                         REASON_POLICY_KEY_ONLY, REASON_SYSTEM_JOB})

REFUSE_UNKNOWN_PRINCIPAL = "unknown_principal"
REFUSE_STORE_UNAVAILABLE = "store_unavailable"
REFUSE_UNKNOWN_JOB = "unknown_system_job"
REFUSE_NO_ORG_KEY = "no_org_key"
REFUSE_SEAT_REQUIRED = "seat_required"
REFUSE_UNKNOWN_REQUESTER = "unknown_requester"      # not a user of this org
REFUSE_SEAT_UNREADABLE = "seat_unreadable"          # connected, opted in, token undecryptable
REFUSE_WRONG_TRANSPORT = "wrong_transport"
REFUSE_NO_GUARDS = "send_guards_missing"     # the ask-before-sending hooks did not reach it
# A free personal account (no org membership) with no credential of
# its own: refused, NEVER the org key. The meter names the onboarding step.
REFUSE_PERSONAL_NO_CREDENTIAL = "personal_needs_credential"
REFUSE_NO_PERMISSION = "ai_permission"       # the person has not agreed to this AI company
ONBOARDING_METER = "onboarding_required"

# THE SYSTEM-JOB POLICY. Work no person asked for, so there is no seat to be
# first. Each name is a job that exists; adding one is a reviewed edit here,
# and neo/web/tests/test_claude_credential_routing_invariant.py pins the set.
SYSTEM_JOBS: dict = {
    "triage": "the org-wide inbox triage sweep (neo/domain/triage.py main run)",
    "promote_gate": "the promotion gate's suites + e2e harness (tools/neo_promote.py)",
    "swarm_review": "per-commit review of the deploy branch (tools/swarm_review.py)",
    "bug_dispatch": "the bug-inbox fix agent (bugs/dispatch.py)",
    "service_helper": ("one-shot fast-tier helpers the SERVICE runs for itself "
                       "(routing, ranking, summaries, translation) when no "
                       "requester is in hand (neo/core/intelligence.py)"),
}

_REFUSED_HOME = "/nonexistent/neo-refused"


class Unauthorized(RuntimeError):
    """The router authorised no payer; nothing may launch. ``reason`` is one
    of the REFUSE_* codes (or seat_required). Never carries a credential."""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        super().__init__(f"no authorized Claude credential ({reason})"
                         + (f": {detail}" if detail else ""))


class _StoreUnavailable(Exception):
    pass


# The issuance token. A Decision is constructed only with this object, and
# only this module's _issue() passes it; the invariant test fails on any
# other file that names it or calls Decision(...).
_ROUTER = object()

# The header that lets a Claude Code seat (OAuth) token ride the Messages
# API. Probed through auth_env on prod: a
# seat token handed out by this router answered HTTP 200 on /v1/messages
# with ``Authorization: Bearer`` + this beta. So the SEAT pays for direct
# Messages calls too; "messages transport => org" is gone.
OAUTH_BETA = "oauth-2025-04-20"


class Decision:
    """What auth_env decided. IMMUTABLE and ISSUED ONLY BY THE ROUTER
    (_issue): a caller cannot build one, change its meter, or swap its
    credential. Unpacks as ``(env, meter)`` so a launcher keeps its one-line
    call — ``env`` is a fresh COPY each time, so what a launcher adds to its
    child env never changes the decision. ``reason`` says why; ``attempt_id``
    keys the ledger row this attempt settles into (idempotent)."""

    __slots__ = ("_env", "meter", "reason", "requester", "system_job",
                 "transport", "attempt_id")

    def __init__(self, issuer: object, env: dict, meter: str, reason: str, *,
                 requester: str | None, system_job: str | None,
                 transport: str):
        if issuer is not _ROUTER:
            raise TypeError("a Decision is issued by spawn_options.auth_env only")
        import types
        import uuid
        put = object.__setattr__
        put(self, "_env", types.MappingProxyType(dict(env)))
        put(self, "meter", meter)
        put(self, "reason", reason)
        put(self, "requester", requester)
        put(self, "system_job", system_job)
        put(self, "transport", transport)
        put(self, "attempt_id", uuid.uuid4().hex)

    def __setattr__(self, name, value):
        raise AttributeError("a router Decision is immutable")

    def __delattr__(self, name):
        raise AttributeError("a router Decision is immutable")

    def __reduce__(self):   # no copy/pickle round trip can forge one
        raise TypeError("a router Decision cannot be copied or pickled")

    @property
    def env(self) -> dict:
        """A COPY of the decided env (credential included) for one launch."""
        return dict(self._env)

    # (env, meter) — the shape every launcher already unpacks.
    def __iter__(self):
        yield self.env
        yield self.meter

    def __len__(self) -> int:
        return 2

    def __getitem__(self, i):
        return (self.env, self.meter)[i]

    def __repr__(self) -> str:  # never the env: it holds the credential
        return (f"Decision(meter={self.meter!r}, reason={self.reason!r}, "
                f"requester={self.requester!r}, system_job={self.system_job!r})")

    @property
    def authorized(self) -> bool:
        return self.meter in (SEAT_METER, API_METER)

    @property
    def payer(self) -> str:
        if self.meter == SEAT_METER:
            return f"seat:{self.requester}"
        return "org" if self.meter == API_METER else "none"

    def require(self) -> "Decision":
        """Raise Unauthorized unless a payer was authorised. Every launch
        boundary calls this before it starts anything."""
        if not self.authorized:
            raise Unauthorized(self.reason)
        return self

    def _messages_credential(self) -> tuple[str, str]:
        """``(kind, secret)`` for a Messages-API request: ``("seat", token)``
        or ``("key", api_key)``. Only for transport=messages_api decisions;
        raises Unauthorized on a refused one — never returns ""."""
        self.require()
        if self.transport != TRANSPORT_MESSAGES:
            raise Unauthorized(REFUSE_WRONG_TRANSPORT)
        if self.meter == SEAT_METER:
            tok = (self._env.get(TOKEN_ENV) or "").strip()
            if not tok.startswith("sk-ant-oat"):
                raise Unauthorized(REFUSE_SEAT_UNREADABLE)
            return "seat", tok
        key = _usable_key(self._env.get(KEY_ENV))
        if not key:
            raise Unauthorized(REFUSE_NO_ORG_KEY)
        return "key", key

    def messages_headers(self) -> dict:
        """The auth headers for ONE raw ``/v1/messages`` request — the seat's
        bearer + OAuth beta, or the org key. The only way a raw HTTP caller
        gets a credential; there is no bare-key accessor."""
        kind, secret = self._messages_credential()
        if kind == "seat":
            return {"authorization": f"Bearer {secret}",
                    "anthropic-beta": OAUTH_BETA}
        return {"x-api-key": secret}

    def credential_fingerprint(self) -> str:
        """A short hash of the credential (cache keys; never the secret)."""
        import hashlib
        kind, secret = self._messages_credential()
        return kind + ":" + hashlib.sha256(secret.encode()).hexdigest()[:16]


def _issue(env: dict, meter: str, reason: str, **who) -> Decision:
    """THE ONLY CONSTRUCTOR CALL. auth_env's branches end here."""
    d = Decision(_ROUTER, env, meter, reason, **who)
    _remember_issued(d)
    return d


# The ledger TAGS (payer / reason / system_job) of recently issued Decisions,
# by attempt id — never the env. A launcher often hands the settle only a
# result that carries the attempt id (RunResult, an sdk_env dict), and the
# result never knew WHY it was paid for: every agent_turn row was written
# with reason=NULL, system_job=NULL. The
# recorder reads the tags from the Decision, found here by its id.
_ISSUED_MAX = 4096
_ISSUED: "dict[str, dict]" = {}
_ISSUED_LOCK = threading.Lock()


def _remember_issued(d: "Decision") -> None:
    with _ISSUED_LOCK:
        _ISSUED[d.attempt_id] = decision_tag(d)
        while len(_ISSUED) > _ISSUED_MAX:
            _ISSUED.pop(next(iter(_ISSUED)))


def decision_tag(decision: object) -> dict:
    """``{payer, reason, system_job}`` of a router Decision — given the
    Decision itself, a tag dict already taken from one, or the attempt id
    of one this process issued. ``{}`` when none of those is known."""
    if isinstance(decision, Decision):
        return {"payer": decision.payer, "reason": decision.reason,
                "system_job": decision.system_job}
    if isinstance(decision, dict):
        return {k: decision.get(k) for k in ("payer", "reason", "system_job")}
    if isinstance(decision, str) and decision:
        with _ISSUED_LOCK:
            return dict(_ISSUED.get(decision) or {})
    return {}


def _service_root() -> Path:
    """The directory holding the instance env file (paths.env_file())."""
    from neo.core.paths import env_file
    return env_file().parent


def service_env_value(name: str, root: Path | str | None = None, *,
                      valid=None) -> str:
    """``name`` from the instance env file (in ``root`` when given, else
    paths.env_file()), or "". With ``valid``, a value it rejects is skipped
    and the scan goes on — an unusable first value must not mask a usable
    second one. Read-only; never cached into os.environ."""
    base = Path(root) if root else _service_root()
    files = [base / _service_env_name()]
    if root:  # a caller naming a code dir: the instance env lives elsewhere
        from neo.core.paths import env_file
        files.append(env_file())
    for f in dict.fromkeys(files):
        try:
            lines = f.read_text().splitlines()
        except OSError:
            continue
        for ln in lines:
            ln = ln.strip()
            if ln.startswith("export "):
                ln = ln[7:].lstrip()
            if not ln.startswith(name + "="):
                continue
            v = ln.split("=", 1)[1].strip().strip('"').strip("'")
            if v and (valid is None or valid(v)):
                return v
    return ""


def _usable_key(v: str | None) -> str:
    """``v`` if it can be an Anthropic API key, else "". A Claude Code OAuth
    token (sk-ant-oat…) is not one; neither is a value with whitespace."""
    v = (v or "").strip()
    if not v or v.startswith("sk-ant-oat") or any(c.isspace() for c in v):
        return ""
    return v


def org_api_key() -> str:
    """THE org API key (see above), or "". Private to the router's decision:
    callers get a Decision from auth_env, not this. Never logged."""
    return (_usable_key(os.environ.get(KEY_ENV))
            or service_env_value(KEY_ENV, valid=_usable_key)
            or org_card_api_key())


def meter_of_env(env: dict | None) -> str:
    """Which meter a spawn env will bill: the seat when it carries a Claude
    Code OAuth token, else the API key. Read off the env that actually runs
    (runner SDK path, neo_session) instead of asking the store twice."""
    return SEAT_METER if ((env or {}).get(TOKEN_ENV) or "").strip() else API_METER


def has_credential(env: dict) -> bool:
    """Does this env carry a USABLE Claude credential? (An oat token in the
    key slot, or whitespace, is not one.) False means the CLI would fall back
    to the box's OAuth login file — which no launcher may allow."""
    return bool(_usable_key(env.get(KEY_ENV))
                or (env.get(TOKEN_ENV) or "").strip().startswith("sk-ant-oat"))


def _router_store(store: object) -> object:
    """The base store the router reads identity and seats from — and the one
    the attempt is ledgered in. Raises _StoreUnavailable when there is none:
    with no store there is no identity check and no ledger, so nothing pays."""
    base = _base_store(store)
    if base is None:
        try:
            from neo.core import storage as _st  # noqa: WPS433 — lazy
            base = _st.open_default_store()
        except Exception:  # noqa: BLE001
            base = None
    if base is None:
        raise _StoreUnavailable("no store")
    return base


def _may_use_claude(who: str | None, base: object) -> bool:
    """Has this person (None: the primary user) agreed to Claude's company?
    Any doubt is a no."""
    try:
        from neo.core import ai_consent  # noqa: WPS433 — lazy: avoids a cycle
        return ai_consent.allows_requester(who, ai_consent.ANTHROPIC, db=base)
    except Exception:  # noqa: BLE001
        return False


def _known_requester(who: str, base: object) -> bool:
    """Is ``who`` a user of this org? Raises _StoreUnavailable when the store
    cannot say (no lookup, or the lookup raised)."""
    getter = getattr(base, "get_user", None)
    if getter is None:
        raise _StoreUnavailable("store has no user lookup")
    try:
        return bool(getter(who))
    except Exception as e:  # noqa: BLE001
        raise _StoreUnavailable(type(e).__name__) from e


def _seat_state(who: str, base: object, now: float | None = None) -> tuple[str, str | None]:
    """``(reason, token)`` for a KNOWN requester. ``reason`` is a REASON_*
    (seat ready / parked / off / none connected) or REFUSE_SEAT_UNREADABLE.
    Raises _StoreUnavailable when a lookup is missing or raises: "the lookup
    broke" is not evidence about an allowance in either direction.

    The four states are kept apart (Neo's decision B):
      * no seat row at all          -> no_seat_connected (org may pay)
      * the user's seat_first = off -> seat_first_off    (org may pay)
      * connected, opted in, parked -> seat_parked       (org may pay)
      * connected, opted in, NOT parked, but no token came back — the stored
        value would not decrypt -> seat_unreadable: REFUSED, never the org.
    """
    settings_getter = getattr(base, "get_user_settings", None)
    token_getter = getattr(base, "get_seat_token", None)
    status_getter = getattr(base, "seat_status", None)
    if settings_getter is None or token_getter is None or status_getter is None:
        raise _StoreUnavailable("store has no seat lookups")
    try:
        settings = settings_getter(who)
        token = token_getter(who) or None
        status = status_getter(who)
    except Exception as e:  # noqa: BLE001
        raise _StoreUnavailable(type(e).__name__) from e
    if not isinstance(settings, dict) or not isinstance(status, dict):
        raise _StoreUnavailable("seat lookup returned no answer")
    seat_first = bool(settings.get("seat_first"))
    if token is not None and not (isinstance(token, str)
                                  and token.strip().startswith("sk-ant-oat")
                                  and not any(c.isspace() for c in token.strip())):
        return REFUSE_SEAT_UNREADABLE, None     # not a seat token: never install it
    connected = bool(status.get("connected"))
    if not seat_first:
        return REASON_SEAT_OFF, None            # the user's own switch
    if token:
        return REASON_SEAT_READY, token.strip()
    if not connected:
        return REASON_NO_SEAT, None
    until = int(status.get("exhausted_until") or 0)
    if until > int(now or time.time()):
        return REASON_SEAT_PARKED, None         # get_seat_token withholds it
    return REFUSE_SEAT_UNREADABLE, None


# A seat refused on the MESSAGES API only: the seat
# bearer got 429 on every direct /v1/messages call while the same seat kept
# serving CLI turns. Parking it in the store (mark_seat_exhausted) would move
# every turn to the org key, so this park covers TRANSPORT_MESSAGES only and
# lives in-process: each process learns it from its own first refusal, at the
# cost of one refused call. The CLI path never reads it.
MESSAGES_SEAT_COOLDOWN_SECS = 30 * 60
_MESSAGES_SEAT_PARK: dict[str, float] = {}


def park_seat_for_messages(who: str | None, secs: float | None = None,
                           now: float | None = None) -> float:
    """Park ``who``'s seat for direct Messages calls only; returns the
    wall-clock deadline (epoch seconds). A no-op for an empty requester."""
    who = (who or "").strip().lower()
    if not who:
        return 0.0
    if secs is None:
        try:
            secs = float(setting("MESSAGES_SEAT_COOLDOWN_SECS",
                                 MESSAGES_SEAT_COOLDOWN_SECS)
                         or MESSAGES_SEAT_COOLDOWN_SECS)
        except (TypeError, ValueError):
            secs = MESSAGES_SEAT_COOLDOWN_SECS
    until = (now or time.time()) + secs
    _MESSAGES_SEAT_PARK[who] = until
    return until


def seat_parked_for_messages(who: str | None, now: float | None = None) -> bool:
    who = (who or "").strip().lower()
    until = _MESSAGES_SEAT_PARK.get(who)
    if until is None:
        return False
    if until <= (now or time.time()):
        _MESSAGES_SEAT_PARK.pop(who, None)
        return False
    return True


def _refused(env: dict, reason: str, *, meter: str = REFUSED_METER, **who) -> Decision:
    """A Decision with NO credential and no reachable login file."""
    for name in _KEY_ENV_NAMES + (TOKEN_ENV,):
        env[name] = ""
    env["HOME"] = _REFUSED_HOME
    for name in SEAL_CONFIG_ENV:
        env[name] = _REFUSED_HOME + "/.claude"
    return _issue(env, meter, reason, **who)


def credential_free_env(base_env: dict) -> dict:
    """A copy of ``base_env`` with every Claude credential blanked and HOME /
    config pointed at nothing — what a fallback path hands a subprocess when
    the router could not be asked. Not a decision: it authorises nobody."""
    return _refused(dict(base_env), REFUSE_UNKNOWN_PRINCIPAL, requester=None,
                    system_job=None, transport=TRANSPORT_CLI).env


def _org(env: dict, reason: str, **who) -> Decision:
    key = org_api_key()
    if not key:
        return _refused(env, REFUSE_NO_ORG_KEY, **who)
    env[KEY_ENV] = key                 # the router's key, never the child's
    env[TOKEN_ENV] = ""                # blank: the SDK merges the parent env back
    env["ANTHROPIC_AUTH_TOKEN"] = ""
    return _issue(env, API_METER, reason, **who)


def _seat(env: dict, token: str, **who) -> Decision:
    # Present the seat, withhold the org key: the CLI prefers the key when
    # both are set. WITHHOLDING IS AN EMPTY VALUE, NOT A MISSING ONE: the SDK
    # builds the child env as ``{**os.environ, **options.env}``, so a popped
    # key comes straight back from the unit's EnvironmentFile (shipped
    # that way; every web turn kept billing the org).
    for name in _KEY_ENV_NAMES:
        env[name] = ""
    env[TOKEN_ENV] = token
    env["ANTHROPIC_AUTH_TOKEN"] = ""
    return _issue(env, SEAT_METER, REASON_SEAT_READY, **who)


def auth_env(base_env: dict, requester: str | None = None,
             store: object = None, *,
             workspace: Path | str | None = None,
             system_job: str | None = None,
             transport: str = TRANSPORT_CLI) -> Decision:
    """THE router — the one place a payer is chosen for any Claude call.

    Returns an immutable Decision (unpacks as ``(env, meter)``). The rule
    (Avery, non-negotiable): the requester's SEAT pays; the org key pays ONLY
    when the seat is parked, the person has no seat connected, or has turned
    their seat off — or for a named SYSTEM_JOBS entry that no person asked
    for. Everything else is REFUSED: an unknown principal or requester, an
    unknown job, a store that cannot answer (no identity check, no ledger),
    a seat that is connected but unreadable. ``transport`` names what will
    carry the credential; both CLI and the Messages API take the seat.
    ``workspace`` anchors the seat_only seal to the task's own directory.
    """
    env = compaction_env(dict(base_env))
    who = (requester or "").strip().lower() or None
    job = None if who else (system_job or None)
    tag = {"requester": who, "system_job": job, "transport": transport}
    if transport not in (TRANSPORT_CLI, TRANSPORT_MESSAGES):
        return _refused(env, REFUSE_WRONG_TRANSPORT, **tag)
    if not who:
        if not job:
            return _refused(env, REFUSE_UNKNOWN_PRINCIPAL, **tag)
        if job not in SYSTEM_JOBS:
            return _refused(env, REFUSE_UNKNOWN_JOB, **tag)
    try:
        base = _router_store(store)          # identity + ledger, for EVERY payer
        if who and not _known_requester(who, base):
            return _refused(env, REFUSE_UNKNOWN_REQUESTER, **tag)
    except _StoreUnavailable:
        return _refused(env, REFUSE_STORE_UNAVAILABLE, **tag)
    # PERMISSION FIRST, whoever pays: nothing of a person's goes to the AI
    # company before they agreed to it (neo/core/ai_consent.py). The inbox
    # triage reads the primary user's mail, so it needs that person's yes.
    if (who or job == "triage") and not _may_use_claude(who, base):
        if not org_api_key_source() and not _connected_seat(who, base):
            return _refused(env, REFUSE_NO_ORG_KEY, **tag)    # nothing to agree to yet
        return _refused(env, REFUSE_NO_PERMISSION, meter=REFUSE_NO_PERMISSION, **tag)
    # A PERSONAL ACCOUNT (no org membership) never reaches the org's policy:
    # only its own seat pays, whatever ai_billing_policy and seat_first say.
    # An unreadable marker refuses (it must never let the org pay).
    try:
        personal = bool(who) and _is_personal(who, base)
    except Exception:  # noqa: BLE001
        return _refused(env, REFUSE_STORE_UNAVAILABLE, **tag)
    if personal:
        token = _connected_seat(who, base)
        if not token:
            return _refused(env, REFUSE_PERSONAL_NO_CREDENTIAL,
                            meter=ONBOARDING_METER, **tag)
        if transport == TRANSPORT_CLI:
            try:
                env = seal_env(env, who, workspace)
            except GuardHooksError as e:
                logging.getLogger(__name__).error("spawn refused: %s", e)
                return _refused(env, REFUSE_NO_GUARDS, **tag)
        return _seat(env, token, **tag)
    policy = billing_policy(base)
    if policy == POLICY_SEAT_ONLY:
        # NO KEY, EVER. A system job has no seat, so it gets no turn.
        token = _connected_seat(who, base) if who else None
        if not token:
            return _refused(env, REFUSE_SEAT_REQUIRED, meter=SEAT_REQUIRED_METER, **tag)
        if transport == TRANSPORT_CLI:
            try:
                env = seal_env(env, who, workspace)
            except GuardHooksError as e:
                logging.getLogger(__name__).error("spawn refused: %s", e)
                return _refused(env, REFUSE_NO_GUARDS, **tag)
        return _seat(env, token, **tag)
    if not who:
        return _org(env, REASON_SYSTEM_JOB, **tag)
    if policy == POLICY_KEY_ONLY:
        return _org(env, REASON_POLICY_KEY_ONLY, **tag)
    try:
        reason, token = _seat_state(who, base)
    except _StoreUnavailable:
        return _refused(env, REFUSE_STORE_UNAVAILABLE, **tag)
    if reason == REASON_SEAT_READY:
        if transport == TRANSPORT_MESSAGES and seat_parked_for_messages(who):
            return _org(env, REASON_SEAT_PARKED, **tag)
        return _seat(env, token, **tag)
    if reason in ORG_REASONS:
        return _org(env, reason, **tag)
    return _refused(env, reason, **tag)


def new_anthropic_client(decision: Decision, timeout: float | None = None,
                         *, kind: str = "sync"):
    """Construct an ``anthropic.Anthropic`` (``kind="sync"``) or
    ``AsyncAnthropic`` (``"async"``) from a router Decision — the seat's
    bearer + OAuth beta, or the org key. The only constructor in the
    codebase; there is no way to hand it a key."""
    if not isinstance(decision, Decision):
        raise TypeError("new_anthropic_client takes a spawn_options.Decision")
    cred, secret = decision._messages_credential()
    kwargs: dict = {}
    if timeout is not None:
        kwargs["timeout"] = timeout
    if cred == "seat":
        # The bearer ALONE. anthropic 2.x holds one credential per client and
        # raises ValueError on api_key + auth_token (the old api_key="unused"
        # placeholder). On 0.x/1.x the api_key is cleared after construction
        # (below) so an ANTHROPIC_API_KEY in the process env can never ride
        # along and win over the seat; on 2.x a passed credential is the only
        # one, so the clear is a no-op there.
        kwargs.update(auth_token=secret,
                      default_headers={"anthropic-beta": OAUTH_BETA})
    else:
        kwargs.update(api_key=secret, auth_token=None)
    if kind == "async":
        from anthropic import AsyncAnthropic as _C
    else:
        from anthropic import Anthropic as _C
    client = _C(**kwargs)
    if cred == "seat":
        client.api_key = None
    return client


def record_api_spend(*, purpose: str, model: str, usage: object = None,
                     engine: str = "api", provider: str = "anthropic",
                     ms: int | None = None, usd: float | None = None,
                     task_number: int | None = None, store: object = None,
                     decision: Decision | None = None,
                     attempt_id: str | None = None,
                     payer: str | None = None,
                     unpriced: bool = False,
                     add_to_task: bool = False,
                     task_turns: int = 1) -> bool:
    """One ``model_spend`` row for a direct (non-CLI) call — the same table
    agent turns land in (_ledger_agent_turn), keyed by an attempt id so a
    retried settle is a no-op. The id is the caller's, else the Decision's,
    else minted here (an unkeyed row is never written). Missing ``usage``
    is ledgered UNPRICED, never as $0. Carries the Decision's payer, reason
    and system_job. Returns True when the row was written. Never raises."""
    import uuid
    try:
        from neo.domain import model_routing  # noqa: WPS433 — lazy: no DB at import
        aid = (attempt_id or (decision.attempt_id if decision is not None else None)
               or uuid.uuid4().hex)
        kw: dict = {"attempt_id": aid,
                    "payer": payer or (decision.payer if decision is not None else None)}
        if decision is not None:
            kw["reason"] = decision.reason
            kw["system_job"] = decision.system_job
        if unpriced or (usage is None and usd is None):
            kw["unpriced"] = True   # the call's usage was never seen: UNKNOWN, not $0
        base = _base_store(store)
        if base is None:
            # The spend ledger's own store seam (model_routing), the one the
            # pre-router _record used — the same default state.db in prod.
            base = model_routing._default_store()
        if base is None or not hasattr(base, "log_model_spend"):
            return False
        model_routing.record_spend(
            purpose=purpose, model=model, provider=provider, engine=engine,
            usage=usage, ms=ms, usd=usd, task_number=task_number,
            store=base, add_to_task=add_to_task, strict=True,
            task_turns=task_turns, **kw)
        return True
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).warning("api spend not recorded (%s)", purpose,
                                            exc_info=True)
        return False


def _meter_of(result: object) -> str:
    if isinstance(result, dict):
        return str(result.get("meter") or API_METER)
    return str(getattr(result, "meter", "") or API_METER)


def _get(result: object, key: str, default=None):
    if isinstance(result, dict):
        return result.get(key, default)
    return getattr(result, key, default)


def pre_work_refusal(result: object) -> bool:
    """True only when a SEAT attempt was refused for allowance BEFORE it did
    any work — the one case a re-run cannot replay a side effect. It needs
    POSITIVE evidence, never the absence of it:

      * the attempt failed on the seat and looks rate-limited, and
      * either the LAUNCHER (not the child's own output) stamped
        ``pre_work=True`` because it watched the attempt and saw no tool
        call and no assistant text, or the attempt carries a usage block
        that says zero output tokens, a turn count of at most one, and no
        tool use.

    Missing usage / turns / tools / cost is UNKNOWN, which is not "no work":
    such an attempt parks the seat for the NEXT launch and is reported as
    failed; it is never re-run."""
    try:
        if _meter_of(result) != SEAT_METER or not looks_rate_limited(result):
            return False
        pre = _get(result, "pre_work")
        if pre is False:
            return False
        if _get(result, "tool_calls") or int(_get(result, "tool_uses", 0) or 0):
            return False
        try:
            if float(_get(result, "total_cost_usd", 0) or 0) > 0:
                return False                    # it was billed: it did work
        except (TypeError, ValueError):
            return False
        if pre is True:
            return True
        usage = _get(result, "usage")
        turns = _get(result, "num_turns")
        if not isinstance(usage, dict) or "output_tokens" not in usage or turns is None:
            return False
        if _get(result, "cost_known") is False:
            return False
        return int(usage.get("output_tokens") or 0) == 0 and int(turns) <= 1
    except Exception:  # noqa: BLE001
        return False


class Settled(tuple):
    """``(parked, committed)`` for one attempt's settlement. ``committed``
    is True only when the attempt's ledger rows are known to be stored; a
    caller that marks work "settled" (a swarm lane) waits for it."""

    def __new__(cls, parked: bool, committed: bool):
        return super().__new__(cls, (bool(parked), bool(committed)))

    @property
    def parked(self) -> bool:
        return self[0]

    @property
    def committed(self) -> bool:
        return self[1]

    def __bool__(self) -> bool:   # legacy truthiness: "was the seat parked"
        return self[0]


def _settle_attempt(store: object, result: object, *, requester: str | None,
                    task_number: object, source: str) -> Settled:
    """Ledger + meter for ONE attempt. Accounting only: never raises, never
    re-runs anything; a failed ledger write comes back as committed=False
    (and is logged) instead of disappearing."""
    import logging
    import uuid
    log = logging.getLogger(__name__)
    parked = committed = False
    if _meter_of(result) not in (SEAT_METER, API_METER):
        # A refused / seat_required attempt launched nothing and paid nothing.
        return Settled(False, True)
    if result is not None and not _get(result, "attempt_id"):
        # A launcher whose result type does not carry its Decision's id:
        # mint one ON the result, so settling this same attempt again is
        # still a no-op.
        try:
            if isinstance(result, dict):
                result["attempt_id"] = uuid.uuid4().hex
            else:
                setattr(result, "attempt_id", uuid.uuid4().hex)
        except Exception:  # noqa: BLE001 — frozen dataclass: settle unkeyed
            pass
    try:
        committed, _ = _settle_ledger(store, task_number, result,
                                      attempt_id=_get(result, "attempt_id"),
                                      payer=_get(result, "payer"))
        if not committed:
            log.error("spend NOT ledgered for attempt %s (no ledger store)",
                      _get(result, "attempt_id"))
    except Exception:  # noqa: BLE001
        log.error("spend settle failed for attempt %s", _get(result, "attempt_id"),
                  exc_info=True)
    try:
        if requester or _meter_of(result) == SEAT_METER:
            parked = note_turn_meter(store, requester=requester,
                                     task_number=task_number, source=source,
                                     meter=_meter_of(result), result=result)
    except Exception:  # noqa: BLE001
        log.warning("meter settle failed", exc_info=True)
    return Settled(parked, committed)


def run_with_seat_fallback(run_once, *, store: object, requester: str | None,
                           task_number: object = None,
                           source: str = "spawn",
                           system_job: str | None = None,
                           transport: str = TRANSPORT_CLI) -> tuple[object, dict | None]:
    """Run ``run_once()``; finish it on the org key ONLY if the seat refused
    it before any work.

    ``run_once`` builds its env with auth_env every call and returns a result
    carrying ``meter`` (+ ``attempt_id``/``payer`` from its Decision). EVERY
    attempt is settled on the ledger and the meter log here — the first one
    too — so a caller must not settle the returned result again.

    Re-run rule: the first attempt was a seat ``pre_work_refusal`` (nothing
    happened yet, so nothing can be replayed), note_turn_meter parked the
    seat, the org is not barred (billing_block), and the router now says
    ``seat_parked`` for this requester. Otherwise the first result stands.

    Execution and accounting stay apart: an exception from ``run_once``
    propagates to the caller untouched; accounting failures are logged.

    Returns ``(result, block)``; ``block`` is billing_block's dict when the
    seat was parked under seat_only (nothing else may pay)."""
    import logging
    log = logging.getLogger(__name__)
    res = run_once()                                        # execution
    parked = _settle_attempt(store, res, requester=requester,
                             task_number=task_number, source=source).parked
    if not (parked and pre_work_refusal(res)):
        return res, None
    try:
        block = billing_block(requester, store)
        nxt = auth_env({}, requester, store, system_job=system_job,
                       transport=transport)
    except Exception:  # noqa: BLE001
        log.warning("seat fallback: could not re-ask the router", exc_info=True)
        return res, None
    if block is not None:
        log.warning("seat rate-limited for %s under seat_only; parking the run",
                    requester)
        return res, block
    if nxt.reason != REASON_SEAT_PARKED:
        log.warning("seat fallback: router says %s, not seat_parked; no re-run",
                    nxt.reason)
        return res, None
    log.warning("seat refused %s before any work; re-running on the org key",
                requester)
    res2 = run_once()                                       # execution
    _settle_attempt(store, res2, requester=requester, task_number=task_number,
                    source=source + "-fallback")
    return res2, None


def cli_output_result(text: str, *, failed: bool | None, meter: str = API_METER,
                      decision: Decision | None = None) -> dict:
    """Fold the ``{"type":"result"}`` events a ``claude -p --output-format
    json|stream-json`` run printed into ONE result dict the meter and the
    ledger read (modelUsage summed per model, total_cost_usd, usage,
    num_turns). An event with ``is_error`` makes the run a failure even when
    the process said otherwise (``failed=False``): a wrapper that exits 0
    over a Claude error must still park an exhausted seat. ``failed=None``
    (no exit code held) also fails a run with no result event at all.

    ``cost_known`` is False when no result event carried a price
    (``total_cost_usd``): the attempt's spend is UNKNOWN (ledgered as
    unpriced for reconciliation), not zero."""
    import json as _json
    seen_error, seen_result, seen_price = False, False, False
    per_model: dict = {}
    usage: dict = {}
    total = 0.0
    turns = 0
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not (ln.startswith("{") and '"result"' in ln):
            continue
        try:
            evt = _json.loads(ln)
        except ValueError:
            continue
        if not isinstance(evt, dict) or evt.get("type") != "result":
            continue
        seen_result = True
        seen_error = seen_error or bool(evt.get("is_error"))
        if isinstance(evt.get("total_cost_usd"), (int, float)):
            seen_price = True
        total += float(evt.get("total_cost_usd") or 0.0)
        turns += int(evt.get("num_turns") or 0)
        for m, u in (evt.get("modelUsage") or evt.get("model_usage") or {}).items():
            if not isinstance(u, dict):
                continue
            acc = per_model.setdefault(m, {})
            for k, v in u.items():
                if isinstance(v, (int, float)):
                    acc[k] = acc.get(k, 0) + v
        for k, v in (evt.get("usage") or {}).items():
            if isinstance(v, (int, float)):
                usage[k] = usage.get(k, 0) + v
    if failed is None:
        failed = not seen_result
    failed = bool(failed) or seen_error
    # A result event with no price field is UNKNOWN cost, not $0.
    out: dict = {"meter": meter, "is_error": failed, "cost_known": seen_price,
                 "total_cost_usd": total, "modelUsage": per_model,
                 "usage": usage, "num_turns": turns}
    if decision is not None:
        for k in ("attempt_id", "payer", "reason", "system_job"):
            out[k] = getattr(decision, k, None)
    if failed:
        out["error"] = (text or "")[-8000:]
    return out


def settle_cli_run(store: object, *, requester: str | None, meter: str,
                   output: str, failed: bool | None, task_number: object = None,
                   source: str = "cli", decision: Decision | None = None,
                   attempt_id: str | None = None,
                   payer: str | None = None) -> Settled:
    """For a ``claude -p`` run whose caller cannot loop (a lane already
    exited, a review finished or timed out): ledger what it cost (unknown
    when it printed no priced result) under the attempt's id, and note which
    meter paid, parking a rate-limited seat so the NEXT spawn's auth_env
    takes the org key. Returns Settled(parked, committed) — truthy when the
    seat was parked; ``.committed`` says the ledger row is stored, which is
    what a caller that marks the run "settled" must wait for. Never raises."""
    try:
        res = cli_output_result(output, failed=failed, meter=meter,
                                decision=decision)
        if attempt_id:   # a launcher that persisted its Decision's id
            res["attempt_id"] = attempt_id
        if payer:
            res["payer"] = payer
        return _settle_attempt(store, res, requester=requester,
                               task_number=task_number, source=source)
    except Exception:  # noqa: BLE001
        return Settled(False, False)


# --------------------------------------------------------------------------
# THE SEAT_ONLY SEAL (W5)
#
# Blanking the key env names is not enough to make "seats only" true. The CLI
# has two more places to find a credential, both on disk, and both readable by
# the service user every turn runs as:
#
#   * ``<config dir>/.credentials.json`` — the claude.ai OAuth login the
#     cred-sync timer keeps fresh in the service user's ~/.claude. The bundled CLI
#     resolves that dir as CLAUDE_SECURESTORAGE_CONFIG_DIR if it is NON-EMPTY,
#     else CLAUDE_CONFIG_DIR, else ``$HOME/.claude`` (read off the binary: an
#     EMPTY securestorage value falls through to the homedir, so blanking it
#     is the same as not setting it).
#   * ``<config dir>/.claude.json`` (or ``$HOME/.claude.json``) — may carry a
#     ``primaryApiKey``; and ``settings.json`` may name an ``apiKeyHelper`` or
#     an ``env`` block with a key in it.
#
# So a seat_only spawn gets its OWN config dir and HOME, holding no credential
# file, and the seat token reaches the CLI only through
# CLAUDE_CODE_OAUTH_TOKEN. The dir is stable per workspace (or per requester
# when there is no workspace) so ``--resume`` still finds the transcript.
#
# Only seat_only is sealed. The default policy and api_key_only spawns are
# byte-for-byte what they were: existing deployments rely on the file login.
SEAL_CONFIG_ENV = ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR")
SEAL_MARKER_ENV = "NEO_SEAT_SEALED"
SEAL_DIRNAME = ".home"          # == turn_user.HOME_DIRNAME: one HOME per workspace
_CREDENTIAL_FILES = (".credentials.json", ".claude.json")
# User-level settings carried into the sealed config dir. An allowlist, not a
# denylist: apiKeyHelper / env / aws*/gcp* auth helpers can all mint or name a
# credential, and a key the CLI added next year must not ride along by default.
_SEAL_SETTINGS_KEEP = ("permissions", "hooks", "skipDangerousModePermissionPrompt",
                       "includeCoAuthoredBy", "cleanupPeriodDays")


class SealError(RuntimeError):
    """The sealed config dir could not be made credential-free."""


def _seal_root_for(requester: str | None) -> Path:
    import hashlib
    import tempfile
    base = os.environ.get("NEO_SEAL_ROOT") or os.path.join(
        tempfile.gettempdir(), f"neo-seal-{os.getuid()}")
    who = (requester or "").strip().lower() or "-"
    return Path(base) / hashlib.sha256(who.encode()).hexdigest()[:16]


class GuardHooksError(RuntimeError):
    """The service user's tool-call guards cannot be handed to this spawn."""


def user_hooks(env: dict | None = None) -> dict:
    """The ``hooks`` of the service user's own settings.json: the guards that
    ask before an email or a shared post goes out. A CLI started with another
    HOME or config dir never reads that file, so whoever moves them hands the
    hooks over. ``{}`` when none are set up; raises when they cannot be read."""
    import json as _json
    env = os.environ if env is None else env
    home = env.get("HOME") or os.path.expanduser("~")
    cfg = env.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")
    try:
        data = _json.loads((Path(cfg) / "settings.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise GuardHooksError(f"the settings file that names the guards cannot be "
                              f"read ({type(e).__name__})") from None
    return _hooks_of(data)


def _hooks_of(data: object) -> dict:
    hooks = data.get("hooks") if isinstance(data, dict) else None
    hooks = {k: v for k, v in hooks.items() if v} if isinstance(hooks, dict) else {}
    if not all(isinstance(v, list) and all(isinstance(e, dict) and isinstance(e.get("hooks"), list)
                                           for e in v) for v in hooks.values()):
        raise GuardHooksError("the settings that name the guards are damaged (a hook is not a list)")
    return hooks


def _guard_dir(code: Path) -> str:
    """The code folder as the root-owned settings file names it (the fixed
    ``current`` path), when that is this very code: the same words twice run once."""
    from neo.core.paths import home
    try:
        return str(home()) if home().resolve() == code else str(code)
    except OSError:
        return str(code)


def send_guards(hooks: dict | None = None) -> dict:
    """``hooks`` plus the two guards that ask before an email or a shared post
    goes out (neo/core/hooks/settings.example.json). Neo hands them to every
    CLI it starts, so an install has them without anybody setting them up. A
    hook the settings file names as well runs once: Claude Code drops doubles."""
    import json as _json
    code = Path(__file__).resolve().parents[2]
    try:
        text = (code / "neo/core/hooks/settings.example.json").read_text(encoding="utf-8")
        ours = _json.loads(text)["hooks"]
        for h in (h for entries in ours.values() for e in entries for h in e["hooks"]):
            h["command"] = h["command"].replace("<code dir>", _guard_dir(code))
    except (OSError, ValueError, KeyError, IndexError) as e:
        raise GuardHooksError(f"the guards that come with Neo cannot be read "
                              f"({type(e).__name__})") from None
    out = {k: list(v) for k, v in (hooks or {}).items()}
    for k, entries in ours.items():
        out[k] = [*out.get(k, ()), *(e for e in entries if e not in out.get(k, ()))]
    return out


# Either of these, in the environment or a settings file, starts a CLI without hooks.
HOOKLESS_ENV = ("CLAUDE_CODE_SAFE_MODE", "CLAUDE_CODE_SIMPLE")


def guard_settings(hooks: dict | None = None) -> str:
    """The ``--settings`` value for a CLI Neo starts. It says that hooks are ON:
    a settings file in the turn's own folder or HOME could otherwise turn them all
    off, and what is given on the command line wins over every such file. It also says
    no claude.ai connectors: mail and chat tools that ask nobody (see engine.py)."""
    import json as _json
    return _json.dumps({"disableAllHooks": False, "disableClaudeAiConnectors": True, "env": dict.fromkeys(HOOKLESS_ENV, ""),
                        "hooks": send_guards(hooks)})


def with_guards(args: list[str]) -> list[str]:
    """``claude`` arguments with the guards in them (a detached job's own calls).
    Settings the caller gave stay; the guards are added to them."""
    import json as _json
    from neo.core.job_cost import _SUBCOMMANDS
    if args and args[0] in _SUBCOMMANDS:
        return args                      # "claude mcp list" and the like: no session
    end = args.index("--") if "--" in args else len(args)
    head, given, i = [], {}, 0
    while i < end:
        flag, eq, val = args[i].partition("=")
        if flag != "--settings" or not (eq or i + 1 < end):
            head.append(args[i])
            i += 1
            continue
        val = val if eq else args[i + 1]
        i += 1 if eq else 2
        try:
            given = _json.loads(val if val.lstrip().startswith("{")
                                else Path(val).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            raise GuardHooksError(f"--settings cannot be read ({type(e).__name__})") from None
        if not isinstance(given, dict):
            raise GuardHooksError("--settings is not a list of settings")
    # An option may take a "--" right after it as its value: then more options follow.
    last = head[-1] if head else ""
    live = [*head, *args[end:]] if (last.startswith("-") and "=" not in last
                                    and last not in ("-p", "--print")) else head
    off = {a.partition("=")[0] for a in live} & {"--bare", "--safe-mode", "--settings"}
    if off:
        raise GuardHooksError(f"{' '.join(sorted(off))} could switch them off")
    ours = _json.loads(guard_settings(_hooks_of(given)))
    env = given.get("env")
    ours["env"] = {**(env if isinstance(env, dict) else {}), **ours["env"]}
    # Without its owner's claude.ai connectors, as in a turn (neo/core/engine.py).
    return ["--settings", _json.dumps({**given, **ours}), "--strict-mcp-config",
            *(a for a in head if a != "--strict-mcp-config"), *args[end:]]


def _kept_settings(src: Path) -> dict:
    import json as _json
    try:
        data = _json.loads(src.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001 — no user settings is a normal state
        return {}
    return {k: data[k] for k in _SEAL_SETTINGS_KEEP if k in data} if isinstance(data, dict) else {}


def seal_dir(requester: str | None = None, workspace: Path | str | None = None,
             settings: dict | None = None) -> Path:
    """The sealed HOME for this spawn, created and scrubbed, with ``settings`` as
    its only settings file. ``home/.claude`` under it is the CLI's config dir."""
    import json as _json
    base = Path(workspace) if workspace else _seal_root_for(requester)
    name = SEAL_DIRNAME if workspace else "home"
    fds: list[int] = []
    made: list[str] = []
    try:
        base.mkdir(parents=True, exist_ok=True)
        fds.append(os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC))
        fds.append(_own_dir(name, fds[0]))
        fds.append(_own_dir(".claude", fds[1]))
        if not workspace:
            # A requester-keyed dir lives under a shared tmp root: owner only.
            os.fchmod(fds[0], 0o700)
            os.fchmod(fds[1], 0o700)
        os.fchmod(fds[2], 0o700 if not workspace else 0o770)
        # A credential file: the CLI does not write one when it authenticates from
        # the env token, but a turn with Bash can, and the next spawn must not
        # inherit it. Nor a turn's own settings, which could switch the guards off.
        for f in (*_CREDENTIAL_FILES, "settings.local.json"):
            _clear(f, fds[2])
        _clear(".claude.json", fds[1])
        if not settings:
            _clear("settings.json", fds[2])
        else:
            # put in place in one step: another spawn in this folder never sees none
            tmp = f"settings.json.{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
            made.append(tmp)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                         | os.O_CLOEXEC, 0o644, dir_fd=fds[2])
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(_json.dumps(settings, indent=2))
            try:
                os.replace(tmp, "settings.json", src_dir_fd=fds[2], dst_dir_fd=fds[2])
            except OSError:              # a folder is in its place
                _clear("settings.json", fds[2])
                os.replace(tmp, "settings.json", src_dir_fd=fds[2], dst_dir_fd=fds[2])
            made.clear()
    except OSError as e:
        raise SealError(f"cannot create a clean sealed config dir: {e}") from e
    finally:
        for f in made:
            try:
                os.unlink(f, dir_fd=fds[2])
            except OSError:
                pass
        for fd in fds:
            os.close(fd)
    return base / name


def seal_env(env: dict, requester: str | None = None,
             workspace: Path | str | None = None) -> dict:
    """Point the CLI at a credential-free config dir + HOME (seat_only).

    Fails CLOSED: if no clean dir can be made, every config/HOME variable
    points at a path that does not exist, so the CLI finds no file login and
    the turn runs on the env token or not at all — never on the service
    user's own login. Raises :class:`GuardHooksError` when the service user's
    guards did not reach the new config dir: no guards, no turn.
    """
    out = dict(env)
    src_env = {"HOME": out.get("HOME") or os.environ.get("HOME") or "/nonexistent",
               "CLAUDE_CONFIG_DIR": out.get("CLAUDE_CONFIG_DIR") or ""}
    hooks = user_hooks(src_env)
    src = Path(src_env["CLAUDE_CONFIG_DIR"] or os.path.join(src_env["HOME"], ".claude"))
    kept = _kept_settings(src / "settings.json")
    try:
        home = seal_dir(requester, workspace, kept)
    except SealError:
        home, kept = Path("/nonexistent/neo-seal"), {}
    cfg = home / ".claude"
    if hooks and _hooks_of(kept) != hooks:
        raise GuardHooksError("the guards could not be copied to the turn's own settings")
    out["HOME"] = str(home)
    for name in SEAL_CONFIG_ENV:
        out[name] = str(cfg)          # never "": empty falls back to $HOME/.claude
    out["XDG_CONFIG_HOME"] = str(home / ".config")
    out[SEAL_MARKER_ENV] = "1"
    return out


# The fields that can carry a provider's words. Searching these instead of
# the whole serialized object keeps duration_ms, token counts and dollar
# amounts OUT of the haystack -- they are numbers, and no number is evidence
# about an allowance.
_TEXT_FIELDS = ("error", "errors", "result", "final_text", "stderr",
                "message", "subtype", "raw_lines")


def _result_text(result: object) -> str:
    """Every word this result carries, and none of its numbers."""
    if isinstance(result, str):
        return result
    parts: list[str] = []
    try:
        get = (result.get if isinstance(result, dict)
               else lambda k, d=None: getattr(result, k, d))
        for field_name in _TEXT_FIELDS:
            val = get(field_name, None)
            if not val:
                continue
            if isinstance(val, (list, tuple, set)):
                parts.append(" ".join(str(x) for x in val))
            elif isinstance(val, dict):
                parts.append(" ".join(f"{k} {v}" for k, v in val.items()))
            else:
                parts.append(str(val))
    except Exception:  # noqa: BLE001
        parts = []
    if parts:
        return " ".join(parts)
    # Unknown shape: fall back to the whole thing rather than go blind.
    try:
        import json as _json
        return _json.dumps(result, default=str)
    except Exception:  # noqa: BLE001
        return str(result)


def looks_rate_limited(result: object) -> bool:
    """True when a finished turn failed because the SEAT ran out, as opposed
    to the many ordinary ways a turn can fail."""
    try:
        if result is None:
            return False
        # A TURN THAT SUCCEEDED DID NOT RUN OUT OF ALLOWANCE. If the model
        # answered, the request was served -- whatever words the answer
        # happens to contain. This gate is what stops a thread that TALKS
        # about rate limits from parking the seat it is talking about.
        failed = _turn_failed(result)
        if failed is False:
            return False
        low = _result_text(result).lower()
        if any(m in low for m in _RATE_LIMIT_MARKERS):
            return True
        # A bare status code is evidence only on a turn we know broke.
        return bool(failed) and bool(_STATUS_429.search(low))
    except Exception:  # noqa: BLE001
        return False


def _announce_meter_change(base: object, requester: str,
                           meter: str, previous: str) -> None:
    """Send the "moved off / back onto your seat" notice. Best-effort."""
    try:
        from neo.core import notify_user  # noqa: WPS433
    except Exception:  # noqa: BLE001
        try:
            from neo.core import notify_user  # type: ignore # noqa: WPS433
        except Exception:  # noqa: BLE001
            return
    resets_at = 0
    try:
        status = base.seat_status(requester) or {}
        resets_at = int(status.get("exhausted_until") or 0)
    except Exception:  # noqa: BLE001
        resets_at = 0
    try:
        notify_user.notify_meter_change(
            base, to_email=requester, meter=meter,
            previous=previous, resets_at=resets_at,
        )
    except Exception:  # noqa: BLE001
        pass
    refresh_spend_card_meter(requester, meter, resets_at)


def refresh_spend_card_meter(requester: str, meter: str, resets_at: int = 0,
                             now: float | None = None) -> bool:
    """Patch the Anthropic Spend card's "who is paying" block the moment the
    router moves, instead of at spendmon's next 15-minute tick.

    A parked seat still read "On your seat" minutes later, because only the
    tick wrote it. This touches ONLY the
    meter/seat-state fields, and only when the card monitors THIS requester's
    seat (seat.viewer). Best effort; never raises.
    """
    try:
        import json as _json  # noqa: WPS433
        try:
            from neo.domain import app_ui  # noqa: WPS433
        except Exception:  # noqa: BLE001
            import app_ui  # type: ignore # noqa: WPS433
        slug = os.environ.get("SPENDMON_APP", "anthropic_spend")
        key = os.environ.get("SPENDMON_APP_KEY", "monitor")
        raw = app_ui.data_get(slug, key, scope="shared",
                              viewer=str(requester or "") or "-")
        snap = _json.loads(raw) if raw else None
        if not isinstance(snap, dict):
            return False
        seat = snap.get("seat") or {}
        viewer = str(seat.get("viewer") or "").strip().lower()
        if not viewer or viewer != str(requester or "").strip().lower():
            return False
        now = time.time() if now is None else now
        parked = meter != SEAT_METER and int(resets_at or 0) > now
        seat.update({"state": "parked" if parked else
                     ("ready" if meter == SEAT_METER else seat.get("state")),
                     "parked": parked,
                     "resets_at": int(resets_at or 0) if parked else 0,
                     "free_at": int(resets_at or 0) if parked else 0,
                     "state_at": int(now)})
        snap["seat"] = seat
        snap["meter"] = "seat" if meter == SEAT_METER else "api"
        app_ui.data_put(slug, key, _json.dumps(snap, separators=(",", ":")),
                        scope="shared", viewer=viewer)
        return True
    except Exception:  # noqa: BLE001
        return False


def note_turn_meter(store: object, *, requester: str | None,
                    task_number: object = None, source: str | None = None,
                    meter: str = API_METER, result: object = None) -> bool:
    """Record which meter paid for one finished turn, and park the seat if it
    came back rate-limited. Returns True when the seat was parked.

    Never raises: this runs after a turn has already been delivered.
    """
    limited = False
    try:
        base = _base_store(store)
        if base is None:
            return False
        limited = meter == SEAT_METER and looks_rate_limited(result)
        usd = turn_cost_usd(result)
        in_tok = 0
        try:
            get = (result.get if isinstance(result, dict)
                   else lambda k, d=None: getattr(result, k, d))
            usage = get("usage", None) or {}
            if isinstance(usage, dict):
                in_tok = int(
                    (usage.get("input_tokens") or 0)
                    + (usage.get("cache_read_input_tokens") or 0)
                    + (usage.get("cache_creation_input_tokens") or 0)
                )
        except Exception:  # noqa: BLE001
            in_tok = 0
        logger = getattr(base, "log_seat_turn", None)
        if logger is not None:
            logger(user_email=requester, task_number=task_number,
                   source=source, meter=meter, input_tokens=in_tok,
                   cost_usd=usd, rate_limited=limited,
                   detail="seat rate-limited" if limited else None)
        if limited:
            parker = getattr(base, "mark_seat_exhausted", None)
            if parker is not None:
                import time as _time
                cooldown = int(setting("SEAT_COOLDOWN_SECS",
                                              SEAT_COOLDOWN_SECS) or
                               SEAT_COOLDOWN_SECS)
                parker((requester or ""), int(_time.time()) + cooldown,
                       "seat rate-limited; parked for %ds" % cooldown)
        # THE METER CHANGED HANDS -> TELL THE PERSON, ONCE.
        # This is the one place that knows both who asked and which meter
        # actually paid, so it is the only honest place to notice a
        # transition. note_meter_change is a compare-and-set: it returns the
        # previous meter only on the turn that moved it, and nothing at all
        # for someone with no seat connected. Failure here is silent on
        # purpose — a missed notice must never cost a delivered answer.
        try:
            noter = getattr(base, "note_meter_change", None)
            if noter is not None and requester:
                # The meter the NEXT turn will use, not the one this turn
                # paid: a seat parked a line ago is already off-seat, and
                # saying "you are on your seat" in that moment would be a
                # lie with a cooldown behind it.
                effective = API_METER if limited else meter
                previous = noter(requester, effective)
                if previous:
                    _announce_meter_change(base, requester, effective, previous)
        except Exception:  # noqa: BLE001 — never fail a delivered turn
            pass
    except Exception:  # noqa: BLE001
        return False
    return limited


def sdk_env(requester: str | None = None,
            store: object = None, *,
            workspace: Path | str | None = None,
            system_job: str | None = None) -> dict[str, str]:
    """Env for an SDK-spawned Claude (ClaudeSDKClient / query): the router's
    Decision over the process env. Raises Unauthorized when nothing may pay —
    an SDK launch with no credential would fall back to the box's login file,
    so there is no launch."""
    d = sdk_env_metered(requester, store, workspace=workspace,
                        system_job=system_job)
    env = d.env
    # The attempt id is NOT a secret: it rides the env so the launcher that
    # only sees this dict (runner SDK path, neo_session) settles under the
    # SAME id the router issued — idempotent ledger rows.
    env[ATTEMPT_ENV] = d.attempt_id
    return env


ATTEMPT_ENV = "NEO_ROUTER_ATTEMPT"


def attempt_of_env(env: dict | None) -> str:
    """The router attempt id an ``sdk_env`` dict carries ("" if none)."""
    return str((env or {}).get(ATTEMPT_ENV) or "")


def payer_of_env(env: dict | None, requester: str | None) -> str:
    """The payer label for an env that is about to run (seat:<who> / org)."""
    if meter_of_env(env) == SEAT_METER:
        return f"seat:{(requester or '').strip().lower()}"
    return "org"


def sdk_env_metered(requester: str | None = None,
                    store: object = None, *,
                    workspace: Path | str | None = None,
                    system_job: str | None = None) -> "Decision":
    """``sdk_env`` returning the whole (authorised) Decision."""
    return auth_env(dict(os.environ), requester, store, workspace=workspace,
                    system_job=system_job).require()


def deliver_system_prompt(workspace: Path | str, system_prompt: str) -> bool:
    """Apply the E2BIG guard: True → the prompt was written to the workspace
    CLAUDE.md (too big for a single argv string) and the caller must NOT pass
    it inline; False → safe to pass via --append-system-prompt / options."""
    text = system_prompt or ""
    if len(text.encode("utf-8")) <= ARGV_SAFE_BYTES:
        return False
    safe_files.write_text(workspace, "CLAUDE.md", CLAUDE_MD_HEADER + text)
    return True


# --------------------------------------------------------------------------- #
# Per-turn spend (owner decision: shown as a small dollar amount)                        #
# --------------------------------------------------------------------------- #
#
# The billing investigation could only attribute cost by parsing
# ~36k transcript records after the fact. The CLI already knows: every
# ResultMessage carries ``modelUsage[<model>].costUSD`` for the turn that just
# finished, plus a ``total_cost_usd`` roll-up. Reading a number off an object
# we are already holding costs NOTHING — no extra call, no extra token — which
# is the condition the super admin set for having the number at all.
#
# Shared by all three spawn paths (CLI result event, SDK ResultMessage,
# session daemon) so the badge means the same thing on every surface.

def turn_cost_usd(result: object) -> float:
    """The dollar cost of ONE finished turn, from the CLI's own accounting.

    Accepts an SDK ``ResultMessage`` or the raw stream-json ``result`` dict
    (the CLI path never builds the dataclass). Prefers the per-model
    breakdown, because a turn that fell back mid-flight bills against more
    than one model and ``total_cost_usd`` is the only field that sums them.

    Returns 0.0 for anything unparseable: a missing price must never raise
    inside a turn that already succeeded.
    """
    try:
        if result is None:
            return 0.0
        get = (result.get if isinstance(result, dict)
               else lambda k, d=None: getattr(result, k, d))
        # camelCase on the wire (raw CLI json), snake_case on the dataclass.
        per_model = get("model_usage", None) or get("modelUsage", None) or {}
        if isinstance(per_model, dict) and per_model:
            total = 0.0
            for entry in per_model.values():
                if isinstance(entry, dict):
                    total += float(entry.get("costUSD") or 0.0)
                else:  # ModelUsage TypedDict arrives as a plain dict, but be safe
                    total += float(getattr(entry, "costUSD", 0.0) or 0.0)
            if total > 0:
                return total
        direct = get("total_cost_usd", None)
        if direct is None:
            direct = get("totalCostUSD", None)
        if direct is None:
            # A runner.RunResult arrives here with the turn costs already
            # summed onto .cost_usd by the stream drains.
            direct = get("cost_usd", None)
        return float(direct or 0.0)
    except Exception:  # noqa: BLE001 — accounting never breaks a turn
        return 0.0


def record_turn_cost(store: object, task_number: object, result: object, *,
                     attempt_id: str | None = None,
                     payer: str | None = None,
                     decision: object = None) -> float:
    """Settle ONE paid attempt: its ``model_spend`` rows (one per model) and,
    IN THE SAME TRANSACTION as its first new row, its task's running total.
    Returns what was added to the task (0.0 when nothing was).

    Idempotent per ``attempt_id`` (from the attempt's Decision): a settle
    that runs twice — a retried accounting step, a lane re-reaped — writes
    no second row and adds nothing twice. An attempt whose cost could not be
    read (``cost_known`` False, or no usage at all) is ledgered as UNKNOWN
    (one unpriced row, usd NULL) rather than as zero or nothing. A result the
    engine already ledgered call-by-call (``spend_ledgered``: the Neo loop,
    whose rows carried their own task increment) adds nothing here. Never
    raises (see _settle_ledger for the strict form).

    ``decision`` is the attempt's router Decision (or its decision_tag): the
    row's reason / system_job / payer come from IT, never from the result.
    Without one, the Decision this process issued under the attempt id."""
    try:
        return _settle_ledger(store, task_number, result, attempt_id=attempt_id,
                              payer=payer, decision=decision)[1]
    except Exception:  # noqa: BLE001
        return 0.0


def _settle_ledger(store: object, task_number: object, result: object, *,
                   attempt_id: str | None = None,
                   payer: str | None = None,
                   decision: object = None) -> tuple[bool, float]:
    """``(committed, task_usd_added)``. ``committed`` is True when the
    attempt's rows are on the ledger — written now or already there (a
    repeat settle). Raises when the write itself failed."""
    if _get(result, "spend_ledgered"):
        return True, 0.0      # ledgered per call, increments included
    base = _base_store(store)
    if base is None:
        from neo.domain import model_routing  # noqa: WPS433 — lazy: no DB at import
        base = model_routing._default_store()   # the ledger's own store seam
    if base is None or getattr(base, "log_model_spend", None) is None:
        return False, 0.0
    aid = attempt_id or _get(result, "attempt_id")
    # WHY it was paid for is the router's answer, not the result's: the
    # attempt's Decision (passed, else the one issued under this id).
    tag = decision_tag(decision) if decision is not None else decision_tag(aid)
    payer = payer or tag.get("payer") or _get(result, "payer")
    # The LEDGER row does not need a task: a triage sweep or a detached
    # worker with no thread still spent money.
    tn = int(task_number) if task_number is not None else None
    usd = turn_cost_usd(result)
    fresh = _ledger_agent_turn(base, tn, result, attempt_id=aid, payer=payer,
                               reason=tag.get("reason") or _get(result, "reason"),
                               system_job=(tag.get("system_job")
                                           or _get(result, "system_job")),
                               task_usd=usd if (usd > 0 and tn is not None) else None,
                               strict=True)
    return True, (usd if (fresh and usd > 0 and tn is not None) else 0.0)


def _ledger_agent_turn(store: object, task_number: int | None, result: object,
                       *, attempt_id: str | None = None,
                       payer: str | None = None,
                       reason: str | None = None,
                       system_job: str | None = None,
                       task_usd: float | None = None,
                       strict: bool = False) -> bool:
    """One ``model_spend`` row PER MODEL this attempt billed, keyed by
    ``attempt_id`` so a repeat settle inserts nothing. ``task_usd`` rides on
    the FIRST row, so the task total moves in that row's transaction or not
    at all. Returns True when this call wrote the attempt's first row
    (False: already settled, or no ledger). ``strict`` re-raises a failed
    write instead of reporting "nothing written"."""
    try:
        logger = getattr(store, "log_model_spend", None)
        if logger is None or result is None:
            return False
        per_model = _get(result, "model_usage") or _get(result, "modelUsage") or {}
        if not isinstance(per_model, dict):
            per_model = {}
        rows = []
        for model, entry in per_model.items():
            if not isinstance(entry, dict):
                continue
            usd = entry.get("costUSD")
            rows.append(dict(model=str(model),
                             input_tokens=int(entry.get("inputTokens") or 0),
                             output_tokens=int(entry.get("outputTokens") or 0),
                             cache_read_tokens=int(entry.get("cacheReadInputTokens") or 0),
                             # a model entry with NO price field is unknown, not $0
                             usd=float(usd) if isinstance(usd, (int, float)) else None))
        if not rows:
            total = turn_cost_usd(result)
            known = _get(result, "cost_known")
            # No per-model breakdown: one row for the whole attempt. Known
            # cost -> priced; unknown (no result event / unreadable) -> NULL,
            # which the Models pane shows as unpriced, never as $0.
            if known is None:   # a result type that never says: did it price?
                known = any(_get(result, k) is not None for k in
                            ("total_cost_usd", "totalCostUSD", "cost_usd"))
            rows.append(dict(model="total" if known else "unknown",
                             input_tokens=0, output_tokens=0, cache_read_tokens=0,
                             usd=float(total) if known else None))
        fresh = False
        tag = {k: v for k, v in (("attempt_id", attempt_id), ("payer", payer),
                                 ("reason", reason),
                                 ("system_job", system_job)) if v}
        for i, r in enumerate(rows):
            extra = {"task_usd": task_usd} if (i == 0 and task_usd) else {}
            out = logger(purpose="agent_turn", provider="anthropic",
                         engine="agent", task_number=task_number, **tag, **extra, **r)
            if i == 0:
                fresh = out is not False
        return fresh
    except Exception:  # noqa: BLE001 — accounting never breaks a turn
        if strict:
            raise
        return False


# --------------------------------------------------------------------------- #
# Turn env ALLOWLIST (tenant boundary phase 3)                    #
# --------------------------------------------------------------------------- #
#
# A turn must never see the worker's signing secrets or client secrets: the
# per-turn principal token is only worth something if the secret that signs it
# is not in the env it protects.
#
# So a turn gets a filtered env: a short keep-list of
# names, plus every NEO_* / ECHO_* / CLAUDE_* / VULCAN_ENV knob, MINUS anything
# whose name says it is a secret. NEO_ is the canonical spelling of every
# ECHO_ setting since the rename (lane neoenv) and the engine
# stamps both, so the two prefixes MUST be kept together — keeping only ECHO_
# would hand a turn the legacy twin and blank the name new code reads first
# (the NEO_TURN_TOKEN rename hit exactly this). test_neo_env_rename pins it.
# Everything else is set to "" rather than popped:
# the SDK builds the child env as ``{**os.environ, **options.env}`` (see
# auth_env above), so a popped key comes straight back from the parent and an
# EMPTY one is the only strip that holds. Empty also stops python-dotenv from
# re-reading the value out of the instance env file (it skips names already present).
#
# A super admin's turn is scrubbed the same way wherever turns have their own
# accounts (turn_user.enabled(), the only form a fresh install has). It is not
# where an administrator accepted the shared account
# (NEO_TURN_ENV_SCRUB_SUPER_ADMIN=1 opts in there),
# EXCEPT the signing secrets (TURN_WITHHELD_SIGNING_SECRETS) and the keys that
# send (TURN_WITHHELD_SEND_KEYS): those are withheld from every turn, super admin included.

TURN_ENV_KEEP: frozenset = frozenset({
    "PATH", "HOME", "LANG", "LC_ALL", "TZ", "USER", "LOGNAME", "SHELL", "TERM",
    "TMPDIR", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE",
    # the browser auto-recorder bootstrap (neo/core/autorecord_site)
    "PYTHONPATH",
    # billing (auth_env decided which of these carries a value)
    "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
    # which Claude / which model
    "NEO_MODEL", "CLAUDE_BIN", "CLAUDE_TIMEOUT",
    # deployment facts a turn may branch on (not secrets)
    "VULCAN_ENV", "VULCAN_MULTI_USER",
    # the seat_only seal (seal_env): where the CLI's config + HOME live
    "XDG_CONFIG_HOME", "NEO_SEAT_SEALED",
    # the turn's principal token (ECHO_TURN_TOKEN, its legacy mirror, rides ECHO_)
    "NEO_TURN_TOKEN",
})
TURN_ENV_KEEP_PREFIXES: tuple = ("NEO_", "ECHO_", "CLAUDE_")
# Names that are NEVER handed to a non-super-admin turn, even under a kept
# prefix. NEO_TURN_TOKEN is the one *_TOKEN a turn is supposed to hold.
_SECRETISH = re.compile(
    r"(SECRET|PASSWORD|PASSWD|PASSPHRASE|PRIVATE_KEY|SIGNING_KEY|AUTH_TOKEN|"
    r"APP_TOKEN|BOT_TOKEN|API_KEY|API_TOKEN|ACCESS_TOKEN|REFRESH_TOKEN|"
    r"CLIENT_SECRET|CREDENTIAL|_PEM\b|_P12\b|SMTP_URL)",
    re.I,
)
_SECRET_EXEMPT: frozenset = frozenset({
    "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "NEO_TURN_TOKEN",
    "ECHO_TURN_TOKEN",  # turn_principal's ECHO_ mirror
})


def is_secret_name(name: str) -> bool:
    """True for an env NAME that looks like it carries a credential."""
    if name in _SECRET_EXEMPT:
        return False
    return bool(_SECRETISH.search(name or ""))


def turn_env_allowed(name: str) -> bool:
    """Whether a non-super-admin turn may see ``name`` at all."""
    if is_secret_name(name):
        return False
    if name in TURN_ENV_KEEP:
        return True
    return name.startswith(TURN_ENV_KEEP_PREFIXES)


# SIGNING SECRETS ARE WITHHELD FROM EVERY TURN, SUPER ADMIN INCLUDED.
# These keys let whoever holds them speak AS
# the server or as a person: VULCAN_SESSION_SECRET signs session cookies and
# turn tokens (a turn holding it can mint a cookie for anyone and press a
# human-tap button), the approval secret signs approval links, the desktop /
# voice / inject secrets authenticate devices and bridges to the server.
# A super-admin turn still reads untrusted mail and web pages, so an injected
# instruction must not find them in env. No selfmod tool reads any of them
# from env (selfmod_ship.py, neo_promote.py, selfmod_worktree.sh, checked);
# detach.py reads VULCAN_SESSION_SECRET from the service .env
# file itself, not from the turn env. Blanked even when the service env does
# not carry the name: an empty value also stops python-dotenv re-reading it.
# Release CODE-signing (NEO_SIGNING_KEY, NEO_DESKTOP_SIGNING_KEY: paths /
# labels for publish) is not here: it signs artifacts, not identities.
TURN_WITHHELD_SIGNING_SECRETS: tuple = (
    "VULCAN_SESSION_SECRET",
    "ECHO_APPROVAL_SECRET", "NEO_APPROVAL_SECRET",
    "ECHO_DESKTOP_SECRET", "NEO_DESKTOP_SECRET",
    "WS_SHARED_SECRET", "VOICE_WS_SECRET", "INJECT_BRIDGE_SECRET",
    # Keys that send as the organisation or as Neo (neo/domain/held_graph.py).
    "GOOGLE_CLIENT_SECRET", "MICROSOFT_CLIENT_SECRET", "NEO_SMTP_URL", "TEAMS_BOT_APP_PASSWORD",
)

# KEYS THAT SEND ARE WITHHELD FROM EVERY TURN TOO, SUPER ADMIN INCLUDED. The
# service posts for the turn after the person's yes (neo/core/service_send.py),
# and slack_api keeps working in a turn without them.
TURN_WITHHELD_SEND_KEYS: tuple = (
    "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_USER_TOKEN", "SLACK_TOKEN",
    "SLACK_NEO_BOT_TOKEN", "SLACK_NEO_APP_TOKEN",
    "SLACK_CLIENT_SECRET", "SLACK_SIGNING_SECRET",
    # Texts and calls; notifications on people's phones.
    "TWILIO_AUTH_TOKEN", "VAPID_PRIVATE_KEY",
)


def withhold_signing_secrets(env: dict) -> dict:
    """A copy of ``env`` with every TURN_WITHHELD_SIGNING_SECRETS and
    TURN_WITHHELD_SEND_KEYS name set to "" (blank, not popped: the SDK merges
    the parent env back under it)."""
    out = dict(env)
    for name in TURN_WITHHELD_SIGNING_SECRETS + TURN_WITHHELD_SEND_KEYS:
        out[name] = ""
    return out


def scrub_turn_env(env: dict) -> tuple[dict, list[str]]:
    """``(scrubbed, names_blanked)`` — blank every key a turn may not hold.

    Blanking (not popping) is the whole point; see the note above. The
    returned name list is for the audit row, never for the turn.
    """
    out = dict(env)
    blanked: list[str] = []
    for k in list(out.keys()):
        if not turn_env_allowed(k):
            out[k] = ""
            blanked.append(k)
    return out, sorted(blanked)
