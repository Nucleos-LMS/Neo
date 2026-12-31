"""The per-task worker panel: GET /api/tasks/{n}/workers ``items``
and POST /api/tasks/{n}/workers/{id}/stop.

Avery: "tasks have browser tabs and devices which can be viewed per
thread, and they have workers. There should be an icon to open a worker panel
in a task." The panel unions the turn, detach jobs and background Pane Pilot
runs. Two guards matter and are pinned here: a job is listed ONLY under the
task its job.json names, and Stop signals ONLY a pid that /proc still shows is
that job's detach runner.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import task_workers as tw  # noqa: E402


def _job(owner: Path, name: str, *, task, state="running", started=None,
         log="=== start: ['x']\nworking on step 3\n", finished=None, exit_rc=None,
         done=False) -> Path:
    jd = owner / ".echo-jobs" / name
    jd.mkdir(parents=True)
    meta = {"name": name, "cmd": ["x"], "state": state,
            "created_at": int(time.time()) - 700,
            "started_at": started if started is not None else int(time.time()) - 600}
    if task is not None:
        meta["task_number"] = task
    if finished:
        meta["finished_at"] = finished
    (jd / "job.json").write_text(json.dumps(meta))
    (jd / "log").write_text(log)
    if exit_rc is not None:
        (jd / "exit").write_text(f"{exit_rc}\n")
    if done:
        (jd / "DONE").write_text("1\n")
    return jd


def _spawn_runner(jd: Path) -> subprocess.Popen:
    """A live process that looks exactly like `detach.py _run <jobdir>`, in
    its own session like the real runner (start_new_session=True)."""
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                          "_run", str(jd)], start_new_session=True)
    (jd / "pid").write_text(str(p.pid))
    return p


@pytest.fixture
def procs():
    ps: list[subprocess.Popen] = []
    yield ps
    for p in ps:
        try:
            p.kill()
            p.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass


@pytest.fixture(autouse=True)
def _fresh_cache():
    tw._ROOT_CACHE.clear()
    yield
    tw._ROOT_CACHE.clear()


# --------------------------------------------------------------- the union

def test_union_of_turn_jobs_and_pane_sorted_live_first(tmp_path, procs):
    ws = tmp_path / "ws"
    live = _job(ws, "build-1", task=7)
    procs.append(_spawn_runner(live))
    _job(ws, "old-1", task=7, finished=int(time.time()) - 300, exit_rc=0, done=True,
         log="=== start: ['x']\nall 12 lanes passed\n=== 2026 exit=0\n")
    pane = {"id": "ab12", "goal": "Sign in to Read.AI", "state": "waiting_on_you",
            "started": int(time.time()) - 30,
            "result": {"needs_human": "Enter the code sent to your phone"}}
    items = tw.collect({"task_number": 7}, ages=[(4242, 90)], inflight=None,
                       workspace=ws, pilot_runs=[pane])
    kinds = [(i["kind"], i["status"]) for i in items]
    assert ("turn", "running") in kinds
    assert ("job", "running") in kinds
    assert ("job", "done") in kinds
    assert ("pane", "waiting_you") in kinds
    # waiting_you leads, finished trails.
    assert items[0]["status"] == "waiting_you"
    assert items[-1]["status"] == "done"
    run = next(i for i in items if i["id"] == "job:build-1")
    assert run["last_line"] == "working on step 3"
    assert run["stoppable"] is True
    for it in items:
        assert set(("id", "kind", "name", "status", "started_at", "last_activity_at",
                    "last_line", "cost_usd", "device", "tab")) <= set(it)
        assert it["status"] in tw.STATUSES


def test_finished_jobs_drop_after_24h(tmp_path):
    ws = tmp_path / "ws"
    _job(ws, "ancient", task=7, started=int(time.time()) - 3 * 86400,
         finished=int(time.time()) - 2 * 86400, exit_rc=0, done=True)
    items = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws)
    assert items == []


def test_inflight_turn_without_a_worker_process_still_shows(tmp_path):
    items = tw.collect({"task_number": 7}, ages=[], inflight={"started_at": int(time.time()) - 5},
                       workspace=tmp_path)
    assert [i["id"] for i in items] == ["turn:current"]


def test_quiet_turn_reads_possibly_hung(tmp_path):
    jsonl = tmp_path / "run.jsonl"
    jsonl.write_text(json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash"}]}}) + "\n")
    old = time.time() - 40 * 60
    os.utime(jsonl, (old, old))
    items = tw.collect({"task_number": 7, "result_jsonl_path": str(jsonl)},
                       ages=[(11, 3000)], inflight=None, workspace=tmp_path)
    assert items[0]["status"] == "possibly_hung"
    assert items[0]["last_line"] == "Using Bash"


# ------------------------------------------------------------ task scoping

def test_job_of_task_a_never_listed_under_task_b(tmp_path):
    """Same workspace AND same global root: task B sees none of task A's."""
    ws = tmp_path / "ws"
    _job(ws, "a-in-ws", task=100)
    groot_owner = tmp_path / "home"
    _job(groot_owner, "a-global", task=100)
    _job(groot_owner, "b-global", task=200)
    roots = [groot_owner / ".echo-jobs"]

    b = tw.collect({"task_number": 200}, ages=[], inflight=None, workspace=ws,
                   extra_roots=roots)
    assert {i["id"] for i in b} == {"job:b-global"}
    a = tw.collect({"task_number": 100}, ages=[], inflight=None, workspace=ws,
                   extra_roots=roots)
    assert {i["id"] for i in a} == {"job:a-in-ws", "job:a-global"}
    # And Stop cannot reach across either.
    assert tw.find_job(200, "a-in-ws", ws, roots) is None
    assert tw.find_job(200, "a-global", ws, roots) is None


def test_unlabelled_job_belongs_only_to_its_own_workspace(tmp_path):
    ws = tmp_path / "ws"
    _job(ws, "nolabel", task=None)
    owner = tmp_path / "home"
    _job(owner, "nolabel-global", task=None)
    items = tw.collect({"task_number": 5}, ages=[], inflight=None, workspace=ws,
                       extra_roots=[owner / ".echo-jobs"])
    assert {i["id"] for i in items} == {"job:nolabel"}


# --------------------------------------------------------------- redaction

@pytest.mark.parametrize("line,secret", [
    ("calling api with token=abcdef1234567890abcdef", "abcdef1234567890abcdef"),
    ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payloadpart123", "payloadpart123"),
    ("got key sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAAAAAA", "AAAAAAAAAAAAAAAAAAAA"),
    ("slack xoxb-1234567890-abcdefghijkl", "abcdefghijkl"),
    ("password: hunter2hunter2", "hunter2hunter2"),
    ("blob 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08", "9f86d081884c7d65"),
])
def test_last_line_never_leaks_a_secret(tmp_path, line, secret):
    ws = tmp_path / "ws"
    _job(ws, "leaky", task=7, log=f"=== start: ['x']\n{line}\n")
    items = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws)
    out = items[0]["last_line"]
    assert secret not in out and "[REDACTED]" in out


def test_runner_start_header_is_never_the_last_line(tmp_path):
    """The `=== start: [cmd]` line carries the whole argv."""
    ws = tmp_path / "ws"
    _job(ws, "quiet", task=7, log="=== 2026 start: ['curl', '-H', 'x']\n")
    assert tw.collect({"task_number": 7}, ages=[], inflight=None,
                      workspace=ws)[0]["last_line"] is None


def test_last_line_is_clipped_to_200():
    assert len(tw._clip("word " * 200)) <= tw.LAST_LINE_MAX


# -------------------------------------------------------------------- stop

def test_stop_signals_the_live_runner(tmp_path, procs):
    jd = _job(tmp_path, "stopme", task=7)
    p = _spawn_runner(jd)
    procs.append(p)
    res = tw.stop_job(jd)
    assert res["pid"] == p.pid and res["group"] is True
    assert p.wait(timeout=5) == -signal.SIGTERM


def test_stop_refuses_a_pid_that_is_no_longer_this_job(tmp_path, procs):
    """A recycled pid: the pid file names a live process that is NOT this
    job's runner. It must survive."""
    jd = _job(tmp_path, "recycled", task=7)
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                start_new_session=True)
    procs.append(stranger)
    (jd / "pid").write_text(str(stranger.pid))
    with pytest.raises(tw.StopRefused) as e:
        tw.stop_job(jd)
    assert e.value.reason == "pid_not_this_job"
    time.sleep(0.2)
    assert stranger.poll() is None


def test_stop_refuses_another_jobs_runner(tmp_path, procs):
    """The pid file points at a REAL runner, but of a different job dir."""
    other = _job(tmp_path, "other", task=7)
    p = _spawn_runner(other)
    procs.append(p)
    jd = _job(tmp_path, "mine", task=7)
    (jd / "pid").write_text(str(p.pid))
    with pytest.raises(tw.StopRefused):
        tw.stop_job(jd)
    assert p.poll() is None


def test_stop_refuses_a_finished_job(tmp_path):
    jd = _job(tmp_path, "gone", task=7)
    p = subprocess.Popen([sys.executable, "-c", "pass", "_run", str(jd)])
    p.wait()
    (jd / "pid").write_text(str(p.pid))
    with pytest.raises(tw.StopRefused) as e:
        tw.stop_job(jd)
    assert e.value.reason in ("not_running", "pid_not_this_job")


def test_stop_refuses_a_queued_job(tmp_path):
    jd = _job(tmp_path, "queued", task=7, state="queued")
    with pytest.raises(tw.StopRefused) as e:
        tw.stop_job(jd)
    assert e.value.reason == "no_pid"


# --------------------------------------------------------- the HTTP routes

fastapi = pytest.importorskip("fastapi")


class _Req:
    def __init__(self, email="owner@example.com"):
        self.session = {"user": {"email": email}}
        self.query_params = {}


@pytest.fixture
def route(tmp_path, monkeypatch):
    from neo.web.routes import api, tasks as tasks_mod

    ws = tmp_path / "ws"
    ws.mkdir()
    state = {"ages": [], "task": {"task_number": 7, "owner_email": "owner@example.com"},
             "access": True, "stopped": []}

    class _Base:
        def get_task(self, n):
            return dict(state["task"], task_number=n) if n == 7 else None

        def get_turn_inflight(self, n):
            return None

    monkeypatch.setattr(api, "_user_from_session", lambda r: {"email": "owner@example.com"})
    monkeypatch.setattr(api, "_scoped_store", lambda r: _Base())
    monkeypatch.setattr(api, "_can_access", lambda t, r: state["access"])
    monkeypatch.setattr(api, "_resolve_workspace", lambda t: ws)
    monkeypatch.setattr(tasks_mod, "_live_worker_ages", lambda n: state["ages"])
    monkeypatch.setattr(api, "stop_task_run",
                        lambda b, n, t, who: state["stopped"].append(n) or 2)
    monkeypatch.setenv("NEO_WORKER_JOB_ROOTS", "")
    return api, ws, state


def _json(resp):
    return json.loads(resp.body)


def test_route_keeps_old_fields_and_adds_items(route):
    api, ws, state = route
    _job(ws, "j1", task=7)
    state["ages"] = [(99, 10)]
    out = _json(api.api_task_workers(7, _Req()))
    assert out["workers"] == [{"pid": 99, "age_secs": 10}]
    assert out["scan_failed"] is False and out["inflight"] is False
    assert {i["id"] for i in out["items"]} == {"turn:99", "job:j1"}


def test_route_scan_failed_is_reported_never_as_none(route):
    """FAIL CLOSED: a failed /proc scan is scan_failed=True, not an empty
    list a UI could render as 'no workers'."""
    api, ws, state = route
    state["ages"] = None
    out = _json(api.api_task_workers(7, _Req()))
    assert out["scan_failed"] is True
    assert not any(i["kind"] == "turn" for i in out["items"])


def test_route_hides_a_task_you_cannot_access(route):
    api, ws, state = route
    state["access"] = False
    assert api.api_task_workers(7, _Req()).status_code == 404
    assert api.api_task_worker_stop(7, "job:x", _Req()).status_code == 404


def test_route_stop_job_and_refusals(route, procs):
    api, ws, state = route
    jd = _job(ws, "live", task=7)
    p = _spawn_runner(jd)
    procs.append(p)
    r = api.api_task_worker_stop(7, "job:live", _Req())
    assert r.status_code == 200 and _json(r)["pid"] == p.pid
    assert p.wait(timeout=5) == -signal.SIGTERM
    # Now the pid is gone: refused, 409.
    assert api.api_task_worker_stop(7, "job:live", _Req()).status_code == 409
    # Another task's job is not found from here.
    _job(ws, "theirs", task=8)
    assert api.api_task_worker_stop(7, "job:theirs", _Req()).status_code == 404
    # A pane run id that is not the viewer's live run on this task: 404.
    assert api.api_task_worker_stop(7, "pane:ab", _Req()).status_code == 404


def test_route_turn_stop_is_the_task_stop(route):
    api, ws, state = route
    r = api.api_task_worker_stop(7, "turn:current", _Req())
    assert _json(r)["kind"] == "turn" and state["stopped"] == [7]
