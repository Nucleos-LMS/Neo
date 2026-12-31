"""A job queued by a worker that started BEFORE an update must run after it.

Every job launched from a pre-update worker was refused with exit
126, "untrusted router import (neo already loaded from <old release>)". A
turn's env carries PYTHONPATH=<release>/neo/core/autorecord_site, whose
sitecustomize imports ``neo`` from that release before detach.py's first line.
Cron starts the job from the NEW release, which rightly refuses a router that
is not its own.

These tests run the real runner in a subprocess, from a copy of this tree laid
out as an installed release. The trust rule is pinned as hard as the fix: only
a sibling release owned by the release owner, writable by nobody else, counts.
"""
import importlib.util
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
OLD, NEW = "2026.1.1.1", "2026.1.1.2"
SITE = "neo/core/autorecord_site"


def _tree(dst: Path) -> Path:
    """The parts of a release the runner imports, nobody else can write."""
    skip = shutil.ignore_patterns("__pycache__", "tests", "node_modules", ".venv", "*.db")
    shutil.copytree(REPO / "neo", dst / "neo", ignore=skip)
    (dst / "tools").mkdir()
    for f in (REPO / "tools").glob("*.py"):
        shutil.copy(f, dst / "tools")
    for d, _dirs, files in os.walk(dst):
        os.chmod(d, 0o755)
        for f in files:
            if not os.path.islink(os.path.join(d, f)):
                os.chmod(os.path.join(d, f), 0o644)
    return dst


@pytest.fixture(scope="module")
def releases(tmp_path_factory):
    base = tmp_path_factory.mktemp("prefix").resolve() / "releases"
    base.mkdir()
    os.chmod(base, 0o755)
    _tree(base / OLD)
    _tree(base / NEW)
    return base


@pytest.fixture
def detach(releases, monkeypatch):
    """detach.py loaded from the NEW release, as cron runs it. This user
    stands in for root, which a test cannot be."""
    spec = importlib.util.spec_from_file_location(
        "detach_new_release", releases / NEW / "tools" / "detach.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    monkeypatch.setattr(m, "_RELEASE_UID", os.getuid(), raising=False)
    return m


def _run(detach, tmp_path, tree: Path, **extra) -> tuple[str, str]:
    """Start a job whose env was saved by a turn of ``tree``: (exit, log)."""
    jd = tmp_path / ".echo-jobs" / "j"
    jd.mkdir(parents=True)
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(tmp_path),
           "PYTHONPATH": str(tree / SITE),
           "NEO_AUTORECORD_ROOT": str(tree), "ECHO_AUTORECORD_ROOT": str(tree),
           "NEO_AUTORECORD_DIR": str(tmp_path / "rec"),
           "NEO_DETACH_FAKE_WAKE": str(tmp_path / "wakes"),
           "NEO_DATA": str(tmp_path / "data"),
           "NEO_ENV_FILE": str(tmp_path / "neo.env"), **extra}
    out = tmp_path / "out.json"
    code = ("import json,os,neo;json.dump({'neo':neo.__file__,"
            "'pp':os.environ.get('PYTHONPATH'),"
            "'root':[os.environ.get('NEO_AUTORECORD_ROOT'),"
            "os.environ.get('ECHO_AUTORECORD_ROOT')]},open(%r,'w'))" % str(out))
    (jd / "env.json").write_text(json.dumps(env))
    (jd / "job.json").write_text(json.dumps({
        "name": "j", "cmd": [sys.executable, "-c", code], "cwd": str(tmp_path),
        "python": sys.executable, "task_number": None, "state": "queued",
        "created_at": int(time.time())}))
    detach._start(jd)
    end = time.time() + 90
    while not (jd / "DONE").exists() and time.time() < end:
        time.sleep(0.1)
    return (jd / "exit").read_text().strip(), (jd / "log").read_text()


def test_a_job_from_before_the_update_runs_on_the_new_release(detach, releases, tmp_path):
    rc, log = _run(detach, tmp_path, releases / OLD)
    assert rc == "0", log
    seen = json.loads((tmp_path / "out.json").read_text())
    new = releases / NEW
    # The job, and everything it starts, records on the new release too.
    assert seen["neo"] == str(new / "neo" / "__init__.py")
    assert seen["pp"] == str(new / SITE)
    assert seen["root"] == [str(new)] * 2


def test_a_job_from_this_release_is_untouched(detach, releases, tmp_path):
    rc, log = _run(detach, tmp_path, releases / NEW)
    assert rc == "0", log
    assert "moved from release" not in log


def test_the_log_says_the_job_was_moved(detach, releases, tmp_path):
    _rc, log = _run(detach, tmp_path, releases / OLD)
    assert f"moved from release {OLD} to {NEW}" in log


def _refused(rc, log, tmp_path):
    assert rc == "126", log
    assert "REFUSED: untrusted router import" in log
    assert not (tmp_path / "out.json").exists()


def test_a_release_of_another_owner_is_still_refused(detach, releases, tmp_path, monkeypatch):
    monkeypatch.setattr(detach, "_RELEASE_UID", os.getuid() + 1, raising=False)
    _refused(*_run(detach, tmp_path, releases / OLD), tmp_path)


def test_the_owner_that_counts_is_root():
    spec = importlib.util.spec_from_file_location("detach_plain", REPO / "tools" / "detach.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m._RELEASE_UID == 0


def test_a_tree_outside_the_releases_dir_is_still_refused(detach, releases, tmp_path):
    evil = tmp_path / "releases" / OLD
    shutil.copytree(releases / OLD, evil)
    _refused(*_run(detach, tmp_path, evil), tmp_path)


@pytest.mark.parametrize("where", ["", "neo", SITE])
def test_a_release_others_can_write_is_still_refused(detach, releases, tmp_path, where):
    d = releases / OLD / where
    os.chmod(d, 0o775)
    try:
        _refused(*_run(detach, tmp_path, releases / OLD), tmp_path)
    finally:
        os.chmod(d, 0o755)


def test_a_link_among_the_releases_is_still_refused(detach, releases, tmp_path):
    evil = tmp_path / "evil"
    shutil.copytree(releases / OLD, evil)
    link = releases / "2026.1.1.3"
    link.symlink_to(evil)
    try:
        _refused(*_run(detach, tmp_path, link), tmp_path)
    finally:
        link.unlink()


def test_a_foreign_router_behind_a_trusted_bootstrap_is_still_refused(detach, releases, tmp_path):
    """Moving the old release's entry must not launder one next to it."""
    evil = tmp_path / "evil"
    shutil.copytree(releases / OLD, evil)
    pp = os.pathsep.join([str(releases / OLD / SITE), str(evil)])
    _refused(*_run(detach, tmp_path, releases / OLD, PYTHONPATH=pp), tmp_path)
