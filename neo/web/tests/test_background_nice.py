"""Background work yields to the interactive server.

Seen in prod: load 29.7 on 8 CPUs, run queue 36-44, ~10 parallel
pytest/vitest/tsc/vite suites from detached jobs and selfmod_ship runs, all at
nice 0 like neo.web and the session worker. App icons took 4-4.6s and approve
taps up to 7.3s while the event loop was ~2% busy: CPU starvation.

Every detach job command, selfmod_ship's test runs and the promotion's SPA
build now start at nice +NEO_DETACH_NICE (default 10; 0 disables) and I/O
best-effort level 7. These tests read the REAL niceness of a spawned child.

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DETACH = ROOT / "tools" / "detach.py"
SHIP = ROOT / "tools" / "selfmod_ship.py"
PROMOTE = ROOT / "tools" / "neo_promote.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BASE = os.getpriority(os.PRIO_PROCESS, 0)


def _expect(n: int) -> int:
    return min(19, BASE + n)


# The child: report its own niceness and I/O priority to a file.
PROBE = textwrap.dedent("""
    import ctypes, json, os, platform, sys
    io = -1
    nr = {"x86_64": 252, "amd64": 252, "aarch64": 31, "arm64": 31}.get(platform.machine().lower())
    if nr:
        io = ctypes.CDLL(None, use_errno=True).syscall(nr, 1, 0)
    json.dump({"nice": os.getpriority(os.PRIO_PROCESS, 0), "ioprio": io}, open(sys.argv[1], "w"))
""")

# Runs the guard in its OWN process (it makes the process a child subreaper).
DRIVER = textwrap.dedent("""
    import importlib.util, sys
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("d", sys.argv[1])
    d = importlib.util.module_from_spec(spec); spec.loader.exec_module(d)
    jd, probe, out, mode = Path(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
    env = {"PATH": "/usr/bin:/bin"}
    if sys.argv[6] != "-":
        env["NEO_DETACH_NICE"] = sys.argv[6]
    g = d.JobGuard(jd, 0, source="test", interval=0.2, scope=False) if mode == "guard" else None
    rc = d._call([sys.executable, probe, out], str(jd), env, g)
    sys.exit(rc)
""")


def _run_job(tmp_path, mode: str, nice_env: str) -> tuple[dict, str]:
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    driver = tmp_path / "driver.py"
    driver.write_text(DRIVER)
    out = tmp_path / "out.json"
    jd = tmp_path / "job"
    jd.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "NEO_DETACH_NICE"}
    p = subprocess.run([sys.executable, str(driver), str(DETACH), str(jd), str(probe),
                        str(out), mode, nice_env],
                       capture_output=True, text=True, timeout=60, env=env)
    assert p.returncode == 0, p.stdout + p.stderr
    return json.loads(out.read_text()), p.stdout


def _parent_io_idle() -> bool:
    d = _load(DETACH, "detach_nice_io")
    _set, get = d._ioprio_syscalls()
    return get is not None and (get() >> 13) == 3


def test_a_detached_job_starts_at_nice_plus_10_by_default(tmp_path):
    got, log = _run_job(tmp_path, "guard", "-")
    assert got["nice"] == _expect(10), got
    assert "guard: nice 10, ionice be/7" in log
    if got["ioprio"] >= 0 and not _parent_io_idle():
        assert got["ioprio"] == (2 << 13) | 7, got     # best-effort, level 7


def test_nice_env_sets_the_increment(tmp_path):
    got, log = _run_job(tmp_path, "guard", "5")
    assert got["nice"] == _expect(5), got
    assert "guard: nice 5, ionice be/7" in log


def test_nice_zero_disables_lowering(tmp_path):
    got, log = _run_job(tmp_path, "guard", "0")
    assert got["nice"] == BASE, got
    assert "priority unchanged" in log


def test_an_unguarded_job_call_is_lowered_too(tmp_path):
    got, _log = _run_job(tmp_path, "plain", "-")
    assert got["nice"] == _expect(10), got


def test_background_nice_parsing():
    d = _load(DETACH, "detach_nice_parse")
    assert d.background_nice({"NEO_DETACH_NICE": "off"}) == 0
    assert d.background_nice({"NEO_DETACH_NICE": "99"}) == 19
    assert d.background_nice({"NEO_DETACH_NICE": "junk"}) == 10
    assert d.low_priority_preexec(0) is None


def _probe_with(preexec, tmp_path) -> int:
    probe = tmp_path / "probe.py"
    probe.write_text(PROBE)
    out = tmp_path / "p.json"
    subprocess.run([sys.executable, str(probe), str(out)], check=True,
                   timeout=30, preexec_fn=preexec)
    return json.loads(out.read_text())["nice"]


def test_selfmod_ship_runs_tests_lowered_and_git_at_normal_priority(tmp_path, monkeypatch):
    monkeypatch.delenv("NEO_DETACH_NICE", raising=False)
    ship = _load(SHIP, "selfmod_ship_nice")
    calls = []
    wt = tmp_path / "wt"
    (wt / "neo" / "channels" / "voice").mkdir(parents=True)

    def fake(cmd, cwd=None, env=None, capture_output=True, text=True, input=None,
             preexec_fn=None):
        calls.append((list(cmd), preexec_fn))
        out, rc = "", 0
        if cmd[:2] == ["git", "show-ref"]:
            rc = 1
        elif cmd[0] == "bash" and cmd[1].endswith("selfmod_worktree.sh"):
            out = f"{wt}\n"
        elif "pytest" in cmd:
            out = "5 passed in 0.1s"
        elif cmd[:3] == ["git", "diff", "--cached"]:
            rc = 1
        elif cmd[:2] == ["git", "rev-parse"]:
            out = "abc123\n"
        return subprocess.CompletedProcess(cmd, rc, out, "")

    argv = ["--name", "x", "--authorized-by", "someone@example.com", "--task", "1",
            "--test", "tests/"]
    import io
    s = ship.Shipper(ship.parse_args(argv), repo=tmp_path / "repo", run=fake,
                     out=io.StringIO(), today="2026-12-19")
    s.run()
    tests = [pre for cmd, pre in calls if "pytest" in cmd]
    others = [pre for cmd, pre in calls if "pytest" not in cmd]
    assert tests and all(pre is not None for pre in tests)
    assert others and all(pre is None for pre in others)
    assert _probe_with(tests[0], tmp_path) == _expect(10)


def test_selfmod_ship_off_switch(monkeypatch):
    monkeypatch.setenv("NEO_DETACH_NICE", "0")
    ship = _load(SHIP, "selfmod_ship_nice_off")
    assert ship.low_priority_preexec(dict(os.environ)) is None


def test_promotion_spa_build_is_lowered_and_rsync_is_not(tmp_path, monkeypatch):
    monkeypatch.delenv("NEO_DETACH_NICE", raising=False)
    sys.path.insert(0, str(PROMOTE.parent))
    try:
        ep = _load(PROMOTE, "neo_promote_nice")
    finally:
        sys.path.remove(str(PROMOTE.parent))
    spa = tmp_path / "web"
    spa.mkdir()
    (spa / "package.json").write_text("{}")
    ran = []

    def fake_run(cmd, **kw):
        ran.append((list(cmd), kw.get("preexec_fn")))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ep, "SPA_DIR", spa)
    monkeypatch.setattr(ep, "SPA_DEST", tmp_path / "dest")
    monkeypatch.setattr(ep, "_spa_changed", lambda *_: True)
    monkeypatch.setattr(ep, "_adopt_legacy_node_modules", lambda *a, **k: None)
    monkeypatch.setattr(ep.subprocess, "run", fake_run)
    ep._rebuild_spa("a", "b")
    monkeypatch.undo()
    assert ran[0][0][:3] == ["npx", "vite", "build"] and ran[0][1] is not None
    assert ran[1][0][0] == "rsync" and ran[1][1] is None
    assert _probe_with(ran[0][1], tmp_path) == _expect(10)
