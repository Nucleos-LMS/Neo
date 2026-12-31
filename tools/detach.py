#!/usr/bin/env python3
"""Run long work so it survives the turn — and comes back when it is done.

The ONE launcher for any job that outlives a Neo turn (test sweeps,
builds, crawls, fan-outs). ``neo/core/detach_guard.py`` refuses the
harness-backgrounded alternatives and points here.

Why every older way failed (all):

* ``Bash run_in_background`` / background subagents are reaped with the
  turn's process tree when the turn ends. one task's staging suite died
  that way and no result ever came back.
* ``setsid nohup … &`` from a turn survives the turn, but the process is
  still in the session worker unit's (``neo-sessions.service``) cgroup and that unit is
  ``KillMode=control-group``: every promotion restart kills it.
* Even a job that survives has no way to say "I'm done" — the thread goes
  quiet until a human asks "why'd you stop?".

So:

1. ``launch`` (inside a turn) writes the job under
   ``<cwd>/.echo-jobs/<name>/`` and queues it in a per-user spool. It books a
   FALLBACK check-in reminder on this task (default 45 min) and makes sure a
   single cron line (``detach.py spool``, every minute) exists.
2. ``spool`` (cron) starts queued jobs from CRON's cgroup — outside every
   neo-* unit, so no restart can take them down — and notices jobs that
   died without finishing.
3. ``_run`` runs the command, writes ``exit`` and ``DONE``, then books an
   immediate reminder on the task: a fired reminder is a real TURN in the
   thread (neo/web/routes/tasks._deliver_reminder), so Neo wakes up, reads
   the result and reports it. The fallback check-in is cancelled.
4. ``rearm`` (from a check-in turn) books the next check-in and refreshes the
   stored turn token, so a job longer than the token's 6h life can still
   report back.

If cron cannot be used (no crontab for this user), ``launch`` starts the job
directly with setsid and SAYS that it will not survive a service restart.

Usage:
    detach.py launch NAME [--check-in-min 45] [--cwd DIR] [--wait-start SECS] [--mem 6G] -- CMD ...
    detach.py status [NAME] [--cwd DIR]
    detach.py startcheck NAME [--cwd DIR]   # why a job has not started
    detach.py rearm NAME [--check-in-min 45] [--cwd DIR]
    detach.py spool                      # cron only
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import shlex
import signal
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)


def _carry(src, dst, names) -> None:
    """Copy each non-empty ``names`` value from ``src`` to ``dst``. A NEO_ name
    is read NEO_-first-then-ECHO_ and written under BOTH spellings (MIRROR,
    lane neoenv): a job env saved before the rename only has the ECHO_ twin,
    and a reader on either side of the rename must see the same value. The
    turn token is the exception — turn_principal owns its legacy mirror."""
    for k in names:
        if k.startswith("NEO_") and k != "NEO_TURN_TOKEN":
            v = _env_get(k, None, src)
            if v:
                dst[k] = dst["ECHO_" + k[4:]] = v
        elif src.get(k):
            dst[k] = src[k]

ROOT = Path(__file__).resolve().parents[1]


def _layout(tree: Path) -> dict:
    """KEY=VALUE pairs from ``<tree>/.neo-layout`` (the file the installer
    drops into the code dir; {} when absent). Read here, stdlib-only, so the
    worker's trust decisions come from the INSTALLED tree, never from an env
    the launcher wrote."""
    out: dict = {}
    try:
        for line in (Path(tree) / ".neo-layout").read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('"').strip("'")
            if v:
                out[k.strip()] = v
    except OSError:
        pass
    return out


def _deployed_root() -> Path | None:
    """The deployed code dir (NEO_HOME): this tree's .neo-layout, else the
    NEO_HOME env. None in a bare checkout with neither (a developer tree or
    a test worktree, which is never the deployed copy)."""
    v = _layout(ROOT).get("NEO_HOME") or (os.environ.get("NEO_HOME") or "").strip()
    return Path(v) if v else None


_DEPLOYED_ROOT = _deployed_root()
DEPLOYED = (_DEPLOYED_ROOT or ROOT) / "tools" / "detach.py"
_DEFAULT_DEPLOYED = DEPLOYED
JOBS_DIRNAME = ".echo-jobs"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CRON_TAG = "# echo-detach-spool"
# What a job inherits. The turn's env is already scrubbed to an allowlist;
# this keeps it, minus nothing — the job IS the turn's work, continued.
ENV_FILE = "env.json"



def _legacy_token(env: dict) -> dict:
    """A job launched before the NEO_TURN_TOKEN rename saved its
    token under ECHO_TURN_TOKEN; carry it forward so its finish-wake still lands."""
    if env.get("ECHO_TURN_TOKEN") and not env.get("NEO_TURN_TOKEN"):
        env = dict(env, NEO_TURN_TOKEN=env["ECHO_TURN_TOKEN"])
    return env

def _service_jobs_dir() -> Path:
    """paths.jobs_dir() without importing neo (stdlib-only): NEO_JOBS_DIR,
    else <NEO_DATA>/jobs, NEO_DATA from the env or this tree's .neo-layout,
    else <tree>/.neo-data."""
    v = (os.environ.get("NEO_JOBS_DIR") or "").strip()
    if v:
        return Path(v)
    data = (os.environ.get("NEO_DATA") or "").strip() or _layout(ROOT).get("NEO_DATA")
    return (Path(data) if data else (_DEPLOYED_ROOT or ROOT) / ".neo-data") / "jobs"


def _is_service_user() -> bool:
    try:
        import pwd
        me = pwd.getpwuid(os.getuid()).pw_name
    except Exception:  # noqa: BLE001
        return False
    want = ((os.environ.get("NEO_USER") or "").strip()
            or _layout(ROOT).get("NEO_USER") or "neo")
    return me == want


def _spool_dir() -> Path:
    """NEO_DETACH_SPOOL, else the service user's spool under the jobs dir
    (<NEO_DATA>/jobs/spool), else — an isolated turn's pool account, which
    cannot write NEO_DATA — the one under its own (workspace) HOME."""
    d = _env_get("NEO_DETACH_SPOOL")
    if d:
        return Path(d)
    if _is_service_user():
        return _service_jobs_dir() / "spool"
    return Path(os.path.expanduser(os.path.join("~", JOBS_DIRNAME, "spool")))


def _now() -> int:
    return int(time.time())


def _job_dir(cwd: Path, name: str) -> Path:
    return cwd / JOBS_DIRNAME / name


def _read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


# SHARED-WORKSPACE MODES (multiuser.md BROKEN 3). A task workspace
# is shared through named-user ACLs (the member's pool account AND ``echo``),
# and on an ACL'd file the group bits ARE the mask: a 0700 job dir or a file
# cut down by the turn's umask leaves ``user:echo`` with an effective ``---``,
# so the owner's turns and the start check could not read a member's
# job.json. Job dirs are 0770 and job files 0660, set explicitly (fchmod), so
# no umask can narrow them. Saved values stay 0600 on purpose and are not in the
# job dir at all: see "where the values live".
DIR_MODE = 0o770
FILE_MODE = 0o660


def _write_json(p: Path, data, mode: int = FILE_MODE) -> None:
    tmp = p.with_suffix(p.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.fchmod(fd, mode)  # the umask must not narrow it
    except OSError:
        pass
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, p)


def _write_text(p: Path, text: str, mode: int = FILE_MODE) -> None:
    """``Path.write_text`` with a fixed mode (see FILE_MODE)."""
    p.write_text(text)
    try:
        os.chmod(p, mode)
    except OSError:
        pass


# ---------------------------------------------------- where the values live
#
# A job saves the environment it is started with, live keys included. In older
# releases that was <job dir>/env.json. 0600 keeps other accounts out, but
# workers run as THIS account, and a search or a wildcard over the job dir
# would put the values into their session records. So nothing in the job dir
# holds a value any more:
#
# * the values are in a 0700 directory of their own (_new_store); env.json in
#   the job dir only points at it and lists the names that were set;
# * once the job has started they are cut down to KEEP_ENV, what its wake, its
#   revokes and its clients still read;
# * they are deleted when the job is over and has nothing left to send.
#
# A job of an older release has its values in env.json itself. _sdir() is the
# job dir for such a job, so everything below reads both. One still queued is
# moved when it starts. One already running keeps KEEP_ENV there, because its
# old runner reads that file at the end; the cron tick removes the rest at
# once, and those when it is over. An older ``rearm`` (a worker that outlived
# the update) writes fresh tokens into env.json next to the pointer: they win
# on a read, and the tick moves them out.
# Both values of the pointer are strings: an older release may Popen with it.
# neo.core.job_credential.current_token() reads the same shape.
ENV_REF = "NEO_JOB_ENV_VALUES"
ENV_NAMES = "NEO_JOB_ENV_NAMES"
SERVICE_STORE = "job-secrets"
POOL_STORE = ".neo-job-secrets"
STORE_DIRS = (SERVICE_STORE, POOL_STORE)
STORE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*-[0-9a-f]{16}$")
KEEP_ENV = frozenset({"NEO_TURN_TOKEN", "ECHO_TURN_TOKEN", "NEO_TURN_STORE_URL",
                      "ECHO_TURN_STORE_URL", "NEO_TASK_NUMBER", "ECHO_TASK_NUMBER",
                      "VULCAN_SESSION_SECRET", "VULCAN_PORT", "NEO_JOB_TOKEN"})


def _new_store(name: str) -> Path:
    """An empty private directory for one job's values. The service user's are
    under NEO_DATA. A pool account's are under its own (workspace) HOME, never
    a shared place like /var/tmp: the account is reused for other members. The
    ``.echo-jobs`` level there is the shape by which the web hand-off knows a
    job's credential files (neo/web/routes/tasks.py _is_job_secret)."""
    homes = [Path(os.path.expanduser("~")) / POOL_STORE / JOBS_DIRNAME]
    if _is_service_user():
        homes.insert(0, _service_jobs_dir().absolute().parent / SERVICE_STORE)
    for home in homes:
        sd = home / f"{name}-{uuid.uuid4().hex[:16]}"
        try:
            home.mkdir(mode=0o700, parents=True, exist_ok=True)
            sd.mkdir(mode=0o700)
            return sd
        except OSError as e:
            err = e
    raise err


def _store_at(ref) -> Path | None:
    """``ref`` as a store directory, or None when it is not the shape
    _new_store makes: a pointer never names any other place to read or clear."""
    p = Path(ref) if isinstance(ref, str) and ref else None
    if (p is None or not p.is_absolute() or ".." in p.parts or not STORE_ID.match(p.name)
            or p.is_symlink()):
        return None
    home = p.parent.parent if p.parent.name == JOBS_DIRNAME else p.parent
    return p if home.name in STORE_DIRS else None


def _env_file(jd: Path) -> dict:
    got = _read_json(Path(jd) / ENV_FILE, None)
    return got if isinstance(got, dict) else {}


def _values(raw: dict) -> dict:
    return {k: v for k, v in raw.items() if k not in (ENV_REF, ENV_NAMES)}


def _sdir(jd: Path) -> Path:
    """Where this job's values are: its store, or the job dir (older jobs)."""
    return _store_at(_env_file(jd).get(ENV_REF)) or Path(jd)


def _read_env(jd: Path) -> dict:
    """The job's saved environment ({} when there is none to read)."""
    raw = _env_file(jd)
    sd = _store_at(raw.get(ENV_REF))
    kept = _read_json(sd / ENV_FILE, None) if sd else None
    return {**(kept if isinstance(kept, dict) else {}), **_values(raw)}


def _save_env(jd: Path, sd: Path, env: dict) -> None:
    jd = Path(jd)
    if sd != jd:
        names = set((_env_file(jd).get(ENV_NAMES) or "").split(",")) | set(env)
        _write_json(sd / ENV_FILE, env, mode=0o600)
        env = {ENV_REF: str(sd), ENV_NAMES: ",".join(sorted(names - {""}))}
    _write_json(jd / ENV_FILE, env, mode=0o600)


@contextlib.contextmanager
def _edit_env(jd: Path):
    """Read-modify-write of the saved environment; moves anything an older
    release put in the job dir to the store. Never held while talking to the
    host. (_edit_creds may be taken inside it, not the other way round.)"""
    jd = Path(jd)
    with _flock(jd / (ENV_FILE + ".lock"), wait=True):
        sd, env = _sdir(jd), _read_env(jd)
        strays = _values(_env_file(jd)) if sd != jd else {}
        if strays:
            old = (_read_json(sd / ENV_FILE, None) or {}).get(JOB_CRED_ENV)
            with _edit_creds(jd) as creds:    # also moves an older prior_creds.json
                if old != env.get(JOB_CRED_ENV):
                    _keep_cred(creds, old, None)
        before = dict(env)
        yield env
        if strays or env != before:
            _save_env(jd, sd, env)


def _trim(env: dict) -> None:
    for k in [k for k in env if k not in KEEP_ENV]:
        del env[k]


def _tidy(jd: Path) -> None:
    """For the cron tick, on a running job: see the note on older releases."""
    left = _values(_env_file(jd))
    if not left or (_sdir(jd) == Path(jd) and set(left) <= KEEP_ENV):
        return
    try:
        with _edit_env(jd) as env:
            _trim(env)
    except OSError:
        pass  # the next tick


def _drop_store(sd: Path | None) -> None:
    if sd is None:
        return
    for n in (ENV_FILE, PRIOR_CREDS_FILE):
        for f in (sd / n, sd / (n + ".tmp")):
            try:
                f.unlink()
            except OSError:
                pass
    try:
        sd.rmdir()
    except OSError:
        pass


def _drop_values(jd: Path) -> None:
    """The job is over and has nothing left to send: no value outlives it, only
    the names. Never raises."""
    jd = Path(jd)
    try:
        with _flock(jd / (ENV_FILE + ".lock"), wait=True):
            raw = _env_file(jd)
            sd = _store_at(raw.get(ENV_REF))
            if sd or _values(raw):
                names = set((raw.get(ENV_NAMES) or "").split(",")) | set(_values(raw))
                _write_json(jd / ENV_FILE, {ENV_NAMES: ",".join(sorted(names - {""}))},
                            mode=0o600)
                _drop_store(sd)
    except OSError:
        pass


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except (ProcessLookupError, ValueError, TypeError):
        return False
    except PermissionError:
        return True
    # A zombie is not alive.
    try:
        st = Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0]
        return st != "Z"
    except Exception:  # noqa: BLE001
        return True


# ---------------------------------------------------------------- reminders

# TURN TOKEN RENEWAL. env.json keeps the token the
# launching turn had (or the last rearm's), and it lives 6h from when that
# SESSION was created, so a job that outlives it used to book its finish /
# died wake with a dead token: /internal/turn/store answered
# turn_token_invalid and the thread never woke. Every post-fix refusal in
# turn_audit was one of these.
# The runner already reads the session secret from the deployed service .env
# to verify who a job bills (verified_requester); it re-mints a SHORT token
# with it, for exactly the principal the expired one names, and only when
# that token is genuine, is this job's task, matches the job's requester, and
# was still alive when the job was queued. It never widens who the job is.
RENEW_MARGIN_SECS = 10 * 60      # renew a token this close to expiry too
RENEWED_TTL_SECS = 60 * 60       # enough for the wake + cancel that follow
RENEW_MAX_AGE_SECS = 30 * 86400  # covers the 17-day case we have seen; older tokens stay refused


def _renew_turn_token(env: dict, job: dict, repo: Path | None = None,
                      now: int | None = None) -> tuple[dict, str | None]:
    """``(env', note)``. env' carries a fresh NEO_TURN_TOKEN when the saved
    one is a genuine token for THIS job that has expired (or is about to);
    otherwise env unchanged. ``note`` says what happened (None = nothing to
    do). Never raises; the token and secret are never logged."""
    env = _legacy_token(dict(env or {}))
    tok = (env.get("NEO_TURN_TOKEN") or "").strip()
    if not tok:
        return env, None
    now = int(_now() if now is None else now)
    try:
        tp = _neo("neo.core.turn_principal")
        secret = _neo("neo.core.spawn_options").service_env_value(
            "VULCAN_SESSION_SECRET", REPO if repo is None else repo)
    except Exception as e:  # noqa: BLE001
        return env, f"token renewal unavailable: {type(e).__name__}"
    if not secret:
        # An isolated turn user's cron cannot read the service .env.
        return env, "token renewal unavailable: no service secret readable"
    key = secret.encode("utf-8")
    p, why = tp.check(tok, now=now, secret=key, allow_expired=True)
    if not p:
        return env, f"token not renewable: {why}"
    exp = int(p["expires_at"])
    if exp - now > RENEW_MARGIN_SECS:
        return env, None  # still good
    try:
        if int(p["task_number"]) != int(job.get("task_number")):
            return env, "token not renewable: signed for another task"
    except (TypeError, ValueError):
        return env, "token not renewable: job has no task"
    hint = (job.get("requester") or "").strip().lower()
    if hint and hint != (p.get("requester") or ""):
        return env, "token not renewable: requester does not match the job"
    if exp < int(job.get("created_at") or 0):
        return env, "token not renewable: already expired when the job was queued"
    if now - exp > RENEW_MAX_AGE_SECS:
        return env, "token not renewable: expired too long ago"
    fresh = tp.mint(int(p["task_number"]), p.get("requester"),
                    ttl_secs=RENEWED_TTL_SECS, now=now, secret=key)
    env["NEO_TURN_TOKEN"] = fresh
    env.pop("ECHO_TURN_TOKEN", None)  # the stale legacy twin must not win anywhere
    return env, "turn token renewed"


def _note_outage(job: dict, e: Exception) -> bool:
    """True when ``e`` means the turn store did not answer (as opposed to
    refusing). Left on the job for ``_flush_wakes``, which tries again."""
    if not getattr(e, "turn_store_unreachable", False):
        return False
    job[OUTAGE] = {"maybe_sent": bool(getattr(e, "maybe_sent", True)), "error": str(e)}
    return True


def _wake(job: dict, text: str, *, delay: int, env: dict | None = None,
          retry_since: int | None = None):
    """Book a reminder on the job's task, one attempt. Returns the reminder id
    or None. Never raises — a refusal is logged into the job, an outage is
    left for ``_flush_wakes`` to retry."""
    hook = _env_get("NEO_DETACH_FAKE_WAKE")
    if hook:  # tests: append the call instead of touching any store
        try:
            n = sum(1 for _ in open(hook, encoding="utf-8"))
        except OSError:
            n = 0
        with open(hook, "a", encoding="utf-8") as f:
            f.write(json.dumps({"text": text, "delay": delay, "id": n + 1,
                                "task": job.get("task_number")}) + "\n")
        return n + 1  # distinct ids, so a test can tell WHICH one was cancelled
    tn = job.get("task_number")
    if not tn:
        return None
    saved = dict(os.environ)
    note = None
    try:
        if env:
            env, note = _renew_turn_token(env, job)
            _carry(env, os.environ, ("NEO_TURN_TOKEN", "NEO_TURN_STORE_URL",
                                     "NEO_TASK_NUMBER", "VULCAN_SESSION_SECRET"))
        for p in (str(ROOT), str(ROOT / "tools")):
            if p not in sys.path:
                sys.path.insert(0, p)
        from neo_turn_store import principal, turn_store  # noqa: WPS433
        from neo.core import reminders  # noqa: WPS433

        # WHO the wake runs for: the job's requester, which the job carries
        # explicitly. A token for someone else is refused rather than
        # booked under whichever name happened to be in the env.
        job_req = (job.get("requester") or "").strip().lower()
        tok_req = (principal().get("requester") or "").strip().lower()
        if job_req and tok_req and job_req != tok_req:
            job.setdefault("wake_errors", []).append(
                f"{_now()} requester mismatch: token for {tok_req}, job for {job_req}")
            return None
        who = job_req or tok_req or None
        r = reminders.schedule(turn_store(), user_email=who, text=text,
                               at_epoch=_now() + max(30, int(delay)),
                               task_number=int(tn),
                               # Neo's own wake-up: a turn, never a ping.
                               audience="agent",
                               **({"retry_since": retry_since} if retry_since else {}))
        return r.get("id")
    except Exception as e:  # noqa: BLE001
        if _note_outage(job, e):
            return None
        job.setdefault("wake_errors", []).append(
            f"{_now()} {type(e).__name__}: {e}" + (f" [{note}]" if note else ""))
        return None
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _cancel(job: dict, rid, env: dict | None = None) -> None:
    if not rid:
        return
    hook = _env_get("NEO_DETACH_FAKE_WAKE")
    if hook:  # tests: record the cancel next to the wakes
        with open(hook, "a", encoding="utf-8") as f:
            f.write(json.dumps({"cancel": rid}) + "\n")
        return
    saved = dict(os.environ)
    try:
        if env:
            env, _note = _renew_turn_token(env, job)
            _carry(env, os.environ, ("NEO_TURN_TOKEN", "NEO_TURN_STORE_URL",
                                     "VULCAN_SESSION_SECRET"))
        for p in (str(ROOT), str(ROOT / "tools")):
            if p not in sys.path:
                sys.path.insert(0, p)
        from neo_turn_store import turn_store  # noqa: WPS433

        turn_store().cancel_reminder(int(rid))
    except Exception as e:  # noqa: BLE001 — a stale check-in is harmless
        _note_outage(job, e)
    finally:
        os.environ.clear()
        os.environ.update(saved)


# OWED WAKES. A job that finished while the web service
# restarted lost its wake: one attempt, "connection refused", never retried. A
# launch in the same window lost its check-in and start check. Every wake and
# cancel now goes through a small on-disk queue in the job dir (wakes.json):
#
# * one attempt right away, as before; an outage leaves the item queued, and a
#   refusal (bad token, wrong requester) drops it at once, as before;
# * whoever is around sends what is queued: a detached ``_wakes`` helper every
#   few seconds after the job ends, and the cron tick every minute. A lock lets
#   one sender work at a time, in order, so a cancel never overtakes the wake
#   it belongs to;
# * once each: an item is marked "maybe sent" BEFORE it goes out, and cleared
#   only by a certain refusal to connect. A maybe-sent wake is retried with
#   ``retry_since``, which returns the first copy's id if it did land.
WAKES_FILE = "wakes.json"
OUTAGE = "_turn_store_outage"        # transient key on the in-memory job dict
WAKE_RETRY_SECS = 30 * 60            # then give up, and say so in wake_errors
WAKE_MIN_TRIES = 20                  # ...but not on the first try after a long power-off
WAKE_POLL_SECS = 5
SPOOL_SEND_SECS = 20                 # one cron tick's share of sending


@contextlib.contextmanager
def _flock(p: Path, *, wait: bool):
    """Exclusive lock on ``p``; yields False when someone holds it and
    ``wait`` is off."""
    fd = os.open(p, os.O_RDWR | os.O_CREAT, FILE_MODE)
    try:
        try:
            os.fchmod(fd, FILE_MODE)
        except OSError:
            pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


def _read_wakes(jd: Path) -> dict:
    w = _read_json(Path(jd) / WAKES_FILE, None)
    w = w if isinstance(w, dict) else {}
    return {"owed": w.get("owed") or [], "booked": w.get("booked") or {},
            "errors": w.get("errors") or []}


@contextlib.contextmanager
def _edit_wakes(jd: Path):
    """Read-modify-write of the queue. Held for file work only, never while
    talking to the server."""
    with _flock(Path(jd) / (WAKES_FILE + ".lock"), wait=True):
        w = _read_wakes(jd)
        yield w
        _write_json(Path(jd) / WAKES_FILE, w)


def _owed(jd: Path) -> list[str]:
    """The wakes still to be sent for this job (kinds, in order)."""
    return [o["kind"] for o in _read_wakes(jd)["owed"] if o["op"] == "wake"]


def _owe_wake(w: dict, kind: str, text: str, delay: int) -> None:
    w["booked"].pop(kind, None)
    w["owed"].append({"op": "wake", "uid": uuid.uuid4().hex, "kind": kind, "text": text,
                      "delay": int(delay), "at": _now() + max(30, int(delay))})


def _owe_cancel(w: dict, job: dict, kind: str, after: str | None = None) -> None:
    """Queue the end of ``kind``: a copy never sent is dropped, one that may be
    out there is looked up and cancelled. ``after``: only once that wake is
    booked (a check-in stays as the fallback when the finish wake is refused)."""
    def end(**what):
        w["owed"].append({"op": "cancel", "uid": uuid.uuid4().hex, "kind": kind,
                          **({"after": after} if after else {}), **what})

    known = [w["booked"].get(kind), job.get(f"{kind}_reminder_id")]
    w["owed"] = [o for o in w["owed"] if not (
        o["op"] == "wake" and o["kind"] == kind and not o.get("maybe"))]
    for rid in dict.fromkeys(r for r in known if r):
        end(id=rid)
    if any(o["op"] == "wake" and o["kind"] == kind for o in w["owed"]):
        end()  # its id is known once the retry finds it


def _flush_wakes(jd: Path, job: dict, env: dict | None = None) -> bool:
    """Send what is queued, in order, stopping at the first outage. True when
    nothing is owed any more. Ids land in wakes.json ``booked``; a refusal goes
    into ``job['wake_errors']`` as it always did. Never raises."""
    try:
        with _flock(Path(jd) / (WAKES_FILE + ".send"), wait=False) as mine:
            while mine:
                with _edit_wakes(jd) as w:
                    if not w["owed"]:
                        return True
                    o = w["owed"][0]
                    retry = o["since"] if o.get("maybe") else None
                    first_try = "since" not in o
                    o.setdefault("since", _now())
                    o["maybe"] = True
                    o["tries"] = int(o.get("tries") or 0) + 1
                    if o["op"] == "cancel":
                        rid = o.get("id") or w["booked"].get(o["kind"])
                        if o.get("after") and not w["booked"].get(o["after"]):
                            rid = None
                job.pop(OUTAGE, None)
                if o["op"] == "wake":
                    delay = o["delay"] if first_try else max(30, o["at"] - _now())
                    rid = _wake(job, o["text"], delay=delay,
                                **({"env": env} if env is not None else {}),
                                **({"retry_since": retry} if retry else {}))
                elif rid:
                    _cancel(job, rid, env)
                out = job.pop(OUTAGE, None)
                late = (_now() - o["since"] > WAKE_RETRY_SECS
                        and o["tries"] >= WAKE_MIN_TRIES)
                with _edit_wakes(jd) as w:
                    if out and not late:
                        for x in w["owed"]:
                            if x["uid"] == o["uid"] and not retry:
                                x["maybe"] = out["maybe_sent"]
                        return False
                    w["owed"] = [x for x in w["owed"] if x["uid"] != o["uid"]]
                    if o["op"] == "wake" and rid and not out:
                        w["booked"][o["kind"]] = rid
                if out and o["op"] == "wake":
                    job.setdefault("wake_errors", []).append(
                        f"{_now()} gave up on the {o['kind']} wake after "
                        f"{WAKE_RETRY_SECS // 60} min: {out['error']}")
    except Exception as e:  # noqa: BLE001 — a wake must never break the job
        job.setdefault("wake_errors", []).append(f"{_now()} {type(e).__name__}: {e}")
    return False


@contextlib.contextmanager
def _edit_job(jd: Path):
    """Read-modify-write of a finished job's job.json: its runner, the helper
    and the cron tick may all have something to add."""
    with _flock(Path(jd) / "job.json.lock", wait=True):
        job = _read_json(Path(jd) / "job.json", {}) or {}
        before = json.dumps(job)
        yield job
        if job and json.dumps(job) != before:
            _write_json(Path(jd) / "job.json", job)


def _to_send(jd: Path) -> bool:
    """True while this job has a wake, a cancel or a revoke still to send."""
    return bool(_read_wakes(jd)["owed"] or _revokes_due(jd))


def _flush_later(jd: Path) -> bool:
    """Send what is due, for the cron tick and the helper. They do not own a
    running job's job.json: what the wakes learned is kept in wakes.json (and,
    once the job is over, in job.json)."""
    job = _read_json(jd / "job.json", {}) or {}
    had = len(job.get("wake_errors") or [])
    env = _read_env(jd) or None
    _revoke_prior_creds(jd, env or {})
    clear = _flush_wakes(jd, job, env)
    new = (job.get("wake_errors") or [])[had:]
    if new:
        with _edit_wakes(jd) as w:
            w["errors"] += new
    if clear and (jd / "DONE").exists():
        rid = _read_wakes(jd)["booked"].get("done")
        with _edit_job(jd) as job:
            if rid and job:
                job["done_reminder_id"] = rid
    if not clear or _revokes_due(jd):
        return False
    if (jd / "DONE").exists():
        _drop_values(jd)
    return True


def cmd_wakes(jd: Path) -> int:
    """The helper: send what this job still has to send, then exit. Wakes are
    given up after WAKE_RETRY_SECS; a revoke is due until its credential
    expires (at most CRED_MAX_SECS), so this ends."""
    poll = float(_env_get("NEO_DETACH_WAKE_POLL") or WAKE_POLL_SECS)
    start = time.monotonic()
    while not _flush_later(jd):
        spent = time.monotonic() - start
        if spent > CRED_MAX_SECS or (spent > 2 * WAKE_RETRY_SECS and not _revokes_due(jd)):
            break
        time.sleep(poll if spent < WAKE_RETRY_SECS else 12 * poll)
    return 0


def _spawn_wakes(jd: Path) -> None:
    """Start the helper in its own session (the cron cgroup when cron started
    the job). It works through an open handle on the job dir, so a relaunch
    that renames the dir cannot send it to the new job's files."""
    fd = None
    try:
        fd = os.open(jd, os.O_RDONLY | os.O_DIRECTORY)
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_wakes",
                          f"/proc/self/fd/{fd}"], pass_fds=(fd,), cwd=jd,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        pass  # the cron tick still sends them
    finally:
        if fd is not None:
            os.close(fd)


def _set_aside(jd: Path, to: Path) -> None:
    """Rename a finished job's dir for a relaunch under the same name, taking
    what it still owes along: its spool entry, and the paths in its texts."""
    entries = (_spool_entries_for(jd) if (jd / "DONE").exists()
               and (_owed(jd) or _revokes_due(jd)) else [])
    jd.rename(to)
    if entries:
        with _edit_wakes(to) as w:
            for o in w["owed"]:
                if o["op"] == "wake" and not o.get("maybe"):
                    o["text"] = o["text"].replace(f"{jd}/", f"{to}/")
        for e in entries:
            _write_json(e, {**(_read_json(e, {}) or {}), "job_dir": str(to)})
    elif not (to / "DONE").exists() and not _job_alive(to):
        # It never started, or died unseen, and nothing will come back to it.
        if _owe_revokes(to, _read_json(to / "job.json", {}) or {}):
            _revoke_prior_creds(to, _read_env(to))
        _drop_values(to)


# A wake is a chance to WORK, not just to report (a check-in must start any
# unblocked work). Both wake texts send the turn to NOTES.md's open items and
# tell it to launch the next unblocked one in that same turn.
def _next_work_clause(jd: Path) -> str:
    return (f" Then read {jd.parent.parent}/NOTES.md open items: if one is "
            "unblocked and no worker is on it, LAUNCH it now (`neo detach "
            "launch`) and say what you started. A status-only reply while "
            "unblocked work waits is a defect.")


def _checkin_text(name: str, jd: Path) -> str:
    return (f"Check-in on detached job '{name}'. Run `python3 {DEPLOYED} status "
            f"{name} --cwd {jd.parent.parent}`. If it is still running, run "
            f"`python3 {DEPLOYED} rearm {name} --cwd {jd.parent.parent}` and post "
            "ONE line of status. If it finished or died, read its log and report "
            "the result to the user now." + _next_work_clause(jd))


# ------------------------------------------------------------ start proof
#
# A launch is a PROMISE, not a start. One job
# exited 127 in cron after the turn said "retrying every 30s"; another never
# got a job dir or a process at all after the turn said "building now", and
# nobody noticed for 9 minutes. So every launch books a START CHECK: an
# agent-audience reminder ~3 min out that ``_run`` cancels the moment it
# actually starts. If it fires, the job never started, and the woken turn is
# told which job, how to see what is missing, and the exact relaunch.
START_CHECK_SECS = 180
WAIT_START_MAX = 50       # --wait-start stays inside the ~60s turn budget
STALE_QUEUE_SECS = 90     # a queued job older than this missed a cron tick
# A spool tick never starts a job queued longer ago than this: the turn that
# promised it is long gone.
SPOOL_START_MAX_AGE_SECS = 6 * 3600
QUEUED_SAY = ("QUEUED, not running. Do not tell the user this job is running, "
              "building or retrying until `detach.py status {name}` shows "
              "\"alive\": true (or `--wait-start` returned \"started\": true).")


def _relaunch_cmd(name: str, jd: Path, cmd) -> str:
    return (f"python3 {DEPLOYED} launch {name} --cwd {shlex.quote(str(jd.parent.parent))} "
            f"--wait-start 50 -- {shlex.join([str(c) for c in (cmd or [])])}")


def _startcheck_text(name: str, jd: Path, cmd) -> str:
    return (f"START CHECK FAILED for detached job '{name}': it was launched about "
            f"{START_CHECK_SECS // 60} minutes ago and has NOT started (no runner "
            "process ever cancelled this check). Anything this thread told the user "
            "about it running was wrong. Run "
            f"`python3 {DEPLOYED} startcheck {name} --cwd {shlex.quote(str(jd.parent.parent))}` "
            "-- it names what is missing (launch dir absent / no cron line / spool "
            "entry never consumed / runner died before start). Fix that, relaunch with "
            f"`{_relaunch_cmd(name, jd, cmd)}`, and tell the user plainly that it had "
            "not been running and is now (only once status shows alive).")


def _crontab_lines() -> list[str] | None:
    """``crontab -l`` as lines ([] for no crontab); None when unreadable."""
    if _env_get("NEO_DETACH_NO_CRON") or not shutil.which("crontab"):
        return None
    try:
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
    except Exception:  # noqa: BLE001
        return None
    return cur.stdout.splitlines() if cur.returncode == 0 else []


def _cron_line_present(sp: Path | None = None) -> bool | None:
    """True when a tagged cron line serves spool ``sp`` (default: this
    process's spool); False when none does; None when crontab is unreadable."""
    lines = _crontab_lines()
    if lines is None:
        return None
    want = _norm_spool(sp if sp is not None else _spool_dir())
    return any(_line_spool(ln) == want for ln in lines if CRON_TAG in ln)


def _job_spool(jd: Path) -> Path:
    """The spool this job was queued in (recorded at launch;
    older jobs: this process's spool)."""
    rec = (_read_json(Path(jd) / "job.json", {}) or {}).get("spool")
    return Path(rec) if rec else _spool_dir()


def _spool_entries_for(jd: Path) -> list[Path]:
    sp = _job_spool(jd)
    if not sp.is_dir():
        return []
    out = []
    for e in sp.glob("*.json"):
        if (_read_json(e, {}) or {}).get("job_dir") == str(jd):
            out.append(e)
    return out


def diagnose_start(jd: Path) -> dict | None:
    """Why the job at ``jd`` has not started, or None when it did (or is
    done). ``{"missing": <code>, "detail": <one line>}``."""
    jd = Path(jd)
    if not (jd / "job.json").exists():
        return {"missing": "launch_dir_absent",
                "detail": f"no job at {jd}: the launch never wrote it (or it was moved)"}
    if (jd / "DONE").exists():
        return None
    job = _read_json(jd / "job.json", {}) or {}
    state = job.get("state")
    if state == "queued":
        if job.get("launcher") == "setsid":
            return {"missing": "runner_never_started",
                    "detail": "launcher=setsid but no runner was ever recorded"}
        entries = _spool_entries_for(jd)
        if not entries:
            return {"missing": "spool_entry_missing",
                    "detail": f"queued, but no spool entry under {_job_spool(jd)} points at it"}
        sp = _job_spool(jd)
        try:  # another account's crontab is not ours to read: unknown
            mine = (jd / "job.json").stat().st_uid == os.getuid()
        except OSError:
            mine = False
        cron = _cron_line_present(sp) if mine else None
        if cron is False:
            return {"missing": "no_cron_line",
                    "detail": f"spool entry {entries[0].name} waits, but crontab has no "
                              f"'{CRON_TAG}:{_norm_spool(sp)}' line, so nothing will ever "
                              "start it"}
        return {"missing": "spool_entry_never_consumed",
                "detail": f"spool entry {entries[0].name} is still waiting"
                          + (" (cron line present: read "
                             f"{sp.parent / 'spool.log'})" if cron else
                             " (crontab unreadable)")}
    if state == "running":
        if _pid_alive(job.get("runner_pid")):
            return None
        if not (jd / "pid").exists():
            return {"missing": "runner_died_before_start",
                    "detail": f"runner pid {job.get('runner_pid')} is gone and never "
                              f"wrote its pid file: read {jd / 'log'}"}
        return {"missing": "runner_died",
                "detail": f"runner pid {job.get('runner_pid')} is gone without DONE"}
    if state == "died":
        return {"missing": "runner_died", "detail": "the spool marked it died"}
    return {"missing": "unknown_state", "detail": f"state={state!r}"}


def cmd_startcheck(name: str, cwd: Path) -> dict:
    jd = _job_dir(Path(cwd).resolve(), name)
    job = _read_json(jd / "job.json", {}) or {}
    why = diagnose_start(jd)
    return {"job": name, "started": why is None, **(why or {}),
            "relaunch": None if why is None else _relaunch_cmd(name, jd, job.get("cmd"))}


def _started_alive(jd: Path) -> bool:
    job = _read_json(jd / "job.json", {}) or {}
    if (jd / "DONE").exists():
        return True
    return job.get("state") == "running" and _pid_alive(job.get("runner_pid"))


def wait_start(jd: Path, secs: float, *, poll: float = 1.0) -> bool:
    """Poll until the job's runner is alive (or it already finished)."""
    deadline = time.monotonic() + max(0.0, min(float(secs), WAIT_START_MAX))
    while True:
        if _started_alive(jd):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll)


def _done_text(name: str, jd: Path, rc) -> str:
    how = "finished OK" if str(rc) == "0" else f"ended with exit {rc}"
    return (f"Detached job '{name}' {how}. Read {jd}/log (tail) and "
            f"{jd}/exit, then report the result to the user in this thread now "
            "— they are waiting on it." + _limit_clause(name, jd, rc)
            + _next_work_clause(jd))


def _limit_clause(name: str, jd: Path, rc) -> str:
    """A job that died on a credential limit is NOT blocked until
    the limit resets -- the router already moved off that credential.

    Says only what the runner knows: a job that IS a Claude call stopped on
    it; a script had a Claude call refused (the shim saw it), or merely
    printed words that name a limit, and may have run to its end anyway."""
    if str(rc) == "0":
        return ""
    lim = _read_json(jd / "limit_exit.json", None)
    if not isinstance(lim, dict):
        return ""
    job = _read_json(jd / "job.json", {}) or {}
    again = _relaunch_cmd(name, jd, job.get("cmd"))
    if lim.get("guess"):
        return (f' Its last log lines mention a credential limit ("{lim.get("said")}"), but '
                "the runner cannot tell whether a limit stopped the job or the job only "
                "printed those words (a test's output, say). Read the log first. If the job "
                "ran to its end, report its real result and do not relaunch it. If a limit "
                f"did cut it short, relaunch the unfinished part: `{again}`.")
    said = f' The CLI said: "{lim.get("said")}".' if lim.get("said") else ""
    if not _is_claude_cmd(job.get("cmd")):
        return (f" A Claude call inside it was refused on a credential limit: the "
                f"{lim.get('meter')} credential ran out and the call could not move to "
                f"another one ({lim.get('why')}).{said} The runner cannot tell whether the "
                "job got past that call, so read the log first. Work it left unfinished is "
                "NOT blocked until the limit resets: the router has parked that credential, "
                "so relaunch that part NOW and it lands on the next free one: "
                f"`{again}`. Tell the user plainly that it hit the limit and what you "
                "relaunched.")
    return (f" It stopped on a credential limit: the {lim.get('meter')} credential ran out "
            f"and the call could not move to another one ({lim.get('why')}).{said} "
            "This is NOT blocked until the limit resets: the router has parked that "
            "credential, so relaunch the unfinished part NOW and it lands on the next "
            f"free one: `{again}`. Tell the user "
            "plainly that it hit the limit and that you relaunched it.")


# ---------------------------------------------------------------- cron

# ONE LINE PER SPOOL (multiuser.md BROKEN 2). An isolated turn
# runs as a pool account (neo-turn-NN) with HOME=<workspace>/.home, so its
# spool lives under the WORKSPACE. Cron runs the line with the passwd HOME
# (the account's passwd home, which does not exist), so a line that let
# ``detach.py spool`` find its spool through ``~`` looked in the wrong place
# and every member's job sat queued forever. The line now PINS its spool
# (NEO_DETACH_SPOOL=<abs path>) and is tagged with it, and a pool account,
# which has one crontab but many workspaces, keeps one line per spool:
# a launch in workspace B no longer replaces workspace A's line.

def _norm_spool(sp) -> str:
    return os.path.abspath(os.fspath(sp))


def _passwd_home() -> str | None:
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except Exception:  # noqa: BLE001
        return None


def _line_spool(line: str) -> str | None:
    """The spool a tagged cron line serves. A pinned line names it in its tag;
    a legacy unpinned line (``# echo-detach-spool``) serves the passwd HOME's."""
    if CRON_TAG not in line:
        return None
    rest = line.split(CRON_TAG, 1)[1]
    if rest.startswith(":") and rest[1:].strip():
        return _norm_spool(rest[1:].strip())
    home = _passwd_home()
    return _norm_spool(os.path.join(home, JOBS_DIRNAME, "spool")) if home else None


def _cron_line(sp: Path | None = None) -> str:
    script = DEPLOYED if DEPLOYED.exists() else Path(__file__).resolve()
    sp = _norm_spool(sp if sp is not None else _spool_dir())
    log = os.path.join(os.path.dirname(sp), "spool.log")
    q = shlex.quote
    return (f"* * * * * NEO_DETACH_SPOOL={q(sp)} /usr/bin/python3 {q(str(script))} "
            f"spool >> {q(log)} 2>&1 {CRON_TAG}:{sp}")


def pool_cron_line(workspace) -> str:
    """The line a turn's own account has for the jobs of one thread."""
    from neo.core.turn_user import HOME_DIRNAME
    return _cron_line(Path(workspace) / HOME_DIRNAME / JOBS_DIRNAME / "spool")


# A line whose spool is EMPTY is pruned only after this long untouched, so a
# launch that has just installed its line (entry not yet written) keeps it.
CRON_PRUNE_IDLE_SECS = 3600


def _spool_dead(sp: str | None) -> bool:
    if not sp:
        return False
    p = Path(sp)
    if not p.is_dir():
        return True
    try:
        if any(p.glob("*.json")):
            return False
        return time.time() - p.stat().st_mtime >= CRON_PRUNE_IDLE_SECS
    except OSError:
        return False


def ensure_cron(sp: Path | None = None) -> bool | None:
    """Install the cron line for spool ``sp`` (default: this process's) and
    prune tagged lines whose spool is gone or long idle. True when the line
    is installed; False when there is no usable crontab (the launch falls
    back to setsid); None when crontab took the write but the line is not
    there on read-back. Unrelated crontab lines are never touched."""
    if _env_get("NEO_DETACH_NO_CRON"):
        return False
    if not shutil.which("crontab"):
        return False
    sp = _norm_spool(sp if sp is not None else _spool_dir())
    lock = None
    try:
        # Serialise this user's crontab edits: two launches in two
        # workspaces must not each write back a crontab missing the other.
        try:
            import tempfile
            lock = open(os.path.join(tempfile.gettempdir(),
                                     f"neo-detach-cron-{os.getuid()}.lock"), "a")
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError:
            lock = None
        cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
        lines = cur.stdout.splitlines() if cur.returncode == 0 else []
        want = _cron_line(sp)
        kept, changed = [], False
        for ln in lines:
            if CRON_TAG in ln:
                ls = _line_spool(ln)
                if ln == want:
                    kept.append(ln)
                    continue
                if ls == sp or _spool_dead(ls):
                    changed = True  # stale line for this spool, or a dead spool
                    continue
            kept.append(ln)
        if want not in kept:
            kept.append(want)
            changed = True
        if not changed:
            return True
        put = subprocess.run(["crontab", "-"], input="\n".join(kept) + "\n",
                             capture_output=True, text=True, timeout=10)
        if put.returncode != 0:
            return False
        # Read it back: None = written but not visible (the launch refuses).
        back = subprocess.run(["crontab", "-l"], capture_output=True, text=True,
                              timeout=10)
        return True if back.returncode == 0 and want in back.stdout.splitlines() \
            else None
    except Exception:  # noqa: BLE001
        return False
    finally:
        if lock is not None:
            lock.close()


# ------------------------------------------------------------ worker auth
#
# A detached job very often runs `claude -p` workers. A turn's env is scrubbed
# to an allowlist, so without help the CLI falls back to the box's OAuth login
# file -- which can expire, or bill the wrong account. A stale key must not be
# used.
#
# THIS FILE DOES NOT CHOOSE A CREDENTIAL (there is one
# router for the whole system). It proves WHO asked -- the requester the turn
# token's HMAC vouches for, never the job.json hint alone, so a forged
# NEO_REQUESTER cannot bill someone else's seat -- and hands that person to
# spawn_options.auth_env, the same call every turn makes: seat first, org key
# second, seat_only / api_key_only honoured. A rate-limited seat is PARKED
# by the settle (note_turn_meter) so the next launch takes the org key -- a
# detached command is never replayed (r3). The cost goes on the same
# model_spend ledger and the meter on the same seat log. The one thing added
# here: an env the router left with NO credential is refused, never started
# on the login file.
REPO = DEPLOYED.parent.parent  # the DEPLOYED tree (a worktree has no .env)
TOKEN_ENVS = ("NEO_TURN_TOKEN", "ECHO_TURN_TOKEN")
_ERROR_TAIL_BYTES = 8 * 1024  # the CLI's last words, for looks_rate_limited only


class UntrustedImport(RuntimeError):
    """A neo module is already loaded from a tree other than detach's own."""


def _neo(modname: str):
    """Import a neo.core module from the tree THIS file lives in — the
    TRUSTED root. It is PREPENDED to sys.path so no earlier
    entry (a PYTHONPATH the launcher set, a cwd) can shadow it, and the
    import is REFUSED when the module (or its ``neo`` package) was already
    loaded from anywhere else: a router that is not this tree's router does
    not get to decide who pays."""
    import importlib
    own = Path(__file__).resolve().parent.parent
    root = str(own)
    if sys.path[:1] != [root]:
        while root in sys.path:
            sys.path.remove(root)
        sys.path.insert(0, root)
    for name in ("neo", "neo.core", modname):
        mod = sys.modules.get(name)
        if mod is None:
            continue
        where = getattr(mod, "__file__", None) or next(iter(getattr(mod, "__path__", []) or []), "")
        try:
            inside = Path(where).resolve().is_relative_to(own) if where else False
        except Exception:  # noqa: BLE001
            inside = False
        if not inside:
            raise UntrustedImport(f"{name} already loaded from {where!r}, not {root}")
    return importlib.import_module(modname)


# What the worker strips from ITS OWN process env before the router reads
# it: the launcher wrote env.json, so a credential or a store path in it is
# the launcher's choice, not the service's. The router then finds the org
# key in the trusted tree's service .env, and the store is the trusted
# tree's state.db. Credential names come from the router.
_UNTRUSTED_STORE_ENV = ("NEO_STATE_DB", "ECHO_STATE_DB")


def _is_deployed_copy() -> bool:
    """True when THIS file is the deployed tree's detach.py (what every real
    job runs), False for a worktree/test copy.

    With NEO_HOME configured (.neo-layout or env) that is a path compare.
    With nothing configured it FAILS CLOSED: the copy is its own deployed
    copy, so a box that never got a .neo-layout does not start honouring
    launcher-chosen store paths. The one exception is this module imported
    inside a pytest process (a real job runs detach.py as a script, never
    under pytest) with DEPLOYED left at its default."""
    try:
        if Path(__file__).resolve() != DEPLOYED.resolve():
            return False
    except OSError:
        return True  # unknown: treat as deployed, the stricter answer
    if (_DEPLOYED_ROOT is None and DEPLOYED is _DEFAULT_DEPLOYED
            and "pytest" in sys.modules):
        return False
    return True


def _honours_test_store() -> bool:
    """A test run (the live-DB guard's marker is in the env) of a copy that
    is NOT the deployed detach.py. Only then is an explicit test state DB
    honoured. The deployed copy never takes a store
    path from the env, marker or not: env.json is the launcher's to write,
    and a store it picked would choose the payer and the ledger."""
    try:
        return (_neo("neo.core.live_db_guard").guard_active()
                and not _is_deployed_copy())
    except Exception:  # noqa: BLE001
        return False


def _trusted_base(so, environ: dict | None = None) -> dict:
    """The worker env with every launcher-supplied credential and store
    path removed — and the same names dropped from os.environ, which the
    router's org-key lookup reads first. Under a test run of a non-deployed
    copy the store path stays, so _open_store can use the test's own DB
    instead of the deployed one."""
    env = dict(os.environ if environ is None else environ)
    names = tuple(so.CREDENTIAL_ENV_NAMES)
    if not _honours_test_store():
        names += _UNTRUSTED_STORE_ENV
    for k in names:
        env.pop(k, None)
        os.environ.pop(k, None)
    return env


def verified_requester(env: dict, repo: Path = REPO,
                       hint: str | None = None,
                       task_number: object = None) -> str | None:
    """The requester the env's turn token PROVES, or None.

    Provenance: the HMAC secret comes ONLY from the
    deployed service's own .env under ``repo`` (service-controlled, not
    writable by a turn) — never from the job's env, which whoever launched
    the job controls and could pair with a token they signed themselves.
    The token's signed task number must equal the job's ``task_number``
    (the ledger task this job settles into); ``hint`` (job.json's requester)
    must agree when given. The secret is used here only, never copied."""
    token = next((env.get(k) for k in TOKEN_ENVS if (env.get(k) or "").strip()), "")
    if not token:
        return None
    try:
        so = _neo("neo.core.spawn_options")
        secret = so.service_env_value("VULCAN_SESSION_SECRET", repo)
        if not secret:
            return None
        p = _neo("neo.core.turn_principal").verify(token, secret=secret.encode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not p:
        return None
    try:
        if task_number is None or int(p.get("task_number")) != int(task_number):
            return None
    except (TypeError, ValueError):
        return None
    who = (p.get("requester") or "").strip().lower()
    if not who or (hint and hint.strip().lower() != who):
        return None
    return who


def _trusted_data(repo: Path) -> Path:
    """The state dir of the trusted tree ``repo``: its .neo-layout NEO_DATA,
    else ``<repo>/.neo-data``. Never the env: the launcher wrote it."""
    v = _layout(repo).get("NEO_DATA")
    return Path(v) if v else Path(repo) / ".neo-data"


def _open_store(repo: Path = REPO):
    """The service store (seat lookup + spend ledger), or None when
    unreadable -- an isolated turn user's cron cannot read state.db. With no
    store the router REFUSES a requester's job (store_unavailable)."""
    try:
        # The trusted tree's database — never a path from the environment
        # (the launcher wrote this process's env). The one exception is a
        # TEST run of a non-deployed copy: the
        # live-DB guard resolves it to the test's own DB, and REFUSES (no
        # store, recorded) rather than silently reopen the deployed one.
        db = _trusted_data(Path(repo)) / "state.db"
        guard = _neo("neo.core.live_db_guard")
        if guard.guard_active():
            db = Path(guard.resolve_state_db(
                db, honour_env=_honours_test_store(), env_first=False))
        return _neo("neo.core.storage").Store.system(db, reason="detach worker")
    except Exception as e:  # noqa: BLE001
        if type(e).__name__ == "LiveDatabaseRefused":
            print(f"detach: no store: {e}", file=sys.stderr)
        return None


class _NoStore:
    """Stands in for an unreadable store so the router answers
    store_unavailable instead of opening a default one behind our back."""


def resolve_worker_auth(base: dict | None = None, *, requester: str | None = None,
                        store=None):
    """spawn_options.auth_env's Decision for a VERIFIED requester. Nothing
    else: no requester -> unknown_principal, no store -> store_unavailable,
    both refusals."""
    so = _neo("neo.core.spawn_options")
    return so.auth_env(dict(os.environ if base is None else base),
                       requester, store if store is not None else _NoStore())


class _HostDecision:
    """The router's decision, fetched from the Neo service. A job under a turn's
    own Linux account cannot read the service's settings or database, so the
    service decides (``neo/web/routes/turn_claude.py``) and books the cost."""

    system_job = None

    def __init__(self, got: dict, env: dict):
        self.meter, self.reason = str(got.get("meter") or ""), str(got.get("reason") or "")
        self.attempt_id, self.receipt = str(got.get("attempt_id") or ""), str(got.get("receipt") or "")
        self.requester = str(got.get("requester") or "")
        self.authorized = bool(self.attempt_id and self.meter)
        self.payer = None
        self.env = env


def _host_auth(so, base: dict, job: dict):
    """A _HostDecision, or None when this job has to use the local router (the
    service's own account) or the service refused / did not answer."""
    tok = next((base.get(k) for k in TOKEN_ENVS if (base.get(k) or "").strip()), "")
    if not tok or so.service_env_value("VULCAN_SESSION_SECRET", REPO):
        return None
    code, got = _loopback_post(HOST_AUTH_PATH, {"action": "auth"},
                               {"X-Neo-Turn-Token": tok}, base, timeout=30.0)
    if code != 200 or not got.get("ok") or not isinstance(got.get("env"), dict):
        why = got.get("reason") or got.get("error") or (f"HTTP {code}" if code else "no answer")
        _say(f"Neo gave this job no Claude credential ({why})")
        return None
    hint = (job.get("requester") or "").strip().lower()
    if str(got.get("task_number")) != str(job.get("task_number")) or (
            hint and hint != got.get("requester")):
        _say("Neo gave this job no Claude credential (it belongs to another task)")
        return None
    env = dict(base)
    env.update({k: str(got["env"].get(k) or "") for k in so.CREDENTIAL_ENV_NAMES})
    return _HostDecision(got, env)


def _host_settle(d: _HostDecision, res: dict) -> None:
    tok = next((d.env.get(k) for k in TOKEN_ENVS if (d.env.get(k) or "").strip()), "")
    keep = ("is_error", "cost_known", "total_cost_usd", "modelUsage", "usage", "num_turns")
    code, got = _loopback_post(
        HOST_AUTH_PATH, {"action": "settle", "receipt": d.receipt, "attempt_id": d.attempt_id,
                         "meter": d.meter, "result": {k: res.get(k) for k in keep}},
        {"X-Neo-Turn-Token": tok}, d.env, timeout=30.0)
    if code != 200 or not got.get("ok"):
        _say(f"cost: not booked ({got.get('error') or code or 'no answer'})")


def _structured_result(path: Path, offset: int) -> tuple[str, str]:
    """This run's own output after ``offset``, as ``(events, tail)``:
    ``events`` = every ``{"type":"result"...}`` line the CLI printed (the
    whole run, streamed line by line — what the LEDGER sums), ``tail`` = the
    last few KiB of text (what looks_rate_limited reads). Kept APART: the
    tail of a short run contains the same result lines, and summing both
    counted that run twice."""
    events: list[str] = []
    tail = b""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            for raw in f:
                tail = (tail + raw)[-_ERROR_TAIL_BYTES:]
                ln = raw.strip()
                if ln.startswith(b"{") and b'"result"' in ln:
                    events.append(ln.decode("utf-8", "replace"))
    except OSError:
        return "", ""
    return "\n".join(events), tail.decode("utf-8", "replace")


def _is_claude_cmd(cmd) -> bool:
    """Only a bare ``claude`` invocation may be re-run on a seat refusal: a
    wrapper script could have done anything before its Claude call failed."""
    try:
        return os.path.basename(str(cmd[0])) == "claude"
    except Exception:  # noqa: BLE001
        return False


# ------------------------------------------------------- the pinned decision
#
# The router decides once, in _run_with_auth. A job's own SCRIPT used to undo
# that decision: 171 thread-written job scripts did ``export <org key>=$(grep
# .. <the instance env file>)`` and blanked the seat token, so every ``claude -p`` they
# started ran on the org key, off the ledger. Stripping
# the lines fixed those files, not the next one an agent writes.
#
# So the job runs with a ``claude`` on the FRONT of its PATH that is not the
# CLI: it puts back exactly the credential env the router chose (by name, from
# the snapshot below) and execs the real CLI. Whatever a script exported in
# between is dropped. This is NOT a second router: it never chooses, it only
# replays the Decision this job already got. Without the snapshot it refuses
# (rc 126) rather than run on whatever the script left behind.
PIN_ENV = "NEO_DETACH_ROUTED_CRED"
SHIM_DIR_ENV = "NEO_DETACH_SHIM_DIR"
SHIM_NAME = "claude"
# Set by the shim FILE (never the job's env) to the job dir its sessions are
# recorded in. A shim written before this existed sets nothing:
# its launches are simply not tagged.
SHIM_JOB_ENV = "NEO_DETACH_SHIM_JOB"


def _pin_routed_env(jd: Path, env: dict, so) -> dict:
    """``env`` (the router's Decision env) plus the PATH shim that re-applies
    it to every bare ``claude`` the job starts. Raises OSError when the shim
    cannot be written -- the caller refuses the job."""
    snap = {k: env.get(k) for k in so.CREDENTIAL_ENV_NAMES}
    bin_dir = Path(jd) / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / SHIM_NAME
    py = sys.executable or "/usr/bin/python3"
    # The job dir rides IN the shim file, not the job's env: a script that
    # rewrites NEO_JOB_DIR must not steer where its sessions are recorded.
    shim.write_text("#!/bin/sh\n"
                    "# detach.py: re-applies the router's credential, then execs the CLI\n"
                    f"{SHIM_JOB_ENV}={shlex.quote(str(Path(jd).resolve()))} "
                    f'exec "{py}" -I "{Path(__file__).resolve()}" _shim "$@"\n')
    shim.chmod(0o755)
    out = dict(env)
    out[PIN_ENV] = json.dumps(snap)
    out[SHIM_DIR_ENV] = str(bin_dir)
    # Clients (``neo pane``, social_browser) re-read NEO_JOB_TOKEN through this
    # dir's env.json per call, so a rearm's fresh credential reaches a job
    # that captured the old one at exec.
    out[JOB_DIR_ENV] = str(Path(jd).resolve())
    out["PATH"] = os.pathsep.join([str(bin_dir)] + [d for d in (env.get("PATH") or os.defpath).split(os.pathsep)
                                                     if d and d != str(bin_dir)])
    return out


def _real_cli(env: dict) -> str | None:
    """The first ``claude`` on PATH that is not a detach shim."""
    shim_dir = env.get(SHIM_DIR_ENV) or ""
    for d in (env.get("PATH") or os.defpath).split(os.pathsep):
        if not d:
            continue
        cand = os.path.join(d, SHIM_NAME)
        try:
            if shim_dir and os.path.samefile(d, shim_dir):
                continue
            with open(cand, "rb") as f:
                head = f.read(512)
            if b"detach.py" in head and b" _shim " in head:
                continue   # another job's shim (a nested detach)
        except OSError:
            continue
        if os.access(cand, os.X_OK):
            return cand
    return None


def reapply_routed_env(environ: dict) -> tuple[dict | None, list[str]]:
    """``environ`` with the pinned credential put back: every name in the
    snapshot is set to the router's value or removed. Returns ``(None, [])``
    when there is no valid snapshot. The second item names (never values)
    what the job had changed."""
    try:
        snap = json.loads(environ.get(PIN_ENV) or "")
    except ValueError:
        return None, []
    if not isinstance(snap, dict) or not snap or not all(
            isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in snap.items()):
        return None, []
    env = dict(environ)
    changed = []
    for k, v in snap.items():
        if env.get(k) != v:
            changed.append(k)
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v
    return env, sorted(changed)


def _tag_launch(job_dir: str | None, args: list[str], env: dict) -> tuple[list[str], dict | None]:
    """``(args, record)``: ``args`` with a ``--session-id`` added when this is
    a print-mode session that names none, the launch recorded in the job dir
    so its cost can be priced when the job ends. FAIL OPEN: any
    error here returns the ORIGINAL args and no record, so tagging can never
    stop a launch; a launch is tagged only once its record is on disk. Each
    record carries a ``ref`` the shim can mark as settled."""
    if not job_dir:
        return args, None
    try:
        jc = _neo("neo.core.job_cost")
        new_args, rec = jc.tag_args(args)
        if rec is None:
            return args, None
        rec = dict(rec, ref=uuid.uuid4().hex, config_dir=jc.config_dir(env))
        jc.record(job_dir, rec, env)
        return new_args, rec
    except Exception as e:  # noqa: BLE001 -- accounting never blocks a launch
        try:
            sys.stderr.write(f"detach claude shim: session not tagged ({type(e).__name__})\n")
        except Exception:  # noqa: BLE001
            pass
        return args, None


def _tag_session(job_dir: str | None, args: list[str], env: dict) -> list[str]:
    return _tag_launch(job_dir, args, env)[0]


# ------------------------------------------------- resume on a credential limit
#
# A detached worker that hit its seat's spend limit
# DIED with the work half done. The runner parked the seat, so the NEXT job
# landed on the org key, but this one's turn reported a failure and the
# thread had to relaunch it by hand ("blocked until the limit resets").
#
# Now the shim SUPERVISES each print-mode Claude call of a job instead of
# exec'ing it. When the call fails and its output says the credential ran
# out (spawn_options.looks_rate_limited):
#
# 1. That attempt is settled HERE (ledger row on the meter that paid it; a
#    seat that ran out is parked), and its launch record marked settled so
#    the runner does not book it again.
# 2. The router is asked again for the SAME verified requester. Only a
#    DIFFERENT authorized meter, not tried yet on this call, is used: a
#    seat_only policy gets seat_required (no hop), the box login file is
#    never a candidate.
# 3. If the session's transcript exists, the SAME session is resumed
#    (``claude -p --resume <id>`` + the original model/permission/output
#    flags + a short continuation prompt): the work already done is kept,
#    never re-run. If the limit hit before any session existed, the call is
#    re-run once as it was (nothing happened yet, so nothing is replayed).
#    The whole job command is still never re-run.
# 4. At most HOP_MAX hops per call. An unresumable limit leaves
#    ``limit_exit.json`` in the job dir, which the runner's log line and the
#    finish-wake turn name plainly, so the thread relaunches now.
HOP_MAX = 2
LIMIT_FILE = "limit_exit.json"
REROUTED_FILE = "rerouted.json"
CONTINUE_PROMPT = ("You were interrupted by a credential limit. Continue the task "
                   "from where you stopped and finish it.")

# Flags a resumed call keeps, by how many values they take. Anything not
# listed (the original prompt, --session-id/--resume, -c/--continue,
# --fork-session, --input-format, unknown flags) is dropped: the resume names
# its session and its prompt itself.
_KEEP_1 = frozenset({
    "--permission-mode", "--output-format", "--model", "--fallback-model",
    "--max-turns", "--append-system-prompt", "--system-prompt",
    "--system-prompt-file", "--append-system-prompt-file", "--settings",
    "--setting-sources", "--agents", "--agent", "--max-budget-usd",
    "--permission-prompt-tool", "--json-schema"})
_KEEP_0 = frozenset({
    "--verbose", "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions", "--strict-mcp-config",
    "--include-partial-messages", "--disable-slash-commands"})
_KEEP_N = frozenset({
    "--allowedTools", "--allowed-tools", "--disallowedTools",
    "--disallowed-tools", "--add-dir", "--mcp-config", "--tools", "--betas",
    "--plugin-dir"})
_DROP_1 = frozenset({"--session-id", "--resume", "-r", "--input-format"})


def resume_args(args: list[str], sid: str) -> list[str]:
    """The argv that resumes session ``sid`` with ``args``'s own settings."""
    head = list(args[: args.index("--")] if "--" in args else args)
    kept: list[str] = []
    i = 0
    while i < len(head):
        a = str(head[i])
        flag, eq, _ = a.partition("=")
        if a.startswith("--") and eq:
            if flag in _KEEP_1 or flag in _KEEP_N:
                kept.append(a)
            i += 1
            continue
        if a in _KEEP_1:
            kept.extend(head[i:i + 2])
            i += 2
        elif a in _KEEP_0:
            kept.append(a)
            i += 1
        elif a in _KEEP_N:
            j = i + 1
            while j < len(head) and not str(head[j]).startswith("-"):
                j += 1
            kept.extend(head[i:j])
            i = j
        elif a in _DROP_1:
            i += 2
        else:
            i += 1
    return ["-p", "--resume", sid, *kept, "--", CONTINUE_PROMPT]


def _input_streams(args: list[str]) -> bool:
    head = args[: args.index("--")] if "--" in args else args
    for i, a in enumerate(head):
        if a == "--input-format" and i + 1 < len(head) and head[i + 1] == "stream-json":
            return True
        if a == "--input-format=stream-json":
            return True
    return False


def _shim_context(job_dir: str, env: dict):
    """``(so, jc, requester, task_number, store)`` for a hop, or None: no
    verified requester or no store means no hop (the runner settles)."""
    try:
        so = _neo("neo.core.spawn_options")
        jc = _neo("neo.core.job_cost")
        jd = Path(job_dir)
        job = _read_json(jd / "job.json", {})
        tn = job.get("task_number")
        # The token is the job's own (saved), never the call's env: a
        # script cannot swap the principal a hop is routed for.
        jenv = _read_env(jd)
        who = verified_requester(jenv, REPO, job.get("requester"), tn)
        if not who:
            return None
        store = _open_store(REPO)
        if store is None:
            return None
        return so, jc, who, tn, store
    except Exception:  # noqa: BLE001
        return None


def _route_again(ctx, env: dict):
    """The router's Decision now, over ``env`` minus every credential."""
    so, _jc, who, _tn, store = ctx
    # _trusted_base also drops them from os.environ, which the router's
    # org-key lookup reads first: a key the job's script exported is not
    # the org's.
    return resolve_worker_auth(_trusted_base(so, env), requester=who, store=store)


def _decided_env(d, so, env: dict) -> dict:
    """The decision's env, with the pin snapshot moved to it (a nested
    ``claude`` the resumed session starts runs on the same meter)."""
    out = d.env
    out[PIN_ENV] = json.dumps({k: out.get(k) for k in so.CREDENTIAL_ENV_NAMES})
    for k in (SHIM_DIR_ENV, JOB_DIR_ENV, "PATH"):
        if k in env:
            out[k] = env[k]
    return out


def _shim_note(job_dir: str, msg: str) -> None:
    """One ``=== `` line on stderr AND in the job log (once if they are the
    same file)."""
    line = f"=== {msg}\n"
    try:
        os.write(2, line.encode("utf-8", "replace"))
    except OSError:
        pass
    try:
        logp = Path(job_dir) / "log"
        try:
            if os.path.samestat(os.fstat(2), os.stat(logp)):
                return
        except OSError:
            pass
        with open(logp, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:  # noqa: BLE001
        pass


_SID_RE = re.compile(rb'"session_id"\s*:\s*"([0-9a-fA-F-]{36})"')


class _Attempt:
    """One run of the real CLI with stdout held back until we know whether
    it is the call's final answer (a limited attempt's error result must
    not reach the job's parser before the resume's real one)."""

    def __init__(self, cli: str, argv: list[str], env: dict, stdin_data):
        import threading
        self.held: list[bytes] = []
        self.tail = b""
        self.session = None
        stream = any("stream-json" in str(a) for a in argv)
        self.proc = subprocess.Popen(
            ["claude", *argv], executable=cli, env=env,
            stdin=(subprocess.PIPE if stdin_data is not None else None),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        _SHIM_CHILD[0] = self.proc
        out_t = threading.Thread(target=self._out, args=(stream,), daemon=True)
        err_t = threading.Thread(target=self._err, daemon=True)
        out_t.start()
        err_t.start()
        if stdin_data is not None:
            try:
                self.proc.stdin.write(stdin_data)
            except (BrokenPipeError, OSError):
                pass
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        self.rc = self.proc.wait()
        out_t.join()
        err_t.join()
        _SHIM_CHILD[0] = None

    def _keep(self, raw: bytes) -> None:
        self.tail = (self.tail + raw)[-_ERROR_TAIL_BYTES:]
        m = _SID_RE.search(raw)
        if m:
            self.session = m.group(1).decode()

    def _out(self, stream: bool) -> None:
        for raw in iter(self.proc.stdout.readline, b""):
            self._keep(raw)
            if stream and not raw.lstrip().startswith(b'{"type":"result"'):
                os.write(1, raw)        # stream-json: live, except the result
            else:
                self.held.append(raw)

    def _err(self) -> None:
        for raw in iter(self.proc.stderr.readline, b""):
            self._keep(raw)
            try:
                os.write(2, raw)
            except OSError:
                pass

    def flush(self) -> None:
        for raw in self.held:
            try:
                os.write(1, raw)
            except OSError:
                pass
        self.held = []

    def result(self, so, meter: str) -> dict:
        text = self.tail.decode("utf-8", "replace")
        events = "\n".join(ln for ln in text.splitlines()
                           if ln.strip().startswith("{") and '"result"' in ln)
        res = so.cli_output_result(events, failed=self.rc != 0, meter=meter)
        if res.get("is_error"):
            res["error"] = text[-8000:]
        return res


_SHIM_CHILD: list = [None]
_SHIM_STOP: list = [False]


def _forward(sig, _frame) -> None:
    _SHIM_STOP[0] = True
    p = _SHIM_CHILD[0]
    if p is not None:
        try:
            p.send_signal(sig)
        except OSError:
            pass


def _limit_said(tail: bytes, so) -> str:
    """The CLI's own limit line (first line naming one), <= 200 chars."""
    for ln in tail.decode("utf-8", "replace").splitlines():
        low = ln.lower()
        if any(m in low for m in so._RATE_LIMIT_MARKERS):
            try:
                evt = json.loads(ln)
                if isinstance(evt, dict) and isinstance(evt.get("result"), str):
                    ln = evt["result"]
            except ValueError:
                pass
            return ln.strip()[:200]
    return ""


def _settle_shim_attempt(ctx, job_dir: str, att: "_Attempt", rec: dict, meter: str,
                         exclude: set | None) -> None:
    """Ledger ONE attempt of a supervised call (park a seat that ran out),
    then mark its launch record settled. Never raises."""
    so, jc, who, tn, store = ctx
    try:
        res = att.result(so, meter)
        res["attempt_id"] = uuid.uuid4().hex
        try:
            cost = jc.price_sessions([rec], exclude=exclude)
            if cost.get("sessions"):
                res = jc.ledger_result(res, cost)
        except Exception:  # noqa: BLE001
            pass
        so._settle_attempt(store, res, requester=who, task_number=tn,
                           source="detach-resume")
    except Exception as e:  # noqa: BLE001
        _shim_note(job_dir, f"cost: attempt not ledgered ({type(e).__name__})")
    try:
        if rec.get("ref"):
            jc.mark_settled(job_dir, rec["ref"])
    except Exception:  # noqa: BLE001
        pass


def _stdin_bytes(args: list[str]):
    """The call's stdin, read once so a re-run can be fed the same bytes.
    None = leave stdin inherited (a terminal, /dev/null, a regular file we
    can rewind, or a streaming input format)."""
    try:
        st = os.fstat(0)
    except OSError:
        return None
    import stat as _stat
    if os.isatty(0) or _stat.S_ISCHR(st.st_mode) or _stat.S_ISREG(st.st_mode):
        return None
    if _input_streams(args):
        return None
    try:
        return sys.stdin.buffer.read()
    except Exception:  # noqa: BLE001
        return None


def _rewind_stdin() -> bool:
    """True when the call's inherited stdin gives a re-run the same input: a
    terminal or /dev/null as is, a regular file rewound. A pipe cannot."""
    try:
        st = os.fstat(0)
        import stat as _stat
        if _stat.S_ISREG(st.st_mode):
            os.lseek(0, 0, os.SEEK_SET)
            return True
        return os.isatty(0) or _stat.S_ISCHR(st.st_mode)
    except OSError:
        return False


def _supervised(cli: str, args: list[str], rec: dict, env: dict, job_dir: str) -> int:
    """Run one print-mode Claude call; on a credential limit, resume it on
    the router's next meter (see the block comment above). Signals reach
    the CLI child; an interrupted call never hops."""
    old = {}
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            old[s] = signal.signal(s, _forward)
        except (ValueError, OSError):
            pass
    _SHIM_STOP[0] = False
    try:
        return _supervise(cli, args, rec, env, job_dir)
    finally:
        for s, h in old.items():
            try:
                signal.signal(s, h)
            except (ValueError, OSError, TypeError):
                pass


def _supervise(cli: str, args: list[str], rec: dict, env: dict, job_dir: str) -> int:
    so = _neo("neo.core.spawn_options")
    sid = rec.get("id") if rec.get("mode") in ("tagged", "given", "resumed") else None
    ctx = None
    meter = so.meter_of_env(env)
    own = False   # True once a call runs on a meter other than the job's pin
    if (Path(job_dir) / REROUTED_FILE).exists():
        # A credential ran out earlier in this job: ask the router now
        # rather than replay a pin it has since moved off.
        ctx = _shim_context(job_dir, env)
        if ctx is not None:
            try:
                d = _route_again(ctx, env)
                if d.authorized and d.meter != meter:
                    env = _decided_env(d, so, env)
                    meter = d.meter
                    own = True
                    _shim_note(job_dir, f"auth: on {meter} (a credential ran out "
                                        "earlier in this job)")
            except Exception:  # noqa: BLE001
                pass
    stdin_data = _stdin_bytes(args)
    tried = {meter}
    hops = 0
    argv, cur = list(args), rec
    exclude: set | None = None
    while True:
        att = _Attempt(cli, argv, env, stdin_data)
        sid = att.session if (sid is None and att.session) else sid
        res = att.result(so, meter)
        limited = att.rc != 0 and so.looks_rate_limited(res)
        if not limited or _SHIM_STOP[0]:
            if hops or own:
                if ctx is not None:
                    _settle_shim_attempt(ctx, job_dir, att, cur, meter, exclude)
            att.flush()
            return att.rc
        if ctx is None:
            ctx = _shim_context(job_dir, env)
        why = None
        d = None
        if ctx is None:
            why = "no verified requester or store to re-route this call"
        else:
            _settle_shim_attempt(ctx, job_dir, att, cur, meter, exclude)
            if hops >= HOP_MAX:
                why = f"already moved {hops} time(s) on this call"
            else:
                try:
                    d = _route_again(ctx, env)
                except Exception as e:  # noqa: BLE001
                    why = f"router error ({type(e).__name__})"
                if d is not None and not d.authorized:
                    why = f"router refused another credential ({d.reason})"
                elif d is not None and d.meter in tried:
                    why = f"the router's next credential ({d.meter}) already ran out on this call"
        if why is None:
            jc = ctx[1]
            new_env = _decided_env(d, so, env)
            cfg, jc_cfg = jc.config_dir(env), jc.config_dir(new_env)
            has_session = bool(sid) and jc.session_bytes(cfg, sid, os.getcwd()) > 0
            if has_session and cfg != jc_cfg:
                why = "the next credential keeps its sessions elsewhere"
            elif has_session:
                exclude = jc.session_message_ids(cfg, sid, os.getcwd())
                argv = resume_args(args, sid)
                stdin_data = b""
                how = f"resumed on {d.meter} after {meter} credential limit (session {sid})"
                nrec = {"id": sid, "mode": "resumed", "since": time.time(),
                        "ref": uuid.uuid4().hex, "config_dir": jc_cfg}
            elif stdin_data is None and not _rewind_stdin():
                why = "its input cannot be replayed"
            else:
                exclude = None
                how = f"re-ran on {d.meter} after {meter} credential limit (no session had started)"
                nrec = dict(rec, since=time.time(), ref=uuid.uuid4().hex,
                            config_dir=jc_cfg)
        if why is not None:
            said = _limit_said(att.tail, so)
            try:
                _write_json(Path(job_dir) / LIMIT_FILE,
                            {"meter": meter, "said": said, "why": why, "at": _now()})
            except Exception:  # noqa: BLE001
                pass
            _shim_note(job_dir, f"limit: the {meter} credential ran out and this call "
                                f"could not move ({why}). Unfinished: relaunch it now.")
            att.flush()
            return att.rc
        try:
            ctx[1].record(job_dir, nrec, new_env)
        except Exception:  # noqa: BLE001
            nrec = dict(nrec, ref=None)
        try:
            _write_json(Path(job_dir) / REROUTED_FILE, {"meter": d.meter, "at": _now()})
        except Exception:  # noqa: BLE001
            pass
        _shim_note(job_dir, f"auth: {how}")
        hops += 1
        tried.add(d.meter)
        env, meter, cur = new_env, d.meter, nrec


def cmd_shim(args: list[str]) -> int:
    """The ``claude`` a detached job's PATH resolves to."""
    env, changed = reapply_routed_env(dict(os.environ))
    if env is None:
        sys.stderr.write("detach claude shim: REFUSED -- no routed credential snapshot "
                         f"({PIN_ENV}); a detached job's claude runs only on the router's "
                         "decision\n")
        return 126
    if changed:
        sys.stderr.write("detach claude shim: dropped the job's own credential override ("
                         + ", ".join(changed) + "); running on the router's decision\n")
    cli = _real_cli(env)
    if not cli:
        sys.stderr.write("detach claude shim: no claude CLI on PATH\n")
        return 127
    job_dir = env.pop(SHIM_JOB_ENV, None)
    # The guards that ask before an email or a shared post goes out.
    try:
        so = _neo("neo.core.spawn_options")
        args = so.with_guards(list(args))
        for name in so.HOOKLESS_ENV:
            env.pop(name, None)
    except Exception as e:  # noqa: BLE001 -- no guards, no launch
        sys.stderr.write(f"detach claude shim: REFUSED -- no send guards ({e})\n")
        return 126
    args, rec = _tag_launch(job_dir, list(args), env)
    if job_dir and rec is not None and rec.get("id"):
        return _supervised(cli, args, rec, env, job_dir)
    os.execve(cli, ["claude", *args], env)  # the guard test sees this launch
    return 127  # not reached


# ------------------------------------------------------- job memory guard
#
# PROD OOM. A detached worker ran a vitest
# suite five times; twice the main process exited and its forked workers did
# NOT, so each retry stacked a fresh pool on top of orphans (1.4-3.2 GB each)
# until the box's memory ran out and the global OOM killer took the box. Jobs
# ran straight under cron.service: no per-job ceiling, and nothing reaped
# what a job's command left behind.
#
# Now every job's command runs supervised:
#
# * The runner is a CHILD SUBREAPER (prctl PR_SET_CHILD_SUBREAPER), so any
#   process the job orphans re-parents to the runner instead of init, and a
#   /proc ppid walk from the runner finds the job's WHOLE tree, setsid'd or
#   not.
# * A watchdog thread sums the RSS of that tree every few seconds and
#   SIGKILLs all of it past the cap (default 6G; `launch --mem`, NEO_DETACH_MEM;
#   0/off disables), logging "killed: memory cap". RLIMIT_AS is useless here:
#   node reserves ~13 GB of VIRTUAL space per worker. It also kills a tree
#   that passes 1024 LIVE processes (a fork-bomb guard). Zombies are not
#   counted: a long browser suite leaves hundreds, and was killed for them.
#   Each tick also collects the dead orphans the runner adopted.
#   Finished processes nobody collects still hold process ids from the limit
#   all of cron's jobs share (often ~38,000), so a second cap of 8192 counts
#   everything: far above a long browser suite, under a quarter of the total.
# * When the command exits, every descendant still alive is killed, and the
#   count is logged ("reaped N leftover process(es)").
# * When a systemd USER manager is reachable, the command additionally runs
#   in a transient `systemd-run --user --scope` with MemoryMax/TasksMax, so
#   the kernel enforces the same ceiling. On prod (uid echo, not lingering,
#   no /run/user/997, and a SYSTEM scope needs root/polkit) it is not, and
#   the /proc supervisor alone is the mechanism. TasksMax counts THREADS in a
#   scope; the /proc fallback counts processes, because killing a job for its
#   thread count would hit legitimate browser fan-outs.
#
# Everything here FAILS OPEN: if a piece is unavailable the job still runs
# and the log says which piece and why.

DEFAULT_MEM = "6G"

# Worker guidance, read on demand (launch --help and every launch's output)
# rather than in the always-on prompt, which is at its size budget.
WORKER_GUIDANCE = (
    "Every job has its own temporary folder: $TMPDIR, also $NEO_JOB_SCRATCH. It "
    "is deleted when the job ends, so clone, install and build there. Put what "
    "must stay in $NEO_JOB_RESULTS (kept beside the job's log), in the thread's "
    "attachments, or push it. "
    "Every job is capped at 6G across its whole process tree by default "
    "(--mem SIZE or NEO_DETACH_MEM to change; 0/off disables), and whatever "
    "the command leaves running is reaped when it exits. JS test suites: cap "
    "workers at 2 (vitest --pool=forks --maxWorkers=2, jest -w 2). Before "
    "re-running a suite, kill your own leftover workers (pgrep -af vitest) and "
    "stop if MemAvailable in /proc/meminfo is under 3 GB."
)
TASKS_MAX = 1024
TOTAL_MAX = 8192     # live AND finished; see the guard notes above
GUARD_INTERVAL = 5.0
KILLED_FILE = "killed"
_PR_SET_CHILD_SUBREAPER = 36
_UNITS = {"": 1, "B": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}


def parse_mem(val) -> int | None:
    """'6G' / '512M' / '1048576' -> bytes; 0 / 'off' / 'none' -> 0 (no cap);
    None/'' -> None (not set). Raises ValueError on garbage."""
    if val is None:
        return None
    s = str(val).strip().upper()
    if not s:
        return None
    if s in ("0", "OFF", "NONE", "NO", "FALSE"):
        return 0
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]?)(?:I?B)?", s)
    if not m:
        raise ValueError(f"bad memory size {val!r}: use e.g. 6G, 512M, or 0/off")
    return int(float(m.group(1)) * _UNITS[m.group(2)])


def job_mem_cap(job: dict, environ: dict | None = None) -> tuple[int, str]:
    """(bytes, where-from) for this job: the launch's --mem, else NEO_DETACH_MEM,
    else 6G. A bad env value falls back to the default rather than uncapping."""
    if job.get("mem_max") is not None:
        try:
            return int(job["mem_max"]), "--mem"
        except (TypeError, ValueError):
            pass
    raw = _env_get("NEO_DETACH_MEM", None, os.environ if environ is None else environ)
    try:
        v = parse_mem(raw)
    except ValueError:
        v = None
    if v is not None:
        return v, "NEO_DETACH_MEM"
    return parse_mem(DEFAULT_MEM), "default"


def _fmt_bytes(n: int) -> str:
    for unit, div in (("G", 1 << 30), ("M", 1 << 20), ("K", 1 << 10)):
        if n >= div:
            return f"{n / div:.1f}{unit}"
    return f"{n}B"


def _set_subreaper() -> str | None:
    """Make this process the subreaper for its descendants. None, or why not."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
            return f"prctl errno {ctypes.get_errno()}"
        return None
    except Exception as e:  # noqa: BLE001
        return f"{type(e).__name__}: {e}"


_PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096


def _proc_table() -> dict[int, tuple[int, int]]:
    """{pid: (ppid, rss_bytes)} for every readable process."""
    out: dict[int, tuple[int, int]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return out
    for n in names:
        if not n.isdigit():
            continue
        try:
            with open(f"/proc/{n}/stat", "rb") as f:
                rest = f.read().rsplit(b")", 1)[1].split()
            # rest[0]=state rest[1]=ppid ... rest[21]=rss (pages)
            if rest[0] == b"Z":
                out[int(n)] = (int(rest[1]), 0)
            else:
                out[int(n)] = (int(rest[1]), int(rest[21]) * _PAGE)
        except (OSError, IndexError, ValueError):
            continue
    return out


def descendants(root: int, table: dict | None = None) -> dict[int, int]:
    """{pid: rss} for every live descendant of ``root`` (not root itself)."""
    table = _proc_table() if table is None else table
    kids: dict[int, list[int]] = {}
    for pid, (ppid, _rss) in table.items():
        kids.setdefault(ppid, []).append(pid)
    out: dict[int, int] = {}
    stack = list(kids.get(root, ()))
    while stack:
        p = stack.pop()
        if p in out or p == root:
            continue
        out[p] = table[p][1]
        stack.extend(kids.get(p, ()))
    return out


def kill_tree(root: int, pgid: int | None = None, *, collect: bool = True) -> int:
    """SIGKILL every descendant of ``root`` (and the ``pgid`` group), repeat
    until none are left or a few rounds pass. Returns how many were killed.
    ``collect=False`` while another thread is still wait()ing on the job's
    main process: a waitpid(-1) here could steal its exit status."""
    killed: set[int] = set()
    if pgid:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for _ in range(10):
        tree = descendants(root)
        live = [p for p, _ in tree.items()
                if not _is_zombie(p)]
        if not live:
            break
        for p in live:
            try:
                os.kill(p, signal.SIGKILL)
                killed.add(p)
            except (ProcessLookupError, PermissionError):
                pass
        if collect:
            _collect_zombies()
        time.sleep(0.05)
    if collect:
        _collect_zombies()
    return len(killed)


def _is_zombie(pid: int) -> bool:
    """True when ``pid`` has finished (or is gone). A process whose main thread
    exited while others run also reads "Z"; it is alive, and has >1 threads."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            rest = f.read().rsplit(b")", 1)[1].split()
        return rest[0] == b"Z" and int(rest[17]) <= 1
    except (OSError, IndexError, ValueError):
        return True


def _collect_adopted(pids) -> int:
    """Wait for the zombies in ``pids`` that this process ADOPTED as subreaper,
    while the job still runs. Never one it started itself: another thread may
    be waiting for that status. A child we start is in our session, or leads
    its own (start_new_session); one in any other session was started by some
    other process. An adopted session leader looks like our own child, so it
    is left for the collection at exit."""
    me, sid, n = os.getpid(), os.getsid(0), 0
    for pid in pids:
        try:
            with open(f"/proc/{pid}/stat", "rb") as f:
                rest = f.read().rsplit(b")", 1)[1].split()
            if int(rest[1]) != me or int(rest[3]) in (sid, pid):
                continue
            n += os.waitpid(pid, os.WNOHANG)[0] == pid
        except (OSError, IndexError, ValueError):
            continue
    return n


def _collect_zombies() -> None:
    """Wait for re-parented orphans (we are their subreaper) so they do not
    linger as zombies. Only reaps pids that are NOT our direct Popen child
    still being waited on -- callers run this after that child is done."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        except OSError:
            return
        if pid == 0:
            return


def _user_scope_argv(cap: int, environ: dict) -> tuple[list[str], str | None]:
    """The `systemd-run --user --scope` prefix when a user manager answers,
    else ([], why not). Probed once per job; never needs root."""
    if environ.get("NEO_DETACH_SCOPE", "1").strip().lower() in ("0", "off", "no"):
        return [], "disabled by NEO_DETACH_SCOPE"
    exe = shutil.which("systemd-run", path=environ.get("PATH") or os.defpath)
    if not exe:
        return [], "systemd-run not found"
    rt = environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if not os.path.exists(os.path.join(rt, "bus")):
        return [], (f"no systemd user manager for uid {os.getuid()} ({rt}/bus "
                    f"missing: user not lingering)")
    probe_env = dict(environ, XDG_RUNTIME_DIR=rt)
    try:
        r = subprocess.run([exe, "--user", "--scope", "-q", "--collect", "true"],
                           env=probe_env, capture_output=True, text=True, timeout=10)
    except Exception as e:  # noqa: BLE001
        return [], f"systemd-run probe failed ({type(e).__name__})"
    if r.returncode != 0:
        return [], f"systemd-run --user --scope refused: {(r.stderr or '').strip()[:200]}"
    environ["XDG_RUNTIME_DIR"] = rt
    argv = [exe, "--user", "--scope", "-q", "--collect", "-p", f"TasksMax={TASKS_MAX}"]
    if cap:
        argv += ["-p", f"MemoryMax={cap}", "-p", "MemorySwapMax=0"]
    return argv + ["--"], None


# ------------------------------------------------------- background priority
#
# BACKGROUND WORK YIELDS TO THE INTERACTIVE SERVER (prod
# measurement): load 29.7 on 8 CPUs, run queue 36-44, ~10 parallel
# pytest/vitest/tsc/vite suites from detached jobs and selfmod_ship runs, ALL
# at nice 0 like neo.web and the session worker. App icons took 4-4.6s,
# /api/integrations 5.4s, approve taps up to 7.3s, pane steps 12-14s, while
# the event loop itself was ~2% busy: CPU starvation, not loop blocking.
# Every job command (and selfmod_ship's test runs, and the promotion's SPA
# build) now starts at nice +N (NEO_DETACH_NICE, default 10; 0/off disables)
# and I/O best-effort level 7. Children inherit both. Every step is
# best-effort: failing to lower priority never stops the job.

NICE_ENV = "NEO_DETACH_NICE"
DEFAULT_NICE = 10
_IOPRIO_WHO_PROCESS = 1
_IOPRIO_CLASS_SHIFT = 13
_IOPRIO_CLASS_IDLE = 3
_IOPRIO_BE7 = (2 << _IOPRIO_CLASS_SHIFT) | 7
# ioprio_set / ioprio_get syscall numbers by machine (no libc wrapper exists).
_IOPRIO_NR = {"x86_64": (251, 252), "amd64": (251, 252),
              "aarch64": (30, 31), "arm64": (30, 31)}


def background_nice(env=None) -> int:
    """The nice increment for background work: NEO_DETACH_NICE from ``env``
    (then os.environ), default 10, 0/off/no/false disables, clamped 0..19."""
    raw = None
    for src in (env or {}, os.environ):
        if src.get(NICE_ENV) is not None:
            raw = str(src.get(NICE_ENV)).strip().lower()
            break
    if raw is None or raw == "":
        return DEFAULT_NICE
    if raw in ("0", "off", "no", "false", "none"):
        return 0
    try:
        return max(0, min(19, int(raw)))
    except ValueError:
        return DEFAULT_NICE


def _ioprio_syscalls():
    """(set, get) callables for ioprio, resolved in the PARENT so the forked
    child only makes a foreign call. (None, None) where unsupported."""
    try:
        import ctypes
        import platform
        nrs = _IOPRIO_NR.get(platform.machine().lower())
        if not nrs:
            return None, None
        libc = ctypes.CDLL(None, use_errno=True)
        sc = libc.syscall
        set_nr, get_nr = nrs
        return (lambda prio: sc(set_nr, _IOPRIO_WHO_PROCESS, 0, prio),
                lambda: sc(get_nr, _IOPRIO_WHO_PROCESS, 0))
    except Exception:  # noqa: BLE001
        return None, None


def low_priority_preexec(nice: int | None = None, env=None):
    """A ``preexec_fn`` that lowers the child to nice +N and I/O be/7, or None
    when disabled. Never raises inside the child: each step is wrapped. An
    I/O class already IDLE is left alone (be/7 would RAISE it)."""
    n = background_nice(env) if nice is None else max(0, min(19, int(nice)))
    if n <= 0:
        return None
    io_set, io_get = _ioprio_syscalls()

    def _lower() -> None:
        try:
            os.nice(n)
        except Exception:  # noqa: BLE001
            pass
        try:
            if io_set is not None:
                cur = io_get() if io_get is not None else -1
                if cur < 0 or (cur >> _IOPRIO_CLASS_SHIFT) != _IOPRIO_CLASS_IDLE:
                    io_set(_IOPRIO_BE7)
        except Exception:  # noqa: BLE001
            pass
    return _lower


def low_priority_label(nice: int | None = None, env=None) -> str:
    n = background_nice(env) if nice is None else nice
    if n <= 0:
        return f"priority unchanged ({NICE_ENV}=0)"
    return f"nice {n}, ionice be/7"


class JobGuard:
    """Supervises one job command: memory/process ceiling + orphan reaping."""

    def __init__(self, jd: Path | None, cap: int, *, source: str = "default",
                 interval: float = GUARD_INTERVAL, tasks_max: int = TASKS_MAX,
                 total_max: int = TOTAL_MAX,
                 scope: bool = True):
        self.jd = Path(jd) if jd is not None else None
        self.cap = int(cap or 0)
        self.source = source
        self.interval = interval
        self.tasks_max = tasks_max
        self.total_max = total_max
        self.scope = scope
        self.killed_for: str | None = None
        self.reaped = 0
        self.peak = 0

    @classmethod
    def for_job(cls, jd: Path, job: dict) -> "JobGuard":
        cap, src = job_mem_cap(job)
        return cls(jd, cap, source=src)

    def _note_kill(self, why: str) -> None:
        self.killed_for = why
        _say(f"killed: {why}")
        if self.jd is not None:
            try:
                _write_text(self.jd / KILLED_FILE, why + "\n")
            except OSError:
                pass

    def _watch(self, child, stop) -> None:
        me = os.getpid()
        while not stop.wait(self.interval):
            try:
                tree = descendants(me)
            except Exception:  # noqa: BLE001
                continue
            if not tree:
                continue
            # A zombie has no memory, so only the zeros need a second look.
            dead = [p for p, rss in tree.items() if not rss and _is_zombie(p)]
            total = len(tree) - _collect_adopted(dead)
            live = len(tree) - len(dead)
            rss = sum(tree.values())
            self.peak = max(self.peak, rss)
            why = None
            if self.cap and rss > self.cap:
                why = (f"memory cap ({_fmt_bytes(rss)} RSS across {live} "
                       f"live process(es) > {_fmt_bytes(self.cap)} [{self.source}])")
            elif self.tasks_max and live > self.tasks_max:
                why = f"process cap ({live} live processes > {self.tasks_max})"
            elif self.total_max and total > self.total_max:
                why = (f"process cap ({total} processes, finished ones included "
                       f"> {self.total_max})")
            if why:
                self._note_kill(why)
                kill_tree(me, child.pid, collect=False)
                return

    def call(self, cmd, cwd, env) -> int:
        import threading
        sub_why = _set_subreaper()
        if sub_why:
            _say(f"guard: not a subreaper ({sub_why}); orphans that leave the "
                 f"process group may escape the reap")
        env = dict(env or {})
        argv = list(cmd)
        if self.scope:
            pre, why = _user_scope_argv(self.cap, env)
            if pre:
                argv = pre + argv
                _say("guard: running in a systemd --user scope")
            else:
                _say(f"guard: no systemd scope ({why}); /proc supervisor only")
        _say(f"guard: memory cap {_fmt_bytes(self.cap) if self.cap else 'OFF'} "
             f"[{self.source}], process cap {self.tasks_max} live, "
             f"{self.total_max} with finished ones, orphans reaped at exit")
        _say(f"guard: {low_priority_label(env=env)}")
        child = subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True,
                                 preexec_fn=low_priority_preexec(env=env))
        stop = threading.Event()
        watcher = None
        if self.cap or self.tasks_max or self.total_max:
            watcher = threading.Thread(target=self._watch, args=(child, stop), daemon=True)
            try:
                watcher.start()
            except Exception as e:  # noqa: BLE001
                watcher = None
                _say(f"guard: watchdog not started ({type(e).__name__}); job runs uncapped")
        try:
            rc = child.wait()
        except BaseException:
            kill_tree(os.getpid(), child.pid)
            raise
        finally:
            stop.set()
        if watcher is not None:
            watcher.join(timeout=self.interval + 5)
        try:
            self.reaped = kill_tree(os.getpid(), child.pid)
        except Exception as e:  # noqa: BLE001
            _say(f"guard: reap failed ({type(e).__name__})")
        if self.reaped:
            _say(f"guard: reaped {self.reaped} leftover process(es) the job left running")
        if self.killed_for:
            return 137 if rc in (0, None) or rc < 0 else rc
        return rc


# ---------------------------------------------------------------- start/run

# ------------------------------------------------ jobs queued across an update
#
# After an update, every job launched by a worker that had started
# before it was refused, exit 126 "untrusted router import (neo already loaded
# from <old release>)". A turn's env names its release's browser-recorder
# bootstrap (PYTHONPATH=<release>/neo/core/autorecord_site plus
# NEO_AUTORECORD_ROOT, neo/core/engine.py), a worker keeps that env for life,
# and env.json saves it. Python runs the bootstrap before this file's first
# line, so the runner cron starts from the NEW release already holds the old
# release's ``neo``, and _neo refuses it. That refusal is right and stays.
#
# What changes is the env the runner is STARTED with: names inside the old
# release are moved to the same path inside this one, so nothing is loaded
# from the old tree at all. Only for a sibling release that is installed:
# directly in this release's own directory and, down to the named path, owned
# by root, writable by nobody else and free of links. Anything else is left as
# it was, and _neo refuses it as before.
_RELEASE_UID = 0
_AUTORECORD_ROOTS = ("NEO_AUTORECORD_ROOT", "ECHO_AUTORECORD_ROOT")


def _older_release(path: str, own: Path) -> str | None:
    """The name of the sibling release of ``own`` that ``path`` is in, if any.
    A name only: whether that release can be trusted is _installed's answer."""
    try:
        parts = Path(path).relative_to(own.parent).parts
    except ValueError:
        return None
    if own.parent.name != "releases" or not parts or parts[0] == own.name:
        return None
    return parts[0]


def _installed(path: str, base: Path) -> bool:
    """True when every directory from ``base`` (the releases dir) down to
    ``path`` is a real one, owned by root and writable by nobody else."""
    parts = Path(path).relative_to(base).parts
    if ".." in parts or parts[0].startswith("."):   # "." = a half-built tree
        return False
    try:
        for p in [base, *(base.joinpath(*parts[:n + 1]) for n in range(len(parts)))]:
            st = p.lstat()
            if (not stat.S_ISDIR(st.st_mode) or st.st_uid != _RELEASE_UID
                    or st.st_mode & 0o022):
                return False
    except OSError:
        return False
    return True


def _on_this_release(env: dict, own: Path) -> tuple[dict, str | None]:
    """``env`` with an older installed release's import paths moved to ``own``,
    and the release(s) they came from (None: nothing moved). All or nothing:
    one path that is not part of a proper install leaves the env as it was."""
    paths = (env.get("PYTHONPATH") or "").split(os.pathsep)
    old = [p for p in [*paths, *(env.get(k) or "" for k in _AUTORECORD_ROOTS)]
           if _older_release(p, own)]
    base = own.parent
    if not old or not all(_installed(p, base) for p in [str(own), *old]):
        return env, None

    def move(path: str) -> str:
        return str(own.joinpath(*Path(path).relative_to(base).parts[1:])) if path in old else path

    out = dict(env)
    if paths != [""]:
        out["PYTHONPATH"] = os.pathsep.join(map(move, paths))
    for k in _AUTORECORD_ROOTS:
        if out.get(k):
            out[k] = move(out[k])
    return out, ", ".join(sorted({_older_release(p, own) for p in old}))


def _start(jd: Path) -> int:
    """Start ``_run`` for a job in its own session. Returns the pid."""
    job = _read_json(jd / "job.json", {})
    env = _read_env(jd)
    if env and _sdir(jd) == Path(jd):   # queued by an older release
        try:
            _save_env(jd, _new_store(job.get("name") or Path(jd).name), env)
        except OSError:
            pass  # it runs all the same, and is cut down like a running one
    env = env or dict(os.environ)
    py = job.get("python") or sys.executable
    runner = Path(__file__).resolve()
    own = runner.parents[1]
    env, moved = _on_this_release(env, own)
    log = open(jd / "log", "ab")
    if moved:
        log.write(f"=== launched before an update: moved from release {moved} "
                  f"to {own.name}\n".encode())
        log.flush()
    p = subprocess.Popen([py, str(runner), "_run", str(jd)],
                         cwd=str(jd), env=env,     # its folder says whose it is
                         stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                         start_new_session=True, close_fds=True)
    log.close()
    job.update(state="running", started_at=_now(), runner_pid=p.pid)
    _write_json(jd / "job.json", job)
    return p.pid


def _say(msg: str) -> None:
    sys.stdout.write(f"=== {msg}\n")
    sys.stdout.flush()


# The runner's guard for the job command now running (set by cmd_run only,
# so a direct _run_with_auth / _call from a test or tool runs unsupervised).
_ACTIVE_GUARD: "JobGuard | None" = None


def _call(cmd, cwd, env, guard: "JobGuard | None" = None) -> int:
    guard = guard if guard is not None else _ACTIVE_GUARD
    try:
        if guard is not None:
            return guard.call(cmd, cwd, env)
        return subprocess.call(cmd, cwd=cwd, env=env,
                               preexec_fn=low_priority_preexec(env=env))
    except Exception as e:  # noqa: BLE001
        _say(f"could not start: {e}")
        return 127


SCRATCH_ENV, RESULTS_ENV = "NEO_JOB_SCRATCH", "NEO_JOB_RESULTS"


def _forget_scratch(env: dict) -> None:
    """A job started by a job gets a temporary folder of its own."""
    parent = env.pop(SCRATCH_ENV, None)
    env.pop(RESULTS_ENV, None)
    for k in ("TMPDIR", "TMP", "TEMP"):
        if parent and (env.get(k) or "").startswith(parent):
            env.pop(k)


def _with_scratch(jd: Path, env: dict) -> dict:
    """The job's own temporary folder (neo/core/job_scratch.py), as TMPDIR and
    NEO_JOB_SCRATCH. A job never fails for want of one."""
    try:
        return _neo("neo.core.job_scratch").create(jd, env)
    except Exception as e:  # noqa: BLE001
        _say(f"no temporary folder of its own ({type(e).__name__})")
        return env


# Where this server keeps its settings, noted before _trusted_base drops the
# name: it decides what is cleaned, never who pays.
_SETTINGS_ENV = {k: os.environ[k] for k in ("NEO_STATE_DB",) if os.environ.get(k)}


def _drop_scratch(jd: Path | None = None) -> None:
    """Delete the temporary folder of job ``jd``, or of every job of this
    account that is over (killed, restarted, or kept at its end)."""
    added = {k: v for k, v in _SETTINGS_ENV.items() if k not in os.environ}
    os.environ.update(added)
    try:
        js = _neo("neo.core.job_scratch")
        if jd is None:
            js.sweep()
            return
        for d in js.folders():
            if js.ss.read_json(d / js.MARKER).get("job") == str(Path(jd).resolve()):
                why = js.drop(d)
                _say("temporary folder deleted" if why == "gone"
                     else f"temporary folder kept: {why}")
    except Exception as e:  # noqa: BLE001 -- cleaning must never fail a job
        _say(f"temporary folder not cleaned ({type(e).__name__})")
    finally:
        for k in added:
            os.environ.pop(k, None)


def _run_with_auth(jd: Path, job: dict, repo: Path | None = None, store=None) -> int:
    """Run the job's command ONCE on what auth_env decides for the verified
    requester, and settle it on the ledger + seat log. Never logs a
    credential.

    Trust: the router is imported from detach's own tree
    (prepended; refused if already loaded from elsewhere), the store is that
    tree's state.db, and the launcher's env loses every credential and
    store path before the router reads it.

    No replay: a detached command is never run a second time. A seat that
    refused it is PARKED (note_turn_meter), so the NEXT launch lands on the
    org key; this one reports its failure. Whether a command did work
    before it hit the limit cannot be proven from its output, so it is not
    guessed (round-2 review: the replay test wrote a file and ran twice).

    Exit code: a refused decision for a Claude launch is 126 (nothing ran);
    a run whose structured result says ``is_error`` exits non-zero even if
    the process returned 0."""
    try:
        so = _neo("neo.core.spawn_options")
    except UntrustedImport as e:
        _say(f"REFUSED: untrusted router import ({e})")
        return 126
    repo = Path(repo) if repo is not None else REPO
    base = _trusted_base(so)
    tn = job.get("task_number")
    who = verified_requester(base, repo, job.get("requester"), tn)
    if store is None:
        store = _open_store(repo)
    log = jd / "log"
    cmd = job.get("cmd") or []
    try:
        d = (_host_auth(so, base, job) if who is None and store is None else None) \
            or resolve_worker_auth(base, requester=who, store=store)
    except Exception as e:  # noqa: BLE001
        _say(f"REFUSED: could not resolve a Claude credential ({type(e).__name__})")
        return 126
    if not d.authorized:
        if _is_claude_cmd(cmd):
            # No payer = no Claude launch, never the box login file.
            _say(f"REFUSED: no authorized Claude credential for this job "
                 f"({d.reason}) -- never the box login file")
            return 126
        # detach is a general job runner (tests, builds): a job that is not
        # a Claude launch still runs, on the ROUTER's refused env -- no key,
        # no token, HOME/config pointed at nothing -- so any claude it starts
        # finds no credential. Nothing was handed out, nothing is ledgered.
        _say(f"no Claude credential for this job ({d.reason}); running it "
             f"credential-free")
        try:
            env = _pin_routed_env(jd, d.env, so)
        except OSError as e:
            _say(f"REFUSED: could not install the claude shim ({e})")
            return 126
        return _call(cmd, job.get("cwd"), _with_scratch(jd, env))
    if _is_claude_cmd(cmd) and "/" in str(cmd[0]):
        # By its path it walks around the shim that adds the send guards: add them here.
        try:
            cmd = [cmd[0], *so.with_guards([str(a) for a in cmd[1:]])]
        except so.GuardHooksError as e:
            _say(f"REFUSED: no send guards ({e})")
            return 126
    _say(f"auth: {d.meter}" + (f" ({who})" if d.meter == so.SEAT_METER else ""))
    try:
        offset = log.stat().st_size
    except OSError:
        offset = 0
    try:
        env = _pin_routed_env(jd, d.env, so)
        for name in so.HOOKLESS_ENV:
            env.pop(name, None)
    except OSError as e:
        _say(f"REFUSED: could not install the claude shim ({e})")
        return 126
    try:
        (jd / LIMIT_FILE).unlink()
    except OSError:
        pass
    rc = _call(cmd, job.get("cwd"), _with_scratch(jd, env))
    events, tail = _structured_result(log, offset)
    res = so.cli_output_result(events, failed=rc != 0, meter=d.meter, decision=d)
    if res.get("is_error") and not _is_claude_cmd(cmd) and not _limit_said(tail.encode(), so):
        # A script's output is not the CLI's: a 429 in it is a duration, a
        # test count or a token count. Only the CLI's own limit wording
        # counts there (a call the shim saw refused has its own record).
        res["error"] = "the job failed"   # never empty: then its numbers are searched
    elif res.get("is_error") and tail:
        # The CLI's last words are evidence for the PARK decision
        # (looks_rate_limited reads ``error``) — never summed into cost.
        res["error"] = tail[-8000:]
    cost = _job_cost(jd)
    # The calls the shim resumed on another meter it ledgered itself, one
    # row per attempt: the runner books only the rest.
    owed = _job_cost(jd, unsettled_only=True) if cost is not None else None
    settle = True
    if owed is not None:
        if owed.get("settled_by_shim") and not owed.get("sessions") and not owed.get("untracked"):
            settle = False
        else:
            try:
                # The sessions the shim tagged ARE this attempt's spend: they
                # replace the result-event figures (never added to them, so a
                # session that also printed a result line is booked once).
                res = _neo("neo.core.job_cost").ledger_result(res, owed)
            except Exception as e:  # noqa: BLE001
                _say(f"cost: not applied to the ledger ({type(e).__name__})")
                cost = None
    if settle and isinstance(d, _HostDecision):
        _host_settle(d, res)
    elif settle:
        so._settle_attempt(store, res, requester=who, task_number=tn, source="detach")
    if rc != 0 or res.get("is_error"):
        _note_limit_exit(jd, so, res, d.meter, script=not _is_claude_cmd(cmd))
    if cost is not None:
        try:
            _neo("neo.core.job_cost").write_cost(jd, cost, meter=d.meter)
        except Exception as e:  # noqa: BLE001
            _say(f"cost: cost.json not written ({type(e).__name__})")
    if rc == 0 and res.get("is_error"):
        return 1   # a structured is_error is a failure, whatever the exit code
    return rc


def _note_limit_exit(jd: Path, so, res: dict, meter: str, *, script: bool = False) -> None:
    """A failed job that ended on a credential limit says so in its log and
    leaves ``limit_exit.json`` for the finish-wake text (the shim wrote it
    already when a supervised call could not move). For a ``script`` the
    words in its output are a guess, and are recorded as one."""
    try:
        lim = _read_json(jd / LIMIT_FILE, None)
        if not isinstance(lim, dict):
            if not so.looks_rate_limited(res):
                return
            lim = {"meter": meter, "said": _limit_said(str(res.get("error") or "").encode(), so),
                   "why": "the call was not one the shim could resume", "at": _now()}
            if script:
                lim["guess"] = True
            _write_json(jd / LIMIT_FILE, lim)
        if lim.get("guess"):
            _say("limit: the job's last output mentions a credential limit; the runner "
                 "cannot tell whether that stopped it. Check this log before relaunching.")
            return
        if script:
            _say(f"limit: a Claude call inside this job was refused on a {lim.get('meter')} "
                 f"credential limit ({lim.get('why')}). Check this log for what is "
                 "unfinished and relaunch that part now.")
            return
        _say(f"limit: the job stopped on a {lim.get('meter')} credential limit "
             f"({lim.get('why')}); it did NOT finish. Relaunch the unfinished part now.")
    except Exception:  # noqa: BLE001
        pass


def _job_cost(jd: Path, unsettled_only: bool = False) -> dict | None:
    """The job's own Claude sessions, priced (neo.core.job_cost), or None:
    no session recorded, or any failure. FAIL OPEN -- a pricing error is
    one log line, never a changed exit code, auth, wake or DONE."""
    try:
        jc = _neo("neo.core.job_cost")
        return jc.price_job(jd, unsettled_only=True) if unsettled_only else jc.price_job(jd)
    except Exception as e:  # noqa: BLE001
        _say(f"cost: not recorded ({type(e).__name__})")
        return None


# ------------------------------------------------------- auto progress feed
#
# A detached job had a progress card only when the
# model remembered to emit one, and "Progress card for every running fix,
# automatically" was a rule in prose. Now every launch from a task workspace
# writes attachments/progress-job-<name>.json naming the job ("job": the card
# then asks the server whether the runner is alive, see job_liveness), the
# runner refreshes it every AUTO_FEED_SECS with the job's last log line while
# it lives (so a dead runner's feed goes stale, honestly), and marks it done
# or failed at exit. neo.core.turn_epilogue appends the card to the reply of
# the turn that launched the job when the reply did not carry one itself.

AUTO_FEED_PREFIX = "progress-job-"
AUTO_FEED_SECS = 20


def auto_feed_path(cwd: Path, name: str) -> Path | None:
    """Where the default feed for job ``name`` lives, or None when ``cwd``
    is not a task workspace (no attachments dir, not under workspaces/)."""
    try:
        cwd = Path(cwd)
        if (cwd / "attachments").is_dir() or cwd.parent.name == "workspaces":
            return cwd / "attachments" / f"{AUTO_FEED_PREFIX}{name}.json"
    except Exception:  # noqa: BLE001
        pass
    return None


def _feed_detail(jd: Path) -> str | None:
    try:
        return _neo("neo.core.task_workers").last_log_line(Path(jd) / "log")
    except Exception:  # noqa: BLE001
        return None


def write_auto_feed(path: Path | None, name: str, *, state: str, headline: str,
                    detail: str | None = None, done: bool = False,
                    cmd=None) -> bool:
    """(Re)write the default feed atomically. Never raises; False on failure.
    Refuses to clobber a feed at that path that is not ours ("auto")."""
    if path is None:
        return False
    try:
        path = Path(path)
        if path.is_symlink():
            return False
        old = _read_json(path, None) if path.exists() else None
        if isinstance(old, dict) and not old.get("auto"):
            return False
        # The job NAME only, never the command line: attachments are served
        # to everyone the task is shared with, and an argv can carry a
        # secret (the log reader skips the "=== start:" header for the same
        # reason). ``cmd`` is accepted for compatibility and ignored.
        label = f"Background job {name}"
        stage = {"key": "job", "label": label, "state": state}
        if detail:
            stage["detail"] = [detail]
        feed = {"updated": _now(), "auto": True, "job": name, "headline": headline,
                "done": bool(done), "stages": [stage]}
        path.parent.mkdir(parents=True, exist_ok=True)
        import tempfile
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                   dir=str(path.parent))
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps(feed))
            os.chmod(tmp, 0o644)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return True
    except Exception:  # noqa: BLE001
        return False


def _other_feed_names_job(path: Path, name: str) -> bool:
    """A feed the job (or model) wrote itself names this job: stop refreshing
    ours so the newest-wins Workers panel shows theirs."""
    try:
        for f in path.parent.glob("*.json"):
            if f == path or f.is_symlink() or f.stat().st_size > 256_000:
                continue
            d = _read_json(f, None)
            if isinstance(d, dict) and d.get("job") == name and not d.get("auto"):
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _auto_feed_loop(path: Path, name: str, jd: Path, stop) -> None:
    while not stop.wait(AUTO_FEED_SECS):
        if _other_feed_names_job(path, name):
            return
        detail = _feed_detail(jd)
        if stop.is_set():          # the job ended meanwhile: never overwrite
            return                 # the runner's final done/failed write
        write_auto_feed(path, name, state="running",
                        headline=detail or f"{name}: running", detail=detail)


def _card_marker(name: str) -> str:
    meta = {"type": "progress", "title": f"Background job: {name}",
            "file": f"{AUTO_FEED_PREFIX}{name}.json", "poll_secs": 10,
            "draft_id": f"progress-job-{name}", "job": name}
    return "[DRAFT_CARD: " + json.dumps(meta) + "]"


def cmd_run(jd: Path) -> int:
    jd = Path(jd)
    job = _read_json(jd / "job.json", {})
    env = _read_env(jd)
    try:    # this process has them all now
        with _edit_env(jd) as saved:
            _trim(saved)
    except OSError:
        pass
    _write_text(jd / "pid", str(os.getpid()))
    # Started for real: the start check must not fire. (Not written back to
    # job.json here -- _start may still be writing runner_pid.)
    with _edit_wakes(jd) as w:
        _owe_cancel(w, job, "startcheck")
    _flush_wakes(jd, job, env)
    sys.stdout.write(f"=== {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} "
                     f"start: {job.get('cmd')}\n")
    sys.stdout.flush()
    feed = Path(job["auto_feed"]) if job.get("auto_feed") else None
    stop = refresher = None
    if feed is not None:
        import threading
        name = job.get("name", jd.name)
        write_auto_feed(feed, name, state="running", headline=f"{name}: running")
        stop = threading.Event()
        refresher = threading.Thread(target=_auto_feed_loop,
                                     args=(feed, name, jd, stop), daemon=True)
        refresher.start()
    global _ACTIVE_GUARD
    try:
        _ACTIVE_GUARD = JobGuard.for_job(jd, job)
    except Exception as e:  # noqa: BLE001 -- fail open: the job still runs
        _say(f"guard: unavailable ({type(e).__name__}: {e}); job runs unsupervised")
        _ACTIVE_GUARD = None
    try:
        rc = _run_with_auth(jd, job)
    finally:
        _ACTIVE_GUARD = None
        if stop is not None:
            stop.set()
            refresher.join(timeout=10)   # its last write lands BEFORE ours
    sys.stdout.write(f"=== {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} exit={rc}\n")
    sys.stdout.flush()
    _write_text(jd / "exit", f"{rc}\n")
    if feed is not None:
        # Mark the card finished FIRST: nothing after this may leave it
        # reading "running" (a stale feed of a dead job reads stalled).
        name = job.get("name", jd.name)
        ok = str(rc).strip() == "0"
        detail = _feed_detail(jd)
        write_auto_feed(feed, name, state="done" if ok else "failed",
                        headline=(f"{name}: finished" if ok
                                  else f"{name}: failed (exit {rc})"),
                        detail=detail, done=True)
    job = _read_json(jd / "job.json", job)  # rearm may have refreshed it
    env = _read_env(jd) or env
    job.update(state="done", exit=rc, finished_at=_now())
    _finish(jd, job, _done_text(job.get("name", jd.name), jd, rc), env)
    _drop_scratch(jd)
    return 0


def _finish(jd: Path, job: dict, text: str, env: dict) -> None:
    """The job is over: queue its wake and the revoke of its credentials,
    write DONE, then send. The order is the guarantee: DONE never waits on the
    service, and once it exists both are already on disk for whoever sends."""
    queued = _owe_revokes(jd, job, env)  # its vault access ends with it
    with _edit_wakes(jd) as w:
        _owe_wake(w, "done", text, 30)
        _owe_cancel(w, job, "checkin", after="done")
    _write_json(jd / "job.json", job)
    fd = os.open(jd, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # From DONE on, a relaunch may rename this dir: hold on to it.
        own = Path(f"/proc/self/fd/{fd}")
        own = own if (own / "job.json").exists() else jd
        _write_text(own / "DONE", f"{_now()}\n")
        if queued:
            _revoke_prior_creds(own, env)
        else:
            _revoke_unqueued(job, env)
        _flush_wakes(own, job, env)
        rid = _read_wakes(own)["booked"].get("done")
        with _edit_job(own) as saved:
            for k in ("wake_errors", "done_reminder_id", *(() if queued else ("job_cred",))):
                if job.get(k):
                    saved[k] = job[k]
            if rid:
                saved["done_reminder_id"] = rid
        if _to_send(own):
            _spawn_wakes(own)
        else:
            _drop_values(own)
    finally:
        os.close(fd)


# ------------------------------------------------------- job credential
#
# Browser work runs as a background job, and a job needs vault access to sign
# in. Every job gets, BY DEFAULT, its
# own credential (neo.core.job_credential): minted here over loopback with the
# launching turn's token, bound to that requester + task + this job, reaching
# only the task's browser pane (server-side vault_* fills included, reveal
# never) and audited per use. It is saved with the job's env as NEO_JOB_TOKEN,
# which neo.domain.social_browser / `neo pane` send; it is revoked the moment
# the command exits. The token is never printed or logged; job.json keeps
# only its id and expiry.
#
# A REVOKE IS RETRIED. It was tried once, so a job that
# ended while the web service restarted left its credential valid until it
# expired. At the end of the job its token now moves out of the saved env into
# prior_creds.json next to it, marked ``due``, and whoever sends the owed wakes (the
# runner, the helper, the cron tick) also revokes what is due there, until the
# host says yes, refuses, or the credential has expired; then it is deleted.
# It waits in THAT file and not a new one because the web app's workspace
# hand-off keeps env.json and prior_creds.json private by name
# (neo/web/routes/tasks.py _JOB_SECRET_FILES) and opens every other file.

JOB_CRED_ENV = "NEO_JOB_TOKEN"
JOB_DIR_ENV = "NEO_JOB_DIR"
# Credentials still to be revoked (0600, never printed): those a rearm
# superseded while the job runs, and at its end (``due``) its own.
PRIOR_CREDS_FILE = "prior_creds.json"
CRED_MAX_SECS = 12 * 3600   # job_credential.MAX_TTL_SECS: none lives longer
HOST_AUTH_PATH = "/internal/turn/claude-auth"
MINT_PATH = "/api/job-credentials"
REVOKE_PATH = "/api/job-credentials/revoke"


def _loopback_post(path: str, body: dict, headers: dict, env: dict | None = None,
                   timeout: float = 5.0) -> tuple[int, dict]:
    """(status, json) for one loopback POST to the host. (0, {}) on no answer."""
    import urllib.error
    import urllib.request
    e = os.environ if env is None else env
    port = e.get("VULCAN_PORT") or "8443"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", method="POST",
        data=json.dumps(body).encode(),
        headers={**headers, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 — loopback
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads(err.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return err.code, {}
    except Exception:  # noqa: BLE001
        return 0, {}


def _mint_job_cred(name: str, env: dict) -> tuple[dict | None, str | None]:
    """(``{"token", "jti", "expires_at"}``, None) or (None, why). Fail-soft:
    a job without one still runs, it just has no pane/vault identity of its
    own past the turn token."""
    tok = (env.get("NEO_TURN_TOKEN") or "").strip()
    if not tok:
        return None, "no turn token"
    code, out = _loopback_post(MINT_PATH, {"job": name}, {"X-Neo-Turn-Token": tok}, env)
    if code == 200 and out.get("ok") and out.get("token") and out.get("jti"):
        return {"token": out["token"], "jti": out["jti"],
                "expires_at": out.get("expires_at")}, None
    return None, (out.get("error") if isinstance(out, dict) and out.get("error")
                  else (f"HTTP {code}" if code else "host unreachable"))


def _revoke_job_cred(tok: str, env: dict) -> tuple[str, str | None]:
    """One try at revoking a credential with itself: ``("revoked", None)``,
    ``("refused", why)`` (final) or ``("down", why)`` (try again later)."""
    code, out = _loopback_post(REVOKE_PATH, {}, {"X-Neo-Job-Token": tok}, env)
    out = out if isinstance(out, dict) else {}
    if code == 200 and out.get("ok"):
        return "revoked", None
    why = str(out.get("error") or f"HTTP {code}") if code else "host unreachable"
    final = 400 <= code < 500 and code not in (408, 425, 429)
    return ("refused" if final else "down"), why


def _read_creds(jd: Path) -> list[dict]:
    out: list[dict] = []
    for d in dict.fromkeys((_sdir(jd), Path(jd))):   # the job dir: an older release's
        got = _read_json(d / PRIOR_CREDS_FILE, [])
        for e in got if isinstance(got, list) else []:
            if isinstance(e, dict) and all(o.get("token") != e.get("token") for o in out):
                out.append(e)
    return out


@contextlib.contextmanager
def _edit_creds(jd: Path):
    """Read-modify-write of the credentials still to be revoked; the file goes
    when the last one does. Never held while talking to the host."""
    with _flock(Path(jd) / (PRIOR_CREDS_FILE + ".lock"), wait=True):
        p, stray = _sdir(jd) / PRIOR_CREDS_FILE, Path(jd) / PRIOR_CREDS_FILE
        creds = _read_creds(jd)
        yield creds
        if creds:
            _write_json(p, creds, mode=0o600)
        else:
            p.unlink(missing_ok=True)
        if stray != p:
            stray.unlink(missing_ok=True)


def _revokes_due(jd: Path) -> int:
    """How many credentials of this job wait to be revoked. The ones a running
    job may still hold are not due."""
    return sum(1 for e in _read_creds(jd) if e.get("due"))


def _keep_cred(creds: list[dict], tok, cred: dict | None, **extra) -> None:
    """Add a credential to ``creds`` once, with what is known of its expiry."""
    tok = (tok or "").strip()
    if tok and all(e.get("token") != tok for e in creds):
        creds.append({"token": tok, "jti": (cred or {}).get("jti"),
                      "expires_at": (cred or {}).get("expires_at"), **extra})


def _owe_revokes(jd: Path, job: dict, env: dict | None = None) -> bool:
    """The job is over: every credential it had is due. File work only, and
    never raises. False when it could not be written down (a full disk): the
    caller then tries once with ``_revoke_unqueued``, as nothing will retry.
    ``env``: the caller's copy, for when the saved one cannot be read."""
    try:
        with _edit_env(jd) as saved:
            with _edit_creds(jd) as creds:
                _keep_cred(creds, saved.get(JOB_CRED_ENV) or (env or {}).get(JOB_CRED_ENV),
                           job.get("job_cred"))
                for e in creds:
                    e["due"] = e.get("due") or _now()
            saved.pop(JOB_CRED_ENV, None)   # one copy, and it goes when it is spent
        return True
    except Exception:  # noqa: BLE001
        return False


def _revoke_unqueued(job: dict, env: dict) -> None:
    cred, tok = job.get("job_cred"), (env.get(JOB_CRED_ENV) or "").strip()
    if cred and tok:
        outcome, why = _revoke_job_cred(tok, env)
        _note_revoke(job, {"jti": cred.get("jti")}, outcome,
                     f"{why} (not queued for a retry)" if why else None)


def _note_revoke(job: dict, ent: dict, outcome: str, why: str | None) -> None:
    """What became of one credential, in job.json: its id, never its value."""
    cred = job.get("job_cred") or {}
    if ent.get("jti") and cred.get("jti") == ent["jti"]:
        rec = cred
    else:
        prior = job.setdefault("job_creds_prior", [])
        rec = next((c for c in prior if c.get("jti") == ent.get("jti")), None)
        if rec is None:
            rec = {"jti": ent.get("jti")}
            prior.append(rec)
    if outcome == "revoked":
        rec.pop("revoke_error", None)
        rec["revoked_at"] = _now()
        if rec is not cred:
            job["job_cred_prior_revoked"] = int(job.get("job_cred_prior_revoked") or 0) + 1
    else:
        rec["revoke_error"] = f"refused: {why}" if outcome == "refused" else why


def _revoke_prior_creds(jd: Path, env: dict) -> None:
    """Revoke the credentials that are due, stopping at the first outage. One
    sender at a time; a success, a refusal and an expiry each end an entry.
    Never raises, and no error text carries a token."""
    jd = Path(jd)
    if not _revokes_due(jd):
        return
    try:
        with _flock(jd / (PRIOR_CREDS_FILE + ".send"), wait=False) as mine:
            if not mine:
                return
            with _edit_creds(jd) as creds:   # rewritten, so 0600 again if it was opened
                todo = [dict(e) for e in creds if e.get("due")]
            for ent in todo:
                expires = int(ent.get("expires_at") or 0) or int(ent["due"]) + CRED_MAX_SECS
                if _now() > expires:
                    outcome, why = "expired", "expired before the host answered"
                else:
                    outcome, why = _revoke_job_cred(ent.get("token") or "", env)
                with _edit_job(jd) as job:
                    _note_revoke(job, ent, outcome, why)
                if outcome == "down":
                    return
                with _edit_creds(jd) as creds:
                    creds[:] = [e for e in creds if e.get("token") != ent.get("token")]
    except Exception:  # noqa: BLE001 -- still due: the next tick tries again
        pass


def _job_alive(jd: Path) -> bool:
    """True while the job's runner process is still running (pid alive, no DONE)."""
    if (Path(jd) / "DONE").exists():
        return False
    try:
        return _pid_alive(int((Path(jd) / "pid").read_text().strip()))
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- commands

# Interpreters whose first non-flag argument is the script they run: a missing
# script there is caught at launch too (``bash fix.sh`` with no fix.sh).
_INTERPRETERS = {"bash", "sh", "zsh", "python", "python3", "node"}
_BY_SUFFIX = {".sh": ["bash"], ".bash": ["bash"], ".py": [None]}  # None = this python


def preflight_command(command: list[str], cwd: Path, env: dict) -> tuple[list[str], str | None]:
    """Prove the command can START before anything is queued, so a launch
    that would die with exit 127 fails in the turn that launched it.

    Example: ``detach.py launch samplejob -- ./retry.sh``
    on a script without the x bit queued fine, booked its reminders and was
    reported as "retrying every 30 seconds" — then exited 127 in cron a minute
    later, after the turn had moved on. Here:

    * a path that is not a file is refused now, with the path in the error;
    * a file that is not executable is run through its interpreter (the
      shebang, else ``.sh``/``.bash`` -> bash, ``.py`` -> this python) and
      the launch SAYS so; anything else is refused with the chmod to run;
    * a bare name not on the job's PATH is refused now;
    * ``bash x.sh`` / ``python3 x.py`` with no such script is refused now.

    Returns ``(command_to_run, note)``; raises SystemExit on refusal."""
    argv0 = command[0]
    path_env = env.get("PATH") or os.defpath

    def _file(arg: str) -> Path:
        q = Path(arg).expanduser()
        return q if q.is_absolute() else (cwd / q)

    if "/" not in argv0:
        if not shutil.which(argv0, path=path_env):
            raise SystemExit(f"cannot launch: {argv0!r} is not on the job's PATH "
                             f"(it would exit 127). Give the full path.")
        if os.path.basename(argv0) in _INTERPRETERS:
            script = next((a for a in command[1:] if not a.startswith("-")), None)
            if script and script.endswith((".sh", ".bash", ".py", ".js", ".mjs")) \
                    and not _file(script).is_file():
                raise SystemExit(f"cannot launch: {argv0} would run {script!r}, "
                                 f"which does not exist under {cwd}")
        return list(command), None

    f = _file(argv0)
    if not f.is_file():
        raise SystemExit(f"cannot launch: {f} does not exist or is not a file")
    if os.access(f, os.X_OK):
        return list(command), None
    interp: list[str] | None = None
    try:
        with open(f, "rb") as fh:
            first = fh.readline(256).decode("utf-8", "replace").strip()
    except OSError:
        first = ""
    if first.startswith("#!") and first[2:].strip():
        interp = first[2:].split()
        if not shutil.which(interp[0], path=path_env) and not os.access(interp[0], os.X_OK):
            interp = None
    if interp is None and f.suffix in _BY_SUFFIX:
        interp = [x or sys.executable for x in _BY_SUFFIX[f.suffix]]
    if interp is None:
        raise SystemExit(f"cannot launch: {f} is not executable and has no shebang "
                         f"or known suffix. Run `chmod +x {f}` or put the "
                         f"interpreter first (e.g. `-- bash {argv0}`).")
    note = (f"{argv0} is not executable; running it as `{' '.join(interp)} {argv0}`")
    return interp + list(command), note


def cmd_launch(name: str, command: list[str], *, cwd: Path, check_in_min: int,
               wait_start_secs: float = 0,
               vault: bool = True, mem: str | None = None) -> dict:
    if not NAME_RE.match(name or ""):
        raise SystemExit(f"bad job name {name!r}: use letters, digits, . _ - (max 64)")
    if not command:
        raise SystemExit("nothing to run: put the command after --")
    try:
        mem_max = parse_mem(mem)
    except ValueError as e:
        raise SystemExit(str(e))
    cwd = Path(cwd).resolve()
    command, preflight_note = preflight_command(list(command), cwd, dict(os.environ))
    jd = _job_dir(cwd, name)
    if jd.exists():
        old = _read_json(jd / "job.json", {})
        stuck = diagnose_start(jd) is not None and \
            _now() - int(old.get("created_at") or 0) >= STALE_QUEUE_SECS
        if not (jd / "DONE").exists() and old.get("state") in ("queued", "running") \
                and not stuck:
            raise SystemExit(f"job {name!r} is already {old.get('state')} — "
                             f"`detach.py status {name}`; pick a new name to run another")
        _set_aside(jd, jd.with_name(f"{name}.{_now()}"))
    # CRON PREFLIGHT: install the line that will start this job
    # BEFORE anything is queued, and refuse when crontab took the write but the
    # line for THIS spool is not there -- a launch nothing will ever start must
    # not be reported as queued. (False = no usable crontab: setsid below.)
    via_cron = ensure_cron()
    if via_cron is None:
        raise SystemExit(
            f"refusing to queue {name!r}: crontab accepted the write but has no "
            f"'{CRON_TAG}:{_norm_spool(_spool_dir())}' line, so the cron side would "
            "never see this spool. Run `crontab -l` to see what is installed; "
            "nothing was queued.")
    try:
        store = _new_store(name)
    except OSError as e:
        raise SystemExit(f"cannot launch {name!r}: no private place to keep its "
                         f"environment ({e}); nothing was queued.")
    jd.mkdir(parents=True)
    os.chmod(jd, DIR_MODE)
    env = dict(os.environ)
    tn = _env_get("NEO_TASK_NUMBER", None, env)
    job = {"name": name, "cmd": list(command), "cwd": str(cwd), "python": sys.executable,
           "task_number": int(tn) if (tn or "").isdigit() else None,
           # WHO the job runs for: a hint the runner checks against the turn
           # token's verified principal before it bills anyone's seat. The
           # credential itself is resolved at run time and never stored.
           "requester": (_env_get("NEO_REQUESTER", None, env) or "").strip().lower() or None,
           "created_at": _now(), "state": "queued",
           "check_in_min": int(check_in_min)}
    if mem_max is not None:
        job["mem_max"] = mem_max   # else NEO_DETACH_MEM / 6G at run time
    env.pop(JOB_CRED_ENV, None)  # never inherit a parent job's credential
    env.pop(JOB_DIR_ENV, None)   # ...nor the parent job's dir it is re-read from
    _forget_scratch(env)         # ...nor its temporary folder
    vault_why = "--no-vault"
    if vault:
        cred, vault_why = _mint_job_cred(name, env)
        if cred:
            env[JOB_CRED_ENV] = cred["token"]
            job["job_cred"] = {"jti": cred["jti"], "expires_at": cred["expires_at"]}
    _save_env(jd, store, env)
    _write_text(jd / "log", "")
    # AUTO PROGRESS FEED: a launch from a task's workspace gets
    # its card's feed now, before the runner starts, so the card is never empty.
    feed = auto_feed_path(cwd, name) if job.get("task_number") else None
    if feed is not None and write_auto_feed(feed, name, state="queued",
                                            headline=f"{name}: queued",
                                            cmd=command):
        job["auto_feed"] = str(feed)
    with _edit_wakes(jd) as w:
        _owe_wake(w, "checkin", _checkin_text(name, jd), int(check_in_min) * 60)
        _owe_wake(w, "startcheck", _startcheck_text(name, jd, command), START_CHECK_SECS)
    _flush_wakes(jd, job)
    booked = _read_wakes(jd)["booked"]
    job["checkin_reminder_id"] = booked.get("checkin")
    job["startcheck_reminder_id"] = booked.get("startcheck")
    if via_cron:
        sp = _spool_dir()
        sp.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(sp, DIR_MODE)
        except OSError:
            pass
        _write_json(sp / f"{_now()}-{os.getpid()}-{name}.json",
                    {"job_dir": str(jd), "secrets": str(store)})
        job["launcher"] = "cron"
        job["spool"] = _norm_spool(sp)
        _write_json(jd / "job.json", job)
    else:
        job["launcher"] = "setsid"
        _write_json(jd / "job.json", job)
        _start(jd)
        if _owed(jd):
            _spawn_wakes(jd)  # no cron tick to send them
    pending = _owed(jd)
    started = wait_start(jd, wait_start_secs) if wait_start_secs else _started_alive(jd)
    return {"job": name, "dir": str(jd), "launcher": job["launcher"],
            "starts": "within 60s (cron)" if via_cron else "now",
            # START PROOF: a launch is not a start.
            "started": started, "claimable": started,
            "say": ("RUNNING: status shows the runner alive." if started
                    else QUEUED_SAY.format(name=name)),
            "start_check_reminder": job.get("startcheck_reminder_id"),
            "survives_service_restart": via_cron,
            "check_in_reminder": job.get("checkin_reminder_id"),
            **({"reminders_pending": f"{', '.join(pending)}: the web service did not "
                "answer (restarting?); they are booked as soon as it is back"}
               if pending else {}),
            "wakes_thread_on_finish": bool(job.get("task_number")),
            # Its own pane + vault-fill credential (revoked at exit), or why not.
            "vault": bool(job.get("job_cred")),
            **({} if job.get("job_cred") else {"vault_unavailable": vault_why}),
            **({"preflight": preflight_note} if preflight_note else {}),
            # The progress card for this job. The reply gets it
            # appended automatically when the turn did not emit one.
            **({"progress_card": _card_marker(name),
                "progress_feed": job["auto_feed"]} if job.get("auto_feed") else {}),
            "mem_cap": (lambda c: _fmt_bytes(c[0]) if c[0] else "off")(job_mem_cap(job)),
            "worker_guidance": WORKER_GUIDANCE,
            "files": {"log": str(jd / "log"), "exit": str(jd / "exit"),
                      "done_marker": str(jd / "DONE")}}


def _spool_from_log_fd(fd: int = 1) -> Path | None:
    """The spool a LEGACY cron line serves, read off where its output goes.

    Earlier, a pool account's line was ``detach.py spool >>
    <ws>/.home/.echo-jobs/spool.log`` with no NEO_DETACH_SPOOL, and cron runs
    it with the passwd HOME (which does not exist for a pool account), so
    ``~/.echo-jobs/spool`` named nothing and every member job queued from that
    workspace sat ``spool_entry_never_consumed``. Such
    a line is only rewritten by the account's NEXT launch; until then it still
    ticks every minute with stdout on the right workspace's spool.log, whose
    sibling ``spool/`` is the spool it was installed for. Same user, its own
    crontab line, its own workspace: nothing is widened. None = not that shape."""
    try:
        target = os.readlink(f"/proc/self/fd/{int(fd)}")
    except OSError:
        return None
    t = Path(target)
    if t.name != "spool.log" or t.parent.name != JOBS_DIRNAME:
        return None
    sp = t.parent / "spool"
    return sp if sp.is_dir() else None


def cmd_spool() -> int:
    sp = _spool_dir()
    if not sp.is_dir() and not _env_get("NEO_DETACH_SPOOL"):
        sp = _spool_from_log_fd() or sp
    if not sp.is_dir():
        return 0
    sp = sp.resolve()
    os.chdir(sp)        # cron starts this in no thread's folder
    lock = open(sp / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0  # another tick is working
    owing: list[tuple[Path, Path]] = []
    for entry in sorted(sp.glob("*.json")):
        ref = _read_json(entry, {}) or {}
        jd = Path(ref.get("job_dir") or "")
        job = _read_json(jd / "job.json") if jd else None
        if not job:
            _drop_store(_store_at(ref.get("secrets")))   # its folder was deleted
            entry.unlink(missing_ok=True)
            continue
        if (jd / "DONE").exists():
            if _to_send(jd):
                owing.append((entry, jd))  # kept until nothing is left to send
            else:
                _drop_values(jd)
                entry.unlink(missing_ok=True)
            continue
        if job.get("state") == "queued":
            if _now() - int(job.get("created_at") or 0) >= SPOOL_START_MAX_AGE_SECS:
                # Never start a job long after the user was told it would run
                # (pool spools stranded would otherwise
                # all start the minute a pinned line lands). Set it aside,
                # intact, for a human to drain and tell its owner.
                entry.rename(entry.with_name(entry.name + ".stale"))
                print(f"{_now()} NOT started (queued too long, set aside as "
                      f"{entry.name}.stale) {jd}")
                continue
            pid = _start(jd)
            print(f"{_now()} started {jd} pid={pid}")
            owing.append((entry, jd))
            continue
        if job.get("state") in ("running", "done") and not _pid_alive(job.get("runner_pid")):
            wakes = _read_wakes(jd)
            if job["state"] == "done" or "done" in wakes["booked"] or "done" in _owed(jd):
                # Killed inside _finish: the job itself ended and its wake is
                # queued or out. Only the last files are missing.
                job["state"] = "done"
                _owe_revokes(jd, job)
                _write_json(jd / "job.json", job)
                _write_text(jd / "DONE", f"{_now()}\n")
                owing.append((entry, jd))
                continue
            # Killed (OOM, reboot, kill -9) before it could write DONE.
            if not _owe_revokes(jd, job):
                _revoke_unqueued(job, _read_env(jd))
            job.update(state="died", finished_at=_now())
            _write_text(jd / "exit", "died\n")
            with _edit_wakes(jd) as w:
                _owe_wake(w, "done", _done_text(job.get("name", jd.name), jd,
                                                "died (runner vanished — killed?)"), 30)
                _owe_cancel(w, job, "checkin", after="done")
            _write_json(jd / "job.json", job)
            _write_text(jd / "DONE", f"{_now()}\n")
            print(f"{_now()} died {jd}")
        else:
            _tidy(jd)
        owing.append((entry, jd))
    lock.close()  # sending can wait on a slow server; starting jobs must not
    end = time.monotonic() + SPOOL_SEND_SECS
    for entry, jd in owing:
        if time.monotonic() > end:
            break  # the next tick goes on
        clear = not _to_send(jd) or _flush_later(jd)
        if clear and (jd / "DONE").exists():
            _drop_values(jd)
            entry.unlink(missing_ok=True)
    _drop_scratch()
    return 0


def _status_one(jd: Path) -> dict:
    job = _read_json(jd / "job.json", {}) or {}
    pid = None
    try:
        pid = int((jd / "pid").read_text().strip())
    except Exception:  # noqa: BLE001
        pass
    tail = []
    try:
        tail = (jd / "log").read_text(errors="replace").splitlines()[-15:]
    except Exception:  # noqa: BLE001
        pass
    return {"job": job.get("name", jd.name), "state": job.get("state"),
            "done": (jd / "DONE").exists(), "exit": job.get("exit"),
            "alive": _pid_alive(pid) if pid else False, "pid": pid,
            **({"wakes_owed": owed} if (owed := _owed(jd)) else {}),
            **({"revokes_due": due} if (due := _revokes_due(jd)) else {}),  # a count only
            "started_at": job.get("started_at"), "finished_at": job.get("finished_at"),
            "launcher": job.get("launcher"), "wake_errors": ((job.get("wake_errors") or [])
                                                               + _read_wakes(jd)["errors"]) or None,
            "claimable": _started_alive(jd) if job else False,
            "start_problem": _start_problem(jd, job),
            "log": str(jd / "log"), "log_tail": tail}


def _start_problem(jd: Path, job: dict) -> dict | None:
    """diagnose_start, but a freshly queued job (< one cron tick) is not a
    problem yet."""
    if job and job.get("state") == "queued" and \
            _now() - int(job.get("created_at") or 0) < STALE_QUEUE_SECS:
        return None
    return diagnose_start(jd)


def cmd_status(name: str | None, cwd: Path) -> list[dict]:
    root = Path(cwd).resolve() / JOBS_DIRNAME
    if name:
        return [_status_one(root / name)]
    if not root.is_dir():
        return []
    return [_status_one(d) for d in sorted(root.iterdir())
            if d.is_dir() and (d / "job.json").exists()
            and not re.search(r"\.\d{9,}$", d.name)]


def cmd_rearm(name: str, cwd: Path, check_in_min: int) -> dict:
    jd = _job_dir(Path(cwd).resolve(), name)
    job = _read_json(jd / "job.json")
    if not job:
        raise SystemExit(f"no job {name!r} under {cwd}")
    if (jd / "DONE").exists():
        return {"job": name, "rearmed": False, "reason": "already done"}
    # Fresh token from THIS turn, so the finish-wake works past the old 6h life.
    names = ("NEO_TURN_TOKEN", "NEO_TURN_STORE_URL", "NEO_TASK_NUMBER")
    env, fresh = _read_env(jd), None
    _carry(os.environ, env, names)
    if job.get("job_cred"):
        # A long job keeps its vault past the old credential's expiry: a
        # fresh one (bound to THIS turn), then the old one is revoked.
        fresh, _why = _mint_job_cred(job.get("name") or name, env)
    try:
        with _edit_env(jd) as saved:
            # It may have ended while the host answered (``exit`` comes first).
            over = (jd / "DONE").exists() or (jd / "exit").exists()
            alive = _job_alive(jd)
            if not over:
                _carry(os.environ, saved, names)
                if alive:
                    _trim(saved)
            if fresh and not over:
                # The running process holds the OLD token in its env (
                # revoking it here turned every later pane call into
                # 401 not_signed_in). Keep it valid until the job exits, which
                # makes it due. Clients that re-read it pick up the fresh
                # one. With no process holding it, it is due now.
                due = {} if alive else {"due": _now()}
                with _edit_creds(jd) as creds:
                    _keep_cred(creds, saved.get(JOB_CRED_ENV), job.get("job_cred"), **due)
                saved[JOB_CRED_ENV] = fresh["token"]
    except OSError:   # not ours to write: the wake below is still renewed
        over = False
        if fresh:
            _revoke_job_cred(fresh["token"], env)
            fresh = None
    if over:
        if fresh:
            _revoke_job_cred(fresh["token"], env)
        return {"job": name, "rearmed": False, "reason": "already done"}
    if fresh:
        job["job_cred"] = {"jti": fresh["jti"], "expires_at": fresh["expires_at"]}
    with _edit_wakes(jd) as w:
        _owe_cancel(w, job, "checkin")
        _owe_wake(w, "checkin", _checkin_text(name, jd), int(check_in_min) * 60)
    _flush_wakes(jd, job, env)
    job["checkin_reminder_id"] = _read_wakes(jd)["booked"].get("checkin")
    _write_json(jd / "job.json", job)
    _revoke_prior_creds(jd, env)
    return {"job": name, "rearmed": True, "check_in_reminder": job["checkin_reminder_id"],
            "vault": bool((job.get("job_cred") or {}).get("jti")
                          and not (job.get("job_cred") or {}).get("revoked_at"))}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["_run"]:
        return cmd_run(Path(argv[1]))
    if argv[:1] == ["_wakes"]:
        return cmd_wakes(Path(argv[1]))
    if argv[:1] == ["_shim"]:
        return cmd_shim(argv[1:])
    if argv[:1] == ["spool"]:
        return cmd_spool()
    command: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="detach.py")
    sub = ap.add_subparsers(dest="op", required=True)
    for op in ("launch", "status", "rearm", "startcheck"):
        p = sub.add_parser(op, **({"description": WORKER_GUIDANCE}
                                 if op == "launch" else {}))
        p.add_argument("name", nargs=None if op != "status" else "?")
        p.add_argument("--cwd", default=os.getcwd())
        p.add_argument("--check-in-min", type=int, default=45)
        if op == "launch":
            p.add_argument("--wait-start", type=float, default=0, metavar="SECS",
                           help=f"wait up to SECS (max {WAIT_START_MAX}) for the runner "
                                "to be alive before returning")
            # Default ON: every job gets its own pane + vault-fill credential.
            p.add_argument("--no-vault", action="store_true",
                           help="launch without the job's own pane/vault credential")
            p.add_argument("--mem", default=None, metavar="SIZE",
                           help="memory cap for the job's whole process tree "
                                "(default NEO_DETACH_MEM or 6G; 0/off disables)")
    a = ap.parse_args(argv)
    if a.op == "launch":
        if a.wait_start > WAIT_START_MAX or a.wait_start < 0:
            raise SystemExit(f"--wait-start must be 0..{WAIT_START_MAX} (the turn budget)")
        out = cmd_launch(a.name, command, cwd=Path(a.cwd), check_in_min=a.check_in_min,
                         wait_start_secs=a.wait_start, vault=not a.no_vault,
                         mem=a.mem)
    elif a.op == "startcheck":
        out = cmd_startcheck(a.name, Path(a.cwd))
    elif a.op == "status":
        out = cmd_status(a.name, Path(a.cwd))
    else:
        out = cmd_rearm(a.name, Path(a.cwd), a.check_in_min)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    raise SystemExit(main())
