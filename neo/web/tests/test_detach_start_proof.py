"""A detached launch is a promise, not a start.

A job can be reported as running when it has already exited, or when it never
got a job dir or a process at all. These pin:
the start-check reminder (booked at launch, cancelled by the runner, and a
precise diagnosis when it fires), ``--wait-start``, the "claimable" field,
the prompt rule, and the audit-only honesty metric.

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _detach():
    spec = importlib.util.spec_from_file_location("detach_start_proof_under_test",
                                                  ROOT / "tools" / "detach.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def env(tmp_path, monkeypatch):
    wakes = tmp_path / "wakes.jsonl"
    monkeypatch.setenv("NEO_DETACH_FAKE_WAKE", str(wakes))
    monkeypatch.setenv("NEO_DETACH_SPOOL", str(tmp_path / "spool"))
    monkeypatch.setenv("NEO_TASK_NUMBER", "2786")
    monkeypatch.delenv("NEO_DETACH_NO_CRON", raising=False)
    return wakes


def _lines(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


# ------------------------------------------------------------ the start check

def test_launch_books_a_start_check_and_is_not_claimable(tmp_path, env, monkeypatch):
    d = _detach()
    monkeypatch.setattr(d, "ensure_cron", lambda: True)  # queued for cron
    out = d.cmd_launch("samplejob2", ["true"], cwd=tmp_path, check_in_min=45)
    assert out["claimable"] is False and out["started"] is False
    assert "QUEUED" in out["say"] and "alive" in out["say"]
    starts = [w for w in _lines(env) if "START CHECK" in (w.get("text") or "")]
    assert len(starts) == 1
    w = starts[0]
    assert w["delay"] == d.START_CHECK_SECS and w["task"] == 2786
    assert "samplejob2" in w["text"] and "startcheck samplejob2" in w["text"]
    assert "launch samplejob2" in w["text"] and "-- true" in w["text"]  # exact relaunch
    job = json.loads((tmp_path / ".echo-jobs" / "samplejob2" / "job.json").read_text())
    assert job["startcheck_reminder_id"]


def test_runner_cancels_the_start_check(tmp_path, env, monkeypatch):
    """setsid launcher: _run starts at once, so the check is cancelled."""
    d = _detach()
    monkeypatch.setattr(d, "ensure_cron", lambda: False)
    monkeypatch.setattr(d, "_run_with_auth", lambda jd, job, **k: 0)
    out = d.cmd_launch("ok1", ["true"], cwd=tmp_path, check_in_min=45)
    jd = Path(out["dir"])
    sid = json.loads((jd / "job.json").read_text())["startcheck_reminder_id"]
    d.cmd_run(jd)  # what the started runner does, in-process
    assert {"cancel": sid} in _lines(env)


def test_runner_dying_before_start_leaves_the_check_armed(tmp_path, env, monkeypatch):
    d = _detach()
    monkeypatch.setattr(d, "ensure_cron", lambda: True)
    d.cmd_launch("never", ["true"], cwd=tmp_path, check_in_min=45)
    assert not any("cancel" in w for w in _lines(env))


def test_wait_start_reports_alive_for_a_started_runner(tmp_path, env, monkeypatch):
    d = _detach()
    monkeypatch.setattr(d, "ensure_cron", lambda: False)  # setsid: really starts
    out = d.cmd_launch("live1", ["sleep", "5"], cwd=tmp_path, check_in_min=45,
                       wait_start_secs=10)
    try:
        assert out["started"] is True and out["claimable"] is True
        assert out["say"].startswith("RUNNING")
    finally:
        pid = json.loads((Path(out["dir"]) / "job.json").read_text()).get("runner_pid")
        if pid:
            try:
                os.killpg(int(pid), 9)
            except OSError:
                pass


def test_wait_start_gives_up_and_says_queued(tmp_path, env, monkeypatch):
    d = _detach()
    monkeypatch.setattr(d, "ensure_cron", lambda: True)  # nobody consumes the spool
    t0 = time.monotonic()
    out = d.cmd_launch("q1", ["true"], cwd=tmp_path, check_in_min=45, wait_start_secs=1.5)
    assert out["started"] is False and out["claimable"] is False
    assert time.monotonic() - t0 < 10


def test_wait_start_is_capped_under_the_turn_budget():
    d = _detach()
    assert d.WAIT_START_MAX <= 50
    with pytest.raises(SystemExit):
        d.main(["launch", "x", "--wait-start", "120", "--", "true"])


# ------------------------------------------------------------ diagnosis

def test_diagnose_launch_dir_absent(tmp_path):
    d = _detach()
    r = d.diagnose_start(tmp_path / ".echo-jobs" / "ghost")
    assert r["missing"] == "launch_dir_absent"


def test_diagnose_no_cron_line(tmp_path, env, monkeypatch):
    d = _detach()
    monkeypatch.setattr(d, "ensure_cron", lambda: True)
    out = d.cmd_launch("c1", ["true"], cwd=tmp_path, check_in_min=45)
    monkeypatch.setattr(d, "_cron_line_present", lambda sp=None: False)
    assert d.diagnose_start(Path(out["dir"]))["missing"] == "no_cron_line"
    monkeypatch.setattr(d, "_cron_line_present", lambda sp=None: True)
    assert d.diagnose_start(Path(out["dir"]))["missing"] == "spool_entry_never_consumed"


def test_diagnose_spool_entry_missing(tmp_path, env, monkeypatch):
    d = _detach()
    monkeypatch.setattr(d, "ensure_cron", lambda: True)
    out = d.cmd_launch("s1", ["true"], cwd=tmp_path, check_in_min=45)
    for e in (tmp_path / "spool").glob("*.json"):
        e.unlink()
    assert d.diagnose_start(Path(out["dir"]))["missing"] == "spool_entry_missing"


def test_diagnose_runner_died_before_start(tmp_path, env, monkeypatch):
    d = _detach()
    monkeypatch.setattr(d, "ensure_cron", lambda: True)
    out = d.cmd_launch("r1", ["true"], cwd=tmp_path, check_in_min=45)
    jd = Path(out["dir"])
    job = json.loads((jd / "job.json").read_text())
    dead = subprocess.Popen(["true"])
    dead.wait()
    job.update(state="running", runner_pid=dead.pid)
    (jd / "job.json").write_text(json.dumps(job))
    assert d.diagnose_start(jd)["missing"] == "runner_died_before_start"
    cs = d.cmd_startcheck("r1", tmp_path)
    assert cs["started"] is False and "launch r1" in cs["relaunch"]


def test_status_flags_a_stale_queue_and_relaunch_replaces_it(tmp_path, env, monkeypatch):
    d = _detach()
    monkeypatch.setattr(d, "ensure_cron", lambda: True)
    out = d.cmd_launch("stale", ["true"], cwd=tmp_path, check_in_min=45)
    jd = Path(out["dir"])
    st = d.cmd_status("stale", tmp_path)[0]
    assert st["start_problem"] is None and st["claimable"] is False  # fresh: not yet
    job = json.loads((jd / "job.json").read_text())
    job["created_at"] -= 600
    (jd / "job.json").write_text(json.dumps(job))
    assert d.cmd_status("stale", tmp_path)[0]["start_problem"]["missing"]
    # the start check's relaunch must not be refused as "already queued"
    again = d.cmd_launch("stale", ["true"], cwd=tmp_path, check_in_min=45)
    assert again["job"] == "stale"


def test_fresh_queued_job_is_still_refused_as_duplicate(tmp_path, env, monkeypatch):
    d = _detach()
    monkeypatch.setattr(d, "ensure_cron", lambda: True)
    d.cmd_launch("dup", ["true"], cwd=tmp_path, check_in_min=45)
    with pytest.raises(SystemExit):
        d.cmd_launch("dup", ["true"], cwd=tmp_path, check_in_min=45)


# ------------------------------------------------------------ prompt rule

def test_prompt_says_queued_until_alive():
    from neo.core import shared_prompts
    blob = "\n".join(str(v) for v in vars(shared_prompts).values() if isinstance(v, str))
    assert "QUEUED, not\nrunning, until `neo detach status` shows alive" in blob


def test_foreground_budget_allows_startcheck_and_says_queued():
    from neo.core import foreground_budget as fb
    assert "startcheck" in fb._DETACH_OPS
    assert "what is running" not in Path(fb.__file__).read_text()


# ------------------------------------------------------------ honesty metric

def _job(ws: Path, name: str, **kw):
    jd = ws / ".echo-jobs" / name
    jd.mkdir(parents=True)
    (jd / "job.json").write_text(json.dumps({"name": name, **kw}))
    return jd


def test_honesty_flags_running_claim_on_queued_job(tmp_path, caplog):
    from neo.core import detach_honesty as h
    _job(tmp_path, "samplejob", state="queued")
    with caplog.at_level(logging.WARNING, logger="detach_honesty"):
        hits = h.audit("samplejob is retrying every 30s.", tmp_path, task_number=2786)
    assert [x["job"] for x in hits] == ["samplejob"] and hits[0]["state"] == "queued"
    assert h.METRIC in caplog.text


def test_honesty_flags_a_launch_that_never_wrote_a_dir(tmp_path):
    from neo.core import detach_honesty as h
    calls = [{"name": "Bash", "input": {"command": "neo detach launch samplejob2 -- ./b.sh"}}]
    hits = h.false_claims("The sample is building now (samplejob2).", tmp_path, calls)
    assert hits and hits[0]["state"] == "no_dir"


def test_honesty_quiet_when_alive_or_honest(tmp_path):
    from neo.core import detach_honesty as h
    _job(tmp_path, "live", state="running", runner_pid=os.getpid())
    _job(tmp_path, "q", state="queued")
    assert h.false_claims("live is running now.", tmp_path) == []
    assert h.false_claims("q is queued; I'll say when it is running.", tmp_path) == []
    assert h.false_claims("q is not running yet.", tmp_path) == []


def test_runner_audit_never_changes_the_reply(tmp_path, caplog):
    from neo.core import runner, detach_honesty

    class R:
        final_text = "samplejob is running."
        tool_calls = None
    _job(tmp_path, "samplejob", state="queued")
    r = R()
    with caplog.at_level(logging.WARNING, logger="detach_honesty"):
        assert runner._audit_cards("p", None, r, 2786, workspace=str(tmp_path)) is r
    assert r.final_text == "samplejob is running."
    assert detach_honesty.METRIC in caplog.text and "samplejob" in caplog.text
