"""ExecStart of a private_network service app. Stdlib only: it
runs on the APP IMAGE's python3, bind-mounted alone at
<IN_APP>/net_launcher.py. It knows nothing about any particular client:
it builds the namespace and then runs the record's start_command.

Starting state (made by systemd, see app_service.private_net_unit_text): uid 0
in the HOST user namespace, NoNewPrivileges, bounding and ambient sets both
exactly what stage 0 needs (STAGE0_CAPS). There is no PrivateUsers=: on systemd 255 it
makes the namespace with /proc/self/setgroups = "deny", which a child
namespace inherits and can never flip back (kernel proc_setgroups_write), so
an app's own setgroups()/initgroups() was EPERM whatever caps it held. The
user namespace is therefore made HERE, by a process that holds CAP_SETUID/
CAP_SETGID over the host namespace and writes gid_map without "deny" first —
what a container runtime does.

Stage 0 (host user namespace — the only code that ever holds host caps):

 a. refuse unless uid 0 holding STAGE0_CAPS, with setgroups "allow"
 b. fork; the child's FIRST act is unshare(CLONE_NEWUSER). The kernel hands
    a namespace's creator a full cap set valid INSIDE it only, so the child
    needs no host cap to give the app its declared ones.
 c. write the child's uid_map/gid_map = ID_MAP ("0 0 1", the identity map
    PrivateUsers= used) and never touch /proc/<child>/setgroups: it stays
    "allow". Nothing else is mapped; any other id is EINVAL in there.
 d. drop EVERY cap (bounding, then effective/permitted/inheritable — ambient
    empties with permitted), and only THEN release the child. Stage 0 then
    only waits and forwards SIGTERM/SIGINT; NoNewPrivileges keeps exec from
    giving anything back.

Stage 1 (the child, inside that user namespace):

 0. cut the bounding set to LAUNCHER_CAPS + the declared app caps (what the
    unit's bounding set used to give), and set this namespace's
    user.max_user_namespaces to 0 — the unit's seccomp has to allow CLONE_
    NEWUSER for step b, so nothing below (the app included) may nest one.
 1. refuse unless uid 0 with CAP_SYS_ADMIN in the namespace stage 0 made:
    map exactly ID_MAP (never the host's full range), setgroups "allow"
 2. unshare(NEWNS | NEWNET | NEWPID | NEWUTS). The new namespaces are owned
    by the unit's userns, so from here the caps bite — on THEM only. No
    network call of any kind happens before this line. NEWUTS stands in for
    systemd's ProtectHostname=, which the unit cannot use: its read-only
    binds of /proc/sys/kernel/{hostname,domainname} are locked overmounts
    on /proc, and those alone make step 4's mount EPERM.
 3. fork. The child is pid 1 of a pid namespace: nothing in it can name a
    host pid, which matters because uid 0 here is kuid 0 and kill()/ptrace
    permission is decided by kuid.
 4. pid 1 mounts a FRESH /proc for that pid namespace and masks it like a
    container runtime does (Docker's masked/read-only list). If the kernel
    refuses the mount, the launcher REFUSES TO START: the inherited /proc
    lists the host's processes, and kuid 0 can read a host root process's
    /proc/<pid>/environ. Failing closed is the requirement, not a fallback.
    Then /sys and EVERY mount under it is bind-remounted read-only and checked;
    one left writable REFUSES the start. The unit's ReadOnlyPaths=/sys does
    not reach this namespace, and kuid 0 can write root-owned 0644 sysfs
    files (host kernel settings) with no capability at all.
 5. private /etc (seeded from the image, /etc/hosts pinning the declared
    hosts), /var/log and each declared scratch path as tmpfs — all in this
    mntns only.
 6. lo up. With tun: a decoy uplink "echo0" (a tun whose frames are read and
    dropped) carries 10.255.0.2/30, the declared hosts' IPs as local /32s and
    the default route. Without tun the /32s go on lo.
 7. listeners on every declared ip:port (tcp+udp) and 127.0.0.1:<egress
    port>; each connection is relayed over the unix socket to
    app_private_net_relay on the host side.
 8. the app starts with its bounding set cut to the DECLARED caps; pid 1 then
    empties its own and only after that starts any thread (caps are
    per-thread).
 9. supervise: the app exiting ends the unit (Restart=always).

The mntns of step 2 is created inside a CHILD user namespace of the one that
owns systemd's mount namespace, so every mount systemd made is MNT_LOCKED in
it — which is what the /proc reasoning below and in app_service relies on.
"""
from __future__ import annotations

import base64
import ctypes
import errno
import json
import os
import re
import shutil
import signal
import socket
import struct
import sys
import threading
import time

CLONE_NEWNS = 0x00020000
CLONE_NEWNET = 0x40000000
CLONE_NEWPID = 0x20000000
CLONE_NEWUTS = 0x04000000
CLONE_NEWUSER = 0x10000000
MS_RDONLY, MS_NOSUID, MS_NODEV, MS_NOEXEC = 1, 2, 4, 8
MS_REMOUNT, MS_BIND, MS_REC, MS_PRIVATE = 32, 4096, 16384, 1 << 18
PR_CAPBSET_DROP = 24
CAP_LAST = 63

CAPS = {"CAP_CHOWN": 0, "CAP_DAC_OVERRIDE": 1, "CAP_FOWNER": 3, "CAP_KILL": 5,
        "CAP_SETGID": 6, "CAP_SETUID": 7, "CAP_SETPCAP": 8,
        "CAP_NET_BIND_SERVICE": 10, "CAP_NET_ADMIN": 12, "CAP_NET_RAW": 13,
        "CAP_SETFCAP": 31, "CAP_SYS_ADMIN": 21}

DECOY_NET = "10.255.0.0/30"
DECOY_ADDR = "10.255.0.2/30"
DECOY_GW = "10.255.0.1"
DECOY_IF = "echo0"
# Stdlib only (it runs on the image's python), so these mirror
# app_runner.IN_APP / app_private_net.IN_ARTIFACTS; a test pins the parity.
IN_RELEASE = "/opt/neo-app/release"  # install-path-ok: mount point inside the app sandbox's namespace, not on the host
IN_ARTIFACTS = "/opt/echo-app/artifacts"  # install-path-ok: in-sandbox path persisted in approved app records' start_command
SCRATCH = "/tmp/.echo-pnet"
# size= (MB) of each declared scratch tmpfs, from ECHO_PNET_SCRATCH_MB. Same
# numbers as org_apps.APP_SCRATCH_* (parity-tested); a missing or junk value
# is today's 256, and the clamp holds even if the unit text was hand-edited.
SCRATCH_DEFAULT_MB = 256
SCRATCH_MIN_MB = 64
SCRATCH_MAX_MB = 4096


def _scratch_mb(raw) -> int:
    try:
        mb = int(str(raw).strip())
    except (TypeError, ValueError):
        return SCRATCH_DEFAULT_MB
    return max(SCRATCH_MIN_MB, min(mb, SCRATCH_MAX_MB))
# The launcher's own; the app's are ECHO_PNET_APP_CAPS.
LAUNCHER_CAPS = ("CAP_SYS_ADMIN", "CAP_SETPCAP", "CAP_NET_ADMIN",
                 "CAP_NET_BIND_SERVICE")
# Stage 0's, in the HOST user namespace — the unit's whole bounding set.
# SYS_ADMIN: the child's unshare(CLONE_NEWUSER) is exempt from the AppArmor
# restriction on unprivileged user namespaces only with it. SETUID/SETGID:
# writing a child's uid_map/gid_map (gid_map without "deny" first needs
# SETGID over the parent namespace). SETFCAP: the kernel refuses a uid_map
# mapping uid 0 written by anyone without it over the parent namespace
# (verify_root_map; EPERM measured) — root in there could
# otherwise set file caps valid for host root. It never reaches the app's
# namespace: stage 1 cuts the bounding set to LAUNCHER_CAPS + declared caps.
# SETPCAP: emptying its own bounding set.
STAGE0_CAPS = ("CAP_SYS_ADMIN", "CAP_SETUID", "CAP_SETGID", "CAP_SETFCAP",
               "CAP_SETPCAP")
# uid/gid 0 inside = kuid/kgid 0. One line, one id: the same map
# PrivateUsers=yes produced, so files, the relay's peer check and the
# credential dir see the same identity as before.
ID_MAP = "0 0 1\n"
FULL_MAP = ["0", "0", "4294967295"]
USERNS_MAX = "/proc/sys/user/max_user_namespaces"

# moby/oci defaults (MaskedPaths / ReadonlyPaths) + /proc/kmsg, which
# systemd's ProtectKernelLogs= would have hidden. The unit has to switch that
# off — and ProtectKernelTunables= and ProtectHostname= — because each puts a
# mount on a FILE inside /proc; in this (child-userns-owned) mntns every
# inherited mount is MNT_LOCKED, and the kernel refuses a fresh proc mount
# while the only proc around has a locked child over a non-empty-dir inode
# (fs/namespace.c mnt_already_visible).
PROC_MASKED = ("/proc/asound", "/proc/acpi", "/proc/interrupts", "/proc/kcore",
               "/proc/keys", "/proc/latency_stats", "/proc/timer_list",
               "/proc/timer_stats", "/proc/sched_debug", "/proc/scsi",
               "/proc/kmsg", "/proc/kallsyms")
PROC_READONLY = ("/proc/bus", "/proc/fs", "/proc/irq", "/proc/sysrq-trigger")
# /proc/sys is read-only EXCEPT /proc/sys/net, whose tables are per network
# namespace — i.e. this app's own netns. Everything else under it is global
# kernel state that kuid 0 could otherwise write without any capability.
PROC_SYS_RW = "/proc/sys/net"

def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)


def _env_req(env, name):
    """Like ``env[name]`` (KeyError when neither spelling is present)."""
    v = _env_get(name, None, env)
    if v is None:
        raise KeyError(name)
    return v



class Refuse(SystemExit):
    def __init__(self, msg: str):
        super().__init__(f"net_launcher: refusing to start: {msg}")


class Config:
    def __init__(self, env):
        self.tun = _env_get("NEO_PNET_TUN", "0", env) == "1"
        self.hosts: dict[str, list[str]] = {}
        for item in (x for x in _env_get("NEO_PNET_HOSTS", "", env).split(";") if x):
            name, _, ips = item.partition("=")
            self.hosts[name] = [i for i in ips.split("|") if i]
        self.endpoints: list[tuple[str, int]] = []
        for item in (x for x in _env_get("NEO_PNET_ENDPOINTS", "", env).split(",") if x):
            ip, _, port = item.rpartition(":")
            self.endpoints.append((ip, int(port)))
        self.local_ips = sorted({ip for ip, _ in self.endpoints})
        self.scratch = [d for d in _env_get("NEO_PNET_SCRATCH", "", env).split(",") if d]
        self.scratch_mb = _scratch_mb(_env_get("NEO_PNET_SCRATCH_MB", None, env))
        self.app_caps = _caps(_env_get("NEO_PNET_APP_CAPS", "", env))
        self.relay_sock = _env_req(env, "NEO_PNET_RELAY_SOCK")
        self.port = int(env["PORT"])
        self.egress_port = int(_env_req(env, "NEO_PNET_EGRESS_PORT"))
        self.command = base64.b64decode(_env_req(env, "NEO_APP_START_COMMAND_B64")).decode()
        if not self.command.strip():
            raise Refuse("incomplete NEO_PNET_* environment")
        for d in self.scratch:
            if not d.startswith(("/opt/", "/srv/", "/var/opt/")) or ".." in d:
                raise Refuse(f"scratch path {d!r} is outside /opt, /srv, /var/opt")


def _caps(s: str) -> list[int]:
    out = []
    for name in (x for x in s.split(",") if x):
        if name not in CAPS:
            raise Refuse(f"unknown capability {name}")
        out.append(CAPS[name])
    return out


# ----------------------------------------------------------------- syscalls --

class Sys:
    """The libc surface, in one place so tests can record the order."""

    def __init__(self):
        self.libc = ctypes.CDLL(None, use_errno=True)

    def _ck(self, rc, what):
        if rc != 0:
            e = ctypes.get_errno()
            raise OSError(e, f"{what}: {os.strerror(e)}")

    def unshare(self, flags):
        self._ck(self.libc.unshare(ctypes.c_int(flags)), "unshare")

    def pipe(self):
        return os.pipe()

    def send1(self, fd):
        os.write(fd, b"x")
        os.close(fd)

    def recv1(self, fd) -> bool:
        """True when the peer sent its byte; False on EOF (the peer died)."""
        try:
            return os.read(fd, 1) == b"x"
        finally:
            os.close(fd)

    def write_id_maps(self, pid: int) -> None:
        # setgroups is deliberately NOT written: its default is "allow", and
        # writing "deny" is exactly what made the app's setgroups() EPERM.
        for f in ("uid_map", "gid_map"):
            with open(f"/proc/{pid}/{f}", "w") as fh:
                fh.write(ID_MAP)

    def limit_userns(self) -> None:
        with open(USERNS_MAX, "w") as fh:
            fh.write("0\n")

    def mount(self, src, target, fstype, flags, data=None):
        enc = lambda v: v.encode() if v is not None else None   # noqa: E731
        self._ck(self.libc.mount(enc(src), enc(target), enc(fstype),
                                 ctypes.c_ulong(flags), enc(data)), f"mount {target}")

    def mnt_flags(self, path) -> int:
        """nosuid/nodev/noexec of the mount `path` is on (ST_* == MS_* here)."""
        return os.statvfs(path).f_flag & (MS_NOSUID | MS_NODEV | MS_NOEXEC)

    def mounts_under(self, top: str) -> list[str]:
        """Mount points at or under `top`, in mount order (mountinfo field 5,
        octal escapes decoded)."""
        out = []
        with open("/proc/self/mountinfo") as f:
            for line in f:
                mp = line.split()[4]
                mp = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), mp)
                if mp == top or mp.startswith(top.rstrip("/") + "/"):
                    out.append(mp)
        return out

    def is_ro(self, path) -> bool:
        return bool(os.statvfs(path).f_flag & os.ST_RDONLY)

    def capbset_keep(self, keep: list[int]):
        last = _cap_last()
        for c in range(last + 1):
            if c not in keep:
                rc = self.libc.prctl(PR_CAPBSET_DROP, ctypes.c_ulong(c), 0, 0, 0)
                if rc != 0 and ctypes.get_errno() != errno.EINVAL:
                    self._ck(rc, f"PR_CAPBSET_DROP {c}")

    def capset(self, keep: list[int]):
        class Hdr(ctypes.Structure):
            _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]

        class Data(ctypes.Structure):
            _fields_ = [("eff", ctypes.c_uint32), ("prm", ctypes.c_uint32),
                        ("inh", ctypes.c_uint32)]
        m = sum(1 << c for c in keep)
        d = (Data * 2)(Data(m & 0xffffffff, m & 0xffffffff, 0),
                       Data(m >> 32, m >> 32, 0))
        self._ck(self.libc.capset(ctypes.byref(Hdr(0x20080522, 0)), d), "capset")

    def fork(self):
        return os.fork()

    def run(self, argv):
        import subprocess
        r = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise OSError(f"{' '.join(argv)}: {r.stderr.strip()}")

    def open_tun(self, name):
        fd = os.open("/dev/net/tun", os.O_RDWR)
        ifr = struct.pack("16sH22x", name.encode(), 0x0001 | 0x1000)  # IFF_TUN|IFF_NO_PI
        import fcntl
        fcntl.ioctl(fd, 0x400454ca, ifr)                               # TUNSETIFF
        return fd


def _cap_last() -> int:
    try:
        return int(open("/proc/sys/kernel/cap_last_cap").read())
    except (OSError, ValueError):
        return 40


def _cap_line(key: str) -> int:
    for line in open("/proc/self/status"):
        if line.startswith(key + ":"):
            return int(line.split()[1], 16)
    return 0


def cap_eff() -> int:
    return _cap_line("CapEff")


def cap_prm() -> int:
    return _cap_line("CapPrm")


# -------------------------------------------------------------------- steps --

def ro_remount(s: Sys, p: str, extra: int = 0) -> None:
    """Make the bind mount at `p` read-only, KEEPING nosuid/nodev/noexec it
    already has. Every mount inherited into this mntns is MNT_LOCKED with its
    flags (MNT_LOCK_NOSUID/NODEV/NOEXEC), and a bind remount that would clear
    a locked flag is EPERM — e.g. /dev/null, bound from systemd's nosuid,
    noexec /dev, remounted with MS_RDONLY alone (found replaying
    setup_proc in a nested user namespace; runc does the same statvfs dance)."""
    s.mount(None, p, None, MS_BIND | MS_REMOUNT | MS_RDONLY | extra | s.mnt_flags(p))


def setup_proc(s: Sys) -> None:
    flags = MS_NOSUID | MS_NODEV | MS_NOEXEC
    try:
        s.mount("proc", "/proc", "proc", flags)
    except OSError as e:
        raise Refuse(f"cannot mount a private /proc ({e}); the inherited one "
                     "shows host processes to kuid 0") from e
    for p in PROC_MASKED:
        if not os.path.exists(p):
            continue
        if os.path.isdir(p):
            s.mount("tmpfs", p, "tmpfs", MS_RDONLY | flags, "size=0,mode=0555")
        else:
            s.mount("/dev/null", p, None, MS_BIND)
            ro_remount(s, p)
    for p in PROC_READONLY:
        if os.path.exists(p):
            s.mount(p, p, None, MS_BIND)
            ro_remount(s, p, flags)
    # net first, then /proc/sys recursively over itself, then remount only the
    # top read-only: the net submount keeps its own (rw) flags.
    s.mount(PROC_SYS_RW, PROC_SYS_RW, None, MS_BIND)
    s.mount("/proc/sys", "/proc/sys", None, MS_BIND | MS_REC)
    ro_remount(s, "/proc/sys", flags)


def setup_sys(s: Sys) -> None:
    """Every mount at or under /sys read-only. The unit's ReadOnlyPaths=/sys
    does NOT reach the app (measured: /sys rw, plus rw debugfs,
    tracefs, configfs, bpf, pstore), and the app is kuid 0, so a root-owned
    0644 sysfs file such as the kernel's hotplug helper path is writable with
    no capability at all. A bind remount is per mount, so each submount is
    done on its own; then each is checked and the run REFUSED if one is still
    writable — never start an app that could write host kernel settings."""
    mps = s.mounts_under("/sys")
    for p in mps:
        try:
            ro_remount(s, p)
        except OSError as e:
            raise Refuse(f"cannot make {p} read-only ({e})") from e
    left = [p for p in (mps or ["/sys"]) if not s.is_ro(p)]
    if left:
        raise Refuse("still writable after remount: " + ", ".join(left))


def _etc_ignore(d: str, names: list[str]) -> list[str]:
    """What the private /etc copy leaves out: the two files we rewrite, and
    anything this namespace's uid 0 cannot read. Image files that are
    root-only on the host (shadow, gshadow, ssl/private, ...) belong to an
    unmapped uid here, so copying them is EACCES and used to kill the
    launcher before the app ever ran. They are left
    out of the copy, never weakened: the app has no business reading them."""
    skip = [n for n in names if d == "/etc" and n in ("hosts", "resolv.conf")]
    for n in names:
        p = os.path.join(d, n)
        if os.path.islink(p):
            continue
        need = os.R_OK | os.X_OK if os.path.isdir(p) else os.R_OK
        if not os.access(p, need):
            skip.append(n)
    return skip


def setup_fs(cfg: Config, s: Sys) -> None:
    os.makedirs(SCRATCH, mode=0o700, exist_ok=True)
    s.mount("tmpfs", SCRATCH, "tmpfs", MS_NOSUID | MS_NODEV, "mode=0700,size=64m")
    etc = f"{SCRATCH}/etc"
    shutil.copytree("/etc", etc, symlinks=True, ignore=_etc_ignore)
    with open(f"{etc}/hosts", "w") as f:
        f.write("127.0.0.1 localhost\n::1 localhost\n")
        for name, ips in sorted(cfg.hosts.items()):
            for ip in ips:
                f.write(f"{ip} {name}\n")
    with open(f"{etc}/resolv.conf", "w") as f:
        f.write("# no resolver until the app's tunnel provides one\n")
    s.mount(etc, "/etc", None, MS_BIND | MS_REC)
    if os.path.isdir("/var/log"):
        s.mount("tmpfs", "/var/log", "tmpfs", MS_NOSUID | MS_NODEV, "mode=0755,size=32m")
    # Writable places the app's client insists on (its hard-coded install
    # path, say). Empty tmpfs, nosuid+nodev; what goes in is the app's job.
    # RAM-backed, EACH path up to cfg.scratch_mb (the org-capped size).
    for d in cfg.scratch:
        s.mount("tmpfs", d, "tmpfs", MS_NOSUID | MS_NODEV,
                f"mode=0755,size={cfg.scratch_mb}m")


def setup_net(cfg: Config, s: Sys) -> int | None:
    s.run(["ip", "link", "set", "lo", "up"])
    if not cfg.tun:
        for ip in cfg.local_ips:
            s.run(["ip", "addr", "add", f"{ip}/32", "dev", "lo"])
        return None
    fd = s.open_tun(DECOY_IF)
    s.run(["ip", "addr", "add", DECOY_ADDR, "dev", DECOY_IF])
    for ip in cfg.local_ips:
        s.run(["ip", "addr", "add", f"{ip}/32", "dev", DECOY_IF])
    s.run(["ip", "link", "set", DECOY_IF, "up"])
    s.run(["ip", "route", "add", "default", "via", DECOY_GW, "dev", DECOY_IF])
    return fd


def bind_listeners(cfg: Config) -> dict:
    out = {"tcp": [], "udp": [], "proxy": None}
    for ip, port in cfg.endpoints:
        t = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        t.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        t.bind((ip, port))
        t.listen(32)
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.bind((ip, port))
        out["tcp"].append(((ip, port), t))
        out["udp"].append(((ip, port), u))
    p = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    p.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    p.bind(("127.0.0.1", cfg.egress_port))
    p.listen(64)
    out["proxy"] = p
    return out


def spawn(s: Sys, argv: list[str], keep_caps: list[int], *, cwd: str = "/",
          env=None) -> int:
    pid = s.fork()
    if pid:
        return pid
    try:                                           # child: never returns
        s.capbset_keep(keep_caps)
        s.capset(keep_caps)
        os.chdir(cwd)
        os.execve(argv[0], argv, env if env is not None else dict(os.environ))
    except BaseException as e:                     # noqa: BLE001
        print(f"net_launcher: exec {argv[0]} failed: {e}", file=sys.stderr)
    os._exit(127)


def child_env() -> dict:
    keep = {k: v for k, v in os.environ.items()
            if not k.startswith(("NEO_PNET_", "ECHO_PNET_"))
            and k not in ("NEO_APP_START_COMMAND_B64", "ECHO_APP_START_COMMAND_B64")}
    keep.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    keep["NEO_APP_ARTIFACTS"] = keep["ECHO_APP_ARTIFACTS"] = IN_ARTIFACTS  # MIRROR(neoenv)
    return keep


# ------------------------------------------------------------------ relaying --

def _relay(cfg: Config, hdr: dict) -> socket.socket:
    u = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    u.connect(cfg.relay_sock)
    u.sendall(json.dumps(hdr).encode() + b"\n")
    if hdr.get("op") == "listen":
        return u
    line = b""
    while not line.endswith(b"\n") and len(line) < 512:
        c = u.recv(1)
        if not c:
            break
        line += c
    if line != b"OK\n":
        u.close()
        raise OSError(f"relay refused {hdr}: {line.decode(errors='replace').strip()}")
    return u


def _pump(a, b):
    try:
        while True:
            d = a.recv(65536)
            if not d:
                break
            b.sendall(d)
    except OSError:
        pass
    finally:
        try:
            b.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _splice(a, b):
    t = threading.Thread(target=_pump, args=(b, a), daemon=True)
    t.start()
    _pump(a, b)
    t.join()
    for x in (a, b):
        try:
            x.close()
        except OSError:
            pass


def _serve_tcp(cfg, srv, hdr):
    while True:
        c, _ = srv.accept()

        def go(c=c):
            try:
                u = _relay(cfg, hdr)
            except OSError as e:
                print(f"net_launcher: {e}", file=sys.stderr)
                c.close()
                return
            _splice(c, u)
        threading.Thread(target=go, daemon=True).start()


def _serve_udp(cfg, srv, ep):
    flows: dict = {}
    lock = threading.Lock()

    def back(src, u):
        try:
            while True:
                h = _recv_exact(u, 2)
                if h is None:
                    break
                d = _recv_exact(u, struct.unpack("!H", h)[0])
                if d is None:
                    break
                srv.sendto(d, src)
        except OSError:
            pass
        finally:
            with lock:
                flows.pop(src, None)
            u.close()

    while True:
        d, src = srv.recvfrom(65535)
        with lock:
            u = flows.get(src)
        if u is None:
            try:
                u = _relay(cfg, {"op": "udp", "ip": ep[0], "port": ep[1]})
            except OSError as e:
                print(f"net_launcher: {e}", file=sys.stderr)
                continue
            with lock:
                flows[src] = u
            threading.Thread(target=back, args=(src, u), daemon=True).start()
        try:
            u.sendall(struct.pack("!H", len(d)) + d)
        except OSError:
            with lock:
                flows.pop(src, None)


def _recv_exact(s, n):
    buf = b""
    while len(buf) < n:
        c = s.recv(n - len(buf))
        if not c:
            return None
        buf += c
    return buf


def _ingress_slot(cfg):
    """Park one slot at the relay; on b"G" connect to the app and splice."""
    backoff = 0.5
    while True:
        try:
            u = _relay(cfg, {"op": "listen"})
            g = u.recv(1)
        except OSError:
            time.sleep(backoff)
            backoff = min(backoff * 2, 10)
            continue
        backoff = 0.5
        if g != b"G":
            u.close()
            continue
        threading.Thread(target=_ingress_one, args=(cfg, u), daemon=True).start()


def _ingress_one(cfg, u):
    try:
        a = socket.create_connection(("127.0.0.1", cfg.port), timeout=10)
        a.settimeout(None)
    except OSError:
        u.close()
        return
    _splice(u, a)


INGRESS_SLOTS = 4


def start_forwarders(cfg: Config, ls: dict, tun_fd: int | None) -> None:
    if tun_fd is not None:
        def drain():
            while True:
                try:
                    os.read(tun_fd, 65536)         # the decoy uplink: drop
                except OSError:
                    time.sleep(1)
        threading.Thread(target=drain, daemon=True).start()
    for ep, t in ls["tcp"]:
        threading.Thread(target=_serve_tcp,
                         args=(cfg, t, {"op": "tcp", "ip": ep[0], "port": ep[1]}),
                         daemon=True).start()
    for ep, u in ls["udp"]:
        threading.Thread(target=_serve_udp, args=(cfg, u, ep), daemon=True).start()
    threading.Thread(target=_serve_tcp, args=(cfg, ls["proxy"], {"op": "proxy"}),
                     daemon=True).start()
    for _ in range(INGRESS_SLOTS):
        threading.Thread(target=_ingress_slot, args=(cfg,), daemon=True).start()


# --------------------------------------------------------------------- main --

def init(cfg: Config, s: Sys) -> int:
    """pid 1 of the new pid namespace. Returns an exit code."""
    s.mount(None, "/", None, MS_REC | MS_PRIVATE)
    setup_proc(s)
    setup_sys(s)
    setup_fs(cfg, s)
    tun = setup_net(cfg, s)
    ls = bind_listeners(cfg)
    app = spawn(s, ["/bin/sh", "-c", f"exec {cfg.command}"], cfg.app_caps,
                cwd=IN_RELEASE, env=child_env())
    # pid 1 keeps nothing — and drops BEFORE any thread exists, because
    # capability sets are per-thread and a thread started earlier keeps them.
    s.capbset_keep([])
    s.capset([])
    start_forwarders(cfg, ls, tun)
    return supervise({app: "app"})


def supervise(named: dict, *, wait=os.wait, kill=os.kill) -> int:
    while True:
        try:
            pid, status = wait()
        except ChildProcessError:
            return 1
        if pid in named:
            code = os.waitstatus_to_exitcode(status)
            print(f"net_launcher: {named[pid]} exited ({code}); stopping the unit",
                  file=sys.stderr)
            try:
                kill(-1, signal.SIGTERM)           # everything in this pid ns
            except OSError:
                pass
            return 1 if code == 0 else (code if 0 < code < 256 else 1)


def _read(path: str) -> str:
    try:
        return open(path).read()
    except OSError as e:
        raise Refuse(f"cannot read {path}: {e}")


def preflight_stage0() -> None:
    """Stage 0, before the fork: the host-side half of the invariant."""
    if os.getuid() != 0:
        raise Refuse("not uid 0 — the unit must be User=root")
    eff = cap_eff()
    missing = [n for n in STAGE0_CAPS if not eff & (1 << CAPS[n])]
    if missing:
        raise Refuse("stage 0 lacks " + ", ".join(missing) + " — the unit "
                     "must list the stage-0 set in CapabilityBoundingSet= AND "
                     "AmbientCapabilities=")
    # Under PrivateUsers=yes this reads "deny", and a namespace made below
    # would inherit it: the app's setgroups() would be EPERM again.
    if _read("/proc/self/setgroups").strip() != "allow":
        raise Refuse("setgroups is denied here (PrivateUsers=yes back in the "
                     "unit?) — a nested user namespace would inherit it")


def preflight(cfg: Config) -> None:
    """Stage 1: nothing touches a namespace or the network unless we are uid
    0 in the user namespace stage 0 made — never with init-userns caps."""
    if os.getuid() != 0:
        raise Refuse("not uid 0 in the app's user namespace")
    if not cap_eff() & (1 << CAPS["CAP_SYS_ADMIN"]):
        raise Refuse("no CAP_SYS_ADMIN in this user namespace")
    uid_map = _read("/proc/self/uid_map").split()
    # The init user namespace maps the whole range ("0 0 4294967295"). Seeing
    # that means stage 0's namespace was never entered and every cap here is
    # a HOST cap.
    if uid_map[:3] == FULL_MAP:
        raise Refuse("running in the init user namespace — stage 0's user "
                     "namespace is missing; refusing to touch the network "
                     "with host caps")
    gid_map = _read("/proc/self/gid_map").split()
    if uid_map != ID_MAP.split() or gid_map != ID_MAP.split():
        raise Refuse(f"unexpected id map uid={uid_map} gid={gid_map}; stage 0 "
                     f"writes exactly {ID_MAP.strip()!r}")
    if _read("/proc/self/setgroups").strip() != "allow":
        raise Refuse("setgroups is denied in the app's user namespace — the "
                     "app could not switch groups")
    # A declared cap that never reached our permitted set cannot be handed to
    # the app (capset EPERM deep in the spawn, after the network is up). Say
    # which, here, before touching anything.
    prm = cap_prm()
    missing = [n for n, b in CAPS.items() if b in cfg.app_caps and not prm & (1 << b)]
    if missing:
        raise Refuse("declared app caps missing from the launcher's permitted set: "
                     + ", ".join(missing))


def stage1(cfg: Config, s: Sys) -> int:
    """Inside stage 0's user namespace: the pre-existing launcher flow."""
    s.capbset_keep(sorted({CAPS[n] for n in LAUNCHER_CAPS} | set(cfg.app_caps)))
    try:
        s.limit_userns()
    except OSError as e:
        raise Refuse(f"cannot forbid nested user namespaces ({e})") from e
    preflight(cfg)
    s.unshare(CLONE_NEWNS | CLONE_NEWNET | CLONE_NEWPID | CLONE_NEWUTS)
    pid = s.fork()
    if pid == 0:
        try:
            os._exit(init(cfg, s))
        except SystemExit as e:
            print(e, file=sys.stderr)
            os._exit(78)
        except BaseException as e:                 # noqa: BLE001
            print(f"net_launcher: {type(e).__name__}: {e}", file=sys.stderr)
            os._exit(1)
    s.capbset_keep([])
    s.capset([])
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda n, f: os.kill(pid, signal.SIGKILL))
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status) or 0


def _child(cfg: Config, s: Sys, ready_w: int, go_r: int) -> None:
    """Stage 0's child. Never returns. Its first act is leaving the host
    user namespace; until stage 0 has written its maps AND dropped its own
    caps, it does nothing else."""
    try:
        s.unshare(CLONE_NEWUSER)
        s.send1(ready_w)
        if not s.recv1(go_r):
            raise Refuse("stage 0 went away before releasing the app namespace")
        code = stage1(cfg, s)
    except SystemExit as e:
        print(e, file=sys.stderr)
        code = 78
    except BaseException as e:                     # noqa: BLE001
        print(f"net_launcher: {type(e).__name__}: {e}", file=sys.stderr)
        code = 1
    os._exit(code)


# systemd starts this file as root, from a unit an older version may have left.
# So it says no by itself; app_service, which writes the units, says no too.
PRIVATE_NETWORK_APPS = False


def main(env=None, s: Sys | None = None) -> int:
    if not PRIVATE_NETWORK_APPS:
        raise Refuse("Private-network apps come in the next update; this version starts none")
    cfg = Config(env if env is not None else os.environ)
    preflight_stage0()
    s = s or Sys()
    ready_r, ready_w = s.pipe()
    go_r, go_w = s.pipe()
    pid = s.fork()
    if pid == 0:
        os.close(ready_r)
        os.close(go_w)
        _child(cfg, s, ready_w, go_r)
    os.close(ready_w)
    os.close(go_r)
    try:
        if not s.recv1(ready_r):
            raise Refuse("the child could not create the app's user namespace")
        s.write_id_maps(pid)
    except BaseException:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        raise
    # Every host cap goes BEFORE the child may touch anything: from the
    # moment it runs app setup, nothing in this unit holds a host cap.
    s.capbset_keep([])
    s.capset([])
    s.send1(go_w)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda n, f: os.kill(pid, signal.SIGTERM))
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status) or 0


if __name__ == "__main__":                     # pragma: no cover
    sys.exit(main())
