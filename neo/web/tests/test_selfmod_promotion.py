"""Neo ships its own fixes: super-admin approved, gated, self-rolling-back.

Neo needs a safe way to update itself, gated on a super admin's approval,
without damaging the git history. Before this, the
capability gate (workspace_guard) decided whether Neo MAY edit itself, the
worktree helper kept the edit out of the deployed tree, and the boot guard
refused to start on unpromoted code — but SHIPPING was a human typing four
git commands. So fixes either waited on a person or sat on disk uncommitted.

Every test below runs against a REAL throwaway git repo, because the whole
point is the git behaviour: what gets refused, what fast-forwards, and what a
rollback actually moves. The gates are worth more than the happy path, so
most of these assert a refusal.
"""
from __future__ import annotations

import importlib
import importlib.util
import contextlib
import json
import re
import sqlite3
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools"))

_OWN_NEO_PROMOTE = Path(__file__).resolve().parents[3] / "tools" / "neo_promote.py"


def _own_neo_promote(reload: bool = True):
    """tools/neo_promote.py from THIS tree, by path.

    A bare ``import neo_promote`` takes whatever is already in sys.modules or
    first on sys.path. Another test file, an inherited PYTHONPATH or a turn's
    cwd could put the DEPLOYED tree's copy there, and ``importlib.reload``
    then re-executes that file: the candidate's tests measured the deployed
    engine, whose REPO is the deployed tree. Here the module is always this
    tree's file. ``reload`` re-runs it so env-derived constants (REPO, the
    deploy branch) pick up the test's monkeypatched env; the module object
    is kept when it is already ours, so earlier references stay valid."""
    mod = sys.modules.get("neo_promote")
    if mod is not None and Path(getattr(mod, "__file__", "") or "").resolve() == _OWN_NEO_PROMOTE:
        return importlib.reload(mod) if reload else mod
    spec = importlib.util.spec_from_file_location("neo_promote", _OWN_NEO_PROMOTE)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["neo_promote"] = mod
    spec.loader.exec_module(mod)
    return mod


ALEX = "alex@example.com"
OTHER = "quinn@example.com"

TRAILER = "\n\nAuthorized-By: alex@example.com\n"


def _run(*args, cwd, check=True):
    r = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True)
    if check and r.returncode != 0:
        raise AssertionError(f"{' '.join(args)}: {r.stderr or r.stdout}")
    return r.stdout.strip()


def _commit(repo, name, body, msg, trailer=TRAILER):
    (repo / name).write_text(body)
    _run("git", "add", "-A", cwd=repo)
    _run("git", "commit", "-q", "-m", msg + trailer, cwd=repo)
    return _run("git", "rev-parse", "HEAD", cwd=repo)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """An 'origin' plus a 'deployed' clone, both real repos."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _run("git", "init", "-q", "--bare", "--initial-branch=main", cwd=origin)

    seed = tmp_path / "seed"
    seed.mkdir()
    _run("git", "init", "-q", "--initial-branch=deploy", cwd=seed)
    _run("git", "config", "user.email", "t@t.t", cwd=seed)
    _run("git", "config", "user.name", "t", cwd=seed)
    _commit(seed, "app.py", "v1\n", "seed")
    _run("git", "remote", "add", "origin", str(origin), cwd=seed)
    _run("git", "push", "-q", "-u", "origin", "deploy", cwd=seed)

    deployed = tmp_path / "deployed"
    _run("git", "clone", "-q", str(origin), str(deployed), cwd=tmp_path)
    _run("git", "config", "user.email", "t@t.t", cwd=deployed)
    _run("git", "config", "user.name", "t", cwd=deployed)
    _run("git", "checkout", "-q", "deploy", cwd=deployed)

    monkeypatch.setenv("NEO_HOME", str(deployed))
    monkeypatch.setenv("ECHO_DEPLOY_BRANCH", "deploy")
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "promote.db"))
    monkeypatch.setenv("ECHO_PROMOTE_LOG", str(tmp_path / "promotions.jsonl"))
    # The catch-up worktree is <NEO_PROMOTE_TMP>/echo-promote-catchup-<sha>,
    # /tmp by default, and these repos can get the same sha in two runs at
    # once: each test has its own folder. NEO_ is the name read first.
    promote_tmp = tmp_path / "promote-tmp"
    promote_tmp.mkdir()
    monkeypatch.setenv("NEO_PROMOTE_TMP", str(promote_tmp))

    neo_promote = _own_neo_promote()
    # Role check + service control + health are the three things that touch
    # the world; each test says what they should do.
    monkeypatch.setattr(neo_promote, "_is_super_admin",
                        lambda e: e == ALEX)
    # AND THE HEALTH PROBE IS STUBBED HERE, FOR EVERY TEST. `_healthy()` is a
    # real urllib call to the LIVE box's /healthz. Any test that reached the
    # restart path without stubbing it was therefore asserting, silently, that
    # prod was up and answering within 20s — so it failed whenever the box was
    # loaded, slow or mid-restart, and the branch under test got the blame.
    # That is exactly what happened: the promotion gate refused
    # an innocent browser-window branch because this file's one unstubbed test
    # probed a box that was busy running the gate's own two suites. A test with
    # something to say about health overrides this.
    monkeypatch.setattr(neo_promote, "_healthy",
                        lambda timeout=None: (True, '{"ok":true}'))
    return neo_promote, origin, seed, deployed, tmp_path


def _selfmod_branch(seed, origin, name="selfmod/fix-2026-09-09", trailer=TRAILER):
    _run("git", "checkout", "-q", "-b", name, "deploy", cwd=seed)
    sha = _commit(seed, "app.py", "v2\n", "fix: a thing", trailer=trailer)
    _run("git", "push", "-q", "origin", name, cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)
    return name, sha


# --- who may approve ----------------------------------------------------------

def test_only_a_super_admin_can_approve(world):
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    with pytest.raises(ep.PromotionRefused, match="not a super admin"):
        ep.record_approval(branch, sha, OTHER)
    assert ep.record_approval(branch, sha, ALEX) > 0


def test_promotion_without_an_approval_is_refused(world):
    ep, origin, seed, deployed, _ = world
    branch, _sha = _selfmod_branch(seed, origin)
    with pytest.raises(ep.PromotionRefused, match="no super-admin approval"):
        ep.promote(branch, skip_tests=True)


def test_approval_is_pinned_to_an_exact_commit(world):
    """A branch that moved after approval must not ride in on the old yes."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)

    _run("git", "checkout", "-q", branch, cwd=seed)
    _commit(seed, "app.py", "v3-unreviewed\n", "fix: more, unapproved")
    _run("git", "push", "-q", "origin", branch, cwd=seed)

    with pytest.raises(ep.PromotionRefused, match="no super-admin approval"):
        ep.promote(branch, skip_tests=True)


# --- provenance ---------------------------------------------------------------

def test_only_selfmod_branches_go_through_this_path(world):
    ep, origin, seed, deployed, _ = world
    _run("git", "checkout", "-q", "-b", "feat/human-work", "deploy", cwd=seed)
    _commit(seed, "app.py", "v9\n", "feat: human work")
    _run("git", "push", "-q", "origin", "feat/human-work", cwd=seed)
    with pytest.raises(ep.PromotionRefused, match="not a selfmod/"):
        ep.promote("feat/human-work", skip_tests=True)


def test_a_commit_with_no_authorizer_is_refused(world):
    """Neo's commits credit the MODEL as co-author, so without this trailer
    'who asked for this?' is unanswerable from the repo."""
    ep, origin, seed, deployed, _ = world
    branch, _ = _selfmod_branch(seed, origin, name="selfmod/anon-2026-09-09",
                                trailer="\n")
    with pytest.raises(ep.PromotionRefused, match="who asked for them"):
        ep.promote(branch, skip_tests=True)


def test_a_diverged_deploy_branch_is_refused_not_forced(world):
    """The shape: work cut from a branch that then moved. Refuse
    and say how to fix it — never rebase or force on someone's behalf."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)

    _run("git", "checkout", "-q", "deploy", cwd=seed)
    _commit(seed, "other.py", "meanwhile\n", "fix: landed first")
    _run("git", "push", "-q", "origin", "deploy", cwd=seed)

    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote(branch, skip_tests=True)
    msg = str(e.value)
    assert "not a fast-forward" in msg
    assert "merge origin/deploy" in msg, "the refusal must carry the fix"
    assert "force" in msg.lower()


def test_nothing_to_promote_is_refused(world):
    ep, origin, seed, deployed, _ = world
    _run("git", "push", "-q", "origin", "deploy:refs/heads/selfmod/empty-2026-09-09",
         cwd=seed)
    with pytest.raises(ep.PromotionRefused, match="nothing the deploy branch lacks"):
        ep.promote("selfmod/empty-2026-09-09", skip_tests=True)


# --- the happy path, and what it leaves behind --------------------------------

def test_promotion_fast_forwards_restarts_and_records(world, monkeypatch):
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)

    restarts = []
    monkeypatch.setattr(ep, "_restart", lambda: restarts.append(1))
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))

    out = ep.promote(branch, approver=ALEX, skip_tests=True)
    assert out["ok"] and out["sha"] == sha
    assert restarts == [1]
    # deployed tree is ON the deploy branch at the new commit — which is also
    # what stops the boot guard from refusing the next restart.
    assert _run("git", "rev-parse", "--abbrev-ref", "HEAD", cwd=deployed) == "deploy"
    assert _run("git", "rev-parse", "HEAD", cwd=deployed) == sha
    assert (deployed / "app.py").read_text() == "v2\n"

    conn = ep._conn()
    row = conn.execute("SELECT status, approver, prev_deploy_sha FROM"
                       " selfmod_promotions ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert row[0] == "promoted" and row[1] == ALEX and row[2]

    events = [json.loads(l)["event"]
              for l in (tmp / "promotions.jsonl").read_text().splitlines()]
    assert "promoted" in events and "approved" in events


def test_untracked_live_data_survives_promotion(world, monkeypatch):
    """storage.db and the web data dir are deliberately untracked; a promotion must
    not be the thing that eats them."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    (deployed / "storage.db").write_text("live rows")
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, "ok"))

    ep.promote(branch, skip_tests=True)
    assert (deployed / "storage.db").read_text() == "live rows"


# --- the part that matters when it goes wrong ---------------------------------

def test_an_unhealthy_promotion_rolls_itself_back(world, monkeypatch):
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    before = _run("git", "rev-parse", "deploy", cwd=deployed)

    restarts = []
    monkeypatch.setattr(ep, "_restart", lambda: restarts.append(1))
    # Healthy on the pre-flight, unhealthy after the promote restart, healthy
    # again after the rollback.
    healths = iter([(True, '{"ok":true}'),
                    (False, "loop_stalled_secs=999"),
                    (True, '{"ok":true}')])
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: next(healths))

    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote(branch, skip_tests=True)
    assert "ROLLED BACK" in str(e.value)

    assert _run("git", "rev-parse", "HEAD", cwd=deployed) == before, (
        "the deployed tree must be back on the pre-promotion commit"
    )
    assert (deployed / "app.py").read_text() == "v1\n"
    assert len(restarts) == 2, "restart to promote, restart to recover"

    conn = ep._conn()
    row = conn.execute("SELECT status, detail FROM selfmod_promotions"
                       " ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert row[0] == "rolled_back"
    assert "recovered=True" in row[1]


def test_a_rollback_that_does_not_recover_says_so_loudly(world, monkeypatch):
    """Silence here would be the worst case: prod down, nobody told."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    healths = iter([(True, "ok"), (False, "dead"), (False, "still dead")])
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: next(healths))

    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote(branch, skip_tests=True)
    assert "ROLLBACK DID NOT RECOVER" in str(e.value)
    assert "a human is needed" in str(e.value)


# --- the probe itself ---------------------------------------------------------

def test_promotion_refuses_when_the_box_is_already_unhealthy(world, monkeypatch):
    """Don't ship onto a sick box: the pre-merge commit is also the rollback
    target, so promoting there can only confuse which change did what."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    restarts = []
    monkeypatch.setattr(ep, "_restart", lambda: restarts.append(1))
    monkeypatch.setattr(ep, "_healthy",
                        lambda timeout=None: (False, "db_ok=false"))

    with pytest.raises(ep.PromotionRefused, match="BEFORE promoting"):
        ep.promote(branch, skip_tests=True)
    assert restarts == [], "nothing should have been restarted"
    assert _run("git", "rev-parse", "HEAD", cwd=deployed) != sha, (
        "and nothing should have been merged"
    )


def test_the_health_url_comes_from_the_service_not_a_guess(monkeypatch):
    """A hardcoded port is how a safety net becomes the outage: prod binds
    VULCAN_PORT=8443, and a probe aimed at 5000 would report every healthy
    promotion as unhealthy and roll it back."""
    neo_promote = _own_neo_promote(reload=False)
    monkeypatch.setenv("ECHO_HEALTH_URL", "http://127.0.0.1:9999/healthz")
    assert neo_promote._health_url() == "http://127.0.0.1:9999/healthz"

    monkeypatch.delenv("ECHO_HEALTH_URL")
    monkeypatch.setattr(neo_promote.subprocess, "run",
                        lambda *a, **k: type("R", (), {
                            "stdout": "Environment=VULCAN_HOST=127.0.0.1 "
                                      "VULCAN_PORT=8443 VULCAN_ENV=prod\n"})())
    assert neo_promote._health_url() == "http://127.0.0.1:8443/healthz"
    src = (Path(__file__).resolve().parents[3] / "tools" / "neo_promote.py").read_text()
    assert ":5000/healthz" not in src, "the wrong hardcoded default is gone"


def test_a_failed_restart_is_refused_and_rolled_back_not_shipped(world, monkeypatch):
    """A restart that could not happen must never be settled as shipped: the
    POST-restart probe would read the old process still running and call it
    healthy, so it must not run. And because the deploy branch has ALREADY
    moved by then, the refusal must roll it back — re-raising left prod
    half-shipped on (two units on the new code, neo-web refused by
    sudo and still on the old, the deploy branch on the new)."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    before = _run("git", "rev-parse", "deploy", cwd=deployed)

    probes = []

    def _probe(timeout=None):
        probes.append(timeout)
        return True, '{"ok":true}'
    monkeypatch.setattr(ep, "_healthy", _probe)

    calls = []

    def _restart():
        calls.append(ep._RESTART_LENIENT)  # read before _restart would consume it
        if len(calls) == 1:
            raise ep.PromotionRefused("could not restart neo-web: no sudo")
    monkeypatch.setattr(ep, "_restart", _restart)
    with pytest.raises(ep.PromotionRefused, match="could not restart") as e:
        ep.promote(branch, skip_tests=True)
    assert "ROLLED BACK" in str(e.value)
    assert _run("git", "rev-parse", "HEAD", cwd=deployed) == before, (
        "the deploy branch must be back on the pre-promotion commit")
    assert calls == [False, True], "forward restart strict, rollback lenient"
    assert len(probes) == 2, (
        f"pre-flight + post-ROLLBACK only, saw {len(probes)} — the post-restart "
        "probe after a refusal would read the old process as 'shipped'")
    conn = ep._conn()
    row = conn.execute("SELECT status FROM selfmod_promotions"
                       " ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert row[0] == "rolled_back"


def _fake_systemctl(monkeypatch, ep, refuse: set[str], log: list):
    """subprocess.run stand-in: every unit exists and comes back active,
    except a `sudo systemctl restart` of a unit in ``refuse``."""
    real = subprocess.run

    def run(args, *a, **kw):
        if args[:2] == ["systemctl", "cat"]:
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:4] == ["sudo", "-n", "systemctl", "restart"]:
            log.append(args[4])
            if args[4] in refuse:
                return subprocess.CompletedProcess(
                    args, 1, "", "sudo: a password is required")
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(args, 0, "active\n", "")
        return real(args, *a, **kw)
    monkeypatch.setattr(ep.subprocess, "run", run)
    monkeypatch.setattr(ep, "_my_host_unit", lambda: None)
    monkeypatch.setattr(ep, "_audit", lambda *a, **k: None)


def test_restart_tracks_the_units_it_reached_and_strict_mode_stops(monkeypatch):
    ep = _own_neo_promote(reload=False)
    log = []
    _fake_systemctl(monkeypatch, ep, {"neo-sessions"}, log)
    why = ep._restart_or_refusal(["neo-web", "neo-sessions", "neo-slack"])
    assert why and "could not restart neo-sessions" in why
    assert "password is required" in why
    assert ep._RESTART_TOUCHED == ["neo-web", "neo-sessions"], (
        "neo-slack was never reached, so it never left the old code")
    assert log == ["neo-web", "neo-sessions"]


def test_rollback_restart_presses_on_past_a_unit_that_refuses_again(monkeypatch):
    """The refusal that triggered the rollback will usually hit again on the
    way back. It must not strand the units after it on the bad code."""
    ep = _own_neo_promote(reload=False)
    log = []
    _fake_systemctl(monkeypatch, ep, {"neo-web"}, log)
    errs = ep._rollback_restart(["neo-web", "neo-sessions", "neo-slack"])
    assert log == ["neo-web", "neo-sessions", "neo-slack"]
    assert len(errs) == 1 and "neo-web" in errs[0]
    assert ep._RESTART_LENIENT is False, "lenient mode is consumed, never sticky"
    # And the next strict call is strict again.
    assert ep._restart_or_refusal(["neo-web"])


# --- the test gate itself -----------------------------------------------------

def test_the_gate_compares_against_the_deploy_branch_rather_than_a_list():
    """A hardcoded 'known failures' list rots into 'ignore the red'. The gate
    must MEASURE the baseline at the deploy commit instead."""
    src = (Path(__file__).resolve().parents[3] / "tools" / "neo_promote.py").read_text()
    body = src[src.index("def _check_tests("):]
    body = body[:body.index("\ndef ")]
    assert "_failures_at" in body
    assert "DEPLOY_BRANCH" in body
    assert "cand - base" in body, "refuse on NEW failures, not on any failure"


def test_the_engine_never_force_pushes_or_rewrites_history():
    """The failure mode this whole tool exists to avoid is shredding git."""
    src = (Path(__file__).resolve().parents[3] / "tools" / "neo_promote.py").read_text()
    code = "\n".join(l for l in src.splitlines()
                     if not l.lstrip().startswith("#"))
    code = code[code.index("def _git("):]   # skip the module docstring
    for forbidden in ('"rebase"', '"filter-branch"', '"reflog"', '"gc"', '"-f"'):
        assert forbidden not in code, f"engine must not use git {forbidden}"
    # ONE push is allowed and required: publishing the deploy branch after a
    # health-verified promotion. Merging locally and never pushing is what left
    # origin 15 commits behind prod. It must be a plain fast-forward of the
    # deploy branch — never a force, never another ref.
    # A second push exists: the catch-up merge publishes the
    # CANDIDATE branch (a fast-forward of it — the merge commit's parent is
    # its old head). Still never the deploy branch by any other route, still
    # never a force.
    # The fourth: finish_pending re-publishes the deploy branch
    # after the engine died mid-restart — the SAME plain fast-forward the
    # healthy path makes, from the recovery pass that completes it.
    # The fifth: the combined batch's healthy path publishes the
    # deploy branch once for all its branches — again the identical plain
    # fast-forward, after the batch's single health verdict.
    # The sixth and seventh: a batch's COMBINED candidate is
    # published as selfmod/batch-<id> for the GitHub gate's duration (a
    # plain push of a throwaway ref — never the deploy branch, never a
    # force) and deleted after, whatever the verdict. Without it the gate
    # waited on statuses for a sha GitHub never had.
    # The eighth: the --no-restart exit publishes the deploy
    # branch too — the merge landed on it either way, and an origin that lags
    # the box refuses every later branch as "not a fast-forward".
    # The ninth: the combined batch's --no-restart exit, for
    # the same reason — batch mode used to ignore the flag altogether.
    pushes = [l for l in code.splitlines() if '"push"' in l]
    assert len(pushes) == 9, f"exactly nine push sites, found {len(pushes)}"
    assert sum("DEPLOY_BRANCH" in l for l in pushes) == 5, (
        "five deploy-branch publishes: the healthy single path, its "
        "--no-restart exit, the healthy combined-batch path, its --no-restart "
        "exit, and finish_pending")
    assert sum("refs/heads/{branch}" in l and "--delete" not in l for l in pushes) == 1, \
        "one candidate catch-up push"
    # The third: retiring the PROMOTED candidate on origin (never the deploy
    # branch); the seventh: removing the batch's gate artefact. Neither may
    # name the deploy branch.
    retire = [l for l in pushes if "--delete" in l]
    assert len(retire) == 2 and all("DEPLOY" not in l for l in retire)
    assert sum("refs/heads/{branch}" in l for l in retire) == 1
    assert sum("refs/heads/{ref}" in l for l in retire) == 1
    assert sum("refs/heads/{ref}" in l and "--delete" not in l for l in pushes) == 1, \
        "one batch-candidate publish"
    for l in pushes:
        assert "--force" not in l and "+" not in l
    # --force is legitimate on exactly one thing: removing the throwaway
    # worktree the test gate measures in. Anywhere else it is the failure
    # mode this tool exists to prevent, so pin the call rather than the flag.
    for line in code.splitlines():
        if '"--force"' in line:
            assert '"worktree"' in line or '"remove"' in line, (
                f"--force outside worktree cleanup: {line.strip()}")
    # reset --hard IS used, but only to a sha recorded seconds earlier on a
    # local branch, and only on the rollback paths — the single promotion's
    # and the combined batch's (which resets to the PRE-BATCH head).
    assert code.count('"reset", "--hard"') == 2


def test_role_gate_on_the_routes_is_the_same_one_as_editing_echo():
    """"Who may change Neo" and "who may ship it" must not drift apart."""
    src = (Path(__file__).resolve().parents[3] / "neo" / "web" / "routes"
           / "selfmod.py").read_text()
    assert "_is_super_admin" in src
    assert "super_admin_required" in src
    assert "role_check_failed" in src, "an unreadable role must fail CLOSED"
    eng = (Path(__file__).resolve().parents[3] / "tools" / "neo_promote.py").read_text()
    assert "workspace_guard.requester_is_super_admin" in eng


def test_routes_are_registered():
    import neo.web.routes.selfmod as sm
    paths = {(r.path, tuple(sorted(r.methods))) for r in sm.router.routes
             if hasattr(r, "methods")}
    assert ("/api/selfmod/pending", ("GET",)) in paths
    assert ("/api/selfmod/promote", ("POST",)) in paths
    assert ("/api/selfmod/history", ("GET",)) in paths
    src = (Path(__file__).resolve().parents[3] / "neo" / "web" / "app.py").read_text()
    assert "register_selfmod_router(app)" in src


def test_a_wrong_user_auth_failure_is_diagnosed_not_parroted(world, monkeypatch):
    """Running the promotion as the wrong user gets GitHub's
    "Repository not found", which reads like a deleted repo and is actually an
    unrecognised SSH key: the checkout belongs to a service account whose
    ~/.ssh holds the deploy key. Parroting git's wording sends you to the
    wrong problem."""
    ep, origin, seed, deployed, _ = world
    real = ep.subprocess.run

    def _fake(args, **kw):
        if args[:2] == ["git", "fetch"]:
            class _R:
                returncode = 128
                stdout = ""
                stderr = ("ERROR: Repository not found.\n"
                          "fatal: Could not read from remote repository.")
            return _R()
        return real(args, **kw)

    monkeypatch.setattr(ep.subprocess, "run", _fake)
    monkeypatch.setattr(ep, "_is_super_admin", lambda e: True)
    import getpass
    monkeypatch.setattr(getpass, "getuser", lambda: "root")

    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote("selfmod/whatever-2026-09-10", skip_tests=True)
    msg = str(e.value)
    assert "auth failure" in msg
    assert "runuser -u" in msg and "</dev/null" in msg, "the refusal must carry the fix"
    assert "deploy key" in msg


# --- the function every other test stubbed -------------------------------------

def test_the_real_role_check_runs_against_a_real_store(tmp_path, monkeypatch):
    """Execute _is_super_admin FOR REAL.

    Every other test here monkeypatches it, which is exactly how
    ``storage.Storage()`` — a class that does not exist; it is ``Store``, and
    it takes a db path — survived to prod. The approval could never be
    recorded, so the promotion refused for "no approval on record": the gate
    was right and the door to it was broken. A stub is not a test of the thing
    it stands in for.
    """
    import importlib
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "roles.db"))
    neo_promote = _own_neo_promote()

    from neo.core import storage
    st = storage.Store(tmp_path / "roles.db")
    st.upsert_user(ALEX, name="Alex")
    st.set_user_role(ALEX, "super_admin")
    st.upsert_user(OTHER, name="Quinn")
    st.set_user_role(OTHER, "member")

    assert neo_promote._is_super_admin(ALEX) is True
    assert neo_promote._is_super_admin(OTHER) is False
    assert neo_promote._is_super_admin("stranger@example.net") is False, (
        "unknown email must fail CLOSED"
    )


def test_recording_an_approval_works_end_to_end(tmp_path, monkeypatch):
    """The path Alex actually ran: --record-approval against a real store."""
    import importlib
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "appr.db"))
    neo_promote = _own_neo_promote()
    from neo.core import storage
    st = storage.Store(tmp_path / "appr.db")
    st.upsert_user(ALEX, name="Alex")
    st.set_user_role(ALEX, "super_admin")

    rid = neo_promote.record_approval("selfmod/x-2026-09-10", "abc123", ALEX)
    assert rid > 0
    got = neo_promote._pending_approval("selfmod/x-2026-09-10", "abc123")
    assert got and got["approver"] == ALEX

    with pytest.raises(neo_promote.PromotionRefused, match="not a super admin"):
        neo_promote.record_approval("selfmod/x-2026-09-10", "abc123", OTHER)


def test_recover_mode_promotes_a_box_that_is_already_down(world, monkeypatch):
    """The pre-flight refuses to ship onto an unhealthy box — correct, except
    when the box is unhealthy BECAUSE of its branch, where this promotion is
    the only fix, so the safety check must not block the remedy when the
    server is already unhealthy."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    restarts = []
    monkeypatch.setattr(ep, "_restart", lambda: restarts.append(1))
    # Dead before, healthy after the promotion restart.
    healths = iter([(False, "connection refused"), (True, '{"ok":true}')])
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: next(healths))

    out = ep.promote(branch, skip_tests=True, recover=True)
    assert out["ok"] and restarts == [1]
    assert _run("git", "rev-parse", "HEAD", cwd=deployed) == sha


def test_recover_is_opt_in_not_the_default(world, monkeypatch):
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (False, "down"))
    with pytest.raises(ep.PromotionRefused, match="BEFORE promoting"):
        ep.promote(branch, skip_tests=True)


def test_the_test_gate_disarms_outbound_sends():
    """The promoter runs ON prod, where VULCAN_ENV=prod — the one value that
    lets env_guard.assert_can_send() through. Inheriting that would let the
    suite mail real people, and tests must never send real mail. Until
    this, every promotion needed --skip-tests, which made the most valuable
    gate the one never used."""
    src = (Path(__file__).resolve().parents[3] / "tools" / "neo_promote.py").read_text()
    fn = src[src.index("def _failures_at("):]
    fn = fn[:fn.index("\ndef ")]
    assert 'env["VULCAN_ENV"] = "test"' in fn
    assert "env=env" in fn, "the child must actually receive the cleaned env"


def test_a_successful_promotion_publishes_the_deploy_branch(world, monkeypatch):
    """Otherwise origin drifts behind the running box once per promotion —
    which is a state that can end in a crash loop."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, "ok"))

    out = ep.promote(branch, skip_tests=True)
    assert out["pushed"] is True
    assert _run("git", "rev-parse", "deploy", cwd=origin) == sha, (
        "origin's deploy branch must match what prod is serving"
    )


def test_a_failed_push_does_not_undo_a_healthy_promotion(world, monkeypatch):
    """Prod is healthy on the new code; publishing is bookkeeping. It must be
    loud, not fatal."""
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, "ok"))
    real_git = ep._git

    def _no_push(*args, **kw):
        if args and args[0] == "push":
            raise ep.PromotionRefused("remote rejected")
        return real_git(*args, **kw)

    monkeypatch.setattr(ep, "_git", _no_push)
    out = ep.promote(branch, skip_tests=True)
    assert out["ok"] is True and out["pushed"] is False
    events = (tmp / "promotions.jsonl").read_text()
    assert "push_failed" in events, "a silent miss rebuilds the drift"


# --- the gate has to TELL somebody ---------------------------------------------
#
# A waiting approval must alert the super admin. The gate refused correctly and then said
# nothing to the one person who could clear it — and its own refusal text
# claimed "Approve it in the app (Neo posts the card)" while no card was ever
# posted and no notification existed. A gate nobody is told about is
# indistinguishable from a system that has quietly stopped working.

@pytest.fixture()
def _notified(monkeypatch):
    from neo.core import notify_user
    calls = []

    def _fake(store, *, to_email, branch, sha, commits, base_url):
        calls.append({"to": to_email, "branch": branch, "commits": commits})
        return "slack"

    monkeypatch.setattr(notify_user, "notify_promotion_waiting", _fake)
    return calls


def test_a_missing_approval_asks_a_super_admin(world, monkeypatch, _notified):
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX])
    branch, _sha = _selfmod_branch(seed, origin)

    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote(branch, skip_tests=True)
    assert len(_notified) == 1
    assert _notified[0]["to"] == ALEX
    assert _notified[0]["commits"], "the ask must say WHAT is waiting"
    assert f"Asked {ALEX} to approve" in str(e.value)


def test_the_ask_fires_once_per_commit_not_once_per_attempt(world, monkeypatch,
                                                            _notified):
    """A cron or a retrying caller must not turn the gate into a storm."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX])
    branch, _sha = _selfmod_branch(seed, origin)
    for _ in range(3):
        with pytest.raises(ep.PromotionRefused):
            ep.promote(branch, skip_tests=True)
    assert len(_notified) == 1


def test_every_super_admin_is_asked_not_just_the_first_reachable(world,
                                                                monkeypatch,
                                                                _notified):
    """The ask used to break out of the loop on the first success, so a second
    approver never learned anything was waiting. With more
    than one super admin that silence reads exactly like an empty queue."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX, OTHER])
    branch, _sha = _selfmod_branch(seed, origin)
    with pytest.raises(ep.PromotionRefused):
        ep.promote(branch, skip_tests=True)
    assert sorted(c["to"] for c in _notified) == sorted([ALEX, OTHER])


# --- and the far side: an approved change that actually SHIPPED ----------------
#
# Every super admin is notified of every approved change that ships. Approval
# alone tells one person a change is waiting, and landing it tells nobody. With two approvers, one could ship a change the
# other only ever finds in a jsonl.

@pytest.fixture()
def _shipped(monkeypatch):
    from neo.core import notify_user
    calls = []

    def _fake(store, *, to_email, branch, sha, commits, approver, base_url,
              rolled_back=False, detail=""):
        calls.append({"to": to_email, "branch": branch, "sha": sha,
                      "commits": commits, "approver": approver,
                      "rolled_back": rolled_back, "detail": detail})
        return "slack"

    monkeypatch.setattr(notify_user, "notify_promotion_shipped", _fake)
    return calls


def test_a_shipped_change_notifies_every_super_admin(world, monkeypatch, _shipped):
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX, OTHER])
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, "ok"))

    assert ep.promote(branch, skip_tests=True)["ok"] is True
    assert sorted(c["to"] for c in _shipped) == sorted([ALEX, OTHER])
    one = _shipped[0]
    assert one["approver"] == ALEX, "the notice names who approved it"
    assert one["rolled_back"] is False
    assert one["commits"], "a sha alone says nothing in a DM"


def test_a_rollback_notifies_every_super_admin_too(world, monkeypatch, _shipped):
    """The quietest outcome is the one most worth hearing about."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX, OTHER])
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    healths = iter([(True, "ok"), (False, "loop_stalled_secs=999"), (True, "ok")])
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: next(healths))

    with pytest.raises(ep.PromotionRefused, match="ROLLED BACK"):
        ep.promote(branch, skip_tests=True)
    assert sorted(c["to"] for c in _shipped) == sorted([ALEX, OTHER])
    assert all(c["rolled_back"] is True for c in _shipped)
    assert "reset to" in _shipped[0]["detail"]


def test_a_failing_notification_never_fails_the_promotion(world, monkeypatch):
    """A DM outage must not turn a healthy ship into a refusal."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX])
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, "ok"))
    from neo.core import notify_user

    def _boom(*a, **k):
        raise RuntimeError("slack is down")

    monkeypatch.setattr(notify_user, "notify_promotion_shipped", _boom)
    assert ep.promote(branch, skip_tests=True)["ok"] is True


def test_an_unreachable_admin_is_stated_not_swallowed(world, monkeypatch):
    """"Nobody could be told" is the worst case and must be the loudest."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "_super_admins", lambda: [])
    branch, _sha = _selfmod_branch(seed, origin)
    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote(branch, skip_tests=True)
    assert "NOBODY COULD BE NOTIFIED" in str(e.value)


def test_an_ask_is_never_mistaken_for_an_approval(world, monkeypatch, _notified):
    """The ask is recorded in the SAME table as approvals. If 'asked' counted,
    merely notifying someone would authorise the ship."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX])
    branch, sha = _selfmod_branch(seed, origin)
    with pytest.raises(ep.PromotionRefused):
        ep.promote(branch, skip_tests=True)

    conn = ep._conn()
    row = conn.execute("SELECT status FROM selfmod_promotions WHERE sha = ?",
                       (sha,)).fetchone()
    conn.close()
    assert row[0] == "asked"
    assert ep._pending_approval(branch, sha) is None, (
        "an 'asked' row must not satisfy the approval gate"
    )
    with pytest.raises(ep.PromotionRefused, match="no super-admin approval"):
        ep.promote(branch, skip_tests=True)


def test_the_refusal_no_longer_promises_a_card_nobody_posts():
    src = (Path(__file__).resolve().parents[3] / "tools" / "neo_promote.py").read_text()
    assert "Neo posts the card" not in src, (
        "the old text promised a notification that did not exist"
    )


def test_the_gate_parses_real_test_ids_not_a_sentinel(monkeypatch, tmp_path):
    """The gate compared sets of the literal word "FAILED".

    `ln.split(" ")[0].removeprefix("FAILED ")` takes the token "FAILED" and
    then strips nothing, so every failing test collapsed to one string. Every
    run reported "no new failures (baseline 1, candidate 1)" — which was
    {"FAILED"} vs {"FAILED"} — and a branch that broke fifty tests would have
    passed.
    """
    import importlib
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    neo_promote = _own_neo_promote()

    out = (
        "FAILED neo/web/tests/test_a.py::test_one - AssertionError: nope\n"
        "FAILED neo/web/tests/test_a.py::test_two\n"
        "ERROR neo/web/tests/test_b.py - ImportError: no module named x\n"
        "17 failed, 300 passed in 60s\n"
    )

    class _R:
        stdout = out
        stderr = ""

    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    monkeypatch.setattr(neo_promote.subprocess, "run", lambda *a, **k: _R())
    got = neo_promote._failures_at("deadbeef", "probe")

    assert got == {
        "neo/web/tests/test_a.py::test_one",
        "neo/web/tests/test_a.py::test_two",
        "neo/web/tests/test_b.py",
    }, got
    assert "FAILED" not in got and "ERROR" not in got, (
        "the sentinel bug: every failure collapsing to one word"
    )


def test_a_captured_log_line_is_not_a_failing_test(monkeypatch, tmp_path):
    """pytest prints captured log records as "ERROR    logger:file.py:123 msg".
    The parser counted those as tests: a candidate whose PASSING test logged
    at error level was refused for a "new failure" named after a logger."""
    import importlib
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    neo_promote = _own_neo_promote()
    out = (
        "ERROR    neo.channels.email_channel:email_channel.py:1339 email_channel: "
        "onboarding send failed msg=m1\n"
        "    raise RuntimeError(\n"
        "FAILED neo/web/tests/test_a.py::test_one - AssertionError\n"
        "ERROR neo/web/tests/test_b.py - ImportError: no module named x\n"
        "ERROR neo/web/tests/test_c.py::test_setup\n"
        "1 failed, 2 errors in 1s\n"
    )

    class _R:
        stdout = out
        stderr = ""

    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    monkeypatch.setattr(neo_promote.subprocess, "run", lambda *a, **k: _R())
    got = neo_promote._failures_at("deadbeef", "x")
    assert got == {
        "neo/web/tests/test_a.py::test_one",
        "neo/web/tests/test_b.py",
        "neo/web/tests/test_c.py::test_setup",
    }, got


def test_the_suite_never_queues_on_the_engines_own_lock(monkeypatch, tmp_path):
    """promote() holds LOCK_PATH while _failures_at runs the suite — and the
    suite's own promotion tests call promote(). With the lock path inherited,
    each of them queued QUEUE_MAX_SECS on a lock that could not release until
    the suite ended: every real promotion deadlocked into the pytest timeout
    from the day the lock shipped (rows left 'approved' with the engine
    dead)."""
    import importlib
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    engine_lock = str(tmp_path / "neo-promote.lock")
    monkeypatch.setenv("NEO_PROMOTE_LOCK", engine_lock)
    monkeypatch.setenv("ECHO_PROMOTE_LOCK", engine_lock)
    neo_promote = _own_neo_promote()
    seen = {}

    class _R:
        stdout = "1 passed\n"
        stderr = ""

    def run(cmd, **kw):
        seen.update(kw.get("env") or {})
        return _R()

    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    monkeypatch.setattr(neo_promote.subprocess, "run", run)
    neo_promote._failures_at("deadbeef", "baseline")
    assert seen.get("ECHO_PROMOTE_LOCK") not in (None, engine_lock), (
        "the suite inherits the engine's own lock path — the deadlock")
    assert int(seen.get("ECHO_PROMOTE_QUEUE_MAX", "1800")) <= 60, (
        "a test that still contends must fail in seconds, not hang the gate")


# --- one suite run at a time, across every gate on the box --------------------
# The promoter serialized suite runs only for real promotions. The deploy lock deliberately lets previews
# through, and the preview is the expensive half: every --check measures
# baseline AND candidate across three suites, so four concurrent card checks
# put 6x3 pytest processes on two cores. A 7-minute suite was at 3% after 90
# seconds and the gate read as hung.


def _slot_env(monkeypatch, tmp_path, *, queue_max="60"):
    import importlib
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    monkeypatch.setenv("ECHO_PROMOTE_TEST_LOCK", str(tmp_path / "slot.lock"))
    monkeypatch.setenv("ECHO_PROMOTE_TEST_QUEUE_MAX", queue_max)
    monkeypatch.setenv("ECHO_PROMOTE_TEST_POLL", "0.02")
    monkeypatch.setenv("ECHO_PROMOTE_BASELINE_CACHE", str(tmp_path / "bcache"))
    neo_promote = _own_neo_promote()
    return neo_promote


def test_concurrent_suite_runs_do_not_overlap(monkeypatch, tmp_path):
    """The actual guarantee, measured rather than read off the source: two
    gates measuring at the same time take turns."""
    import threading
    neo_promote = _slot_env(monkeypatch, tmp_path)

    inside = []
    peak = [0]
    guard = threading.Lock()
    start = threading.Barrier(3)

    def measure(label):
        start.wait(timeout=10)
        with neo_promote._test_slot(label, "deadbeefcafe"):
            with guard:
                inside.append(label)
                peak[0] = max(peak[0], len(inside))
            time.sleep(0.15)
            with guard:
                inside.remove(label)

    threads = [threading.Thread(target=measure, args=(f"gate{i}",))
               for i in range(2)]
    for t in threads:
        t.start()
    start.wait(timeout=10)
    for t in threads:
        t.join(timeout=30)
        assert not t.is_alive(), "a gate never got the suite slot"

    assert peak[0] == 1, (
        f"{peak[0]} suite runs held the box at once — this is the pile-up "
        "that made every gate look hung")


def test_a_busy_slot_waits_visibly_instead_of_running_unserialised(
        monkeypatch, tmp_path):
    """The old behaviour DEGRADED: after queue_max the gate measured anyway,
    unserialised and at full priority — which is how one evening put
    three concurrent suites on the serving box, froze the app, and got the
    engine killed mid-gate. A busy slot now KEEPS WAITING and says so on the
    record (tests_still_queued), taking the slot only when it frees."""
    import fcntl
    import threading
    neo_promote = _slot_env(monkeypatch, tmp_path, queue_max="0")
    events = []
    monkeypatch.setattr(neo_promote, "_audit",
                        lambda ev, **f: events.append((ev, f)))

    holder = open(tmp_path / "slot.lock", "a+")
    fcntl.flock(holder, fcntl.LOCK_EX)
    outcome = []

    def gate():
        with neo_promote._test_slot("candidate", "deadbeefcafe") as held:
            outcome.append(held)

    t = threading.Thread(target=gate)
    t.start()
    try:
        # Well past the old degrade budget: the gate must still be WAITING,
        # not measuring unserialised.
        deadline = time.time() + 5
        while time.time() < deadline and not any(
                ev == "tests_still_queued" for ev, _ in events):
            time.sleep(0.02)
        assert any(ev == "tests_still_queued" for ev, _ in events), (
            "a long wait left nothing on the record — the card goes silent")
        assert not outcome, (
            "the gate ran while another suite held the slot — the degrade "
            "that froze the box on 2026-10-29 is back")
    finally:
        fcntl.flock(holder, fcntl.LOCK_UN)
        holder.close()
    t.join(timeout=10)
    assert not t.is_alive(), "the gate never took the freed slot"
    assert outcome == [True], (
        "once the slot freed, the waiter must hold it for real")


def test_an_unwritable_slot_never_blocks_a_gate(monkeypatch, tmp_path):
    """An unwritable lock path must degrade too. /var/tmp has been
    root-owned on this box before (the audit log) and a gate
    that crashes on it is worse than one that runs unserialised."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "TEST_LOCK_PATH",
                        Path("/proc/nope/slot.lock"))
    with neo_promote._test_slot("candidate", "deadbeefcafe") as held:
        assert held is False


def test_the_suite_never_queues_on_the_boxs_own_slot(monkeypatch, tmp_path):
    """The same deadlock, one layer up. The engine holds the
    box-wide slot for the whole measurement — and the suite it is running
    contains the tests above, which take a slot themselves. Inheriting the
    path would have every one of them wait an hour on their own parent."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    seen = {}

    class _R:
        stdout = "1 passed\n"
        stderr = ""

    def run(cmd, **kw):
        seen.update(kw.get("env") or {})
        return _R()

    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    monkeypatch.setattr(neo_promote.subprocess, "run", run)
    neo_promote._failures_at("deadbeef", "baseline")

    assert seen.get("ECHO_PROMOTE_TEST_LOCK") not in (
        None, str(tmp_path / "slot.lock")), (
        "the suite inherits the engine's own suite slot — the deadlock")
    assert int(seen.get("ECHO_PROMOTE_TEST_QUEUE_MAX", "3600")) <= 60, (
        "a test that still contends must fail in seconds, not hang the gate")
    assert seen.get("ECHO_PROMOTE_BASELINE_CACHE") not in (
        None, str(tmp_path / "bcache")), (
        "a child suite must not write into the gate's own baseline cache")


def test_a_measurement_holds_the_slot_while_the_suites_run(monkeypatch, tmp_path):
    """Serialising the worktree setup instead of the pytest runs would buy
    nothing: the CPU goes to pytest."""
    import fcntl
    neo_promote = _slot_env(monkeypatch, tmp_path)
    free_during_run = []

    class _R:
        stdout = "1 passed\n"
        stderr = ""

    def run(cmd, **kw):
        probe = open(tmp_path / "slot.lock", "a+")
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            free_during_run.append(True)
            fcntl.flock(probe, fcntl.LOCK_UN)
        except OSError:
            free_during_run.append(False)
        finally:
            probe.close()
        return _R()

    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    monkeypatch.setattr(neo_promote.subprocess, "run", run)
    neo_promote._failures_at("deadbeef", "candidate")

    assert free_during_run and not any(free_during_run), (
        "the slot was free while a suite was running — it is not serialising "
        "the expensive part")


# --- the baseline is one measurement, not one per branch ----------------------

def test_the_baseline_is_measured_once_per_deploy_sha(monkeypatch, tmp_path):
    """Half of all suite time on this box was re-measuring one identical
    commit: four lanes checking four branches ran the deploy sha's three
    suites four times over, for an answer that cannot differ."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(neo_promote, "_failures_at",
                        lambda c, l: (calls.append(c), {"neo/web/tests/t.py::a"})[1])

    first = neo_promote._baseline_failures("c0ffee" * 6)
    second = neo_promote._baseline_failures("c0ffee" * 6)

    assert first == second == {"neo/web/tests/t.py::a"}
    assert len(calls) == 1, f"the baseline was re-measured {len(calls)} times"


def test_a_moved_deploy_branch_re_measures_the_baseline(monkeypatch, tmp_path):
    """Keyed by sha, so a promotion invalidates it by moving the branch —
    no staleness window to reason about."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(neo_promote, "_failures_at",
                        lambda c, l: (calls.append(c), set())[1])

    neo_promote._baseline_failures("a" * 40)
    neo_promote._baseline_failures("b" * 40)
    assert calls == ["a" * 40, "b" * 40]


def test_a_new_suite_invalidates_the_cached_baseline(monkeypatch, tmp_path):
    """The cache is keyed by the tree, but the SUITE LIST is part of the
    question. Adding a suite (as once happened) must not be answered out of
    a cache that never ran it."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_failures_at", lambda c, l: set())
    neo_promote._baseline_failures("d" * 40)
    assert neo_promote._baseline_cache_read("d" * 40) == set()

    monkeypatch.setattr(neo_promote, "SUITES",
                        neo_promote.SUITES + (("newthing", "newthing/tests/", "."),))
    assert neo_promote._baseline_cache_read("d" * 40) is None


def test_the_cached_baseline_expires(monkeypatch, tmp_path):
    """A flaky baseline must not be believed forever, even if the deploy
    branch sits still for days."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_failures_at", lambda c, l: set())
    neo_promote._baseline_failures("e" * 40)
    assert neo_promote._baseline_cache_read("e" * 40) == set()

    monkeypatch.setattr(neo_promote, "BASELINE_TTL_SECS", 0)
    assert neo_promote._baseline_cache_read("e" * 40) is None, (
        "TTL 0 is the documented way to switch the cache off")


def test_a_corrupt_cache_file_is_a_miss_not_a_crash(monkeypatch, tmp_path):
    neo_promote = _slot_env(monkeypatch, tmp_path)
    neo_promote.BASELINE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (neo_promote.BASELINE_CACHE_DIR / f"{'f' * 40}.json").write_text("{not json")
    assert neo_promote._baseline_cache_read("f" * 40) is None


def test_a_different_candidate_sha_never_hits_the_cache(monkeypatch, tmp_path):
    """The candidate cache is keyed by EXACT sha (a green --check
    followed by the tap re-measured the same commit twice, back to back —
    caching the same sha is safe because the approval is pinned to it). The
    invariant that still matters: a sha the gate has not measured is ALWAYS
    measured — one new commit, a catch-up merge, anything, and the cache
    misses."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    measured = []
    monkeypatch.setattr(neo_promote, "_failures_at",
                        lambda c, l, **kw: (measured.append((c, l)), set())[1])
    monkeypatch.setattr(neo_promote, "_git",
                        lambda *a, **k: "a" * 40)

    neo_promote._check_tests("b" * 40)
    neo_promote._check_tests("b" * 40)   # same sha: the ship after a check
    neo_promote._check_tests("c" * 40)   # ANY new commit: full measurement

    assert [c for c, l in measured if l == "candidate"] == [
        "b" * 40, "c" * 40], (
        "an unmeasured sha must always be measured; a just-measured sha "
        "must not be measured twice")
    assert [c for c, l in measured if l == "baseline"] == ["a" * 40], (
        "the baseline must be measured once")


def test_a_hung_suite_is_a_refusal_not_a_crash(monkeypatch, tmp_path):
    """TimeoutExpired flew uncaught out of _failures_at: the engine exited 1,
    no refusal was recorded, the row stayed 'approved' and nobody was told."""
    import importlib
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    neo_promote = _own_neo_promote()
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")

    def run(cmd, **kw):
        raise neo_promote.subprocess.TimeoutExpired(cmd, 1800,
                                                     output="last suite lines")

    monkeypatch.setattr(neo_promote.subprocess, "run", run)
    with pytest.raises(neo_promote.PromotionRefused, match="did not finish"):
        neo_promote._failures_at("deadbeef", "candidate")


def test_the_gate_measures_every_suite_not_just_the_web_one(monkeypatch, tmp_path):
    """Previously, (G2.1) the gate's one pytest invocation was
    neo/web/tests/ — a branch that broke the core or voice suite
    promoted anyway, their coverage being whatever the author happened to run
    by hand. One run per suite now, each from the cwd its conftest expects,
    with the failing ids unioned into the same baseline-vs-candidate set."""
    import importlib
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    neo_promote = _own_neo_promote()
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")

    calls = []
    outs = {
        "neo/web/tests/": "FAILED neo/web/tests/test_a.py::t - boom\n",
        "neo/tests/": "FAILED neo/tests/test_b.py::t\n",
        "tests/": "FAILED tests/test_c.py::t\n",
    }

    class _R:
        stderr = ""

        def __init__(self, out):
            self.stdout = out

    def run(cmd, **kw):
        # The pytest target rides right after "pytest" — indexed from there
        # because the resource-cap prefix (nice/ionice/systemd-run) comes
        # first and its length is box-dependent.
        target = cmd[cmd.index("pytest") + 1]
        calls.append((target, kw.get("cwd") or ""))
        return _R(outs[target])

    monkeypatch.setattr(neo_promote.subprocess, "run", run)
    got = neo_promote._failures_at("deadbeef", "probe")

    # The legs now run concurrently, so LAUNCH order is whatever the thread
    # pool does. What must not vary is that all three are measured, each from
    # its own directory — and that the VERDICT is read in SUITES order, which
    # is what keeps a refusal message the same run to run (asserted in
    # test_a_refusal_names_the_same_leg_whichever_finishes_first).
    assert sorted(t for t, _ in calls) == sorted(
        ["neo/web/tests/", "neo/tests/", "tests/"]
    ), "every suite this repo ships must be measured"
    cwds = dict(calls)
    assert cwds["tests/"].endswith("neo/channels/voice"), (
        "the voice suite runs from its own directory — its conftest.py sits "
        "ABOVE tests/, and pytest does not load conftests above the rootdir"
    )
    assert got == {
        "neo/web/tests/test_a.py::t",
        "neo/tests/test_b.py::t",
        "tests/test_c.py::t",
    }, got


def _gate_with_failures(monkeypatch, tmp_path, base, cand, *, reproduces=True):
    """A reloaded engine whose suite runs are stubbed to the given failing-id
    sets — the G2.2 gate compares IDS, so the tests hand it ids.

    ``reproduces`` is the confirmation pass added later: a candidate-only
    failure is re-measured before it refuses. The default models a REAL
    regression (it happens again on the candidate, and not at the deploy
    commit), which is what every refusal test below means; pass False for the
    flake case.
    """
    import importlib
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    neo_promote = _own_neo_promote()
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "deadbeefcafe")

    def _fake(commit, label, *, only_files=None, slot_queue_max=None, suites=None):
        if label == "baseline":
            return set(base)
        if label == "candidate":
            return set(cand)
        if label == "confirm-candidate":
            return set(cand) if reproduces else set()
        return set(base)  # confirm-baseline

    monkeypatch.setattr(neo_promote, "_failures_at", _fake)
    return neo_promote


def test_a_count_equal_swap_is_refused_and_named(monkeypatch, tmp_path):
    """IDS, NOT COUNTS (G2.2). One test newly broken while a flake
    recovered reads "baseline 1 = candidate 1" to a count comparison — and
    ships the breakage. Only the ids can see the swap, and the refusal must
    NAME the new failure."""
    ep = _gate_with_failures(
        monkeypatch, tmp_path,
        base={"neo/web/tests/test_flaky.py::test_recovers"},
        cand={"neo/web/tests/test_new.py::test_broken"})
    with pytest.raises(ep.PromotionRefused) as ei:
        ep._check_tests("cafebabe1234")
    msg = str(ei.value)
    assert "neo/web/tests/test_new.py::test_broken" in msg, (
        "the refusal must name the newly failing test")
    assert "test_flaky" not in msg, "a recovered flake is not a new failure"
    assert "1 test(s) fail" in msg
    assert ei.value.new_failures == {
        "web": ["neo/web/tests/test_new.py::test_broken"]}


def test_a_candidate_that_only_fixes_failures_passes(monkeypatch, tmp_path):
    ep = _gate_with_failures(
        monkeypatch, tmp_path,
        base={"neo/web/tests/test_a.py::t", "neo/tests/test_b.py::t"},
        cand=set())
    note = ep._check_tests("cafebabe1234")
    assert "no new failures" in note
    assert "baseline 2, candidate 0" in note, "counts stay for log continuity"
    assert "fixes 2" in note


def test_new_failures_are_grouped_per_suite(monkeypatch, tmp_path):
    """Ids are suite-distinct by path (SUITES): the exception's payload keys
    them by suite, a bare tests/… being voice-pipecat's."""
    ep = _gate_with_failures(
        monkeypatch, tmp_path, base=set(),
        cand={"neo/web/tests/test_a.py::t", "neo/tests/test_b.py::t",
              "tests/test_c.py::t"})
    with pytest.raises(ep.PromotionRefused) as ei:
        ep._check_tests("cafebabe1234")
    assert ei.value.new_failures == {
        "web": ["neo/web/tests/test_a.py::t"],
        "core": ["neo/tests/test_b.py::t"],
        "voice": ["tests/test_c.py::t"],
    }


def test_a_mass_refusal_caps_the_message_and_records_every_id(monkeypatch, tmp_path):
    """A disk-full run once produced "1218 failures" with no way to see which
    were new. The MESSAGE names at most REFUSAL_NAMED_CAP with a "+N more"
    tail; the exception and the audit record carry every id."""
    many = {f"neo/web/tests/test_m.py::t{i:03d}" for i in range(40)}
    ep = _gate_with_failures(monkeypatch, tmp_path, base=set(), cand=many)
    with pytest.raises(ep.PromotionRefused) as ei:
        ep._check_tests("cafebabe1234")
    msg = str(ei.value)
    assert "40 test(s) fail" in msg
    assert msg.count("neo/web/tests/test_m.py::t") == ep.REFUSAL_NAMED_CAP
    assert "+10 more" in msg
    assert ei.value.new_failures == {"web": sorted(many)}, (
        "the exception carries the FULL list, not the 30 shown")
    # And the audit record wrote the full list at the moment of measurement.
    events = [json.loads(l) for l in
              ep.AUDIT_LOG.read_text().splitlines() if l.strip()]
    rec = [e for e in events if e["event"] == "new_test_failures"]
    assert rec and rec[-1]["new_failures"]["web"] == sorted(many)
    assert rec[-1]["count"] == 40


def test_a_test_refusal_puts_the_full_list_on_the_card(world, monkeypatch, tmp_path):
    """The approval card is where "Ask Neo to resolve" reads from: a refusal
    the message truncated must still be fully named in the card's payload."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "lock")
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    nf = {"web": [f"neo/web/tests/test_m.py::t{i:03d}" for i in range(40)]}

    def refuse(s):
        raise ep.PromotionRefused("40 test(s) fail on this branch",
                                  new_failures=nf)
    monkeypatch.setattr(ep, "_check_tests", refuse)

    assert ep.main(["--branch", branch, "--approver", ALEX, "--task", "11"]) == 3

    from neo.core import storage
    store = storage.Store(tmp / "promote.db")
    row = store.get_vulcan_draft(11, ep._card_id(branch))
    assert row is not None
    meta = json.loads(row["draft_meta_json"])
    assert meta["new_test_failures"] == nf, (
        "the card payload must carry every newly failing id")


def test_a_moved_head_sheds_the_stale_failure_list(world):
    """A fixed branch must not keep wearing last round's red: when the card
    refreshes for a NEW sha with no fresh failure payload, the old list goes."""
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.post_approval_card(5, branch, extra={
        "new_test_failures": {"web": ["neo/web/tests/test_a.py::t"]}})

    _run("git", "checkout", "-q", branch, cwd=seed)
    _commit(seed, "app.py", "v3\n", "fix: the failing test")
    _run("git", "push", "-q", "origin", branch, cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)

    meta = ep.post_approval_card(5, branch)
    assert "new_test_failures" not in meta, (
        "the failing-test list described a head that no longer exists")


def _stamp_card_approval(tmp, ep, branch, task, rid, approver):
    """What an approval (tap or auto-ship) leaves on the card's current row."""
    from neo.core import storage
    store = storage.Store(tmp / "promote.db")
    did = ep._card_id(branch)
    meta = json.loads(store.get_vulcan_draft(task, did)["draft_meta_json"])
    meta.update({"approved_by": approver, "approved_at": 1, "approval_id": rid,
                 "auto_approved": True, "auto_approved_via": "auto_ship_setting",
                 "auto_ship_hold": {"reason": "refused", "at": 1},
                 "refusal_notified_at": 1})
    store.update_vulcan_draft(task, did, draft_meta_json=json.dumps(meta))


def _push_fix(seed, branch="selfmod/fix-2026-09-09"):
    _run("git", "checkout", "-q", branch, cwd=seed)
    _commit(seed, "app.py", "v3-resolved\n", "fix: catch up with deploy", trailer=TRAILER)
    _run("git", "push", "-q", "origin", branch, cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)


def test_a_moved_head_sheds_the_old_commits_approval(world):
    """Auto-ship approved a branch at one
    sha, the batch refused it, auto-resolve caught it up and re-ran
    `--check --task` — and the card for the NEW sha still said approved_by.
    A closed card is never offered to auto-ship, so it could never ship."""
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.post_approval_card(5, branch)
    rid = ep.record_approval(branch, sha, ALEX)
    _stamp_card_approval(tmp, ep, branch, 5, rid, ALEX)

    _push_fix(seed)
    meta = ep.post_approval_card(5, branch)
    assert meta["sha"] != sha
    leaked = [k for k in ep.CARD_APPROVAL_KEYS if k in meta]
    assert not leaked, f"approval of {sha[:12]} rode onto the new card: {leaked}"


def test_a_card_that_already_inherited_an_approval_heals_on_check(world):
    """Cards posted before the fix sit at the right sha with another commit's
    approval. Re-running --check (what auto-resolve asks for) must reopen them:
    the approval_id names a ledger row for a different commit."""
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    rid = ep.record_approval(branch, sha, ALEX)
    _push_fix(seed)
    ep.post_approval_card(5, branch)                 # card at the NEW sha
    _stamp_card_approval(tmp, ep, branch, 5, rid, ALEX)   # ...wearing the old approval

    meta = ep.post_approval_card(5, branch)          # same sha: the healing refresh
    assert "approved_by" not in meta and "approval_id" not in meta, meta


def test_an_approval_of_this_very_commit_survives_a_refresh(world):
    """The control: a same-sha refresh of a card approved AT that sha keeps
    its approval (the gate's own --check must not reopen an approved card)."""
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.post_approval_card(5, branch)
    rid = ep.record_approval(branch, sha, ALEX)
    _stamp_card_approval(tmp, ep, branch, 5, rid, ALEX)

    meta = ep.post_approval_card(5, branch)
    assert meta["approved_by"] == ALEX and meta["approval_id"] == rid


# An absolute install location: a home under root or a service account, or a
# system install prefix. Written with groups so this file is not its own hit.
_INSTALL_PATH_RX = re.compile(
    r"(?<![\w.~-])/(?:r(?:oot)(?:/|\b)|h(?:ome)/(?:echo|neo)\b|o(?:pt)/(?:neo|echo)\b"
    r"|s(?:rv)/(?:neo|echo)\b|v(?:ar)/l(?:ib)/(?:neo|echo)\b|v(?:ar)/t(?:mp)/(?:neo|echo)"
    r"|e(?:tc)/(?:neo|echo)\b|v(?:ar)/w(?:ww)\b)")
_PATH_PRAGMA = "install-path-ok:"


def test_no_test_hardcodes_the_deployed_tree():
    """The gate measures the CANDIDATE in a detached worktree. A test that does
    sys.path.insert(0, <an absolute install path>) imports the DEPLOYED module
    there instead — so the candidate's own tests exercised the old code and
    failed on prod while passing everywhere else. Paths in tests
    are relative to __file__; a fixture tree comes from tmp_path. A line that
    names a genuinely non-install path carries an ``install-path-ok:`` pragma."""
    tests = Path(__file__).resolve().parent
    offenders = []
    for p in sorted(tests.rglob("*.py")):
        for n, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
            if _PATH_PRAGMA in line:
                continue
            if _INSTALL_PATH_RX.search(line):
                offenders.append(f"{p.relative_to(tests)}:{n}")
    assert not offenders, offenders


def test_the_install_path_guard_bites():
    """Mutation check: the guard must catch each shape it exists for."""
    root, svc = "/" + "root", "/" + "home"
    for bad in (f'sys.path.insert(0, "{root}/x/neo")', f"{svc}/echo/wt", f"{svc}/neo/data",
                "/" + "srv/neo/tools", "/" + "var/lib/neo/x", "/" + "var/www/html"):
        assert _INSTALL_PATH_RX.search(bad), bad
    for ok in ("/tmp/x", "/etc/systemd/system/neo-web.service", "repo/root/x", "/usr/bin/git"):
        assert not _INSTALL_PATH_RX.search(ok), ok


def test_the_restart_reaches_every_unit_that_runs_repo_code(monkeypatch, tmp_path):
    """neo-sessions (every web/email turn) and neo-slack (Slack) are separate
    long-running processes. The promoter restarted only the web unit, so they
    ran old code through four promotions — every session-side fix
    shipped then was dead on arrival until a hand restart."""
    import importlib
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    monkeypatch.delenv("NEO_SERVICES", raising=False)
    neo_promote = _own_neo_promote()
    assert neo_promote.SERVICES == ["neo-web", "neo-sessions", "neo-slack"]

    calls: list[list[str]] = []

    class _R:
        def __init__(self, out="", rc=0):
            self.stdout, self.stderr, self.returncode = out, "", rc

    def fake_run(argv, **kw):
        calls.append(list(argv))
        if argv[:2] == ["systemctl", "cat"]:
            return _R(rc=1 if argv[2] == "neo-slack" else 0)   # staging: no Slack bridge
        if argv[:2] == ["systemctl", "is-active"]:
            return _R("active\n")
        return _R()

    monkeypatch.setattr(neo_promote.subprocess, "run", fake_run)
    neo_promote._restart()
    restarted = [c[-1] for c in calls if c[:4] == ["sudo", "-n", "systemctl", "restart"]]
    assert restarted == ["neo-web", "neo-sessions"], restarted
    assert restarted[0] == "neo-web", "the health-gated web app restarts first"


def test_a_unit_that_does_not_come_back_is_a_refusal(monkeypatch, tmp_path):
    import importlib
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    monkeypatch.setenv("NEO_SERVICES", "neo-web neo-sessions")
    neo_promote = _own_neo_promote()

    class _R:
        def __init__(self, out="", rc=0):
            self.stdout, self.stderr, self.returncode = out, "", rc

    def fake_run(argv, **kw):
        if argv[:2] == ["systemctl", "is-active"]:
            return _R("failed\n" if argv[2] == "neo-sessions" else "active\n")
        return _R()

    monkeypatch.setattr(neo_promote.subprocess, "run", fake_run)
    with pytest.raises(neo_promote.PromotionRefused, match="neo-sessions did not come back"):
        neo_promote._restart()


# --- the app's button: provenance-only mode, pinned approval, run-as-owner ------

def test_check_provenance_mode_reports_the_head_without_running_tests(world, capsys):
    """The route needs a refusal WITH ITS REASON in seconds, before it records
    anything — and it must ask the engine (as the owner), not run git itself."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    assert ep.main(["--branch", branch, "--check-provenance"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out == {"ok": True, "branch": branch, "sha": sha, "commits": 1}

    _run("git", "checkout", "-q", "-b", "feat/human-work", "deploy", cwd=seed)
    _commit(seed, "app.py", "v9\n", "feat: human work")
    _run("git", "push", "-q", "origin", "feat/human-work", cwd=seed)
    assert ep.main(["--branch", "feat/human-work", "--check-provenance"]) == 3
    assert "not a selfmod/" in capsys.readouterr().err


def test_record_approval_is_pinned_to_the_sha_the_approver_saw(world, capsys):
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    # Wrong pin: the branch head is not what was approved → refused, no row.
    assert ep.main(["--branch", branch, "--record-approval", ALEX,
                    "--sha", "0000000000ab"]) == 3
    assert "branch moved" in capsys.readouterr().err
    assert ep._pending_approval(branch, sha) is None
    # Right pin (prefix is enough — the UI shows 12 chars).
    assert ep.main(["--branch", branch, "--record-approval", ALEX,
                    "--sha", sha[:12]]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["ok"] is True and out["sha"] == sha and out["approval_id"] > 0
    assert ep._pending_approval(branch, sha) is not None


def test_the_route_runs_git_as_the_checkout_owner_not_as_root():
    """Prod: neo-web is root, the checkout and deploy key are the service user's.
    Every in-process git call answered 'Repository not found' (GitHub's reply
    to an unknown key) — the button could never have worked."""
    import neo.web.routes.selfmod as sm
    svc = sm._Owner(uid=1000, gid=1000, name="neo", home="/srv/svc")
    argv, env = sm._as_owner(["git", "fetch"], {"VULCAN_PORT": "8443"}, euid=0, owner=svc)
    assert argv[:5] == ["sudo", "-n", "-u", "neo", "-H"]
    assert argv[5] == "env" and "VULCAN_PORT=8443" in argv and argv[-2:] == ["git", "fetch"]
    assert set(env) == {"PATH"}, "sudo resets the environment; settings travel as env args"
    # Same user (staging: the web unit runs as the service user) → the command is unchanged.
    argv, env = sm._as_owner(["git", "fetch"], {"VULCAN_PORT": "8443"}, euid=1000, owner=svc)
    assert argv == ["git", "fetch"] and env["VULCAN_PORT"] == "8443"
    # Root-owned checkout run by root → no sudo either.
    root = sm._Owner(uid=0, gid=0, name="root", home="/srv/rootsvc")
    assert sm._as_owner(["git"], {}, euid=0, owner=root)[0] == ["git"]


def test_the_promotion_leaves_our_cgroup_when_we_are_root():
    """The promotion restarts neo-web — the process serving the request.
    A thread or child dies with it before the health check and rollback.
    systemd-run gives the engine its own unit, as the owner."""
    import neo.web.routes.selfmod as sm
    svc = sm._Owner(uid=1000, gid=1000, name="neo", home="/srv/svc")
    engine = ["/py", "/repo/tools/neo_promote.py", "--branch", "selfmod/x", "--approver", ALEX]
    argv = sm._launch_argv(engine, {"HOME": "/srv/svc", "VULCAN_PORT": "8443"},
                           unit="neo-promote-abc", euid=0, owner=svc, have_systemd_run=True)
    assert argv[0] == "systemd-run" and "--uid=neo" in argv and "--gid=1000" in argv
    assert "--setenv=VULCAN_PORT=8443" in argv and argv[-6:] == engine
    assert "--unit" in argv and argv[argv.index("--unit") + 1] == "neo-promote-abc"
    # Not root, or no systemd-run → the caller detaches a child instead.
    assert sm._launch_argv(engine, {}, unit="u", euid=1000, owner=svc, have_systemd_run=True) is None
    assert sm._launch_argv(engine, {}, unit="u", euid=0, owner=svc, have_systemd_run=False) is None


def test_only_the_engines_settings_cross_into_the_promotion(monkeypatch):
    """Our environ carries secrets; the engine gets a whitelist plus HOME."""
    import neo.web.routes.selfmod as sm
    monkeypatch.setenv("VULCAN_PORT", "8443")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-secret")
    env = sm._engine_env(sm._Owner(1000, 1000, "neo", "/srv/svc"))
    assert env["VULCAN_PORT"] == "8443" and env["HOME"] == "/srv/svc"
    assert "SLACK_BOT_TOKEN" not in env


# --- catch-up: a behind branch is merged forward, never rebased or forced ------

def _land_on_deploy(seed, name, body, msg):
    _run("git", "checkout", "-q", "deploy", cwd=seed)
    sha = _commit(seed, name, body, msg)
    _run("git", "push", "-q", "origin", "deploy", cwd=seed)
    return sha


def test_a_behind_branch_is_caught_up_by_merge_and_ships(world, monkeypatch):
    """The engine must catch a behind branch up by itself. Suppose three fixes are
    waiting: the gate is fast-forward-only, so after the first ships the
    other two would need a human to merge, push and re-approve. The engine now
    merges the deploy branch INTO the candidate, signed by the approver,
    carries the approval to the merged commit, and ships."""
    ep, origin, seed, deployed, tmp = world
    branch, x = _selfmod_branch(seed, origin)
    _land_on_deploy(seed, "other.py", "meanwhile\n", "fix: landed first")
    ep.record_approval(branch, x, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))

    out = ep.promote(branch, approver=ALEX, skip_tests=True)
    assert out["ok"] is True

    # The promoted candidate is retired on origin afterwards, so read the
    # merged head off the engine's own record rather than origin/<branch>.
    head = ep._LAST_CATCH_UP[branch]["to"]
    assert head != x, "the candidate was moved forward by a merge commit"
    parents = _run("git", "log", "-1", "--format=%P", head, cwd=deployed).split()
    assert x in parents, "the merge keeps the approved commit as a parent — no rewrite"
    body = _run("git", "log", "-1", "--format=%B", head, cwd=deployed)
    assert f"Authorized-By: {ALEX}" in body and "catch-up" in body
    assert (deployed / "app.py").read_text() == "v2\n" and (deployed / "other.py").exists()
    assert ep._LAST_CATCH_UP[branch]["from"] == x
    assert _run("git", "rev-parse", "deploy", cwd=deployed) == head, "deploy fast-forwarded to the merged head"

    conn = ep._conn()
    rows = conn.execute("SELECT sha, status FROM selfmod_promotions ORDER BY id").fetchall()
    conn.close()
    assert rows[0] == (x, "superseded"), (
        "the original approval stays on record — CLOSED, pointing at the head "
        "it was carried to. Left 'approved' it reads as a promotion still in "
        "flight long after this one shipped")
    assert rows[1] == (head, "promoted"), "the carried approval is what shipped"
    events = [json.loads(l)["event"] for l in (tmp / "promotions.jsonl").read_text().splitlines()]
    assert events.index("caught_up") < events.index("approval_carried") < events.index("promoted")


def test_a_conflicting_catch_up_refuses_and_changes_nothing(world):
    """A machine never resolves a conflict on the approver's behalf."""
    ep, origin, seed, deployed, _ = world
    branch, x = _selfmod_branch(seed, origin)                    # app.py -> v2
    _land_on_deploy(seed, "app.py", "v1-hotfix\n", "fix: same file")
    ep.record_approval(branch, x, ALEX)
    with pytest.raises(ep.PromotionRefused, match="CONFLICTS in: app.py"):
        ep.promote(branch, approver=ALEX, skip_tests=True)
    assert _run("git", "rev-parse", f"origin/{branch}", cwd=deployed) == x
    assert "catchup" not in _run("git", "worktree", "list", cwd=deployed)


def test_without_an_approver_a_behind_branch_is_still_a_refusal(world):
    ep, origin, seed, deployed, _ = world
    branch, x = _selfmod_branch(seed, origin)
    _land_on_deploy(seed, "other.py", "meanwhile\n", "fix: landed first")
    with pytest.raises(ep.PromotionRefused, match="not a fast-forward"):
        ep._check_provenance(branch)
    assert _run("git", "rev-parse", f"origin/{branch}", cwd=deployed) == x


def test_check_provenance_with_an_approver_reports_both_shas(world, capsys):
    """What the app's button does: the approver looked at X; the engine
    returns the merged head AND caught_up_from=X so the pin still matches."""
    ep, origin, seed, deployed, _ = world
    branch, x = _selfmod_branch(seed, origin)
    _land_on_deploy(seed, "other.py", "meanwhile\n", "fix: landed first")
    assert ep.main(["--branch", branch, "--check-provenance", "--approver", ALEX]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["caught_up_from"] == x and out["sha"] != x and out["commits"] == 2

    import neo.web.routes.selfmod as sm
    assert sm._head_matches(x[:12], out), "the sha the approver saw still pins"
    assert sm._head_matches(out["sha"][:12], out)
    assert not sm._head_matches("0000000000ab", out)
    assert sm._head_matches("", out), "no pin given → nothing to contradict"


def test_a_conflicting_catch_up_lands_on_the_ledger_not_just_the_audit_log(world):
    """A refusal nobody can see is the same as no refusal.

    The tap runs --check-provenance, which is where the catch-up merge lives,
    so a conflict refuses BEFORE record_approval ever writes a row. Nothing
    then reached selfmod_promotions, and every surface that reads that table
    -- the settings panel, the batch progress list -- re-listed the branch as
    still waiting and polled for an outcome that would never be written. Two
    branches sat "loading" through three taps.
    """
    ep, origin, seed, deployed, _ = world
    branch, _ = _selfmod_branch(seed, origin)          # app.py -> "v2"
    _land_on_deploy(seed, "app.py", "v3\n", "fix: the same line, differently")

    assert ep.main(["--branch", branch, "--check-provenance", "--approver", ALEX]) == 3

    conn = ep._conn()
    try:
        row = conn.execute(
            "SELECT status, approver, detail, decided_at FROM selfmod_promotions"
            " WHERE branch = ? ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
    finally:
        conn.close()
    assert row, "the refusal has to reach the table the product reads"
    status, approver, detail, decided_at = row
    assert status == "refused" and approver == ALEX
    assert "CONFLICTS in: app.py" in detail
    assert decided_at, "a settled row carries when it settled, or it reads as open"


def test_a_refusal_never_closes_an_approval_a_running_promotion_owns(world):
    """The ghost cards in the other direction: recording a
    refusal must not touch an OPEN approval row, because a promotion that is
    already running is working from it."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    rid = ep.record_approval(branch, sha, ALEX)
    _land_on_deploy(seed, "app.py", "v3\n", "fix: the same line, differently")

    assert ep.main(["--branch", branch, "--check-provenance", "--approver", ALEX]) == 3

    conn = ep._conn()
    try:
        rows = conn.execute(
            "SELECT id, status FROM selfmod_promotions WHERE branch = ?"
            " ORDER BY id", (branch,)).fetchall()
    finally:
        conn.close()
    assert [tuple(r) for r in rows] == [(rid, "approved")], (
        "the running promotion's row stays open and untouched, and no second "
        "row is invented alongside it")


# --- the approval CARD in the thread ------------------------------------------

def test_a_branch_remembers_the_thread_it_came_from(world):
    ep, origin, seed, deployed, _ = world
    assert ep.task_for_branch("selfmod/x") is None
    ep.remember_branch_task("selfmod/x", 42)
    assert ep.task_for_branch("selfmod/x") == 42
    ep.remember_branch_task("selfmod/x", 43)          # re-cut from another thread
    assert ep.task_for_branch("selfmod/x") == 43


def test_card_meta_is_filled_from_git_not_the_model(world):
    ep, origin, seed, origin_seed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    meta = ep.card_meta_for(branch)                   # no sha, no commits given
    assert meta["type"] == "selfmod" and meta["draft_id"] == ep._card_id(branch)
    assert meta["sha"] == sha and meta["commit_count"] == 1
    assert meta["commits"] == ["fix: a thing"] and meta["title"] == "fix: a thing"


def test_a_preview_with_a_task_posts_the_card_in_that_thread(world, capsys):
    """`--check --task N` on a branch that lacks only the approval leaves the
    button in the thread — whether or not the model also emitted the marker.
    The approval has to be a card in the conversation, not
    a settings page."""
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    assert ep.main(["--branch", branch, "--check", "--skip-tests", "--task", "7"]) == 0
    txt = capsys.readouterr().out            # audit lines first, then the JSON
    out = json.loads(txt[txt.index("{"):])
    assert out["blocked_on"] == "super-admin approval"
    assert out["approval_card"] == "posted to task 7"
    assert ep.task_for_branch(branch) == 7

    from neo.core import storage
    store = storage.Store(tmp / "promote.db")
    row = store.get_vulcan_draft(7, ep._card_id(branch))
    assert row is not None and row["kind"] == "draft"
    meta = json.loads(row["draft_meta_json"])
    assert meta["branch"] == branch and meta["sha"] == sha and meta["commits"] == ["fix: a thing"]

    # A second preview REFRESHES the same card rather than adding another.
    assert ep.main(["--branch", branch, "--check", "--skip-tests", "--task", "7"]) == 0
    capsys.readouterr()
    rows = [m for m in store.list_vulcan_messages(7) if m.get("draft_id") == ep._card_id(branch)]
    assert len(rows) == 1


def test_a_preview_with_a_task_also_notifies_a_super_admin(world, monkeypatch, _notified):
    """REGRESSION. CLAUDE.md's documented self-mod
    flow runs exactly `neo_promote.py --branch X --check --task N` and never
    runs a real (non-check) promote attempt — so this is the ONLY path most
    approval cards ever take. Before this fix it posted a bell-only card
    (`post_approval_card`, which never emails or Slacks anyone) and stopped;
    notify_promotion_waiting was only ever reached from a real refused
    promote. The card then sat with nobody pinged, which defeats an
    unattended check."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX])
    branch, sha = _selfmod_branch(seed, origin)
    assert ep.main(["--branch", branch, "--check", "--skip-tests", "--task", "7"]) == 0
    assert len(_notified) == 1
    assert _notified[0]["to"] == ALEX
    assert _notified[0]["branch"] == branch
    assert _notified[0]["commits"], "the ask must say WHAT is waiting"


def test_a_preview_rerun_does_not_notify_twice(world, monkeypatch, _notified):
    """A retried --check on the same sha (a cron, a turn re-emitting the
    marker) must not turn into a notification storm — same dedupe row a real
    refused attempt uses."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX])
    branch, _sha = _selfmod_branch(seed, origin)
    for _ in range(3):
        assert ep.main(["--branch", branch, "--check", "--skip-tests", "--task", "7"]) == 0
    assert len(_notified) == 1


def test_a_preview_and_a_later_real_refusal_of_the_same_sha_share_one_ask(world,
                                                                        monkeypatch,
                                                                        _notified):
    """A --check preview and a later real promote attempt refused for the
    same missing approval must not double-ask — they share the dedupe row."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX])
    branch, _sha = _selfmod_branch(seed, origin)
    assert ep.main(["--branch", branch, "--check", "--skip-tests", "--task", "7"]) == 0
    with pytest.raises(ep.PromotionRefused):
        ep.promote(branch, skip_tests=True)
    assert len(_notified) == 1


def test_the_gate_asking_for_approval_posts_the_card_when_it_knows_the_thread(world, monkeypatch):
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.remember_branch_task(branch, 9)
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX])
    from neo.core import notify_user
    monkeypatch.setattr(notify_user, "notify_promotion_waiting", lambda *a, **k: "slack")
    with pytest.raises(ep.PromotionRefused, match="no super-admin approval"):
        ep.promote(branch, skip_tests=True)
    from neo.core import storage
    store = storage.Store(tmp / "promote.db")
    assert store.get_vulcan_draft(9, ep._card_id(branch)) is not None


def test_card_status_follows_the_engines_ledger(world, monkeypatch, tmp_path):
    import neo.web.routes.selfmod as sm
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    monkeypatch.setattr(sm, "_promoter", lambda: ep)
    monkeypatch.setattr(sm, "_REPO", deployed)
    ep.remember_branch_task(branch, 7)

    st = sm.card_status_payload({"branch": branch}, ALEX)["selfmod"]
    assert st["status"] == "waiting" and st["can_approve"] is True and st["task_number"] == 7
    assert sm.card_status_payload({"branch": branch}, OTHER)["selfmod"]["can_approve"] is False

    ep._audit("refused", branch=branch, reason="catch-up merge CONFLICTS in: app.py")
    st = sm.card_status_payload({"branch": branch}, ALEX)["selfmod"]
    assert st["status"] == "refused" and "CONFLICTS" in st["detail"]

    ep._audit("promoted", branch=branch, sha=sha[:12], health="ok", approver=ALEX)
    out = sm.card_status_payload({"branch": branch}, ALEX)
    assert out["sent"] is True and out["selfmod"]["status"] == "promoted"


def test_the_resolve_prompt_tells_echo_what_not_to_do():
    import neo.web.routes.selfmod as sm
    txt = sm._resolve_prompt("selfmod/x-2026-09-17", "CONFLICTS in: app.py", "deploy")
    assert "selfmod/x-2026-09-17" in txt and "CONFLICTS in: app.py" in txt
    # The instruction is REASON-AWARE (a test refusal is not
    # answered with a merge), but a conflict refusal still gets the merge —
    # and the direction of that merge is the part that must never drift.
    assert "merge `origin/deploy` into it" in txt
    assert "Do not merge into the deploy branch" in txt and "do not run the promotion" in txt
    assert "--task" in txt and "Authorized-By" in txt


def test_the_ingestion_pins_the_card_to_the_branch_and_ties_it_to_the_thread():
    """The shared delivery pipeline enriches a bare marker via the engine."""
    src = (Path(__file__).resolve().parents[3] / "neo" / "web" / "routes" / "tasks.py").read_text()
    body = src[src.index("def _deliver_neo_reply("):]
    assert '(d.get("type") or "").lower() == "selfmod"' in body
    assert "card_meta_for(" in body and "remember_branch_task(" in body
    api = (Path(__file__).resolve().parents[3] / "neo" / "web" / "routes" / "api.py").read_text()
    assert "approve_from_card(" in api and "card_status_payload(" in api


def test_a_behind_branch_still_gets_its_card_on_preview(world, capsys):
    """Behind is not the approver's problem — the tap merges forward. The
    preview must leave the button in the thread anyway (all
    three waiting branches were behind and none got a card)."""
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    _land_on_deploy(seed, "other.py", "meanwhile\n", "fix: landed first")
    assert ep.main(["--branch", branch, "--check", "--skip-tests", "--task", "7"]) == 3
    err = capsys.readouterr().err
    assert "not a fast-forward" in err and "approval card posted to task 7" in err
    from neo.core import storage
    store = storage.Store(tmp / "promote.db")
    row = store.get_vulcan_draft(7, ep._card_id(branch))
    assert row is not None
    assert json.loads(row["draft_meta_json"])["commits"] == ["fix: a thing"]


def test_the_card_is_titled_by_the_fix_not_by_a_catch_up_merge(world, monkeypatch):
    ep, origin, seed, deployed, tmp = world
    branch, x = _selfmod_branch(seed, origin)
    _land_on_deploy(seed, "other.py", "meanwhile\n", "fix: landed first")
    ep.record_approval(branch, x, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))
    # The catch-up happens as part of provenance; peek before it ships.
    head = ep._check_provenance(branch, catch_up_as=ALEX)[0]
    meta = ep.card_meta_for(branch, head)
    assert meta["title"] == "fix: a thing", meta
    assert meta["commits"] == ["fix: a thing"] and meta["commit_count"] == 1


def test_the_card_id_survives_a_url_path_segment(world):
    ep, *_ = world
    cid = ep._card_id("selfmod/no-echo-cc-by-default-2026-09-16")
    assert "/" not in cid and ":" not in cid
    assert cid == "selfmod--no-echo-cc-by-default-2026-09-16"


def test_card_status_reads_the_ledger_when_the_audit_log_is_silent(world, monkeypatch):
    """Prod's audit file was root-owned and unwritable for a week; the ledger
    row is the record, so the card must flip on it alone."""
    import neo.web.routes.selfmod as sm
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    monkeypatch.setattr(sm, "_promoter", lambda: ep)
    monkeypatch.setattr(sm, "_REPO", deployed)
    monkeypatch.setattr(sm, "_recent_events", lambda b: [])
    ep.record_approval(branch, sha, ALEX)
    st = sm.card_status_payload({"branch": branch}, ALEX)["selfmod"]
    assert st["status"] == "approved" and st["approver"] == ALEX
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))
    ep.promote(branch, approver=ALEX, skip_tests=True)
    out = sm.card_status_payload({"branch": branch}, ALEX)
    assert out["sent"] is True and out["selfmod"]["status"] == "promoted"


def test_an_unwritable_audit_log_is_loud_and_lands_in_the_fallback(world, monkeypatch, capsys, tmp_path):
    ep, *_ = world
    blocked = tmp_path / "nope" / "promotions.jsonl"
    blocked.parent.mkdir()
    blocked.parent.chmod(0o500)
    fallback = tmp_path / "fallback.jsonl"
    monkeypatch.setattr(ep, "AUDIT_LOG", blocked)
    monkeypatch.setattr(ep, "AUDIT_FALLBACK", fallback)
    try:
        ep._audit("test_event", branch="b")
    finally:
        blocked.parent.chmod(0o700)
    assert "AUDIT LOG NOT WRITABLE" in capsys.readouterr().err
    assert json.loads(fallback.read_text())["event"] == "test_event"


def test_concurrent_gates_do_not_share_a_worktree():
    src = (Path(__file__).resolve().parents[3] / "tools" / "neo_promote.py").read_text()
    assert re.search(r'f"\w+-promote-\{label\}-\{os\.getpid\(\)\}"', src), (
        "each gate's worktree name must carry its pid")


def test_settings_lists_a_behind_branch_instead_of_hiding_it(world, monkeypatch):
    """Settings said "nothing waiting" while the thread card showed an Approve
    button for the same branch (two conflicting statuses)."""
    import neo.web.routes.selfmod as sm
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    _land_on_deploy(seed, "other.py", "meanwhile\n", "fix: landed first")
    _run("git", "fetch", "-q", "origin", cwd=deployed)
    monkeypatch.setattr(sm, "_REPO", deployed)
    ep.remember_branch_task(branch, 7)
    rows = sm._pending_branches(ep)
    assert [r["branch"] for r in rows] == [branch]
    r = rows[0]
    assert r["fast_forward"] is False and r["behind"] == 1 and r["task_number"] == 7
    assert [c["subject"] for c in r["commits"]] == ["fix: a thing"]


def test_a_promoted_branch_is_retired_on_origin(world, monkeypatch):
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))
    assert ep.promote(branch, approver=ALEX, skip_tests=True)["ok"] is True
    assert _run("git", "ls-remote", "--heads", str(origin), branch, cwd=deployed) == ""
    assert _run("git", "rev-parse", "deploy", cwd=deployed) == sha


# --- the app-code gate + death signals + retire ---------------------------------

def _branch_adding(seed, origin, name, path, msg, trailer=TRAILER):
    _run("git", "checkout", "-q", "-b", name, "deploy", cwd=seed)
    (seed / path).parent.mkdir(parents=True, exist_ok=True)
    sha = _commit(seed, path, "print('hi')\n", msg, trailer=trailer)
    _run("git", "push", "-q", "origin", name, cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)
    return name, sha


def test_a_new_module_without_a_stated_reason_is_an_app_and_is_refused(world):
    """App-specific code must not be committed to the platform; a written rule
    alone does not enforce that."""
    ep, origin, seed, deployed, _ = world
    branch, _ = _branch_adding(seed, origin, "selfmod/bill-2026-09-17",
                               "tools/bill_spend.py", "feat(bill): scrape receipts")
    with pytest.raises(ep.PromotionRefused) as e:
        ep._check_provenance(branch)
    msg = str(e.value)
    assert "tools/bill_spend.py" in msg and "APP" in msg and "org_apps" in msg
    assert "Platform-Service:" in msg, "the refusal names the way through"


def test_a_new_module_that_says_why_it_is_platform_code_passes(world):
    ep, origin, seed, deployed, _ = world
    branch, sha = _branch_adding(
        seed, origin, "selfmod/devices-runtime-2026-09-17", "tools/device_runtime.py",
        "feat(devices): one bridge service for every app",
        trailer=TRAILER + "Platform-Service: shared device runtime any app can use\n")
    assert ep._check_provenance(branch)[0] == sha


def test_tests_and_nested_files_are_not_modules(world):
    ep, origin, seed, deployed, _ = world
    branch, sha = _branch_adding(seed, origin, "selfmod/tests-2026-09-17",
                                 "neo/tests/test_thing.py", "test: a thing")
    assert ep._check_provenance(branch)[0] == sha
    branch2, sha2 = _branch_adding(seed, origin, "selfmod/nested-2026-09-17",
                                   "neo/web/routes/thing.py", "feat: a route")
    assert ep._check_provenance(branch2)[0] == sha2


def test_death_signals(world):
    ep, origin, seed, deployed, _ = world
    branch, x = _selfmod_branch(seed, origin)                       # app.py -> v2
    _run("git", "fetch", "-q", "origin", cwd=deployed)               # signals read local refs (pending fetches first)
    deploy = _run("git", "rev-parse", "origin/deploy", cwd=deployed)
    sig = ep.branch_signals(branch, x, deploy)
    assert sig["stale_files"] == [] and sig["already_landed"] is False
    assert sig["last_commit_at"] and sig["new_modules"] == []

    # Deploy rewrites the same file -> a guaranteed conflict, named.
    _land_on_deploy(seed, "app.py", "v1-hotfix\n", "fix: same file")
    _run("git", "fetch", "-q", "origin", cwd=deployed)
    deploy = _run("git", "rev-parse", "origin/deploy", cwd=deployed)
    assert ep.branch_signals(branch, x, deploy)["stale_files"] == ["app.py"]

    # A branch whose only patch is already on deploy has nothing left to ship:
    # the same change landed on deploy by another route (cherry-pick).
    _run("git", "checkout", "-q", "-b", "selfmod/dup-2026-09-17", "deploy", cwd=seed)
    dup = _commit(seed, "dup.py", "same change\n", "fix: landed twice")
    _run("git", "push", "-q", "origin", "selfmod/dup-2026-09-17", cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)
    # Same change, different commit (a cherry-pick within the same second
    # reproduces the identical object, which would make dup == deploy).
    _commit(seed, "dup.py", "same change\n", "fix: the same change, landed via deploy")
    _run("git", "push", "-q", "origin", "deploy", cwd=seed)
    _run("git", "fetch", "-q", "origin", cwd=deployed)
    deploy = _run("git", "rev-parse", "origin/deploy", cwd=deployed)
    assert ep.branch_signals("selfmod/dup-2026-09-17", dup, deploy)["already_landed"] is True


def test_a_super_admin_can_retire_a_dead_branch(world):
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    with pytest.raises(ep.PromotionRefused, match="not a super admin"):
        ep.retire_branch(branch, actor=OTHER)
    out = ep.retire_branch(branch, actor=ALEX, reason="superseded by the runtime app layer")
    assert out["ok"] and out["sha"] == sha
    assert _run("git", "ls-remote", "--heads", str(origin), branch, cwd=deployed) == ""
    conn = ep._conn()
    row = conn.execute("SELECT status, approver, detail FROM selfmod_promotions"
                       " WHERE branch = ? ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
    conn.close()
    assert row == ("retired", ALEX, "superseded by the runtime app layer")
    with pytest.raises(ep.PromotionRefused, match="only selfmod"):
        ep._delete_remote_branch("deploy")


def test_a_failed_branch_delete_is_a_refusal_not_a_shrug(world, monkeypatch):
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    real = ep._git

    def failing_git(*args, **kw):
        if args[:3] == ("push", "origin", "--delete"):
            raise ep.PromotionRefused("git push failed: Repository not found")
        return real(*args, **kw)

    monkeypatch.setattr(ep, "_git", failing_git)
    with pytest.raises(ep.PromotionRefused, match="Repository not found"):
        ep.retire_branch(branch, actor=ALEX)
    conn = ep._conn()
    n = conn.execute("SELECT count(*) FROM selfmod_promotions WHERE branch = ? AND status = 'retired'",
                     (branch,)).fetchone()[0]
    conn.close()
    assert n == 0, "no 'retired' row for a branch that is still on origin"


def test_retiring_a_branch_already_gone_from_origin_records_it(world):
    """Superseded branches get deleted on origin and their refusal said
    "couldn't find remote ref" for days; auto-ship retires them.
    The delete would fail on a missing ref, so absence (proved by ls-remote)
    is a retire with nothing to delete — and the stale tracking ref goes."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    _run("git", "fetch", "--quiet", "origin", cwd=deployed)
    _run("git", "push", "--quiet", str(origin), "--delete", branch, cwd=seed)
    out = ep.retire_branch(branch, actor=ALEX, reason="auto-ship: gone")
    assert out["ok"]
    conn = ep._conn()
    row = conn.execute("SELECT status FROM selfmod_promotions WHERE branch = ?"
                       " ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
    conn.close()
    assert row == ("retired",)
    assert ep._git("rev-parse", "--verify", "--quiet", f"origin/{branch}",
                   check=False) == ""


def test_an_unreachable_origin_is_never_read_as_gone(world, monkeypatch):
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    real = ep._git

    def no_remote(*args, **kw):
        if args[:1] == ("ls-remote",):
            raise ep.PromotionRefused("git ls-remote failed: Could not read from remote")
        return real(*args, **kw)

    monkeypatch.setattr(ep, "_git", no_remote)
    with pytest.raises(ep.PromotionRefused, match="Could not read"):
        ep.retire_branch(branch, actor=ALEX)
    assert _run("git", "ls-remote", "--heads", str(origin), branch, cwd=deployed) != ""


def test_retire_has_a_cli_for_the_web_app_to_run_as_the_owner(world, capsys):
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    assert ep.main(["--branch", branch, "--retire", ALEX, "--reason", "dead"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["ok"] and out["retired_by"] == ALEX
    assert _run("git", "ls-remote", "--heads", str(origin), branch, cwd=deployed) == ""


def test_only_one_promotion_runs_at_a_time(world, monkeypatch, tmp_path):
    """Two taps in a row must queue, not collide on the deployed tree."""
    import fcntl
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    lock_path = tmp_path / "promote.lock"
    monkeypatch.setattr(ep, "LOCK_PATH", lock_path)
    monkeypatch.setattr(ep, "QUEUE_MAX_SECS", 5)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))
    # Somebody else holds the lock (another promotion mid-flight).
    holder = open(lock_path, "a+")
    holder.write("selfmod/other pid=1 since=0"); holder.flush()
    fcntl.flock(holder, fcntl.LOCK_EX)
    t0 = time.time()
    with pytest.raises(ep.PromotionRefused, match="another promotion"):
        ep.promote(branch, approver=ALEX, skip_tests=True)
    assert time.time() - t0 >= 5, "it waited its turn before giving up"
    fcntl.flock(holder, fcntl.LOCK_UN); holder.close()
    # Lock released → the same approval ships (nothing was consumed by queueing).
    assert ep.promote(branch, approver=ALEX, skip_tests=True)["ok"] is True
    assert lock_path.read_text() == "", "the lock file is cleared after a promotion"


def test_previews_do_not_take_the_lock(world, monkeypatch, tmp_path):
    import fcntl
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    lock_path = tmp_path / "promote.lock"
    monkeypatch.setattr(ep, "LOCK_PATH", lock_path)
    holder = open(lock_path, "a+"); fcntl.flock(holder, fcntl.LOCK_EX)
    out = ep.promote(branch, check_only=True, skip_tests=True)
    assert out["blocked_on"] == "super-admin approval", "a --check ran while a promotion held the lock"
    fcntl.flock(holder, fcntl.LOCK_UN); holder.close()


# --- a busy box must not cost somebody their tap ------------------------------
# The deploy lock serialises promotions, which means QUEUEING IS NORMAL: in a
# batch every branch after the first queues by construction. Once,
# running out of patience there was an ORDINARY refusal, so it burned the
# approval: the tap died waiting behind another ship, with the
# approved sha never once found wanting. A lock timeout is the textbook
# ENVIRONMENTAL refusal: the box said no, not the branch.


def _dead_pid() -> int:
    """A pid that is certainly not running — for a lock record that LIES."""
    p = subprocess.Popen([sys.executable, "-c", ""])
    p.wait()
    for _ in range(300):
        if not Path(f"/proc/{p.pid}").exists():
            return p.pid
        time.sleep(0.01)
    pytest.skip("could not obtain a reaped pid")


def _hold_lock(path: Path, record: str):
    """Hold ``path`` the way a running promotion holds it."""
    import fcntl
    f = open(path, "a+")
    f.write(record)
    f.flush()
    fcntl.flock(f, fcntl.LOCK_EX)
    return f


def _release(f) -> None:
    import fcntl
    fcntl.flock(f, fcntl.LOCK_UN)
    f.close()


def _rows(ep, branch):
    conn = ep._conn()
    try:
        return conn.execute(
            "SELECT id, status FROM selfmod_promotions WHERE branch = ?"
            " ORDER BY id", (branch,)).fetchall()
    finally:
        conn.close()


def test_a_deploy_lock_timeout_refuses_environmentally(world, monkeypatch, tmp_path):
    """The refusal itself must be FLAGGED environmental. Everything that
    preserves the approval hangs off that flag, so this is the fix."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    lock_path = tmp_path / "promote.lock"
    monkeypatch.setattr(ep, "LOCK_PATH", lock_path)
    monkeypatch.setattr(ep, "QUEUE_MAX_SECS", 2)
    monkeypatch.setattr(ep, "QUEUE_PATIENCE_RENEWALS", 0)
    holder = _hold_lock(lock_path, f"selfmod/other pid={_dead_pid()} since=0")
    try:
        with pytest.raises(ep.PromotionRefused) as ei:
            ep.promote(branch, approver=ALEX, skip_tests=True)
    finally:
        _release(holder)
    assert getattr(ei.value, "environmental", False) is True, (
        "a busy deploy lock is the BOX refusing, not the branch — without the "
        "flag the approval gets burned for somebody else's ship")


def test_a_queued_tap_keeps_its_approval_when_the_lock_times_out(
        world, monkeypatch, tmp_path):
    """End to end on the path where a tap was actually lost: the BATCH. It burned
    the approval on every refusal, environmental or not — and a batch is where
    queueing is guaranteed, so the tap was worth less the more branches shared
    its run."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    approved = [r for r in _rows(ep, branch) if r[1] == "approved"]
    assert len(approved) == 1
    appr_id = approved[0][0]

    lock_path = tmp_path / "promote.lock"
    monkeypatch.setattr(ep, "LOCK_PATH", lock_path)
    monkeypatch.setattr(ep, "QUEUE_MAX_SECS", 2)
    monkeypatch.setattr(ep, "QUEUE_PATIENCE_RENEWALS", 0)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    holder = _hold_lock(lock_path, f"selfmod/other pid={_dead_pid()} since=0")
    try:
        out = ep.promote_many([branch], approver=ALEX, skip_tests=True)
    finally:
        _release(holder)
    assert out["ok"] is False
    assert "deploy lock" in out["results"][0]["refused"]

    rows = dict(_rows(ep, branch))
    assert rows[appr_id] == "approved", (
        "the lock timeout burned the approval — the retry now refuses for "
        "want of a tap Alex already gave")
    assert any(s == "refused" for i, s in rows.items() if i != appr_id), (
        "the refusal must still reach the ledger table every surface reads")

    # And the surviving approval is still SPENDABLE: the same tap ships once
    # the box is free. That is the whole point of not burning it.
    assert ep.promote(branch, approver=ALEX, skip_tests=True)["ok"] is True


def test_patience_renews_while_the_lock_holder_is_still_running(
        world, monkeypatch, tmp_path):
    """1800s was shorter than one fresh-baseline gate run, so two overlapping
    ships GUARANTEED a burned tap. Giving up on a promotion that is visibly
    still working is the expensive mistake; waiting is the cheap one."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    lock_path = tmp_path / "promote.lock"
    monkeypatch.setattr(ep, "LOCK_PATH", lock_path)
    monkeypatch.setattr(ep, "QUEUE_MAX_SECS", 2)
    monkeypatch.setattr(ep, "QUEUE_PATIENCE_RENEWALS", 3)   # ceiling = 8s
    monkeypatch.setattr(ep, "QUEUE_POLL_SECS", 0.2)
    # The holder is THIS process, so it is demonstrably alive.
    holder = _hold_lock(lock_path, f"selfmod/other pid={os.getpid()} since=0")
    t0 = time.time()
    try:
        with pytest.raises(ep.PromotionRefused):
            ep.promote(branch, approver=ALEX, skip_tests=True)
    finally:
        _release(holder)
    waited = time.time() - t0
    assert waited >= 7, (
        f"gave up after {waited:.0f}s on a holder that is still running — "
        "patience must renew up to the ceiling, not expire at the base wait")
    assert waited < 30, "…but the ceiling must still bound it"


def test_a_lock_record_naming_a_dead_pid_buys_no_extension(
        world, monkeypatch, tmp_path):
    """Patience is extended on the strength of the lock RECORD. flock is
    released by the kernel when its holder dies, so a held lock whose record
    names a dead pid is a record that is LYING — and a record that cannot be
    trusted must not buy the extra hours."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    lock_path = tmp_path / "promote.lock"
    monkeypatch.setattr(ep, "LOCK_PATH", lock_path)
    monkeypatch.setattr(ep, "QUEUE_MAX_SECS", 2)
    monkeypatch.setattr(ep, "QUEUE_PATIENCE_RENEWALS", 60)  # ceiling = 2 minutes
    monkeypatch.setattr(ep, "QUEUE_POLL_SECS", 0.2)
    holder = _hold_lock(lock_path, f"selfmod/other pid={_dead_pid()} since=0")
    t0 = time.time()
    try:
        with pytest.raises(ep.PromotionRefused):
            ep.promote(branch, approver=ALEX, skip_tests=True)
    finally:
        _release(holder)
    waited = time.time() - t0
    assert waited < 20, (
        f"waited {waited:.0f}s on a lock record naming a pid that is gone — "
        "liveness is what justifies renewing, so an unverifiable holder gets "
        "the base wait and no more")


def test_the_queue_advancing_restarts_the_clock(world, monkeypatch, tmp_path):
    """A DIFFERENT promotion holding the lock is proof the one we were behind
    finished: our turn is nearer than it was. Counting the new holder's work
    against patience already spent on the last one is how the third branch in
    a batch times out for the sins of the first two."""
    import threading
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    lock_path = tmp_path / "promote.lock"
    monkeypatch.setattr(ep, "LOCK_PATH", lock_path)
    monkeypatch.setattr(ep, "QUEUE_MAX_SECS", 3)
    monkeypatch.setattr(ep, "QUEUE_PATIENCE_RENEWALS", 0)   # renewal cannot help
    monkeypatch.setattr(ep, "QUEUE_POLL_SECS", 0.2)
    dead = _dead_pid()
    holder = _hold_lock(lock_path, f"selfmod/first pid={dead} since=0")

    def hand_over():
        # The lock never moves (this test is about the RECORD), but the record
        # changing is exactly what a hand-off looks like to a waiter.
        time.sleep(2)
        holder.seek(0)
        holder.truncate()
        holder.write(f"selfmod/second pid={dead} since=1")
        holder.flush()

    t = threading.Thread(target=hand_over, daemon=True)
    t.start()
    t0 = time.time()
    try:
        with pytest.raises(ep.PromotionRefused):
            ep.promote(branch, approver=ALEX, skip_tests=True)
    finally:
        t.join(timeout=10)
        _release(holder)
    waited = time.time() - t0
    # Clock expired without the reset: ~3s. Reset at the 2s hand-off: ~5s.
    assert waited >= 4.4, (
        f"refused after {waited:.1f}s — the hand-off at 2s should have "
        "restarted the 3s clock, giving ~5s, not expired the original one")


# --- no apps in the shipped registry ------------------------------------------
#
# Apps do not belong in the platform's own registry. The gate already refused a
# new MODULE without a stated reason. It did not refuse the smaller, commoner
# version of the same mistake — appending one more Integration(slug=...) to
# the committed registry — which is how one person's own connections could
# end up shipped to every deployment of this codebase.

REGISTRY = "neo/core/integrations_registry.py"

_ROW = '''    Integration(
        slug="{slug}",
        identity_mode="org",
        display_name="{slug}",
        kind="api_key",
    ),
'''


def _write_registry(repo, slugs, *, header="from x import Integration\n\nREGISTRY = [\n"):
    path = repo / REGISTRY
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + "".join(_ROW.format(slug=s) for s in slugs) + "]\n")


def _registry_branch(seed, origin, slugs, *, name, trailer=TRAILER, seed_slugs=("clickup",)):
    """Put a registry on deploy, then a branch that changes it to `slugs`."""
    _write_registry(seed, seed_slugs)
    _run("git", "add", "-A", cwd=seed)
    _run("git", "commit", "-q", "-m", "seed registry" + TRAILER, cwd=seed)
    _run("git", "push", "-q", "origin", "deploy", cwd=seed)

    _run("git", "checkout", "-q", "-b", name, "deploy", cwd=seed)
    _write_registry(seed, slugs)
    _run("git", "add", "-A", cwd=seed)
    _run("git", "commit", "-q", "-m", "registry change" + trailer, cwd=seed)
    _run("git", "push", "-q", "origin", name, cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)
    return name


def test_a_new_registry_row_is_refused_and_named(world):
    ep, origin, seed, deployed, _ = world
    branch = _registry_branch(seed, origin, ["clickup", "acme_expense"],
                              name="selfmod/add-acme-2026-09-22")
    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote(branch, skip_tests=True)
    msg = str(e.value)
    assert "acme_expense" in msg, "the refusal must name the row"
    assert "clickup" not in msg, "only NEW rows, not the ones already shipped"
    assert "org_apps.add_app" in msg, "the fix belongs in the refusal"


def test_a_stated_platform_integration_is_allowed_on_the_record(world):
    """A genuinely universal row is still possible — it just has to say so."""
    ep, origin, seed, deployed, _ = world
    trailer = ("\n\nPlatform-Integration: every deployment signs in with this."
               "\nAuthorized-By: alex@example.com\n")
    branch = _registry_branch(seed, origin, ["clickup", "acme_expense"],
                              name="selfmod/add-acme-stated-2026-09-22",
                              trailer=trailer)
    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote(branch, skip_tests=True)
    assert "shipped registry" not in str(e.value), (
        "the stated trailer must clear THIS gate (approval still pending)")


def test_removing_rows_is_never_refused(world):
    """The migration off the registry is the whole point — a branch that
    deletes rows must sail through."""
    ep, origin, seed, deployed, _ = world
    branch = _registry_branch(seed, origin, [],
                              name="selfmod/port-out-2026-09-22",
                              seed_slugs=("clickup", "brex"))
    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote(branch, skip_tests=True)
    assert "shipped registry" not in str(e.value)


def test_editing_an_existing_row_is_not_an_addition(world):
    ep, origin, seed, deployed, _ = world
    _write_registry(seed, ["clickup"])
    _run("git", "add", "-A", cwd=seed)
    _run("git", "commit", "-q", "-m", "seed registry" + TRAILER, cwd=seed)
    _run("git", "push", "-q", "origin", "deploy", cwd=seed)

    branch = "selfmod/edit-row-2026-09-22"
    _run("git", "checkout", "-q", "-b", branch, "deploy", cwd=seed)
    p = seed / REGISTRY
    p.write_text(p.read_text().replace('identity_mode="org"',
                                       'identity_mode="personal"'))
    _run("git", "add", "-A", cwd=seed)
    _run("git", "commit", "-q", "-m", "retune" + TRAILER, cwd=seed)
    _run("git", "push", "-q", "origin", branch, cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)

    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote(branch, skip_tests=True)
    assert "shipped registry" not in str(e.value)


def test_the_check_reads_the_ast_so_reformatting_cannot_hide_a_row(world):
    """Grepping for 'Integration(' would miss a one-line row, and a
    reformatted file would look like 28 additions. Parse it."""
    ep, origin, seed, deployed, _ = world
    _write_registry(seed, ["clickup"])
    _run("git", "add", "-A", cwd=seed)
    _run("git", "commit", "-q", "-m", "seed registry" + TRAILER, cwd=seed)
    _run("git", "push", "-q", "origin", "deploy", cwd=seed)

    branch = "selfmod/oneline-row-2026-09-22"
    _run("git", "checkout", "-q", "-b", branch, "deploy", cwd=seed)
    (seed / REGISTRY).write_text(
        "from x import Integration\n\nREGISTRY = [\n"
        '    Integration(slug="clickup", kind="api_key"),\n'
        '    Integration(slug="sneaky", kind="api_key"),\n'
        "]\n")
    _run("git", "add", "-A", cwd=seed)
    _run("git", "commit", "-q", "-m", "reformat" + TRAILER, cwd=seed)
    _run("git", "push", "-q", "origin", branch, cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)

    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote(branch, skip_tests=True)
    assert "sneaky" in str(e.value)
    assert "clickup" not in str(e.value), "reformatting is not an addition"


def test_an_unreadable_registry_fails_open_instead_of_accusing(world):
    """Read as an EMPTY SET at the deploy end, every row already shipped would
    look newly added and the gate would refuse every branch in the repo. None
    means "I could not read this", and the caller declines to accuse."""
    ep, origin, seed, deployed, _ = world
    assert ep._registry_slugs("HEAD") is None, "absent file -> None, not set()"

    # A branch that ADDS the registry from nothing: the deploy side is
    # unreadable, so the gate must stand down rather than name 2 rows.
    branch = "selfmod/introduce-registry-2026-09-22"
    _run("git", "checkout", "-q", "-b", branch, "deploy", cwd=seed)
    _write_registry(seed, ["clickup", "brex"])
    _run("git", "add", "-A", cwd=seed)
    _run("git", "commit", "-q", "-m", "add registry" + TRAILER, cwd=seed)
    _run("git", "push", "-q", "origin", branch, cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)

    with pytest.raises(ep.PromotionRefused) as e:
        ep.promote(branch, skip_tests=True)
    assert "shipped registry" not in str(e.value)

# --- the batch: one tap, several branches ---------------------------------------
# Approving a dozen waiting branches should take one click. The batch is sequencing, not a weaker gate: every branch still runs
# the full promote() with its own per-commit approval.

def _second_branch(seed, origin, name="selfmod/fix-two-2026-09-23",
                   fname="other.py", trailer=TRAILER):
    """A second candidate touching a DIFFERENT file, so the catch-up merge the
    first promotion forces on it cannot conflict."""
    _run("git", "checkout", "-q", "-b", name, "deploy", cwd=seed)
    (seed / fname).write_text("v2\n")
    _run("git", "add", "-A", cwd=seed)
    _run("git", "commit", "-q", "-m", f"fix: {fname}" + trailer, cwd=seed)
    sha = _run("git", "rev-parse", "HEAD", cwd=seed)
    _run("git", "push", "-q", "origin", name, cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)
    return name, sha


def test_batch_ships_each_branch_through_the_full_gate_in_order(world, monkeypatch, tmp_path):
    """Two approved branches, one call: both land, and the second — which fell
    behind the moment the first landed — is caught up with its approval
    CARRIED, not re-asked. That carry is what makes one tap for N possible."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "batch.lock")
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/fix-one-2026-09-23")
    b2, s2 = _second_branch(seed, origin)
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))

    out = ep.promote_many([b1, b2], approver=ALEX, skip_tests=True)
    assert out["ok"] and out["promoted"] == 2
    assert [r["ok"] for r in out["results"]] == [True, True]
    assert (deployed / "app.py").read_text() == "v2\n"
    assert (deployed / "other.py").read_text() == "v2\n"

    events = [json.loads(l)["event"]
              for l in (tmp / "promotions.jsonl").read_text().splitlines()]
    assert "approval_carried" in events, (
        "the second branch's approval must survive its catch-up merge")
    assert events.count("promoted") == 2
    # A promoted candidate is DONE — deleted on origin like any single promotion.
    assert not _run("git", "ls-remote", "--heads", "origin", b1, cwd=deployed)
    assert not _run("git", "ls-remote", "--heads", "origin", b2, cwd=deployed)


def test_batch_a_refusal_skips_that_branch_and_ships_the_rest(world, monkeypatch, tmp_path):
    """One bad branch must not sink eleven good ones — and its approval settles
    as 'refused' on the record, so no card or panel reads it as still shipping
    (the ghost state)."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "batch.lock")
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/bad-2026-09-23", trailer="\n")
    b2, s2 = _second_branch(seed, origin, name="selfmod/good-2026-09-23")
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, "ok"))

    out = ep.promote_many([b1, b2], approver=ALEX, skip_tests=True)
    assert not out["ok"] and out["promoted"] == 1
    r1, r2 = out["results"]
    assert not r1["ok"] and "Authorized-By" in r1["refused"]
    assert r2["ok"]
    assert (deployed / "other.py").read_text() == "v2\n"

    conn = ep._conn()
    row = conn.execute("SELECT status FROM selfmod_promotions WHERE branch = ?"
                       " ORDER BY id DESC LIMIT 1", (b1,)).fetchone()
    conn.close()
    assert row[0] == "refused", (
        "a batch refusal must CLOSE the approval, not leave it reading 'shipping'")


def test_batch_stops_after_a_rollback(world, monkeypatch, tmp_path):
    """A rollback means the box just proved a promotion can hurt it. Shipping
    more onto it blind would make 'which change did it' unanswerable — the
    batch stops, and the remaining branches keep their approvals for a fresh
    tap once the box is settled."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "batch.lock")
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/hurts-2026-09-23")
    b2, s2 = _second_branch(seed, origin, name="selfmod/waits-2026-09-23")
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)
    before = _run("git", "rev-parse", "deploy", cwd=deployed)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    healths = iter([(True, "ok"), (False, "loop stalled"), (True, "ok")])
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: next(healths))

    out = ep.promote_many([b1, b2], approver=ALEX, skip_tests=True)
    assert not out["ok"] and out["promoted"] == 0
    r1, r2 = out["results"]
    assert r1["rolled_back"] is True
    assert "rollback" in r2["skipped"]
    assert _run("git", "rev-parse", "HEAD", cwd=deployed) == before
    assert ep._pending_approval(b2, s2), (
        "the skipped branch keeps its approval — a re-tap ships it, "
        "re-reviewing does not start over")


def test_batch_cli_exits_nonzero_when_anything_did_not_ship(world, monkeypatch, tmp_path):
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "batch.lock")
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/cli-bad-2026-09-23", trailer="\n")
    b2, s2 = _second_branch(seed, origin, name="selfmod/cli-good-2026-09-23")
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, "ok"))

    rc = ep.main(["--batch", f"{b1},{b2}", "--approver", ALEX, "--skip-tests"])
    assert rc == 3, "a partial batch must not exit 0 — a caller reading only the code must look"
    conn = ep._conn()
    rows = {b: conn.execute("SELECT status FROM selfmod_promotions WHERE branch = ?"
                            " ORDER BY id DESC LIMIT 1", (b,)).fetchone()[0]
            for b in (b1, b2)}
    conn.close()
    assert rows[b1] == "refused" and rows[b2] == "promoted"


def test_the_batch_route_reuses_the_single_buttons_approval_path():
    """The batch button must be the SAME approval front half as the single
    button (provenance, catch-up signed by the approver, per-commit approval)
    — batching the tap, never bypassing the gate. And its git subprocess work
    runs off the event loop: blocking it for N branches would trip the stall
    watchdog and take Neo down mid-approval."""
    src = (Path(__file__).resolve().parents[3] / "neo" / "web" / "routes"
           / "selfmod.py").read_text()
    assert src.count("_approve_branch(") >= 3      # def + single button + batch
    assert "run_in_threadpool" in src
    assert "--batch" in src, "the batch launches ONE runner, not N racing units"


def test_batch_route_is_registered():
    import neo.web.routes.selfmod as sm
    paths = {(r.path, tuple(sorted(r.methods))) for r in sm.router.routes
             if hasattr(r, "methods")}
    assert ("/api/selfmod/promote_batch", ("POST",)) in paths


# --- the combined batch: one candidate, one gate run, one restart cycle ---------
#
# Per-branch ships self-DoS —
# ship N's three service restarts make ship N+1's preflight health probe time
# out, which is how a branch that was fine got refused.
# So when the gate actually runs, the batch merges every verified branch into
# ONE candidate, gates the combination once, and fast-forwards once.

def _combined_env(ep, monkeypatch, tmp_path):
    """Stub the world the combined path touches and COUNT what it does."""
    gated: list[str] = []
    restarts: list[int] = []
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "batch.lock")
    monkeypatch.setattr(ep, "_check_tests",
                        lambda sha: (gated.append(sha), "no new failures (stub)")[1])
    monkeypatch.setattr(ep, "_restart", lambda: restarts.append(1))
    return gated, restarts


def _ledger_status(ep, *branches):
    conn = ep._conn()
    try:
        return {b: conn.execute(
            "SELECT status FROM selfmod_promotions WHERE branch = ?"
            " ORDER BY id DESC LIMIT 1", (b,)).fetchone()[0] for b in branches}
    finally:
        conn.close()


def test_batch_combined_gates_once_and_restarts_once(world, monkeypatch, tmp_path):
    """The whole point: N branches, ONE suite run on the combination, ONE
    restart cycle — and the sha that deploys is the sha that was gated."""
    ep, origin, seed, deployed, tmp = world
    gated, restarts = _combined_env(ep, monkeypatch, tmp_path)
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/combined-one-2026-10-29")
    b2, s2 = _second_branch(seed, origin, name="selfmod/combined-two-2026-10-29")
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)

    out = ep.promote_many([b1, b2], approver=ALEX)
    assert out["ok"] and out["promoted"] == 2
    assert len(gated) == 1, "the batch must gate ONCE, on the combined candidate"
    assert gated[0] not in (s1, s2), (
        "the gated sha is the COMBINATION, not either branch alone")
    assert len(restarts) == 1, "the batch must restart ONCE, not once per branch"
    assert _run("git", "rev-parse", "HEAD", cwd=deployed) == gated[0], (
        "what deploys must be bit-for-bit what was gated")
    assert (deployed / "app.py").read_text() == "v2\n"
    assert (deployed / "other.py").read_text() == "v2\n"
    # Same after-the-ship contract as any promotion: origin's deploy branch
    # is the new head, the shipped branches are retired, the rows settled.
    assert _run("git", "rev-parse", "deploy", cwd=origin) == gated[0]
    assert not _run("git", "ls-remote", "--heads", "origin", b1, cwd=deployed)
    assert not _run("git", "ls-remote", "--heads", "origin", b2, cwd=deployed)
    assert _ledger_status(ep, b1, b2) == {b1: "promoted", b2: "promoted"}


def test_batch_conflict_drops_that_branch_and_ships_the_rest(world, monkeypatch, tmp_path):
    """Two branches that edit the same line cannot be one candidate: the
    collider is DROPPED with a refusal naming the files, its approval is
    closed on the record, and the rest of the batch ships without it —
    nothing is ever machine-resolved."""
    ep, origin, seed, deployed, tmp = world
    gated, restarts = _combined_env(ep, monkeypatch, tmp_path)
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/first-2026-10-29")
    _run("git", "checkout", "-q", "-b", "selfmod/collides-2026-10-29", "deploy", cwd=seed)
    s2 = _commit(seed, "app.py", "v2-collides\n", "fix: same file, other way")
    _run("git", "push", "-q", "origin", "selfmod/collides-2026-10-29", cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)
    b2 = "selfmod/collides-2026-10-29"
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)

    out = ep.promote_many([b1, b2], approver=ALEX)
    assert not out["ok"] and out["promoted"] == 1
    by = {r["branch"]: r for r in out["results"]}
    assert by[b1]["ok"]
    assert by[b2].get("conflict") and "CONFLICTS inside the batch" in by[b2]["refused"]
    assert "app.py" in by[b2]["refused"], "the refusal must name the conflicted files"
    assert (deployed / "app.py").read_text() == "v2\n", (
        "the survivor's change ships; the collider's must not leak in")
    assert len(gated) == 1 and len(restarts) == 1
    assert _ledger_status(ep, b1, b2) == {b1: "promoted", b2: "refused"}


def test_batch_combined_red_falls_back_to_per_branch_gates_for_blame(world, monkeypatch, tmp_path):
    """A red combined run ships NOTHING off that run and does not end the
    story: each branch then gates alone, so the failure gets a branch's name
    on it instead of 'somewhere in the batch'."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "batch.lock")
    restarts: list[int] = []
    monkeypatch.setattr(ep, "_restart", lambda: restarts.append(1))
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/innocent-2026-10-29")
    b2, s2 = _second_branch(seed, origin, name="selfmod/breaks-suite-2026-10-29")
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)
    gated: list[str] = []

    def gate(sha):
        # Red whenever b2's change (other.py) is in the tree — true for the
        # combination and for b2 alone (even after its catch-up moves its sha).
        gated.append(sha)
        r = subprocess.run(["git", "cat-file", "-e", f"{sha}:other.py"],
                           cwd=str(deployed), capture_output=True)
        if r.returncode == 0:
            raise ep.PromotionRefused("tests fail on this candidate: "
                                      "tests/test_other.py::t")
        return "no new failures (stub)"
    monkeypatch.setattr(ep, "_check_tests", gate)

    out = ep.promote_many([b1, b2], approver=ALEX)
    assert not out["ok"] and out["promoted"] == 1
    by = {r["branch"]: r for r in out["results"]}
    assert by[b1]["ok"]
    assert not by[b2]["ok"] and "tests fail" in by[b2]["refused"]
    assert len(gated) == 3, (
        "red combined (1) must fall back to per-branch gates (2 more) for blame")
    assert (deployed / "app.py").read_text() == "v2\n"
    assert not (deployed / "other.py").exists(), (
        "the branch that broke the combination must not ship")
    assert _ledger_status(ep, b1, b2) == {b1: "promoted", b2: "refused"}


def test_batch_rollback_resets_every_branch_to_the_prebatch_head(world, monkeypatch, tmp_path):
    """Unhealthy after the ONE restart: the box cannot say WHICH branch hurt
    it, so the whole batch resets to the pre-batch head — a partial rollback
    would leave a combination nobody gated."""
    ep, origin, seed, deployed, tmp = world
    gated, restarts = _combined_env(ep, monkeypatch, tmp_path)
    healths = iter([(True, "ok"), (False, "loop stalled"), (True, "ok")])
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: next(healths))
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/hurts-together-2026-10-29")
    b2, s2 = _second_branch(seed, origin, name="selfmod/also-rolled-2026-10-29")
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)
    before = _run("git", "rev-parse", "deploy", cwd=deployed)

    out = ep.promote_many([b1, b2], approver=ALEX)
    assert not out["ok"] and out["promoted"] == 0
    assert all(r.get("rolled_back") for r in out["results"])
    assert _run("git", "rev-parse", "HEAD", cwd=deployed) == before, (
        "the deploy branch must be back at the PRE-BATCH head")
    assert len(restarts) == 2, "the ship restart, then the rollback restart"
    assert _ledger_status(ep, b1, b2) == {b1: "rolled_back", b2: "rolled_back"}


def test_batch_environmental_gate_refusal_preserves_every_approval(world, monkeypatch, tmp_path):
    """The BOX refusing the combined gate (auth outage, suite-slot
    starvation) judged no branch: every approval must survive for the retry
    — one environmental hiccup must not burn N taps — and the dead box must
    not then be ground through N per-branch suites either."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "batch.lock")
    monkeypatch.setattr(ep, "_restart", lambda: None)
    gated: list[str] = []

    def gate(sha):
        gated.append(sha)
        raise ep.PromotionRefused("the live-API suite could not run: auth outage",
                                  environmental=True)
    monkeypatch.setattr(ep, "_check_tests", gate)
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/env-one-2026-10-29")
    b2, s2 = _second_branch(seed, origin, name="selfmod/env-two-2026-10-29")
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)

    out = ep.promote_many([b1, b2], approver=ALEX)
    assert not out["ok"] and out["promoted"] == 0
    assert all(r.get("environmental") for r in out["results"])
    assert len(gated) == 1, "an environmental refusal must not grind N more suites"
    assert ep._pending_approval(b1, s1) and ep._pending_approval(b2, s2), (
        "every approval survives an environmental refusal — that is the "
        "row-551/554 lesson, batched")


def test_echo_batch_no_combine_forces_the_sequential_path(world, monkeypatch, tmp_path):
    """The escape hatch must actually work: with ECHO_BATCH_NO_COMBINE=1 the
    batch gates and restarts per branch, exactly as before."""
    ep, origin, seed, deployed, tmp = world
    gated, restarts = _combined_env(ep, monkeypatch, tmp_path)
    monkeypatch.setenv("ECHO_BATCH_NO_COMBINE", "1")
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/seq-one-2026-10-29")
    b2, s2 = _second_branch(seed, origin, name="selfmod/seq-two-2026-10-29")
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)

    out = ep.promote_many([b1, b2], approver=ALEX)
    assert out["ok"] and out["promoted"] == 2
    assert len(gated) == 2 and len(restarts) == 2


def test_finish_pending_settles_every_branch_of_a_batch_plan(world, monkeypatch):
    """If the engine dies mid-restart of a COMBINED ship, recovery must
    settle every branch the batch fast-forwarded — not just the one the
    single-promotion plan shape names — or N-1 approvals read 'shipping'
    forever over code that is already live."""
    ep, origin, seed, deployed, tmp = world
    _plan_env(ep, tmp, monkeypatch)
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/plan-one-2026-10-29")
    b2, s2 = _second_branch(seed, origin, name="selfmod/plan-two-2026-10-29")
    rid1 = ep.record_approval(b1, s1, ALEX)
    rid2 = ep.record_approval(b2, s2, ALEX)
    prev = _run("git", "rev-parse", "HEAD", cwd=deployed)
    _run("git", "fetch", "-q", "origin", b1, b2, cwd=deployed)
    _run("git", "merge", "-q", "--no-ff", "-m", "batch: one", s1, cwd=deployed)
    _run("git", "merge", "-q", "--no-ff", "-m", "batch: two", s2, cwd=deployed)
    landed = _run("git", "rev-parse", "HEAD", cwd=deployed)
    (tmp / "promote.lock").write_text(f"batch pid=999999 since=0")
    (tmp / "finish.json").write_text(json.dumps({
        "branch": b2, "sha": landed, "prev": prev, "approval_id": rid2,
        "approver": ALEX, "test_note": "combined gate (stub)",
        "spa_note": "no SPA", "units_remaining": [], "ts": 1,
        "engine_pid": 999999, "batch": "batch-test",
        "also_settle": [{"approval_id": rid1, "branch": b1, "prev": prev}],
    }))

    assert ep.finish_pending() == 0
    assert _ledger_status(ep, b1, b2) == {b1: "promoted", b2: "promoted"}, (
        "BOTH branches' approvals settle, not just the plan's named one")
    assert _run("git", "rev-parse", "deploy", cwd=origin) == landed
    assert not _run("git", "ls-remote", "--heads", "origin", b1, cwd=deployed), (
        "the also_settle branch must be retired on origin too")
    assert not _run("git", "ls-remote", "--heads", "origin", b2, cwd=deployed)


# --- the card's live status: ghosts must decay ----------------------------------

def test_a_stale_approved_row_no_longer_reads_as_shipping(world, monkeypatch):
    """Crashed promotions left 'approved' ledger rows at old shas; every card
    polling that ledger spun 'Shipping…' forever WITH NO BUTTON. An approval that is
    not for the branch's CURRENT head must read as waiting — the card's job
    is then to offer a fresh yes."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    _run("git", "fetch", "-q", "origin", cwd=deployed)
    import neo.web.routes.selfmod as sm
    monkeypatch.setattr(sm, "_REPO", deployed)

    ep.record_approval(branch, "0" * 40, ALEX)     # an old head, long gone
    got = sm.card_status_payload({"branch": branch}, ALEX)
    assert got["selfmod"]["status"] == "waiting"
    assert got["selfmod"]["can_approve"] is True

    # A fresh approval of the CURRENT head still reads as in flight.
    ep.record_approval(branch, sha, ALEX)
    got = sm.card_status_payload({"branch": branch}, ALEX)
    assert got["selfmod"]["status"] == "approved"


def test_an_ancient_inflight_status_decays_to_waiting(world, monkeypatch):
    """Even at the right sha, an in-flight phase with nothing behind it (a
    crashed engine) must not spin forever — after hours it reads as waiting."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    _run("git", "fetch", "-q", "origin", cwd=deployed)
    import neo.web.routes.selfmod as sm
    monkeypatch.setattr(sm, "_REPO", deployed)

    ep.record_approval(branch, sha, ALEX)
    got = sm.card_status_payload({"branch": branch}, ALEX)
    assert got["selfmod"]["status"] == "approved", "fresh and current: genuinely in flight"

    day_ago = int(time.time()) - 86400
    conn = ep._conn()
    conn.execute("UPDATE selfmod_promotions SET created_at = ?", (day_ago,))
    conn.commit()
    conn.close()
    lines = Path(ep.AUDIT_LOG).read_text().splitlines()
    aged = [json.dumps({**json.loads(l), "ts": day_ago}) for l in lines]
    Path(ep.AUDIT_LOG).write_text("\n".join(aged) + "\n")

    got = sm.card_status_payload({"branch": branch}, ALEX)
    assert got["selfmod"]["status"] == "waiting"
    assert got["selfmod"]["can_approve"] is True


def test_a_preview_does_not_write_the_shipping_event(world, monkeypatch, tmp_path):
    """--check on an approved branch used to write the same 'gates_passed'
    event a real promotion writes, flipping the thread card to 'Shipping…'
    while nothing shipped. A preview must leave no in-flight phase behind."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "batch.lock")
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)

    out = ep.promote(branch, check_only=True, skip_tests=True)
    assert out["ok"] and out["checked_only"]
    events = [json.loads(l)["event"]
              for l in (tmp / "promotions.jsonl").read_text().splitlines()]
    assert "gates_passed" not in events
    assert "checks_passed" in events, "the preview is still on the record"


def test_no_test_can_reach_the_real_promotion_ledger(tmp_path):
    """Tests must not write to the live approval ledger. The module's default
    AUDIT_LOG is the deployed tree's real audit trail, so a ``record_approval``
    here that is not redirected would add test rows to it.

    The autouse fixture in neo/web/tests/conftest.py now redirects the ledger
    AND the state DB for the whole suite. Both matter: with only the
    ledger redirected, ``record_approval`` would still INSERT into the live
    ``selfmod_promotions`` table and read the shared sqlite, which flakes
    under concurrent gate runs. This asserts the
    quarantine can't be deleted without a red test, and writes a row to prove
    the redirect is live rather than merely configured.
    """
    ep = _own_neo_promote(reload=False)

    assert "web-data/promotions.jsonl" not in str(ep.AUDIT_LOG), (
        f"the suite is pointed at a real ledger: {ep.AUDIT_LOG}")
    assert "quarantine" in ep.AUDIT_LOG.name

    db = ep._state_db()
    assert "quarantine" in db.name, (
        f"the suite is pointed at a real state DB: {db}")

    from neo.core import storage
    st = storage.Store(db)
    st.upsert_user(ALEX, name="Alex")
    st.set_user_role(ALEX, "super_admin")

    before = ep.AUDIT_LOG.read_text() if ep.AUDIT_LOG.exists() else ""
    rid = ep.record_approval("selfmod/ledger-guard-2026-09-24", "deadbee", ALEX)
    assert rid > 0
    after = ep.AUDIT_LOG.read_text()
    assert len(after) > len(before), "the approval went somewhere else entirely"
    assert "selfmod/ledger-guard-2026-09-24" in after
    got = ep._pending_approval("selfmod/ledger-guard-2026-09-24", "deadbee")
    assert got and got["approver"] == ALEX, "the row went to a different DB"


# ---------------------------------------------------------------------------
# The history list shows each approved change's title and a timestamp. It used
# to show rows of bare shas.
# ---------------------------------------------------------------------------

def _row(id, branch, sha, status, prev=None):
    return {"id": id, "branch": branch, "sha": sha, "approver": ALEX,
            "status": status, "detail": None, "prev_deploy_sha": prev,
            "created_at": 1790000000 + id, "decided_at": 1790000000 + id}


def test_a_ship_appears_once_not_as_an_approval_and_a_promotion():
    """Approving writes a row and the promotion writes its own for the same
    commit — and the approval can land with the HIGHER id, so "drop older
    duplicates" would not have caught it."""
    import neo.web.routes.selfmod as sm

    rows = [_row(84, "selfmod/a", "5ab9c9f", "approved"),
            _row(83, "selfmod/a", "5ab9c9f", "promoted", prev="5a55f3b")]
    kept = sm._supersedes(rows)
    assert [r["id"] for r in kept] == [83]


def test_an_approval_of_a_commit_that_never_shipped_is_not_listed_twice():
    """A branch re-pushed after approval ships under a NEW sha. The dead
    approval must not sit next to the commit that actually shipped."""
    import neo.web.routes.selfmod as sm

    rows = [_row(81, "selfmod/b", "5a59f6c", "promoted", prev="5afb3dd"),
            _row(78, "selfmod/b", "5a18fce", "approved")]
    assert [r["id"] for r in sm._supersedes(rows)] == [81]


def test_an_approval_still_waiting_to_ship_survives():
    """The live case: approved, promotion in flight or refused-then-reapproved.
    Collapsing that away would hide the thing the panel is for."""
    import neo.web.routes.selfmod as sm

    rows = [_row(90, "selfmod/c", "aaaaaaa", "approved"),
            _row(70, "selfmod/c", "0000000", "promoted", prev="1111111")]
    assert [r["id"] for r in sm._supersedes(rows)] == [90, 70]


def test_every_settled_outcome_is_kept():
    """A refusal and a rollback are the rows you most need to see."""
    import neo.web.routes.selfmod as sm

    rows = [_row(3, "selfmod/d", "ccc", "rolled_back"),
            _row(2, "selfmod/d", "bbb", "refused"),
            _row(1, "selfmod/d", "aaa", "retired")]
    assert len(sm._supersedes(rows)) == 3


def test_a_row_is_titled_by_what_it_changed_not_by_a_catch_up_merge():
    """The card skips merges when it titles a branch; so must the history, or
    every row reads "Merge origin/… so the branch fast-forwards"."""
    import neo.web.routes.selfmod as sm

    calls = []

    def fake_git(*args):
        calls.append(args)
        if args[0] == "log" and "--no-merges" in args:
            return "Merge branch 'x'\nA browser run is one live player\n"
        return "Merge origin/unify (abc) so the branch fast-forwards"

    sm._promotion_commits.cache_clear()
    with mock.patch.object(sm, "_git", fake_git):
        got = sm._promotion_title("selfmod/browser-run-2026-09-24", "5ab9c9f", "5a55f3b")
    sm._promotion_commits.cache_clear()
    assert got == "A browser run is one live player"
    assert any("--no-merges" in c for c in calls), "the range was never asked for"


def test_a_row_with_no_shipped_range_still_gets_a_readable_title():
    """An approval that never shipped has no prev_deploy_sha, and a head that
    is itself a merge says nothing — fall back to the branch, as a sentence."""
    import neo.web.routes.selfmod as sm

    sm._promotion_commits.cache_clear()
    with mock.patch.object(sm, "_git", lambda *a: "Merge origin/unify into selfmod/x"):
        got = sm._promotion_title("selfmod/test-ledger-isolation-2026-09-24", "5a18fce", None)
    sm._promotion_commits.cache_clear()
    assert got == "Test ledger isolation"


def test_branch_title_drops_the_selfmod_prefix_and_the_stamped_dates():
    import neo.web.routes.selfmod as sm

    # Doubled dates are common — selfmod_worktree.sh stamps a name that
    # already carries one.
    assert sm.branch_title("selfmod/orientation-remount-2026-09-24-2026-09-24") \
        == "Orientation remount"
    assert sm.branch_title("selfmod/mail-interface-2026-09-22") == "Mail interface"


def test_the_panel_shows_a_day_of_shipping_with_titles_and_times():
    """The UI half: 20 rows, each with its title and a timestamp. Three rows of
    bare shas is what Alex was looking at when he asked for this."""
    ui = (Path(__file__).resolve().parents[3] / "web" / "src"
          / "components" / "NeoUpdates.tsx").read_text()
    assert "const HISTORY_ROWS = 20" in ui
    assert "slice(0, HISTORY_ROWS)" in ui
    assert "{outcomeLabel(r.status)}" in ui, "rows must name their outcome"
    assert "title={r.branch}" in ui, "rows must be identified by their branch"
    assert "shipStamp(stampOf(r))" in ui, "rows must carry a timestamp"


# --- promotion status legibility -----------------------------------------------
# Two misreads, both from labelling a promotion with ONE commit
# subject and nothing else:
#   A. "Did it promote?" The thread card's shipped state said
#      "Shipped and healthy", and the Recently shipped list titled every row
#      with its first commit subject, so a PROMOTED batch and a RETIRED
#      stale duplicate card were near-identical lines.
#   B. "Is it asking for root?" A card headlined with the raw
#      subject "disk reaper: let the worktree stage actually run as root" read
#      as a privilege request, because a commit subject is written for the log.

def test_a_history_row_carries_every_commit_it_shipped_not_just_the_first():
    """The row leads with the branch; the subjects are the detail under it.
    One subject cannot tell a promoted batch from a retired duplicate of the
    same branch."""
    import neo.web.routes.selfmod as sm

    sm._promotion_commits.cache_clear()
    with mock.patch.object(sm, "_git", lambda *a: (
            "Merge origin/deploy into selfmod/x\nfirst real fix\nsecond real fix\n"
            if "--no-merges" in a else "")):
        got = sm._promotion_commits("selfmod/promote-cycle-time-2026-10-28",
                                    "5ab9c9f", "5a55f3b")
    sm._promotion_commits.cache_clear()
    assert got == ("first real fix", "second real fix"), got
    # and the one-line title is still the first of them, for older clients
    sm._promotion_commits.cache_clear()
    with mock.patch.object(sm, "_git", lambda *a: (
            "first real fix\nsecond real fix\n" if "--no-merges" in a else "")):
        assert sm._promotion_title("selfmod/x-2026-10-28", "5ab9c9f", "5a55f3b") \
            == "first real fix"
    sm._promotion_commits.cache_clear()


def test_the_history_row_counts_commits_beyond_the_ones_it_shows():
    """A 30-commit branch must not push the next row off the panel, and "+N
    more" is a lie if the count is just the truncated list's length."""
    import neo.web.routes.selfmod as sm

    subjects = "\n".join(f"fix number {i}" for i in range(12))
    sm._promotion_commits.cache_clear()
    with mock.patch.object(sm, "_git",
                           lambda *a: subjects if "--no-merges" in a else ""):
        got = sm._promotion_commits("selfmod/x-2026-10-28", "aaa", "bbb")
    sm._promotion_commits.cache_clear()
    assert len(got) == 12
    assert sm._ROW_COMMITS < 12, "the cap must actually cap something here"
    # history() shows the cap but reports the true total
    assert len(got[:sm._ROW_COMMITS]) == sm._ROW_COMMITS


def test_the_history_route_hands_the_panel_the_commits_not_just_a_title(world, monkeypatch):
    """The helper is only half of it — /history has to ATTACH what it derives.
    Without this the route could quietly stop sending `commits` and the panel
    would fall straight back to one-line rows, which is the bug."""
    import asyncio
    import neo.web.routes.selfmod as sm

    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(sm, "_promoter", lambda: ep)
    monkeypatch.setattr(sm, "_require_super_admin", lambda request: (ALEX, None))
    monkeypatch.setattr(sm, "_promotion_commits",
                        lambda b, sha, prev: ("first real fix", "second real fix"))
    _ledger_row(ep, "selfmod/promote-cycle-time-2026-10-28", "a" * 40, "promoted",
                decided=int(time.time()))

    out = sm.history(object())

    row = out["promotions"][0]
    assert row["commits"] == ["first real fix", "second real fix"], row
    assert row["commit_count"] == 2
    assert row["title"] == "first real fix", "older clients still read `title`"


def test_the_recently_shipped_row_leads_with_the_branch_and_dims_what_never_shipped():
    """The UI half of misread A. Same branch, same subject, different outcome
    an hour apart — the row has to say which is which without being read
    word by word."""
    ui = (Path(__file__).resolve().parents[3] / "web" / "src"
          / "components" / "NeoUpdates.tsx").read_text()
    assert "{outcomeLabel(r.status)}" in ui, "the outcome must be named in words"
    assert "{r.branch}</code>" in ui, "the branch is the row's identity"
    assert "r.commit_count" in ui, "the row must say how many commits it carried"
    assert "r.commits!.join(' · ')" in ui, "subjects are secondary detail"
    assert "rowIsInert(r.status) && 'opacity-60'" in ui, \
        "a row that never shipped must not look like one that did"


def test_a_legacy_history_row_with_no_commits_still_renders():
    """Rows older than this change carry `title` and no `commits` — the panel
    must fall back to it rather than render a blank line."""
    ui = (Path(__file__).resolve().parents[3] / "web" / "src"
          / "components" / "NeoUpdates.tsx").read_text()
    assert "(r.title || null) &&" in ui, "legacy rows must keep their title"


def test_the_shipped_states_say_the_word_promoted():
    """Misread A's other half: neither screen contained the word Alex was
    looking for."""
    src = Path(__file__).resolve().parents[3] / "web" / "src"
    card = (src / "components" / "live" / "DraftCard.tsx").read_text()
    panel = (src / "components" / "NeoUpdates.tsx").read_text()
    assert "<b>Promoted</b> — live and healthy" in card, card[:0]
    assert "Shipped and healthy" not in card
    assert "<b className=\"text-sage-deep\">Promoted</b> — live and healthy." in panel
    assert "Shipped and healthy" not in panel


def test_a_borrowed_commit_subject_is_marked_as_one(world):
    """Misread B at the emitter. card_meta_for has no plain-language title to
    use, so it borrows the first commit subject — and must SAY it borrowed it,
    or the renderer cannot tell a description from a request."""
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    meta = ep.card_meta_for(branch)
    assert meta["title"] == "fix: a thing"
    assert meta["title_from"] == "commit"
    assert ep.plain_language_title(meta) is None, \
        "a commit subject must never be offered as the card's headline"


def test_a_title_written_for_the_card_survives_a_refresh(world):
    """The model's marker title is the plain-language line. `{**prev, **meta}`
    let card_meta_for's git fallback win on every refresh, so a card that said
    what it changes reverted to a raw commit subject."""
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    written = "Stop the disk reaper leaving its worktree behind"
    ep.post_approval_card(5, branch, extra={"title": written, "title_from": "request"})

    meta = ep.post_approval_card(5, branch)           # the gate's own refresh
    assert meta["title"] == written, meta
    assert meta["title_from"] == "request"


def test_a_legacy_card_title_is_judged_against_its_own_commits(world):
    """Cards predating `title_from` carry no provenance. A title that IS one
    of the card's commit subjects was borrowed; anything else was written."""
    ep, *_ = world
    borrowed = {"title": "fix: a thing", "commits": ["fix: a thing", "and another"]}
    written = {"title": "Stop the reaper stranding worktrees",
               "commits": ["fix: a thing", "and another"]}
    assert ep.plain_language_title(borrowed) is None
    assert ep.plain_language_title(written) == "Stop the reaper stranding worktrees"
    assert ep.plain_language_title({"title": "", "commits": []}) is None
    assert ep.plain_language_title({"title": "x", "title_from": "commit"}) is None


def test_the_card_headlines_the_change_not_the_commit():
    """Misread B at the renderer: a borrowed subject is demoted into a list
    that is LABELLED as commits, and the headline falls back to the branch."""
    src = Path(__file__).resolve().parents[3] / "web" / "src"
    card = (src / "components" / "live" / "DraftCard.tsx").read_text()
    lib = (src / "lib" / "selfmod.ts").read_text()
    assert "cardHeadline(branch," in card, "the headline must go through the helper"
    assert "'Commit' : 'Commits'" in card, "the subjects must be labelled as commits"
    assert "if (titleFrom === 'commit') return branchTitle(branch)" in lib
    assert "commits?.some(c => c.trim() === t)" in lib, \
        "legacy cards have no flag — a title that IS a subject was borrowed"


def test_the_marker_path_records_that_the_model_wrote_the_title():
    """neo/web/routes/tasks.py is the other emitter: when the DRAFT_CARD marker
    carries a title, that title IS the plain-language line and must be flagged
    as such, or the next --check refresh cannot tell it from a borrowed one."""
    body = (Path(__file__).resolve().parents[3] / "neo" / "web" / "routes"
            / "tasks.py").read_text()
    i = body.index('_filled = _ep.card_meta_for(')
    window = body[i:i + 900]
    assert '_filled["title"] = d["title"]' in window
    assert '_filled["title_from"] = "request"' in window, window[:400]


# --- approving one branch twice -----------------------------------------------
# A page that refreshed while a batch was mid-flight still offered Approve on
# the branch being shipped. Tapping it queued a second promotion, which took
# the deploy lock after the first had merged the branch and DELETED it on
# origin — so it died on `git fetch origin <branch>` and wrote a red refusal
# for a commit that had shipped nine seconds earlier.

def _ledger_row(ep, branch, sha, status, *, decided=None, age=0):
    conn = ep._conn()
    try:
        conn.execute(
            "INSERT INTO selfmod_promotions (branch, sha, approver, status,"
            " detail, created_at, decided_at) VALUES (?, ?, ?, ?, '', ?, ?)",
            (branch, sha, ALEX, status, int(time.time()) - age, decided))
        conn.commit()
    finally:
        conn.close()


def test_approving_a_branch_that_is_already_shipping_is_refused(world, monkeypatch):
    ep, origin, seed, deployed, _ = world
    branch, sha = _selfmod_branch(seed, origin)
    import neo.web.routes.selfmod as sm
    monkeypatch.setattr(sm, "_promoter", lambda: ep)
    _ledger_row(ep, branch, sha, "approved")          # the running promotion

    status, payload = sm._approve_branch(branch, sha, ALEX)

    assert status == 409
    assert payload["error"] == "already_shipping"
    assert sha[:12] in payload["detail"]


def test_a_settled_or_stale_approval_does_not_wedge_a_branch(world):
    """The guard reads 'a promotion is running', not 'this branch was ever
    approved'. A decided approval is over, and one that never reported an
    outcome must decay or the branch could never be approved again."""
    ep, origin, seed, deployed, _ = world
    import neo.web.routes.selfmod as sm

    _ledger_row(ep, "selfmod/settled", "a" * 40, "approved",
                decided=int(time.time()))
    assert sm._shipping_now(ep, "selfmod/settled") is None

    _ledger_row(ep, "selfmod/ghost", "b" * 40, "approved",
                age=sm._INFLIGHT_MAX_AGE_SECS + 60)
    assert sm._shipping_now(ep, "selfmod/ghost") is None

    _ledger_row(ep, "selfmod/live", "c" * 40, "approved")
    assert (sm._shipping_now(ep, "selfmod/live") or {})["sha"] == "c" * 40


def test_a_branch_that_already_shipped_is_superseded_not_refused(world, monkeypatch):
    ep, origin, seed, deployed, tmp_path = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "lock")
    branch, sha = _selfmod_branch(seed, origin)
    _ledger_row(ep, branch, sha, "promoted", decided=int(time.time()))
    _run("git", "push", "-q", "origin", "--delete", branch, cwd=seed)

    with pytest.raises(ep.PromotionSuperseded) as excinfo:
        ep.promote(branch, approver=ALEX)

    said = str(excinfo.value)
    assert "already shipped" in said and sha[:12] in said
    assert isinstance(excinfo.value, ep.PromotionRefused)   # still stops the run


def test_a_duplicate_inside_a_batch_lands_as_shipped_not_as_a_failure(world, monkeypatch):
    ep, origin, seed, deployed, tmp_path = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "lock")
    branch, sha = _selfmod_branch(seed, origin)
    _ledger_row(ep, branch, sha, "promoted", decided=int(time.time()))
    _ledger_row(ep, branch, sha, "approved")          # the duplicate tap
    _run("git", "push", "-q", "origin", "--delete", branch, cwd=seed)

    out = ep.promote_many([branch], approver=ALEX)

    assert out["ok"] is True, "an already-shipped branch is not a batch failure"
    assert out["superseded"] == 1 and out["promoted"] == 0
    conn = ep._conn()
    try:
        row = conn.execute(
            "SELECT status FROM selfmod_promotions WHERE branch = ?"
            " ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
    finally:
        conn.close()
    assert row[0] == "superseded", "a red 'refused' row would be a lie"


def test_the_panel_will_not_offer_a_button_for_a_branch_mid_promotion():
    """The UI half of the same rule: the row says what is happening instead of
    handing you a tap that cannot work."""
    ui = (Path(__file__).resolve().parents[3] / "web" / "src"
          / "components" / "NeoUpdates.tsx").read_text()
    assert "!b.shipping" in ui, "a shipping branch must not be _shippable()"
    assert "'Shipping…'" in ui
    assert "unauthorized > 0 || !!b.shipping" in ui, "button and checkbox both"
    # The word itself moved into lib/selfmod.ts with outcomeLabel;
    # what must hold is that the panel routes every status through it.
    assert "outcomeLabel(o.status)" in ui, "superseded must not render as a failure"
    lib = (Path(__file__).resolve().parents[3] / "web" / "src"
           / "lib" / "selfmod.ts").read_text()
    assert "'superseded') return 'Already shipped'" in lib
    assert "if (status === 'promoted') return 'text-sage-deep'" in lib


# --- "already running" when nothing is ----------------------------------------
# The screenshot: "A promotion of this branch is already running (<sha>…),
# approved by alex@" over a panel showing nothing running — because nothing
# was. Three separate things wrote that sentence, and each is fixed below.


def test_a_refused_single_promotion_closes_its_own_approval(world, monkeypatch, tmp_path):
    """The batch path has closed refused approvals since the ghost cards
    were fixed. The SINGLE promotion — the one the button launches — did not,
    so a refusal left the row 'approved' forever and the branch read as
    shipping for six hours. One branch was refused and the tap half an hour
    later was told a promotion was already running."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "lock")
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    # The gate refuses at the tests, exactly like the real one did.
    monkeypatch.setattr(ep, "_check_tests",
                        lambda s: (_ for _ in ()).throw(
                            ep.PromotionRefused("1 test(s) fail on this branch")))

    assert ep.main(["--branch", branch, "--approver", ALEX]) == 3

    conn = ep._conn()
    try:
        row = conn.execute(
            "SELECT status, decided_at FROM selfmod_promotions WHERE branch = ?"
            " ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
    finally:
        conn.close()
    assert row[0] == "refused", "a refusal must close the approval it consumed"
    assert row[1], "and stamp when it was decided, or it reads as in flight"

    import neo.web.routes.selfmod as sm
    monkeypatch.setattr(sm, "_promoter", lambda: ep)
    assert sm._shipping_now(ep, branch) is None, "the branch is not wedged"


def test_a_rollback_keeps_its_approval_for_a_retap(world, monkeypatch, tmp_path):
    """The one refusal that must NOT close its approval — the same exception
    the batch path makes, so a box that rolled back can be re-tapped."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "lock")
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}')
                        if not getattr(ep, "_sick", False) else (False, "no"))

    def sick(timeout=None):
        # healthy BEFORE (the pre-flight), unhealthy after the restart.
        sick.calls += 1
        return (True, '{"ok":true}') if sick.calls == 1 else (False, '{"ok":false}')
    sick.calls = 0
    monkeypatch.setattr(ep, "_healthy", sick)

    assert ep.main(["--branch", branch, "--approver", ALEX, "--skip-tests"]) == 3

    conn = ep._conn()
    try:
        rows = conn.execute(
            "SELECT status FROM selfmod_promotions WHERE branch = ?"
            " ORDER BY id", (branch,)).fetchall()
    finally:
        conn.close()
    assert "rolled_back" in [r[0] for r in rows]
    assert "refused" not in [r[0] for r in rows], (
        "a rollback records itself; a second 'refused' row would rewrite history")


def test_a_preview_never_writes_an_approval(world, monkeypatch, tmp_path):
    """--check on a branch that has fallen behind catches it up and reports on
    the merged head — but it must not INSERT an approval for that head. One
    such row (#98) is what the button then refused as 'already
    running' a minute later, for a promotion that never existed."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "lock")
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    _land_on_deploy(seed, "other.py", "meanwhile\n", "fix: landed first")

    out = ep.promote(branch, approver=ALEX, check_only=True, skip_tests=True)

    assert out["ok"] and out["checked_only"] is True
    assert out["sha"] != sha, "the preview still reports on the caught-up head"
    conn = ep._conn()
    try:
        rows = conn.execute(
            "SELECT sha, status, decided_at FROM selfmod_promotions"
            " WHERE branch = ? ORDER BY id", (branch,)).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1 and rows[0][0] == sha, (
        "a preview wrote an approval row: " + repr(rows))

    import neo.web.routes.selfmod as sm
    monkeypatch.setattr(sm, "_promoter", lambda: ep)
    flight = sm._shipping_now(ep, branch)
    assert flight is None or flight["sha"] == sha, (
        "a preview must not invent a promotion of the merged head")


def test_an_open_approval_with_no_promoter_alive_is_not_in_flight(world, monkeypatch, tmp_path):
    """The backstop for a run that dies without writing anything (killed,
    rebooted). The deploy lock is the liveness signal; past the launch grace,
    no live holder means no promotion, and the branch gets its button back
    in minutes instead of six hours."""
    ep, origin, seed, deployed, _ = world
    import neo.web.routes.selfmod as sm
    lock = tmp_path / "deploy.lock"
    monkeypatch.setattr(ep, "LOCK_PATH", lock)

    # Just launched: no lock yet, still guarded by the grace window.
    _ledger_row(ep, "selfmod/just-tapped", "d" * 40, "approved")
    assert (sm._shipping_now(ep, "selfmod/just-tapped") or {})["sha"] == "d" * 40

    # Older, and the lock is held by a process that is alive: still shipping.
    _ledger_row(ep, "selfmod/running", "e" * 40, "approved",
                age=sm._INFLIGHT_GRACE_SECS + 60)
    lock.write_text(f"selfmod/running pid={os.getpid()} since=1")
    assert (sm._shipping_now(ep, "selfmod/running") or {})["sha"] == "e" * 40

    # Older, and nothing holds the lock: the run is gone.
    lock.write_text("")
    assert sm._shipping_now(ep, "selfmod/running") is None
    lock.unlink()
    assert sm._shipping_now(ep, "selfmod/running") is None

    # A pid that no longer exists is not a promotion either.
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    lock.write_text(f"selfmod/running pid={dead.pid} since=1")
    assert sm._shipping_now(ep, "selfmod/running") is None


def test_another_branchs_promotion_does_not_resurrect_a_stale_approval(
        world, monkeypatch, tmp_path):
    """THE bug Alex saw: "still seeing this as stuck in shipping as other
    things are getting promoted successfully".

    The liveness check used to ask "is ANY promotion alive?" — so the instant
    a real promotion took the deploy lock, every stale approval on the box
    read as in flight again and its tile flipped back to SHIPPING. Between
    ships the same panel read correctly, which is why it looked like a
    phantom. Liveness is per-branch or it is not liveness.
    """
    ep, origin, seed, deployed, _ = world
    import neo.web.routes.selfmod as sm
    lock = tmp_path / "deploy.lock"
    monkeypatch.setattr(ep, "LOCK_PATH", lock)
    monkeypatch.setattr(sm, "_promoting_branches", lambda: frozenset())

    _ledger_row(ep, "selfmod/stale", "f" * 40, "approved",
                age=sm._INFLIGHT_GRACE_SECS + 3600)
    # A DIFFERENT branch is genuinely promoting, and its pid is alive.
    lock.write_text(f"selfmod/really-shipping pid={os.getpid()} since=1")
    assert sm._shipping_now(ep, "selfmod/stale") is None, (
        "one branch's lock must not vouch for another branch's approval")
    # ...and the branch that IS promoting still keeps its guard.
    _ledger_row(ep, "selfmod/really-shipping", "a" * 40, "approved",
                age=sm._INFLIGHT_GRACE_SECS + 60)
    assert (sm._shipping_now(ep, "selfmod/really-shipping") or {})["sha"] == "a" * 40


def test_a_queued_promotion_keeps_its_guard_before_it_wins_the_lock(
        world, monkeypatch, tmp_path):
    """A second tap QUEUES on the deploy lock and writes nothing anywhere for
    up to QUEUE_MAX_SECS — far past the 180s launch grace. The lock names the
    holder, not the waiter, so only the process list can see it. Without that
    the panel would offer the button again and the queued run would ship
    twice."""
    ep, origin, seed, deployed, _ = world
    import neo.web.routes.selfmod as sm
    lock = tmp_path / "deploy.lock"
    monkeypatch.setattr(ep, "LOCK_PATH", lock)
    lock.write_text(f"selfmod/holder pid={os.getpid()} since=1")

    _ledger_row(ep, "selfmod/waiting", "b" * 40, "approved",
                age=sm._INFLIGHT_GRACE_SECS + 600)
    monkeypatch.setattr(sm, "_promoting_branches", lambda: frozenset())
    assert sm._shipping_now(ep, "selfmod/waiting") is None
    # Now the queued engine process is visible in the process list.
    monkeypatch.setattr(sm, "_promoting_branches",
                        lambda: frozenset({"selfmod/waiting"}))
    assert (sm._shipping_now(ep, "selfmod/waiting") or {})["sha"] == "b" * 40
    # An unreadable /proc fails CLOSED — assume alive, keep the guard.
    monkeypatch.setattr(sm, "_promoting_branches", lambda: None)
    assert (sm._shipping_now(ep, "selfmod/waiting") or {})["sha"] == "b" * 40


def test_the_proc_scan_reads_the_engines_own_argv():
    """What counts as a promoter: this repo's engine, shipping (not --check),
    named by --branch or inside a --batch list. Run against real processes so
    the parsing is exercised, not a mock of it.

    Names are unique per case and membership is asserted rather than set
    equality — the suite starts real engine processes of its own, and this
    scan sees the whole machine."""
    import neo.web.routes.selfmod as sm
    eng = str(Path(sm.__file__).resolve().parents[3] / "tools" / "neo_promote.py")
    tag = f"selfmod/scan-{os.getpid()}"

    def scan(*extra):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)",
                              "--", eng, *extra])
        try:
            for _ in range(60):
                sm._proc_scan = (0.0, frozenset())      # defeat the TTL
                out = sm._promoting_branches()
                assert out is not None, "procfs must be readable in the test env"
                if any(x.startswith(tag) for x in out):
                    return out
                time.sleep(0.05)
            return out
        finally:
            p.terminate()
            p.wait()

    assert f"{tag}-one" in scan("--branch", f"{tag}-one")
    batch = scan("--batch", f"{tag}-a,{tag}-b")
    assert {f"{tag}-a", f"{tag}-b"} <= batch
    # A preview takes no lock and ships nothing.
    assert f"{tag}-prev" not in (scan("--branch", f"{tag}-prev", "--check") or set())
    # Something that merely mentions a branch is not the engine.
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)",
                          "--", "/bin/true", "--branch", f"{tag}-notengine"])
    try:
        time.sleep(0.3)
        sm._proc_scan = (0.0, frozenset())
        assert f"{tag}-notengine" not in (sm._promoting_branches() or set())
    finally:
        p.terminate()
        p.wait()
    sm._proc_scan = (0.0, frozenset())


@pytest.mark.parametrize("error,known", [
    (ProcessLookupError, True), (FileNotFoundError, True), (PermissionError, False)])
def test_a_program_that_ended_during_the_scan_hides_no_promotion(monkeypatch, error, known):
    """One that ended is no promotion; one that cannot be read might be."""
    import neo.web.routes.selfmod as sm
    monkeypatch.setattr(Path, "iterdir", lambda self: iter([Path("/proc/11"), Path("/proc/12")]))

    def read(self):
        if self.parent.name == "11":
            raise error(3, "gone")
        return b"python\0tools/neo_promote.py\0--branch\0selfmod/x\0"
    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(sm, "_proc_scan", (0.0, frozenset()))
    monkeypatch.setattr(sm, "_PROC_SCAN_TTL_SECS", -1)
    assert sm._promoting_branches() == (frozenset({"selfmod/x"}) if known else None)


def test_the_proc_scan_is_cached_across_a_listing(monkeypatch):
    """The panel polls every few seconds and asks about every pending branch.
    One walk answers the whole list; per-branch scanning would walk /proc a
    dozen times a poll to learn the same thing."""
    import neo.web.routes.selfmod as sm
    sm._proc_scan = (0.0, frozenset())
    walks = 0
    real = Path.iterdir

    def counting(self):
        nonlocal walks
        if str(self) == "/proc":
            walks += 1
        return real(self)

    monkeypatch.setattr(Path, "iterdir", counting)
    for _ in range(12):
        sm._promoting_branches()
    assert walks == 1, f"walked /proc {walks} times for one listing"
    sm._proc_scan = (0.0, frozenset())


def test_the_panel_keeps_watching_while_it_sits_idle():
    """The UI half. The panel read /pending once, at mount, so a promotion
    started anywhere else never appeared: the page showed the red
    "already running" banner AND a live Approve & ship button under it."""
    ui = (Path(__file__).resolve().parents[3] / "web" / "src"
          / "components" / "NeoUpdates.tsx").read_text()
    assert "LEDGER_POLL_MS" in ui and "IDLE_RELOAD_MS" in ui
    assert "ledgerMark(rows)" in ui, "the cheap poll is the ledger, not /pending"
    assert "_isAlreadyShipping(e)" in ui, (
        "'already shipping' answers the tap — it is not a red refusal")
    assert "cur.k === 'loading' ? { k: 'idle' } : cur" in ui, (
        "a background reload must not wipe a message the human has to read")
    assert "Shipping <code" in ui, "a run started elsewhere has to be visible"


def test_carrying_an_approval_forward_closes_the_row_it_came_from(world, monkeypatch, tmp_path):
    """The catch-up carry writes a second 'approved' row for the merged head.
    The row it was carried FROM stayed open forever, so a branch that shipped
    perfectly still left an approval with no outcome — in flight to every
    surface that reads one, and a dangling 'approved' line in the history."""
    ep, origin, seed, deployed, _ = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "lock")
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    _land_on_deploy(seed, "other.py", "meanwhile\n", "fix: landed first")
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))

    out = ep.promote(branch, approver=ALEX, skip_tests=True)
    assert out["ok"]

    conn = ep._conn()
    try:
        rows = conn.execute(
            "SELECT sha, status, decided_at FROM selfmod_promotions"
            " WHERE branch = ? ORDER BY id", (branch,)).fetchall()
    finally:
        conn.close()
    assert [r[1] for r in rows] == ["superseded", "promoted"], repr(rows)
    assert all(r[2] for r in rows), "both rows must carry a decided_at"

    import neo.web.routes.selfmod as sm
    monkeypatch.setattr(sm, "_promoter", lambda: ep)
    assert sm._shipping_now(ep, branch) is None, (
        "a shipped branch must not still read as in flight")


# ---------------------------------------------------------------------------
# The SPA rebuild. The web root serves a COMPILED bundle, so a promotion
# that merges web/ and restarts the services changes nothing a user can
# see. That extra vite+rsync step lived in prose, and prose got skipped twice
# in one week (the same voice fix shipped invisible two rounds
# running). These pin the behaviour that replaced the prose.
# ---------------------------------------------------------------------------

def _two_commits(ep, repo: Path, path: str) -> tuple[str, str]:
    """Commit a file at `path` in `repo`; return (parent_sha, head_sha)."""
    prev = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("x")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "change"],
                   check=True, capture_output=True)
    head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    return prev, head


def test_spa_rebuild_is_skipped_when_the_web_app_did_not_change(world):
    ep, _origin, _seed, deployed, _tmp = world
    prev, head = _two_commits(ep, deployed, "neo/core/backend_only.py")
    assert ep._spa_changed(prev, head) is False
    assert ep._rebuild_spa(prev, head) == "no SPA change"


def test_spa_change_is_detected(world):
    ep, _origin, _seed, deployed, _tmp = world
    prev, head = _two_commits(ep, deployed, "web/src/App.tsx")
    assert ep._spa_changed(prev, head) is True


def test_spa_rebuild_says_so_when_the_app_source_is_absent(world):
    """Staging boxes don't carry web/. That's a reported skip, not a
    silent one and not a crash."""
    ep, _origin, _seed, deployed, tmp_path = world
    prev, head = _two_commits(ep, deployed, "web/src/App.tsx")
    with mock.patch.object(ep, "SPA_DIR", tmp_path / "absent"):
        note = ep._rebuild_spa(prev, head)
    assert "NOT rebuilt" in note


def test_spa_rebuild_runs_build_then_rsync_to_the_web_root(world, tmp_path):
    ep, _origin, _seed, deployed, _tmp = world
    prev, head = _two_commits(ep, deployed, "web/src/App.tsx")
    spa = tmp_path / "web"
    spa.mkdir()
    (spa / "package.json").write_text("{}")
    dest = tmp_path / "webroot"
    ran = []

    def _fake_run(cmd, **kw):
        ran.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with mock.patch.object(ep, "SPA_DIR", spa), \
         mock.patch.object(ep, "SPA_DEST", dest), \
         mock.patch.object(ep, "_spa_changed", lambda *_: True), \
         mock.patch.object(ep.subprocess, "run", _fake_run):
        note = ep._rebuild_spa(prev, head)

    assert ran[0][:3] == ["npx", "vite", "build"]
    assert ran[1][0] == "rsync" and str(dest) in ran[1][-1]
    assert "SPA rebuilt" in note


def test_a_failed_spa_build_is_reported_not_silent_and_not_fatal(world, tmp_path):
    """The backend has already fast-forwarded by this point, so a frontend
    build failure must not roll working server code back — but it must never
    be invisible either. That combination is the whole design."""
    ep, _origin, _seed, deployed, _tmp = world
    prev, head = _two_commits(ep, deployed, "web/src/App.tsx")
    spa = tmp_path / "web"
    spa.mkdir()
    (spa / "package.json").write_text("{}")

    def _boom(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 1, "", "TS2322: type error")

    with mock.patch.object(ep, "SPA_DIR", spa), \
         mock.patch.object(ep, "_spa_changed", lambda *_: True), \
         mock.patch.object(ep.subprocess, "run", _boom):
        note = ep._rebuild_spa(prev, head)     # returns, does not raise

    assert "SPA REBUILD FAILED" in note
    assert "TS2322" in note


def test_notify_loops_run_under_the_service_env_from_the_env_file(monkeypatch, tmp_path):
    """Every promotion must notify an admin.

    The notifier decides whether a super admin has a reachable channel by
    probing os.environ (SLACK_BOT_TOKEN, the Graph creds) — but the gate is
    launched from bare shells, crons and the batch CLI, none of which carry
    the live services' secrets. Those live ONLY in the instance env file, which the
    engine never read. So every CLI-launched run concluded "no super admin
    has a reachable channel": ship notices silently vanished and one approval
    request declared it "would have waited forever".

    _service_env overlays the env file (paths.env_file()) around the notify loops only. Caller
    env always wins, and the overlay is fully restored afterwards — the test
    gate deliberately measures the CALLER's environment, and a persistent
    load would change what the gate tests mid-run.
    """
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    envf = tmp_path / "data" / "neo.env"
    monkeypatch.setenv("NEO_ENV_FILE", str(envf))
    neo_promote = _own_neo_promote()

    # No env file at all (fresh checkout, detached worktree): harmless.
    with neo_promote._service_env():
        pass

    envf.parent.mkdir(parents=True)
    envf.write_text(
        "# a comment\n"
        "SLACK_BOT_TOKEN=xoxb-from-file\n"
        "export QUOTED='keep me'\n"
        "ALREADY_SET=file-value\n"
        "not a key value line\n"
    )

    monkeypatch.setenv("ALREADY_SET", "caller-wins")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("QUOTED", raising=False)

    with neo_promote._service_env():
        assert os.environ["SLACK_BOT_TOKEN"] == "xoxb-from-file"
        assert os.environ["QUOTED"] == "keep me"
        assert os.environ["ALREADY_SET"] == "caller-wins", (
            "a value the caller exported must never be clobbered by the file")

    assert "SLACK_BOT_TOKEN" not in os.environ, (
        "the overlay leaked past the context manager — the test gate would "
        "stop measuring the caller's environment")
    assert "QUOTED" not in os.environ
    assert os.environ["ALREADY_SET"] == "caller-wins"


def test_service_env_lifts_the_outbound_send_block_that_silenced_every_notice(
        monkeypatch, tmp_path):
    """The channel probes were a red herring; env_guard was the killer.

    Every outbound send path calls env_guard.assert_can_send(), which raises
    unless VULCAN_ENV == "prod" — unset is the safe default so a staging box
    can never deliver real mail. VULCAN_ENV lives in the instance env file, loaded by
    the live services and by nothing else, so in a gate shell the notifier
    found 'email' available, tried it, and was blocked at the send. The
    exception is swallowed per-channel, so the run recorded notified=NOBODY
    with no notify_failed row to explain it (13 ships).

    Overlaying the env file restores VULCAN_ENV for the notify loops only.
    A caller that deliberately exported a different value still wins, so a
    staging promotion stays blocked.
    """
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    envf = tmp_path / "data" / "neo.env"
    monkeypatch.setenv("NEO_ENV_FILE", str(envf))
    neo_promote = _own_neo_promote()

    envf.parent.mkdir(parents=True)
    envf.write_text("VULCAN_ENV=prod\n")

    monkeypatch.delenv("VULCAN_ENV", raising=False)
    with neo_promote._service_env():
        assert os.environ["VULCAN_ENV"] == "prod"
    assert "VULCAN_ENV" not in os.environ

    monkeypatch.setenv("VULCAN_ENV", "staging")
    with neo_promote._service_env():
        assert os.environ["VULCAN_ENV"] == "staging", (
            "a staging box must stay send-blocked even though its .env is read")


def test_the_engine_never_shadows_the_tree_under_test():
    """Importing the engine must not change where anyone else's imports resolve.

    The engine needs the deployed tree importable to reach ``storage`` /
    ``workspace_guard`` / ``notify_user``. It used to get there with
    ``sys.path[:0] = [REPO, <a module subdir>]`` — a process-wide side effect
    that outlived the call. THIS test file imports the engine, and it runs
    inside the gate's own candidate suite, so from here on every test file
    collected after it resolved modules from the deployed tree rather than
    from the tree under test. A module the candidate ADDS then looks absent,
    and its tests fail for a reason that has nothing to do with the candidate:
    the gate was running candidate tests against DEPLOYED code (
    found by the first branch to add a new module).

    The invariant is narrow and checkable: whatever is already on the path
    stays exactly where it is.
    """
    neo_promote = _own_neo_promote(reload=False)

    before = list(sys.path)
    neo_promote._repo_importable()
    assert sys.path[:len(before)] == before, (
        "the engine PREPENDED its tree — anything already on sys.path, "
        "including the tree under test, is now shadowed by the deployed one"
    )
    assert str(neo_promote.REPO) in sys.path

    # ...and saying it twice does not say it twice.
    settled = list(sys.path)
    neo_promote._repo_importable()
    assert sys.path == settled


def test_the_baseline_cache_sweeps_its_own_stale_entries(monkeypatch, tmp_path):
    """Nothing else would ever delete these. Root has been filled by exactly
    this shape twice in October (retained pytest tmpdirs on the 22nd, leaked
    sqlite files on the 26th), so the writer prunes what can no longer hit."""
    import importlib
    monkeypatch.setenv("NEO_HOME", str(tmp_path))
    monkeypatch.setenv("ECHO_PROMOTE_BASELINE_CACHE", str(tmp_path / "bcache"))
    neo_promote = _own_neo_promote()

    neo_promote.BASELINE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ancient = neo_promote.BASELINE_CACHE_DIR / f"{'9' * 40}.json"
    ancient.write_text("{}")
    os.utime(ancient, (1, 1))

    neo_promote._baseline_cache_write("7" * 40, set())

    assert not ancient.exists(), "a cache entry that can never hit again stayed"
    assert (neo_promote.BASELINE_CACHE_DIR / f"{'7' * 40}.json").exists(), (
        "the sweep must not eat the entry it just wrote")


def test_check_posts_the_card_BEFORE_running_the_gates(world, monkeypatch):
    """The card appears when the check STARTS, not only when it ends. A full
    gate run takes ~20 minutes behind a serialized slot, and a thread that
    shows nothing for all of it reads as a system that silently stopped —
    and a killed check would leave no card at all. The verdict then refreshes
    the same card rather than leaving it wearing "running" forever."""
    ep, origin, seed, deployed, tmp = world
    branch, _sha = _selfmod_branch(seed, origin,
                                   name="selfmod/card-first-2026-10-28")

    order = []
    monkeypatch.setattr(
        ep, "post_approval_card",
        lambda task, br, sha=None, commits=None, extra=None:
            order.append(("card", (extra or {}).get("check_status"))))
    monkeypatch.setattr(
        ep, "promote",
        lambda *a, **k: (order.append(("gates",)),
                         {"ok": True, "sha": "x", "blocked_on": "approval"})[1])

    assert ep.main(["--branch", branch, "--check", "--task", "7"]) == 0
    assert order[0] == ("card", "running"), (
        "the card must be in the thread before the gates start grinding")
    assert ("gates",) in order
    assert order[-1] == ("card", "passed"), (
        "the verdict must refresh the pre-posted card")


# --------------------------------------------------------------------------- #
# A refusal must be reproducible                                  #
# --------------------------------------------------------------------------- #
#
# The gate measures the candidate ONCE, inside a 2,300-test run, on a shared
# 2-core box, and compares it against a CACHED measurement of the deploy
# branch. For a deterministic suite that is fine. This repo's Layer-2 tests
# drive live backends, and once two of them went red inside gate
# runs while passing 4/4 when re-run minutes later on both trees — so one
# unlucky roll, frozen in the baseline cache, refused four different branches
# in ninety minutes and nothing could ship off the box.
#
# So a candidate-only failure is re-measured before it becomes a refusal.
# These tests pin BOTH directions: what gets forgiven, and — more
# importantly — that a real regression still refuses.

def _confirm_env(monkeypatch, tmp_path, *, suite_runs):
    """neo_promote with _failures_at replaced by a scripted sequence.

    ``suite_runs`` maps a label to the failures that run returns, so a test
    can say "the full candidate run saw X, the confirmation run saw Y".
    """
    neo_promote = _slot_env(monkeypatch, tmp_path)
    seen = []

    def _fake(commit, label, *, only_files=None, slot_queue_max=None, suites=None):
        seen.append({"commit": commit, "label": label, "files": only_files})
        return set(suite_runs.get(label, set()))

    monkeypatch.setattr(neo_promote, "_failures_at", _fake)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "a" * 40)
    return neo_promote, seen


FLAKE = "neo/tests/integration/test_real_claude_sdk.py::test_real_sdk_query_makes_a_tool_call"
REAL = "neo/web/tests/test_thing.py::test_the_branch_broke_this"


def test_a_candidate_failure_that_does_not_reproduce_is_not_a_refusal(
        monkeypatch, tmp_path):
    """The live-SDK case, exactly: red in the suite run, green when re-run
    on the same candidate. The gate cannot attribute to a branch a failure
    it cannot make happen twice on that branch."""
    neo_promote, seen = _confirm_env(monkeypatch, tmp_path, suite_runs={
        "baseline": set(),
        "candidate": {FLAKE},
        "confirm-candidate": set(),       # passes on re-run
    })

    out = neo_promote._check_tests("b" * 40)

    assert "unconfirmed" in out, out
    assert [s["label"] for s in seen] == [
        "baseline", "candidate", "confirm-candidate"]
    assert seen[-1]["files"] == [FLAKE.split("::")[0]], (
        "the confirmation pass must re-run only the suspect FILES — "
        "re-running three suites to check two ids is how the gate got slow")


def test_a_reproducible_candidate_failure_still_refuses(monkeypatch, tmp_path):
    """THE GUARANTEE. Forgiving a failure for being inconvenient is how a
    gate becomes decorative — a failure that happens again, on the
    candidate, and not at the deploy commit, is a refusal."""
    neo_promote, seen = _confirm_env(monkeypatch, tmp_path, suite_runs={
        "baseline": set(),
        "candidate": {REAL},
        "confirm-candidate": {REAL},      # happens again
        "confirm-baseline": set(),        # and not on the deploy tree
    })

    with pytest.raises(neo_promote.PromotionRefused) as got:
        neo_promote._check_tests("b" * 40)

    assert REAL in str(got.value)
    assert "fail again when re-run" in str(got.value)
    assert got.value.new_failures == {"web": [REAL]}


def test_a_failure_that_also_fails_at_the_deploy_commit_is_pre_existing(
        monkeypatch, tmp_path):
    """The cached baseline said this passes on the deploy branch. Measured
    again, it does not — so it was never this branch's doing."""
    neo_promote, seen = _confirm_env(monkeypatch, tmp_path, suite_runs={
        "baseline": set(),
        "candidate": {FLAKE},
        "confirm-candidate": {FLAKE},
        "confirm-baseline": {FLAKE},
    })

    out = neo_promote._check_tests("b" * 40)
    assert "unconfirmed" in out, out
    assert [s["label"] for s in seen][-2:] == [
        "confirm-candidate", "confirm-baseline"]


def test_a_disproved_baseline_cache_entry_is_deleted(monkeypatch, tmp_path):
    """Otherwise the same frozen lie refuses the NEXT branch too — which is
    precisely what happened four times in one day."""
    neo_promote, _ = _confirm_env(monkeypatch, tmp_path, suite_runs={
        "candidate": {FLAKE},
        "confirm-candidate": {FLAKE},
        "confirm-baseline": {FLAKE},
    })
    neo_promote._baseline_cache_write("a" * 40, set())
    assert neo_promote._baseline_cache_read("a" * 40) == set()

    neo_promote._check_tests("b" * 40)

    assert neo_promote._baseline_cache_read("a" * 40) is None, (
        "a baseline the confirmation pass disproved must not be reused")


def test_a_confirmation_pass_that_cannot_run_believes_the_first_measurement(
        monkeypatch, tmp_path):
    """FAIL CLOSED. A hung or unrunnable confirmation must not become a way
    to wave a broken branch through; it degrades to the old behaviour."""
    neo_promote = _slot_env(monkeypatch, tmp_path)

    def _fake(commit, label, *, only_files=None, slot_queue_max=None, suites=None):
        if only_files is not None:
            raise neo_promote.PromotionRefused("suite did not finish")
        return {REAL} if label == "candidate" else set()

    monkeypatch.setattr(neo_promote, "_failures_at", _fake)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "a" * 40)

    with pytest.raises(neo_promote.PromotionRefused) as got:
        neo_promote._check_tests("b" * 40)
    assert REAL in str(got.value)


def test_a_clean_candidate_never_triggers_a_confirmation_run(
        monkeypatch, tmp_path):
    """The confirmation pass costs real minutes. It must only happen on the
    rare path where the gate is about to say no."""
    neo_promote, seen = _confirm_env(monkeypatch, tmp_path, suite_runs={
        "baseline": {FLAKE}, "candidate": {FLAKE}})

    out = neo_promote._check_tests("b" * 40)
    assert "no new failures" in out
    assert [s["label"] for s in seen] == ["baseline", "candidate"]


def test_the_confirmation_pass_narrows_but_never_substitutes(monkeypatch, tmp_path):
    """only_files is a NARROWING of the same measurement. If the full
    candidate run were ever replaced by it, the gate would only ever look at
    files that already failed — and could not see a branch that broke
    something else."""
    import inspect
    neo_promote = _own_neo_promote(reload=False)
    src = inspect.getsource(neo_promote._check_tests)
    assert 'only_files' not in src, (
        "_check_tests must measure the candidate in FULL; narrowing belongs "
        "to the confirmation pass alone")
    # Narrowed by LEGS (the tiered gate), never by files.
    assert '_failures_at(candidate, "candidate", suites=legs)' in src


def test_a_confirmation_run_waits_its_turn_and_reports_often(monkeypatch, tmp_path):
    """The confirmation pass used to DEGRADE after its short queue — run
    unserialised at full priority — which is one of the doors the overload
    box-freeze came through. Nothing runs unserialised any more: its short
    ``queue_max`` is now the CADENCE of its still-waiting status updates, so
    the person waiting on a refusal can at least see why it is slow."""
    import threading
    neo_promote = _slot_env(monkeypatch, tmp_path, queue_max="3600")
    events = []
    monkeypatch.setattr(neo_promote, "_audit",
                        lambda ev, **f: events.append(ev))
    held = neo_promote._test_slot("other", "deadbeefcafe")
    held.__enter__()
    got = []

    def confirm():
        with neo_promote._test_slot("confirm-candidate", "c0ffee" * 6,
                                     queue_max=0.2) as h:
            got.append(h)

    t = threading.Thread(target=confirm)
    t.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline and events.count("tests_still_queued") < 2:
            time.sleep(0.02)
        assert events.count("tests_still_queued") >= 2, (
            "the short queue_max must mean frequent status updates, not a "
            "licence to run unserialised")
        assert not got, (
            "the confirmation ran while another suite held the slot — the "
            "unserialised degrade is back")
    finally:
        held.__exit__(None, None, None)
    t.join(timeout=10)
    assert not t.is_alive() and got == [True], (
        "once the slot freed, the confirmation must take it and run")


def test_the_confirmation_pass_asks_for_the_bounded_wait(monkeypatch, tmp_path):
    """Wiring, not behaviour: the bound above only helps if the confirmation
    pass actually asks for it."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    asked = []

    def _fake(commit, label, *, only_files=None, slot_queue_max=None, suites=None):
        asked.append(slot_queue_max)
        return {REAL}

    monkeypatch.setattr(neo_promote, "_failures_at", _fake)
    neo_promote._confirm_new_failures("b" * 40, "a" * 40, [REAL])
    assert asked and all(q == neo_promote.CONFIRM_QUEUE_MAX_SECS for q in asked), (
        f"confirmation runs queued with {asked!r}")
    # Compared against the SHIPPED default, not TEST_QUEUE_MAX_SECS — the
    # slot fixture overrides that to 60s to keep these tests fast, so the
    # comparison would be measuring the harness.
    assert neo_promote.CONFIRM_QUEUE_MAX_SECS <= 300, (
        "a confirmation that queues for minutes is a hang to the person "
        "waiting on the refusal")


def test_a_full_measurement_still_waits_its_turn(monkeypatch, tmp_path):
    """The bound is for the confirmation pass ALONE. If the full run stopped
    queueing, four lanes would again put six pytest processes on two cores —
    the thing the slot exists to prevent."""
    import inspect
    neo_promote = _own_neo_promote(reload=False)
    src = inspect.getsource(neo_promote._check_tests)
    assert "slot_queue_max" not in src, (
        "the baseline/candidate measurements must keep the full queue")


# --- an environmental refusal must not burn the tap ---------------
#
# Row 495: a dirty deployed tree made the ff-merge refuse, and the handler
# flipped Alex's approval to 'refused' — so the follow-up run, on the SAME
# approved sha, then refused for want of an approval. The box said no; the
# branch was never judged. A box-state refusal records itself as its own row
# and leaves the approval open for the retry. A CODE refusal (tests,
# provenance) still burns the tap, which is the correct cost.

def _promo_rows(tmp):
    import sqlite3
    conn = sqlite3.connect(str(tmp / "promote.db"))
    try:
        return conn.execute(
            "SELECT id, status, detail FROM selfmod_promotions ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def test_a_dirty_deploy_tree_refusal_keeps_the_approval_open(world, monkeypatch):
    ep, origin, seed, deployed, tmp = world
    # This refusal is environmental, so main() arms the delayed retry. Record
    # it: the real one is a detached command that outlives this test.
    armed = []
    monkeypatch.setattr(ep, "_spawn_detached",
                        lambda argv, *, delay: armed.append(argv) or 4242)
    branch, sha = _selfmod_branch(seed, origin,
                                  name="selfmod/burned-tap-2026-10-28")
    rid = ep.record_approval(branch, sha, ALEX)

    # The exact box state: an uncommitted edit to a tracked file
    # the merge would overwrite.
    (deployed / "app.py").write_text("drift the deploy never committed\n")

    assert ep.main(["--branch", branch, "--skip-tests",
                    "--approver", ALEX]) == 3
    assert len(armed) == 1 and armed[0][armed[0].index("--branch") + 1] == branch

    rows = {r[0]: r for r in _promo_rows(tmp)}
    assert rows[rid][1] == "approved", (
        "the tap was consumed by a refusal that never judged the branch")
    ledger = [r for r in rows.values() if r[1] == "refused"]
    assert ledger and "approval row" in (ledger[-1][2] or ""), (
        "the environmental refusal must still be visible as its own row")


def test_a_code_gate_refusal_still_burns_the_approval(world, monkeypatch):
    """THE COUNTERWEIGHT. The branch itself was judged and found wanting —
    re-shipping that needs a fresh tap (the ghost cards)."""
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin,
                                  name="selfmod/really-broken-2026-10-28")
    rid = ep.record_approval(branch, sha, ALEX)

    def _fail(*a, **k):
        raise ep.PromotionRefused("1 test(s) fail on this branch that pass")
    monkeypatch.setattr(ep, "_check_tests", _fail)

    assert ep.main(["--branch", branch, "--approver", ALEX]) == 3

    rows = {r[0]: r for r in _promo_rows(tmp)}
    assert rows[rid][1] == "refused", (
        "a test-gate refusal must still close the approval it was shipped on")


# --- the engine's death must not strand a finished merge ----------
#
# The engine restarts the unit its own cgroup lives in, dies with it, and the
# merge it already made is stranded: units after it never restart, origin is
# never pushed, the approval row stays open, the lock is held by a dead pid.
# So promote() writes a FINISH PLAN before the restarts, deletes it on every
# path it survives, and `--finish-pending` (run by postdeploy_smoke.sh from
# the NEW instance, which by construction survived) completes a stranded one.

def _plan_env(ep, tmp, monkeypatch):
    monkeypatch.setattr(ep, "FINISH_PLAN_PATH", tmp / "finish.json")
    monkeypatch.setattr(ep, "LOCK_PATH", tmp / "promote.lock")
    monkeypatch.setattr(ep, "FINISH_GRACE_SECS", 0)
    monkeypatch.setattr(ep, "_my_host_unit", lambda: None)


def test_finish_pending_is_a_noop_with_nothing_stranded(world, monkeypatch):
    ep, origin, seed, deployed, tmp = world
    _plan_env(ep, tmp, monkeypatch)
    assert ep.finish_pending() == 0


def test_a_fresh_plan_is_left_for_the_living_engine(world, monkeypatch):
    """postdeploy_smoke fires on EVERY restart — including the ones a healthy
    engine is performing right now. Younger than the grace window means the
    engine is presumed alive and the plan is not touched."""
    ep, origin, seed, deployed, tmp = world
    _plan_env(ep, tmp, monkeypatch)
    monkeypatch.setattr(ep, "FINISH_GRACE_SECS", 3600)
    (tmp / "finish.json").write_text(json.dumps(
        {"branch": "selfmod/x", "sha": "y", "ts": time.time()}))
    assert ep.finish_pending() == 0
    assert (tmp / "finish.json").exists()


def test_finish_pending_completes_a_stranded_promotion(world, monkeypatch):
    """A stranded promotion: merge landed, engine dead, lock
    held by a dead pid, approval open, origin behind."""
    ep, origin, seed, deployed, tmp = world
    _plan_env(ep, tmp, monkeypatch)
    branch, sha = _selfmod_branch(seed, origin,
                                  name="selfmod/stranded-2026-10-28")
    rid = ep.record_approval(branch, sha, ALEX)
    prev = _run("git", "rev-parse", "HEAD", cwd=deployed)
    _run("git", "fetch", "-q", "origin", branch, cwd=deployed)
    _run("git", "merge", "-q", "--ff-only", sha, cwd=deployed)
    (tmp / "promote.lock").write_text(f"{branch} pid=999999 since=0")
    (tmp / "finish.json").write_text(json.dumps({
        "branch": branch, "sha": sha, "prev": prev, "approval_id": rid,
        "approver": ALEX, "test_note": "tests skipped", "spa_note": "no SPA",
        "units_remaining": [], "ts": 1, "engine_pid": 999999,
    }))

    assert ep.finish_pending() == 0

    rows = {r[0]: r for r in _promo_rows(tmp)}
    assert rows[rid][1] == "promoted", "the open approval was never settled"
    assert "recovered" in (rows[rid][2] or "")
    assert _run("git", "rev-parse", "deploy", cwd=origin) == sha, (
        "origin's deploy branch was never pushed")
    assert branch not in _run("git", "branch", "--list", branch, cwd=origin), (
        "the merged selfmod branch survived on origin")
    assert not (tmp / "finish.json").exists()
    assert not (tmp / "promote.lock").exists(), "the dead pid's lock remains"


def test_a_surviving_engine_leaves_no_plan_behind(world, monkeypatch):
    """The plan is a parachute for the DEAD-engine path only. An engine that
    completes its own promotion must delete it, or the next unit restart
    would 'recover' a promotion that already finished."""
    ep, origin, seed, deployed, tmp = world
    _plan_env(ep, tmp, monkeypatch)
    branch, sha = _selfmod_branch(seed, origin,
                                  name="selfmod/survivor-2026-10-28")
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda on_unit_done=None: None)
    out = ep.promote(branch, skip_tests=True)
    assert out["ok"]
    assert not (tmp / "finish.json").exists()


def test_the_engines_own_host_unit_restarts_last(world, monkeypatch):
    """Restarting our own unit kills the engine mid-sequence; everything
    that can happen while we are alive must happen first."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "_my_host_unit", lambda: "neo-sessions")
    monkeypatch.setattr(ep, "SERVICES",
                        ["neo-web", "neo-sessions", "neo-slack"])
    seen = []

    def _fake_run(args, **kw):
        seen.append(args)
        return mock.Mock(returncode=0, stdout="active", stderr="")
    monkeypatch.setattr(ep.subprocess, "run", _fake_run)

    ep._restart()
    restarted = [a[-1] for a in seen if a[:3] == ["sudo", "-n", "systemctl"]]
    assert restarted == ["neo-web", "neo-slack", "neo-sessions"], restarted


def test_a_green_check_is_not_remeasured_by_the_ship(monkeypatch, tmp_path):
    """A green --check followed by the tap used to run the same ~20-minute
    measurement twice on the SAME sha, back to back. The
    candidate measurement is now cached by sha, so the ship run after a green
    check re-measures nothing. Safe because the approval is pinned to the
    exact sha: anything new makes a new sha and misses the cache."""
    neo_promote, seen = _confirm_env(monkeypatch, tmp_path, suite_runs={
        "baseline": set(), "candidate": set()})

    out1 = neo_promote._check_tests("b" * 40)
    assert "no new failures" in out1
    measured = len(seen)
    assert measured == 2, [s["label"] for s in seen]

    out2 = neo_promote._check_tests("b" * 40)
    assert "no new failures" in out2
    assert len(seen) == measured, (
        "the second run re-measured a sha the first had just measured: "
        + str([s["label"] for s in seen]))


def test_a_forgiven_flake_is_not_resuspected_by_the_ship(monkeypatch, tmp_path):
    """The confirmation pass forgave a flake; the cached candidate entry must
    carry the CORRECTED measurement, or the ship's cache hit replays the
    whole suspicion (and its confirmation runs) a second time."""
    neo_promote, seen = _confirm_env(monkeypatch, tmp_path, suite_runs={
        "baseline": set(),
        "candidate": {FLAKE},
        "confirm-candidate": set(),
    })
    out1 = neo_promote._check_tests("b" * 40)
    assert "unconfirmed" in out1
    measured = len(seen)

    out2 = neo_promote._check_tests("b" * 40)
    assert "no new failures" in out2
    assert len(seen) == measured, [s["label"] for s in seen]


# --- the gate under five minutes ----------------------------------------------
#
# A full gate run cost 40-50 minutes, essentially all of it pytest, which made
# the most valuable gate the one people routed around. Three changes, each
# measured here rather than read off the source.


def test_a_shipped_promotion_seeds_the_next_gates_baseline(world, monkeypatch):
    """The baseline is the deploy head, and every promotion moves it — so
    each gate re-measured three suites from cold for a tree the promotion
    before it had just measured. A fast-forward makes the new head EXACTLY
    the candidate sha, so the candidate run is the next baseline.

    The cache entry the check wrote is deliberately destroyed mid-promotion
    here: a card can sit waiting for a tap for hours and the sweep-on-write
    takes entries that old, so the seeding has to come from the measurement
    the engine is still holding, not from the file.
    """
    ep, origin, seed, deployed, _tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)

    known = {"neo/web/tests/test_old.py::test_already_broken"}
    monkeypatch.setattr(ep, "_failures_at",
                        lambda commit, label, **kw: set(known))

    def _restart_and_sweep():
        for stale in ep.BASELINE_CACHE_DIR.glob("*.json"):
            stale.unlink()

    monkeypatch.setattr(ep, "_restart", _restart_and_sweep)

    out = ep.promote(branch, approver=ALEX)
    assert out["ok"] and out["sha"] == sha

    assert ep._baseline_cache_read(sha) == known, (
        "the head this promotion created has no baseline, so the next gate "
        "pays for a full three-suite run to re-learn what this one just "
        "measured"
    )


def test_the_seeded_baseline_is_what_the_next_gate_actually_reads(
        monkeypatch, tmp_path):
    """Seeding is only worth anything if _baseline_failures takes the hit."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    known = {"neo/web/tests/test_old.py::test_already_broken"}
    neo_promote._LAST_CANDIDATE_MEASUREMENT = ("a" * 40, set(known))
    assert neo_promote._seed_baseline_from_shipped("a" * 40) is True

    def _never(commit, label, **kw):
        raise AssertionError(f"re-measured {label} at {commit[:12]}")

    monkeypatch.setattr(neo_promote, "_failures_at", _never)
    assert neo_promote._baseline_failures("a" * 40) == known


def test_seeding_a_sha_nobody_measured_is_a_no_op(monkeypatch, tmp_path):
    """It must never invent a baseline. A sha with no measurement behind it
    returns False and writes nothing, so the next gate measures it properly
    instead of shipping against a fiction."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    neo_promote._LAST_CANDIDATE_MEASUREMENT = ("a" * 40, set())
    assert neo_promote._seed_baseline_from_shipped("b" * 40) is False
    assert neo_promote._baseline_cache_read("b" * 40) is None


def test_the_suite_legs_run_one_at_a_time_by_default(monkeypatch, tmp_path):
    """One suite at a time, box-wide, is the rule — the serving app owns the
    cores. Seen once: the then-default parallel legs (xdist on top)
    put three full-priority suites on the serving box, froze the app,
    and got the engine killed mid-gate."""
    import threading

    monkeypatch.delenv("ECHO_PROMOTE_PARALLEL_SUITES", raising=False)
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")

    inside = []
    peak = [0]
    guard = threading.Lock()

    class _R:
        stdout = "1 passed in 1s\n"
        stderr = ""

    def _fake_run(argv, **kw):
        with guard:
            inside.append(argv)
            peak[0] = max(peak[0], len(inside))
        time.sleep(0.05)
        with guard:
            inside.pop()
        return _R()

    monkeypatch.setattr(neo_promote.subprocess, "run", _fake_run)
    neo_promote._failures_at("deadbeef", "probe")

    assert peak[0] == 1, (
        f"{peak[0]} legs ran at once by default — the 2026-10-29 freeze "
        "mode is back")


def test_parallel_legs_are_opt_in_for_boxes_that_do_not_serve(
        monkeypatch, tmp_path):
    """A dedicated gate box (staging, CI) may still buy the wall-clock win —
    explicitly, never as the default on a box that serves traffic."""
    import threading

    monkeypatch.setenv("ECHO_PROMOTE_PARALLEL_SUITES", "1")
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")

    class _R:
        stdout = "1 passed in 1s\n"
        stderr = ""

    inside = []
    peak = [0]
    guard = threading.Lock()

    def _fake_run(argv, **kw):
        with guard:
            inside.append(argv)
            peak[0] = max(peak[0], len(inside))
        time.sleep(0.2)
        with guard:
            inside.pop()
        return _R()

    monkeypatch.setattr(neo_promote.subprocess, "run", _fake_run)
    neo_promote._failures_at("deadbeef", "probe")

    assert peak[0] == len(neo_promote.SUITES), (
        f"only {peak[0]} leg(s) were ever in flight at once — the suites are "
        "still running one after another"
    )


def test_a_failing_leg_does_not_orphan_the_others(monkeypatch, tmp_path):
    """The refusal is raised only after EVERY leg has been gathered. Raising
    on the first bad leg would leave live pytest processes inside the
    worktree the `finally` is about to delete."""
    import threading

    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")

    finished = []
    guard = threading.Lock()

    def _fake_run(argv, **kw):
        if "neo/web/tests/" in argv:
            raise FileNotFoundError("no venv")
        time.sleep(0.15)
        with guard:
            finished.append(argv)

        class _R:
            stdout = ""
            stderr = ""
        return _R()

    monkeypatch.setattr(neo_promote.subprocess, "run", _fake_run)
    with pytest.raises(neo_promote.PromotionRefused, match="no venv at"):
        neo_promote._failures_at("deadbeef", "probe")

    assert len(finished) == len(neo_promote.SUITES) - 1, (
        "the refusal was raised while sibling legs were still running"
    )


def test_the_gate_pins_its_suite_env_instead_of_inheriting_it(
        monkeypatch, tmp_path):
    """The suite env was dict(os.environ) of whatever launched the engine, so
    the same commit measured differently from a card tap, a terminal and the
    FIFO. Seen once: the card-tap path did not export VULCAN_MULTI_USER and
    a dozen web tests that read it ambiently failed inside the gate and
    nowhere else — a refusal the branch could not reproduce."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    for var in neo_promote.GATE_PINNED_ENV:
        monkeypatch.delenv(var, raising=False)
    for var in neo_promote.GATE_DROPPED_ENV:
        monkeypatch.setenv(var, "inherited-from-the-launcher")

    seen = {}

    class _R:
        stdout = ""
        stderr = ""

    def _fake_run(argv, **kw):
        seen.update(kw["env"])
        return _R()

    monkeypatch.setattr(neo_promote.subprocess, "run", _fake_run)
    neo_promote._failures_at("deadbeef", "probe")

    for var, value in neo_promote.GATE_PINNED_ENV.items():
        assert seen.get(var) == value, (
            f"{var} reached the suite as {seen.get(var)!r}: the gate's "
            "answer still depends on who launched it"
        )
    assert seen["VULCAN_ENV"] == "test", "outbound sends must stay disarmed"
    # The one that looks like it belongs on the other list. The incident was
    # the gate NOT exporting it, so "pin it to 1" is the obvious fix — and
    # measured that pin turns three passing core tests red
    # (the web integrations-route tests) while changing nothing in the web app.
    # Absent is the value that is both reproducible and green.
    assert "VULCAN_MULTI_USER" in neo_promote.GATE_DROPPED_ENV
    assert "VULCAN_MULTI_USER" not in neo_promote.GATE_PINNED_ENV, (
        "pinning this ON was tried and measured: it makes the gate refuse "
        "branches for three core tests that pass everywhere else")
    for var in neo_promote.GATE_DROPPED_ENV:
        assert var not in seen, (
            f"{var} was inherited into the suite: its mere presence changes "
            "what the gate measures"
        )


def test_each_leg_keeps_its_own_log(monkeypatch, tmp_path):
    """The measurement runs in a worktree the `finally` deletes, and with the
    legs interleaved a single merged stream would be unreadable. One file per
    leg, outliving the worktree."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    monkeypatch.setattr(neo_promote, "LEG_LOG_DIR", tmp_path / "legs")

    class _R:
        stdout = "FAILED neo/web/tests/test_a.py::test_one - boom\n"
        stderr = ""

    monkeypatch.setattr(neo_promote.subprocess, "run", lambda *a, **k: _R())
    neo_promote._failures_at("deadbeefcafe1234", "candidate")

    logs = sorted(p.name for p in (tmp_path / "legs").iterdir())
    assert logs == sorted(
        f"deadbeefcafe-candidate-{suite}.log"
        for suite, _t, _c in neo_promote.SUITES), logs
    assert "test_one" in (tmp_path / "legs" / logs[0]).read_text()


def test_xdist_is_used_only_where_the_suite_was_measured_clean(
        monkeypatch, tmp_path):
    """-n auto took the web leg from 669s to 153s and core from 267s to 56s,
    each with an IDENTICAL failing-id set — which is the whole reason the
    gate can finish in minutes. voice is not on the list: at 70s it
    is never the long pole, so there is nothing to win and no reason to take
    the risk. Membership means measured, not assumed."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    monkeypatch.setattr(neo_promote, "_venv_has_xdist", lambda py: True)

    class _R:
        stdout = ""
        stderr = ""

    seen = {}

    def _fake_run(argv, **kw):
        # Inspect only the pytest half: the resource-cap prefix carries its
        # own "-n" (nice -n 19) and must not read as xdist.
        tail = list(argv[argv.index("pytest"):])
        for suite, _t, _c in neo_promote.SUITES:
            if any(a.startswith(suite) or (suite == "voice"
                                           and a == "tests/") for a in tail):
                seen[suite] = tail
                break
        return _R()

    monkeypatch.setattr(neo_promote.subprocess, "run", _fake_run)
    neo_promote._failures_at("deadbeef", "candidate")

    assert neo_promote.XDIST_SUITES == {
        "web": "auto", "core": "auto"}, (
        "a suite joins this list only after being measured clean under it")
    for suite, tail in seen.items():
        if suite in neo_promote.XDIST_SUITES:
            assert "-n" in tail, f"{suite} should run under xdist"
        else:
            assert "-n" not in tail, (
                f"{suite} was parallelised without being measured clean "
                "under -n auto")


def test_the_confirmation_pass_does_not_pay_for_xdist_workers(
        monkeypatch, tmp_path):
    """The narrowed re-run is a handful of files; spinning up eight workers
    costs more than it saves."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    monkeypatch.setattr(neo_promote, "_venv_has_xdist", lambda py: True)

    class _R:
        stdout = ""
        stderr = ""

    seen = []

    def _fake_run(argv, **kw):
        seen.append(list(argv[argv.index("pytest"):]))
        return _R()

    monkeypatch.setattr(neo_promote.subprocess, "run", _fake_run)
    neo_promote._failures_at("deadbeef", "confirm-candidate",
                              only_files=["neo/web/tests/test_a.py"])

    assert seen and all("-n" not in tail for tail in seen), seen


def test_xdist_stays_off_until_the_venv_actually_has_it(monkeypatch, tmp_path):
    """Installing into a deployed venv is a staging-first change, so this
    ships inert: no venv, no flag, no behaviour change anywhere."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    monkeypatch.setattr(neo_promote, "_venv_has_xdist", lambda py: False)

    class _R:
        stdout = ""
        stderr = ""

    seen = []
    monkeypatch.setattr(
        neo_promote.subprocess, "run",
        lambda argv, **kw: (seen.append(list(argv[argv.index("pytest"):])),
                            _R())[1])
    neo_promote._failures_at("deadbeef", "candidate")

    assert seen and all("-n" not in tail for tail in seen), seen


def test_a_refusal_names_the_same_leg_whichever_finishes_first(
        monkeypatch, tmp_path):
    """With the legs racing, the leg that fails FIRST is a coin toss. The
    verdict is read in SUITES order instead, so two broken legs always refuse
    with the same message rather than one that depends on scheduling."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")

    def _fake_run(argv, **kw):
        if "voice" in (kw.get("cwd") or ""):
            raise FileNotFoundError("no venv")       # finishes instantly
        if "neo/web/tests/" in argv:
            time.sleep(0.2)                          # finishes LAST
            raise FileNotFoundError("no venv")
        raise AssertionError("the core leg should not be reached as a failure")

    monkeypatch.setattr(neo_promote.subprocess, "run", _fake_run)
    with pytest.raises(neo_promote.PromotionRefused) as exc:
        neo_promote._failures_at("deadbeef", "probe")
    assert "cannot run the web test suite" in str(exc.value), (
        "the refusal named the leg that happened to fail first, not the "
        "first leg in SUITES order: " + str(exc.value)
    )


# --- the gate is a guest on the serving box ------------------
#
# Alex tapped Approve at 10:11 PM; the engine put three full-priority pytest
# suites on the serving box, froze the app, and was killed mid-gate — and
# the approval card never changed state again. Two families of tests follow:
# the suites must run capped and serialized, and a killed run must say so.


def test_the_suite_cap_prefix_is_nice_and_ionice_for_a_non_root_engine():
    """Every leg yields the box: nice -n 19 + ionice idle. Non-root (the
    normal prod engine, uid echo) cannot use systemd-run — no user bus — so
    the quota is dropped, never an error."""
    neo_promote = _own_neo_promote(reload=False)
    prefix = neo_promote._suite_cap_prefix(
        euid=1000, which=lambda name: f"/usr/bin/{name}")
    assert prefix == ["nice", "-n", "19", "ionice", "-c3"], prefix


def test_a_root_engine_adds_a_hard_cpu_quota():
    neo_promote = _own_neo_promote(reload=False)
    prefix = neo_promote._suite_cap_prefix(
        euid=0, which=lambda name: f"/usr/bin/{name}")
    assert prefix[:3] == ["systemd-run", "--scope", "--quiet"], prefix
    assert any(a.startswith("CPUQuota=") for a in prefix), prefix
    assert prefix[-5:] == ["nice", "-n", "19", "ionice", "-c3"], prefix


def test_the_cap_degrades_binary_by_binary_and_never_refuses():
    neo_promote = _own_neo_promote(reload=False)
    # No ionice on the box: keep nice. No nice either: run uncapped rather
    # than fail the gate over a resource nicety.
    only_nice = neo_promote._suite_cap_prefix(
        euid=1000, which=lambda n: "/usr/bin/nice" if n == "nice" else None)
    assert only_nice == ["nice", "-n", "19"], only_nice
    nothing = neo_promote._suite_cap_prefix(euid=1000, which=lambda n: None)
    assert nothing == [], nothing


def test_every_pytest_leg_actually_runs_under_the_cap(monkeypatch, tmp_path):
    """Wiring: the prefix exists AND each leg's argv starts with it."""
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    monkeypatch.setattr(neo_promote, "_suite_cap_prefix",
                        lambda **kw: ["nice", "-n", "19", "ionice", "-c3"])

    class _R:
        stdout = ""
        stderr = ""

    seen = []
    monkeypatch.setattr(neo_promote.subprocess, "run",
                        lambda argv, **kw: (seen.append(list(argv)), _R())[1])
    neo_promote._failures_at("deadbeef", "candidate")

    assert seen and all(
        argv[:4] == ["nice", "-n", "19", "ionice"] and "pytest" in argv
        for argv in seen), seen


def test_asking_for_staging_suites_degrades_loudly_to_local(monkeypatch, tmp_path):
    """ECHO_PROMOTE_SUITES_ON=staging names a mode that does not exist yet
    (stage_deploy.py deploys a branch; it has no run-suites-over-ssh path).
    The honest behaviour is a loud note on the record and the local
    serialized+capped run — never a silent pretend, never a refusal."""
    monkeypatch.setenv("ECHO_PROMOTE_SUITES_ON", "staging")
    neo_promote = _slot_env(monkeypatch, tmp_path)
    monkeypatch.setattr(neo_promote, "_git", lambda *a, **k: "")
    events = []
    monkeypatch.setattr(neo_promote, "_audit",
                        lambda ev, **f: events.append(ev))

    class _R:
        stdout = "1 passed\n"
        stderr = ""

    monkeypatch.setattr(neo_promote.subprocess, "run", lambda *a, **k: _R())
    neo_promote._failures_at("deadbeef", "candidate")
    assert "suites_on_staging_unavailable" in events


# --- a killed run says so (status visibility) -----------------------------------


def test_a_killed_run_writes_a_terminal_killed_record(world):
    """The engine died mid-gate and the ledger row sat
    'approved' forever — the card froze and the approver could not tell the run had
    ever happened. A kill now writes BOTH stores: a 'killed' audit event
    (what the card's live status reads, with the stage it died at) and the
    ledger row settled 'killed' with decided_at stamped."""
    import signal as _signal
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)

    prev_term = _signal.getsignal(_signal.SIGTERM)
    prev_int = _signal.getsignal(_signal.SIGINT)
    try:
        ep._arm_lifecycle([branch], promoting=True)
        assert _signal.getsignal(_signal.SIGTERM) is ep._lifecycle_on_signal, (
            "arming must install the SIGTERM hook — tonight's kill WAS a "
            "SIGTERM nothing caught")
        ep._audit("suite_running", branch=branch, suite="web",
                  commit=sha[:12])
        ep._record_killed("SIGTERM")
    finally:
        _signal.signal(_signal.SIGTERM, prev_term)
        _signal.signal(_signal.SIGINT, prev_int)

    conn = ep._conn()
    row = conn.execute(
        "SELECT status, detail, decided_at FROM selfmod_promotions"
        " WHERE branch = ? ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
    conn.close()
    assert row[0] == "killed", row
    assert "SIGTERM" in row[1] and "suite_running" in row[1], (
        "the detail must say HOW it died and how far it got: " + row[1])
    assert row[2], "a killed run is DECIDED — decided_at must be stamped"

    recs = [json.loads(l) for l in (tmp / "promotions.jsonl").read_text().splitlines()]
    launched = [r for r in recs if r["event"] == "launched"]
    killed = [r for r in recs if r["event"] == "killed"]
    assert launched and launched[0]["branch"] == branch and launched[0]["pid"]
    assert killed and killed[0]["branch"] == branch
    assert killed[0]["by"] == "SIGTERM" and killed[0]["stage"] == "suite_running"

    # Idempotent: the atexit hook firing after the signal hook adds nothing.
    ep._record_killed("process exit without a verdict")
    recs2 = (tmp / "promotions.jsonl").read_text().splitlines()
    assert len([l for l in recs2 if '"killed"' in l]) == len(killed)


def test_a_run_that_reached_a_verdict_never_reports_killed(world):
    """The hooks fire on EVERY exit; only a run that died before its verdict
    may write 'killed'. A refusal, a ship, a superseded run are all already
    on the record."""
    import signal as _signal
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    prev_term = _signal.getsignal(_signal.SIGTERM)
    prev_int = _signal.getsignal(_signal.SIGINT)
    try:
        # The documented preview path, end to end: main() arms the hooks and
        # marks the verdict done, so the atexit hook has nothing to say.
        assert ep.main(["--branch", branch, "--check", "--skip-tests"]) == 0
        ep._lifecycle_on_exit()
    finally:
        _signal.signal(_signal.SIGTERM, prev_term)
        _signal.signal(_signal.SIGINT, prev_int)
    events = [json.loads(l)["event"]
              for l in (tmp / "promotions.jsonl").read_text().splitlines()]
    assert "launched" in events, "the launch itself goes on the record (pid)"
    assert "killed" not in events


def test_a_kill_during_its_own_restart_defers_to_finish_pending(world):
    """Mid-promotion the engine restarts its own host unit and may die with
    it — EXPECTED, and recoverable: postdeploy_smoke.sh runs --finish-pending.
    That kill must not settle the approval 'killed' out from under the finish
    plan that is about to complete it; the audit event still lands."""
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    ep._arm_lifecycle([branch], promoting=True)
    ep._FINISH_PLAN_ACTIVE = {"branch": branch, "units_remaining": ["neo-slack"]}
    try:
        ep._record_killed("SIGTERM")
    finally:
        ep._FINISH_PLAN_ACTIVE = None
    conn = ep._conn()
    row = conn.execute(
        "SELECT status FROM selfmod_promotions WHERE branch = ?"
        " ORDER BY id DESC LIMIT 1", (branch,)).fetchone()
    conn.close()
    assert row[0] == "approved", (
        "the approval must survive for --finish-pending to settle properly")
    events = [json.loads(l) for l in (tmp / "promotions.jsonl").read_text().splitlines()]
    assert any(r["event"] == "killed" for r in events)


def test_the_card_renders_the_run_lifecycle_and_a_kill(world, monkeypatch):
    """What Alex actually sees: launched → suite running (named, with a live
    detail line) → killed (terminal, red, with how and where it died)."""
    import neo.web.routes.selfmod as sm
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    monkeypatch.setattr(sm, "_promoter", lambda: ep)
    monkeypatch.setattr(sm, "_REPO", deployed)

    ep._audit("launched", branch=branch, pid=4242, promoting=True)
    st = sm.card_status_payload({"branch": branch}, ALEX)["selfmod"]
    assert st["status"] == "launched" and "4242" in (st["detail"] or "")
    assert st["status"] in sm._INFLIGHT_STATUSES

    ep._audit("tests_still_queued", branch=branch, commit=sha[:12],
              label="candidate", waited=130, ahead=1)
    st = sm.card_status_payload({"branch": branch}, ALEX)["selfmod"]
    assert st["status"] == "tests_still_queued"
    assert "slot" in (st["detail"] or "") and "130" in (st["detail"] or "")

    ep._audit("suite_running", branch=branch, suite="core",
              label="candidate", commit=sha[:12])
    st = sm.card_status_payload({"branch": branch}, ALEX)["selfmod"]
    assert st["status"] == "suite_running"
    assert "core" in (st["detail"] or "")

    ep._audit("killed", branch=branch, by="SIGTERM", stage="suite_running",
              pid=4242)
    st = sm.card_status_payload({"branch": branch}, ALEX)["selfmod"]
    assert st["status"] == "killed", (
        "a killed run must not keep spinning on its last in-flight state")
    assert "SIGTERM" in (st["detail"] or "")
    assert st["status"] not in sm._INFLIGHT_STATUSES


def test_the_cards_killed_state_survives_from_the_ledger_alone(world, monkeypatch):
    """The audit file has been unwritable before (a root-owned data dir,
    once) — the ledger row alone must carry the kill to the card."""
    import neo.web.routes.selfmod as sm
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    ep._settle_open_approval(branch, "killed",
                             "the promotion engine (pid 7) was killed by "
                             "SIGTERM after 'suite_running'")
    monkeypatch.setattr(sm, "_promoter", lambda: ep)
    monkeypatch.setattr(sm, "_REPO", deployed)
    monkeypatch.setattr(sm, "_recent_events", lambda b, **k: [])
    st = sm.card_status_payload({"branch": branch}, ALEX)["selfmod"]
    assert st["status"] == "killed" and "SIGTERM" in (st["detail"] or "")


def test_a_batch_publishes_its_combined_candidate_for_the_github_gate_and_removes_it_after(world, monkeypatch, tmp_path):
    """In GitHub mode the engine once waited on statuses for a sha
    that existed only on the box (GitHub: 404) — a batch never passed. The
    combined candidate is now pushed as selfmod/batch-<id> for the duration
    of the gate (the workflow's selfmod/** trigger runs it) and deleted
    whatever the verdict. Mutation check: drop the push and the first
    assertion fails; drop the unpublish and the last one does."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "batch.lock")
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/fix-one-2026-10-30")
    b2, s2 = _second_branch(seed, origin, name="selfmod/fix-two-2026-10-30")
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))
    monkeypatch.setattr(ep, "SUITES_ON", "github")
    seen: dict = {}

    def gate(candidate):
        # DURING the gate the candidate must be reachable on origin under a
        # selfmod/batch-* ref that points at exactly this sha.
        heads = _run("git", "ls-remote", "--heads", "origin", "refs/heads/selfmod/batch-*", cwd=deployed)
        seen["refs"] = [l.split() for l in heads.splitlines() if l.strip()]
        assert any(sha == candidate for sha, _ref in seen["refs"]), (candidate, heads)
        return "github: all green (test stub)"

    monkeypatch.setattr(ep, "_check_tests", gate)
    out = ep.promote_many([b1, b2], approver=ALEX)
    assert out["ok"] and out["promoted"] == 2, out
    assert seen["refs"], "the gate never saw a published candidate"
    assert all(ref.endswith(tuple(f"selfmod/batch-{x}" for x in ("",))) or "selfmod/batch-" in ref for _sha, ref in seen["refs"])
    # AFTER the gate the artefact is gone — pass or fail.
    assert not _run("git", "ls-remote", "--heads", "origin", "refs/heads/selfmod/batch-*", cwd=deployed)
    events = [json.loads(l)["event"] for l in (tmp / "promotions.jsonl").read_text().splitlines()]
    assert "batch_candidate_published" in events


def test_a_batch_in_local_mode_publishes_nothing(world, monkeypatch, tmp_path):
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "batch.lock")
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/fix-one-2026-10-30")
    b2, s2 = _second_branch(seed, origin, name="selfmod/fix-two-2026-10-30")
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (True, '{"ok":true}'))
    monkeypatch.setattr(ep, "SUITES_ON", "local")
    pushes: list[str] = []
    real = ep._git

    def spy(*a, **kw):
        if a[:2] == ("push", "--quiet") and "refs/heads/selfmod/batch-" in " ".join(a):
            pushes.append(" ".join(a))
        return real(*a, **kw)

    monkeypatch.setattr(ep, "_git", spy)
    monkeypatch.setattr(ep, "_check_tests", lambda c: "local (test stub)")
    out = ep.promote_many([b1, b2], approver=ALEX)
    assert out["ok"] and out["promoted"] == 2
    assert pushes == []


def test_a_no_restart_promotion_still_publishes_the_deploy_branch(world, monkeypatch, tmp_path):
    """--no-restart once merged on the box and returned before the
    push; origin lagged by every such promotion and the next batch refused
    all four branches as "not a fast-forward". Mutation check: drop the push
    on the no-restart exit and this fails."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "nr.lock")
    branch, sha = _selfmod_branch(seed, origin, "selfmod/fix-nr-2026-10-30")
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: (_ for _ in ()).throw(AssertionError("must not restart")))
    out = ep.promote(branch, approver=ALEX, skip_tests=True, restart=False)
    assert out["ok"] and out["restarted"] is False and out.get("pushed") is True
    landed = _run("git", "rev-parse", "HEAD", cwd=deployed)
    remote = _run("git", "ls-remote", "--heads", "origin", "deploy", cwd=deployed).split()[0]
    assert remote == landed, "origin's deploy branch must follow the box after a --no-restart promotion"


def test_a_batch_honours_no_restart_and_still_publishes_the_deploy_branch(world, monkeypatch, tmp_path):
    """Batch mode once ignored --no-restart (it restarted the old
    session worker under streaming turns) and, like the single path, left
    origin behind. Mutation check: drop the `if not restart` exit in
    _promote_combined and the first assertion fails."""
    ep, origin, seed, deployed, tmp = world
    monkeypatch.setattr(ep, "LOCK_PATH", tmp_path / "batchnr.lock")
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/fix-one-2026-10-30")
    b2, s2 = _second_branch(seed, origin, name="selfmod/fix-two-2026-10-30")
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: (_ for _ in ()).throw(AssertionError("must not restart")))
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: (_ for _ in ()).throw(AssertionError("must not probe")))
    monkeypatch.setattr(ep, "_check_tests", lambda c: "gate (test stub)")
    out = ep.promote_many([b1, b2], approver=ALEX, restart=False)
    assert out["ok"] and out["promoted"] == 2, out
    assert all(r.get("restarted") is False and r.get("pushed") for r in out["results"])
    landed = _run("git", "rev-parse", "HEAD", cwd=deployed)
    remote = _run("git", "ls-remote", "--heads", "origin", "deploy", cwd=deployed).split()[0]
    assert remote == landed
    assert not _run("git", "ls-remote", "--heads", "origin", b1, cwd=deployed)


# --- risk-tiered gates + earned-autonomy ledger ---
#
# Mutation checks: make classify_change return "code" for a single-kind diff
# and the first test fails; drop the `if not legs` exit in _check_tests and
# the docs-only test fails (its _failures_at stub raises); drop the
# `if full_gate` guard on _LAST_CANDIDATE_MEASUREMENT and the partial-gate
# test fails; drop the streak reset and the ledger test fails.

def test_a_diff_is_classified_by_what_it_touches_and_a_mix_is_code():
    ep = _own_neo_promote(reload=False)
    assert ep.classify_change(["CLAUDE.md", "docs/x.md"]) == "docs"
    assert ep.classify_change(["neo/web/tests/test_a.py", "neo/tests/test_b.py"]) == "tests"
    assert ep.classify_change(["web/src/App.tsx", "web/index.html"]) == "spa"
    assert ep.classify_change([".github/workflows/test.yml", "tools/restore.sh", "tools/transmit_allowlist.txt"]) == "config"
    assert ep.classify_change(["neo/core/storage.py"]) == "code"
    assert ep.classify_change(["neo/core/storage.py", "README.md"]) == "code", "mixed is code"
    assert ep.classify_change(["neo/web/tests/test_a.py", "neo/web/routes/api.py"]) == "code"
    assert ep.classify_change([]) == "code", "an empty diff pays the full gate"


def test_each_class_gates_only_the_legs_it_needs():
    ep = _own_neo_promote(reload=False)
    assert ep.legs_for("docs", ["README.md"]) == ()
    assert ep.legs_for("spa", ["web/src/x.tsx"]) == ("spa",)
    assert ep.legs_for("tests", ["neo/web/tests/test_a.py"]) == ("web",)
    assert ep.legs_for("tests", ["neo/tests/test_a.py", "neo/channels/voice/tests/test_v.py"]) == ("core", "voice")
    assert ep.legs_for("tests", ["web/src/lib/x.test.ts"]) == ("spa",)
    assert ep.legs_for("tests", ["somewhere/tests/test_x.py"]) == ep.ALL_LEGS, "an unknown suite's tests: full gate"
    assert ep.legs_for("config", [".github/workflows/test.yml"]) == ep.ALL_LEGS
    assert ep.legs_for("code", ["neo/core/x.py"]) == ep.PY_LEGS
    assert ep.legs_for("code", ["neo/core/x.py", "web/src/a.tsx"]) == ep.PY_LEGS + ("spa",)


def test_the_github_wait_narrows_to_the_legs_the_class_needs(monkeypatch, tmp_path):
    ep = _own_neo_promote(reload=False)
    monkeypatch.setattr(ep, "AUDIT_LOG", tmp_path / "p.jsonl")
    monkeypatch.setattr(ep, "GITHUB_CONTEXTS", ("neo-gate/web", "neo-gate/core", "neo-gate/voice", "neo-gate/spa"))
    monkeypatch.setattr(ep, "GITHUB_POLL_SECS", 0.0)
    # Only web has reported; a spa-only gate must not wait for it.
    monkeypatch.setattr(ep, "_github_commit_status", lambda sha: {"statuses": [
        {"context": "neo-gate/spa", "state": "success"},
        {"context": "neo-gate/web", "state": "pending"}]})
    assert ep._failures_from_github("abc", "candidate", contexts=ep._github_contexts_for(("spa",))) == set()
    # A leg nobody publishes a status for is skipped, not waited on.
    monkeypatch.setattr(ep, "GITHUB_CONTEXTS", ("neo-gate/web",))
    assert ep._github_contexts_for(("spa", "web")) == ("neo-gate/web",)
    # No contexts at all is green immediately (docs).
    assert ep._failures_from_github("abc", "candidate", contexts=()) == set()
    # A red leg in the wanted set still refuses.
    monkeypatch.setattr(ep, "GITHUB_CONTEXTS", ("neo-gate/web", "neo-gate/spa"))
    monkeypatch.setattr(ep, "_github_commit_status", lambda sha: {"statuses": [
        {"context": "neo-gate/spa", "state": "failure"}]})
    assert ep._failures_from_github("abc", "candidate", contexts=("neo-gate/spa",)) == {"github:neo-gate/spa"}


def _tiered_gate(monkeypatch, tmp_path, cls_files: list[str], base: set, cand: set):
    """_check_tests with the diff pinned to ``cls_files`` and the
    measurements stubbed; records which suites the candidate run asked for."""
    ep = _gate_with_failures(monkeypatch, tmp_path, base=base, cand=cand)
    monkeypatch.setattr(ep, "_git", lambda *a, **k: "\n".join(cls_files) if a[:2] == ("diff", "--name-only") else "deadbeef" * 5)
    asked: list = []
    real = ep._failures_at

    def spy(commit, label, **kw):
        asked.append((label, kw.get("suites")))
        kw.pop("suites", None)   # the shared fake predates tiered gates
        return real(commit, label, **kw)

    monkeypatch.setattr(ep, "_failures_at", spy)
    monkeypatch.setattr(ep, "_LAST_CANDIDATE_MEASUREMENT", None)
    return ep, asked


def test_a_docs_only_change_runs_no_suite(monkeypatch, tmp_path):
    ep, asked = _tiered_gate(monkeypatch, tmp_path, ["CLAUDE.md"], base=set(), cand=set())
    monkeypatch.setattr(ep, "_failures_at", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no suite may run")))
    note = ep._check_tests("cafebabe1234")
    assert note == "docs-only change: no suites gated"
    assert ep._LAST_CANDIDATE_MEASUREMENT is None


def test_a_partial_gate_compares_only_its_legs_and_never_seeds_the_full_baseline(monkeypatch, tmp_path):
    # A known baseline failure in core must not read as "fixed" by a
    # web-tests-only gate, and the partial measurement must not become
    # the next baseline.
    ep, asked = _tiered_gate(monkeypatch, tmp_path, ["neo/web/tests/test_new.py"],
                             base={"neo/tests/test_old.py::t"}, cand=set())
    note = ep._check_tests("cafebabe1234")
    assert "tests change, gated: web" in note
    assert "fixes" not in note, "an un-run suite's failure is not a fix"
    assert ("candidate", ("web",)) in asked
    assert ep._LAST_CANDIDATE_MEASUREMENT is None
    assert ep._seed_baseline_from_shipped("cafebabe1234") is False


def test_a_code_change_is_the_full_gate_and_seeds_the_baseline(monkeypatch, tmp_path):
    ep, asked = _tiered_gate(monkeypatch, tmp_path, ["neo/core/x.py", "web/src/a.tsx"],
                             base=set(), cand=set())
    note = ep._check_tests("cafebabe1234")
    assert "code change, gated: web, core, voice, spa" in note
    # A full gate names its legs too. With suites=None the GitHub
    # path waited on EVERY configured context, spa included, for a change
    # that never touched mocks-echo; locally the plan is identical.
    assert asked[-1] == ("candidate", ("web", "core", "voice", "spa")), (
        "a full gate measures exactly its tiered legs")
    assert ep._LAST_CANDIDATE_MEASUREMENT == ("cafebabe1234", set())


def test_the_autonomy_ledger_counts_clean_streaks_and_resets(monkeypatch, tmp_path):
    ep = _own_neo_promote(reload=False)
    monkeypatch.setattr(ep, "AUDIT_LOG", tmp_path / "promotions.jsonl")
    monkeypatch.setattr(ep, "AUTONOMY_LOG", tmp_path / "autonomy.json")
    monkeypatch.setattr(ep, "AUTONOMY_FALLBACK", tmp_path / "autonomy-fallback.json")
    assert ep.autonomy_table()["code"] == {"streak": 0, "clean": 0, "resets": 0,
                                           "last_clean": None, "last_reset": None, "last_reset_why": None}
    ep._autonomy_record("docs", "clean"); ep._autonomy_record("docs", "clean")
    ep._autonomy_record("code", "clean")
    ep._autonomy_record("code", "rollback", "unhealthy after abc")
    ep._autonomy_record("code", "clean")
    ep._autonomy_record(None, "clean")           # no class: ignored
    ep._autonomy_record("bogus", "clean")        # unknown class: ignored
    t = ep.autonomy_table()
    assert t["docs"]["streak"] == 2 and t["docs"]["clean"] == 2 and t["docs"]["resets"] == 0
    assert t["code"]["streak"] == 1 and t["code"]["clean"] == 2 and t["code"]["resets"] == 1
    assert t["code"]["last_reset_why"].startswith("rollback: unhealthy")
    assert set(t) == set(ep.CHANGE_CLASSES)
    # the CLI prints the same table
    import subprocess, sys as _sys
    env = dict(os.environ, ECHO_PROMOTE_LOG=str(tmp_path / "promotions.jsonl"),
               ECHO_PROMOTE_LOG_FALLBACK=str(tmp_path / "fb.jsonl"))
    out = subprocess.run([_sys.executable, str(Path(ep.__file__)), "--autonomy"],
                         capture_output=True, text=True, env=env, timeout=60)
    assert out.returncode == 0, out.stderr[-400:]
    assert json.loads(out.stdout)["code"]["streak"] == 1


def test_a_refusal_for_new_failures_resets_the_class_streak(monkeypatch, tmp_path):
    ep, _asked = _tiered_gate(monkeypatch, tmp_path, ["neo/core/x.py"], base=set(),
                              cand={"neo/web/tests/test_new.py::test_broken"})
    monkeypatch.setattr(ep, "AUTONOMY_LOG", tmp_path / "autonomy.json")
    monkeypatch.setattr(ep, "AUTONOMY_FALLBACK", tmp_path / "autonomy-fallback.json")
    ep._autonomy_record("code", "clean")
    with pytest.raises(ep.PromotionRefused):
        ep._check_tests("cafebabe1234")
    t = ep.autonomy_table()["code"]
    assert t["streak"] == 0 and t["resets"] == 1 and "test_refusal" in t["last_reset_why"]


# --- a merge that FAILED is not a merge that CONFLICTED ----------

_PERM_ERR = ("error: insufficient permission for adding an object to repository "
             "database .git/objects\nMerge with strategy ort failed.\n")


def _fail_gate_merges(ep, monkeypatch, *, only_sha=None):
    """Make the gate's own `git merge --no-ff` exit 2 with git's permission
    error and leave nothing unmerged — exactly that refusal."""
    import subprocess as _sp
    real = _sp.run

    def fake(argv, *a, **kw):
        if (isinstance(argv, list) and "merge" in argv and "--no-ff" in argv
                and (only_sha is None or only_sha in argv)):
            return _sp.CompletedProcess(argv, 2, stdout="", stderr=_PERM_ERR)
        return real(argv, *a, **kw)

    monkeypatch.setattr(ep.subprocess, "run", fake)


def test_a_conflict_refusal_is_still_a_conflict_not_a_merge_failure(world):
    ep, origin, seed, deployed, _ = world
    branch, x = _selfmod_branch(seed, origin)
    _land_on_deploy(seed, "app.py", "v1-hotfix\n", "fix: same file")
    with pytest.raises(ep.PromotionRefused) as ei:
        ep._check_provenance(branch, catch_up_as=ALEX)
    msg = str(ei.value)
    assert "catch-up merge CONFLICTS in: app.py" in msg
    assert ep.MERGE_FAILED_MARKER not in msg
    assert ei.value.environmental is False, "a conflict is the branch's problem"


def test_a_failed_catch_up_merge_is_reported_as_failed_with_gits_stderr(world, monkeypatch):
    """git merge exits non-zero with NOTHING unmerged: the gate used to say
    "CONFLICTS in: (unknown)" and throw stderr away."""
    ep, origin, seed, deployed, _ = world
    branch, x = _selfmod_branch(seed, origin)
    _land_on_deploy(seed, "other.py", "meanwhile\n", "fix: landed first")
    _fail_gate_merges(ep, monkeypatch)
    with pytest.raises(ep.PromotionRefused) as ei:
        ep._check_provenance(branch, catch_up_as=ALEX)
    msg = str(ei.value)
    assert ep.MERGE_FAILED_MARKER in msg
    assert "CONFLICTS" not in msg and "(unknown)" not in msg
    assert "insufficient permission for adding an object" in msg, "git's stderr is carried"
    assert "chown -R echo:echo" in msg and ".git/objects" in msg, "the fix is named"
    assert "do not merge it by hand" in msg
    assert ei.value.environmental is True, "the box refused; the approval must survive"
    assert _run("git", "rev-parse", f"origin/{branch}", cwd=deployed) == x, "nothing changed"
    assert "catchup" not in _run("git", "worktree", "list", cwd=deployed)


def test_merge_failure_detail_is_capped_and_omits_the_fix_for_other_errors():
    import subprocess as _sp
    import tools.neo_promote as ep
    r = _sp.CompletedProcess([], 128, stdout="",
                             stderr="\n".join(f"line {i} " + "x" * 300 for i in range(20)))
    d = ep._merge_failure_detail(r, "/repo")
    assert "line 19" in d and "line 10" not in d and len(d) < 700
    assert "chown" not in d


def test_batch_merge_failure_is_environmental_not_a_conflict(world, monkeypatch, tmp_path):
    ep, origin, seed, deployed, tmp = world
    gated, restarts = _combined_env(ep, monkeypatch, tmp_path)
    b1, s1 = _selfmod_branch(seed, origin, "selfmod/first-2026-12-15")
    _run("git", "checkout", "-q", "-b", "selfmod/second-2026-12-15", "deploy", cwd=seed)
    s2 = _commit(seed, "other.py", "v2\n", "fix: a different file")
    _run("git", "push", "-q", "origin", "selfmod/second-2026-12-15", cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)
    b2 = "selfmod/second-2026-12-15"
    ep.record_approval(b1, s1, ALEX)
    ep.record_approval(b2, s2, ALEX)
    _fail_gate_merges(ep, monkeypatch, only_sha=s2)

    out = ep.promote_many([b1, b2], approver=ALEX)
    by = {r["branch"]: r for r in out["results"]}
    assert by[b1]["ok"]
    assert by[b2]["environmental"] is True and not by[b2].get("conflict")
    assert ep.MERGE_FAILED_MARKER in by[b2]["refused"]
    assert "CONFLICTS" not in by[b2]["refused"]
    assert "insufficient permission" in by[b2]["refused"]


def test_the_resolve_prompt_does_not_send_an_agent_to_merge_a_failed_merge():
    import neo.web.routes.selfmod as sm
    import tools.neo_promote as ep
    reason = (f"selfmod/x is behind origin/deploy and the catch-up "
              f"{ep.MERGE_FAILED_MARKER}: ... insufficient permission ...")
    steps = sm._resolve_steps(reason, "selfmod/x", "deploy")
    assert "BOX, not the branch" in steps and "Do NOT merge" in steps
    assert "merge `origin/deploy` into it" not in steps


# --- commit identity on the requester's behalf --------------------------------

def test_a_catch_up_merge_is_credited_to_the_approver_as_neo(world, monkeypatch):
    """The catch-up merge is made on the approver's behalf, so it carries the
    same identity selfmod_ship stamps: "Neo (for <name>) <email>" as author
    AND committer, plus Agent / Agent-Operator trailers beside Authorized-By."""
    ep, origin, seed, deployed, tmp = world
    c = sqlite3.connect(tmp / "promote.db")
    c.execute("CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT, name TEXT)")
    c.execute("INSERT INTO users VALUES ('1', ?, 'Alex Example')", (ALEX,))
    c.commit(); c.close()
    branch, x = _selfmod_branch(seed, origin)
    _land_on_deploy(seed, "other.py", "meanwhile\n", "fix: landed first")
    ep.record_approval(branch, x, ALEX)
    monkeypatch.setattr(ep, "_restart", lambda: None)
    out = ep.promote(branch, approver=ALEX, skip_tests=True)
    assert out["ok"] is True, "the gates still accept the requester-credited merge"
    head = ep._LAST_CATCH_UP[branch]["to"]
    who = _run("git", "log", "-1", "--format=%an <%ae>|%cn <%ce>", head, cwd=deployed)
    assert who == f"Neo (for Alex Example) <{ALEX}>|Neo (for Alex Example) <{ALEX}>"
    body = _run("git", "log", "-1", "--format=%B", head, cwd=deployed)
    assert f"Authorized-By: {ALEX}" in body
    assert "\nAgent: Neo\n" in body + "\n" and f"Agent-Operator: {ALEX}" in body


def test_requester_identity_falls_back_to_the_email_local_part(world):
    ep = world[0]
    assert ep._requester_identity("Jane.Doe@Example.com") == (
        "Neo (for Jane Doe)", "jane.doe@example.com")


# --- the engine under test is THIS tree's file -------------------------------

@pytest.fixture()
def decoy_engine(tmp_path, monkeypatch):
    """A different neo_promote.py, imported first and first on sys.path: what
    a deployed-tree copy looks like to a bare ``import neo_promote``."""
    d = tmp_path / "decoy_tools"
    d.mkdir()
    (d / "neo_promote.py").write_text("DECOY = True\n")
    monkeypatch.syspath_prepend(str(d))
    monkeypatch.delitem(sys.modules, "neo_promote", raising=False)
    decoy = importlib.import_module("neo_promote")  # the decoy, by construction
    assert getattr(decoy, "DECOY", False)
    monkeypatch.setitem(sys.modules, "neo_promote", decoy)
    return d


def test_world_engine_is_this_trees_file_not_an_earlier_copy(decoy_engine, world):
    """The `world` fixture used to `import neo_promote` + reload, which
    re-executed whichever copy was loaded first (on a prod-like box, the
    deployed tree's), so the candidate's tests measured the deployed engine."""
    np = world[0]
    assert Path(np.__file__).resolve() == _OWN_NEO_PROMOTE
    assert not getattr(np, "DECOY", False)
    assert sys.modules["neo_promote"] is np


def test_no_bare_neo_promote_import_in_this_file():
    """Every load goes through _own_neo_promote()."""
    import re as _re
    src = Path(__file__).read_text()
    bare = _re.findall(r"^\s*(?:import neo_promote\b|from neo_promote import)", src, _re.M)
    assert not bare, bare


@pytest.mark.parametrize("check_only", [False, True])
def test_a_commit_pushed_while_the_promotion_starts_has_no_approval(world, monkeypatch, check_only):
    """The head is read, then fetched again: what arrives in between is not
    what was approved, and only the engine's own merge may keep an approval."""
    ep, origin, seed, deployed, tmp = world
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    before = _run("git", "rev-parse", "deploy", cwd=origin).strip()
    real, seen = ep._check_provenance, {}

    def late(*a, **k):
        _push_fix(seed)
        return real(*a, **k)
    monkeypatch.setattr(ep, "_check_provenance", late)
    monkeypatch.setattr(ep, "_check_tests", lambda c, *a, **k: "ok")
    monkeypatch.setattr(ep, "_with_e2e", lambda note, c, g, *, approved=True: (
        seen.update(approved=approved), note)[1])
    if check_only:
        got = ep.promote(branch, check_only=True)
        assert got["approved"] is False and seen == {"approved": False} and got["sha"] != sha
    else:
        with pytest.raises(ep.PromotionRefused):
            ep.promote(branch, approver=ALEX, restart=False)
        assert not seen
    assert _run("git", "rev-parse", "deploy", cwd=origin).strip() == before


def test_fetching_a_changes_web_packages_sees_nothing_of_this_neo(tmp_path, monkeypatch):
    """npm needs the network, so it runs outside the sandbox (the build itself does not:
    test_change_box.py). Nothing of this Neo is in reach of it, and no package's script runs."""
    from tools import neo_localmods as lm
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "NEO_TURN_TOKEN", "NEO_DATA",
              "VULCAN_SECRET", "NPM_CONFIG_USERCONFIG", "NODE_OPTIONS"):
        monkeypatch.setenv(k, "real")
    monkeypatch.setenv("https_proxy", "http://proxy.example")
    repo = tmp_path / "work"
    (repo / "web").mkdir(parents=True)
    _run("git", "init", "-q", cwd=repo)
    _run("git", "config", "user.email", "t@t.t", cwd=repo)
    _run("git", "config", "user.name", "t", cwd=repo)
    (repo / "web" / "package.json").write_text("{}")
    (repo / "web" / "package-lock.json").write_text("{}")
    _run("git", "add", ".", cwd=repo)
    _run("git", "commit", "-q", "-m", "x", cwd=repo)
    real, envs = lm._run, []

    def run(cmd, **k):
        if cmd[0] == "npm":
            assert "--ignore-scripts" in cmd
            envs.append(k["env"])
            (Path(k["cwd"]) / "node_modules").mkdir()
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real(cmd, **k)

    @contextlib.contextmanager
    def box(script, files, params, *, secs):
        assert set(files) == {"web.tar", "node_modules.tgz"}
        page = tmp_path / "index.html"
        page.write_text("x")
        _run("tar", "-cf", str(tmp_path / "dist.tar"), "-C", str(tmp_path), "index.html", cwd=tmp_path)
        yield {}, lambda name: tmp_path / name
    monkeypatch.setattr(lm, "_run", run)
    monkeypatch.setattr(lm.shutil, "which", lambda t: t)
    monkeypatch.setattr(lm._box(), "run", box)
    lm.build_dist("HEAD", repo / ".git")
    assert len(envs) == 1
    for env in envs:
        assert "real" not in env.values() and env["https_proxy"] == "http://proxy.example"
        assert env["HOME"] != os.environ.get("HOME")
    # without the list npm would fetch the newest of everything: nothing is built
    _run("git", "rm", "-q", "web/package-lock.json", cwd=repo)
    _run("git", "commit", "-q", "-m", "y", cwd=repo)
    with pytest.raises(lm.ModsError, match="package-lock.json is missing"):
        lm.build_dist("HEAD", repo / ".git")
    assert len(envs) == 1

