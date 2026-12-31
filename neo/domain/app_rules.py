"""A deliberately tiny rule language, so app behaviour lives outside git.

Behaviour for one connection must not need new code in Neo's codebase.

THE CASE THIS EXISTS FOR
------------------------
When Neo connects to a tool it has to know things the tool never documents.
Take an expense tool and the question: which transactions are missing a
receipt? The API returns a JSON blob and nothing says which field means
"receipt attached". Probing likely field names (``receiptStatus``,
``status``, ``complete``, ``isComplete``, ``receipts``, ``attachments``,
``documents``, ``hasReceipt``) is a guess, and a wrong guess can act on rows
that are already complete. Field names must be observed, never guessed.

A guess in the codebase also costs a commit, a deploy and a promotion gate to
correct. What should happen instead: Neo calls the API once, looks at a REAL
response, and writes down the rule it found —
as a setting on the app record. Derived from looking, not guessing; fixed by
an edit, not a release; and cheap enough that a cron can evaluate it every
hour with no model in the loop.

THE GRAMMAR IS THE WHOLE DESIGN
-------------------------------
Field access, comparison, and/or/not, empty/exists. **Nothing more.** No
loops, no variables, no arithmetic, no function calls, no string building.

That limit is not laziness, it is the point. A settings file that grows
control flow is a bad programming language in YAML — worse than the Python it
replaced, because it has no debugger, no types and no reviewer. So when a rule
will not fit this grammar, that is the signal that Neo needs a new
**driver-level primitive**, never that the language should grow. If you are
reaching for "just add a loop", stop.

Nothing here evaluates code. A rule is data walked by ``evaluate``; the worst
a malformed rule can do is raise ``RuleError``.
"""
from __future__ import annotations

from typing import Any

# Guards against a pathological rule rather than against a language feature:
# a deeply nested or enormous rule is a sign something has gone wrong, and an
# unbounded walk over model-authored data is a denial-of-service waiting to
# happen.
MAX_DEPTH = 8
MAX_CLAUSES = 64
MAX_PATH_PARTS = 8

COMBINATORS = ("all", "any", "not")

# Every operator, and every one is a COMPARISON or a presence check. If you
# are adding something that is neither, it belongs in a driver.
OPS = (
    "eq", "ne",              # equality
    "gt", "gte", "lt", "lte",  # ordering (numbers, or dates as ISO strings)
    "in", "not_in",          # membership in a declared list
    "contains",              # substring / list membership on the FIELD
    "empty", "not_empty",    # "" / [] / {} / None
    "exists", "missing",     # the key is present at all
    "is_true", "is_false",   # explicit booleans
)

# Operators that take no `value` — passing one is a mistake worth reporting
# rather than ignoring.
_NULLARY = ("empty", "not_empty", "exists", "missing", "is_true", "is_false")


class RuleError(ValueError):
    """A rule is malformed. Message is safe to show a user."""


# --- field access -------------------------------------------------------------

_MISSING = object()


def get_path(data: Any, path: str) -> Any:
    """Read ``a.b.c`` out of nested dicts. Returns _MISSING when absent.

    Dotted keys only — no wildcards, no list indexing, no slicing. A rule that
    needs to reach into a list is a rule that wants a loop, which is the
    boundary this language refuses to cross.
    """
    parts = [p for p in str(path or "").split(".") if p]
    if not parts or len(parts) > MAX_PATH_PARTS:
        raise RuleError(f"bad field path: {path!r}")
    cur = data
    for part in parts:
        if not isinstance(cur, dict) or part not in cur:
            return _MISSING
        cur = cur[part]
    return cur


def _is_empty(v: Any) -> bool:
    """Present, but holding nothing.

    A MISSING field is deliberately NOT empty. This looks pedantic and is the
    most important line in the file: with `empty` treating absence as
    emptiness, the rule

        any: [ {field: receipts, op: empty}, {field: hasReceipt, op: is_false} ]

    returns TRUE for a transaction whose payload has no `receipts` key at all
    — i.e. it says "this needs a receipt" about a transaction that already has
    one, and the action on the other side of that is UPLOADING OVER IT. That
    is precisely the failure the hand-written needs_receipt() guess risked,
    reproduced inside the thing built to replace it. Caught by its own test.

    A provider's silence is not a statement. If a rule genuinely means
    "absent or empty", it must say so:  any: [ {op: missing}, {op: empty} ].

    `None` IS empty: the provider sent the field and said it holds nothing.
    """
    if v is _MISSING:
        return False
    if v is None:
        return True
    if isinstance(v, (str, list, tuple, dict, set)):
        return len(v) == 0
    return False


def _compare(op: str, left: Any, right: Any) -> bool:
    """Ordering comparisons, refusing rather than guessing on mixed types.

    Python would happily compare "10" < "9" as strings and silently give the
    wrong answer for an amount threshold — which on a receipts rule means
    acting on the wrong transactions.
    """
    if isinstance(left, bool) or isinstance(right, bool):
        raise RuleError(f"{op} does not apply to booleans")
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        pass
    elif isinstance(left, str) and isinstance(right, str):
        pass
    else:
        raise RuleError(
            f"{op} needs two numbers or two strings, got "
            f"{type(left).__name__} and {type(right).__name__}"
        )
    if op == "gt":
        return left > right
    if op == "gte":
        return left >= right
    if op == "lt":
        return left < right
    return left <= right


def _eval_clause(clause: dict, data: Any) -> bool:
    field = clause.get("field")
    op = str(clause.get("op") or "eq")
    if op not in OPS:
        raise RuleError(f"unknown op {op!r} — allowed: {', '.join(OPS)}")
    if field is None:
        raise RuleError(f"clause needs a field: {clause!r}")
    has_value = "value" in clause
    if op in _NULLARY and has_value:
        raise RuleError(f"op {op!r} takes no value")
    if op not in _NULLARY and not has_value:
        raise RuleError(f"op {op!r} needs a value")

    got = get_path(data, field)

    if op == "exists":
        return got is not _MISSING
    if op == "missing":
        return got is _MISSING
    if op == "empty":
        return _is_empty(got)
    if op == "not_empty":
        # Absence is not "not empty" either — it is not a statement at all.
        return got is not _MISSING and not _is_empty(got)
    if op == "is_true":
        return got is True
    if op == "is_false":
        # Absent is NOT false: a field the provider never sent says nothing,
        # and treating silence as "false" is exactly the guess that made
        # needs_receipt dangerous.
        return got is False

    want = clause["value"]
    if op == "eq":
        return got is not _MISSING and got == want
    if op == "ne":
        return got is _MISSING or got != want
    if op in ("in", "not_in"):
        if not isinstance(want, (list, tuple)):
            raise RuleError(f"{op} needs a list value")
        inside = got is not _MISSING and got in want
        return inside if op == "in" else not inside
    if op == "contains":
        if got is _MISSING or got is None:
            return False
        if isinstance(got, str):
            return str(want) in got
        if isinstance(got, (list, tuple, set, dict)):
            return want in got
        return False
    if got is _MISSING:
        return False   # ordering against an absent field is not true
    return _compare(op, got, want)


def evaluate(rule: Any, data: Any, *, _depth: int = 0) -> bool:
    """Is ``rule`` true of ``data``? Raises RuleError on a malformed rule."""
    if _depth > MAX_DEPTH:
        raise RuleError(f"rule nested deeper than {MAX_DEPTH}")
    if not isinstance(rule, dict):
        raise RuleError(f"a rule must be a mapping, got {type(rule).__name__}")

    combinators = [k for k in rule if k in COMBINATORS]
    if combinators:
        if len(combinators) > 1 or len(rule) > 1:
            raise RuleError(
                f"a rule is one of {COMBINATORS} or one clause, not both: "
                f"{sorted(rule)}"
            )
        key = combinators[0]
        body = rule[key]
        if key == "not":
            return not evaluate(body, data, _depth=_depth + 1)
        if not isinstance(body, list) or not body:
            raise RuleError(f"{key} needs a non-empty list")
        if len(body) > MAX_CLAUSES:
            raise RuleError(f"{key} has more than {MAX_CLAUSES} clauses")
        results = (evaluate(c, data, _depth=_depth + 1) for c in body)
        return all(results) if key == "all" else any(results)

    return _eval_clause(rule, data)


# --- field mapping ------------------------------------------------------------

def apply_map(mapping: dict, data: Any) -> dict:
    """Rename fields out of a provider payload: ``{out: "in.path"}``.

    Renaming, not transforming — no formatting, no concatenation, no
    computed values. A row that needs a computed column wants code, and this
    is the line where that becomes obvious instead of creeping in.
    """
    if not isinstance(mapping, dict):
        raise RuleError("map must be a mapping of output -> field path")
    if len(mapping) > MAX_CLAUSES:
        raise RuleError(f"map has more than {MAX_CLAUSES} fields")
    out: dict[str, Any] = {}
    for key, path in mapping.items():
        got = get_path(data, str(path))
        out[str(key)] = None if got is _MISSING else got
    return out


# --- validation (called at WRITE time, so a bad rule never gets stored) -------

def validate_rule(rule: Any) -> list[str]:
    """Every reason this rule can't be stored ([] = storable).

    Checked when a record is written, not only when it runs: a rule that
    fails at evaluation time fails inside a cron nobody is watching, whereas
    one refused at write time fails in front of the person who wrote it.
    """
    try:
        # Walk the structure against a probe payload. Structural errors
        # (unknown op, missing value, bad nesting) raise regardless of data;
        # comparison type errors need real data and are caught at run time,
        # where _compare refuses rather than guessing.
        evaluate(rule, {})
    except RuleError as e:
        return [str(e)]
    except Exception as e:  # noqa: BLE001 — never let a rule crash a caller
        return [f"unusable rule: {e}"]
    return []


def validate_rules_field(rules: Any) -> list[str]:
    """Validate the whole ``rules`` bag on an app record."""
    if rules is None:
        return []
    if not isinstance(rules, dict):
        return ["rules must be a mapping of name -> rule"]
    if len(rules) > 32:
        return ["too many rules on one app (32 max)"]
    errs: list[str] = []
    for name, rule in rules.items():
        if not str(name).replace("_", "").isalnum():
            errs.append(f"rule name {name!r} must be alphanumeric/underscore")
            continue
        if name == "map":
            if not isinstance(rule, dict):
                errs.append("map must be a mapping")
            continue
        errs += [f"{name}: {e}" for e in validate_rule(rule)]
    return errs
