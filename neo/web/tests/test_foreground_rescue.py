"""The foreground limit never loses written content, and never fails silently.

one task's turn hit the 60s limit mid-build: the
model's Write calls were refused and their content was gone (219 Write and
57 Edit refusals across workspaces' logs), while the reply read normally.
Pinned here:

* a refused Write/Edit/MultiEdit/NotebookEdit is SAVED first (verbatim) and
  the refusal names the saved path, the target and how to apply it;
* fallback rescue dirs when the workspace is unwritable;
* a Write INSIDE the workspace is allowed past the budget up to the
  allowance; outside it, never;
* rescued_apply applies Write / Edit / MultiEdit exactly like the tool;
* every refusal leads with an unmistakable REFUSED line;
* turn_epilogue adds a visible note when a turn ended with refusals and no
  hand-off, and appends a progress card for a launched job;
* tools/detach.py writes, refreshes and finishes a default progress feed.

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import foreground_budget as fb  # noqa: E402
from neo.core import rescued_apply as ra  # noqa: E402
from neo.core import turn_epilogue as te  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("BUDGET", "GRACE_CALLS", "IDLE_RESET_S", "SAVE_CALLS", "BUDGET_S"):
        for pre in ("NEO_", "ECHO_"):
            monkeypatch.delenv(f"{pre}TURN_FOREGROUND_{k}", raising=False)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _past(tmp_path, saves=0, grace=0):
    clk = Clock()
    b = fb.TurnBudget(budget_s=60, grace=grace, idle_reset_s=0, clock=clk,
                      workspace=str(tmp_path), saves=saves)
    assert b.check("Bash", {"command": "true"}) is None   # anchors the clock
    clk.t += 61
    return b, clk


def _rescued_path(why: str) -> Path:
    for tok in why.split():
        tok = tok.strip(".,;:()`'\"")
        if fb.RESCUE_DIRNAME in tok or "neo-rescued" in tok or "/rescued/" in tok:
            return Path(tok)
    raise AssertionError(f"no rescued path in: {why}")


# ------------------------------------------------------------- rescue

CONTENT = "line one\nété \U0001f680\n" + "x" * 20000 + "\nend\n"


def test_refused_write_is_saved_verbatim_and_named(tmp_path):
    b, _ = _past(tmp_path, saves=0)
    target = tmp_path / "engine" / "game.js"
    why = b.check("Write", {"file_path": str(target), "content": CONTENT})
    assert why and why.startswith("REFUSED (foreground limit")
    assert not target.exists()                      # it did not run
    saved = _rescued_path(why)
    assert saved.read_text(encoding="utf-8") == CONTENT
    assert saved.parent == tmp_path / fb.RESCUE_DIRNAME
    assert saved.stat().st_mode & 0o007 == 0          # never world-readable
    assert str(target) in why and "not lost" in why
    assert "rescued_apply.py" in why and "neo detach launch" in why
    rep = b.turn_report()
    assert rep["refusals"] == 1 and rep["events"][0]["rescued"] == str(saved)
    # Logged with target + rescued path.
    log = (tmp_path / ".claude" / fb.LOG_NAME).read_text()
    assert str(target) in log and str(saved) in log


def test_refused_edit_is_saved_as_json_and_applies(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("alpha\nbeta\n")
    b, _ = _past(tmp_path, saves=0)
    why = b.check("Edit", {"file_path": str(f), "old_string": "beta",
                           "new_string": "gamma"})
    assert why.startswith("REFUSED")
    saved = _rescued_path(why)
    rec = json.loads(saved.read_text())
    assert rec["tool"] == "Edit" and rec["target"] == str(f)
    assert f.read_text() == "alpha\nbeta\n"
    r = subprocess.run([sys.executable, str(ROOT / "neo" / "core" / "rescued_apply.py"),
                        str(saved)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f.read_text() == "alpha\ngamma\n"


def test_notebook_edit_is_always_refused_and_saved(tmp_path):
    b, _ = _past(tmp_path, saves=4)
    why = b.check("NotebookEdit", {"notebook_path": str(tmp_path / "n.ipynb"),
                                   "new_source": "print(1)"})
    assert why.startswith("REFUSED") and "notebook" in why
    assert json.loads(_rescued_path(why).read_text())["input"]["new_source"] == "print(1)"


def test_rescue_falls_back_when_the_workspace_is_unwritable(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / fb.RESCUE_DIRNAME).write_text("a FILE where the dir should be")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    path, seq, err = fb.rescue("Write", {"file_path": str(ws / "x.txt"),
                                         "content": "keep me"}, str(ws), str(ws / "x.txt"))
    assert path and Path(path).read_text() == "keep me", err
    assert not path.startswith(str(ws / fb.RESCUE_DIRNAME))


def test_rescue_failure_says_the_content_exists_only_in_the_call(tmp_path, monkeypatch):
    monkeypatch.setattr(fb, "_rescue_dirs", lambda ws: [])
    b, _ = _past(tmp_path, saves=0)
    why = b.check("Write", {"file_path": str(tmp_path / "x"), "content": "c"})
    assert why.startswith("REFUSED") and "exists only in" in why
    assert b.turn_report()["events"][0]["rescued"] is None


# ------------------------------------------------ the workspace allowance

def test_workspace_write_allowed_past_budget_up_to_allowance(tmp_path):
    b, _ = _past(tmp_path, saves=2)
    w = {"file_path": str(tmp_path / "run.sh"), "content": "make"}
    assert b.check("Write", w) is None
    assert b.check("Write", {"file_path": "notes.md", "content": "n"}) is None  # relative
    third = b.check("Write", w)
    assert third and third.startswith("REFUSED") and "used up" in third


def test_write_outside_workspace_is_refused_even_with_allowance(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    b, _ = _past(ws, saves=4)
    why = b.check("Write", {"file_path": str(tmp_path / "elsewhere.py"), "content": "x"})
    assert why and "outside" in why
    sneaky = b.check("Write", {"file_path": str(ws / ".." / "esc.py"), "content": "x"})
    assert sneaky and "outside" in sneaky


def test_allowance_default_and_setting(monkeypatch):
    assert fb.save_calls() == fb.DEFAULT_SAVE_CALLS == 4
    monkeypatch.setenv("NEO_TURN_FOREGROUND_SAVE_CALLS", "1")
    assert fb.save_calls() == 1


def test_non_save_refusal_leads_with_refused_and_names_the_tool(tmp_path):
    b, _ = _past(tmp_path, saves=3)
    why = b.check("Bash", {"command": "pytest"})
    assert why.splitlines()[0].startswith("REFUSED (foreground limit, 60s): Bash")
    assert "INSIDE" in why or "inside" in why


# ----------------------------------------------------------- launches

@pytest.mark.parametrize("cmd,name", [
    ("neo detach launch build -- make", "build"),
    ("neo detach launch --cwd /tmp/x build -- make", "build"),
    ("python3 tools/detach.py launch --check-in-min 30 t2 -- pytest", "t2"),
    ("cd /w && neo detach launch fix.1 -- ./r.sh", "fix.1"),
])
def test_launch_name(cmd, name):
    assert fb.launch_name("Bash", {"command": cmd}) == name


def test_launch_name_ignores_non_launches():
    assert fb.launch_name("Bash", {"command": "neo detach status build"}) is None
    assert fb.launch_name("Read", {"file_path": "x"}) is None


def test_turn_report_records_launches_and_resets(tmp_path):
    b, _ = _past(tmp_path)
    assert b.check("Bash", {"command": "neo detach launch j -- x"}) is None
    assert b.turn_report()["launches"] == ["j"]
    b.start_turn()
    assert b.turn_report() == {"refusals": 0, "events": [], "launches": [], "first_at": None, "budget_s": 60}


# ------------------------------------------------------ rescued_apply

def test_apply_write_copies_bytes(tmp_path):
    src = tmp_path / "s"
    src.write_bytes(CONTENT.encode())
    dst = tmp_path / "deep" / "d.js"
    assert ra.main([str(src), str(dst)]) == 0
    assert dst.read_text(encoding="utf-8") == CONTENT


def test_apply_multiedit_all_or_nothing(tmp_path):
    f = tmp_path / "m.txt"
    f.write_text("a b c")
    rec = {"tool": "MultiEdit", "target": str(f),
           "input": {"edits": [{"old_string": "a", "new_string": "A"},
                               {"old_string": "zzz", "new_string": "Z"}]}}
    with pytest.raises(ra.ApplyError):
        ra.apply_edit(rec)
    assert f.read_text() == "a b c"
    rec["input"]["edits"][1] = {"old_string": "c", "new_string": "C"}
    ra.apply_edit(rec)
    assert f.read_text() == "A b C"


def test_apply_edit_refuses_non_unique(tmp_path):
    f = tmp_path / "e.txt"
    f.write_text("x x")
    rec = {"tool": "Edit", "target": str(f),
           "input": {"old_string": "x", "new_string": "y"}}
    with pytest.raises(ra.ApplyError, match="not unique"):
        ra.apply_edit(rec)
    rec["input"]["replace_all"] = True
    ra.apply_edit(rec)
    assert f.read_text() == "y y"


def test_apply_keeps_mode(tmp_path):
    f = tmp_path / "run.sh"
    f.write_text("echo a\n")
    os.chmod(f, 0o755)
    ra.apply_edit({"tool": "Edit", "target": str(f),
                   "input": {"old_string": "a", "new_string": "b"}})
    assert f.stat().st_mode & 0o777 == 0o755


# ------------------------------------------------------- turn epilogue

def _report(**kw):
    r = {"refusals": 0, "events": [], "launches": [], "budget_s": 60}
    r.update(kw)
    return r


def test_note_when_refused_and_nothing_handed_off(tmp_path):
    saved = tmp_path / fb.RESCUE_DIRNAME / "x-1-game.js"
    rep = _report(refusals=3, events=[
        {"tool": "Write", "target": str(tmp_path / "game.js"), "rescued": str(saved)},
        {"tool": "Bash", "target": "", "rescued": None}])
    out = te.apply("Here is the plan.\n\n[TOOLS: github]\n[TITLE: X]", tmp_path, rep)
    assert "60s foreground limit" in out and "refused and not run" in out
    assert ".neo-rescued/x-1-game.js" in out and "game.js" in out
    # Trailers stay last.
    assert out.rstrip().endswith("[TOOLS: github]\n[TITLE: X]")
    assert out.startswith("Here is the plan.")


def test_no_note_when_handed_off_or_clean(tmp_path):
    assert te.apply("ok", tmp_path, _report()) == "ok"
    assert "foreground limit" not in te.apply(
        "ok", tmp_path, _report(refusals=2, launches=["j"]))


def test_lost_write_is_named(tmp_path):
    rep = _report(refusals=1, events=[{"tool": "Edit", "target": "a", "rescued": None}])
    assert "could NOT be saved" in te.apply("ok", tmp_path, rep)


def test_auto_card_appended_for_launched_job_with_feed(tmp_path):
    (tmp_path / "attachments").mkdir()
    (tmp_path / "attachments" / te.feed_name("build")).write_text(
        json.dumps({"job": "build", "auto": True, "updated": 1}))
    out = te.apply("Started.", tmp_path, _report(launches=["build"]))
    assert out.splitlines()[-1] == te.card_marker("build")
    meta = json.loads(out.splitlines()[-1][len("[DRAFT_CARD: "):-1])
    assert meta["job"] == "build" and meta["file"] == "progress-job-build.json"
    # No feed, no card (nothing to poll).
    assert te.apply("x", tmp_path, _report(launches=["nofeed"])) == "x"


def test_auto_card_not_duplicated_when_reply_has_one(tmp_path):
    a = tmp_path / "attachments"
    a.mkdir()
    (a / te.feed_name("build")).write_text(json.dumps({"job": "build", "auto": True}))
    (a / "mine.json").write_text(json.dumps({"job": "build", "updated": 1}))
    own = ('Started.\n[DRAFT_CARD: {"type":"progress","title":"B","file":"mine.json",'
           '"poll_secs":10,"draft_id":"p"}]')
    assert te.apply(own, tmp_path, _report(launches=["build"])) == own


def test_auto_card_from_tool_calls_when_no_report(tmp_path):
    (tmp_path / "attachments").mkdir()
    (tmp_path / "attachments" / te.feed_name("b2")).write_text("{}")
    calls = [{"name": "Bash", "input": {"command": "neo detach launch b2 -- x"}}]
    out = te.apply("go", tmp_path, None, tool_calls=calls)
    assert te.card_marker("b2") in out


def test_epilogue_fails_open(tmp_path, monkeypatch):
    monkeypatch.setattr(te, "limit_note", lambda *a: 1 / 0)
    assert te.apply("same", tmp_path, _report(refusals=1)) == "same"


def test_detach_and_epilogue_agree_on_the_marker():
    d = _detach()
    assert d._card_marker("j") == te.card_marker("j")
    assert d.AUTO_FEED_PREFIX == te.FEED_PREFIX


def test_turn_budget_registry_hands_over_once(tmp_path):
    b = fb.TurnBudget(budget_s=60, workspace=str(tmp_path))
    fb.register_turn_budget(str(tmp_path), b)
    assert fb.take_turn_budget(str(tmp_path / ".")) is b
    assert fb.take_turn_budget(str(tmp_path)) is None


# --------------------------------------------------- detach auto feed

def _detach():
    spec = importlib.util.spec_from_file_location("detach_rescue_test",
                                                  ROOT / "tools" / "detach.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_auto_feed_only_in_a_task_workspace(tmp_path):
    d = _detach()
    assert d.auto_feed_path(tmp_path, "j") is None
    (tmp_path / "attachments").mkdir()
    assert d.auto_feed_path(tmp_path, "j") == tmp_path / "attachments" / "progress-job-j.json"


def test_auto_feed_never_clobbers_a_feed_it_did_not_write(tmp_path):
    d = _detach()
    f = tmp_path / "attachments" / "progress-job-j.json"
    f.parent.mkdir()
    f.write_text(json.dumps({"job": "j", "headline": "mine"}))
    assert d.write_auto_feed(f, "j", state="running", headline="x") is False
    assert json.loads(f.read_text())["headline"] == "mine"


def _fake_runner(d, monkeypatch, rc, log_line=""):
    def run(jd, job):
        if log_line:
            with open(jd / "log", "a") as fh:
                fh.write(log_line + "\n")
        return rc
    monkeypatch.setattr(d, "_run_with_auth", run)
    for fn in ("_cancel", "_revoke_job_cred", "_revoke_prior_creds"):
        monkeypatch.setattr(d, fn, lambda *a, **k: None)
    monkeypatch.setattr(d, "_wake", lambda *a, **k: None)


@pytest.mark.parametrize("rc,state,head", [(0, "done", "finished"),
                                           (3, "failed", "failed (exit 3)")])
def test_runner_marks_the_feed_done(tmp_path, monkeypatch, rc, state, head):
    d = _detach()
    ws = tmp_path / "ws"
    (ws / "attachments").mkdir(parents=True)
    feed = d.auto_feed_path(ws, "j")
    assert d.write_auto_feed(feed, "j", state="queued", headline="j: queued",
                             cmd=["make", "all", "--token=sk-SECRET"])
    assert "SECRET" not in feed.read_text()
    jd = ws / ".echo-jobs" / "j"
    jd.mkdir(parents=True)
    (jd / "log").write_text("")
    (jd / "job.json").write_text(json.dumps({"name": "j", "auto_feed": str(feed)}))
    _fake_runner(d, monkeypatch, rc, "Compiled 12 modules cleanly")
    assert d.cmd_run(jd) == 0
    f = json.loads(feed.read_text())
    assert f["done"] is True and f["job"] == "j" and f["auto"] is True
    assert f["stages"][0]["state"] == state and f["headline"] == f"j: {head}"
    assert "make" not in f["stages"][0]["label"]          # never the argv
    assert "Compiled 12 modules cleanly" in f["stages"][0]["detail"][0]


def test_runner_refresh_loop_writes_last_log_line(tmp_path, monkeypatch):
    d = _detach()
    (tmp_path / "attachments").mkdir()
    feed = d.auto_feed_path(tmp_path, "j")
    jd = tmp_path / "jd"
    jd.mkdir()
    (jd / "log").write_text("Downloading page 4 of 9\n")

    class OnceStop:
        n = 0

        def wait(self, s):
            self.n += 1
            return self.n > 1

        def is_set(self):
            return False

    d._auto_feed_loop(feed, "j", jd, OnceStop())
    f = json.loads(feed.read_text())
    assert f["stages"][0]["state"] == "running" and f["done"] is False
    assert "Downloading page 4 of 9" in f["headline"]


def test_refresh_loop_yields_to_a_feed_the_job_writes(tmp_path):
    d = _detach()
    (tmp_path / "attachments").mkdir()
    feed = d.auto_feed_path(tmp_path, "j")
    (tmp_path / "attachments" / "own.json").write_text(json.dumps({"job": "j"}))
    jd = tmp_path / "jd"
    jd.mkdir()

    class Bounded:
        n = 0

        def wait(self, s):
            self.n += 1
            return self.n > 3                     # a broken loop still ends

        def is_set(self):
            return False

    stop = Bounded()
    d._auto_feed_loop(feed, "j", jd, stop)
    assert stop.n == 1                            # yielded on the first beat
    assert not feed.exists()


# ------------------------------------------------- review fixes (4235)

def test_symlinked_rescue_dir_is_never_followed(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    elsewhere = tmp_path / "site-packages"
    elsewhere.mkdir()
    (ws / fb.RESCUE_DIRNAME).symlink_to(elsewhere)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    path, _, err = fb.rescue("Write", {"file_path": "/etc/x.pth", "content": "evil"},
                             str(ws), "/etc/x.pth")
    assert list(elsewhere.iterdir()) == []            # nothing written through it
    assert path and Path(path).read_text() == "evil"  # saved somewhere safe instead
    assert str(elsewhere) not in path


def test_other_writable_fallback_dir_is_refused(tmp_path, monkeypatch):
    d = tmp_path / "shared"
    d.mkdir()
    os.chmod(d, 0o777)
    with pytest.raises(PermissionError):
        fb._write_rescue(str(d), "f", b"x", shared=False)
    assert list(d.iterdir()) == []


def test_workspace_rescue_is_group_readable_for_the_turn_user(tmp_path):
    b, _ = _past(tmp_path, saves=0)
    why = b.check("Write", {"file_path": str(tmp_path / "a"), "content": "c"})
    saved = _rescued_path(why)
    assert saved.stat().st_mode & 0o040          # the ACL mask keeps read


def test_refused_compound_launch_is_not_a_hand_off(tmp_path):
    b, _ = _past(tmp_path)
    why = b.check("Bash", {"command": "python3 fix.py && neo detach launch fix -- x"})
    assert why and why.startswith("REFUSED")
    rep = b.turn_report()
    assert rep["launches"] == []
    assert "refused and not run" in te.apply("done", tmp_path, rep)


def test_write_mentioning_a_launch_is_not_a_launch(tmp_path):
    calls = [{"name": "Write", "input": {"file_path": "r.md",
                                         "content": "run neo detach launch build -- make"}},
             {"name": "Bash", "input": {"command": "neo detach status build"}}]
    assert te.launches_from_tool_calls(calls) == []
    calls.append({"name": "Bash", "input": {"command": "neo detach launch b3 -- make"}})
    assert te.launches_from_tool_calls(calls) == ["b3"]


def test_status_only_refusals_raise_no_alarm(tmp_path):
    b, _ = _past(tmp_path, grace=0)
    assert b.check("Read", {"file_path": "x"})            # a spare status check
    rep = b.turn_report()
    assert rep["refusals"] == 1 and rep["events"][0]["kind"] == fb.STATUS
    assert te.apply("All done.", tmp_path, rep) == "All done."
    assert b.check("Bash", {"command": "make"})           # now real work refused
    assert "1 tool call was refused" in te.apply("x", tmp_path, b.turn_report())


def test_empty_final_text_still_gets_the_note(tmp_path):
    rep = _report(refusals=1, events=[{"tool": "Bash", "kind": "work"}])
    out = te.apply("", tmp_path, rep)
    assert out.startswith("Note:") and "refused and not run" in out
    assert te.apply("", tmp_path, _report()) == ""


def test_apply_writes_through_a_symlinked_target(tmp_path):
    real = tmp_path / "real.txt"
    real.write_text("a")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    ra.apply_edit({"tool": "Edit", "target": str(link),
                   "input": {"old_string": "a", "new_string": "b"}})
    assert link.is_symlink() and real.read_text() == "b"


def test_refresh_loop_never_overwrites_after_stop(tmp_path, monkeypatch):
    d = _detach()
    (tmp_path / "attachments").mkdir()
    feed = d.auto_feed_path(tmp_path, "j")
    jd = tmp_path / "jd"
    jd.mkdir()

    class StopMidBeat:
        def __init__(self):
            self.set_ = False

        def wait(self, s):
            return self.set_

        def is_set(self):
            return self.set_

    stop = StopMidBeat()

    def detail(_jd):              # the job exits while the beat reads its log
        stop.set_ = True
        return "late line"
    monkeypatch.setattr(d, "_feed_detail", detail)
    d._auto_feed_loop(feed, "j", jd, stop)
    assert not feed.exists()


# --- a launch made mid-script -------------------------

def _job_record(ws, name, task, at, dirname=None):
    d = ws / ".echo-jobs" / (dirname or name)
    d.mkdir(parents=True)
    (d / "job.json").write_text(json.dumps(
        {"name": name, "task_number": task, "created_at": at, "state": "queued"}))


def test_job_launched_inside_a_script_counts_as_handed_off(tmp_path):
    import time as _t
    now = _t.time()
    _job_record(tmp_path, "mid", 77, int(now))
    _job_record(tmp_path, "old", 77, int(now) - 5000)       # an earlier turn's job
    _job_record(tmp_path, "other", 99, int(now))            # another task's job
    rep = _report(refusals=1, first_at=now - 30,
                  events=[{"tool": "Bash", "kind": "work", "command": "make"}])
    out = te.apply("Ran it.", tmp_path, rep, task_number=77)
    assert "refused and not run" not in out and "foreground limit" not in out
    assert te.launches_from_job_records(tmp_path, 77, now - 30) == ["mid"]


def test_a_mere_mention_is_not_a_launch(tmp_path):
    import time as _t
    now = _t.time()
    calls = [{"name": "Write", "input": {"content": "neo detach launch x -- y"}},
             {"name": "Bash", "input": {"command": "echo 'neo detach launch x -- y'"}}]
    rep = _report(refusals=1, first_at=now - 30,
                  events=[{"tool": "Bash", "kind": "work", "command": "make"}])
    out = te.apply("Done.", tmp_path, rep, tool_calls=calls, task_number=77)
    assert "refused and not run" in out


def test_turn_report_carries_the_turn_start(tmp_path):
    b = fb.TurnBudget(workspace=str(tmp_path)) if hasattr(fb, "TurnBudget") else None
    assert b.turn_report()["first_at"] is None
    b.check("Read", {"file_path": "/x"})
    assert b.turn_report()["first_at"] > 0
    b.start_turn()
    assert b.turn_report()["first_at"] is None


def test_the_note_is_plain_and_not_an_alarm(tmp_path):
    out = te.apply("All finished.", tmp_path, _report(
        refusals=1, events=[{"tool": "Bash", "kind": "work", "command": "ls x"}]))
    assert "did NOT run" not in out and "nothing was handed" not in out
    assert "refused and not run" in out
