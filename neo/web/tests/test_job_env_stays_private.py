"""A background job's saved environment stays private across the hand-off.

tools/detach.py writes .echo-jobs/<job>/env.json and prior_creds.json 0600:
they hold live credentials. The web app's hand-off (_ensure_workspace_owned),
which runs before every reply, chmod'ed every workspace file 0644, so any
account on the box that could reach the folder could read them.
All values here are invented.
"""
import importlib.util
import json
import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))
os.environ.setdefault("VULCAN_ENV", "dev")

POOL = "nobody"  # stands in for a turn pool account


def _detach():
    spec = importlib.util.spec_from_file_location(
        "detach_job_env_private", _REPO / "tools" / "detach.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _mode(p):
    return p.stat().st_mode & 0o777


@pytest.fixture
def ws(tmp_path, monkeypatch):
    from neo.web.routes import tasks as tasks_mod

    monkeypatch.setenv("NEO_USER", pwd.getpwuid(os.getuid()).pw_name)
    root = tmp_path / "ws"
    root.mkdir()
    monkeypatch.setattr(tasks_mod, "_resolve_workspace", lambda t: root)
    return root


def _handoff():
    from neo.web.routes import tasks as tasks_mod
    tasks_mod._ensure_workspace_owned({"task_number": 1})


def _job(d, ws, sub=".", name="demo"):
    """A job folder written by detach.py's own writer, invented values."""
    jd = d._job_dir(ws / sub, name)
    jd.mkdir(parents=True)
    d._write_json(jd / d.ENV_FILE, {"NEO_JOB_TOKEN": "invented"}, mode=0o600)
    d._write_json(jd / d.PRIOR_CREDS_FILE, [{"token": "invented"}], mode=0o600)
    d._write_json(jd / "job.json", {"name": name})
    return jd


@pytest.mark.parametrize("sub", [".", "lanes/deep"])
def test_handoff_keeps_job_secrets_private(ws, sub):
    d = _detach()
    jd = _job(d, ws, sub)
    for _ in range(2):  # every message runs it again
        _handoff()
        assert _mode(jd / d.ENV_FILE) == 0o600
        assert _mode(jd / d.PRIOR_CREDS_FILE) == 0o600
    assert _mode(jd / "job.json") == 0o644  # everything else as before


def test_handoff_closes_a_file_an_older_handoff_opened(ws):
    d = _detach()
    jd = _job(d, ws)
    for n in (d.ENV_FILE, d.PRIOR_CREDS_FILE):
        os.chmod(jd / n, 0o644)
    _handoff()
    assert _mode(jd / d.ENV_FILE) == 0o600
    assert _mode(jd / d.PRIOR_CREDS_FILE) == 0o600


def test_handoff_between_write_and_rename_does_not_open_it(ws):
    d = _detach()
    jd = _job(d, ws)
    for n in (d.ENV_FILE, d.PRIOR_CREDS_FILE):
        tmp = jd / (n + ".tmp")
        tmp.write_text("{}")
        os.chmod(tmp, 0o600)
        _handoff()
        os.replace(tmp, jd / n)
        assert _mode(jd / n) == 0o600


def test_same_name_outside_a_job_folder_is_an_ordinary_file(ws):
    f = ws / "app" / "env.json"
    f.parent.mkdir()
    f.write_text("{}")
    os.chmod(f, 0o600)
    _handoff()
    assert _mode(f) == 0o644


def test_rearmed_credential_reaches_the_job_after_a_handoff(ws):
    """current_token() ignores an env.json others can read, so the hand-off
    also cut a running job off from its renewed credential."""
    from neo.core import job_credential as jc

    d = _detach()
    jd = _job(d, ws)
    d._write_json(jd / d.ENV_FILE, {jc.ENV: "invented-new"}, mode=0o600)
    _handoff()
    assert jc.current_token(
        {jc.JOB_DIR_ENV: str(jd), jc.ENV: "invented-old"}) == "invented-new"


def test_isolated_turn_keeps_its_own_job_and_others_stay_out(ws):
    """With a pool-account grant the named entry keeps read/write (a rearm
    reads env.json back after the chown), and other accounts get nothing."""
    if not (shutil.which("setfacl") and shutil.which("getfacl")):
        pytest.skip("setfacl/getfacl not installed")
    d = _detach()
    jd = _job(d, ws)
    f = jd / d.ENV_FILE
    r = subprocess.run(["setfacl", "-m", f"u:{POOL}:rwx", str(f)],
                       capture_output=True)
    if r.returncode:
        pytest.skip("ACLs unavailable on this filesystem")
    for start in (0o600, 0o644, 0o664):
        os.chmod(f, start)
        _handoff()
        assert _mode(f) & 0o007 == 0
        assert not _mode(f) & 0o111
        out = subprocess.run(["getfacl", "-p", str(f)], check=True,
                             capture_output=True, text=True).stdout
        assert "mask::rw-" in out and "other::---" in out, out
    assert json.loads(f.read_text())["NEO_JOB_TOKEN"] == "invented"
