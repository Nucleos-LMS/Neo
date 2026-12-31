"""GET /api/tasks/{n}/workers: expired jobs are never transcript-scanned, and
a slow poll logs its step timings.

Profiled cold on a real task with 304 detach jobs (297 finished over a day
ago): job_activity took 8.5 s of 9.2 s, every millisecond of it on jobs that
job_items then dropped for being older than KEEP_FINISHED_SECS. The age-out
now runs before the scan; the list it returns is unchanged.
"""
from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import task_workers as tw  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_cache():
    tw._ROOT_CACHE.clear()
    yield
    tw._ROOT_CACHE.clear()


def _job(owner: Path, name: str, *, task=7, finished=None, created=None,
         started=None, exit_rc=None) -> Path:
    jd = owner / ".echo-jobs" / name
    jd.mkdir(parents=True)
    now = int(time.time())
    meta = {"name": name, "cmd": ["x"], "state": "done" if finished else "queued",
            "task_number": task,
            "created_at": created if created is not None else now - 700}
    if started is not None:
        meta["started_at"] = started
    if finished:
        meta["finished_at"] = finished
    (jd / "job.json").write_text(json.dumps(meta))
    (jd / "log").write_text("=== start: ['x']\nall lanes passed\n")
    if exit_rc is not None:
        (jd / "exit").write_text(f"{exit_rc}\n")
        (jd / "DONE").write_text("1\n")
    return jd


def _mix(ws: Path) -> None:
    now = int(time.time())
    for i in range(5):
        _job(ws, f"old-{i}", started=now - 3 * 86400, finished=now - 2 * 86400, exit_rc=0)
    _job(ws, "recent", started=now - 900, finished=now - 300, exit_rc=0)
    _job(ws, "recent-fail", started=now - 900, finished=now - 200, exit_rc=3)
    _job(ws, "stale-queue", created=now - 2 * 86400)
    _job(ws, "fresh-queue", created=now - 60)


def test_expired_jobs_are_never_transcript_scanned(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    _mix(ws)
    scanned: list[str] = []
    real = tw.job_activity

    def spy(owner_dir, jd, *a, **k):
        scanned.append(jd.name)
        return real(owner_dir, jd, *a, **k)
    monkeypatch.setattr(tw, "job_activity", spy)
    items = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws)
    assert sorted(i["id"] for i in items) == ["job:fresh-queue", "job:recent", "job:recent-fail"]
    assert sorted(scanned) == ["fresh-queue", "recent", "recent-fail"]


def test_list_is_identical_with_and_without_the_early_drop(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    _mix(ws)
    now = time.time()
    fast = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws, now=now)
    monkeypatch.setattr(tw, "_expired_early", lambda *a, **k: False)
    slow = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws, now=now)
    assert fast == slow and len(fast) == 3


def test_finished_job_without_finished_at_still_takes_the_full_path(tmp_path):
    ws = tmp_path / "ws"
    jd = _job(ws, "no-stamp", started=int(time.time()) - 3 * 86400, exit_rc=0)
    meta = json.loads((jd / "job.json").read_text())
    assert tw._expired_early(jd, meta, "done", now=time.time()) is False


# ------------------------------------------------------------- the route

pytest.importorskip("fastapi")


class _Req:
    def __init__(self):
        self.session = {"user": {"email": "owner@example.org"}}
        self.query_params = {}


@pytest.fixture
def route(tmp_path, monkeypatch):
    from neo.web.routes import api, tasks as tasks_mod
    ws = tmp_path / "ws"
    ws.mkdir()

    class _Base:
        def get_task(self, n):
            return {"task_number": n, "owner_email": "owner@example.org"} if n == 7 else None

        def get_turn_inflight(self, n):
            return None

    monkeypatch.setattr(api, "_user_from_session", lambda r: {"email": "owner@example.org"})
    monkeypatch.setattr(api, "_scoped_store", lambda r: _Base())
    monkeypatch.setattr(api, "_can_access", lambda t, r: True)
    monkeypatch.setattr(api, "_resolve_workspace", lambda t: ws)
    monkeypatch.setattr(api, "_task_pilot_runs", lambda n, r: [])
    monkeypatch.setattr(tasks_mod, "_live_worker_ages", lambda n: [])
    monkeypatch.setenv("NEO_WORKER_JOB_ROOTS", "")
    return api, ws


def _slow_lines(caplog):
    return [r.getMessage() for r in caplog.records if "task workers slow" in r.getMessage()]


def test_slow_poll_logs_one_line_naming_every_step(route, monkeypatch, caplog):
    api, ws = route
    _job(ws, "recent", started=int(time.time()) - 900, finished=int(time.time()) - 300, exit_rc=0)
    monkeypatch.setattr(api, "_WORKERS_SLOW_LOG_MS", -1.0)
    caplog.set_level(logging.INFO, logger="neo.web.api")
    out = json.loads(api.api_task_workers(7, _Req()).body)
    assert [i["id"] for i in out["items"]] == ["job:recent"]
    lines = _slow_lines(caplog)
    assert len(lines) == 1
    for step in ("get_task", "proc_scan", "inflight", "pilot_runs", "collect", "total"):
        assert f"{step}_ms=" in lines[0], lines[0]
    assert "task=7" in lines[0]


def test_fast_poll_logs_nothing(route, caplog):
    api, ws = route
    caplog.set_level(logging.INFO, logger="neo.web.api")
    out = json.loads(api.api_task_workers(7, _Req()).body)
    assert set(out) >= {"task_number", "scan_failed", "workers", "inflight", "items", "now"}
    assert _slow_lines(caplog) == []
