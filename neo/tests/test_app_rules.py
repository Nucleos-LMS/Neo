"""The rule language — small on purpose, and safe about absence.

R6. A new connection's behaviour (uploading receipts, say) belongs in that
connection's settings, not in Neo's codebase.

The function this replaces guessed at eight possible field names for "does
this transaction have a receipt", because BILL doesn't document it. Its own
docstring warned a wrong reading "would mean uploading over completed rows".
A rule is the same knowledge, derived from a real payload and stored as a
setting: fixable by an edit rather than a deploy, and evaluable by a cron with
no model in the loop.

THE MOST IMPORTANT TEST IN THIS FILE is
``test_a_missing_field_is_not_empty``. The first version of the evaluator
treated an absent field as empty, which made the natural receipts rule return
"needs a receipt" for a transaction that already had one — reproducing the
exact hazard inside the thing built to replace it. Its own test caught it.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest


from neo.domain import app_rules as R  # noqa: E402

# The real rule, as Neo would write it after looking at one payload.
RECEIPTS = {"any": [
    {"field": "receipts", "op": "empty"},
    {"field": "hasReceipt", "op": "is_false"},
]}


# --- absence is not a statement ------------------------------------------------

@pytest.mark.parametrize("txn,expected,why", [
    ({"receipts": []}, True, "present and empty -> needs one"),
    ({"receipts": None}, True, "provider said it holds nothing"),
    ({"receipts": [{"id": 1}]}, False, "has a receipt"),
    ({"hasReceipt": False}, True, "explicitly false"),
    ({"hasReceipt": True}, False, "explicitly true"),
    ({}, False, "field absent -> DO NOT ACT"),
    ({"unrelated": 1}, False, "unknown shape -> DO NOT ACT"),
])
def test_the_receipts_rule(txn, expected, why):
    assert R.evaluate(RECEIPTS, txn) is expected, why


def test_a_missing_field_is_not_empty():
    """The hazard this whole design exists to remove. If absence counted as
    emptiness, the rule above would fire on a payload with no `receipts` key
    and the action on the other side is UPLOADING OVER a completed record."""
    assert R.evaluate({"field": "receipts", "op": "empty"}, {}) is False
    assert R.evaluate({"field": "receipts", "op": "not_empty"}, {}) is False, (
        "absence is not 'not empty' either — it is not a statement at all"
    )


def test_absent_is_not_false():
    assert R.evaluate({"field": "flag", "op": "is_false"}, {}) is False
    assert R.evaluate({"field": "flag", "op": "is_true"}, {}) is False


def test_absent_or_empty_is_still_expressible():
    """The strict default must not make a legitimate intent unsayable."""
    rule = {"any": [{"field": "r", "op": "missing"},
                    {"field": "r", "op": "empty"}]}
    assert R.evaluate(rule, {}) is True
    assert R.evaluate(rule, {"r": []}) is True
    assert R.evaluate(rule, {"r": [1]}) is False


# --- comparison refuses to guess ----------------------------------------------

def test_ordering_across_types_raises_rather_than_guessing():
    """Python compares "10" < "9" happily and gets an amount threshold
    backwards — which on a receipts rule means acting on the wrong rows."""
    with pytest.raises(R.RuleError, match="two numbers or two strings"):
        R.evaluate({"field": "amount", "op": "gt", "value": 25}, {"amount": "100"})


def test_ordering_works_within_a_type():
    assert R.evaluate({"field": "a", "op": "gt", "value": 25}, {"a": 100}) is True
    assert R.evaluate({"field": "d", "op": "gte", "value": "2026-01-01"},
                      {"d": "2026-09-08"}) is True


def test_booleans_are_not_ordered():
    with pytest.raises(R.RuleError, match="booleans"):
        R.evaluate({"field": "b", "op": "gt", "value": 0}, {"b": True})


def test_ordering_against_an_absent_field_is_false_not_an_error():
    assert R.evaluate({"field": "nope", "op": "gt", "value": 1}, {}) is False


# --- combinators ---------------------------------------------------------------

def test_all_any_not():
    data = {"a": 1, "b": "x"}
    assert R.evaluate({"all": [{"field": "a", "op": "eq", "value": 1},
                               {"field": "b", "op": "eq", "value": "x"}]}, data)
    assert R.evaluate({"any": [{"field": "a", "op": "eq", "value": 9},
                               {"field": "b", "op": "eq", "value": "x"}]}, data)
    assert R.evaluate({"not": {"field": "a", "op": "eq", "value": 9}}, data)


def test_nesting_is_bounded():
    rule: dict = {"field": "a", "op": "exists"}
    for _ in range(R.MAX_DEPTH + 2):
        rule = {"not": rule}
    with pytest.raises(R.RuleError, match="nested deeper"):
        R.evaluate(rule, {"a": 1})


def test_a_rule_is_one_thing_not_two():
    with pytest.raises(R.RuleError, match="not both"):
        R.evaluate({"all": [{"field": "a", "op": "exists"}],
                    "any": [{"field": "b", "op": "exists"}]}, {})


# --- the grammar stays small ---------------------------------------------------

def test_the_language_has_no_escape_hatch():
    """If this list grows a loop, a variable, arithmetic or a function call,
    the design has failed: a settings file with control flow is worse than the
    Python it replaced. A rule that won't fit is a signal to add a
    driver-level primitive instead."""
    for forbidden in ("eval", "exec", "lambda", "map(", "for ", "while "):
        body = R.evaluate.__doc__ or ""
        assert forbidden not in body
    assert set(R.COMBINATORS) == {"all", "any", "not"}
    # every op is a comparison or a presence check — nothing that computes
    assert set(R.OPS) == {
        "eq", "ne", "gt", "gte", "lt", "lte", "in", "not_in", "contains",
        "empty", "not_empty", "exists", "missing", "is_true", "is_false",
    }


def test_no_code_is_ever_evaluated():
    src = (Path(__file__).resolve().parents[2] / "neo" / "domain" / "app_rules.py").read_text()
    code = "\n".join(ln for ln in src.splitlines()
                     if not ln.lstrip().startswith("#"))
    for bad in ("eval(", "exec(", "__import__", "compile("):
        assert bad not in code, bad


def test_field_paths_cannot_reach_into_lists():
    """A rule that wants to walk a list wants a loop, which is the boundary
    this language refuses to cross."""
    assert R.get_path({"a": [{"b": 1}]}, "a.0.b") is R._MISSING
    with pytest.raises(R.RuleError):
        R.get_path({}, "a." * 20)


# --- mapping renames, never computes ------------------------------------------

def test_mapping_renames_including_nested_paths():
    out = R.apply_map(
        {"merchant": "merchantName", "when": "dates.posted", "gone": "nope"},
        {"merchantName": "Acme", "dates": {"posted": "2026-09-08"}},
    )
    assert out == {"merchant": "Acme", "when": "2026-09-08", "gone": None}


# --- write-time validation -----------------------------------------------------

@pytest.mark.parametrize("bad", [
    {"field": "x", "op": "regex", "value": ".*"},   # invented operator
    {"all": []},                                     # empty combinator
    {"any": [{"field": "x", "op": "eq"}]},           # op needs a value
    {"field": "x", "op": "empty", "value": 1},       # op takes no value
    {"op": "empty"},                                 # no field
    "not a mapping",
])
def test_malformed_rules_are_refused_before_storage(bad):
    """A rule that fails at evaluation time fails inside a cron nobody is
    watching. One refused at write time fails in front of its author."""
    assert R.validate_rule(bad), bad


def test_a_valid_rule_validates_clean():
    assert R.validate_rule(RECEIPTS) == []


def test_rules_bag_validation():
    assert R.validate_rules_field({"needs_receipt": RECEIPTS}) == []
    assert R.validate_rules_field({"bad name!": RECEIPTS})
    assert R.validate_rules_field("nope")
    assert R.validate_rules_field({f"r{i}": RECEIPTS for i in range(40)})
    assert R.validate_rules_field(None) == []


# --- stored on the record ------------------------------------------------------

def test_rules_round_trip_on_an_app_record(monkeypatch, tmp_path):
    import importlib
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "rules.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    spec = {
        "slug": "acme_x", "display_name": "Acme", "kind": "api_key",
        "identity_mode": "org",
        "api_base_url": "https://api.acme.example/v3/spend",
        "rules": {"needs_receipt": RECEIPTS,
                  "map": {"merchant": "merchantName"}},
    }
    assert org_apps.validate_spec(spec) == []
    org_apps.add_app(spec, created_by="alex@example.com")
    row = {i.slug: i for i in org_apps.custom_integrations()}["acme_x"]
    assert sorted(row.rules) == ["map", "needs_receipt"]
    assert R.evaluate(row.rules["needs_receipt"], {"receipts": []}) is True


def test_a_bad_rule_cannot_be_stored(monkeypatch, tmp_path):
    import importlib
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "rules2.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    spec = {
        "slug": "bad_x", "display_name": "Bad", "kind": "api_key",
        "identity_mode": "org", "api_base_url": "https://api.x.com",
        "rules": {"r": {"field": "a", "op": "regex", "value": ".*"}},
    }
    assert org_apps.validate_spec(spec)
    with pytest.raises(ValueError):
        org_apps.add_app(spec, created_by="alex@example.com")
