"""Routing is COLD-ONLY: a routed model override must never tear down a warm
session. The original per-turn recreate flip-flopped a pinned
thread Fable<->Opus on short follow-ups, cold-starting the session each time
— the thread lost its live tool state ("Neo forgot its tools") and the
context rebuild cost more than the cheaper model saved. Disabled in prod via
ECHO_TURN_ROUTING=0 until this guard shipped.

Three behaviors, one test each so a dropped line fails exactly one:
  * warm session + routed override -> SAME session answers, no recreate;
  * cold turn + routed override -> the override still picks the model
    (routing keeps working where it is safe);
  * a PIN change with no override -> still recreates (the rule:
    that is the user's own deliberate switch).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT), str(Path(__file__).parent)):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo.web.neo_session as es  # noqa: E402

from test_neo_session import (  # noqa: E402
    FakeClient,
    FakeStore,
    _assistant,
    _drain,
    _result,
    _task,
)


@pytest.fixture()
def session_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setattr(
        es, "_workspace_for",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    return tmp_path


def _mgr_with_counted_factory():
    created: list[FakeClient] = []

    def factory(options):
        c = FakeClient(auto_replies=[
            [_assistant("beat"), _result("answer")],
            [_assistant("beat"), _result("answer")],
        ])
        created.append(c)
        return c

    mgr = es.SessionManager(client_factory=factory,
                            progress_interval=float("inf"))
    return mgr, created


@pytest.mark.asyncio
async def test_routed_override_never_recreates_a_warm_session(session_env):
    mgr, created = _mgr_with_counted_factory()
    store = FakeStore()
    task = dict(_task(51), model="claude-fable-5")

    await mgr.submit_turn(store, task, "hard question", "SYS",
                          context_prompt="CTX",
                          on_turn_complete=lambda t: None,
                          model_override=None)
    await _drain(mgr, 51)
    warm = mgr.sessions[51]
    assert len(created) == 1

    # Router classifies the follow-up light and offers a cheaper model: the
    # warm session must win — same session object, no second client.
    await mgr.submit_turn(store, task, "ok what else?", "SYS",
                          context_prompt="CTX",
                          on_turn_complete=lambda t: None,
                          model_override="claude-opus-5-5")
    await _drain(mgr, 51)
    assert mgr.sessions[51] is warm, "routed override recreated a warm session"
    assert len(created) == 1
    assert mgr.sessions[51].model == "claude-fable-5"


@pytest.mark.asyncio
async def test_cold_turn_still_takes_the_routed_model(session_env):
    mgr, created = _mgr_with_counted_factory()
    store = FakeStore()
    task = dict(_task(52), model="claude-fable-5")

    await mgr.submit_turn(store, task, "thanks!", "SYS",
                          context_prompt="CTX",
                          on_turn_complete=lambda t: None,
                          model_override="claude-opus-5-5")
    await _drain(mgr, 52)
    assert len(created) == 1
    assert mgr.sessions[52].model == "claude-opus-5-5", \
        "cold-only routing must still route the COLD turn"


@pytest.mark.asyncio
async def test_pin_change_without_override_still_recreates(session_env):
    mgr, created = _mgr_with_counted_factory()
    store = FakeStore()

    await mgr.submit_turn(store, dict(_task(53), model="claude-fable-5"),
                          "hi", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await _drain(mgr, 53)
    assert len(created) == 1

    # The user repins the TASK (no router override on the turn): the
    # behavior stands — tear down, recreate on the new pin.
    await mgr.submit_turn(store, dict(_task(53), model="claude-opus-5-5"),
                          "continue", "SYS", context_prompt="CTX",
                          on_turn_complete=lambda t: None)
    await _drain(mgr, 53)
    assert len(created) == 2, "pin change must still recreate the session"
    assert mgr.sessions[53].model == "claude-opus-5-5"


# --- Claude Code kill ---------------------------------
# This file unit-tests the warm Claude SESSION layer (neo_session and the
# machinery over it). Since the kill, engine.decide routes every Claude turn
# — the default included — to Neo's own loop, and submit_turn correctly
# DECLINES it; the session layer only runs behind the operator break-glass
# env. Pinning it here keeps the recovery path tested without weakening the
# cutover: no production code reads this, and the cutover's own contract is
# pinned in test_engine_seam / test_model_picker / test_neo_claude_provider.
import pytest as _pytest


@_pytest.fixture(autouse=True)
def _claude_code_break_glass(monkeypatch):
    monkeypatch.setenv("ECHO_CLAUDE_CODE_FALLBACK", "1")
