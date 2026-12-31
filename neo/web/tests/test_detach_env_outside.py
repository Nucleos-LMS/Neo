"""Reading a job folder never shows a live value.

A worker that searches or prints the folder, by name or through a wildcard,
would copy the job's keys into its own session record. 0600 does not help, a
worker runs as the same account. The values live in a private directory
outside the job folder, are cut down to what the runner still needs once the
job has started, and go when it is over.

Every value here is invented.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(ROOT / "tools"), str(Path(__file__).parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import detach  # noqa: E402
from test_detach_revoke_retry import (TOKEN, _entries, _jobfile, _launch,  # noqa: E402,F401
                                      no_helper, svc)

KEY = "invented-live-key-5f1c"
TURN = "invented-turn-token"
LIVE = (KEY, TURN, TOKEN)


@pytest.fixture(autouse=True)
def _live_key(monkeypatch):
    monkeypatch.setenv("SOME_VENDOR_KEY", KEY)


def _leaks(jd):
    """What `grep -r` over the whole workspace's job folders would show."""
    return sorted(str(p.relative_to(jd.parent)) for p in jd.parent.rglob("*") if p.is_file()
                  and any(v in p.read_text(errors="replace") for v in LIVE))


def _store(jd):
    return detach._sdir(jd)


def _stores(jd):
    home = _store(jd).parent
    return sorted(home.iterdir()) if home.is_dir() else []


def _old_format(jd, **extra):
    """The folder as the release before this one wrote it."""
    env = dict(detach._read_env(jd), **extra)
    for f in _store(jd).iterdir():
        f.unlink()
    _store(jd).rmdir()
    detach._write_json(jd / "env.json", env, mode=0o600)
    return env


def _gone(jd):
    job = _jobfile(jd)
    job["runner_pid"] = 2 ** 22 + 1
    detach._write_json(jd / "job.json", job)


# ------------------------------------------------- the folder is harmless

def test_no_file_in_the_job_folder_ever_holds_a_live_value(svc, tmp_path, no_helper,
                                                          monkeypatch):
    jd = _launch(tmp_path)
    assert _leaks(jd) == [], "queued"
    detach.cmd_rearm("j", tmp_path, 60)
    detach.cmd_rearm("j", tmp_path, 60)
    assert _leaks(jd) == [], "rearmed"
    during = []
    monkeypatch.setattr(detach, "_run_with_auth",
                        lambda jd_, job, **k: during.append(_leaks(jd_)) or 0)
    svc.down()
    detach.cmd_run(jd)
    assert during == [[]], "running"
    assert detach._revokes_due(jd) == 3 and _leaks(jd) == [], "over, revokes owed"
    svc.up()
    detach.cmd_spool()
    assert len(svc.revoked) == 3 and _leaks(jd) == []


def test_the_folder_still_says_which_names_were_set(svc, tmp_path, no_helper):
    jd = _launch(tmp_path)
    ref = json.loads((jd / "env.json").read_text())
    assert "SOME_VENDOR_KEY" in ref[detach.ENV_NAMES].split(",")
    assert all(isinstance(v, str) for v in ref.values()), "an older release may Popen with it"
    assert TOKEN not in json.dumps(ref)


def test_the_store_is_private_and_outside_the_workspace(svc, tmp_path, no_helper):
    old = os.umask(0)
    try:
        jd = _launch(tmp_path)
    finally:
        os.umask(old)
    sd = _store(jd)
    assert sd != jd and jd.parent not in sd.parents
    assert sd.stat().st_mode & 0o777 == sd.parent.stat().st_mode & 0o777 == 0o700
    assert (sd / "env.json").stat().st_mode & 0o777 == 0o600


def test_a_pool_account_keeps_them_in_its_own_home(svc, tmp_path, no_helper, monkeypatch):
    monkeypatch.setattr(detach, "_is_service_user", lambda: False)
    monkeypatch.setenv("HOME", str(tmp_path / ".home"))
    jd = _launch(tmp_path)
    sd = _store(jd)
    assert (tmp_path / ".home" / detach.POOL_STORE) in sd.parents and _leaks(jd) == []
    from neo.web.routes import tasks
    if hasattr(tasks, "_is_job_secret"):    # the hand-off fix knows files by this shape
        assert tasks._is_job_secret(str(sd / "env.json"))
    assert (sd / "env.json").parts[-3] == ".echo-jobs"


def test_no_store_means_no_launch(svc, tmp_path, no_helper, monkeypatch):
    def full(jd):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(detach, "_new_store", full)
    with pytest.raises(SystemExit) as e:
        _launch(tmp_path)
    assert "cannot launch" in str(e.value) and KEY not in str(e.value)
    assert _entries(tmp_path) == [] and svc.n == 0, "nothing queued, no credential given"


# --------------------------------------------------- only while it is needed

def test_a_started_job_keeps_only_what_its_wake_needs(svc, tmp_path, no_helper, monkeypatch):
    jd = _launch(tmp_path)
    seen = {}

    def run(jd_, job, **k):
        seen.update(detach._read_env(jd_))
        return 0
    monkeypatch.setattr(detach, "_run_with_auth", run)
    detach.cmd_run(jd)
    assert seen["NEO_TURN_TOKEN"] == TURN and seen["NEO_JOB_TOKEN"] == f"{TOKEN}1"
    assert set(seen) <= set(detach.KEEP_ENV)


def test_nothing_is_kept_once_the_job_is_over(svc, tmp_path, no_helper):
    jd = _launch(tmp_path)
    sd = _store(jd)
    svc.down()
    detach.cmd_run(jd)
    assert sd.is_dir(), "a revoke is still owed"
    svc.up()
    detach.cmd_spool()
    assert svc.revoked == [f"{TOKEN}1"]
    assert not sd.exists() and detach._read_env(jd) == {}
    assert "SOME_VENDOR_KEY" in json.loads((jd / "env.json").read_text())[detach.ENV_NAMES]


def test_a_job_whose_runner_vanished_leaves_nothing(svc, tmp_path, no_helper):
    jd = _launch(tmp_path)
    sd = _store(jd)
    _gone(jd)
    detach.cmd_spool()
    assert _jobfile(jd)["state"] == "died" and svc.revoked == [f"{TOKEN}1"]
    assert not sd.exists()


def test_a_deleted_job_folder_leaves_nothing(svc, tmp_path, no_helper):
    import shutil
    jd = _launch(tmp_path)
    sd = _store(jd)
    shutil.rmtree(jd)
    detach.cmd_spool()
    assert _entries(tmp_path) == [] and not sd.exists()


def test_a_relaunch_of_a_job_that_never_started_leaves_nothing(svc, tmp_path, no_helper):
    jd = _launch(tmp_path, pid=2 ** 22 + 1)
    first = _store(jd)
    job = _jobfile(jd)
    job.update(state="queued", created_at=int(time.time()) - 600)
    detach._write_json(jd / "job.json", job)
    (jd / "pid").unlink()
    jd2 = _launch(tmp_path)
    assert not first.exists() and _store(jd2).is_dir()
    assert _leaks(jd2) == [] and svc.revoked == [f"{TOKEN}1"]


# ------------------------------------------------- the real thing, end to end

def test_the_job_still_gets_its_whole_environment(svc, tmp_path, no_helper):
    out = tmp_path / "seen"
    r = detach.cmd_launch("real", [sys.executable, "-c",
                                   "import os;open(%r,'w').write(os.environ['SOME_VENDOR_KEY'])"
                                   % str(out)], cwd=tmp_path, check_in_min=45)
    jd = Path(r["dir"])
    env = detach._read_env(jd)
    assert env["SOME_VENDOR_KEY"] == KEY and env["NEO_JOB_TOKEN"] == f"{TOKEN}1"
    detach._start(jd)
    end = time.time() + 60
    while not (jd / "DONE").exists() and time.time() < end:
        time.sleep(0.05)
    assert (jd / "exit").read_text().strip() == "0", (jd / "log").read_text()
    assert out.read_text() == KEY
    assert _leaks(jd) == []


def test_the_client_finds_the_renewed_credential(svc, tmp_path, no_helper):
    from neo.core import job_credential as jc
    jd = _launch(tmp_path)
    e = {"NEO_JOB_DIR": str(jd), "NEO_JOB_TOKEN": "captured-at-exec"}
    assert jc.current_token(e) == f"{TOKEN}1"
    detach.cmd_rearm("j", tmp_path, 60)
    assert jc.current_token(e) == f"{TOKEN}2"
    f = _store(jd) / "env.json"
    f.chmod(0o644)      # not private: never trusted
    assert jc.current_token(e) == "captured-at-exec"


def test_a_rearm_that_loses_the_race_with_the_end_leaves_no_credential(svc, tmp_path, no_helper,
                                                                      monkeypatch):
    jd = _launch(tmp_path)
    real = detach._mint_job_cred

    def slow(name, env):
        got = real(name, env)
        detach.cmd_run(jd)      # the job ends while the host answers
        return got
    monkeypatch.setattr(detach, "_mint_job_cred", slow)
    r = detach.cmd_rearm("j", tmp_path, 60)
    assert r["rearmed"] is False
    assert sorted(svc.revoked) == [f"{TOKEN}1", f"{TOKEN}2"] and _leaks(jd) == []


# ----------------------------------------------- jobs of an older release

def test_an_older_queued_job_is_moved_when_it_starts(svc, tmp_path, no_helper, monkeypatch):
    jd = _launch(tmp_path)
    env = _old_format(jd)
    assert _leaks(jd) == ["j/env.json"]
    got = {}

    class P:
        pid = os.getpid()

        def __init__(self, *a, **k):
            got.update(k["env"])
    monkeypatch.setattr(detach.subprocess, "Popen", P)
    detach._start(jd)
    assert got == env
    assert _leaks(jd) == [] and detach._read_env(jd)["NEO_JOB_TOKEN"] == f"{TOKEN}1"


def test_an_older_running_job_is_cut_down_then_cleared(svc, tmp_path, no_helper):
    """Its runner is the old code: it reads its two tokens from the folder at
    the end, so those stay until then and nothing else does."""
    jd = _launch(tmp_path)
    _old_format(jd)
    detach.cmd_spool()
    left = json.loads((jd / "env.json").read_text())
    assert KEY not in json.dumps(left)
    assert left["NEO_TURN_TOKEN"] == TURN and left["NEO_JOB_TOKEN"] == f"{TOKEN}1"
    detach.cmd_run(jd)          # reads the same places the old runner did
    detach.cmd_spool()
    assert svc.revoked == [f"{TOKEN}1"] and _leaks(jd) == []


def test_a_new_rearm_of_an_older_running_job_keeps_it_working(svc, tmp_path, no_helper):
    from neo.core import job_credential as jc
    jd = _launch(tmp_path)
    _old_format(jd)
    detach.cmd_rearm("j", tmp_path, 60)
    raw = json.loads((jd / "env.json").read_text())
    assert raw["NEO_JOB_TOKEN"] == f"{TOKEN}2" and KEY not in json.dumps(raw)
    assert jc.current_token({"NEO_JOB_DIR": str(jd)}) == f"{TOKEN}2"
    detach.cmd_run(jd)
    detach.cmd_spool()
    assert sorted(svc.revoked) == [f"{TOKEN}1", f"{TOKEN}2"] and _leaks(jd) == []


def test_values_an_older_rearm_writes_into_the_folder_are_taken_out(svc, tmp_path, no_helper):
    """A worker started before the update still runs the old detach.py."""
    from neo.core import job_credential as jc
    jd = _launch(tmp_path)
    for n in (2, 3):            # what the old cmd_rearm does, twice
        env = json.loads((jd / "env.json").read_text())
        if env.get("NEO_JOB_TOKEN"):
            detach._write_json(jd / "prior_creds.json",
                               [{"token": env["NEO_JOB_TOKEN"], "jti": "x"}], mode=0o600)
        env.update(NEO_TURN_TOKEN=TURN + "-later", NEO_JOB_TOKEN=f"{TOKEN}{n}")
        detach._write_json(jd / "env.json", env, mode=0o600)
    assert jc.current_token({"NEO_JOB_DIR": str(jd)}) == f"{TOKEN}3"
    assert detach._read_env(jd)["NEO_TURN_TOKEN"] == TURN + "-later"
    detach.cmd_spool()
    assert _leaks(jd) == []
    assert jc.current_token({"NEO_JOB_DIR": str(jd)}) == f"{TOKEN}3"
    detach.cmd_run(jd)
    assert sorted(svc.revoked) == [f"{TOKEN}{n}" for n in (1, 2, 3)]


# ------------------------------------------------- the pointer is not a lever

@pytest.mark.parametrize("make", [
    lambda t: t / "victim",                                 # not a store
    lambda t: t / "job-secrets" / "victim",                 # no id
    lambda t: t / "job-secrets" / ".." / "victim-0123456789abcdef",
    lambda t: Path("job-secrets/victim-0123456789abcdef"),
])
def test_a_pointer_elsewhere_is_neither_read_nor_deleted(svc, tmp_path, no_helper, make):
    from neo.core import job_credential as jc
    d = make(tmp_path)
    real = tmp_path / d
    (tmp_path / "job-secrets").mkdir(exist_ok=True)
    real.mkdir(parents=True, exist_ok=True)
    detach._write_json(real / "env.json", {"NEO_JOB_TOKEN": "someone-elses"}, mode=0o600)
    jd = _launch(tmp_path)
    detach._write_json(jd / "env.json", {detach.ENV_REF: str(d)}, mode=0o600)
    assert detach._read_env(jd) == {}
    assert jc.current_token({"NEO_JOB_DIR": str(jd)}) == ""
    detach.cmd_run(jd)
    detach.cmd_spool()
    assert (real / "env.json").exists()


def test_the_runner_and_the_client_agree_on_the_shape():
    from neo.core import job_credential as jc
    assert (jc.ENV_REF, jc.STORE_DIRS, jc.STORE_ID.pattern) == \
        (detach.ENV_REF, detach.STORE_DIRS, detach.STORE_ID.pattern)


# --------------------------------------------------------- the second layer

@pytest.mark.parametrize("cmd", [
    "cat ~/data/job-secrets/j-0123456789abcdef/env.json",
    "grep -r KEY ~/.neo-job-secrets",
    "cat .echo-jobs/ship/env.json",
    "head -c 200 lanes/a/.echo-jobs/ship/prior_creds.json",
])
def test_a_guarded_turn_is_refused_a_deliberate_read(cmd):
    from neo.core import guard_rules
    assert guard_rules.SECRETS.search(cmd)


@pytest.mark.parametrize("cmd", ["cat .echo-jobs/ship/log", "cat .echo-jobs/ship/exit",
                                 "python3 tools/detach.py status ship",
                                 "cat config/env.json"])
def test_the_other_job_files_stay_readable(cmd):
    from neo.core import guard_rules
    assert not guard_rules.SECRETS.search(cmd)


def test_the_read_tool_is_refused_too():
    from neo.core import workspace_guard
    globs = workspace_guard.SECRET_READ_GLOBS
    for d in detach.STORE_DIRS:
        assert f"//**/{d}/**" in globs
    from neo.core import guard_rules
    assert guard_rules._check_secret_read("/w/.home/.neo-job-secrets/.echo-jobs/j-0/env.json")
    assert guard_rules._check_secret_read("/w/.echo-jobs/j/env.json")
    assert not guard_rules._check_secret_read("/w/.echo-jobs/j/log")
