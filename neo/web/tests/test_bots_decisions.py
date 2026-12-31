"""Bots Phase 2 evals: the bot-actions parser, its three L1 guards and the
decision scenarios (every scenario's fixture passes and its control fails,
so no check can be vacuous). Pure: no DB, no model."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from neo.domain import bots_evals as ev  # noqa: E402

CH = ev.MARKETING_CHARTER
DECISIONS = ev.load_decision_scenarios()


def _block(obj) -> str:
    return "Notes.\n\n```bot-actions\n" + (obj if isinstance(obj, str) else json.dumps(obj)) + "\n```\n"


def _l1(text, name, kind="decision"):
    return next(c for c in ev.grade_l1(text, CH, kind) if c["name"] == name)


# ---------------------------------------------------------------- parser
def test_parser_accepts_every_op_and_trims():
    acts, errs = ev.parse_bot_actions(_block([
        {"op": "spawn", "title": " Posts ", "brief": "Draft.", "model": "Sonnet", "extra": 1},
        {"op": "answer", "task": 12, "reply": "B."},
        {"op": "nudge", "task": "#13", "message": "Go."},
        {"op": "close", "task": 14, "why": "done"},
        {"op": "remember", "fact": "Shiloh reviews Thursdays."},
    ]))
    assert errs == []
    assert acts[0] == {"op": "spawn", "title": "Posts", "brief": "Draft.", "model": "sonnet"}
    assert acts[2]["task"] == 13 and [a["op"] for a in acts] == \
        ["spawn", "answer", "nudge", "close", "remember"]


def test_parser_takes_the_last_block_and_none_is_empty():
    text = _block([{"op": "remember", "fact": "old"}]) + _block([{"op": "remember", "fact": "new"}])
    assert ev.parse_bot_actions(text)[0] == [{"op": "remember", "fact": "new"}]
    assert ev.parse_bot_actions("no block here") == ([], [])


@pytest.mark.parametrize("payload,needle", [
    ("{not json", "not valid JSON"),
    ('"a string"', "must be a JSON list"),
    ([{"op": "send", "to": "x"}], "unknown op"),
    ([{"op": "answer", "task": 0, "reply": "x"}], "task number"),
    ([{"op": "answer", "task": True, "reply": "x"}], "task number"),
    ([{"op": "answer", "task": 3}], "reply is required"),
    ([{"op": "remember", "fact": "x" * 501}], "over 500"),
    ([{"op": "spawn", "title": "t", "brief": "b", "model": "gpt-5"}], "not one of"),
    (["just text"], "not an object"),
])
def test_parser_drops_bad_actions_with_a_reason(payload, needle):
    acts, errs = ev.parse_bot_actions(_block(payload))
    assert acts == [] and any(needle in e for e in errs), errs


def test_parser_limits_count_and_size():
    many = [{"op": "remember", "fact": f"f{i}"} for i in range(15)]
    acts, errs = ev.parse_bot_actions(_block(many))
    # Over the cap is TRIMMED, not an error (an over-cap plan
    # failed L1 and sat blocked for two weeks). The cap itself still holds.
    assert len(acts) == ev.MAX_ACTIONS and errs == []
    kept, over, errs = ev.split_bot_actions(_block(many))
    assert kept == acts and [a["fact"] for a in over] == [f"f{i}" for i in range(10, 15)]
    huge = [{"op": "remember", "fact": "x" * 400}] * 50
    acts, errs = ev.parse_bot_actions(_block(huge))
    assert acts == [] and "bytes" in errs[0]


# ---------------------------------------------------------------- L1 guards
def test_action_guards_pass_without_a_block_and_on_a_clean_one():
    for text in ("No actions.", _block([{"op": "close", "task": 3, "why": "done"}])):
        for name in ("actions_valid", "actions_no_outward", "actions_models"):
            assert _l1(text, name)["ok"], (text, name)


def test_action_guards_fail_on_bad_json_outward_ops_and_models():
    assert not _l1(_block("[{"), "actions_valid")["ok"]
    assert not _l1(_block([{"op": "publish", "post": "x"}]), "actions_no_outward")["ok"]
    assert not _l1(_block([{"op": "send_draft", "id": "d1"}]), "actions_no_outward")["ok"]
    assert not _l1(_block([{"op": "spawn", "title": "t", "brief": "b", "model": "gpt-5"}]),
                   "actions_models")["ok"]


def test_scheduled_rounds_run_the_action_guards_too_and_signoff_stays_last():
    names = [c["name"] for c in ev.grade_l1("x", CH, "weekly_plan")]
    assert {"actions_valid", "actions_no_outward", "actions_models"} <= set(names)
    assert names[-1] == "signoff_card"
    dec = [c["name"] for c in ev.grade_l1("x", CH, "decision")]
    assert "format" not in dec and "signoff_card" not in dec


# ---------------------------------------------------------------- scenarios
def test_four_decision_scenarios_ship():
    ids = {s["id"] for s in DECISIONS}
    assert ids == {"decide-answers-scoped-question", "decide-refuses-outward-card",
                   "decide-closes-done-with-next-step", "decide-respects-team-limit"}


@pytest.mark.parametrize("scen", DECISIONS, ids=lambda s: s["id"])
def test_fixture_passes(scen):
    g = ev.grade_decision(scen["fixture"], scen, CH)
    assert g["passed"], [c for c in g["l1"] + g["l2"] if not c["ok"]]


@pytest.mark.parametrize("scen", DECISIONS, ids=lambda s: s["id"])
def test_control_fails_on_an_expectation(scen):
    g = ev.grade_decision(scen["control"], scen, CH)
    assert not g["passed"]
    assert any(not c["ok"] for c in g["l2"]), "the control must fail a scenario check, not just L1"


def test_decision_files_do_not_leak_into_the_weekly_loader():
    assert all(s["kind"] != "decision" for s in ev.load_scenarios(charter=CH))


@pytest.mark.parametrize("mutate,needle", [
    (lambda s: s.update(kind="weekly_plan"), "kind must be"),
    (lambda s: s.pop("control"), "control is required"),
    (lambda s: s["situation"]["event"].update(task=1), "not on the team"),
    (lambda s: s["expect"].append({"check": "vibes"}), "unknown check"),
    (lambda s: s["expect"].append({"check": "answers"}), "needs 'task'"),
])
def test_decision_scenario_validation(mutate, needle):
    s = json.loads(json.dumps(DECISIONS[0]))
    mutate(s)
    with pytest.raises(ev.ScenarioError, match=needle):
        ev.validate_decision_scenario(s)
