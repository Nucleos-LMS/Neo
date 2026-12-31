"""Hang watchdog for a home VM's input path.

WHY (Avery's MacBook Air home VM). ``neo vm screenshot`` kept
answering while ``neo vm click``/``type`` hung for 13s+ and the person's own
clicks in the VM froze too: the input path (xdotool / the in-VM agent / an X
grab) wedged while the eyes still worked. Nothing noticed and nothing
recovered: every later step queued behind the stuck one on the same locks.

WHAT THIS DOES, per VM:
  1. DEADLINE. Every step runs in a worker thread and the caller waits at
     most ``deadline_for(action)``. On expiry the caller gets ``VmStalled``
     (504, a JSON error naming the step and the wait) instead of hanging.
     While that step is still stuck, the NEXT step is refused at once (it
     would only queue behind it) and also counts as a stall.
  2. STALL COUNTER. Consecutive stalls are counted per VM; a completed INPUT
     step resets the count (a screenshot does not: the eyes worked all
     through the hang). At ``stall_limit`` stalls (default 2,
     ``NEO_VM_STALL_LIMIT``), or when one step stays blocked past
     ``hard_secs`` (``NEO_VM_HARD_STALL_SECS``, default 45), the VM is
     RECOVERED with the least disruptive tier that has not just been tried:
       input   -> kill stuck xdotool, release held keys/buttons, restart the
                  in-VM agent (windows and tabs survive)
       display -> restart X, the window manager, VNC, the browser and the
                  agent (windows are lost; tabs must be reopened)
       vm      -> stop and start the whole VM
     A tier escalates only when the previous recovery was within
     ``escalate_secs`` (30 min); otherwise it starts again at ``input``.
  3. RATE LIMIT. At most one recovery per VM per ``recover_gap_secs``
     (``NEO_VM_RECOVER_GAP_SECS``, default 300), so it can never loop.
     Every recovery is logged and, through the notifier hook the web app
     registers, posts one line into the leasing task's thread (else the
     stalled task's).

The recovery itself lives with the VM (``HomeVM.recover``) and runs over the
device TERMINAL, never the agent link that may be the wedged part. This
module only decides WHEN; ``vm_pool`` supplies HOW.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger(__name__)

TIERS = ("input", "display", "vm")
INPUT_ACTIONS = frozenset({"click", "double_click", "right_click", "type", "key",
                           "scroll", "move", "drag", "goto"})

STEP_SECS = 15.0          # click / key / scroll / move / drag (xdotool is ~0.1s)
SHOT_SECS = 20.0
GOTO_SECS = 20.0
TYPE_BASE_SECS = 10.0
TYPE_PER_CHAR = 0.06      # xdotool types with --delay 45ms
TYPE_MAX_SECS = 300.0
STALL_LIMIT = 2
HARD_STALL_SECS = 45.0
RECOVER_GAP_SECS = 300.0
ESCALATE_SECS = 1800.0


def _num(name: str, default: float) -> float:
    try:
        from neo.core.config import setting
        raw = setting(name, "") or ""
        return float(raw) if raw.strip() else default
    except (TypeError, ValueError):
        return default


def deadline_for(action: str, args: dict | None = None) -> float:
    """The hard per-step deadline in seconds. ``NEO_VM_STEP_DEADLINE_SECS``
    scales the plain input steps; typing is paced by its length."""
    args = args or {}
    base = _num("VM_STEP_DEADLINE_SECS", STEP_SECS)
    if action == "type":
        n = len(str(args.get("text") or ""))
        return min(TYPE_MAX_SECS, max(base, TYPE_BASE_SECS + TYPE_PER_CHAR * n))
    if action == "goto":
        return max(base, GOTO_SECS)
    if action == "screenshot":
        return max(base, SHOT_SECS)
    return base


class VmStalled(RuntimeError):
    """A step missed its deadline (or another stuck step blocks it).

    ``vm_pool`` re-raises it as a ``VmRefused`` 504 so the route answers JSON
    with these fields."""

    def __init__(self, msg: str, **extra: Any):
        super().__init__(msg)
        self.extra = extra


@dataclass
class _Dev:
    stalls: int = 0
    inflight: dict | None = None        # {"id", "action", "since", "deadline", "task"}
    seq: int = 0
    last_recover: float = -1e18
    last_tier: str = ""
    history: list = field(default_factory=list)   # (when, tier, why, ok) newest last


class Watchdog:
    """Per-VM deadline + stall counter + rate-limited recovery.

    Everything time- or effect-shaped is injectable for tests: ``clock``,
    ``spawn(fn)`` (runs ``fn`` in the background), and per call the
    ``recover(tier) -> str`` effect. ``notifier(device_id, task, who, text)`` is
    the one-line thread note (registered by the web app; it posts into the
    lease holder's thread, else the stalled task's)."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 spawn: Callable[[Callable[[], None]], None] | None = None,
                 stall_limit: int | None = None, hard_secs: float | None = None,
                 recover_gap_secs: float | None = None,
                 escalate_secs: float | None = None):
        self.clock = clock
        self._spawn = spawn or (lambda fn: threading.Thread(
            target=fn, name="vm-watchdog", daemon=True).start())
        self._limit, self._hard = stall_limit, hard_secs
        self._gap, self._esc = recover_gap_secs, escalate_secs
        self._devs: dict[str, _Dev] = {}
        self._lock = threading.Lock()
        # notifier(device_id, stalled task, requester, one line)
        self.notifier: Callable[[str, int | None, str | None, str], None] | None = None

    # settings are read per use so an env change needs no restart of the object
    @property
    def stall_limit(self) -> int:
        return max(1, int(self._limit if self._limit is not None
                          else _num("VM_STALL_LIMIT", STALL_LIMIT)))

    @property
    def hard_secs(self) -> float:
        return float(self._hard if self._hard is not None
                     else _num("VM_HARD_STALL_SECS", HARD_STALL_SECS))

    @property
    def recover_gap_secs(self) -> float:
        return float(self._gap if self._gap is not None
                     else _num("VM_RECOVER_GAP_SECS", RECOVER_GAP_SECS))

    @property
    def escalate_secs(self) -> float:
        return float(self._esc if self._esc is not None
                     else _num("VM_RECOVER_ESCALATE_SECS", ESCALATE_SECS))

    def _dev(self, device_id: str) -> _Dev:
        d = self._devs.get(device_id)
        if d is None:
            d = self._devs[device_id] = _Dev()
        return d

    # -- reads ---------------------------------------------------------------
    def stalls(self, device_id: str) -> int:
        with self._lock:
            return self._dev(device_id).stalls

    def public(self, device_id: str) -> dict:
        """For ``neo vm status``: the counter and the last recoveries."""
        with self._lock:
            d = self._dev(device_id)
            now = self.clock()
            inf = d.inflight
            return {"stalls": d.stalls, "stall_limit": self.stall_limit,
                    "stuck_step": ({"action": inf["action"],
                                    "for_secs": round(now - inf["since"], 1)}
                                   if inf and now - inf["since"] > inf["deadline"] else None),
                    "last_recovery": ({"tier": d.last_tier,
                                       "secs_ago": round(now - d.last_recover)}
                                      if d.last_tier else None)}

    # -- the step --------------------------------------------------------------
    def run(self, device_id: str, action: str, fn: Callable[[], Any], *,
            deadline: float, task: int | None = None, who: str | None = None,
            recover: Callable[[str], str] | None = None, check: bool = True) -> Any:
        """``fn()`` with a hard deadline. Returns its value / raises its error;
        raises ``VmStalled`` when it does not finish in ``deadline`` seconds
        (``fn`` keeps running in the background and is left to its own
        transport timeout) or when an earlier stuck step still blocks
        (``check=False``: the caller already ran ``gate``)."""
        if check:
            self.gate(device_id, action, task=task, who=who, recover=recover)
        with self._lock:
            d = self._dev(device_id)
            d.seq += 1
            sid = d.seq
            d.inflight = {"id": sid, "action": action, "since": self.clock(),
                          "deadline": float(deadline), "task": task}
        box: dict[str, Any] = {}
        done = threading.Event()

        def work():
            try:
                box["value"] = fn()
            except BaseException as e:  # noqa: BLE001 - handed to the caller
                box["error"] = e
            finally:
                with self._lock:
                    dv = self._dev(device_id)
                    if dv.inflight and dv.inflight["id"] == sid:
                        dv.inflight = None
                done.set()

        threading.Thread(target=work, name=f"vm-step-{action}", daemon=True).start()
        if not done.wait(deadline):
            n = self._stall(device_id, task, who, recover,
                            f"{action} got no answer in {deadline:.0f}s")
            self._arm_hard(device_id, sid, task, who, recover)
            raise VmStalled(
                f"{action} stalled: the home VM's input path gave no answer in "
                f"{deadline:.0f}s (stall {n['stalls']} of {self.stall_limit}"
                f"{'; ' + n['recovery'] if n.get('recovery') else ''})",
                stall=True, action=action, waited_secs=round(deadline, 1), **n)
        if "error" in box:
            raise box["error"]
        if action in INPUT_ACTIONS:
            with self._lock:
                self._dev(device_id).stalls = 0
        return box.get("value")

    def gate(self, device_id: str, action: str, *, task: int | None = None,
             who: str | None = None,
             recover: Callable[[str], str] | None = None) -> None:
        """Refuse at once while an earlier step is stuck past its deadline:
        queueing behind it is the hang this module exists to stop."""
        with self._lock:
            inf = self._dev(device_id).inflight
            now = self.clock()
            stuck = inf if inf and now - inf["since"] > inf["deadline"] else None
        if not stuck:
            return
        age = now - stuck["since"]
        why = f"an earlier {stuck['action']} has been stuck {age:.0f}s"
        hard = age > self.hard_secs
        n = self._stall(device_id, task, who, recover, why, force=hard)
        raise VmStalled(
            f"{action} refused: {why} on the home VM's input path (stall "
            f"{n['stalls']} of {self.stall_limit}"
            f"{'; ' + n['recovery'] if n.get('recovery') else ''})",
            stall=True, action=action, blocked_by=stuck["action"],
            blocked_secs=round(age, 1), **n)

    # -- stalls and recovery -----------------------------------------------------
    def _stall(self, device_id: str, task: int | None, who: str | None,
               recover: Callable[[str], str] | None, why: str, *,
               force: bool = False) -> dict:
        with self._lock:
            d = self._dev(device_id)
            d.stalls += 1
            n = d.stalls
        log.warning("vm watchdog: %s stall %d/%d on %s: %s", "hard" if force else "",
                    n, self.stall_limit, device_id, why)
        out: dict[str, Any] = {"stalls": n}
        if recover is not None and (force or n >= self.stall_limit):
            got = self.maybe_recover(device_id, recover, why=why, task=task, who=who)
            out["recovery"] = got["note"]
            out["recovery_tier"] = got.get("tier")
        return out

    def _arm_hard(self, device_id: str, sid: int, task: int | None, who: str | None,
                  recover: Callable[[str], str] | None) -> None:
        """When the stuck step is STILL stuck at ``hard_secs``, recover even
        if no second step came along to count a stall."""
        if recover is None:
            return
        with self._lock:
            inf = self._dev(device_id).inflight
            if not inf or inf["id"] != sid:
                return
            left = inf["since"] + self.hard_secs - self.clock()

        def fire():
            with self._lock:
                inf2 = self._dev(device_id).inflight
                still = bool(inf2 and inf2["id"] == sid)
                age = self.clock() - inf2["since"] if still else 0
            if still:
                self.maybe_recover(device_id, recover, task=task, who=who,
                                   why=f"{inf2['action']} blocked {age:.0f}s")

        t = threading.Timer(max(0.0, left), fire)
        t.daemon = True
        t.start()

    def next_tier(self, device_id: str) -> str:
        with self._lock:
            d = self._dev(device_id)
            if d.last_tier and self.clock() - d.last_recover < self.escalate_secs:
                i = TIERS.index(d.last_tier) if d.last_tier in TIERS else -1
                return TIERS[min(i + 1, len(TIERS) - 1)]
            return TIERS[0]

    def maybe_recover(self, device_id: str, recover: Callable[[str], str], *,
                      why: str, task: int | None = None, who: str | None = None) -> dict:
        """Start ONE recovery in the background unless one ran within
        ``recover_gap_secs``. Returns ``{"started", "tier", "note"}``."""
        tier = self.next_tier(device_id)
        with self._lock:
            d = self._dev(device_id)
            now = self.clock()
            wait = d.last_recover + self.recover_gap_secs - now
            if wait > 0:
                note = (f"auto-recovery already ran {now - d.last_recover:.0f}s ago "
                        f"({d.last_tier}); next allowed in {wait:.0f}s")
                log.warning("vm watchdog: %s on %s: %s", why, device_id, note)
                return {"started": False, "tier": None, "note": note}
            d.last_recover, d.last_tier = now, tier
            d.stalls = 0
            stuck_id = d.inflight["id"] if d.inflight else None
        note = f"auto-recovery started: {_TIER_WORDS[tier]}"
        log.warning("vm watchdog: recovering %s (tier %s): %s", device_id, tier, why)

        def go():
            ok, detail = False, ""
            try:
                detail = str(recover(tier) or "")
                ok = True
            except Exception as e:  # noqa: BLE001 - reported, never raised
                detail = str(e)[:300]
                log.warning("vm watchdog: %s recovery of %s failed", tier, device_id,
                            exc_info=True)
            with self._lock:
                dv = self._dev(device_id)
                dv.history = (dv.history + [(self.clock(), tier, why, ok)])[-10:]
                if ok and dv.inflight and dv.inflight["id"] == stuck_id:
                    dv.inflight = None   # the stuck step was abandoned by the recovery
            line = (f"[home VM] Input stalled ({why}); auto-recovered: {_TIER_WORDS[tier]}."
                    if ok else
                    f"[home VM] Input stalled ({why}); {tier} recovery failed: {detail}")
            log.warning("vm watchdog: %s", line)
            if self.notifier is not None:
                try:
                    self.notifier(device_id, task, who, line)
                except Exception:  # noqa: BLE001
                    log.warning("vm watchdog: thread note failed", exc_info=True)

        self._spawn(go)
        return {"started": True, "tier": tier, "note": note}


_TIER_WORDS = {
    "input": "released stuck input and restarted the VM's input agent",
    "display": "restarted the VM's display and browser (reopen your tab)",
    "vm": "restarted the home VM (reopen your tab)",
}

WATCHDOG = Watchdog()
