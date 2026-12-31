#!/usr/bin/python3 -IS
"""ROOT: start ONE stored-app run in its systemd sandbox, for a neo-web that
is not root. Installed as a root-owned copy by tools/app_launcher_install.py;
this file in the source tree is never what root runs.

    neo_app_launcher <run id> <time limit, seconds> <proxy ip:port | none | change>

That is the whole input. Every path, user, unit name and sandbox property is
derived here or read from the root-owned config beside this file, so a caller
who controls the service user can choose WHICH of their own run directories
runs, for how long, and which per-run loopback proxy it may reach. ``none`` is a
run with no network at all, for converting a document; ``change`` is the same
with a larger disk and more memory, for checking and building a change to Neo.
Nothing else. Anything that is not an exact match is refused: exit 78, one line on
stderr, one line in the system log.

Transport: sudo, one exact-path NOPASSWD line. It is synchronous, so the exit
code, output and cancelling work as they did with a direct systemd-run, and it
needs no request files in a directory the service user can write. The sudoers
line is not input validation; validate() below is.

ONE USER PER RUN. Each run gets a sandbox user nobody else is using, from a
small fixed pool. The user's lock file is held for the launcher's life, its
unit name is fixed (systemd refuses a second unit of that name), and the user is
handed out again only when the kernel says the unit's cgroup is empty. All
busy: wait START_WAIT_S, then refuse.

ROOT NEVER OPENS THE SERVICE USER'S DIRECTORIES. The run lives in a private
tmpfs of fixed size, which is also its whole disk: the run directory, /tmp,
/var/tmp and /dev/shm. A child that has given up root and become the service
user copies the inputs in, and, once the unit is dead, the result and scratch/
out. So a link or a swapped directory gains nothing, a script cannot fill the
server's disk, and what comes back belongs to the service user.

stdin is a lifeline: while it stays open the run lives; end-of-file (or
SIGTERM/INT/HUP) stops the unit. Exit code: the script's own, or 78 refused,
70 could not start, 124 over the time limit, 143 cancelled.

Standard library only. The property list is pinned to neo/domain/app_runner.py by
neo/web/tests/test_app_launcher.py: change both together, then re-run the
installer.
"""
import ctypes
import errno
import fcntl
import grp
import json
import os
import pwd
import re
import resource
import select
import signal
import stat
import subprocess
import sys
import syslog
import time

VERSION = 3   # 3: "none" and "change"; doc_convert.py and tools/change_box.py need it
BASE = "/usr/local/lib/neo-app-launcher"
CONFIG = BASE + "/config.json"
MOUNTS = "/run/neo-app-launcher"
SYSTEMD_RUN = "/usr/bin/systemd-run"
SYSTEMCTL = "/usr/bin/systemctl"
JOURNALCTL = "/usr/bin/journalctl"
CGROUPS = "/sys/fs/cgroup"
SLICE = "system.slice"
CHILD_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}

MAX_LIMIT_S = 3600
WATCHDOG_EXTRA_S = 45          # past the unit's own RuntimeMaxSec
START_WAIT_S = 30              # for a free sandbox user; app_launch.py allows for it
COPY_S = 60                    # each copy, in or out
MIB = 1024 * 1024
DISK_MIB = 512                 # everything one run can write, anywhere
DISK_FILES = 50000
CHANGE_DISK_MIB, CHANGE_DISK_FILES, CHANGE_MEMORY = 2048, 150000, "4G"
RESULT_MAX = 4 * MIB           # app_launch.RESULT_MAX
KEEP_BYTES, KEEP_FILES, KEEP_DEPTH = 128 * MIB, 2000, 16   # what comes back
KEEP_FREE = 5 * 1024 * MIB     # below this much free disk, only the result does
EX_REFUSED, EX_FAILED, EX_OVER, EX_CANCELLED = 78, 70, 124, 143

IN_APP = "/opt/neo-app"        # mount point inside the sandbox only
OS_HOMES = ("/root", "/home")  # masked with an empty tmpfs

RUN_ID_RE = re.compile(r"[a-z][a-z0-9_]{1,40}-[0-9]{10}-[0-9a-f]{8}", re.ASCII)
LIMIT_RE = re.compile(r"[1-9][0-9]{0,3}", re.ASCII)
PROXY_RE = re.compile(
    r"127\.88\.(0|[1-9][0-9]{0,2})\.([1-9][0-9]{0,2}):([1-9][0-9]{3,4})", re.ASCII)
PATH_RE = re.compile(r"(/[A-Za-z0-9_+-][A-Za-z0-9._+-]*|/\.[A-Za-z0-9_][A-Za-z0-9._+-]*)+",
                     re.ASCII)
USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}", re.ASCII)

# Same list, same order, as app_runner.HARDENING without its IPAddressAllow and
# without PrivateTmp: /tmp and /var/tmp are bound from the run's own tmpfs, as
# private and with a size limit.
HARDENING = (
    "NoNewPrivileges=yes", "PrivateDevices=yes",
    "ProtectSystem=strict",
    "ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectControlGroups=yes",
    "ProtectClock=yes", "ProtectHostname=yes", "ProtectKernelLogs=yes",
    "RestrictSUIDSGID=yes", "RestrictRealtime=yes", "LockPersonality=yes",
    "CapabilityBoundingSet=", "AmbientCapabilities=",
    "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
    "IPAddressDeny=any",
    "SystemCallFilter=@system-service", "SystemCallErrorNumber=EPERM",
    "MemoryMax=2G", "CPUQuota=200%", "TasksMax=512",
)
# Sockets an IP filter does not cover. The first two would look up names on the
# internet for a script, past its proxy. Same list as app_runner.SOCKET_HIDES.
SOCKET_HIDES = (
    "/run/systemd/resolve", "/run/nscd", "/run/avahi-daemon", "/run/dbus",
    "/run/snapd.socket", "/run/snapd-snap.socket", "/run/systemd/journal",
    "/run/systemd/userdb", "/run/systemd/io.systemd.ManagedOOM", "/run/uuidd", "/run/user",
    "/run/docker.sock", "/run/containerd", "/run/podman", "/run/libvirt", "/run/cups",
    "/run/lxd-installer.socket",
)
# Extra hardening a browser should not notice. Each can be switched off by the
# installer (--without NAME) if app_launcher_check.py shows that one does.
EXTRAS = {
    "namespaces": ("RestrictNamespaces=yes",),
    "ipc": ("PrivateIPC=yes",),
    "syscalls": ("SystemCallFilter=~@keyring io_uring_setup io_uring_enter "
                 "io_uring_register",),
    "dev-shm": ("BindPaths={src}/shm:/dev/shm",),
}


class Refused(Exception):
    """A request or an install this launcher will not act on."""


class Cancelled(Exception):
    """The caller went away before the run started."""


# --- the request ------------------------------------------------------------
def validate(args):
    """(run id, limit, proxy ip, proxy port), or Refused. Touches nothing.
    A run without a network has no ip, and "none" or "change" for the port."""
    if len(args) != 3:
        raise Refused("expected exactly 3 arguments: run id, time limit, proxy address")
    run_id, limit, proxy = args
    if not RUN_ID_RE.fullmatch(run_id):
        raise Refused("bad run id")
    if not LIMIT_RE.fullmatch(limit) or int(limit) > MAX_LIMIT_S:
        raise Refused("bad time limit (1 to %d seconds)" % MAX_LIMIT_S)
    if proxy in ("none", "change"):
        return run_id, int(limit), None, proxy
    m = PROXY_RE.fullmatch(proxy)
    if not m:
        raise Refused("bad proxy address (127.88.0.0/16 and a port)")
    a, b, port = (int(x) for x in m.groups())
    if a > 255 or b > 254 or not 1024 <= port <= 65535:
        raise Refused("bad proxy address (127.88.0.0/16 and a port)")
    return run_id, int(limit), "127.88.%d.%d" % (a, b), port


# --- the root-owned config ----------------------------------------------------
def root_only(st):
    """Owned by root and writable by nobody else."""
    return st.st_uid == 0 and not st.st_mode & 0o022


def trusted_path(path):
    """Refuse unless every component of ``path``, through every symlink, is
    root's alone to change."""
    todo = [p for p in path.split("/") if p][::-1]
    cur, links = "/", 0
    if not root_only(os.lstat("/")):
        raise Refused("/ is not root-only")
    while todo:
        part = todo.pop()
        if part == ".":
            continue
        if part == "..":
            cur = os.path.dirname(cur)
            continue
        nxt = os.path.join(cur, part)
        try:
            st = os.lstat(nxt)
        except OSError:
            raise Refused("missing: " + nxt) from None
        if stat.S_ISLNK(st.st_mode):
            links += 1
            if links > 40 or st.st_uid != 0:
                raise Refused("untrusted link: " + nxt)
            target = os.readlink(nxt)
            if target.startswith("/"):
                cur = "/"
            todo += [p for p in target.split("/") if p][::-1]
            continue
        if not root_only(st):
            raise Refused("not root-only: " + nxt)
        cur = nxt
    return cur


def check_config(cfg):
    """Shape and characters. A path with a space, a colon or a % could turn
    one property into two, so none of those is allowed at all."""
    want = {"data", "service_user", "apps_users", "venv", "python", "harness",
            "browsers", "hide", "without"}
    if (not isinstance(cfg, dict) or set(cfg) != want
            or not all(isinstance(cfg[k], list) for k in ("hide", "apps_users", "without"))):
        raise Refused("bad launcher config: re-run the installer")
    for p in [cfg[k] for k in ("data", "venv", "python", "harness", "browsers")] + cfg["hide"]:
        if not isinstance(p, str) or not PATH_RE.fullmatch(p):
            raise Refused("bad path in launcher config: re-run the installer")
    pool = cfg["apps_users"]
    for u in [cfg["service_user"]] + pool:
        if not isinstance(u, str) or not USER_RE.fullmatch(u):
            raise Refused("bad user in launcher config: re-run the installer")
    if not pool or len(set(pool)) != len(pool) or {"root", cfg["service_user"]} & set(pool):
        raise Refused("each sandbox user must be a separate user")
    if any(w not in EXTRAS for w in cfg["without"]):
        raise Refused("bad launcher config: re-run the installer")
    return cfg


def load_config(path=None):
    path = path or CONFIG
    trusted_path(path)
    with open(path, encoding="ascii") as f:
        try:
            cfg = json.load(f)
        except ValueError:
            raise Refused("bad launcher config: re-run the installer") from None
    check_config(cfg)
    for k in ("venv", "python", "harness", "browsers"):
        trusted_path(cfg[k])
    if not any(_under(cfg["data"], h) for h in OS_HOMES):
        trusted_path(os.path.dirname(cfg["data"]))
    if not stat.S_ISDIR(os.lstat(cfg["data"]).st_mode):
        raise Refused("the data directory is not a plain directory")
    return cfg


def user_ids(name):
    try:
        pw = pwd.getpwnam(name)
    except KeyError:
        raise Refused("no such user: " + name) from None
    if pw.pw_uid == 0 or pw.pw_gid == 0:
        raise Refused("user is root: " + name)
    return pw.pw_uid, pw.pw_gid


def pool_ids(cfg):
    """[(name, uid, gid)] of the sandbox users: no two share a uid or a group,
    none shares one with the service user, none has any further group."""
    ids = [(u, *user_ids(u)) for u in cfg["apps_users"]]
    own = user_ids(cfg["service_user"])
    for column, taken in ((1, own[0]), (2, own[1])):
        if len({taken} | {i[column] for i in ids}) != len(ids) + 1:
            raise Refused("each sandbox user must be a separate user, in its own group")
    for name, _uid, gid in ids:
        try:
            own_group = grp.getgrnam(name).gr_gid == gid
        except KeyError:
            own_group = False
        if not own_group or set(os.getgrouplist(name, gid)) != {gid}:
            raise Refused("sandbox user must be in its own group only: " + name)
    return ids


# --- one sandbox user per run ---------------------------------------------------
def unit_name(user):
    return "neo-app-run-" + user


def unit_alive(unit):
    """Does any process of the unit still exist? The kernel's own answer."""
    if not os.path.exists(CGROUPS + "/cgroup.controllers"):
        raise Refused("this server does not use cgroup v2")
    try:
        with open("%s/%s/%s.service/cgroup.events" % (CGROUPS, SLICE, unit)) as f:
            return "populated 0" not in f.read().split("\n")
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as e:
        if e.errno == errno.ENODEV:  # removed while we read it
            return False
        raise


def end_unit(unit, secs=15):
    """Kill whatever is left of the unit. True once nothing is."""
    t0, last = time.monotonic(), 0.0
    while unit_alive(unit):
        now = time.monotonic()
        if now - t0 > secs:
            return False
        if now - last >= 1.0:
            last = now
            _systemctl("kill", "--signal=KILL", unit)
        time.sleep(0.1)
    return True


def forgotten(unit, secs=5):
    """True once systemd has dropped the last unit of that name; until then it
    refuses a new one."""
    end = time.monotonic() + secs
    while True:
        if _ask([SYSTEMCTL, "show", "-p", "LoadState", "--value", unit + ".service"]
                ).strip() == "not-found":
            return True
        _systemctl("reset-failed", unit)
        if time.monotonic() > end:
            return False
        time.sleep(0.1)


def _private_dir(path):
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise Refused("untrusted mount directory")


def _lock(path):
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


def take_user(ids, lifeline=0):
    """(name, uid, gid, lock fd) of a sandbox user with no live process, locked
    for as long as the fd is open."""
    _private_dir(MOUNTS)
    t0 = time.monotonic()
    while True:
        for name, uid, gid in ids:
            lk = _lock("%s/%s.lock" % (MOUNTS, name))
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Alive and unlocked: its launcher was killed. End it.
                if end_unit(unit_name(name), 5) and forgotten(unit_name(name)):
                    return name, uid, gid, lk
            except BlockingIOError:
                pass
            except BaseException:
                os.close(lk)
                raise
            os.close(lk)
        if caller_gone(lifeline, 0.25):
            raise Cancelled()
        if time.monotonic() - t0 > START_WAIT_S:
            raise Refused("busy: %d app runs are already going. Try again when one ends"
                          % len(ids))


# --- the private disk -------------------------------------------------------------
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
MS_NOSUID, MS_NODEV, MNT_DETACH, UMOUNT_NOFOLLOW = 2, 4, 2, 8


def _libc():
    return ctypes.CDLL(None, use_errno=True)


def mount_disk(dst):
    opts = "size=%dm,nr_inodes=%d,mode=0700" % (DISK_MIB, DISK_FILES)
    if _libc().mount(b"neo-app", dst.encode(), b"tmpfs",
                     ctypes.c_ulong(MS_NOSUID | MS_NODEV), opts.encode()) != 0:
        raise OSError(ctypes.get_errno(), "could not mount the run's private disk")
    if not os.path.ismount(dst):
        raise OSError(errno.EIO, "the run's private disk is not mounted")


def umount(dst):
    _libc().umount2(dst.encode(), MNT_DETACH | UMOUNT_NOFOLLOW)


def clear_dir(top):
    for name in os.listdir(top):
        path = "%s/%s" % (top, name)
        umount(path)
        try:
            os.rmdir(path)
        except OSError:
            pass


class Disk:
    """/run/neo-app-launcher/<sandbox user>/<run id>, a tmpfs. Whoever holds
    the user's lock owns that directory, so anything found in it was left by a
    launcher that was killed."""

    def __init__(self, user, run_id):
        self.top = "%s/%s" % (MOUNTS, user)
        _private_dir(self.top)
        self.clear()
        self.path = "%s/%s" % (self.top, run_id)
        try:
            os.mkdir(self.path, 0o700)
            mount_disk(self.path)
            for name in ("run", "tmp", "vartmp", "shm"):
                os.mkdir("%s/%s" % (self.path, name), 0o700)
        except BaseException:
            self.clear()
            raise

    def clear(self):
        clear_dir(self.top)

    def give(self, uid, gid):
        """Everything on the disk becomes ``uid``'s, readable by its owner.
        Only while nothing else runs that could be changing it."""
        for name in ("run", "tmp", "vartmp", "shm"):
            fd = os.open("%s/%s" % (self.path, name), _DIR)
            try:
                give_tree(fd, uid, gid)
            finally:
                os.close(fd)


def give_tree(fd, uid, gid, depth=0):
    """By fd, never through a link, no deeper than what is copied back."""
    os.fchown(fd, uid, gid)
    os.fchmod(fd, 0o700)
    for name in os.listdir(fd):
        mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) and depth < KEEP_DEPTH):
            continue
        sub = os.open(name, _DIR if stat.S_ISDIR(mode) else _FILE, dir_fd=fd)
        try:
            if stat.S_ISDIR(mode):
                give_tree(sub, uid, gid, depth + 1)
            else:
                os.fchown(sub, uid, gid)
                os.fchmod(sub, 0o600)
        finally:
            os.close(sub)


# --- copying, as the service user ---------------------------------------------------
def become(uid, gid):
    """Give up root for good."""
    os.setgroups([])
    os.setresgid(gid, gid, gid)
    os.setresuid(uid, uid, uid)
    if os.getresuid() != (uid,) * 3 or os.getresgid() != (gid,) * 3:
        raise OSError(errno.EPERM, "could not give up root")
    _libc().prctl(1, signal.SIGKILL)  # die with the launcher


def as_user(uid, gid, job, *args):
    """Run ``job(*args)`` in a child that is ``uid`` and nothing more. Returns
    the line it reports; its Refused is raised here."""
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            os.close(r)
            for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(s, signal.SIG_DFL)
            become(uid, gid)
            os.umask(0o077)
            try:
                text, code = job(*args) or "", 0
            except Refused as e:
                text, code = str(e), 2
            except OSError as e:
                text = e.strerror or type(e).__name__
            os.write(w, text.encode("ascii", "backslashreplace")[:400])
        finally:
            os._exit(code)
    os.close(w)
    text, end = b"", time.monotonic() + COPY_S
    try:
        while select.select([r], [], [], max(0, end - time.monotonic()))[0]:
            part = os.read(r, 400)
            if not part:
                break
            text += part
        else:
            os.kill(pid, signal.SIGKILL)
            text = b"copying the run's files took too long"
    finally:
        os.close(r)
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    text = text.decode("ascii", "replace")
    if code == 0:
        return text
    raise (Refused if code == 2 else RuntimeError)(text or "copying the run's files failed")


def copy_file(src_dir, name, dst_dir, limit):
    """Bytes copied, or None when it is not a plain file or is over ``limit``."""
    try:
        src = os.open(name, _FILE, dir_fd=src_dir)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENXIO):
            return None
        raise
    try:
        st = os.fstat(src)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        dst = os.open(name, _NEW, 0o600, dir_fd=dst_dir)
        try:
            done = 0
            while done < st.st_size:
                n = os.sendfile(dst, src, done, st.st_size - done)
                if n == 0:
                    break
                done += n
            return done
        finally:
            os.close(dst)
    finally:
        os.close(src)


def copy_in(run_dir, dst):
    """The run's inputs, from the service user's directory to its disk."""
    try:
        src = os.open(run_dir, _DIR)
    except OSError as e:
        raise Refused("run directory: %s" % e.strerror) from None
    limit = DISK_MIB * MIB
    try:
        for name in ("script.py", "run.json", "identity.json"):
            try:
                if copy_file(src, name, dst, limit) is None:
                    raise Refused(name + ": not a plain file")
            except FileNotFoundError:
                if name != "identity.json":
                    raise Refused("run directory has no " + name) from None
        os.mkdir("scratch", 0o700, dir_fd=dst)
        try:
            files = os.open("files", _DIR, dir_fd=src)
        except FileNotFoundError:
            return
        except OSError as e:
            raise Refused("files: %s" % e.strerror) from None
        os.mkdir("files", 0o700, dir_fd=dst)
        to = os.open("files", _DIR, dir_fd=dst)
        for name in os.listdir(files):
            if copy_file(files, name, to, limit) is None:
                raise Refused("files: not a plain file")
    except OSError as e:
        if e.errno == errno.ENOSPC:
            raise Refused("the run's files do not fit in its %d MB" % DISK_MIB) from None
        raise


def copy_out(run_dir, src):
    """result.json, then as much of scratch/ as the limits allow. Links and
    special files stay behind. Reports what was left out."""
    dst = os.open(run_dir, _DIR)
    left = []
    try:
        os.unlink("result.json", dir_fd=dst)
    except FileNotFoundError:
        pass
    try:
        if copy_file(src, "result.json", dst, RESULT_MAX) is None:
            left.append("result.json is over %d MB or not a plain file" % (RESULT_MAX // MIB))
    except FileNotFoundError:
        pass
    fs = os.fstatvfs(dst)
    if fs.f_bavail * fs.f_frsize < KEEP_FREE:
        return "; ".join(left + ["the disk is nearly full, so scratch files were not kept"])
    budget = [KEEP_BYTES, KEEP_FILES]
    skipped = [0]

    def tree(a, b, depth):
        # final.png first: the limits must not cost a run its screenshot.
        for name in sorted(os.listdir(a), key=lambda n: (n != "final.png", n)):
            mode = os.stat(name, dir_fd=a, follow_symlinks=False).st_mode
            if budget[1] <= 0 or not (stat.S_ISREG(mode)
                                      or stat.S_ISDIR(mode) and depth < KEEP_DEPTH):
                skipped[0] += 1
                continue
            budget[1] -= 1
            if stat.S_ISDIR(mode):
                sub, to = os.open(name, _DIR, dir_fd=a), open_new_dir(b, name)
                try:
                    tree(sub, to, depth + 1)
                finally:
                    os.close(sub)
                    os.close(to)
                continue
            try:
                n = copy_file(a, name, b, budget[0])
            except FileExistsError:
                n = None
            if n is None:
                skipped[0] += 1
            else:
                budget[0] -= n

    try:
        top = os.open("scratch", _DIR, dir_fd=src)
    except OSError:
        return "; ".join(left)
    try:
        tree(top, open_new_dir(dst, "scratch"), 1)
    except OSError as e:
        left.append("not all scratch files were kept: %s" % e.strerror)
    if skipped[0]:
        left.append("%d scratch entries were not kept (limit %d MB, %d files, no links)"
                    % (skipped[0], KEEP_BYTES // MIB, KEEP_FILES))
    return "; ".join(left)


def open_new_dir(fd, name):
    try:
        os.mkdir(name, 0o700, dir_fd=fd)
    except FileExistsError:
        pass
    return os.open(name, _DIR, dir_fd=fd)


# --- the unit ---------------------------------------------------------------------
def _under(p, root):
    return p == root or p.startswith(root + "/")


def unit_argv(cfg, user, run_id, limit, ip, port, src):
    """The whole systemd-run command line. ``src`` is the run's private disk;
    the script still sees its directory at the usual path."""
    run_dir = "%s/app-runs/%s" % (cfg["data"], run_id)
    if ip is None:   # a network of its own with nothing in it, not even our loopback
        net, proxy_env = ["PrivateNetwork=yes"], []
        if port == "change":   # it starts Neo and asks it for an answer: its own loopback
            net += ["IPAddressAllow=localhost", "MemoryMax=" + CHANGE_MEMORY]
    else:
        proxy = "http://%s:%d" % (ip, port)
        net = ["IPAddressAllow=%s/32" % ip]
        proxy_env = [
            "Environment=HTTP_PROXY=" + proxy, "Environment=HTTPS_PROXY=" + proxy,
            "Environment=http_proxy=" + proxy, "Environment=https_proxy=" + proxy,
            "Environment=NO_PROXY=127.0.0.1,localhost"]
    # The data directory is masked like the OS homes. That hides every other
    # run, and it means systemd creates the mount point inside a private
    # tmpfs, never by following the service user's directories as root.
    masks = list(OS_HOMES)
    if not any(_under(cfg["data"], h) for h in OS_HOMES):
        masks.append(cfg["data"])
    props = list(HARDENING) + net
    # Under a mask a path is already gone; naming it too would compete with it.
    props += ["InaccessiblePaths=-" + p for p in cfg["hide"]
              if not any(_under(p, m) for m in masks)]
    props += ["ProtectProc=invisible", "ProcSubset=pid"]
    props += ["InaccessiblePaths=-" + p for p in SOCKET_HIDES]
    props += ["RuntimeMaxSec=%d" % limit, "TimeoutStopSec=10",
              "LimitFSIZE=%dM" % DISK_MIB, "RemoveIPC=yes"]
    props += ["TemporaryFileSystem=" + m for m in masks]
    props += [
        "BindReadOnlyPaths=" + cfg["venv"],
        "BindReadOnlyPaths=%s:%s/harness.py" % (cfg["harness"], IN_APP),
        "BindReadOnlyPaths=" + cfg["browsers"],
        "BindPaths=%s/run:%s" % (src, run_dir),
        "BindPaths=%s/tmp:/tmp" % src, "BindPaths=%s/vartmp:/var/tmp" % src,
        "WorkingDirectory=" + run_dir,
        "UMask=0077",
        "Environment=ECHO_APP_RUN_DIR=" + run_dir,
        "Environment=HOME=" + run_dir,
        "Environment=PLAYWRIGHT_BROWSERS_PATH=" + cfg["browsers"],
    ] + proxy_env
    props += [p.format(src=src) for name, extra in EXTRAS.items()
              if name not in cfg["without"] for p in extra]
    argv = [SYSTEMD_RUN, "--no-ask-password", "--unit", unit_name(user),
            "--description", "Neo app run " + run_id, "--slice=" + SLICE,
            "--wait", "--collect", "--quiet", "--pipe",
            "--uid=" + user, "--gid=" + user]
    for p in props:
        argv += ["-p", p]
    return argv + [cfg["python"], IN_APP + "/harness.py"]


_signalled = []


def caller_gone(lifeline, wait):
    """True once the caller closed our stdin or sent a signal."""
    if _signalled:
        return True
    try:
        return bool(select.select([lifeline], [], [], wait)[0])
    except (OSError, ValueError):
        return True


def _ask(argv):
    try:
        return subprocess.run(argv, env=CHILD_ENV, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace",
                              timeout=15).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _systemctl(*args):
    try:
        subprocess.run([SYSTEMCTL, "--no-ask-password", *args], env=CHILD_ENV, timeout=15,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        pass


def supervise(argv, unit, limit, lifeline=0):
    """Run systemd-run to its end; stop the unit when the caller goes away or
    the unit outlives its own limit. Returns the exit code."""
    t0 = time.monotonic()
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, env=CHILD_ENV, cwd="/")
    why = None
    stop_at = last = 0.0
    while True:
        rc = proc.poll()
        now = time.monotonic()
        if rc is not None:
            if why:
                return why
            # Killed at RuntimeMaxSec: systemd-run only reports a plain
            # failure (1, or 255 for a signal), so go by the clock.
            if rc in (1, 255) and now - t0 >= limit:
                return EX_OVER
            return rc if rc >= 0 else EX_FAILED
        if why is None:
            if now - t0 > limit + WATCHDOG_EXTRA_S:
                why = EX_OVER
            elif caller_gone(lifeline, 0.2):
                why = EX_CANCELLED
            else:
                continue
            stop_at, last = time.monotonic(), 0.0
        now = time.monotonic()
        if now - last >= 1.0:  # again each second: the unit may not exist yet
            last = now
            if now - stop_at < 8:
                _systemctl("stop", "--no-block", unit)
            else:
                _systemctl("kill", "--signal=KILL", unit)
        if now - stop_at > 20:
            proc.kill()
        time.sleep(0.1)


def journal_tail(unit, since):
    """What systemd said about this run; the unit name outlives it."""
    out = _ask([JOURNALCTL, "-u", unit, "--since=@%d" % since,
                "--no-pager", "-o", "cat", "-n", "12"])
    return out.replace(unit, "unit").strip()


# --- main ---------------------------------------------------------------------------
def note(level, text):
    """One system-log line; caller-supplied text is made printable first."""
    try:
        syslog.openlog("neo-app-launcher", syslog.LOG_PID, syslog.LOG_DAEMON)
        syslog.syslog(level, ascii(text)[1:-1][:400])
    except Exception:
        pass


def say(text):
    try:
        os.write(2, ("neo-app-launcher: %s\n" % text).encode("ascii", "backslashreplace"))
    except OSError:
        pass


def settle_process():
    """Undo what a caller can hand down across sudo: directory, umask, signal
    dispositions (an ignored SIGCHLD would lose the exit code), limits."""
    os.chdir("/")
    os.umask(0o022)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_SETMASK, [])
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda n, _f: _signalled.append(n))
    for r in (resource.RLIMIT_CPU, resource.RLIMIT_FSIZE):
        resource.setrlimit(r, (resource.RLIM_INFINITY, resource.RLIM_INFINITY))


def join_host_mounts():
    """If neo-web runs in its own mount namespace, sudo keeps us in it and
    systemd would not see our mount. Work in PID 1's."""
    fd = os.open("/proc/1/ns/mnt", os.O_RDONLY | os.O_CLOEXEC)
    try:
        if os.fstat(fd).st_ino != os.stat("/proc/self/ns/mnt").st_ino:
            if _libc().setns(fd, 0x00020000) != 0:  # CLONE_NEWNS
                raise OSError(ctypes.get_errno(), "cannot enter the host mount namespace")
            os.chdir("/")
    finally:
        os.close(fd)


def launch(run_id, limit, ip, port):
    global DISK_MIB, DISK_FILES
    settle_process()
    join_host_mounts()
    cfg = load_config()
    if port == "change":   # one process, one run
        DISK_MIB, DISK_FILES = CHANGE_DISK_MIB, CHANGE_DISK_FILES
    owner = user_ids(cfg["service_user"])
    run_dir = "%s/app-runs/%s" % (cfg["data"], run_id)
    user, uid, gid, lock = take_user(pool_ids(cfg))
    unit, disk, began = unit_name(user), None, time.time()
    try:
        disk = Disk(user, run_id)
        inside = os.open(disk.path + "/run", _DIR)
        try:
            os.fchown(inside, *owner)
            as_user(*owner, copy_in, run_dir, inside)
            disk.give(uid, gid)
            if caller_gone(0, 0):
                raise Cancelled()
            rc = supervise(unit_argv(cfg, user, run_id, limit, ip, port, disk.path), unit, limit)
            if not end_unit(unit):
                say("the sandbox could not be stopped; its files were not kept")
                return rc or EX_FAILED
            if rc not in (0, EX_CANCELLED):
                try:
                    os.stat("result.json", dir_fd=inside, follow_symlinks=False)
                except OSError:
                    say("the sandbox ended with code %d. %s" % (rc, journal_tail(unit, began)))
            disk.give(*owner)
            left = as_user(*owner, copy_out, run_dir, inside)
            if left:
                say(left)
            return rc
        finally:
            os.close(inside)
    finally:
        if disk:
            disk.clear()
        os.close(lock)


def main(args):
    try:
        if not (sys.flags.isolated and sys.flags.no_site):
            raise Refused("must run as installed (python3 -IS)")
        run_id, limit, ip, port = validate(args)
        if os.geteuid() != 0:
            raise Refused("not root: call it through sudo")
        rc = launch(run_id, limit, ip, port)
        note(syslog.LOG_INFO, "run %s ended with code %d" % (run_id, rc))
        return rc
    except Cancelled:
        return EX_CANCELLED
    except Refused as e:
        say("refused: %s" % e)
        note(syslog.LOG_WARNING, "refused: %s; caller %s; args %r"
             % (e, os.environ.get("SUDO_USER", os.getuid()), args))
        return EX_REFUSED
    except Exception as e:  # never a traceback: one line, and fail closed
        say("could not complete the run: %s: %s" % (type(e).__name__, e))
        note(syslog.LOG_ERR, "failed: %s: %s; args %r" % (type(e).__name__, e, args))
        return EX_FAILED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
