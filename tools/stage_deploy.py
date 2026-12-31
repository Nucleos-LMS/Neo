#!/usr/bin/env python3
"""Deploy a selfmod branch to the CONNECTED STAGING SERVER — the "try it
before you ship it" half of the promotion gate ("deploy
this to staging first please — I need that option in a card if a connected
staging server is set").

This is the engine; ``neo/web/routes/selfmod.py`` exposes it as
``POST /api/selfmod/stage`` and the thread card grows a "Deploy to staging"
button whenever a staging server is configured. Like ``neo_promote.py`` it
must stay runnable from a terminal when the web app is the thing being
tested:

    tools/stage_deploy.py --branch selfmod/<name> [--sha <head>] \
        [--requested-by <email>] [--take-over]
    tools/stage_deploy.py --status [--branch selfmod/<name>]

A staging server is CONNECTED when the deployment sets (env, or the
instance env file the services load):

    ECHO_STAGING_SSH=root@staging.example.com     # ssh target, key-auth only
    ECHO_STAGING_URL=https://staging.example.com  # public URL; /healthz gates
    ECHO_STAGING_REPO=<code dir>                  # optional, default: this box's code dir
    ECHO_STAGING_SERVICES="<web unit> <sessions unit>"  # optional, default: neo.core.units names

No hostname lives in this file — a deployment without the env simply has no
staging option anywhere (the card hides the button, this tool exits 3).

What a deploy does, in order — each step aborts the run cleanly:
  1. resolve ``origin/<branch>`` locally (fetch first) and pin the sha;
  2. push that sha to the staging repo's ``refs/staging/candidate`` (never a
     checked-out ref, so the push cannot be refused);
  3. on staging: remember the previous HEAD, then ``checkout -B <branch> <sha>``
     (staging runs VULCAN_ENV=staging, so prod's boot branch-guard is silent);
  4. rebuild the SPA there when the diff touches ``web/`` — the missed
     SPA rebuild is the exact trap that cost two rounds on prod;
  5. restart the staging services and poll the PUBLIC /healthz (through its
     nginx, i.e. the same path a human's browser takes);
  6. unhealthy → put staging back on the previous commit, restart again, and
     settle the ledger row as ``failed``. Healthy → ``staged``.

The ledger is a ``selfmod_staging`` table in the same state DB the promotion
ledger uses; the thread card polls it via ``last_for_branch``. Staging never
gates promotion — it is a place to LOOK at a change, approval still names the
exact commit.

Exit codes mirror neo_promote: 0 = done, 3 = REFUSED (reason on stderr and
in the final JSON line), anything else = failure after the run started.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # neo.core.paths
from neo.core.paths import deployed_repo, env_file, state_db_path  # noqa: E402  (stdlib-only)
from neo.core.units import unit  # noqa: E402


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

REPO = deployed_repo()
BRANCH_PREFIX = "selfmod/"

# A deploy that never settled its row is dead after this long; the card must
# get its button back rather than spin on a crashed run (same self-heal the
# promotion card has).
STALE_RUN_SECS = 20 * 60
HEALTH_WAIT_SECS = 90
SPA_BUILD_TIMEOUT = 900

_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_SAFE_SHA = re.compile(r"^[0-9a-f]{4,40}$")
_SAFE_SSH = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+$")


class StagingRefused(Exception):
    """A gate said no — nothing was touched (or the run says what was)."""


def _state_db() -> Path:
    return Path(os.environ.get("NEO_STATE_DB", str(state_db_path())))


# ---------------------------------------------------------------------------
# Configuration — env first, then the instance env file the services load. The
# fallback exists for terminal runs: systemd hands the env to the web app,
# but a shell does not source EnvironmentFile.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class StagingConfig:
    ssh: str            # user@host (validated shape — no option smuggling)
    url: str            # public base URL, no trailing slash
    repo: str           # repo path on the staging box
    services: tuple[str, ...]

    @property
    def push_url(self) -> str:
        return f"ssh://{self.ssh}{self.repo}"


def _env_file_value(key: str) -> str | None:
    try:
        for ln in Path(env_file()).read_text().splitlines():
            ln = ln.strip()
            if ln.startswith(f"{key}="):
                return ln.split("=", 1)[1].strip().strip('"').strip("'") or None
    except OSError:
        return None
    return None


def _setting(key: str) -> str | None:
    """env (NEO_ spelling first, then ECHO_), then the same pair in the env file."""
    if key.startswith(("ECHO_", "NEO_")):
        b = key.split("_", 1)[1]
        return ((_env_get("NEO_" + b) or "").strip() or _env_file_value("NEO_" + b)
                or _env_file_value("ECHO_" + b))
    return (os.environ.get(key) or "").strip() or _env_file_value(key)


def staging_config() -> StagingConfig | None:
    """The connected staging server, or None — None means the whole feature
    does not exist for this deployment (no button, tool refuses)."""
    ssh = _setting("ECHO_STAGING_SSH") or ""
    url = (_setting("ECHO_STAGING_URL") or "").rstrip("/")
    if not ssh or not url or not _SAFE_SSH.fullmatch(ssh) \
            or not url.startswith(("https://", "http://")):
        return None
    repo = _setting("ECHO_STAGING_REPO") or str(deployed_repo())
    if not repo.startswith("/") or not _SAFE_REF.match(repo.lstrip("/")):
        return None
    services = tuple((_setting("ECHO_STAGING_SERVICES")
                      or f"{unit('web')} {unit('sessions')}").split())
    return StagingConfig(ssh=ssh, url=url, repo=repo, services=services)


# ---------------------------------------------------------------------------
# Ledger — selfmod_staging in the same state DB as selfmod_promotions
# ---------------------------------------------------------------------------

def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_state_db()), timeout=30)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS selfmod_staging ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " branch TEXT NOT NULL,"
        " sha TEXT NOT NULL,"
        " requested_by TEXT,"
        " status TEXT NOT NULL,"      # staging | staged | failed
        " detail TEXT,"
        " created_at INTEGER NOT NULL,"
        " decided_at INTEGER)")
    conn.commit()
    return conn


def _record(branch: str, sha: str, requested_by: str | None) -> int:
    conn = _conn()
    try:
        cur = conn.execute(
            "INSERT INTO selfmod_staging (branch, sha, requested_by, status,"
            " created_at) VALUES (?, ?, ?, 'staging', ?)",
            (branch, sha, requested_by, int(time.time())))
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


def _settle(rid: int, status: str, detail: str | None = None) -> None:
    conn = _conn()
    try:
        conn.execute(
            "UPDATE selfmod_staging SET status = ?, detail = ?, decided_at = ?"
            " WHERE id = ?", (status, detail, int(time.time()), rid))
        conn.commit()
    finally:
        conn.close()


def last_for_branch(branch: str, *, conn: sqlite3.Connection | None = None) -> dict | None:
    """The newest staging run for this branch, for the card. A run that died
    without settling reads as failed once it is stale — never a forever
    spinner. ``conn``: a caller's open ``_conn()`` to read on (not closed
    here) — a batch of cards then pays one connect, not one each."""
    try:
        own = conn is None
        if own:
            conn = _conn()
        try:
            row = conn.execute(
                "SELECT status, sha, requested_by, detail, created_at,"
                " decided_at FROM selfmod_staging WHERE branch = ?"
                " ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
        finally:
            if own:
                conn.close()
    except Exception:  # noqa: BLE001 — an unreadable ledger hides nothing else
        return None
    if not row:
        return None
    status, sha, requested_by, detail, created, decided = row
    if status == "staging" and (int(time.time()) - int(created or 0)) > STALE_RUN_SECS:
        status, detail = "failed", "the deploy never finished (stale run)"
    return {"status": status, "sha": sha, "requested_by": requested_by,
            "detail": detail, "at": decided or created}


def occupant() -> dict | None:
    """Who holds the single staging slot: the newest run that actually landed
    (status 'staged'), across ALL branches. Every deploy goes through this
    tool, so the ledger is the slot's truth — a hand checkout on the box is
    out of scope. Used to warn a deployer before they replace someone else's
    branch (two selfmod streams silently stomped each
    other's staging builds the same afternoon)."""
    try:
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT branch, sha, requested_by, decided_at, created_at"
                " FROM selfmod_staging WHERE status = 'staged'"
                " ORDER BY id DESC LIMIT 1").fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — an unreadable ledger must not block deploys
        return None
    if not row:
        return None
    branch, sha, requested_by, decided, created = row
    return {"branch": branch, "sha": sha, "requested_by": requested_by,
            "at": decided or created}


def _ago(epoch: int | None) -> str:
    secs = max(0, int(time.time()) - int(epoch or 0))
    if not epoch:
        return "at an unknown time"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 48 * 3600:
        return f"{secs // 3600}h ago"
    return f"{secs // 86400}d ago"


# ---------------------------------------------------------------------------
# Local git + remote ssh
# ---------------------------------------------------------------------------

def _git(*args: str, timeout: int = 300) -> str:
    r = subprocess.run(["git", *args], cwd=str(REPO), capture_output=True,
                       text=True, timeout=timeout)
    if r.returncode != 0:
        raise StagingRefused(
            f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[:400]}")
    return r.stdout.strip()


_SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
             "-o", "StrictHostKeyChecking=accept-new"]


def _ssh(cfg: StagingConfig, command: str, timeout: int = 120) -> str:
    """Run one command on the staging box. Every interpolated value has been
    validated against _SAFE_REF/_SAFE_SHA — nothing user-shaped reaches here
    unchecked."""
    r = subprocess.run(["ssh", *_SSH_OPTS, cfg.ssh, command],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise StagingRefused(
            f"staging ssh failed ({command.split()[0]}…): "
            f"{(r.stderr or r.stdout).strip()[:400]}")
    return r.stdout.strip()


def _healthy(cfg: StagingConfig, wait_secs: int = HEALTH_WAIT_SECS) -> bool:
    """Poll the PUBLIC /healthz — through staging's nginx, the same path a
    browser takes, so a dead proxy counts as unhealthy."""
    deadline = time.time() + wait_secs
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{cfg.url}/healthz", timeout=5) as resp:
                if resp.status == 200 and json.loads(resp.read() or b"{}").get("ok"):
                    return True
        except Exception:  # noqa: BLE001 — restarting is the expected state here
            pass
        time.sleep(3)
    return False


def _spa_changed(prev_sha: str, sha: str) -> bool:
    """Did web/ change between what staging ran and the candidate?
    Unknown (prev not reachable locally) → True: an extra rebuild is cheap,
    a missed one is the trap."""
    if not prev_sha:
        return True
    try:
        return bool(_git("diff", "--name-only", f"{prev_sha}..{sha}",
                         "--", "web/"))
    except StagingRefused:
        return True


# ---------------------------------------------------------------------------
# The deploy
# ---------------------------------------------------------------------------

def stage(branch: str, want_sha: str | None, requested_by: str | None,
          take_over: bool = False) -> dict:
    cfg = staging_config()
    if cfg is None:
        raise StagingRefused(
            "staging_not_configured: set NEO_STAGING_SSH and NEO_STAGING_URL "
            "(env or the instance env file) to connect a staging server")
    if not branch.startswith(BRANCH_PREFIX) or not _SAFE_REF.fullmatch(branch):
        raise StagingRefused(f"only {BRANCH_PREFIX}* branches deploy to staging")
    if want_sha and not _SAFE_SHA.fullmatch(want_sha.lower()):
        raise StagingRefused("malformed --sha")

    # Staging is a SINGLE slot — a deploy replaces whatever is on the box.
    # When that is a DIFFERENT branch, refuse until the deployer says they
    # mean it, naming whose work they are about to bump. Re-deploying the
    # same branch (the normal iterate loop) never trips this.
    occ = occupant()
    if occ and occ["branch"] != branch and not take_over:
        raise StagingRefused(
            "staging_occupied: staging is currently running "
            f"{occ['branch']} ({str(occ['sha'])[:7]}), deployed by "
            f"{occ['requested_by'] or 'unknown'} {_ago(occ['at'])} — deploying "
            "replaces it. Re-run with --take-over to bump it anyway.")

    _git("fetch", "--quiet", "origin")
    sha = _git("rev-parse", f"origin/{branch}")
    if want_sha and not sha.lower().startswith(want_sha.lower()):
        raise StagingRefused(
            f"branch_moved: origin/{branch} is {sha[:12]}, not {want_sha[:12]} "
            "— re-check and deploy the head you actually looked at")

    rid = _record(branch, sha, requested_by)
    try:
        out = _ssh(cfg, f"cd {cfg.repo} && git rev-parse HEAD"
                        " && git rev-parse --abbrev-ref HEAD")
        prev_sha, prev_ref = (out.splitlines() + ["", ""])[:2]

        # A dedicated incoming ref: pushing a checked-out branch is refused by
        # default, so the candidate travels on its own ref and the checkout is
        # an explicit, loggable step on the box.
        _git("push", "--force", cfg.push_url, f"{sha}:refs/staging/candidate")
        _ssh(cfg, f"cd {cfg.repo} && git checkout -q -B {branch} {sha}")

        spa = _spa_changed(prev_sha, sha)
        if spa:
            # The repo's own canonical SPA deploy, on the staging box. Its
            # browser smoke targets prod; staging's proof is the health poll
            # plus the human about to look at it.
            _ssh(cfg, f"cd {cfg.repo} && SKIP_SMOKE=1 bash tools/deploy_spa.sh",
                 timeout=SPA_BUILD_TIMEOUT)

        _ssh(cfg, "systemctl restart " + " ".join(cfg.services), timeout=120)
        if _healthy(cfg):
            _settle(rid, "staged")
            return {"ok": True, "branch": branch, "sha": sha, "url": cfg.url,
                    "spa_rebuilt": spa, "prev": prev_sha}

        # Unhealthy — put staging back where it was and say so plainly.
        detail = "unhealthy after deploy"
        if prev_sha:
            back = (f"git checkout -q -B {prev_ref} {prev_sha}"
                    if prev_ref and prev_ref != "HEAD"
                    else f"git checkout -q {prev_sha}")
            try:
                _ssh(cfg, f"cd {cfg.repo} && {back}")
                if spa:
                    _ssh(cfg, f"cd {cfg.repo} && SKIP_SMOKE=1 bash tools/deploy_spa.sh",
                         timeout=SPA_BUILD_TIMEOUT)
                _ssh(cfg, "systemctl restart " + " ".join(cfg.services), timeout=120)
                detail += " — rolled back to " + prev_sha[:12]
                detail += ", healthy again" if _healthy(cfg) else ", STILL UNHEALTHY"
            except StagingRefused as e:
                detail += f" — rollback also failed: {e}"
        _settle(rid, "failed", detail)
        return {"ok": False, "branch": branch, "sha": sha, "detail": detail}
    except Exception as e:  # noqa: BLE001 — the row must never stay open
        _settle(rid, "failed", str(e)[:500])
        raise


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--branch")
    ap.add_argument("--sha", help="refuse unless origin/<branch> is this commit")
    ap.add_argument("--requested-by", help="who asked (ledger attribution)")
    ap.add_argument("--take-over", action="store_true",
                    help="deploy even though a DIFFERENT branch currently "
                         "holds the staging slot (bumps it)")
    ap.add_argument("--status", action="store_true",
                    help="report config + the branch's last run; deploy nothing")
    args = ap.parse_args()

    if args.status:
        cfg = staging_config()
        print(json.dumps({
            "configured": cfg is not None,
            **({"url": cfg.url, "ssh": cfg.ssh, "repo": cfg.repo} if cfg else {}),
            "occupant": occupant(),
            "last": last_for_branch(args.branch) if args.branch else None}))
        return 0
    if not args.branch:
        ap.error("--branch is required (or --status)")
    try:
        out = stage(args.branch, args.sha, args.requested_by,
                    take_over=args.take_over)
    except StagingRefused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        print(json.dumps({"ok": False, "refused": True, "detail": str(e)[:600]}))
        return 3
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
