"""Worker panel polish.

1. A running detach job whose log is empty (``claude -p`` prints only at the
   end) shows its progress feed's headline as the tile's last line.
2. Background Pane Pilot runs carry the device and tab their own driver
   reported, the site that tab is on now, and a per-run Stop that is scoped
   to the viewer's own run on this task (the guard mutation-checked here).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import task_workers as tw  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_task_worker_panel import _job, _spawn_runner, _Req, procs, route  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _fresh():
    tw._ROOT_CACHE.clear()
    tw._FEED_CACHE.clear()
    yield
    tw._ROOT_CACHE.clear()
    tw._FEED_CACHE.clear()


def _feed(ws: Path, name: str, body: dict) -> Path:
    att = ws / "attachments"
    att.mkdir(parents=True, exist_ok=True)
    p = att / name
    p.write_text(json.dumps(body))
    return p


# ----------------------------------------------------- last line from feed

def test_running_job_with_empty_log_shows_feed_headline(tmp_path, procs):
    ws = tmp_path / "ws"
    jd = _job(ws, "wp-x", task=7, log="=== start: ['claude', '-p']\n")
    procs.append(_spawn_runner(jd))
    _feed(ws, "x-progress.json", {"updated": time.time(), "job": "wp-x",
                                  "headline": "Badge fixed; testing the last line",
                                  "stages": []})
    items = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws)
    it = next(i for i in items if i["id"] == "job:wp-x")
    assert it["status"] == "running"
    assert it["last_line"] == "Badge fixed; testing the last line"


def test_running_stage_label_when_no_headline(tmp_path, procs):
    ws = tmp_path / "ws"
    jd = _job(ws, "wp-y", task=7, log="")
    procs.append(_spawn_runner(jd))
    _feed(ws, "y.json", {"job": "wp-y", "stages": [
        {"label": "Badge", "state": "done"},
        {"label": "Last line", "state": "running", "note": "writing tests"}]})
    it = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws)[0]
    assert it["last_line"] == "Last line: writing tests"


def test_feed_for_another_job_is_ignored_and_log_is_the_fallback(tmp_path, procs):
    ws = tmp_path / "ws"
    jd = _job(ws, "mine", task=7)
    procs.append(_spawn_runner(jd))
    _feed(ws, "other.json", {"job": "someone-else", "headline": "not mine"})
    _feed(ws, "nojob.json", {"headline": "no job field"})
    it = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws)[0]
    assert it["last_line"] == "working on step 3"


def test_finished_job_prefers_its_log_tail(tmp_path):
    ws = tmp_path / "ws"
    _job(ws, "old", task=7, finished=int(time.time()) - 60, exit_rc=0, done=True,
         log="=== start: ['x']\nall 12 lanes passed\n")
    _feed(ws, "old.json", {"job": "old", "headline": "stale headline", "done": True})
    it = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws)[0]
    assert it["last_line"] == "all 12 lanes passed"


def test_feed_line_is_redacted(tmp_path, procs):
    ws = tmp_path / "ws"
    jd = _job(ws, "sec", task=7, log="")
    procs.append(_spawn_runner(jd))
    _feed(ws, "s.json", {"job": "sec", "headline": "calling api with token=abcd1234secretvalue"})
    line = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws)[0]["last_line"]
    assert "abcd1234secretvalue" not in line and "token=" in line


def test_symlinked_feed_is_never_followed(tmp_path, procs):
    ws = tmp_path / "ws"
    jd = _job(ws, "sym", task=7, log="")
    procs.append(_spawn_runner(jd))
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"job": "sym", "headline": "from outside the dir"}))
    (ws / "attachments").mkdir()
    os.symlink(outside, ws / "attachments" / "link.json")
    assert tw.feed_lines(ws / "attachments") == {}


def test_newest_feed_wins_and_cache_sees_rewrites(tmp_path):
    ws = tmp_path / "ws"
    p = _feed(ws, "a.json", {"job": "j", "updated": 10, "headline": "old"})
    _feed(ws, "b.json", {"job": "j", "updated": 20, "headline": "new"})
    assert tw.feed_lines(ws / "attachments") == {"j": "new"}
    p.write_text(json.dumps({"job": "j", "updated": 30, "headline": "newest of all"}))
    os.utime(p, (time.time() + 5, time.time() + 5))
    assert tw.feed_lines(ws / "attachments") == {"j": "newest of all"}


# ------------------------------------------------------------- pane runs

@pytest.fixture
def bs():
    from neo.web.routes import browser_session as _bs
    from neo.web import pane_tabs
    saved = dict(_bs._BG_PILOTS)
    _bs._BG_PILOTS.clear()
    pane_tabs.clear()
    yield _bs
    _bs._BG_PILOTS.clear()
    _bs._BG_PILOTS.update(saved)
    pane_tabs.clear()


def test_run_records_device_tab_and_live_site(bs):
    from neo.web import pane_tabs
    run = {"id": "r1", "goal": "Sign in", "state": "running", "started": int(time.time())}
    bs._bg_note_where(run, {"tab": lambda: "T1", "runtime": "desktop", "device": "Test Laptop"})
    assert run["device"] == "Test Laptop" and run["tab"] == "T1"
    bs._BG_PILOTS[(7, "a@example.com")] = run
    pane_tabs.register(7, "a@example.com", "T1", url="https://www.example.org/login")
    view = bs._bg_pilot_view(7, "a@example.com")
    assert view["site"] == "example.org"
    it = tw.pane_items([view], now=time.time())[0]
    assert it["device"] == "Test Laptop" and it["tab"] == "example.org"
    assert it["stoppable"] is True and it["run"] == "r1"
    # A tab another person owns never lends its site.
    pane_tabs.register(7, "b@example.com", "T2", url="https://private.example.net/")
    run["tab"] = "T2"
    assert "site" not in bs._bg_pilot_view(7, "a@example.com")


def test_server_runtime_reads_as_neo_server_and_unknown_is_blank(bs):
    run: dict = {}
    bs._bg_note_where(run, {"runtime": "server"})
    assert run["device"] == "Neo server" and run["tab"] is None
    bs._bg_note_where(run, {})
    assert run["device"] is None


def test_finished_pane_run_is_not_stoppable():
    it = tw.pane_items([{"id": "r", "state": "done", "ended": int(time.time())}], now=time.time())[0]
    assert it["stoppable"] is False


def _run_with_task(bs, key, run_id="r1"):
    """A live background run whose asyncio task sleeps; returns (run, task)."""
    async def go():
        await asyncio.sleep(30)
    loop_box = {}

    async def main(check):
        t = asyncio.create_task(go())
        run = {"id": run_id, "goal": "g", "state": "running", "started": 1, "_task": t}
        bs._BG_PILOTS[key] = run
        res = await asyncio.to_thread(check)  # the route runs in a threadpool
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        loop_box["cancelled"] = t.cancelled() or t.done()
        if not t.done():
            t.cancel()
        return res, run
    return main, loop_box


def test_stop_cancels_the_viewers_own_run(bs):
    main, box = _run_with_task(bs, (7, "a@example.com"))
    res, run = asyncio.run(main(lambda: bs.stop_bg_pilot(7, "a@example.com", "r1")))
    assert res == {"ok": True, "run": "r1"}
    assert box["cancelled"] is True
    assert run["state"] == "failed" and run["result"]["error"] == "stopped"
    # Already stopped: refused, not re-run.
    assert bs.stop_bg_pilot(7, "a@example.com", "r1")["error"] == "not_running"


@pytest.mark.parametrize("task,who,run_id", [
    (7, "b@example.com", "r1"),   # another person's run on the same task
    (8, "a@example.com", "r1"),   # the same person's run is on task 7, not 8
    (7, "a@example.com", "zz"),   # a stale / wrong run id
    (7, "", "r1"),                # no identity
])
def test_stop_refuses_anything_but_that_exact_run(bs, task, who, run_id):
    main, box = _run_with_task(bs, (7, "a@example.com"))
    res, run = asyncio.run(main(lambda: bs.stop_bg_pilot(task, who, run_id)))
    assert res == {"ok": False, "error": "not_found"}
    assert box["cancelled"] is False
    assert run["state"] == "running"


def test_route_pane_stop_is_scoped_to_the_viewer(route, bs):
    api, ws, state = route
    main, box = _run_with_task(bs, (7, "a@example.com"))
    # Another signed-in user who can see the task cannot stop a's run.
    res, run = asyncio.run(main(lambda: api.api_task_worker_stop(7, "pane:r1", _Req("b@example.com"))))
    assert res.status_code == 404 and box["cancelled"] is False and run["state"] == "running"
    main, box = _run_with_task(bs, (7, "a@example.com"))
    res, run = asyncio.run(main(lambda: api.api_task_worker_stop(7, "pane:r1", _Req("a@example.com"))))
    assert res.status_code == 200 and json.loads(res.body)["kind"] == "pane"
    assert box["cancelled"] is True
