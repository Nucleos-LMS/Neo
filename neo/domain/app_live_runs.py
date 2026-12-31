"""The app runs that are driving a browser RIGHT NOW.

The browser view should list every browser, VM or device Neo is using. An app
automation (``tools/app_run.py acme``, the ``device_browser`` entitlement) can
work in a POPUP on the person's own Chrome, in a window the harness has
minimized, and that popup can stay open after the walker returns, while the
pane shows only its own tab. Unless the server knows which tabs a run is in,
nothing can list them.

``app_runner.run`` registers each run here for exactly as long as its sandbox
is up (plus a short tail, because a popup often outlives the run that opened
it), and the pane's surfaces index (``GET /api/browser-surfaces``) reads it:

* ``device`` runs: the Chrome page targets that exist on the device when the
  run starts are its ``baseline``. A page target there afterwards that is not
  in the baseline was opened during the run (its own tab and every popup it
  spawned) and is attributed to it. Attribution is cached on the record
  (``targets``) so the pane can ``attach`` to one by id.
* ``vm`` runs: shown on the requester's home VM tab.
* ``server`` runs: the sandbox's own headless Chromium. Listed (who, what,
  since) but not streamable: the sandbox exposes no debugging port, on
  purpose.

Pure and in-memory in the process that runs the app (the web app), like
``neo.web.pane_tabs``. The device's CDP websocket and its gate bearer live
here only so the index can ask that Chrome for its targets; ``public()``
never returns them.
"""
from __future__ import annotations

import itertools
import json
import logging
import threading
import time
from typing import Any

log = logging.getLogger(__name__)

# A finished run stays listed this long: a popup can stay
# open on the device after the run returned.
ENDED_TAIL_SECS = 15 * 60
_CAP = 64  # never grow without bound (a cron loop of failing runs)

_LOCK = threading.Lock()
_RUNS: dict[str, dict[str, Any]] = {}
_SEQ = itertools.count(1)


def _now() -> float:
    return time.time()


def clear() -> None:
    with _LOCK:
        _RUNS.clear()


def start(*, requester: str | None, slug: str, task: int | None, kind: str,
          device_id: str | None = None, label: str | None = None,
          ws: str | None = None, headers: dict[str, str] | None = None,
          baseline: list[str] | None = None) -> str | None:
    """Register a run that is about to launch. ``kind``: device|vm|server.
    Returns the run id (None without a requester: nobody could see it)."""
    who = (requester or "").strip().lower()
    if not who or kind not in ("device", "vm", "server"):
        return None
    rid = f"run{next(_SEQ)}-{int(_now())}"
    rec = {"id": rid, "requester": who, "slug": slug, "task": int(task) if task else None,
           "kind": kind, "device_id": device_id or None, "label": label or None,
           "started_at": _now(), "ended_at": None, "state": "running",
           "baseline": None if baseline is None else set(baseline),
           "targets": {}, "_ws": ws or None, "_headers": dict(headers or {})}
    with _LOCK:
        _RUNS[rid] = rec
        _prune_locked()
    return rid


def end(run_id: str | None, status: str = "ended") -> None:
    if not run_id:
        return
    with _LOCK:
        rec = _RUNS.get(run_id)
        if rec is not None:
            rec["ended_at"] = _now()
            rec["state"] = status or "ended"
        _prune_locked()


def _prune_locked() -> None:
    now = _now()
    for rid, r in list(_RUNS.items()):
        if r["ended_at"] and now - r["ended_at"] > ENDED_TAIL_SECS:
            _RUNS.pop(rid, None)
    if len(_RUNS) > _CAP:
        for rid in sorted(_RUNS, key=lambda k: _RUNS[k]["started_at"])[: len(_RUNS) - _CAP]:
            _RUNS.pop(rid, None)


def runs_for(requester: str | None) -> list[dict[str, Any]]:
    """The requester's own runs (live, then recently ended), newest first.
    Internal records: callers outside this module want ``public()``."""
    who = (requester or "").strip().lower()
    if not who:
        return []
    with _LOCK:
        _prune_locked()
        out = [r for r in _RUNS.values() if r["requester"] == who]
    out.sort(key=lambda r: (r["ended_at"] is not None, -r["started_at"]))
    return out


def attribute(run_id: str, targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Given the device's CURRENT page targets (CDP targetInfos), cache and
    return the ones this run opened: everything not in its baseline. A run
    whose baseline could not be read attributes nothing (never a guess at a
    person's own tabs)."""
    with _LOCK:
        rec = _RUNS.get(run_id)
        if rec is None or rec["baseline"] is None:
            return []
        mine: dict[str, dict[str, Any]] = {}
        for t in targets:
            tid = str(t.get("targetId") or "")
            if not tid or t.get("type") != "page" or tid in rec["baseline"]:
                continue
            mine[tid] = {"id": tid, "url": str(t.get("url") or "")[:2000],
                         "title": str(t.get("title") or "")[:300],
                         "popup": bool(t.get("openerId"))}
        rec["targets"] = mine
        return list(mine.values())


def find_target(requester: str | None, target_id: str | None
                ) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """``(run, target)`` for one of the requester's OWN runs' attributed
    tabs, or None. Another requester's run is None, exactly like a typo."""
    who = (requester or "").strip().lower()
    if not (who and target_id):
        return None
    with _LOCK:
        for r in _RUNS.values():
            if r["requester"] != who:
                continue
            t = r["targets"].get(str(target_id))
            if t is not None:
                return dict(r), dict(t)
    return None


def endpoint(run_id: str) -> tuple[str | None, dict[str, str]]:
    """The device CDP websocket (+ gate headers) a run drives, for the
    surfaces index's target read. Never serialized."""
    with _LOCK:
        r = _RUNS.get(run_id) or {}
        return r.get("_ws"), dict(r.get("_headers") or {})


def public(rec: dict[str, Any]) -> dict[str, Any]:
    """What a client may see of a run: no endpoint, no headers, no baseline."""
    return {"id": rec["id"], "slug": rec["slug"], "task": rec["task"],
            "kind": rec["kind"], "device_id": rec["device_id"], "label": rec["label"],
            "state": rec["state"], "started_at": rec["started_at"],
            "ended_at": rec["ended_at"]}


def driver_label(rec: dict[str, Any]) -> str:
    """"app acme, task 12" — who is driving, in plain words."""
    out = f"app {rec.get('slug') or '?'}"
    if rec.get("task"):
        out += f", task {rec['task']}"
    return out


def page_targets(ws: str | None, headers: dict[str, str] | None = None,
                 timeout: float = 6.0) -> list[dict[str, Any]] | None:
    """The page targets of the Chrome at browser-level CDP websocket ``ws``
    (``Target.getTargets``), or None when it cannot be read. BLOCKING: call
    it from a worker thread (app_runner.run already is one)."""
    if not ws:
        return None
    try:
        from websockets.sync.client import connect
    except ImportError:  # pragma: no cover — Neo's venv has websockets
        return None
    try:
        from neo.domain import browser_door
        with connect(ws, sock=browser_door.device_sock(ws, timeout),
                     additional_headers=dict(headers or {}) or None,
                     open_timeout=timeout, close_timeout=2, max_size=None) as c:
            c.send(json.dumps({"id": 1, "method": "Target.getTargets"}))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                msg = json.loads(c.recv(timeout=max(0.1, deadline - time.monotonic())))
                if msg.get("id") == 1:
                    infos = (msg.get("result") or {}).get("targetInfos") or []
                    return [t for t in infos if t.get("type") == "page"]
    except Exception:  # noqa: BLE001 — an unreadable device lists nothing
        log.info("app_live_runs: target read failed", exc_info=True)
    return None
