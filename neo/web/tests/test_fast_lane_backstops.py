"""Fast-lane structural backstops — the deterministic guards that reject a
fast answer the model should never have given (neo/web/fast_lane.py).

Two regressions, both posted as answers:
  * "I don't have enough context from the conversation to answer … you'd
    need to check the live metrics or logs" — an insufficient-context punt
    posted as THE answer while the heavy lane had every fact.
  * "Got it — the clone fix is shipping now." — a work commitment that the
    existing backstop missed because the alternation's shared trailing \\b
    can never match after the dash branch's punctuation.

Mutation checks: remove the insufficient-context block and
test_punt_answers_defer fails; restore the old shared trailing ``\\b`` on the
work-commitment regex and test_got_it_dash_defers fails; make the backstops
return the raw text instead of None and every *_defers test fails.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from neo.web import fast_lane  # noqa: E402


class _FakeStore:
    def list_vulcan_messages(self, task_number, since_id=0):
        return [
            {"kind": "message", "author": "avery@org7.example",
             "body": "Promoted. Still at half? Are we off the old runner now?"},
            {"kind": "message", "author": "echo",
             "body": "The approval card is in this thread."},
        ]


TASK = {"task_number": 3051}


def _answer_with(monkeypatch, canned: str):
    """Make the fast model return ``canned`` and run try_fast_answer."""
    monkeypatch.setattr(
        fast_lane.intelligence, "complete",
        lambda *a, **k: canned)
    monkeypatch.setattr(
        fast_lane, "_system", lambda: "test system prompt")
    return fast_lane.try_fast_answer(
        _FakeStore(), TASK, "Still at half? Are we off the old runner now?")


# --- the regression: insufficient-context punts ------------------

PUNTS = [
    # regression
    ("I don't have enough context from the conversation to answer whether "
     "you're off Claude Code. The conversation shows the clone fix just "
     "shipped and is being promoted, but there's no information about "
     "Claude Code's current status or what the 65% metric refers to. You'd "
     "need to check the live metrics or logs to confirm where things stand."),
    "There isn't enough information in the conversation to say.",
    "I don't know what the 65% refers to.",
    "I can't tell from the conversation whether that shipped.",
    "You'll need to check the logs to confirm.",
    "The conversation doesn't show whether the promotion finished.",
    "There is no information about the rollout status here.",
]


@pytest.mark.parametrize("punt", PUNTS)
def test_punt_answers_defer(monkeypatch, punt):
    assert _answer_with(monkeypatch, punt) is None


# --- the broken trailing-\b work-commitment branch --------------------------

COMMITMENTS = [
    "Got it — the clone fix is shipping now.",   # regression
    "Got it - I'll take care of it.",
    "On it — checking the gate now.",
    "Got it, updating the card.",
    "I'll stage the corrected draft.",           # the original shape
    "Let me check the promotion status.",
]


@pytest.mark.parametrize("text", COMMITMENTS)
def test_work_commitments_defer(monkeypatch, text):
    assert _answer_with(monkeypatch, text) is None


def test_got_it_dash_defers(monkeypatch):
    # Pinned separately: this exact reply was once posted because the
    # old regex required a word boundary AFTER the dash.
    assert _answer_with(
        monkeypatch, "Got it — the clone fix is shipping now.") is None


# --- capability claims still defer (regression guard for an earlier task) -------------

def test_capability_claims_still_defer(monkeypatch):
    assert _answer_with(
        monkeypatch, "I don't have access to email or calendars.") is None


# --- genuine fast answers still pass -------------------------------------

LEGIT = [
    "The total was $420, from the invoice you pasted earlier.",
    "Yes — earlier in this thread the gate was reported green on 5ac7ba42.",
    "You said the meeting is at 3 PM Pacific.",
    "Thanks noted! The card name was "
    "selfmod--engine-clone-uploadpack-2026-11-10-2026-11-10.",
]


@pytest.mark.parametrize("text", LEGIT)
def test_legitimate_answers_pass(monkeypatch, text):
    assert _answer_with(monkeypatch, text) == text


def test_defer_token_still_defers(monkeypatch):
    assert _answer_with(monkeypatch, "DEFER") is None


def test_model_failure_defers(monkeypatch):
    monkeypatch.setattr(
        fast_lane.intelligence, "complete", lambda *a, **k: None)
    monkeypatch.setattr(fast_lane, "_system", lambda: "test system prompt")
    assert fast_lane.try_fast_answer(_FakeStore(), TASK, "ok thanks") is None


# --- the regression: the trailer reached Slack raw ----------------

def test_turn_meta_trailer_is_stripped(monkeypatch):
    out = _answer_with(
        monkeypatch,
        "All promoted and healthy.\n\n"
        "[TOOLS: slack]\n[SUMMARY: Status check]\n[TITLE: Roadmap Status]",
    )
    assert out == "All promoted and healthy."


def test_a_trailer_only_answer_defers(monkeypatch):
    out = _answer_with(
        monkeypatch,
        "[SUMMARY: Avery checking in, no task yet]\n[TITLE: Check In]",
    )
    assert out is None
