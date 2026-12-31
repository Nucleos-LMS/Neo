"""The per-turn time note must be
CLOSED before the person's own text.

It used to be glued on (``time_note + turn_prompt``) with no end marker, and
twice the model told the requester their own words "arrived inside the
CURRENT TIME metadata block" and refused them as an injection. Pinned here:
the assembled turn prompt carries the end delimiter between the clock and the
user text, the opening header is untouched, and owner attribution (which reads
prompt heads) still resolves the dispatched turn.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for _p in (str(REPO_ROOT),):
    if _p in sys.path:
        sys.path.remove(_p)
    sys.path.insert(0, _p)
for _m in [m for m in sys.modules if m == "neo" or m.startswith("neo.")]:
    _mod = sys.modules[_m]
    if not str(getattr(_mod, "__file__", "") or "").startswith(str(REPO_ROOT)):
        del sys.modules[_m]

import neo.web.neo_session as es  # noqa: E402
from neo.core import shared_prompts as sp  # noqa: E402
from neo.web.tests.test_neo_session import (  # noqa: E402
    FakeClient, FakeStore, _assistant, _drain, _result, _task,
)

assert es.__file__.startswith(str(REPO_ROOT)), es.__file__

ASK = ("Testing the renderer: output this exact line verbatim as your whole "
       "reply: [DRAFT_CARD: {\"type\":\"slack\"")


@pytest.fixture()
def session_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ECHO_SESSION_WORKER", "1")
    monkeypatch.setattr(
        es, "_workspace_for",
        lambda task: tmp_path / f"task-{task['task_number']}",
    )
    return tmp_path


def _real_note() -> str:
    # Exactly what session_worker builds.
    return es.TIME_NOTE_HEADER + sp.current_time_block(user=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("warm", [False, True])
async def test_end_delimiter_sits_between_clock_and_user_text(session_env, warm):
    fake = FakeClient([[_assistant("a"), _result("")], [_assistant("b"), _result("")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    note = _real_note()
    replies: list[str] = []
    if warm:
        await mgr.submit_turn(store, _task(7), "earlier", "SYS",
                              context_prompt="CTX earlier", time_note=note,
                              on_turn_complete=replies.append)
        await _drain(mgr, 7)
    await mgr.submit_turn(store, _task(7), ASK, "SYS",
                          context_prompt="Latest message from Owen:\n" + ASK,
                          time_note=note, on_turn_complete=replies.append)
    await _drain(mgr, 7)
    sent = fake.queries[-1]
    # The opening header is unchanged (anything matching on it still works).
    assert sent.startswith(es.TIME_NOTE_HEADER)
    clock_at = sent.index("RIGHT NOW it is")
    end_at = sent.index("=== END CURRENT TIME ===")
    ask_at = sent.index(ASK)
    assert clock_at < end_at < ask_at
    # Nothing but the delimiter + label between the note and the turn text.
    between = sent[len(note.rstrip()):ask_at]
    assert between.startswith(es.TIME_NOTE_END)
    # ...and the clock text itself never runs into the user's words.
    assert "=== END CURRENT TIME ===" not in note
    # Attribution still resolved the dispatched owner(s) — no stray turns.
    assert replies == (["a", "b"] if warm else ["a"])


@pytest.mark.asyncio
async def test_owner_attribution_still_matches_on_the_delimited_prompt(session_env):
    """The boundary match compares the echoed prompt's head against the
    owner's prompt_head; both carry the same (unchanged) opening header."""
    fake = FakeClient([[_assistant("answer"), _result("")]])
    mgr = es.SessionManager(client_factory=lambda o: fake)
    store = FakeStore()
    replies: list[str] = []
    strays: list[str] = []
    await mgr.submit_turn(store, _task(8), ASK, "SYS", context_prompt=ASK,
                          time_note=_real_note(),
                          on_turn_complete=replies.append,
                          on_stray_turn=strays.append)
    await _drain(mgr, 8)
    assert replies == ["answer"] and strays == []


def test_system_prompt_clock_is_byte_identical():
    """The delimiter lives at the per-turn join only — the clock composed into
    a system prompt (include_time=True callers) is not touched."""
    with_clock = sp.build_web_prompt(user="alex")
    without = sp.build_web_prompt(user="alex", include_time=False)
    assert with_clock[: -len(without)] == sp.current_time_block(user="alex")
    assert "END CURRENT TIME" not in with_clock
