"""Scheduled Neo releases: a release train on a cadence.

How often to release automatically is a setting (daily, weekly, monthly,
quarterly).

The web loop calls ``tick()`` every pass; it self-throttles. Each tick, every
condition is re-read and each fails closed:

  * ``auto_release_cadence`` is not "off";
  * this instance may publish (``publisher_enabled`` + the vault signing key —
    ``job.check_gates``);
  * ``auto_release_by`` still holds super admin (jobs run in their name).

Then two steps, stable FIRST so a train never strands its own beta:

  1. STABLE. The beta this schedule cut, once it finished and has been on the
     beta channel for ``auto_release_soak_hours``, is published to stable —
     unless stable already carries it or beta has moved past it by hand.
  2. BETA. When a scheduled slot has passed since the last one handled: if
     beta already carries the running commit, the slot is recorded as
     "nothing new"; otherwise a cut-beta of the running commit launches.
     A slot WAITS (is not consumed) while a cut is already running or while
     the previous scheduled beta is still soaking toward stable, so a daily
     train with a 24 h soak still ships every version it cuts.

Turning the schedule on records the CURRENT slot as handled: the first release
is the next slot, never an immediate surprise build. The Releases page's
manual Cut / Publish buttons are untouched.

State is one JSON file next to the publisher jobs (``auto-release.json``).
Nothing here builds in-process: launches go through ``job.launch_detached``,
the same path the buttons use.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from neo.release import job as release_job

log = logging.getLogger("neo.release.auto")

CADENCES = ("daily", "weekly", "monthly", "quarterly")
TICK_EVERY_S = 300
VIA = "auto-release"
_last_tick = 0.0


# ------------------------------------------------------------------ config

def config() -> dict:
    """The schedule as configured (never raises; unreadable = off)."""
    try:
        from neo.core import org_config
        g = org_config.get
        cadence = str(g("auto_release_cadence", "off") or "off")
        hour = int(str(g("auto_release_hour", "10") or "10"))
        tz = str(g("auto_release_tz", "America/Los_Angeles") or "America/Los_Angeles")
        soak = str(g("auto_release_soak_hours", "24") or "24")
        by = str(g("auto_release_by", "") or "").strip().lower()
    except Exception:  # noqa: BLE001 — fail closed
        return {"cadence": "off", "hour": 10, "tz": "America/Los_Angeles",
                "soak": "24", "by": ""}
    if cadence not in CADENCES:
        cadence = "off"
    try:
        ZoneInfo(tz)
    except Exception:  # noqa: BLE001
        tz = "America/Los_Angeles"
    return {"cadence": cadence, "hour": max(0, min(23, hour)), "tz": tz,
            "soak": soak, "by": by}


def soak_seconds(soak: str) -> int | None:
    """None = beta_only (never publish to stable automatically)."""
    if soak == "beta_only":
        return None
    try:
        return max(0, int(soak)) * 3600
    except ValueError:
        return 24 * 3600


# ---------------------------------------------------------------- schedule

def _slot_at(d: datetime, hour: int, tz: ZoneInfo) -> datetime:
    return datetime(d.year, d.month, d.day, hour, tzinfo=tz)


def last_slot(now: datetime, cadence: str, hour: int, tz: str) -> datetime | None:
    """The most recent scheduled moment <= now (aware, in ``tz``)."""
    z = ZoneInfo(tz)
    n = now.astimezone(z)
    if cadence == "daily":
        s = _slot_at(n, hour, z)
        return s if s <= n else _slot_at(n - timedelta(days=1), hour, z)
    if cadence == "weekly":  # Mondays
        d = n - timedelta(days=n.weekday())
        s = _slot_at(d, hour, z)
        return s if s <= n else _slot_at(d - timedelta(days=7), hour, z)
    if cadence in ("monthly", "quarterly"):
        step = 1 if cadence == "monthly" else 3
        y, m = n.year, n.month - (n.month - 1) % step
        s = datetime(y, m, 1, hour, tzinfo=z)
        if s > n:
            m -= step
            if m < 1:
                m += 12
                y -= 1
            s = datetime(y, m, 1, hour, tzinfo=z)
        return s
    return None


def next_slot(now: datetime, cadence: str, hour: int, tz: str) -> datetime | None:
    """The first scheduled moment strictly after now."""
    z = ZoneInfo(tz)
    cur = last_slot(now, cadence, hour, tz)
    if cur is None:
        return None
    if cadence == "daily":
        return _slot_at(cur + timedelta(days=1), hour, z)
    if cadence == "weekly":
        return _slot_at(cur + timedelta(days=7), hour, z)
    step = 1 if cadence == "monthly" else 3
    y, m = cur.year, cur.month + step
    if m > 12:
        m -= 12
        y += 1
    return datetime(y, m, 1, hour, tzinfo=z)


# ------------------------------------------------------------------- state

def state_path() -> Path:
    return release_job.jobs_dir() / "auto-release.json"


def read_state() -> dict:
    try:
        d = json.loads(state_path().read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(st: dict) -> None:
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(st, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, p)


def _event(st: dict, kind: str, detail: str, **extra) -> None:
    """Newest-first log the page shows (last 20)."""
    ev = {"at": int(time.time()), "kind": kind, "detail": detail, **extra}
    st["last"] = ev
    st["events"] = ([ev] + list(st.get("events") or []))[:20]
    log.info("auto-release: %s %s", kind, detail)


def arm(now: datetime | None = None) -> dict:
    """Called when the schedule is turned on or changed: the CURRENT slot
    counts as handled, so the first scheduled release is the next one."""
    cfg = config()
    st = read_state()
    now = now or datetime.now(ZoneInfo(cfg["tz"]))
    cur = last_slot(now, cfg["cadence"], cfg["hour"], cfg["tz"])
    st["last_slot"] = cur.isoformat() if cur else None
    st["armed_at"] = int(time.time())
    _event(st, "armed", f"schedule set to {cfg['cadence']}")
    write_state(st)
    return st


# ------------------------------------------------------------- channel facts

def _channels() -> dict:
    """{beta, stable} pointers with resolved source_sha (the page's reader)."""
    from neo.web.routes import neo_releases as r
    return {c: r._channel(c) for c in ("beta", "stable")}


def _on_beta_history(version: str) -> bool:
    from neo.web.routes import neo_releases as r
    return any(h.get("version") == version for h in r._history("beta", limit=10_000))


def _live_sha() -> str | None:
    from neo.web.routes import neo_releases as r
    live = r._live()
    return (live or {}).get("sha")


def version_key(v: str) -> tuple:
    """2026.11.28.10 sorts after 2026.11.28.9 (a string compare gets it wrong)."""
    core, _, local = str(v).partition("+local.")
    out = []
    for part in core.split("."):
        try:
            out.append(int(part))
        except ValueError:
            out.append(-1)
    try:
        out.append(int(local) if local else 0)
    except ValueError:
        out.append(0)
    return tuple(out)


def _same_sha(a, b) -> bool:
    from neo.web.routes import neo_releases as r
    return r._same_sha(a, b)


def _is_super(email: str, store) -> bool:
    if not email:
        return False
    try:
        if store is not None:
            from neo.core import workspace_guard as _wg
            return bool(_wg.requester_is_super_admin(email, store))
        from neo.domain import org_people
        return org_people.is_super_admin_email(email)
    except Exception:  # noqa: BLE001 — a failed lookup is not a yes
        return False


# -------------------------------------------------------------------- tick

def tick(store=None, *, now: datetime | None = None, force: bool = False) -> dict | None:
    """One pass of the train. Returns {"action": ...} when it did something
    (launched or recorded), else None. Self-throttled to TICK_EVERY_S."""
    global _last_tick
    if not force and time.time() - _last_tick < TICK_EVERY_S:
        return None
    _last_tick = time.time()
    cfg = config()
    if cfg["cadence"] == "off":
        return None
    st = read_state()

    def pause(reason: str):
        if (st.get("last") or {}).get("detail") != reason:
            _event(st, "paused", reason)
            write_state(st)
            return {"action": "paused", "reason": reason}
        return None

    try:
        release_job.check_gates()
    except release_job.GateError as e:
        return pause(str(e))
    if not _is_super(cfg["by"], store):
        return pause(f"{cfg['by'] or 'no one'} is not a super admin; turn the "
                     "schedule on again from Settings > Releases")

    now = now or datetime.now(ZoneInfo(cfg["tz"]))
    chans = _channels()

    # ---- 1. stable: publish the scheduled beta once it has soaked
    pending = st.get("pending") or None
    if pending:
        res = _stable_step(st, pending, chans, cfg)
        if res:
            write_state(st)
            return res

    # ---- 2. beta: a new slot?
    slot = last_slot(now, cfg["cadence"], cfg["hour"], cfg["tz"])
    if slot is None:
        return None
    if not st.get("last_slot"):
        # Never armed (set outside the page): arm now, release next slot.
        st["last_slot"] = slot.isoformat()
        _event(st, "armed", f"schedule {cfg['cadence']} found unarmed")
        write_state(st)
        return None
    try:
        handled = datetime.fromisoformat(st["last_slot"])
    except ValueError:
        handled = None
    if handled is not None and slot <= handled:
        return None
    if st.get("pending"):
        return None  # previous scheduled beta still soaking: the slot waits
    if release_job.active_job("cut-beta"):
        return None  # a cut (manual or ours) is running: wait for it
    sha = _live_sha()
    if not sha:
        return pause("could not read the running commit")
    beta = chans.get("beta") or {}
    st["last_slot"] = slot.isoformat()
    if _same_sha(beta.get("source_sha"), sha):
        _event(st, "skipped", "nothing new: beta already carries the running commit",
               slot=slot.isoformat(), sha=sha[:12])
        write_state(st)
        return {"action": "skipped"}
    try:
        started = release_job.launch_detached("cut-beta", sha=sha, by=cfg["by"], via=VIA)
    except release_job.AlreadyRunning:
        st["last_slot"] = handled.isoformat() if handled else None
        return None
    except release_job.GateError as e:
        _event(st, "failed", f"could not start the beta build: {e}", slot=slot.isoformat())
        write_state(st)
        return {"action": "failed"}
    st["pending"] = {"job": started["job"], "sha": sha, "slot": slot.isoformat()}
    _event(st, "cut", f"beta build started for {sha[:12]}", job=started["job"],
           slot=slot.isoformat())
    write_state(st)
    return {"action": "cut", "job": started["job"]}


def _stable_step(st: dict, pending: dict, chans: dict, cfg: dict) -> dict | None:
    j = release_job.read_job(str(pending.get("job") or ""))
    if j is None:
        st.pop("pending", None)
        _event(st, "failed", "the scheduled beta job record is missing")
        return {"action": "failed"}
    j = release_job.effective(j)
    state = j.get("state")
    if state in release_job.ACTIVE_STATES:
        return None
    if state != "done":
        st.pop("pending", None)
        why = str(j.get("error") or "no reason recorded").split("\n")[0][:300]
        _event(st, "failed", f"scheduled beta build {state}: {why}", job=j.get("id"))
        return {"action": "failed"}
    version = release_job._done_version(j)
    noted = None
    if not pending.get("version") and version:
        pending["version"] = version
        pending["beta_at"] = int(j.get("finished_at") or time.time())
        _event(st, "beta", f"{version} is on beta", job=j.get("id"), version=version)
        noted = {"action": "beta", "version": version}
    soak = soak_seconds(cfg["soak"])
    if soak is None:
        st.pop("pending", None)
        return {"action": "beta_only"}
    if not version:
        st.pop("pending", None)
        _event(st, "failed", "the scheduled beta finished without a version")
        return {"action": "failed"}
    stable_v = (chans.get("stable") or {}).get("version")
    beta_v = (chans.get("beta") or {}).get("version")
    if stable_v and version_key(stable_v) >= version_key(version):
        st.pop("pending", None)
        _event(st, "skipped", f"stable already has {stable_v}", version=version)
        return {"action": "skipped"}
    if beta_v and beta_v != version:
        st.pop("pending", None)
        _event(st, "skipped", f"beta moved to {beta_v} by hand; {version} not "
               "published to stable", version=version)
        return {"action": "skipped"}
    if time.time() - int(pending.get("beta_at") or time.time()) < soak:
        return noted  # still soaking
    if not _on_beta_history(version):
        return noted
    try:
        started = release_job.launch_detached("publish-stable", version=version,
                                               by=cfg["by"], via=VIA)
    except release_job.AlreadyRunning:
        return noted
    except release_job.GateError as e:
        _event(st, "failed", f"could not start the stable publish: {e}", version=version)
        return {"action": "failed"}
    st.pop("pending", None)
    _event(st, "stable", f"publishing {version} to stable", job=started["job"],
           version=version)
    return {"action": "stable", "job": started["job"]}


def status(now: datetime | None = None) -> dict:
    """What the Releases page shows."""
    cfg = config()
    st = read_state()
    nxt = None
    if cfg["cadence"] != "off":
        n = now or datetime.now(ZoneInfo(cfg["tz"]))
        s = next_slot(n, cfg["cadence"], cfg["hour"], cfg["tz"])
        nxt = s.isoformat() if s else None
    return {**cfg, "next_at": nxt, "pending": st.get("pending"),
            "last": st.get("last"), "events": st.get("events") or []}
