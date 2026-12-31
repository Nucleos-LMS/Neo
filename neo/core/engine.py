"""The dispatch seam — ONE place decides how a turn runs (E2 B6.5 build).

Until this module, the decision "which model, which backend, which options"
lived in three places that did not agree:

  * ``neo/core/runner.py`` checked ``providers.is_external`` in its dispatch
    and built ``ClaudeAgentOptions`` in ``_build_sdk_options`` — so Slack and
    email turns could route to an external model;
  * ``neo/web/neo_session.py`` kept its OWN hand-mirrored copy of the option
    builder and never consulted providers at all — so a web task pinned to
    GPT handed the id straight to the Claude SDK, which rejects it;
  * ``neo/web/routes/tasks.py``'s fallback executor passed no ``model`` to the
    runner at all, so even the subprocess path could not reach a provider.

That is why "multi-model" was true on Slack/email and dead on web (E4.1).
Now every caller asks :func:`decide` and builds options through
:func:`build_claude_options`; ``neo_session`` keeps only the warm resumable
CLAUDE client and declines external models, whose turns fall through to the
legacy dispatch — which routes them to ``providers.run_external``.

The decision is BY CAPABILITY, not by surface: an external model is one
``providers.provider_for`` recognises; everything else is a Claude model and
picks the SDK or CLI backend exactly as before (``RUNNER_BACKEND``, default
sdk). Nothing here knows what channel it is serving.
"""
from __future__ import annotations

import json
import logging
import os
from neo.core.config import env_pair, pop_env, setting, stamp_env, stamp_env_default
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger("neo.core.engine")

# Backend names — compared by identity at every call site, so they live here
# rather than as naked string literals in three modules.
EXTERNAL = "external"  # providers.run_external (OpenAI/Groq/Gemini-compatible)
SDK = "sdk"            # claude_agent_sdk in-process query
CLI = "cli"            # legacy claude subprocess


@dataclass(frozen=True)
class Decision:
    """How one turn should run. ``provider`` is set only for EXTERNAL."""
    backend: str
    model: Optional[str]
    provider: Optional[str] = None


# Per-thread runtime override. The cutover made Neo's loop the
# default everywhere; two days of org-wide use surfaced enough gaps (no image
# input, no compaction, slower, fast-lane misreads) that the owner reversed
# the default ("Roll it back as option but not default
# for everyone including me"). The tasks.runtime column holds the override;
# NULL/"" now means the Claude Code harness — the default for every new AND
# existing thread, because absent-means-default needs no backfill. RUNTIME_NEO
# is the per-thread OPT-IN to Neo's loop; RUNTIME_CLAUDE_CODE is kept as an
# accepted stored value (rows written during the cutover window) and now
# means the same as the default.
RUNTIME_NEO = "neo"
RUNTIME_CLAUDE_CODE = "claude_code"
RUNTIMES = ("", RUNTIME_NEO, RUNTIME_CLAUDE_CODE)  # everything a task may store


def _claude_code_fallback() -> bool:
    """Break-glass: ``ECHO_CLAUDE_CODE_FALLBACK=1`` on a unit forces the
    Claude Code (SDK/CLI) backends even on a thread pinned to Neo's loop.
    An env var, never a setting — operator recovery when the provider path
    is stranded, not a toggle anyone can quietly flip."""
    return setting("CLAUDE_CODE_FALLBACK", "").strip().lower() in (
        "1", "true", "yes", "on")


def decide(
    model: Optional[str] = None,
    *,
    backend: Optional[str] = None,
    runtime: Optional[str] = None,
) -> Decision:
    """The model/backend decision, in one place.

    An external model id ALWAYS wins over any requested Claude backend — a
    GPT id handed to the Claude SDK (or CLI) is rejected on its first turn,
    so routing it anywhere but the provider path is a guaranteed failure.

    THE DEFAULT IS CLAUDE CODE AGAIN (owner decision): a Claude
    model — the default included — runs on the SDK/CLI harness unless the
    thread's ``runtime`` column opts into Neo's loop (``RUNTIME_NEO``). On
    that opt-in the id keeps its meaning (same model, same billing;
    providers strips the ``neo/`` routing prefix on the wire), only the
    harness changes. :func:`_claude_code_fallback` overrides even the
    opt-in — operator recovery wins. Callers pass the task row's
    ``runtime`` column; ``backend``/``RUNNER_BACKEND`` matter only on the
    SDK/CLI branch.
    """
    from neo.core import providers  # lazy: providers imports RunResult from runner

    m = (model or "").strip()
    prov = providers.provider_for(m)
    if prov is not None:
        return Decision(backend=EXTERNAL, model=m, provider=prov)
    if not m:
        # Resolve the default the way the Claude backends would (per-task
        # pin is already in ``model``; this is route > env > tier default),
        # THEN route it: a route that names an external model goes straight
        # to its own provider no matter what the runtime column says.
        from neo.core import spawn_options  # noqa: WPS433 — lazy, same as providers
        m = spawn_options.resolve_model(None)
        prov = providers.provider_for(m)
        if prov is not None:
            return Decision(backend=EXTERNAL, model=m, provider=prov)
    # Per-thread opt-in: runtime="neo" routes THIS thread's Claude turns
    # through Neo's own loop via the provider path. Anything else — NULL/"",
    # or the cutover-era "claude_code" rows — is the default Claude Code
    # harness.
    if (runtime or "").strip().lower() == RUNTIME_NEO and not _claude_code_fallback():
        neo_model = providers.NEO_CLAUDE_PREFIX + m
        return Decision(backend=EXTERNAL, model=neo_model, provider="anthropic")
    effective = (backend or os.environ.get("RUNNER_BACKEND", "sdk")).strip().lower()
    return Decision(backend=SDK if effective == "sdk" else CLI, model=model)


def _spawn_options():
    """THE spawn policy module, with the code root guaranteed on sys.path."""
    import sys as _sys
    root = str(Path(__file__).resolve().parent.parent.parent)
    if root not in _sys.path:
        _sys.path.insert(0, root)
    from neo.core import spawn_options  # noqa: WPS433
    return spawn_options


def stamp_turn_principal(env: dict, task_number: Optional[int],
                         requester: Optional[str]) -> dict:
    """Put this turn's PRINCIPAL TOKEN (NEO_TURN_TOKEN) into ``env``.

    The per-turn principal token is the host's proof of which
    task and which requester this turn is. The loopback endpoints and the
    in-turn store CLI read identity from it, never from what the model
    claims. EVERY spawn shape must carry it: the SDK/session shape gets it
    from :func:`_turn_env`, and the legacy CLI one-shot (runner.run_claude,
    the neo_worker fallback) calls this directly. Previously, the CLI
    shape did not, so a turn that fell back to it ran tokenless: the
    automatic "secret saved, continue" turn after a SECRET_CARD in an earlier task
    got /api/vault -> unauthenticated and pane_status -> "no turn token".
    A resume mints a fresh one. The signing secret never enters env.
    """
    env = dict(env)
    who = (requester or "").strip().lower()
    try:
        from neo.core import turn_principal as _tp  # noqa: WPS433
        if task_number:
            env[_tp.ENV] = env[_tp.LEGACY_ENV] = _tp.mint(int(task_number), who or None)
        else:
            env.pop(_tp.ENV, None)
            env.pop(_tp.LEGACY_ENV, None)
    except Exception:  # noqa: BLE001 — a token failure must not fail the turn
        # ...but it must not be SILENT: a tokenless turn cannot reach its own
        # store or the loopback APIs, and an earlier task spawned
        # without one and nothing anywhere said why.
        log.warning("turn token mint failed for task %s; turn runs without "
                    "NEO_TURN_TOKEN", task_number, exc_info=True)
        env.pop("NEO_TURN_TOKEN", None)
        env.pop("ECHO_TURN_TOKEN", None)
    return env


NEO_BIN_DIR = str(Path(__file__).resolve().parents[2] / "bin")


def with_neo_bin(env: dict) -> dict:
    """``env`` with this tree's ``bin/`` (the ``neo`` command) first on PATH.

    The SDK merges the parent env under ``env``, so an absent PATH means the
    service's own; start from that rather than replacing it."""
    cur = env.get("PATH") or os.environ.get("PATH") or os.defpath
    parts = [p for p in cur.split(os.pathsep) if p and p != NEO_BIN_DIR]
    return {**env, "PATH": os.pathsep.join([NEO_BIN_DIR, *parts])}


def _turn_env(
    *,
    requester: Optional[str],
    store: Any,
    task_number: Optional[int],
    workspace: Optional[Path | str] = None,
    system_job: Optional[str] = None,
    refused_ok: bool = False,
) -> dict:
    """The environment a Claude turn runs with — one builder for both the
    one-shot (runner) and persistent (session) shapes.

    ``sdk_env`` owns auth (seat vs org key, OAuth-token stripping);
    ``NEO_TASK_NUMBER`` (+ its ``ECHO_`` mirror) tells wrappers WHICH thread they act for (cwd is not
    the signal — every documented snippet opens with ``cd <code dir>``);
    the requester variable tells them WHO (connections.current_principal
    reads it back). A turn with no resolved requester UNSETS the variable
    rather than guessing, so one person's turn never leaks its principal
    into the next — same contract as runner._with_requester, which now
    delegates here.
    """
    # THE ROUTER decides who pays. Raises spawn_options.Unauthorized when
    # nobody may (unknown principal, store outage, no key): no env, no launch.
    #
    # ``refused_ok`` (non-Claude tool env only): when the
    # router refuses, build the SAME turn env over a credential-free base
    # instead of raising, so the principal stamp and the allowlist scrub
    # below still run. Its caller resolves its own provider key separately.
    try:
        env = _spawn_options().sdk_env(requester, store, workspace=workspace,
                                       system_job=system_job)
    except _spawn_options().Unauthorized:
        if not refused_ok:
            raise
        env = _spawn_options().credential_free_env(os.environ)
    if task_number:
        # MIRROR(neoenv): NEO_ canonical + ECHO_ twin for pre-rename readers
        env = {**env, **env_pair("TASK_NUMBER", str(int(task_number)))}
    who = (requester or "").strip().lower()
    env = dict(env)
    if who:
        stamp_env(env, "REQUESTER", who)  # MIRROR(neoenv)
    else:
        pop_env(env, "REQUESTER")
    env = stamp_turn_principal(env, task_number, who or None)
    # AUTO-RECORD EVERY REMOTE BROWSER RUN: the
    # live player card used to exist only when the model built a
    # BrowserRecorder, so most runs had none. autorecord_site/ holds a
    # sitecustomize that every python the turn starts imports; it patches
    # Playwright so the driven page streams into a card in THIS thread.
    # NEO_AUTORECORD=0 (legacy ECHO_AUTORECORD=0) disables.
    try:
        if setting("AUTORECORD", "1") != "0" and workspace:
            _site = str(Path(__file__).resolve().parent / "autorecord_site")
            _root = str(Path(__file__).resolve().parents[2])
            _pp = env.get("PYTHONPATH") or os.environ.get("PYTHONPATH") or ""
            if _site not in _pp.split(os.pathsep):
                env["PYTHONPATH"] = os.pathsep.join(p for p in (_site, _pp) if p)
            env["NEO_AUTORECORD_ROOT"] = env["ECHO_AUTORECORD_ROOT"] = _root  # MIRROR(neoenv)
            env["NEO_AUTORECORD_DIR"] = env["ECHO_AUTORECORD_DIR"] = str(Path(workspace) / "attachments")  # MIRROR(neoenv)
    except Exception:  # noqa: BLE001 — a recorder must never fail a turn
        log.warning("autorecord env not set", exc_info=True)
    # `neo` ON PATH: prompts spell Neo's own tools as
    # `neo store search ...` (tools/neo_cli.py) so the live status line stops
    # showing interpreter + repo paths. Put this tree's bin/ first so that
    # works with no root step (/usr/local/bin/neo is optional). PATH is on
    # the turn-env keep-list; tools/turn_exec.sh re-adds it after sudo.
    env = with_neo_bin(env)
    # Where the in-turn store CLI reads from once the turn cannot open the
    # database file itself (phase 3): the web app's loopback, token-authenticated.
    stamp_env_default(env, "TURN_STORE_URL", setting(  # MIRROR(neoenv)
        "TURN_STORE_URL",
        f"http://127.0.0.1:{os.environ.get('VULCAN_PORT', '8443')}/internal/turn/store"))
    # ALLOWLIST: a turn
    # gets the keep-list only; every other name — the session secret that
    # signs the token above, the Slack surface token, every client secret — is
    # BLANKED (not popped: the SDK merges the parent env back under this one).
    # Super admins keep the full env only where turns share the service's account.
    # Signing secrets go from EVERY turn's env, super admin and system job
    # included: see spawn_options.TURN_WITHHELD_SIGNING_SECRETS.
    env = _spawn_options().withhold_signing_secrets(env)
    if not _unrestricted(who, store, system_job):
        so = _spawn_options()
        env, blanked = so.scrub_turn_env(env)
        if blanked and store is not None:
            # The row is capped at 1000 chars and a unit's env can run to
            # hundreds of names: the secret-looking ones go FIRST so the audit
            # always shows what mattered, then whatever else fits.
            secrets = [n for n in blanked if so.is_secret_name(n)]
            rest = [n for n in blanked if n not in secrets]
            detail = f"{len(blanked)} blanked; secrets: {','.join(secrets)}; other: {','.join(rest)}"
            try:
                store.log_turn_audit("turn_env_scrubbed", task_number=task_number,
                                     requester=who or None, detail=detail[:1000])
            except Exception:  # noqa: BLE001 — never fails a turn
                pass
    return env


def _is_system_job(requester: Optional[str], system_job: Optional[str]) -> bool:
    """The INTERNAL sentinel for a turn no person asked for.

    True only when there is NO requester AND ``system_job`` names an entry
    in ``spawn_options.SYSTEM_JOBS``. Channels never pass ``system_job`` —
    only in-process callers (triage, promote gate, swarm review, bug
    dispatch) do, and the router refuses any name outside that table — so
    an empty identity arriving from Slack/web/email can never reach this.
    A requester always wins: a person's turn is judged as that person."""
    if (requester or "").strip() or not system_job:
        return False
    try:
        return system_job in _spawn_options().SYSTEM_JOBS
    except Exception:  # noqa: BLE001 — undecidable → not a system job
        return False


def _unrestricted(requester: Optional[str], store: Any,
                  system_job: Optional[str] = None) -> bool:
    """Full env: a super admin or a named system job, and only where an
    administrator accepted that turns share the service's account. A turn with
    its own account gets the keep-list, whoever asked (neo/core/turn_user.py)."""
    from neo.core import turn_user
    if turn_user.enabled():
        return False
    return _is_system_job(requester, system_job) or _is_super_admin(requester, store)


def _is_super_admin(requester: Optional[str], store: Any) -> bool:
    """Super admin per workspace_guard's rule: no identity or an unknown email
    → NOT (fail closed — no identity used to mean "primary user,
    unrestricted"). Any failure to decide is "not" — the scrubbed env is the
    safe default."""
    if store is None:
        return False
    try:
        from neo.core.workspace_guard import requester_is_super_admin  # noqa: WPS433

        return bool(requester_is_super_admin(requester, store))
    except Exception:  # noqa: BLE001
        return False


def _install_bounded_reads(kwargs: dict, workspace: Path | str) -> bool:
    """Add the bounded-reads PreToolUse hook to ``kwargs["hooks"]`` (merging
    with whatever is there). True when installed; False (and nothing
    changed) when disabled or the SDK cannot take hooks — never raises."""
    try:
        from . import bounded_reads

        if not bounded_reads.enabled(kwargs.get("env") or None):
            return False
        from claude_agent_sdk import HookMatcher

        hooks = dict(kwargs.get("hooks") or {})
        pre = list(hooks.get("PreToolUse") or [])
        cb = bounded_reads.hook_callback(str(workspace))
        pre.append(HookMatcher(matcher="Read|Bash", hooks=[cb]))
        hooks["PreToolUse"] = pre
        kwargs["hooks"] = hooks
        return True
    except Exception:  # noqa: BLE001 — cost hygiene is never fatal
        log.warning("bounded-reads hook not registered", exc_info=True)
        return False


def _install_detach_guard(kwargs: dict, workspace: Path | str) -> bool:
    """Add the detach-guard PreToolUse hook (merging with existing hooks).
    True when installed; never raises."""
    try:
        from . import detach_guard

        if not detach_guard.enabled(kwargs.get("env") or None):
            return False
        from claude_agent_sdk import HookMatcher

        hooks = dict(kwargs.get("hooks") or {})
        pre = list(hooks.get("PreToolUse") or [])
        pre.append(HookMatcher(matcher="Bash|Agent|Task",
                               hooks=[detach_guard.hook_callback(str(workspace))]))
        hooks["PreToolUse"] = pre
        kwargs["hooks"] = hooks
        return True
    except Exception:  # noqa: BLE001 — a guard is never fatal to a turn
        log.warning("detach-guard hook not registered", exc_info=True)
        return False


def _install_claude_start_guard(kwargs: dict, workspace: Path | str) -> bool:
    """Add the check that a turn does not start a Claude without the send
    guards from its own shell. Every turn, super admin included. Never raises."""
    try:
        from .hooks import claude_start_guard

        if not claude_start_guard.enabled(kwargs.get("env") or None):
            return False
        from claude_agent_sdk import HookMatcher

        hooks = dict(kwargs.get("hooks") or {})
        hooks["PreToolUse"] = [*(hooks.get("PreToolUse") or []), HookMatcher(
            matcher="Bash", hooks=[claude_start_guard.hook_callback(str(workspace))])]
        kwargs["hooks"] = hooks
        return True
    except Exception:  # noqa: BLE001 — a guard is never fatal to a turn
        log.warning("claude-start-guard hook not registered", exc_info=True)
        return False


def _install_browser_guard(kwargs: dict, workspace: Path | str) -> bool:
    """Add the browser-guard PreToolUse hook: a turn drives a
    browser through the broker (``neo pane`` / ``app_run --task``), never a
    raw launch, CDP connect, DevTools call, device restart or unleased
    app_run. Every turn, super admin included. Never raises."""
    try:
        from . import browser_guard

        if not browser_guard.enabled(kwargs.get("env") or None):
            return False
        from claude_agent_sdk import HookMatcher

        hooks = dict(kwargs.get("hooks") or {})
        pre = list(hooks.get("PreToolUse") or [])
        pre.append(HookMatcher(matcher="Bash",
                               hooks=[browser_guard.hook_callback(str(workspace))]))
        hooks["PreToolUse"] = pre
        kwargs["hooks"] = hooks
        return True
    except Exception:  # noqa: BLE001 — a guard is never fatal to a turn
        log.warning("browser-guard hook not registered", exc_info=True)
        return False


def _install_foreground_budget(kwargs: dict, workspace: Path | str,
                               budget: Any = None,
                               task_number: Optional[int] = None) -> Any:
    """Add the foreground-limit PreToolUse hook (merging with existing hooks)
    on every tool. Returns the :class:`foreground_budget.TurnBudget` the hook
    uses (the caller's ``budget`` when given, so a persistent session can
    reset it per turn), or None when off. Never raises: a guard is never
    fatal to a turn."""
    try:
        from . import foreground_budget as fb

        if not fb.enabled():
            if fb.exempt_reason():
                log.info("foreground budget exempt task=%s reason=%s",
                         task_number, fb.exempt_reason())
            return None
        from claude_agent_sdk import HookMatcher

        if budget is None:
            budget = fb.TurnBudget(label=f"task={task_number}", workspace=str(workspace))
            # A one-turn budget: runner._audit_cards takes it back after the
            # turn for the epilogue (a session's own budget is not registered).
            fb.register_turn_budget(workspace, budget)
        hooks = dict(kwargs.get("hooks") or {})
        pre = list(hooks.get("PreToolUse") or [])
        clamped: dict = {}  # tool_use_id → timeout cap, shared by both hooks
        pre.append(HookMatcher(matcher=None, hooks=[fb.hook_callback(budget, clamped)]))
        hooks["PreToolUse"] = pre
        # A clamped call that times out is explained to the model as the
        # foreground limit, with the `neo detach launch` way out.
        fail = list(hooks.get("PostToolUseFailure") or [])
        fail.append(HookMatcher(matcher=None, hooks=[fb.failure_hook_callback(clamped)]))
        hooks["PostToolUseFailure"] = fail
        kwargs["hooks"] = hooks
        return budget
    except Exception:  # noqa: BLE001
        log.error("foreground-budget hook not registered task=%s", task_number,
                  exc_info=True)
        return None


def _precompact_logger(task_number: Optional[int],
                       on_compact: Optional[Callable[[Optional[str]], None]] = None):
    """A PreCompact hook callback that records that the CLI compacted and,
    when the caller supplies ``on_compact``, tells it so the live status row
    can say "Compacting context" instead of freezing.

    Compaction takes minutes and produces NO stream messages, so a turn
    mid-compaction looked identical to a dead one from the thread (
    three minutes of a frozen "2:01" row on an earlier task).

    Returns ``{}`` — no decision, no instructions, no interference. Swallows
    everything: a hook that raises would fail a live turn, and this one exists
    purely so a compaction is not invisible."""
    async def _on_precompact(input_data: Any, tool_use_id: Any, context: Any) -> dict:
        trigger = None
        try:
            trigger = (input_data or {}).get("trigger") if isinstance(input_data, dict) else None
            log.warning("precompact-backstop task=%s trigger=%s", task_number, trigger)
        except Exception:  # noqa: BLE001
            pass
        if on_compact is not None:
            try:
                on_compact(trigger)
            except Exception:  # noqa: BLE001 — a status label never fails a turn
                log.debug("on_compact callback failed task=%s", task_number, exc_info=True)
        return {}

    return _on_precompact


def build_claude_options(
    *,
    workspace: Path | str,
    model: Optional[str] = None,
    task_number: Optional[int] = None,
    requester: Optional[str] = None,
    store: Any = None,
    session_uuid: Optional[str] = None,
    resume: bool = False,
    system_job: Optional[str] = None,
    system_prompt: Optional[str] = None,
    persistent: bool = False,
    on_compact: Optional[Callable[[Optional[str]], None]] = None,
    foreground_budget: Any = None,
) -> Any:
    """``ClaudeAgentOptions`` for a Claude turn — THE option builder.

    ``foreground_budget`` (a ``neo.core.foreground_budget.TurnBudget``) is
    the persistent session's per-conversation budget: the session layer owns
    it and calls ``start_turn()`` at each turn. Omitted, a fresh one is made,
    which is right for the one-shot runner (one options build per turn).

    ``on_compact`` (persistent only) is called with the PreCompact trigger
    ("auto" | "manual") when the CLI starts compacting context, so the
    session layer can label the live status row. Supplying it registers the
    PreCompact hook regardless of ECHO_CONTEXT_COMPACT — the CLI compacts on
    its own schedule whether or not our recycle policy is on.

    ``persistent=False`` is the one-shot runner shape: ``resume``/
    ``session_id`` thread through, and ``system_prompt`` (when given) is
    appended to the claude_code preset — unless it exceeds the kernel's
    128KiB single-argv cap, in which case ``deliver_system_prompt`` writes it
    to workspace CLAUDE.md instead (the E2BIG guard).

    ``persistent=True`` is the warm-session shape (neo/web/neo_session): the
    system prompt is ALWAYS delivered via workspace CLAUDE.md by the caller
    (the web prompt never fits argv), so options carry the bare claude_code
    preset — a long-lived session keeps the preset's agent scaffolding — plus
    a generous ``max_turns`` ceiling so a multi-step task finishes in one
    turn instead of dying mid-tool-loop.

    Both shapes share everything else: cwd, resolved model,
    bypassPermissions, and the env from :func:`_turn_env` (auth + task +
    principal). The session layer reads the billing meter off
    ``options.env`` afterwards, so auth decisions must stay in the env, never
    in locals here.
    """
    from claude_agent_sdk import ClaudeAgentOptions  # local import: flag-gated callers

    so = _spawn_options()
    kwargs: dict[str, Any] = {
        "cwd": str(workspace),
        "model": so.resolve_model(model),
        "permission_mode": "bypassPermissions",
        # A seat can bring its owner's claude.ai connectors: mail and chat tools
        # that ask nobody. No turn gets them, nor a server its folder names.
        "strict_mcp_config": True,
        "env": _turn_env(requester=requester, store=store, task_number=task_number,
                         workspace=workspace, system_job=system_job),
        # The SDK's stdout reader refuses any single JSON line over 1 MB and
        # tears the session down ("JSON message exceeded maximum buffer
        # size" → "session closed (drain crash)"). A tool result carrying ONE
        # phone screenshot is bigger than that, so every image attachment
        # killed the turn it was attached to (three times in six
        # minutes). 64 MB covers a handful of screenshots or a
        # Read of a large file; the reader still bounds a runaway.
        "max_buffer_size": int(setting("SDK_MAX_BUFFER_MB", "64")) * 1024 * 1024,
    }
    # OS-USER ISOLATION: every turn, super admins and Neo's own jobs included,
    # runs as its own pool account via tools/turn_exec.sh (cli_path) with HOME
    # inside the workspace. A turn that cannot be isolated RAISES rather than
    # running as the service — see neo/core/turn_user.py.
    from neo.core import turn_user as _tu  # noqa: WPS433

    _tu.apply(kwargs, workspace=Path(workspace), requester=requester, store=store,
              system_job=system_job, task_number=task_number)
    # The guards that ask before an email or a shared post goes out: every turn.
    kwargs.setdefault("settings", so.guard_settings())
    # BOUNDED READS (cost hygiene, every turn, super admin included): an
    # in-process PreToolUse hook that refuses the few tool shapes that dump a
    # whole file or a whole tree into the context — which every later step of
    # the turn then re-reads (thread 3557: ~500k cached tokens per
    # turn). One evaluation source: neo/core/bounded_reads.evaluate; the same
    # module runs as a stdin hook script for the legacy CLI path and tests.
    # ECHO_BOUNDED_READS=0 disables. Fails open on any error.
    _install_bounded_reads(kwargs, workspace)
    # DETACH GUARD (every turn, super admin included): refuse background work
    # the turn would take down with it — run_in_background Bash and background
    # subagents — and point at tools/detach.py. One task lost a night of
    # staging tests to exactly this. ECHO_DETACH_GUARD=0 disables.
    _install_detach_guard(kwargs, workspace)
    # A Claude the turn starts itself has no send guards: refuse, name detach.
    _install_claude_start_guard(kwargs, workspace)
    # ONE BROWSER PATH: refuse raw Playwright launch / CDP connect /
    # DevTools /json / device restart / app_run without --task. NEO_BROWSER_GUARD=0
    # disables. Fails open.
    _install_browser_guard(kwargs, workspace)
    # FOREGROUND LIMIT (every conversational turn, super admin included):
    # once the turn has spent NEO_TURN_FOREGROUND_BUDGET_S (60s) in tool
    # work, further foreground tool calls are refused with a pointer to
    # `neo detach launch` and an order to reply to the user. One task sat
    # silent for 13 min. Batch runs opt out via
    # foreground_budget.exempt(). Fails open.
    _install_foreground_budget(kwargs, workspace, foreground_budget, task_number)
    if persistent:
        kwargs["system_prompt"] = {"type": "preset", "preset": "claude_code"}
        kwargs["max_turns"] = int(setting("MAX_TURNS", "200"))
        # F1 live preview (ECHO_STREAM_PREVIEW, default OFF): request token
        # deltas so the pump can stream a scrubbed provisional preview.
        # Fixed at session create like the meter — a flag flip mid-session
        # changes nothing here; the pump's per-event check handles flip-off.
        from . import live_preview
        if live_preview.enabled():
            kwargs["include_partial_messages"] = True
        # F4 PreCompact backstop log (ECHO_CONTEXT_COMPACT, default OFF).
        # The CLI auto-compacts on its own schedule, with its own model,
        # keeping what it chooses — we cannot prevent it. But with compaction
        # on, the idle recycle at ECHO_COMPACT_AT_PCT is supposed to get there
        # first, so every firing of the CLI's own compaction is a POLICY MISS
        # and must be visible rather than silent. Log-only: the hook returns
        # an empty decision, so it changes nothing about the compaction.
        # Fixed at session create, exactly like the preview flag above.
        from . import context_compact
        if on_compact is not None or context_compact.enabled():
            try:
                from claude_agent_sdk import HookMatcher
                hooks = dict(kwargs.get("hooks") or {})
                hooks["PreCompact"] = [HookMatcher(hooks=[
                    _precompact_logger(task_number, on_compact)])]
                kwargs["hooks"] = hooks
            except Exception:  # noqa: BLE001 — observability is never fatal
                log.warning("PreCompact hook not registered", exc_info=True)
        return ClaudeAgentOptions(**kwargs)

    if resume and session_uuid:
        kwargs["resume"] = session_uuid
    elif session_uuid:
        kwargs["session_id"] = session_uuid
    if system_prompt:
        if so.deliver_system_prompt(workspace, system_prompt):
            # Oversized — delivered via workspace CLAUDE.md; the options stay
            # presetless exactly as the runner's E2BIG path always has.
            pass
        else:
            kwargs["system_prompt"] = {
                "type": "preset",
                "preset": "claude_code",
                "append": system_prompt,
            }
    return ClaudeAgentOptions(**kwargs)
