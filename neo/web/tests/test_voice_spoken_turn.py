"""Voice: a turn spoken on a LIVE call
gets ONE surface rule — the first text block is a short spoken answer, the
details follow — and a typed turn is unchanged.

Assumption: spoken-first applies to EVERY turn
on a live call. The approval card is the veto.

Pinned here:
1. Liveness (``tasks._turn_is_spoken``): an open call with recent activity is
   live; an orphaned open row (browser closed without /end — staging has 7,
   the oldest 46 days) is NOT, an ended call is not, and a probe error fails
   closed to typed.
2. The composer passes ``spoken=True`` to the session worker only on a live
   call; a typed submit keeps its old two-argument shape.
3. The session worker puts the rule in THIS turn's per-turn note, never in
   the cached per-session system prompt, and only when asked.
4. The legacy path (``_execute_neo_turn`` → ``runner.run``) carries it too,
   and ``runner.run`` prepends it only when ``spoken`` is true.
5. The rule never leaks into any static/built surface prompt.

Mutation checks (each turns a test red): drop the window check in
``_turn_is_spoken``; make ``_skw`` unconditional; hard-wire the legacy ``spoken=``; drop the ``if spoken:`` in
``SessionWorker._run_turn`` or ``runner.run``; put the rule into
``build_web_prompt``.

Fakes only, no real Claude. Paths are relative to this file.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

import neo.core.shared_prompts as sp  # noqa: E402
import neo.web.routes.tasks as T  # noqa: E402
import neo.web.session_worker as sw  # noqa: E402

ALEX = "alex@example.com"
NOW = 2_000_000_000


def _store_with_task():
    from neo.core.storage import Store

    st = Store(Path(tempfile.mktemp(suffix=".db")))
    tn, _ = st.get_or_create_task(thread_ts="web-v", session_uuid="u", conversation_id=None,
                                   local_task_id="web-v", user_message="hi", now=1000,
                                   task_kind="dm_claude", owner_email=ALEX)
    return st, tn


def _open_call(st, tn, *, started_at, call_id="wc-test"):
    st.start_web_call(call_id=call_id, task_number=tn, owner_email=ALEX,
                      transport="web", now=started_at)
    return call_id


# --- 1. liveness -------------------------------------------------------------

def test_no_call_is_typed():
    st, tn = _store_with_task()
    assert T._turn_is_spoken(st, tn, now=NOW) is False


def test_a_freshly_opened_call_is_spoken():
    st, tn = _store_with_task()
    _open_call(st, tn, started_at=NOW - 30)
    assert T._turn_is_spoken(st, tn, now=NOW) is True


def test_an_orphaned_open_call_is_not_spoken():
    """The browser closed without POST /end: ended_at stays NULL forever. That
    thread's typed turns must not inherit a spoken rule."""
    st, tn = _store_with_task()
    _open_call(st, tn, started_at=NOW - T.SPOKEN_LIVE_WINDOW_SECS - 60)
    assert T._turn_is_spoken(st, tn, now=NOW) is False


def test_a_long_call_stays_live_while_turns_keep_arriving():
    st, tn = _store_with_task()
    cid = _open_call(st, tn, started_at=NOW - 3 * T.SPOKEN_LIVE_WINDOW_SECS)
    st.log_web_call_turn(call_id=cid, task_number=tn, message_id=None, now=NOW - 60)
    assert T._turn_is_spoken(st, tn, now=NOW) is True


def test_an_ended_call_is_typed():
    st, tn = _store_with_task()
    cid = _open_call(st, tn, started_at=NOW - 30)
    st.end_web_call(cid, reason="hangup", now=NOW - 5)
    assert T._turn_is_spoken(st, tn, now=NOW) is False


def test_a_probe_error_fails_closed_to_typed():
    class Boom:
        def active_web_call_for_task(self, tn):
            raise RuntimeError("db locked")
    assert T._turn_is_spoken(Boom(), 7, now=NOW) is False


# --- 2. the composer hands the flag to the session worker -------------------

def _compose(monkeypatch, st, tn, body):
    from neo.web import neo_session_client as esc
    from neo.web import fast_lane

    sent = []

    def fake_submit(tn_, body_, **kw):
        # Every submit names its requester since multi-user phase 1; that
        # is pinned in test_multiuser_phase1. Here only the
        # spoken flag is under test.
        assert "@" in kw.pop("requester", "")
        sent.append((body_, kw))
        return True
    monkeypatch.setattr(T, "_COMPOSER_RUN_SYNC", True, raising=False)
    monkeypatch.setattr(T, "_ensure_workspace_owned", lambda task: None, raising=False)
    monkeypatch.setattr(T, "mirror_to_channels", lambda *a, **k: None)
    monkeypatch.setattr(fast_lane, "try_fast_answer", lambda *a, **k: None)
    monkeypatch.setattr(esc, "available", lambda: True)
    monkeypatch.setattr(esc, "status", lambda tn_: "idle")
    monkeypatch.setattr(esc, "submit", fake_submit)
    task = dict(st.get_task(tn)); task["ai_title"] = "Voice thread"
    app = SimpleNamespace(state=SimpleNamespace(store=st))
    T._run_composer_message(app=app, store=st, task=task, body=body)
    return sent


def test_a_turn_on_a_live_call_is_dispatched_spoken(monkeypatch):
    import time as _t
    st, tn = _store_with_task()
    _open_call(st, tn, started_at=int(_t.time()) - 5)
    assert _compose(monkeypatch, st, tn, "what's on my calendar") == [
        ("what's on my calendar", {"spoken": True})]


def test_a_typed_turn_is_dispatched_exactly_as_before(monkeypatch):
    st, tn = _store_with_task()
    # No spoken kwarg: a typed turn carries only its requester.
    assert _compose(monkeypatch, st, tn, "what's on my calendar") == [
        ("what's on my calendar", {})]


def test_the_client_puts_spoken_on_the_wire_only_when_true(monkeypatch):
    from neo.web import neo_session_client as esc

    wire = []
    monkeypatch.setattr(esc, "_request",
                        lambda payload, timeout=None: wire.append(payload) or {"ok": True, "accepted": True})
    assert esc.submit(7, "typed") is True
    assert esc.submit(7, "spoken", spoken=True) is True
    assert "spoken" not in wire[0]
    assert wire[1]["spoken"] is True


# --- 3. the session worker: per-turn note, only when asked ------------------

class _Mgr:
    def __init__(self):
        self.sessions = {}
        self.calls = []

    async def try_steer(self, task, prompt, *, requester_email=None):
        return False

    async def submit_turn(self, store, task, prompt, system_prompt, **kw):
        self.calls.append({"prompt": prompt, "system_prompt": system_prompt, **kw})


def _worker_turn(tmp_path, req_extra):
    st, tn = _store_with_task()
    m = _Mgr()
    w = sw.SessionWorker(store=st, manager=m, sock_path=str(tmp_path / "w.sock"))
    w._build_turn = lambda task, prompt: {
        "system_prompt": "SYS", "context_prompt": "C", "time_note": "CLOCK",
        "deliver": lambda *a, **k: None}
    w._requester_of = lambda task: ALEX

    async def go():
        resp = await w.handle_request({"op": "turn", "task_number": tn,
                                       "prompt": "hello", **req_extra})
        await asyncio.gather(*list(w._turn_tasks))
        return resp
    assert asyncio.run(go())["accepted"] is True
    assert len(m.calls) == 1
    return m.calls[0]


def test_session_worker_adds_the_rule_to_a_spoken_turns_note(tmp_path):
    call = _worker_turn(tmp_path, {"spoken": True})
    assert sp.SPOKEN_TURN_RULE in call["time_note"]
    assert call["time_note"].startswith("CLOCK"), "the clock still leads the note"
    assert call["system_prompt"] == "SYS", "never baked into the per-session prompt"


def test_session_worker_leaves_a_typed_turn_alone(tmp_path):
    call = _worker_turn(tmp_path, {})
    assert call["time_note"] == "CLOCK"


def test_session_worker_ignores_a_truthy_non_bool(tmp_path):
    call = _worker_turn(tmp_path, {"spoken": "yes"})
    assert sp.SPOKEN_TURN_RULE not in call["time_note"]


# --- 4. legacy path + runner.run --------------------------------------------

@pytest.fixture
def legacy(monkeypatch, tmp_path):
    monkeypatch.setattr(T, "_resolve_workspace", lambda t: tmp_path)
    monkeypatch.setattr(T, "group_channel_kinds", lambda s, t: set())
    monkeypatch.setattr(T, "open_status", lambda s, t, skip_kinds=(): {})
    monkeypatch.setattr(T, "connected_channels", lambda s, t: [])
    monkeypatch.setattr(T, "_build_context_prompt", lambda s, n, p: p)
    monkeypatch.setattr(T, "_resolve_claude_env", lambda: None)
    monkeypatch.setattr(T, "_deliver_neo_reply", lambda *a, **k: True)
    monkeypatch.setattr(T, "_log_worker_timing", lambda *a, **k: None)
    import neo.core.workspace_guard as wg
    monkeypatch.setattr(wg, "ensure_workspace_guard", lambda *a, **k: None)
    monkeypatch.setattr(wg, "turn_requester", lambda *a, **k: ALEX)
    seen = []

    def fake_run(**kw):
        seen.append(kw)
        return SimpleNamespace(final_text="ok", error=None)
    monkeypatch.setattr(T, "_runner_module", lambda: SimpleNamespace(run=fake_run))

    def go(spoken_live: bool):
        import time as _t
        st, tn = _store_with_task()
        if spoken_live:
            _open_call(st, tn, started_at=int(_t.time()) - 5)
        monkeypatch.setattr(st, "update_task", lambda *a, **k: None)
        T._execute_neo_turn(st, dict(st.get_task(tn)), "hi")
        return seen[-1]
    return go


def test_legacy_turn_on_a_live_call_hands_runner_spoken(legacy):
    assert legacy(True).get("spoken") is True


def test_legacy_typed_turn_hands_runner_spoken_false(legacy):
    assert legacy(False).get("spoken") is False


def _runner_prompt(monkeypatch, tmp_path, **kw):
    import neo.core.runner as R

    got = {}
    monkeypatch.setattr(R, "ensure_brain_auth", lambda: None)
    monkeypatch.setattr(R, "_install_self_mod_guard", lambda *a, **k: (False, None))
    monkeypatch.setattr(R, "_billing_block", lambda *a, **k: None)

    def fake_dispatch(*a, **k):
        got["prompt"] = k.get("prompt", a[0] if a else None)
        raise _Stop
    # The first thing after prompt shaping that sees the prompt.
    monkeypatch.setattr(R, "_run_dispatch", fake_dispatch)
    with pytest.raises(_Stop):
        R.run("PROMPT", tmp_path, **kw)
    return got["prompt"]


class _Stop(Exception):
    pass


def test_runner_prepends_the_rule_only_for_a_spoken_turn(monkeypatch, tmp_path):
    spoken = _runner_prompt(monkeypatch, tmp_path, spoken=True)
    typed = _runner_prompt(monkeypatch, tmp_path)
    assert spoken.startswith(sp.SPOKEN_TURN_RULE) and spoken.endswith("PROMPT")
    assert typed == "PROMPT"


# --- 5. no leak into any non-spoken prompt -----------------------------------

def test_the_rule_never_leaks_into_a_surface_prompt():
    assert sp.spoken_turn_rule(False) == ""
    assert sp.spoken_turn_rule(True) == sp.SPOKEN_TURN_RULE
    for prompt in (sp.build_web_prompt(user=ALEX, include_time=False),
                   sp.build_slack_prompt(user=ALEX, include_time=False),
                   sp.build_email_prompt(user=ALEX),
                   sp.build_core_prompt(surface="web", user=ALEX),
                   sp.SLACK_PROMPT):
        assert sp.SPOKEN_TURN_RULE not in prompt
        assert "=== SPOKEN TURN ===" not in prompt


def test_the_dead_dual_loop_voice_prompt_is_gone():
    for name in ("VOICE_OUTPUT_POLICY", "VOICE_PROMPT", "build_voice_prompt"):
        assert not hasattr(sp, name), name


def test_the_rule_says_what_the_brief_says():
    r = sp.SPOKEN_TURN_RULE.lower()
    assert "first text block" in r and "read" in r and "aloud" in r
    for banned in ("markdown", "tables", "links", "card markers"):
        assert banned in r
    assert "later blocks" in r
