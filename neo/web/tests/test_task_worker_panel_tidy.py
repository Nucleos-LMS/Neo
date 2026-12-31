"""Worker panel tidy: a finished detach job's tile
never shows the runner's closing ``=== <utc> exit=N`` marker. It shows the
job's last real log line, else a plain "Finished" / "Failed (exit N)"."""
from __future__ import annotations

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
from test_task_worker_panel import _job  # noqa: E402

MARK = "=== 2026-12-15T04:19:00Z exit={rc}\n"


@pytest.fixture(autouse=True)
def _fresh():
    tw._ROOT_CACHE.clear()
    tw._FEED_CACHE.clear()
    yield
    tw._ROOT_CACHE.clear()
    tw._FEED_CACHE.clear()


def _line(ws: Path, name: str) -> dict:
    items = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws)
    return next(i for i in items if i["id"] == f"job:{name}")


def _finished(ws, name, *, log, rc):
    _job(ws, name, task=7, finished=int(time.time()) - 60, exit_rc=rc,
         done=True, state="done", log=log)


def test_finished_job_shows_last_real_line_not_the_marker(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "ok-1", rc=0,
              log="=== 2026-12-15T04:00:00Z start: ['x']\nall 12 lanes passed\n" + MARK.format(rc=0))
    it = _line(ws, "ok-1")
    assert it["status"] == "done"
    assert it["last_line"] == "all 12 lanes passed"


def test_finished_job_with_only_bookkeeping_says_finished(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "ok-2", rc=0,
              log="=== 2026-12-15T04:00:00Z start: ['x']\n" + MARK.format(rc=0))
    assert _line(ws, "ok-2")["last_line"] == "Finished"


def test_failed_job_with_only_bookkeeping_names_the_exit(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "bad-1", rc=3,
              log="=== 2026-12-15T04:00:00Z start: ['x']\n" + MARK.format(rc=3))
    it = _line(ws, "bad-1")
    assert it["status"] == "failed"
    assert it["last_line"] == "Failed (exit 3)"


def test_failed_job_keeps_its_last_real_line(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "bad-2", rc=1,
              log="=== 2026-12-15T04:00:00Z start: ['x']\nClickUp 429 rate limited\n" + MARK.format(rc=1))
    assert _line(ws, "bad-2")["last_line"] == "ClickUp 429 rate limited"


def test_no_tile_ever_carries_the_marker(tmp_path):
    ws = tmp_path / "ws"
    for i, (log, rc) in enumerate([
        (MARK.format(rc=0), 0), ("\n\n" + MARK.format(rc=-15), -15),
        ("step\n" + MARK.format(rc=0) + "\n", 0)]):
        _finished(ws, f"j{i}", rc=rc, log=log)
    for it in tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws):
        assert "exit=" not in (it["last_line"] or "")
        assert not (it["last_line"] or "").startswith("===")


def test_a_job_line_that_merely_mentions_exit_is_kept(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "ok-3", rc=0, log="worker 4 done, exit=0 for every lane\n" + MARK.format(rc=0))
    assert _line(ws, "ok-3")["last_line"] == "worker 4 done, exit=0 for every lane"


def test_claude_job_trailers_are_skipped_too(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "cl-1", rc=0, log=(
        "Shipped the tidy branch; check passed.\n"
        "[TOOLS: github]\n[SUMMARY: Worker panel tidy]\n[TITLE: Per-Task Worker Panel]\n"
        '[DRAFT_CARD: {"type": "selfmod"}]\n' + MARK.format(rc=0)))
    assert _line(ws, "cl-1")["last_line"] == "Shipped the tidy branch; check passed."
