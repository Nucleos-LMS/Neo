"""Self-modification promotion API (``/api/selfmod``) — super-admin gated.

Neo needs a working path to update itself, without damaging git history, that
is super-admin gated and approved.

This is the approval surface; ``tools/neo_promote.py`` is the engine and
holds every gate (fast-forward only, Authorized-By on each commit, no new
test failures, health-gated restart with automatic rollback). The split is
deliberate: the engine must be runnable from a terminal when the web app is
the thing that is broken.

  * ``GET  /api/selfmod/pending``   — selfmod branches on origin that are
    ahead of the deploy branch, with their commits and gate status;
  * ``POST /api/selfmod/promote``   — record this super admin's approval of
    an exact commit and run the promotion;
  * ``GET  /api/selfmod/history``   — what was promoted, by whom, and what
    rolled back.

Promotion runs OUTSIDE this process — as the repo owner, in its own systemd
transient unit. Two reasons, both learned on prod (the owner's first
tap on the button):

  * neo-web runs as root; the checkout and the deploy key belong to
    `echo`. Every git call this route made in-process answered "Repository
    not found" — GitHub's reply to a key it doesn't know — so the button
    could never have worked here. Everything that touches git now runs as
    the owner of the checkout (`sudo -n -u <owner>` when we are root).
  * the promotion restarts neo-web, i.e. THIS process. A thread or a
    child in our cgroup dies with us at `systemctl restart` — before the
    health check, the push and the rollback. `systemd-run` puts the engine
    in its own unit, so it outlives the restart it causes. Where we are not
    root (staging runs the web app as `echo`) it falls back to a detached child
    and says so in the response.

The client polls /history for the outcome, as before.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from neo.core.config import setting
import pwd
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("neo.web.selfmod")
router = APIRouter(prefix="/api/selfmod")

from neo.core.paths import deployed_repo as _deployed_repo  # noqa: E402
from neo.core.paths import venv_python as _venv_python  # noqa: E402
from neo.core.paths import web_data_dir as _web_data_dir  # noqa: E402
_REPO = _deployed_repo()  # the deployed code directory (paths.home())
# How many history rows get a git-derived title. The panel shows 20;
# titling the rest would be git calls nobody reads.
_TITLED = 24


def _promoter():
    """Import the engine lazily — a syntax error in it must not stop boot."""
    for p in (str(_REPO), str(_REPO / "tools")):
        if p not in sys.path:
            sys.path.insert(0, p)
    import neo_promote  # noqa: WPS433

    return neo_promote


def _git_root() -> Path:
    """Where git runs: the deployed checkout, or, on an installed Neo (a
    release directory with no .git), its source repo in the state dir."""
    if (_REPO / ".git").exists() or not (_REPO / "MANIFEST.json").is_file():
        return _REPO
    from neo.core.paths import data as _data  # noqa: WPS433
    pkg = _promoter()._pkg()
    return pkg.git_repo(_data()) if pkg.packaged(_REPO) else _REPO


def _stager():
    """The staging engine (tools/stage_deploy.py), same lazy-import contract
    as _promoter: a syntax error in it must not stop boot."""
    for p in (str(_REPO), str(_REPO / "tools")):
        if p not in sys.path:
            sys.path.insert(0, p)
    import stage_deploy  # noqa: WPS433

    return stage_deploy


def _user_from_session(request: Request):
    user = request.session.get("user")
    if isinstance(user, dict):
        return (user.get("email") or "").strip().lower() or None
    if isinstance(user, str):
        return user.strip().lower() or None
    return None


def _require_super_admin(request: Request):
    """Same role gate as editing Neo's code (workspace_guard), on purpose:
    'who may change Neo' and 'who may ship that change' must not drift."""
    email = _user_from_session(request)
    if not email:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        ep = _promoter()
        if not ep._is_super_admin(email):
            return None, JSONResponse(
                {"error": "super_admin_required",
                 "detail": "Promoting Neo's own code needs a super admin."},
                status_code=403)
    except Exception:  # noqa: BLE001 — fail CLOSED on an unreadable role
        log.warning("selfmod: role check failed for %s", email, exc_info=True)
        return None, JSONResponse({"error": "role_check_failed"}, status_code=503)
    return email, None


def _require_mods_enabled(request: Request):
    """allow_neo_mods (org setting, Neo onboarding): when the org
    has switched self-modification off, nothing that SHIPS or RESOLVES a
    change to Neo's own code runs — not even for a super admin. Retire/stop
    stay open (they only remove things). Reads through
    org_config.neo_mods_allowed, which keeps pre-Neo installs allowed."""
    try:
        from neo.core import org_config as _oc
        store = getattr(request.app.state, "store", None)
        if _oc.neo_mods_allowed(db=getattr(store, "_base", store)):
            return None
    except Exception:  # noqa: BLE001 — unreadable setting: refuse to ship
        log.warning("selfmod: allow_neo_mods unreadable", exc_info=True)
    return JSONResponse(
        {"error": "neo_mods_disabled",
         "detail": "Changes to Neo's own code are switched off for this "
                   "organization. A super admin can turn them on in "
                   "Settings > Updates (Let Neo change itself)."},
        status_code=403)


def _require_mod_shipper(request: Request):
    """Super admin AND allow_neo_mods on."""
    email, err = _require_super_admin(request)
    if err is not None:
        return email, err
    off = _require_mods_enabled(request)
    if off is not None:
        return None, off
    return email, None


def _git_run(args: list[str], *, timeout: int = 120, repo: Path | None = None,
             euid: int | None = None) -> subprocess.CompletedProcess:
    """``git <args>`` in the checkout, AS THE CHECKOUT'S OWNER when we are root.

    neo-web runs as root and the checkout belongs to ``echo``. A root git
    that writes anything — ``merge-tree --write-tree`` writes the merged trees
    into the object store — leaves a root:root 0755 ``.git/objects/<xx>`` dir
    behind, and every later ``echo`` git whose object hashes into it fails with
    "insufficient permission for adding an object to repository database"
    (1569 root-owned paths at one point; the batch promoter
    misread it as a conflict with no files). So the child drops to the owner
    (uid, gid, no supplementary groups, the owner's HOME) before it execs —
    no sudo round trip, so the per-card read paths stay cheap."""
    repo = repo or _git_root()
    euid = os.geteuid() if euid is None else euid
    kw: dict = {}
    if euid == 0:
        st = os.stat(repo)
        if st.st_uid != 0:
            kw = {"user": st.st_uid, "group": st.st_gid, "extra_groups": [],
                  "env": {**os.environ, "HOME": pwd.getpwuid(st.st_uid).pw_dir}}
    if not Path(repo).is_dir():      # an installed Neo that never changed itself
        return subprocess.CompletedProcess(["git", *args], 128, "", f"no repository at {repo}")
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                          text=True, timeout=timeout, **kw)


def _git(*args: str) -> str:
    r = _git_run(list(args))
    return r.stdout.strip() if r.returncode == 0 else ""


# Where a root git leaves root-owned files that the owner's git must write to.
_GIT_OWNED_PARTS = ("objects", "refs", "logs", "worktrees", "index")


def repair_git_ownership(repo: Path | None = None, *, euid: int | None = None,
                         owner: tuple[int, int] | None = None) -> int:
    """Hand every root-owned path under the checkout's ``.git/{objects,refs,
    logs,worktrees,index}`` back to the checkout's owner. Returns how many
    paths changed owner (0 when there was nothing to do or we may not).

    Only as root, only when the owner is not root, only inside the real
    ``.git`` directory (a symlinked ``.git`` or a gitfile is left alone), never
    following a symlink (``lchown``). neo-web restarts on every promotion,
    so this runs at boot and the promotion that ships it repairs the box."""
    repo = Path(repo or _REPO)
    euid = os.geteuid() if euid is None else euid
    if euid != 0:
        return 0
    gitdir = repo / ".git"
    if gitdir.is_symlink() or not gitdir.is_dir():
        return 0
    if owner is None:
        st = os.stat(repo)
        owner = (st.st_uid, st.st_gid)
    uid, gid = owner
    if uid == 0:
        return 0
    fixed = 0

    def _fix(path: str) -> None:
        nonlocal fixed
        try:
            if os.lstat(path).st_uid != uid:
                os.lchown(path, uid, gid)
                fixed += 1
        except OSError:
            pass

    for part in _GIT_OWNED_PARTS:
        top = gitdir / part
        if top.is_symlink() or not top.exists():
            continue
        _fix(str(top))
        if not top.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
            for name in dirnames + filenames:
                _fix(os.path.join(dirpath, name))
    return fixed


def repair_git_ownership_at_startup() -> None:
    """Startup hook. Fail-open: logs, never raises. Also turns git's optional
    locks off for this process and its children, so an incidental root
    ``git status`` cannot rewrite (and take ownership of) the index."""
    try:
        if os.geteuid() != 0:
            return
        os.environ.setdefault("GIT_OPTIONAL_LOCKS", "0")
        n = repair_git_ownership()
        if n:
            log.warning("git ownership: returned %d root-owned path(s) under "
                        "%s/.git to the checkout owner", n, _REPO)
        else:
            log.info("git ownership: .git already owned by the checkout owner")
    except Exception:  # noqa: BLE001 — boot must never die on this
        log.warning("git ownership: startup repair failed", exc_info=True)


# ---------------------------------------------------------------------------
# Running the engine as the checkout's owner, outside this process
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Owner:
    uid: int
    gid: int
    name: str
    home: str


def _owner() -> _Owner:
    root = _git_root()
    # On an installed Neo the release is root's; the state dir is the service's.
    st = os.stat(root if root == _REPO else root.parent)
    pw = pwd.getpwuid(st.st_uid)
    return _Owner(st.st_uid, st.st_gid, pw.pw_name, pw.pw_dir)


# Only what the engine reads; never our whole environment (secrets ride in it).
_ENV_PASS = ("VULCAN_PORT", "VULCAN_ENV", "ECHO_DEPLOY_BRANCH", "ECHO_REPO_DIR",
             "NEO_STATE_DB", "VULCAN_PUBLIC_URL", "ECHO_SERVICES",
             "ECHO_SERVICE", "ECHO_HEALTH_URL", "PATH",
             "ECHO_STAGING_SSH", "ECHO_STAGING_URL", "ECHO_STAGING_REPO",
             "ECHO_STAGING_SERVICES",
             # WHERE THE SUITES RUN. Without these the engine a card launches
             # falls back to LOCAL pytest on the serving box — three engines
             # queued on the suite lock, 50 minutes per tap —
             # while the same engine from a terminal used GitHub Actions.
             "ECHO_PROMOTE_SUITES_ON", "ECHO_PROMOTE_GITHUB_CONTEXTS",
             "ECHO_PROMOTE_GITHUB_WAIT")
# ...and the NEO_ spelling of each (canonical since lane neoenv;
# the engine reads NEO_ first, so dropping it would silently revert a knob).
_ENV_PASS = _ENV_PASS + tuple("NEO_" + k[5:] for k in _ENV_PASS if k.startswith("ECHO_"))


def _engine_env(owner: _Owner) -> dict[str, str]:
    env = {k: v for k in _ENV_PASS if (v := os.environ.get(k))}
    env["HOME"] = owner.home
    return env


def _engine_argv(*args: str) -> list[str]:
    return [_venv_python(), str(_REPO / "tools" / "neo_promote.py"), *args]


def _stage_argv(*args: str) -> list[str]:
    return [_venv_python(), str(_REPO / "tools" / "stage_deploy.py"), *args]


def _as_owner(argv: list[str], env: dict[str, str], *, euid: int | None = None,
              owner: _Owner | None = None) -> tuple[list[str], dict[str, str]]:
    """The command as the checkout's owner. Root → `sudo -n -u <owner> -H env
    K=V …` (sudo resets the environment, so the engine's settings travel as
    `env` arguments, not as our environ). Same user → unchanged."""
    euid = os.geteuid() if euid is None else euid
    owner = owner or _owner()
    if euid == 0 and owner.uid != 0:
        return (["sudo", "-n", "-u", owner.name, "-H", "env",
                 *[f"{k}={v}" for k, v in sorted(env.items())], *argv],
                {"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
    return list(argv), {**os.environ, **env}


def _run_engine(*args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    owner = _owner()
    argv, env = _as_owner(_engine_argv(*args), _engine_env(owner))
    return subprocess.run(argv, cwd=str(_REPO), capture_output=True, text=True,
                          timeout=timeout, env=env)


def _launch_argv(engine_argv: list[str], env: dict[str, str], *, unit: str,
                 euid: int | None = None, owner: _Owner | None = None,
                 have_systemd_run: bool | None = None) -> list[str] | None:
    """systemd-run command for the promotion, or None when we cannot use it
    (not root / no systemd-run) and the caller must detach a child instead."""
    euid = os.geteuid() if euid is None else euid
    owner = owner or _owner()
    if have_systemd_run is None:
        have_systemd_run = shutil.which("systemd-run") is not None
    if euid != 0 or not have_systemd_run:
        return None
    # CAP THE WHOLE RUN, NOT JUST ITS PYTEST CHILDREN. The
    # engine's gate suites froze the serving box. The engine caps each leg
    # itself (nice/ionice, neo_promote._suite_cap_prefix), but it runs as
    # the non-root owner there, where systemd-run --user has no bus — HERE we
    # are root creating the unit, so the hard CPUQuota goes on the unit and
    # everything the run spawns inherits it. Default: half the cores.
    quota = (setting("PROMOTE_CPUQUOTA", "").strip()
             or f"{max(1, (os.cpu_count() or 2) // 2) * 100}%")
    return ["systemd-run", "--unit", unit,
            "--description", f"Neo self-promotion ({unit})",
            "--collect", "--quiet",
            "-p", f"CPUQuota={quota}",
            f"--uid={owner.name}", f"--gid={owner.gid}",
            f"--working-directory={_REPO}",
            *[f"--setenv={k}={v}" for k, v in sorted(env.items())],
            *engine_argv]


def _launch_promotion(branch: str, sha: str, approver: str) -> dict:
    return _launch_engine(_engine_argv("--branch", branch, "--approver", approver),
                          unit=f"neo-promote-{sha[:8]}-{int(time.time())}")


def _launch_batch(branches: list[str], approver: str) -> dict:
    return _launch_engine(
        _engine_argv("--batch", ",".join(branches), "--approver", approver),
        unit=f"neo-promote-batch-{int(time.time())}")


def _launch_engine(engine: list[str], *, unit: str) -> dict:
    owner = _owner()
    env = _engine_env(owner)
    argv = _launch_argv(engine, env, unit=unit)
    if argv is not None:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"systemd-run failed: {(r.stderr or r.stdout).strip()[:400]}")
        return {"runner": "systemd-run", "unit": unit,
                "log": f"journalctl -u {unit}"}
    # Not root (staging): a detached child. It shares our cgroup, so the
    # restart it triggers may end it early — the engine's own audit log and
    # /history still record how far it got.
    argv2, env2 = _as_owner(engine, env, owner=owner)
    from neo.core.paths import data as _data  # noqa: WPS433
    logd = Path(_data()) / "promote" / "logs"
    logd.mkdir(parents=True, exist_ok=True)
    logp = logd / f"promote-app-{unit}.log"
    with open(logp, "ab") as fh:
        subprocess.Popen(argv2, cwd=str(_REPO), env=env2, stdin=subprocess.DEVNULL,
                         stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
    return {"runner": "detached", "log": str(logp),
            "caveat": "not root: the promotion runs in this service's cgroup and "
                      "may be cut short by the restart it triggers"}


def _staging_state(branch: str | None) -> tuple[bool, dict | None]:
    """(staging configured?, this branch's last staging run) — advisory for
    the card and the pending list; never raises, never blocks."""
    try:
        sd = _stager()
        cfg = sd.staging_config()
        if cfg is None:
            return False, None
        row = sd.last_for_branch(branch) if branch else None
        if row is not None:
            row["url"] = cfg.url
        return True, row
    except Exception:  # noqa: BLE001 — staging is an option, not a dependency
        log.warning("selfmod: staging state unreadable", exc_info=True)
        return False, None


def _head_matches(want: str, head: dict) -> bool:
    """Does the sha the approver looked at identify this head? Directly, or as
    the commit a catch-up merge was made from."""
    want = (want or "").strip().lower()
    if not want:
        return True
    for k in ("sha", "caught_up_from"):
        v = str(head.get(k) or "").lower()
        if v and v.startswith(want):
            return True
    return False


def _engine_error(r: subprocess.CompletedProcess) -> str:
    text = (r.stderr or "") + (r.stdout or "")
    if "REFUSED:" in text:
        text = text.split("REFUSED:", 1)[1]
    return text.strip()[:1200] or f"engine exited {r.returncode}"


# The Build page re-asks for the pending list on every visit and the list
# fetched origin every time: a network round trip (1–2s, 120s when GitHub
# drags) per page load, and until recently on the event loop. One fetch per
# window is plenty — the engine fetches again before it ships anything.
#
# OFF THE REQUEST THREAD: the SPA reloads /pending on
# a 60 s idle beat, so nearly every call outlived the 15 s window and paid the
# ~1 s fetch inline (2.8-3.4 s per read on prod). The fetch now runs in one
# daemon thread, single-flight; the request serves the refs it already has
# (at most one poll stale) and the next reload shows the fetched ones.
_FETCH_MEMO_SECS = 15.0
_last_fetch = {"t": 0.0}
_fetch_lock = threading.Lock()
_fetch_thread: threading.Thread | None = None


def _fetch_origin_now() -> None:
    try:
        root = _git_root()
        if not root.is_dir():
            return
        argv, env = _as_owner(["git", "fetch", "--quiet", "origin"], {})
        subprocess.run(argv, cwd=str(root), capture_output=True, text=True,
                       timeout=120, env=env)
    except Exception:  # noqa: BLE001 — a stale list beats a 500
        log.warning("selfmod: fetch as owner failed", exc_info=True)


def _fetch_origin_if_stale() -> bool:
    """Start a background fetch of origin (as the checkout's owner) unless
    one ran within the window or one is still running. Never waits for it.
    As root a plain fetch silently failed and the list went stale (the
    deploy key is the owner's). Returns True when a fetch was started."""
    global _fetch_thread
    with _fetch_lock:
        now = time.monotonic()
        if now - _last_fetch["t"] < _FETCH_MEMO_SECS:
            return False
        if _fetch_thread is not None and _fetch_thread.is_alive():
            return False                 # single-flight: one fetch at a time
        _last_fetch["t"] = now
        t = threading.Thread(target=_fetch_origin_now, name="selfmod-fetch",
                             daemon=True)
        _fetch_thread = t
    t.start()
    return True


@router.get("/pending")
def pending(request: Request):
    email, err = _require_super_admin(request)
    if err:
        return err
    ep = _promoter()
    _fetch_origin_if_stale()
    try:
        cfg = _stager().staging_config()
    except Exception:  # noqa: BLE001 — staging is an option, not a dependency
        cfg = None
    return {"deploy_branch": ep.DEPLOY_BRANCH, "branches": _pending_branches(ep),
            "staging": {"url": cfg.url} if cfg else None}


# An approval that nothing has settled is a promotion still running. Bounded
# in time so a launch that died before writing an outcome cannot wedge its
# branch forever — the same self-heal the card's spinner has.
_INFLIGHT_MAX_AGE_SECS = 6 * 3600   # longer than any real batch, same-day self-heal
# How long after the approval is recorded a run gets to reach the deploy lock.
# Inside this window the ledger row alone counts as in flight — outside it, a
# promoter has to actually be alive.
_INFLIGHT_GRACE_SECS = 180


# One /proc walk answers the whole list. The panel polls every few seconds and
# asks about every pending branch; scanning per branch would walk /proc a dozen
# times a poll to learn the same thing. Short enough that it cannot outlive a
# promotion the human is watching start.
_PROC_SCAN_TTL_SECS = 2.0
_proc_scan: tuple[float, frozenset[str] | None] = (0.0, frozenset())


def _promoting_branches() -> frozenset[str] | None:
    """Every branch some live process is promoting — lock holder or queued.

    Walks /proc for the engine's own argv (``--branch <b>``, and each branch
    of a ``--batch`` list). The argv is the only per-branch signal there is: a
    QUEUED promotion writes nothing anywhere until it wins the lock, so the
    lock cannot see it, and a ``--check`` preview never takes the lock at all
    and must not count as shipping.

    /proc, never `ps` — that subprocess returned None inside this async app
    nine times in forty minutes. Returns None when procfs cannot
    be read, and callers then assume alive (fail closed), the same rule the
    worker reaper lives by.
    """
    global _proc_scan
    now = time.monotonic()
    if now - _proc_scan[0] < _PROC_SCAN_TTL_SECS:
        return _proc_scan[1]
    try:
        pids = [d.name for d in Path("/proc").iterdir() if d.name.isdigit()]
    except OSError:
        _proc_scan = (now, None)
        return None
    found: set[str] = set()
    blind = False
    for pid in pids:
        try:
            argv = (Path("/proc") / pid / "cmdline").read_bytes().decode(
                "utf-8", "replace").split("\0")
        except (FileNotFoundError, ProcessLookupError):
            continue            # exited while we walked: it is not promoting now
        except OSError:
            blind = True        # cannot rule this one out
            continue
        if not any(a.endswith("neo_promote.py") for a in argv):
            continue
        if "--check" in argv:
            continue            # a preview ships nothing and takes no lock
        for flag in ("--branch", "--batch"):
            if flag in argv:
                i = argv.index(flag)
                if i + 1 < len(argv):
                    found.update(x for x in argv[i + 1].split(",") if x)
    # Fail closed: a cmdline we could not read might be the promoter we are
    # being asked about, and there is no way to tell which branch it names.
    out = None if blind else frozenset(found)
    _proc_scan = (now, out)
    return out


def _promoter_alive(ep, branch: str) -> bool | None:
    """Is a promotion of ``branch`` alive?

    Two signals, and BOTH have to be about this branch. The engine writes
    ``<branch> pid=<n> since=<ts>`` into the deploy lock while it works and
    truncates it on the way out; past that, the process list is asked whether
    anyone is promoting this branch at all.

    A live holder of the lock used to count for EVERY branch on the box, on
    the reasoning that a second promotion queues on that lock so somebody's
    run is still alive. That reasoning let one branch's success resurrect
    every other branch's stale approval: during a promotion of `branch-a`,
    `branch-b` borrowed its lock and showed as shipping a sha nothing was
    running. One branch's success must not mark another as shipping.
    """
    try:
        # Installed Neo: the change is with the updater, whose restart ends
        # the engine that handed it over.
        from neo.core.paths import data as _data  # noqa: WPS433
        if ep._packaged() and ep._pkg().in_flight(_data(), branch):
            return True
    except AttributeError:
        pass                    # a test's stand-in engine
    try:
        holder = Path(ep.LOCK_PATH).read_text()
    except FileNotFoundError:
        holder = ""
    except OSError:
        return None
    m = re.match(r"(\S+)\s+pid=(\d+)", holder.strip())
    if m and m.group(1) == branch:
        try:
            if Path(f"/proc/{m.group(2)}").exists():
                return True
        except OSError:
            return None
    # The lock is silent about this branch — held by someone else, released,
    # or not yet taken by a run still queued. Only the process list knows.
    live = _promoting_branches()
    return None if live is None else (branch in live)


def _shipping_now(ep, branch: str, conn=None) -> dict | None:
    """The open approval for ``branch``, if a promotion is in flight.

    Approving a branch that is already shipping is approving it TWICE. The
    second run queues on the deploy lock, and by the time it gets the lock
    the first has merged the branch and deleted it on origin — so it dies on
    `git fetch origin <branch>` and writes a red refusal for a commit that
    SHIPPED seconds earlier. The list must therefore say "in flight", or a page
    refreshed mid-batch still offers the button.
    """
    own = conn is None          # a caller's shared connection is theirs to close
    try:
        if own:
            conn = ep._conn()
        try:
            row = conn.execute(
                "SELECT sha, approver, created_at FROM selfmod_promotions"
                " WHERE branch = ? AND status = 'approved' AND decided_at IS NULL"
                " AND created_at > ? ORDER BY id DESC LIMIT 1",
                (branch, int(time.time()) - _INFLIGHT_MAX_AGE_SECS)).fetchone()
        finally:
            if own:
                conn.close()
    except Exception:  # noqa: BLE001 — an unreadable ledger must not block the list
        log.warning("selfmod: could not read in-flight state for %s", branch,
                    exc_info=True)
        return None
    if not row:
        return None
    # An OPEN APPROVAL IS NOT A RUNNING PROMOTION. A run that died without
    # writing an outcome — killed, rebooted, or (until today) simply refused
    # — used to hold its branch hostage for the whole six hours: the button
    # refused every tap with "already running" and no promotion existed to
    # wait for. Past the launch grace, the lock has to say somebody is still
    # promoting.
    if (int(time.time()) - int(row[2] or 0)) > _INFLIGHT_GRACE_SECS \
            and _promoter_alive(ep, branch) is False:
        log.info("selfmod: approval %s on %s is open but no promoter is "
                 "running — not treating it as in flight", row[0][:12], branch)
        return None
    return {"sha": row[0], "approver": row[1], "since": row[2]}


_PREFIX = "selfmod/"


def catch_up_verdict(head: str) -> str:
    """What the engine's catch-up merge would meet for this head, WITHOUT a
    worktree: 'ff' (the deploy tip is already in it), 'clean' (behind, but the
    merge has no conflicts — the engine catches it up at approval), 'conflict'
    (it will be refused), or 'unknown' (no head / no deploy tip / git could
    not say). Auto-ship hands only 'conflict' branches to Neo
    before they are refused; 'stale_files' alone over-counts — two branches
    touching one file is not a conflict."""
    if not head:
        return "unknown"
    try:
        ep = _promoter()
        deploy = _git("rev-parse", f"origin/{ep.DEPLOY_BRANCH}")
        if not deploy:
            return "unknown"
    except Exception:  # noqa: BLE001 — a verdict nobody could read is unknown
        return "unknown"

    def compute():
        try:
            if _ancestor_memo(ep, deploy, head):
                return "ff", True
            r = _git_run(["merge-tree", "--write-tree", "--no-messages",
                          deploy, head], timeout=60)
        except Exception:  # noqa: BLE001
            return "unknown", False
        v = {0: "clean", 1: "conflict"}.get(r.returncode, "unknown")
        return v, v != "unknown"          # only git's real answer is kept
    if not (_full_sha(deploy) and _full_sha(head)):
        return compute()[0]
    return _CATCH_UP.get(("catch_up", _impls(ep), deploy, head), compute)


def moved_only_by_catch_up(card_sha: str, head: str) -> bool:
    """Did the branch move from ``card_sha`` to ``head`` ONLY by clean
    catch-up merges of the deploy branch? True when ``card_sha`` is an
    ancestor of ``head``, every non-merge commit in between is already on the
    deploy branch, and every merge in between has exactly the tree a clean
    ``git merge-tree`` of its two parents writes (no hand-resolved conflict,
    no extra edit folded into the merge). Then the approver's commit is the
    whole of the branch's own content and auto-ship may offer the new head.
    Anything else — or any git error — is False (fail closed: a human or a
    resolve turn looks at it). Auto-ship: a branch_moved skip sat
    "held" forever because nothing re-offered the moved head."""
    card_sha, head = (card_sha or "").strip(), (head or "").strip()
    if not card_sha or not head:
        return False
    try:
        ep = _promoter()
        deploy = _git("rev-parse", f"origin/{ep.DEPLOY_BRANCH}")
    except Exception:  # noqa: BLE001 — unreadable is not clean
        return False
    if not deploy:
        return False
    compute = lambda: _moved_only_by_catch_up(ep, card_sha, head, deploy)  # noqa: E731
    if not (_full_sha(card_sha) and _full_sha(head) and _full_sha(deploy)):
        return compute()[0]
    return _MOVED.get(("moved", _impls(ep), card_sha, head, deploy), compute)


def _moved_only_by_catch_up(ep, card_sha: str, head: str, deploy: str) -> tuple[bool, bool]:
    """(answer, definitive). Only an answer every git step actually gave is
    definitive (kept by the memo); a git error or a not-yet-fetched object is
    False for now and asked again next read."""
    try:
        if not _ancestor_memo(ep, card_sha, head):
            return False, False               # maybe just not fetched yet
        if head.lower().startswith(card_sha.lower()):
            return False, True                # not moved at all
        r = _git_run(["rev-list", "--no-merges", f"{card_sha}..{head}",
                      "--not", deploy], timeout=60)
        if r.returncode != 0:
            return False, False
        if r.stdout.strip():
            return False, True                # a commit of the branch's own
        # Only merges NOT already on deploy: a merge deploy already carries
        # (another branch's hand-resolved merge, pulled in by the catch-up)
        # was reviewed when it shipped, and is not this branch's content.
        # Without --not, every catch-up past such a merge read as an edit
        # and auto-ship never re-offered the head.
        r = _git_run(["rev-list", "--merges", "--parents",
                      f"{card_sha}..{head}", "--not", deploy], timeout=60)
        if r.returncode != 0:
            return False, False
        for line in r.stdout.split("\n"):
            parts = line.split()
            if not parts:
                continue
            if len(parts) != 3:
                return False, True            # octopus: not a catch-up
            m, p1, p2 = parts
            mt = _git_run(["merge-tree", "--write-tree", "--no-messages",
                           p1, p2], timeout=60)
            if mt.returncode == 1:
                return False, True            # the merge needed a resolution
            if mt.returncode != 0:
                return False, False
            clean = (mt.stdout.split("\n") or [""])[0].strip()
            tree = _git("rev-parse", f"{m}^{{tree}}")
            if not clean or not tree:
                return False, False
            if clean != tree:
                return False, True            # something was edited in the merge
        return True, True
    except Exception:  # noqa: BLE001 — unreadable is not clean
        return False, False


def _is_engine_candidate(branch: str) -> bool:
    """A ref the promotion engine publishes for its own gate run, never a
    branch a human cut: ``selfmod/batch-…`` (the double ``batch-batch-`` spelling
    is the engine's, kept)."""
    import re as _re
    name = branch.removeprefix(f"{_PREFIX}")
    return bool(_re.match(r"(batch-)+\d+-\d+$", name))


# Git facts memoised by CONTENT ADDRESS (for /pending;
# then for the branch page and the auto-ship queue). Every key is made
# of shas, so an entry can never go stale: a moved branch or deploy tip is a
# NEW key, and the old entry just ages out of the LRU. Ledger state
# (approved / shipping / task / events) and GitHub's statuses are never in
# here — they change without any sha moving.
#
# Why (seen in prod): while a batch's gates ran (chrome,
# makensis, ffmpeg, git at ~95% CPU) GET /branch/<b> took p50 2.7s / max 4.0s,
# each branch was fetched 3x in the same 2 minutes, and /auto_ship/queue took
# 6.8s — with the event loop 1-4% busy. Each read spawned ~15-20 git
# processes (two `git log -1` per commit, merge-base, diff, cherry, ...) into
# a CPU-starved box. With the memo a repeat read spawns ONE `git rev-parse`.
#
# Every key also carries the git/engine callables in use (``_impls``): they are
# what the result is a function of, and it keeps a test's fake git from ever
# answering for another test's (or the real) git.

import collections  # noqa: E402

_GIT_FACTS_MAX = 256
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _full_sha(s: str) -> bool:
    return bool(_SHA_RE.match(s or ""))


class _ShaMemo:
    """A bounded LRU of content-addressed results with SINGLE-FLIGHT: N
    concurrent callers for one key run ``compute`` once and all get its answer.

    ``compute()`` returns ``(value, cacheable)``. A value that is not cacheable
    (git errored, a missing object) is still handed to the callers that were
    waiting on that same flight, but never kept: the next read recomputes."""

    def __init__(self, maxsize: int | None = None):
        self.maxsize = maxsize          # None: the module's _GIT_FACTS_MAX, read live
        self.data: "collections.OrderedDict" = collections.OrderedDict()
        self._lock = threading.Lock()
        self._flights: dict = {}

    def get(self, key, compute):
        with self._lock:
            if key in self.data:
                self.data.move_to_end(key)
                return self.data[key]
            flight = self._flights.get(key)
            leader = flight is None
            if leader:
                flight = self._flights[key] = {"done": threading.Event()}
        if not leader:
            flight["done"].wait()
            if "error" in flight:
                raise flight["error"]
            return flight["value"]
        cacheable = False
        try:
            value, cacheable = compute()
            flight["value"] = value
        except BaseException as e:  # noqa: BLE001 — re-raised to every waiter
            flight["error"] = e
            raise
        finally:
            with self._lock:
                if "value" in flight and cacheable:
                    self.data[key] = value
                    self.data.move_to_end(key)
                    cap = _GIT_FACTS_MAX if self.maxsize is None else self.maxsize
                    while len(self.data) > cap:
                        self.data.popitem(last=False)
                self._flights.pop(key, None)
            flight["done"].set()
        return value

    def clear(self) -> None:
        with self._lock:
            self.data.clear()


def _impls(ep) -> tuple:
    return (_git, _git_run, getattr(ep, "_is_ancestor", None),
            getattr(ep, "branch_signals", None))


_GIT_FACTS = _ShaMemo()
_git_facts = _GIT_FACTS.data      # the name tests and older callers clear
_git_facts_lock = threading.Lock()   # kept for importers; the memo has its own
_PAGE_FACTS = _ShaMemo()
_SIGNALS = _ShaMemo()
_ANCESTOR = _ShaMemo()
_CATCH_UP = _ShaMemo()
_MOVED = _ShaMemo()


def _clear_git_memos() -> None:
    for m in (_GIT_FACTS, _PAGE_FACTS, _SIGNALS, _ANCESTOR, _CATCH_UP, _MOVED):
        m.clear()


def _signals_memo(ep, branch: str, sha: str, deploy_sha: str) -> dict:
    """``ep.branch_signals`` memoised on (sha, deploy). Raises like the engine
    does; a raise is never kept."""
    if not (_full_sha(sha) and _full_sha(deploy_sha)):
        return ep.branch_signals(branch, sha, deploy_sha)
    return _SIGNALS.get(("signals", _impls(ep), sha, deploy_sha),
                        lambda: (ep.branch_signals(branch, sha, deploy_sha), True))


def _ancestor_memo(ep, a: str, b: str) -> bool:
    """``ep._is_ancestor`` memoised for two full shas. Only a YES is kept: a
    no is also what git answers for an object it has not fetched yet, and that
    must not outlive the fetch."""
    if not (_full_sha(a) and _full_sha(b)):
        return bool(ep._is_ancestor(a, b))
    return _ANCESTOR.get(("anc", _impls(ep), a, b), lambda: (
        (lambda r: (r, r))(bool(ep._is_ancestor(a, b)))))


def _parse_commits(out: str) -> tuple[list[dict], list[str]]:
    """(commits, authorizers) from ``git log --format=%x1e%H%x00%s%x00%B``."""
    commits, authorizers = [], []
    for rec in out.split("\x1e"):
        c, _, rest = rec.partition("\x00")
        c = c.strip()
        if not c:
            continue
        subject, _, body = rest.partition("\x00")
        commits.append({"sha": c[:12], "subject": subject.strip(),
                        "authorized_by": "Authorized-By:" in body})
        for who in _AUTHORIZED_BY.findall(body):
            if who not in authorizers:
                authorizers.append(who)
    return commits, authorizers


def _branch_git_facts_full(ep, branch: str, sha: str, deploy_sha: str) -> tuple:
    """(commits, fast_forward, behind, signals, authorizers)."""
    def compute():
        commits, authorizers = _parse_commits(_git(
            "log", "--no-merges", "--format=%x1e%H%x00%s%x00%B",
            f"{deploy_sha}..{sha}"))
        if not commits:
            return ([], False, 0, {}, []), True
        ff = _ancestor_memo(ep, deploy_sha, sha)
        behind = 0 if ff else int(_git("rev-list", "--count", f"{sha}..{deploy_sha}") or 0)
        try:
            signals = _signals_memo(ep, branch, sha, deploy_sha)
        except Exception:  # noqa: BLE001 — signals are advisory
            return (commits, ff, behind, {}, authorizers), False  # retry next read
        return (commits, ff, behind, signals, authorizers), True
    return _GIT_FACTS.get((branch, sha, deploy_sha, _impls(ep)), compute)


def _branch_git_facts(ep, branch: str, sha: str, deploy_sha: str) -> tuple:
    """(commits, fast_forward, behind, signals) for ``branch`` at ``sha``
    against the deploy tip ``deploy_sha``."""
    return _branch_git_facts_full(ep, branch, sha, deploy_sha)[:4]


def _branch_page_facts(ep, branch: str, sha: str, deploy_sha: str) -> dict | None:
    """Everything git says on the promotion page for ``branch`` at ``sha``
    against ``deploy_sha`` — None when the branch has nothing the deploy
    branch lacks. Memoised + single-flight on the two shas."""
    def compute():
        commits, ff, behind, signals, authorizers = _branch_git_facts_full(
            ep, branch, sha, deploy_sha)
        if not commits:
            return None, True
        merge_base = _git("merge-base", deploy_sha, sha)
        files = []
        for line in _git("diff", "--name-status",
                         f"{merge_base or deploy_sha}..{sha}").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                entry = {"status": parts[0], "path": parts[-1]}
                if len(parts) > 2:        # a rename carries both paths
                    entry["from"] = parts[1]
                files.append(entry)
        # A git that could not answer merge-base is not pinned.
        return ({"commits": commits, "authorizers": authorizers, "files": files,
                 "fast_forward": ff, "behind": behind, "signals": signals},
                bool(merge_base))
    return _PAGE_FACTS.get(("page", branch, sha, deploy_sha, _impls(ep)), compute)


# GitHub's statuses for a sha DO change (pending -> success) without any sha
# moving, so they get only a few seconds: enough that a page fetched three
# times at once asks GitHub once, never long enough to show a stale run.
GITHUB_STATUS_TTL_SECS = 10
_GH_STATUS: dict = {}
_GH_STATUS_LOCK = threading.Lock()
_GH_FLIGHT = _ShaMemo(maxsize=0)   # single-flight only, keeps nothing


def _github_status_cached(ep, head: str) -> dict:
    fn = ep._github_commit_status
    key = (fn, head)
    now = time.monotonic()
    with _GH_STATUS_LOCK:
        hit = _GH_STATUS.get(key)
        if hit and now - hit[0] < GITHUB_STATUS_TTL_SECS:
            return hit[1]
    payload = _GH_FLIGHT.get(key, lambda: (fn(head), False))
    with _GH_STATUS_LOCK:
        for k in [k for k, v in _GH_STATUS.items()
                  if now - v[0] >= GITHUB_STATUS_TTL_SECS]:
            _GH_STATUS.pop(k, None)
        _GH_STATUS[key] = (time.monotonic(), payload)
    return payload


def _pending_approved(batch, ep, branch: str, sha: str) -> bool:
    conn = batch.conn()
    if conn is not None:
        try:
            return conn.execute(
                "SELECT 1 FROM selfmod_promotions WHERE branch = ? AND sha = ?"
                " AND status = 'approved' LIMIT 1", (branch, sha)).fetchone() is not None
        except Exception:  # noqa: BLE001 — fall back to the engine's own read
            pass
    return bool(ep._pending_approval(branch, sha))


def _pending_branches(ep) -> list[dict]:
    """Every selfmod branch with commits the deploy branch lacks — INCLUDING
    ones that have fallen behind it. Previously, a behind branch was
    dropped from this list, so Settings said "nothing waiting" while the
    thread card for the same branch showed an Approve button. The engine now
    catches a behind branch up at approval, so behind is a fact to show
    (`behind`, `fast_forward`), not a reason to hide it."""
    deploy = ep.DEPLOY_BRANCH
    deploy_sha = _git("rev-parse", f"origin/{deploy}")
    out = []
    # ONE ledger connection for the whole list (until recently: three per
    # branch, each running the engine's CREATE TABLE/INDEX IF NOT EXISTS).
    with status_batch(ep) as batch:
        # Name AND sha from one for-each-ref, and each branch's commits
        # (subject + body) from one `git log` — previously, every commit
        # of every branch cost two `git log -1` and every branch a `rev-parse`.
        for line in _git("for-each-ref", "--format=%(refname:short) %(objectname)",
                         f"refs/remotes/origin/{ep.BRANCH_PREFIX}*").splitlines():
            ref, _, sha = line.partition(" ")
            branch = ref.removeprefix("origin/")
            # The engine's own batch candidate (selfmod/batch-<id>, published
            # only so GitHub can gate the combined commit) is not a thing to
            # approve. Listed, it got tapped: a second
            # engine queued to ship a combined commit that had just failed.
            if _is_engine_candidate(branch):
                continue
            sha = sha.strip() or _git("rev-parse", f"origin/{branch}")
            if not sha or not deploy_sha:
                continue
            commits, ff, behind, signals = _branch_git_facts(ep, branch, sha, deploy_sha)
            if not commits:
                continue
            out.append({
                "branch": branch, "sha": sha, "commits": [dict(c) for c in commits],
                "approved": _pending_approved(batch, ep, branch, sha),
                "shipping": _shipping_now(ep, branch, batch.conn()),
                "fast_forward": ff, "behind": behind,
                "task_number": batch.task_for_branch(branch),
                **signals,
            })
    return out


@router.post("/retire")
async def retire(request: Request):
    """A super admin declares a waiting branch dead: deleted on origin,
    recorded, and the thread card flips to 'retired'."""
    email, err = _require_super_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    branch = str((body or {}).get("branch") or "").strip()
    reason = str((body or {}).get("reason") or "").strip()
    if not branch or any(ch in branch for ch in " \t\n;&|$`") or branch.startswith("-"):
        return JSONResponse({"error": "branch_required"}, status_code=400)
    # As the checkout's OWNER, like every other git action here: in-process
    # this ran as root and the delete silently failed.
    try:
        r = _run_engine("--branch", branch, "--retire", email, "--reason", reason[:300], timeout=120)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": "engine_unavailable", "detail": str(e)[:400]}, status_code=503)
    if r.returncode == 3:
        return JSONResponse({"error": "refused", "detail": _engine_error(r)}, status_code=403)
    if r.returncode != 0:
        return JSONResponse({"error": "engine_failed", "detail": _engine_error(r)}, status_code=500)
    try:
        out = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        out = {"ok": True, "branch": branch}
    # Prove it: the branch must be gone from origin, or this is not a retire.
    argv, env = _as_owner(["git", "ls-remote", "--heads", "origin", branch], {})
    chk = subprocess.run(argv, cwd=str(_git_root()), capture_output=True, text=True, timeout=60, env=env)
    if chk.stdout.strip():
        return JSONResponse({"error": "still_on_origin",
                             "detail": f"{branch} is still on origin after the delete"}, status_code=500)
    log.info("selfmod: branch retired %s by %s", branch, email)
    return out


# ---------------------------------------------------------------------------
# Auto-ship self-heal: with auto-ship on, no further taps are needed. If every
# tap launched its OWN single-branch promoter, several would queue FIFO on the deploy lock, each re-running the
# ~50 min gate inside it after the deploy branch moved. With auto-ship on, an
# approval made while a promoter is running or queued is RECORDED but not
# launched, and the auto-ship poll drains every approved-but-not-running row
# into ONE batch (one candidate, one gate run, one restart).
# ---------------------------------------------------------------------------

IDLE_APPROVAL_GRACE_SECS = 30          # a just-launched promoter shows up in /proc by then
IDLE_APPROVAL_LOOKBACK_SECS = 86400
ENV_AUTO_RETRIES = 1                   # per (branch, sha), after a clean self-heal pass
WAITER_MAX_QUEUED_SECS = 1800
ENV_REFUSAL_PREFIX = "environmental refusal"
MERGE_FAILED_MARKER = "merge FAILED (not a conflict)"


def auto_ship_on_for(store, email: str) -> bool:
    """Instance switch on AND this person's own "Auto-ship mine" toggle on.
    Any lookup failure is a no (the tap then behaves exactly as before)."""
    if store is None or not email:
        return False
    try:
        base = store._base if hasattr(store, "_base") else store
        from . import tasks as _t
        if not _t.auto_ship_config(base).get("enabled"):
            return False
        return bool((base.get_user_settings(email) or {}).get("auto_ship_own_promotions"))
    except Exception:  # noqa: BLE001
        return False


def _defer_to_batch(store, email: str) -> bool:
    """Record-only (no launch) when auto-ship owns the queue and a promoter is
    already running or queued. None from /proc = assume one is (fail closed:
    never stack a second promoter on an unknown)."""
    if not auto_ship_on_for(store, email):
        return False
    running = _promoting_branches()
    return running is None or bool(running)


_DEFERRED_NOTE = ("Approved. A promotion is already running, so this joins the "
                  "next auto-ship batch (one combined gate run) instead of "
                  "queuing its own — nothing else to tap.")


def is_env_refusal_detail(detail: str | None) -> bool:
    d = str(detail or "")
    return d.startswith(ENV_REFUSAL_PREFIX) or MERGE_FAILED_MARKER in d


def env_refusals_at(conn, branch: str, sha: str, *, since: int) -> int:
    rows = conn.execute(
        "SELECT detail FROM selfmod_promotions WHERE branch = ? AND sha = ?"
        " AND status = 'refused' AND created_at > ?", (branch, sha, since)).fetchall()
    return sum(1 for (d,) in rows if is_env_refusal_detail(d))


def env_retry_state(ep, branch: str, sha: str, *, now: int | None = None) -> dict:
    """How many environmental refusals this (branch, sha) has had in the last
    day, and whether an approval is still open to retry it with."""
    now = int(now or time.time())
    conn = ep._conn()
    try:
        n = env_refusals_at(conn, branch, sha, since=now - IDLE_APPROVAL_LOOKBACK_SECS)
        open_row = conn.execute(
            "SELECT id FROM selfmod_promotions WHERE branch = ? AND status = 'approved'"
            " AND decided_at IS NULL ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
    finally:
        conn.close()
    return {"count": n, "open_approval": bool(open_row)}


def _origin_head_sha(branch: str) -> str:
    return _git("rev-parse", "--verify", "--quiet", f"origin/{branch}")


def idle_approvals(ep, owner: str | None, *, running, now: int | None = None,
                   head_of=None, repo_problems=None) -> list[dict]:
    """Approved rows nothing is running: open ('approved', no decision),
    approved by ``owner`` (None = anyone), past the launch grace, branch not
    in ``running`` and its origin head still the approved commit. A newer
    CONTENT refusal or outcome excludes a row; a newer ENVIRONMENTAL refusal
    allows ENV_AUTO_RETRIES retries, and only after a clean, chown-free
    writability check of the repo (``repo_problems``). ``running`` None
    (procfs unreadable) returns [] — fail closed."""
    if running is None:
        return []
    now = int(now or time.time())
    head_of = head_of or _origin_head_sha
    who = (owner or "").strip().lower()
    conn = ep._conn()
    out: list[dict] = []
    try:
        rows = conn.execute(
            "SELECT id, branch, sha, approver, created_at FROM selfmod_promotions"
            " WHERE status = 'approved' AND decided_at IS NULL AND created_at > ?"
            " ORDER BY id DESC", (now - IDLE_APPROVAL_LOOKBACK_SECS,)).fetchall()
        seen: set[str] = set()
        for rid, branch, sha, approver, created in rows:
            if branch in seen:
                continue
            seen.add(branch)
            if who and (approver or "").strip().lower() != who:
                continue
            if branch in running or now - int(created or 0) < IDLE_APPROVAL_GRACE_SECS:
                continue
            newer = conn.execute(
                "SELECT status, detail FROM selfmod_promotions WHERE branch = ?"
                " AND id > ?", (branch, rid)).fetchall()
            if any(st in ("promoted", "superseded", "retired", "rolled_back", "killed")
                   or (st == "refused" and not is_env_refusal_detail(d))
                   for st, d in newer):
                continue
            n_env = env_refusals_at(conn, branch, sha,
                                    since=now - IDLE_APPROVAL_LOOKBACK_SECS)
            out.append({"id": rid, "branch": branch, "sha": sha,
                        "approver": approver, "since": int(created or 0),
                        "env_refusals": n_env})
    finally:
        conn.close()
    keep: list[dict] = []
    problems = None
    for r in out:
        if r["env_refusals"] > ENV_AUTO_RETRIES:
            continue                 # retried already: the bell path owns it
        if r["env_refusals"]:
            if problems is None:
                try:
                    problems = (repo_problems or ep.repo_write_problems)()
                except Exception as e:  # noqa: BLE001 — unknown is not clean
                    problems = [f"writability check failed: {e}"]
            if problems:
                continue
        head = head_of(r["branch"])
        if not head or head != r["sha"]:
            continue                 # gone (shipped) or moved (new content, fresh card)
        keep.append(r)
    return keep


def _proc_start_epoch(pid: int) -> float | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        ticks = int(stat.rsplit(")", 1)[1].split()[19])
        btime = next(int(ln.split()[1]) for ln in
                     Path("/proc/stat").read_text().splitlines()
                     if ln.startswith("btime "))
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except Exception:  # noqa: BLE001
        return None


def deploy_waiters(ep, *, now: float | None = None) -> list[dict] | None:
    """Live promoters QUEUED for the deploy lock (tickets in its queue dir),
    the holder excluded. None when the queue cannot be read."""
    now = float(now or time.time())
    qd = ep._deploy_queue_dir()
    try:
        tickets = sorted(qd.iterdir())
    except FileNotFoundError:
        return []
    except OSError:
        return None
    try:
        m = re.search(r"pid=(\d+)", Path(ep.LOCK_PATH).read_text())
        holder = int(m.group(1)) if m else None
    except OSError:
        holder = None
    out = []
    for t in tickets:
        try:
            ns, pid_s = t.name.split("-", 1)
            pid, since = int(pid_s), int(ns) / 1e9
        except ValueError:
            continue
        if pid == holder or not ep._ticket_live(t, now, ep.DEPLOY_TICKET_STALE_SECS):
            continue
        try:
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode(
                "utf-8", "replace").split("\0")
        except OSError:
            continue
        if not any(a.endswith("neo_promote.py") for a in argv) or "--check" in argv:
            continue
        out.append({"pid": pid, "since": since, "argv": argv})
    return out


def coalesce_stuck_waiters(ep, *, others: int = 0, now: float | None = None,
                           kill=None, waiters=None,
                           max_wait: float = WAITER_MAX_QUEUED_SECS,
                           engine_mtime: float | None = None,
                           started=None) -> list[int]:
    """The stuck-queue watchdog. More than one promoter waiting on the deploy
    lock, or one waiting longer than ``max_wait`` while other approved work
    is idle (``others``), is the pile-up: each would re-gate for
    ~50 min under the lock, one after another. SIGTERM them — killed at
    'queued' they keep their approvals (tools/neo_promote.py
    PRE_MERGE_KILL_STAGES) — and the next auto-ship tick drains every one into
    a single batch once the holder finishes.

    Only a waiter started AFTER the engine file's mtime is touched: an older
    one may run engine code that still burns its approval on a kill."""
    now = float(now or time.time())
    waiters = deploy_waiters(ep, now=now) if waiters is None else waiters
    if not waiters:
        return []
    oldest = now - min(w["since"] for w in waiters)
    if not (len(waiters) > 1 or (oldest > max_wait and others > 0)):
        return []
    if engine_mtime is None:
        try:
            engine_mtime = Path(ep.__file__).stat().st_mtime
        except (OSError, AttributeError, TypeError):
            engine_mtime = None
    started = started or _proc_start_epoch
    kill = kill or os.kill
    killed: list[int] = []
    for w in waiters:
        st = started(w["pid"])
        if engine_mtime is None or st is None or st < engine_mtime:
            log.warning("auto-ship watchdog: not stopping waiter pid %s (started "
                        "before the current engine, or unknown)", w["pid"])
            continue
        try:
            kill(w["pid"], signal.SIGTERM)
            killed.append(w["pid"])
        except ProcessLookupError:
            continue
        except OSError as e:
            log.warning("auto-ship watchdog: SIGTERM %s failed: %s", w["pid"], e)
    if killed:
        log.warning("auto-ship watchdog: %d promoter(s) queued on the deploy lock "
                    "(oldest %.0fs) — stopped %s; their approvals stay open and the "
                    "next tick ships them as ONE batch", len(waiters), oldest, killed)
    return killed


def approve_and_launch(branch: str, want: str, email: str, *,
                       store=None) -> tuple[int, dict]:
    """The approval, start to finish, for ANY surface (settings panel, thread
    card): provenance as the owner (catching a behind branch up, signed by
    this approver) → record the approval pinned to the head → launch the
    promotion outside this process. Returns (http_status, payload)."""
    status, payload = _approve_branch(branch, want, email)
    if status != 200:
        return status, payload
    if payload.get("already_shipped"):
        # Nothing to launch — the commit named on the card is already on the
        # deploy branch. Launching here would re-run --check-provenance on
        # the same branch ref and hit the exact "couldn't find remote ref" /
        # "nothing the deploy branch lacks" refusal this short-circuit exists
        # to avoid.
        return 200, payload
    sha, rid = payload["sha"], payload.get("approval_id")
    if _defer_to_batch(store, email):
        log.info("selfmod: approval of %s at %s by %s deferred to the next "
                 "auto-ship batch (a promoter is running)", branch, sha[:12], email)
        return 200, {"ok": True, "approval_id": rid, "branch": branch, "sha": sha,
                     "caught_up_from": payload.get("caught_up_from"),
                     "deferred": True, "note": _DEFERRED_NOTE}
    try:
        launched = _launch_promotion(branch, sha, email)
    except Exception as e:  # noqa: BLE001
        log.warning("selfmod: could not launch promotion: %s", e)
        return 500, {"error": "launch_failed", "approval_id": rid, "detail": str(e)[:600],
                     "note": "The approval is recorded; run the promotion from a "
                             "terminal: tools/neo_promote.py --branch " + branch}
    log.info("selfmod: promotion launched branch=%s sha=%s by=%s via=%s",
             branch, sha[:12], email, launched.get("runner"))
    return 200, {"ok": True, "approval_id": rid, "branch": branch, "sha": sha,
                 "caught_up_from": payload.get("caught_up_from"), **launched,
                 "note": "Gates re-run in full (including tests) before anything "
                         "merges. Neo restarts on success; an unhealthy restart "
                         "rolls itself back. Poll /api/selfmod/history."}


def _approve_branch(branch: str, want: str, email: str) -> tuple[int, dict]:
    """Provenance + the recorded approval, WITHOUT launching anything — the
    shared front half of the single button and the batch button."""
    if not branch or any(ch in branch for ch in " \t\n;&|$`") or branch.startswith("-"):
        return 400, {"error": "branch_required"}
    want = (want or "").strip()
    ep = _promoter()
    if (flight := _shipping_now(ep, branch)):
        return 409, {"error": "already_shipping", "branch": branch,
                     "sha": flight["sha"], "since": flight["since"],
                     "detail": "A promotion of this branch is already running "
                               f"({flight['sha'][:12]}, approved by "
                               f"{flight['approver']}). Wait for it to finish — "
                               "approving again ships nothing and refuses on the "
                               "branch the first run has already merged."}
    if want:
        # GROUND TRUTH FIRST, before touching the branch ref at all.
        # --check-provenance keys everything off the BRANCH — but a commit
        # can reach the deploy branch without this engine ever recording it
        # there (hand-committed straight onto the deploy branch, folded in by
        # a sibling branch's catch-up merge). A stale card's tap for that
        # branch then hit --check-provenance's `git fetch origin <branch>`,
        # which raised a raw "couldn't find remote ref" refusal for work that
        # had ALREADY SHIPPED (rollback-bug1-bug2, never
        # pushed to origin at all). Check the one fact every path shares
        # before asking the branch ref anything.
        try:
            argv, env = _as_owner(["git", "fetch", "--quiet", "origin", ep.DEPLOY_BRANCH], {})
            subprocess.run(argv, cwd=str(_git_root()), capture_output=True, text=True,
                           timeout=60, env=env)
        except Exception:  # noqa: BLE001 — a stale local ref still beats a crash
            log.warning("selfmod: deploy-branch fetch failed before approve",
                        exc_info=True)
        deploy_tip = _git("rev-parse", f"origin/{ep.DEPLOY_BRANCH}")
        if deploy_tip and ep._is_ancestor(want, deploy_tip):
            return 200, {"ok": True, "already_shipped": True, "branch": branch,
                         "sha": want,
                         "detail": f"{want[:12]} is already on {ep.DEPLOY_BRANCH} "
                                   "— nothing to ship."}
    try:
        r = _run_engine("--branch", branch, "--check-provenance", "--approver", email,
                        timeout=300)
    except Exception as e:  # noqa: BLE001
        return 503, {"error": "engine_unavailable", "detail": str(e)[:400]}
    if r.returncode == 3:
        return 409, {"error": "refused", "detail": _engine_error(r)}
    if r.returncode != 0:
        return 500, {"error": "engine_failed", "detail": _engine_error(r)}
    try:
        head = json.loads(r.stdout.strip().splitlines()[-1])
        sha = str(head["sha"])
    except Exception:  # noqa: BLE001
        return 500, {"error": "engine_failed",
                     "detail": f"unreadable engine output: {r.stdout[-300:]}"}
    # An approval names a COMMIT. If the caller is looking at an older head,
    # say so rather than shipping something they haven't seen. A catch-up
    # merge is the one sanctioned way the head moves: the approver saw
    # `caught_up_from`, and the merge added nothing but the deploy branch.
    if want and not _head_matches(want, head):
        return 409, {"error": "branch_moved", "approved_sha": want, "head_sha": sha,
                     "detail": "The branch moved since you looked. Re-check and "
                               "approve the new head."}
    r = _run_engine("--branch", branch, "--record-approval", email, "--sha", sha)
    if r.returncode == 3:
        return 403, {"error": "refused", "detail": _engine_error(r)}
    if r.returncode != 0:
        return 500, {"error": "engine_failed", "detail": _engine_error(r)}
    try:
        rid = int(json.loads(r.stdout.strip().splitlines()[-1])["approval_id"])
    except Exception:  # noqa: BLE001
        rid = None
    return 200, {"ok": True, "approval_id": rid, "branch": branch, "sha": sha,
                 "caught_up_from": head.get("caught_up_from")}


@router.post("/promote")
async def promote(request: Request):
    email, err = _require_mod_shipper(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    branch = str((body or {}).get("branch") or "").strip()
    want = str((body or {}).get("sha") or "").strip()
    # Off the event loop: git fetch + two engine subprocess runs (up to 300s)
    # froze every user's requests 5-6s per tap.
    status, payload = await asyncio.to_thread(
        approve_and_launch, branch, want, email,
        store=getattr(request.app.state, "store", None))
    return JSONResponse(payload, status_code=status) if status != 200 else payload


@router.post("/stage")
async def stage_to_staging(request: Request):
    """Deploy a waiting selfmod branch to the CONNECTED STAGING SERVER so a
    human can try it before approving it for prod. This is
    NOT an approval and gates nothing — prod promotion still needs its own
    tap on the exact commit."""
    email, err = _require_mod_shipper(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    branch = str((body or {}).get("branch") or "").strip()
    want = str((body or {}).get("sha") or "").strip()
    take_over = bool((body or {}).get("take_over"))
    if not branch or any(ch in branch for ch in " \t\n;&|$`") or branch.startswith("-"):
        return JSONResponse({"error": "branch_required"}, status_code=400)
    try:
        sd = _stager()
        cfg = sd.staging_config()
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": "engine_unavailable", "detail": str(e)[:400]},
                            status_code=503)
    if cfg is None:
        return JSONResponse(
            {"error": "staging_not_configured",
             "detail": "No staging server is connected (NEO_STAGING_SSH / "
                       "NEO_STAGING_URL)."}, status_code=400)
    last = sd.last_for_branch(branch)
    if last and last.get("status") == "staging":
        return JSONResponse(
            {"error": "already_staging", "detail": "A staging deploy of this "
             "branch is already running — wait for it to settle."},
            status_code=409)
    # Staging is a single slot: deploying replaces whoever is on it. Surface
    # that BEFORE launching so the card can ask "deploy anyway?" instead of a
    # silent stomp (two selfmod streams bumped each other). The
    # engine re-checks, so a terminal run gets the same refusal.
    if not take_over:
        occ = sd.occupant()
        if occ and occ.get("branch") != branch:
            return JSONResponse(
                {"error": "staging_occupied", "occupant": occ,
                 "detail": f"Staging is currently running {occ.get('branch')}"
                           f", deployed by {occ.get('requested_by') or 'unknown'}"
                           " — deploying replaces it."},
                status_code=409)
    argv = _stage_argv("--branch", branch,
                       *(["--sha", want] if want else []),
                       "--requested-by", email,
                       *(["--take-over"] if take_over else []))
    try:
        launched = _launch_engine(argv, unit=f"echo-stage-{int(time.time())}")
    except Exception as e:  # noqa: BLE001
        log.warning("selfmod: could not launch staging deploy: %s", e)
        return JSONResponse(
            {"error": "launch_failed", "detail": str(e)[:600],
             "note": "Run it from a terminal: tools/stage_deploy.py --branch "
                     + branch}, status_code=500)
    log.info("selfmod: staging deploy launched branch=%s by=%s via=%s",
             branch, email, launched.get("runner"))
    return {"ok": True, "branch": branch, "url": cfg.url, **launched,
            "note": "Deploying to staging — the card follows it. Staging is a "
                    "look, not an approval; shipping to prod still needs "
                    "Approve & ship."}


_BATCH_MAX = 20


def _batch_note() -> str:
    """What the engine will do with this batch, on this kind of install."""
    try:
        pkg = _promoter()._packaged()
    except Exception:  # noqa: BLE001 — only the wording depends on it
        pkg = False
    how = ("They ship together with one restart, after each passes its checks. A refusal "
           "skips that change; if Neo does not come up healthy, all of them are undone. "
           if pkg else
           "Ships one at a time, each through the full gate. A refusal skips that branch; "
           "a rollback stops the batch. ")
    return how + "Poll /api/selfmod/history for each branch."


def _approve_batch(items: list[dict], email: str, *, also=(),
                   store=None) -> tuple[int, dict]:
    """Approve each selected branch (same front half as the single button —
    provenance, catch-up signed by the approver, approval pinned to the exact
    sha the approver saw), then launch ONE runner that promotes them in order.
    A branch that fails its approval is reported as skipped WITH the reason
    and must not sink the rest."""
    accepted, already_shipped, skipped = [], [], []
    for it in items:
        branch = str((it or {}).get("branch") or "").strip()
        want = str((it or {}).get("sha") or "").strip()
        status, payload = _approve_branch(branch, want, email)
        if status == 200 and payload.get("already_shipped"):
            # Nothing to launch for this one — same reason as
            # approve_and_launch's short-circuit. Must not join `names`
            # below: the batch launcher re-runs --check-provenance per
            # branch, which is exactly the refusal this exists to avoid.
            already_shipped.append({"branch": branch, "sha": payload["sha"],
                                    "detail": payload.get("detail")})
        elif status == 200:
            accepted.append({"branch": branch, "sha": payload["sha"],
                             "approval_id": payload.get("approval_id"),
                             "caught_up_from": payload.get("caught_up_from")})
        else:
            skipped.append({"branch": branch or "(missing)", **payload})
    # ``also``: branches already approved on the record and not running (the
    # auto-ship drain) ride in the SAME launch — one promoter, one batch.
    have = {a["branch"] for a in accepted}
    drained = [b for b in dict.fromkeys(also or ()) if b and b not in have]
    if not accepted and not drained:
        if already_shipped:
            return 200, {"ok": True, "accepted": [], "already_shipped": already_shipped,
                         "skipped": skipped,
                         "note": "Every selected branch is already on the deploy "
                                 "branch — nothing left to ship."}
        return 409, {"error": "nothing_to_ship", "accepted": [], "skipped": skipped}
    names = [a["branch"] for a in accepted] + drained
    if _defer_to_batch(store, email):
        return 200, {"ok": True, "accepted": accepted, "already_shipped": already_shipped,
                     "skipped": skipped, "deferred": True, "note": _DEFERRED_NOTE}
    try:
        launched = _launch_batch(names, email)
    except Exception as e:  # noqa: BLE001
        log.warning("selfmod: could not launch batch: %s", e)
        return 500, {"error": "launch_failed", "accepted": accepted,
                     "already_shipped": already_shipped,
                     "skipped": skipped, "detail": str(e)[:600],
                     "note": "The approvals are recorded; run the batch from a "
                             "terminal: tools/neo_promote.py --batch " + ",".join(names)}
    log.info("selfmod: batch launched branches=%s by=%s via=%s",
             ",".join(names), email, launched.get("runner"))
    return 200, {"ok": True, "accepted": accepted, "already_shipped": already_shipped,
                 "skipped": skipped, **({"drained": drained} if drained else {}),
                 **launched,
                 "note": _batch_note()}


@router.post("/promote_batch")
async def promote_batch(request: Request):
    """One tap, several branches (twelve cards, one click).
    The approvals are still per-branch and per-commit; only the tapping is
    batched. Runs in a worker thread — approving N branches is minutes of
    git subprocess work, and blocking the event loop that long would trip
    the stall watchdog and take Neo down mid-approval."""
    email, err = _require_mod_shipper(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    items = (body or {}).get("branches")
    if not isinstance(items, list) or not items:
        return JSONResponse({"error": "branches_required"}, status_code=400)
    if len(items) > _BATCH_MAX:
        return JSONResponse({"error": "too_many",
                             "detail": f"at most {_BATCH_MAX} branches per batch"},
                            status_code=400)
    from starlette.concurrency import run_in_threadpool
    status, payload = await run_in_threadpool(
        lambda: _approve_batch(items, email,
                               store=getattr(request.app.state, "store", None)))
    return JSONResponse(payload, status_code=status) if status != 200 else payload


# ---------------------------------------------------------------------------
# The thread card: status, approve-from-card, and "Ask Neo to resolve"
# ---------------------------------------------------------------------------

_PHASE_EVENTS = ("approval_card", "approval_requested", "approved", "queued", "caught_up",
                 "approval_carried", "gates_passed", "promoting", "promoted",
                 "rolled_back", "refused",
                 # The run's own lifecycle (an approved run was
                 # killed mid-gate and the card froze on 'approved' — nobody
                 # could tell it had ever launched). "launched" carries the
                 # pid; "suite_running" names the suite and when it started;
                 # the *_queued pair say the gate is waiting for the box-wide
                 # suite slot; "killed" is the terminal state an externally
                 # killed engine now writes instead of going silent;
                 # "checks_passed" ends a preview so the card can stop
                 # spinning on the preview's last suite.
                 "launched", "tests_queued", "tests_still_queued",
                 "suite_running", "killed", "checks_passed")

# Statuses the card renders as a spinner with NO button. One of these that is
# stale — its sha is no longer the branch head, or nothing has happened for
# hours — must decay back to "waiting" so the card offers a fresh Approve
# instead of spinning forever. Crashed promotions leave exactly that
# ghost on a card.
_INFLIGHT_STATUSES = ("approved", "queued", "caught_up", "approval_carried",
                      "gates_passed", "promoting",
                      "launched", "tests_queued", "tests_still_queued",
                      "suite_running")


def _tail_lines(path: Path, n: int) -> list[str]:
    """``path.read_text().splitlines()[-n:]`` without reading the whole file.

    The audit log is ~5 MB (24k lines) and every card poll read
    all of it to keep the last 600. Reads backwards in blocks until more than
    ``n`` newlines are in hand, drops the partial first line (unless the read
    reached the start of the file) and splits what is left — a suffix that
    starts on a line boundary splits into a suffix of the full split, so the
    last ``n`` lines are the same lines."""
    if n <= 0:
        return []
    block = 65536
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        buf = b""
        while pos > 0 and buf.count(b"\n") <= n:
            step = min(block, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
    if pos > 0:
        buf = buf[buf.index(b"\n") + 1:]
    return buf.decode("utf-8").splitlines()[-n:]


def _audit_tail(limit_lines: int = 600) -> list[str]:
    """The last ``limit_lines`` of the audit log and of its fallback.
    Raises only when the engine module cannot be loaded."""
    lines: list[str] = []
    ep = _promoter()
    for path in (Path(ep.AUDIT_LOG), Path(getattr(ep, "AUDIT_FALLBACK", ""))):
        try:
            if str(path) and path.exists():
                lines += _tail_lines(path, limit_lines)
        except (OSError, ValueError):
            continue
    return lines


def _phase_events(lines: list[str]) -> dict[str, list[dict]]:
    """Audit lines -> {branch: phase events, oldest first}."""
    out: dict[str, list[dict]] = {}
    for ln in lines:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("event") not in _PHASE_EVENTS:
            continue
        out.setdefault(rec.get("branch"), []).append(rec)
    for evs in out.values():
        evs.sort(key=lambda r: r.get("ts") or 0)
    return out


def _recent_events(branch: str, limit_lines: int = 600) -> list[dict]:
    """The engine's audit log is append-only jsonl; the tail is enough."""
    try:
        lines = _audit_tail(limit_lines)
    except Exception:  # noqa: BLE001
        return []
    return _phase_events(lines).get(branch, [])


# ---------------------------------------------------------------------------
# One read of the shared facts for MANY cards (the auto-ship panel)
# ---------------------------------------------------------------------------
#
# GET /api/selfmod/auto_ship took 27-41 s on prod: the queue asks
# card_status_payload about every selfmod card of the last week (153 of them),
# and each call rebuilt the same facts from scratch — a full Store for the
# super-admin check (~120 ms: schema + org tables), the whole 5 MB audit log,
# two `git rev-parse` of the deploy tip and one of the branch, a fresh engine
# connection for the ledger row and another for task_for_branch. A
# StatusBatch, installed for the length of one batch read via the
# ``_STATUS_BATCH`` context variable, answers each of those once per read.
# card_status_payload keeps its signature (tests and the per-card poll call it
# bare) and behaves exactly as before when no batch is installed.

import contextvars  # noqa: E402

_STATUS_BATCH: contextvars.ContextVar = contextvars.ContextVar(
    "selfmod_status_batch", default=None)

_UNSET = object()

# How long the Settings panel's queue read (GET /auto_ship) is served from the
# single-flight cache in tasks._waiting_cards_for (``fresh_secs``).
AUTO_SHIP_PANEL_FRESH_SECS = 15


class StatusBatch:
    """Memoised reads for a batch of card_status_payload calls. Not shared
    across requests: build one per batch, ``close()`` it after."""

    def __init__(self, ep=None):
        self.ep = ep if ep is not None else _promoter()
        self._conn = _UNSET
        self._refs: dict[str, str] | None = None
        self._events: dict[str, list[dict]] | None = None
        self._admin: dict[str, bool] = {}
        self._ancestor: dict[tuple[str, str], bool] = {}
        self._signals: dict[tuple[str, str, str], dict] = {}
        self._branch_tasks: dict[str, int] | None = None
        self._staging_cfg = _UNSET
        self._staging_rows: dict[str, dict | None] = {}
        self._staging_conn = _UNSET

    def close(self) -> None:
        for name in ("_conn", "_staging_conn"):
            c = getattr(self, name)
            if c not in (_UNSET, None):
                try:
                    c.close()
                except Exception:  # noqa: BLE001
                    pass
            setattr(self, name, None)

    def conn(self):
        """ONE engine (state.db) connection for every ledger read; None when
        it cannot be opened."""
        if self._conn is _UNSET:
            try:
                self._conn = self.ep._conn()
            except Exception:  # noqa: BLE001 — callers read None as 'no row'
                self._conn = None
        return self._conn

    # git -----------------------------------------------------------------
    def _remote_refs(self) -> dict[str, str] | None:
        """Every origin ref -> sha, from ONE for-each-ref. None when git
        could not list them (each lookup then falls back to rev-parse)."""
        if self._refs is None:
            raw = _git("for-each-ref", "--format=%(objectname) %(refname)",
                       "refs/remotes/origin/")
            refs = {}
            for ln in raw.splitlines():
                sha, _, ref = ln.partition(" ")
                if sha and ref.startswith("refs/remotes/origin/"):
                    refs[ref[len("refs/remotes/origin/"):]] = sha
            self._refs = refs
        return self._refs or None

    def head(self, branch: str) -> str:
        """What ``_git("rev-parse", f"origin/{branch}")`` answers."""
        refs = self._remote_refs()
        if refs is None:
            return _git("rev-parse", f"origin/{branch}")
        return refs.get(branch, "")

    def deploy_tip(self) -> str:
        return self.head(self.ep.DEPLOY_BRANCH)

    def is_ancestor(self, a: str, b: str) -> bool:
        key = (a, b)
        if key not in self._ancestor:
            self._ancestor[key] = _ancestor_memo(self.ep, a, b)
        return self._ancestor[key]

    def signals(self, branch: str, head: str, deploy: str) -> dict:
        key = (branch, head, deploy)
        if key not in self._signals:
            self._signals[key] = _signals_memo(self.ep, branch, head, deploy)
        return self._signals[key]

    # records ---------------------------------------------------------------
    def events(self, branch: str) -> list[dict]:
        if self._events is None:
            try:
                self._events = _phase_events(_audit_tail())
            except Exception:  # noqa: BLE001 — same as _recent_events
                self._events = {}
        return list(self._events.get(branch, []))

    def is_super_admin(self, email: str) -> bool:
        if email not in self._admin:
            self._admin[email] = bool(self.ep._is_super_admin(email))
        return self._admin[email]

    def ledger_row(self, branch: str):
        conn = self.conn()
        if conn is None:
            return None
        try:
            return conn.execute(
                "SELECT status, approver, detail, created_at, decided_at, sha FROM"
                " selfmod_promotions WHERE branch = ? AND status != 'asked'"
                " ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
        except Exception:  # noqa: BLE001
            return None

    def task_for_branch(self, branch: str) -> int | None:
        if self._branch_tasks is None:
            conn = self.conn()
            try:
                if conn is None:
                    raise RuntimeError("no engine connection")
                self._branch_tasks = {
                    b: int(t) for b, t in conn.execute(
                        "SELECT branch, task_number FROM selfmod_branch_tasks")
                    if t is not None}
            except Exception:  # noqa: BLE001 — fall back to the engine's own read
                return self.ep.task_for_branch(branch)
        return self._branch_tasks.get(branch)

    def staging(self, branch: str) -> tuple[bool, dict | None]:
        """What ``_staging_state(branch)`` answers, with the config read once."""
        try:
            sd = _stager()
            if self._staging_cfg is _UNSET:
                self._staging_cfg = sd.staging_config()
            cfg = self._staging_cfg
            if cfg is None:
                return False, None
            if branch not in self._staging_rows:
                self._staging_rows[branch] = (self._staging_last(sd, branch)
                                              if branch else None)
            row = self._staging_rows[branch]
            if row is not None:
                row = {**row, "url": cfg.url}
            return True, row
        except Exception:  # noqa: BLE001 — staging is an option, not a dependency
            log.warning("selfmod: staging state unreadable", exc_info=True)
            return False, None


    def _staging_last(self, sd, branch: str) -> dict | None:
        """sd.last_for_branch on ONE staging-ledger connection per batch
        (its _conn() also runs a CREATE TABLE + commit, per call)."""
        if self._staging_conn is _UNSET:
            try:
                self._staging_conn = sd._conn()
            except Exception:  # noqa: BLE001 — fall back to its own connect
                self._staging_conn = None
        if self._staging_conn is None:
            return sd.last_for_branch(branch)
        try:
            return sd.last_for_branch(branch, conn=self._staging_conn)
        except TypeError:   # an engine without the conn= parameter
            return sd.last_for_branch(branch)


class status_batch:
    """``with status_batch():`` — card_status_payload calls inside share one
    StatusBatch. Nested use reuses the outer batch. ``ep`` (optional) is the
    engine the batch reads through, when the caller already holds one."""

    def __init__(self, ep=None):
        self._ep = ep

    def __enter__(self):
        self._token = None
        cur = _STATUS_BATCH.get()
        if cur is not None:
            self.batch = cur
            return cur
        self.batch = StatusBatch(self._ep)
        self._token = _STATUS_BATCH.set(self.batch)
        return self.batch

    def __exit__(self, *exc):
        if self._token is not None:
            _STATUS_BATCH.reset(self._token)
            self.batch.close()
        return False


def card_status_payload(meta: dict, viewer_email: str | None) -> dict:
    """What the card polls: where this branch is in the gate, who may act."""
    branch = str(meta.get("branch") or "")
    batch = _STATUS_BATCH.get()
    ep = batch.ep if batch is not None else _promoter()
    # The ledger is the record (promoted / rolled_back / approved); the audit
    # log adds the phases in between (caught_up, gates_passed, promoting) and
    # refusals. Read both — the audit file has been unwritable before.
    row = None
    if batch is not None:
        row = batch.ledger_row(branch)
    else:
        try:
            conn = ep._conn()
            try:
                row = conn.execute(
                    "SELECT status, approver, detail, created_at, decided_at, sha FROM"
                    " selfmod_promotions WHERE branch = ? AND status != 'asked'"
                    " ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            row = None
    if batch is not None:
        head = batch.head(branch) if branch else ""
        events = batch.events(branch)
    else:
        head = _git("rev-parse", f"origin/{branch}") if branch else ""
        events = _recent_events(branch)
    last = events[-1] if events else None
    status = (last or {}).get("event") or "waiting"
    if status in ("approval_card", "approval_requested", "checks_passed"):
        status = "waiting"
    detail = None
    if last:
        detail = last.get("reason") or last.get("detail") or last.get("health") or None
        ev = last.get("event")
        if ev == "queued":
            detail = f"waiting for another promotion to finish ({last.get('behind') or '…'})"
        elif ev == "launched":
            detail = f"engine started (pid {last.get('pid') or '?'})"
        elif ev in ("tests_queued", "tests_still_queued"):
            ahead = last.get("ahead")
            detail = ("waiting for the box-wide test slot"
                      + (f" ({ahead} run(s) ahead)" if ahead else "")
                      + (f" — {last.get('waited')}s so far"
                         if last.get("waited") else ""))
        elif ev == "suite_running":
            detail = (f"running the {last.get('suite') or '?'} tests"
                      + (f" ({last.get('label')})" if last.get("label") else ""))
        elif ev == "killed":
            detail = (f"the engine (pid {last.get('pid') or '?'}) was killed "
                      f"by {last.get('by') or 'an external signal'} after "
                      f"'{last.get('stage') or 'launch'}' — it never reached "
                      "a verdict")
    if row:
        r_status, r_approver, r_detail, r_created, r_decided, r_sha = row
        r_ts = r_decided or r_created or 0
        if r_status in ("promoted", "rolled_back", "retired", "refused",
                        "superseded", "killed") and r_ts >= ((last or {}).get("ts") or 0):
            status, detail = r_status, (r_detail or detail)
            last = {"approver": r_approver, "ts": r_ts}
        elif (r_status == "approved"
              and (status == "waiting" or r_ts > ((last or {}).get("ts") or 0))
              and (not head or r_sha == head)):
            # ONLY for the commit the card is showing. An 'approved' row left
            # open by a crashed promotion at an old sha made every card spin
            # "Shipping…" forever, with no button. A stale approval is a fact for
            # the ledger, not a state for the card: the head moved, so the
            # card's job is to offer a fresh yes. An UNRESOLVABLE head trusts
            # the row — staleness must be proven, not presumed (the audit file
            # and the fetch have both been broken before).
            #
            # It also wins over a REFUSAL that is older than it. A refusal is
            # a verdict on a moment, not a property of the branch: once the
            # branch has been approved again at the commit the card is
            # showing, the refusal is history. Without this the card kept
            # rendering a dead refusal and kept offering "Ask Neo to
            # resolve" for work that was already approved (brief-evals: row
            # 523 'approved' 21:29, row 514 'refused' 20:36).
            status = "approved"
            last = {"approver": r_approver, "ts": r_ts}
    if status in _INFLIGHT_STATUSES:
        ev = last or {}
        ev_sha = str(ev.get("sha") or ev.get("to") or "")
        age = int(time.time()) - int(ev.get("ts") or 0)
        moved = bool(ev_sha and head and not head.lower().startswith(ev_sha.lower()))
        if moved or age > _INFLIGHT_MAX_AGE_SECS:
            status, detail = "waiting", None
    approved_idle = False
    if row and branch and head:
        r_status, _a, _d, r_created, r_decided, r_sha = row
        first = (events[-1] if events else {}) or {}
        kept_kill = (first.get("event") == "killed" and first.get("approval_kept"))
        if (r_status == "approved" and not r_decided and r_sha == head
                and (status in ("approved", "launched", "queued", "queue_advanced")
                     or (status == "killed" and kept_kill))
                and int(time.time()) - int(r_created or 0) > IDLE_APPROVAL_GRACE_SECS):
            running = _promoting_branches()
            # None (procfs unreadable) is NOT proof of idleness: keep the
            # spinner rather than tell the owner nothing is running.
            if running is not None and branch not in running:
                # The approval is on record and NOTHING is running it — a
                # promoter killed while queued, or a tap deferred
                # behind a running batch. Not "Shipping…" (a lie) and not a
                # bare Approve button (the approval was not lost): the next
                # auto-ship tick drains it into one batch.
                approved_idle = True
                status = "waiting"
                detail = ("Approved, not running: joins the next auto-ship "
                          "batch (approval kept).")
    # A PROMOTED ROW IS ABOUT ITS SHA, NOT THE BRANCH. A commit pushed while
    # an approved run was shipping (free-personal-account approved
    # at one commit, a newer one pushed mid-batch) is still on the branch, unshipped,
    # after that run settles 'promoted'. The card must go back to waiting for
    # it, not call the newer commit live. Proven by ancestry: the head has to
    # be missing from the deploy tip, so an unreadable tip keeps the verdict.
    if status == "promoted" and row and head and row[5] \
            and not head.lower().startswith(str(row[5]).lower()):
        try:
            tip = (batch.deploy_tip() if batch is not None
                   else _git("rev-parse", f"origin/{ep.DEPLOY_BRANCH}"))
            unshipped = bool(tip) and not (
                batch.is_ancestor(head, tip) if batch is not None
                else _ancestor_memo(ep, head, tip))
        except Exception:  # noqa: BLE001 — keep the recorded verdict
            unshipped = False
        if unshipped:
            status, detail, last = "waiting", None, None
    if status == "waiting":
        # GROUND TRUTH, not the ledger. Every status above comes from rows and
        # events THIS engine wrote — but a commit can reach the deploy branch
        # without the engine ever recording it there: hand-committed straight
        # onto the deploy branch, or folded in by a sibling branch's catch-up
        # merge. That leaves no row and no event, so a card for it said
        # "waiting" forever even though the content was already live
        # (a branch committed straight onto the deploy branch would keep
        # offering Approve). Ancestry against
        # the live deploy tip is the one fact every path shares, so it is the
        # fallback when nothing else has an opinion.
        # The branch head when there is one: a card stamped with an older
        # sha that shipped must not read "promoted" while newer commits on
        # the same branch are still waiting.
        card_sha = head or str(meta.get("sha") or "")
        try:
            deploy_tip = (batch.deploy_tip() if batch is not None
                          else _git("rev-parse", f"origin/{ep.DEPLOY_BRANCH}"))
        except Exception:  # noqa: BLE001 — a bad read here must not crash the card
            deploy_tip = ""
        if card_sha and deploy_tip and (
                batch.is_ancestor(card_sha, deploy_tip) if batch is not None
                else _ancestor_memo(ep, card_sha, deploy_tip)):
            status = "promoted"
            detail = detail or f"already on {ep.DEPLOY_BRANCH}"
    shipping_sha = None
    if status == "waiting" and branch:
        # THE SAME TEST THE TAP MEETS. _approve_branch refuses (409) while
        # _shipping_now says a run of this branch is in flight — whatever
        # commit it is shipping. The stale-approval decay above turns an
        # approval at an OLD sha back into "waiting" the moment the head
        # moves, so a push during a batch made the card offer Approve & ship
        # for a tap the server always refused (
        # free-personal-account: a newer commit pushed mid-batch).
        # While that run is alive the card says what is shipping and that the
        # newer commit goes next; once it settles, this is None again and the
        # card offers the fresh yes for the new head.
        #
        # PROOF, NOT A ROW. _shipping_now trusts a fresh open approval inside
        # its launch grace without asking the lock; an approval at an OLD sha
        # with nothing running (a crashed run) must keep reading
        # "waiting" with the button. So this override also needs the lock /
        # process list to say a promotion of this branch is alive right now.
        flight = _shipping_now(ep, branch,
                               batch.conn() if batch is not None else None)
        if flight and _promoter_alive(ep, branch) is True:
            shipping_sha = str(flight.get("sha") or "")
            status = "promoting"
            approved_idle = False  # a live promoter means it is not idle
            if head and shipping_sha and not head.lower().startswith(shipping_sha.lower()):
                detail = (f"Shipping {shipping_sha[:7]} now. Your newer commit "
                          f"{head[:7]} ships in the next round.")
            else:
                detail = f"Shipping {shipping_sha[:7] or 'this branch'} now."
            last = {"approver": flight.get("approver"), "ts": flight.get("since")}
    try:
        can_approve = bool(viewer_email and (
            batch.is_super_admin(viewer_email) if batch is not None
            else ep._is_super_admin(viewer_email)))
    except Exception:  # noqa: BLE001
        can_approve = False
    signals: dict = {}
    try:
        deploy_sha = (batch.deploy_tip() if batch is not None
                      else _git("rev-parse", f"origin/{ep.DEPLOY_BRANCH}"))
        if head and deploy_sha and status not in ("promoted", "retired"):
            signals = (batch.signals(branch, head, deploy_sha) if batch is not None
                       else _signals_memo(ep, branch, head, deploy_sha))
    except Exception:  # noqa: BLE001
        signals = {}
    staging_available, staging_row = (batch.staging(branch or None)
                                      if batch is not None
                                      else _staging_state(branch or None))
    # The tap's memory, so the card says "Neo is resolving" instead of
    # offering the button again on every reload and in every open tab.
    resolve_ask = None
    if status == "refused" and branch:
        try:
            resolve_ask = ep.live_resolve_ask(branch)
        except Exception:  # noqa: BLE001 — a missing memory costs a button, not the card
            resolve_ask = None
    return {
        "sent": status == "promoted",
        "scheduled_at": None,
        "selfmod": {
            **signals,
            "status": status, "detail": detail,
            "approver": (last or {}).get("approver"),
            "at": (last or {}).get("ts"),
            "head_sha": head, "can_approve": can_approve,
            "task_number": ((batch.task_for_branch(branch) if batch is not None
                             else ep.task_for_branch(branch)) if branch else None),
            "staging_available": staging_available,
            "staging": staging_row,
            # Full Autopilot's auto-commit approved this one without a tap
            # — the card and the "approver" field above
            # are both truthfully the owner's own, but the UI must say
            # AUTOPILOT did it, never imply the owner personally tapped.
            "auto_approved": bool(meta.get("auto_approved")),
            # Why auto-ship has not shipped it yet (window / load / promoting
            # / skipped / refused), stamped by the poller; the card renders it.
            "auto_ship_hold": ({"reason": "approved_idle"} if approved_idle
                               else meta.get("auto_ship_hold") or None),
            "approved_idle": approved_idle,
            "resolve_ask": resolve_ask,
            # Set while an approved run of an OLDER commit of this branch is
            # in flight: the card shows `detail` and offers no button (the
            # tap would 409 "already running").
            "shipping_sha": shipping_sha,
        },
    }


async def approve_from_card(request: Request, task: dict, draft_id: str, meta: dict):
    """The card's Approve & ship — same approval as the settings panel."""
    email, err = _require_super_admin(request)
    if err:
        return err
    branch = str(meta.get("branch") or "")
    # Off the event loop, same as promote().
    status, payload = await asyncio.to_thread(
        approve_and_launch, branch, str(meta.get("sha") or ""), email,
        store=getattr(request.app.state, "store", None))
    if status == 200:
        try:
            store = request.app.state.store
            base = store._base if hasattr(store, "_base") else store
            base.update_vulcan_draft(
                int(task["task_number"]), draft_id,
                draft_meta_json=json.dumps({
                    **meta, "approved_by": email, "approved_at": int(time.time()),
                    "approval_id": payload.get("approval_id"),
                    "sha": payload.get("sha") or meta.get("sha"),
                }))
        except Exception:  # noqa: BLE001 — the ledger is the record; the card is a view
            log.warning("selfmod: card meta update failed", exc_info=True)
        return payload
    return JSONResponse(payload, status_code=status)


# WHAT THE REFUSAL ACTUALLY WANTS. This prompt used to say one thing — "merge
# the deploy branch in and fix the conflicts" — whatever the gate had refused
# for. Once, six refusals in a row were TEST failures on branches that
# were already fast-forward, so the instruction was a no-op and the turn had
# to work out the real job for itself before it could start. The prompt now
# names the job, because the refusal already knows it.
def _resolve_steps(reason: str, branch: str, deploy: str) -> str:
    low = (reason or "").lower()
    if "merge failed (not a conflict)" in low:
        return (
            "This refusal is about the BOX, not the branch: git could not "
            "perform the gate's merge at all and no file was unmerged. Do NOT "
            "merge or rewrite the branch for it.\n"
            "1. Read git's output in the refusal above. If it says "
            "\"insufficient permission\", object dirs under .git/objects are "
            "not writable by the gate's user: an operator must fix ownership "
            "(you cannot, and must not try sudo/chown/chmod).\n"
            "2. Tell the requester exactly that, with the fix the refusal "
            "names, and stop."
        )
    if ("could not restart" in low or "rolled back" in low
            or "unhealthy" in low or "healthz" in low):
        return (
            "This refusal is about the RESTART, not the code: the candidate "
            "merged and passed, then a service did not come back in time and "
            "the engine rolled back. Do not rewrite the branch for it.\n"
            "1. Check `/healthz` and the unit that timed out; if the box is "
            "healthy now, the timeout was the box, not the branch.\n"
            f"2. If the branch is behind `origin/{deploy}`, merge it in (in the "
            "worktree) so BOTH sides' intent survives.\n"
            "3. Only if the branch itself makes that service slow to start "
            "(an import-time hang, a blocking call at boot), fix that."
        )
    if "test(s) fail" in low or "test failures" in low:
        return (
            "This is a TEST refusal, not a merge one. Do NOT assume the branch "
            "is behind — check first.\n"
            "1. Reproduce each named test in a fresh worktree of the branch, "
            "and run the same test on the deploy commit. A test that fails in "
            "both places is not this branch's doing.\n"
            "2. If it fails only on the branch and reproduces, FIX IT.\n"
            "3. If it does not reproduce, say so with the evidence (how many "
            "runs, on which trees) and fix the flake rather than re-rolling "
            "the gate — a test that refuses at random will refuse the next "
            "branch too.\n"
            "4. Only if the branch is genuinely behind, merge "
            f"`origin/{deploy}` into it in that worktree and keep both sides' "
            "intent."
        )
    if "fast-forward" in low or "behind" in low or "conflict" in low:
        return (
            f"The branch is behind. In the worktree, merge `origin/{deploy}` "
            "into it and fix every conflict so BOTH sides' intent survives — "
            "never the other direction, never a rebase, never a force."
        )
    if "authorized-by" in low:
        return (
            "A commit on this branch has no `Authorized-By:` trailer. Rewrite "
            "the offending commit(s) to carry one naming the REQUESTER (not "
            "the model), and push the branch."
        )
    return (
        f"Work out what the refusal above is asking for. If the branch is "
        f"behind, merge `origin/{deploy}` into it in the worktree and fix "
        "every conflict so both sides' intent survives."
    )


def _resolve_prompt(branch: str, reason: str, deploy: str) -> str:
    root = _git_root()
    where = (f"Work in a FRESH selfmod worktree of `{branch}` "
             "(`git worktree add`, never the deployed tree)." if root == _REPO else
             f"This is an installed Neo: its source is the git repo `{root}`. Work in a "
             f"fresh clone (`git clone --branch {branch} {root} <new folder>`), where "
             f"`origin/{deploy}` is what this Neo runs now, and never in `{_REPO}`.")
    return (
        f"The promotion gate refused `{branch}`:\n\n{(reason or '').strip()[:1500]}\n\n"
        f"Resolve it. {where}\n\n"
        + _resolve_steps(reason, branch, deploy)
        + "\n\nA JUDGMENT CALL IS THE ONE THING TO STOP FOR. If both sides "
        "changed the same behaviour and their intents cannot BOTH survive "
        "(keeping one means dropping what the other was for), do not pick a "
        "winner: stop, explain the two intents and the choice in this thread, "
        "and ask — that question is what rings the owner's bell. Anything "
        "mechanical (moved code, renamed helpers, both sides adding things) "
        "you resolve yourself.\n\n"
        "If the branch's work already landed another way (a newer branch "
        "superseded it, or every commit is already on the deploy branch), do "
        "not revive it: say so in this thread and retire it "
        f"(`python3 tools/neo_promote.py --branch {branch} --retire "
        "<requester email> --reason \"superseded by …\"`).\n\n"
        "Otherwise run the test gate, commit with an `Authorized-By:` trailer, "
        f"push the branch, run `tools/neo_promote.py --branch {branch} "
        "--check --task <this task>` and emit the approval card. Do not merge "
        "into the deploy branch and do not run the promotion yourself — the "
        "tap is the approval."
    )


@router.post("/resolve")
async def resolve(request: Request):
    """Hand a refused branch back to Neo, in the thread it came from — the
    human's part stays one tap (they should not be the one
    resolving merges)."""
    email, err = _require_mod_shipper(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    branch = str((body or {}).get("branch") or "").strip()
    reason = str((body or {}).get("reason") or "").strip()
    if not branch or any(ch in branch for ch in " \t\n;&|$`"):
        return JSONResponse({"error": "branch_required"}, status_code=400)
    out = hand_to_resolve(request.app, branch, reason, author=email)
    if out.get("already_asked"):
        out["detail"] = "Neo is already resolving this branch."
    return out


def hand_to_resolve(app, branch: str, reason: str, *, author: str,
                    note: str | None = None, sha: str | None = None) -> dict:
    """Hand a refused (or about-to-be-refused) branch to Neo in the thread it
    came from. The ONE implementation behind the card's "Ask Neo to resolve"
    tap (POST /resolve) and auto-ship's own hand-off
    (tasks.poll_auto_ship_promotions). No Request: the caller has done its own authorisation.

    Returns ``{"ok", "already_asked"?, "task_number", "branch", "asked_at",
    "asked_by"?}``. Raises if the post itself fails (the ask is taken back
    first, so it never outlives a turn that does not exist)."""
    ep = _promoter()
    # ONE tap, ONE turn. The second tap on a branch Neo is already resolving
    # is answered, not obeyed: posting the same refusal again costs a whole
    # turn and tells Neo nothing it does not already have. Repeated
    # taps must start only one turn, so this endpoint remembers the ask even
    # when the UI re-offers the button. The ask expires the moment the ledger moves on, so a branch
    # that gets refused AGAIN is still one tap away from being handed back.
    if (ask := ep.live_resolve_ask(branch)):
        log.info("selfmod: resolve already in flight branch=%s task=%s asked_by=%s",
                 branch, ask.get("task_number"), ask.get("asked_by"))
        return {"ok": True, "already_asked": True, "branch": branch,
                "task_number": ask.get("task_number"),
                "asked_at": ask.get("asked_at"), "asked_by": ask.get("asked_by")}
    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    tn = ep.task_for_branch(branch)
    task = base.get_task(tn) if tn else None
    if not task:
        import uuid
        web_id = f"web-{uuid.uuid4().hex[:16]}"
        tn, _ = base.get_or_create_task(
            thread_ts=web_id, session_uuid=str(uuid.uuid4()), conversation_id=None,
            local_task_id=web_id, user_message=f"Resolve the merge on {branch}",
            now=int(time.time()), task_kind="dm_claude", owner_email=author)
        task = base.get_task(tn)
        ep.remember_branch_task(branch, int(tn))
    from .tasks import _run_composer_message  # noqa: WPS433
    # Recorded BEFORE the post, so there is no window in which a second tap
    # can pass the guard. The ask is a promise that a turn exists, so a post
    # that raises takes its promise back rather than holding the button
    # hostage until the TTL.
    ask = ep.record_resolve_ask(branch, asked_by=author,
                                task_number=int(task["task_number"]), sha=sha)
    body = _resolve_prompt(branch, reason, ep.DEPLOY_BRANCH)
    if note:
        body = f"{note.strip()}\n\n{body}"
    try:
        _run_composer_message(app=app, store=store, task=dict(task),
                              body=body, author=author)
    except Exception:  # noqa: BLE001 — re-raised; the ask must not outlive it
        ep.clear_resolve_ask(branch)
        raise
    log.info("selfmod: resolve handed to Neo branch=%s task=%s by=%s%s", branch,
             tn, author, " (auto-ship)" if note else "")
    return {"ok": True, "task_number": int(task["task_number"]), "branch": branch,
            "asked_at": ask.get("asked_at")}


def _combine_prompt(ver: str, mods: list[str], author: str) -> str:
    names = ", ".join(mods[:8]) or "a local change"
    tool = f"python3 {_REPO}/tools/neo_packaged.py"
    return (
        f"Neo {ver} is ready to install, but it edits the same lines as a change "
        f"made on this server ({names}), so the install is paused. Prepare one "
        "version that keeps both.\n\n"
        f"1. `{tool} combine --dir <new folder in this workspace>` makes a copy of "
        "the new release with the local changes merged in. It prints the files "
        "left to settle under `conflicts`.\n"
        "2. In each of those files keep what BOTH sides were for and remove the "
        "conflict markers. Read both histories first (`git log -p origin/local -- "
        "<file>`, `git log -p HEAD -- <file>`).\n"
        f"3. `{tool} combine-done --dir <that folder> --authorized-by {author} "
        "--task <this task>` tests it on the new release and posts the approval "
        "card. If it refuses, fix what it names and run it again.\n\n"
        "STOP FOR ONE THING: if the two sides want different behaviour and only "
        "one can survive, do not pick. Explain the two intents and the choice in "
        "this thread, and ask.\n\n"
        "Do not install or promote it yourself: approving the card installs the "
        f"release and the local changes together. Then say in two or three plain "
        "sentences what clashed and how you combined it.")


def offer_combined(app) -> str | None:
    """A release paused on a local change: ask Neo, once per clash, to prepare
    a combined version for approval. Returns the release asked about."""
    from neo.core import org_config as _oc
    from neo.core.paths import data as _data
    ep = _promoter()
    if not ep._packaged():
        return None
    pkg, data = ep._pkg(), Path(_data())
    ver = pkg.waiting(_REPO, data)
    if not ver:
        return None
    store = app.state.store
    base = getattr(store, "_base", store)
    if not _oc.neo_mods_allowed(db=base):
        return None
    author = _oc.primary_user_email(db=base)
    if not author or not ep._is_super_admin(author):
        return None
    # Keyed on the local changes too: retiring or adding one is a new clash.
    key = f"{ver} {pkg.running(_REPO)['head']}"
    memo = data / "promote" / "combine-asked.json"
    if pkg._json(memo).get("key") == key:
        return None
    mods = [str(m.get("name") or "") for m in
            (pkg._json(data / "update-status.json").get("localmods") or {}).get("mods") or []
            if m.get("state") == "conflict"]
    import uuid
    web_id = f"web-{uuid.uuid4().hex[:16]}"
    tn, _ = base.get_or_create_task(
        thread_ts=web_id, session_uuid=str(uuid.uuid4()), conversation_id=None,
        local_task_id=web_id, user_message=f"Combine local changes with Neo {ver}",
        now=int(time.time()), task_kind="dm_claude", owner_email=author)
    from .tasks import _run_composer_message  # noqa: WPS433
    pkg._write_json(memo, {"key": key, "task": int(tn), "at": time.time()})
    try:
        _run_composer_message(app=app, store=store, task=dict(base.get_task(tn)),
                              body=_combine_prompt(ver, [m for m in mods if m], author),
                              author=author)
    except Exception:  # noqa: BLE001 — re-raised; asked again next minute
        memo.unlink(missing_ok=True)
        raise
    log.info("selfmod: asked Neo to combine local changes with %s in task %s", ver, tn)
    return ver


_BRANCH_DATE = re.compile(r"(?:-\d{4}-\d{2}-\d{2})+$")


# --------------------------------------------------------------------------- #
# Stop: halt a promotion that is going off the rails       #
# --------------------------------------------------------------------------- #
#
# The contract with the engine (tools/neo_promote.py): a MARKER FILE per
# branch under the web data dir/promote-stop/, which the engine checks between
# steps and honours where a clean abort exists. This route writes the marker
# first — so an engine we fail to signal still stops at its next step — and
# then deals with the running process by what the ledger says it is doing:
#
#   aborted           nothing running, or stopped before the deploy branch
#                     moved: SIGTERM (or the transient unit stopped), approval
#                     left OPEN so a re-tap can ship it;
#   cancelling_tests  the gate is waiting on GitHub / the suite lock: same,
#                     plus a best-effort cancel of the Actions run;
#   finishing_step    the deploy branch is being moved, services restarted or
#                     health checked: the engine is NOT killed — a half
#                     restart is worse than a finished one — it stops after
#                     the step because the marker is there.
#
# Nothing here settles an approval or touches origin. "Stopped" is a ledger
# row, visible on the card and the promotion page, nothing more.

STOP_DIR = Path(os.environ.get("NEO_PROMOTE_STOP_DIR") or (_web_data_dir() / "promote-stop"))
_STOP_TESTING = frozenset({"github_gate_wait", "tests_queued", "tests_still_queued",
                           "suite_running", "confirming_new_failures", "gate_tiered"})
_STOP_FINISHING = frozenset({"gates_passed", "promoting", "restarting", "healthz",
                             "promoted", "rolled_back"})
_STOP_KILL_AFTER_SECS = 15


def stop_marker_path(branch: str) -> Path:
    return STOP_DIR / branch.replace("/", "__")


def _engine_procs(branch: str) -> list[dict] | None:
    """Live engine processes promoting EXACTLY ``branch`` (``--branch b`` or a
    ``--batch`` list containing b), as ``{pid, argv, unit}``. ``unit`` is the
    transient ``neo-promote-*`` unit (or an older ``echo-promote-*`` one) from the pid's cgroup when there is one.
    Same /proc walk as _promoting_branches; None when procfs is unreadable."""
    try:
        pids = [d.name for d in Path("/proc").iterdir() if d.name.isdigit()]
    except OSError:
        return None
    out: list[dict] = []
    for pid in pids:
        try:
            argv = (Path("/proc") / pid / "cmdline").read_bytes().decode(
                "utf-8", "replace").split("\0")
        except OSError:
            continue
        if not any(a.endswith("neo_promote.py") for a in argv) or "--check" in argv:
            continue
        names: set[str] = set()
        for flag in ("--branch", "--batch"):
            if flag in argv:
                i = argv.index(flag)
                if i + 1 < len(argv):
                    names.update(x for x in argv[i + 1].split(",") if x)
        if branch not in names:
            continue
        unit = None
        try:
            cg = (Path("/proc") / pid / "cgroup").read_text()
            m = re.search(r"((?:neo|echo)-promote-[^/\s]+)\.service", cg)
            if m:
                unit = m.group(1)
        except OSError:
            pass
        out.append({"pid": int(pid), "argv": argv, "unit": unit})
    return out


def _newest_event(branch: str) -> str | None:
    """The engine's most recent ledger event for ``branch`` — ANY event, not
    just the card's phase set, because the stop decision hinges on gate and
    restart events the card never shows."""
    try:
        ep = _promoter()
        paths = (Path(ep.AUDIT_LOG), Path(getattr(ep, "AUDIT_FALLBACK", "")))
    except Exception:  # noqa: BLE001
        return None
    newest: tuple[int, str] | None = None
    for path in paths:
        try:
            if not str(path) or not path.exists():
                continue
            for ln in path.read_text().splitlines()[-800:]:
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                if rec.get("branch") != branch:
                    continue
                ts = int(rec.get("ts") or 0)
                if newest is None or ts >= newest[0]:
                    newest = (ts, str(rec.get("event") or ""))
        except OSError:
            continue
    return newest[1] if newest else None


def _terminate(proc: dict) -> str:
    """Stop one engine process: its transient unit when we are root and it has
    one (that takes the whole cgroup — pytest children included), otherwise
    SIGTERM now and SIGKILL after _STOP_KILL_AFTER_SECS if still alive. The
    pid is re-checked against the argv we matched before any signal, so a
    recycled pid is never hit."""
    pid, unit = int(proc["pid"]), proc.get("unit")
    if unit and os.geteuid() == 0 and shutil.which("systemctl"):
        r = subprocess.run(["systemctl", "stop", f"{unit}.service"],
                           capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            return f"unit {unit} stopped"
    try:
        argv = (Path("/proc") / str(pid) / "cmdline").read_bytes().decode(
            "utf-8", "replace").split("\0")
    except OSError:
        return f"pid {pid} already gone"
    if argv != proc.get("argv"):
        return f"pid {pid} is a different process now; not signalled"
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return f"pid {pid} already gone"

    def _kill_if_alive() -> None:
        try:
            now = (Path("/proc") / str(pid) / "cmdline").read_bytes().decode(
                "utf-8", "replace").split("\0")
            if now == proc.get("argv"):
                os.kill(pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass

    threading.Timer(_STOP_KILL_AFTER_SECS, _kill_if_alive).start()
    return f"pid {pid} SIGTERM (SIGKILL in {_STOP_KILL_AFTER_SECS}s if still alive)"


def _cancel_github_runs(branch: str) -> str | None:
    """Best effort: cancel queued/running Actions runs for ``branch``. Returns
    a note when it could not (no App token, no Actions: write), never raises."""
    try:
        ep = _promoter()
        from neo.domain import github_app  # noqa: WPS433
        tok = github_app.get_token()
        repo = ep._github_repo()
        runs = github_app._api(
            f"/repos/{repo}/actions/runs?branch={urllib.parse.quote(branch, safe='')}&per_page=10",
            auth=tok).get("workflow_runs") or []
        live = [r for r in runs if r.get("status") in ("queued", "in_progress", "waiting")]
        if not live:
            return "no Actions run in progress for this branch"
        for r in live:
            github_app._api(f"/repos/{repo}/actions/runs/{r['id']}/cancel",
                            auth=tok, method="POST")
        return f"cancelled {len(live)} Actions run(s)"
    except urllib.error.HTTPError as e:
        if e.code == 403:
            return "GitHub App lacks Actions: write — the run keeps going on GitHub; the engine is stopped here"
        return f"GitHub cancel failed: HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return f"GitHub cancel failed: {str(e)[:160]}"


def _branch_known(ep, branch: str) -> bool:
    """A branch worth stopping: the ledger has heard of it, or origin has it."""
    if _newest_event(branch):
        return True
    try:
        argv, env = _as_owner(["git", "ls-remote", "--heads", "origin", branch], {})
        chk = subprocess.run(argv, cwd=str(_git_root()), capture_output=True, text=True,
                             timeout=60, env=env)
        return bool(chk.stdout.strip())
    except Exception:  # noqa: BLE001
        return False


@router.post("/stop/{branch:path}")
def stop(branch: str, request: Request):
    """Halt an in-flight promotion of ``branch``. See the block comment above
    for what each stage means. The approval stays open."""
    email, err = _require_super_admin(request)
    if err:
        return err
    branch = (branch or "").strip()
    if not branch or any(ch in branch for ch in " \t\n;&|$`") or branch.startswith("-") \
            or ".." in branch:
        return JSONResponse({"error": "branch_required"}, status_code=400)
    ep = _promoter()
    procs = _engine_procs(branch)
    if procs is None:
        return JSONResponse({"error": "procfs_unreadable",
                             "detail": "cannot see the engine's processes; nothing stopped"},
                            status_code=503)
    if not procs and not _branch_known(ep, branch):
        return JSONResponse({"error": "not_found", "branch": branch}, status_code=404)
    newest = _newest_event(branch)
    # The marker FIRST: an engine we fail to signal still stops at its next step.
    marker = stop_marker_path(branch)
    try:
        STOP_DIR.mkdir(parents=True, exist_ok=True)
        os.chmod(STOP_DIR, 0o755)
        marker.write_text(json.dumps({"by": email, "at": int(time.time())}))
        os.chmod(marker, 0o644)
    except OSError as e:
        return JSONResponse({"error": "marker_failed", "detail": str(e)[:200]}, status_code=500)
    note: str | None = None
    signalled: list[str] = []
    if procs and newest in _STOP_FINISHING:
        stage = "finishing_step"
    elif newest in _STOP_TESTING:
        stage = "cancelling_tests"
        note = _cancel_github_runs(branch)
        signalled = [_terminate(p) for p in procs]
    else:
        stage = "aborted"
        signalled = [_terminate(p) for p in procs]
    try:
        ep._audit("stopped", branch=branch, by=email, stage=stage,
                  pids=[p["pid"] for p in procs], at_event=newest or "")
    except Exception:  # noqa: BLE001 — the stop happened; the row is the record
        log.warning("selfmod: stop ledger row failed for %s", branch, exc_info=True)
    log.info("selfmod: stop %s by %s stage=%s procs=%s", branch, email, stage,
             [p["pid"] for p in procs])
    out: dict = {"ok": True, "branch": branch, "stage": stage, "marker": str(marker),
                 "signalled": signalled, "at_event": newest}
    if note:
        out["note"] = note
    return out


def branch_title(branch: str) -> str:
    """The branch name as a sentence — the fallback when no commit subject is
    reachable (an approval that never shipped, a retired branch whose commits
    are gone from origin)."""
    name = _BRANCH_DATE.sub("", branch.split("/", 1)[-1]).replace("-", " ").strip()
    return (name[:1].upper() + name[1:]) if name else branch


def _subject(rev: str) -> str:
    return _git("log", "-1", "--format=%s", "--no-patch", rev)


# How many commit subjects a history row carries as secondary detail. The
# row leads with the branch, so this is "what was in it", not the headline.
_ROW_COMMITS = 6


@lru_cache(maxsize=512)
def _promotion_commits(branch: str, sha: str, prev: str | None) -> tuple[str, ...]:
    """The real commit subjects this promotion carried, oldest first.

    Same derivation as the approval card (``card_meta_for``): catch-up merges
    are plumbing, not something anyone approved, so they are dropped — a row
    reading "Merge origin/… so the branch fast-forwards" is what made this
    list unreadable. The range is ``prev_deploy_sha..sha``,
    which is exactly what shipped; rows with no prev (approved, refused,
    retired) have no range to walk and fall back to the head subject.

    Cached because settled rows never change and the panel polls every 4s.
    """
    subjects: list[str] = []
    if prev:
        for line in _git("log", "--no-merges", "--reverse", "--format=%s",
                         f"{prev}..{sha}").splitlines():
            # --no-merges already drops them; the subject check is what makes
            # a squashed or hand-written "Merge …" commit fall through too.
            if (subject := line.strip()) and not subject.startswith("Merge "):
                subjects.append(subject)
    if subjects:
        return tuple(subjects)
    head = _subject(sha) if sha else ""
    return (head,) if head and not head.startswith("Merge ") else ()


def _promotion_title(branch: str, sha: str, prev: str | None) -> str:
    """What this promotion changed, as one line — the FIRST real commit it
    carried, else the branch name as a sentence.

    Kept because older clients render ``title`` alone; the panel itself now
    leads with the branch and shows ``commits`` underneath, because a title
    derived from one commit subject cannot tell a promoted batch apart from
    the retired duplicate of the same branch (two rows an
    hour apart, same words, different outcomes).
    """
    subjects = _promotion_commits(branch, sha, prev)
    return subjects[0] if subjects else branch_title(branch)


_PENDING = ("asked", "approved")


def _supersedes(rows: list[dict]) -> list[dict]:
    """One row per outcome, newest first.

    An approval is a *request* to ship; the promotion writes its own row when
    it lands. Kept raw, that shows every ship twice, and a branch reapproved
    after a fresh push shows its dead approvals next to the commit that
    actually shipped — which is how "what did I approve today" became
    unreadable. So a pending row survives only while it is
    still the last word on its branch: nothing settled that branch since, and
    nothing settled that exact commit at all. Everything settled is kept —
    a refusal and a rollback are the rows you most need to see.

    Both passes look at the WHOLE window, not just older rows: the promotion
    records its own approval, so the 'approved' row for a ship can carry a
    higher id than the 'promoted' row it belongs to.
    """
    settled = [r for r in rows if r["status"] not in _PENDING]
    settled_shas = {(r["branch"], r["sha"]) for r in settled}
    last_settled: dict[str, int] = {}
    for r in settled:
        last_settled[r["branch"]] = max(last_settled.get(r["branch"], 0), r["id"])
    return [r for r in rows
            if r["status"] not in _PENDING
            or ((r["branch"], r["sha"]) not in settled_shas
                and r["id"] > last_settled.get(r["branch"], 0))]


# ---------------------------------------------------------------------------
# The promotion page — everything known about ONE branch (Lane 12)
# ---------------------------------------------------------------------------
#
# /settings/build/<branch> opens from a thread card or a Build-page row. One
# endpoint backs it, so the page cannot drift from what the engine actually
# recorded: the pending record (same derivation as /pending), the ledger
# events with their FULL reason text (the card truncates; this page is where
# a refusal is actually read), every attempt from selfmod_promotions, and the
# GitHub commit statuses read the way the engine reads them — the run is one
# tap away instead of a journal grep.

_AUTHORIZED_BY = re.compile(r"^Authorized-By:\s*(\S+)", re.MULTILINE)

# How much ledger tail one branch's page reads. Deeper than the card's 600:
# this page is opened to read history, and a branch refused three times over
# two days would otherwise lose its first refusal.
_PAGE_LEDGER_LINES = 2000
_PAGE_EVENTS_MAX = 200


def _branch_events(branch: str) -> list[dict]:
    """EVERY ledger row for ``branch``, oldest first, fields untruncated.

    Unlike ``_recent_events`` this does not filter to the card's phase set:
    the page's step list wants the gate events too (``github_gate_wait``,
    ``suite_running``, ``stopped``…). Gate events only carry a branch when a
    single-branch run armed the lifecycle autofill — batch gate rows name the
    batch, not the branch, and are deliberately absent here rather than
    guessed at.
    """
    lines: list[str] = []
    try:
        ep = _promoter()
        for path in (Path(ep.AUDIT_LOG), Path(getattr(ep, "AUDIT_FALLBACK", ""))):
            try:
                if str(path) and path.exists():
                    lines += path.read_text().splitlines()[-_PAGE_LEDGER_LINES:]
            except OSError:
                continue
    except Exception:  # noqa: BLE001 — an unreadable ledger is an empty list
        return []
    out = []
    for ln in lines:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if rec.get("branch") == branch:
            out.append(rec)
    out.sort(key=lambda r: r.get("ts") or 0)
    return out[-_PAGE_EVENTS_MAX:]


def _branch_attempts(ep, branch: str) -> list[dict]:
    """Every selfmod_promotions row for ``branch``, newest first."""
    cols = ("id", "branch", "sha", "approver", "status", "detail",
            "prev_deploy_sha", "created_at", "decided_at")
    try:
        conn = ep._conn()
        try:
            rows = conn.execute(
                f"SELECT {', '.join(cols)} FROM selfmod_promotions"
                " WHERE branch = ? ORDER BY id DESC LIMIT 50",
                (branch,)).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — history is additive, never a 500
        log.warning("selfmod: attempts read failed for %s", branch, exc_info=True)
        return []
    return [dict(zip(cols, r)) for r in rows]


def _card_title_and_origin(request: Request, branch: str):
    """(card title, task holding the card) — the thread the human saw it in.

    The approval card's ``title`` is the plain-language headline somebody
    wrote for this change; the head commit subject is NOT it (that misread as
    a root-permission request once — see lib/selfmod.ts). Best effort: a page
    for a branch that never had a card falls back to ``branch_title``.
    """
    try:
        base = _base_store(request)
        draft_id = "selfmod--" + branch.removeprefix("selfmod/")
        with base._conn() as c:
            rows = c.execute(
                "SELECT task_number, draft_meta_json FROM vulcan_thread_messages"
                " WHERE draft_id = ? OR (draft_id LIKE 'selfmod--%' AND"
                "   draft_meta_json LIKE '%\"' || ? || '\"%')"
                " ORDER BY rowid DESC LIMIT 1", (draft_id, branch)).fetchall()
    except Exception:  # noqa: BLE001 — the card is a nicety, not the record
        return None, None
    if not rows:
        return None, None
    task, meta_json = rows[0]
    try:
        meta = json.loads(meta_json or "{}") or {}
    except ValueError:
        meta = {}
    return (meta.get("title") or None,
            int(task) if task is not None else None)


def _branch_tips(deploy_branch: str, branch: str) -> tuple[str, str]:
    """(deploy tip, branch tip) from ONE ``git rev-parse``; ("", "") when git
    cannot resolve both (a branch gone from origin)."""
    out = _git("rev-parse", f"origin/{deploy_branch}", f"origin/{branch}").split()
    if len(out) == 2 and all(_full_sha(x) for x in out):
        return out[0], out[1]
    return "", ""


@router.get("/branch/{name:path}")
def branch_detail(name: str, request: Request):
    """Everything the promotion page shows for one branch. Super-admin only —
    the same gate as every other selfmod read, because commit subjects and
    refusal reasons describe Neo's own code."""
    email, err = _require_super_admin(request)
    if err:
        return err
    branch = (name or "").strip()
    if not branch or any(ch in branch for ch in " \t\n;&|$`") \
            or branch.startswith("-") or ".." in branch:
        return JSONResponse({"error": "branch_required"}, status_code=400)
    ep = _promoter()

    # ONE git process for both tips; everything else git says about the pair
    # comes from the content-addressed memo (_branch_page_facts) and is reused
    # until either sha moves. A branch gone from origin fails the whole
    # rev-parse — then there is no pending record, exactly as before.
    deploy_sha, sha = _branch_tips(ep.DEPLOY_BRANCH, branch)
    pending = None
    if sha and deploy_sha:
        facts = _branch_page_facts(ep, branch, sha, deploy_sha)
        if facts is not None:
            pending = {
                "branch": branch, "sha": sha,
                "commits": [dict(c) for c in facts["commits"]],
                "files": [dict(f) for f in facts["files"]],
                "authorized_by_emails": list(facts["authorizers"]),
                "approved": bool(ep._pending_approval(branch, sha)),
                "shipping": _shipping_now(ep, branch),
                "fast_forward": facts["fast_forward"],
                "behind": facts["behind"],
                "task_number": ep.task_for_branch(branch),
                **facts["signals"],
            }

    events = _branch_events(branch)
    attempts = _branch_attempts(ep, branch)
    if pending is None and not attempts and not events:
        return JSONResponse({"error": "not_found", "branch": branch},
                            status_code=404)

    # Statuses for the head the gate is (or was) judging — the engine's own
    # read (_github_commit_status), so context names and the run link match
    # what refused or passed. A branch gone from origin falls back to its
    # last attempt's sha so a refusal's red legs stay one tap away.
    github = None
    head = sha or (attempts[0]["sha"] if attempts else None)
    if head:
        try:
            payload = _github_status_cached(ep, head)
            github = {"sha": head, "state": payload.get("state"),
                      "statuses": [
                          {"context": s.get("context"), "state": s.get("state"),
                           "target_url": s.get("target_url"),
                           "description": s.get("description")}
                          for s in payload.get("statuses") or []]}
        except Exception:  # noqa: BLE001 — GitHub down must not blank the page
            github = None

    live = _promoting_branches()
    running = (branch in live) if live is not None \
        else bool(_shipping_now(ep, branch))

    title, origin_task = _card_title_and_origin(request, branch)
    return {
        "branch": branch, "deploy_branch": ep.DEPLOY_BRANCH,
        "title": title or branch_title(branch),
        "origin_task": origin_task,
        "task_number": (pending or {}).get("task_number") or ep.task_for_branch(branch),
        "running": running, "pending": pending, "events": events,
        "attempts": attempts, "github": github, "now": int(time.time()),
    }


@router.get("/history")
def history(request: Request):
    email, err = _require_super_admin(request)
    if err:
        return err
    ep = _promoter()
    conn = ep._conn()
    try:
        rows = conn.execute(
            "SELECT id, branch, sha, approver, status, detail, prev_deploy_sha,"
            " created_at, decided_at FROM selfmod_promotions"
            " ORDER BY id DESC LIMIT 50").fetchall()
    finally:
        conn.close()
    keys = ("id", "branch", "sha", "approver", "status", "detail",
            "prev_deploy_sha", "created_at", "decided_at")
    promotions = _supersedes([dict(zip(keys, r)) for r in rows])
    for row in promotions[:_TITLED]:
        subjects = _promotion_commits(row["branch"], row["sha"],
                                      row["prev_deploy_sha"])
        # The branch IS the row's identity; the subjects are the detail under
        # it. Capped so one 30-commit catch-up cannot push the next row off
        # the panel.
        row["commits"] = list(subjects[:_ROW_COMMITS])
        row["commit_count"] = len(subjects)
        row["title"] = _promotion_title(row["branch"], row["sha"],
                                        row["prev_deploy_sha"])
    # Which branches Neo is already resolving. The list is the surface the
    # taps actually came from, and it held that state in ONE React slot keyed
    # by branch — so asking about a second branch erased the first one's
    # hand-off and put its button back. Server-side it is per branch and it
    # survives the reload.
    try:
        asks = ep.resolve_asks({r["branch"] for r in promotions})
    except Exception:  # noqa: BLE001
        asks = {}
    return {"promotions": promotions, "resolve_asks": asks,
            "now": int(time.time())}


# ---------------------------------------------------------------------------
# Change requests (``/api/change-requests``) — the PRE-branch half of selfmod
# ---------------------------------------------------------------------------
#
# The requester can view, edit and cancel a request here, and a super admin
# can review it. Filing happens in the
# guarded turn (neo/core/self_improve.py, which also notifies super admins);
# here a requester manages their own rows and a super admin reviews everyone's.

cr_router = APIRouter(prefix="/api/change-requests")

_CR_OPEN = ("filed",)          # editable / withdrawable by the requester
_CR_PUBLIC = ("request_id", "requester_id", "summary", "details", "status",
              "result", "created_at", "updated_at",
              # derived (see _settle): never stored on the row itself
              "stage", "branch", "task_number", "origin_task")


def _base_store(request: Request):
    store = request.app.state.store
    return store._base if hasattr(store, "_base") else store


def _is_admin(email: str | None) -> bool:
    if not email:
        return False
    try:
        return bool(_promoter()._is_super_admin(email))
    except Exception:  # noqa: BLE001 — fail closed
        return False


# A request filed through the Slack `improve_myself` tool stored the RAW Slack
# user id as requester_id ("<slack-user-id>"), and the Build page printed it
# verbatim, a number where a name belongs. New filings store the email (neo/core/self_improve.py); historic
# rows are resolved here, at read time, to the workspace email.
_SLACK_UID = re.compile(r"^[UW][A-Z0-9]{6,}$")


def _slack_requester_emails(rows) -> dict:
    """{slack_uid: email} for every row whose requester_id is a raw Slack id.
    Blocking (Slack users.info, cached per id in slack_api) — call it via
    asyncio.to_thread from a route. Best-effort: an unresolvable id is
    simply absent, and the row keeps showing the id."""
    ids = {(r.get("requester_id") or "").strip() for r in rows or []}
    ids = {i for i in ids if _SLACK_UID.match(i)}
    if not ids:
        return {}
    try:
        from neo.channels.slack import slack_api  # noqa: WPS433
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for uid in ids:
        try:
            email = slack_api.user_email(uid)
        except Exception:  # noqa: BLE001
            email = None
        if email:
            out[uid] = email
    return out


def _cr_view(row: dict, slack_emails: dict | None = None) -> dict:
    view = {k: row.get(k) for k in _CR_PUBLIC}
    uid = (view.get("requester_id") or "").strip()
    if slack_emails and uid in slack_emails:
        view["requester_id"] = slack_emails[uid]
        view["requester_slack_id"] = uid
    return view


# --- Lifecycle, derived from the promotion ledger ---------------------------
#
# ``status`` only ever reached 'done' if the BUILD TURN remembered to call
# store.update_change_request(status='done') on its way out. That is an
# instruction in a prompt, so it got forgotten, and the row sat at 'building'
# forever. Once, eleven rows read "being built"; four had already
# shipped (dashboard-refresh, confirm-classifier, world-tour-manila,
# home-snapshot-envelope), one was a branch the owner had retired, and three were
# actually waiting on HIS approval tap with nothing anywhere saying so. The
# list was unreadable because it was untrue.
#
# So the truth is no longer self-reported. A built request names its branch in
# ``result``; the promotion ledger says what happened to that branch. We read
# the ledger and settle the row. A turn that forgets costs nothing now.

_BRANCH_RE = re.compile(r"selfmod/[A-Za-z0-9._\-/]+")
_TASK_RE = re.compile(r"task #(\d+)")


def _cr_branch_and_task(base, result: str | None,
                        hop: bool = True) -> tuple[str | None, int | None]:
    """The branch and task a change request's ``result`` points at.

    Two shapes exist in the wild: the build route writes "building in task
    #N", while a build turn reporting back writes the branch name directly.
    Prefer an explicit branch; otherwise hop through the task.

    The hop reads the task's own approval CARD, not ``selfmod_branch_tasks``.
    That table keys on the task where ``neo_promote --check --task`` happened,
    which for a batch review is one thread holding six unrelated branches — so
    it answered nothing for an earlier task while the card sitting in each
    of those threads named the branch exactly. One task can still carry several
    distinct branches, and that case stays unresolved: guessing which of four
    branches a request meant would mark the wrong one shipped.
    """
    res = result or ""
    task = int(m.group(1)) if (m := _TASK_RE.search(res)) else None
    if (m := _BRANCH_RE.search(res)):
        return m.group(0).rstrip(".,;"), task
    if task is None or not hop:
        return None, task
    hits: set[str] = set()
    try:
        with base._conn() as c:
            for draft_id, meta in c.execute(
                    "SELECT draft_id, draft_meta_json FROM vulcan_thread_messages"
                    " WHERE task_number = ? AND draft_id LIKE 'selfmod--%'",
                    (task,)):
                try:
                    branch = (json.loads(meta or "{}") or {}).get("branch")
                except Exception:  # noqa: BLE001 — a mangled card is not fatal
                    branch = None
                hits.add(branch or "selfmod/" + str(draft_id)[len("selfmod--"):])
            if not hits:
                hits = {r[0] for r in c.execute(
                    "SELECT branch FROM selfmod_branch_tasks WHERE task_number = ?",
                    (task,))}
    except Exception:  # noqa: BLE001 — a missing table must not break the list
        return None, task
    return (next(iter(hits)) if len(hits) == 1 else None), task


def _branch_outcomes(base, branches: set[str]) -> dict[str, str]:
    """branch -> 'shipped' | 'retired' | 'pending', from the promotion ledger.

    'promoted' anywhere in a branch's history means it shipped, even if a
    later row reads 'superseded' — superseded means a newer approval replaced
    this one, not that the code came back out.
    """
    if not branches:
        return {}
    out: dict[str, str] = {}
    try:
        with base._conn() as c:
            qs = ",".join("?" * len(branches))
            rows = c.execute(
                f"SELECT branch, status FROM selfmod_promotions WHERE branch IN ({qs})"
                " ORDER BY created_at",
                tuple(branches)).fetchall()
    except Exception:  # noqa: BLE001
        return {}
    for branch, status in rows:
        if status == "promoted":
            out[branch] = "shipped"
        elif status == "retired" and out.get(branch) != "shipped":
            out[branch] = "retired"
        else:
            out.setdefault(branch, "pending")
    return out


def _live_selfmod_branches() -> set[str] | None:
    """Every selfmod branch that still exists on origin, or None if git is
    unreadable. One ref listing, no network.

    A branch with no ledger row at all has never been approved — but that is
    only "waiting for a tap" if the branch is still THERE. Fail closed: when
    git cannot answer, callers leave the row as-is rather than invent a stage.
    """
    out = _git("for-each-ref", "--format=%(refname:strip=3)",
               "refs/remotes/origin/selfmod/")
    return {b for b in out.splitlines() if b.strip()} if out else None


def _branch_tasks(base, branches: set[str]) -> dict[str, int]:
    """branch -> the task it was BUILT in.

    A request's ``result`` names whatever task last touched the row, which is
    often not the build: "row closed by Neo task #12" may be a sweep
    that closed many rows at once, and opening it tells you nothing about this
    one. The branch knows better — its approval card was posted in the thread
    that cut it — the FIRST one, since a later batch review re-posts the same
    card into its own thread. ``selfmod_branch_tasks`` is the fallback and deliberately
    second: it records where ``--check --task`` ran, which for a batch review
    is one thread standing in for six branches.
    """
    if not branches:
        return {}
    ids = {"selfmod--" + b[len("selfmod/"):]: b
           for b in branches if b.startswith("selfmod/")}
    out: dict[str, int] = {}
    try:
        with base._conn() as c:
            if ids:
                qs = ",".join("?" * len(ids))
                for draft_id, task in c.execute(
                        f"SELECT draft_id, task_number FROM vulcan_thread_messages"
                        f" WHERE draft_id IN ({qs}) ORDER BY id", tuple(ids)):
                    out.setdefault(ids[draft_id], task)
            qs = ",".join("?" * len(branches))
            for branch, task in c.execute(
                    f"SELECT branch, task_number FROM selfmod_branch_tasks"
                    f" WHERE branch IN ({qs})", tuple(branches)):
                out.setdefault(branch, task)
    except Exception:  # noqa: BLE001 — a dead join must not break the list
        return out
    return out


def _origin_tasks(base, rows: list[dict]) -> dict[str, int]:
    """request_id -> the task number of the conversation the request came FROM.

    Every request was asked for somewhere: a web thread, an email thread, a
    Slack thread. ``change_requests.thread_ts`` is that conversation, and the
    tasks table keys on the same value, so the thread the owner wants to open is one
    join away. Without it a filed request is a dead row — it has no branch and
    no build task yet, which is exactly the row most worth opening with one click.

    Workspace-shaped ids carry a ``thread-`` prefix the tasks table does not,
    so both spellings are looked up. When a conversation spans several tasks,
    the one that was open when the request was filed wins; otherwise its first.
    """
    keys: dict[str, tuple[str, ...]] = {}
    for r in rows:
        ts = (r.get("thread_ts") or "").strip()
        if not ts:
            continue
        keys[r["request_id"]] = (ts, ts[7:]) if ts.startswith("thread-") else (ts,)
    wanted = {k for pair in keys.values() for k in pair}
    if not wanted:
        return {}
    try:
        with base._conn() as c:
            qs = ",".join("?" * len(wanted))
            found = c.execute(
                f"SELECT thread_ts, task_number, started_at FROM tasks"
                f" WHERE thread_ts IN ({qs}) ORDER BY task_number",
                tuple(wanted)).fetchall()
    except Exception:  # noqa: BLE001 — a dead join must not break the list
        return {}
    by_thread: dict[str, list[tuple[int, int]]] = {}
    for thread_ts, task_number, started_at in found:
        by_thread.setdefault(thread_ts, []).append((task_number, started_at or 0))
    out: dict[str, int] = {}
    for r in rows:
        cands = [t for k in keys.get(r["request_id"], ()) for t in by_thread.get(k, [])]
        if not cands:
            continue
        filed = r.get("created_at") or 0
        before = [n for n, started in cands if started <= filed]
        out[r["request_id"]] = max(before) if before else min(n for n, _ in cands)
    return out


def _settle(base, rows: list[dict]) -> list[dict]:
    """Annotate every row with its real stage, and persist the settled ones.

    The annotation is what the UI reads; the write is so Slack, email and the
    next read agree with it. Only 'building' rows are ever rewritten, and only
    into a terminal state the ledger positively confirms.
    """
    # Every row is resolved, not just the open ones: a shipped row still wants
    # to say which branch carries it and open the thread it was built in.
    links = {r["request_id"]: _cr_branch_and_task(
                 base, r.get("result"), hop=r.get("status") == "building")
             for r in rows}
    branches = {b for b, _ in links.values() if b}
    outcomes = _branch_outcomes(base, branches)
    live = _live_selfmod_branches() if branches else None
    origins = _origin_tasks(base, rows)
    built_in = _branch_tasks(base, branches)
    for r in rows:
        rid = r["request_id"]
        branch, task = links[rid]
        r["origin_task"] = origins.get(rid)
        r["branch"] = branch
        r["task_number"] = built_in.get(branch or "") or task
        if r.get("status") != "building":
            r["stage"] = r.get("status")
            continue
        outcome = outcomes.get(branch or "")
        if outcome in ("shipped", "retired"):
            # Write the branch into the row as we close it. The task hop above
            # is only safe while a row is building, so a settled row that never
            # said its branch out loud would forget which one carried it.
            settled = "done" if outcome == "shipped" else "declined"
            verb = "shipped in" if outcome == "shipped" else "retired with"
            res = r.get("result") or ""
            if branch and branch not in res:
                res = f"{verb} {branch} (settled from the promotion ledger)" \
                      + (f" — {res}" if res else "")
            r["stage"] = r["status"] = settled
            r["result"] = res
            base.update_change_request(rid, status=settled, result=res or None)
        elif branch and (outcome == "pending"
                         or (live is not None and branch in live)):
            # Built and pushed; the only thing left is a tap. Most of these
            # have NO ledger row at all — nobody ever asked — which is exactly
            # why three of them sat unnoticed for weeks.
            r["stage"] = "awaiting_approval"
        else:
            r["stage"] = "building"
    return rows


def _cr_rows(request: Request, email: str):
    base = _base_store(request)
    admin = _is_admin(email)
    rows = base.list_change_requests() if admin \
        else base.list_change_requests(requester=email)
    rows = sorted(rows, key=lambda r: r.get("created_at") or 0, reverse=True)
    try:
        rows = _settle(base, rows)
    except Exception as e:  # noqa: BLE001 — never 500 the list over a derivation
        log.warning("change-request settle failed: %s", e)
    return admin, rows


def _cr_file(request: Request, email: str, task_number, summary: str,
             details: str, by_turn: bool = False) -> dict:
    from neo.core import self_improve  # noqa: WPS433
    return self_improve.file_and_notify(
        request.app.state.store, requester_email=email,
        task_number=task_number, summary=summary, details=details, by_turn=by_turn)


@cr_router.post("")
async def cr_file(request: Request):
    """FILE a change request as the signed-in caller.

    The guarded-turn recipe (``neo/core/self_improve.py file``) used to open
    state.db itself. A member's turn runs as its own OS user and cannot read
    that file (tenant boundary phase 3), so every member filing died with
    ``sqlite3.OperationalError: unable to open database file`` and nothing
    reached the super admins. The CLI now posts here over loopback with the
    turn token, which signs it in AS the requester.

    The requester is ALWAYS the caller's own identity — a body field naming
    someone else is ignored, so a turn cannot file in another person's name.
    A turn token is bound to one task: that task is used, never a task named
    in the body. Filing grants nothing (a super admin still reviews), so a
    turn may call it; building one is a human tap (turn_auth)."""
    email = _user_from_session(request)
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    summary = str(body.get("summary") or "").strip()
    details = str(body.get("details") or "").strip()
    if not summary:
        return JSONResponse({"error": "summary_required"}, status_code=400)
    if len(summary) > 500 or len(details) > 20000:
        return JSONResponse({"error": "too_long"}, status_code=400)
    from neo.web.turn_auth import INJECTED_MARK  # noqa: WPS433
    user = request.session.get("user")
    bound = user.get(INJECTED_MARK) if isinstance(user, dict) else None
    task = bound if bound is not None else body.get("task")
    try:
        task = int(task) if task not in (None, "") else None
    except (TypeError, ValueError):
        task = None
    out = await _run_sync(_cr_file, request, email, task, summary, details,
                          bound is not None)
    log.info("change-request %s filed by %s via api (task=%s)",
             out.get("request_id"), email, task)
    return {"ok": True, **out}


@cr_router.get("")
async def cr_list(request: Request):
    email = _user_from_session(request)
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    import asyncio  # noqa: WPS433
    # _is_admin builds a system Store (~90 statements) and the list/settle
    # read state.db: all of it in a worker thread, never on the event loop
    # (289 SQL statements per Build-page load ran on the loop).
    admin, rows = await asyncio.to_thread(_cr_rows, request, email)
    try:
        slack_emails = await asyncio.wait_for(
            asyncio.to_thread(_slack_requester_emails, rows), timeout=8)
    except Exception as e:  # noqa: BLE001 — names are cosmetic; never fail the list
        log.warning("change-request requester resolution failed: %s", e)
        slack_emails = {}
    return {"requests": [_cr_view(r, slack_emails) for r in rows],
            "can_review": admin}


async def _run_sync(fn, *a, **kw):
    """Run a state.db-touching helper in the threadpool (see cr_list)."""
    from starlette.concurrency import run_in_threadpool  # noqa: WPS433
    return await run_in_threadpool(fn, *a, **kw)


def _cr_for_action(request: Request, rid: str, *, admin_only: bool = False):
    """(row, email, is_admin) or an error response. Requesters may act on
    their own rows; super admins on any."""
    email = _user_from_session(request)
    if not email:
        return None, None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    base = _base_store(request)
    row = base.get_change_request(rid)
    if not row:
        return None, None, JSONResponse({"error": "not_found"}, status_code=404)
    admin = _is_admin(email)
    if admin_only and not admin:
        return None, None, JSONResponse({"error": "super_admin_required"}, status_code=403)
    if not admin and (row.get("requester_id") or "").strip().lower() != email:
        return None, None, JSONResponse({"error": "not_yours"}, status_code=403)
    return row, email, None


@cr_router.patch("/{rid}")
async def cr_edit(rid: str, request: Request):
    row, email, err = await _run_sync(_cr_for_action, request, rid)
    if err:
        return err
    if row["status"] not in _CR_OPEN:
        return JSONResponse({"error": "not_editable",
                             "detail": f"status is {row['status']}"}, status_code=409)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    summary = str((body or {}).get("summary") or "").strip()
    details = (body or {}).get("details")
    base = _base_store(request)
    # summary/details ride the columns they were filed into; update in place.
    with base._conn() as c:  # noqa: SLF001 — same store, same table
        if summary:
            c.execute("UPDATE change_requests SET summary = ?, updated_at = ? "
                      "WHERE request_id = ?", (summary, int(time.time()), rid))
        if details is not None:
            c.execute("UPDATE change_requests SET details = ?, updated_at = ? "
                      "WHERE request_id = ?", (str(details), int(time.time()), rid))
    log.info("change-request %s edited by %s", rid, email)
    return {"ok": True, "request": _cr_view(base.get_change_request(rid))}


@cr_router.post("/{rid}/withdraw")
async def cr_withdraw(rid: str, request: Request):
    row, email, err = await _run_sync(_cr_for_action, request, rid)
    if err:
        return err
    if row["status"] not in _CR_OPEN:
        return JSONResponse({"error": "not_open",
                             "detail": f"status is {row['status']}"}, status_code=409)
    base = _base_store(request)
    base.update_change_request(rid, status="withdrawn",
                               result=f"withdrawn by {email}")
    log.info("change-request %s withdrawn by %s", rid, email)
    return {"ok": True}


@cr_router.post("/{rid}/decline")
async def cr_decline(rid: str, request: Request):
    row, email, err = await _run_sync(_cr_for_action, request, rid, admin_only=True)
    if err:
        return err
    if row["status"] not in _CR_OPEN:
        return JSONResponse({"error": "not_open",
                             "detail": f"status is {row['status']}"}, status_code=409)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    reason = str((body or {}).get("reason") or "").strip()
    base = _base_store(request)
    base.update_change_request(
        rid, status="declined",
        result=f"declined by {email}" + (f": {reason}" if reason else ""))
    log.info("change-request %s declined by %s", rid, email)
    return {"ok": True}


def _build_prompt(row: dict) -> str:
    return (
        f"Build the change request `{row['request_id']}` filed by "
        f"{row['requester_id']}:\n\n**{row['summary']}**\n\n"
        f"{(row.get('details') or '').strip()[:4000]}\n\n"
        "Do it the selfmod way: a FRESH worktree via tools/selfmod_worktree.sh "
        "(never the deployed tree), run the test gate, commit with an "
        f"`Authorized-By: {row['requester_id']}` trailer plus the approving "
        "super admin in the body, push, then run `tools/neo_promote.py "
        "--branch <branch> --check --task <this task>` and emit the approval "
        "card. Do not promote yourself — the super admin's tap is the "
        "approval. When the branch ships, mark the change request done: "
        "store.update_change_request(request_id, status='done', result='<branch>')."
    )


@cr_router.post("/{rid}/build")
async def cr_build(rid: str, request: Request):
    """A super admin hands a filed request to Neo — same one-tap shape as
    /api/selfmod/resolve. The build task is OWNED BY THE SUPER ADMIN so the
    turn is unguarded and can actually cut a branch and push."""
    row, email, err = await _run_sync(_cr_for_action, request, rid, admin_only=True)
    if err:
        return err
    if row["status"] not in _CR_OPEN:
        return JSONResponse({"error": "not_open",
                             "detail": f"status is {row['status']}"}, status_code=409)
    store = request.app.state.store
    base = _base_store(request)
    import uuid
    web_id = f"web-{uuid.uuid4().hex[:16]}"
    tn, _ = base.get_or_create_task(
        thread_ts=web_id, session_uuid=str(uuid.uuid4()), conversation_id=None,
        local_task_id=web_id,
        user_message=f"Build change request {rid}: {row['summary']}",
        now=int(time.time()), task_kind="dm_claude", owner_email=email)
    task = base.get_task(tn)
    from .tasks import _run_composer_message  # noqa: WPS433
    _run_composer_message(app=request.app, store=store, task=dict(task),
                          body=_build_prompt(row), author=email)
    base.update_change_request(
        rid, status="building",
        result=f"building in task #{tn} (approved by {email})")
    log.info("change-request %s handed to Neo task=%s by %s", rid, tn, email)
    return {"ok": True, "task_number": int(tn)}


@router.get("/autonomy")
def autonomy(request: Request):
    """The earned-autonomy ledger: per change class, the streak of clean
    promotions and the resets. A measurement for a super admin to decide
    on — the engine never lightens a gate from it by itself."""
    if not _user_from_session(request):
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    ep = _promoter()
    try:
        table = ep.autonomy_table()
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": type(e).__name__}, status_code=502)
    return JSONResponse({"classes": table, "legs": {
        "docs": [], "spa": ["spa"], "tests": "the suites whose test dirs changed",
        "config": list(ep.ALL_LEGS), "code": list(ep.PY_LEGS) + ["spa if web changed"]}})


# ---------------------------------------------------------------------------
# Where the gate runs its suites (Settings → Self-mod)
# ---------------------------------------------------------------------------

_SUITES_ON_VALUES = ("", "github", "local")


def _effective_suites_on(stored: str) -> str:
    """The engine's own precedence, mirrored so the pane can say what the
    NEXT gate will do without importing a candidate engine: the org setting
    wins, then ECHO_PROMOTE_SUITES_ON, then local."""
    stored = (stored or "").strip().lower()
    if stored in ("github", "local"):
        return stored
    return (setting("PROMOTE_SUITES_ON", "local") or "local").strip().lower()


def _github_app_connected() -> bool:
    """Credential files on disk, not a network round-trip — the pane loads on
    every Settings visit and must not hang on GitHub."""
    try:
        from neo.domain import github_app as gh  # noqa: WPS433
        return (gh._flag_path().exists() and gh._client_path().exists()
                and gh._installation_path().exists())
    except Exception:  # noqa: BLE001
        return False


def _github_last_run(limit_lines: int = 2000) -> dict | None:
    """The newest github_gate_green/red from the engine's ledger, with the
    wall-clock duration measured from its own github_gate_wait row."""
    lines: list[str] = []
    try:
        ep = _promoter()
        for path in (Path(ep.AUDIT_LOG), Path(getattr(ep, "AUDIT_FALLBACK", ""))):
            try:
                if str(path) and path.exists():
                    lines += path.read_text().splitlines()[-limit_lines:]
            except OSError:
                continue
    except Exception:  # noqa: BLE001
        return None
    waits: dict[str, dict] = {}
    last: dict | None = None
    recs = []
    for ln in lines:
        try:
            rec = json.loads(ln)
        except ValueError:
            continue
        if rec.get("event", "").startswith("github_gate_"):
            recs.append(rec)
    recs.sort(key=lambda r: r.get("ts") or 0)
    for rec in recs:
        ev = rec.get("event")
        commit = str(rec.get("commit") or "")
        if ev == "github_gate_wait":
            waits[commit] = rec
            continue
        if ev not in ("github_gate_green", "github_gate_red"):
            continue
        wait = waits.get(commit)
        dur = None
        if wait and rec.get("ts") and wait.get("ts"):
            dur = max(0, int(rec["ts"]) - int(wait["ts"]))
        last = {
            "result": "green" if ev == "github_gate_green" else "red",
            "ts": rec.get("ts"),
            "commit": commit,
            "branch": rec.get("branch") or (wait or {}).get("branch"),
            "duration_secs": dur,
            "failed": rec.get("failed") or [],
        }
    return last


def _suites_settings_payload(store) -> dict:
    stored = ""
    try:
        stored = (store.get_org_settings() or {}).get("selfmod_suites_on", "")
    except Exception:  # noqa: BLE001
        pass
    contexts: list[str] = []
    try:
        ep = _promoter()
        contexts = list(ep._github_contexts_for(ep.ALL_LEGS))
    except Exception:  # noqa: BLE001
        pass
    return {
        "suites_on": stored,
        "effective": _effective_suites_on(stored),
        "env": (setting("PROMOTE_SUITES_ON", "") or "").strip().lower(),
        "github": {
            "connected": _github_app_connected(),
            "contexts": contexts,
            "last_run": _github_last_run(),
        },
    }


@router.get("/settings")
def suites_settings(request: Request):
    email, err = _require_super_admin(request)
    if err:
        return err
    return JSONResponse(_suites_settings_payload(request.app.state.store))


@router.post("/settings")
async def set_suites_settings(request: Request):
    """Flip where the gate runs its suites. Super-admin only — same gate as
    shipping the code the suites measure."""
    email, err = _require_super_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    value = (str(body.get("suites_on") or "")).strip().lower()
    if value not in _SUITES_ON_VALUES:
        return JSONResponse(
            {"error": "invalid_suites_on",
             "detail": "suites_on must be '', 'github' or 'local'"},
            status_code=400)
    store = request.app.state.store
    store.set_selfmod_suites_on(value)
    log.info("selfmod: suites_on set to %r by %s", value, email)
    return JSONResponse(_suites_settings_payload(store))


# ---------------------------------------------------------------------------
# Auto-ship: the instance switch, its batch thresholds
# and THIS super admin's own toggle, all on the Approve & ship page.
# ---------------------------------------------------------------------------

_AUTO_SHIP_ORG_KEYS = {"enabled": "selfmod_auto_ship_enabled",
                       "batch": "selfmod_auto_ship_batch",
                       "wait_mins": "selfmod_auto_ship_wait_mins",
                       "max_load": "selfmod_auto_ship_max_load"}


# The queue is the slow half: every card costs a live engine status read and
# a catch-up merge probe (git), so with a few dozen cards GET /auto_ship took
# 21.85s on prod and the Settings panel, which rendered nothing
# until it answered, simply vanished. The settings now come back on their own
# (org_kv + one user row) and the queue is a separate, briefly cached read.
AUTO_SHIP_QUEUE_TTL_SECS = 20
_auto_ship_queue_cache: dict[str, tuple[float, dict | None]] = {}
_auto_ship_queue_lock = threading.Lock()


def _auto_ship_settings(store, email: str) -> dict:
    """The instance switch, thresholds and the caller's own toggle. Cheap:
    no queue, no git, no engine call."""
    from neo.core import org_config as _oc
    base = store._base if hasattr(store, "_base") else store
    db = getattr(base, "_base", base)
    out = {k: _oc.get(v, db=db) for k, v in _AUTO_SHIP_ORG_KEYS.items()}
    out["options"] = {k: list(_oc.REGISTRY[v][0]) for k, v in
                      _AUTO_SHIP_ORG_KEYS.items() if k != "enabled"}
    out["mine"] = bool((base.get_user_settings(email) or {})
                       .get("auto_ship_own_promotions"))
    return out


def _auto_ship_queue(store, email: str) -> dict | None:
    """What auto-ship would do with this person's cards right now (None when
    the read failed: the panel still renders without it)."""
    from .tasks import _waiting_cards_for, AUTO_SHIP_LOOKBACK_SECS
    base = store._base if hasattr(store, "_base") else store
    try:
        held: list = []
        refused: list = []
        stuck: list = []
        cards = _waiting_cards_for(base, email,
                                   since=int(time.time()) - AUTO_SHIP_LOOKBACK_SECS,
                                   limit=40, held=held, refused=refused,
                                   stuck=stuck, fresh_secs=AUTO_SHIP_PANEL_FRESH_SECS)

        def _row(c: dict, state: str) -> dict:
            return {"branch": c["branch"], "task_number": c["task_number"],
                    "since": c["since"], "state": state,
                    "hold": c["meta"].get("auto_ship_hold") or (
                        {"reason": "refused", "at": (c.get("live") or {}).get("at"),
                         "detail": str((c.get("live") or {}).get("detail") or "")[:600]}
                        if state == "refused" else
                        {"reason": "stuck", "error": c.get("why")}
                        if state == "stuck" else None)}
        return {"waiting": len({c["branch"] for c in cards}),
                "oldest_since": min((c["since"] for c in cards), default=None),
                "cards": ([_row(c, "waiting") for c in cards]
                          + [_row(c, "held") for c in held]
                          + [_row(c, "refused") for c in refused]
                          + [_row(c, "stuck") for c in stuck])}
    except Exception as e:  # noqa: BLE001 — the panel still renders without it
        log.warning("selfmod: auto-ship queue read failed for %s: %s", email, e)
        return None


def _cached_auto_ship_queue(email: str) -> tuple[bool, dict | None]:
    """(hit, queue) from the short-lived cache; never computes."""
    with _auto_ship_queue_lock:
        hit = _auto_ship_queue_cache.get(email)
    if hit and time.monotonic() - hit[0] < AUTO_SHIP_QUEUE_TTL_SECS:
        return True, hit[1]
    return False, None


def _auto_ship_queue_cached(store, email: str, *, fresh: bool = False) -> dict | None:
    if not fresh:
        ok, q = _cached_auto_ship_queue(email)
        if ok:
            return q
    q = _auto_ship_queue(store, email)
    with _auto_ship_queue_lock:
        _auto_ship_queue_cache[email] = (time.monotonic(), q)
    return q


def _auto_ship_payload(store, email: str) -> dict:
    """Settings, plus the queue ONLY when a recent read is cached. A cache
    miss leaves ``queue`` out entirely (``queue_pending``: load it from GET
    /auto_ship/queue) instead of making the switch wait on git."""
    out = _auto_ship_settings(store, email)
    ok, q = _cached_auto_ship_queue(email)
    if ok:
        out["queue"] = q
    else:
        out["queue_pending"] = True
    return out


@router.get("/auto_ship")
def get_auto_ship(request: Request):
    email, err = _require_super_admin(request)
    if err:
        return err
    return JSONResponse(_auto_ship_payload(request.app.state.store, email))


@router.get("/auto_ship/queue")
def get_auto_ship_queue(request: Request):
    """The slow half of the panel, loaded after the switches render.
    ``?fresh=1`` skips the cache (a manual refresh)."""
    email, err = _require_super_admin(request)
    if err:
        return err
    fresh = request.query_params.get("fresh") in ("1", "true")
    return JSONResponse({"queue": _auto_ship_queue_cached(
        request.app.state.store, email, fresh=fresh)})


@router.post("/auto_ship")
async def set_auto_ship(request: Request):
    """Super admin only. ``mine`` is the caller's OWN toggle (it can only be
    turned on while the instance switch is on); the other keys are the
    instance switch and thresholds. Turning anything OFF always works."""
    email, err = _require_super_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    from neo.core import org_config as _oc
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    db = getattr(base, "_base", base)
    org = {_AUTO_SHIP_ORG_KEYS[k]: body[k] for k in _AUTO_SHIP_ORG_KEYS if k in body}
    if org:
        if (body.get("enabled") is True) and not _oc.neo_mods_allowed(db=db):
            return JSONResponse({"error": "mods_disabled",
                                 "detail": "Self-modification is off on this "
                                           "instance."}, status_code=409)
        try:
            _oc.set_many(org, by=email, db=db)
        except Exception as e:  # noqa: BLE001 — OrgConfigError and friends
            return JSONResponse({"error": "invalid", "detail": str(e)[:300]},
                                status_code=400)
        log.info("selfmod: auto-ship org settings %s by %s", org, email)
    if "mine" in body:
        mine = bool(body.get("mine"))
        if mine and not _oc.get("selfmod_auto_ship_enabled", db=db):
            return JSONResponse({"error": "instance_off",
                                 "detail": "Turn on auto-ship for this instance "
                                           "first."}, status_code=409)
        base.set_user_settings(email, {"auto_ship_own_promotions": mine},
                               now=int(time.time()))
        log.info("selfmod: auto-ship mine=%s for %s", mine, email)
    return JSONResponse(_auto_ship_payload(store, email))


def register_router(app) -> None:
    app.include_router(router)
    app.include_router(cr_router)
