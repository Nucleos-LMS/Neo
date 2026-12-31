"""The engine's batch candidate ref is never offered for approval.

`selfmod/batch-batch-1793660692-1264037`, published by a
running batch only so GitHub could gate the combined commit, appeared in
/api/selfmod/pending and was tapped — a second engine queued to ship a
combined commit that failed its tests a few minutes later.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_engine_candidates_are_recognised_and_human_branches_are_not():
    from neo.web.routes import selfmod as S
    assert S._is_engine_candidate("selfmod/batch-1793660692-1264037")
    assert S._is_engine_candidate("selfmod/batch-batch-1793660692-1264037")
    assert not S._is_engine_candidate("selfmod/batch-page-fix-2026-11-02")
    assert not S._is_engine_candidate("selfmod/first-visible-latency-2026-11-02")
    assert not S._is_engine_candidate("selfmod/card-gate-on-github-2026-11-02")


def test_pending_list_skips_the_candidate(monkeypatch):
    from neo.web.routes import selfmod as S
    import types
    refs = ["origin/selfmod/real-2026-11-02", "origin/selfmod/batch-batch-1-2"]
    seen = []

    def fake_git(*argv, **kw):
        if argv[0] == "for-each-ref":
            return "\n".join(refs)
        if argv[0] == "rev-parse":
            seen.append(argv[-1]); return "abc"
        return ""
    monkeypatch.setattr(S, "_git", fake_git)
    ep = types.SimpleNamespace(BRANCH_PREFIX="selfmod/", DEPLOY_BRANCH="deploy",
                               _is_ancestor=lambda a, b: True, branch_signals=lambda *a: {})
    try:
        S._pending_branches(ep)
    except Exception:  # noqa: BLE001 — the fake is minimal; the assertion is about what was consulted
        pass
    assert "origin/selfmod/real-2026-11-02" in seen
    assert not any("batch-batch" in s for s in seen), "the candidate was never even looked up"
