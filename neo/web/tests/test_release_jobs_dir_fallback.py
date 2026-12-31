"""A promotion run as the service user can queue the desktop sync.

The shared publisher-jobs and release-builds dirs are root's; promotions run
as the service user. For a while every follow_promotion died with
"PermissionError: .../publisher-jobs/.launch.lock", so desktop 0.8.6 was
merged and never served. A shared dir this process can't write now falls back
to the user's own, and the job list still shows the shared history.
"""
from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from neo.release import job as rj  # noqa: E402

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root can write anything")


@pytest.fixture()
def dirs(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    (shared / "publisher-jobs").mkdir(parents=True)
    (shared / "release-builds").mkdir()
    own = tmp_path / "own"
    for k in ("NEO_DATA", "NEO_RELEASE_OUT", "NEO_PUBLISHER_JOBS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_USER_DATA_DIR", str(own))
    monkeypatch.setattr(rj, "data_dir", lambda: shared)
    yield shared, own
    for d in (shared, shared / "publisher-jobs", shared / "release-builds"):
        d.chmod(0o755)


def lock_down(shared: Path):
    for d in (shared / "publisher-jobs", shared / "release-builds"):
        d.chmod(stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)


def test_writable_shared_dirs_are_used(dirs):
    shared, _own = dirs
    assert rj.jobs_dir() == shared / "publisher-jobs"
    assert rj.out_dir() == shared / "release-builds"


def test_unwritable_shared_dirs_fall_back_to_own(dirs):
    shared, own = dirs
    lock_down(shared)
    assert rj.jobs_dir() == own / "publisher-jobs"
    assert rj.out_dir() == own / "release-builds"


def test_unwritable_lock_file_falls_back(dirs):
    shared, own = dirs
    lock = shared / "publisher-jobs" / ".launch.lock"
    lock.write_text("")
    lock.chmod(0o444)
    assert rj.jobs_dir() == own / "publisher-jobs"


def test_launch_lock_opens_after_fallback(dirs):
    """The exact call that raised PermissionError in every promotion."""
    shared, own = dirs
    lock_down(shared)
    rj.jobs_dir().mkdir(parents=True, exist_ok=True)
    with open(rj.jobs_dir() / ".launch.lock", "w"):
        pass
    rj._write_job("sync-desktop-20261205T000000Z-1", {"id": "sync-desktop-20261205T000000Z-1",
                                                      "action": "sync-desktop", "state": "done"})
    assert (own / "publisher-jobs" / "sync-desktop-20261205T000000Z-1.json").is_file()


def test_shared_history_still_listed(dirs):
    shared, own = dirs
    old = {"id": "sync-desktop-20261124T172532Z-1", "action": "sync-desktop", "state": "done"}
    (shared / "publisher-jobs" / f"{old['id']}.json").write_text(json.dumps(old))
    lock_down(shared)
    new = {"id": "sync-desktop-20261205T000000Z-2", "action": "sync-desktop", "state": "done"}
    rj._write_job(new["id"], new)
    ids = {j["id"] for j in rj.list_jobs()}
    assert ids == {old["id"], new["id"]}
    assert rj.read_job(old["id"])["state"] == "done"


def test_explicit_override_wins(dirs, monkeypatch, tmp_path):
    shared, _own = dirs
    lock_down(shared)
    monkeypatch.setenv("NEO_PUBLISHER_JOBS", str(tmp_path / "pinned"))
    assert rj.jobs_dir() == tmp_path / "pinned"
