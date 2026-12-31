"""Never infer a person's gender from their name.

A first name says nothing about gender. The rule lives once, as shared_prompts.PRONOUN_RULE, and must reach:

  * the RULEBOOK, so every full turn on every surface gets it (web, Slack,
    email, core; the reply-watch "summarize this reply" turn is one of these);
  * every lightweight model call that writes prose about people and does NOT
    get the RULEBOOK: fast lane, mid-turn front desk, recall summary, draft
    voice rewrite, self-drive (default and persona prompts), phoenix hand-off;
  * the reply-watch prompt itself, which names the sender of an auto-reply.

Mutation check: drop rule 6 from the RULEBOOK, or any of the appends, and the
matching test below fails.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(Path(__file__).resolve().parent)):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("VULCAN_ENV", "dev")

NEEDLE = "Never infer a person's gender from their name"


@pytest.fixture(autouse=True)
def _fresh_db(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "pronoun.db"))
    monkeypatch.setenv("ECHO_SKILLS_DIR", str(ROOT / "skills"))


def _sp():
    from neo.core import shared_prompts as sp
    return sp


def test_rule_text_says_what_the_fix_promises():
    rule = _sp().PRONOUN_RULE
    assert NEEDLE in rule
    assert "saved rule" in rule and "they/them" in rule


def test_rule_is_in_the_rulebook():
    sp = _sp()
    assert sp.PRONOUN_RULE in sp.RULEBOOK


@pytest.mark.parametrize("who", ["alex@example.com", None])
def test_rule_reaches_every_assembled_surface_prompt(who):
    sp = _sp()
    for prompt in (sp.build_web_prompt(user=who, include_time=False),
                   sp.build_slack_prompt(user=who, include_time=False),
                   sp.build_email_prompt(user=who),
                   sp.build_core_prompt(surface="web", user=who),
                   sp.SLACK_PROMPT,
                   sp.ensure_rulebook("CASE PROMPT")):
        assert NEEDLE in prompt


def test_fast_lane_system_carries_the_rule():
    from neo.web import fast_lane
    assert NEEDLE in fast_lane._system()


class _Store:
    def list_vulcan_messages(self, task_number, since_id=0):
        return [{"author": "owner@example.com", "kind": "message", "body": "sent it"},
                {"author": "echo", "kind": "message", "body": "Casey replied: out until Monday."}]


def test_fast_lane_call_sends_the_rule(monkeypatch):
    """What actually goes to the model, not just the constant."""
    from neo.web import fast_lane
    seen = {}

    def fake_complete(prompt, **kw):
        seen["system"] = kw.get("system") or ""
        return "DEFER"

    monkeypatch.setattr(fast_lane.intelligence, "complete", fake_complete)
    fast_lane.try_fast_answer(_Store(), {"task_number": 4044}, "is that ok?")
    assert NEEDLE in seen["system"]


def test_mid_turn_front_desk_call_sends_the_rule():
    from neo.web import mid_turn_responder
    seen = {}

    def fake_complete_json(prompt, **kw):
        seen["system"] = kw.get("system") or ""
        return {"reply": "Got it.", "stop": False}

    mid_turn_responder.compose(_Store(), {"task_number": 4044}, "is Casey back?",
                               {}, complete_json=fake_complete_json)
    assert NEEDLE in seen["system"]


def test_mid_turn_front_desk_carries_the_rule():
    from neo.web import mid_turn_responder
    assert NEEDLE in mid_turn_responder._system()


def test_recall_summary_call_sends_the_rule(monkeypatch):
    from neo.core import recall_summary
    seen = {}

    def fake_complete(prompt, **kw):
        seen["system"] = kw.get("system") or ""
        return "Casey is out until Monday."

    monkeypatch.setattr(recall_summary.intelligence, "complete", fake_complete)
    recall_summary._default_haiku_summarize("x", timeout_sec=1.0, requester=None)
    assert NEEDLE in seen["system"]


def test_draft_voice_rewrite_carries_the_rule():
    from neo.web import draft_voice
    assert NEEDLE in draft_voice._SYSTEM


def _tasks():
    pytest.importorskip("authlib")
    from neo.web.routes import tasks
    return tasks


def test_self_drive_default_and_persona_prompts_carry_the_rule():
    t = _tasks()
    assert NEEDLE in t.SELF_DRIVE_SYSTEM
    assert NEEDLE in t.self_drive_system_for("steady", None)
    assert NEEDLE in t.self_drive_system_for(None, "be terse")


def test_reply_watch_prompt_appends_the_shared_rule():
    """The original turn: a bare 'summarize this reply' after an OOO. The
    prompt is built inline in the Graph poller, so this reads the source."""
    src = (ROOT / "neo" / "web" / "routes" / "tasks.py").read_text()
    i = src.index("Summarize this reply for the task owner")
    window = src[i:i + 700]
    assert "+ PRONOUN_RULE" in window


def test_phoenix_postmortem_prompt_carries_the_rule():
    from neo.web import phoenix
    seen = {}

    def fake_model(prompt, **kw):
        seen["prompt"] = prompt
        return {}

    g = {"feedback": [], "notes": "", "messages": [], "task": {}}
    try:
        phoenix.postmortem(g, {}, [], [], model=fake_model)
    except Exception:  # noqa: BLE001 - only the prompt matters here
        pass
    assert NEEDLE in seen["prompt"]


