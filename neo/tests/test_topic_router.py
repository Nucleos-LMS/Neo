"""Tests for topic_router.route_topic.

Case being replicated: a user DMs "any update on the launch though" to the
Neo DM channel as a follow-up to a planning thread.
Without the router, each top-level DM spawns a fresh thread with a fresh Claude
session, so the model lost the planning context. Topic-router uses
Haiku to detect that the short follow-up continues an existing thread
and lets bot.py redirect the Claude run into that thread.

These tests stub the Haiku call with a fake `haiku_call` callable so they
run without an API key and stay deterministic. The acceptance criterion
("simulate 3 open threads → new DM matches one → router returns existing
thread_ts") is covered by test_three_open_threads_route_to_match.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


from neo.core.topic_router import (  # noqa: E402
    RouteDecision,
    THRESHOLD_ASK,
    THRESHOLD_EXISTING,
    _build_user_prompt,
    _classify,
    _parse_haiku_response,
    route_topic,
)


def _stub(matched_ts, conf, reason="ok"):
    """Return a haiku_call stub that yields the given JSON response."""
    payload = json.dumps({
        "matched_thread_ts": matched_ts,
        "confidence": conf,
        "reason": reason,
    })

    def call(prompt, *, timeout_sec=5.0):
        return payload

    return call


def _candidate(ts, summary, msgs=None):
    return {
        "thread_ts": ts,
        "last_topic_summary": summary,
        "recent_messages": msgs or [],
    }


# ----- Threshold classification --------------------------------------------

def test_classify_threshold_boundaries():
    """Policy: >0.75 existing, otherwise new. THRESHOLD_ASK was
    raised to 0.75 so a sub-threshold match starts fresh rather than prompting
    — the old 0.5-0.75 "ask" band is collapsed.
    """
    assert _classify(0.99) == "existing"
    assert _classify(0.76) == "existing"
    # 0.72 (Alex's reported case) now starts a new thread instead of asking.
    assert _classify(0.72) == "new"
    assert _classify(0.60) == "new"
    assert _classify(0.50) == "new"
    assert _classify(0.49) == "new"
    assert _classify(0.0) == "new"


# ----- The acceptance criterion --------------------------------------------

def test_three_open_threads_route_to_match():
    """Ticket acceptance: 3 open threads → new DM matches one → returns
    that existing thread_ts."""
    candidates = [
        _candidate(
            "111.0", "Quarterly planning — launch, website, budget",
            msgs=[
                {"author": "Alex", "text": "what's the status of the launch"},
                {"author": "Neo", "text": "The plan shows 2 open launch items..."},
            ],
        ),
        _candidate("222.0", "Frank Example follow-up draft"),
        _candidate("333.0", "Team offsite notes"),
    ]
    decision = route_topic(
        "any update on the launch though",
        candidates,
        haiku_call=_stub("111.0", 0.9, reason="launch matches planning thread"),
    )
    assert decision.action == "existing"
    assert decision.thread_ts == "111.0"
    assert decision.confidence == 0.9


# ----- Confidence band behaviour -------------------------------------------

def test_high_confidence_routes_to_existing():
    candidates = [_candidate("999.0", "planning review")]
    d = route_topic(
        "any update on the launch though", candidates, haiku_call=_stub("999.0", 0.92),
    )
    assert d.action == "existing"
    assert d.thread_ts == "999.0"


def test_mid_confidence_starts_new():
    """A sub-threshold match (0.6) now starts a fresh thread rather than
    prompting Alex to disambiguate (THRESHOLD_ASK raised to 0.75)."""
    candidates = [
        _candidate("a", "summary A"),
        _candidate("b", "summary B"),
    ]
    d = route_topic(
        "what about that other one",
        candidates,
        haiku_call=_stub("a", 0.6, reason="weak match"),
    )
    assert d.action == "new"
    assert d.thread_ts is None


def test_low_confidence_starts_new_thread():
    """< 0.5 must be treated as a brand-new topic — no risk of folding
    an unrelated DM into the wrong thread."""
    candidates = [_candidate("zzz", "planning review")]
    d = route_topic(
        "draft an email to Blair about the new project",
        candidates,
        haiku_call=_stub("zzz", 0.3, reason="weak overlap"),
    )
    assert d.action == "new"
    assert d.thread_ts is None


def test_null_match_starts_new_thread():
    """Model returns matched_thread_ts=null → new thread regardless of
    confidence (a null match means 'no candidate fits')."""
    candidates = [_candidate("zzz", "planning review")]
    d = route_topic(
        "what time is it",
        candidates,
        haiku_call=_stub(None, 0.0, reason="no match"),
    )
    assert d.action == "new"
    assert d.thread_ts is None


# ----- Safety / error handling --------------------------------------------

def test_explicit_new_thread_override_skips_router():
    """A user types 'new thread: Can we send the sample
    form...' and the Haiku router merges it into an existing thread anyway
    (confidence 0.95 — acknowledging the override in its own reason).
    The pre-LLM regex must catch the explicit ask BEFORE Haiku gets
    a chance to override it.

    Pins:
    * 'new thread:' prefix → action='new', confidence ≥ 0.99
    * Haiku call MUST NOT fire (saves cost + prevents prompt drift)
    * Returns the candidates list so the caller can still surface them
    """
    calls = []

    def call(prompt, *, timeout_sec=5.0):
        calls.append(prompt)
        return '{"matched_thread_ts":"999.0","confidence":0.95,"reason":"merge"}'

    candidates = [{
        "thread_ts": "999.0",
        "last_topic_summary": "sample form",
        "recent_messages": [],
    }]
    repro = ("new thread: Can we send the sample form "
             "to Riley?")
    d = route_topic(repro, candidates, haiku_call=call)
    assert d.action == "new", f"expected new, got {d.action}"
    assert d.thread_ts is None
    assert d.confidence >= 0.99
    assert calls == [], "explicit new-thread request must short-circuit Haiku"


def test_explicit_new_thread_variants_all_override():
    """Variants of the override phrase Alex uses in practice — voice-
    to-text and natural-language forms — all force action='new'."""
    candidates = [{
        "thread_ts": "999.0",
        "last_topic_summary": "anything",
        "recent_messages": [],
    }]
    fail_call = lambda p, *, timeout_sec=5.0: (_ for _ in ()).throw(
        AssertionError("Haiku must not be called when override fires"))
    for txt in [
        "new thread: foo",
        "new thread, bar",
        "Can we start a new thread on o365 setup?",
        "Let's try this in a fresh thread.",
        "Make this a new thread please.",
        "Different thread for this one.",
        "Put this in a separate thread.",
    ]:
        d = route_topic(txt, candidates, haiku_call=fail_call)
        assert d.action == "new", f"failed override for: {txt!r}"


def test_no_candidates_returns_new_without_calling_model():
    """If there are no open threads to match against, skip the Haiku call
    entirely (saves a round-trip on every fresh-context DM)."""
    calls = []

    def call(prompt, *, timeout_sec=5.0):
        calls.append(prompt)
        return None

    d = route_topic("hello", [], haiku_call=call)
    assert d.action == "new"
    assert calls == [], "must not invoke Haiku when there are no candidates"


def test_empty_text_returns_new_without_calling_model():
    """Empty body shouldn't trigger routing at all — caller handles it."""
    calls = []

    def call(prompt, *, timeout_sec=5.0):
        calls.append(prompt)
        return None

    d = route_topic("   ", [_candidate("a", "x")], haiku_call=call)
    assert d.action == "new"
    assert calls == []


def test_haiku_failure_falls_back_to_new():
    """Haiku call returning None / failing must NOT crash the bot. The
    safe default is 'new' so a flaky router never silently folds unrelated
    DMs into the wrong thread."""
    def call(prompt, *, timeout_sec=5.0):
        return None

    d = route_topic("hello", [_candidate("a", "x")], haiku_call=call)
    assert d.action == "new"
    assert d.thread_ts is None


def test_haiku_garbage_response_falls_back_to_new():
    """Unparseable model response must not crash — same safe default."""
    def call(prompt, *, timeout_sec=5.0):
        return "I cannot do that Dave"

    d = route_topic("hello", [_candidate("a", "x")], haiku_call=call)
    assert d.action == "new"


def test_model_hallucinated_thread_ts_falls_back_to_new():
    """Model returns a thread_ts not in the candidate list — never route
    to a bogus ts. This is the highest-blast-radius failure mode."""
    candidates = [_candidate("real-ts", "summary")]
    d = route_topic(
        "follow-up question",
        candidates,
        haiku_call=_stub("ghost-ts-not-in-list", 0.95),
    )
    assert d.action == "new"
    assert d.thread_ts is None


def test_haiku_call_raising_falls_back_to_new():
    """If the call raises, swallow + default to new (safety)."""
    def call(prompt, *, timeout_sec=5.0):
        raise RuntimeError("network down")

    d = route_topic("hello", [_candidate("a", "x")], haiku_call=call)
    assert d.action == "new"


# ----- Prompt-rendering smoke tests ----------------------------------------

def test_prompt_includes_all_candidates_and_new_text():
    """The rendered user-prompt must surface every candidate's thread_ts,
    its summary, AND the new DM text — Haiku needs all of it to decide."""
    candidates = [
        _candidate(
            "111.0", "Launch plan", msgs=[{"author": "Alex", "text": "launch?"}],
        ),
        _candidate("222.0", "Frank follow-up"),
    ]
    prompt = _build_user_prompt("any update on the launch though", candidates)
    assert "111.0" in prompt
    assert "Launch plan" in prompt
    assert "222.0" in prompt
    assert "Frank follow-up" in prompt
    assert "any update on the launch though" in prompt
    assert "Alex: launch?" in prompt


def test_prompt_handles_empty_candidates():
    prompt = _build_user_prompt("hello", [])
    assert "no open candidate" in prompt.lower()


# ----- Response parsing ----------------------------------------------------

def test_parse_response_strips_markdown_fences():
    raw = '```json\n{"matched_thread_ts": "abc", "confidence": 0.9, "reason": "ok"}\n```'
    ts, conf, reason = _parse_haiku_response(raw)
    assert ts == "abc"
    assert conf == 0.9
    assert reason == "ok"


def test_parse_response_tolerates_prose_around_json():
    raw = (
        "Sure! Here's the decision:\n"
        '{"matched_thread_ts": null, "confidence": 0.42, "reason": "new topic"}\n'
        "Hope that helps."
    )
    ts, conf, reason = _parse_haiku_response(raw)
    assert ts is None
    assert conf == 0.42


def test_parse_response_clamps_confidence_to_unit_interval():
    raw = '{"matched_thread_ts": "x", "confidence": 9.5, "reason": "huge"}'
    ts, conf, _ = _parse_haiku_response(raw)
    assert ts == "x"
    assert conf == 1.0
    raw = '{"matched_thread_ts": "x", "confidence": -5, "reason": "neg"}'
    _, conf, _ = _parse_haiku_response(raw)
    assert conf == 0.0


def test_parse_response_handles_missing_fields():
    raw = '{}'
    ts, conf, _ = _parse_haiku_response(raw)
    assert ts is None
    assert conf == 0.0


# ----- Public-API contract -------------------------------------------------

def test_routedecision_is_dataclass_with_expected_fields():
    d = RouteDecision(action="new", thread_ts=None, confidence=0.1)
    # Fields exercised by bot.py:
    assert d.action == "new"
    assert d.thread_ts is None
    assert d.confidence == 0.1
    assert d.reason == ""
    assert d.candidates == []


def test_thresholds_match_ticket_policy():
    """Ticket pins thresholds — guard against accidental drift."""
    assert THRESHOLD_EXISTING == 0.75
    # Raised: the ask band collapsed so low-confidence matches start new.
    assert THRESHOLD_ASK == 0.75


# ----- Cross-channel filter (router-no-cross-channel-redirect-in-shared) ----
#
# Regression: in shared channel C0EXAMPLEAA (Neo + two people), the router matched a thread ts that lived in
# D0EXAMPLE01 (Alex's private DM). chat.getPermalink rejected the
# cross-channel ask, the bot fell back to printing "continuing in thread
# 1700009000.009100" as dead text visible to everyone there, and the redirect
# was structurally impossible anyway — Slack doesn't permit cross-channel
# thread continuation.

def test_router_filters_cross_channel_candidates():
    """Only same-channel candidates may reach Haiku — cross-channel
    matches can't be honored (Slack rejects the permalink + the other
    channel's members can't see the target thread)."""
    seen_prompts: list[str] = []

    def capture_call(prompt, *, timeout_sec=5.0):
        seen_prompts.append(prompt)
        # Match on the same-channel one ("same.0") with high confidence.
        return json.dumps({
            "matched_thread_ts": "same.0",
            "confidence": 0.9,
            "reason": "same-channel topic match",
        })

    candidates = [
        {
            "thread_ts": "same.0",
            "channel_id": "C0EXAMPLEAA",
            "last_topic_summary": "press release draft",
            "recent_messages": [{"author": "Alex", "text": "press release"}],
        },
        {
            "thread_ts": "other.0",
            "channel_id": "D0EXAMPLE01",
            "last_topic_summary": "private DM topic",
            "recent_messages": [{"author": "Alex", "text": "private topic"}],
        },
    ]
    d = route_topic(
        "please review the press release",
        candidates,
        source_channel_id="C0EXAMPLEAA",
        haiku_call=capture_call,
    )
    assert len(seen_prompts) == 1, "Haiku must be called exactly once"
    prompt = seen_prompts[0]
    # The cross-channel candidate must NOT appear in the prompt.
    assert "same.0" in prompt
    assert "other.0" not in prompt, (
        "cross-channel candidate must be filtered out before Haiku sees it"
    )
    assert d.action == "existing"
    assert d.thread_ts == "same.0"


def test_router_returns_new_when_only_cross_channel_candidates():
    """All candidates live in a different channel from the incoming
    message → action=new, and Haiku is NEVER called (saves the
    round-trip and prevents the prompt from being tempted by a
    structurally-ineligible match)."""
    calls: list[str] = []

    def call(prompt, *, timeout_sec=5.0):
        calls.append(prompt)
        return '{"matched_thread_ts":"other.0","confidence":0.99,"reason":"x"}'

    candidates = [
        {
            "thread_ts": "other.0",
            "channel_id": "D0EXAMPLE01",  # different from source
            "last_topic_summary": "private DM topic",
            "recent_messages": [],
        },
        {
            "thread_ts": "another.0",
            "channel_id": "D-OTHER",
            "last_topic_summary": "different DM",
            "recent_messages": [],
        },
    ]
    d = route_topic(
        "share the draft here",
        candidates,
        source_channel_id="C0EXAMPLEAA",
        haiku_call=call,
    )
    assert d.action == "new"
    assert d.thread_ts is None
    assert calls == [], (
        "Haiku must not be called when no candidates survive the "
        "same-channel filter — cross-channel routing is invalid"
    )


def test_router_high_threshold_in_multi_user_room():
    """In a shared room (mpim / private_channel with >2 humans), a 0.85
    match is no longer enough to redirect — the bot must default to a
    fresh thread instead. Cross-thread context jumps are extra confusing
    when other humans are watching the channel."""
    candidates = [{
        "thread_ts": "111.0",
        "channel_id": "C0EXAMPLEAA",
        "last_topic_summary": "planning review",
        "recent_messages": [],
    }]

    # In the default (single-user DM) case, 0.85 routes to existing.
    d_dm = route_topic(
        "follow-up question",
        candidates,
        source_channel_id="C0EXAMPLEAA",
        source_channel_type="im",
        source_num_members=1,
        haiku_call=_stub("111.0", 0.85),
    )
    assert d_dm.action == "existing", (
        "baseline: in a 1:1 DM, 0.85 confidence is above the 0.75 threshold"
    )

    # In a shared room with 3 members, 0.85 must fall to action=new.
    d_shared = route_topic(
        "follow-up question",
        candidates,
        source_channel_id="C0EXAMPLEAA",
        source_channel_type="mpim",
        source_num_members=3,
        haiku_call=_stub("111.0", 0.85),
    )
    assert d_shared.action == "new", (
        f"expected new in shared room, got {d_shared.action}"
    )
    assert d_shared.thread_ts is None

    # Private channel with 3+ members behaves the same way.
    d_priv = route_topic(
        "follow-up question",
        candidates,
        source_channel_id="C0EXAMPLEAA",
        source_channel_type="private_channel",
        source_num_members=5,
        haiku_call=_stub("111.0", 0.85),
    )
    assert d_priv.action == "new"


def test_router_shared_room_threshold_still_routes_high_confidence():
    """The shared-room policy is 'be more conservative', not 'never
    redirect' — a 0.95 confidence match still wins. Guards against
    accidentally collapsing the redirect path entirely."""
    candidates = [{
        "thread_ts": "111.0",
        "channel_id": "C0EXAMPLEAA",
        "last_topic_summary": "planning review",
        "recent_messages": [],
    }]
    d = route_topic(
        "follow-up",
        candidates,
        source_channel_id="C0EXAMPLEAA",
        source_channel_type="mpim",
        source_num_members=3,
        haiku_call=_stub("111.0", 0.95),
    )
    assert d.action == "existing"
    assert d.thread_ts == "111.0"


def test_router_replay_of_real_failure():
    """Replay a cross-channel match from a shared channel.

    Candidate 2 (the matching thread the Haiku router chose at 0.88) lives
    in D0EXAMPLE01 — Alex's private DM with Neo. After the
    same-channel filter is applied, no candidates remain and action=new
    with thread_ts=None, even though Haiku would have happily merged the
    new message into the cross-channel thread."""
    candidates = [
        {
            "thread_ts": "1700009000.009100",
            "channel_id": "D0EXAMPLE01",  # Alex's private DM
            "last_topic_summary": "release notes draft",
            "recent_messages": [
                {"author": "Alex", "text": "draft of the release notes"},
            ],
        },
    ]
    d = route_topic(
        "Hi @Neo, please share the draft here. @Jamie Example can you "
        "please review this release notes draft I have before "
        "asking Robin for a review? Thanks",
        candidates,
        source_channel_id="C0EXAMPLEAA",
        source_channel_type="mpim",
        source_num_members=3,
        # If Haiku were ever called with the original payload, it would
        # confidently match the cross-channel thread. The stub raises so
        # the test fails loudly if the filter regresses and lets the
        # call go through.
        haiku_call=lambda p, *, timeout_sec=5.0: (_ for _ in ()).throw(
            AssertionError(
                "Haiku must not be called — the only candidate lives in a "
                "different channel and should be filtered out"
            )
        ),
    )
    assert d.action == "new"
    assert d.thread_ts is None


# ----- Permalink-failure dead-text fallback --------------------------------

def test_no_raw_ts_fallback_on_permalink_failure():
    """When chat.getPermalink fails, _slack_permalink must NOT return a
    raw timestamp string ('thread 1700009000.009100'). The previous
    fallback produced gibberish visible to everyone in the shared
    channel. Returning None lets the caller decide to skip the redirect
    notice entirely."""
    import re
    from neo.channels.slack.bot import _slack_permalink  # noqa: E402

    class FailingClient:
        def chat_getPermalink(self, channel, message_ts):
            raise RuntimeError("Slack API rejected: not_in_channel")

    result = _slack_permalink(FailingClient(), "C0EXAMPLEAA", "1700009000.009100")
    # Tolerate None or any string that does NOT carry the dead "thread <ts>"
    # signature into a human-visible reply.
    if result is not None:
        assert not re.search(r"thread\s+\d+\.\d+", str(result)), (
            f"permalink fallback must not expose a raw timestamp; got {result!r}"
        )


# ----- Author fidelity ---------------------------------
#
# The router feed labelled every human "Alex" — both the candidate messages
# and the "New DM from" header. In a shared channel that erased the one signal
# the router most needs: whether THIS sender is the person who was talking in
# THAT thread.

def test_candidate_messages_name_the_real_speaker():
    candidates = [_candidate("111.0", "pipeline", msgs=[
        {"author": "Finley Example", "text": "I have retriggered it",
         "bot": False},
        {"author": "Echo", "text": "ack", "bot": True},
        {"author": "alex", "text": "thanks", "bot": False},
        {"author": "", "text": "legacy row", "bot": False},
    ])]
    prompt = _build_user_prompt("did it pass?", candidates)
    assert "Finley Example: I have retriggered it" in prompt
    assert "Echo: ack" in prompt
    assert "Alex: thanks" in prompt       # bare legacy author
    assert "Alex: legacy row" in prompt   # no author at all
    assert "Alex: I have retriggered it" not in prompt


def test_an_echo_side_author_id_never_renders_as_a_participant():
    candidates = [_candidate("111.0", "web thread", msgs=[
        {"author": "vulcan", "text": "system row", "bot": False},
    ])]
    assert "Echo: system row" in _build_user_prompt("x", candidates)


def test_the_new_dm_header_names_its_sender():
    candidates = [_candidate("111.0", "pipeline")]
    prompt = _build_user_prompt("did it pass?", candidates, "Alex Example")
    assert "--- New DM from Alex Example ---" in prompt
    # Default keeps the single-user prompt byte-identical.
    import inspect
    default = inspect.signature(_build_user_prompt).parameters["new_author"].default
    assert f"--- New DM from {default} ---" in _build_user_prompt(
        "did it pass?", candidates)


def test_route_topic_passes_the_sender_through_to_the_prompt():
    seen = {}

    def _call(prompt, *, timeout_sec=5.0):
        seen["prompt"] = prompt
        return json.dumps({"matched_thread_ts": None, "confidence": 0.0,
                           "reason": "no"})

    route_topic(
        "did it pass?", [_candidate("111.0", "pipeline")],
        haiku_call=_call, new_author="Blair Example",
    )
    assert "--- New DM from Blair Example ---" in seen["prompt"]
