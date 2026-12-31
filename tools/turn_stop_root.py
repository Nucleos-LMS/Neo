#!/usr/bin/python3 -I
"""ROOT: look at and signal what ONE turn account runs, and edit its timetable.

Installed as /usr/local/lib/neo-turn-stop by tools/turn_users_provision.sh, called by
neo/core/turn_user.py over sudo:

    neo-turn-stop GROUP ACCOUNT COMMAND [ARGS]

GROUP is fixed in the sudoers line, and ACCOUNT has to be in it: this reaches no
other account. The commands are those of tools/turn_exec.sh (--stop, --where, ...),
which run AS the account, so that what they are to stop can stop them first. Nothing
the account runs can signal this one.

"hold" is new: it stops the account's processes where they are, in one step, says
"held", and lets them go on when its input ends. Work that hands itself on to the next
process faster than anybody can name it stands still meanwhile, so only that work has
to go and the same person's other threads stay.

Stdlib only. Exit codes as in turn_exec.sh: 92-94 answers, 95 not allowed, 96 not plain.
"""
import errno
import fcntl
import grp
import os
import pwd
import re
import select
import signal
import subprocess
import sys
import time

VERSION = 1
HOLD_SECS = 15.0
# A user id nobody has. What sends the signals to a whole account has it as its own,
# so that the account may not signal it and it reaches nobody else's processes.
NOBODYS = 0xFFFFFFF0
SIGNALS = {"TERM": signal.SIGTERM, "KILL": signal.SIGKILL}


def die(code: int, why: str = "") -> None:
    if why:
        print(f"neo-turn-stop: {why}", file=sys.stderr)
    sys.exit(code)


def account(group: str, name: str) -> pwd.struct_passwd:
    try:
        gid, who = grp.getgrnam(group).gr_gid, pwd.getpwnam(name)
    except KeyError:
        die(95, "no such account")
    same = [p.pw_name for p in pwd.getpwall() if p.pw_uid == who.pw_uid]
    if gid == 0 or who.pw_gid != gid or who.pw_uid in (0, os.getuid(), NOBODYS) or same != [name]:
        die(95, f"{name} is not a turn account")
    return who


def pids_of(args: list[str]) -> list[int]:
    if not all(re.fullmatch(r"[1-9][0-9]{0,9}", a) and a != "1" for a in args):
        die(96)
    return [int(a) for a in args]


# ---------------------------------------------------------------- looking

def status(pid: int, task: str = "") -> dict:
    try:
        with open(f"/proc/{pid}{task}/status", encoding="utf-8", errors="replace",
                  newline="\n") as fh:
            return dict(ln.rstrip("\n").split(":\t", 1) for ln in fh if ":\t" in ln)
    except OSError:
        return {}


def state(st: dict) -> str:
    return st.get("State", "X")[:1]


def theirs(pid: int, uid: int) -> bool:
    st = status(pid)
    return bool(st) and st["Uid"].split()[0] == str(uid)


def all_of(uid: int) -> list[int]:
    return [int(d) for d in os.listdir("/proc") if d.isdigit() and theirs(int(d), uid)]


def place(pid: int) -> tuple[str, str] | None:
    """(folder, file system view) of one process, None when it has ended."""
    def link(at: str) -> str:
        try:
            return os.readlink(f"/proc/{pid}{at}")
        except OSError:
            return ""
    cwd, ns = link("/cwd"), link("/ns/mnt")
    if cwd:
        return cwd, ns
    try:                        # its first thread may have ended: ask the others
        tasks = os.listdir(f"/proc/{pid}/task")
    except OSError:
        return None
    alive = False
    for t in tasks:
        cwd, ns = link(f"/task/{t}/cwd"), link(f"/task/{t}/ns/mnt")
        if cwd:
            return cwd, ns
        alive = alive or state(status(pid, f"/task/{t}")) not in "ZXx"
    return ("", "") if alive else None


# ---------------------------------------------------------------- signals

def send(pid: int, sig: int, uid: int) -> None:
    """To this very process, if it is the account's: the number may be reused."""
    try:
        fd = os.pidfd_open(pid)
    except OSError:
        return
    try:
        if theirs(pid, uid):
            signal.pidfd_send_signal(fd, sig)
    except OSError:
        pass
    finally:
        os.close(fd)


def send_all(uid: int, sig: int) -> bool:
    """To everything of the account in ONE step; False when there is nothing.

    kill(-1) reaches all the sender may signal. As root that is the whole
    server, so a child first becomes one that may signal this account only, and
    asks the system whether it really is."""
    if os.getuid() != 0:
        die(95, "not root")
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.setgroups([])
            os.setresgid(NOBODYS, NOBODYS, NOBODYS)
            os.setresuid(NOBODYS, uid, NOBODYS)
            st = status(os.getpid())
            if (uid not in (0, NOBODYS) and os.getresuid() == (NOBODYS, uid, NOBODYS)
                    and int(st["CapEff"], 16) == 0 and int(st["CapPrm"], 16) == 0):
                try:
                    os.kill(-1, sig)
                    code = 0
                except OSError as e:
                    code = 3 if e.errno == errno.ESRCH else 1
        finally:
            os._exit(code)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    if code not in (0, 3):
        die(95, "could not signal the account")
    return code == 0


def wake(uid: int, was_stopped: set[int]) -> None:
    """Everything goes on that did before. A sudo above a turn stops itself when the
    turn is stopped, a moment later, so that is looked after for a second."""
    for pid in all_of(uid):
        if pid not in was_stopped:
            send(pid, signal.SIGCONT, uid)
    end = time.monotonic() + 1.0
    while time.monotonic() < end:
        for pid in all_of(uid):
            for _ in range(4):
                st = status(pid)
                pid = int(st.get("PPid") or 0)
                up = status(pid) if pid > 1 else {}
                if up.get("Name") != "sudo":
                    break
                if state(up) == "T":
                    send(pid, signal.SIGCONT, int(up["Uid"].split()[0]))
        time.sleep(0.05)


def hold(uid: int) -> None:
    def ended(*_: object) -> None:
        raise SystemExit(0)
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, ended)
    was = {p for p in all_of(uid) if state(status(p)) == "T"}
    try:
        send_all(uid, signal.SIGSTOP)
        end = time.monotonic() + 2.0
        while time.monotonic() < end and any(
                state(status(p)) not in "TtZXxD" for p in all_of(uid)):
            time.sleep(0.01)
        print("held", flush=True)
        end = time.monotonic() + HOLD_SECS
        while (left := end - time.monotonic()) > 0:
            if select.select([0], [], [], left)[0] and not os.read(0, 4096):
                break
    finally:
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, signal.SIG_IGN)
        wake(uid, was)


# ---------------------------------------------------------------- the timetable

def crontab(name: str, *args: str, feed: str | None = None) -> tuple[int, str]:
    p = subprocess.run(["crontab", "-u", name, *args], input=feed, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, errors="surrogateescape", timeout=4,
                       env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
    return p.returncode, p.stdout


def kept(tab: str, mark: str, lines: list[str]) -> str:
    """TAB with only LINES on (matched by what follows MARK), the rest as comments."""
    keep = {ln.rsplit(mark, 1)[-1]: ln for ln in lines if mark and mark in ln}
    new = []
    for ln in tab.splitlines():
        w = keep.get(ln.rsplit(mark, 1)[-1]) if mark and mark in ln else None
        if w and ln == f"#removed# {w}":            # switched off before its thread opened
            new.append(w)
        elif re.match(r"\s*(#|$)", ln):
            new.append(ln)
            continue
        else:
            new.append(w or f"#removed# {ln}")
        if w:
            del keep[ln.rsplit(mark, 1)[-1]]
    return "".join(f"{ln}\n" for ln in new)


def cron(who: pwd.struct_passwd, mark: str, lines: list[str]) -> None:
    lock = -1
    try:            # tools/detach.py takes the same one. The file is the account's.
        lock = os.open(f"/tmp/neo-detach-cron-{who.pw_uid}.lock",
                       os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        for _ in range(10):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                time.sleep(0.1)
    except OSError:
        pass
    try:
        rc, tab = crontab(who.pw_name, "-l")
        if rc:
            if "no crontab" in tab:
                return
            die(95, f"crontab: {tab.strip()[:300]}")
        new = kept(tab, mark, lines)
        if new != tab:
            rc, said = crontab(who.pw_name, "-", feed=new)
            if rc:
                die(95, f"crontab: {said.strip()[:300]}")
    except FileNotFoundError:
        return                      # no cron on this server
    except subprocess.TimeoutExpired:
        die(95, "crontab does not answer")
    finally:
        if lock >= 0:
            os.close(lock)


# ---------------------------------------------------------------- commands

def main(argv: list[str]) -> int:
    if len(argv) < 3:
        die(96)
    who, cmd, args = account(argv[0], argv[1]), argv[2], argv[3:]
    uid = who.pw_uid
    if cmd == "stop":
        if not args or args[0] not in SIGNALS:
            die(96)
        for pid in pids_of(args[1:]):
            send(pid, SIGNALS[args[0]], uid)
        return 0
    if cmd == "stop-in":
        if len(args) < 2 or args[0] not in (*SIGNALS, "CHECK"):
            die(96)
        folder = args[1]
        if os.path.normpath(folder) != folder or not re.match(r"/[^/]+/[^/]", folder):
            die(96)
        found = failed = False
        for pid in pids_of(args[2:]):
            if not theirs(pid, uid) or (at := place(pid)) is None:
                continue
            failed = failed or not at[0]
            if at[0] == folder or at[0].startswith(folder + "/"):
                found = True
                if args[0] != "CHECK":
                    send(pid, SIGNALS[args[0]], uid)
        return 94 if found else 93 if failed else 0
    if cmd == "where":
        here, out = os.readlink("/proc/self/ns/mnt"), []
        for pid in pids_of(args):
            if not theirs(pid, uid) or (at := place(pid)) is None:
                continue
            # A file system view of its own: a folder's name says nothing there.
            out += [str(pid), at[0] if at[1] == here else ""]
        sys.stdout.write("".join(f"{x}\0" for x in out))
        return 0
    if cmd == "any":
        return 94 if send_all(uid, 0) else 0
    if cmd == "stop-all":
        for _ in range(10):
            if not send_all(uid, signal.SIGKILL):
                return 0
            time.sleep(0.1)
        return 94
    if cmd == "hold":
        hold(uid)
        return 0
    if cmd == "cron-keep":
        if len(args) != 1 or not args[0]:
            die(96)
        cron(who, args[0], sys.stdin.read(1 << 20).splitlines())
        return 0
    if cmd == "cron-off":
        cron(who, "", [])
        return 0
    die(96)
    return 96


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="surrogateescape")
    sys.stdin.reconfigure(errors="surrogateescape")
    if os.getuid() != 0 or os.geteuid() != 0:
        die(95, "run through sudo")
    sys.exit(main(sys.argv[1:]))
