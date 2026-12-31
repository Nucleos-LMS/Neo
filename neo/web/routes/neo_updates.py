"""``/api/neo/updates`` — Settings > Updates on EVERY Neo instance.

    GET  /api/neo/updates            admin: current version, channel, mode +
                                      window, last result / rollback history
                                      (``$NEO_DATA/update-status.json``,
                                      written by the updater), enrollment, and
                                      the share-stats setting with the exact
                                      list of what it sends.
    PUT  /api/neo/updates/settings   super admin: update_mode, update_channel,
                                      update_window, share_usage_stats,
                                      allow_neo_mods ("Let Neo change itself").
    POST /api/neo/updates/check      super admin: ask the feed what is current.
    POST /api/neo/updates/install    super admin: queue an install. The web
                                      process never runs the updater itself (it
                                      would be restarting its own unit as an
                                      unprivileged user); it writes
                                      ``$NEO_DATA/update-request.json``,
                                      which ``neo-updater`` consumes.
    POST /api/neo/updates/os-security
                                     super admin: install pending Ubuntu
                                      SECURITY updates now (same request file,
                                      action "os-security"; the root updater
                                      runs unattended-upgrade). GET carries the
                                      box's patch state as ``os_patch``
                                      (neo/core/os_patch.py) — admin-only on
                                      purpose, never in the public /healthz.
    POST /api/neo/updates/reboot     super admin + {"confirm": "restart"}:
                                      restart the server (action "reboot").
    PUT  /api/neo/updates/os-schedule
                                     super admin: when Ubuntu security updates
                                      (and a restart) run by themselves.
    GET  /api/neo/updates/mods       super admin: the approved changes this
                                      server carries on top of its release.
    GET  /api/neo/updates/mods/{sha}/suggestion
                                     super admin: that change as a patch, plus
                                      anything private found in it. Reads
                                      only; nothing leaves the server here.
    On a git-checkout server both root actions go to the OS lane instead
    (``$NEO_DATA/os-lane/request.json`` → neo-os-lane, installed once by
    tools/os_lane_install.sh); without it they 409 with the command to run.

A running task holding a turn token gets 403 ``human_tap_only`` on every write
here, whoever it runs for (neo/web/turn_auth.py): the press is a person's.

Settings are org_config keys (decision 1: org settings in the DB, never env).
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from neo.core import neo_feed_client as fc
from neo.core import paths as _neo_paths
from neo.core import os_maint, os_patch

from .org import _require_admin, _require_super

log = logging.getLogger("neo.web.neo_updates")
router = APIRouter(prefix="/api/neo/updates")

_ROOT = Path(__file__).resolve().parents[3]
SETTING_KEYS = ("update_mode", "update_channel", "update_window", "share_usage_stats",
                "allow_neo_mods", "upstream_repo")
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+")

# Shown verbatim next to the toggle. Must stay in step with
# neo_feed.REPORT_KEYS / FeedClient.report — test_neo_updates pins it.
SHARE_EXPLAINER = {
    "summary": ("When on, this instance tells the publisher which Neo version it runs and "
                "whether its last health check and update passed. Nothing else: no users, "
                "messages, tasks, files, settings, hostnames or usage counts."),
    "fields": [
        {"name": "version", "example": "2026.11.09.1"},
        {"name": "health", "example": "ok | degraded | failing | unknown"},
        {"name": "update_result",
         "example": "none | success | rolled_back | failed | paused_conflict"},
    ],
    "off": ("When off, no report is sent at all. Update checks still work. A feed "
            "that needs no invite is only read, like a web page, and never gets a report. "
            "A feed that invited this instance also gets its ID and signature, to know who asks."),
}


def _org_config():
    from neo.core import org_config  # noqa: WPS433

    return org_config


def turn_firewall(path: str = "/run/neo-turn-firewall.json") -> dict:
    """What tools/turn_firewall.py (root) last wrote. Anything but a fresh "on" is off:
    it is set again every five minutes, so an old answer proves nothing."""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        age = time.time() - float(d["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return {"on": False, "why": "it was never set up here, or this server keeps no record of it"}
    if not -60 < age < 900:
        return {"on": False, "why": "it was last checked more than 15 minutes ago, so its state is unknown"}
    return {**d, "on": d.get("on") is True}


def documents() -> dict:
    """Whether office documents can be converted here, in the sandbox, and if not why."""
    from neo.domain import doc_convert
    why = doc_convert.problem()
    return {"on": why is None, "why": why}


def _status_file() -> Path:
    return _neo_paths.data() / "update-status.json"


def _read_status() -> dict | None:
    try:
        d = json.loads(_status_file().read_text())
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _clean_name(v) -> str | None:
    """A release's public name ("3.7"). Shown to people only, never compared."""
    return v if isinstance(v, str) and re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3}){1,3}", v) else None


def _current_version() -> dict:
    try:
        m = json.loads((_ROOT / "MANIFEST.json").read_text())
        return {"version": m.get("version"), "release_name": _clean_name(m.get("release_name")),
                "source_sha": m.get("source_sha"),
                "channel": m.get("channel"), "from": "manifest"}
    except (OSError, ValueError):
        pass
    sha = ""
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=str(_ROOT),
                           capture_output=True, text=True, timeout=5)
        sha = r.stdout.strip() if r.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        pass
    try:
        name = _clean_name((_ROOT / "neo" / "install" / "RELEASE_NAME").read_text().strip())
    except (OSError, ValueError):
        name = None
    return {"version": None, "release_name": name, "source_sha": sha or None, "channel": None, "from": "git"}


# -- restart status ------------------------------------------------
# The reboot record is written by root just BEFORE `systemctl reboot`, so it
# says "rebooting" forever unless someone notices the box came back. The web
# process cannot write the root-owned status file, so the completion is
# inferred on every read from the real boot time: cheap (/proc/uptime) and it
# also covers a restart done outside Neo (by hand, unattended-upgrades).

REBOOT_GIVE_UP_SECS = 15 * 60


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _epoch(v) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if not isinstance(v, str) or not v:
        return None
    import datetime as _dt  # noqa: WPS433
    try:
        d = _dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_dt.timezone.utc)
    return d.timestamp()


def _boot_time(now: float | None = None) -> float | None:
    """When the server last booted (epoch), from /proc/uptime."""
    now = time.time() if now is None else now
    try:
        up = float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return now - up


def _process_start(boot_at: float | None) -> float | None:
    """When THIS web process started (epoch): the moment Neo could answer."""
    if boot_at is None:
        return None
    try:
        stat = Path("/proc/self/stat").read_text()
        ticks = int(stat.rsplit(")", 1)[1].split()[19])
        return boot_at + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def reboot_view(rb: dict | None, *, boot_at: float | None, now: float,
                web_started_at: float | None = None) -> dict | None:
    """The reboot record as the page should show it (pure; never writes).

    "rebooting" + a boot after the request  -> done, with how long it was down.
    "rebooting" + no new boot after 15 min  -> failed ("did not restart").
    Anything else passes through unchanged. Additive: original keys stay."""
    if not isinstance(rb, dict):
        return None
    out = dict(rb)
    at = _epoch(rb.get("at"))
    if rb.get("state") != "rebooting" or at is None or boot_at is None:
        return out
    if boot_at > at:
        # Neo answers once its web process is up; a web process that started
        # long after the boot (a later deploy) says nothing about this one.
        back = boot_at
        if web_started_at is not None and boot_at <= web_started_at <= boot_at + 600:
            back = web_started_at
        out.update(state="done", ok=True, inferred=True, booted_at=_iso(boot_at),
                   back_online_at=_iso(back), offline_s=max(0, int(round(back - at))))
    elif now - at > REBOOT_GIVE_UP_SECS:
        out.update(state="failed", ok=False, inferred=True,
                   error=f"The server did not restart: it has been up since {_iso(boot_at)}.")
    return out


def _is_super(request: Request) -> bool:
    _u, err = _require_super(request)
    return err is None


def _settings() -> dict:
    oc = _org_config()
    out = {k: oc.get(k) for k in SETTING_KEYS}
    out["allow_neo_mods"] = oc.neo_mods_allowed()  # what the ship routes go by
    return out


@router.get("")
async def get_updates(request: Request):
    # role checks read state.db: threadpool, not the event loop
    _user, err = await asyncio.to_thread(_require_admin, request)
    if err is not None:
        return err
    status = _read_status()
    try:
        client = fc.FeedClient().status()
    except Exception:  # noqa: BLE001
        client = {"enrolled": False}
    try:
        publisher = bool(_org_config().get("publisher_enabled", False))
    except Exception:  # noqa: BLE001
        publisher = False
    req = None
    try:
        req = json.loads((_neo_paths.data() / "update-request.json").read_text())
    except (OSError, ValueError):
        pass
    try:  # blocking apt simulation (cached 15 min): off the event loop
        osp = await asyncio.to_thread(os_patch.status)
    except Exception as e:  # noqa: BLE001 — Settings must render regardless
        osp = {"supported": False, "reason": f"{type(e).__name__}: {e}"}
    if isinstance(status, dict) and isinstance(status.get("os_security"), dict):
        osp = {**osp, "last_apply": status["os_security"]}
    now = time.time()
    boot_at = _boot_time(now)
    if isinstance(status, dict) and isinstance(status.get("reboot"), dict):
        lr = reboot_view(status["reboot"], boot_at=boot_at, now=now,
                         web_started_at=_process_start(boot_at))
        if not await asyncio.to_thread(_is_super, request):  # who asked is shown to super admins only
            lr.pop("by", None)
            status = {**status, "reboot": {k: v for k, v in status["reboot"].items() if k != "by"}}
        osp = {**osp, "last_reboot": lr}
    osp = {**osp, "server": {"boot_at": _iso(boot_at),
                             "uptime_s": int(now - boot_at) if boot_at is not None else None,
                             "now": _iso(now)}}
    root_path = _root_request_path()
    osp = {**osp, "can_apply": root_path is not None, "can_reboot": root_path is not None,
           "root_lane": ("updater" if (_ROOT / "MANIFEST.json").is_file()
                         else "os_lane" if root_path is not None else None),
           "manual_commands": MANUAL_COMMANDS,
           "schedule": os_maint.public_view(os_maint.load())}
    return JSONResponse({
        "os_patch": osp,
        "turn_firewall": turn_firewall(),
        "documents": documents(),
        "current": _current_version(),
        "settings": _settings(),
        "status": status,
        "pending_request": req,
        "installed_via_neo": (_ROOT / "MANIFEST.json").is_file(),
        "client": client,
        # a feed that needs no invite can be checked without being enrolled
        "has_feed": bool(client.get("enrolled") or os.environ.get("NEO_FEED_URL")),
        "publisher_enabled": publisher,
        "share_explainer": SHARE_EXPLAINER,
    })


@router.put("/settings")
async def put_settings(request: Request):
    user, err = _require_super(request)
    if err is not None:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict) or not body:
        return JSONResponse({"error": "bad_body"}, status_code=400)
    unknown = sorted(set(body) - set(SETTING_KEYS))
    if unknown:
        return JSONResponse({"error": "unknown_keys", "keys": unknown}, status_code=400)
    oc = _org_config()
    by = (user.get("email") or "").strip().lower()
    try:
        coerced = {k: oc._coerce(k, v) for k, v in body.items()}  # validate ALL first
        up = coerced.get("upstream_repo")
        if up and not _REPO_RE.fullmatch(up):
            raise ValueError("the GitHub repository must look like owner/name")
    except (ValueError, KeyError) as e:
        return JSONResponse({"error": "invalid", "detail": str(e)}, status_code=400)
    for k, v in coerced.items():
        oc.set(k, v, by=by)
    log.info("neo_updates: %s set %s", by, sorted(coerced))
    return JSONResponse({"ok": True, "settings": _settings()})


def _mods_repo():
    """(engine, repo) on an installed Neo with changes switched on, else None."""
    from .selfmod import _promoter
    ep = _promoter()
    if not ep._packaged() or not _org_config().neo_mods_allowed():
        return None
    pkg = ep._pkg()
    repo = pkg.git_repo(_neo_paths.data())
    return (pkg, repo) if (repo / "HEAD").is_file() else None


def _private_terms(store, lc):
    """This org's own names and addresses, for the leak check. A server that
    never published a release has no roster file, so the people who use it and
    its domains are the roster."""
    oc = _org_config()
    base = getattr(store, "_base", store)
    lines = [f"domain: {d}" for d in sorted(oc.internal_email_domains())]
    host = urlparse(oc.public_base_url() or "").hostname
    if host and "." in host:
        lines.append(f"domain: {host}")
    name = (oc.get("org_name") or "").strip()
    if name and name.lower() != "neo":
        lines.append(f"org: {name}")
    for u in base.list_users():
        if "@" in (u.get("email") or ""):
            lines.append(f"mailbox: {u['email']}")
        if " " in (person := " ".join((u.get("name") or "").split())):
            lines.append(f"person: {person}")
    own = lc.Roster.from_text("\n".join(lines))
    for kind, words in ((lc.load_roster() or lc.Roster({})).terms).items():
        own.terms.setdefault(kind, []).extend(words)
    return own


def _findings(change: dict, lc, roster) -> list[dict]:
    """What this change would make public that the release does not already."""
    out = []
    for path, before, after in change["texts"]:
        out += [(path, h) for h in lc.scan_path_name(path, roster)]
        if not lc._is_text(after):
            out.append((path, lc.Hit(path, 0, "binary", "block", "", "not a text file: look at it yourself")))
            continue
        old = {(h.pattern, h.text) for h in lc.scan_text(path, before.decode("utf-8", "replace"), roster)}
        out += [(path, h) for h in lc.scan_text(path, after.decode("utf-8", "replace"), roster)
                if (h.pattern, h.text) not in old]
    out += [("the title", h) for h in lc.scan_text("title.txt", change["title"], roster)]
    return [{"file": f, "line": h.line, "what": h.pattern, "text": h.text}
            for f, h in out if h.severity == "block"]


@router.get("/mods")
def list_mods(request: Request):
    _user, err = _require_super(request)
    if err is not None:
        return err
    got = _mods_repo()
    mods = got[0]._lm().list_mods(got[1]) if got else []
    return JSONResponse({"mods": mods, "upstream_repo": _org_config().get("upstream_repo") or ""})


@router.get("/mods/{sha}/suggestion")
def suggestion(sha: str, request: Request):
    _user, err = _require_super(request)
    if err is not None:
        return err
    got = _mods_repo()
    if not got:
        return JSONResponse({"error": "not_available"}, status_code=404)
    pkg, repo = got
    try:
        change = pkg.suggestion(repo, sha)
    except pkg.Refused as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    import neo_leakcheck as lc  # tools/ is on sys.path once _promoter ran
    found = _findings(change, lc, _private_terms(request.app.state.store, lc))
    change.pop("texts")
    return JSONResponse({**change, "findings": found,
                         "upstream_repo": _org_config().get("upstream_repo") or ""})


@router.post("/check")
def check_now(request: Request):
    _user, err = _require_super(request)
    if err is not None:
        return err
    client = fc.FeedClient()
    enrolled, feed_url = client.status().get("enrolled"), os.environ.get("NEO_FEED_URL")
    if not enrolled and not feed_url:
        return JSONResponse({"error": "not_enrolled",
                             "detail": "No update feed is set up on this server, so there is nothing to check."},
                            status_code=409)
    try:
        channel = _org_config().get("update_channel") or None
        out = client.check(channel) if enrolled else client.check_open(feed_url, channel)
    except fc.FeedClientError as e:
        return JSONResponse({"error": "check_failed", "detail": str(e)}, status_code=502)
    running = _current_version()
    cur = running.get("version")
    ptr = out["pointer"] if isinstance(out["pointer"], dict) else {}
    latest = ptr.get("version")
    man = ptr.get("manifest") if isinstance(ptr.get("manifest"), dict) else {}
    return JSONResponse({"channel": out["channel"], "latest": latest, "current": cur,
                         "latest_name": _clean_name(man.get("release_name")),
                         "current_name": running.get("release_name"),
                         "available": bool(latest and latest != cur),
                         "changelog": (ptr.get("manifest") or {}).get("changelog")
                         if isinstance(ptr.get("manifest"), dict) else None,
                         "signed": bool(out["pointer_sig"])})


@router.post("/install")
async def install_now(request: Request):
    user, err = _require_super(request)
    if err is not None:
        return err
    if not (_ROOT / "MANIFEST.json").is_file():
        return JSONResponse({"error": "not_a_release_install",
                             "detail": "This server runs from a git checkout, not a Neo "
                                       "release; it updates through promotions."},
                            status_code=409)
    req = {"action": "install", "requested_by": (user.get("email") or "").lower(),
           "requested_at": int(time.time())}
    path = _neo_paths.data() / "update-request.json"
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(req))
        os.replace(tmp, path)
    except OSError as e:
        return JSONResponse({"error": "queue_failed", "detail": type(e).__name__},
                            status_code=500)
    log.info("neo_updates: install queued by %s", req["requested_by"])
    return JSONResponse({"ok": True, "queued": req})


# What a super admin runs by hand on a server with no root lane installed.
MANUAL_COMMANDS = {
    "install_lane": "sudo bash tools/os_lane_install.sh",
    "apply": "sudo apt-get update && sudo unattended-upgrade -v",
    "reboot": "sudo reboot",
}


def _lane_request_path() -> Path:
    return Path(os.environ.get("NEO_OS_LANE_REQUEST")
                or _neo_paths.data() / "os-lane" / "request.json")


def _root_request_path() -> Path | None:
    """Where a root action is queued on THIS server, or None when nothing
    root-side would pick it up. A packaged instance hands it to neo-updater;
    a git checkout to the OS lane (tools/os_lane_install.sh), which counts as
    installed only when its path unit exists and its drop dir is writable."""
    if (_ROOT / "MANIFEST.json").is_file():
        return _neo_paths.data() / "update-request.json"
    lane = _lane_request_path()
    unit = Path(os.environ.get("NEO_OS_LANE_UNIT") or "/etc/systemd/system/neo-os-lane.path")
    if unit.is_file() and os.access(lane.parent, os.W_OK | os.X_OK):
        return lane
    return None


def queue_root(action: str, by: str) -> tuple[bool, str]:
    """Drop one root request (buttons AND the scheduler). (ok, error code)."""
    path = _root_request_path()
    if path is None:
        return False, "no_root_lane"
    if path.exists():
        return False, "busy"
    req = {"action": action, "by": by, "requested_at": int(time.time())}
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(req))
        os.replace(tmp, path)
    except OSError as e:
        return False, f"queue_failed: {type(e).__name__}"
    log.info("neo_updates: %s queued by %s", action, by)
    return True, ""


def _queue_root_action(request: Request, action: str, manual: str):
    user, err = _require_super(request)
    if err is not None:
        return err
    path = _root_request_path()
    if path is None:
        return JSONResponse({"error": "no_root_lane",
                             "detail": "This server has no root lane for this. Install it once with "
                                       f"`{MANUAL_COMMANDS['install_lane']}` from the repo, "
                                       f"or run `{manual}` on the server."},
                            status_code=409)
    if path.exists():
        return JSONResponse({"error": "busy",
                             "detail": "Another update or restart request is already queued."},
                            status_code=409)
    by = (user.get("email") or "").lower()
    req = {"action": action, "by": by, "requested_at": int(time.time())}
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(req))
        os.replace(tmp, path)
    except OSError as e:
        return JSONResponse({"error": "queue_failed", "detail": type(e).__name__},
                            status_code=500)
    log.info("neo_updates: %s queued by %s", action, by)
    return JSONResponse({"ok": True, "queued": req})


@router.post("/os-security")
def os_security_now(request: Request):
    return _queue_root_action(request, "os-security", MANUAL_COMMANDS["apply"])


@router.post("/reboot")
async def reboot_now(request: Request):
    """Restart the server (loads an installed kernel/libc fix). Super admin,
    and the body must say {"confirm": "restart"} so no stray POST can do it.
    The root side refuses within 30 min of the last boot."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict) or body.get("confirm") != "restart":
        _user, err = _require_super(request)
        if err is not None:
            return err
        return JSONResponse({"error": "confirm_required",
                             "detail": 'Send {"confirm": "restart"} to restart the server.'},
                            status_code=400)
    return await asyncio.to_thread(_queue_root_action, request, "reboot",
                                   MANUAL_COMMANDS["reboot"])


@router.put("/os-schedule")
async def put_os_schedule(request: Request):
    """Super admin: {"once": {"at": epoch, "restart": bool} | null,
    "daily": {"enabled", "time": "HH:MM", "tz", "auto_restart"} | null}.
    Only the keys present are changed; null clears that schedule. Refused
    when nothing root-side could ever run it."""
    user, err = _require_super(request)
    if err is not None:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict) or not (set(body) & {"once", "daily"}):
        return JSONResponse({"error": "bad_body"}, status_code=400)
    unknown = sorted(set(body) - {"once", "daily"})
    if unknown:
        return JSONResponse({"error": "unknown_keys", "keys": unknown}, status_code=400)
    by = (user.get("email") or "").lower()
    now = time.time()
    try:
        upd = {}
        if "once" in body:
            upd["once"] = os_maint.validate_once(body["once"], now=now, by=by)
        if "daily" in body:
            upd["daily"] = os_maint.validate_daily(body["daily"], by=by)
    except os_maint.ScheduleError as e:
        return JSONResponse({"error": "invalid", "detail": str(e)}, status_code=400)
    turning_on = bool(upd.get("once")) or bool((upd.get("daily") or {}).get("enabled"))
    if turning_on and _root_request_path() is None:
        return JSONResponse({"error": "no_root_lane",
                             "detail": "Nothing on this server can run a scheduled update yet. "
                                       f"Install the lane once with `{MANUAL_COMMANDS['install_lane']}`."},
                            status_code=409)
    sched = os_maint.load()
    sched.update(upd)
    if "daily" in upd:
        sched.pop("daily_done", None)
        if upd["daily"]:  # a slot already passed today is not retro-fired
            key, slot = os_maint._daily_slot(upd["daily"], now)
            if slot <= now:
                sched["daily_done"] = key
    sched.pop("last_error", None)
    try:
        os_maint.save(sched)
    except OSError as e:
        return JSONResponse({"error": "save_failed", "detail": type(e).__name__}, status_code=500)
    log.info("neo_updates: %s set os schedule %s", by, sorted(upd))
    return JSONResponse({"ok": True, "schedule": os_maint.public_view(sched, now=now)})


def scheduler_tick(*, now: float | None = None, patch_fn=None, queue=None) -> str | None:
    """One pass of the maintenance scheduler (app.py runs it every minute).
    Returns the action queued, if any."""
    now = time.time() if now is None else now
    sched = os_maint.load()
    if not sched.get("once") and not (sched.get("daily") or {}).get("enabled"):
        return None
    patch_fn = patch_fn or (lambda: os_patch.status(fresh=True))
    action, new, why = os_maint.decide(sched, patch_fn, now=now)
    queued = False
    if action:
        by = "schedule:" + str(((sched.get("once") if why == "one-time run" else sched.get("daily"))
                                or {}).get("by") or "")
        ok, err = (queue or queue_root)(action, by[:200])
        queued = ok
        if not ok:
            new["last_error"] = {"at": int(now), "action": action, "error": err}
            if err == "busy":  # another request is mid-flight: retry next minute
                new.pop("last_fired", None)
                if why == "one-time run":
                    new["once"] = sched.get("once")
                elif "daily_done" in sched:
                    new["daily_done"] = sched["daily_done"]
                else:
                    new.pop("daily_done", None)
    if new != sched:
        os_maint.save(new)
    return action if queued else None


def register_router(app) -> None:
    app.include_router(router)
