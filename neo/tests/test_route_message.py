"""Tests for topic_router.route_message — the surface-neutral front door.

The whole point of route_message is that the routing DECISION is byte-for-byte
the same as route_topic everywhere (Slack, web, voice, Teams) — only the input
key names differ. These tests PIN that "it should be the same" guarantee: for
equivalent inputs, route_message returns a RouteDecision equal to route_topic's
across action=existing/ask/new, the explicit-new override, and the cross-scope
filter no-op when same_scope_id is None.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


from neo.core.topic_router import (  # noqa: E402
    THRESHOLD_ASK,
    THRESHOLD_EXISTING,
    route_message,
    route_topic,
)


def _stub(matched_ts, conf, reason="ok"):
    payload = json.dumps(
        {"matched_thread_ts": matched_ts, "confidence": conf, "reason": reason}
    )

    def call(prompt, *, timeout_sec=5.0):
        return payload

    return call


def _same(a, b):
    """RouteDecision has no __eq__ override; compare the fields that matter."""
    return (
        a.action == b.action
        and a.thread_ts == b.thread_ts
        and abs(a.confidence - b.confidence) < 1e-9
    )


# --- neutral-shape candidates (what every adapter builds) ------------------

def _neutral(thread_id, summary):
    return {"thread_id": thread_id, "summary": summary, "recent_messages": []}


def _core(thread_id, summary):
    """The equivalent route_topic-native candidate route_message produces."""
    return {
        "thread_ts": thread_id,
        "channel_id": None,
        "last_topic_summary": summary,
        "recent_messages": [],
    }


def test_existing_parity():
    """High confidence → action=existing, and route_message == route_topic."""
    conf = THRESHOLD_EXISTING + 0.1
    stub = _stub("418", conf)
    rm = route_message(
        "follow up on the deal",
        [_neutral("418", "deal review")],
        surface="web",
        identity_key="alex@example.com",
        haiku_call=stub,
    )
    rt = route_topic(
        "follow up on the deal", [_core("418", "deal review")], haiku_call=stub
    )
    assert rm.action == "existing"
    assert rm.thread_ts == "418"  # opaque token returned verbatim
    assert _same(rm, rt)


def test_ask_parity():
    conf = THRESHOLD_ASK + (THRESHOLD_EXISTING - THRESHOLD_ASK) / 2
    stub = _stub("t1", conf)
    cands_neutral = [_neutral("t1", "topic one"), _neutral("t2", "topic two")]
    cands_core = [_core("t1", "topic one"), _core("t2", "topic two")]
    rm = route_message("ambiguous", cands_neutral, surface="teams", haiku_call=stub)
    rt = route_topic("ambiguous", cands_core, haiku_call=stub)
    assert rm.action == "ask"
    assert _same(rm, rt)


def test_new_parity_below_threshold():
    stub = _stub(None, 0.1)
    rm = route_message("totally new", [_neutral("t1", "old")], surface="voice", haiku_call=stub)
    rt = route_topic("totally new", [_core("t1", "old")], haiku_call=stub)
    assert rm.action == "new"
    assert rm.thread_ts is None
    assert _same(rm, rt)


def test_explicit_new_thread_override():
    """Pre-LLM regex override flows through route_message unchanged."""
    stub = _stub("t1", 0.99)  # would match if the override didn't short-circuit
    rm = route_message(
        "new thread: can we send the agreement",
        [_neutral("t1", "agreement")],
        surface="web",
        haiku_call=stub,
    )
    assert rm.action == "new"


def test_thread_ts_alias_accepted():
    """Adapters may pass thread_ts instead of thread_id (Slack-style)."""
    conf = THRESHOLD_EXISTING + 0.1
    stub = _stub("1778097041.123", conf)
    rm = route_message(
        "more on this",
        [{"thread_ts": "1778097041.123", "summary": "x", "recent_messages": []}],
        surface="slack",
        haiku_call=stub,
    )
    assert rm.action == "existing"
    assert rm.thread_ts == "1778097041.123"


def test_cross_scope_filter_noop_when_no_scope():
    """Web/voice/teams pass same_scope_id=None → no candidate is dropped."""
    conf = THRESHOLD_EXISTING + 0.1
    stub = _stub("418", conf)
    rm = route_message(
        "follow up",
        [_neutral("418", "deal")],
        surface="web",
        same_scope_id=None,
        haiku_call=stub,
    )
    assert rm.action == "existing"
    assert rm.thread_ts == "418"


def test_cross_scope_filter_drops_other_scope():
    """When same_scope_id is set (Slack), off-scope candidates are dropped."""
    conf = THRESHOLD_EXISTING + 0.1
    stub = _stub("t1", conf)
    cands = [
        {"thread_id": "t1", "summary": "match", "scope_id": "C_OTHER"},
    ]
    rm = route_message(
        "hello", cands, surface="slack", same_scope_id="C_HERE", haiku_call=stub
    )
    # Only candidate is in a different scope → filtered out → action=new.
    assert rm.action == "new"
