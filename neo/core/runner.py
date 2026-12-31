"""Wrap the `claude` CLI as a subprocess and stream stream-json events.

Each call returns the final assistant text (`result` event from stream-json)
plus a list of tool-use summaries we can surface as Slack progress posts if
desired.

Reference for the stream-json envelope: each line is a JSON object with a
`type` field. Types we care about:
  - "system"     : init metadata (session_id, model, etc.)
  - "assistant"  : assistant message; may contain text + tool_use blocks
  - "user"       : user-side tool_result blocks (after a tool call returns)
  - "result"     : terminal event with .result (final assistant text)

Backends
--------
Two backends are supported behind the RUNNER_BACKEND env var, selected by
the top-level ``run()`` dispatcher:

  RUNNER_BACKEND=sdk  (default)  → ``_run_via_sdk()`` uses the official
      claude_agent_sdk in-process.
  RUNNER_BACKEND=cli              → ``run_claude()`` keeps the original
      subprocess path as a fallback while the SDK bakes in production.

Both backends return the same ``RunResult`` shape so callers don't care
which one ran.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from neo.core.config import setting
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from neo.core import safe_files

log = logging.getLogger("runner")


def _sdk_bundled_claude() -> str | None:
    """The CLI that ships INSIDE claude-agent-sdk
    (``<site-packages>/claude_agent_sdk/_bundled/claude``), or None.

    A packaged Neo install has no ``claude`` on PATH, no CLAUDE_BIN and no
    ~/.local/bin copy — the only Claude on the box is this one, installed with
    the venv (first real install: every turn died with "claude
    binary not found" until CLAUDE_BIN was hand-appended to neo.env). Located
    with find_spec so the SDK is never IMPORTED just to find a path."""
    try:
        import importlib.util
        spec = importlib.util.find_spec("claude_agent_sdk")
    except (ImportError, ValueError):
        return None
    locs = list(getattr(spec, "submodule_search_locations", None) or []) if spec else []
    for loc in locs:
        cand = os.path.join(loc, "_bundled", "claude")
        if os.path.isfile(cand):
            return cand
    return None


def _service_home() -> str:
    """The service account's home (paths.service_home()) — never a
    hardcoded spelling."""
    from neo.core.paths import service_home
    return service_home()


def _claude_bin_candidates(explicit: str | None = None) -> list[tuple[str, str | None]]:
    """Every place a claude binary is looked for, IN ORDER, labelled so a
    failure can say what it tried. CLAUDE_BIN stays ahead of everything but an
    explicit argument, so a box that sets it (prod) resolves exactly as
    before; the SDK-bundled CLI is the LAST resort."""
    import shutil

    return [
        ("explicit", explicit),
        ("CLAUDE_BIN", os.environ.get("CLAUDE_BIN")),
        ("~/.local/bin/claude", os.path.join(os.path.expanduser("~"), ".local/bin/claude")),
        ("<service home>/.local/bin/claude", os.path.join(_service_home(), ".local/bin/claude")),
        ("PATH", shutil.which("claude")),
        ("claude_agent_sdk/_bundled/claude", _sdk_bundled_claude()),
    ]


def claude_bin_search_report(explicit: str | None = None) -> str:
    """One line naming every candidate and why it was not used — the text a
    "claude binary not found" error carries, so the next person reading the
    thread or the journal knows what to install or set, not just that it
    failed."""
    parts = []
    for label, cand in _claude_bin_candidates(explicit):
        if label == "explicit" and not cand:
            continue
        if not cand:
            why = "unset" if label in ("CLAUDE_BIN",) else "not found"
        elif not os.path.exists(cand):
            why = f"{cand} missing"
        elif not os.access(cand, os.X_OK):
            why = f"{cand} not executable by uid={os.getuid()}"
        else:
            why = f"{cand} ok"
        parts.append(f"{label}: {why}")
    return "; ".join(parts) + (
        ". Set CLAUDE_BIN to a claude binary this user can execute "
        "(e.g. <venv>/site-packages/claude_agent_sdk/_bundled/claude).")


# What a turn that never reached Claude reports. neo/web/routes/tasks.py keys
# on this prefix to post the failure into the thread instead of leaving the
# turn for the reaper to retry (and tombstone) silently.
CLAUDE_BIN_NOT_FOUND = "claude binary not found"


def _resolve_claude_bin(explicit: str | None = None) -> str:
    """Resolve a claude binary the CURRENT user can actually execute.

    The email poller runs as the service user, but CLAUDE_BIN in the shared
    env file can name a binary under root's home (root-only — the service
    user can't traverse it), and the bare default ``"claude"`` isn't on the
    service PATH. Both
    made the email brain die with "claude binary not found". Try candidates in
    order and pick the first that exists AND is executable by us — crucially
    ``$HOME/.local/bin/claude`` (the service copy) — so
    the same code works whether it runs as root or as the service user."""
    candidates = _claude_bin_candidates(explicit)
    for _label, cand in candidates:
        if cand and cand != "claude" and os.path.exists(cand) and os.access(cand, os.X_OK):
            # SAY SO when we did not use CLAUDE_BIN. Falling back is correct —
            # that is what this function is for — but doing it SILENTLY is how
            # prod ended up running two different Claude versions at once:
            # CLAUDE_BIN names a root-only path, the web app (root) used it,
            # and the five services that run as the service user quietly resolved to a
            # different binary at a different version. Nobody could see it,
            # including from `claude --version`.
            _want = os.environ.get("CLAUDE_BIN")
            if _want and cand != _want:
                log.warning(
                    "claude binary: CLAUDE_BIN=%s is not usable as uid=%s — "
                    "falling back to %s. Converge the installs (see "
                    "tools/claude_installs.sh) or these surfaces run different "
                    "versions.", _want, os.getuid(), cand,
                )
            return cand
    return explicit or "claude"


def ensure_brain_auth() -> None:
    """The brain owns Neo's identity. Every caller — Slack surface, web composer,
    voice, email, triage — authenticates through the ONE shared source, never
    its own service env. Idempotent + ADDITIVE: only fills auth that's missing,
    never overrides a value the caller already has (so the bot's systemd env is
    untouched). This is what makes auth/connections/integrations consistent
    across surfaces: the shared OAuth session at the service user's
    ~/.claude (cred-synced). Credentials are NOT loaded here: spawn_options.auth_env
    chooses them per spawn.
    """
    # Point HOME at the shared, cred-synced ~/.claude unless the caller already
    # has a valid one. The service user's ~/.claude is the single OAuth session that
    # carries the claude.ai MCP connectors (the integrations).
    home = os.environ.get("HOME")
    if not home or not os.path.isdir(os.path.join(home, ".claude")):
        os.environ["HOME"] = _service_home()

    # NO CREDENTIALS HERE. This used to copy ANTHROPIC_API_KEY and
    # CLAUDE_CODE_OAUTH_TOKEN out of the env file into os.environ — a second
    # router. The one router (spawn_options.auth_env / org_api_key) reads the
    # instance env file itself, per spawn, seat first.


def _claude_json_path() -> str:
    """Resolve the claude.json path the spawned `claude` will read.

    The Slack channel and voice units set HOME to the service user's home, so
    os.path.expanduser picks up the right file when run as either root or
    the service user. Fall back to the service user's copy (kept fresh by
    whatever copies the sign-in there) if HOME is unset or pointing elsewhere."""
    expanded = os.path.expanduser("~/.claude.json")
    if os.path.exists(expanded):
        return expanded
    return os.path.join(_service_home(), ".claude.json")


def _current_claude_json_mtime() -> float:
    """DEPRECATED — use _current_claude_json_signature() instead.

    Kept for backwards-compat with the storage column name. Returns the
    file's mtime as a float. NOTE: a timer that copies the file bumps the
    mtime of the service user's ~/.claude.json without changing content, which
    triggered false-positive refreshes that killed thread context. The
    new signature function hashes content instead — no-op
    copies don't change content, so the hash stays stable.
    """
    try:
        return os.path.getmtime(_claude_json_path())
    except OSError:
        return 0.0


def _current_claude_json_signature() -> float:
    """Content-based signal for the MCP CONNECTOR-LIST specifically.

    Hashes ONLY the MCP-relevant subset of claude.json — primarily
    `claudeAiMcpEverConnected` (the list of authorized claude.ai
    connectors) plus any project-scoped `mcpServers`. The rest of the
    file (numStartups, promptQueueUseCount, tipsHistory, recent-session
    metadata, etc.) mutates on every spawn during normal use; hashing
    the whole file produces false-positive refreshes every Slack turn.

    Returns the lower 53 bits of SHA-256 of the canonical JSON of just
    those keys, cast to float (fits losslessly in IEEE-754 double).
    Returns 0.0 if file missing or parsing fails.
    """
    try:
        import hashlib, json
        with open(_claude_json_path(), "r") as f:
            data = json.load(f)
        # Subset: only keys that change when the super admin adds/removes MCP connectors
        relevant = {
            "claudeAiMcpEverConnected": data.get("claudeAiMcpEverConnected", []),
            # Walk projects[*].mcpServers — local stdio MCP configs per workspace
            "projects_mcp": [
                {k: v.get("mcpServers", {})}
                for k, v in (data.get("projects") or {}).items()
            ],
            # Marketplace install state — flips when the super admin enables/disables
            "officialMarketplaceAutoInstalled": data.get("officialMarketplaceAutoInstalled", False),
        }
        canon = json.dumps(relevant, sort_keys=True).encode()
        digest = hashlib.sha256(canon).digest()
        return float(int.from_bytes(digest[:7], "big"))
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        return 0.0


@dataclass
class RunResult:
    final_text: str = ""
    session_id: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    error: Optional[str] = None
    raw_lines: list[str] = field(default_factory=list)
    was_refreshed: bool = False  # True if the resume was forced fresh due to stale connectors
    # Set when system/init reports an empty mcp_servers list. Real failure:
    # thread session eca44480-... was created with an empty
    # MCP loadout for unknown reasons; every --resume since inherited the
    # empty registry, so ToolSearch select:mcp__claude_ai_Read_AI__* came
    # back empty and Neo kept reporting "no Read.AI access" despite
    # the connector being authed cloud-side. The signature-based staleness
    # guard didn't catch it (claudeAiMcpEverConnected hadn't changed). The
    # only reliable signal is the actual mcp_servers list at session init.
    mcp_starved: bool = False
    # Last non-empty assistant text block seen during the run. The terminal
    # `result` event usually echoes the final answer into `.result`, but on some
    # runs that field comes back EMPTY (observed on web tasks that ended right
    # after a tool call) — and the real answer is sitting in the preceding
    # `assistant` text block. Without this fallback the run reports "no usable
    # reply", the reply is discarded, and the reaper re-dispatches forever even
    # though the brain answered. We keep the last assistant text so final_text
    # can fall back to it.
    last_assistant_text: str = ""
    # Dollars this run cost, as reported by the CLI's own per-turn accounting
    # (spawn_options.turn_cost_usd). run() folds it into the task's running
    # total so the thread + task list can show spend without an extra call.
    cost_usd: float = 0.0
    # WHICH METER paid for this run: "api" (the org key, the default) or
    # "seat" (the requester's own Anthropic seat, when they opted in). Stamped
    # by the spawn paths so run() can record it without re-deciding — the seat
    # can be parked mid-turn, so re-asking would give a different answer than
    # the one that actually ran. See spawn_options.auth_env.
    meter: str = "api"
    # The router's Decision for this attempt: the ledger
    # keys its rows by attempt_id (idempotent settle) and records the payer.
    attempt_id: str = ""
    payer: str = ""
    # True when the engine that ran already put every model call on the
    # ledger itself (the Neo loop records per step): settle adds the task
    # total but writes no second ledger row.
    spend_ledgered: bool = False
    # The LAUNCHER's observation of the attempt, read by
    # spawn_options.pre_work_refusal: True = it watched the run and saw no
    # tool call and no assistant text; False = it saw a tool call; None =
    # not observed / ambiguous (assistant text only — a CLI API-error
    # banner arrives as assistant text, so it is not proof of work either).
    pre_work: Optional[bool] = None
    # THE shared drain policy object (stream_drain.TurnAccumulator) — lazily
    # created on the first text block; both drains route through it so reply
    # assembly has exactly one implementation (owner decision).
    stream_acc: Any = None
    # JUST the last assistant text block, for callers that need the turn's
    # ARTIFACT rather than its transcript. `final_text` is every block joined,
    # which is right for chat (a trailer-only last block must not silently
    # drop content) and wrong for an email body: the email channel's own
    # prompt promises "your final assistant message will be sent as the reply
    # body itself", and joining could put Neo's mid-turn narration at the top of
    # a draft. Same accumulator, different question.
    final_block: str = ""
    # Where this turn's time went (neo.core.turn_clock.TurnClock.as_dict():
    # engine, model, model/tool ms, round trips, first token/tool). Set by
    # the engine that ran the turn; None when it reported nothing.
    timings: Optional[dict] = None


# The [SUMMARY]/[TITLE]/[TOOLS] machine tags Neo appends to each reply
# (parsed in ONE place, neo/core/turn_trailer.py: trailing lines only). The terminal `result` field is
# only the LAST assistant message; when a tool call splits the turn, that
# message can be the bare tag trailer. Preferring it unconditionally threw
# away the real reply — so a trailer-only result is
# treated as empty and the accumulated assistant text wins.
def _substantive(text: str) -> str:
    """``text`` minus its trailing metadata lines (neo.core.turn_trailer)."""
    from neo.core import turn_trailer

    return turn_trailer.strip(text or "")


def tool_call_footer(tool_calls: list[dict]) -> Optional[str]:
    """Ground-truth transparency line: ``(N tool calls — Name, Name)`` from the
    ACTUAL run result, or None when no tools were called. Shared so every
    surface reports tool usage the same honest way — the count and names come
    from real tool-use events, never a model self-report (which is exactly the
    'lying about tool calls' failure mode we don't want to reintroduce)."""
    if not tool_calls:
        return None
    names = sorted({tc["name"] for tc in tool_calls if tc.get("name")})
    return f"({len(tool_calls)} tool calls — {', '.join(names)})"


def _init_reports_starved(data: dict) -> bool:
    """True when a session/init payload indicates the MCP tool registry is
    unusable — i.e. the session is effectively connector-blind.

    Two distinct init shapes both leave a session unable to call ANY claude.ai
    MCP tool, and BOTH must trip the heal:

      1. Empty/absent ``mcp_servers`` — no connectors handshook at all (the
         original signature).
      2. Non-empty ``mcp_servers`` (servers report "connected") yet ZERO
         reachable MCP tools — connectors handshook but exposed no tools, so
         ToolSearch for ``mcp__*`` returns nothing. Observed live on
         a resumed Slack DM thread: all connectors empty via ToolSearch despite
         a non-empty mcp_servers list, so the old all-or-nothing check (``not
         mcp_servers``) never flagged it and the resume-retry heal never fired —
         the per-thread session stayed permanently connector-blind.

    Case 2's detection is deliberately conservative to avoid false positives
    that would force a needless fresh retry on every resume: we only treat
    "connected but empty" as starved when the init actually carries a ``tools``
    list (it always does in practice) AND that list has no ``mcp__``-prefixed
    entry. If ``tools`` is absent we fall back to the ``mcp_servers`` signal
    alone.
    """
    if not (data.get("mcp_servers") or []):
        return True
    tools = data.get("tools")
    if isinstance(tools, list) and not any(
        isinstance(t, str) and t.startswith("mcp__") for t in tools
    ):
        return True
    return False


def _process_line(
    line: str,
    result: "RunResult",
    on_tool_call: Optional[Callable[[dict], None]] = None,
    on_text_chunk: Optional[Callable[[str], None]] = None,
    on_partial: Optional[Callable[[str], None]] = None,
    partial_retain: bool = False,
) -> None:
    """Parse one stream-json line and update the RunResult in place.

    Factored out so the post-mortem reaper (running on Slack channel startup
    after a parent crash) can replay the same JSONL file through this
    function to reconstruct final_text, tool_calls, and session_id —
    exact same logic as the live tail, no chance of drift.
    """
    if not line:
        return
    result.raw_lines.append(line)
    try:
        evt = json.loads(line)
    except json.JSONDecodeError:
        return
    etype = evt.get("type")
    if etype == "system" and evt.get("subtype") == "init":
        sid = evt.get("session_id")
        if sid:
            result.session_id = sid
        if _init_reports_starved(evt):
            result.mcp_starved = True
    elif etype == "assistant":
        content = (evt.get("message") or {}).get("content") or []
        for block in content:
            btype = block.get("type")
            if btype == "tool_use":
                tc = {
                    "name": block.get("name"),
                    "input": block.get("input"),
                    "id": block.get("id"),
                }
                result.tool_calls.append(tc)
                if on_tool_call:
                    try:
                        on_tool_call(tc)
                    except Exception:
                        pass
            elif btype == "text":
                _txt = block.get("text", "") or ""
                if _txt.strip():
                    # Reply assembly is stream_drain's job — one policy, one home.
                    if result.stream_acc is None:
                        from neo.core.stream_drain import TurnAccumulator
                        result.stream_acc = TurnAccumulator(on_partial=on_partial, retain_streamed=partial_retain)
                    result.stream_acc.add_text(_txt)
                    result.last_assistant_text = result.stream_acc.full_text()
                if on_text_chunk:
                    try:
                        on_text_chunk(_txt)
                    except Exception:
                        pass
    elif etype == "result":
        # Policy in stream_drain: full accumulated text; `result` field only
        # as the no-text-blocks fallback.
        try:  # spend accounting never breaks a delivered turn
            from neo.core.spawn_options import turn_cost_usd  # local: avoid import cycle
            result.cost_usd += turn_cost_usd(evt)
        except Exception:  # noqa: BLE001
            pass
        if result.stream_acc is not None:
            result.final_text = result.stream_acc.finalize(evt.get("result", "") or "")
            result.final_block = (result.stream_acc.last_text or "").strip()
        else:
            result.final_text = (evt.get("result", "") or "").strip()
            result.final_block = result.final_text


def replay_jsonl(jsonl_path: str | Path) -> RunResult:
    """Reconstruct a RunResult by replaying a stream-json log file.

    Used by the boot-time reaper (recover_orphaned_tasks) to extract the
    final assistant text from a Claude run whose parent process died
    mid-flight. Returns a RunResult populated as if the run had been
    drained live.
    """
    result = RunResult()
    try:
        with open(jsonl_path, "r") as f:
            for line in f:
                _process_line(line.rstrip("\n"), result)
    except OSError as e:
        result.error = f"replay_jsonl failed: {e}"
    return result


def _with_requester(env: dict, requester: Optional[str]) -> dict:
    """Stamp WHO this turn acts for into the spawned environment.

    The companion to ECHO_TASK_NUMBER. Neo's wrappers are reached far more
    often by a bash snippet the model writes than by a Python call site, so
    there is no argument to thread a requester through — the environment is
    the seam (connections.current_principal reads it back). A turn with no
    resolved requester leaves the variable UNSET rather than guessing: unset
    means "single-tenant automation", and connections treats that as today's
    shared-credential behaviour.

    Always REMOVES a value inherited from the parent process when this turn
    has no requester of its own, so one person's turn can never leak its
    principal into the next.
    """
    out = dict(env)
    who = (requester or "").strip().lower()
    from neo.core.config import pop_env, stamp_env
    if who:
        stamp_env(out, _connections_env_name(), who)  # MIRROR(neoenv): + ECHO_ twin
    else:
        pop_env(out, _connections_env_name())
    return out


def _connections_env_name() -> str:
    try:
        from neo.core.connections import NEO_REQUESTER_ENV
        return NEO_REQUESTER_ENV
    except Exception:  # noqa: BLE001 — name is stable; import may not be
        return "NEO_REQUESTER"


# --- Pre-kill wrap-up query (owner decision) ---------------------------------------
#
# A turn that hits CLAUDE_TIMEOUT used to be SIGKILLed cold: whatever inline
# work it was doing died with it, and the reaper re-dispatched a fresh worker
# that made the same mistake (long browser QA run inline dies at the cap every
# time). The super admin's rule: THE KILLER MUST QUERY THE
# MAIN FIRST — before the hard kill, ask the running model whether anything
# should move to detached background workers, so the work survives the turn.
#
# Mechanism: ``run_claude`` waits in two phases. When the SOFT deadline
# (timeout_sec - grace) passes, it drops ``.echo-wrapup-request`` in the
# workspace; a PostToolUse hook (installed below into
# ``.claude/settings.local.json`` — settings.local.json, NOT settings.json,
# which workspace_guard owns and deletes on super-admin turns) surfaces that
# file's text to the model ONCE at its next tool call (exit 2 on PostToolUse
# shows stderr to the model without blocking anything). The model then has
# ``grace`` seconds to detach remaining work, write continuation state to
# NOTES.md, and post its final reply before the hard kill lands.
_WRAPUP_REQUEST = ".echo-wrapup-request"
_WRAPUP_NOTIFIED = ".echo-wrapup-notified"
_WRAPUP_GRACE_SECS = int(setting("WRAPUP_GRACE_SECS", "240"))

_WRAPUP_HOOK = '''#!/usr/bin/env python3
# Installed by neo/core/runner.py (_arm_wrapup_query). PostToolUse hook: when
# the runner's soft timeout fires it drops <workspace>/.echo-wrapup-request;
# this surfaces that request to the model ONCE (exit 2 on PostToolUse shows
# stderr to the model; the already-finished tool call is not affected).
import os, sys
ws = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
req = os.path.join(ws, ".echo-wrapup-request")
ack = os.path.join(ws, ".echo-wrapup-notified")
try:
    if not os.path.exists(req) or os.path.exists(ack):
        sys.exit(0)
    with open(ack, "w") as fh:
        fh.write("notified\\n")
    with open(req) as fh:
        msg = fh.read().strip()
    print(msg or "Turn time cap approaching - move any unfinished long work "
          "to detached background processes now and post your final reply.",
          file=sys.stderr)
    sys.exit(2)
except Exception:
    sys.exit(0)
'''

from neo.core.paths import render_paths as _render_paths  # noqa: E402

_WRAPUP_MESSAGE = _render_paths("""\
=== TURN TIME CAP APPROACHING (runtime notice, not an error) ===
This turn will be HARD-KILLED in about {grace}s (CLAUDE_TIMEOUT). Before that:
1. Anything still running or pending that needs more time MUST move to a
   DETACHED job NOW: neo detach launch <name> -- <cmd>. It survives this turn's death and wakes the thread when done.
   NOT Bash run_in_background — that dies with the turn.
2. Update NOTES.md with continuation state: what is running, where results
   land, what remains.
3. REGISTER A CONTINUATION so this thread wakes itself when the detached
   work finishes (or by a deadline) instead of completing into silence:
     neo continuation register --directive "<what the woken turn should do>" \\
         --deadline-secs <60..86400> [--wait-pid <PID>] [--wait-file <abs path>]
   One wake per registration; the woken turn registers the next one. The
   chain has no count limit; do not arrange any other self-wake.
4. Then STOP starting new inline work and post your final reply immediately:
   lead with status, and put the live progress card marker as the LAST line
   so it renders at the bottom of the draft.
If everything long-running is already backgrounded, just finish your reply.
""")


def _arm_wrapup_query(workspace: Path) -> None:
    """Clear stale wrap-up flags and install the PostToolUse hook for this
    run. Best-effort — a failure here must never block the spawn."""
    try:
        ws = Path(workspace)
        for name in (_WRAPUP_REQUEST, _WRAPUP_NOTIFIED):
            safe_files.remove(ws, name)
        hook_py = ws / ".claude" / "echo_wrapup_hook.py"
        safe_files.write_text(ws, ".claude/echo_wrapup_hook.py", _WRAPUP_HOOK, mode=0o755)
        settings = ".claude/settings.local.json"
        try:
            # Only what the service wrote: a link here could name a token file,
            # and its content would be written back where the turn can read it.
            data = json.loads(safe_files.read_own_text(ws, settings))
            if not isinstance(data, dict):
                data = {}
        except Exception:  # noqa: BLE001 — missing/corrupt: start clean
            data = {}
        cmd = f"python3 {hook_py}"
        hooks = data.setdefault("hooks", {})
        post = hooks.setdefault("PostToolUse", [])
        already = any(
            h.get("command") == cmd
            for entry in post if isinstance(entry, dict)
            for h in entry.get("hooks", []) if isinstance(h, dict)
        )
        if not already:
            post.append({"hooks": [{"type": "command", "command": cmd}]})
            safe_files.write_text(ws, settings, json.dumps(data, indent=2))
    except Exception as e:  # noqa: BLE001
        log.warning("wrapup-query hook install failed ws=%s err=%s",
                    workspace, e)


def run_claude(
    prompt: str,
    workspace: Path,
    *,
    session_uuid: Optional[str] = None,
    resume: bool = False,
    claude_bin: str = "claude",
    timeout_sec: int = 600,
    on_tool_call: Optional[Callable[[dict], None]] = None,
    on_text_chunk: Optional[Callable[[str], None]] = None,
    on_partial: Optional[Callable[[str], None]] = None,
    partial_retain: bool = False,
    extra_flags: Optional[list[str]] = None,
    store: Optional[Any] = None,
    thread_ts: Optional[str] = None,
    task_number: Optional[int] = None,
    model: Optional[str] = None,
    requester: Optional[str] = None,
    _is_retry: bool = False,
    system_job: Optional[str] = None,
) -> RunResult:
    """Spawn `claude --print --output-format stream-json` and collect output.

    If ``resume=True``, ``session_uuid`` is passed via ``--resume`` to continue
    an existing conversation. Otherwise ``--session-id`` pins a fresh UUID
    so the caller can resume it next time.

    Stale-session guard (opt-in via ``store`` + ``thread_ts``):
        Sessions retain their MCP/tool list from session-create time. When a
        new claude.ai connector is authorized, ``~/.claude.json`` mtime
        bumps; existing sessions stay stale. If the stored mtime for this
        thread is older than the current claude.json mtime, we DROP the
        resume and start fresh so the new MCP list is picked up. After a
        successful run we update the stored mtime to the current value.
    """
    ensure_brain_auth()  # one shared identity for every surface
    workspace.mkdir(parents=True, exist_ok=True)

    # ---- Stale-session guard ------------------------------------------------
    current_mtime = _current_claude_json_signature()
    refreshed = False
    if resume and session_uuid and store is not None and thread_ts:
        try:
            stored_mtime = float(store.get_claude_json_mtime(thread_ts))
        except Exception as e:  # store API mismatch shouldn't crash a turn
            log.warning("staleness check failed (%s); proceeding with resume", e)
            stored_mtime = current_mtime  # fail-open: don't force-refresh on lookup error
        if current_mtime > stored_mtime + 1.0:
            log.info(
                "session refresh: claude.json changed since session start "
                "(was %.3f, now %.3f); starting fresh",
                stored_mtime, current_mtime,
            )
            resume = False
            session_uuid = None
            refreshed = True

    # Now that Neo runs as the dedicated non-root service user (not root),
    # we can use --dangerously-skip-permissions, which auto-approves all tool calls
    # without prompting. The kernel-level isolation (the service user can't write to
    # root's home, can't escalate, can only read credentials via ACL) is the real
    # boundary; the system prompt enforces application-level rules on top.
    # Pin the frontier model explicitly. Without --model, claude_code
    # auto-downgrades to Sonnet when launched from non-interactive
    # subprocess.Popen contexts (vs Opus 1M in interactive shells).
    # Sonnet's ToolSearch heuristics are weak — it asks ToolSearch with
    # poor keywords, gets empty, and confabulates "MCP not loaded" even
    # though tools ARE in the registry. Pinning Opus 1M restores both
    # frontier intelligence AND working MCP discovery. The super admin:
    # "We want frontier prime."
    from neo.core.spawn_options import resolve_model as _resolve_model  # THE spawn policy
    from neo.core.spawn_options import guard_settings
    NEO_MODEL = _resolve_model(model)
    claude_bin = _resolve_claude_bin(claude_bin)
    cmd: list[str] = [
        claude_bin,
        "--print",
        "--output-format", "stream-json",
        "--verbose",
        "--dangerously-skip-permissions",
        # Neo runs HEADLESS — there is no human at this CLI to answer an
        # interactive prompt. AskUserQuestion therefore returns a no-op
        # ("Answer questions?"), after which the model GUESSES and proceeds —
        # taking irreversible, outward-facing actions it explicitly wanted to
        # confirm first (e.g. messaging a *guessed* recipient). Disallow it so the only way
        # to confirm is the honed behavior: ASK IN THE REPLY AND STOP. This is
        # the shared runner, so the fix lands on every surface at once.
        "--disallowedTools", "AskUserQuestion",
        "--model", NEO_MODEL,
        # The guards that ask before an email or a shared post goes out.
        "--settings", guard_settings(),
        # No claude.ai connectors and no servers named in the folder (engine.py).
        "--strict-mcp-config",
    ]

    if resume and session_uuid:
        cmd += ["--resume", session_uuid]
    elif session_uuid:
        cmd += ["--session-id", session_uuid]

    if extra_flags:
        cmd += list(extra_flags)

    # PREEMPTIVE E2BIG AVOIDANCE: the kernel caps a single argv
    # string at 128KiB, and the assembled web system prompt now exceeds it —
    # every spawn was dying at exec and riding the rescue-retry below (works,
    # but costs a failed exec and logs an ERROR per turn). If the system
    # prompt is anywhere near the cliff, deliver it via the workspace
    # CLAUDE.md (claude loads cwd project memory natively) instead of argv.
    try:
        from neo.core.spawn_options import deliver_system_prompt  # THE spawn policy
        _i = cmd.index("--append-system-prompt")
        if deliver_system_prompt(workspace, cmd[_i + 1]):
            del cmd[_i:_i + 2]
            log.info("system prompt oversized — delivered via workspace CLAUDE.md")
    except ValueError:
        pass

    cmd.append(prompt)

    result = RunResult(session_id=session_uuid or "", was_refreshed=refreshed)

    # Detached-worker reaper: redirect Claude's stdout to a
    # file in the workspace, NOT a pipe to the parent. The child writes
    # directly to the filesystem; the parent tails the file in a thread
    # to deliver live events. Why a file:
    #   - With a pipe, parent death breaks the pipe → child's later writes
    #     get EPIPE and the result is lost in transit even though
    #     start_new_session=True keeps the child alive.
    #   - With a file, the child's output continues to land on disk
    #     regardless of parent state. On next Slack channel boot the reaper
    #     can read the JSONL, extract the final `result` event, and post
    #     to Slack via API — recovering the summary message.
    log_label = (
        f"task_{task_number}" if task_number
        else f"run_{int(time.time() * 1000)}"
    )
    log_path = workspace / f"{log_label}.jsonl"
    if store is not None and task_number:
        try:
            store.set_task_reaper_fields(
                task_number, result_jsonl_path=str(log_path),
            )
        except Exception as e:
            log.warning("failed to stamp result_jsonl_path on task %d: %s",
                        task_number, e)

    try:
        log_file, tail_f = safe_files.new_log(workspace, log_path.name)
    except OSError as e:
        result.error = f"failed to open log path {log_path}: {e}"
        return result

    # WHICH METER pays for this spawn — spawn_options.auth_env is the single
    # home for that decision (CLI, SDK and the session daemon all call it).
    #
    # The DEFAULT is unchanged and still strips CLAUDE_CODE_OAUTH_TOKEN:
    # env-var auth BYPASSES the file-based OAuth session at
    # ~/.claude/.credentials.json that holds the claude.ai connector grants,
    # so a spawn carrying the token came back with mcp_servers EMPTY and
    # ToolSearch found no claude.ai MCP tools (8h debug).
    # Cred-sync keeps the service user's ~/.claude/.credentials.json fresh, so the
    # file path is the right source of truth for anyone on the API key.
    #
    # The one exception is a requester who has volunteered their OWN seat in
    # their settings; their turns present that token and withhold the org API
    # key, billing the seat's included allowance instead. See auth_env for why
    # the connector cost above no longer binds (it is now zero: live sessions
    # already report mcp_servers=0 under the API-key path).
    from neo.core.spawn_options import auth_env as _auth_env  # THE spawn policy
    _decision = _auth_env(os.environ, requester, store, workspace=workspace,
                          system_job=system_job)
    if not _decision.authorized:
        # NO AUTHORISED PAYER, NO LAUNCH: a spawn with
        # no credential would fall back to the box's OAuth login file.
        log_file.close()
        tail_f.close()
        result.meter = _decision.meter
        result.error = (f"no authorized Claude credential for this turn "
                        f"({_decision.reason})")
        log.warning("claude spawn refused: %r", _decision)
        return result
    subprocess_env, _meter = _decision
    result.meter = _meter
    result.attempt_id = _decision.attempt_id
    result.payer = _decision.payer
    if task_number:
        subprocess_env["NEO_TASK_NUMBER"] = subprocess_env["ECHO_TASK_NUMBER"] = str(int(task_number))  # MIRROR(neoenv)
    subprocess_env = _with_requester(subprocess_env, requester)
    # The CLI shape carries the turn's principal token too:
    # the neo_worker fallback runs HERE, and without it the
    # turn could not reach /api/vault, the pane or its own store.
    from neo.core.engine import stamp_turn_principal as _stamp
    subprocess_env = _stamp(subprocess_env, task_number, requester)
    # Pre-kill wrap-up query: clear stale flags + install the PostToolUse
    # hook so the soft-timeout notice below can actually reach the model.
    _arm_wrapup_query(workspace)
    # Its own Linux account, or no run at all (neo/core/turn_user.py).
    from neo.core import turn_user as _tu
    try:
        cmd, subprocess_env = _tu.apply_cli(
            cmd, subprocess_env, workspace=workspace, requester=requester, store=store,
            system_job=system_job, task_number=task_number, max_secs=timeout_sec)
    except _tu.TurnUserUnavailable as e:
        log_file.close()
        tail_f.close()
        result.error = f"turn refused: {e}"
        log.error("claude spawn refused, no account of its own: %s", e)
        return result
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(workspace),
            stdout=log_file,
            stderr=subprocess.PIPE,
            text=True,
            env=subprocess_env,
            # Detached worker: child gets its own process group so systemd's
            # SIGTERM to the Slack channel parent does NOT cascade. Paired with
            # KillMode=process in neo-slack.service. With this + the
            # file-based stdout above, in-flight Claude runs both SURVIVE
            # parent death AND keep persisting output to disk — the next-
            # boot reaper picks up the result and posts it.
            start_new_session=True,
        )
    except FileNotFoundError as e:
        log_file.close()
        result.error = (f"{CLAUDE_BIN_NOT_FOUND}: {e} — tried "
                        f"{claude_bin_search_report()}")
        log.error("%s", result.error)
        return result
    except OSError as e:
        if e.errno != 7:  # not E2BIG — re-raise untouched
            log_file.close()
            raise
        # E2BIG SELF-HEAL: every worker died at exec for hours
        # ("Argument list too long") and the only trace was a one-line WARNING
        # nobody saw. Two duties here: (1) LOG the actual numbers so the next
        # occurrence is diagnosable in one read; (2) RECOVER by moving the
        # biggest argument (in practice the --append-system-prompt payload)
        # into the workspace's CLAUDE.md — claude loads it from cwd as project
        # memory — and retrying with a slim argv. Degraded > dead.
        sizes = [len(str(a).encode()) for a in cmd]
        env_sizes = [len(k) + len(str(v)) for k, v in subprocess_env.items()]
        log.error(
            "claude spawn E2BIG: argv n=%d total=%dB max=%dB | env n=%d total=%dB max=%dB — retrying with system prompt in CLAUDE.md",
            len(cmd), sum(sizes), max(sizes),
            len(env_sizes), sum(env_sizes), max(env_sizes) if env_sizes else 0,
        )
        slim = list(cmd)
        try:
            i = slim.index("--append-system-prompt")
            sys_payload = slim[i + 1]
            del slim[i:i + 2]
            safe_files.write_text(
                workspace, "CLAUDE.md",
                "# Session instructions (moved from --append-system-prompt; "
                "argv exceeded the kernel limit)\n\n" + sys_payload,
            )
        except ValueError:
            # No system-prompt flag — drop the single biggest arg only if it
            # isn't the user prompt; otherwise nothing safe to slim, re-raise.
            log_file.close()
            raise
        try:
            proc = subprocess.Popen(
                slim, cwd=str(workspace), stdout=log_file,
                stderr=subprocess.PIPE, text=True, env=subprocess_env,
                start_new_session=True,
            )
        except OSError as e2:
            log_file.close()
            result.error = f"claude spawn failed even after E2BIG slimming: {e2}"
            return result

    # Tail the log file in a thread, parsing events as they appear.
    # The file may be empty for the first ~50ms while claude warms up,
    # so we poll with a short sleep when readline returns nothing.
    def _drain():
        try:
            while True:
                line = tail_f.readline()
                if not line:
                    # No data yet. If the child has exited, do a final drain
                    # then stop. Otherwise sleep briefly and re-poll.
                    if proc.poll() is not None:
                        # Final drain — read any remaining lines that may
                        # have been written between our last readline and
                        # the child's exit.
                        rest = tail_f.read()
                        for tail_line in rest.splitlines():
                            _process_line(tail_line, result, on_tool_call, on_text_chunk, on_partial, partial_retain)
                        return
                    time.sleep(0.05)
                    continue
                _process_line(line.rstrip("\n"), result, on_tool_call, on_text_chunk, on_partial, partial_retain)
        finally:
            tail_f.close()

    t = threading.Thread(target=_drain, daemon=True)
    t.start()

    # Two-phase wait: QUERY BEFORE KILLING (owner decision). At the soft
    # deadline, drop the wrap-up request so the model moves unfinished work
    # to detached background processes and posts its reply; only after the
    # grace window does the hard kill land. Short runs (where the grace
    # would eat most of the budget) keep the old single-phase behavior.
    grace = _WRAPUP_GRACE_SECS if timeout_sec >= 3 * _WRAPUP_GRACE_SECS else 0
    try:
        proc.wait(timeout=max(1, timeout_sec - grace))
    except subprocess.TimeoutExpired:
        wrapup_requested = False
        if grace:
            try:
                safe_files.write_text(workspace, _WRAPUP_REQUEST,
                                      _WRAPUP_MESSAGE.format(grace=grace))
                wrapup_requested = True
                log.warning(
                    "claude run at soft deadline (%ss of %ss) — wrap-up "
                    "query dropped, %ss grace before hard kill",
                    timeout_sec - grace, timeout_sec, grace)
            except OSError as e:
                log.warning("wrap-up request write failed: %s", e)
        try:
            proc.wait(timeout=grace if grace else 1)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except PermissionError:
                pass    # another account's process: the wrapper's own limit ends it
            result.error = (
                f"claude run exceeded {timeout_sec}s timeout"
                + (" (wrap-up query was delivered at the soft deadline)"
                   if wrapup_requested else ""))

    t.join(timeout=5)
    log_file.close()

    if proc.returncode and proc.returncode != 0 and not result.error:
        stderr = proc.stderr.read() if proc.stderr else ""
        result.error = (
            f"claude exited with code {proc.returncode}"
            + (f": {stderr.strip()[:500]}" if stderr.strip() else "")
        )

    # Stale-session auto-recovery: claude --resume against
    # a session UUID whose on-disk JSONL has been pruned exits with
    # "No conversation found with session ID: <uuid>". The auto-refresh
    # signature only catches MCP-list changes — it doesn't know that the
    # session itself was reaped. When this happens, drop the resume,
    # mint a fresh UUID, retry once. The caller (bot.py / bg_task_runner)
    # updates state.db with result.session_id after success.
    needs_fresh_retry = (
        not _is_retry
        and resume
        and "No conversation found with session ID" in (result.error or "")
    )
    if needs_fresh_retry:
        log.warning("auto-retry fresh: session=%s reaped on disk", session_uuid)
        return run_claude(
            _is_retry=True,                # prevent recursion
            prompt=prompt,
            workspace=workspace,
            session_uuid=None,            # fresh
            resume=False,                  # no --resume
            claude_bin=claude_bin,
            timeout_sec=timeout_sec,
            on_tool_call=on_tool_call,
            on_text_chunk=on_text_chunk,
            on_partial=on_partial,
            partial_retain=partial_retain,
            extra_flags=extra_flags,
            store=store,
            thread_ts=thread_ts,
            task_number=task_number,
            model=model,
            # The retry is the same person's turn: same payer decision.
            requester=requester,
            system_job=system_job,
        )

    # On a successful spawn, stamp the thread with the current claude.json
    # mtime so the next resume comparison is against the latest known-good
    # state. We only update on no-error runs to avoid clobbering the stamp
    # with a transient failure value.
    if (
        not result.error
        and store is not None
        and thread_ts
        and current_mtime > 0
    ):
        try:
            store.set_claude_json_mtime(thread_ts, current_mtime)
        except Exception as e:
            log.warning("failed to stamp claude_json_mtime for %s: %s", thread_ts, e)

    # Working-state layer: log this turn's tool calls (file reads/writes, URL
    # fetches) so the NEXT stateless turn can skip re-doing them. Pure
    # post-completion instrumentation — fails open, never touches the result.
    if store is not None and task_number and not result.error:
        try:
            from neo.core import work_state
            n = work_state.record_turn(
                store, task_number, result.session_id or session_uuid,
                result.tool_calls, now=int(time.time()),
            )
            if n:
                log.info("work_state: logged %d tool target(s) for task %s", n, task_number)
        except Exception as e:  # noqa: BLE001
            log.warning("work_state.record_turn hook failed task=%s: %s", task_number, e)

    return result


# --------------------------------------------------------------------------- #
# SDK backend                                                                 #
# --------------------------------------------------------------------------- #
# The legacy CLI path above shells out to `claude --print` and parses its
# stream-json. That subprocess mode does NOT load claude.ai-hosted MCP
# connectors (Gmail/Superhuman, ClickUp, Notion, Read.AI, etc.) even when
# the same OAuth account has them authorized — verified with a
# direct ROOT-shell `claude --print` against fresh creds, "I don't see any
# MCP tools" response. The SDK path below uses claude_agent_sdk.query()
# in-process, which DOES load those connectors. See
# bugs/runner-claude-agent-sdk-migration.md for the full repro.

_SDK_IMPORT_ERROR: Optional[Exception] = None


def _split_system_prompt_from_flags(
    extra_flags: Optional[list[str]],
) -> tuple[Optional[str], list[str]]:
    """Pull --append-system-prompt VALUE out of CLI-style extra_flags.

    Callers (bot.py, bg_task_runner.py, voice_webhook.py) pass system
    prompts via ``extra_flags=["--append-system-prompt", text]`` because
    that's the CLI surface. For the SDK path we hand the text to
    ``ClaudeAgentOptions(system_prompt=...)`` instead. Returns the
    extracted prompt (or None) plus the remaining flags so any other
    flags can be threaded through later if the SDK grows support for
    them.
    """
    if not extra_flags:
        return None, []
    sysprompt: Optional[str] = None
    remaining: list[str] = []
    it = iter(extra_flags)
    for tok in it:
        if tok == "--append-system-prompt":
            try:
                sysprompt = next(it)
            except StopIteration:
                break
            continue
        remaining.append(tok)
    return sysprompt, remaining


def _build_sdk_options(
    *,
    session_uuid: Optional[str],
    resume: bool,
    extra_flags: Optional[list[str]],
    workspace: Path,
    model: Optional[str] = None,
    task_number: Optional[int] = None,
    requester: Optional[str] = None,
    store: Optional[Any] = None,
    system_job: Optional[str] = None,
) -> Any:
    """Construct ``ClaudeAgentOptions`` for an SDK ``query()`` call.

    Mapping from the CLI invocation in run_claude:
      --resume <uuid>                 → options.resume = uuid
      --session-id <uuid>             → options.session_id = uuid
      --dangerously-skip-permissions  → permission_mode = "bypassPermissions"
      --model <id>                    → options.model
      --append-system-prompt <text>   → options.system_prompt = preset
                                        with append=<text>

    The SDK reads ~/.claude/.credentials.json and ~/.claude.json directly
    (same files the CLI uses), so no separate auth config is needed.
    CLAUDE_CODE_OAUTH_TOKEN is stripped from the subprocess env it spawns
    for the same reason the legacy path strips it (see comment around
    Popen call above) — env-var auth bypasses the file-based session
    that holds the claude.ai connector grants. A requester who has
    volunteered their own seat takes the other branch; both decisions
    live in spawn_options.auth_env.

    Construction itself lives in neo.core.engine.build_claude_options — the
    B6.5 seam — so this and neo_session._build_options can never drift
    apart again; this wrapper only extracts the system prompt from the
    CLI-style extra_flags.
    """
    from neo.core import engine

    sysprompt, _remaining = _split_system_prompt_from_flags(extra_flags)
    return engine.build_claude_options(
        workspace=workspace,
        model=model,
        task_number=task_number,
        requester=requester,
        store=store,
        session_uuid=session_uuid,
        resume=resume,
        system_prompt=sysprompt,
        system_job=system_job,
    )


async def _drain_sdk_query(
    prompt: str,
    options: Any,
    result: "RunResult",
    on_tool_call: Optional[Callable[[dict], None]],
    on_text_chunk: Optional[Callable[[str], None]],
    on_partial: Optional[Callable[[str], None]] = None,
    partial_retain: bool = False,
) -> None:
    """Iterate ``claude_agent_sdk.query()`` and fill ``result`` in place.

    Mirrors ``_process_line``'s contract for the CLI path: each
    AssistantMessage's TextBlocks fire on_text_chunk; each ToolUseBlock
    appends to result.tool_calls and fires on_tool_call. The terminal
    ResultMessage populates final_text + session_id.

    ``result.mcp_starved`` says that no connector tools came up, which is how
    every turn is started (engine.build_claude_options).
    """
    from claude_agent_sdk import (
        AssistantMessage,
        ResultMessage,
        SystemMessage,
        TextBlock,
        ToolUseBlock,
        query,
    )

    async for evt in query(prompt=prompt, options=options):
        if isinstance(evt, SystemMessage) and evt.subtype == "init":
            data = evt.data or {}
            sid = data.get("session_id")
            if sid:
                result.session_id = sid
            result.mcp_starved = _init_reports_starved(data) or result.mcp_starved
            result.raw_lines.append(json.dumps({"type": "system", **data}))
        elif isinstance(evt, AssistantMessage):
            for block in evt.content or []:
                if isinstance(block, ToolUseBlock):
                    tc = {"name": block.name, "input": block.input, "id": block.id}
                    result.tool_calls.append(tc)
                    if on_tool_call:
                        try:
                            on_tool_call(tc)
                        except Exception:
                            pass
                elif isinstance(block, TextBlock):
                    if (block.text or "").strip():
                        # Reply assembly is stream_drain's job — one policy.
                        if result.stream_acc is None:
                            from neo.core.stream_drain import TurnAccumulator
                            result.stream_acc = TurnAccumulator(on_partial=on_partial, retain_streamed=partial_retain)
                        result.stream_acc.add_text(block.text)
                        result.last_assistant_text = result.stream_acc.full_text()
                    if on_text_chunk:
                        try:
                            on_text_chunk(block.text)
                        except Exception:
                            pass
        elif isinstance(evt, ResultMessage):
            if evt.session_id:
                result.session_id = evt.session_id
            try:
                from neo.core.spawn_options import turn_cost_usd
                result.cost_usd += turn_cost_usd(evt)
            except Exception:  # noqa: BLE001
                pass
            # Same rule as the CLI path — stream_drain's policy.
            if result.stream_acc is not None:
                result.final_text = (
                    result.stream_acc.finalize(evt.result or "") or result.final_text
                )
                result.final_block = (
                    (result.stream_acc.last_text or "").strip() or result.final_block
                )
            else:
                result.final_text = (evt.result or "").strip() or result.final_text
                result.final_block = result.final_block or result.final_text
            if evt.is_error:
                # SDK ResultMessage.errors is list[str]|None — preserve
                # the surface so callers see the same "error" semantics
                # they get from the CLI path.
                err_bits = evt.errors or []
                result.error = (
                    "; ".join(str(e) for e in err_bits)
                    or f"sdk run failed (subtype={evt.subtype})"
                )


def _run_via_sdk(
    prompt: str,
    workspace: Path,
    *,
    session_uuid: Optional[str] = None,
    resume: bool = False,
    timeout_sec: int = 600,
    on_tool_call: Optional[Callable[[dict], None]] = None,
    on_text_chunk: Optional[Callable[[str], None]] = None,
    on_partial: Optional[Callable[[str], None]] = None,
    partial_retain: bool = False,
    extra_flags: Optional[list[str]] = None,
    store: Optional[Any] = None,
    thread_ts: Optional[str] = None,
    task_number: Optional[int] = None,
    model: Optional[str] = None,
    requester: Optional[str] = None,
    _is_retry: bool = False,
    system_job: Optional[str] = None,
) -> "RunResult":
    """Synchronous SDK runner — drop-in shape-equivalent of ``run_claude``.

    Wraps the async ``query()`` iterator with ``asyncio.run`` so callers
    that are sync (bot.py, voice_webhook.py) and async-via-to_thread
    (bg_task_runner.py) both get a regular RunResult back.

    A resume that crashes is retried once with a fresh session.
    """
    workspace.mkdir(parents=True, exist_ok=True)
    result = RunResult(session_id=session_uuid or "")
    try:
        options = _build_sdk_options(
            session_uuid=session_uuid,
            resume=resume,
            extra_flags=extra_flags,
            workspace=workspace,
            model=model,
            task_number=task_number,
            requester=requester,
            store=store,
            system_job=system_job,
        )
    except ImportError as e:
        result.error = (
            f"claude_agent_sdk not installed: {e}. "
            "Install with `pip install claude-agent-sdk`, or set "
            "RUNNER_BACKEND=cli to use the legacy subprocess path."
        )
        return result
    except Exception as e:  # noqa: BLE001
        from neo.core.spawn_options import Unauthorized
        if not isinstance(e, Unauthorized):
            raise
        # NO AUTHORISED PAYER, NO LAUNCH.
        result.meter = "refused"
        result.error = f"no authorized Claude credential for this turn ({e.reason})"
        log.warning("sdk launch refused: %s", e.reason)
        return result
    # Read the meter off the env that will actually run, rather than asking
    # the store a second time: a seat parked mid-turn would make the second
    # answer disagree with the spawn that really happened.
    try:
        from neo.core.spawn_options import (meter_of_env, attempt_of_env,
                                            payer_of_env)
        _oenv = getattr(options, "env", None)
        result.meter = meter_of_env(_oenv)
        # The router's attempt id for THIS launch (sdk_env stamps it), so the
        # settle row is keyed by the decision that actually ran.
        result.attempt_id = attempt_of_env(_oenv) or result.attempt_id
        result.payer = payer_of_env(_oenv, requester)
    except Exception:  # noqa: BLE001
        pass

    async def _runner(opts) -> None:
        try:
            await asyncio.wait_for(
                _drain_sdk_query(
                    prompt, opts, result, on_tool_call, on_text_chunk,
                    on_partial=on_partial,
                    partial_retain=partial_retain,
                ),
                timeout=timeout_sec,
            )
        except asyncio.TimeoutError:
            result.error = f"sdk run exceeded {timeout_sec}s timeout"

    try:
        asyncio.run(_runner(options))
    except Exception as e:  # network blow-up, auth failure, missing session, etc.
        log.exception("sdk run crashed")
        # Fall-back: if we were trying to RESUME a session and the SDK
        # crashed (commonly "No conversation found with session ID: ..."
        # when ~/.claude session storage rotated or the session_id is from
        # a different host), retry once with a fresh session. Prompts that
        # rely on task_recall already inline the prior context via the
        # prompt body, so we only lose SDK-side session continuity, which
        # is recoverable in subsequent turns. Crashing mid-call is not.
        if resume:
            log.warning(
                "sdk resume failed (session=%s); retrying once with fresh session",
                session_uuid,
            )
            try:
                fresh_options = _build_sdk_options(
                    session_uuid=None,
                    resume=False,
                    extra_flags=extra_flags,
                    workspace=workspace,
                    model=model,
                    task_number=task_number,
                    requester=requester,
                    store=store,
                    system_job=system_job,  # same payer decision as the first try
                )
            except ImportError as ie:
                result.error = f"sdk run crashed (and SDK gone on retry): {e}; {ie}"
                return result
            # Reset error so the retry can complete cleanly; keep raw_lines.
            result.error = ""
            try:
                asyncio.run(_runner(fresh_options))
                return result
            except Exception as e2:
                log.exception("sdk fresh-session retry also crashed")
                result.error = f"sdk run crashed (resume + fresh both failed): {e2}"
                return result
        result.error = f"sdk run crashed: {e}"

    return result


def _install_self_mod_guard(workspace, *, store, task_number,
                            requester_email: Optional[str] = None,
                            ) -> tuple[bool, Optional[str]]:
    """Super-admin gate for Neo self-modification, at the ONE choke point.

    Every surface reaches the brain through ``run()`` — Slack, email, Teams,
    voice, triage, automations and the web all import it — so installing the
    workspace guard here is the only way to cover them all. Wiring
    it per call site would leave out whichever surface someone forgot, and
    the hard gate would not be installed there.

    Requester resolution, in order:
      1. explicit ``requester_email`` — for callers that know who is asking
         but have no task row to read it from (email_channel);
      2. ``turn_requester(store, task)`` when store + task_number are known;
      3. None -> NO identity -> guarded like an unknown user.

    Idempotent, so the three web sites that already call it stay correct.
    Never raises: a broken guard must not kill a turn. Note the asymmetry --
    an ERROR here fails open (the turn runs unguarded) while an unknown
    requester fails CLOSED inside the guard itself.
    """
    try:
        from neo.core.workspace_guard import ensure_workspace_guard, turn_requester

        if store is None:
            return False, None  # no store = no roles; nothing to enforce against
        owner = None
        req = requester_email
        if task_number:
            try:
                base = store._base if hasattr(store, "_base") else store
                task = base.get_task(int(task_number)) or {}
                owner = task.get("owner_email")
                if req is None and task:
                    req = turn_requester(store, dict(task))
            except Exception:  # noqa: BLE001 — fall through with what we have
                pass
        active = ensure_workspace_guard(
            workspace, owner_email=owner, store=store, requester_email=req,
            task_number=task_number,
        )
        return bool(active), (req if req is not None else owner)
    except Exception:  # noqa: BLE001 — guard is best-effort, never kills a turn
        log.warning("self-mod guard wiring failed task=%s", task_number,
                    exc_info=True)
        return False, None


def _guard_tripwire(before, *, store, requester, task_number) -> None:
    """Did anything Neo owns change during a GUARDED turn?

    The PreToolUse hook is a guardrail, not a boundary (a turn can always
    write a script into its own workspace and run it), so every guarded turn
    is sampled before and after. Drift is logged at ERROR and pushed to the
    super admins. Never raises: a tripwire that breaks turns would be turned off.
    """
    try:
        from neo.core.workspace_guard import fingerprint_delta, tree_fingerprint

        delta = fingerprint_delta(before, tree_fingerprint())
        if not delta:
            return
        log.error("GUARD TRIPWIRE task=%s requester=%s: %s", task_number,
                  requester, "; ".join(delta))
        from neo.core.notify_user import notify_guard_breach
        from neo.core.self_improve import super_admin_emails

        for admin in super_admin_emails(store):
            notify_guard_breach(store, to_email=admin, requester=requester,
                                task_number=task_number, changes=delta)
    except Exception:  # noqa: BLE001
        log.warning("tripwire check failed task=%s", task_number, exc_info=True)


def _billing_block(requester, store, model=None):
    """spawn_options.billing_block, or None if it cannot be asked (the
    default policies never block, so an import failure must not either)."""
    try:
        from neo.core.spawn_options import billing_block
    except Exception:  # noqa: BLE001
        try:
            from neo.core.spawn_options import billing_block
        except Exception:  # noqa: BLE001
            return None
    try:
        return billing_block(requester, store, model=model)
    except Exception:  # noqa: BLE001
        log.warning("billing pre-flight failed", exc_info=True)
        return None


def run(
    prompt: str,
    workspace: Path,
    *,
    session_uuid: Optional[str] = None,
    resume: bool = False,
    claude_bin: str = "claude",
    timeout_sec: int = 600,
    on_tool_call: Optional[Callable[[dict], None]] = None,
    on_text_chunk: Optional[Callable[[str], None]] = None,
    on_partial: Optional[Callable[[str], None]] = None,
    partial_retain: bool = False,
    extra_flags: Optional[list[str]] = None,
    store: Optional[Any] = None,
    thread_ts: Optional[str] = None,
    task_number: Optional[int] = None,
    backend: Optional[str] = None,
    model: Optional[str] = None,
    requester_email: Optional[str] = None,
    clock: Optional[Any] = None,
    spoken: bool = False,
    system_job: Optional[str] = None,
) -> RunResult:
    """Dispatch to the SDK or legacy CLI runner based on RUNNER_BACKEND.

    ``spoken=True`` marks a turn that arrived on a LIVE call (the dispatcher
    decides: ``neo.web.routes.tasks._turn_is_spoken``). It adds exactly one
    surface rule to THIS turn's prompt — the first text block is a short
    spoken answer, details follow — and nothing else. Typed turns (the
    default) are byte-identical to before.

    ``clock`` (neo.core.turn_clock.TurnClock, optional) is the caller's
    per-turn phase clock; Neo's loop stamps it, and ``result.timings``
    carries it back.

    Defaults to ``sdk`` (in-process, MCPs load correctly). The
    Slack channel prod unit sets RUNNER_BACKEND=sdk explicitly; tests
    (the suites' conftest.py) set RUNNER_BACKEND=cli to keep the
    existing 500+ assertions hitting the well-exercised subprocess path
    until we have ~1-2 weeks of clean SDK runs in production.

    Explicit ``backend=`` overrides the env (used by the SDK-path tests
    in test_runner_sdk.py).
    """
    ensure_brain_auth()  # one shared identity for every surface
    _guarded, _guard_req = _install_self_mod_guard(
        workspace, store=store, task_number=task_number,
        requester_email=requester_email,
    )
    if _guarded:
        # The model must know the self-mod rules BEFORE it acts — a blocked
        # tool call teaches too late. Same choke point as the guard itself.
        try:
            from neo.core.workspace_guard import guard_preamble
            prompt = guard_preamble(_guard_req, task_number,
                                    store=store) + "\n" + prompt
        except Exception:  # noqa: BLE001 — the hook still enforces
            log.warning("guard preamble injection failed", exc_info=True)
    if spoken:
        # Voice-as-a-thread P1: the call's reader speaks the
        # first block the moment it posts, so shape THAT block for the ear.
        try:
            from neo.core.shared_prompts import spoken_turn_rule
            prompt = spoken_turn_rule(True) + "\n" + prompt
        except Exception:  # noqa: BLE001 — a typed-shape answer, not a failed turn
            log.warning("spoken-turn rule injection failed", exc_info=True)
    # ONE STATUS SOURCE (unification item 3): every turn that
    # knows its task writes the same rewritable kind='progress' row the
    # session daemon writes — the live pill reads rows, not transcript
    # tails. Composes with (never replaces) caller callbacks.
    _writer = None
    if store is not None and task_number:
        try:
            from neo.core.progress_rows import ProgressRowWriter
            _writer = ProgressRowWriter(store, task_number)
            _u_otc, _u_otx = on_tool_call, on_text_chunk

            def on_tool_call(tc, _w=_writer, _u=_u_otc):  # noqa: F811
                # The Neo loop sends a ready ActivityLine label ("step 7 ·
                # 2m 14s — Bash: git status"); the SDK stream sends only the
                # tool dict — render the richer one when it's there.
                line = (tc or {}).get("activity")
                if line:
                    _w.update(f"⏳ Working — {line}")
                else:
                    _w.tool((tc or {}).get("name"))
                if _u:
                    _u(tc)

            def on_text_chunk(t, _w=_writer, _u=_u_otx):  # noqa: F811
                _w.text(t)
                if _u:
                    _u(t)
        except Exception:  # noqa: BLE001 — status must never block a turn
            _writer = None
    _fp_before = None
    if _guarded:
        try:
            from neo.core.workspace_guard import tree_fingerprint
            _fp_before = tree_fingerprint()
        except Exception:  # noqa: BLE001
            log.warning("tripwire baseline failed", exc_info=True)
    _who = (requester_email or _guard_req)
    # Per-turn model routing (neo/core/turn_router): same policy as the
    # session path — only a Fable-pinned task is ever changed.
    if task_number is not None and store is not None:
        try:
            from neo.core import turn_router as _tr  # noqa: WPS433
            _task_row = store.get_task(int(task_number)) if hasattr(store, "get_task") else None
            if _task_row and (model or _task_row.get("model")):
                _routed = _tr.route({**_task_row, "model": model or _task_row.get("model")}, prompt, store,
                                    requester=_who)
                if _routed.get("routed"):
                    model = _routed.get("model")
        except Exception:  # noqa: BLE001 — routing never fails a turn
            log.warning("turn routing failed task=%s", task_number, exc_info=True)
    _dispatch_kw = dict(
        prompt=prompt, workspace=workspace, session_uuid=session_uuid,
        resume=resume, claude_bin=claude_bin, timeout_sec=timeout_sec,
        on_tool_call=on_tool_call, on_text_chunk=on_text_chunk,
        on_partial=on_partial, partial_retain=partial_retain,
        extra_flags=extra_flags, store=store, thread_ts=thread_ts,
        task_number=task_number, backend=backend, model=model,
        # WHO this turn acts for. Explicit requester wins; otherwise the
        # one the self-mod guard already resolved (task requester, else
        # task owner). None stays None — see _with_requester.
        requester=_who,
        clock=clock,
        # No person behind this turn: the NAMED system job that pays
        # (spawn_options.SYSTEM_JOBS). Ignored when a requester resolved.
        system_job=system_job,
    )
    # ORG BILLING POLICY PRE-FLIGHT (Neo onboarding). Under
    # ai_billing_policy=seat_only a requester with no usable seat gets NO
    # spawn at all — not an API-key turn — and the thread gets the
    # reconnect-seat message instead. Every other policy returns None here.
    _block = _billing_block(_who, store, _dispatch_kw.get("model"))
    if _block is not None:
        if _writer is not None:
            _writer.finish()
        log.info("turn parked: seat_only and no usable seat (requester=%s "
                 "reason=%s task=%s)", _who, _block.get("reason"), task_number)
        return RunResult(final_text=_block["message"], meter=_block["state"])
    # A FREE PERSONAL ACCOUNT paying with its OWN provider key (no seat): the
    # turn runs on that provider's model, never on a Claude model the org
    # would pay for. None for everyone else: nothing changes.
    try:
        from neo.core.spawn_options import personal_byok_model
        _own_model = personal_byok_model(_who, store, _dispatch_kw.get("model"))
    except Exception:  # noqa: BLE001
        _own_model = None
    if _own_model:
        _dispatch_kw["model"] = _own_model
    try:
        # SEAT FELL OVER → FINISH THE TURN ON THE API KEY.
        # A rate-limited seat is an exhausted allowance, not a broken turn.
        # The park-then-rerun loop lives ONCE in spawn_options so
        # turns and detached workers cannot drift: note_turn_meter parks the
        # seat, get_seat_token withholds it inside the cooldown, and the
        # re-run's auth_env lands on the org key — the cooldown IS the switch.
        # Safe to re-run: a seat refusal lands on the FIRST request, before
        # any text has streamed, so the retry is not a second answer.
        # run_with_seat_fallback SETTLES every attempt (ledger + task total
        # + meter log), the first one too — nothing is recorded again here.
        from neo.core.spawn_options import run_with_seat_fallback
        _res, _block = run_with_seat_fallback(
            lambda: _observed(_run_dispatch(**_dispatch_kw)), store=store,
            requester=_who, task_number=task_number, source="runner",
            system_job=system_job)
        if _block is not None:
            # seat_only: the parked seat is the end of the line.
            return RunResult(final_text=_block["message"], meter=_block["state"])
        return _res
    finally:
        if _writer is not None:
            _writer.finish()
        if _fp_before is not None:
            _guard_tripwire(_fp_before, store=store, requester=_guard_req,
                            task_number=task_number)


def _observed(res):
    """Stamp the launcher's ``pre_work`` evidence on a finished attempt
    (see RunResult.pre_work). Never raises; returns ``res``."""
    try:
        if getattr(res, "pre_work", None) is None:
            if getattr(res, "tool_calls", None):
                res.pre_work = False
            elif not (getattr(res, "last_assistant_text", "") or "").strip():
                res.pre_work = True
    except Exception:  # noqa: BLE001 — some fakes are frozen / slotted
        pass
    return res


def _audit_cards(prompt, extra_flags, res, task_number=None, workspace=None,
                 requester=None):
    """Card gates, AUDIT-ONLY on the Claude paths (Neo Goal 2 step 4): log
    what agent_loop's recipient/unrequested-outbound gates WOULD refuse on
    this reply and return ``res`` untouched. Measuring before enforcing — the
    external (Neo-loop) path is where they are enforced. Never raises."""
    try:
        text = getattr(res, "final_text", "") or ""
        if "[DRAFT_CARD" in text:
            from neo.core import agent_loop
            sysprompt, _ = _split_system_prompt_from_flags(extra_flags)
            agent_loop.audit_card_gates(
                system_prompt=sysprompt or "", context_prompt=prompt or "",
                text=text, tool_results=getattr(res, "tool_calls", None),
                label=f"path=claude task={task_number}")
    except Exception:  # noqa: BLE001 — an audit never touches the turn
        log.debug("card-gate audit skipped", exc_info=True)
    # Say what the foreground limit refused (when nothing was
    # handed off) and give every launched detach job its progress card.
    # Fail open: the reply is unchanged on any error.
    if workspace:
        try:
            from neo.core import foreground_budget as _fgb
            from neo.core import turn_epilogue as _te
            _budget = _fgb.take_turn_budget(workspace)
            _text = getattr(res, "final_text", "") or ""
            if _text.strip():
                res.final_text = _te.apply_from_budget(
                    _text, _budget, workspace, task_number=task_number,
                    tool_calls=getattr(res, "tool_calls", None),
                    requester=requester)
        except Exception:  # noqa: BLE001
            log.debug("turn epilogue skipped", exc_info=True)
    # Same shape: a reply that calls a detached job running when
    # its runner is not alive is LOGGED (metric line), never rewritten.
    if workspace:
        try:
            from neo.core import detach_honesty
            detach_honesty.audit(getattr(res, "final_text", "") or "", workspace,
                                 task_number=task_number,
                                 tool_calls=getattr(res, "tool_calls", None))
        except Exception:  # noqa: BLE001
            log.debug("detach honesty audit skipped", exc_info=True)
    return res


def _run_dispatch(
    *, prompt, workspace, session_uuid, resume, claude_bin, timeout_sec,
    on_tool_call, on_text_chunk, on_partial, partial_retain, extra_flags,
    store, thread_ts, task_number, backend, model, requester=None,
    clock=None, system_job=None,
) -> RunResult:
    from neo.core import providers  # local: providers imports RunResult from here at call time
    from neo.core import engine

    # THE SEAM (B6.5): engine.decide owns the model/backend choice for every
    # surface. A NON-CLAUDE MODEL NEVER REACHES THE CLAUDE BACKENDS — both of
    # them pass the id through spawn_options.resolve_model(), which returns
    # `model or <default>`, so an unrecognised id is handed STRAIGHT to the
    # Claude SDK (or CLI), which rejects it on its first turn.
    # Per-thread runtime: the task row may pin runtime="neo" to
    # opt THIS thread into Neo's loop. Fails to None — an unreadable store
    # must leave the thread on the DEFAULT harness (Claude Code).
    _runtime = None
    try:
        if store is not None and task_number:
            _runtime = (store.get_task(int(task_number)) or {}).get("runtime")
    except Exception:  # noqa: BLE001
        _runtime = None
    decision = engine.decide(model, backend=backend, runtime=_runtime)
    if decision.backend == engine.EXTERNAL:
        sysprompt, _ = _split_system_prompt_from_flags(extra_flags)
        # agent_loop wraps the raw completion: the tool loop by default
        # (super admins unguarded, other known users under the guard_rules
        # checks, unknown requesters tool-less; ECHO_EXTERNAL_TOOLS=0
        # disarms), else the one-shot transport with the honesty note
        # appended — the 3354 fix.
        from neo.core import agent_loop
        # decision.model, NOT the raw arg: the seam rewrites a Claude id (or
        # the default None) to its neo/claude-* routing form, and agent_loop
        # resolves its provider from the id it is handed.
        _ext = agent_loop.run_external_turn(
            model=decision.model,
            system_prompt=sysprompt or "",
            context_prompt=prompt,
            workspace=workspace,
            on_partial=on_partial,
            timeout_sec=timeout_sec,
            # The requester's own key, when they have one (BYOK).
            user=requester,
            store=store,
            task_number=task_number,
            # The same live progress row Claude turns feed — the loop was
            # the one path that never told the thread what it was doing.
            on_tool_call=on_tool_call,
            clock=clock,
        )
        # The Neo loop / one-shot transport put each model call on the
        # ledger as it went; settle must not write a second row.
        try:
            _ext.spend_ledgered = True
        except Exception:  # noqa: BLE001
            pass
        return _ext
    if clock is not None:
        from neo.core.turn_clock import ENGINE_CLAUDE_CODE
        clock.engine = clock.engine or ENGINE_CLAUDE_CODE
        clock.model = clock.model or model
    if decision.backend == engine.SDK:
        return _audit_cards(prompt, extra_flags, _run_via_sdk(
            prompt=prompt,
            workspace=workspace,
            session_uuid=session_uuid,
            resume=resume,
            timeout_sec=timeout_sec,
            on_tool_call=on_tool_call,
            on_text_chunk=on_text_chunk,
            on_partial=on_partial,
            partial_retain=partial_retain,
            extra_flags=extra_flags,
            store=store,
            thread_ts=thread_ts,
            task_number=task_number,
            model=model,
            requester=requester,
            system_job=system_job,
        ), task_number, workspace, requester=requester)
    return _audit_cards(prompt, extra_flags, run_claude(
        prompt=prompt,
        workspace=workspace,
        session_uuid=session_uuid,
        resume=resume,
        claude_bin=claude_bin,
        timeout_sec=timeout_sec,
        on_tool_call=on_tool_call,
        on_text_chunk=on_text_chunk,
        on_partial=on_partial,
        partial_retain=partial_retain,
        extra_flags=extra_flags,
        store=store,
        thread_ts=thread_ts,
        task_number=task_number,
        model=model,
        requester=requester,
        system_job=system_job,
    ), task_number, workspace, requester=requester)
