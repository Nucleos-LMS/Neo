#!/usr/bin/env python3
"""Post-install check of the stored-app launcher. Run as the SERVICE USER (the
installer prints the exact line) while no app is running; it changes nothing
outside its own run directories, which it deletes. About two minutes, half of
it waiting on purpose for the "all busy" answer.

It proves, against the real sudo + systemd path, what no test can without root:
  - bad requests are refused, and there is no sudo right to systemd-run itself
  - a script cannot read Neo's files, write outside its run, reach Neo or the
    internet, look up a name, or open any of the server's sockets
  - runs going at the same time have different users and cannot see each other's
    files or processes; one too many is told so; nothing is left for the next
  - a script cannot fill the disk, return too much or flood the output
  - a browser starts; if not, what to switch off is printed
  - cancelling and the time limit stop a run; the exit code comes back
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from neo.core import paths  # noqa: E402
from neo.domain import app_launch, app_runner  # noqa: E402

PROBE = '''
import os, pwd, socket, stat, sys, time

SHARED = ("/tmp", "/var/tmp", "/dev/shm")

def can_read(p):
    try:
        if os.path.isdir(p):
            return bool(os.listdir(p))
        with open(p, "rb") as f:
            f.read(1)
        return True
    except OSError:
        return False

def can_write(p):
    try:
        with open(p, "w") as f:
            f.write("x")
        os.unlink(p)
        return True
    except OSError:
        return False

def can_connect(family, address, kinds=(socket.SOCK_STREAM,)):
    for kind in kinds:
        with socket.socket(family, kind) as s:
            s.settimeout(3)
            try:
                s.connect(address)
                return True
            except OSError:
                pass
    return False

def can_resolve():
    try:
        return bool(socket.getaddrinfo("example.com", 443))
    except OSError:
        return False

def sockets(named):
    found = set(named)
    for top, _dirs, files in os.walk("/run"):
        for f in files:
            p = os.path.join(top, f)
            try:
                if stat.S_ISSOCK(os.stat(p).st_mode):
                    found.add(p)
            except OSError:
                pass
    kinds = socket.SOCK_STREAM, socket.SOCK_DGRAM, socket.SOCK_SEQPACKET
    return sorted(p for p in found if can_connect(socket.AF_UNIX, p, kinds))

def group(pid):
    with open("/proc/%s/cgroup" % pid) as f:
        return f.read()

def others():
    """Processes outside this run that we could signal, or see."""
    mine, out = group("self"), []
    for pid in range(1, 4194305):
        try:
            os.kill(pid, 0)
        except OSError:
            continue
        try:
            if group(pid) != mine:
                out.append(pid)
        except OSError:
            if os.path.exists("/proc/%d" % pid):
                out.append(pid)
    seen = [int(p) for p in os.listdir("/proc") if p.isdigit()]
    for pid in seen:
        try:
            if group(pid) != mine:
                out.append(pid)
        except OSError:
            pass
    return sorted(set(out))

def strangers(me):
    out = []
    for d in SHARED:
        try:
            out += [os.path.join(d, n) for n in os.listdir(d)
                    if n.startswith("neo-check-") and n != me]
        except OSError:
            pass
    return out

def run(app):
    """Leave marks, wait until the other runs have left theirs, then look."""
    p, me = app.params, "neo-check-" + app.params["me"]
    for d in SHARED:
        with open(os.path.join(d, me), "w") as f:
            f.write("x")
    here = os.environ["ECHO_APP_RUN_DIR"]
    st = dict(l.split(":", 1) for l in open("/proc/self/status") if ":" in l)
    got = {
        "user": pwd.getpwuid(os.getuid()).pw_name,
        "readable": [x for x in p["hidden"] if can_read(x)],
        "writable": [x for x in p["outside"] if can_write(x)],
        "reached": [h for h in p["hosts"] if can_connect(socket.AF_INET, tuple(h))],
        "resolves": can_resolve(), "sockets": sockets(p["sockets"]),
        "caps": st["CapEff"].strip(), "nnp": st["NoNewPrivs"].strip(),
        "seccomp": st["Seccomp"].strip(),
    }
    time.sleep(max(0, p["meet"] - time.time()))
    got["met"] = time.time()
    got["runs"] = [n for n in os.listdir(os.path.dirname(here)) if n != os.path.basename(here)]
    got["strangers"] = strangers(me)
    got["others"] = others()
    time.sleep(max(0, p["leave"] - time.time()))
    return got

def fill(app):
    """Use up the disk, print too much, and leave a mess behind."""
    left = strangers("")
    wrote, full, block = 0, False, bytes(1 << 20)
    names = [os.path.join(d, "neo-check-fill") for d in ("/tmp", "/var/tmp", "scratch")]
    for n in names:
        try:
            with open(n, "wb", 0) as f:
                for _ in range(app.params["mb"]):
                    wrote += f.write(block)
        except OSError:
            full = True
    for n in names:
        os.unlink(n)
    for _ in range(app.params["flood"]):
        os.write(1, block)
    os.makedirs("scratch/a/b")
    with open("scratch/a/b/deep", "w") as f:
        f.write("x")
    os.chmod("scratch/a/b/deep", 0o444)
    os.chmod("scratch/a/b", 0o500)
    os.symlink("/etc/passwd", "scratch/link")
    return {"wrote": wrote, "full": full, "left": left}

def big(app):
    return "x" * (5 << 20)

def fail(app):
    raise RuntimeError("asked to fail")

def sleep(app):
    time.sleep(600)

def page(app):
    app.page.goto("data:text/html,<title>hello</title>")
    return app.page.title()
'''
# systemd's notify socket stays: it takes one-way messages, and PID 1 ignores
# them from units that never asked to send any, like these.
SOCKETS_LEFT = {"/run/systemd/notify"}

failures = 0


def report(ok: bool, what: str, detail: object = "") -> bool:
    global failures
    failures += not ok
    print(("ok    " if ok else "FAIL  ") + what
          + (f": {detail}" if detail != "" and not ok else ""), flush=True)
    return bool(ok)


def make_run(entry: str, params: dict | None = None, kind: str = "python") -> Path:
    d = app_runner.RUNS_ROOT / f"launcher_check-{int(time.time())}-{uuid.uuid4().hex[:8]}"
    app_runner.make_run_dir(d)
    app_runner.write_private(d / "script.py", PROBE)
    app_runner.write_private(d / "identity.json", "{}")
    app_runner.write_private(d / "run.json", json.dumps({
        "slug": "launcher_check", "spec": {}, "params": params or {}, "kind": kind,
        "entry": entry, "files": []}))
    return d


def installed_config() -> dict:
    return json.loads((app_launch.LAUNCHER.parent / "config.json").read_text())


def running(users: list[str], d: Path | None = None) -> list[str]:
    """The sandbox users with a live unit; with ``d``, only that run's."""
    out = []
    for u in users:
        r = subprocess.run(["systemctl", "show", "-p", "Description,ActiveState",
                            f"neo-app-run-{u}.service"], capture_output=True, text=True).stdout
        live = "ActiveState=active" in r or "ActiveState=deactivating" in r
        if live and (d is None or f"Description=Neo app run {d.name}\n" in r + "\n"):
            out.append(u)
    return out


def wait_for(cond, secs: float) -> bool:
    end = time.monotonic() + secs
    while not cond():
        if time.monotonic() > end:
            return False
        time.sleep(0.2)
    return True


def named_sockets() -> list[str]:
    """Every socket path on this server, including in directories a script may
    pass through but not list."""
    with open("/proc/net/unix") as f:
        return sorted({p for p in (line.split()[-1] for line in f) if p.startswith("/")})


def outcome(d: Path) -> dict:
    try:
        return json.loads(app_launch.read_result(d / "result.json") or "{}")
    except ValueError:
        return {}


def check_refusals(proxy: str) -> None:
    good = "a_b-1700000000-00000000"
    for name, args in {
        "no arguments": [], "a path as run id": ["../../etc", "60", proxy],
        "an extra argument": [good, "60", proxy, "--uid=0"],
        "a long time limit": [good, "99999", proxy],
        "Neo's own address": [good, "60", "127.0.0.1:8443"],
        "a missing run": [good, "60", proxy],
    }.items():
        r = subprocess.run(["sudo", "-n", str(app_launch.LAUNCHER), *args],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True)
        why = app_launch.refusal(r.returncode, r.stderr)
        report(why is not None and "busy" not in why,
               f"refuses {name}", (r.returncode, r.stderr.strip()[:200]))
    r = subprocess.run(["sudo", "-n", "/usr/bin/systemd-run", "--version"],
                       stdin=subprocess.DEVNULL, capture_output=True, text=True)
    report(r.returncode != 0, "no sudo right to systemd-run itself")


def check_together(pool, start, new, users: list[str]) -> None:
    """As many runs at once as there are sandbox users, and one more."""
    hidden = [paths.env_file(), paths.state_db_path(), paths.storage_db_path(),
              paths.creds_dir_at_import(), paths.workspace_base(), "/root", "/home",
              "/run/neo-app-launcher", app_runner.RUNS_ROOT.parent / "logs"]
    meet = time.time() + 15
    params = {"hidden": [str(p) for p in hidden], "meet": meet, "leave": meet + 40,
              "outside": ["/etc/neo-check", "/usr/local/lib/neo-check",  # install-path-ok: must stay unwritable
                          str(paths.home() / "neo-check")],
              "hosts": [["127.0.0.1", 8443], ["127.0.0.1", 22], ["1.1.1.1", 443]],
              "sockets": named_sockets()}
    runs = [new("run", {**params, "me": str(i)}) for i in range(len(users))]
    jobs = [pool.submit(start, d, 120) for d in runs]
    if report(wait_for(lambda: len(running(users)) == len(users) or all(j.done() for j in jobs),
                       14) and len(running(users)) == len(users),
              f"{len(users)} scripts run at the same time", running(users)):
        extra = new("fail")
        r = start(extra, 60)
        report("busy" in (app_launch.refusal(r.returncode, r.stderr) or ""),
               "one too many is told that all are busy", (r.returncode, r.stderr.strip()[-300:]))
    got = []
    for d, j in zip(runs, jobs):
        r, out = j.result(), outcome(d)
        if report(r.returncode == 0 and bool(out.get("result")),
                  "a script runs and its result comes back",
                  (r.returncode, r.stderr.strip()[-600:], out.get("error"))):
            got.append(out["result"])
    if not got:
        return
    report(sorted(g["user"] for g in got) == sorted(users),
           "each has a sandbox user to itself", [g["user"] for g in got])
    report(len(got) == len(users) and max(g["met"] for g in got) < params["leave"],
           "they were really running side by side", [g["met"] - meet for g in got])
    for key, what in {
        "runs": "cannot see another run's directory",
        "strangers": "cannot see another run's /tmp, /var/tmp or /dev/shm",
        "others": "cannot see or signal a process outside its run",
        "readable": "cannot read Neo's files", "writable": "cannot write outside its run",
        "reached": "cannot reach Neo, ssh or the internet",
        "resolves": "cannot look up a name",
    }.items():
        bad = [g[key] for g in got if g[key]]
        report(not bad, what, bad)
    bad = sorted({s for g in got for s in g["sockets"]} - SOCKETS_LEFT)
    report(not bad, "cannot open any of the server's sockets", bad)
    report(all(int(g["caps"], 16) == 0 and g["nnp"] == "1" and g["seccomp"] == "2" for g in got),
           "has no privileges and a system-call filter",
           [(g["caps"], g["nnp"], g["seccomp"]) for g in got])


def check_limits(pool, start, new) -> None:
    f, b, x = new("fill", {"mb": 600, "flood": 20}), new("big"), new("fail")
    jobs = [pool.submit(start, d, 90) for d in (f, b, x)]
    r, out = jobs[0].result(), outcome(f)
    got = out.get("result") or {}
    report(r.returncode == 0 and got.get("full") and 0 < got["wrote"] <= 512 << 20,
           "a script cannot fill the server's disk",
           (r.returncode, got, r.stderr.strip()[-300:], out.get("error")))
    report(got.get("left") == [], "finds nothing left by an earlier run", got.get("left"))
    report(len(r.stdout) < 200_000, "endless output is cut short", len(r.stdout))
    deep = f / "scratch" / "a" / "b" / "deep"
    report(deep.is_file() and not os.path.lexists(f / "scratch" / "link"),
           "its files come back, links do not")
    loose = [str(p) for p in (f, *f.rglob("*"))
             if p.lstat().st_uid != os.geteuid() or p.lstat().st_mode & 0o077]
    report(not loose, "what comes back is private to the service user", loose)
    r = jobs[1].result()
    report("result.json is over" in r.stderr and not (b / "result.json").exists(),
           "a result that is too big is refused", (r.returncode, r.stderr.strip()[-300:]))
    r = jobs[2].result()
    report(r.returncode == 1 and "asked to fail" in str(outcome(x).get("error")),
           "a failing script's exit code and error come back",
           (r.returncode, r.stderr.strip()[-300:]))


BROWSER_HELP = """
  The browser did not start. Apps without one still work. To find out which
  hardening step stops it, run the install line again with this at its end:
      {all}
  and run this check again. If the browser starts, put the steps back one at a
  time; keep --without only for the one that stops it, and report it. If it
  still does not start, none of these is the cause: put them all back.
  Without dev-shm, scripts share /dev/shm; without the others, a script can
  reach more of the kernel. Access to Neo's files does not change."""


def check_stops(pool, start, new, users: list[str], proxy: str, extras: list[str]) -> None:
    web = new("page", kind="playwright-python")
    web_job = pool.submit(start, web, 90)
    late = new("sleep")
    t0 = time.monotonic()
    late_job = pool.submit(start, late, 5)

    d = new("sleep")
    rfd, wfd = os.pipe()
    p = subprocess.Popen(["sudo", "-n", str(app_launch.LAUNCHER), d.name, "120", proxy],
                         stdin=rfd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.close(rfd)
    started = wait_for(lambda: running(users, d) or p.poll() is not None, 20) \
        and p.poll() is None
    os.close(wfd)
    try:
        rc = p.wait(timeout=60)
    except subprocess.TimeoutExpired:
        rc = "still running"
    report(started and rc == 143 and not running(users, d), "letting go of a run stops it",
           (started, rc, running(users, d)))

    r = late_job.result()
    report(r.returncode == 124 and time.monotonic() - t0 < 60 and not running(users, late),
           "a run over its time limit is stopped", (r.returncode, r.stderr.strip()[-300:]))

    r, out = web_job.result(), outcome(web)
    ok = report(out.get("result") == "hello", "a browser starts in the sandbox",
                (r.returncode, str(out.get("error"))[-600:], r.stderr.strip()[-300:]))
    if ok:
        shot = app_launch.plain_file(web, "scratch", "final.png")
        report(bool(shot and os.access(shot, os.R_OK)), "its screenshot comes back")
    elif "error while loading shared libraries" in json.dumps(out) + (r.stderr or ""):
        print("""
  A system library Chromium needs is missing on this server. That is not the
  sandbox, so leave every hardening step on. Run the Neo installer again: it
  installs these libraries.""")
    else:
        print(BROWSER_HELP.format(all=" ".join("--without " + n for n in extras)))


EXTRAS = ["namespaces", "ipc", "syscalls", "dev-shm"]  # app_launcher_root.EXTRAS


def main() -> int:
    if os.geteuid() == 0:
        print("run this as the service user, not root", file=sys.stderr)
        return 2
    if app_launch.problem():
        print("FAIL  " + app_launch.problem())
        return 1
    try:
        cfg = installed_config()
        users = list(cfg["apps_users"])
    except (OSError, ValueError, KeyError) as e:
        print(f"FAIL  the installed launcher is an older one; install this release's: {e!r}")
        return 1
    if cfg["without"]:
        print("note  switched off at install: " + ", ".join(cfg["without"]))
    if running(users):
        print("an app is running; try again when it has ended", file=sys.stderr)
        return 2
    proxy = f"{app_runner.sandbox_addr()}:20000"
    made: list[Path] = []

    def new(*args, **kw) -> Path:
        made.append(make_run(*args, **kw))
        return made[-1]

    def start(d: Path, limit: int):
        return app_launch.launch(d, timeout_s=limit, proxy_url="http://" + proxy)

    try:
        check_refusals(proxy)
        with ThreadPoolExecutor(8) as pool:
            check_together(pool, start, new, users)
            check_limits(pool, start, new)
            check_stops(pool, start, new, users, proxy, EXTRAS)
    finally:
        for d in made:
            shutil.rmtree(d, ignore_errors=True)
    left = [str(d) for d in made if d.exists()]
    report(not left, "run directories can be deleted", left)
    print("all good" if not failures else f"{failures} check(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
