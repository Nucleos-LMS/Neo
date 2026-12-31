"""Detached jobs from isolated pool-user turns must start.

multiuser.md BROKEN 2: an isolated turn runs as ``neo-turn-NN`` with
``HOME=<ws>/.home``. ``detach.py launch`` spooled the job under that HOME, but
the cron line ran ``detach.py spool`` with the passwd HOME
(``<home>/neo-turn-NN``, which does not exist), so the spool tick looked in the
wrong place and every member's job sat ``queued`` forever. A pool account has
ONE crontab but many workspaces, and ``ensure_cron`` kept a single tagged line,
so a launch in workspace B orphaned workspace A's spool.

BROKEN 3: the job dir was created ``0700`` and files followed the turn umask,
which collapses the shared workspace's ACL mask; ``echo`` (the owner's turns and
the start check) could then not read a member's ``job.json``.

The crontab is a stub on PATH (a file); nothing here touches a real crontab.
Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shlex
import stat
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _detach():
    spec = importlib.util.spec_from_file_location("detach_pool_spool_under_test",
                                                  ROOT / "tools" / "detach.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


TAG = "# echo-detach-spool"


@pytest.fixture
def cron(tmp_path, monkeypatch):
    """A fake ``crontab`` binary backed by a file. Returns the file."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    tab = tmp_path / "crontab.txt"
    stub = bindir / "crontab"
    stub.write_text(
        "#!/bin/sh\n"
        f'TAB="{tab}"\n'
        'if [ "$1" = "-l" ]; then [ -f "$TAB" ] || { echo "no crontab" >&2; exit 1; }; '
        'cat "$TAB"; exit 0; fi\n'
        'if [ "$1" = "-" ]; then [ -n "$CRONTAB_DROP_WRITES" ] && { cat >/dev/null; exit 0; }; '
        'cat > "$TAB"; exit 0; fi\n'
        "exit 2\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    for k in ("NEO_DETACH_SPOOL", "ECHO_DETACH_SPOOL", "NEO_DETACH_NO_CRON",
              "NEO_DETACH_NO_CRON", "NEO_TASK_NUMBER", "ECHO_TASK_NUMBER",
              "NEO_TURN_TOKEN", "ECHO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_DETACH_FAKE_WAKE", str(tmp_path / "wakes.jsonl"))
    # These tests model a pool account, whose spool lives under its own HOME.
    # CI names the runner as the service user (NEO_USER=runner in test.yml),
    # which would send every launch to the service spool under NEO_DATA
    # instead, so name a service user that is not whoever runs the test.
    monkeypatch.setenv("NEO_USER", "neo-test-service-not-this-user")
    return tab


def _tagged(tab: Path) -> list[str]:
    return [ln for ln in tab.read_text().splitlines() if TAG in ln] if tab.exists() else []


def _cron_env(line: str) -> dict:
    """The NAME=value assignments the cron shell would export for ``line``."""
    cmd = line.split(TAG, 1)[0]
    toks = shlex.split(cmd)[5:]  # past the five schedule fields
    env = {}
    for t in toks:
        if "=" in t and not t.startswith("/"):
            k, v = t.split("=", 1)
            env[k] = v
        else:
            break
    return env


def _launch(d, ws: Path, name: str, monkeypatch):
    home = ws / ".home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    return d.cmd_launch(name, ["true"], cwd=ws, check_in_min=45, vault=False)


def _tick_as_cron(d, line: str, monkeypatch) -> list[str]:
    """Run ``cmd_spool`` the way cron would: passwd HOME (here: nonexistent),
    only the env the line itself sets. Returns the job dirs it started."""
    started = []

    def fake_start(jd):
        jd = Path(jd)
        job = json.loads((jd / "job.json").read_text())
        job.update(state="running", runner_pid=os.getpid())
        (jd / "job.json").write_text(json.dumps(job))
        started.append(str(jd))
        return os.getpid()

    monkeypatch.setattr(d, "_start", fake_start)
    with monkeypatch.context() as m:
        m.setenv("HOME", "/nonexistent-pool-home")
        m.delenv("NEO_DETACH_SPOOL", raising=False)
        m.delenv("ECHO_DETACH_SPOOL", raising=False)
        for k, v in _cron_env(line).items():
            m.setenv(k, v)
        d.cmd_spool()
    return started


# ------------------------------------------------------------- BROKEN 2

def test_cron_line_pins_the_launch_spool_so_cron_home_does_not_matter(
        tmp_path, cron, monkeypatch):
    d = _detach()
    ws = tmp_path / "ws"
    out = _launch(d, ws, "receipts", monkeypatch)
    assert out["launcher"] == "cron"
    lines = _tagged(cron)
    assert len(lines) == 1
    started = _tick_as_cron(d, lines[0], monkeypatch)
    assert started == [out["dir"]], "cron-side spool tick never saw the launch's spool"
    job = json.loads((Path(out["dir"]) / "job.json").read_text())
    assert job["state"] == "running"


def test_two_workspaces_one_user_keep_both_cron_lines_and_both_start(
        tmp_path, cron, monkeypatch):
    d = _detach()
    a = _launch(d, tmp_path / "wsA", "jobA", monkeypatch)
    b = _launch(d, tmp_path / "wsB", "jobB", monkeypatch)
    lines = _tagged(cron)
    assert len(lines) == 2, f"second workspace orphaned the first: {lines}"
    started = []
    for ln in lines:
        started += _tick_as_cron(d, ln, monkeypatch)
    assert sorted(started) == sorted([a["dir"], b["dir"]])


def test_relaunch_in_same_workspace_does_not_stack_lines(tmp_path, cron, monkeypatch):
    d = _detach()
    _launch(d, tmp_path / "ws", "one", monkeypatch)
    _launch(d, tmp_path / "ws", "two", monkeypatch)
    assert len(_tagged(cron)) == 1


def test_dead_spool_lines_are_pruned_live_ones_kept(tmp_path, cron, monkeypatch):
    d = _detach()
    live = _launch(d, tmp_path / "wsLive", "live", monkeypatch)
    gone = tmp_path / "wsGone" / ".home" / ".echo-jobs" / "spool"
    cron.write_text(cron.read_text()
                    + f"* * * * * NEO_DETACH_SPOOL={gone} /usr/bin/python3 /x/detach.py "
                      f"spool >> /dev/null 2>&1 {TAG}:{gone}\n"
                    + "17 3 * * * /usr/bin/unrelated-job\n")
    _launch(d, tmp_path / "wsNew", "new", monkeypatch)
    text = cron.read_text()
    assert str(gone) not in text, "a line for a spool that no longer exists survived"
    assert "/usr/bin/unrelated-job" in text, "pruning touched a line that is not ours"
    spools = [_cron_env(ln).get("NEO_DETACH_SPOOL") for ln in _tagged(cron)]
    assert str(Path(live["dir"]).parents[1] / ".home" / ".echo-jobs" / "spool") in spools
    assert len(spools) == 2


def test_launch_refused_when_cron_side_cannot_see_its_spool(tmp_path, cron, monkeypatch):
    """crontab accepts the write but the line never lands: refuse, never
    report a job that nothing will ever start."""
    d = _detach()
    monkeypatch.setenv("CRONTAB_DROP_WRITES", "1")
    cron.write_text("# empty\n")
    with pytest.raises(SystemExit) as e:
        _launch(d, tmp_path / "ws", "orphan", monkeypatch)
    assert "spool" in str(e.value)


def test_startcheck_diagnoses_missing_line_for_this_spool(tmp_path, cron, monkeypatch):
    """A tagged line for ANOTHER spool does not count as this job's cron line."""
    d = _detach()
    out = _launch(d, tmp_path / "ws", "lost", monkeypatch)
    other = tmp_path / "other" / "spool"
    other.mkdir(parents=True)
    cron.write_text(f"* * * * * NEO_DETACH_SPOOL={other} /usr/bin/python3 /x/detach.py "
                    f"spool >> /dev/null 2>&1 {TAG}:{other}\n")
    why = d.diagnose_start(Path(out["dir"]))
    assert why and why["missing"] == "no_cron_line"


# ------------------------------------------------------------- BROKEN 3

def test_job_dir_and_files_keep_group_access_under_a_turn_umask(
        tmp_path, cron, monkeypatch):
    d = _detach()
    old = os.umask(0o077)  # the strictest a turn may run with
    try:
        out = _launch(d, tmp_path / "ws", "perms", monkeypatch)
    finally:
        os.umask(old)
    jd = Path(out["dir"])

    def mode(p):
        return stat.S_IMODE(p.stat().st_mode)

    assert mode(jd) == 0o770, oct(mode(jd))
    assert mode(jd / "job.json") == 0o660, oct(mode(jd / "job.json"))
    assert mode(jd / "log") == 0o660, oct(mode(jd / "log"))
    # Secrets stay owner-only on purpose: env.json carries the turn token.
    assert mode(jd / "env.json") == 0o600
    entries = list((tmp_path / "ws" / ".home" / ".echo-jobs" / "spool").glob("*.json"))
    assert entries and all(mode(e) == 0o660 for e in entries)


def test_spool_never_starts_a_long_stranded_job(tmp_path, cron, monkeypatch):
    """A pinned line landing on a spool stranded for days must not start those
    jobs: they are set aside intact (``.stale``) for a human to drain."""
    d = _detach()
    out = _launch(d, tmp_path / "ws", "old", monkeypatch)
    jd = Path(out["dir"])
    job = json.loads((jd / "job.json").read_text())
    job["created_at"] -= d.SPOOL_START_MAX_AGE_SECS + 60
    (jd / "job.json").write_text(json.dumps(job))
    started = _tick_as_cron(d, _tagged(cron)[0], monkeypatch)
    assert started == []
    spool = tmp_path / "ws" / ".home" / ".echo-jobs" / "spool"
    assert not list(spool.glob("*.json")) and len(list(spool.glob("*.json.stale"))) == 1
    assert json.loads((jd / "job.json").read_text())["state"] == "queued"


# ------------------------------------------- legacy unpinned lines
#
# Pool accounts can still carry older lines (``detach.py spool >>
# <ws>/.home/.echo-jobs/spool.log # echo-detach-spool``, no NEO_DETACH_SPOOL);
# they tick every minute with the passwd HOME and find nothing, so a member's
# jobs would sit at ``spool_entry_never_consumed`` with an empty spool.log. Until the account's next launch rewrites the line, the
# consumer reads its spool off where its stdout goes.

def _tick_legacy(d, log_path: Path, monkeypatch, fake_start=True) -> list[str]:
    started = []

    def _fake(jd):
        started.append(str(jd))
        return os.getpid()

    if fake_start:
        monkeypatch.setattr(d, "_start", _fake)
    fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o660)
    try:
        monkeypatch.setattr(d, "_spool_from_log_fd",
                            (lambda orig: (lambda fd_=None: orig(fd)))(d._spool_from_log_fd))
        with monkeypatch.context() as m:
            m.setenv("HOME", "/nonexistent-pool-home")
            m.delenv("NEO_DETACH_SPOOL", raising=False)
            m.delenv("ECHO_DETACH_SPOOL", raising=False)
            d.cmd_spool()
    finally:
        os.close(fd)
    return started


def test_legacy_unpinned_line_consumes_the_spool_its_log_sits_beside(
        tmp_path, cron, monkeypatch):
    d = _detach()
    ws = tmp_path / "ws"
    out = _launch(d, ws, "receipts", monkeypatch)
    log = ws / ".home" / ".echo-jobs" / "spool.log"
    assert _tick_legacy(d, log, monkeypatch) == [out["dir"]]


def test_legacy_fallback_ignores_an_unrelated_stdout(tmp_path, cron, monkeypatch):
    d = _detach()
    ws = tmp_path / "ws"
    _launch(d, ws, "receipts", monkeypatch)
    other = tmp_path / "elsewhere.log"
    assert _tick_legacy(d, other, monkeypatch) == []


def test_pinned_spool_env_never_falls_back(tmp_path, cron, monkeypatch):
    """An explicit NEO_DETACH_SPOOL that is missing means 'nothing to do',
    never 'guess another spool'."""
    d = _detach()
    ws = tmp_path / "ws"
    _launch(d, ws, "receipts", monkeypatch)
    log = ws / ".home" / ".echo-jobs" / "spool.log"
    monkeypatch.setattr(d, "_start", lambda jd: pytest.fail("must not start"))
    fd = os.open(str(log), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o660)
    try:
        monkeypatch.setattr(d, "_spool_from_log_fd",
                            (lambda orig: (lambda fd_=None: orig(fd)))(d._spool_from_log_fd))
        monkeypatch.setenv("NEO_DETACH_SPOOL", str(tmp_path / "gone" / "spool"))
        assert d.cmd_spool() == 0
    finally:
        os.close(fd)
