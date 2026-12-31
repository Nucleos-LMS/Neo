"""Progress-card job liveness: computed by the server, scoped to ONE task.

A card stuck at 63% must answer: is the job alive, hung or dead? A feed's
own "updated" stamp is written by the feed writer, not the
job, so it cannot answer that. neo.core.job_liveness asks /proc and the
detach job's own files, and refuses anything outside the task's workspace.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import job_liveness as jl  # noqa: E402


def _job(ws: Path, name: str) -> Path:
    jd = ws / ".echo-jobs" / name
    jd.mkdir(parents=True)
    (jd / "log").write_text("start\n")
    (jd / "job.json").write_text('{"started_at": %d}' % (int(time.time()) - 600))
    return jd


def _assert_up(p: subprocess.Popen) -> None:
    """The stand-in runner must still be running when liveness is asked.
    If it is not, the failure is the FIXTURE's, and it says so, rather than
    surfacing as an opaque ``assert False is True`` on ``r["alive"]``."""
    rc = p.poll()
    assert rc is None, f"stand-in runner pid {p.pid} exited early (rc={rc})"


@pytest.fixture
def runner(tmp_path):
    """A live process that looks exactly like `detach.py _run <jobdir>`.

    Shaped like a REAL runner so nothing else in the suite can reach it (a
    one-off CI failure: ``alive`` read False on the second test
    to use this fixture while the first passed):

    * its own session, as detach.py starts every runner, so a signal meant
      for pytest's process group never lands on it;
    * cwd inside the test's own workspace, not the repo root, so a
      cwd-scoped process sweep (task_lifecycle's rule 2) cannot match it;
    * ``-I -S``: no PYTHON* env or site hooks leaked by an earlier test can
      make the interpreter die on startup.
    """
    jd = _job(tmp_path, "work-1")
    p = subprocess.Popen([sys.executable, "-I", "-S", "-c",
                          "import time; time.sleep(120)", "_run", str(jd)],
                         cwd=str(tmp_path), start_new_session=True,
                         stdin=subprocess.DEVNULL)
    (jd / "pid").write_text(str(p.pid))
    _assert_up(p)
    yield tmp_path, jd, p
    p.kill()
    p.wait()


def test_alive_runner_reads_running_with_age_and_activity(runner):
    ws, jd, _ = runner
    r = jl.liveness(ws, "work-1")
    assert r["alive"] is True and r["pid_exists"] is True
    assert r["state"] == "running"
    assert 590 <= r["running_secs"] <= 700
    assert r["last_activity_secs"] is not None and r["last_activity_secs"] < 60


def test_alive_but_silent_for_15min_reads_hung(runner):
    """Started an hour ago, logged work until 20 minutes ago, then nothing."""
    ws, jd, p = runner
    now = time.time()  # ONE clock read: every age below is relative to it
    (jd / "job.json").write_text('{"started_at": %d}' % (int(now) - 3600))
    old = now - 20 * 60
    os.utime(jd / "log", (old, old))
    _assert_up(p)
    r = jl.liveness(ws, "work-1", now=now)
    assert r["alive"] is True, r
    assert r["state"] == "hung", r
    assert r["last_activity_secs"] == 20 * 60


def test_a_log_with_only_the_start_header_is_no_signal_not_hung(runner):
    """one task's lane jobs: alive, working elsewhere, log untouched since
    the runner's start line. That is "no activity signal", never "hung"."""
    ws, jd, _ = runner
    started = time.time() - 60 * 60
    (jd / "job.json").write_text('{"started_at": %d}' % int(started))
    os.utime(jd / "log", (started + 1, started + 1))
    r = jl.liveness(ws, "work-1")
    assert r["state"] == "running"
    assert r["last_activity_secs"] is None


def test_a_fresh_watch_path_keeps_a_quiet_log_from_reading_hung(runner):
    ws, jd, _ = runner
    (jd / "job.json").write_text('{"started_at": %d}' % (int(time.time()) - 3600))
    old = time.time() - 20 * 60
    os.utime(jd / "log", (old, old))
    (ws / "lanes" / "x").mkdir(parents=True)
    (ws / "lanes" / "x" / "frame.png").write_bytes(b"x")
    r = jl.liveness(ws, "work-1", ["lanes/x"])
    assert r["state"] == "running"
    assert r["last_activity_secs"] < 60


def test_gone_process_without_exit_reads_stopped(tmp_path):
    jd = _job(tmp_path, "killed")
    p = subprocess.Popen([sys.executable, "-c", "pass", "_run", str(jd)])
    p.wait()
    (jd / "pid").write_text(str(p.pid))
    r = jl.liveness(tmp_path, "killed")
    assert r["alive"] is False and r["state"] == "stopped" and r["exit"] is None


def test_nonzero_exit_reads_stopped_with_the_code(tmp_path):
    jd = _job(tmp_path, "failed")
    (jd / "pid").write_text("999999999")
    (jd / "exit").write_text("3\n")
    (jd / "DONE").write_text("1\n")
    r = jl.liveness(tmp_path, "failed")
    assert r["state"] == "stopped" and r["exit"] == 3 and r["done"] is True


def test_clean_exit_reads_finished(tmp_path):
    jd = _job(tmp_path, "ok")
    (jd / "pid").write_text("999999999")
    (jd / "exit").write_text("0\n")
    (jd / "DONE").write_text("1\n")
    assert jl.liveness(tmp_path, "ok")["state"] == "finished"


def test_a_recycled_pid_is_not_this_jobs_runner(tmp_path):
    """The pid file outlives the job; the pid now belongs to someone else."""
    jd = _job(tmp_path, "recycled")
    (jd / "pid").write_text(str(os.getpid()))  # pytest, alive, not a runner
    r = jl.liveness(tmp_path, "recycled")
    assert r["pid_exists"] is False and r["alive"] is False
    assert r["state"] == "stopped"


@pytest.mark.parametrize("name", ["../other/.echo-jobs/x", "a/b", "..", "/etc",
                                  ".hidden", "x" * 80, ""])
def test_bad_job_names_are_refused(tmp_path, name):
    if not name:
        # empty = no job; only watch/updated apply
        assert jl.liveness(tmp_path, name)["state"] == "unknown"
        return
    with pytest.raises(jl.LivenessRefused):
        jl.liveness(tmp_path, name)


@pytest.mark.parametrize("rel", ["../other-task/attachments", "/etc/passwd",
                                 "a/../../x", "..\\x"])
def test_watch_paths_outside_the_workspace_are_refused(tmp_path, rel):
    ws = tmp_path / "task-1"
    ws.mkdir()
    with pytest.raises(jl.LivenessRefused):
        jl.liveness(ws, None, [rel])


def test_a_symlink_out_of_the_workspace_is_refused(tmp_path):
    ws = tmp_path / "task-1"
    ws.mkdir()
    other = tmp_path / "task-2"
    other.mkdir()
    (ws / "peek").symlink_to(other)
    with pytest.raises(jl.LivenessRefused):
        jl.liveness(ws, None, ["peek"])


def test_a_symlinked_jobs_dir_out_of_the_workspace_is_refused(tmp_path):
    ws = tmp_path / "task-1"
    ws.mkdir()
    other = tmp_path / "task-2" / ".echo-jobs"
    _job(tmp_path / "task-2", "theirs")
    (ws / ".echo-jobs").symlink_to(other)
    with pytest.raises(jl.LivenessRefused):
        jl.liveness(ws, "theirs")


# --- the route: login-gated, task-scoped ------------------------------------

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
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "liveness.db"))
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
    api_mod._liveness_cache.clear()
    monkeypatch.setattr(api_mod, "_resolve_workspace", ws)
    monkeypatch.setattr(tasks_mod, "_resolve_workspace", ws)
    a = vulcan_app_mod.create_app()
    now = int(time.time())
    n, _ = a.state.store.get_or_create_task(
        thread_ts=f"thr-{now}", session_uuid="s", conversation_id="c",
        local_task_id="1", user_message="job", now=now,
        task_kind="dm_claude", owner_email=OWNER)
    d = tmp_path / f"task-{n}"
    d.mkdir()
    jd = _job(d, "j1")
    (jd / "pid").write_text("999999999")
    (jd / "exit").write_text("0\n")
    (jd / "DONE").write_text("1\n")
    a.state.task_n = n
    for who in (OWNER, STRANGER):
        _login(_client(a), a, who)
    return a


def _client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email):
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def test_route_owner_gets_the_block(app):
    c = _client(app)
    _login(c, app, OWNER)
    r = c.get(f"/api/tasks/{app.state.task_n}/job-liveness?job=j1")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "finished"
    assert r.headers["cache-control"] == "no-store"


def test_route_refuses_traversal_with_400(app):
    c = _client(app)
    _login(c, app, OWNER)
    n = app.state.task_n
    assert c.get(f"/api/tasks/{n}/job-liveness?job=../x").status_code == 400
    assert c.get(f"/api/tasks/{n}/job-liveness?job=j1&watch=../../etc").status_code == 400
    assert c.get(f"/api/tasks/{n}/job-liveness?watch=/etc/passwd").status_code == 400


def test_route_is_login_gated_and_task_scoped(app):
    n = app.state.task_n
    assert _client(app).get(f"/api/tasks/{n}/job-liveness?job=j1").status_code == 401
    c = _client(app)
    _login(c, app, STRANGER)
    assert c.get(f"/api/tasks/{n}/job-liveness?job=j1").status_code == 404


# --- the 3s cache: one walk per (task, job, watch), auth per call --


def _count_liveness(monkeypatch):
    calls = []
    real = jl.liveness

    def counting(ws, job=None, watch=None):
        calls.append((job, tuple(watch or ())))
        return real(ws, job, watch)

    monkeypatch.setattr(jl, "liveness", counting)
    return calls


def test_route_caches_the_walk_for_a_few_seconds(app, monkeypatch):
    calls = _count_liveness(monkeypatch)
    c = _client(app)
    _login(c, app, OWNER)
    n = app.state.task_n
    for _ in range(20):
        r = c.get(f"/api/tasks/{n}/job-liveness?job=j1")
        assert r.status_code == 200 and r.json()["state"] == "finished"
    # 20 opens of the same card inside the TTL = ONE /proc + file walk.
    assert len(calls) == 1
    # A different watch set is a different key.
    assert c.get(f"/api/tasks/{n}/job-liveness?job=j1&watch=out").status_code == 200
    assert len(calls) == 2


def test_cache_expires_after_the_ttl(app, monkeypatch):
    import neo.web.routes.api as api_mod
    calls = _count_liveness(monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(api_mod, "_liveness_clock", lambda: clock[0])
    c = _client(app)
    _login(c, app, OWNER)
    n = app.state.task_n
    c.get(f"/api/tasks/{n}/job-liveness?job=j1")
    clock[0] += api_mod.LIVENESS_CACHE_TTL_SECS - 0.5
    c.get(f"/api/tasks/{n}/job-liveness?job=j1")
    assert len(calls) == 1
    clock[0] += 1.0
    c.get(f"/api/tasks/{n}/job-liveness?job=j1")
    assert len(calls) == 2


def test_a_cached_answer_never_skips_the_access_check(app, monkeypatch):
    calls = _count_liveness(monkeypatch)
    n = app.state.task_n
    owner = _client(app)
    _login(owner, app, OWNER)
    assert owner.get(f"/api/tasks/{n}/job-liveness?job=j1").status_code == 200
    stranger = _client(app)
    _login(stranger, app, STRANGER)
    assert stranger.get(f"/api/tasks/{n}/job-liveness?job=j1").status_code == 404
    assert _client(app).get(f"/api/tasks/{n}/job-liveness?job=j1").status_code == 401
    assert len(calls) == 1
