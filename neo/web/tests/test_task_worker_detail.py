"""The worker detail drill-in: GET /api/tasks/{n}/workers/{id}.

Avery: "should you be able to click into a workers detail page?
What would be there?" Two guards are pinned here and mutation-tested: the
route has the list's SCOPE (a task the viewer cannot see is 404), and the id
must be one the task's own list returns (a job of another task, a path, a
made-up id: 404). Everything shown goes through the tile redaction; the
canaries below are generated at run time, so no token-shaped literal ships.
"""
from __future__ import annotations

import json
import os
import secrets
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


def _job(owner: Path, name: str, *, task, cmd=None, log="", started=None,
         finished=None, exit_rc=None, done=False, cwd=None) -> Path:
    jd = owner / ".echo-jobs" / name
    jd.mkdir(parents=True)
    meta = {"name": name, "cmd": cmd or ["x"], "state": "running",
            "created_at": int(time.time()) - 700,
            "started_at": started if started is not None else int(time.time()) - 600}
    if cwd:
        meta["cwd"] = str(cwd)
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


def _finished(owner, name, *, task=7, rc=0, **kw):
    return _job(owner, name, task=task, finished=int(time.time()) - 30,
                exit_rc=rc, done=True, **kw)


def _spawn_runner(jd: Path) -> subprocess.Popen:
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
def _fresh_cache(monkeypatch):
    monkeypatch.setenv("NEO_WORKER_JOB_ROOTS", "")
    tw._ROOT_CACHE.clear()
    yield
    tw._ROOT_CACHE.clear()


def _canaries() -> dict:
    """Secret- and path-shaped strings made fresh per run."""
    h = secrets.token_hex
    return {
        "anthropic": "sk-ant-api03-" + secrets.token_urlsafe(48),
        "github": "ghp_" + h(18),
        "kv": h(6),                        # shown as token=<kv>
        "bearer": h(12),                   # shown as Bearer <bearer>
        "root_dir": "r" + h(5),            # a dir under root's home
        "home_dir": "u" + h(5),            # a dir under /home
    }


def _secret_text(c: dict) -> str:
    return (f"key {c['anthropic']} gh {c['github']} token={c['kv']} "
            f"Authorization: Bearer {c['bearer']} "
            f"wrote /root/{c['root_dir']}/deep/state.txt and /home/{c['home_dir']}/.ssh/id")  # install-path-ok: redaction canary under an OS home dir, not an install path


def _assert_clean(blob: str, c: dict):
    for k in ("anthropic", "github", "bearer", "root_dir", "home_dir"):
        assert c[k] not in blob, f"{k} canary leaked"
    assert f"token={c['kv']}" not in blob
    assert "/root/" not in blob and "/home/" not in blob  # install-path-ok: redaction canary under an OS home dir, not an install path


def _detail(ws, wid, task=7, **kw):
    return tw.detail({"task_number": task}, wid, ages=[], inflight=None,
                     workspace=ws, **kw)


# ------------------------------------------------------------- the id guard

def test_detail_resolves_only_ids_the_list_returns(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "mine", log="all good\n")
    _finished(ws, "theirs", task=8, log="other task\n")
    shared = tmp_path / "shared" / ".echo-jobs"
    shared.mkdir(parents=True)
    _finished(tmp_path / "shared", "shared-theirs", task=9, log="x\n")
    assert _detail(ws, "job:mine")["item"]["id"] == "job:mine"
    for wid in ("job:theirs", "job:shared-theirs", "job:../theirs", "job:../../ws",
                "job:", "job:mine/../theirs", "mine", "turn:1", "pane:zz", "job:MINE"):
        assert _detail(ws, wid, extra_roots=[shared]) is None, wid


def test_detail_for_a_turn_and_a_pane(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    d = tw.detail({"task_number": 7}, "turn:4242", ages=[(4242, 90)], inflight=None,
                  workspace=ws)
    assert d["item"]["kind"] == "turn" and d["log"] == []
    run = {"id": "ab12", "goal": "Check the example dashboard", "state": "running",
           "started": int(time.time()) - 30, "device": "Laptop A", "site": "example.com"}
    d = _detail(ws, "pane:ab12", pilot_runs=[run])
    assert d["pane"] == {"goal": "Check the example dashboard", "device": "Laptop A",
                         "site": "example.com", "summary": None}
    assert _detail(ws, "pane:ab13", pilot_runs=[run]) is None


# ------------------------------------------------------------------ content

def test_brief_script_log_and_empty_hint_for_a_claude_print_job(tmp_path, procs):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "BRIEF.md").write_text("\n".join(f"brief line {i}" for i in range(60)))
    (ws / "go.sh").write_text('#!/bin/bash\nclaude -p --model m "$(cat BRIEF.md)"\n')
    jd = _job(ws, "brief-job", task=7, cmd=["bash", "go.sh"], cwd=ws,
              log="=== 2026 start: ['bash', 'go.sh']\n")
    procs.append(_spawn_runner(jd))
    d = _detail(ws, "job:brief-job")
    assert d["command"] == "bash go.sh"
    assert d["script"]["name"] == "go.sh"
    assert d["brief"]["name"] == "BRIEF.md"
    assert len(d["brief"]["lines"]) == tw.BRIEF_LINES and d["brief"]["truncated"]
    assert d["log"] == []                 # the runner's start header is dropped
    assert d["log_empty_hint"] is True
    assert d["item"]["last_line"] == "Running"   # tile fix (i)


def test_brief_outside_the_workspace_or_a_symlink_is_never_read(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("SHOULD NOT SHOW\n")
    (ws / "link.md").symlink_to(outside)
    for i, arg in enumerate(['"$(cat ../outside.md)"', f'"$(cat {outside})"',
                             '"$(cat link.md)"', '"$(< ../outside.md)"']):
        _finished(ws, f"b{i}", cmd=["claude", "-p", arg], cwd=ws, log="ok\n")
        d = _detail(ws, f"job:b{i}")
        assert d["brief"] is None, arg
        assert "SHOULD NOT SHOW" not in json.dumps(d)


def test_progress_feed_stages_and_liveness(tmp_path):
    ws = tmp_path / "ws"
    att = ws / "attachments"
    att.mkdir(parents=True)
    _finished(ws, "fed", log="done\n")
    (att / "fed-progress.json").write_text(json.dumps({
        "job": "fed", "headline": "Two of three", "updated": time.time(), "done": True,
        "stages": [{"key": "a", "label": "Build", "state": "done"},
                   {"key": "b", "label": "Test", "state": "failed", "note": "1 fails"},
                   {"key": "c", "label": "Lanes", "state": "running", "done": 2, "total": 5}]}))
    (att / "other.json").write_text(json.dumps({"job": "not-this", "headline": "no"}))
    d = _detail(ws, "job:fed")
    assert d["progress"]["headline"] == "Two of three"
    assert [s["label"] for s in d["progress"]["stages"]] == ["Build", "Test", "Lanes"]
    assert d["progress"]["stages"][2]["total"] == 5
    assert d["liveness"]["state"] == "finished"


def test_result_report_named_by_the_job_and_files_it_named(tmp_path):
    ws = tmp_path / "ws"
    att = ws / "attachments"
    att.mkdir(parents=True)
    (ws / "RESULT_X.md").write_text("# Done\n\n- shipped **it**\n")
    (att / "shot.png").write_bytes(b"\x89PNG")
    (att / "report.pdf").write_bytes(b"%PDF")
    (att / "unnamed.png").write_bytes(b"\x89PNG")
    (att / "linked.png").symlink_to(tmp_path / "elsewhere.png")
    (tmp_path / "elsewhere.png").write_bytes(b"x")
    _finished(ws, "res", log=("saved attachments/shot.png and attachments/linked.png\n"
                              "see attachments/report.pdf\nwrote RESULT_X.md\n"))
    d = _detail(ws, "job:res")
    assert d["result"]["name"] == "RESULT_X.md"
    assert "**it**" in d["result"]["markdown"]
    names = {f["name"]: f for f in d["files"]}
    assert set(names) == {"shot.png", "report.pdf"}
    assert names["shot.png"]["image"] is True and names["report.pdf"]["image"] is False
    assert names["shot.png"]["url"] == "/api/tasks/7/attachments/shot.png"


def test_a_result_older_than_the_job_is_not_its_report(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    old = ws / "RESULT_OLD.md"
    old.write_text("stale")
    t = time.time() - 5000
    os.utime(old, (t, t))
    _finished(ws, "r2", log="see RESULT_OLD.md\n")
    assert _detail(ws, "job:r2")["result"] is None


def test_everything_shown_is_redacted(tmp_path, procs):
    c = _canaries()
    sec = _secret_text(c)
    ws = tmp_path / "ws"
    att = ws / "attachments"
    att.mkdir(parents=True)
    (ws / "B.md").write_text(f"Do the thing.\n{sec}\nwrite RESULT_S.md\n")
    (ws / "run.sh").write_text(f'#!/bin/bash\n# {sec}\nclaude -p "$(cat B.md)"\n')
    (ws / "RESULT_S.md").write_text(f"# Result\n{sec}\n")
    (att / "s.json").write_text(json.dumps({
        "job": "leaky", "headline": sec, "updated": time.time(),
        "stages": [{"key": "a", "label": sec, "state": "running", "note": sec}]}))
    _finished(ws, "leaky", cmd=["bash", "run.sh", sec], cwd=ws,
              log="".join(f"{i}: {sec}\n" for i in range(5)) + "wrote RESULT_S.md\n")
    d = _detail(ws, "job:leaky")
    assert d["brief"] and d["script"] and d["result"] and d["progress"] and d["log"]
    _assert_clean(json.dumps(d), c)
    # and the tile line too
    _assert_clean(json.dumps(d["item"]), c)


def test_path_redaction_keeps_the_last_name_and_spares_urls():
    d = "q" + secrets.token_hex(4)
    assert tw.redact(f"wrote /root/{d}/x/RESULT_A.md now") == "wrote …/RESULT_A.md now"  # install-path-ok: redaction canary under an OS home dir, not an install path
    assert tw.redact("see https://example.com/home/page and /options") == \
        "see https://example.com/home/page and /options"
    assert tw.redact("branch selfmod/task-worker-detail-2026-12-15 ok") == \
        "branch selfmod/task-worker-detail-2026-12-15 ok"


# ------------------------------------------------------------ ship verdicts

def _ship_json(check_exit, sha):
    return json.dumps({"branch": "selfmod/demo-thing-2026-12-15", "sha": sha,
                       "check_exit": check_exit, "worktree": "/tmp/w", "tests": []})


@pytest.mark.parametrize("cmd,log,rc,want,outcome", [
    (["python3", "tools/selfmod_ship.py", "--name", "demo"],
     "== tests\n5 passed\n{J0}\n[DRAFT_CARD: {{\"type\": \"selfmod\", \"branch\": "
     "\"selfmod/demo-thing-2026-12-15\", \"sha\": \"{SHA}\", \"draft_id\": \"selfmod--demo\"}}]\n",
     0, "Check passed, {S7} pushed", "passed"),
    (["python3", "tools/selfmod_ship.py"], "{J3}\n", 3, "Refused: candidate fails 1 test", "refused"),
    (["python3", "tools/neo_promote.py", "--branch", "selfmod/demo-thing-2026-12-15",
      "--check", "--task", "7"], "[promote] approval_card: branch=selfmod/demo-thing-2026-12-15 task=7\n"
     "\nREFUSED: candidate fails 1 test\n", 3, "Refused: candidate fails 1 test", "refused"),
    (["python3", "tools/neo_promote.py", "--branch", "selfmod/demo-thing-2026-12-15"],
     "[promote] promoted: branch=selfmod/demo-thing-2026-12-15 sha={SHA} restarted=3\n{{\n  \"ok\": true\n}}\n",
     0, "Shipped {S7}", "shipped"),
    (["python3", "tools/neo_promote.py", "--branch", "selfmod/demo-thing-2026-12-15", "--check"],
     "ALREADY SHIPPED: selfmod/demo-thing-2026-12-15 already shipped as {S12} at 05:22\n",
     0, "Already shipped {S7}", "already_shipped"),
    (["python3", "tools/neo_promote.py", "--branch", "selfmod/demo-thing-2026-12-15", "--check"],
     "{{\n  \"blocked_on\": null\n}}\n", 0, "Check passed", "passed"),
])
def test_ship_and_promote_verdicts(tmp_path, cmd, log, rc, want, outcome):
    sha = secrets.token_hex(20)
    fmt = {"SHA": sha, "S7": sha[:7], "S12": sha[:12],
           "J0": _ship_json(0, sha), "J3": _ship_json(3, sha)}
    if "{J3}" in log:  # a wrapper whose engine printed its own REFUSED line
        log = "\nREFUSED: candidate fails 1 test\n" + log
    ws = tmp_path / "ws"
    _finished(ws, "s", cmd=cmd, log=log.format(**fmt), rc=rc)
    d = _detail(ws, "job:s")
    w = want.format(**fmt)
    assert d["ship"]["outcome"] == outcome
    assert d["ship"]["summary"] == w
    assert d["item"]["last_line"] == w      # tile fix (ii): same parse
    assert d["ship"]["branch"] == "selfmod/demo-thing-2026-12-15"


def test_a_running_check_has_no_verdict_and_reads_running(tmp_path, procs):
    ws = tmp_path / "ws"
    jd = _job(ws, "chk", task=7, cmd=["python3", "tools/neo_promote.py", "--check"],
              log="=== 2026 start: ['python3']\n")
    procs.append(_spawn_runner(jd))
    d = _detail(ws, "job:chk")
    assert d["ship"]["outcome"] == "running" and d["ship"]["summary"] is None
    assert d["item"]["last_line"] == "Running"


def test_a_non_ship_job_has_no_ship_section(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "plain", log="REFUSED: this is just a word in a log\n",
              cmd=["python3", "crawl.py"])
    d = _detail(ws, "job:plain")
    assert d["ship"] is None


# --------------------------------------------------------------- the route

fastapi = pytest.importorskip("fastapi")


class _Req:
    def __init__(self, email="viewer@example.com"):
        self.session = {"user": {"email": email}}
        self.query_params = {}


@pytest.fixture
def route(tmp_path, monkeypatch):
    from neo.web.routes import api, tasks as tasks_mod

    ws = tmp_path / "ws"
    ws.mkdir()
    state = {"access": True}

    class _Base:
        def get_task(self, n):
            return {"task_number": n, "owner_email": "viewer@example.com"} if n in (7, 8) else None

        def get_turn_inflight(self, n):
            return None

    monkeypatch.setattr(api, "_user_from_session", lambda r: {"email": "viewer@example.com"})
    monkeypatch.setattr(api, "_scoped_store", lambda r: _Base())
    monkeypatch.setattr(api, "_can_access", lambda t, r: state["access"])
    monkeypatch.setattr(api, "_resolve_workspace", lambda t: ws)
    monkeypatch.setattr(api, "_task_pilot_runs", lambda n, r: [])
    monkeypatch.setattr(tasks_mod, "_live_worker_ages", lambda n: [])
    return api, ws, state


def test_route_returns_detail_for_this_tasks_job(route):
    api, ws, state = route
    _finished(ws, "j1", log="hello\n")
    r = api.api_task_worker_detail(7, "job:j1", _Req())
    assert r.status_code == 200
    out = json.loads(r.body)
    assert out["item"]["id"] == "job:j1" and out["log"] == ["hello"]


def test_route_scope_guard_hides_a_task_you_cannot_see(route):
    api, ws, state = route
    _finished(ws, "j1", log="hello\n")
    state["access"] = False
    assert api.api_task_worker_detail(7, "job:j1", _Req()).status_code == 404
    assert api.api_task_worker_detail(99, "job:j1", _Req()).status_code == 404


def test_route_id_guard_refuses_another_tasks_job(route):
    api, ws, state = route
    _finished(ws, "j8", task=8, log="eight\n")
    assert api.api_task_worker_detail(7, "job:j8", _Req()).status_code == 404
    assert api.api_task_worker_detail(8, "job:j8", _Req()).status_code == 200
    for wid in ("job:../j8", "job:j8/", "j8", "job:nope"):
        assert api.api_task_worker_detail(7, wid, _Req()).status_code == 404


def test_a_wrapper_script_that_runs_the_ship_engine_is_a_ship(tmp_path):
    sha = secrets.token_hex(20)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "ship.sh").write_text("#!/bin/bash\npython3 tools/selfmod_ship.py --name demo\n")
    _finished(ws, "w", cmd=["bash", "ship.sh"], cwd=ws, log=_ship_json(0, sha) + "\n")
    d = _detail(ws, "job:w")
    assert d["ship"]["kind"] == "ship" and d["ship"]["summary"] == f"Check passed, {sha[:7]} pushed"


def test_a_ship_json_in_some_other_jobs_log_is_not_a_ship(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "o", cmd=["python3", "report.py"],
              log="Summary of today.\n" + _ship_json(0, secrets.token_hex(20)) + "\n")
    d = _detail(ws, "job:o")
    assert d["ship"] is None
    assert d["item"]["last_line"] == "Summary of today."
