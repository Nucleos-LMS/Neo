"""Run each requester's turns as their OWN OS user (tenant boundary, phase 3).

Previously, every Neo turn ran as ``echo`` — the same uid as the
session worker, the state database, every other user's workspace and the
unit's EnvironmentFile. A turn with Bash could ``cat`` any of it. The HTTP
layer was deterministic about tenancy; the agent layer was a prompt asking
nicely. Phases 1-2 gave each turn a signed principal token and a scoped
store CLI. This is the line that holds regardless of what the model does:

* a POOL of unprivileged accounts (``<prefix>01`` .. ``<prefix>NN``, all
  in one group; paths.turn_user_prefix() / turn_group()) is provisioned ONCE
  by root with
  ``tools/turn_users_provision.sh``;
* each requester is pinned to one account for good (``turn_users`` table),
  so two tenants never share a uid — a shared uid could read the other's
  ``/proc/<pid>/environ`` (which carries the principal token) and ptrace it;
* the worker (the service user) grants that account rwx on THE TASK'S WORKSPACE
  ONLY, with a POSIX ACL it can set as the owner — no root at spawn time —
  and the workspace tree is 0750 so nothing else is reachable;
* the CLI is launched through ``tools/turn_exec.sh``, which ``sudo``s to
  the account under a one-line sudoers scope, with HOME inside the
  workspace so transcripts, caches and CLI state never leave the task;
* ``state.db`` and friends go to 0640 (``harden``), the env is the
  allowlist from ``spawn_options.scrub_turn_env``, and the store CLI talks
  to the web app over loopback with the token instead of opening the file.

EVERY TURN, SUPER ADMINS AND NEO'S OWN JOBS INCLUDED. A turn reads mail and
web pages other people wrote. If their text takes the turn over, it can do
whatever its Linux account can; the service's account can read the session
secret, the database and every key that sends. So no turn runs as the service.
A job nobody asked for (the org triage sweep) gets an account of its own,
``system:<job>``, never a person's.

FAIL CLOSED. A turn that cannot be given its account (no pool, pool used up,
ACL or sudo refused) does not run: it fails and names the command that fixes
it. ``NEO_TURN_USERS=0`` alone does not switch this off. An administrator who
wants the old, weak form must say so in the instance's settings file with
``NEO_ALLOW_SHARED_ACCOUNT=1``; every start then logs what that means.

CHANGING NEO ITSELF does not need the service's account: the turn works in its
own copy and hands the finished patch to the service (tools/selfmod_submit.py).
"""
from __future__ import annotations

import contextlib
import grp
import json
import logging
import os
from neo.core.config import env_get, setting, stamp_env
import pwd
import select
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple, Optional

from neo.core import safe_files

log = logging.getLogger("neo.turn_user")

REPO = Path(__file__).resolve().parents[2]
def _pool_group() -> str:
    from neo.core.paths import turn_group
    return setting("TURN_GROUP", "") or turn_group()


POOL_GROUP = _pool_group()
# NEO_ is canonical; ECHO_ is read as a fallback (neo.core.config.env_get).
FLAG = "NEO_TURN_USERS"                    # auto (default) | 1 | 0
# The one way back to the weak form, and only on its own: "every turn may run
# as the service, which can read the keys that send".
SHARED_FLAG = "NEO_ALLOW_SHARED_ACCOUNT"
PROVISION = "sudo bash " + str(REPO / "tools" / "turn_users_provision.sh")
WRAPPER = REPO / "tools" / "turn_exec.sh"
TOOL_RUNNER = REPO / "tools" / "turn_tool.py"    # one tool call of a non-Claude turn
# The same for stopping, run by root, so that nothing the account runs can end
# it first (tools/turn_stop_root.py). Without it the wrapper does what it can.
ROOT_STOP = Path("/usr/local/lib/neo-turn-stop")

# Env names the wrapper reads (all three set by :func:`apply`).
# Written as NEO_ + an ECHO_ mirror (stamp_env) — tools/turn_exec.sh reads
# NEO_ first. MIRROR(neoenv): drop the ECHO_ twin after MIRROR_REMOVE_AFTER.
ENV_RUN_AS = "NEO_TURN_RUN_AS"
ENV_CLI = "NEO_TURN_CLI"
ENV_HOME = "NEO_TURN_HOME"
ENV_MAX_SECS = "NEO_TURN_MAX_SECS"
ENV_PORTS = "NEO_TURN_PORTS"     # for a test server the turn starts: "21000-21009"
FIREWALL_STATE = Path("/run/neo-turn-firewall.json")     # written by tools/turn_firewall.py
ANY_PORTS = "21000-21999"        # no firewall on this server
HOME_DIRNAME = ".home"

# Audit events (turn_audit rows).
EV_ASSIGNED = "turn_user_assigned"
EV_REFUSED = "turn_user_refused"
EV_SHARED = "turn_user_shared_account"


class TurnUserUnavailable(RuntimeError):
    """Raised when isolation is required but cannot be arranged."""


# --------------------------------------------------------------------------- #
# pool + enablement                                                           #
# --------------------------------------------------------------------------- #

def pool() -> list[str]:
    """Usernames in the pool group, sorted; [] when the group is absent."""
    try:
        g = grp.getgrnam(POOL_GROUP)
    except KeyError:
        return []
    names = set(g.gr_mem or [])
    # Accounts whose PRIMARY group is the pool group are members too.
    try:
        for p in pwd.getpwall():
            if p.pw_gid == g.gr_gid:
                names.add(p.pw_name)
    except Exception:  # noqa: BLE001 — NSS hiccups must not kill a spawn
        pass
    # Never the worker itself.
    from neo.core.paths import service_user
    worker = {service_user()}
    return sorted(n for n in names if n and n not in worker)


def mode() -> str:
    v = (env_get(FLAG) or "auto").strip().lower()
    if v in ("0", "off", "false", "no"):
        return "0"
    if v in ("1", "on", "true", "yes"):
        return "1"
    return "auto"


def _under_test() -> bool:
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def shared_account_accepted() -> bool:
    """An administrator wrote down that turns may run as the service."""
    return (env_get(SHARED_FLAG) or "").strip().lower() in ("1", "on", "true", "yes")


def enabled() -> bool:
    """Whether turns run under their own accounts. True unless an administrator
    accepted the shared account; with no pool that means turns are REFUSED."""
    if shared_account_accepted():
        return False
    # Under pytest only an explicit 1 counts: a suite must give the same verdict
    # on the serving box (pool provisioned) and on a CI runner (no pool). A test
    # that wants isolation says NEO_TURN_USERS=1 and fakes the pool.
    if _under_test():
        return mode() == "1"
    return True


def principal(requester: Optional[str], system_job: Optional[str] = None) -> str:
    """Whose account a turn gets. A job no person asked for is never put on a
    person's account: it could read that person's running turns."""
    who = (requester or "").strip().lower()
    return who or f"system:{(system_job or 'unattributed').strip().lower()}"


# --------------------------------------------------------------------------- #
# assignment                                                                  #
# --------------------------------------------------------------------------- #

def assign(store: Any, requester: str) -> Optional[str]:
    """The pool account pinned to ``requester``; pins a free one on first use.

    None when the pool is exhausted (every account already belongs to
    someone else) — the caller refuses the turn. A pin is permanent: an
    account is never handed to a second person, so the ``turn_users`` table
    is the only state and it only grows.
    """
    who = (requester or "").strip().lower()
    if not who:
        return None
    current = store.turn_user_for(who)
    avail = pool()
    if current:
        if current in avail:
            return current
        log.error("turn user %s pinned to %s is no longer in the pool", current, who)
        return None
    taken = {r.get("username") for r in (store.list_turn_users() or [])}
    for name in avail:
        if name not in taken:
            if store.assign_turn_user(who, name):
                return name
            # Lost a race: someone else pinned it between list and assign.
            taken.add(name)
    return None


# --------------------------------------------------------------------------- #
# stopping                                                                    #
# --------------------------------------------------------------------------- #

def account_pids(username: str) -> list[int]:
    """Live processes of one pool account. Anyone may read whose a process is;
    where it works and what it was started with only its own account may, so a
    search by folder or environment finds none of them."""
    uid = pwd.getpwnam(username).pw_uid
    out = []
    try:
        with open("/proc/1/status", encoding="utf-8"):
            pass
    except OSError as e:    # hidden (hidepid): "none found" would mean nothing
        raise TurnUserUnavailable("this server hides other accounts' processes") from e
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/status", encoding="utf-8", errors="replace", newline="\n") as fh:
                f = dict(ln.split(":", 1) for ln in fh if ":" in ln)
        except OSError:
            continue        # it has just ended
        # "Z" with more than one thread: only its first thread has ended.
        ended = f["State"].split()[0] in ("Z", "X") and int(f.get("Threads") or 1) < 2
        if int(f["Uid"].split()[0]) == uid and not ended:
            out.append(int(d))
    return sorted(out)


def _just_ended(username: str) -> set[int]:
    """The account's processes that have ended and are not cleared away yet, and
    as -pid what was gone before anybody could say whose it was."""
    uid, out = pwd.getpwnam(username).pw_uid, set()
    for d in filter(str.isdigit, os.listdir("/proc")):
        try:
            if os.stat(f"/proc/{d}").st_uid not in (uid, 0):
                continue                # an ended one can be shown as root's
            with open(f"/proc/{d}/status", encoding="utf-8", errors="replace", newline="\n") as fh:
                f = dict(ln.split(":", 1) for ln in fh if ":" in ln)
            if int(f["Uid"].split()[0]) == uid and f["State"].split()[0] in ("Z", "X"):
                out.add(int(d))
        except (OSError, KeyError):
            out.add(-int(d))
    return out


def _anything(username: str) -> bool:
    """Whether the account runs anything at all, asked in one step. A process
    that keeps starting the next one and ending itself is in no list."""
    return bool(account_pids(username)) or _as_account(
        username, "--any", ok=(0, _WORKS_THERE)) == _WORKS_THERE


WRAPPER_SECS = 5.0


def stop_account(username: str, *, grace: float = 3.0) -> int:
    """End everything one pool account runs, and its timetable; how many
    processes that was.

    An account belongs to one person for good, so all of it is theirs, in
    whoever's thread it works. The worker may not signal another account: the
    wrapper does, as that account. So that account can also hold the wrapper
    up; every wait here ends. Raises when anything may still run or start."""
    _must_be_turn_account(username)
    try:
        account_pids(username)      # KeyError: no such account on this server
    except TurnUserUnavailable:
        pass                        # said below, after the timetable
    seen: set[int] = set()
    # What runs can write the timetable again and the timetable can start
    # things again: done when it is off and then nothing runs, twice.
    for turn in range(4):
        failed: Exception | None = None
        try:                        # if it fails, what runs is still stopped
            _as_account(username, "--cron-off")
        except TurnUserUnavailable as e:
            failed = e
        n = len(seen)
        _stop_processes(username, grace, seen)
        try:
            if _anything(username):     # it was in no list, or has just started
                _as_account(username, "--stop-all")
                continue
        except TurnUserUnavailable as e:
            failed = failed or e
        if len(seen) == n and not failed and turn:
            return len(seen)
    raise failed or TurnUserUnavailable(f"{username} keeps starting things again")


def _must_be_turn_account(username: str) -> None:
    from neo.core.paths import service_user
    me = pwd.getpwuid(os.getuid()).pw_name
    if username in ("root", service_user(), me):
        raise TurnUserUnavailable(f"{username} is not a turn account")


_WORKS_THERE = 94       # the wrapper's answer: something of theirs is in the folder
_HIDDEN = 92            # and: something does not let anybody see where it works


def stop_in_folder(username: str, folder: Path | str, *, grace: float = 3.0) -> None:
    """End what one pool account runs in one thread's folder, and nothing else
    of theirs. Only that account can see where its processes work, so the
    wrapper looks, as that account, right before it signals. Raises when
    something may still run there."""
    _must_be_turn_account(username)
    with _one_stop_at_a_time(username):
        _stop_in_folder(username, folder, grace)


def _stop_in_folder(username: str, folder: Path | str, grace: float) -> None:
    where = os.path.realpath(folder)
    hidden = False

    def there(sig: str) -> bool:
        pids = account_pids(username)
        nonlocal hidden
        said = _as_account(username, "--stop-in", sig, where, *map(str, pids),
                           ok=(0, _WORKS_THERE, _HIDDEN)) if pids else 0
        hidden = said == _HIDDEN
        return said == _WORKS_THERE

    def done() -> None:
        if hidden:
            raise TurnUserUnavailable(f"{username} runs something that cannot be looked at")

    for sig in ("TERM", "TERM", "KILL", "KILL", "KILL"):
        if not there(sig):
            return done()
        end = time.monotonic() + (max(0.0, grace) if sig == "TERM" else 2.0)
        while time.monotonic() < end:
            time.sleep(0.2)
            if not there("CHECK"):
                break       # looked at once more: it may have started another
    if there("CHECK"):
        raise TurnUserUnavailable(f"work of {username} in a thread still runs")
    done()


LOCK_SECS = 120.0


@contextlib.contextmanager
def _one_stop_at_a_time(username: str):
    """The wrapper of one stop runs as the account, in no thread's folder: a
    second stop of the same account would take it for work that got away."""
    import fcntl
    from neo.core import paths
    d = paths.web_data_dir()
    d.mkdir(parents=True, exist_ok=True)
    fd = os.open(d / f".stop-{username}.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        end = time.monotonic() + LOCK_SECS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > end:
                    raise TurnUserUnavailable(
                        f"another stop of {username} does not end") from None
                time.sleep(0.1)
        yield
    finally:
        os.close(fd)


YOUNG_SECS = 5.0        # what has just started may not be in its folder yet


def _parent_and_age(pid: int) -> tuple[int, float] | None:
    """From what anyone may read, and no account can write for its own."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8", errors="replace") as fh:
            f = fh.read().rsplit(")", 1)[1].split()
        with open("/proc/uptime", encoding="utf-8") as fh:
            up = float(fh.read().split()[0])
    except (OSError, IndexError, ValueError):
        return None
    return int(f[1]), up - int(f[19]) / os.sysconf("SC_CLK_TCK")


def _uid(pid: int) -> int | None:
    try:
        # A process picks its own name, which comes first. The kernel writes a line
        # break in it as "\\n", but not the "\\r" that Python would take for one.
        with open(f"/proc/{pid}/status", encoding="utf-8", errors="replace", newline="\n") as fh:
            return next(int(ln.split()[1]) for ln in fh if ln.startswith("Uid:"))
    except (OSError, StopIteration, ValueError):
        return None


class Open(NamedTuple):
    """What of one account belongs to a thread that is open now."""
    folders: list[str]          # work in these stays, with all it started
    turns: str                  # below it, in no thread's folder: turns the server runs now
    mark: str                   # of Neo's own crontab lines
    lines: list[str]            # the crontab lines that stay on


def _under(cwd: str, folders: set[str]) -> bool:
    while len(cwd) > 1:
        if cwd in folders:
            return True
        cwd = os.path.dirname(cwd)
    return False


def _outside(username: str, now_open: Callable[[], Open]) -> tuple[dict[int, float], bool]:
    """What one account runs that belongs to no open thread, with its age: it
    works in none of their folders, and nothing that started it does. And
    whether there was something of the kind that had ended before it could be
    looked at.

    What is open is asked after the processes were listed: a thread that opened
    meanwhile keeps its work."""
    pids = account_pids(username)
    up = {p: _parent_and_age(p) for p in reversed(pids)}   # the newest go first
    if not pids:
        return {}, _anything(username)
    out: list[str] = []
    _as_account(username, "--where", *map(str, pids), out=out)
    f = "".join(out).split("\0")
    where = {int(p): cwd for p, cwd in zip(f[::2], f[1::2]) if p.isdigit()}
    is_open = now_open()
    folders = {os.path.realpath(p) for p in is_open.folders}
    turns = os.path.realpath(is_open.turns)

    def of_a_turn(pid: int, cwd: str) -> bool:
        """A turn for mail, Teams or triage: it has no thread. The server itself
        started it and still waits for it (over sudo)."""
        name = os.path.relpath(cwd, turns).split(os.sep)[0]
        if not _under(cwd, {turns}) or name.startswith((".", "thread-", "task-")):
            return False
        at, hops = pid, 0
        while at > 1 and hops < 8:
            at, hops = (_parent_and_age(at) or (0, 0.0))[0], hops + 1
            if at > 1 and _uid(at) == os.getuid():
                return True
        return False

    kept = {p for p, cwd in where.items() if _under(cwd, folders)
            or (cwd and of_a_turn(p, cwd))}

    def belongs(pid: int) -> bool:
        at, seen = pid, set()
        while at in up and at not in kept and at not in seen:
            seen.add(at)
            at = (up[at] or (0, 0.0))[0]
        return at in kept

    lost = {p for p in pids if not belongs(p)}
    return ({p: up[p][1] for p in lost if p in where and up[p]},
            any(p not in where or not up[p] for p in lost))


QUIET_LOOKS = 10


def stop_outside(username: str, now_open: Callable[[], Open], *, grace: float = 3.0) -> int:
    """End everything of one pool account that belongs to no open thread; how
    many processes that was. Work can leave its folder, session and process
    group, and drop its environment. It cannot leave its account, so what no
    open thread accounts for is what goes.

    Work can also hand itself on to the next process faster than anybody can
    name it. If that goes on, the account is held still for a moment (_held) and
    only that work ends. Where the root helper is missing, the whole account is
    stopped, other open threads too: nothing less ends it there.

    ``now_open`` is asked again each time. Raises when something may still run
    or start."""
    _must_be_turn_account(username)
    account_pids(username)          # KeyError: no such account on this server
    with _one_stop_at_a_time(username):
        return _stop_outside(username, now_open, grace)


def _stop_outside(username: str, now_open: Callable[[], Open], grace: float) -> int:
    seen: set[int] = set()

    def timetable() -> None:
        for _ in range(5):
            o = now_open()
            _as_account(username, "--cron-keep", o.mark, feed="\n".join(o.lines) + "\n")
            if set(now_open().lines) == set(o.lines):
                return              # else a thread opened meanwhile: its line back on

    def one_by_one() -> None:
        timetable()
        settle = time.monotonic() + YOUNG_SECS + 1
        for sig in ("TERM", "TERM", "KILL", "KILL", "KILL"):
            pids, _gone = _outside(username, now_open)
            # A job the timetable starts right now goes to its folder first.
            while pids and min(pids.values()) < YOUNG_SECS and time.monotonic() < settle:
                time.sleep(0.3)
                pids, _gone = _outside(username, now_open)
            if not pids:
                break
            seen.update(pids)
            _as_account(username, "--stop", sig, *map(str, pids))
            end = time.monotonic() + (max(0.0, grace) if sig == "TERM" else 2.0)
            while time.monotonic() < end and set(account_pids(username)) & set(pids):
                time.sleep(0.1)
        # It may have written the timetable again before it ended.
        timetable()

    def quiet() -> bool:
        """Nothing left. What only ever ended before it could be looked at may be
        a busy build of an open thread, so that gets longer to come to rest."""
        nonlocal unsure
        clean, start, named = 0, time.monotonic(), False
        before: set[int] | None = None
        theirs = unknown = 0
        beside = ROOT_STOP.exists() and bool(account_pids(username))
        while clean or time.monotonic() < start + (YOUNG_SECS + 1) * (1 if named else 4):
            pids, gone = _outside(username, now_open)
            named = named or bool(pids)
            clean = 0 if pids or gone else clean + 1
            if beside:
                ended = _just_ended(username)
                new, before = ended - (ended if before is None else before), ended
                theirs = theirs + any(p > 0 for p in new) if clean else 0
                unknown = unknown + any(p < 0 for p in new) if clean else 0
            if clean >= QUIET_LOOKS:
                # Beside an open thread, a chain that is never seen alive leaves
                # only the ended behind. So may a build: it takes a look at
                # the account while it stands still to tell (below).
                unsure = bool(theirs or unknown > clean // 2)
                return True
            time.sleep(0.05)
        return False

    # The wrapper runs as the account itself, so what it is to stop can stop it
    # first. That must not be what saves it: try again, then all in one step.
    failed: Exception | None = None
    unsure = False
    for _ in range(2):
        try:
            one_by_one()
            if quiet() and not unsure:
                return len(seen)
            break
        except TurnUserUnavailable as e:
            failed = e
    if ROOT_STOP.exists():
        for _ in range(4):
            try:
                with _held(username) as still:
                    pids, gone = _outside(username, now_open)
                    gone = gone or not still()
                    seen.update(pids)
                    if pids:
                        _as_account(username, "--stop", "KILL", *map(str, pids))
                        end = time.monotonic() + 2.0
                        while time.monotonic() < end and set(account_pids(username)) & set(pids):
                            time.sleep(0.05)
                timetable()
                if not pids and not gone:       # nothing could move, and nothing was there
                    return len(seen)
            except TurnUserUnavailable as e:
                failed = e
        # Not all of it: the other threads of this person are not at fault.
        raise failed or TurnUserUnavailable(f"work of {username} outside any thread still runs")
    log.warning("%s has work outside any open thread that keeps going: all of it is stopped",
                username)
    for _ in range(3):
        try:
            _as_account(username, "--stop-all")
            timetable()
            if quiet():
                return len(seen)
        except TurnUserUnavailable as e:
            failed = e
    raise failed or TurnUserUnavailable(f"work of {username} outside any thread still runs")


@contextlib.contextmanager
def _held(username: str):
    """Everything of the account stands still inside. It goes on afterwards, also
    when this process ends: the helper waits for the end of its input, and not for
    ever. Yields a question: is it still held?"""
    p = subprocess.Popen(_stop_command(username, ("--hold",)), stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        watch = select.poll()       # select() cannot take a descriptor above 1023
        watch.register(p.stdout, select.POLLIN)
        if not watch.poll(WRAPPER_SECS * 1000) or p.stdout.readline() != b"held\n":
            raise TurnUserUnavailable(f"could not hold {username}")
        yield lambda: p.poll() is None
    finally:
        p.stdin.close()
        p.stdout.close()
        try:
            p.wait(WRAPPER_SECS)
        except subprocess.TimeoutExpired:
            pass


def _stop_command(username: str, args: tuple[str, ...]) -> list[str]:
    if ROOT_STOP.exists():
        return ["sudo", "-n", str(ROOT_STOP), POOL_GROUP, username,
                args[0].removeprefix("--"), *args[1:]]
    return [str(WRAPPER), *args]


def _as_account(username: str, *args: str, ok: tuple[int, ...] = (0,),
                out: list[str] | None = None, feed: str | None = None) -> int:
    """The wrapper, for at most WRAPPER_SECS. One that does not end is left
    behind: sudo is not ours to kill, and waiting for it could take for ever."""
    p = subprocess.Popen(
        _stop_command(username, args),
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), ENV_RUN_AS: username},
        stdin=subprocess.DEVNULL if feed is None else subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdout=subprocess.DEVNULL if out is None else subprocess.PIPE,
        text=True, errors="surrogateescape")
    try:
        said, err = p.communicate(feed, timeout=WRAPPER_SECS)
    except subprocess.TimeoutExpired:
        try:
            p.kill()
        except OSError:
            pass
        raise TurnUserUnavailable(f"could not stop {username}: no answer") from None
    finally:
        p.stderr.close()
        if p.stdout:
            p.stdout.close()
    if p.returncode not in ok:
        raise TurnUserUnavailable(
            f"could not stop {username}: {err.strip() or p.returncode}")
    if out is not None:
        out.append(said)
    return p.returncode


def _stop_processes(username: str, grace: float, seen: set[int]) -> None:
    failed: Exception | None = None
    # What is running may start something else in between: look again.
    for sig in ("TERM", "TERM", "KILL", "KILL", "KILL"):
        pids = account_pids(username)
        if not pids:
            return
        seen.update(pids)
        try:
            _as_account(username, "--stop", sig, *map(str, pids))
        except TurnUserUnavailable as e:
            failed = e              # held up or refused: the next round tries again
        end = time.monotonic() + (max(0.0, grace) if sig == "TERM" else 2.0)
        while time.monotonic() < end and set(account_pids(username)) & set(pids):
            time.sleep(0.1)
    left = account_pids(username)
    if left:
        raise failed or TurnUserUnavailable(
            f"{len(left)} process(es) of {username} still run")


# --------------------------------------------------------------------------- #
# filesystem                                                                  #
# --------------------------------------------------------------------------- #

def _setfacl(args: list[str], fds: tuple[int, ...] = ()) -> None:
    r = subprocess.run(["setfacl", *args], capture_output=True, text=True, timeout=120,
                       pass_fds=fds)
    if r.returncode != 0:
        raise TurnUserUnavailable(f"setfacl {' '.join(args[:3])}…: {r.stderr.strip() or r.returncode}")


_FACL_BATCH = 200          # each path is an open handle while its batch runs


def _setfacl_paths(entries: list[str], paths: list[str], base: Path) -> None:
    """Grant ``entries`` on ``paths`` under ``base``. A job the turn left behind
    can swap a path for a link between the listing and this call, and the grant
    would land on the database or a token file; so each path is opened without
    following links, checked again, and granted through its handle."""
    for i in range(0, len(paths), _FACL_BATCH):
        fds = [fd for fd in (safe_files.open_own(base, p, os.getuid())
                             for p in paths[i:i + _FACL_BATCH]) if fd >= 0]
        try:
            if fds:
                _setfacl([*entries, *(f"/proc/self/fd/{fd}" for fd in fds)], tuple(fds))
        finally:
            for fd in fds:
                os.close(fd)


def _owned_tree(root: Path) -> tuple[list[str], list[str]]:
    """Paths under ``root`` (inclusive) that THIS uid owns — ``(dirs, files)``.

    The grant must touch only what the worker owns: on a warm re-grant the
    turn has already created files AS ITS POOL ACCOUNT (``.home/.claude/…``),
    and setfacl by a non-owner is EPERM — that refused the second turn of
    every isolated task. Skipping them is correct,
    not lossy: the owner already has access, and new files inherit the
    default ACLs stamped on the parent dirs at first grant. Symlinks are
    never granted through, and a subtree this uid cannot list (a pool
    account's 0700 dir) is skipped for the same reason.
    """
    uid = os.getuid()
    dirs: list[str] = []
    files: list[str] = []
    try:
        st = root.lstat()
    except OSError:
        return dirs, files
    if stat.S_ISREG(st.st_mode):
        if st.st_uid == uid:
            files.append(str(root))
        return dirs, files
    if not stat.S_ISDIR(st.st_mode):
        return dirs, files
    if st.st_uid == uid:
        dirs.append(str(root))
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
        for name in dirnames:
            p = os.path.join(dirpath, name)
            try:
                s = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISDIR(s.st_mode) and s.st_uid == uid:
                dirs.append(p)
        for name in filenames:
            p = os.path.join(dirpath, name)
            try:
                s = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(s.st_mode) and s.st_uid == uid:
                files.append(p)
    return dirs, files


def grant_workspace(workspace: Path, username: str) -> Path:
    """Give ``username`` rwx on ``workspace`` (and new files in it), keep the
    worker's own rwx on anything the turn creates, and make the guard files
    (``.claude/`` + ``CLAUDE.md``) READ-ONLY to the turn. Returns the HOME.

    Owner-only operations: chmod and setfacl, applied ONLY to the paths this
    uid owns (``_owned_tree``) — a blind ``setfacl -R`` EPERMs on the files
    the turn itself created as its pool account and refused every warm
    re-grant. Additive and idempotent, so re-granting on every create is
    harmless, including after the turn has written into the tree.
    """
    ws = Path(workspace)
    ws.mkdir(parents=True, exist_ok=True)
    os.chmod(ws, 0o750)
    me = pwd.getpwuid(os.getuid()).pw_name
    dirs, files = _owned_tree(ws)
    _setfacl_paths(["-m", f"u:{username}:rwx", "-m", f"d:u:{username}:rwx",
                    "-m", f"u:{me}:rwx", "-m", f"d:u:{me}:rwx"], dirs, ws)
    _setfacl_paths(["-m", f"u:{username}:rwx", "-m", f"u:{me}:rwx"], files, ws)
    for guard in (ws / ".claude", ws / "CLAUDE.md"):
        if guard.exists():
            gdirs, gfiles = _owned_tree(guard)
            _setfacl_paths(["-m", f"u:{username}:rX",
                            "-m", f"d:u:{username}:rX"], gdirs, ws)
            _setfacl_paths(["-m", f"u:{username}:rX"], gfiles, ws)
    home = ws / HOME_DIRNAME
    home.mkdir(exist_ok=True)
    return home


_HARDENED = False


def harden() -> list[str]:
    """Close the files a pool account could otherwise read, in the state dir
    (neo.core.paths). Idempotent, owner only (skips anything this uid does
    not own), runs once per process.

    * the workspace root → 0711: traversable (a turn reaches ITS dir by
      path) but not listable; every workspace dir → 0750;
    * the databases and runtime JSON → 0640; recordings → 0700;
      attachments / data dirs → 0750;
    * everything else directly in the state dir (job logs, promotion logs,
      copies of the code, status files) loses its "other" bits. Only the
      workspaces (above) and the published web files stay reachable.
    """
    global _HARDENED
    if _HARDENED:
        return []
    changed: list[str] = []
    uid = os.getuid()

    def _chmod(p: Path, want: int) -> None:
        try:
            st = p.stat()
        except OSError:
            return
        if st.st_uid != uid:
            return
        if stat.S_IMODE(st.st_mode) != want:
            try:
                os.chmod(p, want)
                changed.append(f"{p}:{oct(want)}")
            except OSError as e:  # noqa: PERF203
                log.warning("harden: chmod %s failed: %s", p, e)

    from neo.core import paths
    data = paths.data()
    web = paths.web_data_dir()
    wsroot = paths.workspace_base()
    _chmod(wsroot, 0o711)
    if wsroot.is_dir():
        for d in wsroot.iterdir():
            if d.is_dir():
                _chmod(d, 0o750)
    dbs = [Path(paths.state_db_path())] + list(data.glob("*.db")) \
        + list(web.glob("*.db")) + list(web.glob("*.json")) + list(web.glob("*.jsonl"))
    for f in dict.fromkeys(dbs):
        if f.is_file():
            _chmod(f, 0o640)
    for d in (data / "attachments", web):
        _chmod(d, 0o750)
    _chmod(paths.voice_dir() / "recordings", 0o700)
    reachable = {wsroot, paths.web_root()}
    # A layout may keep one of those deeper down, or the code itself in here.
    keep = {a for p in (*reachable, paths.home()) for a in (p, *p.parents)}
    for p in (data.iterdir() if data.is_dir() else ()):
        if p in keep or p.is_symlink():
            continue
        try:
            _chmod(p, stat.S_IMODE(p.stat().st_mode) & ~0o007)
        except OSError:
            continue
    _HARDENED = True
    if changed:
        log.info("harden: tightened %d paths", len(changed))
    return changed


# --------------------------------------------------------------------------- #
# the hook the option builder calls                                           #
# --------------------------------------------------------------------------- #

def bundled_cli() -> str:
    """The CLI the SDK would have spawned itself (nothing sets cli_path)."""
    try:
        import claude_agent_sdk  # noqa: WPS433

        p = Path(claude_agent_sdk.__file__).resolve().parent / "_bundled" / "claude"
        if p.exists():
            return str(p)
    except Exception:  # noqa: BLE001
        pass
    import shutil

    return shutil.which("claude") or "claude"


def _audit(store: Any, event: str, **kw: Any) -> None:
    try:
        store.log_turn_audit(event, **kw)
    except Exception:  # noqa: BLE001 — an audit row never fails a spawn
        pass


def own_ports(username: str) -> str:
    """The ports only this account can open (tools/turn_firewall.py shares them out)."""
    try:
        state = json.loads(FIREWALL_STATE.read_text())
        if state.get("on") is not True:
            return ANY_PORTS
        lo, hi = state["account_ports"][str(pwd.getpwnam(username).pw_uid)]
        return f"{int(lo)}-{int(hi)}"
    except FileNotFoundError:
        return ANY_PORTS
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "none"        # on, and this account has no part (yet)


def apply(kwargs: dict, *, workspace: Path | str, requester: Optional[str],
          store: Any, system_job: Optional[str] = None,
          task_number: Optional[int] = None) -> Optional[str]:
    """Route this spawn through a pool account. Mutates ``kwargs`` (the
    ClaudeAgentOptions kwargs: ``cli_path`` + ``env``) and returns the
    username, or None when an administrator accepted the shared account.

    Raises :class:`TurnUserUnavailable` when it cannot be arranged — the caller
    lets that fail the turn.
    """
    who = principal(requester, system_job)
    if not enabled():
        if shared_account_accepted():
            _audit(store, EV_SHARED, task_number=task_number, requester=who, detail=SHARED_FLAG)
            log.warning("turn user: %s=1, so this turn runs as the SERVICE account and can "
                        "read every key that sends (task=%s)", SHARED_FLAG, task_number)
        return None
    from neo.core.spawn_options import GuardHooksError, guard_settings, user_hooks

    def refuse(why: str) -> TurnUserUnavailable:
        _audit(store, EV_REFUSED, task_number=task_number, requester=who, detail=why[:400])
        return TurnUserUnavailable(why)

    if store is None:
        raise TurnUserUnavailable("no store to pin a turn user with")
    have = pool()
    if not have:
        raise refuse("this server has no separate Linux accounts for turns yet, and Neo does "
                     f"not run a turn as its own service. An administrator runs: {PROVISION}")
    username = assign(store, who)
    if not username:
        raise refuse(f"no pool account free for {who} ({len(have)} in the pool). An administrator "
                     f"runs it with a bigger number: {PROVISION} {max(32, 2 * len(have))}")
    if not WRAPPER.exists():
        raise refuse(f"missing {WRAPPER}")
    try:
        harden()
        home = grant_workspace(Path(workspace), username)
        # The turn's HOME is its workspace, so its CLI never reads the service
        # user's settings.json: hand it the hooks registered there and Neo's own
        # send guards. Passed on the command line, where files the turn writes
        # cannot drop them.
        settings = guard_settings(user_hooks())
    except (TurnUserUnavailable, GuardHooksError) as e:
        raise refuse(str(e)) from None
    kwargs["settings"] = settings
    env = dict(kwargs.get("env") or {})
    stamp_env(env, ENV_RUN_AS, username)  # MIRROR(neoenv): + ECHO_ twin
    stamp_env(env, ENV_CLI, bundled_cli())
    stamp_env(env, ENV_HOME, str(home))
    env[ENV_PORTS] = own_ports(username)
    kwargs["env"] = env
    kwargs["cli_path"] = str(WRAPPER)
    _audit(store, EV_ASSIGNED, task_number=task_number, requester=who, detail=username)
    log.info("turn user: task=%s requester=%s runs as %s", task_number, who, username)
    return username


def apply_cli(cmd: list[str], env: dict, *, workspace: Path | str,
              requester: Optional[str], store: Any, system_job: Optional[str] = None,
              task_number: Optional[int] = None,
              max_secs: Optional[int] = None) -> tuple[list[str], dict]:
    """:func:`apply` for a ``claude ...`` command line: ``(cmd, env)`` to start.

    The service cannot signal another account's process, so ``max_secs`` goes
    along and the wrapper ends the run itself."""
    from neo.core.spawn_options import scrub_turn_env, withhold_signing_secrets
    kw: dict = {"env": dict(env)}
    if apply(kw, workspace=workspace, requester=requester, store=store,
             system_job=system_job, task_number=task_number) is None:
        return list(cmd), dict(env)
    if max_secs:
        kw["env"][ENV_MAX_SECS] = str(int(max_secs))
    out, _ = scrub_turn_env(withhold_signing_secrets(kw["env"]))
    args = list(cmd[1:])
    end = args.index("--") if "--" in args else len(args)
    if "--settings" in args[:end]:
        i = args.index("--settings")
        del args[i:i + 2]
    return [kw["cli_path"], "--settings", kw["settings"], *args], out


def apply_tools(env: dict, *, workspace: Path | str, requester: Optional[str], store: Any,
                task_number: Optional[int] = None) -> dict:
    """:func:`apply` for a turn on another model, whose tool loop runs inside the
    service: the env each single tool call is started with (as the account)."""
    from neo.core.spawn_options import scrub_turn_env, withhold_signing_secrets
    kw: dict = {"env": dict(env)}
    if apply(kw, workspace=workspace, requester=requester, store=store,
             task_number=task_number) is None:
        return dict(env)
    out, _ = scrub_turn_env(withhold_signing_secrets(kw["env"]))
    stamp_env(out, ENV_CLI, sys.executable)
    return out
