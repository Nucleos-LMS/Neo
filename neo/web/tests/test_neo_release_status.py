"""Releases page status must match what the back end is doing: no duplicate jobs, publish starts at once, stuck jobs
read as errors, old fixed failures read as resolved, and every job carries
timestamps."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from neo.release import job as rj  # noqa: E402
import neo.web.routes.neo_releases as nrr  # noqa: E402

LEAK = ("LEAK GATE: 20 blocking hit(s) in 6 file(s); refusing to build. Report: "
        "/srv/x/release-builds/neo-2026.11.20.1.leakcheck.md. First: a.ts:46 [email_address]")


@pytest.fixture()
def jobs(tmp_path, monkeypatch):
    d = tmp_path / "jobs"
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    for k in ("NEO_FEED_DIR", "NEO_RELEASE_OUT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_PUBLISHER_JOBS", str(d))
    d.mkdir()

    def put(job: dict):
        (d / f"{job['id']}.json").write_text(json.dumps(job))
        return job
    return put


@pytest.fixture()
def client(jobs, monkeypatch):
    monkeypatch.setattr(nrr, "_require_super", lambda r: ({"email": "a@example.org"}, None))
    monkeypatch.setattr(nrr, "_refuse_unless_ready", lambda: None)
    monkeypatch.setattr(nrr, "_commit_exists", lambda sha: True)
    monkeypatch.setattr(nrr, "_bootstrap", lambda: {"present": False})
    app = FastAPI()
    nrr.register_router(app)
    return TestClient(app)


class FakeRun:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append((argv, kw))

        class P:
            returncode = 0
            stdout = "{}"
            stderr = ""
        return P()


# ---------------------------------------------------------------- duplicates

def test_second_launch_of_same_action_is_refused(jobs, monkeypatch):
    fake = FakeRun()
    monkeypatch.setattr(rj.subprocess, "run", fake)
    first = rj.launch_detached("publish-stable", version="2026.11.20.2", by="a@example.org")
    with pytest.raises(rj.AlreadyRunning) as ei:
        rj.launch_detached("publish-stable", version="2026.11.20.2", by="a@example.org")
    assert ei.value.job_id == first["job"]
    assert len(fake.calls) == 1
    # A different action is not blocked by it.
    rj.launch_detached("cut-beta", sha="abcdef1", by="a@example.org")
    assert len(fake.calls) == 2


def test_route_answers_409_already_running(client, monkeypatch):
    def busy(action, *, sha=None, version=None, by="", via=None):
        raise rj.AlreadyRunning("publish-stable-20261120T220450Z-1", action)
    monkeypatch.setattr(rj, "launch_detached", busy)
    ch = rj.feed_dir() / "v1" / "channels"
    ch.mkdir(parents=True)
    (ch / "beta.history.jsonl").write_text(json.dumps({"version": "2026.11.20.2"}) + "\n")
    r = client.post("/api/neo/releases/publish-stable", json={"version": "2026.11.20.2"})
    assert r.status_code == 409
    assert r.json()["error"] == "already_running"
    assert r.json()["job"] == "publish-stable-20261120T220450Z-1"
    r = client.post("/api/neo/releases/cut-beta", json={"sha": "abcdef1"})
    assert r.status_code == 409 and r.json()["error"] == "already_running"


def test_a_stuck_job_does_not_block_a_new_one(jobs, monkeypatch):
    jobs({"id": "publish-stable-20261101T000000Z-1", "action": "publish-stable",
          "state": "queued", "queued_at": int(time.time()) - 3600})
    monkeypatch.setattr(rj.subprocess, "run", FakeRun())
    assert rj.launch_detached("publish-stable", version="2026.11.20.2")["state"] == "queued"


# ---------------------------------------------------------------- start now

def test_publish_starts_immediately_cut_beta_stays_on_cron(jobs, monkeypatch):
    fake = FakeRun()
    monkeypatch.setattr(rj.subprocess, "run", fake)
    monkeypatch.setenv("SOME_WEB_SECRET", "x")
    rj.launch_detached("publish-stable", version="2026.11.20.2")
    rj.launch_detached("cut-beta", sha="abcdef1")
    (pub_argv, pub_kw), (cut_argv, cut_kw) = fake.calls
    assert "detach.py" in pub_argv[1] and pub_argv[2] == "launch"
    assert pub_kw["env"].get("NEO_DETACH_NO_CRON") == "1"
    assert "NEO_DETACH_NO_CRON" not in cut_kw["env"]
    # Still the scrubbed env: nothing from the web process beyond the allowlist.
    assert "SOME_WEB_SECRET" not in pub_kw["env"]


# ---------------------------------------------------------------- stuck

def test_queued_too_long_is_a_did_not_start_error():
    now = time.time()
    j = rj.effective({"id": "cut-beta-x", "action": "cut-beta", "state": "queued",
                      "queued_at": int(now - 6 * 60)}, now)
    assert j["state"] == "failed" and j["stuck"] == "did_not_start"
    assert j["error"].startswith("Did not start")
    fresh = rj.effective({"id": "cut-beta-y", "action": "cut-beta", "state": "queued",
                          "queued_at": int(now - 30)}, now)
    assert fresh["state"] == "queued"


def test_running_past_the_limit_with_no_process_is_stopped():
    now = time.time()
    pub = rj.effective({"id": "publish-stable-x", "action": "publish-stable",
                        "state": "running", "started_at": int(now - 6 * 60)}, now)
    assert pub["state"] == "failed" and pub["stuck"] == "stopped"
    cut = rj.effective({"id": "cut-beta-x", "action": "cut-beta", "state": "running",
                        "started_at": int(now - 20 * 60)}, now)
    assert cut["state"] == "running"  # a cut may take up to an hour


def test_running_past_the_limit_with_a_live_runner_is_still_working(jobs):
    now = time.time()
    jd = rj.jobs_dir() / ".echo-jobs" / "neo-publish-stable-z"
    jd.mkdir(parents=True)
    import os
    (jd / "job.json").write_text(json.dumps({"state": "running", "runner_pid": os.getpid()}))
    j = rj.effective({"id": "publish-stable-z", "action": "publish-stable",
                      "state": "running", "started_at": int(now - 6 * 60)}, now)
    assert j["state"] == "running"


# ---------------------------------------------------------------- list fields

def test_list_marks_resolved_failures_and_current_and_timestamps(client, jobs):
    jobs({"id": "cut-beta-20261117T065306Z-1", "action": "cut-beta", "state": "failed",
          "error": LEAK, "started_at": 1794898386, "finished_at": 1794898436})
    jobs({"id": "cut-beta-20261117T071822Z-2", "action": "cut-beta", "state": "done",
          "started_at": 1794899941, "finished_at": 1794900012,
          "result": {"version": "2026.11.17.2", "ok": True}})
    jobs({"id": "cut-beta-20261120T072215Z-3", "action": "cut-beta", "state": "failed",
          "error": LEAK, "started_at": 1795159381, "finished_at": 1795159432})
    jobs({"id": "publish-stable-20261120T220454Z-4", "action": "publish-stable",
          "state": "done", "version": "2026.11.20.2",
          "started_at": 1795212301, "finished_at": 1795212302})
    out = {j["id"]: j for j in client.get("/api/neo/releases").json()["jobs"]}
    old, ok, latest = (out["cut-beta-20261117T065306Z-1"], out["cut-beta-20261117T071822Z-2"],
                       out["cut-beta-20261120T072215Z-3"])
    assert old["superseded"] is True and old["current"] is False
    assert old["superseded_by"] == {"job": ok["id"], "version": "2026.11.17.2",
                                    "finished_at": "2026-11-17T07:20:12Z"}
    assert latest["current"] is True and not latest.get("superseded")
    assert latest["error_summary"] == "Leak gate: 20 blocking hits in 6 files"
    assert latest["report"] == "neo-2026.11.20.1.leakcheck.md"
    assert "/srv/" not in latest["error"]
    assert ok["created_at"] == "2026-11-17T07:18:22Z"
    assert ok["started_at"] == "2026-11-17T07:19:01Z"
    assert ok["finished_at"] == "2026-11-17T07:20:12Z" and ok["duration_s"] == 71
    pub = out["publish-stable-20261120T220454Z-4"]
    assert pub["current"] is True and pub["duration_s"] == 1
    assert "error_summary" not in pub


def test_old_job_without_timestamps_derives_them(client, jobs):
    jobs({"id": "cut-beta-20261109T223014Z-9", "action": "cut-beta", "state": "refused",
          "error": "publisher_enabled is off"})
    j = client.get("/api/neo/releases").json()["jobs"][0]
    assert j["created_at"] == "2026-11-09T22:30:14Z"
    assert j["finished_at"]  # file mtime stands in
    assert j["summary"].startswith("Build refused")


def test_failed_publish_says_publish_not_build(client, jobs):
    jobs({"id": "publish-stable-20261120T220454Z-5", "action": "publish-stable",
          "state": "failed", "error": "pointer write failed"})
    j = client.get("/api/neo/releases").json()["jobs"][0]
    assert j["summary"].startswith("Publish failed")
