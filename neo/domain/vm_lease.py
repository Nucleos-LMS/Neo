"""Who is using a home VM right now: per-tab ownership + an exclusive lease.

WHY. One home VM serves every thread of its owner: one long job could hold
the VM's browser while another thread needed it, and the two had no way to
coordinate except by posting messages to each other. So each thread gets
its OWN tab (a Chromium window, ``neo/domain/vm_windows.py``) and whole-screen
work (a sign-in, an archive key sequence, a pilot run) takes an EXCLUSIVE
lease that other threads queue behind, with a visible "in use by task N".

STORAGE. One small JSON file per device under ``lease_dir()``, guarded by an
``fcntl`` lock, written only when something CHANGES hands (a lease taken or
released, a tab opened or closed, a queue joined). Never per action, never in
state.db: per-action state.db writes can lock the database. A file (not process memory) because the web app, the session
worker and an app run (``VmRelay``) are separate processes on one box.

TENANT BOUNDARY. A file belongs to the device's OWNER (``requester`` in the
file). Nothing here decides who may touch a device; ``vm_pool`` does, and it
only ever hands a requester their own devices. ``_load`` still refuses a file
whose requester differs, so a re-paired device never inherits the previous
owner's tabs or lease.

CONNECTIONS TAKE TURNS TOO. The home VM's browser is a core service that
connections share, one at a time. A lease holder is
no longer only a task: it is ``{kind: task|connection, task?, slug?}``, keyed
``task:<n>`` or ``conn:<slug>``. A background app run (app_runner, holding
the ``home_vm`` permission) waits in the SAME queue through
``ConnectionTurn`` instead of being refused or colliding with a live pane.

PRIORITY. A live holder (a thread's turn, the human's pane: prio 0) queues
AHEAD of every background connection (prio 1). When a live caller finds a
connection holding the VM it asks it to yield (``yield_asked``); the
connection gives the lease up at its next STEP boundary (every relay verb
and every pilot step checks ``ConnectionTurn.step``), never mid-step. A step
that hangs past YIELD_GRACE_SECS loses the lease to the live waiter (the
step itself is not killed; its next step queues), so a human's wait is
bounded.

NO ORPHANS. A connection lease carries the pid and host of the process that
runs it and a short TTL renewed by a heartbeat thread; a dead pid on this
host drops the lease at the next read, and a hung host lapses in
CONN_TTL_SECS.

SESSION HEALTH. ``note_session`` records, per connection + Chromium
profile, the last good sign-in and a "needs sign-in" flag, so a run that
finds no session says so (a CONNECT_CARD-able state) instead of waiting
silently on a signed-out session.

Times are wall-clock seconds (``time.time``): the file outlives processes.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

LEASE_TTL_SECS = 600          # an exclusive lease lapses unless re-taken
LEASE_TTL_MAX = 3600
QUEUE_GRACE_SECS = 30         # a waiter that stopped polling drops out
WAIT_MAX_SECS = 40            # one call blocks at most this long (shell cap 45)
TAB_IDLE_HOURS = 2.0          # a task with no VM step this long loses its windows (setting VM_TAB_IDLE_HOURS)
MAX_WINDOWS = 8               # windows per VM before the oldest idle ones close (setting VM_MAX_WINDOWS)
REAP_PROTECT_SECS = 600       # a task active this recently never loses a window
ACTIVE_EVERY = 60.0           # a task's "last VM step" stamp is written at most this often
ACTIVE_KEEP_SECS = 7 * 86400  # stamps older than this are dropped
PRIO_LIVE = 0                 # a thread's turn or the human's pane
PRIO_BACKGROUND = 1           # a connection's background run
CONN_TTL_SECS = 120           # a connection lease lapses this long after its last heartbeat
LIVE_TTL_SECS = 120           # the short lease a live step takes over a connection
YIELD_GRACE_SECS = 30         # a connection that has not yielded by then loses the lease
CONN_WAIT_SECS = 300          # how long a background run waits for its turn by default
_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,120}$")


class LeaseBusy(RuntimeError):
    """Someone else holds the VM. ``holder`` is their lease (task, why, until)."""

    def __init__(self, holder: dict, position: int | None = None):
        self.holder, self.position = holder, position
        super().__init__(describe_holder(holder, position))


def holder_name(h: dict | None) -> str:
    """"task 12" / "connection google_photos (for task 12)" / "the pane"."""
    if not h:
        return "nobody"
    kind = h.get("kind") or "task"
    if kind == "connection":
        t = f" (for task {h['task']})" if h.get("task") else ""
        return f"connection {h.get('slug')}{t}"
    if kind == "pane":
        return "the pane"
    return f"task {h.get('task')}"


def describe_holder(holder: dict | None, position: int | None = None) -> str:
    if not holder:
        return "free"
    left = max(0, int(float(holder.get("expires") or 0) - time.time()))
    why = f" ({holder['why']})" if holder.get("why") else ""
    q = f"; you are #{position} in the queue" if position else ""
    return (f"in use by {holder_name(holder)}{why}, lease ends in "
            f"{left // 60}m{left % 60:02d}s unless released{q}")


# -- who is asking ------------------------------------------------------------

def ident(task: int | None = None, slug: str | None = None, *,
          kind: str | None = None) -> dict:
    """A lease identity. ``slug`` set → a connection (background, prio 1),
    optionally on behalf of ``task``; else a task (live, prio 0); neither →
    the pane."""
    if slug:
        if not _ID_RE.match(slug):
            raise ValueError(f"bad connection slug {slug!r}")
        return {"key": f"conn:{slug}", "kind": "connection", "slug": slug,
                "task": int(task) if task else None, "prio": PRIO_BACKGROUND}
    if task is None or kind == "pane":
        return {"key": "pane", "kind": "pane", "task": None, "prio": PRIO_LIVE}
    return {"key": f"task:{int(task)}", "kind": "task", "task": int(task),
            "prio": PRIO_LIVE}


def _as_ident(who: Any) -> dict:
    return who if isinstance(who, dict) else ident(int(who))


def key_of(e: dict | None) -> str:
    """The holder key of a lease or queue entry (files from an older version
    carry only ``task``)."""
    if not e:
        return ""
    return e.get("key") or f"task:{int(e.get('task') or 0)}"


def _prio(e: dict) -> int:
    return int(e.get("prio") if e.get("prio") is not None else PRIO_LIVE)


def lease_dir() -> Path:
    from neo.core.config import setting
    raw = setting("VM_LEASE_DIR", "") or ""
    if raw:
        return Path(raw)
    from neo.core import paths
    return paths.web_data_dir() / "vm-leases"


def _path(device_id: str) -> Path:
    if not _ID_RE.match(device_id or ""):
        raise ValueError(f"bad device id {device_id!r}")
    return lease_dir() / f"{device_id}.json"


def _empty(device_id: str, requester: str) -> dict:
    return {"device_id": device_id, "requester": requester, "exclusive": None,
            "queue": [], "tabs": {}, "last_ok": 0.0, "sessions": {}, "active": {}}


def _prune(st: dict, now: float) -> bool:
    """Drop lapsed leases and stale waiters in place. True when it changed."""
    changed = False
    ex = st.get("exclusive")
    if ex and (float(ex.get("expires") or 0) <= now or _dead(ex)):
        st["exclusive"], changed = None, True
    q = [w for w in st.get("queue") or []
         if float(w.get("expires") or 0) > now and not _dead(w)]
    if len(q) != len(st.get("queue") or []):
        st["queue"], changed = q, True
    return changed


def _dead(e: dict) -> bool:
    """True when the entry names a process on THIS host that no longer
    exists (a crashed app run). Another host's pid is never judged."""
    pid = e.get("pid")
    if not pid or e.get("host") != socket.gethostname():
        return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return True
    except (PermissionError, OSError, ValueError):
        return False
    return False


def _read(device_id: str, requester: str) -> dict:
    p = _path(device_id)
    try:
        st = json.loads(p.read_text())
    except (OSError, ValueError):
        return _empty(device_id, requester)
    if not isinstance(st, dict) or (st.get("requester") or "") != requester:
        # A different owner's file (a re-paired device): start clean.
        return _empty(device_id, requester)
    st.setdefault("queue", [])
    st.setdefault("tabs", {})
    st.setdefault("exclusive", None)
    st.setdefault("sessions", {})
    st.setdefault("active", {})
    return st


@contextmanager
def _locked(device_id: str, requester: str) -> Iterator[dict]:
    """The device's state under its file lock; written back on exit if it
    changed (compared by value, so a no-op never touches the disk)."""
    d = lease_dir()
    d.mkdir(parents=True, exist_ok=True)
    lock = d / f".{device_id}.lock"
    _path(device_id)  # validates the id before we create anything
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        st = _read(device_id, requester)
        before = json.dumps(st, sort_keys=True)
        _prune(st, time.time())
        yield st
        after = json.dumps(st, sort_keys=True)
        if after != before:
            tmp = _path(device_id).with_suffix(".tmp")
            tmp.write_text(after)
            os.chmod(tmp, 0o600)
            os.replace(tmp, _path(device_id))
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def state(device_id: str, requester: str) -> dict:
    """A read: lapsed entries are hidden, nothing is written."""
    st = _read(device_id, requester)
    _prune(st, time.time())
    return st


# -- the exclusive lease ------------------------------------------------------

def _enqueue(q: list, entry: dict) -> None:
    """Live waiters line up ahead of background ones; FIFO within a class."""
    p = _prio(entry)
    at = next((i for i, w in enumerate(q) if _prio(w) > p), len(q))
    q.insert(at, entry)


def _take(st: dict, who: dict, why: str, ttl: float, now: float) -> dict | None:
    """Grant the lease to ``who`` if it is free (or already theirs) and
    ``who`` is first in line, or if a background holder outlived its yield
    grace with a live ``who`` first in line. Returns the holder when granted."""
    key = who["key"]
    ex = st.get("exclusive")
    q = st.get("queue") or []
    # First in line among waiters of our class or better: a live caller is
    # never held up by background connections that are merely queued.
    ahead = [w for w in q if _prio(w) <= _prio(who)]
    first = key_of(ahead[0]) if ahead else key
    if ex and key_of(ex) != key:
        overdue = (_prio(who) < _prio(ex) and ex.get("yield_asked")
                   and now - float(ex["yield_asked"]) >= YIELD_GRACE_SECS)
        soft = ex.get("why") == "live step" and _prio(who) <= _prio(ex)
        if not (first == key and (overdue or soft)):
            return None
        ex = None   # preempted (grace bound / a soft live-step lease)
    if not ex and first != key:
        return None
    since = float(ex["since"]) if ex else now
    row = {"key": key, "kind": who.get("kind") or "task", "task": who.get("task"),
           "why": why[:120], "since": since, "expires": now + ttl, "prio": _prio(who)}
    if who.get("slug"):
        row["slug"] = who["slug"]
    if who.get("pid"):
        row["pid"], row["host"] = who["pid"], who.get("host") or socket.gethostname()
    st["exclusive"] = row
    st["queue"] = [w for w in q if key_of(w) != key]
    return row


def acquire(device_id: str, requester: str, task: Any, *, why: str = "",
            ttl: float = LEASE_TTL_SECS, wait: float = 0.0,
            sleep=time.sleep) -> dict:
    """Take (or renew) the exclusive lease for ``task`` (a task number, or
    an ``ident(...)`` dict for a connection or the pane).

    Free, or already ours → granted at once. Held by another → join the
    queue (live callers ahead of background connections) and wait up to
    ``wait`` seconds (capped at WAIT_MAX_SECS), re-reading the file twice a
    second; still busy → ``LeaseBusy`` naming the holder and our place in
    line. A live caller blocked by a background holder marks it
    ``yield_asked``. The queue entry outlives the call by QUEUE_GRACE_SECS,
    so a caller that retries keeps its place."""
    who = _as_ident(task)
    key = who["key"]
    ttl = max(10.0, min(float(ttl or LEASE_TTL_SECS), LEASE_TTL_MAX))
    wait = max(0.0, min(float(wait or 0), WAIT_MAX_SECS))
    deadline = time.time() + wait
    while True:
        now = time.time()
        with _locked(device_id, requester) as st:
            got = _take(st, who, why, ttl, now)
            if got:
                return dict(got)
            q = st["queue"]
            mine = next((w for w in q if key_of(w) == key), None)
            if mine is None:
                mine = {k: v for k, v in who.items() if v is not None}
                mine.update(why=why[:120], since=now)
                if who.get("pid"):
                    mine["host"] = who.get("host") or socket.gethostname()
                _enqueue(q, mine)
            mine["expires"] = max(deadline, now) + QUEUE_GRACE_SECS
            ex = st.get("exclusive")
            if ex and _prio(who) < _prio(ex) and not ex.get("yield_asked"):
                ex["yield_asked"] = now      # a live caller wants the VM back
            holder = dict(ex or {})
            pos = 1 + [key_of(w) for w in q].index(key)
            if not holder and q:
                # Free but someone is ahead of us in line.
                holder = dict(q[0], why="next in line")
        if time.time() >= deadline:
            raise LeaseBusy(holder, pos)
        sleep(0.5)


def release(device_id: str, requester: str, task: Any) -> bool:
    """Give up the lease and leave the queue. True if a lease was released."""
    key = _as_ident(task)["key"]
    with _locked(device_id, requester) as st:
        ex = st.get("exclusive")
        st["queue"] = [w for w in st["queue"] if key_of(w) != key]
        if ex and key_of(ex) == key:
            st["exclusive"] = None
            return True
    return False


def holder(device_id: str, requester: str) -> dict | None:
    return state(device_id, requester).get("exclusive")


def blocker(device_id: str, requester: str, task: Any) -> dict | None:
    """The lease that stops ``task`` (a number, an ident, or None for "anyone
    but the holder") from acting now, or None. Read-only."""
    ex = holder(device_id, requester)
    if not ex:
        return None
    if task is None:
        return ex
    return ex if key_of(ex) != _as_ident(task)["key"] else None


def should_yield(device_id: str, requester: str, who: dict) -> dict | None:
    """For a background holder at a step boundary: the live waiter it should
    give the VM to, or None. Read-only."""
    st = state(device_id, requester)
    ex = st.get("exclusive")
    if not ex or key_of(ex) != who["key"]:
        return None
    return next((w for w in st.get("queue") or [] if _prio(w) < _prio(ex)), None)


def claim_live(device_id: str, requester: str, task: int | None, *,
               wait: float = WAIT_MAX_SECS, sleep=time.sleep) -> dict | None:
    """A live step (a turn's ``neo vm`` action, the human's pane) about to
    act. Blocked by another live holder → that holder (refuse, as before).
    Blocked by a background connection → ask it to yield and wait (bounded)
    for a short live lease; ``LeaseBusy`` if it did not come. Returns the
    remaining blocker or None when free to act."""
    who = ident(task) if task is not None else ident(kind="pane")
    st = state(device_id, requester)
    ex = st.get("exclusive")
    if ex and key_of(ex) == who["key"]:
        if (ex.get("why") == "live step"
                and float(ex.get("expires") or 0) - time.time() < LIVE_TTL_SECS / 2):
            acquire(device_id, requester, who, why="live step", ttl=LIVE_TTL_SECS)
        return None
    if not ex:
        # Free, but a background connection is waiting: take a short live
        # lease so it cannot grab the screen between this person's steps.
        if any(_prio(w) > PRIO_LIVE for w in st.get("queue") or []):
            try:
                acquire(device_id, requester, who, why="live step", ttl=LIVE_TTL_SECS)
            except LeaseBusy:
                pass   # another live caller is first in line: act in our own tab
        return None
    if _prio(ex) <= PRIO_LIVE:
        # Another live holder. A "live step" lease only fends off background
        # runs; live callers share the VM through their own tabs.
        return None if ex.get("why") == "live step" else ex
    acquire(device_id, requester, who, why="live step", ttl=LIVE_TTL_SECS,
            wait=wait, sleep=sleep)
    return None


class ConnectionTurn:
    """A connection's background turn on one VM.

    ``begin(wait)`` queues behind live holders and waits (in WAIT_MAX_SECS
    slices) up to ``wait`` seconds; ``step()`` runs at every step boundary:
    it yields to a waiting live holder and re-queues, waiting up to
    ``regain`` seconds for the VM back; ``end()`` releases. A heartbeat
    thread renews the short lease while the run lives, and the lease names
    this pid, so a crash frees the VM at the next read.

    A run launched BY the task that already holds the lease runs inside
    that lease (``nested``): no queue, no yield."""

    def __init__(self, device_id: str, requester: str, slug: str, *,
                 task: int | None = None, why: str = "", ttl: float = CONN_TTL_SECS,
                 max_hold: float = LEASE_TTL_MAX, sleep=time.sleep):
        self.device, self.requester = device_id, requester
        self.who = dict(ident(task, slug), pid=os.getpid(), host=socket.gethostname())
        self.task, self.why = task, (why or f"background run of {slug}")[:120]
        self.ttl, self.max_hold, self._sleep = float(ttl), float(max_hold), sleep
        self.nested = False
        self.held = False
        self._stop = threading.Event()
        self._hb: threading.Thread | None = None
        self._t0 = time.time()

    # -- waiting -----------------------------------------------------------
    def _wait(self, secs: float) -> dict:
        deadline = time.time() + max(0.0, secs)
        while True:
            left = deadline - time.time()
            try:
                got = acquire(self.device, self.requester, self.who, why=self.why,
                              ttl=self.ttl, wait=max(0.0, min(left, WAIT_MAX_SECS)),
                              sleep=self._sleep)
                self.held = True
                return got
            except LeaseBusy:
                if time.time() >= deadline:
                    raise

    def begin(self, wait: float = CONN_WAIT_SECS) -> dict | None:
        ex = holder(self.device, self.requester)
        if self.task and ex and key_of(ex) == f"task:{int(self.task)}":
            self.nested = True
            return ex
        got = self._wait(wait)
        self._hb = threading.Thread(target=self._beat, daemon=True,
                                    name=f"vm-turn-{self.who['slug']}")
        self._hb.start()
        return got

    def _beat(self) -> None:
        every = max(1.0, self.ttl / 3)
        while not self._stop.wait(every):
            if time.time() - self._t0 > self.max_hold:
                return   # a hung run stops renewing; the lease lapses
            if not self.held:
                continue
            try:
                with _locked(self.device, self.requester) as st:
                    ex = st.get("exclusive")
                    if ex and key_of(ex) == self.who["key"]:
                        ex["expires"] = time.time() + self.ttl
                    else:
                        self.held = False
            except Exception:  # noqa: BLE001 - a heartbeat never raises
                pass

    # -- the step boundary ---------------------------------------------------
    def yield_reason(self) -> str | None:
        """Non-blocking: why this run should stop now (a live holder is
        waiting, or it lost the lease), else None. For the pilot loop."""
        if self.nested:
            return None
        w = should_yield(self.device, self.requester, self.who)
        if w:
            return f"yielding the home VM to {holder_name(w)}"
        if blocker(self.device, self.requester, self.who):
            return "the home VM was taken over by a live session"
        return None

    def step(self, regain: float = 150.0) -> None:
        """Before a step: yield to a waiting live holder, then wait (bounded)
        to get the VM back. ``LeaseBusy`` when it did not come back."""
        if self.nested:
            return
        if should_yield(self.device, self.requester, self.who):
            release(self.device, self.requester, self.who)
            self.held = False
        if not self.held or blocker(self.device, self.requester, self.who):
            self.held = False
            self._wait(regain)

    def end(self) -> None:
        self._stop.set()
        if not self.nested:
            release(self.device, self.requester, self.who)
        self.held = False


# -- session health -------------------------------------------------------------

def note_session(device_id: str, requester: str, slug: str, profile: str | None,
                 ok: bool, detail: str = "") -> dict:
    """Record a connection's sign-in state in a VM profile: ``ok`` stamps
    ``last_good`` (at most once per LAST_OK_EVERY) and clears the flag;
    not ok raises ``needs_signin`` with what the run saw. Written only on
    change."""
    k = f"{slug}|{profile or ''}"
    now = time.time()
    with _locked(device_id, requester) as st:
        row = st["sessions"].setdefault(k, {"slug": slug, "profile": profile,
                                            "last_good": None, "needs_signin": False})
        if ok:
            if row.get("needs_signin") or now - float(row.get("last_good") or 0) >= LAST_OK_EVERY:
                row.update(last_good=now, needs_signin=False, detail="", since=now)
        elif not row.get("needs_signin"):
            row.update(needs_signin=True, detail=str(detail)[:200], since=now)
        return dict(row)


def sessions(device_id: str, requester: str) -> list[dict]:
    return list(state(device_id, requester).get("sessions", {}).values())


def connect_card(row: dict) -> dict:
    """The CONNECT_CARD payload (neo/core/cards/connect.md) for a connection
    whose VM session needs a sign-in."""
    return {"slug": row.get("slug"),
            "mode": "reconnect" if row.get("last_good") else "connect",
            "reason": (f"sign in on the home VM"
                       + (f" (profile {row['profile']})" if row.get("profile") else "")
                       + (f": {row['detail']}" if row.get("detail") else ""))[:200]}


# -- tabs (Chromium windows) --------------------------------------------------

def add_tab(device_id: str, requester: str, wid: str, task: int, url: str = "",
            profile: str | None = None) -> dict:
    with _locked(device_id, requester) as st:
        row = {"task": int(task), "url": str(url)[:500], "opened": time.time()}
        if profile:
            row["profile"] = str(profile)   # the Chromium profile (vm_profiles)
        st["tabs"][str(wid)] = row
        return dict(row)


def drop_tab(device_id: str, requester: str, wid: str) -> bool:
    with _locked(device_id, requester) as st:
        return st["tabs"].pop(str(wid), None) is not None


def sync_tabs(device_id: str, requester: str, live: set[str]) -> None:
    """Forget owners of windows that no longer exist on the VM (closed by a
    human, or the browser restarted). Writes only when something went."""
    with _locked(device_id, requester) as st:
        for wid in [w for w in st["tabs"] if w not in live]:
            st["tabs"].pop(wid, None)


def tab_owner(device_id: str, requester: str, wid: str) -> int | None:
    row = state(device_id, requester)["tabs"].get(str(wid))
    return int(row["task"]) if row else None


def tab_profile(device_id: str, requester: str, wid: str) -> str | None:
    """The profile a tab was opened in; None for a tab from before profiles
    (those all live in the original ``default`` profile)."""
    row = state(device_id, requester)["tabs"].get(str(wid))
    return (row.get("profile") or None) if row else None


def tabs_of(device_id: str, requester: str, task: int) -> list[str]:
    tabs = state(device_id, requester)["tabs"]
    return sorted((w for w, r in tabs.items() if int(r.get("task") or 0) == int(task)),
                  key=lambda w: -float(tabs[w].get("opened") or 0))


# -- stale windows ---------------------------------------------------
#
# Many windows from a few tasks could sit open on a 3 GiB VM
# and nothing ever closed them; input hung and a tab
# crashed. A task's windows now close once the task has had no VM step for
# VM_TAB_IDLE_HOURS, and a VM keeps at most VM_MAX_WINDOWS (the oldest idle
# go first). A task that holds or waits for the lease, or stepped in the last
# REAP_PROTECT_SECS, never loses a window. Windows nobody owns here (the
# VM's own first window, an app run's profile window, a human's) are counted
# but never closed.

def _num_setting(name: str, default: float, lo: float) -> float:
    from neo.core.config import setting
    try:
        v = float(setting(name, "") or default)
    except (TypeError, ValueError):
        v = default
    return max(lo, v)


def idle_secs() -> float:
    return _num_setting("VM_TAB_IDLE_HOURS", TAB_IDLE_HOURS, 0.25) * 3600


def max_windows() -> int:
    return int(_num_setting("VM_MAX_WINDOWS", MAX_WINDOWS, 1))


def note_step(device_id: str, requester: str, task: int) -> None:
    """Task ``task`` took a VM step. Written at most once per ACTIVE_EVERY
    per task (never per action), so the reaper knows who is still working."""
    k, now = str(int(task)), time.time()
    if now - float(state(device_id, requester)["active"].get(k) or 0) < ACTIVE_EVERY:
        return
    with _locked(device_id, requester) as st:
        st["active"][k] = now
        for old in [t for t, ts in st["active"].items()
                    if now - float(ts or 0) > ACTIVE_KEEP_SECS]:
            st["active"].pop(old, None)


def last_step(st: dict, task: Any) -> float:
    return float((st.get("active") or {}).get(str(int(task or 0))) or 0)


def busy_tasks(st: dict) -> set[int]:
    """Tasks that hold the lease (themselves or through a connection run on
    their behalf) or are queued for it."""
    out = set()
    for e in [st.get("exclusive")] + list(st.get("queue") or []):
        if e and e.get("task"):
            out.add(int(e["task"]))
    return out


def reap_plan(st: dict, live: set[str] | list[str], *, now: float | None = None,
              idle: float | None = None, cap: int | None = None,
              protect: float = REAP_PROTECT_SECS) -> list[dict]:
    """Which windows to close, in order: ``[{tab, task, idle_secs, why}]``.

    ``live`` is every window on the VM now. A window this file does not own
    is never chosen (but counts toward ``cap``). An owned window is SAFE when
    its task is in ``busy_tasks`` or stepped (or opened the window) within
    ``protect`` seconds. Of the rest: every one idle ``idle`` seconds or more
    goes ("idle"), then the oldest idle ones until at most ``cap`` windows
    remain ("over cap"). Pure: nothing is read or written."""
    now = time.time() if now is None else now
    idle = idle_secs() if idle is None else idle
    cap = max_windows() if cap is None else cap
    live = {str(w) for w in live}
    held = busy_tasks(st)
    cands = []
    for wid, row in (st.get("tabs") or {}).items():
        if wid not in live:
            continue
        task = int(row.get("task") or 0)
        seen = max(last_step(st, task), float(row.get("opened") or 0))
        if task in held or now - seen < protect:
            continue
        cands.append({"tab": wid, "task": task, "idle_secs": int(now - seen), "_seen": seen})
    cands.sort(key=lambda c: (c["_seen"], c["tab"]))
    plan = [dict(c, why="idle") for c in cands if c["idle_secs"] >= idle]
    left = len(live) - len(plan)
    for c in cands:
        if left <= cap:
            break
        if c["idle_secs"] >= idle:
            continue
        plan.append(dict(c, why="over cap"))
        left -= 1
    for c in plan:
        c.pop("_seen", None)
    return plan


# -- device preference ---------------------------------------------------------

LAST_OK_EVERY = 300.0


def note_ok(device_id: str, requester: str) -> None:
    """The VM answered. Written at most once per LAST_OK_EVERY, so the
    'last working device first' pick never costs a write per action."""
    if time.time() - float(state(device_id, requester).get("last_ok") or 0) < LAST_OK_EVERY:
        return
    with _locked(device_id, requester) as st:
        st["last_ok"] = time.time()


def last_ok(device_id: str, requester: str) -> float:
    return float(state(device_id, requester).get("last_ok") or 0)


def _entry_public(e: dict, now: float) -> dict:
    return {"kind": e.get("kind") or "task", "task": e.get("task"), "slug": e.get("slug"),
            "who": holder_name(e), "why": e.get("why"),
            "since": int(float(e.get("since") or 0)) or None,
            "waiting_secs": max(0, int(now - float(e.get("since") or now)))}


def public(st: dict, task: Any = None) -> dict[str, Any]:
    """What a caller may see: the lease (task or connection), the queue in
    order with each waiter's position, why and since, and the per-connection
    sign-in health. Every task of this requester sees it (the "in use by
    task N" / "in use by connection X")."""
    now = time.time()
    ex = st.get("exclusive")
    mine = _as_ident(task)["key"] if task is not None else None
    lease = None
    if ex:
        lease = _entry_public(ex, now)
        lease.update(expires_in=max(0, int(float(ex.get("expires") or 0) - now)),
                     yours=mine is not None and key_of(ex) == mine,
                     yield_asked=bool(ex.get("yield_asked")))
    queue = []
    for i, w in enumerate(st.get("queue") or [], 1):
        row = _entry_public(w, now)
        row["position"] = i
        queue.append(row)
    return {"lease": lease, "queue": queue, "status": describe_holder(ex),
            "sessions": [dict(r, connect_card=connect_card(r) if r.get("needs_signin") else None)
                         for r in (st.get("sessions") or {}).values()]}
