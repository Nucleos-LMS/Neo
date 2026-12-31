"""os_patch — is this server actually taking its OS security updates?

Why: a web-server security alert raised the question. Every Neo
instance already patches itself (Ubuntu-signed apt via unattended-upgrades,
turned on by neo/install/install.sh; Neo's own code via neo_update.py), but
NOTHING reported whether that was working. An instance with auto-updates off,
failing, or a fixed kernel waiting on a reboot looked exactly as healthy as a
patched one.

This module answers that, read-only and without root:

    status()    -> dict: pending security updates (+ package names), whether
                   unattended-upgrades is on, when it last ran and how it
                   ended, when the package lists were last refreshed, whether
                   a reboot is required (and since when), and ``problems``.
    problems    -> the list the alert and the Settings banner use.

It runs OUTSIDE every turn: Settings > Updates (off the event loop) and an
hourly daemon thread in the web app. Nothing here touches the agent path.

It is deliberately NOT in the unauthenticated /healthz: "this box has an
unpatched nginx" is exactly what an attacker wants to read.

Stdlib only. Off Linux / without apt it returns {"supported": False}.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

# Thresholds for ``problems``. Ubuntu's daily timer installs a security fix
# within ~24h of it reaching the archive, so anything pending longer than a
# day means the automatic path is not doing its job.
PENDING_ALERT_HOURS = float(os.environ.get("NEO_OS_PATCH_PENDING_HOURS", "24"))
# A fixed kernel/libc is not live until reboot. Give admins a few days to pick
# a quiet moment before it counts as a problem.
REBOOT_ALERT_HOURS = float(os.environ.get("NEO_OS_PATCH_REBOOT_HOURS", "72"))
# unattended-upgrades runs daily; two missed days = it is not running.
STALE_RUN_HOURS = float(os.environ.get("NEO_OS_PATCH_STALE_RUN_HOURS", "48"))
CACHE_SECS = 900.0

PERIODIC = Path("/var/lib/apt/periodic")
REBOOT_FILE = Path("/var/run/reboot-required")
REBOOT_PKGS = Path("/var/run/reboot-required.pkgs")

# "Inst nginx [1.24.0-2ubuntu7.19] (1.24.0-2ubuntu7.20 Ubuntu:24.04/noble-updates, Ubuntu:24.04/noble-security [amd64])"
_INST_RE = re.compile(r"^Inst (\S+) (?:\[([^\]]*)\] )?\((\S+) ([^)]*)\)")

Runner = Callable[..., subprocess.CompletedProcess]


def _run(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    env = dict(os.environ, LC_ALL="C", LANG="C")
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)


def _mtime(p: Path) -> Optional[float]:
    try:
        return p.stat().st_mtime
    except OSError:
        return None


def _iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def parse_simulated_upgrade(text: str) -> list[dict]:
    """Parse ``apt-get -s dist-upgrade`` output into upgradable packages,
    flagging the ones offered from a *-security pocket."""
    out = []
    for line in text.splitlines():
        m = _INST_RE.match(line.strip())
        if not m:
            continue
        name, cur, new, origins = m.group(1), m.group(2), m.group(3), m.group(4)
        out.append({"name": name, "current": cur or None, "candidate": new,
                    "security": "-security" in origins})
    return out


def parse_apt_config(text: str) -> dict[str, str]:
    """``apt-config dump`` lines: ``Key "value";`` -> {key: value}."""
    out = {}
    for line in text.splitlines():
        m = re.match(r'^(\S+)\s+"(.*)";\s*$', line.strip())
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _periodic_on(v: Optional[str]) -> bool:
    # APT::Periodic values are day intervals ("1") or "always"; "0"/absent = off.
    v = (v or "").strip().lower()
    return bool(v) and v not in ("0", "false", "no", "off")


def _systemd_show(unit: str, props: list[str], run: Runner) -> dict[str, str]:
    try:
        r = run(["systemctl", "show", unit, *[f"-p{p}" for p in props]], timeout=10)
    except Exception:  # noqa: BLE001
        return {}
    return dict(line.split("=", 1) for line in (r.stdout or "").splitlines() if "=" in line)


def probe(*, run: Runner = _run, now: Optional[float] = None,
          periodic: Path = PERIODIC, reboot_file: Path = REBOOT_FILE,
          reboot_pkgs: Path = REBOOT_PKGS,
          pending_state: Optional[Path] = None) -> dict:
    """Read the box's patch state once. Never raises."""
    now = time.time() if now is None else now
    if not shutil.which("apt-get") and run is _run:
        return {"supported": False, "reason": "no apt on this server"}

    st: dict[str, Any] = {"supported": True, "checked_at": _iso(now), "errors": []}

    # 1. pending upgrades (simulation needs no root and no lock)
    try:
        r = run(["apt-get", "-s", "-o", "Debug::NoLocking=1", "dist-upgrade"], timeout=120)
        pkgs = parse_simulated_upgrade(r.stdout or "")
        sec = [p for p in pkgs if p["security"]]
        st["upgradable"] = len(pkgs)
        st["security_pending"] = len(sec)
        st["security_packages"] = sorted({p["name"] for p in sec})[:50]
        if r.returncode != 0:
            st["errors"].append(f"apt-get -s exited {r.returncode}: {(r.stderr or '').strip()[:200]}")
    except Exception as e:  # noqa: BLE001
        st["security_pending"] = None
        st["errors"].append(f"apt-get -s failed: {type(e).__name__}: {e}")

    # 2. is unattended-upgrades switched on?
    try:
        cfg = parse_apt_config(run(["apt-config", "dump", "APT::Periodic"], timeout=10).stdout or "")
    except Exception:  # noqa: BLE001
        cfg = {}
    timer = _systemd_show("apt-daily-upgrade.timer", ["UnitFileState", "ActiveState"], run)
    st["auto_updates"] = {
        "update_lists": _periodic_on(cfg.get("APT::Periodic::Update-Package-Lists")),
        "unattended_upgrade": _periodic_on(cfg.get("APT::Periodic::Unattended-Upgrade")),
        "timer_enabled": timer.get("UnitFileState") in ("enabled", "static", "enabled-runtime")
        if timer else None,
    }
    st["auto_updates"]["on"] = bool(
        st["auto_updates"]["update_lists"] and st["auto_updates"]["unattended_upgrade"]
        and st["auto_updates"]["timer_enabled"] is not False)

    # 3. when did it last run, and how did it end?
    svc = _systemd_show("apt-daily-upgrade.service", ["Result", "ExecMainStatus"], run)
    st["last_run"] = {
        "at": _iso(_mtime(periodic / "unattended-upgrades-stamp")),
        "result": svc.get("Result") or None,
        "exit_status": svc.get("ExecMainStatus") or None,
    }
    st["lists_refreshed_at"] = _iso(_mtime(periodic / "update-success-stamp"))

    # 4. a fix that is installed but not running yet
    rb = _mtime(reboot_file)
    st["reboot_required"] = rb is not None
    st["reboot_required_since"] = _iso(rb)
    try:
        st["reboot_packages"] = sorted(set(reboot_pkgs.read_text().split()))[:20] if rb else []
    except OSError:
        st["reboot_packages"] = []

    # 5. how long has a security update been waiting? (first-seen, persisted)
    st["security_pending_since"] = _track_pending_since(
        pending_state, st.get("security_pending"), now)

    st["problems"] = problems(st, now=now)
    return st


def _track_pending_since(path: Optional[Path], pending: Optional[int], now: float) -> Optional[str]:
    if path is None or pending is None:
        return None
    try:
        prev = json.loads(path.read_text()).get("since")
    except (OSError, ValueError, AttributeError):
        prev = None
    since = (prev or now) if pending > 0 else None
    try:
        if since != prev:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"since": since}))
            os.replace(tmp, path)
    except OSError:
        pass
    return _iso(since) if since else None


def _age_hours(iso: Optional[str], now: float) -> Optional[float]:
    if not iso:
        return None
    try:
        t = calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, OverflowError):
        return None
    return (now - t) / 3600.0


def problems(st: dict, *, now: Optional[float] = None) -> list[dict]:
    """What an admin must act on. Each is {code, text}."""
    now = time.time() if now is None else now
    out: list[dict] = []
    if not st.get("supported"):
        return out
    au = st.get("auto_updates") or {}
    if not au.get("on"):
        out.append({"code": "auto_updates_off",
                    "text": "Automatic security updates are switched off on this server."})
    lr = st.get("last_run") or {}
    if au.get("on"):
        age = _age_hours(lr.get("at"), now)
        if age is None or age > STALE_RUN_HOURS:
            out.append({"code": "auto_updates_not_running",
                        "text": "Automatic security updates have not run in over "
                                f"{int(STALE_RUN_HOURS)} hours."})
        if lr.get("result") not in (None, "", "success"):
            out.append({"code": "auto_updates_failed",
                        "text": f"The last automatic update run ended with '{lr.get('result')}'."})
    n = st.get("security_pending") or 0
    age = _age_hours(st.get("security_pending_since"), now)
    if n and age is not None and age >= PENDING_ALERT_HOURS:
        names = ", ".join((st.get("security_packages") or [])[:6])
        out.append({"code": "security_pending",
                    "text": f"{n} security update{'s' if n != 1 else ''} pending for over "
                            f"{int(PENDING_ALERT_HOURS)} hours ({names})."})
    rage = _age_hours(st.get("reboot_required_since"), now)
    if st.get("reboot_required") and rage is not None and rage >= REBOOT_ALERT_HOURS:
        days = int(rage // 24)
        out.append({"code": "reboot_required",
                    "text": f"Installed security fixes are waiting on a reboot "
                            f"(for {days} day{'s' if days != 1 else ''})."})
    return out


# --- cached entry point (web app) --------------------------------------------

_cache: dict[str, Any] = {"at": 0.0, "value": None}
_lock = threading.Lock()
# Held by the ONE background revalidate in flight (acquired non-blocking, so a
# second expired read never queues a second apt-get).
_refresh_lock = threading.Lock()


def _pending_state_path() -> Optional[Path]:
    try:
        from neo.core import paths  # noqa: WPS433
        return paths.data() / "os-patch-pending.json"
    except Exception:  # noqa: BLE001
        return None


def _compute() -> dict:
    return probe(pending_state=_pending_state_path())


def _revalidate() -> None:
    """Background refresh; the caller already holds ``_refresh_lock``."""
    try:
        val = _compute()
        with _lock:
            _cache.update(at=time.monotonic(), value=val)
    except Exception:  # noqa: BLE001 — keep serving the old value
        pass
    finally:
        _refresh_lock.release()


def status(*, fresh: bool = False) -> dict:
    """Cached probe (15 min), stale-while-revalidate.

    A fresh cache answers at once. An EXPIRED cache also answers at once with
    the old value and refreshes in a daemon thread (single-flight): the miss
    ran ``apt-get -s dist-upgrade`` inline, 5.4 s on every Settings open past
    the 15 min mark. Only the first-ever call and
    ``fresh=True`` (the watch, "apply now") still block (~1-5s): call it from
    a thread, never on the event loop."""
    if not fresh:
        val, at = _cache["value"], _cache["at"]
        if val is not None:
            if (time.monotonic() - at >= CACHE_SECS
                    and _refresh_lock.acquire(blocking=False)):
                try:
                    threading.Thread(target=_revalidate, daemon=True,
                                     name="os-patch-revalidate").start()
                except Exception:  # noqa: BLE001
                    _refresh_lock.release()
            return val
    with _lock:
        if not fresh and _cache["value"] is not None:
            return _cache["value"]  # filled while we waited for the lock
        val = _compute()
        _cache.update(at=time.monotonic(), value=val)
        return val
