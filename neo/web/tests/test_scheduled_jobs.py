"""E1: Neo's business schedules as product data, run by the session worker.

Mutation checks: drop the window check in is_due and the weekday test
fails; drop the store write in run_job and the ledger test fails; drop the
worker's create_task and the wiring test fails.
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.domain import scheduled_jobs as sj  # noqa: E402
from neo.core.storage import Store  # noqa: E402


def _store() -> Store:
    return Store(Path(tempfile.mktemp(suffix=".db")))


def _pt(y, m, d, h, mi=0) -> float:
    return datetime(y, m, d, h, mi, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()


def test_triage_runs_weekday_business_hours_pacific_only():
    triage = next(j for j in sj.SEED_JOBS if j["slug"] == "triage")
    assert sj.in_window(triage, _pt(2026, 11, 2, 9, 7))      # Monday 9:07 PT
    assert sj.in_window(triage, _pt(2026, 11, 2, 22, 7))     # 22:07 is inside (7..22 inclusive)
    assert not sj.in_window(triage, _pt(2026, 11, 2, 23, 7)) # 23:07 is not
    assert not sj.in_window(triage, _pt(2026, 11, 1, 9, 7))  # Sunday
    assert sj.is_due(dict(triage, next_run_at=None), _pt(2026, 11, 2, 9, 7))
    assert not sj.is_due(dict(triage, next_run_at=None), _pt(2026, 11, 1, 9, 7))


def test_a_job_with_no_window_is_due_whenever_its_interval_elapsed():
    poll = next(j for j in sj.SEED_JOBS if j["slug"] == "email_poll")
    assert sj.is_due(dict(poll, next_run_at=None), 100)
    assert not sj.is_due(dict(poll, next_run_at=200), 199)
    assert sj.is_due(dict(poll, next_run_at=200), 200)
    assert not sj.is_due(dict(poll, enabled=False, next_run_at=None), 100)


def test_schedule_labels_read_like_the_unit_files():
    by = {j["slug"]: j for j in sj.seed_jobs()}
    assert sj.schedule_label(by["triage"]) == "Hourly, weekdays, 7am–10pm PT"
    assert sj.schedule_label(by["email_poll"]) == "Every 2 min"
    assert sj.schedule_label(by["readai_sync"]) == "Every 30 min"


def test_seeding_is_idempotent_and_never_unpauses():
    st = _store()
    assert sj.ensure_seeded(st) == len(sj.seed_jobs())
    assert sj.ensure_seeded(st) == 0
    assert st.set_scheduled_job_enabled("triage", False, actor="alex@example.com")
    sj.ensure_seeded(st)
    assert st.get_scheduled_job("triage")["enabled"] is False
    assert len(st.list_scheduled_jobs()) == len(sj.seed_jobs())


def test_run_job_records_ok_error_and_timeout(tmp_path):
    st = _store()
    base = {"slug": "t", "display_name": "t", "cwd": ".", "every_secs": 60, "timeout_secs": 1}
    st.upsert_scheduled_job(dict(base, argv=[sys.executable, "-c", "print('hi')"]))
    ok = sj.run_job(st, dict(base, argv=[sys.executable, "-c", "print('hi')"]), root=tmp_path)
    assert ok["status"] == "ok" and ok["error"] is None
    row = st.get_scheduled_job("t")
    assert row["last_status"] == "ok" and row["next_run_at"] == ok["started_at"] + 60 or row["next_run_at"] >= ok["started_at"] + 60
    err = sj.run_job(st, dict(base, argv=[sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(2)"]), root=tmp_path)
    assert err["status"] == "error" and "exit 2: boom" in err["error"]
    to = sj.run_job(st, dict(base, argv=[sys.executable, "-c", "import time; time.sleep(5)"]), root=tmp_path)
    assert to["status"] == "timeout"
    runs = st.list_scheduled_job_runs("t")
    assert [r["status"] for r in runs] == ["timeout", "error", "ok"]
    assert st.get_scheduled_job("t")["last_status"] == "timeout"


def test_relative_script_paths_resolve_against_the_repo_root(tmp_path, monkeypatch):
    calls = []
    py = tmp_path / "venv" / "python"
    monkeypatch.setenv("NEO_PYTHON", str(py))

    def fake_run(argv, **kw):
        calls.append((argv, kw["cwd"]))
        return subprocess.CompletedProcess(argv, 0, "", "")

    st = _store()
    job = dict(sj.SEED_JOBS[0])
    st.upsert_scheduled_job(job)
    sj.run_job(st, job, root=tmp_path, runner=fake_run)
    argv, cwd = calls[0]
    assert argv == [str(py), "-m", "neo.domain.triage"]
    assert cwd == str(tmp_path)


@pytest.mark.asyncio
async def test_the_loop_runs_each_due_job_once_per_tick_and_seeds_first():
    st = _store()
    ran = []

    def fake_runner(store, job):
        ran.append(job["slug"])
        store.record_scheduled_job_run(job["slug"], started_at=1, duration_ms=1, status="ok",
                                       error=None, next_run_at=10**12)

    # A clock parked on a Sunday 3am PT: only the windowless jobs are due.
    sunday = _pt(2026, 11, 1, 3, 0)
    n = await sj.run_loop(st, interval=0, runner=fake_runner, now=lambda: sunday, ticks=2)
    assert n == 5 and sorted(ran) == ["anti_pattern_monitor", "bots_tick", "email_poll",
                                      "readai_sync", "storage_check"]
    assert len(st.list_scheduled_jobs()) == len(sj.seed_jobs())


def test_the_worker_arms_the_clock():
    src = (ROOT / "neo" / "web" / "session_worker.py").read_text()
    assert "_sj.run_loop(self.store)" in src and 'name="scheduled-jobs"' in src


def test_store_methods_are_classified_tenant_neutral():
    from neo.core import storage
    for name in ("list_scheduled_jobs", "get_scheduled_job", "upsert_scheduled_job",
                 "set_scheduled_job_enabled", "record_scheduled_job_run", "list_scheduled_job_runs"):
        assert name in storage.ScopedStore.SCOPE_SAFE, name
