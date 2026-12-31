"""The approval covers the CHANGE, the Stop button is honoured between
steps, and a refusal about a branch is never re-run in the same process.

Seen in the ledger: `first-visible-latency` was approved five times and
never shipped. Each time, the engine's own clean catch-up merge made the
branch's diff against the new deploy head SMALLER (a file's change had
already landed through another lane), the before/after file sets differed,
and the engine refused "rather than ship a diff nobody reviewed". Then the
batch engine re-ran the same refusal four times in forty seconds. And
nothing could stop an engine mid-flight except killing it.

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.web.tests.test_selfmod_promotion import (  # noqa: E402
    ALEX, _commit, _land_on_deploy, _run, _selfmod_branch, world,  # noqa: F401
)


def _events(tmp):
    return [json.loads(l) for l in (tmp / "promotions.jsonl").read_text().splitlines()]


@pytest.fixture(autouse=True)
def _fresh_memo(monkeypatch):
    import tools.neo_promote as ep
    monkeypatch.setattr(ep, "_CONTENT_REFUSED", {})


# --- approve the change, not the hash ------------------------------------------

def test_a_file_already_landed_by_another_lane_no_longer_refuses(world, monkeypatch):
    """The branch changes app.py AND other.py; meanwhile another lane landed
    the IDENTICAL other.py on deploy. The catch-up merge is clean, other.py
    drops out of the diff, and the engine used to refuse. Now it ships and
    records what was absorbed."""
    ep, origin, seed, deployed, tmp = world
    _run("git", "checkout", "-q", "-b", "selfmod/two-files-2026-11-02", cwd=seed)
    (seed / "other.py").write_text("shared\n")
    x = _commit(seed, "app.py", "v2\n", "fix: two files")
    _run("git", "push", "-q", "-u", "origin", "selfmod/two-files-2026-11-02", cwd=seed)
    branch = "selfmod/two-files-2026-11-02"
    _land_on_deploy(seed, "other.py", "shared\n", "fix: same change via another lane")
    ep.record_approval(branch, x, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))

    out = ep.promote(branch, approver=ALEX, skip_tests=True)
    assert out["ok"] is True
    assert (deployed / "app.py").read_text() == "v2\n"
    ev = _events(tmp)
    absorbed = [e for e in ev if e["event"] == "catch_up_absorbed"]
    assert absorbed and absorbed[0]["files"] == ["other.py"]
    assert not [e for e in ev if e["event"] == "refused"]


def test_a_merge_that_adds_an_untouched_file_still_refuses(world, monkeypatch):
    """The remaining hard stop: the merged diff names a file the branch never
    changed. A clean merge cannot do that; if it ever happens, nobody has
    reviewed that diff and it must not ship."""
    ep, origin, seed, deployed, tmp = world
    branch, x = _selfmod_branch(seed, origin)
    _land_on_deploy(seed, "other.py", "meanwhile\n", "fix: landed first")
    ep.record_approval(branch, x, ALEX)
    real = ep._git

    def fake_git(*argv, **kw):
        # After the merge the engine diffs the merged head against deploy;
        # pretend that diff grew a file.
        if argv[:2] == ("diff", "--name-only") and len(argv) == 4 and argv[2] != real("merge-base", x, real("rev-parse", "origin/deploy")):
            return "app.py\nsneaky.py"
        return real(*argv, **kw)

    monkeypatch.setattr(ep, "_git", fake_git)
    with pytest.raises(ep.PromotionRefused, match="added files .*sneaky.py"):
        ep.promote(branch, approver=ALEX, skip_tests=True)
    assert _run("git", "rev-parse", f"origin/{branch}", cwd=deployed) == x


# --- Stop --------------------------------------------------------------------------

def test_a_stop_marker_halts_before_the_next_step_and_keeps_the_approval(world, monkeypatch, tmp_path):
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "STOP_DIR", tmp_path / "stop")
    branch, x = _selfmod_branch(seed, origin)
    ep.record_approval(branch, x, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    (tmp_path / "stop").mkdir()
    ep._stop_marker(branch).write_text(json.dumps({"by": ALEX, "at": 1}))

    with pytest.raises(ep.PromotionRefused, match="stopped by alex@example.com before tests") as ei:
        ep.promote(branch, approver=ALEX, skip_tests=True)
    assert ei.value.environmental, "the person stopped the run, not the change: approval survives"
    assert not ep._stop_marker(branch).exists(), "the marker is consumed"
    assert _run("git", "rev-parse", "deploy", cwd=deployed) != x
    ev = _events(tmp)
    stopped = [e for e in ev if e["event"] == "stopped"]
    assert stopped and stopped[0]["stage"] == "tests" and stopped[0]["by"] == ALEX
    conn = ep._conn()
    rows = conn.execute("SELECT status FROM selfmod_promotions WHERE branch=? ORDER BY id", (branch,)).fetchall()
    conn.close()
    assert ("approved",) in rows, "the tap is still open for a re-tap"


def test_no_marker_means_no_stop(world, monkeypatch, tmp_path):
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "STOP_DIR", tmp_path / "stop")
    branch, x = _selfmod_branch(seed, origin)
    ep.record_approval(branch, x, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))
    assert ep.promote(branch, approver=ALEX, skip_tests=True)["ok"] is True
    assert not [e for e in _events(tmp) if e["event"] == "stopped"]


# --- a content refusal is final for the process ----------------------------------

def test_a_content_refusal_is_not_re_run_by_the_fallback_loop(world, monkeypatch):
    """One refusal, one ledger row — not four. The branch conflicts; the
    combined front half refuses it; the sequential fallback must skip it."""
    ep, origin, seed, deployed, tmp = world
    branch, x = _selfmod_branch(seed, origin)                    # app.py -> v2
    _land_on_deploy(seed, "app.py", "v1-hotfix\n", "fix: same file")
    ep.record_approval(branch, x, ALEX)
    calls = []
    real_promote = ep.promote

    def counting_promote(b, **kw):
        calls.append(b)
        return real_promote(b, **kw)

    monkeypatch.setattr(ep, "promote", counting_promote)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    out = ep.promote_many([branch], approver=ALEX, skip_tests=True)
    assert out["ok"] is False
    ev = _events(tmp)
    refused = [e for e in ev if e["event"] == "refused" and e.get("branch") == branch]
    assert len(refused) == 1, [e["event"] for e in ev]
    assert [e for e in ev if e["event"] == "content_refusal"]
    assert calls == [branch], "judged exactly once"
    assert ep._content_refused(branch)
    # And if a fallback loop DID run (a red combined candidate), the memo
    # makes it skip the branch with a row saying so, instead of refusing again.
    out2 = ep.promote_many([branch], approver=ALEX, skip_tests=True)
    assert out2["ok"] is False
    ev2 = _events(tmp)
    assert len([e for e in ev2 if e["event"] == "refused" and e.get("branch") == branch]) == 1
    assert [e for e in ev2 if e["event"] == "content_refusal_skipped"]
    assert calls == [branch], "never re-run for a branch already refused on content"


def test_an_environmental_refusal_is_not_memoised(world):
    ep, *_ = world
    assert ep._content_refused("selfmod/nothing") is None
    ep._CONTENT_REFUSED["selfmod/x"] = "conflict"
    assert ep._content_refused("selfmod/x") == "conflict"
