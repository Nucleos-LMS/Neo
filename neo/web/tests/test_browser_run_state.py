"""Browser card run state: live / finished / died, computed by the server.

A finished run once looked live: the card read "Recorded" with a full scrub bar. neo.domain.browser_run_state
asks the manifest AND /proc (the recorder's pid + start time), and refuses
anything outside the task's attachments dir.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.domain import browser_run_state as brs  # noqa: E402


def _now_ms() -> int:
    return int(time.time() * 1000)


def _manifest(adir: Path, run: str, **kw) -> Path:
    adir.mkdir(parents=True, exist_ok=True)
    now = _now_ms()
    m = {
        "run": run, "title": "t", "live": True,
        "started_at": now - 385_000,
        "frames": [{"n": f"bw_{run}_00001.jpg", "t": now - 300_000},
                   {"n": f"bw_{run}_00002.jpg", "t": now - 2_000}],
        "updated_at": now - 2_000,
    }
    m.update(kw)
    p = adir / f"bw_{run}.json"
    p.write_text(json.dumps(m))
    return p


@pytest.fixture
def proc():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield p
    p.kill()
    p.wait()


def _ident(pid: int) -> dict:
    return {"pid": pid, "pid_start": brs.proc_start_ticks(pid),
            "pid_ns": brs.pid_namespace(pid)}


# --- verdicts ----------------------------------------------------------------

def test_live_recorder_with_fresh_frames_reads_live(tmp_path, proc):
    _manifest(tmp_path, "r1", **_ident(proc.pid))
    r = brs.run_state(tmp_path, "r1")
    assert r["state"] == "live"
    assert r["recorder_alive"] is True
    assert r["frames"] == 2
    assert r["age_secs"] is not None and r["age_secs"] < 30
    assert r["ended_at"] is None


def test_live_recorder_silent_for_long_reads_idle_not_dead(tmp_path, proc):
    old = _now_ms() - 20 * 60_000
    _manifest(tmp_path, "r1", updated_at=old,
              frames=[{"n": "bw_r1_00001.jpg", "t": old}], **_ident(proc.pid))
    r = brs.run_state(tmp_path, "r1")
    assert r["state"] == "idle"
    assert r["recorder_alive"] is True


def test_clean_finish_reads_finished_with_ended_at_and_duration(tmp_path):
    ended = _now_ms() - 30 * 60_000
    _manifest(tmp_path, "r1", live=False, ended_at=ended, outcome="done",
              pid=999_999_999, pid_start=1, pid_ns="pid:[1]")
    r = brs.run_state(tmp_path, "r1")
    assert r["state"] == "finished"
    assert r["ended_at"] == ended
    assert r["outcome"] == "done"
    assert 380_000 <= r["duration_ms"] <= 390_000


def test_finish_without_ended_at_falls_back_to_last_write(tmp_path):
    """A manifest from before ended_at existed still gets a time."""
    p = _manifest(tmp_path, "r1", live=False)
    m = json.loads(p.read_text())
    r = brs.run_state(tmp_path, "r1")
    assert r["state"] == "finished"
    assert r["ended_at"] == max(m["updated_at"], m["frames"][-1]["t"])
    assert r["outcome"] == "done"   # no outcome field = success


def test_failed_finish_keeps_its_outcome(tmp_path):
    _manifest(tmp_path, "r1", live=False, outcome="failed", error="boom",
              ended_at=_now_ms())
    r = brs.run_state(tmp_path, "r1")
    assert r["state"] == "finished" and r["outcome"] == "failed"
    assert r["error"] == "boom"


def test_recorder_gone_without_finish_reads_died(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    ident = _ident(p.pid)
    p.wait()
    assert ident["pid_start"] is not None
    _manifest(tmp_path, "r1", **ident)
    r = brs.run_state(tmp_path, "r1")
    assert r["state"] == "died"
    assert r["recorder_alive"] is False
    assert r["ended_at"] == r["last_activity_at"]


def test_died_even_when_the_last_write_was_seconds_ago(tmp_path):
    """Freshness never overrides /proc: a killed recorder is dead NOW."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    ident = _ident(p.pid)
    p.wait()
    _manifest(tmp_path, "r1", updated_at=_now_ms(), **ident)
    assert brs.run_state(tmp_path, "r1")["state"] == "died"


def test_a_recycled_pid_is_not_the_recorder(tmp_path, proc):
    ident = _ident(proc.pid)
    ident["pid_start"] = ident["pid_start"] - 1   # same pid, other process
    _manifest(tmp_path, "r1", **ident)
    assert brs.run_state(tmp_path, "r1")["state"] == "died"


def test_a_zombie_recorder_is_dead(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    ident = None
    for _ in range(100):
        stat = Path(f"/proc/{p.pid}/stat").read_text()
        if stat[stat.rindex(")") + 2] == "Z":
            ident = {"pid": p.pid, "pid_start": brs.proc_start_ticks(p.pid),
                     "pid_ns": brs.pid_namespace(p.pid)}
            break
        time.sleep(0.02)
    try:
        assert ident, "child never became a zombie"
        _manifest(tmp_path, "r1", **ident)
        assert brs.run_state(tmp_path, "r1")["state"] == "died"
    finally:
        p.wait()


def test_unverifiable_recorder_is_live_while_fresh_then_stale(tmp_path, proc):
    """No pid (old manifest) or another pid namespace: never a confident
    'died' the server could not check."""
    _manifest(tmp_path, "r1")
    assert brs.run_state(tmp_path, "r1")["state"] == "live"
    old = _now_ms() - 10 * 60_000
    _manifest(tmp_path, "r2", updated_at=old,
              frames=[{"n": "bw_r2_00001.jpg", "t": old}])
    r = brs.run_state(tmp_path, "r2")
    assert r["state"] == "stale" and r["recorder_alive"] is None
    ident = _ident(proc.pid)
    ident["pid_ns"] = "pid:[1]"
    _manifest(tmp_path, "r3", updated_at=old,
              frames=[{"n": "bw_r3_00001.jpg", "t": old}], **ident)
    assert brs.run_state(tmp_path, "r3")["state"] == "stale"


def test_missing_manifest_is_none(tmp_path):
    assert brs.run_state(tmp_path, "nope") is None


# --- the recorder stamps what the server checks ---------------------------------

def test_recorder_writes_identity_and_ended_at(tmp_path, monkeypatch):
    from neo.domain import browser_recorder as br
    monkeypatch.setattr(br.BrowserRecorder, "_announce", lambda self: None)
    rec = br.BrowserRecorder(tmp_path, run_id="mine")
    r = brs.run_state(tmp_path, "mine")
    assert r["state"] == "live" and r["recorder_alive"] is True
    rec.finish()
    m = json.loads((tmp_path / "bw_mine.json").read_text())
    assert m["ended_at"] and not m["live"]
    r = brs.run_state(tmp_path, "mine")
    assert r["state"] == "finished" and r["ended_at"] == m["ended_at"]
    # Resuming the run makes it live again (ended_at cleared).
    br.BrowserRecorder(tmp_path, run_id="mine")
    assert brs.run_state(tmp_path, "mine")["state"] == "live"
    assert json.loads((tmp_path / "bw_mine.json").read_text())["ended_at"] is None


# --- scope ------------------------------------------------------------------------

@pytest.mark.parametrize("run", ["../x", "..", "a/../../b", "/etc/passwd", "a/b",
                                 "", ".hidden", "a\x00b", "x" * 200, "a..b"])
def test_bad_run_ids_are_refused(tmp_path, run):
    with pytest.raises(brs.RunStateRefused):
        brs.run_state(tmp_path, run)


def test_a_symlinked_manifest_out_of_the_task_is_refused(tmp_path):
    other = tmp_path / "other"
    _manifest(other, "theirs")
    adir = tmp_path / "mine"
    adir.mkdir()
    (adir / "bw_theirs.json").symlink_to(other / "bw_theirs.json")
    with pytest.raises(brs.RunStateRefused):
        brs.run_state(adir, "theirs")


# --- the route: login-gated, task-scoped ----------------------------------------

pytest.importorskip("authlib")
from fastapi.testclient import TestClient  # noqa: E402

OWNER = "alex@example.com"
STRANGER = "stranger@example.com"


class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "runstate.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{OWNER},{STRANGER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret")
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://echo.example.test")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    import neo.web.routes.api as api_mod
    import neo.web.routes.tasks as tasks_mod
    ws = lambda t: tmp_path / f"task-{t['task_number']}"  # noqa: E731
    monkeypatch.setattr(api_mod, "_resolve_workspace", ws)
    monkeypatch.setattr(tasks_mod, "_resolve_workspace", ws)
    a = vulcan_app_mod.create_app()
    now = int(time.time())
    n, _ = a.state.store.get_or_create_task(
        thread_ts=f"thr-{now}", session_uuid="s", conversation_id="c",
        local_task_id="1", user_message="run", now=now,
        task_kind="dm_claude", owner_email=OWNER)
    _manifest(tmp_path / f"task-{n}" / "attachments", "auto-1", live=False,
              ended_at=_now_ms() - 60_000)
    # Another task's run, which task n must never reach.
    _manifest(tmp_path / "task-999" / "attachments", "secret")
    a.state.task_n = n
    return a


def _client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email):
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def test_route_owner_gets_the_state(app):
    c = _client(app)
    _login(c, app, OWNER)
    r = c.get(f"/api/tasks/{app.state.task_n}/browser-runs/auto-1/state")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "finished"
    assert r.headers["cache-control"] == "no-store"
    r = c.get(f"/api/tasks/{app.state.task_n}/browser-runs/nope/state")
    assert r.status_code == 404


def test_route_refuses_traversal(app):
    c = _client(app)
    _login(c, app, OWNER)
    n = app.state.task_n
    assert c.get(f"/api/tasks/{n}/browser-runs/a..b/state").status_code == 400
    assert c.get(f"/api/tasks/{n}/browser-runs/..%2F..%2Ftask-999%2Fattachments%2Fsecret/state"
                 ).status_code in (400, 404)
    assert c.get(f"/api/tasks/{n}/browser-runs/%2E%2E/state").status_code in (400, 404)
    # The other task's run is not reachable by name from this task.
    assert c.get(f"/api/tasks/{n}/browser-runs/secret/state").status_code == 404


def test_route_is_login_gated_and_task_scoped(app):
    n = app.state.task_n
    assert _client(app).get(f"/api/tasks/{n}/browser-runs/auto-1/state").status_code == 401
    c = _client(app)
    _login(c, app, STRANGER)
    assert c.get(f"/api/tasks/{n}/browser-runs/auto-1/state").status_code == 404
