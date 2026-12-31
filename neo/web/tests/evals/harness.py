"""The eval harness: a fixture table, a grader, and one readable report.

cr-roadmap-36f900ec item 2D. Neo already had unit tests for the AI layer —
``test_task_retrieval_eval.py`` pins
individual behaviours, and stays. What did not exist is a GOLDEN SET: a
corpus of labelled cases that a behaviour is scored against as a whole, where
adding a case is adding a row to a JSON file rather than writing another
``def test_``.

The difference matters for the three things this repo grades:

  * A detector is not pass/fail on one series, it has a precision and a
    recall over a population. "Fires on a 40% drop" is one point; "fires on
    the nine shapes that mean trouble and on none of the eleven that don't"
    is the measurement.
  * A regression usually shows up as ONE case flipping. A unit test tells
    you that; a scored table tells you that AND that the other nineteen are
    still fine, in one failure message, without re-running anything.

DETERMINISTIC ONLY. Nothing here calls a model or the network — the API is
stubbed by the callers and what is graded is Neo's own code around it. The
promotion gate runs ``neo/web/tests/`` on every candidate, so a case that
flips REFUSES a ship, which is the entire point of measuring.

PATHS COME FROM ``__file__``. The gate runs this suite in a detached
worktree; a hardcoded install path would import the DEPLOYED module and
grade the old code (that exact bug cost two false failures).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

FIXTURES = Path(__file__).resolve().parent / "fixtures"


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Case:
    """One labelled example.

    ``cid``    stable id, used in the report and to skip/select a case.
    ``why``    what this case is here to catch, in English. Printed on
               failure — a golden set whose rows need archaeology to
               interpret gets deleted the first time it goes red.
    ``given``  the input, shape defined by whichever eval reads it.
    ``expect`` the labels. A set of hashable keys for the scored evals; any
               JSON value for the ones that assert a single outcome.
    """
    cid: str
    why: str
    given: Any
    expect: Any


def load_cases(name: str) -> list[Case]:
    """Read ``fixtures/<name>`` into Cases, in file order.

    A missing or malformed fixture raises — an eval that silently grades
    zero cases is worse than no eval, because it reports green.
    """
    path = FIXTURES / name
    raw = json.loads(path.read_text())
    cases = raw["cases"] if isinstance(raw, dict) else raw
    if not cases:
        raise AssertionError(f"{path.name} has no cases")
    seen: set[str] = set()
    out = []
    for c in cases:
        cid = c["id"]
        if cid in seen:
            raise AssertionError(f"{path.name}: duplicate case id {cid!r}")
        seen.add(cid)
        out.append(Case(cid=cid, why=c.get("why", ""),
                        given=c.get("given"), expect=c.get("expect")))
    return out


def fixture(name: str) -> Any:
    """The whole fixture document, for evals that need its non-case parts
    (a shared corpus, a filler spec)."""
    return json.loads((FIXTURES / name).read_text())


# --------------------------------------------------------------------------
# Scoring
# --------------------------------------------------------------------------

def _key(x: Any) -> Any:
    """Make a label hashable and order-insensitive.

    Labels are written in JSON, so a dict label arrives as a dict (unhashable)
    and a tuple arrives as a list. Both become a canonical tuple, which also
    makes ``{"client": "A", "kind": "x"}`` compare equal however its keys were
    ordered in the file.
    """
    if isinstance(x, dict):
        return tuple(sorted((k, _key(v)) for k, v in x.items()))
    if isinstance(x, (list, tuple)):
        return tuple(_key(v) for v in x)
    return x


@dataclass
class Result:
    case: Case
    predicted: set
    expected: set

    @property
    def missed(self) -> set:
        return self.expected - self.predicted

    @property
    def spurious(self) -> set:
        return self.predicted - self.expected

    @property
    def ok(self) -> bool:
        return not self.missed and not self.spurious


@dataclass
class Report:
    name: str
    results: list[Result] = field(default_factory=list)

    @property
    def recall(self) -> float:
        """Share of expected labels that were predicted.

        An eval with no positive labels at all (every case is a quiet one)
        has perfect recall by definition — there was nothing to miss. That
        is the honest reading, but it is also how a grader that returns
        nothing scores 1.0, which is why :meth:`assert_clean` checks the
        per-case table and not these two numbers.
        """
        want = sum(len(r.expected) for r in self.results)
        got = sum(len(r.expected & r.predicted) for r in self.results)
        return 1.0 if not want else got / want

    @property
    def precision(self) -> float:
        got = sum(len(r.predicted) for r in self.results)
        hit = sum(len(r.expected & r.predicted) for r in self.results)
        return 1.0 if not got else hit / got

    @property
    def failures(self) -> list[Result]:
        return [r for r in self.results if not r.ok]

    def table(self) -> str:
        lines = [f"eval {self.name}: "
                 f"{len(self.results) - len(self.failures)}/{len(self.results)} cases, "
                 f"recall={self.recall:.2f} precision={self.precision:.2f}"]
        for r in self.failures:
            lines.append(f"  FAIL {r.case.cid}")
            if r.case.why:
                lines.append(f"       why: {r.case.why}")
            if r.missed:
                lines.append(f"       missed:   {sorted(map(repr, r.missed))}")
            if r.spurious:
                lines.append(f"       spurious: {sorted(map(repr, r.spurious))}")
        return "\n".join(lines)

    def assert_clean(self) -> None:
        """Every case exact: nothing missed, nothing invented.

        Deliberately not a recall/precision threshold. A detector that may
        miss "some" of a 20-case golden set has no defensible line to draw,
        and a threshold quietly absorbs the first regression — which is the
        one worth catching. The thresholds exist on the report for reading;
        the gate is exactness.
        """
        if self.failures:
            raise AssertionError(self.table())


def grade(
    name: str,
    cases: Iterable[Case],
    run: Callable[[Any], Sequence[Any]],
) -> Report:
    """Run ``run(case.given)`` for each case and score it against the labels.

    ``run`` returns the predicted labels — anything iterable of
    JSON-comparable values. A case that RAISES is a failed case, not a failed
    run: one broken fixture must not hide the other nineteen results.
    """
    rep = Report(name=name)
    for case in cases:
        expected = {_key(e) for e in (case.expect or [])}
        try:
            predicted = {_key(p) for p in (run(case.given) or [])}
        except Exception as e:  # noqa: BLE001 — see docstring
            predicted = {_key(f"RAISED {type(e).__name__}: {str(e)[:120]}")}
        rep.results.append(Result(case=case, predicted=predicted, expected=expected))
    return rep
