"""Prod refuses to start on code nobody promoted.

WHAT THIS GUARDS AGAINST: a prod working tree checked out on an unmerged
``selfmod/*`` branch serves unreviewed code and ALSO misses whatever has
landed on the deploy branch since, and nothing says so.

The capability gate does not cover this: ``workspace_guard`` governs whether
Neo MAY edit its own code, not whether an edit SHIPS. Of the governance
checks, this is the one that alone prevents it.

A boot refusal that fires wrongly is worse than the problem, so three
softenings are as load-bearing as the refusal itself and each has a test:
prod-only, an explicit escape hatch, and **fail open** when the branch cannot
be determined (no git, detached HEAD, a container built from a tarball).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web import app as vapp  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in ("VULCAN_ENV", "ECHO_ALLOW_ANY_BRANCH", "NEO_ALLOW_ANY_BRANCH",
              "ECHO_DEPLOY_BRANCHES", "NEO_DEPLOY_BRANCHES"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture()
def _on_branch(monkeypatch):
    """Make the guard see a fixed branch name.

    These tests used to read the REAL checkout's HEAD, which made them pass in
    a normal clone and fail in a DETACHED one — and the promotion gate runs the
    suite in `git worktree add --detach` worktrees, so the gate failed its own
    branch. `--abbrev-ref HEAD` returns "HEAD" when detached, the
    guard then fails open (correctly), and every test expecting a refusal got
    a clean start instead. Pin the input; assert the logic.
    """
    import subprocess

    class _R:
        stdout = "selfmod/whatever-2026-09-15\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _R())
    return "selfmod/whatever-2026-09-15"


def test_no_enforcement_outside_prod(monkeypatch):
    """Staging and dev sit on feature branches all day by design."""
    monkeypatch.setenv("NEO_DEPLOY_BRANCHES", "definitely-not-this-branch")
    vapp._assert_promoted_code()  # must not raise


def test_prod_on_a_deploy_branch_starts(monkeypatch):
    monkeypatch.setenv("VULCAN_ENV", "prod")
    import subprocess
    branch = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
        cwd=vapp._REPO_DIR, capture_output=True, text=True,
    ).stdout.strip()
    monkeypatch.setenv("NEO_DEPLOY_BRANCHES", f"{branch},main")
    vapp._assert_promoted_code()


def test_prod_on_an_unpromoted_branch_refuses(monkeypatch, _on_branch):
    monkeypatch.setenv("VULCAN_ENV", "prod")
    monkeypatch.setenv("NEO_DEPLOY_BRANCHES", "some-other-branch")
    with pytest.raises(SystemExit) as e:
        vapp._assert_promoted_code()
    msg = str(e.value)
    assert "REFUSING TO START" in msg
    assert "not a deploy branch" in msg
    # the message must carry the fix, not just the complaint
    assert "git checkout" in msg and "merge --ff-only" in msg
    assert "NEO_ALLOW_ANY_BRANCH" in msg, "an operator needs the way out"


def test_escape_hatch_is_honoured(monkeypatch, _on_branch):
    """There will be a 3am where running an unpromoted branch is right. This
    makes it a deliberate, visible act rather than a silent default."""
    monkeypatch.setenv("VULCAN_ENV", "prod")
    monkeypatch.setenv("NEO_DEPLOY_BRANCHES", "some-other-branch")
    monkeypatch.setenv("NEO_ALLOW_ANY_BRANCH", "1")
    vapp._assert_promoted_code()


def test_fails_open_when_git_is_unreadable(monkeypatch):
    """A packaging change must never brick prod. Unknown != wrong."""
    monkeypatch.setenv("VULCAN_ENV", "prod")
    monkeypatch.setenv("NEO_DEPLOY_BRANCHES", "some-other-branch")
    monkeypatch.setattr(vapp, "_REPO_DIR", "/nonexistent-path-for-this-test")
    vapp._assert_promoted_code()


def test_fails_open_on_a_detached_head(monkeypatch):
    monkeypatch.setenv("VULCAN_ENV", "prod")
    monkeypatch.setenv("NEO_DEPLOY_BRANCHES", "some-other-branch")
    import subprocess

    class _R:
        stdout = "HEAD\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _R())
    vapp._assert_promoted_code()


def test_the_guard_runs_before_anything_else_in_create_app():
    """It has to be the first thing, or a half-built app on unpromoted code
    can still have started serving."""
    import inspect
    src = inspect.getsource(vapp.create_app)
    body = [ln.strip() for ln in src.splitlines()
            if ln.strip() and not ln.strip().startswith(("#", '"""', "def "))]
    assert body[0] == "_assert_promoted_code()", body[:3]


# --- the other two governance fixes ------------------------------------------

def test_commit_msg_hook_demands_an_authorizer_on_selfmod_branches():
    """Neo's commits credit the MODEL as co-author, so without this trailer
    "who asked for this?" is unanswerable from the repo."""
    hook = Path(__file__).resolve().parents[3] / "tools" / "githooks" / "commit-msg"
    assert hook.exists() and hook.stat().st_mode & 0o111, "hook must be executable"
    body = hook.read_text()
    assert "Authorized-By" in body
    assert "selfmod/*" in body, "scope must be narrow — not every commit"
    assert "symbolic-ref" in body, (
        "must resolve an UNBORN branch too; rev-parse --abbrev-ref returns "
        "'HEAD' there and the hook would silently skip"
    )


def test_hooks_are_versioned_not_per_clone():
    """.git/hooks is per-clone and invisible to review, which is exactly how a
    rule ends up existing only in prose."""
    installer = Path(__file__).resolve().parents[3] / "tools" / "install_git_hooks.sh"
    assert installer.exists()
    assert "core.hooksPath" in installer.read_text()


def test_selfmod_uses_a_worktree_not_a_checkout_in_the_live_tree():
    """The guard above refuses to START on an unpromoted branch. That is only
    safe if nothing ever switches the DEPLOYED tree's branch in the first
    place — otherwise the guard turns a self-modification into an outage that
    needs a human, which is what nearly happened.
    """
    root = Path(__file__).resolve().parents[3]
    helper = root / "tools" / "selfmod_worktree.sh"
    assert helper.exists() and helper.stat().st_mode & 0o111, (
        "the worktree helper must exist and be executable"
    )
    body = helper.read_text()
    assert "git worktree add" in body
    assert "origin/" in body, "cut from the REMOTE deploy branch, never a stale local one"
    assert "already exists" in body, "must refuse to reuse a selfmod branch"


# --- refusing is right; refusing FOREVER is an outage --------------------------
#
# Prod was left on a selfmod branch, something restarted
# neo-web, and this guard plus Restart=always produced a crash loop — 24
# restarts, the web UI 502ing throughout, clearable only by a human with an SSH
# session. The policy stands; the failure mode does not. After a few
# consecutive refusals the box starts anyway and says so at CRITICAL: a
# violation you can see beats a box you cannot reach.

@pytest.fixture()
def _refusal_state(monkeypatch, tmp_path, _on_branch):
    monkeypatch.setenv("ECHO_BOOT_REFUSAL_FILE", str(tmp_path / "refusals.json"))
    monkeypatch.setenv("VULCAN_ENV", "prod")
    monkeypatch.setenv("NEO_DEPLOY_BRANCHES", "deploy-only")
    return tmp_path / "refusals.json"


def test_the_first_refusals_still_refuse(_refusal_state):
    for _ in range(2):
        with pytest.raises(SystemExit):
            vapp._assert_promoted_code()


def test_it_starts_anyway_once_the_loop_is_obvious(_refusal_state, caplog):
    for _ in range(2):
        with pytest.raises(SystemExit):
            vapp._assert_promoted_code()
    with caplog.at_level("CRITICAL"):
        vapp._assert_promoted_code()   # third attempt: must NOT raise
    assert any("BRANCH GUARD OVERRIDDEN" in r.message for r in caplog.records), (
        "starting on unpromoted code has to be LOUD, never quiet"
    )


def test_a_clean_boot_clears_the_streak(_refusal_state, monkeypatch):
    """Otherwise an old streak pre-authorises a future, unrelated refusal."""
    for _ in range(2):
        with pytest.raises(SystemExit):
            vapp._assert_promoted_code()
    assert _refusal_state.exists()

    import subprocess
    branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                            cwd=vapp._REPO_DIR, capture_output=True,
                            text=True).stdout.strip()
    monkeypatch.setenv("NEO_DEPLOY_BRANCHES", f"{branch},main")
    vapp._assert_promoted_code()
    assert not _refusal_state.exists()

    monkeypatch.setenv("NEO_DEPLOY_BRANCHES", "deploy-only")
    with pytest.raises(SystemExit):
        vapp._assert_promoted_code()   # counting starts from zero again


def test_a_stale_streak_does_not_count(_refusal_state, monkeypatch):
    monkeypatch.setenv("ECHO_BOOT_REFUSAL_WINDOW_SECS", "0")
    import importlib
    importlib.reload(vapp)
    monkeypatch.setattr(vapp, "_BOOT_REFUSAL_WINDOW_SECS", 0)
    for _ in range(4):
        with pytest.raises(SystemExit):
            vapp._assert_promoted_code()


def test_an_unwritable_counter_stays_strict(_refusal_state, monkeypatch):
    """The counter must never become a bypass: if it can't be recorded, the
    guard keeps refusing rather than assuming it has refused enough."""
    monkeypatch.setenv("ECHO_BOOT_REFUSAL_FILE", "/proc/cannot/write/here.json")
    for _ in range(5):
        with pytest.raises(SystemExit):
            vapp._assert_promoted_code()


def test_switching_branches_restarts_the_count(_refusal_state, monkeypatch):
    """A streak belongs to ONE branch — a different wrong branch is a
    different fault and gets its own budget."""
    import json
    with pytest.raises(SystemExit):
        vapp._assert_promoted_code()
    data = json.loads(_refusal_state.read_text())
    data["branch"] = "some/other-branch"
    _refusal_state.write_text(json.dumps(data))
    with pytest.raises(SystemExit):
        vapp._assert_promoted_code()
    assert json.loads(_refusal_state.read_text())["count"] == 1
