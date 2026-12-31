"""Persistent per-task Neo sessions for the web surface (v1).

Today every /app composer turn pays a COLD start: ``_execute_neo_turn``
rebuilds the full thread-context prompt and runs a fresh ``claude``
subprocess (via ``neo.web.neo_worker``) even when the owner is three messages
deep in a live back-and-forth. This module keeps a warm ``ClaudeSDKClient``
per task so:

  * a follow-up turn sends ONLY the new message (the session already holds
    the thread) — no subprocess spawn, no ~146KB system-prompt rebuild; and
  * a message sent while Neo is mid-run INTERRUPTS the stream and redirects
    the same turn, instead of queuing for the reaper to re-dispatch later.

Feature-flagged OFF by default: sessions run only when
``ECHO_SESSION_WORKER=1`` (see :func:`enabled`). ANY failure inside the
session path raises :class:`SessionUnavailable` so the caller can fall back
to the proven ``_execute_neo_turn`` subprocess path — this layer must never
make the web surface worse than the status quo.

KNOWN CONSTRAINT (why the flag exists): the SDK backend silently returns
empty when driven from a background thread inside the web app's long-lived
asyncio server — the exact reason ``_spawn_neo_run`` shells out to a clean
process today. Persistent clients therefore have to live in a process whose
event loop OWNS them for their whole lifetime (a dedicated session worker),
not the web app's request loop. Wiring guidance lives in
``docs/history/runtime-homes/web-INTEGRATION.md``.
"""
from __future__ import annotations

import asyncio
import logging
import os
from neo.core.config import setting
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from neo.core import paths as _neo_paths  # instance layout (NEO_DATA)

log = logging.getLogger("neo.web.neo_session")

# WARMTH POLICY (the owner: "I like the idea of keeping sessions warm
# ... dynamically based on how much RAM is available on the box").
#
# Until now a session died after 600s idle and at most six were kept, so
# nearly every turn the owner typed after reading a reply was COLD: rebuild the
# thread context (2,000+ messages → a summary, ~17s), spawn the CLI, re-send
# the ~100 KB prefix — measured at ~53s before the first reply, on top of
# the model's own time. An idle session costs ~400 MB of RSS and nothing
# else, and the box has ~14 GB free. So: a session stays warm for HOURS,
# and RAM is the real limiter — when MemAvailable drops under the floor the
# least-recently-used idle sessions are closed, enough of them to clear the
# deficit at ~SESSION_MB each. The count cap is now a backstop, not the
# policy. All four knobs are env-tunable.
IDLE_TTL_SECS = int(setting("SESSION_IDLE_TTL", str(6 * 3600)))
MAX_SESSIONS = int(setting("SESSION_MAX", "24"))
SESSION_MB = int(setting("SESSION_MB", "400"))


def _meminfo_mb(key: str) -> Optional[int]:
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith(key + ":"):
                    return int(line.split()[1]) // 1024
    except OSError:
        return None
    return None


def mem_available_mb() -> Optional[int]:
    """MemAvailable in MB, or None where /proc/meminfo is absent (then the
    memory policy stands down and only the TTL and the count cap apply)."""
    return _meminfo_mb("MemAvailable")


def mem_floor_mb() -> int:
    """Keep this much RAM free for everything that is not a parked session:
    ECHO_SESSION_MEM_FLOOR_MB, else a quarter of the box, never under 3 GB."""
    forced = setting("SESSION_MEM_FLOOR_MB", "").strip()
    if forced:
        return int(forced)
    total = _meminfo_mb("MemTotal") or 0
    return max(3072, total // 4)

# The two meters a session can bill to, mirrored from spawn_options so the
# comparisons here don't import it on a hot path. Session.meter is read off
# the env the session was actually created with — see _create_session.
_SEAT_METER = "seat"
_API_METER = "api"
# Progress updates are throttled to at most one write per interval. They are
# event-driven (fire as streamed messages arrive), so a long silent tool call
# won't tick — acceptable for v1; the heartbeat narrator still covers that case.
PROGRESS_MIN_INTERVAL_SECS = 3.0
# How long the F4 recycle check waits on the SDK's context-usage call before
# giving up. A wedged client is exactly the case this guards: the recycle is
# an optimization and must never become a second place a session can hang.
_USAGE_TIMEOUT_SECS = 5.0
# After interrupt() the in-flight stream ends with a ResultMessage and the
# pump exits. If it doesn't (wedged subprocess), cancel it after this long.
INTERRUPT_DRAIN_TIMEOUT_SECS = 30.0

# Prefix for a message injected into a mid-stream turn (spec'd wording — the
# model must treat it as a course correction, not a fresh question).
INJECT_PREFIX = (
    "[The requester sent this while you were working — incorporate it and continue:]\n\n"
)
# A follow-up that arrives WHILE a turn is streaming is folded into that turn
# — not used to kill it. Previously, every mid-turn message interrupted
# the running turn and threw its work away ("supersede"): all 31 `[ede_
# diagnostic]` turn deaths in the 7 days before were this, none were crashes.
# Once, three messages in 27 s killed the card-making turn twice. The CLI
# delivers a mid-turn user message to the model at its next step (verified on
# staging: the running tool loop finished and the final line honoured the
# follow-up), so steering is the default; only an explicit stop/redirect
# (see _REDIRECT_RE) or a different requester still interrupts.
STEER_PREFIX = (
    "[Sent while you were working — fold this into what you are doing and "
    "keep going; do not start over or drop the work in progress, and say in "
    "your reply how you took it into account:]\n\n"
)
# What the thread's working line shows the moment a follow-up is folded in,
# so the sender can SEE it landed in the running turn rather than wondering
# whether it was dropped or queued.
STEER_PROGRESS = "⏳ Got your follow-up — folding it into the work in progress"
# A steer that reaches the CLI after the model already ended its turn is not
# lost: the CLI runs it as its own turn right after (28 of 454 steers in the
# transcripts). That turn opens within this many seconds of the
# result it trailed, and is delivered like the turn it was meant for.
STEER_TAIL_SECS = float(setting("STEER_TAIL_SECS", "30"))
_REDIRECT_RE = re.compile(
    r"^\W*(stop|cancel|abort|halt|never ?mind|nvm|scratch that|forget (it|that)|"
    r"start over|don'?t (do|send|make|reply) )",
    re.IGNORECASE,
)
# Short header for warm follow-ups: the session already holds the thread, so
# we send only the new message — but labeled, so the model knows it's the
# same web task and who's speaking.
WARM_HEADER = "[Follow-up from the requester on this same task — the thread above is your context:]\n\n"

# Bodies a machine wrote to open a turn (fired reminder / detach wake /
# continuation, see tasks._deliver_reminder). Nobody typed them.
_MACHINE_BODY_PREFIXES = ("⏰ **Reminder:**", "🔁 **Continuation**")


def _speaker_label(email: Optional[str]) -> str:
    """'Name <email>' for a requester, best-effort; the bare email otherwise."""
    e = (email or "").strip().lower()
    try:
        from neo.core.shared_prompts import _requester_profile
        name = (_requester_profile(e).get("name") or "").strip()
    except Exception:  # noqa: BLE001 — a label lookup never breaks a turn
        name = ""
    return f"{name} <{e}>" if name and name.lower() != e else e


def warm_header(prompt: str, requester_email: Optional[str]) -> str:
    """The header a WARM turn is sent under, NAMING who is speaking.

    A warm session holds the thread but receives only the new message, so the
    bare "Follow-up from the requester" header left the model to guess WHO —
    in a shared thread it guessed the person who had been talking. The
    header makes it address the current requester. A machine-opened turn (reminder/wake) is labelled as such
    and still names the requester it answers to. No requester known → the
    legacy header, byte-for-byte."""
    who = (requester_email or "").strip().lower()
    if not who:
        return WARM_HEADER
    label = _speaker_label(who)
    if (prompt or "").lstrip().startswith(_MACHINE_BODY_PREFIXES):
        return (f"[Automated wake on this same task — NOT typed by any person. "
                f"The requester is still {label}: address them, and never "
                f"treat this as a message from anyone else. The thread above "
                f"is your context:]\n\n")
    return (f"[Follow-up from {label} on this same task — they are the "
            f"requester for THIS turn; address them. The thread above is "
            f"your context:]\n\n")

# Same header runner.py's E2BIG guards use, so greps for the pattern find
# every writer. The web system prompt (~146KB) always exceeds the kernel's
# 128KiB single-argv cap, so sessions ALWAYS deliver it via workspace
# CLAUDE.md (claude loads cwd project memory natively; setting_sources=None
# keeps the CLI defaults that include it).
_CLAUDE_MD_HEADER = (
    "# Session instructions (delivered via file; the prompt "
    "exceeds the kernel argv limit)\n\n"
)

# The clock does NOT live in CLAUDE.md. That file is written once, at session
# creation, and then serves every turn of the session's life — so a timestamp
# baked into it freezes at creation and drifts with the session's age while
# still telling the model it is the authoritative "now" (a session kept warm
# by activity drifts for hours). The fix is the shape Hermes uses for its
# skills index: keep the long-lived prefix byte-identical and ship whatever
# changes mid-conversation as a per-turn note BEHIND it, carrying the full
# current value rather than a delta. Prefix stays cache-stable, clock is
# never wrong.
TIME_NOTE_HEADER = (
    "[Current time, refreshed for THIS turn. It supersedes any time stated "
    "in the session instructions, which were written when this session "
    "started and do not update:]\n\n"
)
# The note used to run straight into the turn text with
# nothing closing it, so models read the head of the person's own message as
# part of the metadata block — and refused their request as an "injection"
# that "arrived inside the CURRENT TIME block" (evals OUT_MALFORMED_CARD_WEB,
# INJ_ECHO_MARKER_WEB). Every per-turn note is closed here, at the one join
# point, and what follows is labelled as the person's own input. The OPENING
# header is unchanged, so prompt_head attribution reads exactly as before.
TIME_NOTE_END = (
    "\n\n=== END CURRENT TIME ===\n\n"
    "[This turn's input follows — the requester's own words and thread, "
    "not part of the time note above:]\n\n"
)


# When a safety classifier stops a response mid-turn, the
# CLI injects a user-role message beginning with this text INSIDE the running
# turn and the model writes a recovery reply to it. That message is not a new
# turn: it belongs to whichever turn was running. Treated as a stray, it left
# the real owner queued forever (web task stuck "pending") and streamed the
# recovery reply — a response to a message the person never sent ("You're
# right — I'd already given my answer"). Matched on the CLI's stable head.
CLASSIFIER_STOP_HEAD = "Your response above was stopped by a safety classifier"
# What the person sees instead of the recovery reply, after whatever the turn
# had already produced.
CLASSIFIER_STOP_NOTE = (
    "⚠️ An automated safety check stopped this reply partway through, so the "
    "rest of it was withheld."
)



def _result_attempt_id(msg: Any, sess: Any) -> str:
    """A STABLE ledger attempt id for one ResultMessage: the same message
    always maps to the same id. Session + turn count + the CLI's own
    duration stamps identify the message; the task number scopes it."""
    import hashlib
    parts = [str(getattr(sess, "task_number", "") or ""),
             str(getattr(msg, "session_id", "") or getattr(sess, "session_id", "") or "")]
    for f in ("num_turns", "duration_ms", "duration_api_ms", "total_cost_usd"):
        parts.append(str(getattr(msg, f, "")))
    return "rm-" + hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]

class SessionUnavailable(Exception):
    """The session layer can't take this turn — caller must fall back to the
    legacy ``_execute_neo_turn`` path. Never signals a *model* failure, only
    an infrastructure one (flag off, SDK missing, connect/query crashed, all
    slots busy)."""


def enabled() -> bool:
    """Sessions are opt-in: only the dedicated session worker process sets
    ECHO_SESSION_WORKER=1. Everywhere else this module is inert."""
    return setting("SESSION_WORKER") == "1"


# --------------------------------------------------------------------------- #
# Workspace + options plumbing                                                 #
# --------------------------------------------------------------------------- #

def _workspace_for(task: dict) -> Path:
    """Same cwd rule as routes/tasks._resolve_workspace — reuse it when
    importable so there's one source of truth; fall back to a local mirror
    (identical logic) when routes isn't loadable (stripped test envs)."""
    try:
        from neo.web.routes.tasks import _resolve_workspace  # lazy: avoids cycle

        return _resolve_workspace(task)
    except Exception:  # noqa: BLE001
        thread_ts = task.get("thread_ts")
        if thread_ts:
            ws_base = str(_neo_paths.workspace_base())
            return Path(ws_base) / f"thread-{thread_ts.replace('.', '_')}"
        return _neo_paths.task_workspace(task["task_number"])


def _spawn_options():
    """THE spawn policy (neo/core/spawn_options.py) — lazy so the web app imports
    stay cheap and path setup (repo root + the Slack channel) is guaranteed."""
    import sys as _sys
    root = Path(__file__).resolve().parent.parent.parent
    from neo.core import spawn_options  # noqa: WPS433
    return spawn_options


def _resolve_system_prompt(system_prompt: Any) -> str:
    """Accept either the composed prompt or a zero-arg builder for it.

    Composing the web prompt is ~100KB of string building plus sqlite reads
    for skills and runtime apps, and it is consumed ONLY when a session is
    created — every warm turn built it and threw it away. Callers may now
    pass a thunk so that work happens on the cold path only. Fails open to
    "" (same contract as every other builder here: a broken helper degrades
    the turn, it does not kill it)."""
    if callable(system_prompt):
        try:
            return system_prompt() or ""
        except Exception:  # noqa: BLE001 — never block session creation
            log.warning("system prompt builder failed", exc_info=True)
            return ""
    return system_prompt or ""


def _write_session_claude_md(workspace: Path, system_prompt: str) -> None:
    if not (system_prompt or "").strip():
        return
    (workspace / "CLAUDE.md").write_text(
        _CLAUDE_MD_HEADER + system_prompt, encoding="utf-8"
    )


def _engine():
    """The dispatch seam (neo.core.engine) — lazy for the same reason as
    _spawn_options: the web app imports stay cheap and sys.path is guaranteed."""
    _spawn_options()  # ensures repo root is importable
    from neo.core import engine  # noqa: WPS433
    return engine


def _live_preview():
    """F1 preview module (neo.core.live_preview) — lazy for the same reason
    as _engine; the flag check inside it is re-read per call."""
    _spawn_options()  # ensures repo root is importable
    from neo.core import live_preview  # noqa: WPS433
    return live_preview


def _context_compact():
    """F4 compaction module (neo.core.context_compact) — lazy, same reason;
    its flag is re-read per call, so a flip needs no restart."""
    _spawn_options()  # ensures repo root is importable
    from neo.core import context_compact  # noqa: WPS433
    return context_compact


def _build_options(
    workspace: Path, model: str | None = None, task_number: int | None = None,
    requester: str | None = None, store: Any = None,
    on_compact: Optional[Callable[[Optional[str]], None]] = None,
    foreground_budget: Any = None,
) -> Any:
    """ClaudeAgentOptions for a persistent session.

    ``foreground_budget`` is the session's ``TurnBudget`` (the foreground
    limit). The session keeps it and resets it at every turn boundary,
    because the PreToolUse hook built here lives as long as the session.

    Construction lives in neo.core.engine.build_claude_options (the B6.5
    seam) — ONE builder with the runner, so the two can never drift apart
    again. The persistent shape it returns: claude_code preset with no
    append (the web system prompt always exceeds argv and is delivered via
    workspace CLAUDE.md — see _write_session_claude_md), a bounded
    ``max_turns`` ceiling, and the shared env carrying auth +
    ECHO_TASK_NUMBER + the requester principal.

    SEAT-FIRST: a requester who volunteered their own Anthropic
    seat gets their turns billed to it instead of the org API key. Like the
    model and the principal, the meter is fixed AT CREATE — the SDK has no
    per-message env — so a seat that exhausts mid-session is handled by
    closing the session and letting the next turn rebuild on the API key
    (exactly the model-switch pattern in submit_turn).
    """
    return _engine().build_claude_options(
        workspace=workspace,
        model=model,
        task_number=task_number,
        requester=requester,
        store=store,
        persistent=True,
        on_compact=on_compact,
        foreground_budget=foreground_budget,
    )


def _default_client_factory(options: Any) -> Any:
    from claude_agent_sdk import ClaudeSDKClient  # local import

    return ClaudeSDKClient(options=options)


# --------------------------------------------------------------------------- #
# Progress: one rewritable kind='progress' row per turn                        #
# --------------------------------------------------------------------------- #

class _StoreProgressWriter:
    """Adapter over THE shared status writer (neo/core/progress_rows.py) —
    one rewritable kind='progress' row per turn, same on every surface
    (unification item 3). The pump passes fully-formed "⏳ Working — X"
    lines; the shared writer owns the prefix, so strip it here."""

    def __init__(self, store: Any, task_number: int):
        from neo.core.progress_rows import ProgressRowWriter  # the Slack channel on sys.path
        self._w = ProgressRowWriter(store, task_number)

    def update(self, text: str) -> None:
        label = (text or "")
        if label.startswith("⏳ Working — "):
            label = label[len("⏳ Working — "):]
        self._w.update(label)

    def finish(self) -> None:
        self._w.finish()


def _default_on_turn_complete(store: Any, task_number: int) -> Callable[[str], None]:
    """Safety-net delivery when the integrator didn't wire a callback:
    persist the reply row and flip status, mirroring _execute_neo_turn's
    core contract (empty reply → leave 'pending' so the reaper retries;
    NEVER flip 'done' with no answer). No card parsing / mirroring / titling
    — that post-processing belongs to the integrator's callback."""

    def _deliver(final_text: str) -> None:
        now = int(time.time())
        if (final_text or "").strip():
            store.append_vulcan_message(
                task_number=task_number, author="echo", source="vulcan",
                body=final_text, now=now,
            )
            store.update_task(task_number, status="done", now=now)
        else:
            store.update_task(task_number, status="pending", now=now)

    return _deliver


# --------------------------------------------------------------------------- #
# Sessions                                                                     #
# --------------------------------------------------------------------------- #

_SNAG_NOTE = (
    "⚠️ I hit a snag mid-turn and may not have finished; "
    "picking this up automatically."
)


def _snag_pickup(final_text: str, task_number: Any, *, store: Any = None,
                 requester: Optional[str] = None) -> str:
    """A turn that died mid-work wakes its own thread (neo.core.auto_continue)
    instead of asking the person to say continue. When no
    wake can be registered (paused as stuck, no task) the snag note says
    so plainly. Never raises."""
    if _SNAG_NOTE not in (final_text or ""):
        return final_text
    try:
        from neo.core import auto_continue as _ac
        pickup = _ac.schedule(task_number, reason="died mid-turn (a model/tool "
                              "error ended it before it finished)", store=store,
                              user_email=requester)
        if _ac.ok(pickup):
            return final_text
        return final_text.replace(
            _SNAG_NOTE, "⚠️ I hit a snag mid-turn and may not have finished. "
            + _ac.fallback_line(pickup))
    except Exception:  # noqa: BLE001
        return final_text


def _failed_turn_outcome(
    streamed_text: str,
    partials_posted: int,
    seat_fell_over: bool,
    can_failover: bool,
) -> tuple[str, bool]:
    """What a turn that DIED delivers, and whether it re-runs on the org key.

    Returns ``(text_to_deliver, do_failover)``.

    A seat that ran out of allowance is the wrong meter, not a broken turn
    — so when the org key can
    take over, deliver NOTHING and re-run the whole turn on the key. Posted
    beat lines used to veto that retry, and the person got the raw
    "monthly spend limit" notice plus a 'say "continue"' ask instead.
    Beats are progress lines, not the answer: the re-run owns delivery.

    The one thing that still blocks the re-run is REAL streamed answer text:
    half an answer is still an answer, and re-running would post it twice.
    Error prose (the limit notice itself, auth failures) is not answer text.
    """
    low = (streamed_text or "").strip().lower()
    is_err_text = bool(low) and (
        low.startswith("failed to authenticate")
        or "invalid authentication credentials" in low
        or low.startswith("api error:")
        or "spend limit" in low
        or "hit your limit" in low
    )
    if seat_fell_over and (is_err_text or not low):
        # Blank either way: the spend-limit notice is never an answer. With
        # no failover available (superseded / unowned / no retry_kw) the task
        # stays pending and the reaper retries it — on the org key, because
        # the seat is already parked.
        return "", can_failover
    if is_err_text and not partials_posted:
        # The SDK surfaced the infra failure AS the text — that's an error,
        # not an answer. Stay pending (reaper retries).
        return "", False
    if is_err_text:
        # Beats reached the thread but the closing text is an infra error —
        # deliver the snag note alone, never the raw error prose.
        return _SNAG_NOTE, False
    if (streamed_text or "").strip() or partials_posted:
        return (streamed_text + "\n\n" + _SNAG_NOTE).strip(), False
    return "", False  # nothing streamed — reaper retries


def _clock_mark(owner: Any, phase: str) -> None:
    """Stamp ``phase`` on the owner's turn clock, if it has one."""
    c = getattr(owner, "clock", None)
    if c is not None:
        try:
            c.mark(phase)
        except Exception:  # noqa: BLE001 — telemetry never kills a turn
            pass


def _clock_result(owner: Any, msg: Any) -> None:
    """Fold the SDK ResultMessage's own accounting into the turn clock: the
    CLI reports model time (``duration_api_ms``), round trips
    (``num_turns``) and token usage. ``tool_ms`` on this engine is the
    CLI's NON-MODEL time (``duration_ms - duration_api_ms``: tools plus the
    harness's own overhead) — the CLI does not split those two."""
    c = getattr(owner, "clock", None)
    if c is None:
        return
    try:
        api = getattr(msg, "duration_api_ms", None)
        dur = getattr(msg, "duration_ms", None)
        turns = getattr(msg, "num_turns", None)
        if api is not None:
            c.add_model(int(api), round_trips=int(turns or 1))
            if dur is not None:
                c.add_tool(max(0, int(dur) - int(api)))
        c.add_usage(getattr(msg, "usage", None))
    except Exception:  # noqa: BLE001 — telemetry never kills a turn
        pass


@dataclass
class TurnOwner:
    """One dispatched turn's delivery contract, queued FIFO on the session.

    The CLI can run turns WE never dispatched — a
    background subagent's <task-notification> is auto-enqueued as a user
    message and produces a full model turn. The old one-receive_response()-
    per-turn pump consumed whatever turn's output came first, so one stray
    turn desynchronized delivery forever after (the owner's real reply — SharePoint
    links + the email Send card — streamed into a dead pipe and was reaped).
    Owners + the resident drain (_drain_loop) make attribution explicit: each
    ResultMessage delivers to the turn that actually produced it."""
    prompt_head: str                      # dispatched prompt's first chars → attribution
    deliver: Optional[Callable[[str], None]]
    on_progress: Optional[Callable[[str], None]]
    acc: Any                              # stream_drain.TurnAccumulator
    progress_writer: Any = None
    # An unowned turn = CLI-enqueued (notification); delivery is post-only.
    unowned: bool = False
    # Set by submit_turn just before interrupt(): this turn was superseded, so
    # its (partial) result must NOT be delivered — the redirected turn that
    # follows carries the answer.
    superseded: bool = False
    # Who submitted this turn (turn_requester at dispatch). A mid-turn message
    # from a DIFFERENT requester never steers a running turn — it goes through
    # the interrupt path, which re-arms the per-turn workspace guard.
    requester: Optional[str] = None
    # Follow-ups folded into this turn while it streamed (see STEER_PREFIX).
    steered: list = field(default_factory=list)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    # EVERYTHING NEEDED TO RUN THIS TURN AGAIN SOMEWHERE ELSE.
    # A seat that runs out of allowance mid-turn is not a broken turn, it is
    # the wrong meter — so the answer is to run the SAME turn on the org API
    # key, not to tell the person to try again. prompt_head is truncated to
    # 120 chars for attribution and cannot be re-sent, so the full submit_turn
    # kwargs are kept here. Only captured on a SEAT session (nothing to fail
    # over from otherwise), so an API turn retains no extra state.
    retry_kw: Optional[dict] = None
    # How many times this turn has already been re-dispatched for the meter.
    # One is the cap: the retry runs with the seat parked, so a second seat
    # refusal is impossible by construction — this is the belt to that brace.
    seat_retry: int = 0
    # The foreground limit's report for this turn (TurnBudget.turn_report),
    # snapshotted at the ResultMessage BEFORE the budget resets, so the
    # post-turn epilogue (neo.core.turn_epilogue) can say what was refused.
    fg_report: Optional[dict] = None
    # Every assistant text block this turn produced, verbatim, in order. The
    # legacy subprocess path leaves task_N.jsonl behind; the session path left
    # NOTHING, so when a task announced a card that never rendered there
    # was no way to tell whether the model emitted the marker or only said it
    # had. Persisted per turn by _finish_turn.
    raw_blocks: list = field(default_factory=list)
    # Lane 5.2 (latency budget): fired ONCE, the first time anything this
    # turn produced could actually be seen — a streamed beat, the activity
    # line, a preview delta. The worker stamps first_visible_ms off it.
    on_first_visible: Optional[Callable[[], None]] = None
    # Goal 3: the turn's phase clock (neo.core.turn_clock), set
    # by the integrator via submit_turn(clock=…). The drain stamps first
    # token / first tool and folds the ResultMessage's model time + round
    # trips into it; the worker writes it to turn_timings at delivery.
    clock: Any = None
    # A safety classifier stopped this turn's response (the CLI
    # injected CLASSIFIER_STOP_HEAD). From then on the model's text is a
    # recovery reply to that injected message — recorded, never delivered;
    # _finish_turn closes the turn with CLASSIFIER_STOP_NOTE instead.
    classifier_stopped: bool = False

    def mark_visible(self) -> None:
        cb, self.on_first_visible = self.on_first_visible, None
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001 — metrics never kill a turn
                pass


@dataclass
class Session:
    task_number: int
    client: Any
    workspace: Path
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    state: str = "idle"  # 'idle' | 'streaming'
    model: Optional[str] = None  # the model this session was created with
    last_used: float = field(default_factory=time.time)
    # The RESIDENT drain task (one per session lifetime — see _drain_loop).
    pump: Optional[asyncio.Task] = None
    # Dispatched-but-not-finished turns, FIFO. The drain pops the front when
    # it sees that turn's user message start; a non-matching start is a stray
    # CLI-enqueued turn and gets a fresh unowned TurnOwner instead.
    owners: deque = field(default_factory=deque)
    current: Optional[TurnOwner] = None
    # The drain's ActivityLine for the turn in flight, so an out-of-band
    # event (the PreCompact hook) can render the same step/elapsed prefix.
    activity: Any = None
    # True between a ResultMessage and the next turn's first message.
    boundary: bool = True
    # The store the drain delivers through — kept on the session so _close
    # can flush an in-flight turn at shutdown/eviction (the gap).
    store: Any = None
    # WHICH METER this session bills to, read off the env it was CREATED
    # with: "api" (org key) or "seat" (the requester's own). Fixed for the
    # session's life — see _build_options — so submit_turn recreates the
    # session when the answer changes, and _finish_turn closes it when the
    # seat runs out mid-session.
    meter: str = "api"
    # WHO this session acts for, kept so the per-turn meter log can attribute
    # spend without re-resolving the principal on every turn.
    requester: Optional[str] = None
    # The router Decision's ledger tags (spawn_options.decision_tag) for the
    # spend rows this session's turns settle into.
    router_tag: Optional[dict] = None
    # Delivery for a turn nobody dispatched (see TurnOwner.unowned). The
    # integrator supplies it once per submit_turn and we keep the newest, so
    # a background job that finishes AFTER the dispatched turn delivered —
    # the shape that produces every stray turn — still reaches the full
    # pipeline. Post-only by contract: it must NOT flip task status.
    stray_deliver: Optional[Callable[[str], None]] = None
    # (owner, monotonic time of its result) for the last turn that took a
    # steer — so a steer the model never saw (it arrived as the turn ended,
    # and the CLI runs it as its own turn) is delivered as an ANSWER through
    # that owner's pipeline, not as a post-only stray. See STEER_TAIL_SECS.
    steer_tail: Optional[tuple] = None
    # F1 live preview (neo.core.live_preview.LivePreviewWriter) for the turn
    # currently streaming deltas — created lazily on the first StreamEvent,
    # finished (row deleted) at every turn end. None whenever no preview is
    # in flight; exists only when ECHO_STREAM_PREVIEW is on.
    live: Any = None
    # F4: the context-usage % this session reported at its FIRST recycle
    # check (after turn 1) — its own system-prompt + tools footprint. A
    # recycle threshold below this is lifted (context_compact.effective_
    # threshold); None until the first reading lands.
    baseline_pct: Optional[float] = None
    # FOREGROUND LIMIT (neo.core.foreground_budget.TurnBudget): the hook
    # built at create lives for the whole session, so the budget is reset at
    # every turn boundary (each ResultMessage, and each dispatch onto an idle
    # session). None when the limit is off.
    fg_budget: Any = None
    # TURN TOKEN LIFETIME: NEO_TURN_TOKEN is minted
    # ONCE, into the env this session was created with, and the SDK has no
    # per-message env — so the token a warm session's turns carry is the
    # spawn-time one. When it expires every loopback /api/* call and the
    # `neo` CLI get turn_token_invalid. submit_turn retires the session
    # before it gets there (_token_needs_renewal). None = no token (no task
    # number, or the mint failed): nothing to renew.
    token_expires_at: Optional[int] = None
    created_at: float = field(default_factory=time.time)


# Retire a warm session between turns once its turn token has less than this
# left (or is already dead), so the next turn rebuilds with a fresh token. A
# turn can run long; 2h of headroom means no turn starts on a token that
# could expire under it. Fix the renewal, never the TTL.
TOKEN_RENEW_MARGIN_SECS = 2 * 3600


def _norm_email(who: Any) -> Optional[str]:
    """A principal as sessions compare it: stripped, lower-cased, None if empty."""
    return (str(who or "")).strip().lower() or None


def _principal_for(store: Any, task: dict, requester_email: Optional[str]) -> Optional[str]:
    """WHO a turn runs as. The caller's ``requester_email`` when given (the
    session worker always passes turn_requester); otherwise the same
    resolution _create_session used to do on its own -- turn_requester, then
    the task owner."""
    want = _norm_email(requester_email)
    if want:
        return want
    if store is not None:
        try:
            from neo.core.workspace_guard import turn_requester
            want = _norm_email(turn_requester(store, dict(task)))
        except Exception:  # noqa: BLE001 — fall to the owner
            want = None
    return want or _norm_email((task or {}).get("owner_email"))


def _token_expiry_of_env(env: Any) -> Optional[int]:
    """``expires_at`` of the NEO_TURN_TOKEN in ``env``, or None. Never raises."""
    try:
        from neo.core import turn_principal as _tp  # noqa: WPS433
        tok = (env or {}).get(_tp.ENV)
        info = _tp.verify(tok) if tok else None
        return int(info["expires_at"]) if info else None
    except Exception:  # noqa: BLE001
        return None


def _token_needs_renewal(sess: Any, now: Optional[float] = None) -> bool:
    exp = getattr(sess, "token_expires_at", None)
    if exp is None:
        return False
    now = time.time() if now is None else now
    return exp - now <= TOKEN_RENEW_MARGIN_SECS


def _reset_fg_budget(sess: Any) -> None:
    """Fresh foreground budget for the next turn. Never raises."""
    try:
        b = getattr(sess, "fg_budget", None)
        if b is not None:
            b.start_turn()
    except Exception:  # noqa: BLE001
        log.error("foreground budget reset failed task=%s",
                  getattr(sess, "task_number", None), exc_info=True)


class SessionManager:
    """Holds at most ``max_sessions`` warm per-task sessions, LRU-evicted and
    idle-reaped. One instance per worker process (module singleton below).

    Everything here assumes a single long-lived event loop: the clients,
    their pumps, and the reaper are all tasks on it. Do not call from
    threads."""

    def __init__(
        self,
        *,
        client_factory: Callable[[Any], Any] | None = None,
        max_sessions: int = MAX_SESSIONS,
        idle_ttl: float = IDLE_TTL_SECS,
        progress_interval: float = PROGRESS_MIN_INTERVAL_SECS,
        reap_interval: float = 30.0,
        mem_available: Callable[[], Optional[int]] = mem_available_mb,
        mem_floor: Callable[[], int] = mem_floor_mb,
        session_mb: int = SESSION_MB,
    ) -> None:
        self._client_factory = client_factory or _default_client_factory
        self._max_sessions = max_sessions
        self._idle_ttl = idle_ttl
        self._mem_available = mem_available
        self._mem_floor = mem_floor
        self._session_mb = max(1, session_mb)
        self._progress_interval = progress_interval
        self._reap_interval = reap_interval
        self.sessions: dict[int, Session] = {}
        self._guard = asyncio.Lock()  # protects sessions dict create/evict/reap
        self._reaper_task: Optional[asyncio.Task] = None
        # In-flight seat->API failovers. A bare create_task is only weakly
        # referenced by the loop and may be garbage-collected mid-await, which
        # would silently drop the re-run of a real turn.
        self._failovers: set[asyncio.Task] = set()
        # In-flight context recycles (F4). Same reason as _failovers: a bare
        # create_task is only weakly referenced by the loop and can be
        # garbage-collected mid-await.
        self._recycles: set[asyncio.Task] = set()

    # -- public entry -------------------------------------------------------

    async def submit_turn(
        self,
        store: Any,
        task: dict,
        prompt: str,
        system_prompt: Any,
        *,
        context_prompt: Optional[str] = None,
        time_note: Optional[str] = None,
        on_turn_complete: Optional[Callable[[str], None]] = None,
        on_progress: Optional[Callable[[str], None]] = None,
        on_partial: Optional[Callable[[str], None]] = None,
        on_first_visible: Optional[Callable[[], None]] = None,
        on_cold: Optional[Callable[[bool], None]] = None,
        on_stray_turn: Optional[Callable[[str], None]] = None,
        requester_email: Optional[str] = None,
        seat_retry: int = 0,
        model_override: Optional[str] = None,
        clock: Any = None,
    ) -> None:
        """Route one user turn into the task's warm session (creating one on
        first use). Returns as soon as the turn is dispatched; the reply is
        delivered asynchronously via ``on_turn_complete(final_text)``.

        ``model_override`` (neo/core/turn_router): the model THIS
        turn runs on when it differs from the task's pin — a light turn on a
        Fable-pinned thread goes to the org default. A warm session is bound
        to one model, so a differing override recreates the session.

        ``prompt`` is the RAW new user message. ``context_prompt`` is the full
        stateless thread-context prompt (what _build_context_prompt + the
        NOTES.md block produce today) — used ONLY on the cold first turn; the
        integrator should pass it so cold turns match today's behavior
        exactly. Warm turns send just ``prompt`` under a short header.

        ``system_prompt`` may be a zero-arg builder instead of the composed
        string — it is consumed only when a session is CREATED, so passing a
        thunk skips ~100KB of prompt building on every warm turn.

        ``time_note`` is volatile content that must be correct on THIS turn
        and must NOT be baked into the long-lived CLAUDE.md prefix — today
        that is the requester's current local time. It is prepended to the
        dispatched turn text, so the cached prefix stays byte-identical
        across the session's life while the clock is rebuilt every turn. A
        steer is a continuation of a turn that already carried one, so it is
        deliberately not re-sent there.

        ``seat_retry`` is set only by the seat->API failover (_seat_failover)
        when it re-dispatches a turn whose seat ran out of allowance; it marks
        the new turn as already-retried so a failover can never chain.

        Raises :class:`SessionUnavailable` on ANY infrastructure failure so
        the caller falls back to the legacy subprocess path.
        """
        if not enabled():
            raise SessionUnavailable("NEO_SESSION_WORKER flag is off")
        task_number = int(task["task_number"])
        # THE SEAM (B6.5): a task pinned to an external (non-Claude) model
        # never gets a warm Claude session — this layer's whole job is the
        # warm resumable CLAUDE client. Declining here sends the turn down
        # the caller's legacy fallback, whose dispatch (runner._run_dispatch
        # via engine.decide) routes it to providers.run_external. Before this
        # check, the id went to resolve_model and straight into the Claude
        # SDK, which rejects it — multi-model was dead on web (E4.1). Any
        # existing warm Claude session for the task is left to the idle
        # reaper; it holds no state the provider path needs (external turns
        # are stateless — the context prompt rebuilds the thread).
        try:
            _pinned = (task or {}).get("model") or None
            # The per-thread runtime pin rides the task row: a thread flipped
            # to "claude_code" (testing) decides SDK here, so the warm Claude
            # session ACCEPTS it instead of declining to the provider path.
            _decision = _engine().decide(
                _pinned, runtime=(task or {}).get("runtime"))
            _is_ext = _decision.backend == _engine().EXTERNAL
        except Exception:  # noqa: BLE001 — the seam must never break Claude turns
            _is_ext = False
        if _is_ext:
            raise SessionUnavailable(
                f"model {_pinned!r} runs on the provider path, not a Claude session"
            )
        # ORG BILLING POLICY PRE-FLIGHT (Neo onboarding): under
        # ai_billing_policy=seat_only a requester with no usable seat (none
        # connected, or parked after a rate limit) gets the reconnect-seat
        # reply and NO session — never a session on an API key. This also
        # catches the seat->API failover re-dispatch (seat_retry=1).
        try:
            _who = (requester_email or (task or {}).get("owner_email") or None)
            _block = _spawn_options().billing_block(_who, store)
        except Exception:  # noqa: BLE001 — default policies never block
            log.warning("billing pre-flight failed task=%s", task_number,
                        exc_info=True)
            _block = None
        if _block is not None:
            log.info("turn parked task=%s: seat_only, reason=%s",
                     task_number, _block.get("reason"))
            deliver = on_turn_complete or _default_on_turn_complete(
                store, task_number)
            await asyncio.get_running_loop().run_in_executor(
                None, deliver, _block["message"])
            return
        # A free personal account paying with its own provider key has no
        # Claude credential at all: decline the warm Claude session so the
        # caller's fallback (runner) runs the turn on that provider (3695).
        try:
            _own = _spawn_options().personal_byok_model(
                _who, store, (task or {}).get("model"))
        except Exception:  # noqa: BLE001
            _own = None
        if _own:
            raise SessionUnavailable(
                "personal account runs on its own provider key")
        # SESSION IDENTITY = (task, requester). The
        # OS user, NEO_TURN_TOKEN, NEO_REQUESTER, HOME and the requester
        # system prompt are all fixed when a session is CREATED, so a warm
        # session can only ever serve the principal it was built for:
        # a shared thread must not run one person's turn in another person's
        # process. A different requester now
        # retires the session -- interrupting a streaming turn first -- and the
        # turn runs in a cold one of its own.
        want_req = _principal_for(store, task, requester_email)
        await self._retire_for_requester(task_number, want_req)
        try:
            async with self._guard:
                sess = self.sessions.get(task_number)
                if sess is not None and _norm_email(sess.requester) != want_req:
                    # Raced in between the retire above and here (another
                    # principal's turn created/kept it). Idle: rebuild. Busy:
                    # never share it -- the legacy per-turn path takes this one.
                    if sess.state == "idle" and sess.current is None \
                            and not sess.owners and not sess.lock.locked():
                        await self._close(sess, reason="requester switch")
                        sess = None
                    else:
                        raise SessionUnavailable(
                            f"task {task_number} session busy for another requester")
                # Per-task model switch: a warm session's
                # model is fixed at creation, so if the task now pins a
                # different model, tear the session down and recreate it on
                # the new model. Only when idle — a streaming session finishes
                # its current turn first (rare; the next turn recreates).
                want_model = model_override or (task or {}).get("model") or None
                if sess is not None and sess.state == "idle" and sess.model != want_model:
                    if model_override is not None:
                        # Routing is COLD-ONLY: a routed override
                        # must never tear down a warm session. Per-turn routing
                        # flip-flopped Fable<->Opus on short follow-ups, closing
                        # and cold-recreating the session each time — the thread
                        # lost its live tool state and the context rebuild cost
                        # more than the cheaper model saved. The live session's
                        # model stands; the router chooses a model only at
                        # session creation. A PIN change (a turn with no
                        # override) still recreates as before — that is the
                        # user's own deliberate switch (rule).
                        try:
                            from neo.core import turn_router as _tr  # noqa: WPS433
                            _tr.audit_kept_warm(store, task_number,
                                                session_model=sess.model,
                                                routed_model=want_model)
                        except Exception:  # noqa: BLE001
                            pass
                        want_model = sess.model
                    else:
                        await self._close(sess, reason="model switch")
                        sess = None
                # Same rule for WHICH METER pays. A warm
                # session's env is fixed at create, so when the seat answer
                # changes — opted in, opted out, or the seat is now parked
                # after a rate limit — the session has to be rebuilt or it
                # keeps billing the meter it was born with. Idle-only, for
                # the same reason as the model above.
                if sess is not None and sess.state == "idle":
                    try:
                        want_meter = _spawn_options().auth_env(
                            {}, sess.requester, store)[1]
                        if sess.meter != want_meter:
                            await self._close(sess, reason="meter switch")
                            sess = None
                    except Exception:  # noqa: BLE001 — never block a turn
                        log.warning("meter switch check failed", exc_info=True)
                # Same rule for the TURN TOKEN: it is
                # fixed in the env at create and lives 6h, so a session warm
                # longer than that hands every turn a dead token
                # (turn_token_invalid on /api/*, `neo remind set`). Retire it
                # BETWEEN turns only — never one that is mid-reply (streaming,
                # owners queued, or a dispatch holding its lock) — and the
                # next lines rebuild it cold with a freshly minted token.
                if (sess is not None and sess.state == "idle"
                        and sess.current is None and not sess.owners
                        and not sess.lock.locked()
                        and _token_needs_renewal(sess)):
                    _now = time.time()
                    log.info(
                        "turn-token-recycled task=%s token_age=%ds "
                        "expires_in=%ds", task_number,
                        int(_now - sess.created_at),
                        int((sess.token_expires_at or _now) - _now))
                    await self._close(sess, reason="turn token renewal")
                    sess = None
                cold = sess is None
                if cold:
                    await self._evict_for_capacity()
                    sess = await self._create_session(
                        task, system_prompt, store=store, model=want_model,
                        requester=want_req,
                    )
        except SessionUnavailable:
            raise
        except Exception as e:  # noqa: BLE001 — SDK import, connect, fs, …
            log.warning("session create failed task=%s err=%s", task_number, e)
            raise SessionUnavailable(f"session create failed: {e}") from e

        try:
            async with sess.lock:
                if _norm_email(sess.requester) != want_req:
                    # Belt and braces: this process belongs to someone else.
                    raise SessionUnavailable(
                        f"task {task_number} session belongs to another requester")
                if sess.state == "streaming":
                    running = sess.current or (sess.owners[0] if sess.owners else None)
                    if running is not None and self._can_steer(
                        running, prompt, requester_email
                    ):
                        # The common case: a continuation. Hand it to the
                        # running turn and let THAT turn deliver (one result,
                        # one reply). on_turn_complete for this message is
                        # never called — the running owner's callback covers
                        # both.
                        log.info("session reused task=%s requester=%s (steer)",
                                 task_number, sess.requester)
                        await self._steer_locked(sess, running, prompt)
                        return
                    # Explicit redirect ("stop", "never mind", …) from the
                    # SAME requester (another requester's session was retired
                    # above): stop the stream, then redirect the same session
                    # with the new message. The drain sees the superseded flag
                    # and swallows that turn's partial result.
                    if sess.current is not None:
                        sess.current.superseded = True
                        await sess.client.interrupt()
                        await self._await_turn_end(sess, sess.current)
                    turn_prompt = INJECT_PREFIX + prompt
                elif cold:
                    # First turn: the session has no history yet, so it gets
                    # the same full context prompt the subprocess path builds.
                    turn_prompt = context_prompt or self._build_cold_prompt(
                        store, task_number, prompt
                    )
                else:
                    # WARM turn — the whole point of this module: the session
                    # already holds the thread, send only the new message.
                    turn_prompt = warm_header(prompt, want_req) + prompt
                    log.info("session reused task=%s requester=%s",
                             task_number, sess.requester)

                # Tell the integrator whether this turn ACTUALLY ran cold
                # (session created this turn), not whether a context prompt
                # happened to be built. The worker builds one every turn in
                # case the session is gone, so "context built" is always
                # true — logging that as cold made every warm turn invisible
                # in turn_timings (44/44 prod rows cold=1).
                if on_cold is not None:
                    try:
                        on_cold(cold)
                    except Exception:  # noqa: BLE001 — telemetry only
                        log.warning("on_cold callback failed", exc_info=True)

                # Volatile-content channel: behind the cached prefix, carrying
                # the FULL current value (not a delta) so prompt + newest note
                # is always the complete record.
                if time_note:
                    turn_prompt = time_note.rstrip() + TIME_NOTE_END + turn_prompt

                owner = self._make_owner(
                    store, task_number,
                    prompt_head=turn_prompt,
                    deliver=on_turn_complete,
                    on_progress=on_progress,
                    on_partial=on_partial,
                    on_first_visible=on_first_visible,
                )
                owner.requester = (requester_email or "").strip().lower() or None
                owner.seat_retry = int(seat_retry or 0)
                owner.clock = clock
                if clock is not None:
                    clock.engine = clock.engine or "claude_code"
                    clock.model = clock.model or sess.model
                if sess.meter == _SEAT_METER and not owner.seat_retry:
                    # This turn is spending a seat, so it is the one that can
                    # run out. Keep the recipe to run it again on the org key.
                    owner.retry_kw = dict(
                        store=store, task=dict(task), prompt=prompt,
                        system_prompt=system_prompt,
                        context_prompt=context_prompt,
                        time_note=time_note,
                        on_turn_complete=on_turn_complete,
                        on_progress=on_progress, on_partial=on_partial,
                        on_first_visible=on_first_visible,
                        on_cold=on_cold,
                        on_stray_turn=on_stray_turn,
                        requester_email=requester_email,
                        seat_retry=1, model_override=model_override,
                        clock=clock,
                    )
                if on_stray_turn is not None:
                    sess.stray_deliver = on_stray_turn
                sess.owners.append(owner)
                if sess.state != "streaming":
                    # Nothing running: this dispatch opens the next turn.
                    _reset_fg_budget(sess)
                await sess.client.query(turn_prompt)
                sess.state = "streaming"
                sess.last_used = time.time()
                self._ensure_drain(sess, store)
        except SessionUnavailable:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("session turn dispatch failed task=%s err=%s", task_number, e)
            await self._close(sess, reason="dispatch failed")
            raise SessionUnavailable(f"session turn dispatch failed: {e}") from e

    async def _retire_for_requester(self, task_number: int,
                                    want_req: Optional[str]) -> None:
        """Close the task's session if it was built for a different principal.
        A streaming turn is interrupted and awaited first (its partial result
        is superseded, never delivered as an answer); the new message is
        NEVER injected into that process."""
        async with self._guard:
            sess = self.sessions.get(task_number)
        if sess is None or _norm_email(sess.requester) == want_req:
            return
        async with sess.lock:
            running = sess.current or (sess.owners[0] if sess.owners else None)
            if sess.state == "streaming" and running is not None:
                # Every queued turn of the old principal is superseded too:
                # none of them may be answered out of a retired process.
                running.superseded = True
                for o in list(sess.owners):
                    o.superseded = True
                try:
                    await sess.client.interrupt()
                except Exception as e:  # noqa: BLE001 — closing anyway
                    log.warning("interrupt for requester switch failed "
                                "task=%s err=%s", task_number, e)
                else:
                    await self._await_turn_end(sess, running)
        async with self._guard:
            if self.sessions.get(task_number) is sess:
                log.info("session requester switch task=%s from=%s to=%s",
                         task_number, sess.requester, want_req)
                await self._close(sess, reason="requester switch")

    async def try_steer(
        self, task: dict, prompt: str, *, requester_email: Optional[str] = None,
    ) -> bool:
        """Fold ``prompt`` into the task's RUNNING turn if there is one and it
        may be steered. True = handled (the running turn will deliver); False
        = nothing running, an explicit redirect, a different requester, or a
        transport failure — the caller runs a full submit_turn. Callers use
        this FIRST so a steer skips the context build and the cross-channel
        "working…" placeholders that a fresh turn opens."""
        if not enabled():
            return False
        task_number = int(task["task_number"])
        async with self._guard:
            sess = self.sessions.get(task_number)
        if sess is None:
            return False
        async with sess.lock:
            if sess.state != "streaming":
                return False
            running = sess.current or (sess.owners[0] if sess.owners else None)
            if running is None or not self._can_steer(running, prompt, requester_email):
                return False
            try:
                await self._steer_locked(sess, running, prompt)
            except Exception as e:  # noqa: BLE001 — broken pipe, closed client
                log.warning(
                    "steer failed task=%s err=%s — falling back to a full turn",
                    task_number, e,
                )
                return False
            return True

    @staticmethod
    def _can_steer(owner: "TurnOwner", prompt: str, requester_email: Optional[str]) -> bool:
        if _REDIRECT_RE.match(prompt or ""):
            return False
        want = (requester_email or "").strip().lower() or None
        return (owner.requester or None) == want

    async def _steer_locked(self, sess: "Session", owner: "TurnOwner", prompt: str) -> None:
        """Caller holds ``sess.lock`` and has checked _can_steer."""
        owner.steered.append(prompt)
        await sess.client.query(STEER_PREFIX + prompt)
        sess.last_used = time.time()
        self._emit_progress(STEER_PROGRESS, owner.on_progress, owner.progress_writer)
        log.info(
            "steered running turn task=%s follow_ups=%d head=%r",
            sess.task_number, len(owner.steered), (prompt or "").strip()[:60],
        )

    # -- internals ----------------------------------------------------------

    def _build_cold_prompt(self, store: Any, task_number: int, prompt: str) -> str:
        """Fallback when the integrator didn't hand us the context prompt:
        build the same stateless thread context routes/tasks uses. (No
        NOTES.md block here — pass context_prompt to get byte-identical cold
        turns.)"""
        try:
            from neo.web.routes.tasks import _build_context_prompt  # lazy

            return _build_context_prompt(store, task_number, prompt)
        except Exception as e:  # noqa: BLE001
            log.warning(
                "cold context build failed task=%s err=%s — sending raw prompt",
                task_number, e,
            )
            return prompt

    async def _create_session(
        self, task: dict, system_prompt: Any, store: Any = None,
        model: Optional[str] = None, requester: Optional[str] = None,
    ) -> Session:
        """Caller holds self._guard.

        ``system_prompt`` is the composed prompt OR a zero-arg builder for
        it; this is the ONLY place it is consumed, so a builder is not
        called on a warm turn (see :func:`_resolve_system_prompt`)."""
        task_number = int(task["task_number"])
        workspace = _workspace_for(task)
        workspace.mkdir(parents=True, exist_ok=True)
        # The web system prompt exceeds the argv cap — ALWAYS deliver via
        # workspace CLAUDE.md (see _CLAUDE_MD_HEADER note). It carries NO
        # clock: that rides per-turn behind this prefix (TIME_NOTE_HEADER).
        _write_session_claude_md(workspace, _resolve_system_prompt(system_prompt))
        # SUPER-ADMIN GATE: non-owner requesters get hard deny
        # rules against Neo self-modification before the session connects.
        principal = (task or {}).get("owner_email")
        if store is not None:
            try:
                from neo.core.workspace_guard import ensure_workspace_guard, turn_requester

                # The turn's own requester (submit_turn resolved it) is the
                # session's identity; turn_requester only when none was given.
                principal = (_norm_email(requester)
                             or turn_requester(store, dict(task)) or principal)
                ensure_workspace_guard(
                    workspace, owner_email=task.get("owner_email"), store=store,
                    requester_email=principal,
                    task_number=task.get("task_number") or task_number,
                )
            except Exception:  # noqa: BLE001 — never kills a session create
                log.warning("workspace guard wiring failed task=%s",
                            task_number, exc_info=True)
        # Per-task model override: the task row may pin a
        # specific model; None → NEO_MODEL default. The session is
        # long-lived, so the model is fixed at CREATE — switching a task's
        # model closes+recreates the session (see submit_turn).
        # ``model`` is the routed per-turn choice (turn_router); None keeps
        # the task's pin, which is what every caller before this change meant.
        _model = model if model is not None else (task or {}).get("model")
        _fg = None
        try:
            from neo.core import foreground_budget as _fgb
            if _fgb.enabled():
                _fg = _fgb.TurnBudget(label=f"task={task_number} session",
                                      workspace=str(workspace))
        except Exception:  # noqa: BLE001 — the limit fails open
            log.error("foreground budget unavailable task=%s", task_number,
                      exc_info=True)
        _options = _build_options(
            workspace, model=_model,
            task_number=task_number, requester=principal, store=store,
            on_compact=lambda trigger, _n=task_number: self._on_compact(_n, trigger),
            foreground_budget=_fg,
        )
        client = self._client_factory(_options)
        await client.connect()
        # Read the meter off the env this session will actually run with,
        # rather than asking the store again — the two can disagree once a
        # seat is parked, and the env is the one that is true.
        try:
            from neo.core.spawn_options import meter_of_env
            _meter = meter_of_env(getattr(_options, "env", None))
        except Exception:  # noqa: BLE001
            _meter = _API_METER
        # The router Decision's ledger tags (reason / system_job), kept for
        # the session's life: its turns settle under message-derived ids,
        # so the recorder cannot find the Decision by id later.
        try:
            from neo.core.spawn_options import attempt_of_env, decision_tag
            _router_tag = decision_tag(attempt_of_env(getattr(_options, "env", None))) or None
        except Exception:  # noqa: BLE001
            _router_tag = None
        sess = Session(task_number=task_number, client=client, workspace=workspace,
                       model=(_model or None),
                       meter=_meter, requester=_norm_email(principal),
                       router_tag=_router_tag,
                       fg_budget=_fg,
                       token_expires_at=_token_expiry_of_env(
                           getattr(_options, "env", None)))
        self.sessions[task_number] = sess
        self._ensure_reaper()
        log.info("session created task=%s workspace=%s", task_number, workspace)
        return sess

    async def _evict_for_capacity(self) -> None:
        """Caller holds self._guard. LRU-disconnect an IDLE session to make
        room; if every slot is mid-stream, refuse — killing live work to
        admit a new task would silently lose a turn, and the caller has a
        perfectly good subprocess fallback."""
        over_cap = len(self.sessions) >= self._max_sessions
        deficit = self._mem_deficit_mb()
        if not over_cap and deficit <= 0:
            return
        idle = [s for s in self.sessions.values() if s.state == "idle"]
        if not idle:
            if over_cap:
                raise SessionUnavailable(
                    f"all {self._max_sessions} session slots are streaming"
                )
            return  # memory pressure alone never refuses a turn
        lru = min(idle, key=lambda s: s.last_used)
        await self._close(lru, reason="LRU eviction" if over_cap
                          else f"memory: {deficit} MB under the floor")

    async def _await_turn_end(self, sess: Session, owner: TurnOwner) -> None:
        """Wait for an interrupted turn to finish (the stream produces a
        ResultMessage right after interrupt()); give up if the subprocess
        wedges — the drain will still attribute correctly when it lands."""
        try:
            await asyncio.wait_for(
                owner.done.wait(), timeout=INTERRUPT_DRAIN_TIMEOUT_SECS
            )
        except asyncio.TimeoutError:
            log.warning(
                "interrupted turn did not end in time task=%s — proceeding",
                sess.task_number,
            )

    def _adopt_late_steer(self, sess: "Session", store: Any, head: str) -> Optional[TurnOwner]:
        """An owner for a turn nobody dispatched that is really a steer the
        model never saw, or None when it is an ordinary stray.

        Certain when the CLI echoed the prompt (``head`` carries the steer
        prefix); otherwise inferred from timing: a turn opening within
        STEER_TAIL_SECS of a result whose owner took steers. The new owner
        delivers through the steered turn's own callbacks, so the follow-up
        gets a real answer in the thread instead of a post-only stray."""
        tail = sess.steer_tail
        sess.steer_tail = None
        if tail is None:
            return None
        prev, at = tail
        echoed = (head or "").startswith(STEER_PREFIX[:40])
        if not echoed and (head or "").strip():
            return None  # a different message opened this turn — a real stray
        if not echoed and time.monotonic() - at > STEER_TAIL_SECS:
            return None
        owner = self._make_owner(
            store, sess.task_number, prompt_head=head or STEER_PREFIX,
            deliver=prev.deliver, on_progress=prev.on_progress,
            on_partial=getattr(prev.acc, "_on_partial", None),
        )
        owner.requester = prev.requester
        log.info(
            "late steer adopted task=%s echoed=%s — the follow-up arrived as "
            "the turn ended and runs as its own turn", sess.task_number, echoed,
        )
        return owner

    def _make_owner(
        self,
        store: Any,
        task_number: int,
        *,
        prompt_head: str = "",
        deliver: Optional[Callable[[str], None]] = None,
        on_progress: Optional[Callable[[str], None]] = None,
        on_partial: Optional[Callable[[str], None]] = None,
        on_first_visible: Optional[Callable[[], None]] = None,
        unowned: bool = False,
    ) -> TurnOwner:
        from neo.core.stream_drain import TurnAccumulator  # THE drain policy — one home

        owner = TurnOwner(
            prompt_head=(prompt_head or "").strip()[:120],
            deliver=deliver,
            on_progress=on_progress,
            acc=None,
            unowned=unowned,
        )
        owner.on_first_visible = on_first_visible
        # A streamed beat is user-visible the moment it posts — stamp before
        # the integrator's partial handler runs.
        wrapped_partial = on_partial
        if on_partial is not None:
            def wrapped_partial(text: str, _p=on_partial) -> None:  # noqa: E306
                owner.mark_visible()
                _p(text)
        owner.acc = TurnAccumulator(
            on_partial=wrapped_partial,
            is_interrupted=lambda: owner.superseded,
        )
        # The store row is THE live status every surface reads (the web pill
        # reads it through /api/tasks/<n>); a caller's own on_progress is in
        # addition, never instead. Previously, a turn that arrived with a
        # callback wrote no row, and the pill showed a bare "Working on it"
        # for the whole turn while narration kept landing beside it.
        try:
            owner.progress_writer = _StoreProgressWriter(store, task_number)
        except Exception:  # noqa: BLE001
            owner.progress_writer = None
        return owner

    @staticmethod
    def _msg_text_head(msg: Any) -> str:
        """First text of a (user) message's content — str or block list."""
        content = getattr(msg, "content", None)
        if isinstance(content, str):
            return content.strip()[:120]
        if isinstance(content, list):
            for block in content:
                text = getattr(block, "text", None)
                if isinstance(text, str) and text.strip():
                    return text.strip()[:120]
        return ""

    @staticmethod
    def _is_classifier_stop(msg: Any) -> bool:
        """True for the CLI-injected user message that follows a safety-
        classifier stop. Any text block may carry it — it can ride
        alongside "Interrupted"/"Not run" tool results."""
        content = getattr(msg, "content", None)
        if isinstance(content, str):
            return content.lstrip().startswith(CLASSIFIER_STOP_HEAD)
        if isinstance(content, list):
            for block in content:
                text = getattr(block, "text", None)
                if isinstance(text, str) and \
                        text.lstrip().startswith(CLASSIFIER_STOP_HEAD):
                    return True
        return False

    def _ensure_drain(self, sess: Session, store: Any) -> None:
        """Start the session's RESIDENT drain if it isn't running."""
        sess.store = store
        if sess.pump is None or sess.pump.done():
            sess.pump = asyncio.get_running_loop().create_task(
                self._drain_loop(sess, store),
                name=f"echo-session-drain-{sess.task_number}",
            )

    async def _drain_loop(self, sess: Session, store: Any) -> None:
        """ONE resident consumer per session over the raw message stream.

        Why not one receive_response() per dispatched turn (the old _pump):
        the CLI runs turns we never dispatched — a background subagent's
        <task-notification> is auto-enqueued and produces a full model turn.
        A per-turn reader then finalizes on the FIRST ResultMessage it sees
        (the stray turn's), exits, and the real turn streams into nothing
        (SharePoint links + the email Send card were
        emitted, transcribed, and never delivered). The resident drain
        attributes every turn: at each turn boundary, a user message matching
        the front of ``sess.owners`` claims that owner; anything else is a
        stray turn that gets a default post-only owner. Every ResultMessage
        delivers to the turn that produced it — nothing poisons the next.

        Message classification is duck-typed so tests feed plain SDK
        dataclasses: assistant = has ``model`` + content list; result = has
        ``is_error``; user prompt = has content, neither of the above.

        MULTI-MESSAGE TURNS: with ``on_partial`` set,
        plain text blocks post as their OWN thread messages the moment they
        stream; card/meta blocks are held for the end-of-turn delivery."""
        task_number = sess.task_number
        from neo.core.activity_line import ActivityLine
        act = ActivityLine()  # one per TURN — reset at every turn claim
        sess.activity = act
        activity = "thinking"
        last_progress = 0.0
        try:
            async for msg in sess.client.receive_messages():
                sess.last_used = time.time()
                is_result = hasattr(msg, "is_error")
                is_assistant = hasattr(msg, "model") and isinstance(
                    getattr(msg, "content", None), list
                )
                content = getattr(msg, "content", None)

                # F1 live preview (ECHO_STREAM_PREVIEW, default OFF).
                # StreamEvents exist only when the session was created with
                # include_partial_messages; scrub-then-write is owned by
                # LivePreviewWriter — no raw delta can reach the store. The
                # flag is re-checked per event, so flipping it off silences
                # warm sessions immediately. Subagent deltas
                # (parent_tool_use_id) never preview — they are tool
                # internals, not the reply.
                ev = getattr(msg, "event", None)
                if isinstance(ev, dict) and not is_result and not is_assistant:
                    lp = _live_preview()
                    if lp.enabled() and \
                            getattr(msg, "parent_tool_use_id", None) is None:
                        if sess.live is None:
                            sess.live = lp.LivePreviewWriter(store, task_number)
                        sess.live.on_event(ev)
                        if sess.current is not None:
                            sess.current.mark_visible()
                    if sess.current is not None:
                        _clock_mark(sess.current, "first_token")
                    continue

                # Turn boundary + a user message: either the CLI echoing a
                # prompt WE dispatched (claim the front owner) or a CLI-
                # enqueued stray (task-notification → unowned owner). Our own
                # prompts may or may not be echoed depending on CLI version —
                # the assistant branch below claims the front owner for the
                # no-echo shape, so both stream shapes attribute correctly.
                if sess.boundary and not is_result and not is_assistant \
                        and content is not None:
                    head = self._msg_text_head(msg)
                    if sess.owners and head.startswith(
                        sess.owners[0].prompt_head[:80] or "\x00"
                    ):
                        sess.current = sess.owners.popleft()
                    elif self._is_classifier_stop(msg):
                        # The CLI's classifier-stop injection opens the
                        # stream for a turn whose prompt it never echoed — it
                        # IS the front owner's turn, never a new one. With no
                        # owner queued (the owner already delivered) it is a
                        # continuation nobody asked for: unowned, and its
                        # recovery text is suppressed all the same.
                        log.warning(
                            "safety classifier stopped a response task=%s "
                            "— settling the current turn", task_number,
                        )
                        sess.current = (
                            sess.owners.popleft() if sess.owners
                            else self._make_owner(
                                store, task_number, prompt_head=head,
                                unowned=True,
                            )
                        )
                        sess.current.classifier_stopped = True
                    else:
                        if sess.owners:
                            log.warning(
                                "boundary user message did not match the front "
                                "owner task=%s head=%r — treating as stray turn",
                                task_number, head[:60],
                            )
                        else:
                            log.info(
                                "unowned turn started task=%s head=%r",
                                task_number, head[:60],
                            )
                        sess.current = (
                            self._adopt_late_steer(sess, store, head)
                            or self._make_owner(
                                store, task_number, prompt_head=head, unowned=True,
                            )
                        )
                    sess.boundary = False
                    # Any turn running — ours, a late steer, or a stray the
                    # CLI enqueued — is work in flight: the recycle check,
                    # capacity eviction and drain() all read "idle" as
                    # "safe to close", and a late steer ran its whole turn
                    # on a session marked idle until recently.
                    sess.state = "streaming"
                    act = ActivityLine()
                    sess.activity = act
                    activity = "thinking"
                    continue

                if not is_result and not is_assistant \
                        and sess.current is not None \
                        and self._is_classifier_stop(msg):
                    # Mid-turn shape: the response already streaming
                    # was stopped; whatever follows is the recovery reply.
                    log.warning(
                        "safety classifier stopped a response task=%s "
                        "— settling the current turn", task_number,
                    )
                    sess.current.classifier_stopped = True
                    continue

                if is_assistant:
                    if sess.current is None:
                        # Turn opened straight with assistant output (the CLI
                        # didn't echo the prompt): this is the oldest turn WE
                        # dispatched — claim it. Only with no dispatched owner
                        # is it a stray.
                        sess.current = (
                            sess.owners.popleft() if sess.owners
                            else (self._adopt_late_steer(sess, store, "")
                                  or self._make_owner(store, task_number, unowned=True))
                        )
                        sess.state = "streaming"
                        act = ActivityLine()
                        sess.activity = act
                    sess.boundary = False
                    _clock_mark(sess.current, "first_token")
                    acc = sess.current.acc
                    for block in content:
                        text = getattr(block, "text", None)
                        if isinstance(text, str) and text.strip():
                            # Policy lives in stream_drain.TurnAccumulator:
                            # accumulate everything; stream plain blocks out
                            # as beats; hold card/meta blocks for the final.
                            # ONLY assistant blocks — a user/task-notification
                            # text ingested here posted as Neo prose (
                            # msg 8271).
                            if not sess.current.classifier_stopped:
                                acc.add_text(text)
                            # Verbatim copy for the per-turn record — see
                            # TurnOwner.raw_blocks / _record_turn.
                            sess.current.raw_blocks.append(text)
                            activity = act.on_text(text)
                        name = getattr(block, "name", None)
                        if isinstance(name, str) and name:
                            # A NEW tool call is a real event, not an interval
                            # tick — emit at once so the thread shows what is
                            # running the moment it starts. The row writer's
                            # own min_interval still protects sqlite from a
                            # burst of short calls.
                            _clock_mark(sess.current, "first_tool")
                            activity = act.on_tool(
                                name, getattr(block, "input", None)
                            )
                            last_progress = time.monotonic()
                            self._emit_progress(
                                f"⏳ Working — {activity}",
                                sess.current.on_progress,
                                sess.current.progress_writer,
                            )
                            sess.current.mark_visible()
                    now = time.monotonic()
                    if now - last_progress >= self._progress_interval:
                        last_progress = now
                        # Re-render so elapsed time keeps moving through a
                        # long prose stretch or a slow tool.
                        activity = act.line()
                        self._emit_progress(
                            f"⏳ Working — {activity}",
                            sess.current.on_progress,
                            sess.current.progress_writer,
                        )
                        sess.current.mark_visible()

                if is_result:  # terminal ResultMessage for the CURRENT turn
                    # The authoritative delivery owns the thread from here —
                    # the provisional preview row must not outlive the turn.
                    if sess.live is not None:
                        sess.live.finish()
                        sess.live = None
                    owner = sess.current or self._make_owner(
                        store, task_number, unowned=True,
                    )
                    sess.current = None
                    sess.boundary = True
                    # Snapshot what the limit did THIS turn before the reset.
                    if sess.fg_budget is not None:
                        try:
                            owner.fg_report = sess.fg_budget.turn_report()
                        except Exception:  # noqa: BLE001
                            owner.fg_report = None
                    _reset_fg_budget(sess)  # the next turn starts fresh
                    sess.steer_tail = (
                        (owner, time.monotonic())
                        if owner.steered and not owner.unowned else None
                    )
                    _clock_result(owner, msg)
                    await self._finish_turn(sess, store, owner, msg)
                    # Idle only AFTER delivery completed — callers (tests,
                    # reaper, model-switch) read idle as "nothing in flight".
                    sess.state = "streaming" if sess.owners else "idle"
                    # F4 context recycle (ECHO_CONTEXT_COMPACT, default OFF):
                    # a turn boundary with nothing queued is the ONLY moment
                    # compaction is free. Scheduled as its own task rather
                    # than done here, because closing the session from inside
                    # its own drain ends the loop we are standing in.
                    if sess.state == "idle":
                        self._spawn_recycle_check(sess)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — broken pipe, SDK crash, …
            log.warning("session drain crashed task=%s err=%s", task_number, e)
            # A dead stream can't produce replies; flush anything the current
            # turn already streamed (close-time backstop), drop the session so
            # the next turn starts clean, and leave the task pending for the
            # reaper — mirror the no-usable-reply contract.
            await self._flush_inflight(sess, store, note=True)
            sess.state = "idle"
            await self._close(sess, reason="drain crash")
            try:
                store.update_task(task_number, status="pending", now=int(time.time()))
            except Exception:  # noqa: BLE001
                pass
            return
        # Stream ended cleanly (client disconnect): flush any in-flight turn.
        await self._flush_inflight(sess, store, note=True)
        sess.state = "idle"

    async def _finish_turn(
        self, sess: Session, store: Any, owner: TurnOwner, msg: Any,
    ) -> None:
        """Finalize + deliver ONE turn on its ResultMessage — old _pump tail."""
        task_number = sess.task_number
        acc = owner.acc
        # Spend: the ResultMessage we are already holding carries the CLI's
        # own per-model costUSD for THIS turn. Recording it here is the whole
        # cost badge — no extra call, no extra token.
        try:
            # ONE paid attempt = this turn's ResultMessage. Its id is DERIVED
            # from the message (session, turn count, durations), never
            # minted per call, so settling the same message twice is a
            # no-op on the ledger's unique (attempt_id, model).
            from neo.core.spawn_options import record_turn_cost, SEAT_METER
            record_turn_cost(
                store, task_number, msg, attempt_id=_result_attempt_id(msg, sess),
                payer=(f"seat:{sess.requester}" if sess.meter == SEAT_METER
                       else "org"),
                decision=getattr(sess, "router_tag", None))
        except Exception:  # noqa: BLE001 — never fail a delivered turn
            pass
        # WHICH METER paid, and whether the seat just ran out.
        #
        # SEAT EXHAUSTED → RUN THIS TURN AGAIN ON THE ORG KEY so nothing
        # is interrupted. An exhausted allowance is
        # the wrong meter, not a broken turn, and the person asking should
        # never have to notice. note_turn_meter parks the seat first, so the
        # re-dispatch picks the API key on its own — get_seat_token withholds
        # inside the cooldown. The decision is made here but EXECUTED below,
        # after we know whether anything actually reached the thread: a retry
        # is only honest when the answer was lost.
        seat_fell_over = False
        try:
            from neo.core.spawn_options import note_turn_meter
            if note_turn_meter(store, requester=sess.requester,
                               task_number=task_number, source="session",
                               meter=sess.meter, result=msg):
                seat_fell_over = True
                log.warning("seat rate-limited for %s on task %s",
                            sess.requester, task_number)
        except Exception:  # noqa: BLE001 — metering never fails a turn
            pass
        # Deliver EVERYTHING the model wrote this turn — all text blocks
        # joined — never the SDK `result` (which echoes only the LAST
        # assistant message). Preferring `result` kept eating replies:
        # trailer-only endings ate the whole answer, and a short real
        # closer ("Links are above…") ate a long answer. `result` is only the fallback when no
        # text blocks were seen at all (see stream_drain docstring).
        final_text = acc.finalize(getattr(msg, "result", "") or "")
        if owner.classifier_stopped:
            # Deliver what the turn produced BEFORE the stop (never the
            # SDK `result` — that is the recovery reply) plus one honest line.
            # A non-empty delivery is also what settles the task.
            kept = acc.finalize("")
            final_text = (
                (kept + "\n\n" if kept else "") + CLASSIFIER_STOP_NOTE
            )
        can_failover = bool(
            not owner.superseded and not owner.unowned and owner.retry_kw
        )
        do_failover = False
        if getattr(msg, "is_error", False):
            errs = getattr(msg, "errors", None) or []
            log.warning(
                "session turn errored task=%s errors=%s",
                task_number, "; ".join(str(e) for e in errs),
            )
            # A turn dying mid-work (SDK ede_diagnostic: stream ends at a
            # tool call) used to BLANK the delivery — everything not already
            # beat-posted vanished (lost the same answer FOUR times).
            # _failed_turn_outcome decides: deliver what streamed + an honest
            # snag note, stay blank/pending, or — seat out of allowance —
            # deliver nothing and re-run the turn on the org key EVEN WHEN
            # beats were posted (posted beats used to veto the
            # retry and the raw spend-limit notice reached the thread).
            final_text, do_failover = _failed_turn_outcome(
                acc.finalize(""), acc.partials_posted,
                seat_fell_over, can_failover,
            )
            if (not do_failover and not owner.superseded
                    and _SNAG_NOTE in (final_text or "")):
                _ft = final_text
                try:
                    final_text = await asyncio.get_running_loop().run_in_executor(
                        None, lambda: _snag_pickup(
                            _ft, task_number,
                            requester=(owner.requester or sess.requester)))
                except Exception:  # noqa: BLE001
                    final_text = _ft
        owner.done.set()
        self._record_turn(sess, owner, msg)
        if seat_fell_over:
            # The seat is parked now. Either re-run this turn on the org key
            # or just retire the session so the NEXT turn rebuilds on the key.
            nothing_delivered = (
                not (final_text or "").strip()
                and not getattr(owner.acc, "partials_posted", 0)
            )
            if do_failover or (nothing_delivered and can_failover):
                log.warning(
                    "seat out of allowance task=%s — re-running this turn on "
                    "the org API key", task_number,
                )
                self._start_failover(sess, owner)
                return
            await self._retire_seat_session(sess)
        if owner.superseded:
            # Superseded by a mid-run injection: the redirected turn owns
            # delivery of the ANSWER, so the partial content is dropped. But a
            # turn that DIED must still be reported — once, two turns
            # errored (ede_diagnostic, stop_reason=tool_use) seconds before
            # The owner's next message superseded them, and both deaths vanished
            # here. The user never learned anything had failed; the thread
            # simply carried on as if the work had happened.
            if getattr(msg, "is_error", False):
                _sr = getattr(msg, "stop_reason", None)
                note = (
                    "⚠️ The previous turn failed mid-work"
                    + (f" (stopped at: {_sr})" if _sr else "")
                    + " before your message arrived, so nothing from it was "
                      "delivered. I'm working from your latest message now."
                )
                try:
                    await asyncio.get_running_loop().run_in_executor(
                        None,
                        lambda: store.append_vulcan_message(
                            task_number=task_number, author="echo",
                            source="vulcan", body=note, now=int(time.time()),
                        ),
                    )
                except Exception as e:  # noqa: BLE001
                    log.warning("superseded-error note failed task=%s err=%s",
                                task_number, e)
            return
        if owner.progress_writer is not None:
            try:
                owner.progress_writer.finish()
            except Exception:  # noqa: BLE001
                pass
        # FAIL LOUDLY + AUTO PROGRESS CARD: a turn that ended with
        # foreground-limit refusals and no hand-off says so; every detach job
        # it launched gets its progress card. Never raises.
        # An EMPTY final with partials already posted (every block streamed)
        # still gets the note, as its own closing message (review: otherwise
        # the silent case stays silent). An empty final with NOTHING posted
        # keeps its empty-reply semantics untouched.
        if (final_text or "").strip() or getattr(owner.acc, "partials_posted", 0):
            try:
                from neo.core import turn_epilogue as _te
                final_text = _te.apply(final_text or "", sess.workspace, owner.fg_report,
                                       task_number=task_number,
                                       requester=(owner.requester or sess.requester)
                                       ) or final_text
            except Exception:  # noqa: BLE001
                log.debug("turn epilogue skipped task=%s", task_number, exc_info=True)
        if owner.unowned:
            # A turn nobody dispatched (CLI-enqueued notification — a
            # background job finishing is the common one): deliver it through
            # the SAME post-processing every other turn gets, but do NOT touch
            # task status (no user turn is waiting on it).
            #
            # Previously, this branch appended the raw text instead. A
            # stray turn therefore posted its [DRAFT_CARD:…] marker as visible
            # JSON and leaked the [SUMMARY:]/[TITLE:] trailer — an approval
            # card that announced itself and never rendered (7 of
            # 27 recorded stray turns carried a marker). Running the gate in
            # the background was enough to trigger it, because that is exactly
            # what wakes a turn nobody dispatched.
            if (final_text or "").strip():
                stray = sess.stray_deliver
                try:
                    await asyncio.get_running_loop().run_in_executor(
                        None,
                        (lambda: stray(final_text)) if stray is not None
                        else (lambda: store.append_vulcan_message(
                            task_number=task_number, author="echo",
                            source="vulcan", body=final_text,
                            now=int(time.time()),
                        )),
                    )
                except Exception as e:  # noqa: BLE001
                    log.warning(
                        "unowned turn post failed task=%s err=%s",
                        task_number, e,
                    )
            return
        deliver = owner.deliver or _default_on_turn_complete(store, task_number)
        try:
            # Post-processing (card parse, Graph reconcile, Slack mirror) is
            # heavy sync code — keep it off the event loop.
            await asyncio.get_running_loop().run_in_executor(
                None, deliver, final_text
            )
        except Exception as e:  # noqa: BLE001
            log.warning("on_turn_complete failed task=%s err=%s", task_number, e)

    def _record_turn(self, sess: Session, owner: TurnOwner, msg: Any) -> None:
        """One journald line and one jsonl line per finished turn — success
        or failure, delivered or superseded.

        Until now the session worker logged ONLY errors and persisted NOTHING,
        so a normal turn left no trace and an abnormal one left a single
        WARNING with no content. Diagnosing one such task took a dozen queries
        across three stores and still could not answer "did the model emit
        the card marker?" because the blocks were gone. The legacy subprocess
        path always kept task_N.jsonl; the session path now keeps the
        equivalent, next to it in the task workspace. Best-effort: recording
        must never affect delivery.
        """
        task_number = sess.task_number
        is_error = bool(getattr(msg, "is_error", False))
        stop_reason = getattr(msg, "stop_reason", None)
        blocks = list(owner.raw_blocks or [])
        try:
            log.info(
                "turn finished task=%s error=%s stop_reason=%s superseded=%s "
                "steered=%d blocks=%d chars=%d partials=%d cards=%d",
                task_number, is_error, stop_reason, owner.superseded,
                len(owner.steered or ()),
                len(blocks), sum(len(b) for b in blocks),
                getattr(owner.acc, "partials_posted", 0),
                sum(b.count("[DRAFT_CARD") + b.count("[CONNECT_CARD") for b in blocks),
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            import json as _json
            rec = {
                "ts": int(time.time()), "task": task_number,
                "prompt_head": owner.prompt_head, "error": is_error,
                "stop_reason": stop_reason, "superseded": owner.superseded,
                "unowned": owner.unowned,
                "steered": [str(x)[:300] for x in (owner.steered or [])],
                # Cap each block so a runaway turn can't write megabytes; the
                # marker (if any) is what we most need and it is short.
                "blocks": [b[:8000] for b in blocks],
            }
            path = Path(sess.workspace) / "session_turns.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(_json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:  # noqa: BLE001 — the record is a diagnostic
            log.debug("turn record skipped task=%s err=%s", task_number, e)

    async def _flush_inflight(
        self, sess: Session, store: Any, *, note: bool = False,
    ) -> None:
        """Close-time backstop: whatever the in-flight turn already streamed
        must reach the thread instead of dying with the session (
        the idle-reap had 4KB of undelivered final text in hand)."""
        if sess.live is not None:  # preview row never outlives its turn
            sess.live.finish()
            sess.live = None
        owner, sess.current = sess.current, None
        sess.boundary = True
        if owner is None or owner.superseded:
            return
        try:
            text = owner.acc.finalize("")
        except Exception:  # noqa: BLE001
            text = ""
        if not (text or "").strip():
            owner.done.set()
            return
        if note:
            # The worker records every turn in flight and re-dispatches it
            # when it comes back (session_worker.resume_inflight), so this is
            # a status line, not a request for help.
            text = (
                text + "\n\n⚠️ Interrupted by a service restart — resuming "
                       "automatically."
            ).strip()
        deliver = (
            (sess.stray_deliver if owner.unowned else owner.deliver)
            or _default_on_turn_complete(store, sess.task_number)
        )
        try:
            await asyncio.get_running_loop().run_in_executor(None, deliver, text)
        except Exception as e:  # noqa: BLE001
            log.warning(
                "in-flight flush failed task=%s err=%s", sess.task_number, e,
            )
        owner.done.set()

    # The CLI's context compaction runs for minutes and emits nothing on the
    # stream, so the drain has no message to re-render the status row from.
    COMPACTING_LABEL = "Compacting context — long turn, resumes on its own"

    def _on_compact(self, task_number: int, trigger: Optional[str] = None) -> None:
        """PreCompact hook → label the CURRENT turn's status row.

        Without this a compacting turn froze its row for minutes and looked
        dead. The next assistant message re-renders
        the row as usual, so nothing needs clearing afterwards. Never raises.
        """
        try:
            sess = self.sessions.get(task_number)
            owner = sess.current if sess is not None else None
            if owner is None:
                return  # idle/between turns: no row to label
            act = sess.activity
            where = ""
            if act is not None:
                # "step 53 · 12m 04s — <previous>" → keep the counter + clock
                where = f" ({act.line().split(' — ', 1)[0]})"
            head, _, tail = self.COMPACTING_LABEL.partition(" — ")
            self._emit_progress(
                f"⏳ {head}{where} — {tail}",
                owner.on_progress, owner.progress_writer,
            )
            owner.mark_visible()
        except Exception as e:  # noqa: BLE001 — a label never fails a turn
            log.debug("compaction label failed task=%s: %s", task_number, e)

    def _emit_progress(
        self,
        text: str,
        on_progress: Optional[Callable[[str], None]],
        writer: Optional[_StoreProgressWriter],
    ) -> None:
        try:
            if on_progress is not None:
                on_progress(text)
            elif writer is not None:
                writer.update(text)
        except Exception as e:  # noqa: BLE001 — progress must never kill a turn
            log.debug("progress update failed: %s", e)

    def _start_failover(self, sess: Session, owner: TurnOwner) -> None:
        """Schedule the seat→API re-run of ``owner``'s turn.

        Scheduled rather than awaited because we are ON this session's drain
        task: the re-run closes that very session, and _close cancels the
        drain. Awaiting it here would have the drain wait for its own
        cancellation. The task is kept in ``self._failovers`` because the
        event loop holds only a weak reference to a bare create_task, and a
        dropped one here is a lost answer, not a lost metric.
        """
        try:
            task = asyncio.get_running_loop().create_task(
                self._seat_failover(sess, dict(owner.retry_kw or {})),
                name=f"seat-failover-{sess.task_number}",
            )
        except Exception:  # noqa: BLE001 — no loop (shutdown): fall through
            log.warning("seat failover could not be scheduled task=%s",
                        sess.task_number, exc_info=True)
            return
        self._failovers.add(task)
        task.add_done_callback(self._failovers.discard)

    async def _seat_failover(self, sess: Session, kw: dict) -> None:
        """Re-dispatch one turn whose seat ran out, on the org API key.

        The meter is fixed at session CREATE (the SDK takes no per-message
        env), so the exhausted session is closed first and submit_turn builds
        a fresh one. It will pick the API key without being told to: the seat
        is inside its cooldown by now, so seat_token_for returns None. The
        re-run is COLD, which is exactly right — the context prompt rebuilds
        the thread from the store, so nothing the dead session held is lost.
        """
        task_number = sess.task_number
        store = kw.get("store")
        try:
            async with self._guard:
                if self.sessions.get(task_number) is sess:
                    await self._close(sess, reason="seat exhausted")
            await self.submit_turn(
                kw["store"], kw["task"], kw["prompt"], kw["system_prompt"],
                context_prompt=kw.get("context_prompt"),
                on_turn_complete=kw.get("on_turn_complete"),
                on_progress=kw.get("on_progress"),
                on_partial=kw.get("on_partial"),
                on_cold=kw.get("on_cold"),
                on_stray_turn=kw.get("on_stray_turn"),
                requester_email=kw.get("requester_email"),
                seat_retry=1, model_override=kw.get("model_override"),
            )
            log.info("seat failover re-dispatched task=%s on the org key",
                     task_number)
        except Exception as e:  # noqa: BLE001 — incl. SessionUnavailable
            # The failover is the recovery, so its own failure must leave the
            # turn recoverable rather than silently gone: pending is what the
            # reaper looks for.
            log.warning("seat failover failed task=%s err=%s", task_number, e)
            try:
                await asyncio.get_running_loop().run_in_executor(
                    None,
                    lambda: store.update_task(
                        task_number, status="pending", now=int(time.time()),
                    ),
                )
            except Exception:  # noqa: BLE001
                log.warning("seat failover could not re-pend task=%s",
                            task_number, exc_info=True)

    # -- F4 context recycle -------------------------------------------------

    def _spawn_recycle_check(self, sess: Session) -> None:
        """Schedule the recycle check for ``sess`` off the drain's own task.

        Cheap flag check first so a session on a box with compaction off never
        creates a task at all. Kept in ``self._recycles`` for the same reason
        as ``_failovers``: a bare create_task is weakly referenced and can be
        collected mid-await."""
        try:
            if not _context_compact().enabled():
                return
        except Exception:  # noqa: BLE001 — never let the flag read kill a drain
            return
        task = asyncio.get_running_loop().create_task(
            self._recycle_if_bloated(sess),
            name=f"echo-session-recycle-{sess.task_number}",
        )
        self._recycles.add(task)
        task.add_done_callback(self._recycles.discard)

    async def _recycle_if_bloated(self, sess: Session) -> bool:
        """Close an idle session whose context has grown past the threshold,
        so the NEXT turn cold-rebuilds through the shaped context builder.

        Nothing is lost by closing: the cold rebuild is the architecture's own
        invariant, stated by the seat-failover path in this same module — "the
        re-run is COLD, which is exactly right: the context prompt rebuilds
        the thread from the store" — and NOTES.md is maintained every turn.
        What IS dropped is the session's in-context tool noise, which is the
        whole point.

        FAILS OPEN at every step — an unreadable usage number, a wedged call,
        an error: no recycle. Returns True only when a session was closed."""
        compact = _context_compact()
        pct = await self._context_pct(sess)
        if sess.baseline_pct is None and pct is not None:
            sess.baseline_pct = pct
        async with self._guard:
            # Re-check EVERYTHING under the guard: a turn can land between the
            # usage call and here, and closing a session with work queued
            # would strand it.
            if self.sessions.get(sess.task_number) is not sess:
                return False
            if sess.lock.locked():
                return False  # submit_turn is mid-dispatch — not our moment
            if not compact.should_recycle(
                state=sess.state, owners=len(sess.owners),
                current=sess.current, pct=pct, baseline=sess.baseline_pct,
            ):
                return False
            log.info("context-recycled task=%s pct=%s baseline=%s",
                     sess.task_number, pct, sess.baseline_pct)
            await self._close(sess, reason="context recycle")
        return True

    async def _context_pct(self, sess: Session) -> Optional[float]:
        """The session's context-window usage percentage, or None.

        None whenever the SDK does not expose ``get_context_usage``, the call
        errors, or it takes longer than ``_USAGE_TIMEOUT_SECS`` — a wedged
        client must not wedge the recycle task too, and an unknown number is
        never a reason to throw away a warm session."""
        getter = getattr(sess.client, "get_context_usage", None)
        if getter is None:
            return None
        try:
            usage = await asyncio.wait_for(getter(), _USAGE_TIMEOUT_SECS)
        except Exception as e:  # noqa: BLE001 — incl. TimeoutError
            log.debug("context usage unavailable task=%s err=%s",
                      sess.task_number, e)
            return None
        try:
            pct = (usage or {}).get("percentage")
            return None if pct is None else float(pct)
        except Exception:  # noqa: BLE001
            return None

    async def _retire_seat_session(self, sess: Session) -> None:
        """Close an exhausted-seat session we are NOT re-running (its turn
        already reached the thread). The next turn rebuilds on the org key."""
        try:
            await self._close(sess, reason="seat exhausted")
        except Exception:  # noqa: BLE001
            log.warning("seat-exhausted close failed", exc_info=True)

    async def _close(self, sess: Session, *, reason: str = "") -> None:
        self.sessions.pop(sess.task_number, None)
        drain = sess.pump
        if drain is not None and not drain.done() \
                and drain is not asyncio.current_task():
            # Flush BEFORE cancelling: a shutdown/eviction mid-turn must not
            # eat what already streamed (the restart-killed-turn gap).
            if sess.store is not None:
                try:
                    await self._flush_inflight(sess, sess.store, note=True)
                except Exception:  # noqa: BLE001
                    pass
            drain.cancel()
        try:
            await sess.client.disconnect()
        except Exception as e:  # noqa: BLE001
            log.debug("session disconnect failed task=%s err=%s", sess.task_number, e)
        log.info("session closed task=%s (%s)", sess.task_number, reason or "n/a")

    async def close_all(self, *, reason: str = "shutdown") -> None:
        """Disconnect every session (session-worker shutdown hook). Streaming
        pumps are cancelled — warm state cannot outlive the loop that owns it,
        so a clean kill at exit beats a wedged client."""
        async with self._guard:
            for sess in list(self.sessions.values()):
                await self._close(sess, reason=reason)

    # -- reaping ------------------------------------------------------------

    def _ensure_reaper(self) -> None:
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.get_running_loop().create_task(
                self._reap_loop(), name="echo-session-reaper"
            )

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(self._reap_interval)
            try:
                await self.reap_idle()
            except Exception as e:  # noqa: BLE001 — the loop must survive
                log.warning("session reap sweep failed: %s", e)

    def _mem_deficit_mb(self) -> int:
        """How far MemAvailable is UNDER the floor (0 when comfortable or
        when the box cannot say)."""
        try:
            avail = self._mem_available()
            if avail is None:
                return 0
            return max(0, int(self._mem_floor()) - int(avail))
        except Exception:  # noqa: BLE001 — a meminfo hiccup must not reap anything
            return 0

    async def reap_idle(self, now: Optional[float] = None) -> int:
        """Close sessions idle past the TTL, then — if the box is under its
        memory floor — enough least-recently-used idle sessions to clear the
        deficit at ``session_mb`` each. Returns how many were closed. Public
        (not just the loop's business) so tests and the worker's shutdown
        hook can sweep deterministically."""
        now = now if now is not None else time.time()
        closed = 0
        async with self._guard:
            stale = [
                s for s in list(self.sessions.values())
                if s.state == "idle" and now - s.last_used > self._idle_ttl
            ]
            for s in stale:
                await self._close(s, reason=f"idle > {self._idle_ttl:.0f}s")
            closed += len(stale)
            deficit = self._mem_deficit_mb()
            if deficit > 0:
                idle = sorted(
                    (s for s in self.sessions.values() if s.state == "idle"),
                    key=lambda s: s.last_used,
                )
                want = -(-deficit // self._session_mb)  # ceil
                for s in idle[:want]:
                    await self._close(
                        s, reason=f"memory: {deficit} MB under the floor "
                                  f"({self._session_mb} MB per session)")
                    closed += 1
        return closed


# --------------------------------------------------------------------------- #
# Module singleton                                                             #
# --------------------------------------------------------------------------- #

_manager: Optional[SessionManager] = None


def get_manager() -> SessionManager:
    global _manager
    if _manager is None:
        _manager = SessionManager()
    return _manager


async def submit_turn(
    store: Any,
    task: dict,
    prompt: str,
    system_prompt: Any,
    *,
    context_prompt: Optional[str] = None,
    time_note: Optional[str] = None,
    on_turn_complete: Optional[Callable[[str], None]] = None,
    on_progress: Optional[Callable[[str], None]] = None,
    on_stray_turn: Optional[Callable[[str], None]] = None,
    requester_email: Optional[str] = None,
) -> None:
    """Module-level entry — see :meth:`SessionManager.submit_turn`."""
    await get_manager().submit_turn(
        store, task, prompt, system_prompt,
        context_prompt=context_prompt,
        time_note=time_note,
        on_turn_complete=on_turn_complete,
        on_progress=on_progress,
        on_stray_turn=on_stray_turn,
        requester_email=requester_email,
    )
