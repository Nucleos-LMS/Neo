"""Per-turn model routing: a Fable-pinned thread pays Fable only for the
turns that need Fable (neo/core/turn_router).

Short replies do not need the largest model. The router classifies each turn deterministically
(technical material / imperative verbs → heavy; short and plain → light;
the ambiguous middle asks the fast model), and the session layer recreates
the warm session on the routed model when it differs. A task not pinned to
Fable is never touched; ECHO_TURN_ROUTING=0 turns it all off.

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.core import turn_router as tr  # noqa: E402

FABLE = "claude-fable-5"
OPUS = "claude-opus-5-5"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("ECHO_TURN_ROUTING", raising=False)
    monkeypatch.setattr(tr, "default_model", lambda: OPUS)


class _Store:
    def __init__(self):
        self.audit = []

    def log_turn_audit(self, event, **kw):
        self.audit.append((event, kw))

    # the router's seat lookups: this person has no seat (an answer, not an
    # outage -- a store without them refuses)
    def get_user(self, email):  # the router checks the requester is a user
        return {"email": email}

    def get_user_settings(self, who): return {}
    def get_seat_token(self, who): return None
    def seat_status(self, who): return {}


# --- the classifier ---------------------------------------------------------------

@pytest.mark.parametrize("prompt", [
    "ok", "thanks", "what else can we do in the meantime?", "sounds good, go ahead",
    "can you summarize where we landed?", "yes", "Anything else we can do in meantime?",
])
def test_short_plain_messages_are_light(prompt):
    cls, why = tr.classify(prompt, ask=lambda t: (_ for _ in ()).throw(AssertionError("must not ask")))
    assert cls == tr.LIGHT, (prompt, why)


@pytest.mark.parametrize("prompt", [
    "why does the promotion keep refusing first-visible-latency?",
    "fix the stall watchdog, it fired twice overnight",
    "Traceback (most recent call last): File neo/web/app.py line 12",
    "look at selfmod/swarm-lanes-2026-11-02 and tell me what's wrong",
    "the build is failing on github again",
    "investigate the 500s on /api/tasks",
    "here is the diff ```python\ndef run(): pass\n```",
    "see https://github.com/example-org/neo/actions/runs/1",
    "commit 5a96cae7 broke the pill",
])
def test_technical_or_imperative_messages_are_heavy_without_asking(prompt):
    cls, why = tr.classify(prompt, ask=lambda t: (_ for _ in ()).throw(AssertionError("must not ask")))
    assert cls == tr.HEAVY, (prompt, why)


def test_the_ambiguous_middle_asks_the_fast_model_and_fails_heavy():
    long_plain = " ".join(["word"] * 40)
    assert tr.classify(long_plain, ask=lambda t: "LIGHT")[0] == tr.LIGHT
    assert tr.classify(long_plain, ask=lambda t: "heavy")[0] == tr.HEAVY
    assert tr.classify(long_plain, ask=lambda t: None)[0] == tr.HEAVY
    assert tr.classify(long_plain, ask=lambda t: (_ for _ in ()).throw(RuntimeError("down")))[0] == tr.HEAVY
    assert tr.classify(long_plain, ask=None)[0] == tr.HEAVY


# --- the policy -----------------------------------------------------------------

def test_a_fable_pinned_task_routes_light_turns_to_the_default_and_heavy_to_the_pin():
    st = _Store()
    task = {"task_number": 3557, "model": FABLE, "owner_email": "alex@example.com"}
    light = tr.route(task, "ok what else?", st, ask=None)
    assert light == {"routed": True, "model": OPUS, "class": tr.LIGHT, "reason": light["reason"]}
    heavy = tr.route(task, "why does the gate refuse it?", st, ask=None)
    assert heavy["routed"] is False and heavy["model"] == FABLE and heavy["class"] == tr.HEAVY
    events = [e for e, _ in st.audit]
    assert events == [tr.EV_ROUTED, tr.EV_ROUTED]
    assert "light -> claude-opus-5-5 (pin claude-fable-5)" in st.audit[0][1]["detail"]


def test_a_task_not_pinned_to_fable_is_never_touched():
    st = _Store()
    for pin in (None, OPUS, "claude-sonnet-5-5", "gpt-5"):
        out = tr.route({"task_number": 1, "model": pin}, "ok", st, ask=None)
        assert out["routed"] is False and out["model"] == pin, pin
    assert st.audit == [], "nothing to audit when the policy did not apply"


def test_the_kill_switch(monkeypatch):
    monkeypatch.setenv("ECHO_TURN_ROUTING", "0")
    out = tr.route({"task_number": 1, "model": FABLE}, "ok", _Store(), ask=None)
    assert out["routed"] is False and out["model"] == FABLE and out["reason"] == "routing off"


def test_a_fable_default_keeps_the_pin(monkeypatch):
    monkeypatch.setattr(tr, "default_model", lambda: "claude-fable-5-1")
    out = tr.route({"task_number": 1, "model": FABLE}, "ok", _Store(), ask=None)
    assert out["routed"] is False and out["model"] == FABLE


# --- the session layer honours the override ----------------------------------------

from neo.web.tests.test_neo_session import FakeClient, session_env  # noqa: E402,F401


def _manager(monkeypatch):
    from neo.web import neo_session as es
    created = []

    def factory(options):
        created.append(getattr(options, "model", None))
        return FakeClient()

    mgr = es.SessionManager(client_factory=factory, max_sessions=4)
    return es, mgr, created


def test_a_light_override_keeps_the_warm_session(monkeypatch, session_env):
    """Cold-only routing: a routed override must NOT recreate a
    live session — the original per-turn recreate flip-flopped Fable<->Opus
    and cold-started the thread each time. The route wins only when the
    session is already gone."""
    es, mgr, created = _manager(monkeypatch)
    st = _Store()
    task = {"task_number": 9, "model": FABLE, "owner_email": "alex@example.com"}

    async def go():
        await mgr.submit_turn(st, task, "fix the watchdog", "sys", requester_email="alex@example.com")
        assert mgr.sessions[9].model == FABLE
        mgr.sessions[9].state = "idle"
        await mgr.submit_turn(st, task, "ok", "sys", requester_email="alex@example.com",
                              model_override=OPUS)
        assert mgr.sessions[9].model == FABLE, "routed override tore down a warm session"
        assert created == [FABLE], "no second session may be created for a routed turn"
        mgr.sessions[9].state = "idle"
        await mgr.submit_turn(st, task, "thanks", "sys", requester_email="alex@example.com",
                              model_override=OPUS)
        assert created == [FABLE]
        await mgr.shutdown() if hasattr(mgr, "shutdown") else None
    asyncio.run(go())
    assert not [e for e, _ in st.audit if e == tr.EV_RECREATE]
    kept = [kw for e, kw in st.audit if e == tr.EV_KEPT_WARM]
    assert len(kept) == 2 and kept[0]["detail"] == f"kept {FABLE}, routed {OPUS}"


def test_a_cold_turn_takes_the_routed_model(monkeypatch, session_env):
    es, mgr, created = _manager(monkeypatch)
    st = _Store()
    task = {"task_number": 11, "model": FABLE, "owner_email": "alex@example.com"}

    async def go():
        await mgr.submit_turn(st, task, "thanks!", "sys", model_override=OPUS)
        assert mgr.sessions[11].model == OPUS
        await mgr.shutdown() if hasattr(mgr, "shutdown") else None
    asyncio.run(go())
    assert created == [OPUS]


def test_no_override_means_the_pin_as_before(monkeypatch, session_env):
    es, mgr, created = _manager(monkeypatch)
    st = _Store()
    task = {"task_number": 10, "model": FABLE, "owner_email": "alex@example.com"}

    async def go():
        await mgr.submit_turn(st, task, "hi", "sys")
        mgr.sessions[10].state = "idle"
        await mgr.submit_turn(st, task, "again", "sys")
        await mgr.shutdown() if hasattr(mgr, "shutdown") else None
    asyncio.run(go())
    assert created == [FABLE]
    assert not [e for e, _ in st.audit if e == tr.EV_RECREATE]


def test_the_worker_passes_the_routed_model_through():
    src = (ROOT / "neo" / "web" / "session_worker.py").read_text()
    assert "turn_router" in src and "model_override=_route_model" in src
    rsrc = (ROOT / "neo" / "core" / "runner.py").read_text()
    assert "turn_router" in rsrc and "_routed.get(\"routed\")" in rsrc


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
