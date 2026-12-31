"""Detach jobs: per-job memory ceiling + orphan reaping.

Prod OOM: a detached worker's vitest runs
exited early and left their forked workers running; retries stacked new pools
on the orphans until the box ran out of memory. tools/detach.py now supervises
every job command: a /proc RSS watchdog kills the whole tree past the cap, and
everything the command leaves behind is reaped when it exits.

Each case runs the guard in its OWN python process (the guard makes its
process a child subreaper, which must not leak into pytest).

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import importlib.util
import json
import os
import platform
import re
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DETACH = ROOT / "tools" / "detach.py"


def _detach():
    spec = importlib.util.spec_from_file_location("detach_memcap_under_test", DETACH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DRIVER = textwrap.dedent("""
    import importlib.util, json, sys, time
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("d", sys.argv[1])
    d = importlib.util.module_from_spec(spec); spec.loader.exec_module(d)
    jd, cap, child = Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
    extra = {"tasks_max": int(sys.argv[5])} if len(sys.argv) > 5 else {}
    if len(sys.argv) > 6:
        extra["total_max"] = int(sys.argv[6])
    g = d.JobGuard(jd, cap, source="test", interval=0.2, scope=False, **extra)
    t = time.time()
    rc = d._call([sys.executable, child], str(jd), {"PATH": "/usr/bin:/bin"}, g)
    print("RESULT " + json.dumps({"rc": rc, "killed": g.killed_for,
                                  "reaped": g.reaped, "secs": time.time() - t}))
""")

# Forks a grandchild that escapes the process group (setsid) and sleeps, then
# the child exits at once: exactly an orphaned vitest fork.
ORPHANER = textwrap.dedent("""
    import os, sys, time
    pid = os.fork()
    if pid == 0:
        # Let go of the captured pipe so a missed reap fails fast, not on timeout.
        n = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(n, fd)
        os.setsid()
        if os.fork() == 0:
            time.sleep(300); os._exit(0)
        time.sleep(300); os._exit(0)
    time.sleep(0.5)
    kids = [l.split()[0] for l in open("/proc/%d/task/%d/children" % (pid, pid)).read().split()]
    open("pids", "w").write(" ".join([str(pid)] + kids))
    sys.exit(3)
""")

# Allocates (and touches) well past a tiny cap, then idles.
HOG = textwrap.dedent("""
    import time
    blob = bytearray(200 * 1024 * 1024)
    for i in range(0, len(blob), 4096):
        blob[i] = 1
    open("allocated", "w").write("yes")
    time.sleep(%d)
""")


def _run(tmp_path, cap, child_src, *extra, driver=DRIVER):
    jd = tmp_path / "job"
    jd.mkdir()
    child = tmp_path / "child.py"
    child.write_text(child_src)
    drv = tmp_path / "driver.py"
    drv.write_text(driver)
    p = subprocess.run([sys.executable, str(drv), str(DETACH), str(jd), str(cap), str(child),
                        *map(str, extra)],
                       capture_output=True, text=True, timeout=120)
    line = [l for l in p.stdout.splitlines() if l.startswith("RESULT ")]
    assert line, p.stdout + p.stderr
    return json.loads(line[-1][7:]), p.stdout, jd


def _alive(pid: int) -> bool:
    try:
        st = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    return st != "Z"


def test_orphans_the_command_leaves_are_reaped_at_exit(tmp_path):
    res, out, jd = _run(tmp_path, 0, ORPHANER)
    pids = [int(p) for p in (jd / "pids").read_text().split()]
    try:
        assert res["rc"] == 3            # the command's own exit code survives
        assert len(pids) == 2
        dead = [p for p in pids if not _alive(p)]
        assert dead == pids, f"orphans still alive: {set(pids) - set(dead)}"
        assert res["reaped"] == 2
        assert "reaped 2 leftover process(es)" in out
    finally:
        for p in pids:
            try:
                os.kill(p, 9)
            except OSError:
                pass


def test_a_tree_past_the_memory_cap_is_killed(tmp_path):
    res, out, jd = _run(tmp_path, 50 * 1024 * 1024, HOG % 60)
    assert res["killed"] and res["killed"].startswith("memory cap"), out
    assert res["rc"] == 137
    assert res["secs"] < 30, "the hog was flagged but not actually killed"
    assert (jd / "killed").read_text().startswith("memory cap")
    assert "killed: memory cap" in out


def test_cap_off_lets_the_same_job_finish(tmp_path):
    res, out, jd = _run(tmp_path, 0, HOG % 2)
    assert res["killed"] is None and res["rc"] == 0, out
    assert (jd / "allocated").exists()
    assert not (jd / "killed").exists()


# Zombies the job's own live process never waits for: the guard cannot collect
# those, so they must not count.
HELD_ZOMBIES = textwrap.dedent("""
    import os, sys, time
    for _ in range(40):
        if os.fork() == 0:
            os._exit(0)
    for _ in range(3):
        if os.fork() == 0:
            time.sleep(1.5); os._exit(0)
    time.sleep(1.5)
    sys.exit(5)
""")


def test_zombies_do_not_count_toward_the_process_cap(tmp_path):
    """A long browser suite was killed at "1030 processes", nearly all of them
    finished browser children nobody had waited for."""
    res, out, jd = _run(tmp_path, 0, HELD_ZOMBIES, 10)
    assert res["killed"] is None, out
    assert res["rc"] == 5
    assert not (jd / "killed").exists()


def test_finished_processes_have_a_second_higher_cap(tmp_path):
    """They still hold process ids that every job on the server shares, so a
    job that only ever leaves finished ones must stop somewhere."""
    # never collected, few live: only the total can stop it
    src = HELD_ZOMBIES.replace("time.sleep(1.5)", "time.sleep(60)")
    res, out, jd = _run(tmp_path, 0, src, 10, 30)
    assert res["rc"] == 137 and res["secs"] < 30, out
    m = re.fullmatch(r"process cap \((\d+) processes, finished ones included > 30\)",
                     res["killed"] or "")
    assert m, res["killed"]
    assert 30 < int(m.group(1)) <= 44    # 40 finished, 3 live, the job itself
    assert (jd / "killed").read_text().strip() == res["killed"]


def test_the_total_cap_is_far_above_the_live_one():
    d = _detach()
    g = d.JobGuard(None, 0)
    assert (g.tasks_max, g.total_max) == (d.TASKS_MAX, d.TOTAL_MAX)
    # room for the long browser suites that leave ~1,000, and for several jobs
    # at the ceiling inside the ~38,000 the server shares between them
    assert 4 * d.TASKS_MAX <= d.TOTAL_MAX <= 38_000 // 4


# 40 finished children nobody waits for, then 15 live processes that each left
# the job's session and lost their parent.
LIVE_PAST_CAP = textwrap.dedent("""
    import os, time
    for _ in range(40):
        if os.fork() == 0:
            os._exit(0)
    for _ in range(15):
        pid = os.fork()
        if pid == 0:
            os.setsid()
            if os.fork() == 0:
                time.sleep(60)
            os._exit(0)
        os.waitpid(pid, 0)
    open("ready", "w").write("yes")
    time.sleep(60)
""")


def test_live_processes_past_the_cap_are_killed_and_counted(tmp_path):
    res, out, jd = _run(tmp_path, 0, LIVE_PAST_CAP, 10)
    assert res["rc"] == 137, out
    assert res["secs"] < 30
    m = re.fullmatch(r"process cap \((\d+) live processes > 10\)", res["killed"] or "")
    assert m, res["killed"]
    assert 10 < int(m.group(1)) <= 17    # never the 40 zombies (17: one caught mid-fork)
    assert (jd / "killed").read_text().strip() == res["killed"]


def test_a_process_whose_main_thread_ended_still_counts(tmp_path):
    """It reads "Z" in /proc too, so skipping every "Z" would let it hide."""
    if platform.machine() != "x86_64":
        pytest.skip("uses the x86_64 number of the exit syscall")
    src = textwrap.dedent("""
        import ctypes, os, threading, time
        libc = ctypes.CDLL(None)
        for _ in range(15):
            if os.fork() == 0:
                threading.Thread(target=time.sleep, args=(60,)).start()
                libc.syscall(60, 0)      # ends the main thread only
        time.sleep(60)
    """)
    res, out, jd = _run(tmp_path, 0, src, 10)
    assert res["rc"] == 137 and res["secs"] < 30, out
    assert "live processes > 10" in (res["killed"] or ""), out


# Leaves 40 finished orphans, then reports how many are still zombies of the
# runner (its parent) while the job is running.
DEAD_ORPHANS = textwrap.dedent("""
    import os, sys, time
    def zombies(ppid):
        n = 0
        for p in filter(str.isdigit, os.listdir("/proc")):
            try:
                st = open("/proc/%s/stat" % p).read().rsplit(")", 1)[1].split()
            except OSError:
                continue
            n += st[0] == "Z" and int(st[1]) == ppid
        return n
    for _ in range(40):
        pid = os.fork()
        if pid == 0:
            if os.fork() == 0:
                time.sleep(0.05)
            os._exit(0)
        os.waitpid(pid, 0)
    end = time.time() + 15
    time.sleep(0.5)
    while zombies(os.getppid()) and time.time() < end:
        time.sleep(0.1)
    open("left", "w").write(str(zombies(os.getppid())))
    sys.exit(6)
""")


def test_dead_orphans_are_collected_while_the_job_runs(tmp_path):
    """They hold process ids, which every job on the server shares."""
    res, out, jd = _run(tmp_path, 0, DEAD_ORPHANS, 1000)
    assert (jd / "left").read_text() == "0"
    assert res["rc"] == 6 and res["killed"] is None, out


# The runner's other threads start subprocesses of their own. Theirs are dead
# and unwaited across many ticks here, next to an orphan that must be collected.
OWN_CHILDREN = DRIVER.replace("t = time.time()\n", textwrap.dedent("""\
    import subprocess, threading
    t, own = time.time(), []
    def mine():
        time.sleep(0.5)
        ps = [subprocess.Popen(["sh", "-c", "exit %d" % (20 + i)], start_new_session=bool(i % 2))
              for i in range(6)]
        time.sleep(1.5)
        own.extend(p.wait() for p in ps)
    th = threading.Thread(target=mine); th.start()
""")).replace('"reaped"', '"own": (th.join(), own)[1], "reaped"')


def test_collecting_never_takes_the_status_of_the_runners_own_children(tmp_path):
    src = DEAD_ORPHANS.replace("sys.exit(6)", "time.sleep(2.5); sys.exit(6)")
    res, out, jd = _run(tmp_path, 0, src, 1000, driver=OWN_CHILDREN)
    # A stolen status reads 0: subprocess cannot tell it from success.
    assert res["own"] == [20, 21, 22, 23, 24, 25], out
    assert res["rc"] == 6, out


def test_parse_mem_and_job_cap_sources():
    d = _detach()
    assert d.parse_mem("6G") == 6 << 30
    assert d.parse_mem("512m") == 512 << 20
    assert d.parse_mem("1048576") == 1 << 20
    for off in ("0", "off", "OFF", "none"):
        assert d.parse_mem(off) == 0
    assert d.parse_mem(None) is None and d.parse_mem("") is None
    with pytest.raises(ValueError):
        d.parse_mem("lots")
    assert d.job_mem_cap({}, {}) == (6 << 30, "default")
    assert d.job_mem_cap({}, {"NEO_DETACH_MEM": "2G"}) == (2 << 30, "NEO_DETACH_MEM")
    assert d.job_mem_cap({}, {"NEO_DETACH_MEM": "off"}) == (0, "NEO_DETACH_MEM")
    assert d.job_mem_cap({}, {"NEO_DETACH_MEM": "junk"}) == (6 << 30, "default")
    assert d.job_mem_cap({"mem_max": 1 << 30}, {"NEO_DETACH_MEM": "2G"}) == (1 << 30, "--mem")


def test_cmd_run_supervises_the_command(tmp_path, monkeypatch):
    """The runner hands the job's command a guard (the fix is wired, not just defined)."""
    d = _detach()
    seen = {}

    def fake(jd, job, repo=None, store=None):
        seen["guard"] = d._ACTIVE_GUARD   # what _call will supervise with
        return 0
    monkeypatch.setattr(d, "_run_with_auth", fake)
    monkeypatch.setattr(d, "_wake", lambda *a, **k: None)
    monkeypatch.setattr(d, "_cancel", lambda *a, **k: None)
    jd = tmp_path / "j"
    jd.mkdir()
    (jd / "job.json").write_text(json.dumps({"name": "j", "cmd": ["true"], "mem_max": 123 << 20}))
    (jd / "env.json").write_text("{}")
    d.cmd_run(jd)
    assert isinstance(seen["guard"], d.JobGuard)
    assert seen["guard"].cap == 123 << 20
    assert d._ACTIVE_GUARD is None       # cleared once the command is done


def test_call_runs_the_command_through_the_active_guard(monkeypatch):
    d = _detach()
    calls = []

    class G:
        def call(self, cmd, cwd, env):
            calls.append(cmd)
            return 42
    monkeypatch.setattr(d, "_ACTIVE_GUARD", G())
    assert d._call(["true"], None, {}) == 42
    assert calls == [["true"]]
    monkeypatch.setattr(d, "_ACTIVE_GUARD", None)
    assert d._call(["true"], None, {"PATH": "/usr/bin:/bin"}) == 0   # unsupervised path unchanged


def test_worker_guidance_is_in_launch_help_not_the_always_on_prompt():
    """The always-on prompt is at budget: the JS-worker / memory
    guidance lives in `detach.py launch --help` and the launch output."""
    mod = _detach()
    g = mod.WORKER_GUIDANCE
    assert "6G" in g and "--maxWorkers=2" in g and "jest -w 2" in g
    p = subprocess.run([sys.executable, str(DETACH), "launch", "--help"],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    flat = " ".join(p.stdout.split())
    assert "--maxWorkers=2" in flat and "6G" in flat
    src = (DETACH.read_text())
    assert '"worker_guidance": WORKER_GUIDANCE' in src
    prompts = (ROOT / "neo" / "core" / "shared_prompts.py").read_text()
    assert "maxWorkers" not in prompts
