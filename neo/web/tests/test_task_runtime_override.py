"""The per-thread runtime override — Neo is the OPT-IN now.

Owner decision: "Roll it back as option but not default for
everyone including me." Two days of org-wide Neo-loop default surfaced gaps
(no image input, no compaction, slower, fast-lane misreads), so:

  * tasks.runtime NULL/"" = the Claude Code harness — the default for EVERY
    thread, new and existing, because absent means default (no backfill);
  * runtime="neo" opts that ONE thread into Neo's loop, for testing while
    the gaps close;
  * runtime="claude_code" (written during the 11-10..11-12 cutover window)
    stays accepted and means the same as the default;
  * there is NO org-wide knob — the column, the PATCH route and the picker
    rows are the entire surface.
"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import engine, providers  # noqa: E402
from neo.core.storage import Store  # noqa: E402


@pytest.fixture(autouse=True)
def _no_break_glass(monkeypatch):
    """These tests are about the PER-THREAD override, not the operator env.
    RUNNER_BACKEND too: another test file leaves "cli" in os.environ, and
    the default branch reads it."""
    monkeypatch.delenv("ECHO_CLAUDE_CODE_FALLBACK", raising=False)
    monkeypatch.delenv("RUNNER_BACKEND", raising=False)


# --- the seam ------------------------------------------------------------------

def test_no_runtime_means_claude_code():
    """The default world: a Claude turn with no runtime pin runs on the
    Claude Code harness. This is what makes the rollback cover
    every existing thread — an old task row has no runtime value at all."""
    for rt in (None, "", "  "):
        d = engine.decide("claude-opus-5", runtime=rt)
        assert d.backend == engine.SDK
        assert d.provider is None


def test_cutover_era_claude_code_rows_mean_the_default():
    """Rows written while "claude_code" was the escape hatch must keep
    working and mean exactly what the default now means."""
    d = engine.decide("claude-opus-5", runtime=engine.RUNTIME_CLAUDE_CODE)
    assert d.backend == engine.SDK
    assert d.provider is None


def test_neo_runtime_opts_this_thread_into_the_loop():
    d = engine.decide("claude-opus-5", runtime=engine.RUNTIME_NEO)
    assert d.backend == engine.EXTERNAL
    assert d.model == "neo/claude-opus-5"
    assert d.provider == "anthropic"


def test_break_glass_overrides_even_a_neo_pin(monkeypatch):
    """Operator recovery wins: ECHO_CLAUDE_CODE_FALLBACK=1 forces the SDK
    even on a thread pinned to Neo's loop."""
    monkeypatch.setenv("ECHO_CLAUDE_CODE_FALLBACK", "1")
    d = engine.decide("claude-opus-5", runtime=engine.RUNTIME_NEO)
    assert d.backend == engine.SDK


def test_runtime_never_captures_an_external_model():
    """A GPT id always goes to its own provider — the provider check
    outranks the runtime column in both directions."""
    gpt = providers.MODEL_CATALOG["openai"][0]["id"]
    for rt in (None, engine.RUNTIME_NEO, engine.RUNTIME_CLAUDE_CODE):
        d = engine.decide(gpt, runtime=rt)
        assert d.backend == engine.EXTERNAL
        assert d.provider == "openai"


def test_dispatch_reads_the_runtime_off_the_task_row(monkeypatch):
    """neo.core.runner._run_dispatch looks the task up itself — the callers never had
    a runtime argument to forget. A neo-pinned row must go external."""
    from neo.core import agent_loop, runner

    class _St:
        def get_task(self, n):
            assert n == 7
            return {"task_number": 7, "runtime": "neo"}

    marker = runner.RunResult()
    monkeypatch.setattr(agent_loop, "run_external_turn", lambda **kw: marker)
    monkeypatch.setattr(runner, "_run_via_sdk",
                        lambda **kw: pytest.fail("a neo thread must not pick the SDK"))

    out = runner._run_dispatch(
        prompt="p", workspace="/tmp", session_uuid=None, resume=False, claude_bin=None,
        timeout_sec=1, on_tool_call=None, on_text_chunk=None, on_partial=None,
        partial_retain=False, extra_flags=[], store=_St(), thread_ts=None,
        task_number=7, backend="sdk", model="claude-opus-5", requester=None)
    assert out is marker


def test_an_unreadable_store_leaves_the_thread_on_the_default(monkeypatch):
    """Fails to the DEFAULT: a store error must never opt a thread into
    Neo's loop — it runs on the Claude Code harness like every other
    unpinned thread."""
    from neo.core import providers as _prov, runner

    class _Boom:
        def get_task(self, n):
            raise RuntimeError("db is down")

    marker = runner.RunResult()
    monkeypatch.setattr(_prov, "run_external",
                        lambda **kw: pytest.fail("a store error must not go external"))
    monkeypatch.setattr(runner, "_run_via_sdk", lambda **kw: marker)

    out = runner._run_dispatch(
        prompt="p", workspace="/tmp", session_uuid=None, resume=False, claude_bin=None,
        timeout_sec=1, on_tool_call=None, on_text_chunk=None, on_partial=None,
        partial_retain=False, extra_flags=[], store=_Boom(), thread_ts=None,
        task_number=7, backend="sdk", model="claude-opus-5", requester=None)
    assert out is marker


def test_the_warm_session_accepts_a_default_thread():
    """neo_session must ACCEPT an unpinned Claude thread (the default is
    the SDK harness again) and decline a neo-pinned one to the provider
    path. Pinned at the seam the session consults."""
    task = {"model": None, "runtime": ""}
    d = engine.decide((task or {}).get("model") or None,
                      runtime=(task or {}).get("runtime"))
    assert d.backend == engine.SDK

    task = {"model": None, "runtime": "neo"}
    d = engine.decide((task or {}).get("model") or None,
                      runtime=(task or {}).get("runtime"))
    assert d.backend == engine.EXTERNAL
    assert d.provider == "anthropic"


# --- the storage ---------------------------------------------------------------

def _store_with_task():
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    tn, _ = st.get_or_create_task(
        thread_ts="web-rt", session_uuid="u1", conversation_id=None,
        local_task_id="web-rt", user_message="New conversation", now=1000,
        task_kind="dm_claude",
    )
    return st, tn


def test_existing_tasks_default_to_claude_code():
    """A task created before (or without) any runtime write reads back "" —
    absent means the default harness, which is what covers every
    pre-existing thread with no backfill."""
    st, tn = _store_with_task()
    assert st.get_task(tn)["runtime"] == ""


def test_runtime_round_trips_and_clears():
    st, tn = _store_with_task()
    st.set_task_runtime(tn, "neo")
    assert st.get_task(tn)["runtime"] == "neo"
    st.set_task_runtime(tn, None)
    assert st.get_task(tn)["runtime"] == ""
    st.set_task_runtime(tn, "  NEO ")  # normalised, same as the seam
    assert st.get_task(tn)["runtime"] == "neo"


# --- the API contract ----------------------------------------------------------

def test_the_route_vocabulary_is_closed():
    """PATCH /tasks/{n}/runtime validates against engine.RUNTIMES — pin the
    set so a new value is a deliberate edit here, not drift."""
    assert engine.RUNTIMES == ("", engine.RUNTIME_NEO, engine.RUNTIME_CLAUDE_CODE)
    assert engine.RUNTIME_NEO == "neo"
    assert engine.RUNTIME_CLAUDE_CODE == "claude_code"
