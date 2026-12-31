"""Releases page cut flow: the page must show the source commit of the latest
builds on every channel, prod included, without anyone typing a SHA by hand.

* every channel resolves its source commit (pointer, else manifest, else job)
* the GET says which commit is LIVE, whether a channel already has it, and
  what landed on the deploy branch since the beta was cut
* a job records how it was started (browser vs a Neo thread over loopback)
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from neo.release import job as rj  # noqa: E402
import neo.web.routes.neo_releases as nrr  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit(repo: Path, name: str, msg: str) -> str:
    (repo / name).write_text(msg)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture()
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    for k in ("NEO_FEED_DIR", "NEO_RELEASE_OUT", "NEO_PUBLISHER_JOBS"):
        monkeypatch.delenv(k, raising=False)
    nrr._changes_cache.clear()
    ch = rj.feed_dir() / "v1" / "channels"
    ch.mkdir(parents=True)
    rj.out_dir().mkdir(parents=True)
    rj.jobs_dir().mkdir(parents=True)
    return tmp_path


def _pointer(ch: str, version: str, manifest: dict | None = None):
    p = rj.feed_dir() / "v1" / "channels" / f"{ch}.json"
    d = {"version": version, "published_at": "2026-11-20T22:05:02Z", "sha256": "f" * 64}
    if manifest is not None:
        d["manifest"] = manifest
    p.write_text(json.dumps(d))


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    """A deploy branch: base (the beta), a direct commit, a catch-up merge,
    and a promotion merge of a two-commit selfmod branch."""
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "deploy")
    _git(r, "config", "user.email", "t@example.org")
    _git(r, "config", "user.name", "T")
    base = _commit(r, "a.txt", "Base: what beta was cut from")
    direct = _commit(r, "b.txt", "Direct fix on the deploy branch")
    _git(r, "checkout", "-q", "-b", "selfmod/widget-2026-11-20")
    _commit(r, "c.txt", "Widget: the actual feature")
    tip = _commit(r, "d.txt", "Widget tests: follow-up")
    _git(r, "checkout", "-q", "-b", "side", direct)
    _commit(r, "e.txt", "side work")
    _git(r, "checkout", "-q", "deploy")
    _git(r, "merge", "-q", "--no-ff", "side", "-m",
         "Merge local deploy (1234567) so the selfmod branch fast-forwards")
    _git(r, "merge", "-q", "--no-ff", "selfmod/widget-2026-11-20", "-m",
         f"Merge selfmod/widget-2026-11-20 ({tip[:12]}) into the batch candidate")
    head = _git(r, "rev-parse", "HEAD")
    monkeypatch.setattr(rj, "REPO", r)
    ledger = tmp_path / "promotions.jsonl"
    ledger.write_text("\n".join(json.dumps(e) for e in [
        {"event": "approved", "branch": "selfmod/widget-2026-11-20", "approver": "old@example.org"},
        {"event": "promoted", "branch": "selfmod/widget-2026-11-20", "sha": head[:12]},
        {"event": "approved", "branch": "selfmod/widget-2026-11-20", "approver": "boss@example.org"},
    ]) + "\nnot json\n")
    monkeypatch.setenv("ECHO_PROMOTE_LOG", str(ledger))
    return {"path": r, "base": base, "direct": direct, "head": head}


@pytest.fixture()
def client(monkeypatch):
    state = {"user": {"email": "a@example.org"}, "launched": []}
    monkeypatch.setattr(nrr, "_require_super", lambda r: (state["user"], None))
    monkeypatch.setattr(nrr, "_refuse_unless_ready", lambda: None)
    monkeypatch.setattr(nrr, "_commit_exists", lambda sha: True)
    monkeypatch.setattr(nrr, "_bootstrap", lambda: {"present": False})

    def fake_launch(action, *, sha=None, version=None, by="", via=None):
        state["launched"].append((action, sha, version, by, via))
        return {"job": "j1", "state": "queued"}
    monkeypatch.setattr(rj, "launch_detached", fake_launch)
    app = FastAPI()
    nrr.register_router(app)
    state["client"] = TestClient(app)
    return state


# ------------------------------------------------------ channel source sha

def test_channel_sha_from_the_pointer_manifest(data):
    _pointer("stable", "2026.11.20.2", {"source_sha": SHA_A})
    c = nrr._channel("stable")
    assert c["source_sha"] == SHA_A and c["source_sha_from"] == "pointer"


def test_stable_without_manifest_resolves_from_the_build_manifest(data):
    _pointer("stable", "2026.11.17.2")
    (rj.out_dir() / "neo-2026.11.17.2.manifest.json").write_text(json.dumps({"source_sha": SHA_B}))
    c = nrr._channel("stable")
    assert c["source_sha"] == SHA_B and c["source_sha_from"] == "manifest"


def test_stable_without_manifest_falls_back_to_the_cut_beta_job(data):
    _pointer("stable", "2026.11.20.2")
    (rj.jobs_dir() / "cut-beta-1.json").write_text(json.dumps({
        "id": "cut-beta-1", "action": "cut-beta", "state": "done", "sha": SHA_A,
        "result": {"version": "2026.11.20.2"}}))
    (rj.jobs_dir() / "cut-beta-0.json").write_text(json.dumps({
        "id": "cut-beta-0", "action": "cut-beta", "state": "failed", "sha": SHA_B,
        "result": {"version": "2026.11.20.2"}}))
    # The failed attempt is the NEWEST file: it must still be skipped.
    import os
    os.utime(rj.jobs_dir() / "cut-beta-1.json", (1_000_000, 1_000_000))
    c = nrr._channel("stable")
    assert c["source_sha"] == SHA_A and c["source_sha_from"] == "job"


def test_channel_with_no_source_anywhere_is_none(data):
    _pointer("stable", "2026.11.01.1")
    c = nrr._channel("stable")
    assert c["source_sha"] is None and c["source_sha_from"] is None


# ------------------------------------------------------- live + changes

def test_get_lists_live_commit_and_changes_since_beta(data, repo, client):
    _pointer("beta", "2026.11.20.2", {"source_sha": repo["base"]})
    _pointer("stable", "2026.11.17.2", {"source_sha": SHA_B})
    body = client["client"].get("/api/neo/releases").json()
    live = body["live"]
    assert live["sha"] == repo["head"]
    assert live["branch"] == "deploy"
    assert live["subject"].startswith("Merge selfmod/widget-2026-11-20")
    assert live["committed_at"].endswith("Z")
    assert live["in_channels"] == [] and body["beta_up_to_date"] is False
    since = body["since_beta"]
    assert since["base"] == repo["base"]
    # The catch-up merge is dropped; newest first.
    assert since["count"] == 2 and since["truncated"] is False
    first, second = since["items"]
    assert first["sha"] == repo["head"] and first["merge"] is True
    assert first["title"] == "Widget: the actual feature"   # the feature, not "Merge ..."
    assert first["branch"] == "selfmod/widget-2026-11-20"
    assert first["commits"] == 2
    assert first["approver"] == "boss@example.org"           # newest approval wins
    assert second == {"sha": repo["direct"], "title": "Direct fix on the deploy branch",
                      "branch": None, "at": second["at"], "merge": False, "commits": 1,
                      "approver": None}


def test_beta_up_to_date_when_beta_is_live(data, repo, client):
    _pointer("beta", "2026.11.20.3", {"source_sha": repo["head"]})
    _pointer("stable", "2026.11.20.3", {"source_sha": repo["head"][:12]})
    body = client["client"].get("/api/neo/releases").json()
    assert body["beta_up_to_date"] is True
    assert body["live"]["in_channels"] == ["beta", "stable"]
    assert body["since_beta"]["count"] == 0 and body["since_beta"]["items"] == []


def test_live_build_is_listed_among_artifacts(data, repo, client):
    _pointer("beta", "2026.11.20.2", {"source_sha": repo["base"]})
    (rj.out_dir() / "neo-2026.11.20.9.manifest.json").write_text(
        json.dumps({"source_sha": repo["head"]}))
    body = client["client"].get("/api/neo/releases").json()
    assert body["live"]["in_artifacts"] == ["2026.11.20.9"]


def test_changes_list_is_capped(data, repo, client, monkeypatch):
    monkeypatch.setattr(nrr, "CHANGES_LIMIT", 1)
    _pointer("beta", "2026.11.20.2", {"source_sha": repo["base"]})
    since = client["client"].get("/api/neo/releases").json()["since_beta"]
    assert since["count"] == 2 and len(since["items"]) == 1 and since["truncated"] is True


def test_unknown_beta_commit_does_not_break_the_page(data, repo, client):
    _pointer("beta", "2026.11.20.2", {"source_sha": "c" * 40})
    r = client["client"].get("/api/neo/releases")
    assert r.status_code == 200
    since = r.json()["since_beta"]
    assert since["unknown_base"] is True and since["items"] == [] and since["count"] is None


def test_git_failure_never_500s_the_pane(data, client, monkeypatch, tmp_path):
    monkeypatch.setattr(rj, "REPO", tmp_path / "not-a-repo")
    r = client["client"].get("/api/neo/releases")
    assert r.status_code == 200
    assert r.json()["live"] is None


def test_release_state_crash_is_contained(data, client, monkeypatch):
    def boom(_):
        raise RuntimeError("x")
    monkeypatch.setattr(nrr, "_release_state", boom)
    body = client["client"].get("/api/neo/releases").json()
    assert body["live"] is None and body["since_beta"] is None


# --------------------------------------------------------------- initiator

def test_browser_cut_is_recorded_as_browser(data, client):
    r = client["client"].post("/api/neo/releases/cut-beta", json={"sha": "abcdef1"})
    assert r.status_code == 202
    assert client["launched"] == [("cut-beta", "abcdef1", None, "a@example.org", "browser")]


def test_turn_token_cut_is_recorded_as_the_neo_task(data, client):
    from neo.web.turn_auth import INJECTED_MARK
    client["user"] = {"email": "a@example.org", INJECTED_MARK: 3625}
    client["client"].post("/api/neo/releases/cut-beta", json={"sha": "abcdef1"})
    (beta := rj.feed_dir() / "v1" / "channels" / "beta.history.jsonl").write_text(
        json.dumps({"version": "2026.11.20.2"}) + "\n")
    client["client"].post("/api/neo/releases/publish-stable", json={"version": "2026.11.20.2"})
    assert [x[4] for x in client["launched"]] == ["neo task 3625", "neo task 3625"]
    assert beta.exists()


def test_launch_records_via_on_the_queued_job_and_argv(data, monkeypatch):
    calls = []

    class P:
        returncode = 0
        stdout = "{}"
        stderr = ""
    monkeypatch.setattr(rj.subprocess, "run", lambda argv, **kw: calls.append(argv) or P())
    started = rj.launch_detached("cut-beta", sha="abcdef1", by="a@example.org",
                                 via="neo task 7")
    job = rj.read_job(started["job"])
    assert job["via"] == "neo task 7"
    argv = calls[0]
    assert argv[argv.index("--via") + 1] == "neo task 7"


def test_launch_without_via_keeps_the_old_shape(data, monkeypatch):
    calls = []

    class P:
        returncode = 0
        stdout = "{}"
        stderr = ""
    monkeypatch.setattr(rj.subprocess, "run", lambda argv, **kw: calls.append(argv) or P())
    started = rj.launch_detached("cut-beta", sha="abcdef1", by="a@example.org")
    assert "via" not in rj.read_job(started["job"])
    assert "--via" not in calls[0]


def test_run_keeps_via_on_the_job_record(data, monkeypatch):
    monkeypatch.setattr(rj, "publisher_enabled", lambda: False)  # refuses fast
    job = rj.run("cut-beta", sha="abcdef1", by="a@example.org", job_id="j-via",
                 via="browser")
    assert job["state"] == "refused"
    assert rj.read_job("j-via")["via"] == "browser"


def test_cli_parses_via(data, monkeypatch):
    seen = {}

    def fake_run(action, **kw):
        seen.update(kw, action=action)
        return {"state": "done"}
    monkeypatch.setattr(rj, "run", fake_run)
    assert rj.main(["cut-beta", "--sha", "abcdef1", "--via", "neo task 9"]) == 0
    assert seen["via"] == "neo task 9"


# ----------------------------------------------------------- commit links

@pytest.mark.parametrize("remote,want", [
    ("git@github.com:Acme/Neo.git", "https://github.com/Acme/Neo/commit/"),
    ("https://x-access-token:SECRET@github.com/Acme/Neo.git", "https://github.com/Acme/Neo/commit/"),
    ("https://github.com/Acme/neo-app", "https://github.com/Acme/neo-app/commit/"),
    ("https://gitlab.example.org/a/b.git", None),
])
def test_commit_url_base_never_carries_credentials(data, repo, client, remote, want):
    _git(repo["path"], "remote", "add", "origin", remote)
    _pointer("beta", "2026.11.20.2", {"source_sha": repo["base"]})
    body = client["client"].get("/api/neo/releases").json()
    assert body["commit_url_base"] == want
    assert "SECRET" not in json.dumps(body)
