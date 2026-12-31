"""The always-free responder (neo/web/mid_turn_responder.py).

A message posted while the thread's turn is running gets a fast, honest
answer; "stop" stops the run through THE Stop path. Pinned here:

* stop detection: bare stops hit with no model call; work orders that say
  "cancel" never do; the model's stop flag needs a non-negated stop word,
* honesty rails: completion claims, markers, over-long and empty replies
  all fall back to the deterministic status line; no model → that line too,
* live status: progress row, in-flight row, workers, detached jobs,
* cooldown,
* the wiring in routes/tasks._dispatch: nothing running → nothing; running
  → a normal Neo message with NO status change; stop → stop_task_run,
* the routing purpose exists and is fast tier.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web import mid_turn_responder as mtr  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    mtr._last_reply_at.clear()
    for k in ("MID_TURN_RESPONDER", "MID_TURN_RESPONDER_COOLDOWN_S",
              "MID_TURN_RESPONDER_TIMEOUT_S"):
        monkeypatch.delenv("NEO_" + k, raising=False)
        monkeypatch.delenv("ECHO_" + k, raising=False)
    yield
    mtr._last_reply_at.clear()


class Store:
    def __init__(self, msgs=None, inflight=None):
        self.msgs = list(msgs or [])
        self.inflight = inflight
        self.appended = []
        self.updates = []

    def list_vulcan_messages(self, tn, since_id=0):
        return list(self.msgs)

    def get_turn_inflight(self, tn):
        return self.inflight

    def append_vulcan_message(self, **kw):
        self.appended.append(kw)
        return len(self.appended)

    def update_task(self, tn, **kw):
        self.updates.append((tn, kw))


TASK = {"task_number": 77}


def _model(reply, stop=False):
    calls = []

    def cj(prompt, **kw):
        calls.append((prompt, kw))
        return {"reply": reply, "stop": stop}
    cj.calls = calls
    return cj


def _respond(body, cj, store=None, st=None, now=None):
    posted, stopped = [], []
    out = mtr.respond(store or Store(), TASK, body,
                      status=lambda: st or {}, post=posted.append,
                      do_stop=lambda: stopped.append(1),
                      complete_json=cj, now=now)
    return out, posted, stopped


# --------------------------------------------------------------- stop

@pytest.mark.parametrize("body", [
    "stop", "Stop!", "STOP.", "cancel", "abort", "ok stop", "no stop",
    "please stop", "stop it", "stop now", "cancel that", "neo, stop",
    "stop what you're doing", "kill it", "halt", "stop right now",
])
def test_hard_stops(body):
    assert mtr.is_hard_stop(body)


@pytest.mark.parametrize("body", [
    "cancel the meeting with Bob", "stop by the store later",
    "don't stop", "can you stop the zoom recording on the 3pm call",
    "what's the status?", "", "kill the old branch after merging",
    "stop " + "x" * 80,
])
def test_not_hard_stops(body):
    assert not mtr.is_hard_stop(body)


def test_hard_stop_stops_without_a_model_call():
    cj = _model("hi")
    out, posted, stopped = _respond("stop", cj)
    assert out["action"] == "stop" and stopped == [1] and posted == []
    assert cj.calls == []


def test_model_stop_needs_a_real_stop_word():
    # Model says stop, message has a stop word → stop.
    out, posted, stopped = _respond("ok stop, wrong file entirely", _model("ok", True))
    assert out == {"action": "stop", "source": "model"} and stopped == [1]
    # Model says stop but the user said "don't stop" → no stop.
    out, posted, stopped = _respond("don't stop, keep going", _model("Noted.", True))
    assert out["action"] == "reply" and stopped == []
    # Model says stop with no stop word at all → no stop.
    out, posted, stopped = _respond("hmm that looks off", _model("Noted.", True),
                                    now=10_000)
    assert stopped == []


def test_cancel_some_other_thing_is_not_a_stop():
    out, posted, stopped = _respond("cancel the meeting with Bob",
                                    _model("Got it, the running turn has that.", False))
    assert stopped == [] and out["action"] == "reply"


# --------------------------------------------------------------- honesty rails

@pytest.mark.parametrize("reply", [
    "All done! The fix is shipped.", "I've sent the email.",
    "The tests passed.", "It's fixed now.", "That's been deployed.",
    "The PR is now merged.",
])
def test_completion_claims_fall_back(reply):
    st = {"progress": "Working — running pytest (2m)"}
    out, posted, _ = _respond("how's it going?", _model(reply), st=st)
    assert out["source"] == "fallback:completion-claim"
    assert posted and "running pytest" in posted[0]
    assert reply not in posted[0]


def test_honest_reply_passes_through():
    r = "Got it, the running turn has your note. It's running the test suite (2m in)."
    out, posted, _ = _respond("also check the logs", _model(r))
    assert out["source"] == "model" and posted == [r]


def test_innocent_phrases_are_not_claims():
    r = "Got it. You just sent that while it's still running pytest."
    out, posted, _ = _respond("x", _model(r))
    assert out["source"] == "model"


def test_markers_are_stripped_and_never_posted():
    r = 'Got it. [DRAFT_CARD: {"type":"email"}]'
    out, posted, _ = _respond("x", _model(r))
    assert out["source"] == "model" and posted == ["Got it."]


def test_a_marker_that_survives_cleaning_falls_back(monkeypatch):
    """Second layer: if stripping ever misses one, the reply is replaced."""
    monkeypatch.setattr(mtr, "_clean", lambda t: t)
    out, posted, _ = _respond("x", _model("Got it. [DRAFT_CARD: x]"))
    assert out["source"] == "fallback:marker" and "[DRAFT_CARD" not in posted[0]


@pytest.mark.parametrize("reply,src", [("", "fallback:empty"),
                                       ("x" * 900, "fallback:too-long")])
def test_empty_and_long_fall_back(reply, src):
    out, posted, _ = _respond("x", _model(reply))
    assert out["source"] == src and posted[0].startswith("Got your message.")


def test_no_model_posts_the_deterministic_line():
    out, posted, _ = _respond("x", lambda *a, **k: None, st={})
    assert out["source"] == "fallback:no-model"
    assert "can't see its progress" in posted[0] and "Stop" in posted[0]


def test_model_exception_falls_back():
    def boom(*a, **k):
        raise RuntimeError("provider down")
    out, posted, _ = _respond("x", boom)
    assert out["source"] == "fallback:no-model" and posted


def test_model_call_uses_the_routed_purpose_and_sees_live_status():
    cj = _model("Got it.")
    st = {"progress": "Working — editing api.py", "turn_age_secs": 130}
    store = Store(msgs=[{"author": "avery@org7.example", "kind": "message", "body": "fix it"},
                        {"author": "echo", "kind": "progress", "body": "Working"}])
    _respond("status?", cj, store=store, st=st)
    prompt, kw = cj.calls[0]
    assert kw["purpose"] == "mid_turn_responder"
    assert "editing api.py" in prompt and "2m" in prompt
    assert "User: fix it" in prompt and "status?" in prompt
    assert "NEVER claim" in kw["system"]


# --------------------------------------------------------------- cooldown

def test_cooldown_limits_replies_but_never_stops():
    out1, p1, _ = _respond("a", _model("Got it."), now=1000)
    out2, p2, _ = _respond("b", _model("Got it."), now=1005)
    assert out1["action"] == "reply" and out2 == {"action": "skip", "source": "cooldown"}
    out3, _, s3 = _respond("stop", _model("x"), now=1006)
    assert out3["action"] == "stop" and s3 == [1]
    out4, p4, _ = _respond("c", _model("Got it."), now=1030)
    assert out4["action"] == "reply"


def test_disabled_is_a_skip(monkeypatch):
    monkeypatch.setenv("NEO_MID_TURN_RESPONDER", "0")
    out, posted, stopped = _respond("stop", _model("x"))
    assert out["action"] == "skip" and not posted and not stopped


# --------------------------------------------------------------- live status

def test_gather_status(tmp_path):
    now = time.time()
    jobs = tmp_path / ".echo-jobs"
    (jobs / "build").mkdir(parents=True)
    (jobs / "build" / "job.json").write_text(json.dumps({"state": "running"}))
    (jobs / "build" / "log").write_text("")
    (jobs / "old").mkdir()
    (jobs / "old" / "job.json").write_text(json.dumps({"state": "running"}))
    (jobs / "old" / "DONE").write_text("")
    (jobs / "old" / "exit").write_text("0\n")
    store = Store(msgs=[{"kind": "progress", "body": "Working — running tests"}],
                  inflight={"started_at": int(now) - 200, "prompt": "fix the   bug"})
    st = mtr.gather_status(store, TASK, session_state="streaming",
                           worker_ages=[(123, 45)], workspace=tmp_path, now=now)
    assert st["progress"] == "Working — running tests"
    assert 199 <= st["turn_age_secs"] <= 201 and st["turn_ask"] == "fix the bug"
    assert st["workers"] == [{"pid": 123, "age_secs": 45}]
    states = {j["name"]: j["state"] for j in st["jobs"]}
    assert states == {"build": "running", "old": "finished (exit 0)"}
    block = mtr.status_block(st)
    assert "Detached job build: running" in block and "pid 123" in block
    line = mtr.deterministic_reply(st)
    assert "running tests" in line and "build" in line


def test_gather_status_unknown_is_unknown(tmp_path):
    st = mtr.gather_status(Store(msgs=[{"kind": "progress", "body": "Done."}]), TASK,
                           session_state=None, worker_ages=None, workspace=tmp_path)
    assert st["progress"] is None and st["workers"] is None and st["jobs"] == []
    assert mtr.status_block(st).startswith("(nothing visible")


def test_purpose_is_registered_fast_tier():
    from neo.domain import model_routing
    row, = [p for p in model_routing.PURPOSES if p["slug"] == mtr.PURPOSE]
    assert row["tier"] == "fast"


# --------------------------------------------------------------- wiring

@pytest.fixture
def wired(monkeypatch, tmp_path):
    from neo.web.routes import tasks as vt
    from neo.web.routes import api
    calls = {"stop": [], "mirror": [], "model": []}
    monkeypatch.setattr(vt, "_turn_is_spoken", lambda s, tn: False)
    monkeypatch.setattr(vt, "_resolve_workspace", lambda t: tmp_path)
    monkeypatch.setattr(vt, "mirror_to_channels",
                        lambda *a, **k: calls["mirror"].append(a))
    monkeypatch.setattr(api, "stop_task_run",
                        lambda base, tn, task, who: calls["stop"].append((tn, who)))
    from neo.core import intelligence

    def cj(prompt, **kw):
        calls["model"].append(kw)
        return {"reply": "Got it, the running turn has it.", "stop": False}
    monkeypatch.setattr(intelligence, "complete_json", cj)
    return vt, calls


def test_nothing_running_means_no_responder(wired, monkeypatch):
    vt, calls = wired
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: [])
    store = Store()
    assert vt._maybe_mid_turn_respond(store, dict(TASK), "hi", "avery@org7.example",
                                      session_streaming=False, sync=True) is False
    assert store.appended == [] and calls["model"] == []


def test_failed_worker_scan_stays_quiet(wired, monkeypatch):
    vt, calls = wired
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: None)
    assert vt._maybe_mid_turn_respond(Store(), dict(TASK), "hi", "n@x",
                                      session_streaming=False, sync=True) is False


def test_running_turn_gets_a_reply_and_no_status_change(wired, monkeypatch):
    vt, calls = wired
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: [])
    store = Store()
    assert vt._maybe_mid_turn_respond(store, dict(TASK), "how's it going?",
                                      "avery@org7.example",
                                      session_streaming=True, sync=True) is True
    (msg,) = store.appended
    assert msg["author"] == "echo" and msg["body"] == "Got it, the running turn has it."
    assert store.updates == []                 # status untouched: turn still runs
    assert calls["model"][0]["purpose"] == "mid_turn_responder"
    assert calls["mirror"]


def test_live_worker_alone_counts_as_running(wired, monkeypatch):
    vt, calls = wired
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: [(4242, 90)])
    store = Store()
    assert vt._maybe_mid_turn_respond(store, dict(TASK), "status?", "n@x",
                                      session_streaming=False, sync=True) is True
    assert len(store.appended) == 1


def test_stop_goes_through_the_stop_path(wired, monkeypatch):
    vt, calls = wired
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: [])
    store = Store()
    vt._maybe_mid_turn_respond(store, dict(TASK), "stop", "avery@org7.example",
                               session_streaming=True, sync=True)
    assert calls["stop"] == [(77, "avery")]
    assert store.appended == [] and calls["model"] == []


def test_spoken_turns_are_left_alone(wired, monkeypatch):
    vt, calls = wired
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: [])
    monkeypatch.setattr(vt, "_turn_is_spoken", lambda s, tn: True)
    assert vt._maybe_mid_turn_respond(Store(), dict(TASK), "hi", "n@x",
                                      session_streaming=True, sync=True) is False


def test_dispatch_calls_the_responder_without_replacing_the_turn():
    """The responder runs ALONGSIDE: the dispatch below it is unchanged."""
    src = (ROOT / "neo/web/routes/tasks.py").read_text()
    i = src.index("_maybe_mid_turn_respond(store, dict(task)")
    assert "session_streaming=_mid_turn" in src[i:i + 200]


def test_stop_route_and_responder_share_one_stop_path():
    src = (ROOT / "neo/web/routes/api.py").read_text()
    assert "def stop_task_run(" in src
    route = src[src.index('/stop"'):][:2500]
    assert "stop_task_run(" in route
