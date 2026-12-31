"""The channel e2e is a promotion GATE, not a report.

Avery: "make a proper e2e email and slack test using Neo for any
new builds". tools/e2e/channel_e2e.py drives the real engine through the
real email and Slack entry points; tools/neo_promote.py runs it against the
CANDIDATE on every ship and on a --check of an approved change. These tests pin the wiring with
the harness runner stubbed (the real run needs a model key and costs money;
it has its own opt-in wrapper in tools/e2e/tests):

  * a failing case REFUSES, naming the case and its evidence;
  * the deploy commit is measured too, and a shared failure is said loudly;
  * a harness that cannot run (no key / no claude) REFUSES, never skips;
  * NEO_PROMOTE_E2E=0 (or ECHO_PROMOTE_E2E=0) is the only way past it, and
    the override is written on the audit row, the history and the card;
  * --skip-tests skips the suites, NOT the e2e.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[2]))
sys.path.insert(0, str(HERE.parents[2] / "tools"))

from test_selfmod_promotion import ALEX, _selfmod_branch, world  # noqa: E402,F401


def _report(*cases, cost=0.4, secs=30.0, unavailable=None, net=None):
    rep = {"ok": all(c[1] in ("PASS", "FLAKY") for c in cases) and not unavailable,
           "cases": [{"name": n, "status": st, "seconds": 1.0, "attempts": 1,
                      "detail": d, "evidence": {"to": ["x@example.invalid"]}}
                     for n, st, d in cases],
           "cost_usd": cost, "seconds": secs, "net_violations": net or []}
    if unavailable:
        rep["unavailable"] = unavailable
    return rep


GREEN = _report(("E1", "PASS", ""), ("E2", "PASS", ""), ("S1", "PASS", ""))


class Runner:
    """Stands in for ep._e2e_run: one canned result per commit."""

    def __init__(self, by_commit=None, default=None):
        self.by_commit = by_commit or {}
        self.default = default
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, commit, label, **kw):
        self.calls.append((commit, label, kw))
        rep = self.by_commit.get(commit, self.default)
        rc = 3 if rep.get("unavailable") else (0 if rep.get("ok") else 1)
        return {"rc": rc, "tail": "", "report": rep}


@pytest.fixture()
def gated(world, monkeypatch):
    ep = world[0]
    monkeypatch.delenv("NEO_PROMOTE_E2E", raising=False)
    monkeypatch.delenv("ECHO_PROMOTE_E2E", raising=False)
    # The suites are not what this file is about.
    monkeypatch.setattr(ep, "_check_tests", lambda sha: "suites green (stub)")
    monkeypatch.setattr(ep, "_restart", lambda: None)
    return world


def _events(tmp):
    p = tmp / "promotions.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_an_unapproved_change_never_runs_with_the_claude_key(gated, monkeypatch):
    """The e2e runs the change's own code with the real Claude key. A check of
    a change nobody approved must not do that; the ship still does."""
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    run = Runner(default=GREEN)
    monkeypatch.setattr(ep, "_e2e_run", run)
    out = ep.promote(branch, check_only=True)
    assert run.calls == []
    assert out["approved"] is False and "once it is approved" in out["tests"]
    assert "once it is approved" in ep._LAST_E2E_NOTE       # and on the card
    ep.record_approval(branch, sha, ALEX)
    assert ep.promote(branch, approver=ALEX)["ok"]
    assert run.calls[0][0] == sha


def test_the_multi_user_run_gets_no_claude_key(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    ep._git("fetch", "--quiet", "origin", branch)
    monkeypatch.setenv("NEO_PROMOTE_E2E_REAL", "1")
    monkeypatch.setenv("NEO_PROMOTE_TMP", str(tmp))
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(name, "made-up")
    monkeypatch.setenv("NEO_TURN_TOKEN", "tok")
    monkeypatch.setattr(ep, "MU_E2E_HARNESS_REL", Path("app.py"))
    import subprocess
    real, seen = subprocess.run, {}

    def fake(cmd, cwd=None, env=None, **kw):
        if cmd[:1] == ["git"]:
            return real(cmd, cwd=cwd, env=env, **kw)
        seen.update(env)
        Path(cmd[cmd.index("--json") + 1]).write_text(json.dumps(GREEN))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(ep.subprocess, "run", fake)
    assert ep._mu_e2e_run(sha, "mu-e2e-candidate")["rc"] == 0
    assert seen["VULCAN_ENV"] == "test" and "NEO_TURN_TOKEN" not in seen
    assert not [k for k in seen if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]


def test_a_failing_case_refuses_with_its_name_and_evidence(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    run = Runner(default=GREEN, by_commit={sha: _report(
        ("E1", "PASS", ""),
        ("E2", "FAIL", "the email turn ran without a task number (tokenless)"))})
    monkeypatch.setattr(ep, "_e2e_run", run)
    with pytest.raises(ep.PromotionRefused) as ei:
        ep.promote(branch, check_only=True)
    msg = str(ei.value)
    assert "channel e2e FAILED" in msg and "E2" in msg
    assert "tokenless" in msg and "x@example.invalid" in msg   # the evidence
    assert "E1:" not in msg                                     # only the failures
    # The deploy commit was measured too, with the CANDIDATE's harness, and
    # passed: so the refusal says this branch broke it.
    assert run.calls[0][0] == sha
    base_call = run.calls[1]
    assert base_call[0] != sha and base_call[2].get("harness_from") == sha
    assert "passes the same e2e" in msg
    assert not getattr(ei.value, "environmental", False)
    assert any(e["event"] == "e2e_failed" for e in _events(tmp))


def test_a_failure_the_deploy_commit_shares_is_said_loudly(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    red = _report(("S2", "FAIL", "no reply in the DM"))
    monkeypatch.setattr(ep, "_e2e_run", Runner(default=red))
    with pytest.raises(ep.PromotionRefused, match="FAILS TOO") as ei:
        ep.promote(branch, check_only=True)
    assert "S2" in str(ei.value)


def test_a_flaky_pass_ships_but_is_named(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_e2e_run", Runner(default=_report(
        ("E1", "PASS", ""), ("S3", "FLAKY", "passed on retry"))))
    out = ep.promote(branch, check_only=True)
    assert "e2e 2/2 passed" in out["tests"] and "FLAKY: S3" in out["tests"]


def test_escaped_network_refuses_even_when_every_case_passed(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_e2e_run", Runner(default=_report(
        ("E1", "PASS", ""), net=["graph.microsoft.com"])))
    with pytest.raises(ep.PromotionRefused, match="escaped the capture"):
        ep.promote(branch, check_only=True)


@pytest.mark.parametrize("why", [
    "no ANTHROPIC_API_KEY (env, NEO_E2E_KEY_FILE or the install's neo.env)",
    "no claude binary: not found",
])
def test_a_missing_key_or_model_refuses_never_skips(gated, monkeypatch, why):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "_e2e_run", Runner(default=_report(unavailable=why)))
    with pytest.raises(ep.PromotionRefused) as ei:
        ep.promote(branch, check_only=True)
    msg = str(ei.value)
    assert why in msg and "could not run" in msg and "NEO_PROMOTE_E2E=0" in msg
    # The box, not the branch: the approval must survive the refusal.
    assert ei.value.environmental


def test_skip_tests_does_not_skip_the_e2e(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    run = Runner(default=_report(("E3", "FAIL", "forward sent before go")))
    monkeypatch.setattr(ep, "_e2e_run", run)
    ep.record_approval(branch, sha, ALEX)
    with pytest.raises(ep.PromotionRefused, match="E3"):
        ep.promote(branch, approver=ALEX, skip_tests=True)
    assert run.calls and run.calls[0][0] == sha
    # and nothing moved
    import subprocess
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=deployed,
                          capture_output=True, text=True).stdout.strip()
    assert head != sha


def test_a_green_ship_records_the_e2e_and_runs_the_post_ship_check(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    run = Runner(default=GREEN)
    monkeypatch.setattr(ep, "_e2e_run", run)
    ep.record_approval(branch, sha, ALEX)
    out = ep.promote(branch, approver=ALEX)
    assert out["ok"]
    # The gate ran on the candidate; the post-ship check ran on the DEPLOYED
    # tree (the code the box now serves), report-only.
    assert run.calls[0][0] == sha and "tree" not in run.calls[0][2]
    post = run.calls[-1]
    assert post[1] == "e2e-postship" and Path(post[2]["tree"]) == ep.REPO
    assert out["postship"] == "post-ship e2e E1,S1 passed"
    conn = ep._conn()
    detail = conn.execute("SELECT detail FROM selfmod_promotions WHERE status="
                          "'promoted' ORDER BY id DESC LIMIT 1").fetchone()[0]
    conn.close()
    assert "e2e 3/3 passed" in detail


def test_a_failed_post_ship_check_notifies_and_does_not_roll_back(gated, monkeypatch):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)

    def run(commit, label, **kw):
        if label == "e2e-postship":
            return {"rc": 1, "tail": "", "report": _report(("S1", "FAIL", "no reply"))}
        return {"rc": 0, "tail": "", "report": GREEN}

    told = []
    monkeypatch.setattr(ep, "_e2e_run", run)
    monkeypatch.setattr(ep, "_super_admins", lambda: [ALEX])
    import neo.core.notify_user as nu
    monkeypatch.setattr(nu, "notify_ops_alert",
                        lambda store, **kw: told.append(kw) or "slack")
    ep.record_approval(branch, sha, ALEX)
    out = ep.promote(branch, approver=ALEX)
    assert out["ok"] and "FAILED" in out["postship"]
    import subprocess
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=deployed,
                          capture_output=True, text=True).stdout.strip()
    assert head == sha                       # report only: still shipped
    assert told and told[0]["to_email"] == ALEX and "S1" in told[0]["text"]
    assert any(e["event"] == "postship_e2e_failed" for e in _events(tmp))


@pytest.mark.parametrize("var", ["NEO_PROMOTE_E2E", "ECHO_PROMOTE_E2E"])
def test_the_override_is_the_only_way_past_and_it_is_recorded(gated, monkeypatch, var):
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    run = Runner(default=_report(("E2", "FAIL", "would refuse")))
    monkeypatch.setattr(ep, "_e2e_run", run)
    monkeypatch.setenv(var, "0")
    ep.record_approval(branch, sha, ALEX)
    out = ep.promote(branch, approver=ALEX)
    assert out["ok"] and run.calls == []    # neither the gate nor post-ship ran
    # history
    conn = ep._conn()
    detail = conn.execute("SELECT detail FROM selfmod_promotions WHERE status="
                          "'promoted' ORDER BY id DESC LIMIT 1").fetchone()[0]
    conn.close()
    assert f"e2e OVERRIDDEN ({var}=0)" in detail
    # audit (the card's steps list reads these)
    ev = _events(tmp)
    over = [e for e in ev if e["event"] == "e2e_overridden"]
    assert over and over[0]["var"] == var and "NOT run" in over[0]["detail"]
    assert any("OVERRIDDEN" in (e.get("tests") or "")
               for e in ev if e["event"] == "gates_passed")
    # and the card gets it
    assert ep._LAST_E2E_NOTE and "OVERRIDDEN" in ep._LAST_E2E_NOTE


def test_neo_spelling_wins_over_echo(monkeypatch):
    import neo_promote as ep
    monkeypatch.setenv("ECHO_PROMOTE_E2E", "0")
    monkeypatch.setenv("NEO_PROMOTE_E2E", "1")
    assert ep._e2e_setting() == ("1", "NEO_PROMOTE_E2E")


def test_the_gate_runs_locally_even_in_github_mode(gated, monkeypatch):
    """CI has no model key and no Claude: a green GitHub leg would mean the
    e2e never ran. The gate must not hand it to CI."""
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    ep.record_approval(branch, sha, ALEX)
    monkeypatch.setattr(ep, "SUITES_ON", "github")
    run = Runner(default=GREEN)
    monkeypatch.setattr(ep, "_e2e_run", run)
    ep.promote(branch, check_only=True)
    assert run.calls and run.calls[0][0] == sha


def test_the_real_runner_measures_a_detached_worktree_of_the_candidate(gated, monkeypatch):
    """Not stubbed this time (only the subprocess is): the harness is taken
    from the candidate's OWN tree, run with sends disarmed and no turn token,
    and the worktree is gone afterwards."""
    ep, origin, seed, deployed, tmp = gated
    branch, sha = _selfmod_branch(seed, origin)
    ep._git("fetch", "--quiet", "origin", branch)
    monkeypatch.setenv("ECHO_PROMOTE_E2E_REAL", "1")
    monkeypatch.setenv("ECHO_PROMOTE_TMP", str(tmp))
    # _e2e_run is called without promote(), which is what creates the state
    # db; the gate's router reads its billing policy there and REFUSES when
    # it can't (store_unavailable, 4158 r3) — so materialise it, as promote would
    # (before the turn token below, which forbids an unscoped Store).
    import os
    from neo.core.storage import Store
    Store(Path(os.environ["NEO_STATE_DB"]))
    monkeypatch.setenv("NEO_TURN_TOKEN", "tok")
    seen = {}

    class P:
        returncode = 0
        stdout = stderr = ""

    def fake_run(cmd, cwd=None, env=None, **kw):
        if cmd[:1] == ["git"]:
            return real_run(cmd, cwd=cwd, env=env, **kw)
        seen.update(cmd=cmd, cwd=cwd, env=env)
        out = Path(cmd[cmd.index("--json") + 1])
        out.write_text(json.dumps(GREEN))
        return P()

    import subprocess
    real_run = subprocess.run
    monkeypatch.setattr(ep.subprocess, "run", fake_run)
    # the seed repo has no harness; give the candidate one
    res = ep._e2e_run(sha, "e2e-candidate")
    assert res["report"].get("unavailable", "").startswith("no harness")
    assert not seen

    monkeypatch.setattr(ep, "E2E_HARNESS_REL", Path("app.py"))
    res = ep._e2e_run(sha, "e2e-candidate")
    assert res["rc"] == 0 and res["report"]["ok"]
    wt = Path(seen["cwd"])
    assert wt.name.startswith("echo-promote-e2e-candidate-")
    assert seen["cmd"][seen["cmd"].index("--repo") + 1] == str(wt)
    assert seen["env"]["VULCAN_ENV"] == "test"
    assert "NEO_TURN_TOKEN" not in seen["env"]
    assert not wt.exists()                   # cleaned up


def test_harness_constant_names_a_tracked_file():
    """The gate looks the harness up by E2E_HARNESS_REL inside a checkout of
    the candidate. An earlier change moved the file to tools/e2e/tests/ and left the
    constant behind, so EVERY --check refused "no harness"."""
    import neo_promote as ep
    assert (HERE.parents[2] / ep.E2E_HARNESS_REL).is_file(), ep.E2E_HARNESS_REL


def test_compat_shim_keeps_old_harness_path_runnable():
    """A card tap runs the DEPLOYED engine, and the engine deployed
    before that fix still runs <candidate>/tools/e2e/channel_e2e.py — so until an
    engine with the repointed constant ships, a candidate without a file at
    the OLD path is refused "no harness" at tap time even after its own
    --check passed. Delete the shim and this test once the deployed engine's
    E2E_HARNESS_REL names tools/e2e/tests/channel_e2e.py."""
    shim = HERE.parents[2] / "tools" / "e2e" / "channel_e2e.py"
    assert shim.is_file(), "compat shim missing: a tap on this card would be refused"
    body = shim.read_text()
    assert "tests" in body and "channel_e2e.py" in body and "runpy" in body


def test_harness_path_points_at_a_real_file():
    """An earlier change moved the harness under tools/e2e/tests/ but left the constant
    on the old path, so every promotion refused with "no harness". Pin the
    constant to the file that actually exists in THIS tree."""
    import neo_promote as ep_mod
    repo = Path(__file__).resolve().parents[3]
    assert (repo / ep_mod.E2E_HARNESS_REL).is_file(), ep_mod.E2E_HARNESS_REL
