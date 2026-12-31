"""Skill saves are one CLI command; a standing go holds; the live question first.

Downvoted turns: Neo ran tests + a ship card to
update a DB-row skill, drifted onto that side task mid-conversation, and re-asked
for gos the requester had already given. Paths are relative to this file.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)


def _policy() -> str:
    from neo.core import shared_prompts as sp
    return " ".join(sp.SKILL_AUTHORING_POLICY.split())


def test_skill_save_is_one_command_not_a_selfmod():
    t = _policy()
    assert "ROW IN THE DATABASE" in t
    assert "never a branch, tests or approval card" in t
    assert "neo skill save <topic>" in t


def test_live_question_before_any_side_task():
    assert "a side task never comes before answering it" in _policy()


def test_standing_go_is_not_re_asked():
    t = _policy()
    assert "STANDING GO" in t and "never re-ask" in t
    assert "Check the thing exists before asking about it" in t
