"""Voice-loop events: let an app react when Neo starts/stops speaking.

A media app wants to pause or lower its music while Neo talks and bring it
back afterwards. Nothing here knows any provider: an app SUBSCRIBES by
declaring an ordinary app action (``app_actions``) with an ``on`` list of
events from the closed set ``EVENTS``, and asking for the ``voice_events``
permission, which a human grants once.

    client (hands-free player)  --POST /api/voice/events {event}-->  dispatch()
        -> subscribers(viewer, event)      apps the viewer can see, permission
                                           GRANTED, an action with that event
                                           in ``on``, and the viewer's OWN
                                           connection present
        -> one worker per (viewer, slug)   latest-wins mailbox; never blocks
                                           the request, never blocks another app
        -> app_actions.perform(...)        the same choke point every action
                                           uses: own credential, sandbox, audit

The request answers before any app code runs: speech is never waited on.
The person must also have turned the ``voice_media_hooks`` setting on (off by
default); the route checks it, the client checks it too.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable

log = logging.getLogger("voice_hooks")

# Closed vocabulary. A record is untrusted input: an unknown event is refused
# at validation time, never stored for some later code path to honour.
EVENTS = ("speak_start", "speak_end", "user_speech_start")
PERMISSION = "voice_events"
SETTING = "voice_media_hooks"
# Hard ceiling on one hook run, whatever the action's own timeout_s says: a
# duck that lands 20s late is worse than none.
MAX_RUN_S = 20


def validate_on(value, where: str) -> list[str]:
    """Reasons an action's ``on`` value can't be stored ([] = fine)."""
    if value is None:
        return []
    if not isinstance(value, list) or not value:
        return [f"{where}: 'on' must be a non-empty list of voice events"]
    bad = [e for e in value if e not in EVENTS]
    if bad:
        return [f"{where}: unknown voice event(s) {bad!r} — one of {list(EVENTS)}"]
    if len(set(value)) != len(value):
        return [f"{where}: 'on' lists an event twice"]
    return []


def _norm(email: str | None) -> str:
    return (email or "").strip().lower()


def subscribers(viewer: str, event: str) -> list[tuple[str, str]]:
    """[(slug, action_name)] this viewer's ``event`` should run, in slug order.

    Scoped to the VIEWER: only apps they may see, only actions whose
    connection they have connected as their own. An app whose owner never
    granted ``voice_events`` is skipped however its record reads."""
    viewer = _norm(viewer)
    if not viewer or event not in EVENTS:
        return []
    from neo.domain import app_actions, app_pins, org_apps  # noqa: WPS433
    out: list[tuple[str, str]] = []
    try:
        rows = org_apps.list_specs(viewer=viewer)
    except Exception as e:  # noqa: BLE001
        log.warning("voice_hooks: list_specs failed for %s: %s", viewer, e)
        return []
    for spec in sorted(rows, key=lambda s: str(s.get("slug") or "")):
        slug = spec.get("slug")
        if not slug or spec.get("_archived"):
            continue
        hooked = [(n, a) for n, a in app_actions.declared(spec).items()
                  if isinstance(a, dict) and a.get("entry")
                  and isinstance(a.get("on"), (list, tuple)) and event in a["on"]]
        if not hooked:
            continue
        try:
            if not org_apps.can_view(slug, viewer):
                continue
            # In the version this person fixed the app to, when they did.
            pin = app_pins.resolve(slug, viewer)
            if pin is not None:
                spec = pin.spec
                hooked = [(n, a) for n, a in app_actions.declared(spec).items()
                          if isinstance(a, dict) and a.get("entry")
                          and event in (a.get("on") or [])]
            if not org_apps.has_permission(slug, PERMISSION, spec):
                continue
        except Exception as e:  # noqa: BLE001
            log.info("voice_hooks: gate check failed %s: %s", slug, e)
            continue
        for name, a in hooked:
            if app_actions.is_connected(viewer, a.get("connection") or ""):
                out.append((slug, name))
    return out


class _Worker:
    """One app, one person: runs the newest pending event, drops the rest.

    Duck/unduck are state-setting, so jumping to the latest is right, and a
    burst of sentences can never queue minutes of runs behind each other.
    It also means an unduck waits for an in-flight duck instead of racing
    past it."""

    def __init__(self, key: tuple[str, str], run: Callable[[str, str, str], Any]):
        self.key = key
        self._run = run
        self._cv = threading.Condition()
        self._pending: tuple[str, list[str]] | None = None   # (event, actions)
        self._busy = False

    def submit(self, event: str, actions: list[str]) -> None:
        with self._cv:
            self._pending = (event, list(actions))
            if not self._busy:
                self._busy = True
                threading.Thread(target=self._loop, daemon=True,
                                 name=f"voice-hook-{self.key[1]}").start()

    def _loop(self) -> None:
        while True:
            with self._cv:
                job, self._pending = self._pending, None
                if job is None:
                    self._busy = False
                    return
            viewer, slug = self.key
            for action in job[1]:
                try:
                    self._run(viewer, slug, action)
                except Exception as e:  # noqa: BLE001 — one app never breaks another
                    log.warning("voice_hooks: %s.%s for %s raised: %s",
                                slug, action, viewer, e)


_lock = threading.Lock()
_workers: dict[tuple[str, str], _Worker] = {}


def _perform(viewer: str, slug: str, action: str) -> Any:
    from neo.domain import app_actions, app_pins, app_runner, org_apps  # noqa: WPS433
    spec = app_pins.effective(slug, viewer)[0] or {}
    act = app_actions.declared(spec).get(action) or {}
    cap = min(int(act.get("timeout_s") or MAX_RUN_S), MAX_RUN_S)

    def runner(*a, **kw):
        kw["timeout_s"] = min(int(kw.get("timeout_s") or cap), cap)
        return app_runner.run(*a, **kw)

    out = app_actions.perform(slug, spec, action, viewer=viewer,
                              can_manage=org_apps.can_manage(slug, viewer),
                              params={"_voice_event": True}, dry_run=False,
                              runner=runner)
    if not out.get("ok"):
        log.info("voice_hooks: %s.%s for %s -> %s %s", slug, action, viewer,
                 out.status, out.get("error"))
    return out


def dispatch(viewer: str, event: str, *, run: Callable | None = None) -> list[str]:
    """Queue ``event`` for every subscriber; return the slugs queued.

    Returns as soon as the work is handed to the per-app workers: the caller
    (an HTTP request on the speech path) never waits on app code."""
    viewer = _norm(viewer)
    by_slug: dict[str, list[str]] = {}
    for slug, action in subscribers(viewer, event):
        by_slug.setdefault(slug, []).append(action)
    for slug, actions in by_slug.items():
        key = (viewer, slug)
        with _lock:
            w = _workers.get(key)
            if w is None or (run is not None and w._run is not run):
                w = _workers[key] = _Worker(key, run or _perform)
        w.submit(event, actions)
    return list(by_slug)


def _reset() -> None:
    with _lock:
        _workers.clear()
