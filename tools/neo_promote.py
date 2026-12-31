#!/usr/bin/env python3
"""Promote one of Neo's own self-modifications to the deploy branch — safely.

WHY THIS EXISTS: Neo needs a working path to update itself without
shredding git, one that is super-admin gated and approved.

Everything around this already existed and none of it closed the loop:

  * ``workspace_guard`` decides whether Neo MAY edit its own code (super
    admin only). It says nothing about shipping.
  * ``tools/selfmod_worktree.sh`` (today) keeps the edit out of the deployed
    tree, so a self-fix can no longer switch the running box's branch.
  * the boot guard refuses to START on an unpromoted branch.

What was left was a HUMAN typing git commands — which meant either the owner ran
four commands per fix, or the fix sat unpromoted until someone noticed (the
tree: 91 modified tracked files on a 2-day-old commit).

So promotion becomes ONE approved action, and every way it can go wrong is a
refusal or an automatic rollback rather than a mess someone has to unpick:

  1. an APPROVAL recorded by a super admin, pinned to an exact commit sha —
     re-approve if the branch moves;
  2. every commit being promoted carries ``Authorized-By:`` (who asked);
  3. FAST-FORWARD ONLY: if the deploy branch moved, refuse and say so. This
     never force-pushes, never rebases, never resets a branch someone else
     may have pulled;
  4. NO NEW test failures versus the current deploy commit — measured, not
     assumed, by running the suite at BOTH commits. A fixed baseline list
     would rot into "ignore the red";
  5. restart, then HEALTH GATE on /healthz — and on failure, roll the deploy
     branch back to the exact pre-merge sha, restart again, and confirm
     recovery. A promotion that leaves prod unhealthy undoes itself.

Nothing here rewrites history. The rollback is ``git update-ref`` back to a
sha this script recorded seconds earlier, on a local branch, never a push.

CLI:
    python3 tools/neo_promote.py --branch selfmod/x --approver a@b.com
    python3 tools/neo_promote.py --branch selfmod/x --check      # gates only
"""
from __future__ import annotations

import argparse
import ast
import atexit
import concurrent.futures
import contextlib
import fcntl
import functools
import json
import os
import re
import shutil
import signal
import subprocess
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

# Identity stamped on the engine's own mechanical merge commits. Deployment
# data, not code. Resolution order (per field): env NEO_PROMOTE_EMAIL /
# NEO_PROMOTE_NAME (ECHO_PROMOTE_* accepted) -> the org's own settings
# (assistant_mailbox; "<assistant_name> (promotion engine)") -> a neutral
# local identity, never another org's. Resolved at merge time, read-only, so
# an org that seeds its assistant identity gets its own engine identity with
# no .env line (super-admin answer 8).
_ENGINE_EMAIL = (_env_get("NEO_PROMOTE_EMAIL")
                 or "").strip()
_ENGINE_NAME = (_env_get("NEO_PROMOTE_NAME")
                or "").strip()
_NEUTRAL_ENGINE_EMAIL = "promotion-engine@localhost"
_NEUTRAL_ENGINE_NAME = "Neo (promotion engine)"


def _org_identity_values(db: Path) -> dict:
    """assistant_name / assistant_mailbox from org_kv, read-only. {} when the
    DB or the table is missing; never creates or migrates anything."""
    if not db.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return {}
    out: dict = {}
    try:
        rows = conn.execute(
            "SELECT key, value FROM org_kv WHERE key IN "
            "('assistant_name', 'assistant_mailbox')").fetchall()
        for k, v in rows:
            try:
                val = json.loads(v) if v is not None else None
            except ValueError:
                continue
            if isinstance(val, str) and val.strip():
                out[k] = val.strip()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()
    return out


def _engine_identity() -> tuple[str, str]:
    """(name, email) for the engine's own merge commits."""
    name, email = _ENGINE_NAME, _ENGINE_EMAIL
    if not (name and email):
        org = _org_identity_values(_state_db())
        if not email:
            mb = org.get("assistant_mailbox", "").lower()
            email = mb if "@" in mb and not any(c in mb for c in " \n<>\"") else ""
        if not name and org.get("assistant_name"):
            name = f"{org['assistant_name']} (promotion engine)"
    return (name or _NEUTRAL_ENGINE_NAME), (email or _NEUTRAL_ENGINE_EMAIL)


# A merge made ON A REQUESTER'S BEHALF (the catch-up a super admin's tap
# triggers) credits that person, the same identity tools/selfmod_ship.py
# stamps: "Neo (for <Full Name>) <email>" as
# author AND committer, plus "Agent: Neo" / "Agent-Operator: <email>"
# trailers. A pure machine merge with no requester (the batch candidate,
# which combines several people's branches) keeps _engine_identity().
_AGENT_NAME = "Neo"


def _requester_name(email: str) -> str:
    """users.name for this email, read-only; else the email's local part
    title-cased. Never creates or migrates anything."""
    email = (email or "").strip().lower()
    db = _state_db()
    name = ""
    if db.exists():
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            try:
                row = conn.execute("SELECT name FROM users WHERE lower(email) = ?",
                                   (email,)).fetchone()
                name = (row[0] or "") if row else ""
            finally:
                conn.close()
        except sqlite3.Error:
            name = ""
    name = " ".join(re.sub(r"[<>\n\r\t\"]+", " ", name).split())
    if name:
        return name
    local = email.split("@", 1)[0]
    return " ".join(w.capitalize() for w in re.split(r"[._+-]+", local) if w) or local


def _requester_identity(email: str) -> tuple[str, str]:
    email = (email or "").strip().lower()
    return f"{_AGENT_NAME} (for {_requester_name(email)})", email


def _agent_trailers(email: str) -> str:
    email = (email or "").strip().lower()
    return f"Agent: {_AGENT_NAME}\nAgent-Operator: {email}\n"

def _load_by_path(modname: str, *rel: str):
    """A stdlib-only module of THIS tree (neo/core/paths.py, units.py), loaded
    by file so this engine needs nothing on sys.path: it runs before the neo
    package is importable."""
    import importlib.util
    mod = sys.modules.get(modname)
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location(
        modname, Path(__file__).resolve().parents[1].joinpath(*rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[modname] = mod
    spec.loader.exec_module(mod)
    return mod


def _paths():
    """neo.core.paths: NEO_HOME / NEO_DATA (env, else <code>/.neo-layout)."""
    return _load_by_path("_neo_core_paths", "neo", "core", "paths.py")


# The tree this engine promotes INTO: NEO_HOME (the installed code dir).
REPO = Path(_paths().home())
def _deploy_branch_default(repo) -> str:
    """Stdlib copy of neo.core.config.deploy_branch: env,
    else <repo>/deploy/DEPLOY_BRANCH, else "main"."""
    import re as _re
    v = (_env_get("NEO_DEPLOY_BRANCH") or "").strip()
    if v:
        return v
    try:
        line = (Path(repo) / "deploy" / "DEPLOY_BRANCH").read_text(encoding="utf-8").splitlines()[0].strip()
        if _re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", line) and ".." not in line:
            return line
    except (OSError, IndexError):
        pass
    return "main"


def _pkg():
    """tools/neo_packaged.py: how a change ships on an INSTALLED Neo (a
    release directory, no git checkout)."""
    return _load_by_path("_neo_packaged", "tools", "neo_packaged.py")


def _packaged() -> bool:
    return _pkg().packaged(REPO)


def _git_repo() -> Path:
    """Where git runs: the deployed checkout, or an installed Neo's src.git."""
    return _pkg().git_repo(_paths().data()) if _packaged() else Path(REPO)


@contextlib.contextmanager
def _pkg_refusals():
    """The installed path's refusals, as this engine's."""
    try:
        yield
    except _pkg().Refused as e:
        raise PromotionRefused(str(e), environmental=e.environmental) from e


DEPLOY_BRANCH = _pkg().DEPLOY_BRANCH if _packaged() else _deploy_branch_default(REPO)


def _units():
    """THE unit table (neo/core/units.py), by role. Loaded FRESH on every call:
    its module-level values (the nginx upstream path, which units exist) come
    from the environment and the box, and a cached copy would freeze them."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_neo_core_units", Path(__file__).resolve().parents[1] / "neo" / "core" / "units.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _unit(role: str) -> str:
    return _units().unit(role)


def _named(name: str) -> str:
    """A unit named by ROLE ("web", "sessions") or by its unit name -> the
    unit name. Not ours -> unchanged."""
    mod = _units()
    # unit()/role_of() only, never the UNITS table: the units.py on disk may be
    # from another release than this engine (see neo/core/units.py).
    try:
        return mod.unit(name)
    except KeyError:
        return name


SERVICE = _named(_env_get("NEO_SERVICE", "web"))
# EVERY long-running unit that imports this repo, not just the web app. The
# session worker (every web + email turn) and the Slack channel are separate
# processes that had been running through four promotions —
# so nothing promoted into the session worker or the Slack channel was live until
# someone restarted them by hand.
# The web app is restarted FIRST and is the one /healthz gates on; the others
# must come back `active`. NEO_SERVICES takes roles or unit names.
SERVICES = [
    _named(u) for u in _env_get("NEO_SERVICES", f"{SERVICE} sessions slack").split()
    if u
]

def _public_base_url() -> str:
    """Where links in promotion notices point: VULCAN_PUBLIC_URL, else the
    org's public_base_url, else "" (relative). No hostname in code."""
    env = (os.environ.get("VULCAN_PUBLIC_URL") or "").strip().rstrip("/")
    if env:
        return env
    try:
        _repo_importable()
        from neo.core import public_urls  # noqa: WPS433
        return public_urls.base_url()
    except Exception:  # noqa: BLE001
        return ""

def _health_url() -> str:
    """Where /healthz actually is — derived, not guessed.

    I first hardcoded port 5000. Prod binds VULCAN_PORT=8443, so the gate
    would have found nothing after every restart, called a perfectly healthy
    promotion unhealthy, and rolled it back. A wrong health probe is worse
    than none: it turns the safety net into the outage.

    Order: an explicit ECHO_HEALTH_URL, then the port the SERVICE UNIT says
    it binds (the same source of truth the app reads), then this process's
    own env, then the prod default.
    """
    explicit = _env_get("NEO_HEALTH_URL")
    if explicit:
        return explicit
    port = None
    try:
        env = subprocess.run(
            ["systemctl", "show", SERVICE, "-p", "Environment", "--no-pager"],
            capture_output=True, text=True, timeout=30).stdout
        for tok in env.replace("Environment=", " ").split():
            if tok.startswith("VULCAN_PORT="):
                port = tok.split("=", 1)[1].strip()
    except (OSError, subprocess.SubprocessError):
        pass
    port = port or os.environ.get("VULCAN_PORT") or "8443"
    host = os.environ.get("VULCAN_HOST", "127.0.0.1")
    return f"http://{host}:{port}/healthz"


HEALTH_URL = _health_url()
HEALTH_TIMEOUT_SECS = int(_env_get("NEO_HEALTH_TIMEOUT_SECS", "90"))
# Defaults to the install's ledger (<NEO_DATA>/web-data, where the web app
# reads it). NEO_PROMOTE_LOG pins it elsewhere: a run from a worktree (every
# gate check runs the suite in a detached one) must not write into the live
# audit trail. The suite also quarantines it in neo/web/tests/conftest.py.
AUDIT_LOG = Path(_env_get("NEO_PROMOTE_LOG", str(Path(_paths().web_data_dir()) / "promotions.jsonl")))
# Where _audit writes when AUDIT_LOG is not writable by this user (see there).
AUDIT_FALLBACK = Path(_env_get("NEO_PROMOTE_LOG_FALLBACK", str(Path.home() / "neo-promotions.jsonl")))
# Only branches whose names say "this is Neo editing itself" are promotable
# here. A feature branch a human is driving goes through review, not this.
BRANCH_PREFIX = "selfmod/"


class PromotionRefused(RuntimeError):
    """A gate said no. The message is written to be read by a person.

    When the TEST gate is what refused, ``new_failures`` carries the FULL
    per-suite map of newly failing test ids (G2.2). The message
    itself names at most REFUSAL_NAMED_CAP of them — a disk-full run once
    produced "1218 failures" and the full list belongs on the audit record
    and the approval card, not in a terminal-width error. Every other gate
    leaves it empty.
    """

    def __init__(self, msg: str = "",
                 *, new_failures: dict[str, list[str]] | None = None,
                 environmental: bool = False):
        super().__init__(msg)
        self.new_failures: dict[str, list[str]] = new_failures or {}
        # ``environmental``: the ENVIRONMENT refused (a dirty deployed tree,
        # an unreachable remote, a failing health probe) before the branch
        # itself was ever judged. Such a refusal must not consume the
        # approval: the tap is pinned to an exact sha, nothing about that sha
        # was found wanting, and burning it turns one box-state hiccup into a
        # human owing a second tap (a dirty-tree
        # ff-merge failure flipped the owner's approval to 'refused' and the
        # follow-up run then refused for want of an approval).
        self.environmental = environmental


class PromotionSuperseded(PromotionRefused):
    """Nothing to ship: this exact branch already shipped.

    Not a failure, and it must not read as one. Two approvals of one branch
    (a page that listed it while its first promotion was still running) end
    with the second queueing on the deploy lock, taking it after the first
    merged and DELETED the branch on origin, and dying on `git fetch origin
    <branch>` — a red "refused" for a commit that shipped nine seconds
    earlier.
    """


# --- plumbing -----------------------------------------------------------------

def _git(*args: str, cwd: Path | None = None, check: bool = True) -> str:
    r = subprocess.run(["git", *args], cwd=str(cwd or _git_repo()),
                       capture_output=True, text=True, timeout=180)
    if check and r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        # WRONG USER is the likeliest first-run failure and git's own wording
        # sends you looking for a deleted repo. The checkout is owned by a
        # service account whose ~/.ssh holds the deploy key; run it as root
        # and GitHub answers "Repository not found" to an SSH key it does not
        # recognise.
        if "Repository not found" in err or "Could not read from remote" in err:
            import getpass
            import pwd
            try:
                pw = pwd.getpwuid(os.stat(REPO / ".git").st_uid)
                owner, home = pw.pw_name, pw.pw_dir
            except (KeyError, OSError):
                owner, home = "the repo owner", "<its home folder>"
            me = getpass.getuser()
            if me != owner:
                raise PromotionRefused(
                    f"git cannot reach the remote as user '{me}'.\n"
                    f"This checkout belongs to '{owner}', and the deploy key "
                    f"lives in that account — GitHub answers 'Repository not "
                    f"found' to a key it doesn't know, which reads like a "
                    f"missing repo but is an auth failure.\n\n"
                    # Not on the terminal: that account could read what is typed there.
                    f"  sudo setsid -w runuser -u {owner} -- env HOME={home} "
                    f"{sys.executable} {__file__} --branch <branch> "
                    f"--approver <you@…> </dev/null 2>&1 | cat -v\n",
                    environmental=True)
        # A git failure is the BOX refusing (dirty tree, moved branch,
        # unreachable remote) — never a verdict on the candidate's code, so
        # it must not burn an approval. The code gates (tests, provenance,
        # trailers) raise their own non-environmental PromotionRefused.
        raise PromotionRefused(f"git {' '.join(args)} failed:\n{err}",
                               environmental=True)
    return r.stdout.strip()


def repo_write_problems(git_dir: Path | None = None, *, limit: int = 20) -> list[str]:
    """CHOWN-FREE self-heal check: every directory git writes
    into while merging — ``objects/`` and its fan-out dirs, ``refs/``,
    ``logs/`` — must be writable by the OWNER of the .git directory, which is
    who the engine runs as. A single root-owned ``objects/e0`` made about one
    merge in 256 fail with "insufficient permission for adding an object".
    Judged from ownership + mode bits, never os.access: the
    caller is often root, for whom everything is writable. Returns the bad
    paths (at most ``limit``); [] = clean. An unreadable .git returns a
    one-line problem rather than raising."""
    import pwd
    import stat as _stat
    git_dir = Path(git_dir or (_git_repo() if _packaged() else REPO / ".git"))
    try:
        st = git_dir.stat()
    except OSError as e:
        return [f"{git_dir}: {e}"]
    uid = st.st_uid
    try:
        pw = pwd.getpwuid(uid)
        groups = set(os.getgrouplist(pw.pw_name, pw.pw_gid))
    except (KeyError, OSError):
        groups = {st.st_gid}

    def writable(path: Path) -> bool:
        try:
            m = path.lstat()
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if not _stat.S_ISDIR(m.st_mode):
            return True
        if m.st_uid == uid:
            return bool(m.st_mode & _stat.S_IWUSR)
        if m.st_gid in groups:
            return bool(m.st_mode & _stat.S_IWGRP)
        return bool(m.st_mode & _stat.S_IWOTH)

    bad: list[str] = []
    roots = [git_dir / "objects", git_dir / "refs", git_dir / "logs"]
    for root in roots:
        if not writable(root):
            bad.append(str(root))
        try:
            if root.name == "objects":
                kids = [d for d in root.iterdir()
                        if len(d.name) == 2 or d.name in ("pack", "info")]
            else:
                kids = [Path(dp) / dn for dp, dns, _f in os.walk(root) for dn in dns]
        except OSError as e:
            bad.append(f"{root}: {e}")
            continue
        for d in kids:
            if not writable(d):
                bad.append(str(d))
                if len(bad) >= limit:
                    return bad
    return bad

def _live_db_guard():
    """neo/core/live_db_guard.py from THIS file's tree, loaded by path (this
    engine runs before the neo package is importable). The conftests load the
    same module under the same name, so an attempt recorded here fails their
    session. None if the file is missing."""
    import importlib.util
    name = "neo.core.live_db_guard"
    mod = sys.modules.get(name)
    if mod is not None:
        return mod
    path = Path(__file__).resolve().parents[1] / "neo" / "core" / "live_db_guard.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sys.modules[name] = mod
    return mod


def _state_db() -> Path:
    """NEO_STATE_DB, else the install's state.db (<NEO_DATA>/state.db). Under a test run (the
    live-DB guard's marker) a path that resolves to the LIVE database is
    refused rather than opened: REPO defaults to the
    deployed tree, so a test that forgot NEO_STATE_DB used to write
    the promotion tables (and the Store boot seed) into prod."""
    default = Path(_paths().state_db_path())
    guard = _live_db_guard()
    if guard is not None and guard.guard_active():
        return Path(guard.resolve_state_db(default))
    return Path(os.environ.get("NEO_STATE_DB") or str(default))


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_state_db()), timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS selfmod_promotions ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " branch TEXT NOT NULL,"
        " sha TEXT NOT NULL,"           # the exact commit approved
        " approver TEXT NOT NULL,"
        " status TEXT NOT NULL,"        # approved | promoted | rolled_back | refused
        " detail TEXT,"
        " prev_deploy_sha TEXT,"        # what to roll back TO
        " created_at INTEGER NOT NULL,"
        " decided_at INTEGER)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_selfmod_promotions_status"
        " ON selfmod_promotions(status, created_at)"
    )
    # Which thread a selfmod branch came from — so the approval card lands in
    # the conversation that produced the fix, and "Ask Neo to resolve" goes
    # back to the same thread instead of a stranger's.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS selfmod_branch_tasks ("
        " branch TEXT PRIMARY KEY,"
        " task_number INTEGER NOT NULL,"
        " created_at INTEGER NOT NULL)"
    )
    # "Ask Neo to resolve" is one tap, so it needs one MEMORY. Without this
    # table the tap was stateless: the offer lived in React state keyed by a
    # single branch, so tapping branch B erased branch A's "handed to Neo"
    # and put A's button back, which invites the next tap and posts another
    # identical refusal turn. Repeat taps must be ignored. One row per branch; the
    # promotion row it was asked ABOUT is what makes it expire.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS selfmod_resolve_asks ("
        " branch TEXT PRIMARY KEY,"
        " promotion_id INTEGER NOT NULL,"   # newest ledger row at ask time
        " sha TEXT,"                        # the commit that was refused
        " asked_by TEXT NOT NULL,"
        " asked_at INTEGER NOT NULL,"
        " task_number INTEGER)"
    )
    # CONTENT REFUSALS OUTLIVE THE PROCESS THAT SAW THEM.
    # _CONTENT_REFUSED is per-process memory, so a refusal from another
    # run (a --check, the card's pre-check, an earlier single ship) was
    # invisible to the next batch: free-personal-account was refused at
    # 00:08:09 and a batch took it 41 s later, holding the deploy lock 58 min
    # to go red on the same test. One row per (branch, sha): a new push is new
    # content and is judged afresh.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS selfmod_content_refusals ("
        " branch TEXT NOT NULL,"
        " sha TEXT NOT NULL,"               # origin head when it was refused
        " reason TEXT NOT NULL,"
        " refused_at INTEGER NOT NULL,"
        " PRIMARY KEY (branch, sha))"
    )
    return conn


# ---------------------------------------------------------------------------
# The approval CARD — the gate as something in the thread, not a settings page
# ---------------------------------------------------------------------------

CARD_ID_PREFIX = "selfmod--"


def _card_id(branch: str) -> str:
    """The card's draft_id rides in a URL path segment
    (/drafts/{draft_id}/send). Starlette decodes %2F before matching, so a
    branch name's slash broke every card action with a bare 404 on the first
    tap. No slashes, no colons: selfmod--no-echo-cc-by-default."""
    name = branch.removeprefix(BRANCH_PREFIX)          # "selfmod/" is implied
    return CARD_ID_PREFIX + name.replace("/", "--").replace(":", "-")


def remember_branch_task(branch: str, task_number: int) -> None:
    conn = _conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO selfmod_branch_tasks (branch, task_number,"
            " created_at) VALUES (?, ?, ?)", (branch, int(task_number), int(time.time())))
        conn.commit()
    finally:
        conn.close()


def task_for_branch(branch: str) -> int | None:
    conn = _conn()
    try:
        row = conn.execute("SELECT task_number FROM selfmod_branch_tasks WHERE"
                           " branch = ?", (branch,)).fetchone()
    finally:
        conn.close()
    return int(row[0]) if row else None


# ---------------------------------------------------------------------------
# "Ask Neo to resolve" — the tap's memory
# ---------------------------------------------------------------------------
#
# A resolve tap posts a turn into the branch's thread. That turn is expensive
# and non-idempotent, so the tap has to be: the second tap on a branch Neo is
# already resolving must do NOTHING. The state also has to OUTLIVE the page —
# the refusal that matters usually lands minutes later, from a detached
# runner, on a reloaded tab (see selfmod_resolve_asks in _conn()).
#
# An ask dies the moment the ledger moves on. Whatever the resolve turn did —
# pushed a fix and posted a fresh card ('asked'), got approved, shipped, was
# retired, or was refused AGAIN on new work — a NEW row for that branch means
# the refusal the human was looking at is history, and the next refusal
# deserves its own tap. Anything else re-offers a dead refusal, which is the
# other half of this bug (brief-evals row 523 'approved' while row 514's
# refusal card still offered to resolve it).
#
# The TTL is only a backstop for the case the ledger never moves at all — a
# resolve turn that died silently must not wedge the button forever.
RESOLVE_ASK_TTL_SECS = int(_env_get("NEO_RESOLVE_ASK_TTL_SECS", 6 * 3600))


def _newest_promotion_id(conn, branch: str) -> int:
    row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM selfmod_promotions"
                       " WHERE branch = ?", (branch,)).fetchone()
    return int(row[0] or 0)


def record_resolve_ask(branch: str, *, asked_by: str, task_number: int | None,
                       sha: str | None = None) -> dict:
    """Remember that this branch was handed to Neo, against the ledger row
    that was its newest word at the time."""
    conn = _conn()
    try:
        ask = {
            "branch": branch,
            "promotion_id": _newest_promotion_id(conn, branch),
            "sha": (sha or "") or None,
            "asked_by": asked_by,
            "asked_at": int(time.time()),
            "task_number": int(task_number) if task_number else None,
        }
        conn.execute(
            "INSERT OR REPLACE INTO selfmod_resolve_asks (branch, promotion_id,"
            " sha, asked_by, asked_at, task_number) VALUES (?, ?, ?, ?, ?, ?)",
            (ask["branch"], ask["promotion_id"], ask["sha"], ask["asked_by"],
             ask["asked_at"], ask["task_number"]))
        conn.commit()
    finally:
        conn.close()
    return ask


def clear_resolve_ask(branch: str) -> None:
    conn = _conn()
    try:
        conn.execute("DELETE FROM selfmod_resolve_asks WHERE branch = ?", (branch,))
        conn.commit()
    finally:
        conn.close()


def live_resolve_ask(branch: str) -> dict | None:
    """The in-flight ask for this branch, or None if there is none, the ledger
    has moved on since (SUPERSEDED), or it is older than the backstop TTL.

    Reads fail OPEN on purpose: an unreadable ledger answers None, so the
    cost of a broken table is a duplicate turn, not a stuck branch nobody can
    hand back. Dedupe is a convenience; the offer is the capability."""
    try:
        conn = _conn()
    except Exception:  # noqa: BLE001
        return None
    try:
        row = conn.execute(
            "SELECT branch, promotion_id, sha, asked_by, asked_at, task_number"
            " FROM selfmod_resolve_asks WHERE branch = ?", (branch,)).fetchone()
        if not row:
            return None
        ask = dict(zip(("branch", "promotion_id", "sha", "asked_by", "asked_at",
                        "task_number"), row))
        if int(time.time()) - int(ask["asked_at"] or 0) > RESOLVE_ASK_TTL_SECS:
            return None
        if _newest_promotion_id(conn, branch) > int(ask["promotion_id"] or 0):
            return None                      # a newer verdict: the ask is spent
        return ask
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def resolve_asks(branches=None) -> dict:
    """Live asks keyed by branch — what the history list needs so the
    hand-off survives a reload and a tap on a different row."""
    out: dict = {}
    try:
        conn = _conn()
        try:
            names = conn.execute(
                "SELECT branch FROM selfmod_resolve_asks").fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return out
    wanted = set(branches) if branches is not None else None
    for (name,) in names:
        if wanted is not None and name not in wanted:
            continue
        if (ask := live_resolve_ask(name)):
            out[name] = ask
    return out


# The per-user opt-in that lets a PREVIEW catch its own branch up. Default
# off, and deliberately so: the catch-up merge pushes a commit to the selfmod
# branch signed `Authorized-By: <that person>`, which is a write done in
# someone's name while nobody is looking at it. That is a thing to opt into,
# not a thing to discover.
AUTO_CATCH_UP_SETTING = "promote_auto_catch_up"


def _auto_catch_up_signer(branch: str) -> str | None:
    """Who, if anyone, has asked previews of this branch to catch themselves up.

    The tap has always done this (promote() passes the approver as
    catch_up_as). The PREVIEW could not, for the one real reason that a
    catch-up merge needs a human name to sign it and a preview has no
    approver. The branch's own task has one: its requester. So the signature
    is still a real person who asked for it, just asked once in a setting
    instead of once per branch.

    Any failure answers None — the branch is then refused as behind, exactly
    as before, which is the outcome this is trying to improve on and a safe
    place to land."""
    try:
        task = task_for_branch(branch)
        if not task:
            return None
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT owner_email FROM tasks WHERE task_number = ?",
                (task,)).fetchone()
            owner = ((row[0] if row else "") or "").strip().lower()
            if not owner:
                return None
            row = conn.execute(
                "SELECT settings_json FROM user_settings WHERE user_email = ?",
                (owner,)).fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            return None
        if json.loads(row[0]).get(AUTO_CATCH_UP_SETTING) is not True:
            return None
        # THE SIGNATURE HAS TO MEAN SOMETHING. `Authorized-By:` on a selfmod
        # commit says a super admin asked for this change; a stored setting
        # may not mint that line for somebody who could not have approved the
        # ship by hand. Today this is belt-and-braces — a non-super-admin's
        # turn is blocked by workspace_guard long before it has a selfmod
        # branch to catch up — but the invariant should be stated where it is
        # relied on, not left to be re-derived from three other facts.
        # Deliberately the SAME helper the approval gate uses, so "who may
        # sign" cannot drift from "who may ship".
        if not _is_super_admin(owner):
            print(f"[promote] {owner} has the auto-catch-up setting on but is "
                  "not a super admin — not signing a catch-up for them",
                  file=sys.stderr)
            return None
        return owner
    except Exception as e:  # noqa: BLE001 — a settings read must never break a gate
        print(f"[promote] could not read the auto-catch-up setting: {e}",
              file=sys.stderr)
    return None


def card_meta_for(branch: str, sha: str | None = None,
                  commits: list[str] | None = None) -> dict:
    """What the card shows. The model may emit a bare marker (branch + sha +
    title); everything else is filled from git here so the thread never
    depends on the model transcribing shas and subjects correctly."""
    if not sha:
        # Best effort: as root (the web app) this fetch fails and we fall back
        # to whatever origin/* this clone last saw; the engine's own runs
        # always fetch first as the owner.
        _git("fetch", "--quiet", "origin", branch, DEPLOY_BRANCH, check=False)
    sha = (sha or _git("rev-parse", f"origin/{branch}", check=False) or "").strip()
    deploy = _git("rev-parse", f"origin/{DEPLOY_BRANCH}", check=False)
    if commits is None:
        # Oldest first, real changes only: a catch-up merge is plumbing, not
        # something the approver is approving (the first three cards were
        # titled "Merge origin/… into selfmod/…").
        commits = ([c for c in _git("rev-list", "--reverse", "--no-merges",
                                    f"{deploy}..{sha}", check=False).splitlines() if c]
                   if sha and deploy else [])
    subjects = [(_git("log", "-1", "--format=%s", c, check=False) or c[:12]) for c in commits[:10]]
    real = [t for t in subjects if not t.startswith("Merge ")]
    return {
        "type": "selfmod", "draft_id": _card_id(branch), "branch": branch,
        "sha": sha, "commits": real or subjects, "commit_count": len(real or subjects),
        "title": (real or subjects or [branch])[0], "deploy_branch": DEPLOY_BRANCH,
        # WHERE the title came from. A commit subject is written for the log,
        # not for the person approving — headlined as the card it reads as a
        # request (a card titled "disk reaper: let the worktree stage actually
        # run as root" looks like it is asking for root). The renderer uses this to demote a borrowed subject into the
        # commit list and headline the card with the branch instead. Only the
        # marker's own `title` is a plain-language line, so anything derived
        # here is "commit".
        "title_from": "commit",
    }


def plain_language_title(meta: dict) -> str | None:
    """The card's title IF a human or the model wrote it as one.

    ``card_meta_for`` borrows the first commit subject when the marker carried
    no title, and a subject is written for the log: headlined as the card it
    reads as a request rather than a description, and a technical title can
    alarm the approver. ``title_from`` records which it is.

    Cards written before that flag existed get the same answer inferred: a
    title that is one of the card's OWN commit subjects was borrowed,
    anything else was written for the card.
    """
    title = str(meta.get("title") or "").strip()
    if not title:
        return None
    src = meta.get("title_from")
    if src == "commit":
        return None
    if src:
        return title
    subjects = {str(c).strip() for c in (meta.get("commits") or [])}
    return None if title in subjects else title


def _gate_org_key(env: dict) -> dict:
    """Put THE router's credential decision into a gate suite env, in place.

    The gate is a NAMED system job (spawn_options.SYSTEM_JOBS
    "promote_gate"): no person is behind a promotion's suites, so the router
    — not this file — authorises the org key for it. Only the
    credential names are copied; the rest of the env is the caller's, which
    the gate deliberately measures. If the router cannot be asked, or refuses,
    the promotion is REFUSED: a suite run on an env with no credential would
    fall back to the box's OAuth login file."""
    try:
        _repo_importable()
        from neo.core import spawn_options  # noqa: WPS433
        d = spawn_options.auth_env(dict(env), None, None, system_job="promote_gate")
    except Exception as e:  # noqa: BLE001
        raise PromotionRefused(
            f"the Claude credential router is unavailable for the gate env "
            f"({type(e).__name__}); refusing rather than running the suites on "
            f"the box login file") from None
    if not d.authorized:
        raise PromotionRefused(
            f"no authorized Claude credential for the gate env ({d.reason}); "
            f"refusing rather than running the suites on the box login file")
    for name in (spawn_options.KEY_ENV, spawn_options.TOKEN_ENV, "ANTHROPIC_AUTH_TOKEN"):
        env[name] = d.env.get(name, "")
    return env


def _repo_importable() -> None:
    """Make the deployed tree's modules importable — WITHOUT shadowing a tree
    that is already on the path.

    These call sites used to PREPEND the deployed tree (and the old Slack channel
    dir) to sys.path,
    which is a process-wide side effect that outlives the import. Anything
    that merely IMPORTS this module inherited it — notably
    neo/web/tests/test_selfmod_promotion.py, which runs inside the gate's own
    candidate suite. From that point on, every test file collected after it
    resolved Neo's modules from the deployed tree instead of the tree under test,
    so a module the candidate ADDS looks absent and its tests fail for a
    reason that has nothing to do with the candidate. The gate was measuring
    deployed code against candidate tests (found, by the first
    branch to add a new bot module).

    Appending instead of prepending keeps the real tool working — nothing else
    on the path provides ``storage``/``workspace_guard``/``notify_user`` — while
    leaving any tree that IS on the path in front, where it belongs. Idempotent,
    because this runs on every call.
    """
    if str(REPO) not in sys.path:
        sys.path.append(str(REPO))


# What an approval of ONE commit leaves on its card. Approval is pinned to an
# exact sha, so none of it may ride onto the card for another commit.
# Mirrors neo/web/routes/tasks.py _SELFMOD_APPROVAL_KEYS (the marker path).
CARD_APPROVAL_KEYS = ("approved_by", "approved_at", "approval_id",
                      "auto_approved", "auto_approved_via", "shipping",
                      "auto_ship_hold", "refusal_notified_at")


def _approval_is_stale(prev: dict, sha: str) -> bool:
    """True when the approval ``prev`` records is NOT an approval of ``sha``.

    Example: auto-ship approved writer-lock-telemetry;
    the batch refused it; auto-resolve merged the deploy branch and
    re-ran ``--check --task``, and THIS refresh carried approved_by onto the
    card for the merged commit. A card with approved_by is closed, so auto-ship never
    offered the new commit and auto-resolve kept handing it back. The marker
    path already sheds these keys on a sha move (_carry_card_meta), but the
    engine posts first, at the new sha, so the marker saw no move.

    Two ways to be stale: the card's own sha moved, or (healing a card that
    already inherited one) its approval_id names a ledger row for another
    commit. An unreadable ledger keeps the card as it is."""
    if not prev.get("approved_by") and not prev.get("approval_id"):
        return False
    old = str(prev.get("sha") or "")
    if old and sha and old != sha:
        return True
    aid = prev.get("approval_id")
    if not aid or not sha:
        return False
    try:
        conn = _conn()
        try:
            row = conn.execute("SELECT sha FROM selfmod_promotions WHERE id = ?",
                               (int(aid),)).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — unknown is not stale
        return False
    approved = str((row[0] if row else "") or "")
    return bool(approved) and not (sha.startswith(approved) or approved.startswith(sha))


def post_approval_card(task_number: int, branch: str, sha: str | None = None,
                       commits: list[str] | None = None,
                       extra: dict | None = None) -> dict:
    """Append the approval card to the thread — or refresh the one already
    there (one card per branch; a moved head updates it in place, keeping
    whatever the card already recorded about who approved what).

    ``extra`` merges additional fields into the card's payload — the test
    gate uses it to put the FULL list of newly failing ids on the card
    (G2.2), so "Ask Neo to resolve" can name every test, not just the 30
    the refusal message showed."""
    _repo_importable()
    from neo.core import storage  # noqa: WPS433
    store = storage.Store.system(_state_db(), reason="promotion engine")
    meta = card_meta_for(branch, sha, commits)
    did = meta["draft_id"]
    existing = store.get_vulcan_draft(int(task_number), did)
    if existing:
        try:
            prev = json.loads(existing.get("draft_meta_json") or "{}")
        except (ValueError, TypeError):
            prev = {}
        if kept := plain_language_title(prev):
            # A title written for THIS change outlives a refresh. The title
            # card_meta_for supplies is a git fallback, and letting it win
            # here is how a card that once said what it changes reverted to a
            # raw commit subject on the next `--check`.
            meta = {**meta, "title": kept, "title_from": "request"}
        if _approval_is_stale(prev, meta.get("sha") or ""):
            prev = {k: v for k, v in prev.items() if k not in CARD_APPROVAL_KEYS}
        meta = {**prev, **meta}
        if ((prev.get("sha") or "") != (meta.get("sha") or "")
                and not (extra or {}).get("new_test_failures")):
            # The branch moved: last round's failing-test list describes a
            # head that no longer exists — a fixed branch must not keep
            # wearing its old red.
            meta.pop("new_test_failures", None)
        if extra:
            meta.update(extra)
        if (prev.get("sha") or "") != (meta.get("sha") or "") and prev.get("sha"):
            # The branch moved: that is a revision the approver should see at
            # the bottom of the thread, not find by scrolling up (the web app
            # shows only the newest row per draft_id, so this is a move).
            store.append_vulcan_message(
                task_number=int(task_number), author="echo", source="vulcan",
                kind="draft", draft_id=did, draft_meta_json=json.dumps(meta),
                now=int(time.time()))
        else:
            store.update_vulcan_draft(int(task_number), did, draft_meta_json=json.dumps(meta))
    else:
        if extra:
            meta.update(extra)
        store.append_vulcan_message(
            task_number=int(task_number), author="echo", source="vulcan",
            kind="draft", draft_id=did, draft_meta_json=json.dumps(meta),
            now=int(time.time()))
    remember_branch_task(branch, int(task_number))
    _audit("approval_card", branch=branch, task=int(task_number), sha=(meta["sha"] or "")[:12])
    return meta


STOP_DIR = Path(_env_get("NEO_PROMOTE_STOP_DIR", str(Path(_paths().web_data_dir()) / "promote-stop")))


def _stop_marker(branch: str) -> Path:
    return STOP_DIR / branch.replace("/", "__")


def _stop_requested(branch: str) -> dict | None:
    """The Stop button's marker for this branch (written by
    POST /api/selfmod/stop/<branch>), or None. Checked BETWEEN steps only:
    a step that has begun finishes — a half restart is worse than a whole
    one — and the marker is consumed so a later tap starts clean."""
    m = _stop_marker(branch)
    try:
        raw = m.read_text()
    except OSError:
        return None
    try:
        who = json.loads(raw or "{}")
    except Exception:  # noqa: BLE001 — a bare marker still means stop
        who = {}
    try:
        m.unlink()
    except OSError:
        pass
    return {"by": (who or {}).get("by") or "unknown", "at": (who or {}).get("at")}


def _honour_stop(branch: str, stage: str) -> None:
    """Raise an ENVIRONMENTAL refusal if a human asked this branch to stop.
    Environmental so the approval survives: the person stopped the run, not
    the change."""
    req = _stop_requested(branch)
    if req is None:
        return
    _audit("stopped", branch=branch, stage=stage, by=req["by"])
    raise PromotionRefused(
        f"stopped by {req['by']} before {stage}. Nothing was changed; the "
        "approval is still open — tap again to ship it.", environmental=True)


# A refusal ABOUT THE BRANCH (conflict, red tests, a file the merge added,
# a missing trailer) is final for this process: the combined front half,
# the sequential fallback and any in-process retry all re-run the same
# gate and would refuse the same way — four refusals of one branch in forty
# seconds. Environmental refusals are not recorded here.
_CONTENT_REFUSED: dict[str, str] = {}


# Refusals that are about the BOX or the approval, never the branch's
# content: recording one would hold a branch out of every batch for a reason
# the next tap (or a catch-up) removes on its own.
_NOT_CONTENT_MARKERS = ("not a fast-forward", "no super-admin approval on record",
                        "branch moved", "ROLLED BACK", "already shipped",
                        "stopped by")


def _origin_head(branch: str) -> str:
    return _git("rev-parse", "--verify", "--quiet", f"origin/{branch}",
                check=False) or ""


def record_content_refusal(branch: str, reason: str, sha: str | None = None) -> bool:
    """Put a content refusal on the persistent record, keyed to the branch's
    origin head. Never raises; True when written."""
    if any(m in (reason or "") for m in _NOT_CONTENT_MARKERS):
        return False
    try:
        sha = sha or _origin_head(branch)
        if not sha:
            return False
        conn = _conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO selfmod_content_refusals"
                " (branch, sha, reason, refused_at) VALUES (?, ?, ?, ?)",
                (branch, sha, (reason or "")[:2000], int(time.time())))
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as e:  # noqa: BLE001 — a refusal must never raise over the refusal
        print(f"[promote] could not record the content refusal of {branch}: {e}",
              file=sys.stderr)
        return False


def recorded_content_refusal(branch: str, sha: str) -> str | None:
    """The recorded content refusal of ``branch`` AT ``sha``, if any. An
    unreadable ledger answers None (judge the branch again): the gate itself
    still runs, so failing open here costs time, never a bad ship."""
    if not sha:
        return None
    try:
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT reason FROM selfmod_content_refusals WHERE branch = ?"
                " AND sha = ?", (branch, sha)).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return None
    return str(row[0]) if row else None


def _has_recorded_refusal(branch: str) -> bool:
    """Any recorded content refusal of ``branch`` at any sha (no network).
    Unreadable ledger answers False: the gate itself still runs."""
    try:
        conn = _conn()
        try:
            row = conn.execute(
                "SELECT 1 FROM selfmod_content_refusals WHERE branch = ? LIMIT 1",
                (branch,)).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return False
    return bool(row)


def _content_refused(branch: str, sha: str | None = None) -> str | None:
    """This process's memory first, then the persistent record at ``sha``."""
    if (why := _CONTENT_REFUSED.get(branch)):
        return why
    return recorded_content_refusal(branch, sha) if sha else None


def _remember_content_refusal(branch: str, reason: str) -> None:
    _CONTENT_REFUSED[branch] = reason
    record_content_refusal(branch, reason)


def _audit(event: str, **fields) -> None:
    """Append-only record. A promotion nobody can reconstruct afterwards is
    the state this whole layer exists to get out of."""
    if _LIFECYCLE["armed"]:
        # Every event doubles as the run's "stage", so a kill can say how far
        # the run got — and an event emitted deep in the gate (suite_running,
        # tests_queued) learns which branch it is about, which is the only
        # key the approval card can filter the trail by.
        if event != "killed":
            _LIFECYCLE["stage"] = event
        if "branch" not in fields and len(_LIFECYCLE["branches"]) == 1:
            fields["branch"] = _LIFECYCLE["branches"][0]
    rec = {"event": event, "ts": int(time.time()), **fields}
    line = json.dumps(rec) + "\n"
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_LOG.open("a") as fh:
            fh.write(line)
    except OSError as e:
        # LOUD, and land it somewhere: prod's web data dir was root-owned from a
        # run, so every promotion since — run as echo — lost its
        # audit trail without a word. The card's live status reads this trail.
        # Until root fixes the ownership, the fallback file keeps the record.
        print(f"[promote] AUDIT LOG NOT WRITABLE ({AUDIT_LOG}): {e} — writing "
              f"{AUDIT_FALLBACK}", file=sys.stderr)
        try:
            with AUDIT_FALLBACK.open("a") as fh:
                fh.write(line)
        except OSError as e2:
            print(f"[promote] AUDIT FALLBACK NOT WRITABLE: {e2}", file=sys.stderr)
    print(f"[promote] {event}: " + " ".join(f"{k}={v}" for k, v in fields.items()),
          flush=True)


# --- run lifecycle: launched → … → verdict, or KILLED --------------------------
#
# The case this prevents: the owner tapped Approve, the engine launched, froze the box
# with three concurrent suites, and was killed mid-gate. The ledger row stayed
# 'approved' and the audit trail went silent after "approved" — the card froze
# on its last state and there was NO WAY TO TELL THE RUN HAD EVER HAPPENED.
# From now on a gate run writes "launched" (pid) the moment it starts, and an
# externally killed run writes a terminal "killed" record — via SIGTERM/SIGINT
# handlers and an atexit hook — instead of leaving the approval open and the
# card frozen. (SIGKILL still cannot be caught; for that the card's existing
# liveness decay in neo/web/routes/selfmod.py remains the backstop.)

_LIFECYCLE: dict = {"branches": (), "promoting": False, "armed": False,
                    "done": False, "stage": "launched"}


def _arm_lifecycle(branches: list[str], *, promoting: bool) -> None:
    """Called once by main() for any run that will execute gates. Records the
    launch per branch and installs the kill-visibility hooks."""
    _LIFECYCLE.update(branches=tuple(branches), promoting=promoting,
                      armed=True, done=False, stage="launched")
    for b in branches:
        _audit("launched", branch=b, pid=os.getpid(), promoting=promoting)
    for sig in (signal.SIGTERM, signal.SIGINT):
        # ValueError: not the main thread (library import) — then the hooks
        # simply aren't installed, which is the pre-existing behaviour.
        with contextlib.suppress(ValueError, OSError):
            signal.signal(sig, _lifecycle_on_signal)
    atexit.register(_lifecycle_on_exit)


def _lifecycle_done() -> None:
    """The run reached a verdict that is already on the record — the kill
    hooks have nothing left to say."""
    _LIFECYCLE["done"] = True


# A run killed while it only WAITED for the deploy lock touched nothing: no
# merge, no checkout, no restart. Burning its approval for that made every
# queued waiter's kill cost a fresh tap. The row
# stays 'approved'; the card reads "approved, not running" and the auto-ship
# poll drains it into its next batch.
PRE_MERGE_KILL_STAGES = frozenset({"queued", "queue_advanced",
                                   "queue_patience_extended"})


def _record_killed(how: str) -> None:
    """Terminal 'killed' on both stores: the audit trail (what the card's
    live status reads) and the ledger row (what /pending, /history and the
    in-flight logic read). Idempotent; never raises — this runs inside a
    signal handler and at interpreter exit."""
    if _LIFECYCLE["done"] or not _LIFECYCLE["armed"]:
        return
    _LIFECYCLE["done"] = True
    stage = _LIFECYCLE.get("stage") or "launched"
    plan_note = ""
    if _FINISH_PLAN_ACTIVE:
        # Killed by its own restart, mid-promotion: expected, and recoverable
        # — postdeploy_smoke.sh runs --finish-pending on the way back up.
        plan_note = (" A finish plan is on disk; --finish-pending completes "
                     "this promotion on the next service start.")
    keep = stage in PRE_MERGE_KILL_STAGES
    for b in _LIFECYCLE["branches"]:
        with contextlib.suppress(Exception):
            _audit("killed", branch=b, by=how, stage=stage, pid=os.getpid(),
                   **({"approval_kept": True} if keep else {}))
        if _LIFECYCLE["promoting"] and not _FINISH_PLAN_ACTIVE and not keep:
            with contextlib.suppress(Exception):
                _settle_open_approval(
                    b, "killed",
                    f"the promotion engine (pid {os.getpid()}) was killed by "
                    f"{how} after '{stage}' — the run never reached a "
                    f"verdict. Re-approve to run it again.{plan_note}")


def _lifecycle_on_signal(signum, frame) -> None:  # noqa: ARG001
    try:
        name = signal.Signals(signum).name
    except ValueError:
        name = f"signal {signum}"
    _record_killed(name)
    # Die by the real signal so the parent (systemd-run, a shell) sees the
    # true wait status instead of a made-up exit code.
    with contextlib.suppress(OSError, ValueError):
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    os._exit(128 + int(signum))


def _lifecycle_on_exit() -> None:
    # Reached on any interpreter exit the signal path did not already cover —
    # most importantly an uncaught exception, which until now died with its
    # traceback in a log nobody was reading and NOTHING on the record.
    _record_killed("process exit without a verdict")


# --- approval -----------------------------------------------------------------

def _is_super_admin(email: str) -> bool:
    """Role check through the SAME helper the capability gate uses, so 'who
    may approve a ship' can never drift from 'who may edit Neo'.

    The class is ``storage.Store`` and it takes the db path — I wrote
    ``storage.Storage()`` here, which raised AttributeError, which meant the
    approval could never be recorded, which meant the promotion refused for
    "no approval on record". The gate behaved correctly;
    the door to it was broken. It survived because every test monkeypatched
    this exact function, so the real one was never once executed — see
    test_the_real_role_check_runs_against_a_real_store.
    """
    _repo_importable()
    from neo.core import storage  # noqa: WPS433
    from neo.core import workspace_guard  # noqa: WPS433
    store = storage.Store.system(_state_db(), reason="promotion engine")
    return bool(workspace_guard.requester_is_super_admin(email, store))


def record_approval(branch: str, sha: str, approver: str) -> int:
    """Register a super admin's approval of an EXACT commit.

    Called by the HTTP route (session-authed) — the approval is a human act
    with a name on it, not a flag the promoting process chooses for itself.
    """
    approver = (approver or "").strip().lower()
    if not _is_super_admin(approver):
        raise PromotionRefused(
            f"{approver or '(nobody)'} is not a super admin — promoting Neo's "
            "own code needs one. This is the same role that governs whether "
            "Neo may edit itself at all.")
    conn = _conn()
    try:
        cur = conn.execute(
            "INSERT INTO selfmod_promotions (branch, sha, approver, status,"
            " created_at) VALUES (?, ?, ?, 'approved', ?)",
            (branch, sha, approver, int(time.time())))
        conn.commit()
        rid = int(cur.lastrowid)
    finally:
        conn.close()
    _audit("approved", id=rid, branch=branch, sha=sha[:12], approver=approver)
    return rid


def _parse_env_file(path: Path) -> dict[str, str]:
    """KEY=value lines from a dotenv file. No dependency on python-dotenv —
    the promotion engine must not gain a third-party import for this."""
    out: dict[str, str] = {}
    try:
        text = path.read_text()
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        if k:
            out[k] = v
    return out


@contextlib.contextmanager
def _service_env():
    """Overlay the instance env file (paths.env_file()) onto os.environ for
    the duration, then restore.

    The gate runs from bare shells, crons and batch CLIs — none of which
    carry the live services' environment. Two things break without it:

      * env_guard.assert_can_send() raises unless VULCAN_ENV == "prod", and
        unset is its safe default, so EVERY channel was blocked at the send.
        The notifier swallows that per channel, so the run recorded
        notified=NOBODY with no notify_failed row to explain it.
      * slack_api needs SLACK_BOT_TOKEN to resolve a user, so Slack did not
        even appear as an available channel.

    Net effect: thirteen promotions shipped with zero notices
    and one approval request logged that it would have waited forever.

    Scoped and self-restoring ON PURPOSE: the env file also carries
    VULCAN_MULTI_USER and friends, and the test gate deliberately measures
    the CALLER's environment (_failures_at passes os.environ through) — a
    persistent load would silently change what the gate tests mid-run.
    Values already present in the environment always win (setdefault).
    """
    before = dict(os.environ)
    try:
        for k, v in _parse_env_file(Path(_paths().env_file())).items():
            # Never Claude credentials: the notifier needs Slack/Twilio, and
            # a key in os.environ is a second router.
            if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_")):
                continue
            os.environ.setdefault(k, v)
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


def _super_admins() -> list[str]:
    """Everyone who may approve, so the ask does not depend on one person."""
    _repo_importable()
    from neo.core import storage  # noqa: WPS433
    from neo.core import workspace_guard  # noqa: WPS433
    store = storage.Store.system(_state_db(), reason="promotion engine")
    out = []
    try:
        for u in (store.list_users() or []):
            e = (u.get("email") or "").strip().lower()
            if e and workspace_guard.requester_is_super_admin(e, store):
                out.append(e)
    except Exception:  # noqa: BLE001
        pass
    return out


def _subjects(commits: list[str], limit: int = 10) -> list[str]:
    """Commit subjects for the notices. A sha means nothing in a DM."""
    out = []
    for c in commits[:limit]:
        out.append(_git("log", "-1", "--format=%s", c, check=False) or c[:12])
    return out


def _broadcast_shipped(branch: str, sha: str, commits: list[str],
                       approver: str, *, rolled_back: bool = False,
                       detail: str = "") -> None:
    """Tell EVERY super admin that an approved change landed (or rolled back).

    The owner's rule: *"all super admins should be notified of all approved
    changes made"*. Before this the only person who knew Neo's code had
    changed was whoever happened to tap Approve; the audit log is the sole
    other record, and nobody reads a jsonl. With more than one approver that
    is a real gap — Jordan can approve a change the owner never hears about.

    BEST EFFORT, ALWAYS. A notification failure must never fail a healthy
    promotion, and must never swallow the rollback exception that follows it.
    """
    try:
        _repo_importable()
        from neo.core import storage  # noqa: WPS433
        from neo.core import notify_user  # noqa: WPS433
        store = storage.Store.system(_state_db(), reason="promotion engine")
        base_url = _public_base_url()
        subjects = _subjects(commits)
        reached = []
        with _service_env():
            for who in _super_admins():
                try:
                    if notify_user.notify_promotion_shipped(
                            store, to_email=who, branch=branch, sha=sha,
                            commits=subjects, approver=approver,
                            base_url=base_url, rolled_back=rolled_back,
                            detail=detail):
                        reached.append(who)
                except Exception as e:  # noqa: BLE001 — try the next admin
                    _audit("shipped_notify_failed", approver=who, error=str(e)[:120])
        _audit("shipped_notified", branch=branch, sha=sha[:12],
               rolled_back=rolled_back, notified=", ".join(reached) or "NOBODY")
    except Exception as e:  # noqa: BLE001 — never break a promotion over a DM
        _audit("shipped_notify_failed", branch=branch, error=str(e)[:200])


def _notify_approval_waiting(branch: str, sha: str, commits: list[str]) -> str | None:
    """Email/Slack every super admin that a selfmod card is waiting on their
    approval — ONCE per exact commit, regardless of which caller is asking.

    This is the actual alert half of the gate. ``post_approval_card`` only
    ever writes an in-app bell (``channels: []``), and only a real (non
    ``--check``) promote attempt refused for a missing approval used to reach
    this function. The documented self-mod flow in CLAUDE.md runs ``--check
    --task N`` and never gets further than that, so a card nobody is watching
    would wait unannounced. Splitting this out of ``_request_approval`` lets the ``--check``
    path call it too.

    Deduped through the same table the approval lands in: an 'asked' row means
    the request already went out, so a cron or a retrying caller — or a
    --check re-run seconds after the first one — cannot turn this into a
    notification storm.
    """
    if not sha:
        return None
    conn = _conn()
    try:
        seen = conn.execute(
            "SELECT 1 FROM selfmod_promotions WHERE branch = ? AND sha = ?"
            " AND status = 'asked' LIMIT 1", (branch, sha)).fetchone()
    finally:
        conn.close()
    if seen:
        return None

    subjects = _subjects(commits)

    _repo_importable()
    from neo.core import storage  # noqa: WPS433
    from neo.core import notify_user  # noqa: WPS433
    store = storage.Store.system(_state_db(), reason="promotion engine")
    base_url = _public_base_url()

    # EVERY super admin hears about it, not just the first one reachable.
    # The old loop broke on the first success, so a second
    # admin never learned a change was waiting — and with more than one
    # approver that silence is indistinguishable from nothing being queued.
    reached_all = []
    with _service_env():
        for who in _super_admins():
            try:
                if notify_user.notify_promotion_waiting(
                        store, to_email=who, branch=branch, sha=sha,
                        commits=subjects, base_url=base_url):
                    reached_all.append(who)
            except Exception as e:  # noqa: BLE001 — try the next admin
                _audit("notify_failed", approver=who, error=str(e)[:120])
    reached = ", ".join(reached_all) if reached_all else None
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO selfmod_promotions (branch, sha, approver, status,"
            " detail, created_at) VALUES (?, ?, ?, 'asked', ?, ?)",
            (branch, sha, reached or "(nobody reachable)",
             f"{len(commits)} commit(s) waiting", int(time.time())))
        conn.commit()
    finally:
        conn.close()
    _audit("approval_requested", branch=branch, sha=sha[:12],
           commits=len(commits), notified=reached or "NOBODY")
    return reached


def _request_approval(branch: str, sha: str, commits: list[str]) -> str | None:
    """Ask a super admin to approve: post the card, then hand the actual
    notify + dedupe off to ``_notify_approval_waiting`` (shared with the
    ``--check`` path, so a preview and a real refusal of the same sha never
    double-ask)."""
    tn = task_for_branch(branch)
    if tn is not None:
        try:
            post_approval_card(tn, branch, sha, commits)
        except Exception as e:  # noqa: BLE001 — the notify below still goes out
            _audit("approval_card_failed", branch=branch, task=tn, error=str(e)[:160])
    return _notify_approval_waiting(branch, sha, commits)


def _last_promotion(branch: str) -> dict | None:
    """The newest promotion of ``branch`` that actually landed, if any."""
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT sha, decided_at, created_at FROM selfmod_promotions"
            " WHERE branch = ? AND status = 'promoted'"
            " ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
    finally:
        conn.close()
    return {"sha": row[0], "at": row[1] or row[2]} if row else None


def _delete_remote_branch(branch: str) -> None:
    """The one place a ref is ever deleted: the CANDIDATE branch, on origin,
    after it was promoted or a super admin retired it. Never the deploy branch."""
    if not branch.startswith(BRANCH_PREFIX) or branch == DEPLOY_BRANCH:
        raise PromotionRefused(f"refusing to delete {branch!r}: only selfmod/* candidates are retired")
    # check=True: a delete that fails must be a refusal, not a shrug. The first
    # Retire tap ran this as root inside the web app, GitHub
    # answered "Repository not found", the row said retired and the branch
    # stayed — Settings kept listing it. Retire now runs as the owner.
    _git("push", "origin", "--delete", f"refs/heads/{branch}")


def _retire_shipped_branch(branch: str) -> bool:
    """After a promotion: delete the candidate on origin ONLY if everything
    on it shipped. True when it was deleted (or already gone).

    A commit pushed WHILE the branch was promoting (
    free-personal-account approved at one commit, a newer one pushed mid-batch) is
    not in what shipped. A blind `push --delete` threw it away, while the
    card promised it "ships in the next round". So: the remote head must
    already be in the local deploy branch (the one this run just
    fast-forwarded). The delete itself goes through _delete_remote_branch,
    the one place a ref is ever deleted (no new push site, no lease/force);
    a re-read of the remote head right before it narrows the window for a
    push racing the check to that one call. Anything unproven keeps the
    branch — a leftover ref is only untidy; a deleted commit is lost work."""
    if not branch.startswith(BRANCH_PREFIX) or branch == DEPLOY_BRANCH:
        raise PromotionRefused(f"refusing to delete {branch!r}: only selfmod/* candidates are retired")
    line = _git("ls-remote", "--heads", "origin", f"refs/heads/{branch}").strip()
    if not line:
        return True
    head = line.split()[0]
    _git("fetch", "--quiet", "origin",
         f"+refs/heads/{branch}:refs/remotes/origin/{branch}", check=False)
    if not _is_ancestor(head, DEPLOY_BRANCH):
        _audit("branch_kept_unshipped", branch=branch, sha=head[:12])
        return False
    again = _git("ls-remote", "--heads", "origin", f"refs/heads/{branch}").strip()
    if again and again.split()[0] != head:
        _audit("branch_kept_unshipped", branch=branch, sha=again.split()[0][:12])
        return False
    _delete_remote_branch(branch)
    return True


def retire_branch(branch: str, *, actor: str, reason: str = "") -> dict:
    """A super admin declares a waiting branch dead. Deletes it on origin,
    records a 'retired' row so the card and Settings agree, and never
    touches the deploy branch or anyone's worktree."""
    actor = (actor or "").strip().lower()
    if not _is_super_admin(actor):
        raise PromotionRefused(f"{actor or '(nobody)'} is not a super admin")
    _git("fetch", "--quiet", "origin", check=False)
    sha = _git("rev-parse", "--verify", "--quiet", f"origin/{branch}", check=False) or ""
    # ALREADY GONE is a retire, not a failure: a branch deleted
    # on origin (superseded by another branch, merged elsewhere) was refused
    # "couldn't find remote ref" and its card stayed red for days, because
    # the delete below fails on a ref that does not exist. ls-remote is the
    # proof — check=True, so an unreachable origin is still a refusal and
    # never mistaken for "gone".
    if branch.startswith(BRANCH_PREFIX) and branch != DEPLOY_BRANCH and not _git(
            "ls-remote", "--heads", "origin", f"refs/heads/{branch}").strip():
        # The stale tracking ref would keep listing it as pending.
        _git("update-ref", "-d", f"refs/remotes/origin/{branch}", check=False)
    else:
        _delete_remote_branch(branch)
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO selfmod_promotions (branch, sha, approver, status, detail,"
            " created_at, decided_at) VALUES (?, ?, ?, 'retired', ?, ?, ?)",
            (branch, sha, actor, (reason or "retired by a super admin")[:300],
             int(time.time()), int(time.time())))
        conn.commit()
    finally:
        conn.close()
    _audit("retired", branch=branch, sha=sha[:12], approver=actor, reason=(reason or "")[:120])
    return {"ok": True, "branch": branch, "sha": sha, "retired_by": actor}


def branch_signals(branch: str, sha: str, deploy: str) -> dict:
    """How dead is this branch?
      * last_commit_at — when anyone last touched it;
      * stale_files — files it changes that the deploy branch has ALSO
        changed since it was cut (a conflict on approval, guaranteed);
      * already_landed — every one of its patches is already on the deploy
        branch (git cherry): nothing left to ship."""
    base = _git("merge-base", deploy, sha, check=False) or deploy
    mine = set(_git("diff", "--name-only", base, sha, check=False).splitlines())
    theirs = set(_git("diff", "--name-only", base, deploy, check=False).splitlines())
    cherry = _git("cherry", deploy, sha, check=False).splitlines()
    plus = [l for l in cherry if l.startswith("+")]
    last = _git("log", "-1", "--format=%ct", sha, check=False)
    return {
        "last_commit_at": int(last) if last.isdigit() else None,
        "stale_files": sorted(mine & theirs),
        "already_landed": bool(cherry) and not plus,
        "new_modules": _new_modules(deploy, sha),
    }


def _pending_approval(branch: str, sha: str) -> dict | None:
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT id, branch, sha, approver, created_at FROM"
            " selfmod_promotions WHERE branch = ? AND sha = ? AND"
            " status = 'approved' ORDER BY id DESC LIMIT 1",
            (branch, sha)).fetchone()
    finally:
        conn.close()
    if not row:
        return None
    return {"id": row[0], "branch": row[1], "sha": row[2],
            "approver": row[3], "created_at": row[4]}


def _settle(rid: int, status: str, detail: str, prev: str | None = None) -> None:
    conn = _conn()
    try:
        conn.execute(
            "UPDATE selfmod_promotions SET status = ?, detail = ?,"
            " prev_deploy_sha = COALESCE(?, prev_deploy_sha), decided_at = ?"
            " WHERE id = ?",
            (status, detail[:2000], prev, int(time.time()), rid))
        conn.commit()
    finally:
        conn.close()


# --- gates --------------------------------------------------------------------

def _is_ancestor(maybe_ancestor: str, descendant: str) -> bool:
    """True when `descendant` already contains `maybe_ancestor`.

    Exit-code semantics: `git merge-base --is-ancestor` returns 0 for yes,
    1 for no. Wrapped and named so the fast-forward gate below reads as a
    question rather than an exit code to invert in your head.
    """
    return subprocess.run(
        ["git", "merge-base", "--is-ancestor", maybe_ancestor, descendant],
        cwd=str(_git_repo()), capture_output=True, timeout=60).returncode == 0


# branch -> {"from": sha, "to": sha} for the most recent catch-up merge this
# process made, so callers can report both to the approver.
_LAST_CATCH_UP: dict[str, dict] = {}



# A MERGE THAT FAILED IS NOT A MERGE THAT CONFLICTED. Both gate
# merges (the catch-up and the batch build) treated ANY non-zero `git merge`
# as a conflict, listed --diff-filter=U files (there were none), discarded
# git's stderr, and refused "CONFLICTS in: (unknown)". The real cause that day
# was "insufficient permission for adding an object to repository database":
# loose-object fan-out dirs under .git/objects owned by another user. A
# conflict is the branch's problem (someone merges by hand); a failed merge is
# the box's problem, and handing it to a resolve turn sends an agent to merge
# a branch that merges cleanly.
MERGE_FAILED_MARKER = "merge FAILED (not a conflict)"


def _merge_failure_detail(r: "subprocess.CompletedProcess", repo: str) -> str:
    """The tail of a failed `git merge`'s output plus the fix when git names
    one we know. Capped: this lands in a card and a notification."""
    raw = ((r.stderr or "") + "\n" + (r.stdout or "")).strip()
    lines = [ln for ln in raw.splitlines() if ln.strip()]
    tail = "\n".join(lines[-5:])[-600:] or f"(no output; exit {r.returncode})"
    out = f"git said:\n{tail}"
    if "insufficient permission" in raw.lower():
        out += (f"\nFix (operator, on this box): object dirs under {repo}/.git/objects "
                "are not writable by the user running the gate (usually root-owned "
                "fan-out dirs left by a promotion that ran as root). Run "
                f"`chown -R echo:echo {repo}/.git/objects`, then tap again.")
    return out


def _catch_up(branch: str, head: str, deploy: str, approver: str) -> str:
    """The deploy branch moved after ``branch`` was cut. Merge it INTO the
    candidate — never the other way, never a rebase — in a throwaway
    worktree, sign the merge ``Authorized-By: <approver>``, push the candidate,
    and return the new head.

    Why the engine does this: the gate is fast-forward-only, so every promotion moves the
    deploy branch and every OTHER waiting branch falls behind. With three
    fixes waiting, only the first tap could ever succeed; the rest needed a
    human to merge, push and re-approve — which is the chore this tool
    exists to remove.

    What keeps this honest: a conflict REFUSES (nothing is resolved by a
    machine on the approver's behalf); the candidate must touch exactly the
    same files before and after; the tests run at the merged result; and the
    approval is carried to the merged commit by the caller, on the record.
    """
    approver = (approver or "").strip().lower()
    if not approver:
        raise PromotionRefused("a catch-up merge needs an approver to sign it")
    wt = Path(_env_get("NEO_PROMOTE_TMP", "/tmp")) / f"echo-promote-catchup-{head[:8]}"
    if wt.exists():
        _git("worktree", "remove", "--force", str(wt), check=False)
    _git("worktree", "add", "--quiet", "--detach", str(wt), head)

    def run(*argv: str, check: bool = True) -> subprocess.CompletedProcess:
        r = subprocess.run(["git", *argv], cwd=str(wt), capture_output=True,
                           text=True, timeout=180)
        if check and r.returncode != 0:
            raise PromotionRefused(f"git {' '.join(argv[:2])} failed during "
                                   f"catch-up: {(r.stderr or r.stdout).strip()[:300]}")
        return r

    try:
        base = _git("merge-base", head, deploy)
        before = set(_git("diff", "--name-only", base, head).splitlines())
        msg = (f"Merge origin/{DEPLOY_BRANCH} ({deploy[:12]}) into {branch} so it "
               f"fast-forwards\n\nMechanical catch-up by the promotion engine: no "
               f"content change; the deploy branch moved after this branch was "
               f"cut. A conflict would have refused, not been resolved here.\n\n"
               f"Authorized-By: {approver}\n" + _agent_trailers(approver))
        who = _requester_identity(approver)
        r = run("-c", f"user.name={who[0]}", "-c", f"user.email={who[1]}",
                "merge", "--no-ff", "-m", msg, deploy, check=False)
        if r.returncode != 0:
            files = run("diff", "--name-only", "--diff-filter=U", check=False).stdout.split()
            run("merge", "--abort", check=False)
            if not files:
                # Nothing unmerged: git could not perform the merge at all.
                # Still a refusal, never improvised or forced; but it is the
                # ENVIRONMENT that refused, so the approval is not burned.
                _audit("catch_up_merge_failed", branch=branch,
                       stderr=(r.stderr or "")[-600:])
                raise PromotionRefused(
                    f"{branch} is behind origin/{DEPLOY_BRANCH} and the catch-up "
                    f"{MERGE_FAILED_MARKER}: git could not perform the merge, and "
                    "no file is unmerged.\n"
                    f"{_merge_failure_detail(r, str(_git_repo()))}\n"
                    "Nothing was changed. This is the box, not the branch: do not "
                    "merge it by hand.", environmental=True)
            raise PromotionRefused(
                f"{branch} is behind origin/{DEPLOY_BRANCH} and the catch-up merge "
                f"CONFLICTS in: {', '.join(files) or '(unknown)'}.\n"
                f"Someone has to resolve it in the selfmod worktree "
                f"(`git merge origin/{DEPLOY_BRANCH}`), push, and re-approve. "
                "Nothing was changed.")
        new = run("rev-parse", "HEAD").stdout.strip()
        after = set(_git("diff", "--name-only", deploy, new).splitlines())
        # APPROVE THE CHANGE, NOT THE HASH. A clean merge of
        # the deploy branch INTO this branch can only make the diff against
        # the new deploy head SMALLER: a file whose change already landed by
        # another lane drops out. Refusing on that burned five approvals of
        # one branch in a day (first-visible-latency) while the swarm shipped
        # around it. What is still refused is a file the branch never
        # touched turning up in the merged diff — that is a diff nobody
        # reviewed, and a clean merge cannot produce it, so it stays a hard
        # stop rather than a theory.
        added = after - before
        if added:
            raise PromotionRefused(
                f"the catch-up merge added files {branch} never touched "
                f"({sorted(added)}) — refusing rather than ship a diff nobody "
                "reviewed. Merge by hand.")
        absorbed = before - after
        if absorbed:
            _audit("catch_up_absorbed", branch=branch, files=sorted(absorbed)[:40],
                   note="already on the deploy branch; nothing left to ship for these")
        # Push the CANDIDATE (a fast-forward of it). The deploy branch is
        # untouched here; promote() still fast-forwards that separately.
        _git("push", "--quiet", "origin", f"{new}:refs/heads/{branch}")
        _git("fetch", "--quiet", "origin", branch)
        _LAST_CATCH_UP[branch] = {"from": head, "to": new}
        _audit("caught_up", branch=branch, **{"from": head[:12]}, to=new[:12],
               authorized_by=approver)
        return new
    finally:
        _git("worktree", "remove", "--force", str(wt), check=False)


def _check_provenance(branch: str, *, catch_up_as: str | None = None,
                      ) -> tuple[str, list[str]]:
    """Branch shape, remote existence, and 'who asked' on every commit.

    ``catch_up_as``: when the branch is behind the deploy branch, merge the
    deploy branch into it signed by this approver (see _catch_up) instead of
    refusing. Without it, behind = refusal with the fix in the message."""
    if not branch.startswith(BRANCH_PREFIX):
        raise PromotionRefused(
            f"{branch!r} is not a {BRANCH_PREFIX}* branch. This path promotes "
            "Neo's own self-modifications; anything else goes through review.")
    # BOTH refs, always. Fetching only the branch leaves origin/<deploy> at
    # whatever this clone last saw, so the fast-forward gate below would be
    # answering the question against a stale deploy branch and could call a
    # diverged promotion a fast-forward. Caught by
    # test_a_diverged_deploy_branch_is_refused_not_forced.
    _git("fetch", "--quiet", "origin", branch, DEPLOY_BRANCH)
    sha = _git("rev-parse", f"origin/{branch}")
    deploy = _git("rev-parse", f"origin/{DEPLOY_BRANCH}")

    if sha == deploy:
        raise PromotionRefused(f"{branch} has nothing the deploy branch lacks.")
    # FAST-FORWARD ONLY. If this fails the deploy branch moved underneath the
    # work: the fix is to merge deploy INTO the selfmod branch and re-approve,
    # never to force anything here.
    if not _is_ancestor(deploy, sha):
        if catch_up_as:
            sha = _catch_up(branch, sha, deploy, catch_up_as)
        else:
            raise PromotionRefused(
                f"not a fast-forward: origin/{DEPLOY_BRANCH} ({deploy[:12]}) is not "
                f"an ancestor of {branch} ({sha[:12]}).\n"
                f"Fix: in the selfmod worktree, `git merge origin/{DEPLOY_BRANCH}`, "
                "push, and re-approve — or approve it (the engine then merges the "
                "deploy branch into it, signed by the approver). Nothing is "
                "force-pushed by this tool.")

    # The LOCAL deploy branch too. Once, prod was carrying a commit
    # that had never been pushed, which is exactly the state where origin
    # looks fast-forwardable and the local merge then refuses — better to say
    # why now than to fail halfway through with git's own wording.
    local = _git("rev-parse", DEPLOY_BRANCH, check=False)
    if local and local != sha and not _is_ancestor(local, sha):
        raise PromotionRefused(
            f"this box's local {DEPLOY_BRANCH} ({local[:12]}) has commits that "
            f"{branch} does not, so the merge would not be a fast-forward.\n"
            "That usually means work was committed here and never pushed. "
            f"Push it (`git push origin {DEPLOY_BRANCH}`), merge it into the "
            "selfmod branch, and re-approve.")

    # On an installed Neo a branch may carry a newer release (a combined
    # version); the release's own commits were authorized by its signature.
    release = _pkg().combined_release(_git_repo(), deploy, sha) if _packaged() else None
    commits = [c for c in _git("rev-list", f"{deploy}..{sha}",
                               *([f"^refs/tags/vendor/{release}"] if release else [])).splitlines() if c]
    missing = []
    for c in commits:
        body = _git("log", "-1", "--format=%B", c)
        if "Authorized-By:" not in body:
            missing.append(f"{c[:12]} {_git('log', '-1', '--format=%s', c)[:60]}")
    if missing:
        raise PromotionRefused(
            "these commits don't say who asked for them (Authorized-By:):\n  "
            + "\n  ".join(missing))
    if _packaged():
        # The checks below keep Neo's own product repo publishable. On an
        # installed Neo the owner decides what their copy does; what matters
        # is that the change touches nothing the updater reserves.
        with _pkg_refusals():
            _pkg().check_paths(_git_repo(), deploy, sha)
        return sha, commits
    _check_not_an_app(deploy, sha, commits)
    _check_desktop_published(deploy, sha, commits)
    _check_no_new_registry_row(deploy, sha, commits)
    _check_one_transmit_path(deploy, sha)
    _check_no_new_leaks(deploy, sha)
    return sha, commits


LEAK_TRAILER = "Leak-Exception:"


def _leak_counts(lc, rel: str, text: str, roster, allow) -> dict:
    """{(pattern, match): count} of the BLOCKING hits in one file's text."""
    out: dict = {}
    for h in lc.scan_text(rel, text, roster):
        h.allowed_by = lc._allowed(h, allow)
        if h.severity == "block" and not h.allowed_by:
            out[(h.pattern, h.match)] = out.get((h.pattern, h.match), 0) + 1
    return out


def new_leak_hits(deploy: str, sha: str) -> list[str] | None:
    """Release-leak hits this branch ADDS to shipped files, as "file: pattern match".

    Returns None when the scanner or its name roster can't be loaded: the gate
    then declines to accuse (the release build still runs the full scan and
    refuses there). Measured against the deploy commit, file by file, so only
    what THIS branch introduced counts, never old debt."""
    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    try:
        import neo_leakcheck as lc  # noqa: WPS433
        import neo_release  # noqa: WPS433
        roster = lc.load_roster()
        if roster is None and (REPO / "neo/release/leak_roster.txt").is_file():
            # the roster is gitignored, so a worktree copy of this tool has none
            roster = lc.load_roster(REPO / "neo/release/leak_roster.txt")
    except Exception as e:  # noqa: BLE001 — a broken scanner must not brick promotion
        print(f"leak gate skipped: scanner unavailable ({type(e).__name__}: {e})", file=sys.stderr)
        return None
    if roster is None:
        print("leak gate skipped: no leak roster on this box", file=sys.stderr)
        return None
    allow_src = _git("show", f"{sha}:neo/release/leak_allowlist.json", check=False)
    try:
        allow = json.loads(allow_src) if allow_src.strip() else []
        allow = allow.get("entries", allow) if isinstance(allow, dict) else allow
        allow = [e for e in allow if isinstance(e, dict) and e.get("path")
                 and str(e.get("justification", "")).strip()]
    except ValueError:
        allow = []
    excl_src = _git("show", f"{sha}:neo/release/EXCLUDE", check=False)
    excludes = [ln.strip() for ln in excl_src.splitlines()
                if ln.strip() and not ln.strip().startswith("#")]
    out = []
    for rel in _git("diff", "--diff-filter=AMR", "--name-only", deploy, sha,
                    check=False).splitlines():
        rel = rel.strip()
        if not rel or neo_release.is_excluded(rel, excludes):
            continue
        if Path(rel).suffix.lower() in lc.TEXT_SUFFIX_SKIP:
            continue
        new = _leak_counts(lc, rel, _git("show", f"{sha}:{rel}", check=False), roster, allow)
        if not new:
            continue
        old = _leak_counts(lc, rel, _git("show", f"{deploy}:{rel}", check=False), roster, allow)
        for (pat, match), n in new.items():
            if n > old.get((pat, match), 0):
                out.append(f"{rel}: {pat} {match!r}")
    return out


def _check_no_new_leaks(deploy: str, sha: str) -> None:
    """Refuse a branch that adds one org's data (names, hosts, OU paths, emails)
    to code that SHIPS in a release.

    The 2026.11.20 beta build was refused by the release leak gate
    for 20 hits in 6 files, every one of them from branches this gate had
    already promoted, so nobody saw it until a release was cut for another
    org. Catch it at the approval card, where the author can still fix it.
    Org data belongs in runtime records (apps, skills, settings), never in
    shipped code."""
    hits = new_leak_hits(deploy, sha)
    if not hits:
        return
    commits = [c for c in _git("rev-list", f"{deploy}..{sha}").splitlines() if c]
    if any(LEAK_TRAILER in _git("log", "-1", "--format=%B", c, check=False) for c in commits):
        return
    raise PromotionRefused(
        f"this branch adds {len(hits)} piece(s) of one org's data to code that ships "
        "in every Neo release:\n  " + "\n  ".join(hits[:25])
        + ("\n  ..." if len(hits) > 25 else "")
        + "\nOrg-specific values belong in runtime data (an app record, a skill, a "
          "setting or a DB row), not in shipped code, or the next release build is "
          "refused for it. Move them out and push again. If a hit is a genuine "
          "constant, add an entry with a justification to neo/release/"
          f"leak_allowlist.json, or say why in a `{LEAK_TRAILER} <reason>` commit "
          "trailer (on the record).")


# A NEW module here is, nine times in ten, an app for one org's tool — the
# thing CLAUDE.md says to register at runtime (org_apps) and never commit.
# One integration's code does not belong in the platform, and prose alone did
# not hold that rule. Shared platform code is still welcome —
# it just has to SAY it is, in the commit, in one line.
# neo/domain/ is where an integration module lands (the old Slack channel dir's
# successor); tools/ is where a one-off script lands.
_MODULE_PATTERNS = (re.compile(r"^neo/domain/[^/]+\.py$"), re.compile(r"^tools/[^/]+\.py$"))
_MODULE_EXEMPT = ("__init__.py",)
PLATFORM_TRAILER = "Platform-Service:"


def _new_modules(deploy: str, sha: str) -> list[str]:
    out = []
    for f in _git("diff", "--diff-filter=A", "--name-only", deploy, sha, check=False).splitlines():
        f = f.strip()
        if not f or f.endswith(_MODULE_EXEMPT) or "/tests/" in f or f.startswith("tests/"):
            continue
        if any(pat.match(f) for pat in _MODULE_PATTERNS):
            out.append(f)
    return out


def _check_not_an_app(deploy: str, sha: str, commits: list[str]) -> None:
    mods = _new_modules(deploy, sha)
    if not mods:
        return
    stated = [c for c in commits if PLATFORM_TRAILER in _git("log", "-1", "--format=%B", c, check=False)]
    if stated:
        return
    raise PromotionRefused(
        "this branch adds new module(s) to Neo's shipped code:\n  "
        + "\n  ".join(mods)
        + "\nA tool for one org is an APP, not code: register it at runtime "
          "(org_apps.add_app / POST /api/org/apps) so it needs no commit, and "
          "let it use the shared services (devices/bridge, connections, cards). "
          f"If this really is platform code every deployment gets, say so in the "
          f"commit with a `{PLATFORM_TRAILER} <what it provides>` trailer and push "
          "again — the gate takes your word for it, on the record.")


DESKTOP_TRAILER = "Desktop-Publish:"
DESKTOP_PKG = "desktop/package.json"
# Under desktop/ but never installed on a device: changing these needs no
# release. Everything else under desktop/ (code, package.json, the lockfile,
# entitlements, the installer script) ships only inside a published build.
_DESKTOP_EXEMPT = re.compile(r"^desktop/(test/|.*\.md$|node_modules/|vendor-cache/)")


def _desktop_version(commit: str) -> tuple[int, ...] | None:
    """desktop/package.json's version at ``commit`` as a tuple, or None when
    absent/unparseable/a pre-release (none of which is a publishable bump)."""
    raw = _git("show", f"{commit}:{DESKTOP_PKG}", check=False)
    try:
        ver = str(json.loads(raw).get("version") or "")
    except (ValueError, AttributeError):
        return None
    if not re.fullmatch(r"\d+(\.\d+)*", ver):
        return None
    return tuple(int(x) for x in ver.split("."))


def _check_desktop_published(deploy: str, sha: str, commits: list[str]) -> None:
    """Refuse a desktop/** change that no installed app would ever receive.

    WHY (audit #8 / systemic #3). Installed desktop apps update
    only when a NEW version is published: tools/publish_desktop.sh stamps
    <NEO_DATA>/static/desktop/manifest.json from desktop/package.json, and apps
    swap themselves in only when that version is newer. A branch that changed
    desktop code without a bump promoted cleanly, restarted the server -- and
    reached no device. The published manifest sat at 0.9.4 (12-15) while 13
    desktop files, the updater among them, merged after it, and the fixes
    were reported shipped.

    So the candidate must raise the version over the deploy commit AND carry
    a ``Desktop-Publish: <plan>`` trailer naming how it reaches devices
    (publish_desktop.sh, then the remote device update). A change that truly
    ships nothing to a device says ``Desktop-Publish: none <why>`` and skips
    the bump -- the gate takes its word, on the record, like Platform-Service.
    """
    changed = [f.strip() for f in
               _git("diff", "--name-only", deploy, sha, check=False).splitlines()]
    shipped = [f for f in changed
               if f.startswith("desktop/") and not _DESKTOP_EXEMPT.match(f)]
    if not shipped:
        return
    plans = []
    for c in commits:
        for ln in _git("log", "-1", "--format=%B", c, check=False).splitlines():
            if ln.strip().startswith(DESKTOP_TRAILER):
                plans.append(ln.strip()[len(DESKTOP_TRAILER):].strip())
    listing = "\n  ".join(shipped[:20]) + (
        f"\n  ...and {len(shipped) - 20} more" if len(shipped) > 20 else "")
    if any(re.match(r"none\b", p, re.I) for p in plans):
        return
    old, new = _desktop_version(deploy), _desktop_version(sha)
    show = lambda v: ".".join(map(str, v)) if v else "unreadable"  # noqa: E731
    problems = []
    if old is None or new is None or new <= old:
        problems.append(
            f"{DESKTOP_PKG} version is {show(new)} (deploy has {show(old)}): "
            "installed apps only swap in a NEWER published version, so bump it")
    if not plans:
        problems.append(
            f"no commit carries a `{DESKTOP_TRAILER} <plan>` trailer saying how "
            "this reaches devices (e.g. `Desktop-Publish: publish_desktop.sh, "
            "then neo device update per device`)")
    if problems:
        raise PromotionRefused(
            "this branch changes desktop code that ships only inside a "
            "published desktop build:\n  " + listing + "\n"
            + "\n".join(f"- {p}" for p in problems)
            + f"\nA desktop fix that merges unpublished reaches no device. If "
              f"nothing installed changes, say `{DESKTOP_TRAILER} none <why>`.")


REGISTRY_FILE = "neo/core/integrations_registry.py"
REGISTRY_TRAILER = "Platform-Integration:"


def _registry_slugs(commit: str) -> set[str] | None:
    """Slugs of the ``Integration(...)`` rows in the registry at ``commit``.

    Parsed with ast, not grepped: a reformatted row, a row split differently,
    or a slug on the same line as the call must all read the same.

    Returns None — NOT the empty set — when the file is absent or unreadable.
    The difference is the whole safety of this gate: read as an empty set at
    the DEPLOY end, every one of the ~28 rows already shipped would look newly
    added and the gate would refuse every branch in the repo. None means "I
    could not read this", and the caller declines to accuse."""
    src = _git("show", f"{commit}:{REGISTRY_FILE}", check=False)
    if not src.strip():
        return None
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return None
    out = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = getattr(fn, "id", None) or getattr(fn, "attr", None)
        if name != "Integration":
            continue
        for kw in node.keywords:
            if kw.arg == "slug" and isinstance(kw.value, ast.Constant):
                if isinstance(kw.value.value, str):
                    out.add(kw.value.value)
    return out


def _check_no_new_registry_row(deploy: str, sha: str, commits: list[str]) -> None:
    """Refuse a branch that adds a row to the SHIPPED integrations registry.

    No app should be platform code. The gate already refuses a
    new module without a reason, because a tool for one org is an app. It did
    not refuse the smaller, commoner version of the same mistake: appending
    one more ``Integration(slug=...)`` to the committed registry. That is how
    integration rows only one person uses would ship to
    every deployment of this codebase.

    Which apps an org has is DATA (org_apps), and a record needs no commit, no
    restart and no deploy. A genuinely universal row is still possible, it
    just has to say so on the record."""
    before, after = _registry_slugs(deploy), _registry_slugs(sha)
    if before is None or after is None:
        # Unreadable at either end (a packaging change, a file that moved).
        # Fail OPEN, exactly like the branch guard: a gate that cannot read
        # must not brick promotion.
        where = "deploy" if before is None else "candidate"
        print(f"[promote] registry gate: skipped, {REGISTRY_FILE} unreadable "
              f"at {where}", file=sys.stderr, flush=True)
        return
    added = sorted(after - before)
    if not added:
        return
    stated = [c for c in commits
              if REGISTRY_TRAILER in _git("log", "-1", "--format=%B", c, check=False)]
    if stated:
        return
    raise PromotionRefused(
        "this branch adds integration row(s) to Neo's SHIPPED registry:\n  "
        + "\n  ".join(added)
        + f"\n({REGISTRY_FILE} is what EVERY deployment of this codebase gets.)"
          "\nWhich apps an org has is DATA, not product code: register it at "
          "runtime with org_apps.add_app(...) / POST /api/org/apps, passing the "
          "requester as created_by. It is live immediately — no commit, no "
          "restart, no promotion.\nIf this row really is one every deployment "
          f"should ship with, say why in the commit with a `{REGISTRY_TRAILER} "
          "<why every deployment gets it>` trailer and push again — the gate "
          "takes your word for it, on the record.")


# ---------------------------------------------------------------------------
# G4 — ONE TRANSMIT PATH. Every outbound transmit goes
# through neo/core/transmit.transmit(), which verifies a host-armed human
# identity and fails closed. The direct-transmit call sites that predate it
# are FROZEN in tools/transmit_allowlist.txt; this gate refuses (1) any new
# direct transmit outside the choke point and (2) any growth of the allowlist
# itself vs the deploy baseline — the list only shrinks as offenders migrate.

TRANSMIT_ALLOWLIST_FILE = "tools/transmit_allowlist.txt"
TRANSMIT_CHOKE_MODULE = "neo/core/transmit.py"

# Conservative, call-shaped patterns for code that puts bytes on an outbound
# wire a human reads: Graph sendMail / reply helpers, Slack chat.postMessage
# (SDK method or raw API URL), Gmail API send, Anthropic/Twilio
# .messages.create (fast_brain speaking, SMS), Twilio dial (Calls.json),
# the ElevenLabs outbound-call endpoint, and smtplib at all. Deliberately NOT
# matched: bare ``.send(`` (too many sockets/queues) and draft-CREATE calls
# (a draft transmits nothing until a card's Send).
_TRANSMIT_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("graph_sendmail", re.compile(r"send" r"Mail")),
    ("graph_reply", re.compile(r"\breply(?:_all)?_to_message\s*\(")),
    ("slack_post", re.compile(r"chat_" r"postMessage|chat\." r"postMessage")),
    ("gmail_send", re.compile(r"messages\(\)\s*\.send\s*\(|drafts\(\)\s*\.send\s*\(")),
    ("messages_create", re.compile(r"\.messages\.create\s*\(")),
    ("twilio_dial", re.compile(r"Calls\.json")),
    ("elevenlabs_dial", re.compile(r"convai/twilio/" r"outbound-call")),
    ("smtp", re.compile(r"\bsmtp" r"lib\b")),
)

# Fixed-substring superset of the regexes above, for a single `git grep -F`
# pre-filter over a commit (POSIX ERE can't carry the regexes; PCRE isn't a
# given). Every regex match contains at least one of these.
_TRANSMIT_GREP_NEEDLES = (
    "send" "Mail", "chat_" "postMessage", "chat." "postMessage", "_to_message",
    ".messages.create", "Calls" ".json", "convai/twilio/" "outbound-call",
    "smtp" "lib", ".send",
)


def _transmit_scan_exempt(path: str) -> bool:
    """Paths the transmit scan skips: non-Python, the choke point itself,
    and test/mock code (tests prove refusals by faking senders — a fake
    Slack post is the point, not an offender)."""
    p = path.replace(os.sep, "/")
    if not p.endswith(".py"):
        return True
    if p == TRANSMIT_CHOKE_MODULE:
        return True
    if p in ("tools/neo_promote.py", "tools/echo_promote.py"):
        return True  # this gate's own pattern literals, not transmits
    parts = p.split("/")
    if "tests" in parts or "journeys" in parts or "node_modules" in parts:
        return True
    base = parts[-1]
    return base.startswith("test_") or base == "conftest.py"


def _transmit_line_hits(line: str) -> list[str]:
    """Pattern names this source line trips (comment lines never trip)."""
    if line.lstrip().startswith("#"):
        return []
    return [name for name, pat in _TRANSMIT_PATTERNS if pat.search(line)]


def transmit_sites_in(files) -> dict[tuple[str, str], list[int]]:
    """Scan (path, text) pairs → {(path, pattern): [line numbers]}.

    The pure core of the gate, shared with its tests (which walk a real
    tree with os.walk instead of a git commit)."""
    out: dict[tuple[str, str], list[int]] = {}
    for path, text in files:
        p = path.replace(os.sep, "/")
        if _transmit_scan_exempt(p):
            continue
        for i, line in enumerate((text or "").splitlines(), 1):
            for name in _transmit_line_hits(line):
                out.setdefault((p, name), []).append(i)
    return out


def _transmit_sites_at(commit: str) -> dict[tuple[str, str], list[int]]:
    """Direct-transmit call sites in the tree at ``commit``."""
    args = ["grep", "-nIF"]
    for needle in _TRANSMIT_GREP_NEEDLES:
        args += ["-e", needle]
    args += [commit, "--", "*.py"]
    raw = _git(*args, check=False)  # exit 1 = no matches, not an error
    out: dict[tuple[str, str], list[int]] = {}
    for row in raw.splitlines():
        try:  # <commit>:<path>:<lineno>:<content>
            _, path, lineno, content = row.split(":", 3)
        except ValueError:
            continue
        if _transmit_scan_exempt(path):
            continue
        for name in _transmit_line_hits(content):
            out.setdefault((path, name), []).append(int(lineno))
    return out


def parse_transmit_allowlist(text: str) -> dict[tuple[str, str], int]:
    """``path :: pattern :: count`` lines → {(path, pattern): count}."""
    out: dict[tuple[str, str], int] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("::")]
        if len(parts) != 3:
            continue
        try:
            out[(parts[0], parts[1])] = int(parts[2])
        except ValueError:
            continue
    return out


def _moved_sources(deploy: str, sha: str) -> dict[str, set[str]]:
    """``{new path: {paths its content came from}}`` for every .py file git
    sees as RENAMED or COPIED between ``deploy`` and ``sha``.

    Copies, not just renames, because of the shape an E2 module move actually
    has: the file's body lands at ``neo/domain/x.py`` while the old path
    stays behind as an import stub for a while. Git scores that C099 (copy), not
    R100 — with only ``-M`` the new path reads as a brand-new file and the
    allowlist row it carries reads as growth. Hence ``-C``.

    ``deploy`` is the merge-base here: this runs after the fast-forward check,
    so the deploy commit is an ancestor of the candidate.

    Fails CLOSED by construction: ``check=False``, and git's own rename limit
    means a failure or a skipped detection yields NO pairs, which grants no
    credit, which refuses exactly as today.
    """
    raw = _git("diff", "-M", "-C", "--name-status", "--diff-filter=RC",
               deploy, sha, "--", "*.py", check=False)
    out: dict[str, set[str]] = {}
    for row in raw.splitlines():
        parts = row.split("\t")
        if len(parts) != 3 or parts[0][:1] not in ("R", "C"):
            continue
        _, old, new = parts
        out.setdefault(new.replace(os.sep, "/"), set()).add(
            old.replace(os.sep, "/"))
    return out


def _check_one_transmit_path(deploy: str, sha: str) -> None:
    """Refuse a branch that adds a direct outbound transmit, or grows the
    frozen allowlist. Measured against the candidate's OWN allowlist for new
    call sites, and against the DEPLOY commit's allowlist for growth."""
    cand_txt = _git("show", f"{sha}:{TRANSMIT_ALLOWLIST_FILE}", check=False)
    dep_txt = _git("show", f"{deploy}:{TRANSMIT_ALLOWLIST_FILE}", check=False)
    if not cand_txt.strip():
        if dep_txt.strip():
            raise PromotionRefused(
                f"this branch deletes {TRANSMIT_ALLOWLIST_FILE} — the frozen "
                "baseline of the one-transmit-path gate. The allowlist may "
                "only SHRINK (one row per migrated call site), never vanish.")
        return  # pre-G4 branch on a pre-G4 deploy: nothing to measure
    allow = parse_transmit_allowlist(cand_txt)
    if dep_txt.strip():
        baseline = parse_transmit_allowlist(dep_txt)
        # A row FOLLOWS ITS FILE through a move. Keying the allowlist on
        # path made a frozen call site unmovable: keep the row at the old
        # path and the scan reports unlisted transmits at the new one; repath
        # the row and it reads as growth (a new key, baseline 0). Both
        # refuse, so no batch could relocate slack_api.py (B7) or the eight
        # channel/voice modules queued behind it. The row moves WITH the file
        # instead — but on a budget, never as a fresh grant:
        #
        #   credit(src, pattern) = baseline count at the move's SOURCE
        #                          minus what the candidate still allows there
        #
        # i.e. a repathed row is funded only by the row it vacated. The pool
        # is spent at most ONCE per (source, pattern), so a file COPIED to two
        # paths cannot claim the same budget twice and double its allowance.
        # Everything else refuses exactly as before: a brand-new transmit
        # site, a count that went up, a row repathed with no move under it.
        # The vacated path is kept honest by the site scan below — drop the
        # row while the old file still transmits and it refuses there.
        moved = _moved_sources(deploy, sha)
        pool: dict[tuple[str, str], int] = {}
        for (src_path, pat), base_count in baseline.items():
            freed = base_count - allow.get((src_path, pat), 0)
            if freed > 0:
                pool[(src_path, pat)] = freed
        grown = []
        for (p, n), c in sorted(allow.items()):
            need = c - baseline.get((p, n), 0)
            if need <= 0:
                continue
            for src_path in sorted(moved.get(p, ())):  # sorted = deterministic
                take = min(pool.get((src_path, n), 0), need)
                if take <= 0:
                    continue
                pool[(src_path, n)] -= take
                need -= take
                if need == 0:
                    break
            if need > 0:
                why = ""
                if moved.get(p):
                    why = (", moved from " + ", ".join(sorted(moved[p]))
                           + f" but those rows freed {need} too few")
                grown.append(
                    f"{p} :: {n} :: {c} "
                    f"(baseline {baseline.get((p, n), 0)}{why})")
        if grown:
            raise PromotionRefused(
                f"{TRANSMIT_ALLOWLIST_FILE} GREW vs the deploy baseline:\n  "
                + "\n  ".join(grown)
                + "\nThe allowlist freezes the direct-transmit call sites that "
                  "predate neo/core/transmit and may only shrink. A NEW "
                  "outbound send routes through neo.core.transmit.transmit() "
                  "— host-armed, fail-closed — it does not join this list.\n"
                  "Moving a file is the one exception: when git sees the "
                  "content move (rename or copy), delete the row at the old "
                  "path and add it at the new one with the SAME count, in the "
                  "same commit — the row follows its file, it does not "
                  "multiply.")
    sites = _transmit_sites_at(sha)
    violations = []
    for (path, name), lines in sorted(sites.items()):
        allowed = allow.get((path, name), 0)
        if len(lines) > allowed:
            shown = ",".join(str(x) for x in lines[:8])
            violations.append(
                f"{path} :: {name} :: {len(lines)} site(s) at line(s) {shown} "
                f"(allowlist permits {allowed})")
    if violations:
        raise PromotionRefused(
            "this branch transmits OUTBOUND directly, outside the one "
            "transmit path:\n  " + "\n  ".join(violations)
            + "\nEvery outbound send crosses neo/core/transmit.transmit() — "
              "it verifies a host-armed human identity and fails closed. "
              "Route the send through it (channel, armed_by, payload_ref, "
              "send=lambda: <the wire call>). Test/mock senders belong under "
              "a tests/ directory or a test_*.py file, which this scan "
              "skips. The frozen legacy sites live in "
              f"{TRANSMIT_ALLOWLIST_FILE}; that list only shrinks.")


_SUMMARY_LINE = re.compile(r"^(?:FAILED|ERROR) (\S+\.py(?:::\S+)?)(?:\s|$)")

# EVERY suite this repo ships, not just the web app's (G2.1).
# Until then the gate ran only the web suite, so a branch that broke the core
# or voice suite promoted anyway — their coverage was whatever the author
# happened to run by hand before committing. Each row is
# (leg name, pytest target, cwd within the worktree): worktrees carry no
# .venv, so the suite runs the INSTALLED interpreter (_suite_python) against
# the worktree's code. The voice suite runs from its own directory because
# its conftest.py sits at neo/channels/voice/conftest.py, above tests/
# (`cd neo/channels/voice && pytest tests/`). Failure ids stay suite-distinct
# by path ("neo/web/tests/…", "neo/tests/…", bare "tests/…" is the voice
# suite's), so one set holds all three without colliding.
SUITES = (
    ("web", "neo/web/tests/", "."),
    ("core", "neo/tests/", "."),
    ("voice", "tests/", "neo/channels/voice"),
)


def _suite_python(suite: str) -> Path:
    """The interpreter a leg runs under. The web and core legs share the one
    app venv (NEO_PYTHON, else <NEO_HOME>/.venv/bin/python); the voice leg has
    its own (NEO_VOICE_PYTHON, else <NEO_HOME>/neo/channels/voice/.venv).
    Strict on purpose: a missing venv is a refusal (_leg_verdict), never a
    silent fall back to whatever python launched the engine."""
    if suite == "voice":
        v = (_env_get("NEO_VOICE_PYTHON") or "").strip()
        return Path(v) if v else REPO / "neo" / "channels" / "voice" / ".venv" / "bin" / "python"
    v = (os.environ.get("NEO_PYTHON") or "").strip()
    return Path(v) if v else REPO / ".venv" / "bin" / "python"


def _canon_id(test_id: str) -> str:
    """One spelling per test id (the hook every comparison goes through)."""
    return test_id

# THE THREE LEGS RUN ONE AT A TIME, and the whole gate yields the box.
# The legs used to run at once ("the cores are idle"), with xdist on top —
# which put three full-priority pytest suites (each -n
# auto = one worker per core) on the box THAT WAS SERVING THE APP: the app froze,
# the engine was killed mid-gate, and the approval card never changed state.
# The cores are NOT idle — they belong to the serving app. Serial legs cost
# minutes of wall clock; a frozen prod costs the whole box AND the gate.
# ECHO_PROMOTE_PARALLEL_SUITES=1 re-enables parallel legs, which is only
# sane on a box that does not also serve traffic (staging, a CI runner).
PARALLEL_SUITES = (_env_get("NEO_PROMOTE_PARALLEL_SUITES", "0").strip()
                   in ("1", "yes", "true", "on"))

# WHERE the suites run. "local" runs them on this box, serialized and
# resource-capped; "github" waits on the neo-gate/* commit statuses.
# "staging" is RESERVED: tools/stage_deploy.py can deploy a branch to the
# connected staging server, but no run-suites-over-ssh path exists yet, so
# asking for it degrades to local with a loud note rather than inventing an
# ssh mechanism here.
#
# Resolution order (Lane 13): the ORG SETTING (Settings →
# Self-mod, org_settings.selfmod_suites_on) wins, then the env variable,
# then "local". The setting lives in the DB so flipping it needs no unit
# edit and no restart; the env stays as the operator override for a box
# with no DB and as the floor the tests pin.
def _suites_on_resolved(env: dict | None = None, get_settings=None) -> str:
    try:
        if get_settings is None:
            db = _state_db()
            if not db.exists():
                # The gate's detached worktree (and anything that merely
                # imports this module) must not mint a state.db as an
                # import side effect.
                get_settings = lambda: {}  # noqa: E731
            else:
                _repo_importable()
                from neo.core import storage  # noqa: WPS433
                get_settings = storage.Store.system(
                    db, reason="promotion engine: suites_on setting"
                ).get_org_settings
        setting = ((get_settings() or {}).get("selfmod_suites_on") or "").strip().lower()
        if setting in ("github", "local"):
            return setting
    except Exception:  # noqa: BLE001 — an unreadable DB must not change how the gate measures
        pass
    return (_env_get("NEO_PROMOTE_SUITES_ON", "local",
                     env if env is not None else os.environ)
            or "local").strip().lower()


SUITES_ON = _suites_on_resolved()
_SUITES_ON_NOTED = False

# THE GATE IS A GUEST ON THE SERVING BOX. Every pytest leg runs under
# `nice -n 19 ionice -c3` so the scheduler hands it only the cycles the app
# is not using, and — when the engine is root with systemd-run available — in
# a transient scope with a hard CPUQuota as well. Default quota: half the
# cores, so even a runaway leg cannot starve the app. Niceness alone already
# prevents the freeze; the quota is the backstop for IO-wait and
# memory-bandwidth contention that niceness does not govern.
# ECHO_PROMOTE_CPUQUOTA overrides ("400%"); ECHO_PROMOTE_SUITE_CAP=0 turns
# the whole prefix off (tests, or a dedicated gate box).
SUITE_CAP = (_env_get("NEO_PROMOTE_SUITE_CAP", "1").strip()
             not in ("0", "no", "false", "off"))
CPUQUOTA = (_env_get("NEO_PROMOTE_CPUQUOTA", "").strip()
            or f"{max(1, (os.cpu_count() or 2) // 2) * 100}%")


def _suite_cap_prefix(*, euid: int | None = None,
                      which=shutil.which) -> list[str]:
    """argv prefix that makes one pytest leg yield the box to the serving
    app. Degrades gracefully, never refuses: no systemd-run (or not root —
    `systemd-run --user` needs a user bus the service user does not
    have) drops the quota and keeps nice+ionice; a box without ionice keeps
    nice alone. An empty list only when capping is explicitly off."""
    if not SUITE_CAP:
        return []
    prefix: list[str] = []
    euid = os.geteuid() if euid is None else euid
    if euid == 0 and which("systemd-run"):
        prefix += ["systemd-run", "--scope", "--quiet",
                   "-p", f"CPUQuota={CPUQUOTA}"]
    if which("nice"):
        prefix += ["nice", "-n", "19"]
    if which("ionice"):
        prefix += ["ionice", "-c3"]
    return prefix

# pytest-xdist, ADOPTED PER SUITE ON EVIDENCE — never "wherever it imports".
# Measured on this box (8 cores), same tree, same env:
#
#   web            669s -> 153s, 2337 passed / 0 failed BOTH ways. Adopted.
#   core           267s ->  56s, the SAME nine failing ids both ways.
#                  Adopted. (A first pass appeared to show xdist inventing
#                  three failures here; it was the env pin in that trial
#                  script, not xdist — see VULCAN_MULTI_USER in
#                  GATE_DROPPED_ENV. Held constant, the answer is identical.
#                  Which is the argument for diffing the failing IDS rather
#                  than reading the count and believing the first story.)
#   voice          70s, and never the long pole once the other two are
#                  parallel. Nothing to win, so nothing to risk. Not adopted.
#
# Re-measure before adding a suite here: an entry means "this suite has been
# shown to give the SAME ANSWER in parallel", not "this suite is probably ok".
# ECHO_PROMOTE_XDIST=0 turns it off everywhere.
XDIST_SUITES = ({} if _env_get("NEO_PROMOTE_XDIST", "").strip()
                in ("0", "off", "no", "false")
                else {"web": "auto", "core": "auto"})

# PER-LEG LOGS OUTLIVE THE WORKTREE. The measurement runs in a throwaway
# worktree that the `finally` deletes, so until now the only trace of a leg
# was whatever fragment made it into a refusal message — and with the legs
# interleaved, a single merged stream would be unreadable anyway. One file
# per leg, swept on write like the baseline cache (this box has had root
# filled twice in October by exactly this shape).
def _promote_dir() -> Path:
    """The engine's own scratch dir (locks, leg logs, baseline cache, finish
    plan): <NEO_DATA>/promote. It survives a reboot and a service restart,
    which /tmp under PrivateTmp would not."""
    return Path(_paths().data()) / "promote"


LEG_LOG_DIR = Path(_env_get("NEO_PROMOTE_LEG_LOGS", str(_promote_dir() / "legs")))
LEG_LOG_TTL_SECS = int(_env_get("NEO_PROMOTE_LEG_LOG_TTL", "172800"))

# PIN THE TEST-RELEVANT ENVIRONMENT INSTEAD OF INHERITING IT.
#
# The suite env was dict(os.environ) of whatever launched the engine, so the
# same commit measured differently depending on the launcher: a card tap goes
# through the web app's unit, a terminal run through the owner's shell, the FIFO
# through a timer. Once, the card-tap path did not export
# VULCAN_MULTI_USER and a dozen web tests that read it ambiently failed
# inside the gate and nowhere else — a refusal the branch could not reproduce.
# Anything the gate's answer depends on is pinned HERE, where it is one
# greppable list, rather than left to the ambient environment. Tests that want
# the other value still monkeypatch it; this only sets the floor.
# (VULCAN_ENV is pinned in _failures_at itself, not here: it is the line that
# disarms outbound sends and a test asserts on its exact source text.)
# On the list only if this repo can show the gate's ANSWER moving with it —
# a pin nobody can justify is just one more way the gate differs from how
# everyone else runs the suites.
GATE_PINNED_ENV = {
    # The box runs UTC and the suites were written against it. A launcher
    # with a TZ exported would move every date boundary inside the gate.
    "TZ": "UTC",
}

# And the mirror image: variables whose mere PRESENCE changes the answer, so
# inheriting one makes a gate run unreproducible (or unsafe).
GATE_DROPPED_ENV = (
    # The boot guard is a thing the suites test; a gate that exported the
    # override would measure a suite that cannot see it. Both spellings: the
    # guard reads NEO_ first (lane neoenv).
    "NEO_ALLOW_ANY_BRANCH", "ECHO_ALLOW_ANY_BRANCH",
    # DROPPED, NOT PINNED ON — measured, because the obvious call was wrong.
    # The incident this list exists for was the card-tap gate NOT exporting
    # VULCAN_MULTI_USER, so the obvious fix was to pin it to "1". Measured on,
    # that pin turns three passing core tests red
    # (the integrations-route tests: 10 passed with it absent, 3 failed
    # with it set) while changing nothing in the web suite — whose tests were since
    # fixed to monkeypatch it themselves, which is why they no longer care.
    # Absent is therefore the value that is both reproducible AND green, and
    # a test that needs multi-user sets it itself.
    "VULCAN_MULTI_USER",
    # The same reasoning as VULCAN_ENV above, one layer in: this is the
    # switch the core suite's own fixture flips per-test to allow a real send.
    # Inherited from the launcher it would be on for the WHOLE suite: a test
    # run that can mail real people, with the one guard that stops it
    # turned off by accident.
    "ECHO_ALLOW_TEST_SEND",
    # neo/tests/conftest.py makes a fresh per-process SQLite file unless
    # this names one. Inherited, every gate run on the box would share one
    # database, so a commit would measure differently depending on what ran
    # before it — the exact thing this list exists to stop.
    "NEO_TEST_STATE_DB",
)

# ONE SUITE RUN AT A TIME, ACROSS EVERY GATE ON THE BOX. The deploy lock below
# serialises PROMOTIONS and deliberately lets previews through — but the
# expensive half is the preview. Every `--check` runs _failures_at TWICE
# (baseline + candidate) x three suites, so N concurrent card checks put 6N
# pytest processes on a 2-core box: a suite that takes 7 min alone was at 3%
# after 90s with four lanes running, and the gate reads as hung. The suites
# are CPU-bound, so running them concurrently finishes none of them sooner;
# it only makes every one of them look stuck. This lock is an EFFICIENCY
# device, not a correctness gate, which is why waiting it out degrades to
# running anyway (below) instead of refusing somebody's good branch.
TEST_LOCK_PATH = Path(_env_get("NEO_PROMOTE_TEST_LOCK", str(_promote_dir() / "tests.lock")))
TEST_QUEUE_MAX_SECS = int(_env_get("NEO_PROMOTE_TEST_QUEUE_MAX", "3600"))
TEST_SLOT_POLL_SECS = float(_env_get("NEO_PROMOTE_TEST_POLL", "5"))
# FIFO. The lock alone is a SCRAMBLE: every waiter polls flock on its own
# timer, so whoever's sleep happens to expire first after a release wins and
# a lane that arrived a second ago can jump one that has waited twenty
# minutes. Ordering is not a correctness property of the gate (a preview is
# read-only; see _auto_catch_up_signer for the thing that genuinely IS
# order-sensitive) but an unordered queue has no worst case you can quote to
# the person watching the card, which is its own kind of broken. So each
# waiter drops a ticket here and only the lowest LIVE ticket may try the
# lock. Ticket = time.time_ns() at arrival, which is the arrival order by
# construction and needs no shared counter to contend over.
TEST_QUEUE_DIR = Path(_env_get("NEO_PROMOTE_TEST_QUEUE", str(TEST_LOCK_PATH) + ".queue"))
# A ticket whose pid is gone is swept immediately; this is the backstop for
# PID REUSE, where a dead waiter's number gets handed to some unrelated
# process and its ticket would otherwise block the queue forever. Nothing may
# legitimately sit in the queue longer than the wait that makes it give up.
TICKET_STALE_SECS = TEST_QUEUE_MAX_SECS + 600


# A TURN'S OWN ENVIRONMENT IS NOT THE GATE'S (audit systemic #6). A gate
# launched from inside a Neo turn (selfmod_ship.py's --check, a card tap run
# by a turn) inherited the turn token -- every Store() in the suite then
# refuses as "inside a turn" -- the autorecord dirs, and PYTHONPATH pointing
# at the DEPLOYED tree, so the worktree's tests imported the old code. Any
# *AUTORECORD* name, not a fixed list: new spellings keep appearing.
GATE_TURN_ENV = ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN", "PYTHONPATH")


def _gate_suite_env(base) -> dict:
    """The environment every suite leg runs with: ``base`` minus the turn's
    variables, GATE_DROPPED_ENV and the Claude credentials, plus VULCAN_ENV=test
    and GATE_PINNED_ENV. The suites run a proposed change's own code, and every
    test gets a made-up key from its conftest, so the real one stays out."""
    env = {k: v for k, v in dict(base).items()
           if k not in GATE_TURN_ENV and k not in GATE_DROPPED_ENV
           and "AUTORECORD" not in k.upper()
           and not k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))}
    # SENDS DISARMED: env_guard allows outbound only when VULCAN_ENV == prod.
    env["VULCAN_ENV"] = "test"
    env.update(GATE_PINNED_ENV)
    return env


def _ticket_live(path: Path, now: float, stale_secs: float | None = None) -> bool:
    """Is this ticket still held by a running waiter?"""
    if stale_secs is None:
        stale_secs = TICKET_STALE_SECS
    try:
        pid = int(path.name.split("-")[-1])
    except (ValueError, IndexError):
        return False
    try:
        if now - path.stat().st_mtime > stale_secs:
            return False
    except OSError:
        return False
    return Path(f"/proc/{pid}").exists()


def _queue_head(mine: Path | None, queue_dir: Path | None = None,
                stale_secs: float | None = None) -> tuple[bool, int]:
    """(is `mine` the lowest live ticket, how many live tickets are ahead).

    Sweeps dead tickets as it goes. A queue it cannot read answers 'yes, go'
    — the FIFO is an ordering nicety and must never become a new way to
    block, which is the same reason the slot itself degrades rather than
    refuses."""
    if mine is None:
        # NO TICKET MEANS SCRAMBLE, NOT WAIT. _take_ticket() already told the
        # operator the queue is unavailable; if we counted other people's
        # live tickets as 'ahead' here, a gate that merely failed to write
        # its own ticket would sit out the whole queue and then degrade an
        # hour later -- strictly worse than the unordered wait it is supposed
        # to fall back to.
        return True, 0
    try:
        tickets = sorted((queue_dir or TEST_QUEUE_DIR).iterdir())
    except OSError:
        return True, 0
    now = time.time()
    ahead = 0
    for t in tickets:
        if t.name == mine.name:
            break
        if not _ticket_live(t, now, stale_secs):
            with contextlib.suppress(OSError):
                t.unlink()
            continue
        ahead += 1
    return ahead == 0, ahead


def _take_ticket(label: str, commit: str,
                 queue_dir: Path | None = None) -> Path | None:
    """Join the queue. None = queueing is unavailable, caller scrambles."""
    queue_dir = queue_dir or TEST_QUEUE_DIR
    try:
        queue_dir.mkdir(parents=True, exist_ok=True)
        t = queue_dir / f"{time.time_ns():020d}-{os.getpid()}"
        t.write_text(f"{label} {commit[:12]}")
        return t
    except OSError as e:  # noqa: BLE001 — never let the queue itself block a gate
        print(f"[promote] queue {queue_dir} unavailable ({e}) — unordered wait",
              file=sys.stderr)
        return None


@contextlib.contextmanager
def _test_slot(label: str, commit: str, queue_max: float | None = None):
    """Hold the box-wide suite slot for one measurement, or give up waiting
    and measure anyway. Never raises on contention.

    ``queue_max`` is the CADENCE of the "still waiting" status updates, not
    a license to run anyway. Waiting out the queue used to DEGRADE into an
    unserialised full-priority run — and that degrade is exactly how
    an outage happened: enough gates piled up that suites ran
    concurrently on the serving box, froze the app, and got the engine
    killed mid-gate. A busy slot now keeps waiting, visibly: a
    ``tests_still_queued`` audit event (which the approval card renders)
    every ``queue_max`` seconds. The wait cannot wedge forever: flock
    releases the moment its holder exits for ANY reason, every leg inside
    the slot has its own 1800s timeout, and dead waiters' tickets are swept.
    """
    if queue_max is None:
        queue_max = TEST_QUEUE_MAX_SECS
    try:
        TEST_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        lock = open(TEST_LOCK_PATH, "a+")
    except OSError as e:  # noqa: BLE001 — an unwritable lock must not block a gate
        print(f"[promote] test slot unavailable ({e}) — measuring unserialised",
              file=sys.stderr)
        yield False
        return
    waited = 0.0
    held = False
    ticket = _take_ticket(label, commit)
    announced = False
    next_update = max(queue_max, TEST_SLOT_POLL_SECS)
    try:
        while True:
            # ONLY THE HEAD OF THE QUEUE COMPETES. Everyone else sleeps
            # without touching flock, so the winner is the earliest arrival
            # rather than whoever's timer happened to fire. A missing or
            # unreadable queue answers "go" and we are back to the scramble,
            # which is merely the old behaviour.
            at_head, ahead = _queue_head(ticket)
            if at_head:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = True
                    break
                except OSError:
                    pass
            if not announced:
                announced = True
                try:
                    lock.seek(0)
                    holder = lock.read().strip()[:120]
                except OSError:
                    holder = ""
                _audit("tests_queued", commit=commit[:12], label=label,
                       behind=holder or "another suite run", ahead=ahead)
                place = f", {ahead} ahead" if ahead else " (next up)"
                print(f"[promote] waiting for the suite slot "
                      f"({holder or 'another run'}{place})", file=sys.stderr)
            if waited >= next_update:
                # KEEP WAITING, SAY SO. Running anyway (the old degrade) is
                # how concurrent full-priority suites reached the serving
                # box; a long queue is a fact to report, not a budget that
                # expires into the failure mode this slot exists to prevent.
                _audit("tests_still_queued", commit=commit[:12], label=label,
                       waited=int(waited), ahead=ahead)
                print(f"[promote] suite slot still busy after {waited:.0f}s "
                      f"({ahead} ahead) — still waiting", file=sys.stderr)
                next_update += max(queue_max, TEST_SLOT_POLL_SECS)
            # A LIVE WAITER NEVER GOES STALE: refresh the ticket's mtime so
            # the PID-reuse sweep in _ticket_live (mtime older than
            # TICKET_STALE_SECS) cannot evict a waiter that is merely
            # patient — which it now can be, indefinitely.
            if ticket is not None:
                with contextlib.suppress(OSError):
                    ticket.touch()
            # The head polls hard because it is the only one who can win and
            # the slot may free at any moment; the rest back off.
            nap = min(1.0, TEST_SLOT_POLL_SECS) if at_head else TEST_SLOT_POLL_SECS
            time.sleep(nap)
            waited += nap
        if held:
            with contextlib.suppress(OSError):
                lock.seek(0)
                lock.truncate()
                lock.write(f"{label} {commit[:12]} pid={os.getpid()} "
                           f"since={int(time.time())}")
                lock.flush()
        yield held
    finally:
        # Leave the queue FIRST, so the next waiter is promoted to head the
        # moment the lock is free rather than one poll later.
        if ticket is not None:
            with contextlib.suppress(OSError):
                ticket.unlink()
        if held:
            with contextlib.suppress(OSError):
                lock.seek(0)
                lock.truncate()
            with contextlib.suppress(OSError):
                fcntl.flock(lock, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            lock.close()


# THE BASELINE IS THE SAME MEASUREMENT FOR EVERY BRANCH CHECKED AGAINST IT.
# Half of all suite time on this box was re-measuring one identical commit:
# four lanes checking four branches ran the deploy sha's three suites four
# times over, for an answer that cannot differ. Cached BY SHA, so the cache
# invalidates itself the moment a promotion moves the deploy branch. The TTL
# bounds the two things the sha does NOT cover: a flaky baseline, and the
# fact that the suites run against the DEPLOYED venvs, so a dependency
# upgrade can move the baseline under a commit that never changed. Set
# ECHO_PROMOTE_BASELINE_TTL=0 to switch the cache off entirely.
BASELINE_CACHE_DIR = Path(_env_get("NEO_PROMOTE_BASELINE_CACHE", str(_promote_dir() / "baseline-cache")))
BASELINE_TTL_SECS = int(_env_get("NEO_PROMOTE_BASELINE_TTL", "21600"))


def _baseline_cache_read(commit: str) -> set[str] | None:
    if BASELINE_TTL_SECS <= 0:
        return None
    path = BASELINE_CACHE_DIR / f"{commit}.json"
    try:
        rec = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict) or rec.get("commit") != commit:
        return None
    # The cache is keyed by the tree, but the SUITE LIST is part of the
    # question. Adding a suite must not be answered out of a cache that
    # never ran it.
    if rec.get("suites") != [s[0] for s in SUITES]:
        return None
    if time.time() - float(rec.get("ts") or 0) > BASELINE_TTL_SECS:
        return None
    ids = rec.get("failures")
    return set(ids) if isinstance(ids, list) else None


def _tree_of(commit: str) -> str | None:
    """The git TREE hash of ``commit`` — what the suites actually measure.
    Two commits with the same tree hold byte-identical code; only their
    metadata (message, parents, timestamps) differs, and no suite reads
    that. Deliberately NOT via ``_git``: a sha that does not resolve to a
    real tree in the repo (including every fixture sha in the tests) is a
    cache MISS, never a match."""
    try:
        r = subprocess.run(
            ["git", "rev-parse", f"{commit}^{{tree}}"], cwd=str(_git_repo()),
            capture_output=True, text=True, timeout=30)
    except Exception:  # noqa: BLE001 — an unresolvable sha is a miss, not a crash
        return None
    out = (r.stdout or "").strip()
    return out if r.returncode == 0 and out else None


def _cache_read_by_tree(commit: str) -> tuple[set[str], str] | None:
    """A valid measurement for any OTHER commit whose git tree is identical
    to ``commit``'s, as ``(failures, donor_sha)``. Quiet: callers audit.

    Why: the batch tap merges the approved head(s) with ``--no-ff``, which
    mints a NEW sha even when the merge is trivial — a single-branch tap
    produces a candidate whose tree is byte-identical to the branch head the
    --check run gated minutes (or hours) earlier, and the sha-keyed cache
    misses, so the gate sat through a full GitHub CI re-run of code it had
    already proven. The tree is
    the honest cache key; the sha files are kept and this scan is the
    indirection over them."""
    if BASELINE_TTL_SECS <= 0:
        return None
    tree = _tree_of(commit)
    if not tree:
        return None
    wanted_suites = [s[0] for s in SUITES]
    now = time.time()
    try:
        entries = sorted(BASELINE_CACHE_DIR.glob("*.json"))
    except OSError:
        return None
    for path in entries:
        try:
            rec = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("tree") != tree:
            continue
        donor = rec.get("commit")
        if not isinstance(donor, str) or donor == commit:
            continue
        if rec.get("suites") != wanted_suites:
            continue
        if now - float(rec.get("ts") or 0) > BASELINE_TTL_SECS:
            continue
        ids = rec.get("failures")
        if isinstance(ids, list):
            return set(ids), donor
    return None


def _baseline_cache_write(commit: str, failures: set[str]) -> None:
    rec = {"commit": commit, "ts": int(time.time()),
           "tree": _tree_of(commit),
           "suites": [s[0] for s in SUITES], "failures": sorted(failures)}
    try:
        BASELINE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = BASELINE_CACHE_DIR / f".{commit}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(rec))
        tmp.replace(BASELINE_CACHE_DIR / f"{commit}.json")
    except OSError as e:  # noqa: BLE001 — a cache miss is not a failure
        print(f"[promote] baseline cache not writable: {e}", file=sys.stderr)
        return
    # SWEEP ON WRITE. One entry per deploy sha is a few hundred bytes, but
    # nothing else would ever delete them and this box has had root filled by
    # exactly this shape twice in October (5.2 GB of retained pytest tmpdirs
    # on the 22nd, 11k leaked sqlite files on the 26th). A file that can
    # never be a cache hit again is deleted by the next writer.
    cutoff = time.time() - max(BASELINE_TTL_SECS, 3600) * 2
    try:
        for stale in BASELINE_CACHE_DIR.iterdir():
            with contextlib.suppress(OSError):
                if stale.stat().st_mtime < cutoff:
                    stale.unlink()
    except OSError:
        pass


# An auth outage in the suites is an ENVIRONMENT failure, not a branch
# defect: the live-SDK tests resolve the same org key production runs on
# (neo/tests/integration/_util.ensure_sdk_auth_env), so this firing
# means the box's Claude credentials are genuinely dead and only a human
# re-auth clears it. The tests emit AUTH_OUTAGE_MARKER in their failure
# message; the engine recognises it here and tells the super admins instead
# of refusing branch after branch with no explanation (rows 474-479).
_AUTH_OUTAGE_RE = re.compile(
    r"ECHO-GATE-AUTH-OUTAGE|OAuth session expired|Failed to authenticate",
    re.IGNORECASE)
_auth_outage_seen: set[str] = set()
_AUTH_OUTAGE_STAMP = Path(_env_get("NEO_PROMOTE_AUTH_OUTAGE_STAMP",
    str(_promote_dir() / "gate-auth-outage-notified")))
_AUTH_OUTAGE_RENOTIFY_SECS = 6 * 3600


def _notify_auth_outage_once() -> None:
    """Super admins hear ONCE per outage window that the box needs a Claude
    re-auth — not once per refused promotion (the approval FIFO retries
    refusals, which would turn one outage into a notification storm)."""
    try:
        if (_AUTH_OUTAGE_STAMP.exists()
                and time.time() - _AUTH_OUTAGE_STAMP.stat().st_mtime
                < _AUTH_OUTAGE_RENOTIFY_SECS):
            return
        _AUTH_OUTAGE_STAMP.parent.mkdir(parents=True, exist_ok=True)
        _AUTH_OUTAGE_STAMP.touch()
    except OSError:
        pass  # an unwritable stamp must not silence the alarm
    detail = ("The promotion gate's live-SDK tests could not authenticate, "
              "so every promotion refuses until the box is re-authed.")
    try:
        _repo_importable()
        from neo.core import storage  # noqa: WPS433
        from neo.core import notify_user  # noqa: WPS433
        store = storage.Store.system(_state_db(), reason="promotion engine")
        reached = []
        with _service_env():
            for who in _super_admins():
                try:
                    if notify_user.notify_auth_outage(
                            store, to_email=who, detail=detail):
                        reached.append(who)
                except Exception as e:  # noqa: BLE001 — try the next admin
                    _audit("auth_outage_notify_failed", approver=who,
                           error=str(e)[:120])
        _audit("auth_outage_notified",
               notified=", ".join(reached) or "NOBODY")
    except Exception as e:  # noqa: BLE001 — the alarm must not kill the gate
        _audit("auth_outage_notify_failed", error=str(e)[:160])


def _baseline_cache_forget(commit: str) -> None:
    """Drop a cached baseline that a confirmation pass has just disproved.

    The cache freezes ONE measurement of the deploy tree and reuses it for
    up to BASELINE_TTL_SECS. That is right for a deterministic suite and
    wrong the moment a test is not: a lucky run gets frozen as "this passes
    on the deploy branch", and from then on every branch whose run is
    unlucky is refused for a test nobody touched. Four different branches
    were refused that way by the same two live-SDK tests. So
    when the confirmation pass catches the cache in a lie, the lie is
    deleted rather than left to refuse the next branch too."""
    path = BASELINE_CACHE_DIR / f"{commit}.json"
    try:
        path.unlink()
    except OSError:
        return
    _audit("baseline_cache_invalidated", commit=commit[:12])


# THE PROMOTION THAT IS SHIPPING ALREADY MEASURED THE NEXT BASELINE.
#
# The baseline is the deploy head, and the cache is keyed by sha — so every
# promotion, by moving the head, threw the cache away and made the NEXT gate
# re-measure three suites from cold. But the tree it would measure is the
# tree this promotion just proved: a fast-forward merge makes the deploy head
# exactly the candidate sha, and the candidate's failures were measured
# minutes ago. So at ship time — after /healthz confirms the box is serving
# it — the candidate measurement is written back as the baseline of the head
# it just became, with a FRESH timestamp so the TTL window starts when the
# head starts rather than whenever the check happened to run.
#
# Held in memory as well as in the cache because the cache entry can be gone
# by then: the check may have been hours earlier (a card waiting for a tap),
# and the sweep-on-write in _baseline_cache_write deletes entries that old.
_LAST_CANDIDATE_MEASUREMENT: tuple[str, set[str]] | None = None


def _seed_baseline_from_shipped(landed: str) -> bool:
    """Make this promotion's candidate run the next gate's baseline."""
    failures: set[str] | None = None
    if (_LAST_CANDIDATE_MEASUREMENT
            and _LAST_CANDIDATE_MEASUREMENT[0] == landed):
        failures = _LAST_CANDIDATE_MEASUREMENT[1]
    else:
        # A different process shipped it (--finish-pending after the engine
        # died mid-restart), so the only copy is the one on disk. Re-writing
        # it is still worth doing: it restarts the TTL at the moment the head
        # became the head.
        failures = _baseline_cache_read(landed)
    if failures is None:
        return False
    _baseline_cache_write(landed, failures)
    _audit("baseline_seeded_from_ship", commit=landed[:12],
           failures=len(failures))
    print(f"[promote] baseline for the new deploy head {landed[:12]} seeded "
          f"from this promotion's own candidate run ({len(failures)} known "
          "failures) — the next gate skips a cold baseline suite",
          file=sys.stderr)
    return True


@functools.lru_cache(maxsize=8)
def _venv_has_xdist(py: Path) -> bool:
    """Is pytest-xdist importable in this suite's venv? Answered by looking,
    not by running `python -c import xdist` — a probe per leg per gate, for a
    fact that cannot change mid-run."""
    try:
        return any((py.parent.parent / "lib").glob("python*/site-packages/xdist"))
    except OSError:
        return False


def _leg_log_write(label: str, commit: str, suite: str, out: str) -> None:
    """Keep each leg's pytest output where a human can read it after the
    throwaway worktree is gone. Best-effort: a gate must never refuse, or
    crash, because a log directory was not writable."""
    try:
        LEG_LOG_DIR.mkdir(parents=True, exist_ok=True)
        path = LEG_LOG_DIR / f"{commit[:12]}-{label}-{suite}.log"
        path.write_text(out)
    except OSError as e:  # noqa: BLE001 — logging is not the measurement
        print(f"[promote] leg log not writable: {e}", file=sys.stderr)
        return
    cutoff = time.time() - max(LEG_LOG_TTL_SECS, 3600)
    with contextlib.suppress(OSError):
        for stale in LEG_LOG_DIR.iterdir():
            with contextlib.suppress(OSError):
                if stale.stat().st_mtime < cutoff:
                    stale.unlink()


# --- the gate measured OFF the box -------------------------------------------
# ECHO_PROMOTE_SUITES_ON=github: the suites run in GitHub Actions
# (.github/workflows/test.yml) on every push to selfmod/* and the deploy
# branch, and each leg publishes a COMMIT STATUS `neo-gate/<leg>`. The engine
# then measures a commit by reading those statuses with the GitHub App's
# existing `statuses: read` scope — nothing runs on the serving box,
# where running the suites locally used to freeze the app.
#
# A leg that failed is its per-test failure ids when CI published its list
# (see _github_leg_detail), else the suite-level id
# `github:<context>` (so the baseline/candidate comparison and the audit
# trail keep working unchanged); statuses
# still pending after the wait are an ENVIRONMENTAL refusal, which the engine
# retries on its own (see _maybe_arm_env_retry).
GITHUB_CONTEXTS = tuple(c.strip() for c in _env_get("NEO_PROMOTE_GITHUB_CONTEXTS",
    "neo-gate/web,neo-gate/core,neo-gate/voice").split(",") if c.strip())
# The wait must outlast the SLOWEST leg, not the typical one. Since the gate
# waits for every leg, that is neo-gate/web at ~37 min on
# GitHub (20:03:30 -> 20:40:38Z). At the old 1800s a --check run
# right after a push always refused "still pending after 1800s:
# neo-gate/web" (selfmod/card-approval-sha-pin).
# One hour leaves headroom for a queued runner.
GITHUB_WAIT_SECS = float(_env_get("NEO_PROMOTE_GITHUB_WAIT", "7200"))
GITHUB_POLL_SECS = float(_env_get("NEO_PROMOTE_GITHUB_POLL", "30"))


# --- risk-tiered gates (3051 idea #3) ----------------------------
#
# A one-line docs change, a test-only change, a SPA-only change and a
# refactor used to pay the same gate: every leg, every time. The
# candidate's diff against the deploy head is classified, and the gate waits
# only for the legs that class needs. Hard rules: a MIXED diff is `code`;
# anything unclassifiable is `code`; `code` is the full gate it always was.
# The class and the legs it waited on go on the audit record and the card.
#
#   docs    only *.md / *.rst / *.txt-prose            -> no suites
#   tests   only files under a */tests/ directory      -> the suites whose
#                                                         test dirs changed
#   spa     only web/**                         -> neo-gate/spa
#   config  only workflows / yaml / tools/*.sh / *.txt -> every leg
#   code    anything else, or a mix                    -> every python leg,
#                                                         + spa if web
#                                                         is in the diff

CHANGE_CLASSES = ("docs", "tests", "spa", "config", "code")
PY_LEGS = tuple(s for s, _t, _c in SUITES)          # web, core, voice
ALL_LEGS = PY_LEGS + ("spa",)


def _class_of_file(path: str) -> str:
    p = path.strip().lstrip("./")
    low = p.lower()
    parts = low.split("/")
    if low.endswith((".md", ".rst")) or parts[0] in ("docs",):
        return "docs"
    if "tests" in parts[:-1]:
        return "tests"
    if parts[0] == "web":
        return "spa"
    if (low.startswith(".github/") or low.endswith((".yml", ".yaml", ".toml", ".ini", ".cfg", ".txt"))
            or (parts[0] == "tools" and low.endswith(".sh"))):
        return "config"
    return "code"


def classify_change(files: list[str]) -> str:
    """One class for a diff. Mixed is `code`; empty is `code` (nothing to
    learn from an empty diff — pay the full gate)."""
    kinds = {_class_of_file(f) for f in files if f.strip()}
    if not kinds:
        return "code"
    if len(kinds) == 1:
        return next(iter(kinds))
    return "code"


def legs_for(cls: str, files: list[str]) -> tuple[str, ...]:
    """Which legs a class gates. The order is SUITES order, spa last."""
    touched_spa = any(f.lstrip("./").startswith(("web/", "mocks-echo/")) for f in files)
    if cls == "docs":
        return ()
    if cls == "spa":
        return ("spa",)
    if cls == "tests":
        legs = []
        for suite, target, rel_cwd in SUITES:
            prefix = target if rel_cwd == "." else f"{rel_cwd}/{target}"
            if any(f.lstrip("./").startswith(prefix) for f in files):
                legs.append(suite)
        if touched_spa:
            legs.append("spa")
        # test files that belong to no known suite: full gate
        return tuple(legs) if legs else ALL_LEGS
    if cls == "config":
        return ALL_LEGS
    return PY_LEGS + (("spa",) if touched_spa else ())


def change_class_of(candidate: str, baseline: str) -> tuple[str, tuple[str, ...], list[str]]:
    """(class, legs, files) for ``candidate`` against ``baseline``. Fails
    CLOSED: an unreadable diff is `code` with every leg."""
    try:
        files = [f for f in _git("diff", "--name-only", f"{baseline}...{candidate}").split("\n") if f.strip()]
    except Exception:  # noqa: BLE001
        return "code", ALL_LEGS, []
    cls = classify_change(files)
    return cls, legs_for(cls, files), files


def _github_contexts_for(legs: tuple[str, ...]) -> tuple[str, ...]:
    """The commit-status contexts for ``legs``, kept to the ones the engine
    is configured to trust (ECHO_PROMOTE_GITHUB_CONTEXTS) — a leg nobody
    publishes a status for (spa before its workflow leg existed) cannot be
    waited on, so it is skipped rather than timing the gate out."""
    want = {f"neo-gate/{leg}" for leg in legs}
    return tuple(c for c in GITHUB_CONTEXTS if c in want)


# What the running gate decided, for the ledger hooks below. Set by
# _check_tests; read when the promotion settles.
_LAST_GATE_CLASS: str | None = None

# --- earned-autonomy ledger (3051 idea #5) ----------------------
#
# Per change class: the streak of CLEAN promotions (promoted + healthy) and
# the resets (a rollback, or a refusal for new test failures). This is a
# MEASUREMENT. It does not lighten any gate: "classes that have shipped
# cleanly N times get the lighter gate" is the owner's decision to make with the
# numbers in front of him, not the engine's to make for him. Lives next to
# the promotions ledger (same path rule, same fallback).

AUTONOMY_LOG = AUDIT_LOG.with_name("autonomy.json")
AUTONOMY_FALLBACK = AUDIT_FALLBACK.with_name("neo-autonomy.json")


def _autonomy_path() -> Path:
    return AUTONOMY_LOG if (AUTONOMY_LOG.exists() or not AUTONOMY_FALLBACK.exists()) else AUTONOMY_FALLBACK


def autonomy_table() -> dict:
    """{class: {streak, clean, resets, last_clean, last_reset, last_reset_why}}
    for every class, zeros for the ones never seen."""
    data: dict = {}
    for p in (AUTONOMY_LOG, AUTONOMY_FALLBACK):
        try:
            data = json.loads(p.read_text())
            break
        except (OSError, ValueError):
            continue
    out = {}
    for cls in CHANGE_CLASSES:
        row = data.get(cls) if isinstance(data, dict) else None
        out[cls] = {"streak": 0, "clean": 0, "resets": 0, "last_clean": None,
                    "last_reset": None, "last_reset_why": None}
        if isinstance(row, dict):
            out[cls].update({k: row.get(k, out[cls][k]) for k in out[cls]})
    return out


def _autonomy_record(cls: str | None, outcome: str, why: str = "") -> None:
    """outcome: 'clean' (promoted + healthy) extends the streak; 'rollback'
    or 'test_refusal' resets it. Best effort, never raises."""
    if not cls or cls not in CHANGE_CLASSES:
        return
    try:
        table = autonomy_table()
        row = table[cls]
        now = int(time.time())
        if outcome == "clean":
            row["streak"] = int(row["streak"]) + 1
            row["clean"] = int(row["clean"]) + 1
            row["last_clean"] = now
        else:
            row["streak"] = 0
            row["resets"] = int(row["resets"]) + 1
            row["last_reset"] = now
            row["last_reset_why"] = f"{outcome}: {why}"[:200]
        body = json.dumps(table, indent=1)
        for p in (AUTONOMY_LOG, AUTONOMY_FALLBACK):
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body)
                break
            except OSError:
                continue
        _audit("autonomy_recorded", change_class=cls, outcome=outcome,
               streak=row["streak"])
    except Exception as e:  # noqa: BLE001
        print(f"[promote] autonomy ledger not updated: {e}", file=sys.stderr)


def _github_repo() -> str:
    """owner/repo for the statuses API: ECHO_GITHUB_REPO, else origin's URL."""
    forced = _env_get("NEO_GITHUB_REPO", "").strip()
    if forced:
        return forced
    url = _git("remote", "get-url", "origin")
    m = re.search(r"github\.com[:/]([^/]+/[^/\s]+?)(?:\.git)?$", url)
    if not m:
        raise PromotionRefused(f"cannot derive owner/repo from origin {url!r}; "
                               "set NEO_GITHUB_REPO", environmental=True)
    return m.group(1)


def _github_token_hint(e: BaseException) -> str | None:
    """The fix, when GitHub is unreadable because the App installation token
    expired and this user cannot read the pem to mint a new one (the refresh
    timer stopped firing: neo-github-token.timer after the reboot).
    None for any other failure. Only reached once get_token() fell through the
    cache, so the cache is stale by construction; checked anyway."""
    denied = isinstance(e, PermissionError) or "Permission denied" in str(e)
    if not denied or ".pem" not in f"{getattr(e, 'filename', '') or ''} {e}":
        return None
    try:
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from neo.domain import github_app  # noqa: WPS433
        if github_app._read_cached_token():
            return None
    except Exception:  # noqa: BLE001 — the hint must never mask the refusal
        pass
    try:
        from neo.core.units import unit  # noqa: WPS433
        svc = unit("github-token")
    except Exception:  # noqa: BLE001
        svc = "neo-github-token"
    return f"GitHub token expired; run: sudo systemctl start {svc}.service"


def _github_commit_status(sha: str) -> dict:
    """GET /repos/{owner}/{repo}/commits/{sha}/status via the GitHub App.
    Separate so tests can replace it."""
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from neo.domain import github_app  # noqa: WPS433 — lazy; needs the app's files
    return github_app.read(f"/repos/{_github_repo()}/commits/{sha}/status")


# PER-TEST IDS FROM CI, NOT JUST A RED LEG.
#
# A red leg used to be ONE id, `github:neo-gate/<leg>`. When that leg was
# already red on the deploy commit, the candidate's id was identical to the
# baseline's and the diff saw nothing — once, a branch that broke 23
# web tests passed the gate because the web leg was already red at the deploy
# head. The local path never had this hole: it diffs test ids.
#
# So each CI leg now uploads an artifact `neo-gate-failures-<leg>` holding
# its pytest summary lines ("FAILED <id>" / "ERROR <id>") under a header
# naming the leg, the sha and pytest's exit code (.github/workflows/test.yml).
# For a red leg the engine reads it and returns the SAME ids the local path
# would have produced (parsed with the same _SUMMARY_LINE, prefixed so they
# are suite-distinct exactly like SUITES), so the baseline/candidate id diff
# in _check_tests works unchanged.
#
# FAIL CLOSED: if the list is missing, unreadable, for another sha, from a
# pytest run that did not finish normally (exit != 1), empty, or names a test
# outside its own leg, the leg falls back to the suite-level id it always had.
# What happens when only ONE side has per-test detail is decided in
# _reconcile_github_granularity — never silently.
GITHUB_FAILURES_ARTIFACT = "neo-gate-failures-{leg}"
GITHUB_FAILURES_FILE = "failures-{leg}.txt"
GITHUB_FAILURES_HEADER = re.compile(
    r"^# neo-gate-failures v1 leg=(\S+) sha=([0-9a-f]{7,40}) exit=(-?\d+)\s*$")
# How a leg's ids are written so they match the local path's: every leg runs
# in CI from the directory the local leg runs from. The core leg's prefix is
# applied only when an id lacks it, so a list written from the repo root
# ("neo/tests/…") and one written from neo/ ("tests/…") canonicalise alike.
GITHUB_LEG_ID_PREFIX = {"web": "", "core": "neo/", "voice": ""}
# A sanity cap on the artifact; a list bigger than this is not trusted.
GITHUB_FAILURES_MAX_BYTES = 4 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def _github_leg_failures_text(run_id: str, leg: str) -> str | None:
    """The text of ``failures-<leg>.txt`` from run ``run_id``'s artifact, or
    None when the run has no such (unexpired) artifact. Raises on API errors
    (the caller turns that into the suite-level fallback). Separate so tests
    can replace it.

    The download is a 302 to a signed blob URL; it must be followed WITHOUT
    the Authorization header (re-sending it is a 401)."""
    import io
    import zipfile
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from neo.domain import github_app  # noqa: WPS433 — lazy; needs the app's files
    token = github_app.get_token()
    repo = _github_repo()
    name = GITHUB_FAILURES_ARTIFACT.format(leg=leg)
    listing = github_app._api(
        f"/repos/{repo}/actions/runs/{run_id}/artifacts?name={name}&per_page=10",
        auth=token)
    arts = [a for a in (listing.get("artifacts") or [])
            if a.get("name") == name and not a.get("expired")]
    if not arts:
        return None
    art = max(arts, key=lambda a: a.get("id") or 0)
    req = urllib.request.Request(
        f"{github_app.API_BASE}/repos/{repo}/actions/artifacts/{art['id']}/zip",
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=30) as resp:
            blob = resp.read(GITHUB_FAILURES_MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308) or not e.headers.get("Location"):
            raise
        with urllib.request.urlopen(e.headers["Location"], timeout=60) as resp:
            blob = resp.read(GITHUB_FAILURES_MAX_BYTES + 1)
    if len(blob) > GITHUB_FAILURES_MAX_BYTES:
        raise ValueError(f"artifact {name} is larger than "
                         f"{GITHUB_FAILURES_MAX_BYTES} bytes")
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        member = GITHUB_FAILURES_FILE.format(leg=leg)
        if member not in zf.namelist():
            return None
        return zf.read(member).decode("utf-8", errors="replace")


def _parse_github_leg_failures(text: str, leg: str, commit: str) -> set[str] | None:
    """Per-test ids from a leg's failures file, or None when it cannot be
    trusted (see the FAIL CLOSED rules above)."""
    lines = (text or "").splitlines()
    if not lines:
        return None
    m = GITHUB_FAILURES_HEADER.match(lines[0])
    if not m:
        return None
    hdr_leg, hdr_sha, rc = m.group(1), m.group(2), m.group(3)
    if hdr_leg != leg:
        return None
    if not (hdr_sha == commit or (len(commit) >= 7 and hdr_sha.startswith(commit))
            or (len(hdr_sha) >= 7 and commit.startswith(hdr_sha))):
        return None
    # pytest exit 1 = "tests ran, some failed". 0 with a red leg means the
    # leg failed OUTSIDE pytest (deps, runner); 2-5 = interrupted / internal
    # error / usage / nothing collected. None of those is a complete list.
    if rc != "1":
        return None
    prefix = GITHUB_LEG_ID_PREFIX.get(leg)
    if prefix is None:
        return None
    ids: set[str] = set()
    for ln in lines[1:]:
        mm = _SUMMARY_LINE.match(ln)
        if not mm:
            continue
        raw = mm.group(1)
        tid = _canon_id(raw if raw.startswith(prefix) else prefix + raw)
        if _suite_of(tid) != leg:
            return None
        ids.add(tid)
    return ids or None


def _github_leg_detail(commit: str, context: str, target_url: str | None) -> set[str] | None:
    """Per-test failure ids for one red ``context`` of ``commit``, or None
    (=> the caller uses the suite-level id). Never raises."""
    leg = context.split("/", 1)[1] if "/" in context else context
    if leg not in GITHUB_LEG_ID_PREFIX:
        return None
    m = re.search(r"/actions/runs/(\d+)", target_url or "")
    if not m:
        return None
    try:
        text = _github_leg_failures_text(m.group(1), leg)
    except Exception as e:  # noqa: BLE001 — no detail is the suite-level fallback
        _audit("github_gate_detail_unavailable", commit=commit[:12], leg=leg,
               error=str(e)[:200])
        return None
    ids = _parse_github_leg_failures(text, leg, commit) if text else None
    if ids is None:
        _audit("github_gate_detail_unavailable", commit=commit[:12], leg=leg,
               error="no artifact" if not text else "artifact not trusted")
        return None
    _audit("github_gate_detail", commit=commit[:12], leg=leg, count=len(ids))
    return ids


def _github_coarse_id(leg: str) -> str:
    return f"github:neo-gate/{leg}"


def _failures_from_github(commit: str, label: str, *,
                          only_files: list[str] | None = None,
                          contexts: tuple[str, ...] | None = None) -> set[str]:
    """Failure ids for ``commit`` from its commit statuses, waiting for
    pending legs up to GITHUB_WAIT_SECS. ``only_files`` (the confirmation
    pass) is meaningless here — CI is the measurement — so it returns the
    same answer. ``contexts`` narrows the wait to the legs a change class
    needs (risk-tiered gates); None = every configured context."""
    wanted = tuple(contexts) if contexts is not None else GITHUB_CONTEXTS
    if contexts is None and not wanted:
        # Every leg was asked for and none is configured: refuse, never a
        # vacuous green (an explicit empty tuple is a no-legs change class).
        raise PromotionRefused(
            "NEO_PROMOTE_SUITES_ON=github but NEO_PROMOTE_GITHUB_CONTEXTS is "
            "empty -- the gate would measure nothing.")
    if not wanted:
        _audit("github_gate_green", label=label, commit=commit[:12], contexts=[])
        return set()
    deadline = time.monotonic() + GITHUB_WAIT_SECS
    _audit("github_gate_wait", label=label, commit=commit[:12],
           contexts=list(wanted))
    while True:
        try:
            payload = _github_commit_status(commit)
        except Exception as e:  # noqa: BLE001 — unreachable GitHub is environmental
            hint = _github_token_hint(e)
            raise PromotionRefused(
                (f"{hint} (GitHub statuses for {commit[:12]} unreadable: {e})"
                 if hint else f"GitHub statuses for {commit[:12]} unreadable: {e}"),
                environmental=True) from e
        by_ctx = {s.get("context"): s.get("state")
                  for s in (payload.get("statuses") or [])}
        urls = {s.get("context"): s.get("target_url")
                for s in (payload.get("statuses") or [])}
        states = {c: by_ctx.get(c) for c in wanted}
        failed = sorted(c for c, st in states.items()
                        if st in ("failure", "error"))
        pending = sorted(c for c, st in states.items()
                         if st not in ("success", "failure", "error"))
        # A RED LEG IS NOT A VERDICT WHILE ANOTHER LEG IS STILL RUNNING.
        # This returned on the first red leg, so the answer was whatever had
        # finished by then — and _check_tests caches it as a FULL measurement
        # of the commit. Seen once: the voice leg went
        # red at 19:44 while core (94 failures) and web were still
        # running; the cached candidate held 6 ids, and a branch whose early
        # leg happened to match the baseline would have shipped past legs
        # nobody waited for. Wait for every wanted leg, red or not.
        if failed and not pending:
            _audit("github_gate_red", label=label, commit=commit[:12], failed=failed)
            out: set[str] = set()
            for c in failed:
                detail = _github_leg_detail(commit, c, urls.get(c))
                out |= detail if detail else {f"github:{c}"}
            return out
        if not pending:
            _audit("github_gate_green", label=label, commit=commit[:12])
            return set()
        if time.monotonic() >= deadline:
            raise PromotionRefused(
                f"GitHub gate for {commit[:12]} still pending after "
                f"{int(GITHUB_WAIT_SECS)}s: {', '.join(pending)} — the "
                "workflow has not reported yet (or never ran for this push)",
                environmental=True)
        time.sleep(GITHUB_POLL_SECS)


def _failures_at(commit: str, label: str,
                 *, only_files: list[str] | None = None,
                 slot_queue_max: float | None = None,
                 suites: tuple[str, ...] | None = None) -> set[str]:
    """Failing test ids across ALL suites with the tree at ``commit``,
    measured in a throwaway worktree so the deployed checkout is never
    touched.

    Measured at BOTH ends rather than compared to a hardcoded allowlist: a
    pinned list of "known failures" is how a suite becomes decorative.

    ``only_files`` narrows the run to those test files (routed to the suite
    each one belongs to). That is the confirmation pass in
    ``_confirm_new_failures`` — a few files instead of three suites — and it
    is a NARROWING, never a substitute: the measurement that decides whether
    a branch is good is still the full run above.
    """
    if SUITES_ON == "github":
        contexts = None if suites is None else _github_contexts_for(suites)
        if suites and not contexts:
            # FAIL CLOSED. The change class needs legs, but none of them is a
            # check this engine trusts (NEO_PROMOTE_GITHUB_CONTEXTS names
            # other legs, e.g. a box still pinned to pre-rename check names).
            # An empty wait used to read as "green, 0 failures": a promotion
            # measured nothing and said it passed.
            raise PromotionRefused(
                f"none of the legs this change needs ({', '.join(suites)}) is a "
                f"trusted CI check (configured: {', '.join(GITHUB_CONTEXTS) or 'none'}) "
                "-- the gate would measure nothing. Set NEO_PROMOTE_GITHUB_CONTEXTS "
                "to the neo-gate/<leg> checks the CI workflow publishes.")
        return _failures_from_github(
            commit, label, only_files=only_files, contexts=contexts)
    global _SUITES_ON_NOTED
    if SUITES_ON == "staging" and not _SUITES_ON_NOTED:
        # Honest, once: the flag names a mode that does not exist yet.
        # stage_deploy.py can put a BRANCH on staging but has no
        # run-the-suites-over-ssh path, and inventing one here is worse than
        # saying so (the local run below is serialized and capped either way).
        _SUITES_ON_NOTED = True
        _audit("suites_on_staging_unavailable", label=label)
        print("[promote] NEO_PROMOTE_SUITES_ON=staging is set, but no "
              "run-suites-on-staging path exists in this deployment — "
              "measuring locally (serialized, nice/ionice/CPUQuota-capped)",
              file=sys.stderr)
    # Per-process path: two promotions at once (a card tap while the dev
    # session ships something else) must not share a worktree.
    wt = Path(_env_get("NEO_PROMOTE_TMP", "/tmp")) / f"echo-promote-{label}-{os.getpid()}"
    if wt.exists():
        _git("worktree", "remove", "--force", str(wt), check=False)
    _git("worktree", "add", "--quiet", "--detach", str(wt), commit)
    stack = contextlib.ExitStack()
    try:
        # RUN THE SUITES WITH SENDS DISARMED. env_guard.assert_can_send() allows
        # outbound only when VULCAN_ENV == "prod", and this promoter runs ON
        # prod — so a bare inherited environment would let the test suite mail
        # real people. Clearing it here is what lets the gate run on prod at all
        # (it needed --skip-tests until now, which meant the most valuable gate
        # was the one never used).
        # ...and pin the rest of what the answer depends on, so the same
        # commit measures the same way from a card tap, a terminal and the
        # approval FIFO. See GATE_PINNED_ENV / _gate_suite_env.
        env = _gate_suite_env(os.environ)
        # SENDS DISARMED (also set by _gate_suite_env; kept here so the
        # disarm is visible where the child is spawned).
        env["VULCAN_ENV"] = "test"
        # THE SUITE MUST NOT QUEUE ON THIS ENGINE'S OWN LOCK. promote() holds
        # LOCK_PATH while this suite runs, and the suite's promotion tests call
        # promote() themselves — against the same inherited lock path, each one
        # waited QUEUE_MAX_SECS for a lock that cannot release until the suite
        # ends. Every real promotion deadlocked and died on the pytest timeout
        # from the day the lock shipped (rows 48-52 sat 'approved' with the
        # engine crashed). The suite gets its own lock file in
        # its own throwaway worktree, and a short queue so any test that still
        # contends fails in seconds instead of hanging the gate.
        env["NEO_PROMOTE_LOCK"] = env["ECHO_PROMOTE_LOCK"] = str(wt / ".suite-promote.lock")  # MIRROR(neoenv)
        env["NEO_PROMOTE_QUEUE_MAX"] = env["ECHO_PROMOTE_QUEUE_MAX"] = "10"  # MIRROR(neoenv)
        # …and NO renewals for the children. Patience that renews is right for
        # a real tap queued behind a real ship; inside the suite it would turn
        # the ten-second contention budget promised above back into a hang.
        env["NEO_PROMOTE_QUEUE_RENEWALS"] = env["ECHO_PROMOTE_QUEUE_RENEWALS"] = "0"  # MIRROR(neoenv)
        # Same reasoning for the SUITE slot, and the deadlock would be worse:
        # this process holds the box-wide slot for the whole run, so a test
        # that measures a branch would wait an hour for a slot its own parent
        # is holding. Children get a slot inside their throwaway worktree.
        env["NEO_PROMOTE_TEST_LOCK"] = env["ECHO_PROMOTE_TEST_LOCK"] = str(wt / ".suite-tests.lock")  # MIRROR(neoenv)
        env["NEO_PROMOTE_TEST_QUEUE"] = env["ECHO_PROMOTE_TEST_QUEUE"] = str(wt / ".suite-tests.queue")  # MIRROR(neoenv)
        env["NEO_PROMOTE_TEST_QUEUE_MAX"] = env["ECHO_PROMOTE_TEST_QUEUE_MAX"] = "10"  # MIRROR(neoenv)
        env["NEO_PROMOTE_BASELINE_CACHE"] = env["ECHO_PROMOTE_BASELINE_CACHE"] = str(wt / ".baseline-cache")  # MIRROR(neoenv)
        # Entered WITHOUT re-indenting the loop below, so the measurement
        # keeps its one diffable shape: enter_context runs the slot to its
        # yield, stack.close() in the finally releases it.
        stack.enter_context(_test_slot(label, commit, slot_queue_max))
        plan: list[tuple[str, list[str], str]] = []
        for suite, target, rel_cwd in SUITES:
            # Risk-tiered gates: a class gates only the legs it needs. The
            # "spa" leg has no local runner (vitest is a devDependency the
            # serving box does not install); it is CI's.
            if suites is not None and suite not in suites:
                continue
            if only_files is None:
                targets = [target]
            else:
                targets = [f for f in only_files if _suite_of(f) == suite]
                if not targets:
                    continue
            plan.append((suite, targets, rel_cwd))

        def _leg(suite: str, targets: list[str], rel_cwd: str):
            py = _suite_python(suite)
            argv = [str(py), "-m", "pytest", *targets, "-q", "--no-header",
                    "-p", "no:cacheprovider"]
            # Only on the FULL run, and only if that venv actually has xdist:
            # the narrowed confirmation pass is a handful of files, where
            # worker startup costs more than it saves. Inert — and therefore
            # a no-op on every deployment — until someone installs xdist into
            # the suite's venv, which is a venv change and belongs on staging
            # first (CLAUDE.md).
            workers = XDIST_SUITES.get(suite) if only_files is None else None
            if workers and _venv_has_xdist(py):
                argv += ["-n", workers]
            # The card's "gates running" line: which suite, started when.
            # The engine went dark for the whole measurement, so
            # a watcher could not tell a running gate from a dead one.
            _audit("suite_running", label=label, suite=suite,
                   commit=commit[:12])
            return subprocess.run(
                _suite_cap_prefix() + argv, cwd=str(wt / rel_cwd),
                capture_output=True, text=True, timeout=1800, env=env)

        # GATHER EVERY LEG BEFORE JUDGING ANY OF THEM. Raising the moment one
        # leg fails would leave the others running — orphan pytest processes
        # holding the worktree this function is about to delete. Each result
        # (or the exception that replaced it) is collected first; the verdict
        # below then reads them in SUITES order, so a refusal message is the
        # same whichever leg happened to finish first.
        legs: dict[str, object] = {}
        if PARALLEL_SUITES and len(plan) > 1:
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=len(plan)) as pool:
                futs = {suite: pool.submit(_leg, suite, targets, rel_cwd)
                        for suite, targets, rel_cwd in plan}
                for suite, fut in futs.items():
                    try:
                        legs[suite] = fut.result()
                    except BaseException as e:  # noqa: BLE001 — re-raised below
                        legs[suite] = e
        else:
            for suite, targets, rel_cwd in plan:
                try:
                    legs[suite] = _leg(suite, targets, rel_cwd)
                except BaseException as e:  # noqa: BLE001 — re-raised below
                    legs[suite] = e

        failures: set[str] = set()
        for suite, _targets, _rel_cwd in plan:
            failures |= _leg_verdict(suite, label, commit, legs[suite])
        return failures
    finally:
        # Release the slot BEFORE the worktree teardown, so the next gate
        # starts measuring while this one cleans up.
        stack.close()
        _git("worktree", "remove", "--force", str(wt), check=False)


def _leg_verdict(suite: str, label: str, commit: str, r) -> set[str]:
    """Failing ids for one finished suite leg, or a refusal when the leg did
    not produce a measurement (missing venv, hung, killed, ran no tests)."""
    if isinstance(r, FileNotFoundError):
        # A deployment without that suite's venv cannot measure it —
        # refuse loudly rather than crash the engine or skip silently.
        raise PromotionRefused(
            f"cannot run the {suite} test suite: no venv at "
            f"{_suite_python(suite)} — build it, "
            "or this gate cannot measure the branch.")
    if isinstance(r, subprocess.TimeoutExpired):
        # A hung suite is a REFUSAL, not a silent crash: uncaught,
        # this killed the engine with no refusal recorded and nobody
        # notified.
        tail = ((r.stdout or b"").decode(errors="replace")
                if isinstance(r.stdout, bytes) else (r.stdout or ""))[-600:]
        raise PromotionRefused(
            f"the {label} {suite} test suite did not finish within "
            f"{r.timeout:.0f}s at {commit[:12]} — not shipping on a "
            "hung gate. Last output:\n" + tail)
    if isinstance(r, BaseException):
        raise r
    out = (r.stdout or "") + (r.stderr or "")
    _leg_log_write(label, commit, suite, out)
    if _AUTH_OUTAGE_RE.search(out):
        _auth_outage_seen.add(label)
    # STRIP THE PREFIX FIRST, THEN take the id. Written the other way
    # round, `ln.split(" ")[0]` yields the literal word "FAILED" and
    # the removeprefix does nothing — so every failing test collapsed
    # to one sentinel string and the gate compared {"FAILED"} against
    # {"FAILED"}. It reported "no new failures (baseline 1,
    # candidate 1)" on every run and would have passed a branch that
    # broke fifty tests (found, when it finally refused
    # and could not name the test).
    # A summary line is "FAILED <id>" / "ERROR <id>" with exactly ONE
    # space and a path. A captured log record looks like
    # "ERROR    neo.x:x.py:1339 onboarding send failed" — several
    # spaces, and not a test. It was being counted as one, so a
    # candidate whose PASSING test merely logged at error level was
    # refused for a "new failure" named after a logger.
    ids = {
        m.group(1)
        for m in map(_SUMMARY_LINE.match, out.splitlines())
        if m
    }
    # A LEG THAT RAN NOTHING IS NOT GREEN (audit systemic #6). Exit 5 (no
    # tests collected) and exit 4 (path not found -- an old suite dir after
    # the suite moved) print no FAILED line, so this read them as "zero
    # failures" and passed the leg. Exit 2 with ids is a collection error and
    # is judged by those ids. Exit 3 is an internal error: nothing measured.
    rc = getattr(r, "returncode", 0) or 0
    if rc < 0:
        raise PromotionRefused(
            f"the {label} {suite} test suite was killed (signal "
            f"{-rc}) at {commit[:12]} -- not a measurement.",
            environmental=True)
    if rc in (3, 4, 5):
        raise PromotionRefused(
            f"the {label} {suite} test suite ran no tests at {commit[:12]} "
            f"(pytest exit {rc}) -- a gate that measured nothing "
            "is not a pass. Last output:\n" + out[-600:])
    return ids


# How many newly failing ids the refusal MESSAGE names inline. The message is
# read by a person in a thread or a terminal; the FULL list rides on the
# exception (PromotionRefused.new_failures), in the audit record
# (new_test_failures event) and on the approval card — a "1218 failures"
# refusal must stay diagnosable without drowning the one line that says no.
REFUSAL_NAMED_CAP = 30


def _suite_of(test_id: str) -> str:
    """Which suite a failing id came from. Ids are suite-distinct by path
    (see SUITES): "neo/web/tests/…", "neo/tests/…", and a bare "tests/…"
    is the voice suite's, because its suite runs from that directory."""
    test_id = _canon_id(test_id)
    for suite, target, _ in SUITES:
        if test_id.startswith(target):
            return suite
    return "other"


def _baseline_failures(commit: str) -> set[str]:
    """The deploy commit's failures, measured once and reused until the
    deploy branch moves. See BASELINE_CACHE_DIR."""
    cached = _baseline_cache_read(commit)
    if cached is not None:
        _audit("baseline_cache_hit", commit=commit[:12], failures=len(cached))
        print(f"[promote] baseline {commit[:12]}: {len(cached)} known "
              "failures from cache (deploy branch unchanged)", file=sys.stderr)
        return cached
    failures = _failures_at(commit, "baseline")
    _baseline_cache_write(commit, failures)
    return failures


# A REFUSAL MUST BE REPRODUCIBLE.
#
# The gate measures the candidate ONCE, inside a 2,300-test suite run, on a
# shared 2-core box. Some of this repo's tests drive live backends (the
# Layer-2 `test_real_*` integration tests spawn a real Claude SDK run with a
# 120s budget); under load those go red for reasons that have nothing to do
# with the branch being measured. Combined with the baseline CACHE — one
# frozen measurement reused for hours — a single unlucky roll becomes a
# standing refusal: once, the same two live-SDK tests refused four
# different branches in ninety minutes, and nothing could ship off this box.
#
# So a candidate-only failure is no longer taken at face value. Before it
# refuses, the gate re-measures the FILES those ids live in, at both ends:
#
#   * doesn't fail again on the candidate  -> unreproducible, not a refusal.
#     The gate cannot attribute to a branch a failure it cannot make happen
#     twice on that branch.
#   * fails at the deploy commit too       -> pre-existing. The cached
#     baseline was wrong, so it is deleted (see _baseline_cache_forget).
#   * fails again on the candidate and not at the deploy commit -> CONFIRMED.
#     This is the refusal, and it is now one the author can reproduce.
#
# What this deliberately does NOT do is forgive a failure for being
# inconvenient. Every forgiven id is named in the result line, carried on the
# audit record, and re-measured from scratch next time — none of it is
# remembered, so nothing accumulates into the pinned "known failures" list
# that _failures_at exists to avoid.
# How long a confirmation run will queue for the suite slot before measuring
# unserialised. Short on purpose — see _test_slot.
CONFIRM_QUEUE_MAX_SECS = float(_env_get("NEO_PROMOTE_CONFIRM_QUEUE_MAX", "120"))


def _confirm_new_failures(
    candidate: str, baseline_sha: str, new: list[str],
) -> tuple[list[str], list[str], list[str]]:
    """(confirmed, unreproducible, also_failing_at_baseline)."""
    if SUITES_ON == "github":
        # CI is the measurement: there is no file to re-run, and a red leg
        # is confirmed by the run that produced it. Per-test ids from CI
        # are no different — re-running them would mean running
        # pytest on the serving box, which is what github mode exists to stop.
        #
        # But the BASELINE side of the diff may be a cache entry, and a cache
        # entry can be wrong: once, one batch
        # was gated by an engine that answered on the first red leg, cached
        # the core leg's 3 ids as the whole measurement while web (81 red) was
        # still running, and seeded that as the next baseline. Every --check
        # for the next 40 minutes refused "81 new failures" that CI had in
        # fact reported on the deploy commit itself. So before refusing,
        # re-read the baseline's OWN CI result (its statuses are long final —
        # this is one API round-trip, not a suite run), exactly as the local
        # path re-runs the files at the baseline.
        try:
            at_base = {_canon_id(t) for t in
                       _failures_at(baseline_sha, "confirm-baseline")}
        except PromotionRefused:
            # Courtesy, not a gate: unreadable means believe the first
            # measurement, as before.
            return list(new), [], []
        also_base = [tid for tid in new if _canon_id(tid) in at_base]
        if also_base:
            _baseline_cache_forget(baseline_sha)
        return ([tid for tid in new if _canon_id(tid) not in at_base], [],
                also_base)
    if any(t.startswith("github:") for t in new):
        return list(new), [], []
    files = sorted({tid.split("::")[0] for tid in new})
    _audit("confirming_new_failures", candidate=candidate[:12],
           count=len(new), files=len(files))
    try:
        again = _failures_at(candidate, "confirm-candidate", only_files=files,
                             slot_queue_max=CONFIRM_QUEUE_MAX_SECS)
    except PromotionRefused:
        # The confirmation run is a courtesy, not a gate. If it cannot run
        # (hung suite, missing venv) fall back to believing the first
        # measurement — which is exactly the old behaviour.
        return list(new), [], []
    # An id that does not fail again is not a refusal. Note the comparison is
    # per-ID: a file whose OTHER tests fail in the narrowed run tells us
    # nothing about this one.
    unreproducible = [tid for tid in new if tid not in again]
    still = [tid for tid in new if tid in again]
    also_base: list[str] = []
    if still:
        try:
            at_base = _failures_at(baseline_sha, "confirm-baseline",
                                   only_files=files,
                                   slot_queue_max=CONFIRM_QUEUE_MAX_SECS)
        except PromotionRefused:
            at_base = set()
        also_base = [tid for tid in still if tid in at_base]
        if also_base:
            _baseline_cache_forget(baseline_sha)
        still = [tid for tid in still if tid not in at_base]
    return still, unreproducible, also_base


def _batch_candidate_ref(batch: str) -> str:
    """The branch a batch's combined candidate is published under so the
    GitHub gate can see it: ``selfmod/batch-<id>`` matches the workflow's
    ``selfmod/**`` trigger and the engine's own selfmod naming rule."""
    return f"selfmod/batch-{batch}"


def _publish_batch_candidate(combined: str, batch: str) -> str | None:
    """Push a batch's combined candidate where the suites run.

    In GitHub mode the engine built the combined candidate in a
    throwaway worktree and waited on commit statuses for a sha that existed
    on this box only — GitHub answered 404, the gate waited its full window,
    refused environmentally and retried forever. Every single-branch
    promotion is gated on a sha the author already pushed; a batch has to
    push its own. Local/staging modes need nothing and get None.
    """
    if SUITES_ON != "github":
        return None
    ref = _batch_candidate_ref(batch)
    _git("push", "--quiet", "origin", f"{combined}:refs/heads/{ref}")
    _audit("batch_candidate_published", batch=batch, combined=combined[:12], ref=ref)
    return ref


def _unpublish_batch_candidate(ref: str | None) -> None:
    """The candidate branch is a gate artefact, never a branch anyone works
    on: delete it whatever the verdict was. Best effort — a stale one is
    harmless and the next batch gets its own id."""
    if not ref:
        return
    try:
        _git("push", "--quiet", "origin", "--delete", f"refs/heads/{ref}", check=False)
    except Exception as e:  # noqa: BLE001
        _audit("batch_candidate_unpublish_failed", ref=ref, error=str(e)[:200])


def _check_tests_published(combined: str, batch: str) -> str:
    """``_check_tests`` for a batch candidate: published to origin for the
    duration of the gate when the suites run on GitHub, removed after.

    A candidate whose measurement is already on disk — the same sha from a
    green --check, or an identical TREE from an already-gated head — will not
    run any suite, so publishing it would only trigger a CI run nobody
    reads. Skip the push in that case."""
    have = (_baseline_cache_read(combined) is not None
            or _cache_read_by_tree(combined) is not None)
    ref = None if have else _publish_batch_candidate(combined, batch)
    try:
        return _check_tests(combined)
    finally:
        _unpublish_batch_candidate(ref)


class _GranularityMismatch(PromotionRefused):
    """A red leg with per-test ids on one side only."""


def _reconcile_github_granularity(
    candidate: str, baseline_sha: str, base: set[str], cand: set[str],
    legs: tuple[str, ...],
) -> tuple[set[str], set[str], list[str], set[str]]:
    """Make each red leg comparable at ONE granularity before the id diff.

    GitHub mode returns, per red leg, either per-test ids (CI uploaded its
    failure list) or the suite-level id ``github:neo-gate/<leg>`` (it did
    not: a commit from before the workflow change, an expired artifact, an
    API error). The rule, per leg:

      * both per-test        -> diffed by test id (the fix).
      * both suite-level     -> today's behaviour: red on both sides is not
        new. Said out loud in the result line, never silent.
      * MIXED                -> the suite-level side is re-fetched from
        GitHub once, bypassing the cache (an old engine may have cached it,
        or the artifact may have landed late). If it is still mixed the gate
        REFUSES: a suite-level baseline would make every candidate test look
        new, and a suite-level candidate would hide exactly the new failures
        this exists to catch. Neither side is guessed.

    Returns (base, cand, coarse_legs, refreshed) where ``refreshed`` names the
    sides re-fetched ("baseline" / "candidate") so the caller can rewrite its
    caches."""
    base, cand = set(base), set(cand)
    coarse_legs: list[str] = []
    refreshed: set[str] = set()

    def _split(ids: set[str], leg: str) -> tuple[bool, set[str]]:
        c = _github_coarse_id(leg)
        return c in ids, {t for t in ids if t != c and _suite_of_any(t) == leg}

    def _refetch(sha: str, label: str, leg: str) -> set[str]:
        ids = _failures_from_github(sha, label, contexts=(f"neo-gate/{leg}",))
        return {t for t in ids if _suite_of_any(t) == leg}

    for leg in legs:
        if leg not in GITHUB_LEG_ID_PREFIX:
            continue        # spa: suite-level only, by design
        coarse = _github_coarse_id(leg)
        b_coarse, b_fine = _split(base, leg)
        c_coarse, c_fine = _split(cand, leg)
        if b_coarse and c_fine:
            fresh = _refetch(baseline_sha, "baseline-detail", leg)
            if fresh and coarse not in fresh:
                base = (base - {coarse}) | fresh
                refreshed.add("baseline")
                _audit("github_gate_detail_refreshed", side="baseline",
                       commit=baseline_sha[:12], leg=leg, count=len(fresh))
        if c_coarse and b_fine:
            fresh = _refetch(candidate, "candidate-detail", leg)
            if fresh and coarse not in fresh:
                cand = (cand - {coarse}) | fresh
                refreshed.add("candidate")
                _audit("github_gate_detail_refreshed", side="candidate",
                       commit=candidate[:12], leg=leg, count=len(fresh))
        b_coarse, b_fine = _split(base, leg)
        c_coarse, c_fine = _split(cand, leg)
        if (b_coarse and c_fine) or (c_coarse and b_fine):
            missing_at = "baseline" if b_coarse else "candidate"
            named = sorted(c_fine)[:REFUSAL_NAMED_CAP]
            more = len(c_fine) - len(named)
            _audit("github_gate_granularity_mismatch", candidate=candidate[:12],
                   baseline=baseline_sha[:12], leg=leg, missing_at=missing_at)
            if missing_at == "baseline":
                cure = (f"Re-run the CI workflow for {baseline_sha[:12]} on "
                        "GitHub (its failure list is missing or expired), "
                        "then re-run the check.")
                what = (f"{DEPLOY_BRANCH} ({baseline_sha[:12]}) has no per-test "
                        f"failure list for {leg}, so this branch's "
                        f"{len(c_fine)} failing {leg} test(s) cannot be told "
                        "apart from pre-existing ones:\n  "
                        + "\n  ".join(named)
                        + (f"\n  … +{more} more" if more else ""))
            else:
                cure = (f"Merge origin/{DEPLOY_BRANCH} into the branch (its CI "
                        "then publishes the per-test list), push, and re-run "
                        "the check.")
                what = (f"this branch ({candidate[:12]}) has no per-test "
                        f"failure list for {leg}, while {DEPLOY_BRANCH} "
                        f"({baseline_sha[:12]}) does — new failures cannot be "
                        "ruled out.")
            raise _GranularityMismatch(
                f"neo-gate/{leg} is red, and {what}\n{cure}")
        if b_coarse and c_coarse:
            coarse_legs.append(leg)
    if coarse_legs:
        _audit("github_gate_suite_level_only", candidate=candidate[:12],
               baseline=baseline_sha[:12], legs=coarse_legs)
    return base, cand, coarse_legs, refreshed


# ---------------------------------------------------------------------------
# CHANNEL E2E GATE: an end-to-end email and Slack test, run through Neo
# itself, for every new build.
#
# The suites prove units; nothing proved that an email to Neo, or a Slack DM,
# still comes back as a correct reply through the real engine. One
# regression (an email turn that ran with no task number, so the brain's
# history calls were refused and it answered "I couldn't read the task") went
# green through every suite. tools/e2e/tests/channel_e2e.py drives the REAL engine
# through the REAL channel entry points with every outbound captured, and
# this gate runs it against the CANDIDATE on every ship, and on a --check of a
# change that is already approved (it needs the real Claude key: _with_e2e).
#
# Runs LOCALLY even when ECHO_PROMOTE_SUITES_ON=github: CI has no model key
# and no Claude, so "the CI leg passed" would mean "the e2e never ran".
# ---------------------------------------------------------------------------

E2E_HARNESS_REL = Path("tools") / "e2e" / "tests" / "channel_e2e.py"
E2E_TIMEOUT_SECS = float(_env_get("NEO_PROMOTE_E2E_TIMEOUT", "900"))
E2E_PASSING = ("PASS", "FLAKY")
# A turn inside Neo carries these; the harness must never inherit them (the
# store refuses unscoped access inside a turn, and the token is a real
# requester's).
E2E_DROPPED_ENV = ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN", "PYTHONPATH",
                   "NEO_AUTORECORD_ROOT", "ECHO_AUTORECORD_ROOT",
                   "NEO_AUTORECORD_DIR", "ECHO_AUTORECORD_DIR")


def _e2e_setting() -> tuple[str, str | None]:
    """(value, variable that set it) for PROMOTE_E2E, read the way
    ``neo.core.config.setting`` reads every setting: NEO_ first, then the
    ECHO_ spelling. Mirrored rather than imported because this engine must
    run before the repo is importable."""
    for var in ("NEO_PROMOTE_E2E", "ECHO_PROMOTE_E2E"):
        if var in os.environ:
            return os.environ[var].strip(), var
    return "1", None


def _e2e_python() -> str:
    """The interpreter the channels run under: the app venv (claude_agent_sdk
    AND slack_bolt)."""
    return str(_paths().venv_python())


# An earlier change moved the harness under tools/e2e/tests/ (the transmit scan skips
# tests/). The E2E_HARNESS_REL above is the pre-move path, kept as the legacy
# fallback for a harness_from tree older than that. Rebound here, away from the
# E2E_* constants block, so this fix shares no lines with the env-rename branch.
E2E_HARNESS_LEGACY_REL = E2E_HARNESS_REL
E2E_HARNESS_REL = Path("tools") / "e2e" / "tests" / "channel_e2e.py"


def _e2e_run(commit: str, label: str, *, harness_from: str | None = None,
             tree: Path | None = None, cases: str | None = None) -> dict:
    """Run the channel e2e against ``commit`` (or an existing ``tree``) and
    return ``{"rc", "report", "tail"}``. ``harness_from`` runs ANOTHER
    commit's harness over this tree (the deploy commit may predate the
    harness; it is still measured with the candidate's).

    Under pytest it does NOT drive real Claude: hundreds of promotion tests
    call promote(), and each would otherwise spend money and minutes. The
    gate-wiring tests stub this function explicitly; prod never has
    PYTEST_CURRENT_TEST set."""
    if os.environ.get("PYTEST_CURRENT_TEST") and not _env_get("NEO_PROMOTE_E2E_REAL"):
        return {"rc": 0, "stubbed": True, "tail": "",
                "report": {"ok": True, "cases": [], "cost_usd": 0.0, "seconds": 0.0}}
    tmp_root = Path(_env_get("NEO_PROMOTE_TMP", "/tmp"))
    made: list[Path] = []

    def checkout(sha: str, tag: str) -> Path:
        wt = tmp_root / f"echo-promote-{tag}-{os.getpid()}"
        if wt.exists():
            _git("worktree", "remove", "--force", str(wt), check=False)
        _git("worktree", "add", "--quiet", "--detach", str(wt), sha)
        made.append(wt)
        return wt

    out = tmp_root / f"echo-promote-{label}-{os.getpid()}.json"
    try:
        target = tree if tree is not None else checkout(commit, label)
        harness_tree = (checkout(harness_from, f"{label}-harness")
                        if harness_from else target)
        harness = harness_tree / E2E_HARNESS_REL
        if not harness.exists() and (harness_tree / E2E_HARNESS_LEGACY_REL).exists():
            harness = harness_tree / E2E_HARNESS_LEGACY_REL
        if not harness.exists():
            return {"rc": 3, "tail": "", "report": {
                "ok": False, "cases": [],
                "unavailable": f"no harness at {E2E_HARNESS_REL} in {harness_tree}"}}
        env = dict(os.environ)
        env["VULCAN_ENV"] = "test"           # sends disarmed, as in the suites
        env.update(GATE_PINNED_ENV)
        for var in GATE_DROPPED_ENV + E2E_DROPPED_ENV:
            env.pop(var, None)
        _gate_org_key(env)
        cmd = ["nice", "-n", "10", _e2e_python(), str(harness),
               "--repo", str(target), "--json", str(out)]
        routes = Path(_paths().state_db_path())
        if routes.exists():
            cmd += ["--routes-db", str(routes)]   # read-only (mode=ro) inside
        if cases:
            cmd += ["--cases", cases]
        with _test_slot(label, commit):
            try:
                p = subprocess.run(cmd, cwd=str(harness_tree), env=env,
                                   capture_output=True, text=True,
                                   timeout=E2E_TIMEOUT_SECS)
            except subprocess.TimeoutExpired as e:
                tail = ((e.stdout or "") if isinstance(e.stdout, str) else "")[-2000:]
                return {"rc": 1, "tail": tail, "report": {
                    "ok": False, "cases": [],
                    "error": f"harness exceeded {E2E_TIMEOUT_SECS:.0f}s"}}
        tail = ((p.stdout or "") + (p.stderr or ""))[-2000:]
        try:
            report = json.loads(out.read_text())
        except (OSError, ValueError):
            report = {"ok": False, "cases": [],
                      "error": f"harness wrote no report (rc {p.returncode})"}
        return {"rc": p.returncode, "tail": tail, "report": report}
    finally:
        with contextlib.suppress(OSError):
            out.unlink()
        for wt in made:
            _git("worktree", "remove", "--force", str(wt), check=False)


def _e2e_failures(res: dict) -> list[dict]:
    """Every case that did not pass, plus a synthetic row for a run that
    failed without naming a case (crash, timeout, escaped network)."""
    rep = res.get("report") or {}
    bad = [c for c in rep.get("cases") or []
           if c.get("status") not in E2E_PASSING]
    if rep.get("net_violations"):
        bad.append({"name": "network", "status": "FAIL",
                    "detail": f"outbound escaped the capture: {rep['net_violations']}"})
    if not bad and (res.get("rc") or not rep.get("ok")):
        bad.append({"name": "harness", "status": "FAIL",
                    "detail": rep.get("error") or f"rc {res.get('rc')}",
                    "evidence": {"tail": (res.get("tail") or "")[-600:]}})
    return bad


def _e2e_unavailable(res: dict) -> str | None:
    rep = res.get("report") or {}
    if rep.get("unavailable"):
        return str(rep["unavailable"])
    if res.get("rc") == 3:
        return "the harness could not start: " + (res.get("tail") or "")[-300:]
    return None


def _check_e2e(candidate: str) -> str:
    """REFUSE unless the channel e2e passes on ``candidate``. Returns the
    note that goes on the audit row, the card and the history."""
    val, var = _e2e_setting()
    if val == "0":
        note = (f"e2e OVERRIDDEN ({var}=0): channel e2e NOT run on "
                f"{candidate[:12]}")
        _audit("e2e_overridden", candidate=candidate[:12], var=var, detail=note)
        print(f"[promote] !!! {note}", file=sys.stderr)
        return note
    res = _e2e_run(candidate, "e2e-candidate")
    if res.get("stubbed"):
        return "e2e stubbed under pytest"
    rep = res.get("report") or {}
    why = _e2e_unavailable(res)
    if why:
        _audit("e2e_unavailable", candidate=candidate[:12], reason=why[:300])
        raise PromotionRefused(
            f"channel e2e could not run on {candidate[:12]}: {why}\n"
            "The e2e is a required gate; it is never skipped silently. Fix the "
            "box (model key / claude binary), or override deliberately with "
            "NEO_PROMOTE_E2E=0 (recorded on the card and in history).",
            environmental=True)
    bad = _e2e_failures(res)
    if bad:
        lines = []
        for c in bad:
            ev = json.dumps(c.get("evidence") or {}, default=str)[:500]
            lines.append(f"  {c.get('name')}: {c.get('status')} "
                         f"{(c.get('detail') or '')[:300]}\n    evidence: {ev}")
        baseline = _git("rev-parse", "--verify", "--quiet",
                        f"origin/{DEPLOY_BRANCH}", check=False)
        base_note = ""
        if baseline and baseline != candidate:
            base = _e2e_run(baseline, "e2e-deploy", harness_from=candidate)
            base_bad = _e2e_failures(base)
            base_why = _e2e_unavailable(base)
            if base_why:
                base_note = (f"\nDeploy commit {baseline[:12]} could not be "
                             f"measured: {base_why}")
            elif base_bad:
                names = ", ".join(str(c.get("name")) for c in base_bad)
                base_note = (f"\n!!! THE DEPLOY COMMIT {baseline[:12]} FAILS "
                             f"TOO ({names}): production is already broken "
                             "this way; this branch did not cause it, but "
                             "it does not fix it either.")
            else:
                base_note = (f"\nDeploy commit {baseline[:12]} passes the same "
                             "e2e: this branch introduced the failure.")
        names = ", ".join(str(c.get("name")) for c in bad)
        _audit("e2e_failed", candidate=candidate[:12], cases=names,
               reason=f"{names}{base_note}"[:400])
        raise PromotionRefused(
            f"channel e2e FAILED on {candidate[:12]}: {names}\n"
            + "\n".join(lines) + base_note)
    cases = rep.get("cases") or []
    flaky = [c.get("name") for c in cases if c.get("status") == "FLAKY"]
    note = (f"e2e {len(cases)}/{len(cases)} passed in "
            f"{rep.get('seconds', '?')}s, ${float(rep.get('cost_usd') or 0):.2f}"
            + (f" (FLAKY: {', '.join(map(str, flaky))})" if flaky else ""))
    _audit("e2e_passed", candidate=candidate[:12], detail=note)
    return note


# ---------------------------------------------------------------------------
# MULTI-USER E2E GATE: verification uses several test users. Every suite above
# signs in as ONE person, so none of them can show an identity mix-up between
# two people. This one checks that identities stay
# apart. tools/e2e/tests/multiuser_e2e.py boots an
# ISOLATED Neo (temp DB, the real web app + session worker on loopback, only
# the model scripted) and drives four synthetic people (owner, two members, a
# guest; all @example.test) concurrently in separate browser contexts.
#
# It needs no model key and spends nothing, so it is REQUIRED on every
# --check and ship. It refuses on a case that fails on the candidate AND
# passes on the deploy commit (measured with the candidate's harness): a bug
# production already has is named on the card, never a block on unrelated
# work. The one override is NEO_PROMOTE_MU_E2E=0, recorded like the e2e's.
# The SPA is the deployed build (a worktree has no web/dist) unless the tree
# carries one; NEO_PROMOTE_MU_E2E_SPA points elsewhere.
# ---------------------------------------------------------------------------

MU_E2E_HARNESS_REL = Path("tools") / "e2e" / "tests" / "multiuser_e2e.py"
MU_E2E_TIMEOUT_SECS = float(_env_get("NEO_PROMOTE_MU_E2E_TIMEOUT", "900"))
MU_E2E_DEFAULT_SPA = str(_paths().web_root())


def _mu_e2e_setting() -> tuple[str, str | None]:
    """(value, variable) for PROMOTE_MU_E2E, NEO_ first then ECHO_."""
    for var in ("NEO_PROMOTE_MU_E2E", "ECHO_PROMOTE_MU_E2E"):
        if var in os.environ:
            return os.environ[var].strip(), var
    return "1", None


def _mu_e2e_spa(tree: Path) -> Path:
    own = tree / "web" / "dist"
    if (own / "index.html").is_file():
        return own
    return Path(_env_get("NEO_PROMOTE_MU_E2E_SPA", MU_E2E_DEFAULT_SPA))


def _mu_e2e_run(commit: str, label: str, *, harness_from: str | None = None) -> dict:
    """Run the multi-user e2e against ``commit``; ``{"rc", "report", "tail"}``.
    Stubbed under pytest exactly like ``_e2e_run`` (the gate-wiring tests
    replace this function)."""
    if os.environ.get("PYTEST_CURRENT_TEST") and not _env_get("NEO_PROMOTE_E2E_REAL"):
        return {"rc": 0, "stubbed": True, "tail": "",
                "report": {"ok": True, "cases": [], "seconds": 0.0}}
    tmp_root = Path(_env_get("NEO_PROMOTE_TMP", "/tmp"))
    made: list[Path] = []

    def checkout(sha: str, tag: str) -> Path:
        wt = tmp_root / f"echo-promote-{tag}-{os.getpid()}"
        if wt.exists():
            _git("worktree", "remove", "--force", str(wt), check=False)
        _git("worktree", "add", "--quiet", "--detach", str(wt), sha)
        made.append(wt)
        return wt

    out = tmp_root / f"echo-promote-{label}-{os.getpid()}.json"
    try:
        target = checkout(commit, label)
        harness_tree = checkout(harness_from, f"{label}-harness") if harness_from else target
        harness = harness_tree / MU_E2E_HARNESS_REL
        if not harness.exists():
            return {"rc": 3, "tail": "", "report": {
                "ok": False, "cases": [],
                "unavailable": f"no harness at {MU_E2E_HARNESS_REL} in {harness_tree}"}}
        # The candidate's own code, usually before anyone approved it, and its
        # model is scripted: no Claude credential goes in.
        env = _gate_suite_env(os.environ)
        cmd = ["nice", "-n", "10", _e2e_python(), str(harness),
               "--repo", str(target), "--spa", str(_mu_e2e_spa(target)),
               "--json", str(out)]
        with _test_slot(label, commit):
            try:
                p = subprocess.run(cmd, cwd=str(harness_tree), env=env,
                                   capture_output=True, text=True,
                                   timeout=MU_E2E_TIMEOUT_SECS)
            except subprocess.TimeoutExpired as e:
                tail = ((e.stdout or "") if isinstance(e.stdout, str) else "")[-2000:]
                return {"rc": 1, "tail": tail, "report": {
                    "ok": False, "cases": [],
                    "error": f"harness exceeded {MU_E2E_TIMEOUT_SECS:.0f}s"}}
        tail = ((p.stdout or "") + (p.stderr or ""))[-2000:]
        try:
            report = json.loads(out.read_text())
        except (OSError, ValueError):
            report = {"ok": False, "cases": [],
                      "error": f"harness wrote no report (rc {p.returncode})"}
        if p.returncode == 3 and not report.get("unavailable"):
            report["unavailable"] = str(report.get("error") or "rc 3")
        return {"rc": p.returncode, "tail": tail, "report": report}
    finally:
        with contextlib.suppress(OSError):
            out.unlink()
        for wt in made:
            _git("worktree", "remove", "--force", str(wt), check=False)


def _mu_e2e_failures(res: dict) -> list[dict]:
    """Cases that did not pass, plus a 'harness' row for a run that failed
    without naming one. Blocked lookups (net_violations) are the DNS guard
    working, not a failure: this harness sends nothing a guard did not catch."""
    rep = res.get("report") or {}
    bad = [c for c in rep.get("cases") or [] if c.get("status") not in E2E_PASSING]
    if not bad and (res.get("rc") or not rep.get("ok")):
        bad.append({"name": "harness", "status": "FAIL",
                    "detail": rep.get("error") or f"rc {res.get('rc')}",
                    "evidence": {"tail": (res.get("tail") or "")[-600:]}})
    return bad


def _check_mu_e2e(candidate: str) -> str:
    """REFUSE when the candidate fails a multi-user case the deploy commit
    passes. Returns the note for the audit row, the card and the history."""
    val, var = _mu_e2e_setting()
    if val == "0":
        note = (f"multi-user e2e OVERRIDDEN ({var}=0): NOT run on {candidate[:12]}")
        _audit("mu_e2e_overridden", candidate=candidate[:12], var=var, detail=note)
        print(f"[promote] !!! {note}", file=sys.stderr)
        return note
    res = _mu_e2e_run(candidate, "mu-e2e-candidate")
    if res.get("stubbed"):
        return "multi-user e2e stubbed under pytest"
    why = _e2e_unavailable(res)
    if why:
        _audit("mu_e2e_unavailable", candidate=candidate[:12], reason=why[:300])
        raise PromotionRefused(
            f"multi-user e2e could not run on {candidate[:12]}: {why}\n"
            "It is a required gate; it is never skipped silently. Fix the box "
            "(Playwright Chromium, a built SPA), or override deliberately with "
            "NEO_PROMOTE_MU_E2E=0 (recorded on the card and in history).",
            environmental=True)
    rep = res.get("report") or {}
    cases = rep.get("cases") or []
    bad = _mu_e2e_failures(res)
    if not bad:
        note = (f"multi-user e2e {len(cases)}/{len(cases)} passed in "
                f"{rep.get('seconds', '?')}s")
        _audit("mu_e2e_passed", candidate=candidate[:12], detail=note)
        return note
    baseline = _git("rev-parse", "--verify", "--quiet", f"origin/{DEPLOY_BRANCH}",
                    check=False)
    base_bad_names: set[str] | None = None
    base_note = ""
    if baseline and baseline != candidate:
        base = _mu_e2e_run(baseline, "mu-e2e-deploy", harness_from=candidate)
        base_why = _e2e_unavailable(base)
        if base_why:
            base_note = f"\nDeploy commit {baseline[:12]} could not be measured: {base_why}"
        else:
            base_bad_names = {str(c.get("name")) for c in _mu_e2e_failures(base)}
    new = [c for c in bad
           if base_bad_names is None or str(c.get("name")) not in base_bad_names]
    old = [c for c in bad if c not in new]
    if new:
        lines = []
        for c in new:
            ev = json.dumps(c.get("evidence") or {}, default=str)[:500]
            lines.append(f"  {c.get('name')}: {c.get('status')} "
                         f"{(c.get('detail') or '')[:300]}\n    evidence: {ev}")
        names = ", ".join(str(c.get("name")) for c in new)
        if base_bad_names is not None:
            base_note += (f"\nDeploy commit {baseline[:12]} passes these: this "
                          "branch introduced the failure.")
        _audit("mu_e2e_failed", candidate=candidate[:12], cases=names,
               reason=f"{names}{base_note}"[:400])
        raise PromotionRefused(
            f"multi-user e2e FAILED on {candidate[:12]}: {names}\n"
            + "\n".join(lines) + base_note)
    names = ", ".join(str(c.get("name")) for c in old)
    passed = len(cases) - len(old)
    note = (f"multi-user e2e {passed}/{len(cases)} passed; already failing on the "
            f"deploy commit {baseline[:12]} (not caused by this branch): {names}")
    _audit("mu_e2e_known_failures", candidate=candidate[:12], cases=names, detail=note[:400])
    return note


def _post_ship_live_check(landed: str) -> str:
    """REPORT ONLY, never a rollback: after a healthy restart, one email and
    one Slack round trip through the code the box now runs (the deploy
    checkout itself, its own venvs and claude), outbound captured. A
    failure tells the super admins.

    Why not a turn against the LIVE services: the engine holds no credential
    that can author a turn without minting a real requester's token, and a
    live reply lands in a real person's thread or inbox. The harness over
    the deployed tree is the closest loopback that sends nothing."""
    val, var = _e2e_setting()
    if val == "0":
        return f"post-ship e2e skipped ({var}=0)"
    try:
        res = _e2e_run(landed, "e2e-postship", tree=REPO, cases="E1,S1")
    except Exception as e:  # noqa: BLE001 — report only
        res = {"rc": 1, "tail": str(e), "report": {"ok": False, "error": str(e)}}
    if res.get("stubbed"):
        return "post-ship e2e stubbed under pytest"
    why = _e2e_unavailable(res)
    bad = [] if why else _e2e_failures(res)
    if not why and not bad:
        _audit("postship_e2e_passed", sha=landed[:12])
        return "post-ship e2e E1,S1 passed"
    text = (f"Shipped {landed[:12]} is healthy by /healthz, but the post-ship "
            "channel round trip "
            + (f"could not run: {why}" if why else
               "FAILED: " + "; ".join(f"{c.get('name')}: {(c.get('detail') or '')[:160]}"
                                      for c in bad))
            + ". Nothing was rolled back.")
    _audit("postship_e2e_failed", sha=landed[:12], detail=text[:300])
    try:
        _repo_importable()
        from neo.core import storage  # noqa: WPS433
        from neo.core import notify_user  # noqa: WPS433
        store = storage.Store.system(_state_db(), reason="promotion engine")
        with _service_env():
            for who in _super_admins():
                try:
                    notify_user.notify_ops_alert(store, to_email=who,
                                                 cause="postship_e2e", text=text)
                except Exception as e:  # noqa: BLE001 — try the next admin
                    _audit("postship_e2e_notify_failed", approver=who,
                           error=str(e)[:120])
    except Exception as e:  # noqa: BLE001 — report only
        _audit("postship_e2e_notify_failed", error=str(e)[:160])
    return "post-ship e2e FAILED (super admins notified)"


E2E_WAITS_NOTE = ("e2e with real Claude not run yet: it needs the Claude key, which "
                  "a change gets only once it is approved. It runs before the "
                  "change ships, and a failure stops the ship")


def _with_e2e(test_note: str, candidate: str, already_gated: bool,
              *, approved: bool = True) -> str:
    """The suites' note plus the e2e gate's. ``--skip-tests`` skips the
    SUITES only: the e2e's one override is NEO_PROMOTE_E2E=0. A batch member
    was already e2e-gated as part of the combined candidate.

    The channel e2e runs the change's own code WITH the real Claude key, so it
    waits until a super admin approved the change (``approved``). A preview of
    an unapproved change says so; the ship runs it, and refuses on a failure,
    before anything moves."""
    global _LAST_E2E_NOTE
    if _packaged():          # _check_tests already booted the candidate
        _LAST_E2E_NOTE = None
        return test_note
    if already_gated:
        _LAST_E2E_NOTE = "e2e: gated on the combined candidate"
    else:
        if approved or _e2e_setting()[0] == "0":
            _LAST_E2E_NOTE = _check_e2e(candidate)
        else:
            _LAST_E2E_NOTE = E2E_WAITS_NOTE
            _audit("e2e_waits_for_approval", candidate=candidate[:12])
        # The multi-user gate rides the same step and override
        # rules: --skip-tests does not skip it either.
        _LAST_E2E_NOTE = f"{_LAST_E2E_NOTE}; {_check_mu_e2e(candidate)}"
    return f"{test_note}; {_LAST_E2E_NOTE}"


# What the last gate said about the e2e, for the approval card (an override
# must be visible where the approver taps, not only in the audit log).
_LAST_E2E_NOTE: str | None = None


def _check_tests(candidate: str) -> str:
    if _packaged():
        with _pkg_refusals():
            return _pkg().gate(REPO, _git_repo(), _git("rev-parse", f"origin/{DEPLOY_BRANCH}"),
                               candidate, str(_paths().venv_python()))
    baseline_sha = _git("rev-parse", f"origin/{DEPLOY_BRANCH}")
    # RISK-TIERED: what kind of change is this, and which legs does it gate?
    cls, legs, files = change_class_of(candidate, baseline_sha)
    global _LAST_GATE_CLASS
    _LAST_GATE_CLASS = cls
    # "Full" = every PYTHON suite ran: that is what the measurement cache and
    # the next baseline hold (the spa leg is CI's; its ids never seed them).
    full_gate = set(PY_LEGS) <= set(legs)
    _audit("gate_tiered", candidate=candidate[:12], change_class=cls,
           legs=list(legs), files=len(files), full=full_gate)
    if not legs:
        # docs-only: shape, provenance and Authorized-By were checked by the
        # caller; there is no suite a prose change can break.
        print(f"[promote] {cls}-only change ({len(files)} file(s)): no suite "
              "gated", file=sys.stderr)
        global _LAST_CANDIDATE_MEASUREMENT
        _LAST_CANDIDATE_MEASUREMENT = None
        return f"{cls}-only change: no suites gated"
    base_all = {_canon_id(t) for t in _baseline_failures(baseline_sha)}
    # The baseline is always measured in full (it is the deploy head, shared
    # by every gate); compare only the ids of the legs this gate ran, or a
    # known baseline failure in an un-run suite would read as "fixed".
    base = {t for t in base_all if _suite_of_any(t) in legs}
    # A leg a full gate did not run (only spa can be: PY_LEGS all ran) is
    # one whose files the branch did not touch, so its result is the
    # baseline's. The cached/seeded measurement carries those ids forward,
    # or a later spa gate reading this sha as its baseline would see a
    # pre-existing spa failure as new.
    inherited = ({t for t in base_all if _suite_of_any(t) not in legs}
                 if full_gate else set())
    # THE CANDIDATE MEASUREMENT IS CACHED BY SHA, exactly like the baseline:
    # a green --check followed by the tap's ship run used to measure the SAME
    # commit twice, back to back — the second ~20-minute run re-proving what
    # the first had proved a minute earlier. The approval
    # is pinned to the exact sha, so a sha-keyed cache cannot ship anything
    # the check did not see; a catch-up merge makes a new sha and misses.
    cached = _baseline_cache_read(candidate)
    if cached is not None:
        _audit("candidate_cache_hit", candidate=candidate[:12])
    elif (tree_hit := _cache_read_by_tree(candidate)) is not None:
        cached, donor = tree_hit
        _audit("candidate_cache_tree_hit", candidate=candidate[:12],
               donor=donor[:12])
        print(f"[promote] candidate {candidate[:12]} has the same git tree "
              f"as already-measured {donor[:12]} — reusing that measurement "
              "instead of re-running the suites", file=sys.stderr)
        if full_gate:
            # Write-through by sha with a fresh TTL, so --finish-pending and
            # the post-ship baseline seeding find this sha without the scan.
            _baseline_cache_write(candidate, cached)
    if cached is not None:
        cand = {_canon_id(t) for t in cached if _suite_of_any(t) in legs}
    else:
        # WAIT ONLY ON THE LEGS THIS GATE RUNS, full gate or not. The full
        # gate used to pass no suites, which on GitHub means EVERY configured
        # context (neo-gate/spa too) for a change that never touched
        # mocks-echo (diag). Locally it is the same run either
        # way: SUITES are exactly PY_LEGS and spa has no local runner.
        cand = _failures_at(candidate, "candidate", suites=legs)
        # Only a FULL measurement may be cached or seed the next baseline:
        # a partial one would claim the un-run suites have zero failures.
        if full_gate:
            _baseline_cache_write(candidate, cand | inherited)
    # ONE GRANULARITY PER LEG before the id diff: a red GitHub
    # leg is per-test ids when CI published its failure list, else the
    # suite-level id. Mixed sides are re-fetched once, then refused.
    coarse_legs: list[str] = []
    if any(t.startswith("github:") for t in base | cand):
        base, cand, coarse_legs, refreshed = _reconcile_github_granularity(
            candidate, baseline_sha, base, cand, legs)
        if "baseline" in refreshed:
            base_all = {t for t in base_all if _suite_of_any(t) not in legs} | base
            _baseline_cache_write(baseline_sha, base_all)
        if "candidate" in refreshed and full_gate:
            _baseline_cache_write(candidate, cand | inherited)
        # IDS, NOT COUNTS. A count-equal run can hide a swap — one test newly
    # broken while a flake recovered reads "baseline 24 = candidate 24" and
    # ships the breakage. Only an id that fails on the candidate and passed
    # on the baseline refuses; a candidate that FIXES failures still passes.
    suspect = sorted(cand - base)
    unconfirmed: list[str] = []
    # What this run would hand the NEXT gate as its baseline if it ships.
    # Starts as the raw measurement and loses anything the confirmation pass
    # disproves, exactly like the cached copy.
    cacheable = set(cand) | inherited
    if suspect:
        new, unreproducible, also_base = _confirm_new_failures(
            candidate, baseline_sha, suspect)
        unconfirmed = unreproducible + also_base
        if unreproducible:
            # The cached candidate measurement contains a failure the
            # confirmation pass just disproved — rewrite it, or the ship
            # run's cache hit replays the whole suspicion.
            cacheable = (cand | inherited) - set(unreproducible)
            if full_gate:
                _baseline_cache_write(candidate, cacheable)
        if unconfirmed:
            _audit("new_failures_unconfirmed", candidate=candidate[:12],
                   baseline=baseline_sha[:12],
                   unreproducible=unreproducible, also_at_baseline=also_base)
            for tid in unreproducible:
                print(f"[promote] {tid}: failed in the suite run but PASSES "
                      "when re-run on this branch — not attributing it to "
                      "the branch", file=sys.stderr)
            for tid in also_base:
                print(f"[promote] {tid}: fails at {baseline_sha[:12]} too — "
                      "pre-existing, and the cached baseline that said "
                      "otherwise has been dropped", file=sys.stderr)
    else:
        new = []
    # Remembered even on the refusing path: this engine may be asked to ship
    # the same sha later, and a refusal here is about the branch, not about
    # what the measurement was. _seed_baseline_from_shipped only ever reads
    # it for a sha that actually landed.
    _LAST_CANDIDATE_MEASUREMENT = (candidate, cacheable) if full_gate else None
    if _auth_outage_seen:
        # Regardless of whether this run refuses: an auth outage anywhere in
        # the suites means a human owes the box a re-auth, and silence is how
        # the outage ran through six refusals unexplained.
        _notify_auth_outage_once()
    cure = ("\n\nENVIRONMENT OUTAGE detected during this run: the live-SDK "
            "tests could not authenticate. This is the box's Claude auth, "
            "not this branch — run `claude setup-token` (or restore "
            "ANTHROPIC_API_KEY in the instance env file), then re-run the check. "
            "The super admins have been notified."
            if _auth_outage_seen else "")
    if new:
        by_suite: dict[str, list[str]] = {}
        for tid in new:
            by_suite.setdefault(_suite_of(tid), []).append(tid)
        # The FULL list goes on the audit record here, at the moment of
        # measurement — the "refused" event callers write truncates its
        # reason, and a refusal that cannot name itself is the incident
        # this exists for (the proc-scan flake).
        _audit("new_test_failures", candidate=candidate[:12],
               baseline=baseline_sha[:12], count=len(new),
               baseline_failing=len(base), candidate_failing=len(cand),
               new_failures=by_suite, change_class=cls)
        _autonomy_record(cls, "test_refusal", f"{len(new)} new failure(s) at {candidate[:12]}")
        shown = new[:REFUSAL_NAMED_CAP]
        more = len(new) - len(shown)
        raise PromotionRefused(
            f"{len(new)} test(s) fail on this branch that pass on "
            f"{DEPLOY_BRANCH} (baseline {len(base)} failing, candidate "
            f"{len(cand)}), and fail again when re-run:\n  "
            + "\n  ".join(shown)
            + (f"\n  … +{more} more (full list in the audit record and on "
               "the approval card)" if more else "")
            + cure,
            new_failures=by_suite)
    fixed = sorted(base - cand)
    return (f"no new failures (baseline {len(base)}, candidate {len(cand)}"
            + (f", fixes {len(fixed)}" if fixed else "")
            + (f", {len(unconfirmed)} unconfirmed" if unconfirmed else "")
            + f"; {cls} change, gated: {', '.join(legs)})"
            + (f" [red on both sides, compared at suite level only — no "
               f"per-test list from CI: {', '.join(coarse_legs)}]"
               if coarse_legs else ""))


def _suite_of_any(test_id: str) -> str:
    """``_suite_of`` that also reads the GitHub gate's ids
    (``github:neo-gate/<leg>`` -> leg)."""
    if test_id.startswith("github:neo-gate/"):
        return test_id[len("github:neo-gate/"):]
    return _suite_of(test_id)


# --- health + restart ---------------------------------------------------------

# The SPA is built, not served from source: the web root holds a compiled
# bundle. A promotion that merges web/ changes and restarts the services
# therefore changes NOTHING a user can see until someone runs vite + rsync by
# hand. That step was prose in CLAUDE.md, and prose got skipped twice in one
# week (a voice fix "shipped" and stayed invisible for two rounds,
# then shipped again and stayed invisible again). So the promotion does it.
SPA_DIR = REPO / "web"
SPA_DEST = Path(_env_get("NEO_SPA_DEST", str(_paths().web_root())))
# Before the Echo -> Neo rename the SPA lived at mocks-echo/. Its node_modules
# is untracked, so the checkout that lands the rename leaves it behind there.
LEGACY_SPA_DIR = REPO / "mocks-echo"


def _adopt_legacy_node_modules() -> None:
    """Move mocks-echo/node_modules into web/ once, when web/ has none.
    Never raises: a missing node_modules just means vite fails loudly."""
    old, new = LEGACY_SPA_DIR / "node_modules", SPA_DIR / "node_modules"
    try:
        if old.is_dir() and not new.exists():
            old.rename(new)
    except OSError:
        pass


def _spa_changed(prev: str, landed: str) -> bool:
    """Did this promotion touch the web app's source?"""
    try:
        files = _git("diff", "--name-only", f"{prev}..{landed}").split()
    except Exception:  # noqa: BLE001 — a diff failure must not block a deploy
        return False
    return any(f.startswith(("web/", "mocks-echo/")) for f in files)


def _follow_desktop(landed: str, by: str = "") -> str:
    """After a HEALTHY promotion: move this server's served desktop app to the
    one that just shipped, when its version is newer.
    Without this a desktop update reaches the Macs only after a manual sync.
    Runs the LANDED tree's neo.release.desktop_local in a
    subprocess, which queues a detached build and returns at once. Returns a
    one-line note; never raises, never fails or rolls back a promotion."""
    try:
        r = subprocess.run(
            [sys.executable, "-m", "neo.release.desktop_local", "follow", landed, by],
            cwd=str(REPO), capture_output=True, text=True, timeout=120,
            env={**os.environ, "PYTHONPATH": str(REPO)})
        out = json.loads((r.stdout or "").strip().splitlines()[-1])
    except Exception as e:  # noqa: BLE001
        _audit("desktop_follow_failed", sha=landed[:12], error=str(e)[:200])
        return f"desktop app: could not check ({type(e).__name__})"
    _audit("desktop_follow", sha=landed[:12], **{k: str(v)[:120] for k, v in out.items()})
    st = out.get("state")
    if st == "queued":
        return f"desktop app {out.get('served')} -> {out.get('to')} building"
    if st == "already_running":
        return "desktop app: an update is already running"
    if st == "failed":
        return f"desktop app update NOT started: {out.get('error', '')[:160]}"
    return "no desktop change"


def _background_preexec():
    """detach.py's background-priority preexec, loaded from THIS tree by
    path; None (normal priority) if unavailable, never an error."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_neo_promote_detach_prio", Path(__file__).resolve().with_name("detach.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.low_priority_preexec()
    except Exception:  # noqa: BLE001
        return None


def _rebuild_spa(prev: str, landed: str) -> str:
    """Rebuild + deploy the SPA when this promotion changed it.

    Returns a one-line note for the promotion record. NON-FATAL by design: the
    backend has already fast-forwarded and is about to be health-gated, and
    failing the whole promotion over a frontend build would roll back working
    server code. A failure is loud in the record and the shipped broadcast
    instead of silent — silence is the bug this exists to fix.
    """
    if not _spa_changed(prev, landed):
        return "no SPA change"
    if not (SPA_DIR / "package.json").exists():
        return "SPA changed but web/ is not on this box — NOT rebuilt"
    _adopt_legacy_node_modules()
    # Plain `vite build`: node 20 on prod cannot load vite.config.ts natively,
    # so npx resolves the local binary rather than running the TS config path.
    steps = [
        (["npx", "vite", "build"], SPA_DIR),
        (["rsync", "-a", f"{SPA_DIR}/dist/", f"{SPA_DEST}/"], REPO),
    ]
    for cmd, cwd in steps:
        # The build is background work on the serving box: nice +N / ionice
        # be/7 (NEO_DETACH_NICE). The rsync stays normal priority.
        kw = {}
        if cmd[:2] == ["npx", "vite"]:
            pre = _background_preexec()
            if pre is not None:
                kw["preexec_fn"] = pre
        r = subprocess.run(cmd, cwd=str(cwd), capture_output=True,
                           text=True, timeout=600, **kw)
        if r.returncode != 0:
            tail = ((r.stderr or r.stdout) or "").strip()[-400:]
            note = f"SPA REBUILD FAILED at `{' '.join(cmd)}`: {tail}"
            print(f"[promote] {note}", file=sys.stderr)
            return note
    print(f"[promote] SPA rebuilt and deployed to {SPA_DEST}", file=sys.stderr)
    return f"SPA rebuilt -> {SPA_DEST}"


def _my_host_unit() -> str | None:
    """The neo-* service whose cgroup THIS process lives in, if any.

    A promotion launched from a Neo turn is a descendant of neo-sessions
    (web/email) or neo-slack (Slack). `systemctl restart` of that unit kills the
    whole cgroup — ENGINE INCLUDED, mid-promotion. Once, the engine
    merged, restarted the sessions unit, and died with it: the Slack bridge never
    restarted, origin was never pushed, the approval row stayed open and the
    lock stayed held by a dead pid. Knowing our host unit lets the restart
    order put it LAST and lets a finish plan cover what comes after.
    """
    try:
        text = Path("/proc/self/cgroup").read_text()
    except OSError:
        return None
    m = re.search(r"\b(neo-[\w-]*)\.service\b", text)
    return f"{m.group(1)}" if m else None


# The finish plan of the promotion currently restarting services, if any.
# _restart() keeps its units_remaining current on disk after every unit, so a
# restart that kills the engine leaves an exact record of what is left. A
# module global (not a parameter) so the many tests that stub _restart() with
# a plain lambda keep working — they bypass plan upkeep, which is fine: the
# plan is written before the restarts and cleared after.
_FINISH_PLAN_ACTIVE: dict | None = None

# Scoped restarts: iterating on the UI must not keep restarting
# workers and threads. The three layers are already
# separate units — the SPA is a static bundle behind nginx, neo-web is the
# client API, neo-sessions/neo-slack are the thread runtime — but every promotion
# restarted ALL of SERVICES regardless of what changed, so a pure UI ship cut
# every in-flight turn. The diff that just landed names which units can be
# running the changed code; the rest are left alone. Fail-closed: an
# unreadable diff, an empty diff, or any plain runtime-code file means the
# full set, exactly as before.
#
# Set before each _restart() call and CONSUMED by it (read-once, then reset
# to None), so a stubbed-out _restart in tests never leaks one promotion's
# scope into the next. None means "all of SERVICES" — the older
# behavior and the default for every caller that does not set it.
_RESTART_UNITS: list[str] | None = None

# What the LAST _restart() call actually reached, and whether the next call
# should press on past a failing unit. Both exist for the restart-refusal
# rollback: the deploy branch had already
# fast-forwarded when `sudo systemctl restart neo-web` was refused, two units
# were already serving the new code and one was not, and nothing rolled back.
# _RESTART_TOUCHED lists every unit a restart was ISSUED for (succeeded or
# not — a failed start can still have loaded the new code), so the rollback
# reloads exactly those. _RESTART_LENIENT (consumed, like _RESTART_UNITS)
# makes the ROLLBACK pass record a failing unit instead of raising: the same
# refusal hitting again mid-rollback must not strand the units after it.
_RESTART_TOUCHED: list[str] = []
_RESTART_LENIENT: bool = False
_RESTART_ERRORS: list[str] = []


def _units_for_change(prev: str, landed: str) -> tuple[list[str], str]:
    """Which of SERVICES must restart to serve ``prev..landed``.

    Reuses the gate's per-file classifier: docs, tests and web/ (the
    SPA — rebuilt and rsynced by _rebuild_spa, served by nginx, imported by
    nothing long-running) need NO unit. neo/web/static/** also needs NO unit:
    the promotion's merge updates the deployed tree in place and every
    serving path reads it off disk per request — StaticFiles(directory=...)
    in neo/web/app.py, the /sw.js route (read_bytes per call) and
    legacy_static (resolves per call). Nothing under neo/web/static/ is a
    Python module or read at import time; a module that starts caching one
    of these files at startup must move this prefix back to a restart.
    Anything else — runtime python, config, a mix — keeps the full set:
    route modules are lazily imported all over the session worker, so no
    finer split is safe.
    """
    try:
        files = [f for f in _git("diff", "--name-only", f"{prev}..{landed}")
                 .split("\n") if f.strip()]
    except Exception:  # noqa: BLE001 — fail closed
        return list(SERVICES), "diff unreadable; restarting every unit"
    if not files:
        return list(SERVICES), "empty diff; restarting every unit"
    for f in files:
        p = f.strip().lstrip("./")
        cls = _class_of_file(p)
        if cls in ("docs", "tests", "spa"):
            continue
        if cls == "code" and p.startswith("neo/web/static/"):
            continue
        return list(SERVICES), f"{p} is runtime code; restarting every unit"
    return [], ("no running unit loads this change into memory; no restarts "
                "(threads and workers untouched)")


# How long `systemctl restart` may take per unit. neo-sessions drains its
# in-flight turns first (neo/web/session_worker.py DRAIN_SECS, the unit's
# TimeoutStopSec above it), so its restart legitimately runs minutes; the
# old flat 180 s would have killed the engine mid-drain and left the finish
# plan to pick up the pieces.
SESSION_DRAIN_SECS = float(_env_get("NEO_SESSION_DRAIN_SECS", "300"))
RESTART_TIMEOUT_SECS = 180


def _restart_timeout(unit: str) -> float:
    if unit == _unit("sessions"):
        return SESSION_DRAIN_SECS + 120
    return float(RESTART_TIMEOUT_SECS)


# --- zero-downtime web cutover ------------------------------------
# Every promotion cost a 502 burst (14-47 per ship, ~every 45
# min). The journal showed why: on SIGTERM uvicorn closes its listener FIRST,
# then drains long-polls and websockets (up to 23 s), and only after the old
# process exits does systemd start the new one (~2 s more). nginx had one
# upstream, so that whole 3-25 s window was "connection refused" -> 502.
#
# Blue/green, without an nginx reload per promotion: nginx proxies to the
# `neo_web` upstream (primary :8443, standby :8444 as `backup`). Before the
# web unit restarts, the standby unit starts on the NEW code and proves
# /healthz; while the primary drains and boots, its refused connects fail
# over to the standby inside the same request; once the primary answers
# /healthz again the standby is stopped. Needs the one-time root install
# (tools/install_web_standby.sh). Until it has run — or whenever any step
# here is unsure — this falls back to the plain restart, exactly as before.
CUTOVER_HEALTH_SECS = float(_env_get("NEO_CUTOVER_HEALTH_SECS", "90"))
CUTOVER_POLL_SECS = 0.25


def _unit_port(unit: str) -> str | None:
    """VULCAN_PORT as the unit's own ExecStart/Environment set it."""
    try:
        show = subprocess.run(
            ["systemctl", "show", unit, "-p", "Environment", "-p", "ExecStart",
             "--no-pager"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    ports = re.findall(r"\bVULCAN_PORT=(\d+)", show or "")
    return ports[-1] if ports else None


def _web_cutover_plan(unit: str) -> tuple[dict | None, str]:
    """(plan, why). A plan only when ``unit`` is the web app AND the standby
    unit is installed AND nginx's neo_web upstream routes to the standby's
    port. Anything missing -> (None, reason) and the caller restarts plainly."""
    mod = _units()
    if mod.role_of(unit) != "web":
        return None, "not the web unit"
    mode = str(_env_get("NEO_WEB_CUTOVER", "auto")).strip().lower()
    if mode in ("0", "off", "false", "no"):
        return None, "NEO_WEB_CUTOVER=0"
    if os.environ.get("PYTEST_CURRENT_TEST") and mode not in ("1", "on", "true", "yes"):
        # Every older test stubs subprocess.run to succeed for ANY argv, which
        # would read as "standby installed" — keep them on the plain path.
        return None, "under pytest"
    # Named the way the web unit is (neo-web -> neo-web-standby):
    # install_web_standby.sh renders it that way.
    standby = mod.unit("web-standby")
    try:
        probe = subprocess.run(["systemctl", "cat", standby],
                               capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        return None, f"could not probe {standby}: {e}"
    if probe.returncode != 0:
        return None, f"{standby} not installed (run tools/install_web_standby.sh)"
    port = _unit_port(standby) or str(mod.WEB_STANDBY_PORT)
    conf = mod.WEB_UPSTREAM_CONF
    try:
        text = conf.read_text()
    except OSError:
        return None, f"{conf} missing: nginx has no standby to fail over to"
    if mod.WEB_UPSTREAM_NAME not in text or not re.search(rf":{port}\b", text):
        return None, f"{conf} does not route {mod.WEB_UPSTREAM_NAME} to :{port}"
    host = os.environ.get("VULCAN_HOST", "127.0.0.1")
    return {"standby": standby,
            "standby_health": f"http://{host}:{port}/healthz"}, "ready"


def _probe_ok(url: str, timeout: float = 2.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return bool(json.loads(r.read() or b"{}").get("ok"))
    except Exception:  # noqa: BLE001 — not up yet is the common case
        return False


def _wait_ok(url: str, secs: float) -> float | None:
    """Seconds until ``url`` said ok, or None on timeout."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < secs:
        if _probe_ok(url):
            return round(time.monotonic() - t0, 2)
        time.sleep(CUTOVER_POLL_SECS)
    return None


def _cutover_standby_up(plan: dict) -> bool:
    """Start the standby on the code now on disk and wait for its /healthz.
    False (standby stopped again) means: restart the web unit plainly."""
    standby = plan["standby"]
    t0 = time.monotonic()
    try:
        r = subprocess.run(["sudo", "-n", "systemctl", "restart", standby],
                           capture_output=True, text=True, timeout=RESTART_TIMEOUT_SECS)
    except subprocess.TimeoutExpired:
        r = None
    if r is None or r.returncode != 0:
        why = "timed out" if r is None else (r.stderr or r.stdout).strip()[:200]
        print(f"[promote] cutover: could not start {standby} ({why}) — "
              "plain restart", file=sys.stderr)
        _audit("web_cutover_skipped", standby=standby, reason=f"start: {why}")
        return False
    up = _wait_ok(plan["standby_health"], CUTOVER_HEALTH_SECS)
    if up is None:
        print(f"[promote] cutover: {standby} never answered "
              f"{plan['standby_health']} — plain restart", file=sys.stderr)
        _audit("web_cutover_skipped", standby=standby, reason="standby unhealthy")
        _cutover_standby_down(plan, force=True)
        return False
    plan["standby_ready_secs"] = round(time.monotonic() - t0, 2)
    print(f"[promote] cutover: {standby} serving the new code "
          f"({plan['standby_ready_secs']}s) — restarting the primary behind it",
          file=sys.stderr)
    return True


def _cutover_standby_down(plan: dict, *, force: bool = False) -> None:
    """Once the primary answers /healthz, stop the standby. If the primary
    does NOT come back, the standby is LEFT SERVING (the health gate after
    this rolls back, and that rollback's own cutover replaces it) — stopping
    it then would turn a bad ship into an outage."""
    standby = plan["standby"]
    if not force:
        back = _wait_ok(HEALTH_URL, CUTOVER_HEALTH_SECS)
        if back is None:
            print(f"[promote] cutover: primary not healthy at {HEALTH_URL}; "
                  f"leaving {standby} serving", file=sys.stderr)
            _audit("web_cutover_held", standby=standby)
            return
        plan["primary_ready_secs"] = back
    try:
        subprocess.run(["sudo", "-n", "systemctl", "stop", standby],
                       capture_output=True, text=True, timeout=RESTART_TIMEOUT_SECS)
    except subprocess.TimeoutExpired:
        print(f"[promote] cutover: stopping {standby} timed out", file=sys.stderr)
    if not force:
        _audit("web_cutover", standby=standby,
               standby_ready_secs=plan.get("standby_ready_secs"),
               primary_ready_secs=plan.get("primary_ready_secs"))


def _restart() -> None:
    """Restart the scoped units (web app first). A unit that is not
    installed on this box is skipped, not fatal — staging has no Slack
    bridge; a unit that IS installed and will not come back is a refusal.

    The scope is _RESTART_UNITS when a caller set one (consumed here), else
    all of SERVICES. The unit THIS process runs inside is moved LAST:
    restarting it kills the engine with it, so everything that can be
    restarted while we are still alive happens first."""
    global _RESTART_UNITS, _RESTART_LENIENT
    scoped = _RESTART_UNITS
    _RESTART_UNITS = None
    lenient = _RESTART_LENIENT
    _RESTART_LENIENT = False
    _RESTART_TOUCHED.clear()
    _RESTART_ERRORS.clear()
    if scoped is not None and not scoped:
        print("[promote] change touches no running unit — no restarts",
              file=sys.stderr)
        return
    ordered = list(SERVICES if scoped is None else scoped)
    host = _my_host_unit()
    if host in ordered:
        ordered.remove(host)
        ordered.append(host)
        print(f"[promote] this engine runs inside {host} — restarting it "
              "last; a finish plan covers the rest if that kills us",
              file=sys.stderr)
    for unit in ordered:
        probe = subprocess.run(["systemctl", "cat", unit],
                               capture_output=True, text=True, timeout=30)
        if probe.returncode != 0:
            print(f"[promote] no unit {unit} on this box — skipped", file=sys.stderr)
            continue
        cutover, why_not = _web_cutover_plan(unit)
        if cutover is not None and not _cutover_standby_up(cutover):
            cutover = None
        elif cutover is None and why_not != "not the web unit":
            print(f"[promote] {unit}: plain restart ({why_not})", file=sys.stderr)
        t0 = time.monotonic()
        _RESTART_TOUCHED.append(unit)
        try:
            r = subprocess.run(["sudo", "-n", "systemctl", "restart", unit],
                               capture_output=True, text=True,
                               timeout=_restart_timeout(unit))
        except subprocess.TimeoutExpired:
            why = f"could not restart {unit}: timed out after {_restart_timeout(unit):.0f}s"
            if lenient:
                _RESTART_ERRORS.append(why)
                continue
            raise PromotionRefused(why) from None
        waited = round(time.monotonic() - t0, 1)
        if r.returncode != 0:
            why = f"could not restart {unit}: {(r.stderr or r.stdout).strip()}"
            if lenient:
                _RESTART_ERRORS.append(why)
                continue
            raise PromotionRefused(why)
        state = subprocess.run(["systemctl", "is-active", unit],
                               capture_output=True, text=True, timeout=30)
        if state.stdout.strip() not in ("active", "activating"):
            why = f"{unit} did not come back after restart: {state.stdout.strip()!r}"
            if lenient:
                _RESTART_ERRORS.append(why)
                continue
            raise PromotionRefused(why)
        # The drain is the point: say how long the stop took, every time.
        _audit("restart_waited", unit=unit, seconds=waited)
        if cutover is not None:
            _cutover_standby_down(cutover)
        if _FINISH_PLAN_ACTIVE is not None:
            _FINISH_PLAN_ACTIVE["units_remaining"] = [
                u for u in _FINISH_PLAN_ACTIVE["units_remaining"] if u != unit]
            _finish_plan_write(_FINISH_PLAN_ACTIVE)


def _restart_or_refusal(units: list[str]) -> str | None:
    """Run the forward restart for ``units``; return None when every unit
    came back, else the refusal text. A refusal here happens AFTER the deploy
    branch moved, so the caller must roll back rather than re-raise: raising
    left prod half-shipped on (neo-sessions and neo-slack on the
    new code, neo-web refused by sudo and still on the old)."""
    global _RESTART_UNITS, _RESTART_LENIENT
    _RESTART_UNITS = list(units)
    _RESTART_LENIENT = False
    _RESTART_TOUCHED.clear()
    try:
        _restart()
    except PromotionRefused as e:
        return str(e)
    return None


def _rollback_restart(units: list[str]) -> list[str]:
    """Reload ``units`` onto the reset tree, pressing on past any unit that
    refuses again. Returns the per-unit failures (empty when all came back)."""
    global _RESTART_UNITS, _RESTART_LENIENT
    _RESTART_UNITS = list(units)
    _RESTART_LENIENT = True
    _RESTART_ERRORS.clear()
    try:
        _restart()
    finally:
        # _restart consumes it; this covers a stubbed or crashed _restart so
        # lenient mode can never leak into the next promotion's FORWARD pass.
        _RESTART_LENIENT = False
    return list(_RESTART_ERRORS)


FINISH_PLAN_PATH = Path(_env_get("NEO_PROMOTE_FINISH_PLAN",
                                       str(_promote_dir() / "finish.json")))
# How old a plan must be before --finish-pending will touch it: younger than
# this and the engine that wrote it is usually still alive and mid-restart.
FINISH_GRACE_SECS = int(_env_get("NEO_PROMOTE_FINISH_GRACE", "60"))


def _finish_plan_write(plan: dict) -> None:
    try:
        FINISH_PLAN_PATH.parent.mkdir(parents=True, exist_ok=True)
        FINISH_PLAN_PATH.write_text(json.dumps(plan))
    except OSError as e:
        # The plan is a parachute, not a gate — but say so if it won't open.
        print(f"[promote] could not write the finish plan: {e}", file=sys.stderr)


def _finish_plan_clear() -> None:
    with contextlib.suppress(OSError):
        FINISH_PLAN_PATH.unlink()


def _lock_pid_alive() -> bool:
    """Is the pid named in the promotion lock file still running?"""
    try:
        m = re.search(r"pid=(\d+)", LOCK_PATH.read_text())
        if not m:
            return False
        os.kill(int(m.group(1)), 0)
        return True
    except (OSError, ValueError):
        return False


def _promote_packaged(items: list[dict], prev: str) -> dict:
    """The back half on an INSTALLED Neo: hand the gated change(s) to the
    updater, which installs them in ONE switch and restarts everything, this
    process included. The approvals stay 'approved' meanwhile; ``finish_local``
    settles them, called by the updater and, if we outlive the restart, by us.

    ITEMS: {branch, sha, approval_id, approver}. Each becomes its own merge on
    top of the one before, so a later release can carry or drop it alone. One
    that clashes with, or breaks beside, those before it raises when it is the
    only one left and is otherwise returned under "refused"."""
    pkg, repo, data = _pkg(), _git_repo(), Path(_paths().data())
    tip, ready, refused, release = prev, [], [], None
    # A version combined with a newer release goes first: everything else in the
    # batch lands on that release too.
    over = {it["branch"]: pkg.combined_release(repo, prev, it["sha"]) for it in items}
    for it in sorted(items, key=lambda it: not over[it["branch"]]):
        branch, sha, who = it["branch"], it["sha"], it["approver"]
        title = _git("log", "-1", "--format=%s", "--no-merges", sha, check=False) or branch
        if over[branch]:
            if ready:
                refused.append((branch, PromotionRefused(
                    "another combined version is shipping in this batch", environmental=True)))
                continue
            title = f"Local changes combined with Neo {over[branch]}"
            tip = _git("rev-parse", f"refs/tags/vendor/{over[branch]}^{{commit}}")
        try:
            with _pkg_refusals():
                merged = pkg.merge_commit(
                    repo, tip, sha, f"{title}\n\nBranch: {branch}\nAuthorized-By: {who}\n"
                    + _agent_trailers(who), _requester_identity(who))
                if ready:
                    pkg.gate(_paths().home(), repo, prev, merged, sys.executable)
        except PromotionRefused as e:
            if len(items) == 1:
                raise
            refused.append((branch, e))
            if not ready:
                tip = prev
            continue
        if over[branch]:
            release = over[branch]
        _git("update-ref", f"refs/neo/shipping/{it['approval_id']}", merged)   # gc-safe
        ready.append({"id": it["approval_id"], "branch": branch, "sha": merged, "by": who})
        tip = merged
    if not ready:
        return {"ok": False, "shipped": [], "refused": refused}
    first, rest = ready[0], ready[1:]
    with _pkg_refusals():
        pkg.request(data, branch=first["branch"], sha=tip, by=first["by"],
                    approval_id=first["id"], also=rest, release=release)
        for it in ready:
            _audit("handed_to_updater", branch=it["branch"], sha=it["sha"][:12])
        for branch, e in refused:           # said now: we rarely outlive the switch
            _batch_refused(branch, e, None, "")
        _lifecycle_done()       # our own death is now part of the plan
        result = pkg.wait(data, first["id"], tip)
    finish_local(result)
    if not result.get("ok"):
        why = str(result.get("error") or "")
        raise PromotionRefused(
            f"ROLLED BACK: {why or 'Neo did not come up healthy'}" if result.get("rolled_back")
            else why or "the updater refused this change")
    return {"ok": True, "sha": tip, "restarted": True, "version": result.get("version"),
            "shipped": [it["branch"] for it in ready], "refused": refused}


def finish_local(result: dict) -> bool:
    """Record what the updater did with a local change. Runs in the NEW
    release after its health check (or in the old one after a rollback).
    Idempotent: the first caller to close the approval row reports it."""
    rid, sha = int(result["approval_id"]), str(result["sha"])
    data, pkg = _paths().data(), _pkg()
    items = [{"id": rid, "branch": str(result["branch"]), "sha": sha}]
    also = pkg.also(data, rid)
    if also:                 # the request names the tip; the first change is below it
        items[0]["sha"] = _git("rev-parse", "--verify", "--quiet",
                               f"refs/neo/shipping/{rid}", check=False) or sha
        items += also
    if result.get("ok"):
        pkg.landed(_git_repo(), sha)
        _git("fetch", "--quiet", "origin", check=False)
    mine = [_finish_one(it, result, together=len(items)) for it in items]
    pkg.clear_handoff(data, rid)
    return any(mine)


def _finish_one(item: dict, result: dict, *, together: int) -> bool:
    rid, branch, sha, ok = int(item["id"]), str(item["branch"]), str(item["sha"]), bool(result.get("ok"))
    status = ("promoted" if ok else "rolled_back" if result.get("rolled_back") else "refused")
    error = str(result.get("error") or "")
    prev = _git("rev-parse", "--verify", "--quiet", f"{sha}^1", check=False) or None
    detail = (f"installed as {result.get('version')}; healthy" if ok
              else error or "Neo did not come up healthy")
    if together > 1 and not ok:
        detail = f"shipped together with {together - 1} other change(s), all undone: {detail}"
    conn = _conn()
    try:
        cur = conn.execute(
            "UPDATE selfmod_promotions SET status = ?, detail = ?, prev_deploy_sha = ?,"
            " decided_at = ? WHERE id = ? AND branch = ? AND status = 'approved'",
            (status, detail[:2000], prev, int(time.time()), rid, branch))
        conn.commit()
        mine = cur.rowcount == 1
        row = conn.execute("SELECT approver FROM selfmod_promotions WHERE id = ?",
                           (rid,)).fetchone()
    finally:
        conn.close()
    _git("update-ref", "-d", f"refs/neo/shipping/{rid}", check=False)
    if not mine:
        return False
    approver = str((row or [""])[0] or "")
    commits = _git("rev-list", "--no-merges", f"{prev}..{sha}", check=False).splitlines() if prev else []
    if ok:
        with contextlib.suppress(Exception):   # a leftover branch is only untidy
            if _retire_shipped_branch(branch):
                _audit("branch_retired", branch=branch)
        _audit("promoted", branch=branch, sha=sha[:12], health=str(result.get("health") or "")[:200],
               version=str(result.get("version") or ""))
        _broadcast_shipped(branch, sha, commits, approver)
    elif status == "rolled_back":
        _audit("rolled_back", branch=branch, sha=sha[:12], reason=error[:300])
        _broadcast_shipped(branch, sha, commits, approver, rolled_back=True, detail=detail)
    else:
        _audit("refused", branch=branch, reason=error[:300])
    return True


def finish_pending() -> int:
    """Complete a promotion whose engine died after the merge (
    restarting its own host unit killed it; the Slack bridge stayed on old
    code, origin was never pushed, the approval row stayed open and the lock
    was held by a dead pid). Run by postdeploy_smoke.sh on every unit
    (re)start — the ExecStartPost process belongs to the NEW instance, so it
    always survives the restart that killed the engine. Idempotent; a no-op
    whenever there is nothing stranded."""
    if _packaged():
        return 0          # the updater calls --finish-local
    try:
        plan = json.loads(FINISH_PLAN_PATH.read_text())
    except (OSError, ValueError):
        return 0
    if time.time() - float(plan.get("ts") or 0) < FINISH_GRACE_SECS:
        return 0          # too fresh: the engine is likely alive, mid-restart
    if _lock_pid_alive():
        return 0          # a live engine owns this promotion; stay out
    if _git("rev-parse", "HEAD") != plan.get("sha"):
        _audit("finish_pending_stale", plan_sha=str(plan.get("sha"))[:12])
        _finish_plan_clear()
        return 0
    branch = plan["branch"]
    _audit("finish_pending_recovering", branch=branch,
           sha=str(plan["sha"])[:12],
           units_remaining=plan.get("units_remaining") or [])
    host = _my_host_unit()
    for unit in plan.get("units_remaining") or []:
        if unit == host:
            continue      # restarting our own host from here would recurse
        r = subprocess.run(["sudo", "-n", "systemctl", "restart", unit],
                           capture_output=True, text=True, timeout=_restart_timeout(unit))
        if r.returncode != 0:
            _audit("finish_pending_restart_failed", unit=unit,
                   error=(r.stderr or r.stdout).strip()[:160])
    ok, detail = _healthy()
    if not ok:
        # No auto-rollback from a recovery pass: the engine that could judge
        # a rollback is dead, and postdeploy_smoke's stance applies — loud,
        # never destructive. The plan stays for a human (or the next pass).
        _audit("finish_pending_unhealthy", branch=branch, health=detail[:200])
        return 1
    # Same seeding as the live path: the engine that measured this sha is
    # dead, but it wrote the measurement to the shared cache, and re-stamping
    # it under the sha that is now the deploy head starts the TTL here.
    with contextlib.suppress(Exception):
        _seed_baseline_from_shipped(str(plan["sha"]))
    _follow_desktop(str(plan["sha"]))
    _settle(int(plan["approval_id"]), "promoted",
            f"ff {str(plan['prev'])[:12]}..{str(plan['sha'])[:12]}; healthy; "
            f"{plan.get('test_note') or ''}; {plan.get('spa_note') or ''} "
            "(finish recovered after the engine died mid-restart)",
            plan["prev"])
    try:
        _git("push", "origin", f"{DEPLOY_BRANCH}:refs/heads/{DEPLOY_BRANCH}")
        _retire_shipped_branch(branch)
    except PromotionRefused as e:
        _audit("push_failed", branch=DEPLOY_BRANCH, error=str(e)[:200])
    for extra in plan.get("also_settle") or []:
        # A combined-batch plan finishes EVERY branch it fast-forwarded, not
        # just the one named above — otherwise a death mid-restart strands
        # the other N-1 approvals open forever, reading "shipping" in every
        # surface while their code is already live.
        with contextlib.suppress(Exception):
            _settle(int(extra["approval_id"]), "promoted",
                    f"ff ..{str(plan['sha'])[:12]}; healthy; "
                    f"{plan.get('test_note') or ''} (finish recovered after "
                    "the engine died mid-restart)", extra.get("prev"))
            _retire_shipped_branch(extra["branch"])
    if not _lock_pid_alive():
        with contextlib.suppress(OSError):
            LOCK_PATH.unlink()
    _finish_plan_clear()
    _audit("finish_pending_recovered", branch=branch, sha=str(plan["sha"])[:12])
    print(f"[promote] recovered the stranded finish of {branch} "
          f"@ {str(plan['sha'])[:12]}")
    return 0


def _healthy(timeout: int = HEALTH_TIMEOUT_SECS) -> tuple[bool, str]:
    """Poll /healthz until it says ok, or give up.

    A restart that returns 0 proves systemd started a process, not that Neo
    works — the outage had systemd reporting `active` for 3.5h
    while every request hung.
    """
    deadline = time.monotonic() + timeout
    last = "no response"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(HEALTH_URL, timeout=10) as r:
                body = json.loads(r.read() or b"{}")
            if body.get("ok"):
                return True, json.dumps(body)[:300]
            last = json.dumps(body)[:300]
        except Exception as e:  # noqa: BLE001 — not up yet is the common case
            last = f"{type(e).__name__}: {str(e)[:160]}"
        time.sleep(3)
    return False, last


# --- the promotion ------------------------------------------------------------

LOCK_PATH = Path(_env_get("NEO_PROMOTE_LOCK", str(_promote_dir() / "promote.lock")))
QUEUE_MAX_SECS = int(_env_get("NEO_PROMOTE_QUEUE_MAX", "1800"))
# HOW MANY TIMES PATIENCE MAY RENEW while the holder is demonstrably alive.
# A fixed 1800s was shorter than one fresh-baseline gate run, so whenever two
# ships overlapped the queued tap was GUARANTEED to time out and (before the
# fix below) burn its approval: row 502, selfmod/disk-reaper-…, 19:55Z
# After exactly 1800s behind the autopilot ship. Giving up on a
# promotion that is visibly still working is the expensive mistake — the
# cheap one is waiting a bit longer — so the base wait RENEWS rather than
# refusing, up to an absolute ceiling of QUEUE_MAX_SECS * (1 + renewals)
# (default 2.5h) so a wedged holder still cannot hang the queue forever.
QUEUE_PATIENCE_RENEWALS = int(_env_get("NEO_PROMOTE_QUEUE_RENEWALS", "4"))
# Named for the same reason TEST_SLOT_POLL_SECS is: a hardcoded sleep makes
# every wait a multiple of itself, and a test asking "did it give up at the
# base wait or renew past it?" cannot tell the two apart inside one tick.
QUEUE_POLL_SECS = float(_env_get("NEO_PROMOTE_QUEUE_POLL", "5"))
# THE DEPLOY LOCK IS FIFO, like the suite slot (_queue_head/_take_ticket).
# Previously, it was a scramble: every waiter polled LOCK_NB on its own
# QUEUE_POLL_SECS timer, and the batch's per-branch fallback loop released
# and re-took the lock within ~1s for its next branch. Four single taps queued
# behind a 9-branch batch never won once in 7 hours — each
# re-take read as "queue_advanced", so they never timed out either; they just
# waited for the whole batch. Now each _deploy_lock entry drops a ticket and
# only the oldest LIVE ticket may try flock. A batch enters _deploy_lock
# afresh per branch, so its next branch queues at the BACK, behind anyone who
# arrived while the previous branch shipped.
#
# The queue directory follows LOCK_PATH (never its own env var): the gate's
# suite run points NEO_PROMOTE_LOCK into its throwaway worktree, and the
# queue must move with it, or the suite's own promotion tests would queue
# behind the real promotion that is running them.
#
# Waiters refresh their ticket every poll, so staleness only has to outlast a
# few polls; it is the PID-REUSE backstop (a dead waiter's pid handed to an
# unrelated process), the /proc check does the common sweep.
DEPLOY_TICKET_STALE_SECS = max(600.0, QUEUE_POLL_SECS * 20)


def _deploy_queue_dir() -> Path:
    return LOCK_PATH.with_name(LOCK_PATH.name + ".queue")


def _lock_holder_alive(holder: str) -> bool | None:
    """Is the promotion named in the lock record still running?

    Reads /proc directly, never ``ps`` (CLAUDE.md: the subprocess returned
    None inside the async app nine times in forty minutes). Returns ``None``
    when the question is UNANSWERABLE — no pid in the record, or procfs
    unreadable — and the caller fails closed on it: unknowable means "assume
    alive, keep waiting", bounded by the absolute ceiling.

    flock is released by the kernel when its holder dies, so a lock we cannot
    take is normally held by someone alive and this answers True. The case it
    exists for is the opposite one: the lock is held but the RECORD names a
    dead pid, which means the record is lying (a stale write, or pid reuse).
    Patience is extended on the strength of that record, so a record that
    cannot be trusted buys no extension.
    """
    m = re.search(r"pid=(\d+)", holder or "")
    if not m:
        return None
    try:
        return Path(f"/proc/{int(m.group(1))}").exists()
    except OSError:
        return None


@contextlib.contextmanager
def _deploy_lock(label: str):
    """Hold the ONE-promotion-at-a-time lock for the duration, queueing
    behind whoever has it. Moved verbatim out of ``promote()`` so the batch's
    combined ship (one merge/restart/health cycle for several branches) takes
    the SAME lock instead of growing a second, subtly different queue.
    ``label`` is what the next waiter reads as the holder."""
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    queue_dir = _deploy_queue_dir()
    with open(LOCK_PATH, "a+") as lock:
        waited = 0.0
        patience = float(QUEUE_MAX_SECS)
        ceiling = float(QUEUE_MAX_SECS) * (1 + max(0, QUEUE_PATIENCE_RENEWALS))
        holder = ""
        announced = False
        ticket = _take_ticket(label, "deploy", queue_dir)
        try:
            while True:
                # ONLY THE OLDEST LIVE TICKET COMPETES for flock. Everyone
                # else waits without touching it, so a holder that releases
                # and immediately re-enters (the batch loop) lands BEHIND
                # whoever queued meanwhile. An unwritable queue answers "go":
                # the scramble is the old behaviour, never a new way to block.
                at_head, _ahead = _queue_head(ticket, queue_dir,
                                              DEPLOY_TICKET_STALE_SECS)
                if at_head:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        pass
                if ticket is not None:
                    with contextlib.suppress(OSError):
                        ticket.touch()
                try:
                    lock.seek(0)
                    now_holder = lock.read().strip()[:120]
                except OSError:
                    now_holder = ""
                if not announced:
                    announced = True
                    holder = now_holder
                    _audit("queued", branch=label, behind=holder or "another promotion")
                elif now_holder and now_holder != holder and not holder:
                    # We first looked while the record was between writes — a
                    # holder truncates it on release and the next one writes
                    # only after acquiring. Learning who it is is not news.
                    holder = now_holder
                elif now_holder and now_holder != holder:
                    # THE QUEUE ADVANCED. A different promotion owns the lock
                    # now, which is proof the one we were behind finished —
                    # our turn is nearer than it was, so the clock starts
                    # again rather than counting this new holder's work
                    # against patience we already spent on the last one.
                    _audit("queue_advanced", branch=label, behind=now_holder,
                           waited=int(waited))
                    holder = now_holder
                    waited = 0.0
                    patience = float(QUEUE_MAX_SECS)
                if waited >= patience:
                    alive = _lock_holder_alive(holder)
                    if alive is not False and patience < ceiling:
                        # Still working. Renew instead of refusing: a queued
                        # tap that gives up while the holder is mid-gate is
                        # the thing that burned row 502.
                        patience = min(ceiling, patience + QUEUE_MAX_SECS)
                        _audit("queue_patience_extended", branch=label,
                               behind=holder or "another promotion",
                               waited=int(waited), patience=int(patience))
                        print(f"[promote] {holder or 'another promotion'} still "
                              f"holds the deploy lock after {waited:.0f}s and is "
                              f"still running — waiting up to {patience:.0f}s",
                              file=sys.stderr)
                    else:
                        # ENVIRONMENTAL. The BOX was busy; nothing about the
                        # approved sha was found wanting, so the approval must
                        # survive for the retry (row 502: the owner's tap burned at
                        # one evening for having queued behind another
                        # ship). See PromotionRefused.environmental.
                        raise PromotionRefused(
                            f"another promotion ({holder or 'unknown'}) has held the deploy "
                            f"lock for over {waited:.0f}s — not shipping on top of it. "
                            "Check `journalctl -u 'echo-promote-*'`. Your approval is "
                            "still open: this run gave up on the box, not on the branch.",
                            environmental=True)
                # The head polls hard: it is the only one who can win, and
                # the lock may free at any moment. The rest back off.
                nap = min(1.0, QUEUE_POLL_SECS) if at_head else QUEUE_POLL_SECS
                time.sleep(nap)
                waited += nap
        finally:
            # Leave the queue the moment we hold the lock (or give up), so
            # the next ticket becomes head while we work rather than after.
            if ticket is not None:
                with contextlib.suppress(OSError):
                    ticket.unlink()
        try:
            lock.seek(0)
            lock.truncate()
            lock.write(f"{label} pid={os.getpid()} since={int(time.time())}")
            lock.flush()
            yield
        finally:
            try:
                lock.seek(0)
                lock.truncate()
            except OSError:
                pass
            fcntl.flock(lock, fcntl.LOCK_UN)


def promote(branch: str, *, approver: str | None = None,
            check_only: bool = False, skip_tests: bool = False,
            restart: bool = True, recover: bool = False,
            premeasure: bool = True) -> dict:
    """ONE promotion at a time. Two concurrent promotions would checkout/merge the same deployed
    tree (index.lock fights) and restart the same services inside each
    other's health window — a good promotion reads as unhealthy and rolls
    back. A second promotion QUEUES behind the first; when its turn comes it
    re-checks provenance, so the deploy branch having moved is handled by the
    catch-up merge and the approval is carried forward. Previews (--check)
    touch only their own worktrees and do not take this lock — but every
    gate, preview or not, queues for the box-wide SUITE slot
    (TEST_LOCK_PATH), because running four suites at once on two cores
    finishes none of them sooner."""
    if check_only:
        return _promote_locked(branch, approver=approver, check_only=True,
                               skip_tests=skip_tests, restart=restart, recover=recover)
    if not skip_tests and premeasure:
        # A batch (promote_many) measures its combined candidate itself and
        # passes premeasure=False; a single promotion measures here.
        _measure_before_lock(branch)
    with _deploy_lock(branch):
        return _promote_locked(branch, approver=approver, check_only=False,
                               skip_tests=skip_tests, restart=restart, recover=recover)


def _measure_before_lock(branch: str) -> None:
    """Measure an up-to-date branch head BEFORE queueing for the deploy lock.

    THE STALL (audit #7). The candidate measurement used to run
    only inside _promote_locked, i.e. while holding the deploy lock. On
    GitHub that is a wait of up to GITHUB_WAIT_SECS for CI (the slowest leg
    is ~37 min), and on the local path a full suite run. Every other
    promotion queued behind it, and auto-ship held every card "another
    promotion is running" the whole time: approve -> shipped took a median
    of ~45 min, and two taps an hour apart shipped an hour and a half later.

    The measurement is cached by sha (_check_tests), so taking it here leaves
    the locked run a cache hit and only the merge + restart under the lock.
    Only when the head is ALREADY on top of the deploy branch: otherwise the
    locked run's candidate is a catch-up merge with its own sha, and
    measuring the stale head would just add a wait. This is a warm-up, never
    a verdict: any refusal or error here is dropped and the locked run
    measures (or reads the cache) and decides exactly as before.
    """
    try:
        _git("fetch", "--quiet", "origin", branch, DEPLOY_BRANCH, check=False)
        head = _git("rev-parse", "--verify", "--quiet", f"origin/{branch}", check=False)
        if not head:
            return
        try:
            _git("merge-base", "--is-ancestor", f"origin/{DEPLOY_BRANCH}", head)
        except Exception:  # noqa: BLE001 — behind (or unknown): catch-up decides
            return
        _audit("gate_before_lock", branch=branch, commit=head[:12])
        print(f"[promote] measuring {head[:12]} before queueing for the "
              "deploy lock", file=sys.stderr)
        _check_tests(head)
    except Exception as e:  # noqa: BLE001 — a warm-up never refuses anything
        _audit("gate_before_lock_dropped", branch=branch, error=str(e)[:200])


def _promote_locked(branch: str, *, approver: str | None = None,
                    check_only: bool = False, skip_tests: bool = False,
                    restart: bool = True, recover: bool = False,
                    defer_finish: bool = False, e2e_gated: bool = False) -> dict:
    # Look at the head BEFORE any catch-up: an approval pinned to it is what
    # authorises the merge, and is carried to the merged commit below.
    _git("fetch", "--quiet", "origin", branch, DEPLOY_BRANCH, check=False)
    # --verify --quiet: a plain `rev-parse <unknown ref>` exits 128 but PRINTS
    # THE REF BACK on stdout, so `check=False` hands back "origin/selfmod/x"
    # as if it were a sha — truthy, and every "is the branch still there?"
    # question answered yes for a branch that is gone.
    head0 = _git("rev-parse", "--verify", "--quiet", f"origin/{branch}", check=False)
    if not head0 and (shipped := _last_promotion(branch)):
        # The branch is gone from origin and the ledger says we put it there.
        raise PromotionSuperseded(
            f"{branch} already shipped as {shipped['sha'][:12]} at "
            f"{time.strftime('%H:%M:%S', time.localtime(shipped['at']))} — "
            "nothing left to promote. (A second approval of a branch that was "
            "already shipping; the first run merged it and deleted it.)")
    appr0 = _pending_approval(branch, head0) if head0 else None
    signer = (appr0 or {}).get("approver") or (approver or "").strip().lower() or None
    if signer is None and check_only:
        # A PREVIEW CAN CATCH ITSELF UP, IF ITS REQUESTER OPTED IN. Without
        # this, a branch that merely fell behind refuses in three seconds and
        # the person watching gets a card that says "merge by hand" for a
        # merge the tap would have done for them anyway. Only on a preview:
        # a real promotion always has an approver, and borrowing a stored
        # consent for one would be putting a name on an unreviewed ship.
        signer = _auto_catch_up_signer(branch)
        if signer:
            print(f"[promote] {branch} is being checked against a caught-up "
                  f"head on {signer}'s standing opt-in", file=sys.stderr)
    sha, commits = _check_provenance(branch, catch_up_as=signer)
    carried: dict | None = None
    moved = appr0 is not None and sha != head0
    if moved and _LAST_CATCH_UP.get(branch) != {"from": head0, "to": sha}:
        # Somebody pushed between the two fetches. Only our own merge of the
        # deploy branch into the approved commit keeps the approval.
        _audit("approval_not_carried", branch=branch, **{"from": head0[:12]}, to=sha[:12])
        moved = False
    if moved:
        if check_only:
            # A PREVIEW MUST NOT WRITE AN APPROVAL. --check exists to answer
            # "what would shipping this do?", and it answers it against the
            # caught-up head — but an INSERT here puts a row in the ledger
            # that is 'approved' with no decided_at and no promotion behind
            # it, which every in-flight surface then reads as "shipping".
            # A --check on reminders-timers wrote
            # approval #98; a minute later the button refused
            # with "a promotion of this branch is already running" and named
            # that sha. Nothing had ever run it. The preview evaluates its
            # gates against appr0, carried in memory only.
            carried = {**appr0, "sha": sha}
        else:
            # CLOSE THE ROW IT WAS CARRIED FROM. The carry writes a SECOND
            # 'approved' row for the merged head; the original stayed open
            # forever, so a branch that shipped perfectly still left an
            # approval with no outcome behind it — read as "in flight" by
            # every surface, and as a dangling "approved" line in the
            # history (row 100, stray-turn-cards: promoted at
            # 1:36 PM and still reading as shipping at 8 PM).
            _settle_open_approval(
                branch, "superseded", f"carried to {sha[:12]} after catch-up merge")
            conn = _conn()
            try:
                conn.execute(
                    "INSERT INTO selfmod_promotions (branch, sha, approver, status,"
                    " detail, created_at) VALUES (?, ?, ?, 'approved', ?, ?)",
                    (branch, sha, appr0["approver"],
                     f"carried from {head0[:12]} after catch-up merge", int(time.time())))
                conn.commit()
            finally:
                conn.close()
            _audit("approval_carried", branch=branch, **{"from": head0[:12]}, to=sha[:12],
                   approver=appr0["approver"])

    appr = _pending_approval(branch, sha) or carried
    if appr is None and check_only:
        # --check is a PREVIEW: report the missing approval as a fact instead
        # of refusing, so "what would shipping this do?" is answerable before
        # anyone approves anything.
        return {"ok": False, "checked_only": True, "sha": sha,
                "commits": len(commits), "commit_shas": commits, "approved": False,
                "tests": _with_e2e("skipped" if skip_tests else _check_tests(sha),
                                   sha, e2e_gated, approved=False),
                "blocked_on": "super-admin approval"}
    if appr is None:
        # TELL SOMEBODY. The gate refusing is correct; refusing SILENTLY is
        # how a fix sits unshipped while everyone assumes it landed.
        # Once per exact sha, so a polling caller cannot spam.
        notified = _request_approval(branch, sha, commits)
        raise PromotionRefused(
            f"no super-admin approval on record for {branch} at {sha[:12]}.\n"
            + (f"Asked {notified} to approve it.\n" if notified else
               "NOBODY COULD BE NOTIFIED — no super admin has a reachable "
               "channel, so this would have waited forever.\n")
            + "Approve with --record-approval <you@…> or POST "
              "/api/selfmod/promote. An approval is pinned to an exact "
              "commit, so a branch that moved needs a fresh one.")
    if approver and appr["approver"] != approver.strip().lower():
        raise PromotionRefused(
            f"approval on record is from {appr['approver']}, not {approver}.")

    if not check_only:
        _honour_stop(branch, "tests")
    test_note = _with_e2e("skipped" if skip_tests else _check_tests(sha),
                          sha, e2e_gated)
    # A PREVIEW passing its gates is not a promotion starting: the thread card
    # treats "gates_passed" as in-flight (spinner, no button), so a mere
    # --check on an approved branch made the card read "Shipping…" while
    # nothing was shipping (part of the ghost cards).
    _audit("gates_passed" if not check_only else "checks_passed",
           branch=branch, sha=sha[:12], commits=len(commits),
           approver=appr["approver"], tests=test_note)
    if check_only:
        return {"ok": True, "checked_only": True, "sha": sha,
                "commits": len(commits), "tests": test_note}

    if defer_finish:
        # BATCH FRONT HALF ONLY (_promote_combined): this branch's shape,
        # provenance, Authorized-By and per-commit approval are now verified
        # and the approval is carried to any caught-up head — but nothing has
        # touched the deploy branch. The batch merges every verified head
        # into ONE candidate, gates that once, and fast-forwards once, so N
        # branches cost one suite run and one restart cycle instead of N
        # (back-to-back restart cycles are the self-DoS that refused rows
        # 551 and 554).
        return {"ok": True, "deferred": True, "branch": branch, "sha": sha,
                "approval_id": appr["id"], "approver": appr["approver"],
                "commits": commits}

    if restart:
        # PRE-FLIGHT the health probe against the process that is still
        # running. Two failures this catches, both of which end in a bad
        # automatic decision:
        #   * the probe points somewhere wrong -> every promotion looks
        #     unhealthy and gets rolled back (my port-5000 default did
        #     exactly this against prod's 8443);
        #   * prod is ALREADY unhealthy -> the rollback target is broken too,
        #     so shipping onto it can only muddy which change did what.
        ok_now, detail_now = _healthy(timeout=20)
        if not ok_now and recover:
            # --recover: the box is DOWN and this promotion is the cure, not a
            # risk. Prod crash-looped on an unpromoted branch, and
            # this pre-flight — "don't ship onto a sick box", right in general
            # — refused the one action that would have fixed it. A safety
            # check that blocks the only remedy for the thing it is protecting
            # against needs a stated way through.
            _audit("recover_mode", branch=branch, health=detail_now[:200])
            ok_now = True
        if not ok_now:
            raise PromotionRefused(
                f"health probe at {HEALTH_URL} does not report ok BEFORE "
                f"promoting: {detail_now}\n"
                "Either the probe is pointed at the wrong place (set "
                "NEO_HEALTH_URL) or Neo is already unhealthy — fix that "
                "first, since it is also the rollback target.",
                environmental=True)

    _honour_stop(branch, "promoting")
    prev = _git("rev-parse", DEPLOY_BRANCH)
    _audit("promoting", branch=branch, sha=sha[:12], prev_deploy=prev[:12],
           health_url=HEALTH_URL)

    if _packaged():
        return _promote_packaged([{"branch": branch, "sha": sha, "approval_id": appr["id"],
                                   "approver": appr["approver"]}], prev)

    # Put the deployed tree on the deploy branch and fast-forward it. Both
    # steps refuse rather than force: a dirty tracked file or a non-ff makes
    # this stop with the tree untouched.
    _git("checkout", DEPLOY_BRANCH)
    _git("merge", "--ff-only", sha)
    landed = _git("rev-parse", "HEAD")

    if not restart:
        # The merge is on the deploy branch whether or not anything restarts,
        # so origin must follow it NOW. Previously, this exit returned
        # before the push below and origin fell behind the box by every
        # --no-restart promotion; the next batch then refused all four of its
        # branches as "not a fast-forward" against a deploy head origin had
        # never seen. Same plain fast-forward as the healthy path.
        pushed = False
        try:
            _git("push", "origin", f"{DEPLOY_BRANCH}:refs/heads/{DEPLOY_BRANCH}")
            pushed = True
        except Exception as e:  # noqa: BLE001 — origin down must not undo a merge that already landed
            _audit("push_failed", branch=DEPLOY_BRANCH, error=str(e)[:200])
        _settle(appr["id"], "promoted", f"ff to {landed[:12]}; restart skipped", prev)
        _broadcast_shipped(branch, landed, commits, appr["approver"],
                           detail="Merged to the deploy branch; services were "
                                  "NOT restarted, so the running code is "
                                  "unchanged until one is.")
        return {"ok": True, "sha": landed, "restarted": False, "pushed": pushed}

    spa_note = _rebuild_spa(prev, landed)
    units, scope_note = _units_for_change(prev, landed)

    # FINISH PLAN: everything after this line can kill the engine (restarting
    # our own host unit kills our cgroup, engine included). The
    # plan file names what remains; `--finish-pending` (run by
    # postdeploy_smoke.sh on every unit (re)start) completes it if we die.
    # The engine deletes the plan itself on every path it survives.
    global _FINISH_PLAN_ACTIVE, _RESTART_UNITS
    plan = {
        "branch": branch, "sha": landed, "prev": prev,
        "approval_id": appr["id"], "approver": appr["approver"],
        "test_note": test_note, "spa_note": spa_note,
        "units_remaining": list(units), "ts": int(time.time()),
        "engine_pid": os.getpid(),
    }
    _finish_plan_write(plan)
    _FINISH_PLAN_ACTIVE = plan
    try:
        refused = _restart_or_refusal(units)
        # A refused restart must NOT be followed by the post-restart probe:
        # it would read the old process still running and call it shipped.
        ok, detail = ((False, f"restart refused: {refused}") if refused
                      else _healthy())
        touched = list(_RESTART_TOUCHED) if refused else list(units)
    except BaseException:
        # The plan must not outlive the engine's own verdict.
        _finish_plan_clear()
        raise
    finally:
        _FINISH_PLAN_ACTIVE = None
    _finish_plan_clear()
    if ok:
        # The head just moved, and this promotion already measured the tree
        # it moved to. Hand that measurement to the next gate as its baseline
        # rather than making it re-run three suites from cold. Best-effort by
        # construction: a healthy promotion must not fail over a cache write.
        with contextlib.suppress(Exception):
            _seed_baseline_from_shipped(landed)
        desktop_note = _follow_desktop(landed, appr.get("approver") or "")
        _settle(appr["id"], "promoted",
                f"ff {prev[:12]}..{landed[:12]}; healthy; {test_note}; "
                f"{spa_note}; {desktop_note}; {scope_note}",
                prev)
        # PUBLISH THE DEPLOY BRANCH. Merging locally and never pushing is what
        # left origin 15 commits behind the running box — the same unpushed-work
        # divergence that has bitten twice, and it would recur once per
        # promotion. This is a plain fast-forward of the branch we just
        # fast-forwarded locally: no force, no rewrite, and only AFTER health
        # has confirmed the box is serving it.
        pushed = False
        try:
            _git("push", "origin", f"{DEPLOY_BRANCH}:refs/heads/{DEPLOY_BRANCH}")
            # A merged selfmod branch is DONE (CLAUDE.md rule 1): left on
            # origin it is both a stale candidate someone might re-cut from
            # and a phantom in every pending list. Best-effort — the
            # promotion already succeeded; a leftover ref is only untidy.
            if _retire_shipped_branch(branch):
                _audit("branch_retired", branch=branch)
            pushed = True
        except PromotionRefused as e:
            # Bookkeeping, not the promotion: prod is healthy on the new code
            # either way. Loud, because a silent miss rebuilds the drift.
            _audit("push_failed", branch=DEPLOY_BRANCH, error=str(e)[:200])
        _audit("promoted", branch=branch, sha=landed[:12], health=detail[:120],
               pushed=pushed, change_class=_LAST_GATE_CLASS,
               restart_units=units)
        _autonomy_record(_LAST_GATE_CLASS, "clean")
        _broadcast_shipped(
            branch, landed, commits, appr["approver"],
            detail=(f"Health check passed; {scope_note}."
                    + ("" if pushed else " NOTE: the deploy branch "
                                         "could not be pushed to origin.")))
        # After the ship is settled and announced: report only, never a
        # rollback, never in the way of the verdict above.
        postship = _post_ship_live_check(landed)
        return {"ok": True, "sha": landed, "restarted": bool(units),
                "units": units, "health": detail, "pushed": pushed,
                "postship": postship}

    # --- rollback -------------------------------------------------------------
    # Move the local deploy branch back to the sha recorded moments ago. No
    # push, no force, no history rewrite — and the untracked live data
    # (storage.db, the web data dir) is not in git, so it is not touched.
    _audit("unhealthy_rolling_back", branch=branch, health=detail[:200],
           back_to=prev[:12], restart_refused=bool(refused))
    # A refused restart says nothing about the CHANGE (sudo, a unit rename,
    # a timeout), so it does not count against the change class's streak.
    if not refused:
        _autonomy_record(_LAST_GATE_CLASS, "rollback", f"unhealthy after {landed[:12]}")
    _git("reset", "--hard", prev)
    # Same scope on the way back: only the units that loaded the bad code
    # need to reload the good code. (A failure with ZERO scoped units means
    # the box was already sick before this promotion — restarting the thread
    # runtime would not fix that and WOULD cut every in-flight turn.) After a
    # refused restart that is only the units the forward pass REACHED: the
    # rest never left the old code.
    reload_errors = _rollback_restart(touched)
    ok2, detail2 = _healthy(timeout=max(60, HEALTH_TIMEOUT_SECS // 2))
    ok2 = ok2 and not reload_errors
    if reload_errors:
        detail2 = "; ".join(reload_errors) + (f"; health: {detail2}" if detail2 else "")
    what = ("a service restart was refused after the merge" if refused
            else "Neo was unhealthy after the merge")
    _settle(appr["id"], "rolled_back",
            f"{'restart refused' if refused else 'unhealthy'} after "
            f"{landed[:12]} ({detail[:200]}); reset to {prev[:12]}; "
            f"recovered={ok2}", prev)
    _audit("rolled_back", back_to=prev[:12], recovered=ok2, health=detail2[:120])
    _broadcast_shipped(
        branch, landed, commits, appr["approver"], rolled_back=True,
        detail=(f"{what[0].upper() + what[1:]} ({detail[:160]}), so the "
                f"deploy branch was reset to {prev[:12]}. Recovered: "
                f"{'yes' if ok2 else 'NO — a human is needed.'}"))
    raise PromotionRefused(
        (f"{refused}\n  The deploy branch had already moved, so it was "
         f"ROLLED BACK to {prev[:12]} rather than left half-shipped.\n"
         if refused else
         f"promotion made Neo unhealthy and was ROLLED BACK to {prev[:12]}.\n")
        + f"  health after promote:  {detail[:200]}\n"
        f"  health after rollback: {'ok' if ok2 else detail2[:200]}\n"
        + ("" if ok2 else "  ROLLBACK DID NOT RECOVER — a human is needed.\n"))


# --- the batch: one tap, several branches ---------------------------------------

def _settle_open_approval(branch: str, status: str, detail: str) -> None:
    """Close the newest 'approved' row for ``branch``. promote() settles
    promoted/rolled_back itself; an ordinary refusal used to leave the row
    open, which every status surface read as "still shipping" forever (the
    ghost cards). In a batch the outcome of every branch must
    be legible afterwards, so a refusal closes its approval on the record —
    re-shipping needs a fresh tap, which is the correct cost."""
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT id FROM selfmod_promotions WHERE branch = ? AND"
            " status = 'approved' ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
        if row:
            conn.execute(
                "UPDATE selfmod_promotions SET status = ?, detail = ?,"
                " decided_at = ? WHERE id = ?",
                (status, detail[:2000], int(time.time()), int(row[0])))
            conn.commit()
    finally:
        conn.close()


def _record_refusal(branch: str, detail: str, approver: str | None,
                    *, beside_open_approval: bool = False) -> None:
    """Put a refusal on the LEDGER TABLE when there is no approval to settle.

    A refusal out of ``--check-provenance`` happens BEFORE ``record_approval``
    ever runs -- the tap's provenance check is the thing that refused -- so
    ``_settle_open_approval`` finds no row to close and the outcome existed
    only in promotions.jsonl and in the one browser tab that saw the 409.
    Every surface that reads the TABLE (the settings panel, the batch progress
    list, /api/selfmod/history) then re-listed the branch as still waiting and
    polled for an outcome that was never going to be written -- two branches
    sat "loading" through three taps. The audit file is for
    forensics; the table is what the product reads.

    NEVER touches an OPEN approval: a promotion that is running owns that row
    (the ghost cards), so this inserts its own row and leaves a
    live approval alone. The sha is whatever origin says the head is right
    now; an unresolvable head records the refusal anyway, because a refusal
    nobody can see is the bug being fixed here.

    ``beside_open_approval=True`` is the ENVIRONMENTAL-refusal path: the box
    (not the branch) said no, so the refusal is recorded as its own row even
    though an open approval exists — and that approval deliberately stays
    open for the retry instead of being burned (row 495).
    """
    try:
        conn = _conn()
    except Exception:  # noqa: BLE001 — a refusal must never raise over the refusal
        return
    try:
        open_row = conn.execute(
            "SELECT id FROM selfmod_promotions WHERE branch = ? AND"
            " status = 'approved' ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
        if open_row and not beside_open_approval:
            return
        if open_row:
            detail = (f"environmental refusal — approval row {open_row[0]} "
                      f"preserved for retry: {detail}")
        try:
            sha = _git("rev-parse", f"origin/{branch}")
        except Exception:  # noqa: BLE001
            sha = ""
        now = int(time.time())
        conn.execute(
            "INSERT INTO selfmod_promotions (branch, sha, approver, status,"
            " detail, created_at, decided_at) VALUES (?, ?, ?, 'refused', ?, ?, ?)",
            (branch, sha, (approver or "").strip().lower(), detail[:2000], now, now))
        conn.commit()
    except Exception as e:  # noqa: BLE001
        print(f"could not record the refusal for {branch}: {e}", file=sys.stderr)
    finally:
        conn.close()


def _prefilter_refused(branch: str, batch: str) -> dict | None:
    """A branch already refused FOR ITS CONTENT at its current origin head
    (by any run — a --check, the card's pre-check, an earlier batch) does not
    get another seat in the gate: its approval closes 'refused' with the
    recorded reason, which is what hands it to Neo to resolve under
    auto-ship. Returns the result row, or None to let the branch in."""
    # Memory via the one-arg contract (tests and callers stub it), then the
    # persistent record at the CURRENT head. The network fetch that pins the
    # current head happens ONLY when the ledger holds some refusal for this
    # branch: the common case (never refused) must not put a GitHub round
    # trip between a batch's branches — that delay reorders the deploy-lock
    # FIFO under load (test_a_queued_single_runs_between_a_batchs_branches).
    why = _content_refused(branch)
    if not why:
        if not _has_recorded_refusal(branch):
            return None
        _git("fetch", "--quiet", "origin", branch, check=False)
        why = recorded_content_refusal(branch, _origin_head(branch))
        if not why:
            return None
    head = _origin_head(branch)
    reason = (why if why.startswith("refused earlier") else
              f"refused earlier at {head[:12] or 'this commit'} and the branch has "
              f"not moved since — not re-gated in {batch}: {why}")
    _audit("content_refusal_skipped", branch=branch, batch=batch,
           sha=head[:12], reason=why[:200])
    _settle_open_approval(branch, "refused", reason)
    return {"branch": branch, "ok": False, "environmental": False,
            "rolled_back": False, "refused": reason[:600], "prefiltered": True}


def _promote_combined(branches: list[str], *, approver: str | None,
                      batch: str, restart: bool = True,
                      red: dict | None = None) -> tuple[list[dict], list[str]]:
    """The whole batch as ONE candidate: every branch's front half (shape,
    provenance, Authorized-By, per-commit approval, catch-up with the
    approval carried) still runs branch by branch, but the verified heads
    are merged into a SINGLE combined commit, the gate suite runs ONCE on
    that combination, and the deploy branch fast-forwards ONCE to it — one
    restart cycle, one health verdict, one push, for N branches.

    Why (cr-batch-gate-promotions): per-branch ships
    self-DoS — ship N's three service restarts make ship N+1's preflight
    health probe time out, so rows 551 and 554 refused branches that were
    fine. And N suite runs where one would do is most of the batch's
    wall-clock. What keeps this honest:

      * the sha that deploys IS the sha that was gated — the candidate
        fast-forwards in whole, no re-merge between gate and ship;
      * a branch that CONFLICTS inside the batch is dropped with a refusal
        naming the files, and the rest ship without it;
      * a RED combined run ships nothing and falls back to the per-branch
        loop, so the failure gets a branch's name on it (returned as the
        second element for promote_many to grind);
      * an ENVIRONMENTAL gate refusal (auth outage, suite-slot starvation)
        judged no branch: every approval survives for the retry;
      * UNHEALTHY after the one restart rolls back to the PRE-BATCH head —
        all of it, because the box cannot say which merge hurt it and a
        partial rollback would leave a combination nobody gated.

    Returns (results, fallback_branches)."""
    results: list[dict] = []
    label = f"{batch}[{len(branches)}]"
    with _deploy_lock(label):
        # The pre-flight probe exists for the ROLLBACK decision after the
        # restart; a merge-only batch (restart=False) makes none, so it does
        # not probe (the probe itself fails closed during a freeze).
        ok_now, detail_now = _healthy(timeout=20) if restart else (True, "restart skipped")
        if not ok_now:
            reason = (f"health probe at {HEALTH_URL} does not report ok BEFORE "
                      f"the batch: {detail_now} — fix that first, since it is "
                      "also the rollback target.")
            _audit("batch_env_refused", batch=batch, reason=detail_now[:200])
            for b in branches:
                _record_refusal(b, reason, approver, beside_open_approval=True)
                results.append({"branch": b, "ok": False, "environmental": True,
                                "rolled_back": False, "refused": reason[:600]})
            return results, []

        # Front half, branch by branch — the same gate a single promotion
        # runs, minus everything that touches the deploy branch or the box.
        entries: list[dict] = []
        for branch in branches:
            if (skipped := _prefilter_refused(branch, batch)):
                results.append(skipped)
                continue
            try:
                _honour_stop(branch, "batch")
                entries.append(_promote_locked(
                    branch, approver=approver, skip_tests=True,
                    defer_finish=True, e2e_gated=True))
            except PromotionSuperseded as e:
                reason = str(e)
                _audit("superseded", branch=branch, batch=batch, reason=reason[:300])
                _settle_open_approval(branch, "superseded", reason)
                results.append({"branch": branch, "ok": True,
                                "superseded": reason[:600]})
            except PromotionRefused as e:
                reason = str(e)
                environmental = bool(getattr(e, "environmental", False))
                _audit("refused", branch=branch, batch=batch, reason=reason[:300])
                if environmental:
                    _record_refusal(branch, reason, approver,
                                    beside_open_approval=True)
                else:
                    _remember_content_refusal(branch, reason)
                    _audit("content_refusal", branch=branch, batch=batch, reason=reason[:300])
                    _settle_open_approval(branch, "refused", reason)
                results.append({"branch": branch, "ok": False,
                                "environmental": environmental,
                                "rolled_back": False, "refused": reason[:600]})
        if not entries:
            return results, []

        # ONE candidate. Built in a throwaway worktree so the deployed
        # checkout never moves before the gate has a verdict.
        prev0 = _git("rev-parse", DEPLOY_BRANCH)
        signer = (approver or "").strip().lower() or (entries[0]["approver"])
        wt = (Path(_env_get("NEO_PROMOTE_TMP", "/tmp"))
              / f"echo-promote-batch-{prev0[:8]}-{os.getpid()}")
        if wt.exists():
            _git("worktree", "remove", "--force", str(wt), check=False)
        _git("worktree", "add", "--quiet", "--detach", str(wt), prev0)

        def run(*argv: str, check: bool = True) -> subprocess.CompletedProcess:
            r = subprocess.run(["git", *argv], cwd=str(wt), capture_output=True,
                               text=True, timeout=180)
            if check and r.returncode != 0:
                raise PromotionRefused(
                    f"git {' '.join(argv[:2])} failed building the batch "
                    f"candidate: {(r.stderr or r.stdout).strip()[:300]}")
            return r

        merged: list[dict] = []
        try:
            for e in entries:
                msg = (f"Merge {e['branch']} ({e['sha'][:12]}) into the batch "
                       f"candidate\n\nCombined-gate merge by the promotion "
                       f"engine ({batch}): the gate suite runs once on the "
                       f"combination and the deploy branch fast-forwards to "
                       f"exactly this commit.\n\nAuthorized-By: {signer}\n")
                r = run("-c", f"user.name={_engine_identity()[0]}",
                        "-c", f"user.email={_engine_identity()[1]}",
                        "merge", "--no-ff", "-m", msg, e["sha"], check=False)
                if r.returncode != 0:
                    files = run("diff", "--name-only", "--diff-filter=U",
                                check=False).stdout.split()
                    run("merge", "--abort", check=False)
                    beside = ", ".join(m["branch"] for m in merged)
                    if not files:
                        # Not a conflict: git could not merge at all (see
                        # MERGE_FAILED_MARKER). The box refused, so the
                        # approval stays open for a retry.
                        reason = (
                            f"{e['branch']} {MERGE_FAILED_MARKER} inside the "
                            f"batch (on top of {beside or f'the deploy head {prev0[:12]}'}"
                            "): git could not perform the merge, and no file is "
                            f"unmerged.\n{_merge_failure_detail(r, str(_git_repo()))}\n"
                            "Dropped from this batch. This is the box, not the "
                            "branch: do not merge it by hand.")
                        _audit("batch_merge_failed", branch=e["branch"],
                               batch=batch, stderr=(r.stderr or "")[-600:])
                        _record_refusal(e["branch"], reason, signer,
                                        beside_open_approval=True)
                        results.append({"branch": e["branch"], "ok": False,
                                        "environmental": True,
                                        "rolled_back": False,
                                        "refused": reason[:900]})
                        continue
                    reason = (
                        f"{e['branch']} CONFLICTS inside the batch (on top of "
                        f"{beside or f'the deploy head {prev0[:12]}'}) in: "
                        f"{', '.join(files) or '(unknown)'}. Dropped from this "
                        "batch; the rest ship without it. Resolve in a fresh "
                        f"selfmod worktree (merge origin/{DEPLOY_BRANCH} once "
                        "the batch lands), push, and re-approve — the merge "
                        "moves the sha, so the approval must be fresh anyway.")
                    _audit("batch_conflict_dropped", branch=e["branch"],
                           batch=batch, files=" ".join(files[:20]))
                    _settle_open_approval(e["branch"], "refused", reason)
                    results.append({"branch": e["branch"], "ok": False,
                                    "environmental": False, "conflict": True,
                                    "rolled_back": False,
                                    "refused": reason[:600]})
                    continue
                merged.append(e)
            if not merged:
                return results, []
            combined = run("rev-parse", "HEAD").stdout.strip()
        finally:
            _git("worktree", "remove", "--force", str(wt), check=False)
        _audit("batch_candidate_built", batch=batch, combined=combined[:12],
               branches=" ".join(m["branch"] for m in merged))

        # ONE gate run, on the combination that will deploy.
        try:
            test_note = _check_tests_published(combined, batch)
            test_note = _with_e2e(test_note, combined, False)
        except PromotionRefused as e:
            if getattr(e, "environmental", False):
                reason = str(e)
                _audit("batch_env_refused", batch=batch, reason=reason[:300])
                for m in merged:
                    _record_refusal(m["branch"], reason, approver,
                                    beside_open_approval=True)
                    results.append({"branch": m["branch"], "ok": False,
                                    "environmental": True,
                                    "rolled_back": False,
                                    "refused": reason[:600]})
                return results, []
            _audit("batch_combined_red", batch=batch, combined=combined[:12],
                   reason=str(e)[:300],
                   **({"new_failures": e.new_failures} if e.new_failures else {}))
            print(f"[promote] the combined candidate {combined[:12]} is RED — "
                  "bisecting so the failure gets a name", file=sys.stderr)
            if red is not None:
                red["reason"] = str(e)
                red["new_failures"] = getattr(e, "new_failures", None) or {}
            return results, [m["branch"] for m in merged]
        test_note = f"combined gate at {combined[:12]}: {test_note}"
        _audit("batch_combined_green", batch=batch, combined=combined[:12])

        # ONE ship. The candidate is a descendant of the deploy head by
        # construction, so this is the same fast-forward-only move a single
        # promotion makes — of the exact commit the suite just measured.
        # A Stop for ANY branch in the candidate stops the whole ship: the
        # candidate is one commit, and nothing un-merges one lane from it.
        for e in entries:
            _honour_stop(e["branch"], "promoting")
        _audit("promoting", branch=label, sha=combined[:12],
               prev_deploy=prev0[:12], health_url=HEALTH_URL)
        _git("checkout", DEPLOY_BRANCH)
        _git("merge", "--ff-only", combined)
        landed = _git("rev-parse", "HEAD")

        if not restart:
            # Batch mode ignored --no-restart and restarted the
            # old session worker under streaming turns. Same contract as the
            # single path's no-restart exit: the merge is on the deploy branch,
            # origin follows it now, nothing restarts, approvals settle.
            pushed = False
            try:
                _git("push", "origin", f"{DEPLOY_BRANCH}:refs/heads/{DEPLOY_BRANCH}")
                pushed = True
            except Exception as e:  # noqa: BLE001
                _audit("push_failed", branch=DEPLOY_BRANCH, error=str(e)[:200])
            for m in merged:
                _settle(m["approval_id"], "promoted",
                        f"ff {prev0[:12]}..{landed[:12]} in {batch} "
                        f"({len(merged)} branches, one gate run); restart skipped; "
                        f"{test_note}", prev0)
                if pushed:
                    with contextlib.suppress(PromotionRefused):
                        if _retire_shipped_branch(m["branch"]):
                            _audit("branch_retired", branch=m["branch"])
                _audit("promoted", branch=m["branch"], sha=landed[:12],
                       batch=batch, pushed=pushed, restarted=False)
                _broadcast_shipped(
                    m["branch"], landed, m["commits"], m["approver"],
                    detail=(f"Merged to the deploy branch in a batch of {len(merged)}; "
                            "services were NOT restarted, so the running code is "
                            "unchanged until one is."))
                results.append({"branch": m["branch"], "ok": True,
                                "sha": landed, "pushed": pushed, "restarted": False})
            return results, []

        spa_note = _rebuild_spa(prev0, landed)
        units, scope_note = _units_for_change(prev0, landed)

        global _FINISH_PLAN_ACTIVE, _RESTART_UNITS
        plan = {
            "branch": merged[-1]["branch"], "sha": landed, "prev": prev0,
            "approval_id": merged[-1]["approval_id"],
            "approver": merged[-1]["approver"],
            "test_note": test_note, "spa_note": spa_note,
            "units_remaining": list(units), "ts": int(time.time()),
            "engine_pid": os.getpid(), "batch": batch,
            "also_settle": [{"approval_id": m["approval_id"],
                             "branch": m["branch"], "prev": prev0}
                            for m in merged[:-1]],
        }
        _finish_plan_write(plan)
        _FINISH_PLAN_ACTIVE = plan
        try:
            refused = _restart_or_refusal(units)
            ok, detail = ((False, f"restart refused: {refused}") if refused
                          else _healthy())
            touched = list(_RESTART_TOUCHED) if refused else list(units)
        except BaseException:
            _finish_plan_clear()
            raise
        finally:
            _FINISH_PLAN_ACTIVE = None
        _finish_plan_clear()

        if ok:
            with contextlib.suppress(Exception):
                _seed_baseline_from_shipped(landed)
            _autonomy_record(_LAST_GATE_CLASS, "clean")
            desktop_note = _follow_desktop(
                landed, (merged[0].get("approver") if merged else "") or "")
            pushed = False
            try:
                _git("push", "origin", f"{DEPLOY_BRANCH}:refs/heads/{DEPLOY_BRANCH}")
                pushed = True
            except PromotionRefused as e:
                _audit("push_failed", branch=DEPLOY_BRANCH, error=str(e)[:200])
            for m in merged:
                _settle(m["approval_id"], "promoted",
                        f"ff {prev0[:12]}..{landed[:12]} in {batch} "
                        f"({len(merged)} branches, one gate run, one restart "
                        f"cycle); healthy; {test_note}; {spa_note}; "
                        f"{desktop_note}; {scope_note}", prev0)
                if pushed:
                    with contextlib.suppress(PromotionRefused):
                        if _retire_shipped_branch(m["branch"]):
                            _audit("branch_retired", branch=m["branch"])
                _audit("promoted", branch=m["branch"], sha=landed[:12],
                       batch=batch, health=detail[:120], pushed=pushed,
                       restart_units=units)
                _broadcast_shipped(
                    m["branch"], landed, m["commits"], m["approver"],
                    detail=(f"Shipped in a combined batch of {len(merged)} "
                            f"branches (one gate run); {scope_note}; "
                            "health check passed."
                            + ("" if pushed else " NOTE: the deploy branch "
                               "could not be pushed to origin.")))
                results.append({"branch": m["branch"], "ok": True,
                                "sha": landed, "pushed": pushed})
            postship = _post_ship_live_check(landed)
            for r in results:
                if r.get("sha") == landed:
                    r["postship"] = postship
            return results, []

        # Unhealthy — roll the WHOLE batch back to the pre-batch head.
        if not refused:
            _autonomy_record(_LAST_GATE_CLASS, "rollback", f"batch unhealthy after {landed[:12]}")
        _audit("unhealthy_rolling_back", branch=label, health=detail[:200],
               back_to=prev0[:12], restart_refused=bool(refused))
        _git("reset", "--hard", prev0)
        reload_errors = _rollback_restart(touched)
        ok2, detail2 = _healthy(timeout=max(60, HEALTH_TIMEOUT_SECS // 2))
        ok2 = ok2 and not reload_errors
        if reload_errors:
            detail2 = "; ".join(reload_errors) + (f"; health: {detail2}" if detail2 else "")
        _audit("rolled_back", back_to=prev0[:12], recovered=ok2,
               health=detail2[:120])
        for m in merged:
            _settle(m["approval_id"], "rolled_back",
                    f"unhealthy after batch {batch} landed {landed[:12]} "
                    f"({detail[:160]}); reset to {prev0[:12]}; recovered={ok2}",
                    prev0)
            _broadcast_shipped(
                m["branch"], landed, m["commits"], m["approver"],
                rolled_back=True,
                detail=(f"Neo was unhealthy after the batch merge "
                        f"({detail[:120]}); the whole batch was reset to "
                        f"{prev0[:12]} — the box cannot say which branch hurt "
                        f"it. Recovered: {'yes' if ok2 else 'NO — a human is needed.'}"))
            results.append({"branch": m["branch"], "ok": False,
                            "environmental": False, "rolled_back": True,
                            "refused": (f"batch ROLLED BACK to {prev0[:12]}: "
                                        f"{detail[:200]}")[:600]})
        return results, []


def _bisect_red(branches: list[str], *, approver: str | None, batch: str,
                restart: bool = True, red_reason: str = "", path: str = "",
                combine=None) -> list[dict]:
    """A RED combined run, split instead of ground serially.
    The old fallback re-entered the deploy lock once PER BRANCH at the
    back of the queue, re-running the ~55 min gate each time — one bad branch
    in ten cost ten hours. Here each half is re-gated AS A BATCH: a green half
    ships (one gate, one restart), a red half splits again, and a single red
    branch IS the culprit — refused with the combined run's failure, no
    further gate. ~2·log2(N) runs, not N.

    A rollback stops everything (the box just proved a promotion can hurt
    it); an environmental refusal keeps every remaining approval open."""
    combine = combine or _promote_combined
    results: list[dict] = []
    if len(branches) == 1:
        b = branches[0]
        reason = (f"{b} turns the gate RED (bisected out of a combined batch): "
                  f"{red_reason or 'the combined suite failed'}")
        _audit("batch_bisect_culprit", branch=b, batch=batch, reason=red_reason[:300])
        _remember_content_refusal(b, reason)
        _settle_open_approval(b, "refused", reason)
        return [{"branch": b, "ok": False, "environmental": False,
                 "rolled_back": False, "refused": reason[:600], "bisected": True}]
    mid = len(branches) // 2
    halves = [branches[:mid], branches[mid:]]
    for i, half in enumerate(halves):
        sub = f"{batch}-b{path}{'AB'[i]}"
        rest = [b for h in halves[i + 1:] for b in h]
        _audit("batch_bisect", batch=batch, half=sub, branches=" ".join(half))
        red: dict = {}
        try:
            done, again = combine(half, approver=approver, batch=sub,
                                  restart=restart, red=red)
        except PromotionRefused as e:
            # Only the deploy lock raises out of the combined path: the box
            # was busy, nothing was judged, every approval survives.
            reason = str(e)
            _audit("batch_env_refused", batch=sub, reason=reason[:300])
            for b in half + rest:
                _record_refusal(b, reason, approver, beside_open_approval=True)
                results.append({"branch": b, "ok": False, "environmental": True,
                                "rolled_back": False, "refused": reason[:600]})
            return results
        results.extend(done)
        if again:
            results.extend(_bisect_red(
                again, approver=approver, batch=batch, restart=restart,
                red_reason=red.get("reason") or red_reason,
                path=f"{path}{'AB'[i]}", combine=combine))
        if any(r.get("rolled_back") for r in results):
            for b in rest:
                results.append({"branch": b, "ok": False, "skipped": (
                    "batch stopped after a rollback — this branch is still "
                    "approved; the next auto-ship batch picks it up")})
            return results
    return results


def _batch_refused(branch: str, e: PromotionRefused, approver: str | None, batch: str) -> dict:
    """Put one branch's refusal on the record; the batch goes on without it."""
    reason = str(e)
    # The reason is truncated for the log line; a TEST refusal's full
    # id list rides as its own field (and in the new_test_failures
    # event the gate already wrote).
    _audit("refused", branch=branch, batch=batch, reason=reason[:300],
           **({"new_failures": e.new_failures} if e.new_failures else {}))
    rolled_back = "ROLLED BACK" in reason
    environmental = bool(getattr(e, "environmental", False))
    if not rolled_back and environmental:
        # The BOX refused (a busy deploy lock, a dirty tree, a dead
        # remote) before this branch was ever judged. The single
        # promotion has honoured that since the row-495 fix; the
        # BATCH never did, and a batch is precisely where it bites —
        # queueing behind the branch in front of you is the normal
        # case here, so burning the tap for it would make an approval
        # worth less the more branches share its run.
        _record_refusal(branch, reason, approver,
                        beside_open_approval=True)
    elif not rolled_back:
        _remember_content_refusal(branch, reason)
        _audit("content_refusal", branch=branch, batch=batch, reason=reason[:300])
        _settle_open_approval(branch, "refused", reason)
    return {"branch": branch, "ok": False, "environmental": environmental,
                    "rolled_back": rolled_back, "refused": reason[:600]}


def _promote_many_packaged(branches: list[str], *, approver: str | None, batch: str,
                           skip_tests: bool) -> list[dict]:
    """Several changes, ONE switch. One at a time cannot work here: installing
    the first restarts Neo and this process with it, leaving the rest approved
    and never run. Each is still judged alone first."""
    results, ready = [], []
    with _deploy_lock(batch):
        ok, detail = _healthy(timeout=20)
        if not ok:
            raise PromotionRefused(f"Neo is not healthy right now: {detail}", environmental=True)
        for branch in branches:
            if (skipped := _prefilter_refused(branch, batch)):
                results.append(skipped)
                continue
            try:
                ready.append(_promote_locked(branch, approver=approver, skip_tests=skip_tests,
                                             defer_finish=True))
            except PromotionSuperseded as e:
                _audit("superseded", branch=branch, batch=batch, reason=str(e)[:300])
                _settle_open_approval(branch, "superseded", str(e))
                results.append({"branch": branch, "ok": True, "superseded": str(e)[:600]})
            except PromotionRefused as e:
                results.append(_batch_refused(branch, e, approver, batch))
        if not ready:
            return results
        prev = _git("rev-parse", DEPLOY_BRANCH)
        for it in ready:
            _audit("promoting", branch=it["branch"], sha=it["sha"][:12], prev_deploy=prev[:12])
        try:
            out = _promote_packaged(ready, prev)
        except PromotionRefused as e:       # finish_local has settled every row
            return results + [{"branch": it["branch"], "ok": False, "refused": str(e)[:600],
                               "environmental": bool(getattr(e, "environmental", False)),
                               "rolled_back": "ROLLED BACK" in str(e)} for it in ready]
        results += [{"branch": b, "ok": True, "sha": out["sha"]} for b in out["shipped"]]
        results += [{"branch": b, "ok": False, "rolled_back": False, "refused": str(e)[:600]}
                    for b, e in out["refused"]]
    return results


def promote_many(branches: list[str], *, approver: str | None = None,
                 skip_tests: bool = False, restart: bool = True) -> dict:
    """Several approved branches, one run: approving a dozen waiting
    branches should be one click.

    NOT a weaker gate. Each branch goes through the FULL ``promote()`` — its
    own approval-on-record, catch-up merge with the approval carried, tests
    at both ends, restart, health check — strictly one at a time. The batch
    adds only sequencing and a legible per-branch record:

      * an ordinary REFUSAL (that branch's tests fail, its approval is
        missing) settles that branch as refused and the batch moves on —
        one bad item must not sink eleven good ones;
      * a ROLLBACK (or an unexpected crash) STOPS the batch. The box just
        proved a promotion can hurt it; shipping more onto it blind would
        make "which change did it" unanswerable. The remaining branches
        keep their approvals and wait in Settings for a fresh tap.

    When the gate actually runs (no --skip-tests) and there is more than one
    branch, the batch first tries the COMBINED path — one candidate, one
    suite run, one restart cycle (see _promote_combined). The sequential
    loop below remains the fallback: it is what a red combined run falls
    back to so the failure gets a branch's name, and what
    ECHO_BATCH_NO_COMBINE=1 forces.
    """
    batch = f"batch-{int(time.time())}-{os.getpid()}"
    _audit("batch_started", batch=batch, branches=" ".join(branches),
           approver=approver or "")
    results: list[dict] = []
    stopped: str | None = None
    pending = list(branches)
    if len(pending) > 1 and _packaged():
        try:
            results = _promote_many_packaged(pending, approver=approver, batch=batch,
                                             skip_tests=skip_tests)
        except PromotionRefused as e:   # the box, before any branch was judged
            results = [_batch_refused(b, e, approver, batch) for b in pending]
        pending = []
    if (not skip_tests and len(pending) > 1
            and _env_get("NEO_BATCH_NO_COMBINE") != "1"):
        try:
            red: dict = {}
            done, pending = _promote_combined(pending, approver=approver,
                                              batch=batch, restart=restart,
                                              red=red)
            results.extend(done)
            if pending and _env_get("NEO_BATCH_BISECT", "1") != "0":
                results.extend(_bisect_red(
                    pending, approver=approver, batch=batch, restart=restart,
                    red_reason=red.get("reason") or ""))
                pending = []
        except PromotionRefused as e:
            # Only the deploy LOCK raises out of _promote_combined (it
            # settles every other refusal itself) — the box was busy before
            # any branch was judged, so every approval survives the retry.
            reason = str(e)
            _audit("batch_env_refused", batch=batch, reason=reason[:300])
            for b in pending:
                _record_refusal(b, reason, approver, beside_open_approval=True)
                results.append({"branch": b, "ok": False, "environmental": True,
                                "rolled_back": False, "refused": reason[:600]})
            pending = []
        except Exception as e:  # noqa: BLE001 — the batch never raises
            # The combined path died somewhere unplanned. The deploy branch
            # may or may not have moved, so grinding the per-branch loop on
            # top of an unknown state would compound it — report, keep every
            # approval open for a retry, and stop.
            reason = (f"combined batch path failed: "
                      f"{type(e).__name__}: {str(e)[:300]}")
            _audit("batch_combined_error", batch=batch, error=reason[:300])
            for b in pending:
                results.append({"branch": b, "ok": False, "error": reason})
            pending = []
    for branch in pending:
        if stopped:
            results.append({"branch": branch, "ok": False, "skipped": stopped})
            continue
        if (skipped := _prefilter_refused(branch, batch)):
            results.append(skipped)
            continue
        try:
            out = promote(branch, approver=approver, skip_tests=skip_tests,
                          restart=restart, premeasure=False)
            results.append({"branch": branch, "ok": True,
                            "sha": out.get("sha"), "pushed": out.get("pushed")})
        except PromotionSuperseded as e:
            # Already shipped. Close the duplicate approval as superseded, not
            # refused — the branch is fine and a red row about it is a lie.
            reason = str(e)
            _audit("superseded", branch=branch, batch=batch, reason=reason[:300])
            _settle_open_approval(branch, "superseded", reason)
            results.append({"branch": branch, "ok": True, "superseded": reason[:600]})
        except PromotionRefused as e:
            results.append(_batch_refused(branch, e, approver, batch))
            if results[-1]["rolled_back"]:
                stopped = ("batch stopped after a rollback — this branch is "
                           "still approved; re-tap once the box is settled")
        except Exception as e:  # noqa: BLE001 — the rest must stay on the record
            _audit("batch_error", branch=branch, batch=batch,
                   error=f"{type(e).__name__}: {str(e)[:200]}")
            results.append({"branch": branch, "ok": False,
                            "error": f"{type(e).__name__}: {str(e)[:300]}"})
            stopped = ("batch stopped after an unexpected error — this branch "
                       "is still approved; re-tap once the cause is known")
    promoted = sum(1 for r in results if r.get("ok") and not r.get("superseded"))
    superseded = sum(1 for r in results if r.get("superseded"))
    _audit("batch_done", batch=batch, promoted=promoted, superseded=superseded,
           refused=sum(1 for r in results if not r.get("ok")))
    return {"ok": all(r.get("ok") for r in results), "batch": batch,
            "promoted": promoted, "superseded": superseded, "results": results}


# --- environmental refusals retry themselves ---------------------------------
# A ship was refused because /healthz timed out while the
# box digested the previous promotion's restart; the approval was preserved
# and NOTHING retried — the queue sat idle four hours until the owner re-tapped.
# once, the same thing, mid-outage. A refusal that is about the
# BOX (health probe, suite slot, CI still pending) — never a verdict
# (conflicts, red tests, missing Authorized-By) — now arms a detached retry
# after ENV_RETRY_DELAY_SECS, up to ENV_RETRY_MAX attempts, each audited.
ENV_RETRY_MAX = int(_env_get("NEO_PROMOTE_ENV_RETRY_MAX", "3"))
ENV_RETRY_DELAY_SECS = int(_env_get("NEO_PROMOTE_ENV_RETRY_DELAY", "300"))


def _spawn_detached(argv: list[str], *, delay: int) -> int:
    """Run ``argv`` in its own session after ``delay`` seconds; returns the
    pid. Separate so tests can replace it."""
    cmd = ["bash", "-c", "sleep " + str(int(delay)) + "; exec \"$@\"", "--", *argv]
    p = subprocess.Popen(cmd, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    return p.pid


def _maybe_arm_env_retry(a, out: dict, *, spawn=None) -> dict | None:
    """After a ship attempt: if it was refused for an ENVIRONMENTAL reason,
    schedule the same ship again. Returns what was armed, or None."""
    if out.get("ok") or not out.get("environmental"):
        return None
    attempt = int(getattr(a, "env_retry_attempt", 1) or 1)
    if attempt >= ENV_RETRY_MAX:
        _audit("env_refusal_retry_exhausted", branch=a.branch, attempts=attempt)
        print(f"[promote] environmental refusal #{attempt}: not retrying "
              f"(NEO_PROMOTE_ENV_RETRY_MAX={ENV_RETRY_MAX})", file=sys.stderr)
        return None
    argv = [sys.executable, os.path.abspath(__file__), "--branch", a.branch,
            "--env-retry-attempt", str(attempt + 1)]
    if a.approver:
        argv += ["--approver", a.approver]
    if a.task:
        argv += ["--task", str(a.task)]
    if a.no_restart:
        argv.append("--no-restart")
    if getattr(a, "check", False):
        # A PREVIEW retries as a preview. A --check that ran out the CI wait
        # (the common case: run right after a push, the web leg still going) used
        # to be excluded outright, so the card sat on "running" and nobody
        # re-measured. Re-running it with --check keeps it a preview: a retry
        # must never turn a check into a ship.
        argv.append("--check")
    pid = (spawn or _spawn_detached)(argv, delay=ENV_RETRY_DELAY_SECS)
    armed = {"branch": a.branch, "attempt": attempt + 1, "in_secs": ENV_RETRY_DELAY_SECS,
             "pid": pid}
    _audit("env_refusal_retry_armed", **armed, reason=str(out.get("refused", ""))[:200])
    print(f"[promote] environmental refusal #{attempt} — retrying in "
          f"{ENV_RETRY_DELAY_SECS}s (attempt {attempt + 1}/{ENV_RETRY_MAX}, pid {pid})",
          file=sys.stderr)
    return armed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--branch")
    ap.add_argument("--batch", metavar="BRANCHES",
                    help="promote several branches in one run, comma-separated. "
                         "Each goes through the full gate, one at a time; a "
                         "refusal skips that branch, a rollback stops the batch.")
    ap.add_argument("--approver")
    ap.add_argument("--check", action="store_true",
                    help="run every gate, change nothing")
    ap.add_argument("--record-approval", metavar="EMAIL",
                    help="record a super admin's approval of the branch head")
    ap.add_argument("--sha", help="with --record-approval: the exact commit being "
                                  "approved; refused if the branch head differs")
    ap.add_argument("--check-provenance", action="store_true",
                    help="fetch + branch-shape, Authorized-By and fast-forward "
                         "gates only (seconds, no tests); prints JSON. The app "
                         "calls this before recording an approval.")
    ap.add_argument("--skip-tests", action="store_true",
                    help="emergency only; recorded in the audit log")
    ap.add_argument("--no-restart", action="store_true")
    ap.add_argument("--retire", metavar="EMAIL",
                    help="a super admin declares the branch dead: delete it on origin, record it")
    ap.add_argument("--reason", default="", help="with --retire: why")
    ap.add_argument("--task", type=int, metavar="N",
                    help="the thread this branch came from: the approval card "
                         "is posted there, and 'Ask Neo to resolve' returns there")
    ap.add_argument("--recover", action="store_true",
                    help="the box is DOWN because of its branch: skip the "
                         "health pre-flight, since this promotion is the fix")
    ap.add_argument("--autonomy", action="store_true",
                    help="print the earned-autonomy ledger (clean-promotion "
                         "streak per change class) and exit")
    ap.add_argument("--finish-pending", action="store_true",
                    help="complete a promotion whose engine died after the "
                         "merge (run from postdeploy_smoke.sh); no-op when "
                         "nothing is stranded")
    ap.add_argument("--finish-local", metavar="JSON",
                    help="internal: the updater reports a local change's outcome")
    ap.add_argument("--env-retry-attempt", type=int, default=1, metavar="N",
                    help="internal: which automatic retry of an environmental "
                         "refusal this run is (1 = the original attempt)")
    a = ap.parse_args(argv)
    if a.autonomy:
        print(json.dumps(autonomy_table(), indent=2))
        return 0
    if a.finish_pending:
        return finish_pending()
    if a.finish_local:
        finish_local(json.loads(a.finish_local))
        return 0
    if _packaged() and (a.branch or a.batch):
        try:
            if _pkg()._lm().mods_allowed() is False:
                raise PromotionRefused("changing Neo's own code is off on this server",
                                       environmental=True)
            with _pkg_refusals():
                _pkg().setup(REPO, _paths().data())
        except PromotionRefused as e:
            print(f"\nREFUSED: {e}\n", file=sys.stderr)
            for b in [a.branch] if a.branch else a.batch.split(","):
                _record_refusal(b.strip(), str(e), a.approver, beside_open_approval=True)
            return 3
    # True only on the path that actually runs a promotion, so a refusal out
    # of --check-provenance / --record-approval never closes an approval that
    # a running promotion is working from.
    promoting = False
    if not a.branch and not a.batch:
        ap.error("--branch (or --batch) is required")
    # Any run that will execute gates gets the lifecycle hooks: "launched"
    # (pid) on the record now, a terminal "killed" if this process dies
    # before a verdict. Not for the metadata paths (--retire,
    # --check-provenance, --record-approval), which are over in seconds and
    # write their own outcomes.
    gate_run = not (a.retire or a.check_provenance or a.record_approval)
    if a.batch:
        # The batch never raises out of promote_many — every branch's outcome
        # is IN the result. Exit 3 when anything did not ship, so a caller
        # that only reads the exit code still knows to look.
        branches = [b.strip() for b in a.batch.split(",") if b.strip()]
        if not branches:
            ap.error("--batch names no branches")
        _arm_lifecycle(branches, promoting=True)
        out = promote_many(branches, approver=a.approver, skip_tests=a.skip_tests,
                           restart=not a.no_restart)
        _lifecycle_done()
        print(json.dumps(out, indent=2))
        return 0 if out["ok"] else 3
    if gate_run:
        _arm_lifecycle([a.branch], promoting=not a.check)
    if a.task:
        remember_branch_task(a.branch, a.task)
    try:
        if a.retire:
            print(json.dumps(retire_branch(a.branch, actor=a.retire, reason=a.reason)))
            return 0
        if a.check_provenance:
            sha, commits = _check_provenance(a.branch, catch_up_as=a.approver)
            out = {"ok": True, "branch": a.branch, "sha": sha, "commits": len(commits)}
            cu = _LAST_CATCH_UP.get(a.branch)
            if cu and cu["to"] == sha:
                out["caught_up_from"] = cu["from"]
            print(json.dumps(out))
            return 0
        if a.record_approval:
            _git("fetch", "--quiet", "origin", a.branch)
            sha = _git("rev-parse", f"origin/{a.branch}")
            if a.sha and not sha.startswith(a.sha):
                raise PromotionRefused(
                    f"branch moved: you approved {a.sha[:12]} but the head is "
                    f"{sha[:12]} — re-check and approve the new head.")
            rid = record_approval(a.branch, sha, a.record_approval)
            print(json.dumps({"ok": True, "approval_id": rid, "branch": a.branch,
                              "sha": sha}))
            return 0
        promoting = not a.check
        if a.check and a.task:
            # THE CARD APPEARS WHEN THE CHECK STARTS, not only when it ends.
            # A full gate run takes ~20 minutes behind a serialized box-wide
            # slot, and until now the thread showed NOTHING for all of it,
            # and a killed check left no card at all.
            # Post it first, pinned to the head being measured; the verdict
            # refreshes the same card in place below. Tapping early is safe:
            # Approve & ship runs every gate itself.
            try:
                post_approval_card(a.task, a.branch,
                                   extra={"check_status": "running"})
            except Exception as e:  # noqa: BLE001 — cosmetic, never blocks
                print(f"[promote] could not pre-post the card: {e}",
                      file=sys.stderr)
        out = promote(a.branch, approver=a.approver, check_only=a.check,
                      skip_tests=a.skip_tests, restart=not a.no_restart,
                      recover=a.recover)
        armed = _maybe_arm_env_retry(a, out)
        if armed:
            out["retry_armed"] = armed
        if a.task and out.get("blocked_on"):
            # The preview found everything green but the approval: the card IS
            # the ask. Posting it here means a turn that only ran --check still
            # leaves the button in the thread, whether or not the model also
            # emitted the marker.
            try:
                post_approval_card(a.task, a.branch, out.get("sha"),
                                   extra={"check_status": "passed",
                                          **({"e2e": _LAST_E2E_NOTE} if _LAST_E2E_NOTE else {})})
                out["approval_card"] = f"posted to task {a.task}"
            except Exception as e:  # noqa: BLE001
                out["approval_card"] = f"could not post: {e}"
            # AND ACTUALLY TELL A SUPER ADMIN. This is the unattended path
            # (CLAUDE.md's documented "Then SHIP it" flow runs exactly this
            # --check --task N) — posting a bell-only card here and stopping
            # once left a card silent until the owner
            # happened to find it. Shares the same dedupe as a real
            # refused promote attempt, so this and a later real attempt on
            # the same sha don't double-ask.
            try:
                notified = _notify_approval_waiting(
                    a.branch, out.get("sha") or "", out.get("commit_shas") or [])
                if notified:
                    out["notified"] = notified
            except Exception as e:  # noqa: BLE001 — the card still stands
                _audit("notify_failed", branch=a.branch, error=str(e)[:160])
        elif a.task and a.check:
            # A green check whose approval already exists: clear the
            # "running" state too, or the pre-posted card wears it forever.
            with contextlib.suppress(Exception):
                post_approval_card(a.task, a.branch, out.get("sha"),
                                   extra={"check_status": "passed",
                                          **({"e2e": _LAST_E2E_NOTE} if _LAST_E2E_NOTE else {})})
        print(json.dumps(out, indent=2))
        _lifecycle_done()
        return 0
    except PromotionSuperseded as e:
        # Exit 0: there is nothing to ship and nothing wrong.
        print(f"\nALREADY SHIPPED: {e}\n", file=sys.stderr)
        _audit("superseded", branch=a.branch, reason=str(e)[:300])
        _settle_open_approval(a.branch, "superseded", str(e))
        _lifecycle_done()
        return 0
    except PromotionRefused as e:
        _lifecycle_done()  # the refusal below IS the verdict, on both stores
        print(f"\nREFUSED: {e}\n", file=sys.stderr)
        nf = getattr(e, "new_failures", None) or {}
        # reason is truncated for the log line; a TEST refusal's full id list
        # rides as its own field so the record can always name every test.
        _audit("refused", branch=a.branch, reason=str(e)[:300],
               **({"new_failures": nf} if nf else {}))
        if not getattr(e, "environmental", False) and not (
                a.check_provenance or a.record_approval or a.retire):
            # On the PERSISTENT record: the next batch must see a
            # refusal this process found, --check included.
            record_content_refusal(a.branch, str(e))
        if getattr(e, "environmental", False) and not (
                a.check_provenance or a.record_approval or a.retire):
            # promote() RAISES its refusals; it never returns the
            # {"ok": False, "environmental": True} dict the success path hands
            # _maybe_arm_env_retry. So previously, no
            # single-branch environmental refusal — CI still pending, health
            # probe timeout, dirty tree — ever armed the retry the comments
            # promised: promotions.jsonl has no env_refusal_retry_armed row.
            # Arm it here, where the refusal actually lands.
            with contextlib.suppress(Exception):
                _maybe_arm_env_retry(a, {"ok": False, "environmental": True,
                                         "refused": str(e)})
        if nf and (tn := a.task or task_for_branch(a.branch)):
            # Put the FULL list on the approval card too, so "Ask Neo to
            # resolve" (and the approver) can see every new failure, not the
            # 30 the message named. Best effort — the refusal stands either way.
            try:
                post_approval_card(tn, a.branch,
                                   extra={"new_test_failures": nf,
                                          "check_status": "refused"})
            except Exception as ce:  # noqa: BLE001
                print(f"[promote] could not put the failing tests on the card:"
                      f" {ce}", file=sys.stderr)
        # CLOSE THE APPROVAL THIS RUN CONSUMED. promote_many has done this
        # since the ghost cards — but the SINGLE promotion, the
        # one the Approve & ship button actually launches, never did. So an
        # ordinary refusal left its row 'approved' with decided_at NULL, and
        # every surface that reads "an open approval" as "a promotion is
        # running" called the branch in-flight for the next six hours.
        # A branch refused on a failing test; half an hour later
        # the owner's tap came back "a promotion of this branch is already
        # running" while the panel showed nothing running — because nothing
        # was. Not for a PREVIEW (--check consumes no approval) and not after
        # a ROLLBACK, which keeps its approval for a re-tap: the same two
        # exceptions the batch path makes.
        if promoting and "ROLLED BACK" not in str(e):
            if getattr(e, "environmental", False):
                # The BOX refused (dirty tree, dead remote, failing probe)
                # before the branch was judged, so the tap survives: the
                # refusal goes on the ledger as its own row and the approval
                # stays open for the retry. Burning it here is how row 495's
                # approval became 'refused' over a dirty deployed tree while
                # the sha the owner approved was never found wanting.
                _record_refusal(a.branch, str(e), a.approver,
                                beside_open_approval=True)
            else:
                _settle_open_approval(a.branch, "refused", str(e))
        elif a.check_provenance or a.record_approval:
            # The TAP refused before any approval row existed (a conflicting
            # catch-up, a commit with no authorizer, a moved head). Without
            # this the outcome never reaches the table every status surface
            # reads, and the card goes back to "loading" on the next reload.
            _record_refusal(a.branch, str(e), a.approver or a.record_approval)
        if a.task and a.check and "not a fast-forward" in str(e):
            # Behind the deploy branch is not a defect the approver needs to
            # act on — the tap catches it up (merge forward, signed). So the
            # preview still leaves the button in the thread; the three
            # branches waiting were all "behind" and got no card.
            try:
                post_approval_card(a.task, a.branch)
                print(f"[promote] approval card posted to task {a.task} (branch is "
                      "behind; approving catches it up)", file=sys.stderr)
            except Exception as ce:  # noqa: BLE001
                print(f"[promote] could not post the approval card: {ce}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
