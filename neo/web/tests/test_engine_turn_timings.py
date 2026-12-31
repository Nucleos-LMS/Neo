"""Goal 3: per-ENGINE turn timing.

"Match Claude Code's speed" needs a number per harness. turn_timings had no
engine or model column, so Neo-loop turns and Claude Code turns were averaged
together (and Neo-loop web turns, which run in the legacy worker, were not
recorded at all). Pinned here:

1. Storage: the additive columns migrate onto an OLD table, round-trip, and
   ``turn_latency_summary()["by_engine"]`` splits the numbers per engine.
2. Neo's loop stamps the clock: model time + round trips per step, tool time,
   first tool, first visible, and ``result.timings`` carries it back.
3. The Claude Code warm-session drain folds the ResultMessage's own
   accounting (duration_api_ms, num_turns, usage) into the turn's clock and
   stamps first token / first tool.
4. The worker path (where Neo-loop web turns run) records a row with the
   engine, measured from when the session daemon ACCEPTED the turn.

Mutation checks (each fails one test): drop the ALTER loop; drop
``by_engine``; drop ``clock.add_tool`` / ``clock.mark("first_tool")`` /
``clock=clock`` on _chat_step in agent_loop; drop ``_clock_result`` in the
drain; drop ``_log_worker_timing`` from _execute_neo_turn; drop the
``ECHO_TURN_ACCEPTED_AT`` env in _spawn_legacy.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for p in (str(REPO_ROOT), str(Path(__file__).parent)):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core.storage import Store  # noqa: E402
from neo.core.turn_clock import TurnClock  # noqa: E402


# --------------------------------------------------------------------------- #
# 1. storage                                                                  #
# --------------------------------------------------------------------------- #

def test_old_table_gets_the_engine_columns_additively(tmp_path):
    db = tmp_path / "s.db"
    c = sqlite3.connect(db)
    c.execute(
        "CREATE TABLE turn_timings (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " task_number INTEGER NOT NULL, started_at INTEGER NOT NULL,"
        " delivered_at INTEGER NOT NULL, cold INTEGER NOT NULL DEFAULT 0,"
        " context_ms INTEGER, partials INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL)")
    c.execute("INSERT INTO turn_timings (task_number, started_at, delivered_at,"
              " cold, created_at) VALUES (1, 100, 140, 1, 140)")
    c.commit()
    c.close()
    st = Store(db)
    st.log_turn_timing(2, started_at=200, delivered_at=210, cold=True,
                       engine="neo", model="neo/claude-opus-5-5",
                       total_ms=10_250, model_ms=8000, tool_ms=1200,
                       round_trips=3, first_token_ms=2100, first_tool_ms=3000,
                       context_built_ms=300, input_tokens=90_000,
                       cache_read_tokens=60_000, not_a_column=5)
    with sqlite3.connect(db) as c2:
        row = c2.execute(
            "SELECT engine, model, total_ms, model_ms, tool_ms, round_trips,"
            " first_token_ms, first_tool_ms, context_built_ms, input_tokens,"
            " cache_read_tokens FROM turn_timings WHERE task_number=2").fetchone()
        old = c2.execute("SELECT engine FROM turn_timings WHERE task_number=1").fetchone()
    assert row == ("neo", "neo/claude-opus-5-5", 10_250, 8000, 1200, 3,
                   2100, 3000, 300, 90_000, 60_000)
    assert old == (None,)


def test_summary_splits_by_engine(tmp_path):
    st = Store(tmp_path / "s.db")
    for ms in (20_000, 30_000, 40_000):
        st.log_turn_timing(1, started_at=0, delivered_at=ms // 1000, cold=True,
                           engine="neo", total_ms=ms, first_visible_ms=ms // 4,
                           round_trips=4, model_ms=ms - 2000, tool_ms=1500,
                           input_tokens=100, cache_read_tokens=0)
    for ms in (8_000, 9_000):
        st.log_turn_timing(2, started_at=0, delivered_at=ms // 1000, cold=False,
                           engine="claude_code", total_ms=ms,
                           first_visible_ms=1000, input_tokens=100,
                           cache_read_tokens=90)
    st.log_turn_timing(3, started_at=0, delivered_at=50, cold=False)  # old-style row
    by = st.turn_latency_summary()["by_engine"]
    assert set(by) == {"neo", "claude_code", "unknown"}
    assert by["neo"]["n"] == 3 and by["neo"]["e2e_p50_ms"] == 30_000
    assert by["neo"]["first_visible_p50_ms"] == 7_500
    assert by["neo"]["round_trips_p50"] == 4
    assert by["neo"]["cache_read_share"] == 0.0
    assert by["claude_code"]["e2e_p50_ms"] in (8_000, 9_000)
    assert by["claude_code"]["cache_read_share"] == 0.9
    # A row with no total_ms falls back to the second-granularity stamps.
    assert by["unknown"]["e2e_p50_ms"] == 50_000


def test_clock_measures_from_a_wall_clock_accept_in_another_process():
    c = TurnClock(accepted_wall=time.time() - 2.0)
    assert 1900 <= c.elapsed_ms() < 4000
    c.mark("first_tool")
    first = c.marks["first_tool"]
    c.mark("first_tool")
    assert c.marks["first_tool"] == first  # first stamp wins
    # A nonsense accept time (clock skew, garbage env) is ignored.
    assert TurnClock(accepted_wall=time.time() + 999).elapsed_ms() < 1000


def test_clock_usage_reads_both_dialects():
    c = TurnClock()
    c.add_usage({"prompt_tokens": 1000,
                 "prompt_tokens_details": {"cached_tokens": 600}})
    c.add_usage({"input_tokens": 10, "cache_read_input_tokens": 900,
                 "cache_creation_input_tokens": 90})
    assert c.input_tokens == 2000 and c.cache_read_tokens == 1500


# --------------------------------------------------------------------------- #
# 2. Neo's loop stamps the clock                                              #
# --------------------------------------------------------------------------- #

def _resp(content=None, tool_calls=None, usage=None):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    out = {"choices": [{"message": msg}]}
    if usage:
        out["usage"] = usage
    return out


def test_neo_loop_reports_model_and_tool_time(monkeypatch, tmp_path):
    from neo.core import agent_loop, providers

    monkeypatch.setenv("ECHO_EXTERNAL_TOOLS", "1")
    monkeypatch.setenv("ECHO_EXTERNAL_STREAM", "0")
    monkeypatch.setattr(agent_loop, "tool_policy", lambda u, s: agent_loop.OPEN)
    monkeypatch.setattr(providers, "_api_key", lambda p, u=None: "sk-test")
    script = [
        _resp(tool_calls=[{"id": "c1", "type": "function", "function": {
            "name": "bash", "arguments": json.dumps({"command": "sleep 0.2; echo hi"})}}],
            usage={"prompt_tokens": 500}),
        _resp(content="done", usage={"prompt_tokens": 700}),
    ]

    def fake_post(spec, key, payload, timeout_sec):
        time.sleep(0.05)
        return script.pop(0)
    monkeypatch.setattr(agent_loop, "_post_chat", fake_post)
    tools_seen = []
    clock = TurnClock()
    out = agent_loop.run_external_turn(
        model="gpt-5.4", system_prompt="BASE", context_prompt="ASK",
        workspace=tmp_path, user="a@x.com", store=object(),
        on_tool_call=tools_seen.append, clock=clock)
    t = out.timings
    assert t is not None and t["engine"] == "neo" and t["model"] == "gpt-5.4"
    assert t["round_trips"] == 2
    assert t["model_ms"] >= 90
    assert t["tool_ms"] >= 180
    assert t["first_tool_ms"] is not None and t["first_token_ms"] is not None
    assert t["first_token_ms"] <= t["first_tool_ms"]
    assert t["first_visible_ms"] is not None  # the activity line went out
    assert t["input_tokens"] == 1200


# --------------------------------------------------------------------------- #
# 3. Claude Code warm-session drain                                           #
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_session_drain_folds_the_result_accounting_into_the_clock(
        monkeypatch, tmp_path):
    import neo.web.neo_session as es
    from claude_agent_sdk import AssistantMessage, ResultMessage, ToolUseBlock
    from test_neo_session import FakeClient, FakeStore, _assistant, _drain, _task

    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setattr(es, "_workspace_for",
                        lambda task: tmp_path / f"task-{task['task_number']}")
    tool = AssistantMessage(
        content=[ToolUseBlock(id="t1", name="Bash", input={"command": "ls"})],
        model="m")
    result = ResultMessage(
        subtype="success", duration_ms=9000, duration_api_ms=7000,
        is_error=False, num_turns=3, session_id="s", result="ok",
        usage={"input_tokens": 5, "cache_read_input_tokens": 95})
    fake = FakeClient(auto_replies=[[_assistant("on it"), tool, result]])
    mgr = es.SessionManager(client_factory=lambda o: fake,
                            progress_interval=float("inf"))
    clock = TurnClock()
    await mgr.submit_turn(FakeStore(), _task(51), "hi", "SYS",
                          context_prompt="CTX", on_turn_complete=lambda t: None,
                          clock=clock)
    await _drain(mgr, 51)
    assert clock.engine == "claude_code"
    assert clock.round_trips == 3 and clock.model_ms == 7000
    assert clock.tool_ms == 2000  # the CLI's non-model time
    assert clock.input_tokens == 100 and clock.cache_read_tokens == 95
    assert "first_token" in clock.marks and "first_tool" in clock.marks


# --------------------------------------------------------------------------- #
# 4. the worker path (Neo-loop web turns)                                     #
# --------------------------------------------------------------------------- #

def test_worker_turn_logs_engine_row_from_the_accept_time(monkeypatch, tmp_path):
    from neo.web.routes import tasks as tasks_mod

    rows = []

    class _St:
        def log_turn_timing(self, tn, **kw):
            rows.append((tn, kw))

    monkeypatch.setenv(tasks_mod.TURN_ACCEPTED_ENV, f"{time.time() - 3:.3f}")
    clock = TurnClock(accepted_wall=tasks_mod._accepted_wall_from_env())
    assert tasks_mod.TURN_ACCEPTED_ENV not in os.environ  # consumed once
    clock.engine, clock.model = "neo", "neo/claude-opus-5-5"
    clock.add_model(1500, round_trips=2)
    tasks_mod._log_worker_timing(_St(), 7, clock, context_ms=250)
    (tn, kw), = rows
    assert tn == 7 and kw["engine"] == "neo" and kw["cold"] is True
    assert kw["total_ms"] >= 2900  # includes the time before this process ran
    assert kw["round_trips"] == 2 and kw["context_ms"] == 250


def test_execute_echo_turn_wires_the_clock():
    src = (REPO_ROOT / "neo" / "web" / "routes" / "tasks.py").read_text()
    body = src.split("def _execute_neo_turn(", 1)[1].split("\ndef ", 1)[0]
    assert "clock=_clock" in body
    assert "_log_worker_timing(store, task_number, _clock" in body


def test_legacy_spawn_hands_over_the_accept_time(monkeypatch):
    import neo.web.session_worker as sw

    captured = {}

    class _P:
        def __init__(self, argv, **kw):
            captured.update(kw)
    monkeypatch.setattr(sw.subprocess, "Popen", _P)
    w = sw.SessionWorker.__new__(sw.SessionWorker)
    w._legacy_accepted_at = {9: 1234.5}
    sw.SessionWorker._spawn_legacy(w, 9, "hi")
    assert captured["env"]["ECHO_TURN_ACCEPTED_AT"] == "1234.500"
    assert 9 not in w._legacy_accepted_at
