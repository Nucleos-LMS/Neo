"""GET /api/tasks/{n}/workers stays fast.

A cold poll spent 8 of 9 s in job_cost._transcripts scanning every one of
~2700 project dirs per tagged session, and worker_activity.scan held ONE
process-global lock across that work, so one cold task stalled every other
task's poll. These pin the fixes:

* a tagged session is found in the CLI's project dir for the job's cwd
  without listing the projects dir; the full scan stays the fallback and
  gives the same answer;
* a slow resolve for one key never blocks scan() for another key;
* claude_calls() memoises without leaking a shared list.
"""
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parents[2]))
from neo.core import job_cost, task_workers, worker_activity as wa  # noqa: E402

MODEL = "claude-sonnet-5-5"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(job_cost, "_PROJECT_MEMO", {})
    wa.reset_cache()
    yield
    wa.reset_cache()


def _transcript(path: Path, model: str = MODEL) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"type": "assistant", "timestamp": "2026-12-16T10:00:00Z",
           "message": {"id": f"m-{uuid.uuid4().hex[:8]}", "model": model,
                       "content": [{"type": "text", "text": "hi"}]}}
    path.write_text(json.dumps(rec) + "\n")


def _session(cfg: Path, cwd: str, sid: str, *, subagent: bool = True) -> list[Path]:
    proj = cfg / "projects" / job_cost.project_dir_name(cwd)
    main = proj / f"{sid}.jsonl"
    _transcript(main)
    out = [main]
    if subagent:
        sub = proj / sid / "subagents" / "agent-a.jsonl"
        _transcript(sub)
        out.append(sub)
    return out


def _noise(cfg: Path, n: int = 5) -> None:
    for i in range(n):
        (cfg / "projects" / f"-other-{i}").mkdir(parents=True, exist_ok=True)


def _no_listing(monkeypatch):
    real = Path.iterdir

    def guarded(self):
        if self.name == "projects":
            raise AssertionError(f"listed {self}")
        return real(self)
    monkeypatch.setattr(Path, "iterdir", guarded)


def test_project_dir_name_matches_the_cli():
    assert job_cost.project_dir_name(
        "/srv/app/workspaces/thread-web-00000000000000a2") == \
        "-srv-app-workspaces-thread-web-00000000000000a2"
    assert job_cost.project_dir_name("/srv/a_b.c") == "-srv-a-b-c"


def test_known_cwd_finds_the_transcripts_without_listing_projects(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    sid = str(uuid.uuid4())
    want = _session(cfg, "/work/job one", sid)
    _noise(cfg)
    _no_listing(monkeypatch)
    assert job_cost._transcripts(str(cfg), sid, "/work/job one") == want


def test_wrong_cwd_falls_back_to_the_full_scan_with_the_same_answer(tmp_path):
    cfg = tmp_path / "cfg"
    sid = str(uuid.uuid4())
    want = _session(cfg, "/work/real", sid)
    _noise(cfg)
    assert job_cost._transcripts(str(cfg), sid, "/work/elsewhere") == want
    assert job_cost._transcripts(str(cfg), sid) == want


def test_a_found_session_is_memoised_and_not_rescanned(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    sid = str(uuid.uuid4())
    want = _session(cfg, "/work/real", sid, subagent=False)
    _noise(cfg)
    assert job_cost._transcripts(str(cfg), sid) == want     # full scan once
    _no_listing(monkeypatch)
    # A subagent transcript written later is still picked up from the memo.
    sub = cfg / "projects" / job_cost.project_dir_name("/work/real") / sid / "subagents" / "a.jsonl"
    _transcript(sub)
    assert job_cost._transcripts(str(cfg), sid) == want + [sub]


def test_a_missing_session_is_empty_not_an_error(tmp_path):
    cfg = tmp_path / "cfg"
    _noise(cfg)
    assert job_cost._transcripts(str(cfg), str(uuid.uuid4()), "/nowhere") == []
    assert job_cost._transcripts(str(tmp_path / "absent"), str(uuid.uuid4()), "/x") == []


def test_job_activity_passes_the_job_cwd_and_never_lists_projects(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    cwd = str(tmp_path / "ws")
    os.makedirs(cwd)
    sid = str(uuid.uuid4())
    _session(cfg, cwd, sid)
    _noise(cfg)
    jd = tmp_path / "ws" / ".echo-jobs" / "j1"
    jd.mkdir(parents=True)
    meta = {"cmd": ["claude", "-p", "x"], "cwd": cwd, "started_at": time.time() - 60}
    (jd / "job.json").write_text(json.dumps(meta))
    (jd / job_cost.SESSIONS_FILE).write_text(json.dumps(
        {"id": sid, "mode": "tagged", "since": time.time() - 60, "config_dir": str(cfg)}) + "\n")
    _no_listing(monkeypatch)
    out = task_workers.job_activity(tmp_path / "ws", jd, meta, {}, "done", now=time.time())
    assert out["has_sessions"] is True
    assert out["model"] and out["model"].get("source") == "transcript"
    assert len(out["activity"].since) == 2


def test_a_slow_resolve_for_one_key_does_not_block_another(tmp_path):
    a = tmp_path / "a.jsonl"
    b = tmp_path / "b.jsonl"
    _transcript(a)
    _transcript(b)
    entered, release = threading.Event(), threading.Event()

    def slow_files():
        entered.set()
        release.wait(10)
        return [(a, None)]

    t = threading.Thread(target=wa.scan, args=("job:A", slow_files, str),
                         kwargs={"live": True, "now": time.time(), "sig": 1})
    t.start()
    try:
        assert entered.wait(5)
        done = []
        u = threading.Thread(target=lambda: done.append(
            wa.scan("job:B", lambda: [(b, None)], str, live=True, now=time.time(), sig=1)))
        u.start()
        u.join(3)
        assert done, "scan(B) waited on scan(A)'s resolve"
        assert done[0].models() == [MODEL]
    finally:
        release.set()
        t.join(10)
    assert wa.scan("job:A", lambda: [(a, None)], str, live=False, now=time.time(),
                   sig=1).models() == [MODEL]


def test_the_same_key_is_still_serialised(tmp_path):
    a = tmp_path / "a.jsonl"
    _transcript(a)
    inside, peak = [0], [0]
    lock = threading.Lock()

    def files():
        with lock:
            inside[0] += 1
            peak[0] = max(peak[0], inside[0])
        time.sleep(0.05)
        with lock:
            inside[0] -= 1
        return [(a, None)]

    ts = [threading.Thread(target=wa.scan, args=("job:S", files, str),
                           kwargs={"live": True, "now": time.time(), "sig": i})
          for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert peak[0] == 1
    assert wa._KEY_LOCKS == {}


def test_claude_calls_memo_returns_a_fresh_list():
    texts = ["timeout 300 claude -p --model claude-opus-5-5 hi", "echo claude"]
    first = wa.claude_calls(texts)
    assert first == ["claude-opus-5-5"]
    first.append("poison")
    assert wa.claude_calls(list(texts)) == ["claude-opus-5-5"]
    assert wa.requested_model(texts) == "claude-opus-5-5"
    assert wa.claude_calls(iter(texts)) == ["claude-opus-5-5"]
