"""Sync shim for the web app request handlers → the session-worker daemon.

The web app's routes are sync code on an asyncio server that must NEVER own SDK
clients (see neo/web/session_worker.py). This module is the entire coupling
surface: blocking unix-socket calls with a hard 2s timeout, and False/None on
ANY failure so the caller always has a clean signal to take the legacy
subprocess path instead. No SDK imports, no store, no asyncio.

Usage in routes/tasks.py (the _run_composer_message dispatch point):

    from neo.web import neo_session_client
    if neo_session_client.available() and neo_session_client.submit(tn, body):
        return ...          # daemon owns the turn (incl. its own fallback)
    # else: legacy _spawn_neo_run path, unchanged
"""
from __future__ import annotations

import json
import os
from neo.core.config import setting, env_get
import socket
import time
from typing import Any, Optional

SOCK_ENV = "NEO_SESSIONS_SOCK"
# Requests are tiny and the daemon replies before doing heavy work (turn
# dispatch is fire-and-forget on its side) — 2s is generous; anything slower
# means the daemon is wedged and the caller should fall back.
TIMEOUT_SECS = 2.0
_AVAILABLE_TTL_SECS = 5.0

_available_cache: dict[str, Any] = {"at": 0.0, "ok": False}


def _sock_path() -> str:
    """The worker's socket, in a folder only the service opens. In /tmp any
    account could take the name first, and would be handed every prompt."""
    from neo.core import paths
    return env_get(SOCK_ENV) or str(paths.data() / "run" / "neo-sessions.sock")


def _request(payload: dict, timeout: Optional[float] = None) -> Optional[dict]:
    """One line out, one line back. None on ANY failure — connect refused,
    timeout, short read, garbage reply. Never raises."""
    if timeout is None:
        timeout = TIMEOUT_SECS  # read at call time so it stays tunable
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(_sock_path())
            s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        if not buf.strip():
            return None
        resp = json.loads(buf.decode("utf-8"))
        return resp if isinstance(resp, dict) else None
    except Exception:  # noqa: BLE001 — the contract is "never raises"
        return None


def submit(task_number: int, prompt: str, *, spoken: bool = False,
           requester: str | None = None) -> bool:
    """Hand one composer turn to the session worker. True ⇒ the daemon
    accepted it and owns delivery (including its own legacy fallback); False
    ⇒ the caller must dispatch the turn itself.

    ``spoken`` (voice P1): the turn arrived on a live call; the daemon adds
    the spoken-turn rule to this turn only. Omitted from the wire when False,
    so a typed turn's request is byte-identical to before."""
    payload = {"op": "turn", "task_number": int(task_number), "prompt": prompt}
    if spoken:
        payload["spoken"] = True
    # MULTI-USER: the human who triggered this turn, decided by
    # the composer at the moment the message landed. The worker must not
    # re-derive it from "the newest message" later (a second person posting
    # in between used to steal the turn).
    if requester:
        payload["requester"] = str(requester).strip().lower()
    resp = _request(payload)
    return bool(resp and resp.get("ok") and resp.get("accepted"))


def status(task_number: int) -> Optional[str]:
    """'streaming' | 'idle' | 'none', or None when the daemon is unreachable.
    The reaper's "is a session already working this task?" probe."""
    resp = _request({"op": "status", "task_number": int(task_number)})
    if resp and resp.get("ok"):
        state = resp.get("state")
        return state if isinstance(state, str) else None
    return None


def available() -> bool:
    """Sessions are usable: rollout flag is on AND the daemon answers a ping.
    The ping result is cached ~5s so the composer hot path doesn't pay a
    socket round-trip per message; the flag is re-read every call (cheap,
    and lets an env flip take effect immediately)."""
    if setting("SESSION_WORKER") != "1":
        return False
    # A test run must NEVER reach the production daemon/socket: a fixture
    # task briefly leaked real session turns onto prod task #1
    # when a suite ran on the live host with the flag inherited. Belt-and-
    # braces with per-test env hygiene.
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    now = time.monotonic()
    if now - _available_cache["at"] < _AVAILABLE_TTL_SECS:
        return bool(_available_cache["ok"])
    resp = _request({"op": "ping"})
    ok = bool(resp and resp.get("ok"))
    _available_cache["at"] = now
    _available_cache["ok"] = ok
    return ok


def _reset_available_cache() -> None:
    """Test hook — the 5s cache would otherwise leak across tests."""
    _available_cache["at"] = 0.0
    _available_cache["ok"] = False
