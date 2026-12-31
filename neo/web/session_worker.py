"""Dedicated session-worker daemon for persistent web-task Neo sessions.

Run as::

    python -m neo.web.session_worker

This is the process INTEGRATION.md risk #1 demands: the SDK returns empty
when driven from inside the web app's own asyncio server, so the warm
``ClaudeSDKClient`` sessions (``neo.web.neo_session``) must live in a process
whose event loop owns them end-to-end. The web app's request handlers never touch
the SDK — they talk to this daemon over a unix socket via the tiny sync shim
``neo.web.neo_session_client`` and fall back to the legacy subprocess path
whenever the daemon is absent or refuses.

Protocol (one JSON object per line, one-line JSON reply each):

    {"op": "ping"}                                → {"ok": true}
    {"op": "status", "task_number": N}            → {"ok": true, "state":
                                                     "streaming"|"idle"|"none"}
    {"op": "turn", "task_number": N, "prompt": s} → {"ok": true, "accepted": true}

A ``turn`` is fire-and-forget for the caller: the daemon validates the task
exists, replies immediately, then builds the prompts and dispatches through
``SessionManager.submit_turn`` on a background task. If the session path
fails (SessionUnavailable, or anything else), the daemon itself spawns the
legacy ``neo.web.neo_worker`` subprocess for that turn — the caller already
got "accepted", so recovery is the daemon's job, not the reaper's.

Reaper visibility: while a task's session is streaming, the daemon stamps
``<workspace>/.session-streaming`` (touched every ~5s, removed on turn
completion / when the stream goes idle) so ``reap_unanswered_web_runs`` can
learn to skip turns that are alive inside a session instead of
double-dispatching them.

OWNERSHIP CAVEAT: this daemon runs as the ``echo`` user (see
tools/neo-sessions.service) and CANNOT chown workspaces the way root-the web app's
``_spawn_neo_run`` does. The web app must keep chowning task workspaces to echo
before handing turns here (it already does this on every legacy spawn).
"""
from __future__ import annotations

from neo.core import safe_files
from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import asyncio
import functools
import base64
import json
import logging
import os
from neo.core.config import setting
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional
from neo.core import paths as _neo_paths  # instance layout (NEO_DATA)
from neo.web import neo_session_client

# How long a stopping worker waits for streaming turns to deliver before it
# lets go. Under the unit's TimeoutStopSec (90s) with room for close_all.
# 300 s (was 70): a Neo turn runs 1-15 min, so a 70 s window finished
# almost none of them and the restart re-ran them from scratch. The unit's
# TimeoutStopSec and the engine's restart wait both sit above this number.
DRAIN_SECS = float(setting("SESSION_DRAIN_SECS", "300"))
# An in-flight row older than this is not resumed (the person has moved on).
RESUME_MAX_AGE_SECS = int(setting("SESSION_RESUME_MAX_AGE", str(6 * 3600)))
# A turn that dies with the worker this many times is dropped, not looped.
RESUME_MAX_ATTEMPTS = int(setting("SESSION_RESUME_MAX_ATTEMPTS", "2"))
RESUME_PREFIX = "[resumed after a restart] "

log = logging.getLogger("neo.web.session_worker")

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _strip_turn_meta(text: str) -> str:
    """``text`` minus the [TOOLS]/[SUMMARY]/[TITLE] trailer. The screened
    Slack path posts text that never passes _deliver_neo_reply's strip, so
    it strips here. Fails open to the original text."""
    try:
        from neo.web import turn_meta

        return turn_meta.extract(text or "")[0]
    except Exception:  # noqa: BLE001
        return (text or "").strip()

# Composer prompts can carry pasted documents; readline must not choke.
LINE_LIMIT = 8 * 1024 * 1024
HEARTBEAT_NAME = ".session-streaming"
HEARTBEAT_SECS = 5.0


def _is_progress_feed(path: Path) -> bool:
    """Is this file a progress-card FEED (the card owns it, not the person)?

    A thread showed eight ``progress-job-*.json``
    links under "Files from this turn". A feed is plumbing the progress card
    polls, never a deliverable. Two signals, either is enough:
      - the name: ``progress-*.json`` (detach's auto feed is
        ``progress-job-<name>.json``; cards use ``progress-<slug>``);
      - the shape: a small JSON object carrying the feed's own fields
        (``stages``, or ``updated`` with ``job``/``headline``), for feeds the
        model named something else.
    Fails open (False) on anything unreadable, so a real file still posts.
    """
    try:
        name = path.name
        if not name.lower().endswith(".json"):
            return False
        if name.lower().startswith("progress-"):
            return True
        if path.stat().st_size > 256 * 1024:
            return False
        data = json.loads(safe_files.text(path, 256 * 1024))
        if not isinstance(data, dict):
            return False
        if isinstance(data.get("stages"), list):
            return True
        return "updated" in data and ("job" in data or "headline" in data)
    except Exception:  # noqa: BLE001
        return False


def _is_recording_artifact(name: str) -> bool:
    """Is this file a browser-recorder frame/manifest (the player owns it)?

    Kept as a thin wrapper so the naming rule lives in ONE place
    (``browser_recorder``) — and so an import failure degrades to the old
    behaviour rather than dropping a real deliverable.
    """
    try:
        from neo.domain.browser_recorder import is_recording_artifact  # type: ignore

        return bool(is_recording_artifact(name))
    except Exception:  # noqa: BLE001
        return False


def _anchor_sidecars(store: Any) -> Any:
    """One connection this worker never closes, so state.db's ``-wal`` /
    ``-shm`` are created by the service user and are never deleted.

    SQLite deletes the WAL side files when the LAST connection closes and the
    next opener re-creates them as itself. Since every connection closes,
    the root-run web app kept re-creating them root-owned, and
    this worker — the process whose turns matter most — was one unlucky
    interleaving away from ``unable to open database file`` mid-turn. Holding
    a single read connection open for the life of the process keeps the files
    alive and echo-owned; the web app's own ``_adopt_sidecars`` covers the
    boot race where root opens first. Returns the anchor (None if the store
    cannot be opened; the worker still runs, just without the anchor)."""
    try:
        base = store._base if hasattr(store, "_base") else store
        anchor = base._conn()
        anchor.execute("SELECT count(*) FROM sqlite_master").fetchone()
        return anchor
    except Exception:  # noqa: BLE001 — an anchor is a nicety, not a dependency
        log.warning("session worker: could not anchor the db side files", exc_info=True)
        return None


def _open_store() -> Any:
    """Same store neo_worker opens: state.db (or NEO_STATE_DB for
    tests/staging)."""
    from neo.core import paths as _paths
    from neo.core.storage import Store  # type: ignore

    db = os.environ.get("NEO_STATE_DB") or _paths.state_db_path()
    return Store.system(Path(db), reason="session worker")


class SessionWorker:
    """One instance per daemon process. Owns the unix socket, the
    SessionManager (via neo.web.neo_session), and the heartbeat sweeper.
    ``store``/``manager``/``sock_path`` are injectable for tests."""

    def __init__(
        self,
        *,
        store: Any | None = None,
        manager: Any | None = None,
        sock_path: str | None = None,
    ) -> None:
        import neo.web.neo_session as neo_session

        self._es = neo_session
        self.store = store if store is not None else _open_store()
        self._db_anchor = _anchor_sidecars(self.store)
        self.manager = manager if manager is not None else neo_session.get_manager()
        self.sock_path = sock_path or neo_session_client._sock_path()
        self._hb_paths: set[Path] = set()
        # Keep strong refs to in-flight turn tasks (asyncio only weak-refs
        # them — an unreferenced task can be GC'd mid-run).
        self._turn_tasks: set[asyncio.Task] = set()
        self._server: Optional[asyncio.AbstractServer] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # Shutdown: stop taking turns, then let the ones streaming finish
        # (bounded by DRAIN_SECS, under the unit's TimeoutStopSec). Anything
        # still running after that is left in inflight_turns and resumed by
        # the next worker, so a promotion restart or a reboot never ends a
        # thread with "say continue".
        self._draining = False
        # Messages accepted WHILE draining, per task: kept in inflight_turns
        # for the next worker, and re-recorded if the running turn's delivery
        # clears that row first (see _op_turn, _clear_inflight).
        self._held: dict[int, list[str]] = {}
        # task -> when this daemon accepted the turn now being handed to the
        # legacy worker (goal 3: the spawn is part of that turn's latency).
        self._legacy_accepted_at: dict[int, float] = {}
        # task -> when _run_turn accepted the turn _build_turn is assembling
        # (handed over here, not as a kwarg: _build_turn(task, prompt) is the
        # seam tests and wrappers substitute).
        self._build_accepted_at: dict[int, float] = {}

    # -- socket server -------------------------------------------------------

    def _defer_blocking(self, fn: Callable[[], None]) -> bool:
        """Run ``fn`` (blocking: a Haiku call) on the default executor, from
        whichever thread asks — the context build runs in an executor thread
        and cannot schedule on the loop directly. True = it will run; False
        = no loop yet (tests, a bare build), so the caller runs it inline."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return False
        try:
            loop.call_soon_threadsafe(lambda: loop.run_in_executor(None, fn))
            return True
        except RuntimeError:
            return False

    async def start(self) -> asyncio.AbstractServer:
        self._loop = asyncio.get_running_loop()
        sock = Path(self.sock_path)
        try:
            sock.unlink()  # stale socket from a previous run
        except FileNotFoundError:
            pass
        sock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._server = await asyncio.start_unix_server(
            self._handle_client, path=str(sock), limit=LINE_LIMIT,
        )
        # Owner (echo) + group only — the web app (root) connects regardless; no
        # world-writable turn-injection socket.
        os.chmod(str(sock), 0o660)
        log.info("session worker listening on %s", sock)
        return self._server

    async def run_forever(self) -> None:
        await self.start()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except (NotImplementedError, RuntimeError):  # non-main thread/tests
                pass
        hb = loop.create_task(self._heartbeat_loop(), name="session-heartbeat")
        # E1: this process is also the clock for Neo's own scheduled jobs
        # (the business schedules that used to be host-level timers). It
        # already runs as `echo` with the same env the timers had.
        jobs: Optional[asyncio.Task] = None
        try:
            from neo.domain import scheduled_jobs as _sj  # noqa: WPS433
            if _sj.enabled():
                jobs = loop.create_task(_sj.run_loop(self.store), name="scheduled-jobs")
                log.info("scheduled jobs clock armed (NEO_SCHEDULED_JOBS)")
        except Exception as e:  # noqa: BLE001 — the clock must never block the worker
            log.warning("scheduled jobs clock not armed: %s", e)
        # Whatever the previous worker was in the middle of, finish it.
        try:
            await self.resume_inflight()
        except Exception as e:  # noqa: BLE001 — a bad row must not stop the worker
            log.warning("resume at startup failed: %s", e)
        try:
            await stop.wait()
        finally:
            log.info("session worker shutting down")
            hb.cancel()
            if jobs is not None:
                jobs.cancel()
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()
            try:
                await self.drain()
            except Exception:  # noqa: BLE001
                pass
            try:
                await self.manager.close_all(reason="worker shutdown")
            except Exception:  # noqa: BLE001
                pass
            self.sweep_heartbeats()  # sessions are gone → unlink every stamp
            try:
                Path(self.sock_path).unlink()
            except OSError:
                pass

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while True:
                try:
                    line = await reader.readline()
                except (asyncio.LimitOverrunError, ValueError):
                    writer.write(b'{"ok": false, "error": "line too long"}\n')
                    await writer.drain()
                    break
                if not line:
                    break
                try:
                    req = json.loads(line.decode("utf-8"))
                    if not isinstance(req, dict):
                        raise ValueError("request must be a JSON object")
                except (ValueError, UnicodeDecodeError) as e:
                    resp: dict = {"ok": False, "error": f"bad json: {e}"}
                else:
                    try:
                        resp = await self.handle_request(req)
                    except Exception as e:  # noqa: BLE001 — protocol must answer
                        log.warning("request handling crashed: %s", e, exc_info=True)
                        resp = {"ok": False, "error": f"internal: {e}"}
                writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass

    async def handle_request(self, req: dict) -> dict:
        op = req.get("op")
        if op == "ping":
            return {"ok": True}
        if op == "status":
            tn = req.get("task_number")
            if not isinstance(tn, int):
                return {"ok": False, "error": "task_number (int) required"}
            sess = self.manager.sessions.get(tn)
            return {"ok": True, "state": sess.state if sess is not None else "none"}
        if op == "turn":
            return await self._op_turn(req)
        return {"ok": False, "error": f"unknown op: {op!r}"}

    async def _op_turn(self, req: dict) -> dict:
        tn = req.get("task_number")
        prompt = req.get("prompt")
        if not isinstance(tn, int) or not isinstance(prompt, str) or not prompt.strip():
            return {"ok": False, "error": "task_number (int) and prompt (str) required"}
        # Validate the task BEFORE accepting — a bogus task_number must fail
        # the caller synchronously so it doesn't think the turn is handled.
        loop = asyncio.get_running_loop()
        try:
            task = await loop.run_in_executor(None, self.store.get_task, tn)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"store lookup failed: {e}"}
        if not task:
            return {"ok": False, "error": f"task {tn} not found"}
        # MULTI-USER: the requester the composer decided when the
        # message landed. Only an email is accepted; anything else falls
        # back to turn_requester (old composers, resume).
        _req = req.get("requester")
        explicit_req = (_req.strip().lower()
                        if isinstance(_req, str) and "@" in _req else None)
        if self._draining:
            # HOLD it for the next worker instead of refusing.
            # A refusal sent the composer down its subprocess fallback, which
            # started a SECOND turn on a task whose session turn was still
            # finishing inside the drain window — two answers, neither aware
            # of the other — and nothing recorded the message for the resume.
            # Recording it in inflight_turns hands it to resume_inflight()
            # after the restart: merged into the running turn's row when that
            # turn is cut off, re-recorded on its own when that turn delivers.
            try:
                requester = explicit_req or await loop.run_in_executor(
                    None, self._requester_of, task)
                await loop.run_in_executor(None, self._mark_inflight, tn, prompt, requester)
            except Exception as e:  # noqa: BLE001
                log.warning("draining: could not hold task=%s (%s) — refusing", tn, e)
                return {"ok": False, "error": "draining"}
            self._held.setdefault(int(tn), []).append(prompt)
            log.info("draining: held task=%s for the next worker", tn)
            return {"ok": True, "accepted": True, "held": True}
        # spoken: the composer saw a LIVE call on this task (voice P1). Only
        # forwarded when true, so a typed turn's call shape is unchanged.
        _kw = {"spoken": True} if req.get("spoken") is True else {}
        if explicit_req:
            _kw["requester"] = explicit_req
        t = loop.create_task(
            self._run_turn(dict(task), prompt, **_kw), name=f"session-turn-{tn}"
        )
        self._turn_tasks.add(t)
        t.add_done_callback(self._turn_tasks.discard)
        # Fire-and-forget for the caller: everything past this point —
        # including failures — is the daemon's to recover (see _run_turn).
        return {"ok": True, "accepted": True}

    # -- turn execution -------------------------------------------------------

    # -- in-flight bookkeeping (fail-open: an old store without the methods
    #    just means no resume, never a failed turn) ----------------------------

    def _mark_inflight(self, tn: int, prompt: str, requester: Optional[str]) -> None:
        fn = getattr(self.store, "mark_turn_inflight", None)
        if fn is None:
            return
        try:
            fn(int(tn), prompt, requester=requester)
        except Exception as e:  # noqa: BLE001
            log.debug("inflight mark failed task=%s: %s", tn, e)

    def _clear_inflight(self, tn: int) -> None:
        fn = getattr(self.store, "clear_turn_inflight", None)
        if fn is None:
            return
        try:
            fn(int(tn))
        except Exception as e:  # noqa: BLE001
            log.debug("inflight clear failed task=%s: %s", tn, e)
        # A message held during the drain must outlive the running turn's
        # delivery: that delivery clears the row the hold was merged into.
        held = self._held.get(int(tn))
        if held:
            requester = None
            try:
                task = self.store.get_task(int(tn))
                requester = self._requester_of(task) if task else None
            except Exception:  # noqa: BLE001
                pass
            self._mark_inflight(int(tn), "\n\n".join(held), requester)

    def _clearing(self, tn: int, deliver: Optional[Callable]) -> Callable:
        """Wrap a turn's deliver callback so the in-flight row goes away the
        moment the reply is delivered — whatever the delivery does next."""
        def _done(*a, **kw):
            self._clear_inflight(tn)
            if deliver is not None:
                return deliver(*a, **kw)
            return None
        return _done

    async def _run_turn(self, task: dict, prompt: str, *, spoken: bool = False,
                        requester: Optional[str] = None) -> None:
        tn = int(task["task_number"])
        loop = asyncio.get_running_loop()
        accepted_at = time.time()  # goal 3: a legacy spawn measures from here
        try:
            # Explicit requester first (carried from the composer); the
            # newest-human-message heuristic only for callers that predate it.
            explicit_requester = requester
            requester = requester or await loop.run_in_executor(
                None, self._requester_of, task)
            await loop.run_in_executor(None, self._mark_inflight, tn, prompt, requester)
            # A follow-up while this task's turn is still streaming is folded
            # into that turn (neo_session.STEER_PREFIX) — no context build,
            # no second "working…" placeholder, and no interrupt. Interrupting
            # here is what produced every `[ede_diagnostic]` death for a week
            # (31/31 correlated with a new message).
            if await self.manager.try_steer(task, prompt, requester_email=requester):
                self.sweep_heartbeats()
                return
            getattr(self, "_build_accepted_at", {})[tn] = accepted_at
            # The kwarg only when the composer named the requester, so a
            # _build_turn that predates it (and test stubs) keeps working;
            # without it _build_turn derives the same requester itself.
            _bkw = ({"requester": explicit_requester}
                    if explicit_requester else {})
            built = await loop.run_in_executor(
                None, functools.partial(self._build_turn, task, prompt, **_bkw))
            if spoken:
                built = self._with_spoken_rule(built, tn)
            # Per-turn model routing (neo/core/turn_router): a Fable-pinned
            # thread pays Fable only for the turns that need it. Fails open
            # to the pin.
            _route_model = None
            try:
                from neo.core import turn_router as _tr  # noqa: WPS433
                _routed = await loop.run_in_executor(
                    None, lambda: _tr.route(task, prompt, self.store,
                                           requester=requester))
                if _routed.get("routed"):
                    _route_model = _routed.get("model")
            except Exception:  # noqa: BLE001 — routing never fails a turn
                log.warning("turn routing failed task=%s", tn, exc_info=True)
            await self.manager.submit_turn(
                self.store, task, prompt, built["system_prompt"],
                context_prompt=built["context_prompt"],
                time_note=built.get("time_note"),
                on_turn_complete=self._clearing(tn, built["deliver"]),
                on_partial=built.get("on_partial"),
                on_first_visible=built.get("on_first_visible"),
                on_cold=built.get("on_cold"),
                on_stray_turn=built.get("stray_deliver"),
                requester_email=requester,
                model_override=_route_model,
                clock=built.get("clock"),
            )
            # Stamp the streaming marker NOW, not up-to-5s later — the reaper
            # must never catch the gap between dispatch and first sweep.
            self.sweep_heartbeats()
        except Exception as e:  # noqa: BLE001 — incl. SessionUnavailable
            log.warning(
                "session turn failed task=%s (%s) — falling back to legacy worker",
                tn, e,
            )
            # The legacy worker is its own process with its own reaper; this
            # daemon no longer owns the turn, so it must not resume it too —
            # EXCEPT an external-model turn with checkpoints on (Neo loop P2):
            # its row stays, the loop checkpoints every step under it and
            # drops it when the turn ends, and a restart resumes it from the
            # last step instead of from the prompt.
            if not self._keeps_inflight(task, e):
                self._clear_inflight(tn)
            elif prompt.startswith(RESUME_PREFIX) and self._legacy_alive(tn):
                # The reaper beat us to it: its worker answers the same row
                # and so resumes the same checkpoint. A second would clobber.
                log.info("resume: task=%s already has a live worker — not "
                         "spawning another", tn)
                return
            self._legacy_accepted_at[tn] = accepted_at
            self._spawn_legacy(tn, prompt)

    @staticmethod
    def _with_spoken_rule(built: dict, tn: int) -> dict:
        """Voice P1: a turn spoken on a live call carries the spoken-turn
        rule in its PER-TURN note (behind the cached per-session prefix,
        next to the clock), so the thread's next typed turn reuses the same
        session without inheriting it. A steer folded into a running turn
        never gets here — it has no first block of its own to shape."""
        try:
            from neo.core.shared_prompts import spoken_turn_rule

            note = built.get("time_note") or ""
            built = dict(built)
            built["time_note"] = (note + "\n\n" if note else "") + spoken_turn_rule(True)
        except Exception:  # noqa: BLE001 — a typed-shape answer, not a failed turn
            log.warning("spoken-turn rule failed task=%s", tn, exc_info=True)
        return built

    def _keeps_inflight(self, task: dict, err: BaseException) -> bool:
        """True when a turn handed to the legacy worker stays in
        inflight_turns: the session declined it because the task runs on an
        external model, and ECHO_NEO_CHECKPOINT is on. Fails to False — the
        pre-P2 behaviour, never a stuck row."""
        try:
            if not isinstance(err, self._es.SessionUnavailable):
                return False
            from neo.core import agent_loop, engine  # noqa: WPS433
            if not agent_loop.checkpoint_enabled():
                return False
            return engine.decide(
                (task or {}).get("model") or None,
                runtime=(task or {}).get("runtime"),
            ).backend == engine.EXTERNAL
        except Exception:  # noqa: BLE001
            return False

    def _legacy_alive(self, tn: int) -> bool:
        """A live ``neo_worker <tn>``? FAILS CLOSED: an unreadable process
        table (None) or a missing helper counts as alive — the reaper is the
        backstop for a missed spawn, nothing is the backstop for a duplicate."""
        try:
            from neo.web.routes import tasks as tasks_mod  # noqa: WPS433
            return tasks_mod._live_worker_ages(int(tn)) != []
        except Exception:  # noqa: BLE001
            return True

    # -- a restart never loses a turn ----------------------------------------

    def _streaming_tasks(self) -> list[int]:
        out: list[int] = []
        for tn, sess in list(getattr(self.manager, "sessions", {}).items()):
            if getattr(sess, "state", "") == "streaming":
                out.append(int(tn))
        return out

    async def drain(self, timeout: Optional[float] = None) -> list[int]:
        """Stop accepting turns and wait (up to ``timeout`` seconds) for the
        ones streaming to deliver. Returns the task numbers still running
        when the wait ended — those stay in inflight_turns for the next
        worker to resume."""
        self._draining = True
        limit = DRAIN_SECS if timeout is None else float(timeout)
        deadline = time.monotonic() + limit
        left = self._streaming_tasks()
        if left:
            log.info("draining: %d turn(s) streaming %s — waiting up to %.0fs",
                     len(left), left, limit)
        while left and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            left = self._streaming_tasks()
        waited = round(limit - max(0.0, deadline - time.monotonic()), 1)
        if left:
            log.warning("drain window over after %.0fs: %s still streaming — the next worker resumes them",
                        waited, left)
        elif waited > 1:
            log.info("drained: every streaming turn delivered (waited %.0fs)", waited)
        else:
            log.info("drained: no turn in flight")
        return left

    def _resume_prompt(self, row: dict) -> str:
        return (
            RESUME_PREFIX
            + "This message was being answered when the service restarted. Whatever "
              "you already posted in the thread stands — do not repeat it. Pick up "
              "where the work stopped and finish the request:\n\n"
            + str(row.get("prompt") or "")
        )

    async def resume_inflight(self) -> list[int]:
        """Re-dispatch every turn the previous worker left in flight. Each row
        gets RESUME_MAX_ATTEMPTS tries; a turn that keeps dying with the
        worker is dropped rather than looped (the thread keeps the partial
        text the close-time flush delivered)."""
        lister = getattr(self.store, "list_inflight_turns", None)
        if lister is None:
            return []
        try:
            rows = lister(max_age_secs=RESUME_MAX_AGE_SECS)
        except Exception as e:  # noqa: BLE001
            log.warning("resume: could not list in-flight turns: %s", e)
            return []
        resumed: list[int] = []
        loop = asyncio.get_running_loop()
        for row in rows:
            tn = int(row["task_number"])
            try:
                attempts = self.store.bump_turn_inflight(tn)
            except Exception:  # noqa: BLE001
                attempts = 1
            if attempts > RESUME_MAX_ATTEMPTS:
                log.warning("resume: task %s interrupted %d times — giving up", tn, attempts - 1)
                self._clear_inflight(tn)
                continue
            try:
                task = await loop.run_in_executor(None, self.store.get_task, tn)
            except Exception:  # noqa: BLE001
                task = None
            if not task:
                self._clear_inflight(tn)
                continue
            log.info("resume: task %s turn interrupted by a restart — re-dispatching (attempt %d)",
                     tn, attempts)
            t = loop.create_task(
                self._run_turn(dict(task), self._resume_prompt(row)), name=f"session-resume-{tn}"
            )
            self._turn_tasks.add(t)
            t.add_done_callback(self._turn_tasks.discard)
            resumed.append(tn)
        return resumed

    def _requester_of(self, task: dict) -> Optional[str]:
        """turn_requester, failing open to None (primary-user semantics) —
        the same answer ensure_workspace_guard gets below, so a steer's
        same-requester check and the guard agree."""
        try:
            from neo.core.workspace_guard import turn_requester

            return turn_requester(self.store, dict(task))
        except Exception:  # noqa: BLE001
            return None

    def _build_turn(self, task: dict, prompt: str, *,
                    accepted_at: Optional[float] = None,
                    requester: Optional[str] = None) -> dict:
        """Assemble everything a session turn needs. Sync + heavy (sqlite,
        146KB prompt build, Teams/Slack status posts) — always called in an
        executor. Every piece fails OPEN so a broken helper degrades the turn
        instead of killing it (neo_session has its own context fallback)."""
        tn = int(task["task_number"])

        # Per-surface system prompt — same builder + owner rule as
        # _execute_neo_turn. NOT included: the connected-channels/group note
        # that _execute_neo_turn appends per-turn; it's baked per-SESSION
        # here (CLAUDE.md), so a per-turn note would go stale anyway. See
        # INTEGRATION.md "Stale per-session system prompt".
        #
        # Two things changed here:
        #  * It is built LAZILY. This prompt is consumed only when a session
        #    is created; a warm turn used to build ~100KB and discard it.
        #  * It is built WITHOUT the clock (include_time=False). CLAUDE.md is
        #    written once per session and then reused for hours, so a clock
        #    inside it freezes at creation while claiming to be the
        #    authoritative "now". The clock ships as ``time_note`` below,
        #    rebuilt on every turn behind the (now byte-stable) prefix.
        owner = (task.get("owner_email") or LEGACY_PRIMARY_AUTHOR).split("@")[0] or LEGACY_PRIMARY_AUTHOR
        # MULTI-USER: the prompt's identity block, skills, time
        # zone and identities are the REQUESTER's, never the owner's. Before
        # this, every turn in a shared thread was told "THIS TASK'S REQUESTER
        # is <owner>, the super admin", whoever had typed. The owner's short
        # name remains only as the fallback for a requester-less turn.
        if requester is None:
            requester = self._requester_of(task)
        prompt_user = (requester or "").strip().lower() or owner

        # WHICH SURFACE ASKED (D2/S3). Until Slack submitted here, every turn
        # this daemon ran came from the web composer, so the web prompt was
        # hardcoded. A Slack turn must keep the Slack output policy (mrkdwn,
        # no markdown headings, the thread idiom) or the answer arrives
        # correct and unreadable; and the surface a turn CAME FROM is never
        # held for group approval (see tasks.turn_origin).
        origin = "web"
        try:
            from neo.web.routes import tasks as tasks_mod

            origin = tasks_mod.turn_origin(self.store, task)
        except Exception as e:  # noqa: BLE001 — fail open to web
            log.warning("turn origin resolve failed task=%s err=%s", tn, e)

        def system_prompt() -> str:
            try:
                if origin == "slack":
                    from neo.core.shared_prompts import build_slack_prompt  # type: ignore

                    return build_slack_prompt(user=prompt_user, include_time=False)
                from neo.core.shared_prompts import build_web_prompt  # type: ignore

                return build_web_prompt(user=prompt_user, include_time=False)
            except Exception as e:  # noqa: BLE001
                log.warning("%s prompt build failed task=%s err=%s", origin, tn, e)
                return ""

        # The volatile half, rebuilt per turn. Fails open to None: a turn
        # with no clock is the old behavior, not a broken turn.
        time_note = None
        try:
            from neo.core.shared_prompts import current_time_block  # type: ignore
            from neo.web.neo_session import TIME_NOTE_HEADER

            # The clock is the requester's. WHO is speaking is named once, in
            # the warm header (neo_session.warm_header) -- not here as well.
            time_note = TIME_NOTE_HEADER + current_time_block(user=prompt_user)
        except Exception as e:  # noqa: BLE001
            log.warning("time note build failed task=%s err=%s", tn, e)

        # Cold-turn context: the shared stateless thread context + the NOTES.md
        # block, byte-matching _execute_neo_turn's cold prompt.
        context_prompt: Optional[str] = None
        context_ms: Optional[int] = None  # set only when a context was built (a cold turn)
        # Did the context come from cache — i.e. no summary refresh ran in
        # front of this turn? The number behind the cold-start work (Goal 2).
        context_cache_hit: Optional[bool] = None
        try:
            from neo.web.routes import tasks as tasks_mod

            _ctx_t0 = time.monotonic()
            _ctx_stats: dict = {}
            context_prompt = tasks_mod._build_context_prompt(
                self.store, tn, prompt, defer=self._defer_blocking, stats=_ctx_stats,
            )
            context_prompt += self._notes_block(task)
            context_ms = int((time.monotonic() - _ctx_t0) * 1000)
            context_cache_hit = _ctx_stats.get("summary") in ("cached", "deferred", "inflight", "none")
            if _ctx_stats.get("summary") == "deferred":
                log.info("context: summary refresh deferred task=%s (served cached, %dms)", tn, context_ms)
        except Exception as e:  # noqa: BLE001
            log.warning(
                "context build failed task=%s err=%s — session will fall back",
                tn, e,
            )
            context_prompt = None

        # Cross-channel plumbing, same order as _execute_neo_turn: group
        # kinds first (groups get NO premature status), then the "working…"
        # placeholders the reply will edit in place.
        group_kinds: set = set()
        status_refs: dict = {}
        try:
            from neo.web.routes import tasks as tasks_mod

            group_kinds = tasks_mod.group_channel_kinds(self.store, dict(task))
            # …minus the surface this turn CAME FROM. A question asked in a
            # Slack channel is answered in that channel: the group hold exists
            # to stop OTHER surfaces' turns leaking into the room, not to make
            # Neo ask permission to answer the people who are standing in it.
            group_kinds = {k for k in group_kinds if k != origin}
            status_refs = tasks_mod.open_status(
                self.store, dict(task), skip_kinds=group_kinds
            )
        except Exception as e:  # noqa: BLE001
            log.warning("status/group setup failed task=%s err=%s", tn, e)

        # SUPER-ADMIN GATE, per-turn: in shared threads the REQUESTER changes
        # between turns (guest asks in a super-admin thread → guard on; the
        # owner's next turn → guard off). Session-create alone is too coarse.
        try:
            from neo.core.workspace_guard import ensure_workspace_guard, turn_requester

            ensure_workspace_guard(
                self._es._workspace_for(task),
                owner_email=task.get("owner_email"), store=self.store,
                requester_email=(requester or turn_requester(self.store, dict(task))),
                task_number=task.get("task_number"),
            )
        except Exception:  # noqa: BLE001
            log.warning("per-turn guard wiring failed task=%s", tn, exc_info=True)

        hb_path = self._es._workspace_for(task) / HEARTBEAT_NAME
        partials: list[int] = []  # shared counter: on_partial appends, deliver reads
        # Every text actually delivered this turn — the attachment backstop
        # greps these to know what the user was really shown (see
        # _post_unshared_attachments: files fetched into attachments/ but
        # never linked in any message).
        delivered_texts: list[str] = []
        attach_snapshot = self._attachments_snapshot(task)
        # Lane 5.2: accepted → first visible output, in ms. neo_session
        # fires on_first_visible once, at the first streamed beat / activity
        # line / preview delta; monotonic so a wall-clock step can't fake it.
        _fv_t0 = time.monotonic()
        first_visible: list[int] = []
        # Goal 3: the turn's phase clock, started at ACCEPT
        # (before this build), stamped by neo_session's drain and written to
        # turn_timings at delivery with the engine + model that ran it.
        from neo.core.turn_clock import TurnClock
        if accepted_at is None:
            accepted_at = getattr(self, "_build_accepted_at", {}).pop(
                int(task["task_number"]), None)
        clock = TurnClock(accepted_wall=accepted_at)
        if context_ms is not None:
            clock.mark("context_built")

        def _mark_first_visible() -> None:
            if not first_visible:
                first_visible.append(int((time.monotonic() - _fv_t0) * 1000))
            clock.mark("first_visible")

        # Did this turn ACTUALLY run cold? neo_session appends the truth
        # (session created this turn) via on_cold; a seat-failover re-run
        # appends again and the LAST value wins. The context build above
        # happens every turn "in case cold", so `context_prompt is not None`
        # is a constant True and was mislabeling every warm turn as cold
        # (all 44 prod rows cold=1). Empty list = callback never
        # fired (legacy path / very old neo_session): fall back to the old
        # guess rather than asserting warmth we didn't observe.
        cold_seen: list[bool] = []

        deliver = self._make_deliver(
            task, status_refs=status_refs, group_kinds=group_kinds,
            turn_started_at=int(time.time()), hb_path=hb_path,
            partials=partials, delivered_texts=delivered_texts,
            attach_snapshot=attach_snapshot,
            slack_screen=(origin == "slack"), latest_ask=prompt,
            origin=origin, requester=requester,
            cold=context_prompt is not None, cold_seen=cold_seen,
            context_ms=context_ms,
            context_cache_hit=context_cache_hit,
            first_visible=first_visible,
            clock=clock,
        )
        on_partial = self._make_on_partial(
            task, partials, delivered_texts,
            beat_sink=self._slack_beat_sink(task) if origin == "slack" else None,
        )
        # Delivery for a turn nobody dispatched (neo_session TurnOwner.unowned
        # — in practice, a background job finishing and waking the CLI). It
        # must parse cards and strip the turn-meta trailer exactly like a real
        # turn, so it goes through _deliver_neo_reply too. Differences, both
        # deliberate:
        #   * NO status flip — the task's status belongs to whatever turn the
        #     user is actually waiting on, which may still be queued.
        #   * NO attachment backstop — its snapshot was taken before the
        #     DISPATCHED turn ran, so every file that turn already posted
        #     would look new and get posted a second time.
        # Its own status_refs/partials are empty: the dispatched turn already
        # consumed and edited the "working…" placeholders.
        stray_deliver = self._make_deliver(
            task, status_refs={}, group_kinds=set(),
            turn_started_at=int(time.time()), hb_path=hb_path,
            partials=[], delivered_texts=[], attach_snapshot={},
            flip_status=False, attachment_backstop=False,
            requester=requester,
        )
        return {
            "system_prompt": system_prompt,
            "time_note": time_note,
            "context_prompt": context_prompt,
            "deliver": deliver,
            "on_partial": on_partial,
            "on_first_visible": _mark_first_visible,
            "on_cold": cold_seen.append,
            "stray_deliver": stray_deliver,
            "clock": clock,
        }

    def _notes_block(self, task: dict) -> str:
        """The TASK WORKING NOTES block _execute_neo_turn appends (tasks.py).
        Uses the routes helper when the parallel refactor exposes one;
        otherwise replicates it (source: _execute_neo_turn, the NOTES.md
        read + MAINTAIN THESE NOTES instruction)."""
        try:
            from neo.web.routes import tasks as tasks_mod

            for name in ("_notes_prompt_block", "_task_notes_block", "_notes_block"):
                helper = getattr(tasks_mod, name, None)
                if callable(helper):
                    return helper(task)
        except Exception:  # noqa: BLE001
            pass
        workspace = self._es._workspace_for(task)
        try:
            notes_txt = safe_files.text(workspace / "NOTES.md", 48000)[:12000]
        except Exception:  # noqa: BLE001
            notes_txt = ""
        return (
            "\n\n=== TASK WORKING NOTES (NOTES.md in your cwd — persists across turns) ===\n"
            + (notes_txt if notes_txt.strip() else "(empty — this is the first noted turn)")
            + "\n=== END NOTES ===\n"
            "MAINTAIN THESE NOTES: before you finish this turn, create/update NOTES.md "
            "in your working directory with the durable facts a fresh session needs to "
            "avoid re-discovery: repos + auth methods that WORKED, key file paths, "
            "decisions made, what's done vs still open. Terse bullets, ≤150 lines, "
            "replace stale facts instead of appending forever. Skipping this update on "
            "a task with real state is a bug — the next turn pays for it in tool calls."
        )

    def _attachments_snapshot(self, task: dict) -> dict[str, float]:
        """name → mtime for the task's attachments dir at turn start."""
        try:
            adir = self._es._workspace_for(task) / "attachments"
            if not adir.is_dir():
                return {}
            return {
                p.name: p.stat().st_mtime
                for p in adir.iterdir()
                if p.is_file() and not p.name.startswith(".")
            }
        except Exception:  # noqa: BLE001
            return {}

    _IMG_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

    def _card_browser_runs(self, task: dict, new_files: list) -> set[str]:
        """Every recorded run gets exactly ONE player card in the thread.

        ``BrowserRecorder`` posts its own card when it starts (so a live run is
        watchable while it happens), but it can't always reach the store — the
        app sandbox has no DB, and a run may predate that behaviour. This is
        the turn-end backstop: any manifest that appeared this turn with no
        card gets one, deduped on ``browser-<run>`` so the recorder's card, a
        model-emitted marker and this path all land on the same card.

        Returns the set of extra files the players own (a run's mp4, which the
        card offers as its Video button) so they don't ALSO post as links.
        """
        owned: set[str] = set()
        try:
            tn = int(task["task_number"])
            from neo.domain.browser_recorder import (  # type: ignore
                card_meta, run_of_manifest,
            )
        except Exception:  # noqa: BLE001
            return owned
        for p in new_files:
            try:
                run = run_of_manifest(p.name)
                if not run:
                    continue
                title = None
                try:
                    man = json.loads(safe_files.text(p)) or {}
                    title = man.get("title")
                    if man.get("video"):
                        owned.add(str(man["video"]))
                    # Stills ride the player, not the thread:
                    # a script's page.screenshot checkpoints of
                    # a recorded page were registered onto the run's timeline
                    # at capture time (social_browser wraps screenshot →
                    # recorder.still), so every frame the manifest lists is
                    # the player's content. Files NOT on any timeline —
                    # downloaded tickets, cropped proofs — keep posting.
                    for fr in man.get("frames") or []:
                        if fr.get("n"):
                            owned.add(str(fr["n"]))
                except Exception:  # noqa: BLE001 — a mid-write manifest
                    pass
                draft_id = f"browser-{run}"
                if self.store.get_vulcan_draft(tn, draft_id):
                    continue
                self.store.append_vulcan_message(
                    task_number=tn, author="echo", source="vulcan",
                    kind="draft", draft_id=draft_id,
                    draft_meta_json=json.dumps(card_meta(run, title)),
                    now=int(time.time()),
                )
                log.info("browser-run carded task=%s run=%s", tn, run)
            except Exception as e:  # noqa: BLE001 — never break delivery
                log.warning("browser-run card failed task=%s file=%s err=%s",
                            task.get("task_number"), getattr(p, "name", "?"), e)
        return owned

    def _post_unshared_attachments(
        self, task: dict, snapshot: dict[str, float], delivered_texts: list[str],
    ) -> None:
        """The share-what-you-fetched BACKSTOP: a model can pull files into
        attachments/, tell the person everything is above, and never deliver
        a message that carries a link.
        Prompts bend; this doesn't: any file that appeared in attachments/
        during the turn and is named in NO delivered message gets auto-posted
        as a links message (images inline). Deterministic, fail-open."""
        try:
            tn = int(task["task_number"])
            adir = self._es._workspace_for(task) / "attachments"
            if not adir.is_dir():
                return
            new = [
                p for p in adir.iterdir()
                if p.is_file() and not p.name.startswith(".")
                and p.stat().st_mtime > snapshot.get(p.name, 0.0)
            ]
            if not new:
                return
            corpus = "\n".join(delivered_texts)
            # A RECORDING IS NOT A PILE OF PHOTOS. Recorder
            # frames/manifests (bw_<run>_NNNNN.jpg / bw_<run>.json) are the
            # player card's content, so this backstop must never embed them:
            # a few recorded runs would flood the thread with inline images. They get their card instead (below).
            player_owned = self._card_browser_runs(task, new)
            unshared = sorted(
                (p for p in new
                 if p.name not in corpus
                 and not _is_recording_artifact(p.name)
                 and not _is_progress_feed(p)
                 and p.name not in player_owned),
                key=lambda p: p.stat().st_mtime,
            )[:8]
            if not unshared:
                return
            lines = ["📎 Files from this turn:"]
            for p in unshared:
                url = f"/api/tasks/{tn}/attachments/{p.name}"
                if p.suffix.lower() in self._IMG_EXTS:
                    lines.append(f"![{p.name}]({url})")
                else:
                    lines.append(f"[{p.name}]({url})")
            self.store.append_vulcan_message(
                task_number=tn, author="echo", source="vulcan",
                body="\n\n".join(lines), now=int(time.time()),
            )
            log.info(
                "attachment backstop posted task=%s files=%s",
                tn, [p.name for p in unshared],
            )
        except Exception as e:  # noqa: BLE001 — never break delivery
            log.warning("attachment backstop failed task=%s err=%s",
                        task.get("task_number"), e)

    def _slack_beat_sink(self, task: dict) -> Optional[Callable[[str], None]]:
        """Post mid-turn beats into the Slack thread of a SLACK-origin turn.

        Beats are the "got it, checking…" → tools → findings rhythm the owner asked
        for on Slack. On the web they are store rows the page
        polls; a Slack thread has no poll, so a beat that only lands in the
        store is a beat the person who asked never sees — the unified path
        would have looked SLOWER than the path it replaced.

        EVERYONE sees working status, including a non-owner requester
        — which means each beat is SCREENED, because the
        sensitivity gate only ever saw the finished reply and a mid-turn beat
        would otherwise walk around it. For an org member that screen is a
        pure redaction (no model call); only an external stranger's beat
        reaches the classifier. A beat the gate will not release is dropped,
        not held: the finished reply carries the hold.
        """
        try:
            from neo.web.routes import tasks as tasks_mod

            addr = next(
                (c["address"] for c in tasks_mod.connected_channels(self.store, task)
                 if c["kind"] == "slack"), None,
            )
        except Exception:  # noqa: BLE001
            addr = None
        if not (addr and addr.get("channel") and addr.get("thread_ts")):
            return None
        requester = self._requester_of(task)
        tn = int(task["task_number"])

        def _beat(text: str) -> None:
            try:
                from neo.domain.app_plugins.slack import gate as slack_gate, transmit as slack_transmit

                out = slack_gate.screen(
                    self.store, task, requester_email=requester,
                    request_text="", reply=text,
                )
                if out is not None:
                    if out.action != "post" or not out.reply:
                        log.info("slack beat screened out task=%s verdict=%s",
                                 tn, out.verdict)
                        return
                    text = out.reply
                slack_transmit.post_chunked(
                    channel=addr["channel"], text=text,
                    thread_ts=addr["thread_ts"], armed_by=requester,
                    task_number=tn,
                )
            except Exception as e:  # noqa: BLE001 — a beat never breaks a turn
                log.warning("slack beat failed task=%s err=%s", tn, e)

        return _beat

    def _make_on_partial(
        self, task: dict, partials: list[int],
        delivered_texts: list[str] | None = None,
        beat_sink: Optional[Callable[[str], None]] = None,
    ) -> Callable[[str], None]:
        """Per-block streaming delivery (multi-message turns):
        each plain text block Neo emits mid-turn posts as its OWN thread
        message immediately — the working pill stays live between them. Meta
        tags are stripped defensively (card/meta blocks never reach this —
        the pump holds them for the full pipeline)."""
        store = self.store
        tn = int(task["task_number"])

        def _on_partial(text: str) -> None:
            # Internal monologue / compaction preamble must never post as a
            # chat beat: "the owner is asking me to…", "Updating
            # NOTES.md…", the "session continued from a previous conversation"
            # machinery. Drop them here; the model's real user-facing beats
            # still post.
            try:
                from neo.core.stream_drain import is_internal_beat, strip_compaction
                if is_internal_beat(text):
                    return
                text = strip_compaction(text)
            except Exception:  # noqa: BLE001
                pass
            clean = text
            try:
                from neo.web import turn_meta
                clean = turn_meta.extract(text)[0]
            except Exception:  # noqa: BLE001
                pass
            clean = (clean or "").strip()
            if not clean:
                return
            try:  # never store a link to an attachment that isn't there
                from neo.web import attachment_refs
                clean = attachment_refs.resolve(clean, tn, self._es._workspace_for(task))
            except Exception:  # noqa: BLE001
                pass
            store.append_vulcan_message(
                task_number=tn, author="echo", source="vulcan",
                body=clean, now=int(time.time()),
            )
            partials.append(1)
            if delivered_texts is not None:
                delivered_texts.append(clean)
            if beat_sink is not None:
                beat_sink(clean)

        return _on_partial

    def _make_deliver(
        self,
        task: dict,
        *,
        status_refs: dict,
        group_kinds: set,
        turn_started_at: int,
        hb_path: Path,
        partials: list[int] | None = None,
        delivered_texts: list[str] | None = None,
        attach_snapshot: dict[str, float] | None = None,
        flip_status: bool = True,
        attachment_backstop: bool = True,
        slack_screen: bool = False,
        cold: bool = False,
        cold_seen: Optional[list[bool]] = None,
        context_ms: Optional[int] = None,
        context_cache_hit: Optional[bool] = None,
        first_visible: Optional[list[int]] = None,
        latest_ask: str = "",
        clock: Any = None,
        origin: Optional[str] = None,
        requester: Optional[str] = None,
    ) -> Callable[[str], None]:
        """Completion callback for neo_session's pump (runs sync, in its
        executor). Clears the streaming stamp first, then hands the reply to
        routes' full post-processing (_deliver_neo_reply: cards, mirrors,
        title, status flip). Until that refactor lands, falls back to
        neo_session's minimal store delivery so the daemon is runnable
        standalone."""
        store, es = self.store, self._es
        tn = int(task["task_number"])

        def _deliver(final_text: str) -> None:
            try:
                hb_path.unlink(missing_ok=True)
            except OSError:
                pass
            deliverer = None
            try:
                from neo.web.routes import tasks as tasks_mod

                deliverer = getattr(tasks_mod, "_deliver_neo_reply", None)
            except Exception:  # noqa: BLE001
                deliverer = None
            if deliverer is None:
                log.warning(
                    "routes._deliver_neo_reply not available — minimal "
                    "delivery for task=%s (no cards/mirrors/title)", tn,
                )
                es._default_on_turn_complete(store, tn)(final_text)
                if attachment_backstop:
                    self._post_unshared_attachments(
                        task, attach_snapshot or {},
                        (delivered_texts or []) + [final_text or ""],
                    )
                return
            # A post-only delivery must leave status exactly as it found it.
            # _deliver_neo_reply flips to 'pending' itself when it judges the
            # text unusable (an SDK auth error surfaced AS the reply), which
            # on a stray turn would re-arm the reaper against a task the user
            # is not waiting on.
            prior_status = None
            if not flip_status:
                try:
                    prior_status = (store.get_task(tn) or {}).get("status")
                except Exception:  # noqa: BLE001
                    prior_status = None
            # SENSITIVITY GATE (D2/S5). A NON-OWNER's Slack turn has its
            # finished reply screened before it reaches the channel. The
            # unified path must run the gate here, because bot.py's own
            # check sits in a turn this path does not run. The STORE still gets the full text
            # (the web thread always did) — what the gate shapes is what
            # reaches Slack, which is why it suppresses the mirror rather
            # than rewriting the reply.
            screened = None
            if slack_screen:
                screened = self._screen_for_slack(task, final_text, latest_ask)
            extra = {"skip_mirror_kinds": {"slack"}} if screened is not None else {}
            if origin:
                # The surface that asked gets the answer even when it is a
                # group (a #channel @-mention must get the reply itself, not
                # only beats + a card). Only passed when set, so a deliverer
                # that predates the kwarg keeps working.
                extra["origin"] = origin
            if requester:
                # Card audience + bell/push target (phase 1).
                extra["requester"] = requester
            delivered = deliverer(
                store, dict(task), final_text,
                status_refs=status_refs, group_kinds=group_kinds,
                turn_started_at=turn_started_at,
                partials_posted=len(partials or ()),
                **extra,
            )
            try:  # the speed goal's number; never lets a delivery fail
                phases: dict = {}
                if clock is not None:
                    phases = clock.row()
                    phases["total_ms"] = clock.elapsed_ms()
                self.store.log_turn_timing(
                    tn, started_at=turn_started_at, delivered_at=int(time.time()),
                    cold=(cold_seen[-1] if cold_seen else cold),
                    context_ms=context_ms, partials=len(partials or ()),
                    context_cache_hit=context_cache_hit,
                    first_visible_ms=(first_visible[0] if first_visible else None),
                    **phases,
                )
            except Exception as e:  # noqa: BLE001
                log.debug("turn timing not recorded task=%s: %s", tn, e)
            if screened is not None:
                self._deliver_screened_to_slack(
                    task, screened, status_refs=status_refs,
                    latest_ask=latest_ask,
                )
            # Anything fetched into attachments/ this turn that no delivered
            # message names gets auto-posted now (see _post_unshared_attachments).
            if delivered_texts is not None:
                delivered_texts.append(final_text or "")
            if attachment_backstop:
                self._post_unshared_attachments(
                    task, attach_snapshot or {}, delivered_texts or [],
                )
            # _deliver_neo_reply leaves the status flip to its caller (the
            # legacy path self-chains first; sessions don't — interrupt-inject
            # replaces it). Without this, every session turn left the task
            # stuck 'pending' with the working badge forever.
            # False = unusable text: stay pending for a retry.
            if not flip_status and prior_status:
                try:
                    if (store.get_task(tn) or {}).get("status") != prior_status:
                        store.update_task(
                            tn, status=prior_status, now=int(time.time()),
                        )
                except Exception as e:  # noqa: BLE001
                    log.warning("status restore failed task=%s err=%s", tn, e)
            if flip_status and delivered is not False:
                try:
                    store.update_task(tn, status="done", now=int(time.time()))
                except Exception as e:  # noqa: BLE001
                    log.warning("status flip failed task=%s err=%s", tn, e)

        return _deliver

    def _screen_for_slack(self, task: dict, final_text: str, latest_ask: str):
        """The gate's verdict for this reply, or None when it does not apply
        (gate off, or the owner is the one asking). Never raises."""
        try:
            from neo.domain.app_plugins.slack import gate as slack_gate

            # The dict captured at dispatch can predate the owner stamp on a
            # task Slack just minted — refetch so is_owner judges the real row.
            fresh = task
            try:
                fresh = self.store.get_task(int(task["task_number"])) or task
            except Exception:  # noqa: BLE001
                fresh = task
            requester = self._requester_of(fresh)
            if requester is None:
                # turn_requester's None is PRIMARY-USER semantics (legacy
                # the legacy author label author rows) — the same unrestricted answer the
                # workspace guard acts on. Resolve it to the task's owner so
                # is_owner() can say yes; a task with no owner stays None and
                # the gate still fails closed. Without this, the owner's own
                # DM is screened as a stranger's.
                requester = (fresh.get("owner_email") or "").strip().lower() or None
            return slack_gate.screen(
                self.store, dict(fresh),
                requester_email=requester,
                request_text=latest_ask, reply=_strip_turn_meta(final_text),
            )
        except Exception:  # noqa: BLE001 — a broken screen never eats a turn
            log.warning("slack screen failed task=%s", task.get("task_number"),
                        exc_info=True)
            return None

    def _deliver_screened_to_slack(
        self, task: dict, outcome, *, status_refs: dict, latest_ask: str,
    ) -> None:
        """Put the GATE's output into the Slack thread: the redacted reply, a
        refusal, or the "checking with the owner" note that pairs with a
        parked approval. Edits the turn's "working…" placeholder when there is
        one, so the thread does not grow a second message."""
        tn = int(task["task_number"])
        try:
            from neo.domain.app_plugins.slack import gate as slack_gate, transmit as slack_transmit
            from neo.web.routes import tasks as tasks_mod

            addr = next(
                (c["address"] for c in tasks_mod.connected_channels(self.store, task)
                 if c["kind"] == "slack"), None,
            )
            if not (addr and addr.get("channel") and addr.get("thread_ts")):
                return
            requester = self._requester_of(task)
            if outcome.action == "block":
                text = "I can't share that here."
            elif outcome.action == "hold":
                parked = slack_gate.hold_and_notify_owner(
                    self.store, task, channel=addr["channel"],
                    thread_ts=addr["thread_ts"], requester_email=requester,
                    request_text=latest_ask, held_reply=outcome.reply or "",
                )
                text = (
                    "Let me check with the owner before I share that — "
                    "I'll follow up."
                ) if parked else "I can't share that here."
            else:
                # Never let the [TOOLS]/[SUMMARY]/[TITLE] trailer reach Slack:
                # this path posts the gate's text verbatim, so it must strip
                # what _deliver_neo_reply strips for every other channel
                # (the owner's DM reply carried the
                # raw trailer).
                text = _strip_turn_meta(outcome.reply or "")
            if not text:
                return
            log.info("slack gate task=%s verdict=%s action=%s",
                     tn, outcome.verdict, outcome.action)
            ref = (status_refs or {}).get("slack") or {}
            if ref.get("ts"):
                try:
                    from neo.channels.slack import slack_api  # type: ignore

                    if slack_api.update_message(ref["channel"], ref["ts"], text):
                        return
                except Exception:  # noqa: BLE001 — fall through to a post
                    pass
            slack_transmit.post_chunked(
                channel=addr["channel"], text=text,
                thread_ts=addr["thread_ts"], armed_by=requester, task_number=tn,
            )
        except Exception:  # noqa: BLE001 — never break delivery
            log.warning("screened slack delivery failed task=%s", tn, exc_info=True)

    # -- legacy fallback -------------------------------------------------------

    def _spawn_legacy(self, task_number: int, prompt: str) -> None:
        """The caller already got 'accepted', so a failed session turn is OURS
        to recover — immediately, not via the reaper's 60s+ sweep. Same spawn
        shape as routes._spawn_neo_run minus the root-only chown dance (this
        daemon already runs as the service user with its own HOME)."""
        env = dict(os.environ)
        try:
            env["NEO_TURN_PROMPT_B64"] = env["ECHO_TURN_PROMPT_B64"] = base64.b64encode(  # MIRROR(neoenv): ECHO_ twin
                (prompt or "").encode("utf-8")
            ).decode("ascii")
        except Exception:  # noqa: BLE001
            env.pop("NEO_TURN_PROMPT_B64", None)
            env.pop("ECHO_TURN_PROMPT_B64", None)
        # Goal 3: the worker's turn clock starts HERE (when this daemon
        # accepted the turn), so the spawn + import shows in turn_timings.
        accepted_at = getattr(self, "_legacy_accepted_at", {}).pop(task_number, None)
        if accepted_at is not None:
            env["NEO_TURN_ACCEPTED_AT"] = env["ECHO_TURN_ACCEPTED_AT"] = f"{float(accepted_at):.3f}"  # MIRROR(neoenv)
        else:
            env.pop("NEO_TURN_ACCEPTED_AT", None)
            env.pop("ECHO_TURN_ACCEPTED_AT", None)
        try:
            logf: Any = open(_neo_paths.runtime_log("echo-worker.log"), "a")
        except OSError:
            logf = subprocess.DEVNULL
        try:
            subprocess.Popen(
                [sys.executable, "-m", "neo.web.neo_worker", str(task_number)],
                cwd=str(_REPO_ROOT),
                env=env,
                start_new_session=True,
                stdout=logf,
                stderr=logf,
            )
            log.info("legacy fallback spawned task=%s", task_number)
        except Exception as e:  # noqa: BLE001
            log.error("legacy fallback spawn failed task=%s err=%s", task_number, e)
        finally:
            if logf is not subprocess.DEVNULL:
                try:
                    logf.close()
                except Exception:  # noqa: BLE001
                    pass

    # -- heartbeat stamps ------------------------------------------------------

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECS)
            try:
                self.sweep_heartbeats()
            except Exception as e:  # noqa: BLE001 — the loop must survive
                log.warning("heartbeat sweep failed: %s", e)

    def sweep_heartbeats(self) -> None:
        """Touch ``<workspace>/.session-streaming`` for every mid-stream
        session; remove stamps whose session went idle or away. mtime is the
        liveness signal — the reaper should treat a stamp older than ~30s as
        a dead daemon and fall back to its normal behavior."""
        live: set[Path] = set()
        for sess in list(self.manager.sessions.values()):
            if sess.state != "streaming":
                continue
            p = Path(sess.workspace) / HEARTBEAT_NAME
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
                live.add(p)
            except OSError as e:
                log.debug("heartbeat touch failed %s: %s", p, e)
        for p in self._hb_paths - live:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        self._hb_paths = live


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s session-worker %(name)s %(levelname)s %(message)s",
    )
    # Same env shape as neo_worker: SDK OAuth from the cred-synced ~/.claude,
    # bundled CLI reachable from the service user's local bin.
    from neo.core.paths import service_bin_dir, service_home
    os.environ.setdefault("HOME", service_home())
    if service_bin_dir() not in os.environ.get("PATH", ""):
        os.environ["PATH"] = service_bin_dir() + ":" + os.environ.get("PATH", "")
    # This process IS the session worker — the flag gates neo_session.
    from neo.core.config import stamp_env_default
    stamp_env_default(os.environ, "SESSION_WORKER", "1")  # MIRROR(neoenv)
    # Hosted Slack intake (ECHO_SLACK_IN_SESSIONS, default off). Guarded so a
    # Slack problem can never stop web/email turns from being served.
    try:
        from neo.channels import slack_host
        slack_host.start_in_thread()
    except Exception as e:  # noqa: BLE001
        log.warning("slack-host failed to start (sessions unaffected): %s", e)
    worker = SessionWorker()
    asyncio.run(worker.run_forever())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
