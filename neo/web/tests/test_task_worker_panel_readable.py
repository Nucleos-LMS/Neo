"""Worker panel readable lines: a tile's line reads
like a sentence. The server walks back past JSON, lone punctuation, bare
file names, image embeds, engine traces and short lead-ins, strips markdown
source, and falls back to "Finished" / "Failed (exit N)" when the tail holds
nothing readable. The fixtures are the noisy last lines finished tiles
actually showed on the live panel (names neutralised)."""
from __future__ import annotations

import json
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

START = "=== 2026-12-15T04:00:00Z start: ['x']\n"
MARK = "=== 2026-12-15T04:19:00Z exit={rc}\n"
HUMAN = "The sweep finished and every lane passed."

# The eleven lines finished tiles showed live before this change.
SHIP_JSON = json.dumps({"branch": "selfmod/sample-branch", "sha": "0" * 40, "check_exit": 0,
                        "tests": {"targets": {"passed": 75}}})
LIVE_LINES = [
    "}",
    "[promote] superseded: branch=selfmod/sample-branch reason=already shipped as abc1234 at 05:22:52",
    "Still open: a live check on the sample task after deploy, per-worker cost, and the existing /api/bots/by-task 404.",
    SHIP_JSON,
    "- worker-panel-sample-phone-finished.png",
    "![Badge after a fresh failure](/api/tasks/7/attachments/worker-panel-sample-failed.png)",
    SHIP_JSON,
    "The full report is in RESULT_LIVE.md, and NOTES.md has a new dated section.",
    "The details are in `RESULT_DOCK.md`, `NOTES.md` has the durable facts.",
    "[promote] approval_card: branch=selfmod/sample-branch task=7 sha=5a0a6d2023d2",
    "- **Desktop layout:** the panel sits on top of the right edge of the thread.",
]
EXPECTED = [
    HUMAN,
    HUMAN,
    "Still open: a live check on the sample task after deploy, per-worker cost, and the existing /api/bots/by-task 404.",
    HUMAN,
    HUMAN,
    HUMAN,
    HUMAN,
    "The full report is in RESULT_LIVE.md, and NOTES.md has a new dated section.",
    "The details are in RESULT_DOCK.md, NOTES.md has the durable facts.",
    HUMAN,
    "Desktop layout: the panel sits on top of the right edge of the thread.",
]


@pytest.fixture(autouse=True)
def _fresh():
    tw._ROOT_CACHE.clear()
    tw._FEED_CACHE.clear()
    yield
    tw._ROOT_CACHE.clear()
    tw._FEED_CACHE.clear()


def _finished(ws, name, *, log, rc=0):
    _job(ws, name, task=7, finished=int(time.time()) - 60, exit_rc=rc,
         done=True, state="done", log=log)


def _items(ws: Path) -> dict[str, dict]:
    return {i["id"]: i for i in tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws)}


def _assert_readable(line: str | None) -> None:
    line = line or ""
    assert line.strip() not in ("}", "]", "},", "],")
    assert not line.lstrip().startswith(("{", "[{", '"'))
    for bad in ("![", "**", "`", '{"'):
        assert bad not in line, (bad, line)


@pytest.mark.parametrize("idx", range(len(LIVE_LINES)))
def test_each_live_line_reads_like_a_sentence(tmp_path, idx):
    ws = tmp_path / "ws"
    _finished(ws, "j", log=START + HUMAN + "\n" + LIVE_LINES[idx] + "\n" + MARK.format(rc=0))
    line = _items(ws)["job:j"]["last_line"]
    _assert_readable(line)
    assert line == EXPECTED[idx]


def test_all_eleven_tiles_at_once_carry_no_noise(tmp_path):
    ws = tmp_path / "ws"
    for i, ln in enumerate(LIVE_LINES):
        _finished(ws, f"j{i}", log=START + HUMAN + "\n" + ln + "\n" + MARK.format(rc=0))
    items = _items(ws)
    assert len(items) == len(LIVE_LINES)
    for it in items.values():
        _assert_readable(it["last_line"])


def test_pretty_printed_json_tail_walks_back_to_the_sentence(tmp_path):
    ws = tmp_path / "ws"
    pretty = json.dumps({"branch": "b", "units": ["web", "sessions"], "pushed": True}, indent=2)
    _finished(ws, "j", log=START + HUMAN + "\n" + pretty + "\n" + MARK.format(rc=0))
    assert _items(ws)["job:j"]["last_line"] == HUMAN


def test_nothing_readable_falls_back_to_finished(tmp_path):
    ws = tmp_path / "ws"
    pretty = json.dumps({"sha": "a" * 40, "health": {"ok": True}}, indent=2)
    _finished(ws, "ok", log=START + pretty + "\n" + MARK.format(rc=0))
    assert _items(ws)["job:ok"]["last_line"] == "Finished"


def test_nothing_readable_on_a_failure_names_the_exit(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "bad", rc=2, log=START + "- out.json\n![x](/a.png)\n{\"error\": 1}\n}\n" + MARK.format(rc=2))
    it = _items(ws)["job:bad"]
    assert it["status"] == "failed"
    assert it["last_line"] == "Failed (exit 2)"


def test_engine_trace_and_git_push_chatter_are_walked_past(tmp_path):
    ws = tmp_path / "ws"
    tail = ("12 passed in 3.1s\n== commit\n== push\n"
            "branch 'selfmod/x' set up to track 'origin/selfmod/x'.\n"
            "remote: \nremote:      https://example.com/pull/new/x\n"
            "To example.com:org/repo.git\n * [new branch]        x -> x\n"
            "5aa15cbea13de259c5bbd94d3d49b97d4dd494d8\n== check\n"
            "db_lock unit=cron.service proc=promote.py pid=1 hold_ms=3\n")
    _finished(ws, "j", log=START + tail + MARK.format(rc=0))
    assert _items(ws)["job:j"]["last_line"] == "12 passed in 3.1s"


def test_file_name_with_a_note_is_walked_past(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "j", log=START + HUMAN + "\n- attachments/shot.png (close-up of the red tile)\n"
              "- RESULT.md\n" + MARK.format(rc=0))
    assert _items(ws)["job:j"]["last_line"] == HUMAN


def test_short_lead_in_is_skipped_long_colon_sentence_kept(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "a", log=START + HUMAN + "\nFiles are in the workspace:\n- a.png\n" + MARK.format(rc=0))
    long = "REFUSED: 1 test fails on this branch that passes on the deploy branch, and fails again when re-run:"
    _finished(ws, "b", rc=3, log=START + long + "\n  tests/test_a.py::test_b\n" + MARK.format(rc=3))
    items = _items(ws)
    assert items["job:a"]["last_line"] == HUMAN
    assert items["job:b"]["last_line"] == long[:-1]


def test_markdown_link_becomes_its_text_and_the_url_is_dropped(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "j", log=START + "1. Opened [the report](https://example.com/r?id=9) for **review**.\n"
              + MARK.format(rc=0))
    assert _items(ws)["job:j"]["last_line"] == "Opened the report for review."


def test_strip_markdown_only_removes():
    s = "- **Bold** and `code` and [link](https://x.example/y) and ![pic](/p.png)"
    out = tw.strip_markdown(s)
    assert out == "Bold and code and link and pic"
    assert "https" not in out


def test_redaction_still_applies_after_stripping(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "j", log=START + "Set **api_key**: `sk-live-abcdefgh12345678` for the run.\n" + MARK.format(rc=0))
    line = _items(ws)["job:j"]["last_line"]
    assert "abcdefgh12345678" not in line
    assert tw.REDACTED in line


def test_plain_sentences_are_left_alone(tmp_path):
    ws = tmp_path / "ws"
    for i, ln in enumerate(["worker 4 done, exit=0 for every lane", "built in 41.2s",
                            "Stage 2 of 4: fetching catalog pages (412/980)"]):
        _finished(ws, f"p{i}", log=START + ln + "\n" + MARK.format(rc=0))
    items = _items(ws)
    assert items["job:p0"]["last_line"] == "worker 4 done, exit=0 for every lane"
    assert items["job:p1"]["last_line"] == "built in 41.2s"
    assert items["job:p2"]["last_line"] == "Stage 2 of 4: fetching catalog pages (412/980)"


def test_running_job_without_a_feed_skips_json_too(tmp_path):
    ws = tmp_path / "ws"
    _job(ws, "live", task=7, log=START + HUMAN + "\n{\"progress\": 3}\n")
    it = _items(ws)["job:live"]
    assert it["last_line"] == HUMAN


def test_every_runner_note_is_bookkeeping(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "j", rc=3, log=START + "=== auth: seat (someone@example.com)\n"
              "=== no Claude credential for this job (unknown_principal); running it credential-free\n"
              + MARK.format(rc=3))
    assert _items(ws)["job:j"]["last_line"] == "Failed (exit 3)"
