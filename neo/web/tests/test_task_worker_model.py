"""Model chip, heartbeat and live stream on the worker panel.

Avery: "I wanna know what model each worker is running too" and
"something akin to a heartbeat graph is it doing something? ... seeing its
prompt stream does it have one?"

Pinned and mutation-tested here: the model is NEVER guessed (transcript >
requested flag > nothing; alias shown raw; unknown id shown raw; most-used
first), the heartbeat counts real events only (a feed's bare "updated"
refresh is not motion; an unwatched minute is a gap, not idle), the alive
line reads the same activity, and the stream is redacted with thinking
never shown. Secret canaries are generated at run time.
"""
from __future__ import annotations

import json
import secrets
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import task_workers as tw  # noqa: E402
from neo.core import worker_activity as wa  # noqa: E402


# ----------------------------------------------------------------- helpers

def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _job(owner: Path, name: str, *, task=7, cmd=None, log="", started=None,
         finished=None, exit_rc=None, done=False, cwd=None) -> Path:
    jd = owner / ".echo-jobs" / name
    jd.mkdir(parents=True)
    meta = {"name": name, "cmd": cmd or ["x"], "state": "running",
            "created_at": int(time.time()) - 700, "task_number": task,
            "started_at": started if started is not None else int(time.time()) - 600}
    if cwd:
        meta["cwd"] = str(cwd)
    if finished:
        meta["finished_at"] = finished
    (jd / "job.json").write_text(json.dumps(meta))
    (jd / "log").write_text(log)
    if exit_rc is not None:
        (jd / "exit").write_text(f"{exit_rc}\n")
    if done:
        (jd / "DONE").write_text("1\n")
    return jd


def _finished(owner, name, **kw):
    return _job(owner, name, finished=int(time.time()) - 30, exit_rc=0, done=True, **kw)


def _assistant(t, model, *, mid=None, blocks=None):
    return {"type": "assistant", "timestamp": _iso(t),
            "message": {"id": mid or ("msg_" + secrets.token_hex(6)), "model": model,
                        "content": blocks or [{"type": "text", "text": "working"}]}}


def _tool_result(t):
    return {"type": "user", "timestamp": _iso(t),
            "message": {"content": [{"type": "tool_result", "content": "ok"}]}}


def _session(jd: Path, tmp: Path, entries: list[dict], *, mode="tagged") -> Path:
    """Tag a session on ``jd`` (as the claude shim does) and write its
    transcript under a fake config dir. Returns the transcript path."""
    cfg = tmp / ("cfg-" + secrets.token_hex(3))
    sid = str(uuid.uuid4())
    tp = cfg / "projects" / "-proj" / f"{sid}.jsonl"
    tp.parent.mkdir(parents=True)
    tp.write_text("".join(json.dumps(e) + "\n" for e in entries))
    with open(jd / "claude_sessions.jsonl", "a") as f:
        f.write(json.dumps({"id": sid, "mode": mode, "since": time.time() - 3600,
                            "config_dir": str(cfg)}) + "\n")
    return tp


def _items(ws, task=7, **kw):
    return {i["name"]: i for i in tw.collect({"task_number": task}, ages=[], inflight=None,
                                             workspace=ws, **kw)}


def _detail(ws, wid, task=7, **kw):
    return tw.detail({"task_number": task}, wid, ages=[], inflight=None, workspace=ws, **kw)


def _spawn_runner(jd: Path, procs) -> None:
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)",
                          "_run", str(jd)], start_new_session=True)
    procs.append(p)
    (jd / "pid").write_text(str(p.pid))
    # Until exec has replaced the forked cmdline. Wait for the job folder, not
    # "_run": pytest's own cmdline can hold that (a file named ..._run_....py).
    for _ in range(200):
        try:
            if str(jd).encode() in Path(f"/proc/{p.pid}/cmdline").read_bytes():
                break
        except OSError:
            pass
        time.sleep(0.01)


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
def _fresh(monkeypatch):
    monkeypatch.setenv("NEO_WORKER_JOB_ROOTS", "")
    tw._ROOT_CACHE.clear()
    tw._FEED_CACHE.clear()
    wa.reset_cache()
    yield
    tw._ROOT_CACHE.clear()
    tw._FEED_CACHE.clear()
    wa.reset_cache()


# ------------------------------------------------------------ friendly names

def test_friendly_names_are_read_off_the_id_and_unknown_shapes_stay_raw():
    assert wa.friendly_model("claude-opus-5-5") == "Opus 5.5"
    assert wa.friendly_model("claude-sonnet-5-5") == "Sonnet 5.5"
    assert wa.friendly_model("claude-haiku-5-5") == "Haiku 5.5"
    assert wa.friendly_model("claude-fable-5-2") == "Fable 5.2"
    assert wa.friendly_model("claude-opus-5-5-20261101") == "Opus 5.5"
    # Derived, not looked up: a model released after this code still reads right.
    assert wa.friendly_model("claude-opus-6-1") == "Opus 6.1"
    assert wa.friendly_model("claude-sonnet-5") == "Sonnet 5"
    assert wa.friendly_model("claude-haiku-4-5-20251001") == "Haiku 4.5"
    for raw in ("claude-mystery-9", "opus", "gpt-x", "claude-opus-5-5-preview",
                "claude-opus", "claude-opus-5-5-1", "claude-opus-5-20261"):
        assert wa.friendly_model(raw) == raw


# ------------------------------------------------------------- model sources

def test_transcript_wins_over_the_requested_flag(tmp_path):
    ws = tmp_path / "ws"
    jd = _finished(ws, "j", cmd=["claude", "-p", "--model", "claude-sonnet-5-5", "go"])
    now = time.time()
    _session(jd, tmp_path, [_assistant(now - 100, "claude-opus-5-5")])
    m = _items(ws)["j"]["model"]
    assert m["ids"] == ["claude-opus-5-5"]
    assert m["label"] == "Opus 5.5" and m["source"] == "transcript" and m["requested"] is False


def test_several_models_listed_most_used_first_and_deduped_by_message_id(tmp_path):
    ws = tmp_path / "ws"
    jd = _finished(ws, "j", cmd=["claude", "-p", "go"])
    now = time.time()
    # One opus message written as three content-block entries (same id) must
    # count once; two haiku messages beat it.
    same = "msg_" + secrets.token_hex(4)
    entries = [_assistant(now - 90, "claude-opus-5-5", mid=same) for _ in range(3)]
    # sonnet sorts AFTER opus by name, so only a usage order puts it first.
    entries += [_assistant(now - 80, "claude-sonnet-5-5"), _assistant(now - 70, "claude-sonnet-5-5"),
                _assistant(now - 60, "<synthetic>")]
    _session(jd, tmp_path, entries)
    m = _items(ws)["j"]["model"]
    assert m["ids"] == ["claude-sonnet-5-5", "claude-opus-5-5"]
    assert m["labels"] == ["Sonnet 5.5", "Opus 5.5"]
    d = _detail(ws, "job:j")
    assert d["model"]["ids"] == ["claude-sonnet-5-5", "claude-opus-5-5"]


def test_alias_flag_is_shown_as_written_and_marked_requested(tmp_path):
    ws = tmp_path / "ws"
    _finished(ws, "j", cmd=["claude", "-p", "--model", "opus", "go"])
    m = _items(ws)["j"]["model"]
    assert m == {"ids": ["opus"], "label": "opus", "labels": ["opus"],
                 "source": "requested", "requested": True}


def test_unknown_model_id_is_shown_raw(tmp_path):
    ws = tmp_path / "ws"
    jd = _finished(ws, "j", cmd=["claude", "-p", "go"])
    _session(jd, tmp_path, [_assistant(time.time() - 60, "claude-mystery-9")])
    assert _items(ws)["j"]["model"]["label"] == "claude-mystery-9"


def test_requested_model_read_from_the_wrapper_script(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "run.sh").write_text('#!/bin/bash\nset -e\nclaude -p --model=claude-fable-5-2 "$(cat B.md)"\n')
    _finished(ws, "j", cmd=["bash", "run.sh"], cwd=ws)
    m = _items(ws)["j"]["model"]
    assert m["ids"] == ["claude-fable-5-2"] and m["label"] == "Fable 5.2" and m["requested"]


def test_bash_only_job_and_unflagged_claude_get_no_model(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    # --model on a non-claude line is not Claude's model.
    (ws / "t.sh").write_text("pytest -q --model resnet\n")
    _finished(ws, "bash-only", cmd=["bash", "t.sh"], cwd=ws)
    _finished(ws, "plain", cmd=["python3", "train.py", "--model", "resnet"])
    _finished(ws, "unflagged", cmd=["claude", "-p", "go"])  # no session, no flag
    it = _items(ws)
    assert it["bash-only"]["model"] is None
    assert it["plain"]["model"] is None
    assert it["unflagged"]["model"] is None


def test_a_directly_executed_script_is_read_too(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "go.sh").write_text("#!/bin/bash\ncd x\nclaude -p --permission-mode bypassPermissions --model claude-opus-5-5 \"$(cat B.md)\"\n")
    _finished(ws, "j", cmd=["./go.sh"], cwd=ws)
    m = _items(ws)["j"]["model"]
    assert m["ids"] == ["claude-opus-5-5"] and m["requested"] is True


def test_a_commented_out_claude_line_is_not_a_claude_job(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "t.sh").write_text("# later: claude -p --model opus\npython3 train.py\n")
    _finished(ws, "j", cmd=["bash", "t.sh"], cwd=ws)
    assert _items(ws)["j"]["model"] is None


def test_requested_model_reads_the_flag_only_off_a_claude_line():
    assert wa.requested_model(["pytest -q --model resnet\nclaude -p --model=opus go"]) == "opus"
    assert wa.requested_model(["python3 train.py --model resnet"]) is None


def test_only_a_claude_RUN_counts_never_prose_about_one():
    # Seen for real on an earlier task: a bash -c that appended a brief with a
    # heredoc ("... --model flag ...") read as "Requested: flag".
    brief_append = ('cd /ws; cat >> BRIEF.md <<"EOF"\n'
                    'Show the model from the claude --model flag if there is one.\n'
                    'Then run claude -p --model opus to check.\nEOF\necho appended')
    assert wa.claude_calls([brief_append]) == []
    assert wa.requested_model(["echo 'use claude --model opus here'"]) is None
    assert wa.requested_model(["echo run claude --model opus later"]) is None   # an argument, not a run
    assert wa.requested_model(["timeout 300 env A=1 claude -p --model=claude-haiku-5-5 go"]) == "claude-haiku-5-5"
    assert wa.requested_model(['cd /x && /usr/bin/claude -p --model "$MODEL" go']) is None  # not a literal
    assert wa.claude_calls(['cd /x && /usr/bin/claude -p --model "$MODEL" go']) == [None]
    assert wa.requested_model(["claude -p go; other --model opus"]) is None   # another command's flag
    assert wa.requested_model(['claude -p "$(cat B.md)" --model sonnet']) == "sonnet"


def test_a_brief_appended_by_heredoc_is_not_a_claude_job(tmp_path):
    ws = tmp_path / "ws"
    body = 'cat >> B.md <<"EOF"\nread the claude --model flag\nclaude -p --model opus\nEOF\n'
    _finished(ws, "j", cmd=["bash", "-c", body])
    assert _items(ws)["j"]["model"] is None
    assert _detail(ws, "job:j")["stream_kind"] == "log"


def test_running_job_shows_requested_until_a_transcript_confirms(tmp_path, procs):
    ws = tmp_path / "ws"
    jd = _job(ws, "j", cmd=["claude", "-p", "--model", "claude-sonnet-5-5", "go"])
    _spawn_runner(jd, procs)
    it = _items(ws)["j"]
    assert it["status"] == "running"
    assert it["model"]["requested"] is True and it["model"]["label"] == "Sonnet 5.5"
    _session(jd, tmp_path, [_assistant(time.time() - 5, "claude-sonnet-5-5")])
    it = _items(ws)["j"]
    assert it["model"]["requested"] is False and it["model"]["source"] == "transcript"


def test_turn_model_comes_from_its_own_result_file_never_a_stale_one(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    rf = ws / "task_7.jsonl"
    now = time.time()
    rf.write_text(json.dumps({"type": "system", "subtype": "init", "model": "claude-fable-5-2"}) + "\n"
                  + json.dumps(_assistant(now - 20, "claude-opus-5-5")) + "\n")
    task = {"task_number": 7, "result_jsonl_path": str(rf)}
    it = tw.collect(task, ages=[(4242, 60)], inflight=None, workspace=ws)[0]
    assert it["model"]["ids"] == ["claude-opus-5-5"] and it["model"]["source"] == "turn"
    # Only the init line: the model it was spawned with.
    wa.reset_cache()
    rf.write_text(json.dumps({"type": "system", "subtype": "init", "model": "claude-fable-5-2"}) + "\n")
    it = tw.collect(task, ages=[(4242, 60)], inflight=None, workspace=ws)[0]
    assert it["model"]["ids"] == ["claude-fable-5-2"]
    # A file older than this turn is the PREVIOUS turn's: no model.
    wa.reset_cache()
    import os
    os.utime(rf, (now - 3600, now - 3600))
    it = tw.collect(task, ages=[(4242, 60)], inflight=None, workspace=ws)[0]
    assert it["model"] is None


def test_pane_pilot_has_no_model_because_its_run_records_none(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    run = {"id": "ab12", "goal": "Check the example dashboard", "state": "running",
           "started": int(time.time()) - 30}
    it = tw.collect({"task_number": 7}, ages=[], inflight=None, workspace=ws,
                    pilot_runs=[run])[0]
    assert it["kind"] == "pane" and it["model"] is None
    assert "run['model']" in wa.PANE_PILOT_GAP


# ---------------------------------------------------------------- heartbeat

def test_heartbeat_counts_transcript_events_per_minute(tmp_path, procs):
    ws = tmp_path / "ws"
    now = time.time()
    jd = _job(ws, "j", cmd=["claude", "-p", "go"], started=int(now) - 1200)
    _spawn_runner(jd, procs)
    # Minute-aligned so the three events (t0..t0+2) never straddle a minute
    # boundary: unaligned, ~1 run in 30 split them 2+1 and failed.
    t0 = (int(now) // 60) * 60 - 300
    _session(jd, tmp_path, [
        _assistant(t0, "claude-opus-5-5", blocks=[{"type": "tool_use", "name": "Bash",
                                                    "input": {"command": "ls"}}]),
        _tool_result(t0 + 1),
        _assistant(t0 + 2, "claude-opus-5-5"),
    ])
    hb = _items(ws)["j"]["heartbeat"]
    assert hb["step"] == 60 and len(hb["counts"]) == wa.HEARTBEAT_MINUTES
    i = int(t0 // 60) - hb["start"] // 60
    assert hb["counts"][i] == 3
    # Covered by a full transcript since the job started: idle minutes are
    # a real 0, minutes before the job existed are gaps.
    assert hb["counts"][i + 1] == 0
    pre = int((now - 1200) // 60) - hb["start"] // 60
    assert all(c is None for c in hb["counts"][:max(0, pre)])


def test_unwatched_minutes_are_gaps_not_idle(tmp_path, procs):
    ws = tmp_path / "ws"
    now = time.time()
    jd = _job(ws, "j", cmd=["bash", "-c", "sleep 99"], started=int(now) - 1700)
    _spawn_runner(jd, procs)
    hb = _items(ws)["j"]["heartbeat"]
    # First poll: only this minute was watched. Nothing earlier claims idle.
    assert hb["counts"][-1] is not None
    assert all(c is None for c in hb["counts"][:-2])


def test_log_growth_and_feed_content_count_but_a_bare_updated_refresh_does_not(tmp_path, procs):
    ws = tmp_path / "ws"
    now = time.time()
    jd = _job(ws, "j", cmd=["bash", "-c", "sleep 99"], started=int(now) - 600)
    _spawn_runner(jd, procs)
    att = ws / "attachments"
    att.mkdir()
    feed = att / "f.json"
    feed.write_text(json.dumps({"job": "j", "updated": 1, "stages": [{"label": "a", "state": "running"}]}))
    wa_obs = lambda: wa._OBS[f"job:{__import__('os').path.realpath(jd)}"]  # noqa: E731
    _items(ws)
    base = sum(wa_obs().minutes.values())
    # The refresh loop rewrites the same content with a new "updated".
    for u in (2, 3, 4):
        tw._FEED_CACHE.clear()
        feed.write_text(json.dumps({"job": "j", "updated": u, "stages": [{"label": "a", "state": "running"}]}))
        _items(ws)
    assert sum(wa_obs().minutes.values()) == base
    # A stage that moved is motion.
    tw._FEED_CACHE.clear()
    feed.write_text(json.dumps({"job": "j", "updated": 5, "stages": [{"label": "a", "state": "done"}]}))
    _items(ws)
    assert sum(wa_obs().minutes.values()) == base + 1
    # Log growth is motion.
    with open(jd / "log", "a") as f:
        f.write("step 2\n")
    _items(ws)
    assert sum(wa_obs().minutes.values()) == base + 2
    # An unchanged log is not.
    _items(ws)
    assert sum(wa_obs().minutes.values()) == base + 2


def test_watch_path_writes_count(tmp_path, procs):
    ws = tmp_path / "ws"
    jd = _job(ws, "j", cmd=["bash", "-c", "sleep 99"])
    _spawn_runner(jd, procs)
    (ws / "attachments").mkdir()
    (ws / "out").mkdir()
    (ws / "attachments" / "f.json").write_text(json.dumps({"job": "j", "watch": ["out/a.txt"]}))
    (ws / "out" / "a.txt").write_text("1")
    key = f"job:{__import__('os').path.realpath(jd)}"
    _items(ws)
    before = sum(wa._OBS[key].minutes.values())
    (ws / "out" / "a.txt").write_text("12")
    _items(ws)
    assert sum(wa._OBS[key].minutes.values()) == before + 1


def test_finished_job_heartbeat_spans_the_whole_run(tmp_path):
    ws = tmp_path / "ws"
    now = time.time()
    start = int(now) - 3 * 3600
    jd = _job(ws, "j", cmd=["claude", "-p", "go"], started=start, finished=int(now) - 60,
              exit_rc=0, done=True)
    _session(jd, tmp_path, [_assistant(start + 30, "claude-opus-5-5"),
                            _assistant(now - 120, "claude-opus-5-5")])
    hb = _items(ws)["j"]["heartbeat"]
    assert len(hb["counts"]) <= wa.HEARTBEAT_BUCKETS and hb["step"] > 60
    assert hb["counts"][0] >= 1 and hb["counts"][-1] >= 1
    assert sum(c or 0 for c in hb["counts"]) == 2


def test_transcript_activity_keeps_an_empty_log_claude_job_off_possibly_hung(tmp_path, procs):
    ws = tmp_path / "ws"
    now = time.time()
    jd = _job(ws, "j", cmd=["claude", "-p", "go"], started=int(now) - 3600)
    _spawn_runner(jd, procs)
    import os
    os.utime(jd / "log", (now - 3600, now - 3600))
    _session(jd, tmp_path, [_assistant(now - 3500, "claude-opus-5-5")])
    it = _items(ws)["j"]
    assert it["status"] == "possibly_hung"  # nothing for 58 minutes really IS quiet
    wa.reset_cache()
    tp = next((Path(json.loads((jd / "claude_sessions.jsonl").read_text())["config_dir"])
               / "projects" / "-proj").glob("*.jsonl"))
    with open(tp, "a") as f:
        f.write(json.dumps(_assistant(now - 60, "claude-opus-5-5")) + "\n")
    it = _items(ws)["j"]
    assert it["status"] == "running"
    assert abs(it["last_activity_at"] - (now - 60)) < 2
    d = _detail(ws, "job:j")
    assert d["liveness"]["state"] == "running"
    assert d["liveness"]["last_activity_secs"] < 120


def test_a_moving_transcript_lifts_a_stale_log_off_possibly_hung(tmp_path, procs):
    # The log has real lines but stopped 50 minutes ago, so the log alone
    # says possibly_hung; the transcript moved a minute ago, so it is working.
    ws = tmp_path / "ws"
    now = time.time()
    jd = _job(ws, "j", cmd=["claude", "-p", "go"], started=int(now) - 3600)
    _spawn_runner(jd, procs)
    import os
    with open(jd / "log", "a") as f:
        f.write("starting the review\nread 40 files\n")
    os.utime(jd / "log", (now - 3000, now - 3000))
    assert _items(ws)["j"]["status"] == "possibly_hung"
    wa.reset_cache()
    _session(jd, tmp_path, [_assistant(now - 60, "claude-opus-5-5")])
    it = _items(ws)["j"]
    assert it["status"] == "running"
    assert _detail(ws, "job:j")["liveness"]["state"] == "running"


# ------------------------------------------------------------------ stream

def _canaries():
    h = secrets.token_hex
    return {"anthropic": "sk-ant-api03-" + secrets.token_urlsafe(48), "kv": h(6),
            "root_dir": "r" + h(5), "home_dir": "u" + h(5), "thought": "t" + h(8)}


def test_stream_shows_text_and_tool_calls_redacted_newest_last_no_thinking(tmp_path):
    ws = tmp_path / "ws"
    jd = _finished(ws, "j", cmd=["claude", "-p", "go"])
    c = _canaries()
    now = time.time()
    _session(jd, tmp_path, [
        _assistant(now - 50, "claude-opus-5-5", blocks=[{"type": "thinking", "thinking": c["thought"]}]),
        _assistant(now - 40, "claude-opus-5-5", blocks=[
            {"type": "text", "text": f"Reading /root/{c['root_dir']}/x with token={c['kv']}"}]),  # install-path-ok: redaction canary under an OS home dir, not an install path
        _assistant(now - 30, "claude-opus-5-5", blocks=[
            {"type": "tool_use", "name": "Bash",
             "input": {"command": f"cat /home/{c['home_dir']}/k; echo {c['anthropic']}"}}]),
        _tool_result(now - 29),
        _assistant(now - 20, "claude-opus-5-5", blocks=[{"type": "text", "text": "Done."}]),
    ])
    d = _detail(ws, "job:j")
    assert d["stream_kind"] == "transcript"
    kinds = [e["kind"] for e in d["stream"]]
    assert kinds == ["text", "tool", "text"]
    assert d["stream"][1]["text"].startswith("Bash: ")
    assert d["stream"][-1]["text"] == "Done."
    blob = json.dumps(d)
    for k in ("anthropic", "root_dir", "home_dir", "thought"):
        assert c[k] not in blob, k
    assert f"token={c['kv']}" not in blob


def test_stream_keeps_about_a_hundred_entries(tmp_path):
    ws = tmp_path / "ws"
    jd = _finished(ws, "j", cmd=["claude", "-p", "go"])
    now = time.time()
    _session(jd, tmp_path, [_assistant(now - 300 + i, "claude-opus-5-5",
                                       blocks=[{"type": "text", "text": f"line {i}"}])
                            for i in range(150)])
    s = _detail(ws, "job:j")["stream"]
    assert len(s) == wa.STREAM_MAX == 100
    assert s[-1]["text"] == "line 149" and s[0]["text"] == "line 50"


def test_stream_kind_for_bash_and_untagged_claude_jobs(tmp_path, procs):
    ws = tmp_path / "ws"
    _finished(ws, "b", cmd=["bash", "-c", "make"], log="building\n")
    jd = _job(ws, "c", cmd=["claude", "-p", "go"])
    _spawn_runner(jd, procs)
    assert _detail(ws, "job:b")["stream_kind"] == "log"
    d = _detail(ws, "job:c")
    assert d["stream_kind"] == "none" and d["stream"] == []


def test_incremental_scan_reads_appends_once_and_survives_bad_lines(tmp_path):
    ws = tmp_path / "ws"
    jd = _finished(ws, "j", cmd=["claude", "-p", "go"])
    now = time.time()
    tp = _session(jd, tmp_path, [_assistant(now - 50, "claude-opus-5-5")])
    with open(tp, "a") as f:
        f.write("{not json\n")
    assert len(_detail(ws, "job:j")["stream"]) == 1
    with open(tp, "a") as f:
        f.write(json.dumps(_assistant(now - 40, "claude-opus-5-5")))  # no newline yet
    assert len(_detail(ws, "job:j")["stream"]) == 1  # a partial line waits
    with open(tp, "a") as f:
        f.write("\n")
    assert len(_detail(ws, "job:j")["stream"]) == 2
    assert len(_detail(ws, "job:j")["stream"]) == 2  # re-poll: nothing re-counted
    # Truncated (rewritten): rebuilt from scratch, not appended to.
    tp.write_text(json.dumps(_assistant(now - 10, "claude-haiku-5-5")) + "\n")
    d = _detail(ws, "job:j")
    assert len(d["stream"]) == 1 and d["model"]["ids"] == ["claude-haiku-5-5"]


def test_resumed_session_history_before_since_is_not_this_job(tmp_path):
    ws = tmp_path / "ws"
    jd = _finished(ws, "j", cmd=["claude", "-p", "--resume", "x"])
    now = time.time()
    tp = _session(jd, tmp_path, [_assistant(now - 7200, "claude-haiku-5-5"),
                                 _assistant(now - 60, "claude-opus-5-5")], mode="resumed")
    # rewrite the since to an hour ago (already so) -- the 2h-old message is excluded
    assert tp.exists()
    assert _items(ws)["j"]["model"]["ids"] == ["claude-opus-5-5"]
