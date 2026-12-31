"""The ONE browser path (attempt 9): leases, tabs and the rules.

Every browser Neo drives — a device's Chrome over the desktop bridge, the
requester's home VM, or a server Chromium — is driven under a LEASE taken
here, and every page a lease opens is a TAB registered here against the
thread. Eight earlier attempts wrote the rules as prose in prompts and skill
files; a turn under pressure read past them every time (a review
found nine failure patterns). This module is where those rules became
code, so that each one is a refusal with a reason rather than a request:

* no device/VM lease without a task (an unleased ``app_run`` drove the owner's
  Chrome with nothing on the server knowing which tabs were its own);
* a tab's life: 15 min idle by default, 1 day for a tab kept for human
  review, LRU-closed under memory pressure, NEVER closed while a human has
  touched it recently, and everything else closed when its lease ends;
* a signed-in tab (one a human signed in on) is never reloaded, navigated
  off its site or closed from a turn without a human tap (``approve``);
* after a failed browser SCRIPT on a site, another script on that site is
  refused for 60 minutes (this stops retry storms); a human tap
  clears it;
* after 3 consecutive failed STEPS on a tab, steps stop and the thread gets
  a needs-you card instead of a fourth guess;
* a device restart/reset from a turn is refused while a human-session tab,
  recent human activity or an open pane exists on that device;
* the CDP command policy (``check_command``) the broker relay applies to
  every frame a leased script sends: no minimizing windows, no acting on a
  tab the thread does not own (never hijacking the active tab), the
  signed-in rules above, and a per-device cap on new tabs.

State is ONE JSON file under an ``fcntl`` lock (the ``vm_lease`` pattern),
because the processes that take leases (the web app's app routes, a turn's
``tools/app_run.py``) are not the process that shows the pane (the web app), and
an in-memory registry was exactly why a CLI run was invisible.
"""
from __future__ import annotations

import fcntl
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

IDLE_SECS = 15 * 60               # a tab nobody used for 15 min closes
REVIEW_SECS = 24 * 3600           # a tab kept for a human's review: 1 day
HUMAN_GRACE_SECS = 30 * 60        # a tab a human touched is never swept within this
SCRIPT_BLOCK_SECS = 60 * 60       # a failed script on a site blocks scripts there 60 min
STEP_FAIL_LIMIT = 3               # 3 failed steps in a row -> needs-you card
MAX_TABS_PER_DEVICE = 8           # Target.createTarget cap per device
APPROVAL_SECS = 10 * 60           # a human tap allows one protected act this long
LEASE_MAX_SECS = 2 * 3600         # a lease nobody released lapses
_CAP_TABS = 400
_CAP_EVENTS = 200

SURFACES = ("device", "vm", "server")
KINDS = ("script", "steps", "pilot", "domain")


class Refused(Exception):
    """A broker rule said no. ``code`` is machine-readable, ``str()`` human."""

    def __init__(self, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.code = code
        self.extra = extra


# ── the store ──────────────────────────────────────────────────────────────

def store_dir() -> Path:
    try:
        from neo.core.config import setting
        raw = setting("BROWSER_BROKER_DIR", "") or ""
    except Exception:  # noqa: BLE001 — a bare test env
        raw = os.environ.get("NEO_BROWSER_BROKER_DIR", "")
    if raw:
        return Path(raw)
    from neo.core import paths
    return paths.web_data_dir() / "browser-broker"


def _path() -> Path:
    return store_dir() / "state.json"


def _empty() -> dict:
    return {"leases": {}, "tabs": {}, "script_blocks": {}, "steps": {},
            "approvals": {}, "events": [], "neo_open": {}, "drove": {}}


def _read() -> dict:
    try:
        st = json.loads(_path().read_text())
    except (OSError, ValueError):
        return _empty()
    if not isinstance(st, dict):
        return _empty()
    for k, v in _empty().items():
        st.setdefault(k, v)
    return st


@contextmanager
def _locked() -> Iterator[dict]:
    d = store_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        st = _read()
        before = json.dumps(st, sort_keys=True)
        _prune(st, time.time())
        yield st
        after = json.dumps(st, sort_keys=True)
        if after != before:
            tmp = _path().with_suffix(".tmp")
            tmp.write_text(after)
            os.chmod(tmp, 0o600)
            os.replace(tmp, _path())
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def snapshot() -> dict:
    """A read-only copy of the whole state (tests, the evidence file)."""
    with _locked() as st:
        return json.loads(json.dumps(st))


def _live_store() -> str:
    """Why the store may be a real one, or "". Only a folder that was named on
    purpose, in the temp folder, and is not this install's own by any other
    name (a link, a mount) is a test's."""
    from neo.core import paths
    from neo.core.config import setting
    if not setting("BROWSER_BROKER_DIR", ""):
        return "NEO_BROWSER_BROKER_DIR is not set, so this is Neo's own record"
    here, own = store_dir().resolve(), (paths.web_data_dir() / "browser-broker").resolve()
    if here == own or (here.exists() and own.exists() and here.samefile(own)):
        return f"{here} is Neo's own record"
    tmp = Path(tempfile.gettempdir()).resolve()
    if here == tmp or not here.is_relative_to(tmp):
        return f"{here} is not in the temp folder {tmp}"
    return ""


def reset() -> None:
    """Forget everything (tests only). Refused on a real store, before
    anything there is touched: a test script run without the temp setting
    wiped the live record once (2026-12-29)."""
    why = _live_store()
    if why:
        raise Refused("live_store", f"reset() is for tests: {why}. Point "
                      "NEO_BROWSER_BROKER_DIR at a new temp folder first.")
    with _locked() as st:
        st.clear()
        st.update(_empty())


def _dead(e: dict) -> bool:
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


def _prune(st: dict, now: float) -> None:
    for lid, l in list(st["leases"].items()):
        if l.get("ended") and now - float(l["ended"]) > REVIEW_SECS:
            st["leases"].pop(lid, None)
        elif not l.get("ended") and (now - float(l.get("started") or 0) > LEASE_MAX_SECS
                                     or _dead(l)):
            l["ended"], l["status"] = now, "lapsed"
    for tid, t in list(st["tabs"].items()):
        if t.get("closed") and now - float(t["closed"]) > 3600:
            st["tabs"].pop(tid, None)
    if len(st["tabs"]) > _CAP_TABS:
        for tid in sorted(st["tabs"], key=lambda k: st["tabs"][k].get("last_active") or 0
                          )[: len(st["tabs"]) - _CAP_TABS]:
            st["tabs"].pop(tid, None)
    for tid, r in list(st["neo_open"].items()):
        if _neo_lapsed(r, now):
            st["neo_open"].pop(tid, None)
    for k, b in list(st["script_blocks"].items()):
        if float(b.get("until") or 0) <= now:
            st["script_blocks"].pop(k, None)
    for k, until in list(st["approvals"].items()):
        if float(until or 0) <= now:
            st["approvals"].pop(k, None)
    if len(st["events"]) > _CAP_EVENTS:
        del st["events"][: len(st["events"]) - _CAP_EVENTS]


def _event(st: dict, what: str, **kw: Any) -> None:
    st["events"].append({"at": time.time(), "event": what, **kw})


def site_of(url_or_site: str | None) -> str:
    """The site a rule keys on: the host minus ``www.`` (or the bare slug)."""
    s = (url_or_site or "").strip().lower()
    if "://" in s:
        s = (urlsplit(s).hostname or "")
    if s.startswith("www."):
        s = s[4:]
    return s


def _who(requester: str | None) -> str:
    return (requester or "").strip().lower()


# ── leases ─────────────────────────────────────────────────────────────────

def acquire(*, task: int | None, requester: str | None, surface: str,
            kind: str = "script", device_id: str | None = None,
            slug: str | None = None, site: str | None = None,
            pid: int | None = None) -> dict:
    """Take a lease to drive one browser surface for one thread.

    Refuses (``Refused``): a device or VM lease without a task — every page
    it opens must belong to a thread so the pane can show it and the sweep
    can close it; and a SCRIPT on a site where a script failed within the
    last hour."""
    who = _who(requester)
    if surface not in SURFACES:
        raise Refused("bad_surface", f"unknown browser surface {surface!r}")
    if kind not in KINDS:
        raise Refused("bad_kind", f"unknown lease kind {kind!r}")
    if surface in ("device", "vm") and not task:
        raise Refused("no_task", "a device or VM browser is only driven for a task: "
                      "pass --task <N> so its tabs belong to that thread")
    if not who:
        raise Refused("no_requester", "a browser lease needs a requester")
    s = site_of(site or slug)
    with _locked() as st:
        if kind == "script" and s:
            b = st["script_blocks"].get(f"{who}|{s}")
            if b:
                mins = max(1, int((float(b["until"]) - time.time()) / 60))
                _event(st, "refused", code="script_blocked", site=s, task=task)
                raise Refused("script_blocked",
                              f"a browser script on {s} failed at "
                              f"{time.strftime('%H:%M UTC', time.gmtime(b['failed_at']))} "
                              f"(task {b.get('task')}); another script there is refused for "
                              f"{mins} more min. Take one visible step in the pane or ask "
                              f"the human to tap 'Allow another try'.",
                              site=s, until=b["until"])
        lid = "lease-" + secrets.token_hex(6)
        st["leases"][lid] = {
            "id": lid, "task": int(task) if task else None, "requester": who,
            "surface": surface, "kind": kind, "device_id": device_id or None,
            "slug": slug or None, "site": s or None, "started": time.time(),
            "ended": None, "status": "running", "pid": pid or os.getpid(),
            "host": socket.gethostname()}
        _event(st, "acquire", lease=lid, task=task, surface=surface, kind=kind, site=s)
        return dict(st["leases"][lid])


def lease(lease_id: str) -> Optional[dict]:
    with _locked() as st:
        l = st["leases"].get(lease_id)
        return dict(l) if l else None


def _theirs(r: dict, who: str, device_owner: Callable[[str], str | None]) -> bool:
    if r.get("surface") != "device":
        return False
    if _who(r.get("requester")) == who or not r.get("device_id"):
        return True
    owner = _who(device_owner(str(r["device_id"])))
    return not owner or owner == who


def script_holds_chrome(who: str, device_owner: Callable[[str], str | None]) -> str:
    """Can an app's script have a hand in ``who``'s own Chrome right now?
    'script': one is driving it, in a device lease they asked for or on a
    device they own (``device_owner(device_id)`` -> email). 'neo_tab': none is,
    but a tab one opened or drove still shows Neo there. '' is no. Anything that cannot
    be read or told counts as 'script'; nobody's state file yet counts as no."""
    who, now = _who(who), time.time()
    try:
        d = store_dir()
        if not (d / "state.json").exists():
            return ""
        st = json.loads((d / "state.json").read_text())
        for l in (st.get("leases") or {}).values():
            if l.get("kind") == "script" and not l.get("ended") \
                    and now - float(l.get("started") or 0) <= LEASE_MAX_SECS \
                    and not _dead(l) and _theirs(l, who, device_owner):
                return "script"
        for r in (st.get("neo_open") or {}).values():
            if not _neo_lapsed(r, now) and _theirs(r, who, device_owner):
                return "neo_tab"
        return ""
    except Exception:  # noqa: BLE001 — cannot tell: treat it as driving
        log.warning("browser_broker: lease state unreadable", exc_info=True)
        return "script"


def release(lease_id: str, status: str = "ok") -> list[dict]:
    """End a lease. Returns the tabs the caller must CLOSE now: every open tab
    of the lease except one a human touched recently, one kept for review
    (those stay, under the sweep's rules) and one that shows Neo: a script
    cannot take a tab there, so a person did, and it is theirs to close."""
    now = time.time()
    out: list[dict] = []
    with _locked() as st:
        l = st["leases"].get(lease_id)
        if not l:
            return []
        if not l.get("ended"):
            l["ended"], l["status"] = now, status or "ok"
        for t in st["tabs"].values():
            if t.get("lease") != lease_id or t.get("closed"):
                continue
            if _human_recent(t, now) or t.get("review") or t["id"] in st["neo_open"]:
                t["lease"] = None  # orphaned to the thread; the sweep owns it now
                continue
            t["closing"] = "lease_end"
            out.append(dict(t))
        _event(st, "release", lease=lease_id, status=status, closing=len(out))
    return out


def record_script_result(lease_id: str, ok: bool, status: str = "") -> None:
    """A finished script: a failure blocks further scripts on its site 60 min."""
    with _locked() as st:
        l = st["leases"].get(lease_id)
        if not l or l.get("kind") != "script" or not l.get("site"):
            return
        k = f"{l['requester']}|{l['site']}"
        if ok:
            st["script_blocks"].pop(k, None)
            return
        now = time.time()
        st["script_blocks"][k] = {"site": l["site"], "task": l.get("task"),
                                  "slug": l.get("slug"), "failed_at": now,
                                  "until": now + SCRIPT_BLOCK_SECS, "status": status}
        _event(st, "script_failed", site=l["site"], task=l.get("task"), status=status)


def script_blocked(requester: str | None, site: str | None) -> Optional[dict]:
    with _locked() as st:
        b = st["script_blocks"].get(f"{_who(requester)}|{site_of(site)}")
        return dict(b) if b else None


def clear_script_block(requester: str | None, site: str | None, by: str = "human") -> bool:
    """The human's 'Allow another try' tap (or a visible pane step on the site)."""
    with _locked() as st:
        hit = st["script_blocks"].pop(f"{_who(requester)}|{site_of(site)}", None)
        if hit:
            _event(st, "script_unblocked", site=site_of(site), by=by)
        return bool(hit)


# ── tabs ───────────────────────────────────────────────────────────────────

def register_tab(lease_id: str, target_id: str, url: str = "", title: str = "",
                 popup: bool = False, opener: str | None = None,
                 opened: bool = True, neo_hosts: set[str] | None = None) -> Optional[dict]:
    """A page the lease opened (its own tab or a popup): the thread owns it
    and the pane lists it. ``opened`` False: the lease only drives it."""
    now = time.time()
    with _locked() as st:
        l = st["leases"].get(lease_id)
        if not l or not target_id:
            return None
        t = st["tabs"].get(target_id) or {
            "id": target_id, "opened": now, "human_session": False, "review": False,
            "last_human": 0.0, "closed": None}
        t.update({"lease": lease_id, "task": l["task"], "requester": l["requester"],
                  "surface": l["surface"], "device_id": l.get("device_id"),
                  "slug": l.get("slug"), "popup": bool(popup or t.get("popup")),
                  "opener": opener or t.get("opener"), "last_active": now,
                  "script": _by_script(t) or bool(opened and l.get("kind") == "script")})
        if url:
            t["url"] = str(url)[:2000]
        if title:
            t["title"] = str(title)[:300]
        t.setdefault("url", "")
        t.setdefault("title", "")
        st["tabs"][target_id] = t
        if l.get("kind") == "script" and t["surface"] == "device":
            _drove(st, t)
        _note_neo(st, t, neo_hosts)
        _event(st, "tab", lease=lease_id, tab=target_id, popup=bool(popup))
        return dict(t)


def adopt_tab(*, task: int, requester: str, target_id: str, surface: str,
              device_id: str | None = None, url: str = "", title: str = "",
              human_session: bool = False, popup: bool = False,
              opener: str | None = None) -> dict:
    """A thread tab opened outside a lease (the pane's own tab, or a popup
    one of its tabs opened): register it so the same lifecycle and
    protection apply."""
    now = time.time()
    with _locked() as st:
        t = st["tabs"].get(target_id) or {
            "id": target_id, "opened": now, "review": False, "last_human": 0.0,
            "closed": None, "lease": None, "popup": False, "opener": None, "slug": None,
            "human_session": False}
        t.update({"task": int(task), "requester": _who(requester), "surface": surface,
                  "device_id": device_id, "last_active": now})
        t["url"] = str(url or t.get("url") or "")[:2000]
        t["title"] = str(title or t.get("title") or "")[:300]
        t["human_session"] = bool(t.get("human_session") or human_session)
        t["popup"] = bool(t.get("popup") or popup)
        t["opener"] = opener or t.get("opener")
        st["tabs"][target_id] = t
        _note_neo(st, t)
        if popup:
            _event(st, "tab", tab=target_id, popup=True, opener=opener)
        return dict(t)


def update_tab(target_id: str, url: str | None = None, title: str | None = None,
               active: bool = True, neo_hosts: set[str] | None = None) -> None:
    with _locked() as st:
        t = st["tabs"].get(target_id)
        if not t:
            return
        if url is not None:
            t["url"] = str(url)[:2000]
            _note_neo(st, t, neo_hosts)
        if title is not None:
            t["title"] = str(title)[:300]
        if active:
            t["last_active"] = time.time()


def tab_closed(target_id: str, why: str = "closed", gone: bool = False) -> None:
    """``gone``: the browser itself closed it, or says that it is not there."""
    with _locked() as st:
        t = st["tabs"].get(target_id)
        if t and not t.get("closed"):
            t["closed"], t["closed_why"] = time.time(), why
            st["steps"].pop(target_id, None)
        if gone or why == "destroyed":
            st["neo_open"].pop(target_id, None)
            st["drove"].pop(target_id, None)


# A tab a script opened or drove that shows Neo, or is about to, is on record
# here, apart from the tab list, until the browser says it is gone or it goes
# elsewhere: the tab list also drops tabs that are still open (a close that
# failed, a tab let go of). Neo never closes such a tab. A script cannot take
# one there (CdpPolicy), so a person did.
NEO_BOUND_SECS = 180      # how long a tab on its way to Neo may still show the old page


def _by_script(t: dict) -> bool:
    """Did an app's script open this tab? A record from before ``script`` was
    kept: only a lease ever gave a tab a slug."""
    return bool(t.get("script", t.get("slug")))


def _person_on(t: dict, now: float) -> bool:
    return bool(t.get("human_session")) or _human_recent(t, now)


def _neo_lapsed(r: dict, now: float) -> bool:
    """A record ends by itself only when no device is known that could be
    asked. Otherwise the browser says when, or the device is removed."""
    return not r.get("device_id") and now - float(r.get("at") or 0) > REVIEW_SECS


def shows_neo(url: str | None) -> bool:
    """Neo, or an address nobody can read: not a tab to close."""
    from neo.core import public_urls
    try:
        return bool(public_urls.neo_address(url or "", public_urls.neo_hosts(strict=True)))
    except Exception:  # noqa: BLE001 — cannot tell: not a tab to close
        log.warning("browser_broker: Neo's own hosts unreadable", exc_info=True)
        return True


def _neo_record(st: dict, t: dict, bound: bool = False) -> None:
    now = time.time()
    r = st["neo_open"].setdefault(t["id"], {
        "id": t["id"], "task": t.get("task"), "requester": t.get("requester"),
        "surface": "device", "device_id": t.get("device_id"), "at": now})
    if not bound:
        r.pop("bound", None)
    elif r.get("bound") or r["at"] == now:        # not one that shows Neo already
        r["bound"] = now


def _note_neo(st: dict, t: dict, hosts: set[str] | None = None) -> None:
    from neo.core import public_urls
    if not (_by_script(t) or t.get("driven")) or t.get("surface") != "device":
        return
    try:
        kind = public_urls.neo_address(
            t.get("url") or "", public_urls.neo_hosts(strict=True) if hosts is None else hosts)
    except Exception:  # noqa: BLE001 — cannot tell: what is on record stands
        log.warning("browser_broker: Neo's own hosts unreadable", exc_info=True)
        return
    if kind == "neo":
        _neo_record(st, t)
    elif not kind:                          # "unreadable" does not prove it left
        r = st["neo_open"].get(t["id"]) or {}
        if time.time() - float(r.get("bound") or 0) > NEO_BOUND_SECS:
            st["neo_open"].pop(t["id"], None)


def neo_bound(target_id: str, lease_id: str) -> None:
    """This tab is about to load Neo: on record before it does, whoever opened
    it. Raises when that cannot be written."""
    with _locked() as st:
        l = st["leases"].get(lease_id) or {}
        t = st["tabs"].get(target_id) or {}
        _neo_record(st, {"id": target_id, **{
            k: t.get(k) or l.get(k) for k in ("task", "requester", "device_id")}}, bound=True)
        _event(st, "neo_bound", lease=lease_id, tab=target_id)


def tab_driven(target_id: str) -> None:
    """A script has its hands on this tab, whoever opened it."""
    with _locked() as st:
        if t := st["tabs"].get(target_id):
            t["driven"] = True


# Every tab of a person's Chrome a script had its hands on stays on record until
# the browser says it is gone. When the script's connection has ended nobody
# hears where such a tab goes, and its page can still take it to Neo by itself,
# on a timer. So a tap on a key card asks the browser about these first.
def _drove(st: dict, t: dict) -> None:
    st["drove"].setdefault(t["id"], {
        "id": t["id"], "task": t.get("task"), "requester": t.get("requester"),
        "surface": "device", "device_id": t.get("device_id"), "at": time.time()})


def left_behind(who: str, device_owner: Callable[[str], str | None]) -> list[dict]:
    """The tabs in ``who``'s own Chrome that a script had its hands on and that
    are not known to be gone. Raises when that cannot be read."""
    who, now = _who(who), time.time()
    if not (store_dir() / "state.json").exists():
        return []
    st = json.loads((store_dir() / "state.json").read_text())
    return [dict(r) for r in (st.get("drove") or {}).values()
            if not _neo_lapsed(r, now) and _theirs(r, who, device_owner)]


def drove_tabs() -> list[dict]:
    with _locked() as st:
        return [dict(r) for r in st["drove"].values()]


def looked_at(tabs: list[dict], seen: dict[str, dict | None]) -> str:
    """Write down what the browser says about these tabs, and about the tabs
    they opened. 'neo_tab': one shows Neo, or an address nobody can read;
    'unknown': the browser did not say for one; '' : none does."""
    known, out = {t["id"]: t for t in tabs}, ""
    for tid in known:
        if seen.get(tid) == {}:
            neo_tab_gone(tid)
        elif not seen.get(tid):
            out = "unknown"
    for tid, info in seen.items():
        if not info:
            continue
        on_neo = shows_neo(info.get("url"))
        if tid in known and not on_neo:
            neo_tab_shows(tid, str(info.get("url") or ""))
        if not on_neo:
            continue
        r = known.get(tid)
        up = info
        while r is None and up:                   # opened by one of these tabs
            r, up = known.get(up.get("openerId")), seen.get(up.get("openerId"))
        if r is not None:
            with _locked() as st:
                _drove(st, {**r, "id": tid})
                _neo_record(st, {**r, "id": tid})
            out = "neo_tab"
    return out


def neo_tabs_open() -> list[dict]:
    """The tabs a script opened or drove that show Neo, or are about to."""
    with _locked() as st:
        return [dict(r) for r in st["neo_open"].values()]


def neo_tab_gone(target_id: str) -> None:
    """The browser said that this tab is closed."""
    with _locked() as st:
        st["neo_open"].pop(target_id, None)
        st["drove"].pop(target_id, None)


def neo_tab_shows(target_id: str, url: str) -> None:
    """What the browser says a tab on record shows now. Somewhere else: it
    leaves the record, unless it is only just on its way to Neo."""
    with _locked() as st:
        if r := st["neo_open"].get(target_id):
            _note_neo(st, {**r, "url": url, "driven": True})


def note_human(target_id: str, signed_in: bool = False) -> None:
    """A human touched this tab (pane input, a tap). ``signed_in``: they
    signed in on it — from now on it is a human session."""
    with _locked() as st:
        t = st["tabs"].get(target_id)
        if not t:
            return
        now = time.time()
        t["last_human"] = t["last_active"] = now
        if signed_in:
            t["human_session"] = True
        st["steps"].pop(target_id, None)  # a human hand resets the failure run


def mark_review(target_id: str, keep: bool = True) -> None:
    with _locked() as st:
        t = st["tabs"].get(target_id)
        if t:
            t["review"] = bool(keep)
            t["last_active"] = time.time()


def get_tab(target_id: str) -> Optional[dict]:
    with _locked() as st:
        t = st["tabs"].get(target_id)
        return dict(t) if t else None


def list_for_thread(task: int, requester: str | None = None,
                    include_closed: bool = False) -> list[dict]:
    who = _who(requester)
    with _locked() as st:
        out = [dict(t) for t in st["tabs"].values()
               if t.get("task") == int(task) and (not who or t.get("requester") == who)
               and (include_closed or not t.get("closed"))]
    out.sort(key=lambda t: t.get("opened") or 0)
    return out


def open_tabs(requester: str | None = None, device_id: str | None = None) -> list[dict]:
    who = _who(requester)
    with _locked() as st:
        return [dict(t) for t in st["tabs"].values() if not t.get("closed")
                and (not who or t.get("requester") == who)
                and (device_id is None or t.get("device_id") == device_id)]


def _human_recent(t: dict, now: float) -> bool:
    return now - float(t.get("last_human") or 0) < HUMAN_GRACE_SECS


_SIGNIN_HOST = re.compile(r"^(?:login|signin|sso|auth|accounts|id|idp)\.")
_SIGNIN_PATH = re.compile(
    r"(?:^|[/#?&=._-])(?:log-?in|log-?on|sign-?in|sign_in|auth|oauth2?|authorize|"
    r"sso|saml2?|mfa|2fa|otp|verify-identity)(?:$|[/#?&=._-])")


def looks_like_signin(url: str | None) -> bool:
    """A sign-in page by its URL: a login/signin/auth/sso segment in the path
    or the fragment (SPA routers: ``e.portal.example/...#/login``), or a sign-in
    host (``login.microsoftonline.com``). Such a tab is waiting on a HUMAN."""
    if not url:
        return False
    try:
        u = urlsplit(str(url))
    except Exception:  # noqa: BLE001
        return False
    if _SIGNIN_HOST.match((u.hostname or "").lower()):
        return True
    return bool(_SIGNIN_PATH.search(f"{u.path}#{u.fragment}".lower()))


def _waits_on_human(t: dict) -> bool:
    """Kept like a review tab: Neo handed it to the human (a pane / needs-you
    card -> ``review``) or it sits on a sign-in page. The idle rule is for tabs NOBODY is waiting on (a
    sign-in tab awaiting a tap was once reaped after 15 min)."""
    return bool(t.get("review") or looks_like_signin(t.get("url")))


def sweep(now: float | None = None, mem_pressure: bool = False,
          keep_max: int | None = None) -> list[dict]:
    """The tabs the lifecycle says to close NOW (the caller closes them and
    then calls ``tab_closed``): idle past 15 min, a review tab past 1 day,
    and under memory pressure the least-recently-used beyond ``keep_max``
    (default: half the open tabs). Never one a human touched within 30 min,
    never one on record as showing Neo (a person took it there), and never
    one a live lease is still driving."""
    now = time.time() if now is None else now
    out: list[dict] = []
    with _locked() as st:
        live = {lid for lid, l in st["leases"].items() if not l.get("ended")}
        cand = []
        for t in st["tabs"].values():
            if t.get("closed") or _human_recent(t, now) or t["id"] in st["neo_open"]:
                continue
            if t.get("surface") == "device" and shows_neo(t.get("url")):
                continue                          # a person took it there
            if t.get("lease") in live:
                continue
            idle = now - float(t.get("last_active") or 0)
            kept = _waits_on_human(t)
            limit = REVIEW_SECS if kept else IDLE_SECS
            if idle >= limit:
                t["closing"] = "review_expired" if kept else "idle"
                out.append(dict(t))
            else:
                cand.append(t)
        if mem_pressure and cand:
            keep = len(cand) // 2 if keep_max is None else keep_max
            cand.sort(key=lambda t: float(t.get("last_active") or 0))
            for t in cand[: max(0, len(cand) - keep)]:
                if _waits_on_human(t):
                    continue
                t["closing"] = "memory_pressure"
                out.append(dict(t))
        if out:
            _event(st, "sweep", n=len(out), mem=mem_pressure)
    return out


def memory_pressure(threshold: float = 0.90) -> bool:
    """True when MemAvailable is under (1 - threshold) of MemTotal."""
    try:
        info = {}
        for ln in Path("/proc/meminfo").read_text().splitlines():
            k, v = ln.split(":", 1)
            info[k] = int(v.strip().split()[0])
        return info["MemAvailable"] < (1 - threshold) * info["MemTotal"]
    except Exception:  # noqa: BLE001
        return False


# ── human approvals (the tap) ──────────────────────────────────────────────

def approve(target_id: str, act: str, by: str) -> None:
    """A human's tap allowing ONE protected act (reload|navigate|close|restart)
    on a signed-in tab for the next 10 minutes."""
    with _locked() as st:
        st["approvals"][f"{target_id}|{act}"] = time.time() + APPROVAL_SECS
        _event(st, "approved", tab=target_id, act=act, by=by)


def _approved(st: dict, target_id: str, act: str) -> bool:
    return float(st["approvals"].get(f"{target_id}|{act}") or 0) > time.time()


def protected_act(target_id: str, act: str, new_url: str | None = None) -> Optional[str]:
    """None when a TURN may do ``act`` (reload|navigate|close|reset) on this
    tab; otherwise the refusal. Only a tab a human signed in on is protected,
    and navigating within the same site is not 'away'."""
    with _locked() as st:
        t = st["tabs"].get(target_id)
        if not t or not t.get("human_session"):
            return None
        if act == "navigate" and new_url and site_of(new_url) == site_of(t.get("url")):
            return None
        if _approved(st, target_id, act):
            return None
        _event(st, "refused", code="signed_in_tab", tab=target_id, act=act)
        return (f"tab {target_id[:8]} holds a session a human signed in on "
                f"({site_of(t.get('url'))}); a turn may not {act} it without the "
                f"human's tap")


# ── steps: 3 strikes ───────────────────────────────────────────────────────

def step_allowed(task: int, target_id: str) -> Optional[str]:
    with _locked() as st:
        n = int(st["steps"].get(target_id) or 0)
        if n >= STEP_FAIL_LIMIT:
            return (f"{n} steps in a row failed on this tab; Neo stopped and asked "
                    f"the human (a needs-you card is in the thread)")
    return None


def step_result(task: int, target_id: str, ok: bool) -> bool:
    """Count a pane step. True exactly when this failure is the one that
    reaches the limit (the caller posts the needs-you card once)."""
    with _locked() as st:
        if ok:
            st["steps"].pop(target_id, None)
            t = st["tabs"].get(target_id)
            if t:
                t["last_active"] = time.time()
            return False
        n = int(st["steps"].get(target_id) or 0) + 1
        st["steps"][target_id] = n
        if n == STEP_FAIL_LIMIT:
            _event(st, "needs_you", task=task, tab=target_id)
            return True
        return False


# ── device commands ────────────────────────────────────────────────────────

DESTRUCTIVE_DEVICE_COMMANDS = ("restart_browser", "reset_browser_profile",
                               "relaunch_app", "clean_signin")


def device_command_refusal(requester: str | None, device_id: str, cmd: str,
                           from_turn: bool, pane_open: bool = False) -> Optional[str]:
    """None when the command may run. From a TURN, a browser restart/reset is
    refused while the device holds a signed-in tab, a tab a human touched in
    the last 30 min, or an open pane — those are the human's, and a restart
    throws them away (the 3801/4217 session losses)."""
    if not from_turn or cmd not in DESTRUCTIVE_DEVICE_COMMANDS:
        return None
    now = time.time()
    with _locked() as st:
        if _approved(st, f"device:{device_id}", "restart"):
            return None
        for t in st["tabs"].values():
            if t.get("closed") or t.get("device_id") != device_id:
                continue
            if t.get("human_session"):
                return (f"{cmd} from a turn is refused: {site_of(t.get('url'))} on that "
                        f"device holds a session a human signed in on. Ask the human to "
                        f"tap it themselves.")
            if _human_recent(t, now):
                return (f"{cmd} from a turn is refused: a human used a tab on that "
                        f"device in the last {HUMAN_GRACE_SECS // 60} min.")
        if pane_open:
            return f"{cmd} from a turn is refused: a pane is open on that device."
        return (f"{cmd} from a turn needs the human's tap: a restart closes every "
                f"tab and signed-in session on that browser.")


# ── the CDP command policy (applied by the broker relay) ───────────────────

# What acts on a page. Playwright's connectOverCDP attaches to EVERY target
# and sends setup commands (Page.enable, Runtime.enable, Emulation...,
# Network.enable) to each, so a foreign target needs a BLACKLIST of acting
# methods, not a whitelist.
ACTING_METHODS = frozenset({
    "Page.navigate", "Page.reload", "Page.close", "Page.bringToFront",
    "Page.captureScreenshot", "Page.printToPDF", "Page.navigateToHistoryEntry",
    "Page.handleJavaScriptDialog", "Page.setDocumentContent",
    "Target.closeTarget", "Target.activateTarget",
    "Input.dispatchKeyEvent", "Input.dispatchMouseEvent", "Input.insertText",
    "Input.dispatchTouchEvent", "Input.dispatchDragEvent", "Input.imeSetComposition",
    "DOM.setFileInputFiles", "DOM.setAttributeValue", "DOM.setOuterHTML",
    "DOM.removeNode", "DOM.focus",
    "Runtime.evaluate", "Runtime.callFunctionOn", "Runtime.compileScript",
    "Runtime.runScript", "Network.getCookies", "Network.getAllCookies",
    "Network.setCookie", "Network.setCookies", "Network.deleteCookies",
    "Network.clearBrowserCookies", "Storage.getCookies", "Storage.setCookies",
    "Storage.clearCookies", "Storage.clearDataForOrigin",
    "Network.loadNetworkResource", "Fetch.fulfillRequest", "Fetch.continueRequest",
    "Fetch.continueResponse",
})
# Reads or prepares the lease's own tab; on any other tab it is refused too.
OWN_TAB_METHODS = frozenset({
    "Fetch.enable", "Fetch.disable", "Fetch.failRequest", "Fetch.continueWithAuth",
    "Fetch.getResponseBody", "Network.getResponseBody", "Network.getRequestPostData",
    "DOM.enable", "DOM.getDocument", "DOM.querySelector", "DOM.querySelectorAll",
    "DOM.getOuterHTML", "DOM.describeNode", "DOM.resolveNode", "DOM.requestNode",
    "DOM.getBoxModel", "DOM.getContentQuads", "DOM.getFrameOwner",
    "DOM.scrollIntoViewIfNeeded", "DOMSnapshot.captureSnapshot",
    "Input.setInterceptDrags",
    "Accessibility.enable", "Accessibility.getFullAXTree", "Page.captureSnapshot",
    "Page.startScreencast", "Page.stopScreencast", "Page.screencastFrameAck",
    "Page.getNavigationHistory", "Page.stopLoading", "Runtime.getProperties", "Runtime.awaitPromise",
})
# What Playwright sends to every tab it sees, and to the browser. A method on none
# of these lists is refused: a new one may run a script or carry another command.
SETUP_METHODS = frozenset({
    "Browser.getVersion", "Browser.getWindowForTarget", "Browser.getWindowBounds",
    "Browser.setWindowBounds", "Browser.setDownloadBehavior", "Browser.cancelDownload",
    "Browser.grantPermissions", "Browser.resetPermissions",
    "Target.setAutoAttach", "Target.setDiscoverTargets", "Target.getTargets",
    # Another session with the browser itself: what goes over it is judged the same.
    "Target.attachToBrowserTarget",
    "Target.getTargetInfo", "Target.attachToTarget", "Target.detachFromTarget",
    "Target.createTarget", "Target.createBrowserContext", "Target.disposeBrowserContext",
    "Page.enable", "Page.getFrameTree", "Page.setLifecycleEventsEnabled",
    "Page.createIsolatedWorld", "Page.getLayoutMetrics",
    "Page.addScriptToEvaluateOnNewDocument", "Page.removeScriptToEvaluateOnNewDocument",
    "Page.setInterceptFileChooserDialog", "Page.setBypassCSP", "Page.setFontFamilies",
    "Runtime.enable", "Runtime.disable", "Runtime.addBinding", "Runtime.removeBinding",
    "Runtime.runIfWaitingForDebugger", "Runtime.releaseObject", "Runtime.releaseObjectGroup",
    "Network.enable", "Network.disable", "Network.setCacheDisabled",
    "Network.setExtraHTTPHeaders", "Network.setBypassServiceWorker",
    "Network.emulateNetworkConditions", "Network.emulateNetworkConditionsByRule",
    "Network.overrideNetworkState", "Network.setUserAgentOverride",
    "Security.setIgnoreCertificateErrors", "Log.enable", "Inspector.enable",
    "Performance.enable", "Performance.getMetrics", "IO.read", "IO.close",
})
# Moves or shows a page without acting on what is in it.
PASSIVE_METHODS = frozenset({
    "Page.navigate", "Page.reload", "Page.close", "Page.bringToFront",
    "Page.captureScreenshot", "Page.printToPDF", "Page.navigateToHistoryEntry",
    "Target.closeTarget", "Target.activateTarget",
})
# Never from a leased script, on any target.
NEVER_METHODS = frozenset({
    "Browser.close", "Browser.crash", "Browser.crashGpuProcess",
    "Storage.clearCookies",
    "Network.clearBrowserCookies", "Network.clearBrowserCache",
    "Network.getAllCookies", "Network.getCookies", "Storage.getCookies",
    # Both carry commands past this policy: one wraps them in a string, the
    # other hands the protocol to the page itself.
    "Target.sendMessageToTarget", "Target.exposeDevToolsProtocol",
    # Each can put code or markup into whatever page the tab shows at that
    # moment, and cannot be made to look first (:func:`_only_off_neo` can).
    "Page.setDocumentContent", "DOM.setOuterHTML", "DOM.setAttributeValue",
    "DOM.setAttributesAsText", "DOM.setNodeValue", "Runtime.runScript",
    "Debugger.evaluateOnCallFrame", "Debugger.setScriptSource",
    "Debugger.setVariableValue", "Debugger.setReturnValue",
    "Debugger.setBreakpointOnFunctionCall",
    # Loads any address with the browser's cookies and hands over the answer.
    "Network.loadNetworkResource",
    # Records every tab of the browser, headers and addresses included.
    "Tracing.start",
    # Each names files or a folder on the person's computer.
    "PWA.launchFilesInApp", "Extensions.loadUnpacked",
    # Observing the browser's background services hands the script the push and
    # notification payloads of every origin, Neo's included, across origins.
    "BackgroundService.startObserving", "BackgroundService.setRecording",
    # Films the whole browser window if asked to, a person's own tab in it, and
    # goes on filming a tab wherever it is taken. (Page.startScreencast is
    # another command: its pictures come one by one and are looked at first.)
    "Page.startScreenRecording",
})

# ── Neo's own pages ────────────────────────────────────────────────────────
# A person approves things in Neo's own page with their own session, and that
# session lives in the same Chrome a device script drives. So a script may not
# open Neo, act on or read a tab that shows it (its own or anyone's, main page
# or a frame), touch its cookies, or see or answer its requests.

# On a tab showing Neo, these go too, besides ACTING_METHODS. ``enable`` and
# ``disable`` stay allowed: Playwright sends them to every tab on connect, and
# refusing them would break every run while a person has Neo open.
_NEO_DOMAINS = frozenset({
    "Accessibility", "Animation", "CSS", "CacheStorage", "DOM", "DOMDebugger",
    "DOMSnapshot", "DOMStorage", "Debugger", "FileSystem", "FindInPage", "HeapProfiler",
    "IndexedDB", "Input", "LayerTree", "Storage", "WebAuthn"})
_NEO_METHODS = frozenset({
    "Network.getRequestPostData", "Network.getResponseBody", "Page.captureSnapshot",
    "Page.getAnnotatedPageContent", "Page.getResourceContent", "Page.searchInResource",
    "Page.setBypassCSP",
    "Page.startScreencast", "Runtime.getProperties"})
# What brings a page's content or cookies back. The answer waits until the
# browser has said that the tab is not on Neo (CdpPolicy._park).
_READS = frozenset({
    "Page.captureScreenshot", "Page.printToPDF", "Page.captureSnapshot",
    "Page.getAnnotatedPageContent", "Page.getResourceContent", "Page.searchInResource",
    "Page.getResourceTree", "LayerTree.makeSnapshot", "LayerTree.replaySnapshot",
    "LayerTree.snapshotCommandLog",
    "DOM.getDocument", "DOM.getFlattenedDocument", "DOM.getOuterHTML", "DOM.describeNode",
    "DOM.performSearch", "DOM.getAttributes", "DOM.querySelector", "DOM.querySelectorAll",
    "DOMSnapshot.captureSnapshot", "DOMSnapshot.getSnapshot",
    "Accessibility.getFullAXTree", "Accessibility.getPartialAXTree",
    "Accessibility.getRootAXNode", "Accessibility.queryAXTree",
    "Accessibility.getChildAXNodes", "Accessibility.getAXNodeAndAncestors",
    "DOMStorage.getDOMStorageItems", "Network.getCookies", "Network.getResponseBody",
    "Network.getRequestPostData", "Network.searchInResponseBody",
    "Runtime.getProperties", "HeapProfiler.takeHeapSnapshot",
    "HeapProfiler.stopTrackingHeapObjects"})
_READ_EVENTS = frozenset({"Page.screencastFrame", "HeapProfiler.addHeapSnapshotChunk"})
# Every report of these says something of the page's content.
_READ_EVENT_DOMAINS = ("DOM.", "Accessibility.", "DOMStorage.")
# What a page says itself: dropped while the tab shows a file.
_SAID = frozenset({"Runtime.consoleAPICalled", "Runtime.exceptionThrown", "Log.entryAdded",
                   "Console.messageAdded"})
# What the browser reports about requests: headers, cookies, bodies, post data.
_TRAFFIC = ("Fetch.", "Network.", "Audits.")
# Not where a request goes: headers can hold any text, and another site's
# request is not about Neo because something of Neo's led to it.
_NOT_AN_ADDRESS = frozenset({"headers", "requestHeaders", "responseHeaders", "initiator"})
_ADDRESS = re.compile(r"(?i)(?:url|origin|site|domain)$")
_DECIDES = frozenset({"Fetch.continueRequest", "Fetch.failRequest", "Fetch.fulfillRequest",
                      "Fetch.continueResponse", "Fetch.continueWithAuth"})
_UNSURE_MAX = 2000                # reports kept back until their address is known
_ON_NEO = "a script may not reach a tab that is on Neo's own pages"
# ── files on the person's computer ─────────────────────────────────────────
# A file:// page shows any file or folder the person can open. A script may not
# open one, nor act on or read a tab that shows one. A person may open one, also
# in a script's tab: the script can only close that tab or send it elsewhere.
_LOCAL = "a script may not open or read files on the computer the browser runs on"
# ── pages of the browser and of extensions ─────────────────────────────────
# chrome://history, DevTools, a cookie manager's page: each can show Neo's pages
# or its cookies. A script may not act on or read one, whoever opened it.
_PRIVILEGED = "a script may not act on or read a page of the browser or of an extension"
HOLD_SECS = 15.0                  # how long a command waits for its tab to be watched
PERSON_SECS = 2.0                 # ... and how long a person's new tab does
INPUT_SECS = 3.0        # a script that hung up: wait for its clicks to be answered
CALM_SECS = 2.0         # ... and for a page taken off a tab to send nothing more
_OWN_ID = 1_900_000_000           # our own commands' ids start here


def _cookie_for_neo(c: Any, hosts: set[str]) -> bool:
    """Would this cookie (a CDP cookie object, or setCookie's params) reach Neo?"""
    from neo.core import public_urls
    if not isinstance(c, dict):
        return False
    d = str(c.get("domain") or "").strip().lstrip(".").rstrip(".").lower()
    return bool(public_urls.neo_address(str(c.get("url") or ""), hosts) or (d and (
        public_urls.neo_address("https://" + d, hosts) or any(h.endswith("." + d) for h in hosts))))


def _in_an_address(host: str) -> str:
    """The host as it stands in an address a browser shows: an IPv6 one in
    brackets and in its short form, any other as it is."""
    try:
        ip = ipaddress.IPv6Address(host)
    except ValueError:
        return host
    v4 = ip.ipv4_mapped
    return f"[::ffff:{int(v4) >> 16:x}:{int(v4) & 0xffff:x}]" if v4 else f"[{ip.compressed}]"


def _neo_here(neo_hosts: set[str]) -> str:
    """JavaScript: is the page this runs in one of Neo's?

    What it asks cannot be replaced by the script it stands in front of: a
    ``function self(){}`` or ``function origin(){}`` further down takes effect
    before the first line runs, but ``document`` and ``window`` cannot be
    declared again. ``document.domain`` and not only the address: a blank
    frame inside Neo's page has Neo's origin. A worker has no document."""
    hosts = "|".join([r"(?:[^/]*\.)?localhost", r"127(?:\.\d+){3}", r"0\.0\.0\.0", r"\[::1?\]"]
                     + [re.escape(_in_an_address(h)) for h in sorted(neo_hosts)])
    name, origin = f"/^(?:{hosts})\\.?$/i", f"/^https?:\\/\\/(?:{hosts})\\.?(?::\\d+)?$/i"
    return (f"(typeof document=='object'&&document?{name}.test(document.domain)||"
            f"{name}.test((document.location||{{}}).hostname)||{origin}.test(window.origin)"
            f":{origin}.test(globalThis.origin))"
            # ... or one that shows a file, or a blank frame inside it? Or a page
            # of the browser or of an extension: those can read Neo's cookies.
            "||typeof document=='object'&&document&&/(?:^|\\n)(?:view-source:|blob:)?(?:file|"
            "chrome(?:-extension|-untrusted|-search)?|devtools):/i.test("
            "(document.location||{}).href+'\\n'+document.baseURI)"
            # ... or an extension's own world inside an ordinary page?
            # (A ``function chrome(){}`` further down hides it; Chrome's is no function.)
            "||typeof document=='object'&&document&&!!(typeof window.chrome=='function'"
            "||((window.chrome||{}).runtime||{}).id||((window.browser||{}).runtime||{}).id)")


def _not_on_neo(source: str, neo_hosts: set[str]) -> str:
    """A script that stops at once when the page it runs in is Neo's. The
    question is asked in that page, at that moment, so nothing that happens
    between the sending and the running can make it wrong."""
    if not source.strip():
        return source
    strict = '"use strict";' if re.match(r"\s*([\"'])use strict\1", source) else ""
    return f"{strict}if({_neo_here(neo_hosts)})throw 0;" + source


def _only_off_neo(method: str, params: dict, neo_hosts: set[str]) -> dict:
    """The same command, with every piece of script in it made to look first."""
    names = {"Page.addScriptToEvaluateOnNewDocument": ("source", "scriptSource"),
             "Page.addScriptToEvaluateOnLoad": ("source", "scriptSource"),
             "Page.reload": ("scriptToEvaluateOnLoad",),
             "Runtime.evaluate": ("expression",),
             "Runtime.compileScript": ("expression",)}.get(method, ())
    out = dict(params)
    for name in names:
        if out.get(name):
            out[name] = _not_on_neo(str(out[name]), neo_hosts)
    if method == "Runtime.callFunctionOn" and str(out.get("functionDeclaration") or "").strip():
        # The browser puts brackets around it: the first part runs, then the
        # rest is the function.
        out["functionDeclaration"] = (f"(()=>{{if({_neo_here(neo_hosts)})throw 0}})(),"
                                      f"{out['functionDeclaration']}")
    return out


# The folder Playwright makes for each connection (mkdtemp: six letters or digits)
# and names to the browser, wherever that runs. It is made where the SCRIPT runs,
# and every sandbox has a private /tmp and sets no TMPDIR (app_runner.unit_argv,
# tools/app_launcher_root.py), so no other parent is Playwright's.
_PLAYWRIGHTS_OWN = re.compile(r"/tmp/playwright-artifacts-[A-Za-z0-9]{6}")


def _malformed(msg: dict) -> Optional[str]:
    """Neo must know what the browser will make of a command: one it would turn down
    must not count as done."""
    mid, params = msg.get("id"), msg.get("params")
    if type(mid) is not int or not 0 <= mid < 2 ** 31:
        return "a command needs a number as its id"
    if not isinstance(msg.get("method"), str) or not isinstance(msg.get("sessionId", ""), str) \
            or not (params is None or isinstance(params, dict)):
        return "that command is not well formed"
    if msg["method"] == "Page.enable" and any(
            k != "enableFileChooserOpenedEvent" or not isinstance(v, bool)
            for k, v in (params or {}).items()):
        return "Page.enable takes no such setting here"
    return None


def _known_init(source: Any) -> bool:
    """Neo's own start-up script for a page, or Playwright's empty one."""
    from neo.domain.browser_stealth import BRIDGE_INIT_JS
    s = str(source or "").strip()
    if s.startswith("(() => {") and s.endswith("})();") and s != BRIDGE_INIT_JS.strip():
        s = s[len("(() => {"):-len("})();")].strip()
    return s in ("", BRIDGE_INIT_JS.strip())


class CdpPolicy:
    """Per-connection CDP bookkeeping for one lease: which targets the lease
    owns, which session is which target, and the verdict on each command.

    Ownership is earned, never assumed: a target is the lease's when its own
    ``Target.createTarget`` made it, when its opener is already the lease's
    (a popup), or when the thread already owned it in the broker store.
    Everything else on that browser — the human's own tabs — is foreign."""

    def __init__(self, lease_id: str, device_id: str | None = None,
                 max_tabs: int = MAX_TABS_PER_DEVICE,
                 on_send_site: Optional[Callable[[str], Optional[str]]] = None,
                 neo_hosts: set[str] | None = None, files_dir: Any = None):
        self.lease_id = lease_id
        # Asked once per site: may this run act on a mail, chat or social site?
        # The script itself already has the person's yes (browser_rule.app_may_run);
        # this catches a site its text and record did not name.
        self.on_send_site = on_send_site
        self._site_said: dict[str, str | None] = {}
        self.files_dir = files_dir                # what this run may upload from
        self.device_id = device_id
        self.max_tabs = max_tabs
        self.owned: set[str] = set()
        self.sessions: dict[str, str] = {}        # sessionId -> targetId
        self.pending_create: set[int] = set()     # ids of our Target.createTarget
        self.urls: dict[str, str] = {}
        self.watched: dict[str, str] = {}         # sessionId with Page.enable -> targetId
        self.placed: set[str] = set()             # tabs whose address came from a watched session
        self.going: dict[str, str] = {}           # where a tab was sent and has not landed yet
        self.paused: dict[tuple, str] = {}        # (sessionId, requestId) -> address
        self.refusals: list[dict] = []
        from neo.core import public_urls
        # Raises when the settings cannot be read: no policy, no connection.
        self.neo_hosts = public_urls.neo_hosts(strict=True) if neo_hosts is None else neo_hosts
        self._shown: set[str] = set()             # tabs seen on Neo
        self._cut: set[str] = set()               # tabs this script has lost for good
        self._gone: set[str] = set()              # sessions taken from it
        self._quiet: set[str] = set()             # ... that it never heard of
        self._via: dict[str, str | None] = {}     # sessionId -> the session it came by
        self._arming: dict[str, set[int]] = {}    # tab -> our commands to wait for
        self._browsers: set[str] = set()          # targets that are no page
        self._start: dict[str, str] = {}          # new tab -> the address it was opened for
        self._creating: dict[int, str] = {}       # Target.createTarget -> that address
        self._held: list[dict] = []               # commands for a tab we do not watch yet
        self._free: list[dict] = []               # ... to be looked at again now
        self._then: dict[int, tuple[str, str]] = {}  # our command -> (guard, where to go then)
        self._attach_q: list[tuple[int, str]] = []  # attachToTarget on its way
        self._guarded: set[str] = set()           # tabs with a session of ours
        self._guards: dict[str, str] = {}         # our sessionId -> targetId
        self._guard_asked: dict[int, str] = {}    # our commands that prepare a tab -> it
        self._waiting: set[str] = set()           # tabs the browser holds at their start
        self._kept: dict[str, list[str]] = {}     # a person's tab held at its start -> by which sessions
        self.frames: dict[str, dict[str, str]] = {}  # targetId -> frameId -> url
        self.parent: dict[str, str] = {}          # frame/worker target -> its page
        self.neo_requests: set[tuple[str, str]] = set()  # see _request_key
        self.neo_downloads: set[str] = set()
        self._told: set[tuple[str, str]] = set()  # ... those the script knows of
        self._unsure: list[tuple[tuple[str, str], dict]] = []  # reports of neither
        self.neo_titles: dict[str, str] = {}      # tab -> its title when on Neo
        self.local_requests: set[tuple[str, str]] = set()  # (sessionId or tab, requestId)
        self._local: set[str] = set()             # own tabs with a file in their history
        self._forgetting: dict[int, tuple[str, int]] = {}  # our look at it after a reset
        self._watched: set[str] = set()           # sessions that report their frames
        self._asked: dict[int, str] = {}          # our Page.getFrameTree -> targetId
        self._ok: set[str] = set()                # tabs a person took to Neo
        self._leaky: set[str] = set()             # tabs that can show Neo without asking us
        self._looking: dict[str, int] = {}        # tab -> our question what it shows
        self._paused: dict[str, list[dict]] = {}  # tab -> its requests until that is known
        self._evicting: dict[str, tuple[int, str]] = {}  # tab -> (our command, where to go then)
        self._stale: set[str] = set()             # tabs whose evicted page may still send
        self._input: dict[tuple[str, int], str] = {}  # clicks and keys under way -> tab
        self._calm: dict[str, float] = {}         # tab -> when it last did what it may not
        self._closing: float | None = None        # when the script's connection ended
        self._swept = False
        self._reads: set[tuple[str, int]] = set()  # reading commands on their way
        self._parked: dict[int, tuple[str, dict]] = {}  # our question -> (tab, answer)
        self._since: dict[str, float] = {}        # tab -> when we began to prepare it
        self._stuck: set[str] = set()             # tabs that take too long for that
        self._in: list[dict] = []                 # messages of ours for the script
        self._out: list[dict] = []
        self._next_id = _OWN_ID
        self._discovery = False                   # the script asked for it itself
        self._send("Target.setDiscoverTargets", {"discover": True})
        l = lease(lease_id) or {}
        self.task = l.get("task")
        self.requester = l.get("requester")
        if self.task:
            for t in list_for_thread(self.task, self.requester):
                self.owned.add(t["id"])

    def _neo(self, url: Any) -> str:
        from neo.core import public_urls
        return public_urls.neo_address(str(url or ""), self.neo_hosts)

    # ours -> browser
    def _send(self, method: str, params: dict | None = None, sid: str | None = None) -> int:
        self._next_id += 1
        self._out.append({"id": self._next_id, "method": method, "params": params or {},
                          **({"sessionId": sid} if sid else {})})
        return self._next_id

    def outbox(self) -> list[dict]:
        """Commands of our own to send now (cdp_filter.pump)."""
        out, self._out = self._out, []
        return out

    def inbox(self) -> list[dict]:
        """Messages for the script to send now (cdp_filter.pump)."""
        out, self._in = self._in, []
        return out

    def tick(self) -> None:
        """Called at least every second or so (cdp_filter.pump)."""
        now = time.monotonic()
        for tid in [t for t in self._kept if now - self._since.get(t, now) > PERSON_SECS]:
            if tid not in self.owned:             # a person waits for it: it goes on
                self._cut_off(tid)                # without the script
        self._stuck |= {t for t in self._arming if now - self._since.get(t, now) > HOLD_SECS}
        if self._stuck:
            held, self._held = self._held, []
            for m in held:
                if self._root(self.sessions.get(str(m.get("sessionId")), "")) in self._stuck:
                    self._in.append(refusal_frame(m, self._no_watch()))
                else:
                    self._held.append(m)
        for tid in self._leaky:
            self._look(tid)

    def _no_watch(self) -> str:
        return (f"this tab could not be put on watch within {HOLD_SECS:.0f} seconds, so a script "
                "may not use it; close it or open a new one")

    def _watch(self, sid: str, enable: bool) -> None:
        """Have this session report where its frames go, and tell us where
        they are already. Playwright turns the reports on itself."""
        if sid in self._watched or sid not in self.sessions:
            return
        self._watched.add(sid)
        if enable:
            self._send("Page.enable", sid=sid)
        self._asked[self._send("Page.getFrameTree", sid=sid)] = self.sessions[sid]

    # No command of a script may reach a page of Neo, and watching where a tab
    # goes is not enough: what the script sent just before we hear of it lands
    # on the new page. So every page the script gets a session on gets a second
    # one, ours, that holds back requests for Neo's documents (the script never
    # sees it, and its own Fetch.enable / disable is separate). Until that one
    # is in place the script's commands for the page wait here. When a request
    # for Neo comes, the page stays where it is if only a script uses it. If a
    # person does, it may go there, but first the tab is put on record and all
    # the script's sessions on it are ended, which takes its init scripts,
    # bindings and unanswered commands with them, and only then does it go. The
    # script never gets the tab back.
    def _guard(self, tid: str, waiting: bool = False) -> None:
        if tid in self._guarded or tid in self._cut:
            return
        self._guarded.add(tid)
        self._since[tid] = time.monotonic()
        mid = self._send("Target.attachToTarget", {"targetId": tid, "flatten": True})
        self._arming[tid] = {mid}
        self._guard_asked[mid] = tid
        self._attach_q.append((mid, tid))
        if waiting:                               # held at its start: nothing under way
            self._waiting.add(tid)

    def _arm(self, sid: str, tid: str) -> None:
        """Our session is there: hold back requests for Neo from now on."""
        need = self._arming.setdefault(tid, set())
        # A new tab without an opener has no page yet while it is held at its
        # start, and its page's answers come only once the script lets it go. So
        # these are not waited for there: they are ahead of anything the script
        # sends, and Fetch.enable, which stops a request, is answered at once.
        # An error in them still costs the script the tab (_armed).
        later = tid in self._waiting

        def ask(method: str, params: dict | None = None, wait: bool = True) -> None:
            mid = self._send(method, params, sid)
            if wait:
                need.add(mid)
            self._guard_asked[mid] = tid
        # A service worker (Neo has one) answers before a request is seen.
        ask("Network.enable", {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0}, not later)
        ask("Network.setBypassServiceWorker", {"bypass": True}, not later)
        ask("Fetch.enable", {"patterns": self._guard_patterns()})
        if tid in self.owned and tid not in self._waiting:
            ask("Page.stopLoading")               # one already under way was not held back
        ask("Page.getNavigationHistory")

    def _armed(self, tid: str, msg: dict) -> None:
        """An answer to one of our commands that prepare a tab."""
        need = self._arming.get(tid)
        if need is None:                          # one that was not waited for
            if msg.get("error") and not _no_target(msg) and tid not in self._cut:
                self._cut_off(tid)
            return
        need.discard(msg["id"])
        res = msg.get("result") or {}
        entries = [e for e in res.get("entries") or () if isinstance(e, dict)]
        neo = [e for e in entries if self._neo(e.get("url")) == "neo"]
        if res.get("sessionId") and self._guards.get(str(res["sessionId"])) != tid:
            self._cut_off(tid)                    # took another session for ours
            return
        if msg.get("error"):                      # not watched, so not driven either
            if _no_target(msg):
                self._arming.pop(tid, None)
                self._release()
            else:
                self._cut_off(tid)
            return
        at = res.get("currentIndex")
        here = entries[at] if isinstance(at, int) and 0 <= at < len(entries) else {}
        shown = str(self.frames.get(tid, {}).get(tid) or "")
        if entries and tid in self.owned and tid not in self._waiting \
                and here.get("url") in ("", "about:blank") and re.match(r"(?i)https?:", shown) \
                and not self._neo(shown):
            self._start.setdefault(tid, shown)    # stopped on its first page: begin again
        if neo:
            if tid not in self.owned or here in neo:
                self._cut_off(tid)
                return
            # Going back could show the old page of Neo without a request.
            sid = next(s for s, t in self._guards.items() if t == tid)
            mid = self._send("Page.resetNavigationHistory", sid=sid)
            need.add(mid)
            self._guard_asked[mid] = tid
        elif tid in self.owned and any(self._is_local(e.get("url")) for e in entries):
            self._local.add(tid)
            self._forget_local(tid, str(here.get("url") or ""))
        if need:
            return
        if tid in self.owned:
            tab_driven(tid)
        self._arming.pop(tid, None)
        self._stuck.discard(tid)
        if url := self._start.pop(tid, None):
            sid = next(s for s, t in self._guards.items() if t == tid)
            self.going[tid] = url                 # as if the script had sent it there
            self._send("Page.navigate", {"url": url}, sid)
        self._let_on(tid)
        self._release()

    def _let_on(self, tid: str) -> None:
        """The browser holds a new tab until the script lets it go. A person's
        does not wait for that: it goes as soon as it is watched, which is when
        the script could let it go too."""
        for sid in self._kept.pop(tid, ()):
            if tid not in self.owned and sid not in self._gone:
                self._send("Runtime.runIfWaitingForDebugger", sid=sid)

    def _release(self) -> None:
        self._free += self._held
        self._held = []

    def released(self) -> list[dict]:
        """Commands of the script that waited, to be checked now (the pump)."""
        out, self._free = self._free, []
        return out

    def _root(self, tid: str) -> str:
        seen: set[str] = set()
        while tid in self.parent and tid not in seen:
            seen.add(tid)
            tid = self.parent[tid]
        return tid

    def _drop(self, sid: str) -> None:
        """End one of the script's sessions."""
        if sid in self._gone:
            return
        self._gone.add(sid)
        self._send("Target.detachFromTarget", {"sessionId": sid}, self._via.get(sid))

    def _cut_off(self, tid: str, watch: bool = False) -> None:
        """The script loses this tab, with everything it had on it. Our own
        session goes too, unless ``watch``: there is nothing left to guard."""
        self._cut.add(tid)
        self._arming.pop(tid, None)
        self._kept.pop(tid, None)
        self._stuck.discard(tid)
        self._start.pop(tid, None)
        for sid in [s for s, t in self.sessions.items() if self._root(t) == tid]:
            self._drop(sid)
        if not watch:
            self._let_go(tid)
        self._release()

    def _let_go(self, tid: str) -> None:
        """End our own session on this tab. The browser then sends on every
        request held there, so never while a page we took off may still send."""
        if tid in self._stale:
            return
        for sid in [s for s, t in self._guards.items() if t == tid]:
            self._send("Target.detachFromTarget", {"sessionId": sid})

    # The end of the script's connection. The browser sends on what is held on
    # a connection that goes away, and a click can still be on its way into a
    # page that is about to be replaced. So first the clicks and keys are
    # answered for, then the script's sessions end, then every tab is looked at
    # and a page of Neo taken off it, and what that page sent last is refused.
    def hang_up(self) -> None:
        """The script's connection ended (cdp_filter.pump)."""
        self._closing = time.monotonic()
        self._held, self._free = [], []
        for sid, tid in list(self.sessions.items()):
            self._leave(sid, tid)

    def _leave(self, sid: str, tid: str) -> None:
        """What is still to be done is for the script's own tabs. The browser
        would hold a person's new tab all that time, for a script that is gone."""
        if self._root(tid) not in self.owned and tid not in self._browsers:
            self._drop(sid)

    def hung_up(self) -> bool:
        """May the browser's side end now?"""
        now = time.monotonic()
        if self._input and now - (self._closing or now) < INPUT_SECS:
            return False
        if not self._swept:
            self._swept = True
            stuck = {self._root(t) for t in self._input.values()}
            for tid in [t for t in self.owned if self._guard_of(t) and t not in self._ok]:
                self._cut_off(tid, watch=True)
                if tid in stuck:                  # a click nobody can account for
                    self._evict(tid, "")
                else:
                    self._look(tid)
            return False
        if self._looking or self._evicting or self._then or any(self._paused.values()):
            return False
        return all(now - t >= CALM_SECS for t in self._calm.values())

    def give_up(self) -> None:
        """The browser's side ends with work left: a tab that may show Neo is
        on record, so no key card is approved until it is closed."""
        for tid in {*self._looking, *self._evicting, *self._paused, *self._leaky} & self.owned:
            try:
                neo_bound(tid, self.lease_id)
            except Exception:  # noqa: BLE001
                log.warning("browser_broker: tab %s is not on record", tid[:8], exc_info=True)

    def _guard_patterns(self) -> list[dict]:
        names = {"localhost", "*.localhost", "127.*", "0.0.0.0",
                 "[::1]", "[::]", "[::ffff:7f*]"}
        for h in self.neo_hosts:
            try:
                names.add(_in_an_address(h).encode("idna").decode("ascii"))
            except UnicodeError:
                names.add(h)
        # Every kind of request, not only documents: what a page of Neo sends
        # after it came up without asking us still has to pass here.
        return [{"urlPattern": f"*://{who}{n}{dot}{port}/*"}
                for n in sorted(names) for who in ("", "*@") for dot in ("", ".")
                for port in ("", ":*")] + [{"urlPattern": "file:*", "resourceType": "Document"}]

    def _is_local(self, url: Any) -> bool:
        from neo.core import public_urls
        return public_urls.local_address(str(url or ""))

    def _forget_local(self, tid: str, url: str, tries: int = 5) -> None:
        """A script's tab left a file: going back must not show it again.
        The browser can name the new address before the page is really there,
        and then a reset keeps the file. So it counts only once its history,
        asked for afterwards, holds no file."""
        if tid in self._local and url and not self._is_local(url) and (guard := self._guard_of(tid)):
            self._send("Page.resetNavigationHistory", sid=guard)
            self._forgetting[self._send("Page.getNavigationHistory", sid=guard)] = (tid, tries - 1)

    def _forgot(self, tid: str, tries: int, told: dict) -> None:
        """What a tab's history holds, asked after it left a file."""
        res = told.get("result") or {}
        entries, at = res.get("entries") or [], res.get("currentIndex")
        if not entries:
            return
        if not any(self._is_local(e.get("url")) for e in entries):
            self._local.discard(tid)
        elif tries > 0 and isinstance(at, int) and 0 <= at < len(entries):
            self._forget_local(tid, str(entries[at].get("url") or ""), tries)

    def _local_request(self, guard: str, tid: str, rid: Any) -> None:
        """A tab is about to show a file: only if a person uses that tab."""
        ok = tid not in self.owned or tid in self._cut or _person_on(get_tab(tid) or {}, time.time())
        if ok:
            self._send("Fetch.continueRequest", {"requestId": rid}, guard)
            return
        self._send("Fetch.failRequest", {"requestId": rid, "errorReason": "Aborted"}, guard)
        with _locked() as st:
            _event(st, "local_stopped", lease=self.lease_id, tab=tid)

    def _guard_event(self, msg: dict) -> bool:
        """Handle a message of our own sessions. True: it was one."""
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        method = msg.get("method")
        if method == "Target.attachedToTarget":
            tid = str((params.get("targetInfo") or {}).get("targetId") or "")
            # The browser takes commands in order and reports an attach right
            # before it answers the command, so the first one waiting is it.
            first = next((i for i, t in self._attach_q if t == tid), 0)
            if first < _OWN_ID:
                return False
            sid = str(params.get("sessionId") or "")
            self._guards[sid] = tid
            if tid in self._cut:
                self._let_go(tid)
            else:
                self._arm(sid, tid)
            return True
        if method == "Target.detachedFromTarget" and params.get("sessionId") in self._guards:
            tid = self._guards.pop(params["sessionId"])
            self._guarded.discard(tid)
            for d in (self._looking, self._paused, self._evicting):
                d.pop(tid, None)
            self._stale.discard(tid)
            self._cut_off(tid)                    # not watched any more
            return True
        sid = str(msg.get("sessionId") or "")
        if sid not in self._guards:
            return False
        if method == "Fetch.requestPaused":
            self._neo_request(sid, self._guards[sid], params)
        elif method == "Network.requestWillBeSent":
            self._guard_saw_request(self._guards[sid], params)
        elif method == "Page.frameNavigated":     # asked for in _evicted
            f = params.get("frame") if isinstance(params.get("frame"), dict) else {}
            tid = self._guards[sid]
            if tid in self._stale and tid in self._ok and f.get("id") == tid \
                    and self._neo(f.get("url")) == "neo":
                self._stale.discard(tid)          # the page a person asked for is there
                self._let_go(tid)
        return True

    # The browser can also show a page of Neo without a request we could hold
    # back: it fetched the page beforehand because a page asked for that
    # (speculation rules), and no command can stop or hold that fetch. So:
    # the script loses the tab when such a fetch begins; code of the script
    # looks where it runs before it runs (_only_off_neo); what it reads is
    # handed over only after the browser said where the tab is (_park); our
    # session stays on the tab, so what the page sends is still held back; and
    # the page is taken off the tab (_evict). Neo itself refuses such fetches.
    def _guard_saw_request(self, tid: str, params: dict) -> None:
        r = params.get("request") if isinstance(params.get("request"), dict) else {}
        h = {str(k).lower(): str(v).lower() for k, v in (r.get("headers") or {}).items()}
        early = params.get("type") == "Prefetch" or any(
            w in h.get(k, "") for k in ("sec-purpose", "purpose") for w in ("prefetch", "prerender"))
        if early and self._neo(r.get("url")) == "neo":
            if tid in self.owned:
                self._leak(tid)
            else:
                self._cut_off(tid)
        elif params.get("type") != "Document" and tid in self.owned and tid not in self._ok \
                and self._neo(params.get("documentURL")) == "neo":
            self._leak(tid)

    def _leak(self, tid: str, sure: bool = True) -> None:
        """This tab shows Neo, or can at any moment, and nobody let it. Not
        ``sure``: its address says so, which can also be a person's new address
        that has not loaded yet."""
        if sure:
            self._leaky.add(tid)
        if tid not in self._cut:
            self._cut_off(tid, watch=True)
        self._look(tid)

    def _guard_of(self, tid: str) -> str | None:
        return next((s for s, t in self._guards.items() if t == tid), None)

    def _look(self, tid: str) -> None:
        """Ask the browser what this tab shows now."""
        if (guard := self._guard_of(tid)) and tid not in self._looking \
                and tid not in self._evicting:
            self._looking[tid] = self._send("Page.getNavigationHistory", sid=guard)

    def _looked(self, tid: str, msg: dict) -> None:
        self._looking.pop(tid, None)
        res = msg.get("result") or {}
        entries, at = res.get("entries") or [], res.get("currentIndex")
        here = entries[at] if isinstance(at, int) and 0 <= at < len(entries) else {}
        if self._neo(here.get("url")) == "neo" and tid not in self._ok:
            self._leaky.add(tid)
            self._evict(tid, str(here["url"]))
        elif msg.get("error"):
            self._leaky.add(tid)
        guard = self._guard_of(tid)
        for p in self._paused.pop(tid, []):
            if guard:
                self._neo_request(guard, tid, p)

    def _evict(self, tid: str, url: str) -> None:
        """Take a page of Neo that nobody let in off the tab. A person who
        uses the tab gets it back at once, loaded anew."""
        guard = self._guard_of(tid)
        if not guard or tid in self._evicting:
            return
        now, t = time.time(), get_tab(tid) or {}
        person = _person_on(t, now) or _person_on(get_tab(str(t.get("opener") or "")) or {}, now)
        self._evicting[tid] = (self._send("Page.navigate", {"url": "about:blank"}, guard),
                               url if person else "")
        with _locked() as st:
            _event(st, "neo_stopped", lease=self.lease_id, tab=tid)

    def _evicted(self, tid: str, msg: dict) -> None:
        _, url = self._evicting.pop(tid)
        guard = self._guard_of(tid)
        self._calm[tid] = time.monotonic()
        if msg.get("error") or (msg.get("result") or {}).get("errorText") or not guard:
            if self._closing is not None:
                self._look(tid)
            return                                # still there: ours stays on it (tick)
        self._leaky.discard(tid)
        # What the page sent last can still arrive, so ours stays on the tab,
        # and nothing is written to Neo from it before a new page of Neo is up.
        self._stale.add(tid)
        self._send("Page.enable", sid=guard)
        if url:
            try:
                neo_bound(tid, self.lease_id)
                self._ok.add(tid)
                self._send("Page.navigate", {"url": url}, guard)
            except Exception:  # noqa: BLE001 — not on record: it does not load
                log.warning("browser_broker: a tab bound for Neo is not on record", exc_info=True)
        else:                                     # going back would show it again
            self._send("Page.resetNavigationHistory", sid=guard)

    def _park(self, msg: dict) -> None:
        """An answer or report with a page's content: to the script only once
        the browser, asked after it, says that the tab is not on Neo."""
        sid = str(msg.get("sessionId") or "")
        tid = self._root(self.sessions.get(sid, ""))
        guard = None if sid in self._gone or tid in self._cut else self._guard_of(tid)
        if self.on_privileged(self.sessions.get(sid)):
            if "id" in msg:
                self._in.append(refusal_frame(msg, _PRIVILEGED))
        elif guard:
            self._parked[self._send("Page.getNavigationHistory", sid=guard)] = (tid, msg)
        elif "id" in msg:
            self._in.append(refusal_frame(msg, _ON_NEO))

    def _unpark(self, tid: str, msg: dict, told: dict) -> None:
        from neo.core import public_urls
        urls = [e.get("url") for e in (told.get("result") or {}).get("entries") or ()]
        neo = any(self._neo(u) == "neo" for u in urls)
        local = any(self._is_local(u) for u in urls)
        at = (told.get("result") or {}).get("currentIndex")
        here = urls[at] if isinstance(at, int) and 0 <= at < len(urls) else ""
        if not neo and not local and (public_urls.privileged_page(here) or self.on_privileged(tid)):
            if "id" in msg:
                self._in.append(refusal_frame(msg, _PRIVILEGED))
            return
        if neo and tid in self.owned:
            self._leak(tid, sure=False)
        if urls and not neo and not local and tid not in self._cut:
            self._in.append(msg)
        elif "id" in msg:
            self._in.append(refusal_frame(msg, _LOCAL if local and not neo else _ON_NEO))
        if local and tid not in {t for t, _ in self._forgetting.values()}:
            self._forgot(tid, 5, told)            # out of tries: begin again

    def _neo_request(self, guard: str, tid: str, params: dict) -> None:
        rid = params.get("requestId")
        if self._is_local((params.get("request") or {}).get("url")):
            self._local_request(guard, tid, rid)
            return
        if self._neo((params.get("request") or {}).get("url")) != "neo":
            self._send("Fetch.continueRequest", {"requestId": rid}, guard)
            return
        if tid in self._looking:                  # first: where is this tab?
            self._paused.setdefault(tid, []).append(params)
            return
        t, mine = get_tab(tid) or {}, tid in self.owned
        was_cut = tid in self._cut and tid not in self._leaky and (
            self._closing is None or tid in self._ok)
        r = params.get("request") or {}
        h = {str(k).lower(): str(v) for k, v in (r.get("headers") or {}).items()}
        source = [h[k] for k in ("origin", "referer") if h.get(k) and h[k] != "null"]
        ours = mine and tid not in self._ok and any(self._neo(u) == "neo" for u in source)
        page = params.get("resourceType", "Document") == "Document"
        writes = str(r.get("method")).upper() not in ("GET", "HEAD", "OPTIONS")
        if tid in self._evicting or ours or (writes and tid in self._stale) or (not page and mine and tid not in self._ok and (
                tid in self._leaky or not source and writes)):
            self._calm[tid] = time.monotonic()
            self._send("Fetch.failRequest", {"requestId": rid, "errorReason": "Aborted"}, guard)
            if ours:                              # sent by a page of Neo nobody let in
                self._leak(tid)
            return
        if not page:                              # a picture of Neo's in an app's page
            self._send("Fetch.continueRequest", {"requestId": rid}, guard)
            return
        ok = not mine or was_cut or (
            params.get("frameId") == tid and _person_on(t, time.time()))
        if ok:
            self._leaky.discard(tid)
            self._cut_off(tid, watch=True)
            try:
                if mine or _by_script(t) or t.get("driven"):
                    neo_bound(tid, self.lease_id)
            except Exception:  # noqa: BLE001 — not on record: it does not load
                log.warning("browser_broker: a tab bound for Neo is not on record", exc_info=True)
                ok = False
            if ok:
                self._ok.add(tid)
        busy = any(self._guards.get(g) == tid for g, _ in self._then.values())
        if ok and mine and not (was_cut and not busy):
            # The script may have commands waiting in the page, and a page of the
            # same site can take over its process. The browser answers nothing
            # for a page on its way, so: stop, wait for them to end, go again.
            self._send("Fetch.failRequest", {"requestId": rid, "errorReason": "Aborted"}, guard)
            if not busy:
                r = params["request"]
                to = str(r.get("url")) + str(r.get("urlFragment") or "")
                self._then[self._send("Runtime.evaluate", {"expression": "0"}, guard)] = (
                    guard, to if str(r.get("method")).upper() == "GET" else "")
        elif not ok:                              # the tab stays on the page it was on
            self._send("Fetch.failRequest", {"requestId": rid, "errorReason": "Aborted"}, guard)
            with _locked() as st:
                _event(st, "neo_stopped", lease=self.lease_id, tab=tid)
        else:
            self._send("Fetch.continueRequest", {"requestId": rid}, guard)
            self._let_go(tid)

    # client -> browser
    def check(self, msg: dict) -> str | dict | bool | None:
        """None: send it. A string: refused, and why. A dict: send this
        instead. False: not now, it comes back through :meth:`released`."""
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        sid = msg.get("sessionId")
        target = self.sessions.get(sid) if sid else None
        if method.startswith("Target.") and params.get("targetId"):
            target = str(params["targetId"])
        # Not well formed: never held, never read further.
        why = _malformed(msg)
        if not why and sid and target and self._root(target) in self._stuck:
            return self._no_watch()
        if not why and sid and target and self._root(target) in self._arming:
            self._held.append(msg)
            return False
        why = (why or self._lost(target, sid) or self._verdict(method, params, target, sid)
               or self._neo_verdict(msg, method, params, target, sid)
               or self._local_verdict(method, params, target, str(sid or "")))
        if why:
            self.refusals.append({"method": method, "target": target, "why": why})
            try:
                with _locked() as st:
                    _event(st, "cdp_refused", lease=self.lease_id, method=method,
                           target=target, why=why[:200])
            except Exception:  # noqa: BLE001
                pass
        elif method == "Target.createTarget" and isinstance(msg.get("id"), int):
            self.pending_create.add(int(msg["id"]))
            url = str(params.get("url") or "")
            if url and not re.match(r"(?i)about:blank$", url):
                # Opened empty, and sent there once its requests are watched.
                self._creating[int(msg["id"])] = url
                return {**msg, "params": {**params, "url": "about:blank"}}
        elif method == "Target.attachToTarget" and isinstance(msg.get("id"), int):
            self._attach_q.append((int(msg["id"]), str(params.get("targetId") or "")))
        elif method == "Page.enable" and target:
            if target not in self.watched.values():
                self.placed.discard(target)       # it may have moved while nobody listened
            self.watched[str(sid)] = target
        elif method == "Page.navigate" and target:
            self.going[target] = str(params.get("url") or "")
        if why:
            return why
        if method == "Target.setDiscoverTargets" and not sid:
            # Ours stays on. Off and on again, so a script that asks for the
            # reports also gets the list of targets that comes first.
            self._discovery = bool(params.get("discover"))
            self._send(method, {"discover": True})
            return {**msg, "params": {"discover": False}}
        if sid and (method == "Page.enable" or method in ACTING_METHODS):
            self._watch(str(sid), enable=method != "Page.enable")
        if method in _DECIDES:                    # the browser can use this id again
            self._told.discard(self._request_key(method, sid, params.get("requestId")))
        if sid and method in _READS and isinstance(msg.get("id"), int):
            self._reads.add((str(sid), msg["id"]))
        if sid and method.startswith("Input.") and isinstance(msg.get("id"), int):
            self._input[str(sid), msg["id"]] = str(target or "")
        safe = _only_off_neo(method, params, self.neo_hosts)
        return {**msg, "params": safe} if safe != params else None

    def _lost(self, target: str | None, sid: Any) -> Optional[str]:
        """A tab that shows Neo, or once did while this script was connected,
        gets nothing from it: not even a close."""
        if sid in self._guards:
            return "that session is not this script's"
        if sid and (sid in self._gone or sid not in self.sessions):
            return "that session has ended"
        top = self._root(target) if target else None
        if top and (top in self._cut or self._neo(self.frames.get(top, {}).get(top)) == "neo"):
            return _ON_NEO
        return None

    def on_neo(self, target: str | None) -> bool:
        """Does the tab this target belongs to show Neo anywhere?"""
        if not target:
            return False
        top = self._root(target)
        return any(self._neo(u) == "neo" for t, fr in self.frames.items()
                   if self._root(t) == top for u in fr.values())

    def on_local(self, target: str | None) -> bool:
        """Does the tab this target belongs to show a file anywhere?"""
        top = self._root(target) if target else None
        return bool(top) and any(self._is_local(u) for t, fr in self.frames.items()
                                 if self._root(t) == top for u in fr.values())

    def on_privileged(self, target: str | None) -> bool:
        """Is this target, or the tab it is in, a page of the browser or of an
        extension? Not when an extension only put a frame into a site's page."""
        from neo.core import public_urls
        return bool(target) and any(public_urls.privileged_page(self.frames.get(t, {}).get(t) or "")
                                    for t in {target, self._root(target)})

    def _given(self, path: Any) -> bool:
        """Is this one of the run's own files? Nothing else on the computer
        was handed to the script. The file is opened on the person's computer,
        not here: a Windows one takes a backslash for a slash, and works out
        ``..`` from the text alone, whatever links there are here. So neither
        is taken."""
        if re.search(r"\\|(?:^|/)\.\.(?:/|$)", str(path)):
            return False
        try:
            return bool(self.files_dir) and Path(str(path)).resolve().is_relative_to(
                Path(self.files_dir).resolve())
        except (OSError, ValueError, RuntimeError):
            return False

    def _local_verdict(self, method: str, params: dict, target: str | None,
                       sid: str) -> Optional[str]:
        urls = [params.get(n) for n in ("url", "origin", "storageKey")]
        if any(self._is_local(u) for u in urls + list(params.get("urls") or ())):
            return f"{method}: {_LOCAL}"
        data = params.get("data") if isinstance(params.get("data"), dict) else {}
        files = {"DOM.setFileInputFiles": params.get("files"),
                 "Input.dispatchDragEvent": data.get("files")}.get(method) or ()
        if not all(self._given(f) for f in ([files] if isinstance(files, str) else files)):
            return f"{method}: only a file given to this run may be uploaded by its path"
        if method in ("Browser.setDownloadBehavior", "Page.setDownloadBehavior"):
            to = str(params.get("downloadPath") or "")
            if to and not self._given(to) and not _PLAYWRIGHTS_OWN.fullmatch(to):
                return f"{method}: a script may not choose a folder on the computer"
        rid = str(params.get("requestId") or "")
        if rid and method != "Fetch.failRequest" and self.local_requests & {
                (sid, rid), (self._root(target or ""), rid)}:
            # As for Neo: it goes on untouched or is dropped, nothing else.
            if method != "Fetch.continueRequest" or set(params) - {"requestId", "interceptResponse"}:
                return f"{method}: {_LOCAL}"
        if self.on_local(target) and self._touches(method) and not self._leaves(method, params):
            return f"{method}: {_LOCAL}"
        if self.on_privileged(target) and self._touches(method) and not self._leaves(method, params):
            return f"{method}: {_PRIVILEGED}"
        return None

    @staticmethod
    def _leaves(method: str, params: dict) -> bool:
        return method in ("Page.close", "Target.closeTarget") or (
            method == "Page.navigate"
            and bool(re.match(r"(?i)https?:|about:blank$", str(params.get("url") or ""))))

    @staticmethod
    def _touches(method: str) -> bool:
        """Does it act on a page or read it?"""
        domain, _, verb = method.partition(".")
        return method in ACTING_METHODS or method in _NEO_METHODS or (
            domain in _NEO_DOMAINS and verb not in ("enable", "disable"))

    def _neo_verdict(self, msg: dict, method: str, params: dict, target: str | None,
                     sid: str | None) -> Optional[str]:
        no = "a script may not open, read or act on Neo's own pages"
        if isinstance(msg.get("id"), int) and msg["id"] >= _OWN_ID:
            return "that command id is reserved"
        if sid in self._guards or params.get("sessionId") in self._guards:
            return "that session is not this script's"
        if method == "Page.disable":
            return "Page.disable is refused: the broker follows where a tab goes"
        if method in ("Page.navigate", "Target.createTarget"):
            kind = self._neo(params.get("url"))
            if kind:
                return no if kind == "neo" else "that address cannot be read"
            if re.match(r"(?i)[\x00-\x20]*j\s*a\s*v\s*a\s*s\s*c\s*r\s*i\s*p\s*t\s*:",
                        str(params.get("url") or "")):
                return f"{method}: a script address runs in whatever page is there"
            from neo.core import public_urls
            if public_urls.browser_own_address(params.get("url")):
                return (f"{method}: a script may not open the browser's own internal "
                        "pages (they show the person's history and Neo's data)")
        if method.startswith("Debugger.setBreakpoint") and params.get("condition"):
            return f"{method}: a condition runs in whatever page is there"
        for name in ("url", "origin", "storageKey"):
            if self._neo(params.get(name)):       # an unreadable one too
                return f"{method}: {no}"
        if method == "Network.getCookies" and any(self._neo(u) for u in params.get("urls") or ()):
            return f"{method}: {no}"
        if method in ("Network.setCookie", "Network.deleteCookies", "Network.setCookies",
                      "Storage.setCookies"):
            if any(_cookie_for_neo(c, self.neo_hosts)
                   for c in (params, *(params.get("cookies") or ()))):
                return f"{method}: {no}"
        if method == "Network.setExtraHTTPHeaders" and any(
                str(h).strip().lower() in ("origin", "referer", "sec-purpose", "purpose", "x-purpose", "x-moz")
                or str(h).strip().lower().startswith("sec-fetch-") for h in params.get("headers") or ()):
            return f"{method}: a script may not say where its requests come from or what for"
        if method == "Fetch.enable" and (not sid or target in self._browsers):
            # It would hold back every tab's requests, a person's own too.
            return "Fetch.enable is for one page, not for the whole browser"
        if method.startswith(_TRAFFIC) and params.get("requestId"):
            # Only a request the script was told of: none to Neo is among them,
            # and the ids are easy to guess.
            if self._request_key(method, sid, params["requestId"]) not in self._told:
                return f"{method}: this script knows of no such request"
        if self.on_neo(target):
            if self._leaves(method, params):
                return None                       # leaving is fine
            if self._touches(method):
                return f"{method}: {no}"
        return None

    def _ask(self, name: str) -> Optional[str]:
        if self.on_send_site is None:
            return None
        if name not in self._site_said:
            self._site_said[name] = self.on_send_site(name)
        return self._site_said[name]

    def _site_no(self, method: str, params: dict, target: str, sid: str | None) -> Optional[str]:
        """Why this act must wait for a yes: the tab is on a send site, or its
        address is not known."""
        if self.on_send_site is None:
            return None
        from neo.domain import browser_rule
        urls = [self.urls.get(target) if target in self.placed
                and target in self.watched.values() else None]
        if self.going.get(target):
            urls.append(self.going[target])
        if method.startswith("Fetch."):
            urls.append(self.paused.pop((sid, str(params.get("requestId"))), None))
            if params.get("url"):
                urls.append(str(params["url"]))
        for url in urls:
            name = browser_rule.site(url) if url else "a page Neo does not know"
            if name == browser_rule.SELF:
                return browser_rule.SELF_NO
            why = self._ask(name) if name else None
            if why:
                return why
        return None

    def _verdict(self, method: str, params: dict, target: str | None,
                 sid: str | None) -> Optional[str]:
        # Extensions.*: reads and writes what a person's extensions keep.
        if method in NEVER_METHODS or method.startswith("Extensions."):
            return f"{method} is never sent by a leased browser script"
        if method.startswith("Emulation."):
            return None
        if method not in SETUP_METHODS | OWN_TAB_METHODS | ACTING_METHODS:
            return f"{method} is not a command a leased browser script may send"
        if method == "Page.addScriptToEvaluateOnNewDocument":
            # It runs on every later page of the tab, whatever site that is.
            return None if _known_init(params.get("source")) else self._ask("every page of the tab")
        if method == "Browser.setWindowBounds":
            state = str(((params.get("bounds") or {}).get("windowState")) or "")
            if state == "minimized":
                return ("minimizing a window is refused: every page a lease opens "
                        "is shown in the pane, never hidden")
            return None
        if method == "Target.createTarget":
            if self.device_id and self._live_owned() >= self.max_tabs:
                return (f"this lease already has {self._live_owned()} tabs open on the "
                        f"device (cap {self.max_tabs}); close one first")
            return None
        if method in SETUP_METHODS:
            return None
        if target is None and sid is not None:
            return f"{method} on a session Neo does not know is refused"
        if target is None:
            # A browser-level command without a target (e.g. Input.* without a
            # session) can only be aimed at the focused page: refuse it.
            if sid is None and method.split(".")[0] in ("Input", "Page", "DOM", "Runtime"):
                return f"{method} with no target session is refused"
            return None
        if target not in self.owned:
            return (f"{method} on tab {target[:8]} is refused: that tab is not this "
                    f"thread's (it is a human's own tab, or another thread's)")
        if method == "Page.navigate" and str(params.get("url") or "").strip().lower()\
                .startswith("javascript:"):
            return "Page.navigate is refused: that address is a script, not a page"
        if method in ACTING_METHODS and method not in PASSIVE_METHODS:
            why = self._site_no(method, params, target, sid)
            if why:
                return why
        if method == "Page.reload":
            return protected_act(target, "reload")
        if method == "Page.navigate":
            return protected_act(target, "navigate", str(params.get("url") or ""))
        if method in ("Page.close", "Target.closeTarget"):
            return protected_act(target, "close")
        return None

    def _live_owned(self) -> int:
        return len(self.owned)

    # browser -> client
    def observe(self, msg: dict) -> Optional[bool]:
        """Learn from a browser message. False: it is ours, not the script's."""
        mid = msg.get("id")
        if isinstance(mid, int):
            self._input.pop((str(msg.get("sessionId") or ""), mid), None)
        elif msg.get("method") == "Target.detachedFromTarget":
            gone = str((msg.get("params") or {}).get("sessionId") or "")
            for k in [k for k in self._input if k[0] == gone]:  # never answered now
                self._calm[self._root(self._input.pop(k))] = time.monotonic()
        if isinstance(mid, int) and self._attach_q:
            self._attach_q = [(i, t) for i, t in self._attach_q if i != mid]
        if isinstance(mid, int) and mid >= _OWN_ID:
            if tid := self._guard_asked.pop(mid, None):
                self._armed(tid, msg)
            if parked := self._parked.pop(mid, None):
                self._unpark(*parked, msg)
            if asked := self._forgetting.pop(mid, None):
                self._forgot(*asked, msg)
            for tid in [t for t, i in self._looking.items() if i == mid]:
                self._looked(tid, msg)
            for tid in [t for t, (i, _) in self._evicting.items() if i == mid]:
                self._evicted(tid, msg)
            if then := self._then.pop(mid, None):
                if then[1]:                       # a form is for the person to send again
                    self._send("Page.navigate", {"url": then[1]}, then[0])
                if gone := self._guards.get(then[0]):
                    self._let_go(gone)
            tid = self._asked.pop(mid, None)
            tree = (msg.get("result") or {}).get("frameTree") if tid else None
            stack = [tree] if isinstance(tree, dict) else []
            while stack:
                n = stack.pop()
                f = n.get("frame") or {}
                self.frames.setdefault(str(tid), {})[str(f.get("id") or tid)] = str(f.get("url") or "")
                stack += [c for c in n.get("childFrames") or () if isinstance(c, dict)]
            if tid:
                self._saw(tid)
            return False
        if self._guard_event(msg):
            return False
        method = str(msg.get("method") or "")
        p = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        try:
            self._track(msg)
            self._observe(msg)
        except Exception:
            if method != "Target.attachedToTarget":
                raise
            log.warning("browser_broker: a tab could not be put on watch", exc_info=True)
            tid = str((p.get("targetInfo") or {}).get("targetId") or "")
            self.sessions[str(p.get("sessionId") or "")] = tid
            self._cut_off(tid)                    # not watched, so not driven
        if method == "Target.attachedToTarget" and self._lost(
                self.sessions.get(str(p.get("sessionId") or "")), None):
            self._quiet.add(str(p["sessionId"]))  # the script is not told of it
            self._drop(str(p["sessionId"]))
            return False
        if method == "Target.detachedFromTarget" and p.get("sessionId") in self._quiet:
            return False
        if self._via_gone(msg):
            return False
        # Downloads are reported for the whole browser, a person's too: the name of
        # a file of Neo's, and an address that may open it without signing in.
        if method in ("Browser.downloadWillBegin", "Page.downloadWillBegin") and (
                self._neo(p.get("url")) or any(self.on_neo(t) for t, fr in list(self.frames.items())
                                               if p.get("frameId") in fr)):
            self.neo_downloads.add(str(p.get("guid")))
        if ".download" in str(method) and str(p.get("guid")) in self.neo_downloads:
            return False
        k = (str(msg.get("sessionId") or ""), mid)
        if method in _SAID and (self.on_local(self.sessions.get(k[0]))
                                or self.on_privileged(self.sessions.get(k[0]))):
            return False
        if k in self._reads or (k[0] in self.sessions and (
                method in _READ_EVENTS or method.startswith(_READ_EVENT_DOMAINS))):
            self._reads.discard(k)
            self._park(msg)
            return False
        if not self._discovery and not msg.get("sessionId") and method in (
                "Target.targetCreated", "Target.targetInfoChanged",
                "Target.targetDestroyed", "Target.targetCrashed"):
            return False
        if method.startswith(_TRAFFIC):
            return self._traffic(msg)
        return self._without_neo(msg)

    def _via_gone(self, msg: dict) -> bool:
        """A late report from a session the script has lost."""
        return bool(msg.get("sessionId") in self._gone and "id" not in msg)

    def _request_key(self, method: str, sid: Any, rid: Any) -> tuple[str, str]:
        """A Fetch id is one session's; a Network id is the same for every
        session on the tab, and its frames' and workers'."""
        sid = str(sid or "")
        return (sid if method.startswith("Fetch.") else
                self._root(self.sessions.get(sid, "")), str(rid))

    # A script can cause a request to Neo from any page, and the browser reports
    # requests in many ways. These carry the session cookie, what is sent to Neo
    # and what it answers, and arrive for every tab, also a person's. So not a
    # list of the reports that do, but: a report goes to the script only when it,
    # or one before it, says where its request goes, and nothing in it is Neo's.
    # One that comes before that is known waits for it. A request to Neo that the
    # browser holds for the script's answer is answered here.
    def _traffic(self, msg: dict) -> Optional[bool]:
        """A report about a request. False: not for the script (now)."""
        method = str(msg["method"])
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        sid = str(msg.get("sessionId") or "")
        urls, ids = [], []
        stack: list[Any] = [params]
        while stack:
            for name, v in stack.pop().items():
                if name == "requestId" and v:
                    ids.append(self._request_key(method, sid, v))
                elif isinstance(v, str) and v and _ADDRESS.search(name):
                    urls.append("https://" + v.lstrip(".") if name.lower() == "domain" else v)
                elif name not in _NOT_AN_ADDRESS:
                    stack += [x for x in (v if isinstance(v, list) else [v]) if isinstance(x, dict)]
        to = [d["url"] for d in (params.get("request"), params.get("response"),
                                 params.get("redirectResponse"), params)
              if isinstance(d, dict) and d.get("url")]
        extra = method == "Network.requestWillBeSentExtraInfo"
        if extra:                                 # names no address but the host
            h = {str(k).lower(): str(v) for k, v in (params.get("headers") or {}).items()}
            to = ["https://" + h[k] for k in (":authority", "host") if h.get(k)]
            urls += to
        neo = any(self._neo(u) for u in to)           # an unreadable one too
        # A report can name Neo and its request go elsewhere: one to a site next to
        # Neo's lists the cookies of Neo that did not go with it.
        if neo or any(self._neo(u) for u in urls) or self.neo_requests.intersection(ids) \
                or self.on_neo(self.sessions.get(sid)):
            if method in ("Fetch.requestPaused", "Fetch.authRequired"):
                self._answer_paused(method, sid, params, neo)
            elif neo:                             # every later report of it as well
                self.neo_requests.update(ids)
                self._told.difference_update(ids)
            return False
        if to:
            self._told.update(ids)
            self._in += [m for k, m in self._unsure if k in ids]
            self._unsure = [(k, m) for k, m in self._unsure if k not in ids]
        elif extra or not self._told.issuperset(ids):
            self._unsure = [*self._unsure, *((k, msg) for k in ids[:1])][-_UNSURE_MAX:]
            return False
        return None

    def _answer_paused(self, method: str, sid: str, params: dict, neo: bool) -> None:
        """The browser holds a request for the script's answer, and the script
        does not hear of it. In a script's own tab a request to Neo is dropped;
        a page of Neo goes on to our own session, which knows if a person asked
        for it. A person's own tab goes on as if no script were there."""
        tid = self.sessions.get(sid, "")
        mine = neo and (not tid or self._root(tid) in self.owned)
        asked = params.get("resourceType") == "Document" and self._guard_of(tid) \
            and "responseStatusCode" not in params and "responseErrorReason" not in params
        what = {"requestId": params.get("requestId")}
        if method == "Fetch.authRequired":
            self._send("Fetch.continueWithAuth", {**what, "authChallengeResponse": {
                "response": "CancelAuth" if mine else "Default"}}, sid)
        elif mine and not asked:
            self._send("Fetch.failRequest", {**what, "errorReason": "Aborted"}, sid)
        else:
            self._send("Fetch.continueRequest", what, sid)

    def _without_neo(self, msg: dict) -> Optional[bool]:
        """The browser's list of tabs, and what it says of one: that a tab is
        there, but not which page of Neo it shows."""
        told = msg.get("result") if "id" in msg else (
            msg.get("params") if str(msg.get("method")).startswith("Target.") else None)
        if not isinstance(told, dict):
            return None
        many, one = told.get("targetInfos"), told.get("targetInfo")
        infos = [i for i in [one, *(many if isinstance(many, list) else ())] if isinstance(i, dict)]
        hide = []
        for i in infos:
            tid, title = str(i.get("targetId") or ""), str(i.get("title") or "")
            if self._neo(i.get("url")):
                self.neo_titles[tid] = title
                hide.append(i)
            elif title and self.neo_titles.get(tid) == title:
                hide.append(i)                    # the new address, still the old title
            else:
                self.neo_titles.pop(tid, None)
        if not hide:
            return None
        for i in hide:
            i.update(title="", **({"url": ""} if self._neo(i.get("url")) else {}))
        self._in.append(msg)
        return False

    def _track(self, msg: dict) -> None:
        """Where every frame of every tab is now."""
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        info = params.get("targetInfo") if isinstance(params.get("targetInfo"), dict) else {}
        sid = str(msg.get("sessionId") or "")
        tid = str(info.get("targetId") or "")
        if tid and method in ("Target.attachedToTarget", "Target.targetCreated",
                              "Target.targetInfoChanged"):
            up = self.sessions.get(sid)
            if method == "Target.attachedToTarget":
                self._via[str(params.get("sessionId") or "")] = sid or None
                if up and up != tid and info.get("type") not in ("page", "browser") \
                        and up not in self._browsers:
                    self.parent[tid] = up
                if info.get("type") in ("browser", "tab"):
                    self._browsers.add(tid)
            # A page's main frame has the page's own id.
            self._frame(tid, tid, str(info.get("url") or ""))
        elif method == "Page.frameNavigated" and sid in self.sessions:
            f = params.get("frame") if isinstance(params.get("frame"), dict) else {}
            tid, frame = self.sessions[sid], str(f.get("id") or "")
            if frame == tid:                      # a new page: its old frames are gone
                self.frames.pop(tid, None)
            self._frame(tid, frame, str(f.get("url") or ""))
        elif method == "Page.frameDetached" and sid in self.sessions:
            self.frames.get(self.sessions[sid], {}).pop(str(params.get("frameId") or ""), None)
        elif method in ("Network.requestWillBeSent", "Fetch.requestPaused"):
            r = params.get("request") if isinstance(params.get("request"), dict) else {}
            k = (sid, str(params.get("requestId") or ""))
            if self._is_local(r.get("url")):
                # Any session on the tab can ask for the answer by a Network id.
                self.local_requests.add(k if str(method).startswith("Fetch.") else (
                    self._root(self.sessions.get(sid, "")), k[1]))
            elif method == "Fetch.requestPaused":
                self.local_requests.discard(k)
        elif method == "Target.detachedFromTarget":
            gone = self.sessions.get(str(params.get("sessionId") or ""))
            self._watched.discard(str(params.get("sessionId") or ""))
            if gone in self.parent:               # a frame's or worker's target
                self.parent.pop(gone, None)
                self.frames.pop(gone, None)
        elif method == "Target.targetDestroyed":
            self.frames.pop(str(params.get("targetId") or ""), None)
            self.parent.pop(str(params.get("targetId") or ""), None)

    def _frame(self, tid: str, frame: str, url: str) -> None:
        self.frames.setdefault(tid, {})[frame or tid] = url
        self._saw(tid)

    def _saw(self, tid: str) -> None:
        """Where a tab is now. One that shows Neo is cut off from the script,
        however it got there, and on record if a script opened or drove it.
        It is never closed here: a person may have taken it there."""
        url = str(self.frames.get(tid, {}).get(tid) or "")
        if tid in self.owned and self._is_local(url):
            self._local.add(tid)
        self._forget_local(tid, url)
        if self._neo(url) != "neo":
            if tid in self._shown:
                self._shown.discard(tid)
                update_tab(tid, url=url, active=False, neo_hosts=self.neo_hosts)
            return
        if tid not in self._cut and tid not in self.parent:
            if tid in self.owned and tid in self._guarded and tid not in self._arming:
                self._leak(tid, sure=False)       # nobody let it in: see what it shows
            else:
                self._cut_off(tid)
        elif tid in self._leaky:
            self._look(tid)
        if tid not in self._shown and get_tab(tid):
            self._shown.add(tid)
            update_tab(tid, url=url, active=False, neo_hosts=self.neo_hosts)

    def _observe(self, msg: dict) -> None:
        mid = msg.get("id")
        if isinstance(mid, int) and mid in self.pending_create:
            self.pending_create.discard(mid)
            tid = ((msg.get("result") or {}).get("targetId"))
            if tid:
                self._own(str(tid), "", popup=False)
                if url := self._creating.pop(mid, None):
                    self._start[str(tid)] = url
                    if str(tid) in self._guarded and str(tid) not in self._arming:
                        self.going[str(tid)] = url
                        self._send("Page.navigate", {"url": self._start.pop(str(tid))}, next(
                            (s for s, t in self._guards.items() if t == str(tid)), None))
                self._guard(str(tid))
            self._creating.pop(mid, None)
            return
        method = msg.get("method")
        if method is None:
            tree = (msg.get("result") or {}).get("frameTree") if isinstance(msg.get("result"), dict) else None
            frame = tree.get("frame") if isinstance(tree, dict) else None
            if isinstance(frame, dict):
                self._landed(msg.get("sessionId"), frame, moved=False)
            return
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "Fetch.requestPaused":
            self.paused[(msg.get("sessionId"), str(params.get("requestId")))] = \
                str((params.get("request") or {}).get("url") or "")
            return
        info = params.get("targetInfo") if isinstance(params.get("targetInfo"), dict) else {}
        if method == "Target.attachedToTarget":
            sid, tid = params.get("sessionId"), info.get("targetId")
            if sid and tid:
                self.sessions[str(sid)] = str(tid)
                if info.get("openerId") in self.owned and info.get("type") == "page":
                    self._popup(info)
                if self._closing is not None:
                    self._leave(str(sid), str(tid))
                if info.get("type") in ("page", "webview", "background_page"):
                    waiting = bool(params.get("waitingForDebugger"))
                    self._guard(str(tid), waiting=waiting)
                    if waiting and tid not in self.owned and tid not in self._cut:
                        self._kept.setdefault(str(tid), []).append(str(sid))
                        if tid not in self._arming:   # watched already
                            self._let_on(str(tid))
        elif method == "Page.frameNavigated" and msg.get("sessionId"):
            # Playwright never turns on target discovery, so targetInfoChanged
            # may not arrive: the main frame's navigation on the tab's own
            # session is where an owned tab's URL comes from.
            self._landed(msg["sessionId"], params.get("frame"))
        elif method == "Page.navigatedWithinDocument" and msg.get("sessionId"):
            if params.get("frameId") == self.sessions.get(str(msg["sessionId"])):
                self._landed(msg["sessionId"], {"url": params.get("url")})
        elif method == "Target.detachedFromTarget":
            self.sessions.pop(str(params.get("sessionId") or ""), None)
            self.watched.pop(str(params.get("sessionId") or ""), None)
        elif method in ("Target.targetCreated", "Target.targetInfoChanged"):
            tid = str(info.get("targetId") or "")
            if not tid or info.get("type") != "page":
                return
            if tid not in self.owned and info.get("openerId") in self.owned:
                self._popup(info)
            elif tid in self.owned:
                url = str(info.get("url") or "")
                if url and self.urls.get(tid) != url:
                    self.urls[tid] = url
                    update_tab(tid, url=url, title=str(info.get("title") or ""),
                               neo_hosts=self.neo_hosts)
        elif method == "Target.targetDestroyed":
            tid = str(params.get("targetId") or "")
            if tid in self.owned or tid in self._shown or tid in self._cut:
                self.owned.discard(tid)
                self.urls.pop(tid, None)
                self._shown.discard(tid)
                tab_closed(tid, "destroyed")

    def _landed(self, sid: Any, frame: Any, moved: bool = True) -> None:
        """The address of a tab's main frame, told by the browser on the tab's own
        session. It counts only from a session that hears every later move.
        Not ``moved``: the script asked where it is. A tab still empty then can be
        on its way to the address it was opened for."""
        tid = self.sessions.get(str(sid or ""))
        frame = frame if isinstance(frame, dict) else {}
        url = str(frame.get("url") or "")
        if not tid or frame.get("parentId") or not url:
            return
        if moved or url != "about:blank":
            self.going.pop(tid, None)
        if str(sid) in self.watched:
            self.placed.add(tid)
        if self.urls.get(tid) != url:
            self.urls[tid] = url
            if tid in self.owned:
                update_tab(tid, url=url, neo_hosts=self.neo_hosts)

    def _popup(self, info: dict) -> None:
        """A tab one of the script's tabs opened. It is the script's too,
        unless that one was no longer: then nobody drives it."""
        tid, opener = str(info["targetId"]), str(info["openerId"])
        if opener not in self._ok:
            self._own(tid, str(info.get("url") or ""), popup=True, opener=opener)
        if opener in self._cut and tid not in self._cut:
            self._cut_off(tid)

    def _own(self, tid: str, url: str, popup: bool, opener: str | None = None) -> None:
        if tid in self.owned and tid in self.urls:
            return
        opened = tid not in self.owned
        self.owned.add(tid)
        url = url or self.urls.get(tid, "")
        self.urls[tid] = url
        register_tab(self.lease_id, tid, url=url, popup=popup, opener=opener, opened=opened,
                     neo_hosts=self.neo_hosts)
        self._saw(tid)                            # a popup can start there


def refusal_frame(msg: dict, why: str) -> dict:
    """The CDP error reply a refused command gets (so the script fails loudly
    on that call instead of hanging)."""
    out: dict[str, Any] = {"id": msg.get("id"),
                           "error": {"code": -32000, "message": f"neo-broker refused: {why}"}}
    if msg.get("sessionId"):
        out["sessionId"] = msg["sessionId"]
    return out


def _no_target(msg: dict) -> bool:
    return "No target with given id" in str((msg.get("error") or {}).get("message") or "")


def close_targets(ws: str, headers: dict | None, target_ids: list[str],
                  timeout: float = 6.0) -> list[str]:
    """Close these page targets on the browser at ``ws`` (Target.closeTarget),
    over the SERVER's own connection — the lease-end close. One that shows Neo
    by now stays open and goes on record: a person took it there. Returns the
    ids it closed or that were gone already. Only ever called with ids the broker says the lease owns."""
    if not (ws and target_ids):
        return []
    try:
        from websockets.sync.client import connect
    except ImportError:  # pragma: no cover
        return []
    done: list[str] = []
    try:
        from neo.domain import browser_door
        with connect(ws, sock=browser_door.device_sock(ws, timeout),
                     additional_headers=dict(headers or {}) or None,
                     open_timeout=timeout, close_timeout=2, max_size=None) as c:
            def ask(i: int, method: str, tid: str) -> dict:
                c.send(json.dumps({"id": i, "method": method, "params": {"targetId": tid}}))
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    msg = json.loads(c.recv(timeout=max(0.1, deadline - time.monotonic())))
                    if msg.get("id") == i:
                        return msg
                return {"error": {"message": "no answer"}}
            for i, tid in enumerate(target_ids, start=1):
                info = ((ask(2 * i, "Target.getTargetInfo", tid).get("result") or {})
                        .get("targetInfo") or {})
                if shows_neo(info.get("url")):
                    update_tab(tid, url=str(info.get("url") or ""), active=False)
                    continue
                msg = ask(2 * i + 1, "Target.closeTarget", tid)
                if "error" not in msg or _no_target(msg):
                    done.append(tid)
    except Exception:  # noqa: BLE001
        log.info("browser_broker: lease-end close failed", exc_info=True)
    return done
