"""Home VMs as a connection target: pick, wake, and act in a thread's own tab.

``neo vm ...`` (tools/neo_vm.py) → ``/api/vm/<task>/...`` (neo/web/routes/vm.py)
→ here. The shape mirrors remote browser tabs (``neo pane``): a thread opens
its own tab, acts on it by id, and never navigates another thread's page.

THE POOL is the requester's OWN paired Macs that run a home VM
(``home_vm.vm_devices``: owner only, terminal on). Nobody else's VM is ever a
candidate: the VM's browser carries its owner's signed-in sessions, so
lending it would lend those sessions. ``pick`` orders the pool by the device
that last worked (``vm_lease.last_ok``), then by the freshest heartbeat
(Avery's device rule: go first to where it last worked).

WAKE. ``ready`` checks the VM once and starts it (``ensure``: Lima VM, X,
browser) when it is stopped or a service is down; a healthy answer is cached
for HEALTH_FRESH_SECS so a run of clicks does not re-check each time. A step
that gets no answer (the Mac slept) drops the cache, so the next call wakes
the VM again: that is the reconnect after sleep/wake.

RULES for acting (``Session``):
  - Another task holds the EXCLUSIVE lease → refused with "in use by task N"
    (whole-screen work owns the front window; focusing ours would break their
    sign-in). Reads (status, the tab list) still answer.
  - A background CONNECTION holds it → it is asked to yield at its
    next step boundary and the step waits (bounded) for a short live lease.
  - A tab owned by another task → refused. Open your own: ``neo vm new-tab``.
  - No tab named → this task's newest tab; none → only the lease holder may
    act on the whole screen.

HANGS. Every ``act`` step runs under ``vm_watchdog``'s hard
deadline and answers a 504 naming the stall instead of hanging; repeated
stalls recover the VM (``recoverer`` → ``HomeVM.recover``), and a screenshot
of a thread's own tab that shows a crashed tab reloads it (``vm_sadtab``).
"""
from __future__ import annotations

import logging
import re
import secrets
import threading
import time
from typing import Any, Callable

from neo.domain import vm_lease, vm_profiles, vm_sadtab, vm_watchdog, vm_windows
from neo.domain.home_vm import HomeVM, HomeVMError, owned_vm, vm_devices

log = logging.getLogger(__name__)

HEALTH_FRESH_SECS = 60.0
REAP_EVERY_SECS = 600.0      # a background reap per device at most this often
GUEST_FRESH_SECS = 30.0      # a guest memory reading is reused this long
SADTAB_RELOAD_WAIT = 2.5   # after F5 on a crashed tab, before the fresh shot
# A vault fill clicks the field before it types (reading the URL took focus
# to the address bar). Above this line is Chromium's tab strip + toolbar +
# bookmarks bar on the maximized 1440x900 window: a click there could land
# in the address bar, and a password typed there goes to the search engine.
VAULT_MIN_Y = 110
VAULT_URL_PROBE = "neo-url-probe-"
VAULT_STEP_SECS = 38.0
_HTTP_URL_RE = re.compile(r"^https?://[^\s]{1,2000}$")
_healthy: dict[str, float] = {}
_reaped: dict[str, float] = {}
_reaping: set[str] = set()
_guest: dict[str, tuple[float, dict]] = {}
_act_locks: dict[str, threading.RLock] = {}
_reg = threading.Lock()


class VmRefused(RuntimeError):
    """A rule said no (ownership, lease, no device). ``code`` is the HTTP status."""

    def __init__(self, msg: str, code: int = 409, **extra: Any):
        super().__init__(msg)
        self.code, self.extra = code, extra


def act_lock(device_id: str) -> threading.RLock:
    """Held across focus + action, so two threads' steps never interleave
    between "bring my window forward" and "click"."""
    with _reg:
        return _act_locks.setdefault(device_id, threading.RLock())


# -- the pool -----------------------------------------------------------------

def devices(requester: str | None) -> list[dict]:
    """The requester's VM devices, best first."""
    pool = vm_devices(requester)
    if not pool:
        return []
    who = (requester or "").strip().lower()
    seen: dict[str, float] = {}
    try:
        from neo.core import devices as dv
        seen = {d["device_id"]: float(d.get("last_seen") or 0)
                for d in dv.visible_devices(who)}
    except Exception:  # noqa: BLE001
        log.warning("vm_pool: heartbeat lookup failed", exc_info=True)
    for d in pool:
        d["last_ok"] = vm_lease.last_ok(d["device_id"], who)
        d["last_seen"] = seen.get(d["device_id"], 0.0)
    pool.sort(key=lambda d: (-d["last_ok"], -d["last_seen"]))
    return pool


def pick(requester: str | None, device: str | None = None) -> HomeVM:
    """The requester's VM: ``device`` (an id or label) when named, else the
    best of the pool. Raises ``VmRefused`` when there is none."""
    pool = devices(requester)
    if not pool:
        raise VmRefused(
            "No home VM on any of your devices. A home VM runs on your own Mac "
            "with Neo Desktop and Terminal on (Settings > My devices).", 404)
    if device:
        want = device.strip().lower()
        pool = [d for d in pool
                if d["device_id"].lower() == want or str(d.get("label") or "").lower() == want]
        if not pool:
            raise VmRefused(f"no home VM of yours is on {device!r}", 404)
    vm, why = owned_vm(requester, pool[0]["device_id"])
    if vm is None:
        from neo.domain import home_vm as _hv
        raise VmRefused(why or _hv.NO_SUCH_DEVICE,
                        503 if why == _hv.LOOKUP_FAILED else 403)
    return vm


def ready(vm: HomeVM, *, force: bool = False) -> dict:
    """Make sure the VM answers and its browser runs; start it if not."""
    now = time.monotonic()
    if not force and now - _healthy.get(vm.device_id, -1e9) < HEALTH_FRESH_SECS:
        return {"ok": True, "cached": True}
    try:
        # Once per process per device: ships new host verbs (the watchdog's
        # unwedge/redisplay, maximize-on-focus) before they are needed.
        vm.refresh_script()
    except Exception:  # noqa: BLE001
        log.warning("vm_pool: refreshing homevm.sh on %s failed", vm.label, exc_info=True)
    st = vm.status()
    msg = str(st.get("msg") or "")
    up = "vm=Running" in msg and "inactive" not in msg and "failed" not in msg
    if not up:
        st = vm.ensure()
        vm_windows.forget_focus(vm.device_id)
    _healthy[vm.device_id] = time.monotonic()
    vm_lease.note_ok(vm.device_id, vm.requester)
    return {"ok": True, "started": not up, "msg": st.get("msg")}


def lost(vm: HomeVM, err: Exception) -> None:
    """A step failed: if the Mac did not answer, re-check before the next."""
    if "no answer" in str(err) or "asleep" in str(err):
        _healthy.pop(vm.device_id, None)
        vm_windows.forget_focus(vm.device_id)


# -- resources -------------------------------------------------------

_probing: dict[str, threading.Event] = {}


def guest_health(vm: HomeVM, *, fresh: float = GUEST_FRESH_SECS, timeout: int = 20,
                 wait: float = 12.0) -> dict:
    """The guest's memory used/total and window count (``HomeVM.health``),
    reused for ``fresh`` seconds. Never raises and never blocks past
    ``wait``: an unreachable VM (a sleeping Mac: the terminal path waits
    minutes) answers ``{"error": ...}`` while the probe finishes in the
    background and the next read gets its result."""
    did = vm.device_id
    hit = _guest.get(did)
    if hit and time.monotonic() - hit[0] < fresh:
        return dict(hit[1], age_secs=int(time.monotonic() - hit[0]))
    err: dict = {}
    with _reg:
        ev = _probing.get(did)
        mine = ev is None
        if mine:
            ev = _probing[did] = threading.Event()

    def probe():
        try:
            _guest[did] = (time.monotonic(), vm.health(timeout=timeout))
        except Exception as e:  # noqa: BLE001
            err["error"] = str(e)[:200]
        finally:
            with _reg:
                _probing.pop(did, None)
            ev.set()
    if mine:
        threading.Thread(target=probe, name=f"vm-health-{did}", daemon=True).start()
    if not ev.wait(wait):
        return {"error": f"the VM did not answer in {wait:.0f}s (asleep?); try again shortly"}
    hit = _guest.get(did)
    if err or not hit:
        return {"error": err.get("error") or "no reading"}
    return dict(hit[1], age_secs=int(time.monotonic() - hit[0]))


def cached_guest_health(device_id: str) -> dict | None:
    hit = _guest.get(device_id)
    return dict(hit[1], age_secs=int(time.monotonic() - hit[0])) if hit else None


def reap(vm: HomeVM, *, dry_run: bool = False, room: int = 0) -> dict:
    """Close stale windows on ``vm`` (``vm_lease.reap_plan``); ``room`` more
    windows are about to open, so the cap is that much lower.

    Closing a window brings it to the front first (xdotool has no other way
    on Debian's version), so nothing is closed while someone holds the
    whole screen (any exclusive lease but a soft "live step"); ``dry_run``
    still reports the plan. The window that was in front is put back."""
    who = vm.requester
    st = vm_lease.state(vm.device_id, who)
    cap = max(1, vm_lease.max_windows() - max(0, int(room)))
    ex = st.get("exclusive")
    with act_lock(vm.device_id):
        rows = vm_windows.list_windows(vm)
        live = {r["id"] for r in rows}
        vm_lease.sync_tabs(vm.device_id, who, live)
        st = vm_lease.state(vm.device_id, who)
        plan = vm_lease.reap_plan(st, live, cap=cap)
        out: dict[str, Any] = {"windows": len(rows), "cap": cap,
                               "idle_hours": round(vm_lease.idle_secs() / 3600, 2),
                               "plan": plan, "closed": [], "dry_run": dry_run}
        if ex and ex.get("why") != "live step" and plan and not dry_run:
            out["skipped"] = (f"{vm_lease.holder_name(ex)} holds the whole screen; "
                              "nothing closed")
            return out
        if dry_run or not plan:
            return out
        front = next((r["id"] for r in rows if r["active"]), None)
        for c in plan:
            try:
                vm_windows.close_window(vm, c["tab"])
            except HomeVMError as e:
                if "gone" not in str(e):
                    log.warning("vm reap: closing %s on %s failed: %s", c["tab"], vm.label, e)
                    continue
            vm_lease.drop_tab(vm.device_id, who, c["tab"])
            out["closed"].append(c["tab"])
        if front and front not in out["closed"]:
            try:
                vm_windows.focus(vm, front, force=True)
            except HomeVMError:
                pass
        vm_windows.forget_focus(vm.device_id)
    log.info("vm reap on %s: closed %d of %d windows (%s)", vm.label, len(out["closed"]),
             len(rows), ", ".join(f"{c['tab']}:task {c['task']}:{c['why']}" for c in plan))
    _guest.pop(vm.device_id, None)
    return out


def maybe_reap(vm: HomeVM, *, opening: bool = False) -> dict | None:
    """The reaper's triggers. About to open a window with this VM's owned
    windows already at the cap → reap now (room for the new one). Otherwise
    at most every REAP_EVERY_SECS per device, in the background so no step
    waits on it. (An injected test runner IS the device: background reaps
    only run against a real one.)"""
    did = vm.device_id
    if opening:
        st = vm_lease.state(did, vm.requester)
        if len(st["tabs"]) + 1 > vm_lease.max_windows():
            _reaped[did] = time.monotonic()
            try:
                return reap(vm, room=1)
            except HomeVMError as e:
                log.warning("vm reap before new tab failed on %s: %s", vm.label, e)
                return None
    if not getattr(vm, "_real", False):
        return None
    now = time.monotonic()
    with _reg:
        if did in _reaping or now - _reaped.get(did, -1e9) < REAP_EVERY_SECS:
            return None
        _reaping.add(did)
        _reaped[did] = now

    def go():
        try:
            reap(vm)
        except Exception:  # noqa: BLE001 - a background sweep never raises
            log.warning("vm background reap failed on %s", vm.label, exc_info=True)
        finally:
            with _reg:
                _reaping.discard(did)
    threading.Thread(target=go, name=f"vm-reap-{did}", daemon=True).start()
    return None


def recoverer(vm: HomeVM):
    """The watchdog's HOW: ``fn(tier)`` runs ``HomeVM.recover``
    over the terminal, then drops what pointed at the wedged state: the act
    lock an abandoned step may still hold, the health cache, the focus cache."""
    def recover(tier: str) -> str:
        try:
            return vm.recover(tier)
        finally:
            with _reg:
                _act_locks[vm.device_id] = threading.RLock()
            _healthy.pop(vm.device_id, None)
            vm_windows.forget_focus(vm.device_id)
    return recover


# -- one thread on one VM ------------------------------------------------------

ACTIONS = ("screenshot", "click", "double_click", "right_click", "type", "key",
           "scroll", "move", "drag", "goto")


class Session:
    def __init__(self, vm: HomeVM, task: int):
        self.vm, self.task = vm, int(task)
        self.device, self.who = vm.device_id, vm.requester

    # reads ---------------------------------------------------------------
    def state(self) -> dict:
        st = vm_lease.state(self.device, self.who)
        out = vm_lease.public(st, self.task)
        out.update(device_id=self.device, label=self.vm.label,
                   my_tabs=vm_lease.tabs_of(self.device, self.who, self.task),
                   watchdog=vm_watchdog.WATCHDOG.public(self.device))
        return out

    def tabs(self) -> list[dict]:
        rows = vm_windows.list_windows(self.vm)
        vm_lease.sync_tabs(self.device, self.who, {r["id"] for r in rows})
        owners = vm_lease.state(self.device, self.who)["tabs"]
        for r in rows:
            o = owners.get(r["id"])
            r["task"] = int(o["task"]) if o else None
            r["mine"] = bool(o) and int(o["task"]) == self.task
            if not r.get("profile") and o:
                r["profile"] = o.get("profile")
        return rows

    # guards --------------------------------------------------------------
    def _not_blocked(self) -> None:
        """A live thread's step. Another thread's exclusive lease refuses it
        ("in use by task N"); a background connection holding the VM is
        asked to yield at its next step boundary and this step waits for it
        (bounded), so a live turn always beats a background run."""
        try:
            b = vm_lease.claim_live(self.device, self.who, self.task)
        except vm_lease.LeaseBusy as e:
            raise VmRefused(str(e), 423, holder=e.holder, position=e.position) from None
        if b:
            raise VmRefused(vm_lease.describe_holder(b), 423, holder=b)

    def _resolve(self, tab: str | None) -> str | None:
        """The window to act in (None = the whole screen, lease holder only)."""
        if tab:
            wid = vm_windows.valid_wid(tab)
            owner = vm_lease.tab_owner(self.device, self.who, wid)
            if owner != self.task:
                raise VmRefused(
                    (f"tab {wid} belongs to task {owner}" if owner else
                     f"tab {wid} is not this task's") +
                    ". Open your own: neo vm new-tab <url>", 403)
            return wid
        mine = vm_lease.tabs_of(self.device, self.who, self.task)
        if mine:
            return mine[0]
        ex = vm_lease.holder(self.device, self.who)
        if ex and int(ex.get("task") or 0) == self.task:
            return None
        raise VmRefused("this task has no tab on the VM. Open one: neo vm new-tab "
                        "<url> (or take the whole screen: neo vm lease)", 409)

    # effects -------------------------------------------------------------
    def _guard_signin(self, profile: str | None, url: str) -> None:
        """A thread never opens a Google sign-in in a profile an app record
        owns (vm_profiles.check_signin); refused with 409 and logged."""
        try:
            vm_profiles.check_signin(profile, url, requester=self.who, task=self.task)
        except vm_profiles.ProfileRefused as e:
            raise VmRefused(str(e), 409, profile=profile) from None

    def new_tab(self, url: str, profile: str | None = None) -> dict:
        """A NEW window owned by this task, in ``profile`` (default: the
        shared ``scratch`` profile; a named profile only when asked for)."""
        try:
            prof = vm_profiles.resolve(profile)
        except ValueError as e:
            raise VmRefused(str(e), 400) from None
        self._not_blocked()
        self._guard_signin(prof, url)
        vm_lease.note_step(self.device, self.who, self.task)
        with act_lock(self.device):
            ready(self.vm)
            maybe_reap(self.vm, opening=True)
            try:
                wid = vm_windows.new_window(self.vm, url, prof)
            except HomeVMError as e:
                lost(self.vm, e)
                raise
        vm_lease.add_tab(self.device, self.who, wid, self.task, url, profile=prof)
        return {"tab": wid, "url": url, "profile": prof}

    def switch(self, tab: str) -> dict:
        self._not_blocked()
        wid = self._resolve(tab)
        vm_lease.note_step(self.device, self.who, self.task)
        with act_lock(self.device):
            vm_windows.focus(self.vm, wid, force=True)
        return {"tab": wid}

    def close(self, tab: str) -> dict:
        self._not_blocked()
        wid = self._resolve(tab)
        with act_lock(self.device):
            vm_windows.close_window(self.vm, wid)
        vm_lease.drop_tab(self.device, self.who, wid)
        return {"tab": wid, "closed": True}

    def act(self, action: str, a: dict, tab: str | None = None) -> dict:
        if action not in ACTIONS:
            raise VmRefused(f"unknown action {action!r}; one of {', '.join(ACTIONS)}", 400)
        self._not_blocked()
        wid = self._resolve(tab)
        vm_lease.note_step(self.device, self.who, self.task)
        signin = action == "goto" and vm_profiles.is_signin(str(a.get("url") or ""))
        if signin and wid:
            # a tab from before profiles lives in the original profile
            self._guard_signin(vm_lease.tab_profile(self.device, self.who, wid)
                               or vm_profiles.DEFAULT, str(a.get("url")))
        wd = vm_watchdog.WATCHDOG
        rec = recoverer(self.vm)
        try:
            # A step still stuck past its deadline refuses this one at once
            # (504) instead of queueing behind it: the hang.
            wd.gate(self.device, action, task=self.task, who=self.who, recover=rec)
        except vm_watchdog.VmStalled as e:
            raise VmRefused(str(e), 504, **e.extra) from None
        try:
            ready(self.vm)   # may boot the VM (~1 min): outside the step deadline
        except HomeVMError as e:
            lost(self.vm, e)
            raise

        def step() -> dict:
            with act_lock(self.device):
                if signin and not wid:   # whole screen: whatever window is in front
                    self._guard_signin(vm_windows.window_profile(self.vm)
                                       or vm_profiles.DEFAULT, str(a.get("url")))
                if wid:
                    vm_windows.focus(self.vm, wid)
                return self._do(action, a)
        out = self._bounded(action, step, vm_watchdog.deadline_for(action, a), rec)
        if action == "screenshot" and wid:
            out = self._sad_tab(out, wid, rec)
        out.setdefault("tab", wid)
        maybe_reap(self.vm)
        return out

    def _bounded(self, action: str, fn, deadline: float, rec) -> dict:
        """``fn`` under the watchdog's hard deadline (vm_watchdog)."""
        try:
            return vm_watchdog.WATCHDOG.run(self.device, action, fn, deadline=deadline,
                                            task=self.task, who=self.who,
                                            recover=rec, check=False)
        except vm_watchdog.VmStalled as e:
            vm_windows.forget_focus(self.device)
            raise VmRefused(str(e), 504, **e.extra) from None
        except HomeVMError as e:
            lost(self.vm, e)
            raise

    def _sad_tab(self, out: dict, wid: str, rec) -> dict:
        """A screenshot of THIS thread's tab showing Chromium's crashed-tab
        page ("Aw, Snap!") is reloaded (F5 in that window) and shot again.
        Cheap: only a small (near-empty) frame is ever checked (vm_sadtab)."""
        jpeg = out.get("jpeg")
        if not vm_sadtab.suspect(jpeg) or not vm_sadtab.crashed(
                jpeg, key=(self.device, wid), requester=self.who):
            return out

        def reload() -> dict:
            with act_lock(self.device):
                vm_windows.focus(self.vm, wid, force=True)
                return self.vm.key("F5")
        try:
            self._bounded("key", reload, vm_watchdog.deadline_for("key"), rec)
            time.sleep(SADTAB_RELOAD_WAIT)
            again = self._bounded("screenshot", lambda: {"jpeg": self.vm.screenshot()},
                                  vm_watchdog.deadline_for("screenshot"), rec)
        except (VmRefused, HomeVMError) as e:
            log.warning("vm_pool: reloading a crashed tab on %s failed: %s", self.device, e)
            return dict(out, tab_crashed=True,
                        recovered=f"the tab had crashed (Aw, Snap!); reload failed: {str(e)[:200]}")
        log.warning("vm_pool: reloaded crashed tab %s on %s (task %s)", wid, self.device, self.task)
        return dict(out, jpeg=again.get("jpeg") or jpeg, tab_crashed=True,
                    recovered="the tab had crashed (Aw, Snap!); reloaded it")

    def _do(self, action: str, a: dict) -> dict:
        vm = self.vm
        if action == "screenshot":
            return {"jpeg": vm.screenshot()}
        if action in ("click", "double_click", "right_click"):
            r = vm.click(a.get("x"), a.get("y"), count=2 if action == "double_click" else 1,
                         button=3 if action == "right_click" else 1,
                         mods=str(a.get("mods") or ""))
        elif action == "type":
            r = vm.type(str(a.get("text") or ""))
        elif action == "key":
            keys = a.get("keys") or a.get("key") or []
            r = vm.key(*([keys] if isinstance(keys, str) else keys))
        elif action == "scroll":
            r = vm.scroll(str(a.get("direction") or "down"), int(a.get("amount") or 3))
        elif action == "move":
            r = vm.move(a.get("x"), a.get("y"))
        elif action == "drag":
            r = vm.drag(a.get("x1"), a.get("y1"), a.get("x2"), a.get("y2"))
        else:  # goto: the address bar of THIS task's (now focused) window
            r = vm.open(str(a.get("url") or ""))
        return {"ok": True, "step": r.get("step"), "msg": r.get("msg")}

    # whole-screen work ---------------------------------------------------
    def lease(self, why: str, ttl: float, wait: float) -> dict:
        try:
            got = vm_lease.acquire(self.device, self.who, self.task, why=why, ttl=ttl, wait=wait)
        except vm_lease.LeaseBusy as e:
            raise VmRefused(str(e), 423, holder=e.holder, position=e.position) from None
        vm_windows.forget_focus(self.device)
        return got

    def resize_refusal(self) -> None:
        """``resize`` restarts the VM and closes EVERY window: refused while
        another task holds the lease or any other task stepped on this VM in
        the last REAP_PROTECT_SECS."""
        st = vm_lease.state(self.device, self.who)
        ex = st.get("exclusive")
        if ex and ex.get("why") != "live step" and int(ex.get("task") or 0) != self.task:
            raise VmRefused(vm_lease.describe_holder(ex), 423, holder=ex)
        now = time.time()
        others = sorted(int(t) for t, ts in (st.get("active") or {}).items()
                        if int(t) != self.task
                        and now - float(ts or 0) < vm_lease.REAP_PROTECT_SECS)
        if others:
            raise VmRefused("resizing restarts the VM and closes every window; tasks "
                            f"{', '.join(map(str, others))} used it in the last "
                            f"{vm_lease.REAP_PROTECT_SECS // 60} minutes. Try again later "
                            "(a stopped VM is resized on its next start anyway).", 409)

    def resize(self) -> dict:
        """Restart the VM at its host-derived size now (``HomeVM.resize``)."""
        self.resize_refusal()
        with act_lock(self.device):
            out = self.vm.resize()
        _healthy.pop(self.device, None)
        _guest.pop(self.device, None)
        return {"ok": True, "msg": out.get("msg")}

    def unlease(self) -> bool:
        vm_windows.forget_focus(self.device)
        return vm_lease.release(self.device, self.who, self.task)

    # vault fill ----------------------------------------------
    def _read_url(self) -> str:
        """The REAL URL of the focused window's page, read from Chromium's
        address bar ('' when it cannot be read). No DevTools is attached to
        the VM's browser (that is its point), so: put a fresh nonce on the
        VM clipboard, select the address bar and copy (ctrl+l ctrl+c), close
        its dropdown (Escape), read the clipboard back. A clipboard that
        still holds the nonce, or anything that is not one http(s) URL, is
        "unreadable" -- never a stale value someone else put there. A page
        cannot write the address bar, so its title or text cannot pass for
        the site. The VM clipboard is left holding that URL."""
        vm = self.vm
        nonce = VAULT_URL_PROBE + secrets.token_hex(8)
        vm.clip_set(nonce)
        vm.key("ctrl+l", "ctrl+c", "Escape")
        got = (vm.clip_get() or "").strip()
        if not got or got == nonce or not _HTTP_URL_RE.match(got):
            return ""
        return got

    def fill_secret(self, tab: str | None, check: Callable[[str], str | None],
                    plan: Callable[[], list[tuple[str, str, str]]],
                    at: tuple[int, int] | None = None) -> dict:
        """Type vault secrets into this thread's tab, server-side (``neo vm
        vault-fill``). The caller never holds the text and nothing returned
        or logged carries it.

        One locked step, so no other thread's action lands between the site
        check and the typing: focus THIS task's tab, read the page's URL
        (``_read_url``), ``check(url)`` (None = allowed, else the refusal
        word: the entry's sites), click the field at ``at`` (default: where
        the pointer is, i.e. the field the thread just clicked; reading the
        URL took focus to the address bar), then run ``plan()`` -- called
        only AFTER the check, so plaintext is never revealed for a refused
        fill -- as ``("type", field, text)`` / ``("key", "", keysym)``
        through the same primitive as ``act("type")``. Answers
        ``{"ok", "filled": [field...], "tab"}``."""
        self._not_blocked()
        wid = self._resolve(tab)
        vm_lease.note_step(self.device, self.who, self.task)
        wd = vm_watchdog.WATCHDOG
        rec = recoverer(self.vm)
        try:
            wd.gate(self.device, "type", task=self.task, who=self.who, recover=rec)
        except vm_watchdog.VmStalled as e:
            raise VmRefused(str(e), 504, **e.extra) from None
        try:
            ready(self.vm)
        except HomeVMError as e:
            lost(self.vm, e)
            raise

        def step() -> dict:
            with act_lock(self.device):
                if wid:
                    vm_windows.focus(self.vm, wid, force=True)
                x, y = at if at else self.vm.cursor()
                if int(y) < VAULT_MIN_Y:
                    raise VmRefused(
                        f"the field to fill must be below the browser toolbar (y >= "
                        f"{VAULT_MIN_Y}); click the field first (neo vm click X Y) or "
                        "pass --x X --y Y", 400)
                url = self._read_url()
                if not url:
                    raise VmRefused("could not read this tab's address; nothing was "
                                    "typed", 409, refused="url_unreadable")
                why = check(url)
                if why is not None:
                    raise VmRefused(why, 403, refused=why)
                self.vm.click(int(x), int(y))
                filled: list[str] = []
                items = plan()
                try:
                    for kind, field, val in items:
                        if kind == "key":
                            self._do("key", {"keys": [val]})
                        else:
                            self._do("type", {"text": val})
                            filled.append(field)
                finally:
                    items = None  # noqa: F841 -- drop the plaintext
                return {"ok": bool(filled), "filled": filled}
        # The address-bar read is a few round trips and typing is paced; the
        # whole step stays inside the CLI's 40s cap.
        deadline = VAULT_STEP_SECS
        out = self._bounded("type", step, deadline, rec)
        out["tab"] = wid
        return out
