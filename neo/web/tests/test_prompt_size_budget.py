"""The always-on system prompt stays under budget.

Thread 3557 paid ~21k tokens of workspace CLAUDE.md on every
step of every turn; 12.8k of that was this module's composed prompt, 7k of
it per-service recipes that only matter on the turn that uses the service.
Those recipes are indexed PROCEDURE skills now. This test is the ratchet:
the composed prompt for a super admin and for a member must stay under
9k tokens (bytes/4), so the trim cannot silently regrow.

Paths are relative to this file: the gate runs this in a detached worktree.

The composed prompt embeds the repo root path (skill paths, bin/neo), so the
checkout's own location is swapped for a fixed CANONICAL_ROOT before counting:
the same commit must measure the same in a short install path and in a long selfmod
worktree path, without loosening the budget.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

BUDGET_TOKENS = 9_000


CANONICAL_ROOT = "/srv/codehome"  # a fixed, neutral path of a typical install path's length


def _canonical(s: str) -> str:
    """Replace this checkout's root, and the data and credentials folders the
    prompt names, with fixed neutral paths (path-length neutral). The test
    conftest puts the data and credentials folders in a temp dir whose length
    depends on the machine (a long TMPDIR added ~70 bytes and tipped a prompt
    over budget on a box where a short one passed), and a real install has its
    own fixed folders, so neither belongs in the measurement."""
    from neo.core import paths
    for real, fixed in ((paths.creds_dir(), "/srv/codehome-data/credentials"),
                        (paths.data(), "/srv/codehome-data")):
        s = s.replace(str(real), fixed)
    return s.replace(str(ROOT), CANONICAL_ROOT)


def _tokens(s: str) -> int:
    return len(_canonical(s).encode("utf-8")) // 4


@pytest.fixture(autouse=True)
def _fresh_db(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "prompt-size.db"))
    monkeypatch.setenv("ECHO_SKILLS_DIR", str(ROOT / "skills"))


@pytest.mark.parametrize("who", ["alex@example.com", "person13@example.com", None])
def test_the_always_on_web_and_slack_prompts_stay_under_budget(who):
    from neo.core import shared_prompts as sp
    web = sp.build_web_prompt(user=who, include_time=False)
    slack = sp.build_slack_prompt(user=who, include_time=False)
    assert _tokens(web) < BUDGET_TOKENS, (who, _tokens(web))
    assert _tokens(slack) < BUDGET_TOKENS, (who, _tokens(slack))
    # The load-bearing rules are still inline, not just smaller.
    for needle in ("=== RULE 0", "=== APPROVAL CARDS — INDEX", "MID-TURN NARRATION",
                   "SECURITY POLICY", "prior-work", "NEO_TURN_TOKEN",
                   "Link Neo's own pages RELATIVE"):
        assert needle.lower() in web.lower(), needle


def test_the_moved_recipes_are_indexed_procedures_not_inline():
    from neo.core import shared_prompts as sp
    from neo.core import skills_loader
    from neo.core import app_prompts
    index = {**skills_loader.PROCEDURE_INDEX, **app_prompts.procedure_index()}
    for name in (*sp.TOOL_ACCESS_SKILLS, *app_prompts.tool_access_skills()):
        assert name in index, name
        assert (ROOT / "skills" / "global" / f"{name}.md").exists(), name
    web = sp.build_web_prompt(user="alex@example.com", include_time=False)
    assert "FIND-MEETING-BY-CONTENT" not in web, "the Read.AI recipe is indexed, not inline"
    assert "readai-wrapper" in web, "but its index line is"
    corpus = sp.tool_access_corpus()
    assert "FIND-MEETING-BY-CONTENT" in corpus and "EMAIL DRAFT MANAGEMENT" in corpus


def test_the_budget_measurement_ignores_where_the_checkout_lives():
    body = "x" * 100
    here = f"{ROOT}/skills/global/a.md {ROOT}/bin/neo {body}"
    assert _tokens(here) == _tokens(f"{CANONICAL_ROOT}/skills/global/a.md {CANONICAL_ROOT}/bin/neo {body}")
    # And growth in real prompt text is still measured.
    assert _tokens(here + "y" * 400) == _tokens(here) + 100
