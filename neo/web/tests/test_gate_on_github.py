"""The gate measured on GitHub, and environmental refusals that retry.

ECHO_PROMOTE_SUITES_ON=github replaces the three local pytest legs with the
commit statuses `neo-gate/<leg>` that .github/workflows/test.yml publishes.
An environmental refusal (box unhealthy, CI pending) arms its own retry.

Mutation checks: route _failures_at past the github branch and the first
test runs real suites (and fails on the fake sha); drop the attempt cap and
the retry test spawns at attempt 3.
"""
from __future__ import annotations

import argparse
import importlib
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))


def _load_engine(name="neo_promote"):
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / "neo_promote.py")
    mod = importlib.util.module_from_spec(spec)
    return spec, mod


# The legs come from the engine itself, so this file pins the plumbing, not
# one spelling of the suite names.
_spec, _np = _load_engine("_neo_promote_legs")
_spec.loader.exec_module(_np)
WEB, CORE, VOICE = (s[0] for s in _np.SUITES)
CTX_WEB, CTX_CORE, CTX_VOICE = (f"neo-gate/{leg}" for leg in (WEB, CORE, VOICE))


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_HOME", str(tmp_path / "repo"))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "promote.db"))
    monkeypatch.setenv("ECHO_PROMOTE_LOG", str(tmp_path / "promotions.jsonl"))
    monkeypatch.setenv("ECHO_PROMOTE_SUITES_ON", "github")
    monkeypatch.setenv("ECHO_PROMOTE_GITHUB_WAIT", "0")
    monkeypatch.setenv("ECHO_PROMOTE_GITHUB_POLL", "0")
    # BY FILE PATH, not `import neo_promote` + reload: an earlier test (a
    # route fixture's _promoter()) can leave the DEPLOYED tree's engine in
    # sys.modules, and reload() re-executes whichever file that module came
    # from — so these tests measured the old code whenever they ran after it
    # (the red-leg wait passed alone, failed in a batch).
    spec = importlib.util.spec_from_file_location(
        "neo_promote", ROOT / "tools" / "neo_promote.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "neo_promote", mod)
    spec.loader.exec_module(mod)
    return mod


def _statuses(**states):
    # The spa leg is a gated context too (GITHUB_CONTEXTS); green unless a
    # test says otherwise, so each test names only the legs it is about.
    states = {"neo-gate/spa": "success", **states}
    return {"state": "x", "statuses": [{"context": c, "state": s} for c, s in states.items()]}


def test_three_green_legs_measure_as_no_failures(engine, monkeypatch):
    monkeypatch.setattr(engine, "_github_commit_status", lambda sha: _statuses(**{
        CTX_WEB: "success", CTX_CORE: "success",
        CTX_VOICE: "success"}))
    assert engine._failures_at("deadbeef" * 5, "candidate") == set()


def test_a_red_leg_is_a_named_failure(engine, monkeypatch):
    green_base = "b" * 40

    def status(sha):
        red = "success" if sha == green_base else "failure"
        return _statuses(**{
            CTX_WEB: "success", CTX_CORE: red,
            CTX_VOICE: "success"})

    monkeypatch.setattr(engine, "_github_commit_status", status)
    assert engine._failures_at("deadbeef" * 5, "candidate") == {"github:" + CTX_CORE}
    # The confirmation pass has nothing to re-run: a red leg that is green at
    # the baseline is confirmed.
    assert engine._confirm_new_failures("c" * 40, green_base, ["github:" + CTX_CORE]) == (
        ["github:" + CTX_CORE], [], [])


def test_a_stale_cached_baseline_is_rechecked_against_the_baselines_own_ci(
        engine, monkeypatch, tmp_path):
    """One batch cached 3 ids
    (the core leg) as its full measurement while the web leg's 81 were still running,
    then seeded that as the next baseline. Every --check for 40 minutes
    refused "81 new failures" that CI reported on the deploy commit itself.
    The confirmation pass now re-reads the baseline's own CI result: ids red
    there too are pre-existing, the lying cache entry is dropped, and a
    failure that is NOT red at the baseline still refuses.
    Mutation check: return list(new) unconditionally in github mode (the old
    code) and the first assertion fails."""
    old = "neo/web/tests/test_x.py::test_pre_existing"
    broke = "neo/web/tests/test_x.py::test_the_branch_broke_this"
    base_sha, cand_sha = "b" * 40, "c" * 40
    monkeypatch.setattr(engine, "BASELINE_CACHE_DIR", tmp_path / "bcache")
    engine._baseline_cache_write(base_sha, set())       # the stale entry
    calls = []

    def fake_github(commit, label, *, only_files=None, contexts=None):
        calls.append((commit, label))
        assert commit == base_sha, "only the BASELINE is re-read"
        return {old}

    monkeypatch.setattr(engine, "_failures_from_github", fake_github)
    still, unrepro, also_base = engine._confirm_new_failures(
        cand_sha, base_sha, [old, broke])
    assert also_base == [old]
    assert still == [broke], "a failure green at the baseline must still refuse"
    assert unrepro == []
    assert calls == [(base_sha, "confirm-baseline")]
    assert not (tmp_path / "bcache" / f"{base_sha}.json").exists(), (
        "the cache entry CI just disproved must not refuse the next branch")


def test_an_unreadable_baseline_recheck_believes_the_first_measurement(engine, monkeypatch):
    """FAIL CLOSED: the re-read is a courtesy; GitHub down must not wave a
    branch through."""
    def boom(commit, label, **kw):
        raise engine.PromotionRefused("statuses unreadable", environmental=True)
    monkeypatch.setattr(engine, "_failures_from_github", boom)
    tid = "neo/web/tests/test_x.py::test_y"
    assert engine._confirm_new_failures("c" * 40, "b" * 40, [tid]) == ([tid], [], [])


def test_a_pending_leg_is_an_environmental_refusal(engine, monkeypatch):
    monkeypatch.setattr(engine, "_github_commit_status", lambda sha: _statuses(**{
        CTX_WEB: "success", CTX_CORE: "pending"}))
    with pytest.raises(engine.PromotionRefused) as ei:
        engine._failures_at("deadbeef" * 5, "candidate")
    assert getattr(ei.value, "environmental", False) is True
    assert VOICE in str(ei.value) and CORE in str(ei.value)


def test_a_red_leg_waits_for_the_legs_still_running(engine, monkeypatch):
    """The voice leg went red while the core and web
    legs were still running, and the engine answered with voice's ids
    alone — cached as a FULL measurement. The answer must include every leg."""
    seq = iter([
        _statuses(**{CTX_WEB: "pending", CTX_CORE: "pending",
                     CTX_VOICE: "failure"}),
        _statuses(**{CTX_WEB: "success", CTX_CORE: "failure",
                     CTX_VOICE: "failure"}),
    ])
    monkeypatch.setattr(engine, "GITHUB_WAIT_SECS", 60)
    monkeypatch.setattr(engine, "_github_commit_status", lambda sha: next(seq))
    assert engine._failures_at("deadbeef" * 5, "candidate") == {
        "github:" + CTX_VOICE, "github:" + CTX_CORE}


def test_a_red_leg_with_a_leg_that_never_finishes_is_environmental(engine, monkeypatch):
    monkeypatch.setattr(engine, "_github_commit_status", lambda sha: _statuses(**{
        CTX_WEB: "pending", CTX_CORE: "success",
        CTX_VOICE: "failure"}))
    with pytest.raises(engine.PromotionRefused) as ei:
        engine._failures_at("deadbeef" * 5, "candidate")
    assert getattr(ei.value, "environmental", False) is True
    assert WEB in str(ei.value)


def test_unreachable_github_is_environmental_not_a_verdict(engine, monkeypatch):
    def boom(sha):
        raise OSError("403")
    monkeypatch.setattr(engine, "_github_commit_status", boom)
    with pytest.raises(engine.PromotionRefused) as ei:
        engine._failures_at("deadbeef" * 5, "candidate")
    assert getattr(ei.value, "environmental", False) is True


def test_an_expired_token_with_an_unreadable_pem_names_the_fix(engine, monkeypatch):
    def denied(sha):
        raise PermissionError(13, "Permission denied", "/nonexistent/secrets/github-app.pem")
    monkeypatch.setattr(engine, "_github_commit_status", denied)
    from neo.domain import github_app
    monkeypatch.setattr(github_app, "_read_cached_token", lambda: None)
    with pytest.raises(engine.PromotionRefused) as ei:
        engine._failures_at("deadbeef" * 5, "candidate")
    msg = str(ei.value)
    assert msg.startswith("GitHub token expired; run: sudo systemctl start "), msg
    assert "-github-token.service" in msg and "github-app.pem" in msg
    assert ei.value.environmental is True
    # any other unreadable-GitHub failure keeps the plain message
    monkeypatch.setattr(engine, "_github_commit_status",
                        lambda sha: (_ for _ in ()).throw(OSError("403")))
    with pytest.raises(engine.PromotionRefused) as ei:
        engine._failures_at("deadbeef" * 5, "candidate")
    assert "token expired" not in str(ei.value)


def _args(**kw):
    base = dict(branch="selfmod/x-2026-10-30", approver="alex@example.com", check=False,
                task=None, no_restart=False, env_retry_attempt=1)
    base.update(kw)
    return argparse.Namespace(**base)


def test_an_environmental_refusal_arms_one_retry(engine, monkeypatch):
    spawned = []
    monkeypatch.setattr(engine, "ENV_RETRY_DELAY_SECS", 7)
    out = {"ok": False, "environmental": True, "refused": "health probe timed out"}
    armed = engine._maybe_arm_env_retry(
        _args(task=3051), out, spawn=lambda argv, delay: spawned.append((argv, delay)) or 4242)
    assert armed and armed["attempt"] == 2 and armed["pid"] == 4242
    argv, delay = spawned[0]
    assert delay == 7
    assert argv[argv.index("--env-retry-attempt") + 1] == "2"
    assert "--branch" in argv and "--approver" in argv and "--task" in argv
    assert "--recover" not in argv, "a retry waits for health; it never skips the probe"


def test_the_retry_stops_at_the_cap_and_never_fires_on_a_verdict(engine, monkeypatch):
    spawned = []
    spy = lambda argv, delay: spawned.append(argv) or 1  # noqa: E731
    env_out = {"ok": False, "environmental": True, "refused": "pending"}
    assert engine._maybe_arm_env_retry(_args(env_retry_attempt=engine.ENV_RETRY_MAX), env_out, spawn=spy) is None
    verdict = {"ok": False, "environmental": False, "refused": "2 tests fail"}
    assert engine._maybe_arm_env_retry(_args(), verdict, spawn=spy) is None
    assert engine._maybe_arm_env_retry(_args(), {"ok": True}, spawn=spy) is None
    assert spawned == []


def test_a_check_retries_as_a_check_never_as_a_ship(engine, monkeypatch):
    # a --check refused "still pending" was excluded from the
    # retry, so nothing re-measured. It retries now — and stays a preview.
    spawned = []
    env_out = {"ok": False, "environmental": True, "refused": "pending"}
    armed = engine._maybe_arm_env_retry(
        _args(check=True, task=4080), env_out,
        spawn=lambda argv, delay: spawned.append(argv) or 9)
    assert armed and armed["attempt"] == 2
    assert "--check" in spawned[0], "a retried preview must never become a ship"
    spawned.clear()
    engine._maybe_arm_env_retry(_args(), env_out,
                                spawn=lambda argv, delay: spawned.append(argv) or 9)
    assert "--check" not in spawned[0], "a retried ship stays a ship"


def test_the_default_wait_outlasts_the_slowest_leg(tmp_path, monkeypatch):
    # the web leg took 37m08s on GitHub (20:03:30->20:40:38Z);
    # the old 1800s default refused every check run right after a push.
    # Later the leg ran 50-63 min, so the 3600s
    # default refused a commit while its web leg was still running.
    for k in ("NEO_PROMOTE_GITHUB_WAIT", "ECHO_PROMOTE_GITHUB_WAIT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_HOME", str(tmp_path / "repo"))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "promote.db"))
    monkeypatch.setenv("ECHO_PROMOTE_LOG", str(tmp_path / "promotions.jsonl"))
    spec = importlib.util.spec_from_file_location(
        "neo_promote", ROOT / "tools" / "neo_promote.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "neo_promote", mod)
    spec.loader.exec_module(mod)
    web_leg_secs = 63 * 60
    assert mod.GITHUB_WAIT_SECS >= web_leg_secs * 1.5


def _drive_main(engine, monkeypatch, exc, argv):
    """Run main() with promote() raising ``exc``; return the spawned argvs."""
    spawned = []
    monkeypatch.setattr(engine, "_spawn_detached",
                        lambda argv, delay: spawned.append(argv) or 77)
    monkeypatch.setattr(engine, "_arm_lifecycle", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_lifecycle_done", lambda *a, **k: None)
    monkeypatch.setattr(engine, "remember_branch_task", lambda *a, **k: None)
    monkeypatch.setattr(engine, "post_approval_card", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_record_refusal", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_settle_open_approval", lambda *a, **k: None)

    def refuse(*a, **k):
        raise exc
    monkeypatch.setattr(engine, "promote", refuse)
    assert engine.main(argv) == 3
    return spawned


def test_a_pending_ci_refusal_from_main_really_arms_the_retry(engine, monkeypatch):
    # promote() RAISES; main() caught it and returned 3 without ever reaching
    # _maybe_arm_env_retry, so no environmental refusal was ever retried
    # (no env_refusal_retry_armed in promotions.jsonl).
    exc = engine.PromotionRefused(
        f"GitHub gate for 5a60a62e still pending after 1800s: {CTX_WEB}",
        environmental=True)
    spawned = _drive_main(engine, monkeypatch, exc,
                          ["--branch", "selfmod/x-2026-12-04", "--check", "--task", "4080"])
    assert len(spawned) == 1
    argv = spawned[0]
    assert "--check" in argv and argv[argv.index("--env-retry-attempt") + 1] == "2"
    import os
    log = Path(os.environ["ECHO_PROMOTE_LOG"]).read_text()
    assert "env_refusal_retry_armed" in log, "the retry must be on the record"
    spawned = _drive_main(engine, monkeypatch, exc,
                          ["--branch", "selfmod/x-2026-12-04", "--approver", "a@b.c"])
    assert len(spawned) == 1 and "--check" not in spawned[0]


def test_a_verdict_refusal_from_main_arms_nothing(engine, monkeypatch):
    exc = engine.PromotionRefused("2 new test failures")
    assert _drive_main(engine, monkeypatch, exc,
                       ["--branch", "selfmod/x-2026-12-04", "--check"]) == []


# A box whose trusted check names did not match any
# leg the change needed measured NOTHING and reported "no new failures". An
# empty intersection is a refusal, never a vacuous green.
def test_no_trusted_check_for_the_needed_legs_refuses(engine, monkeypatch):
    monkeypatch.setattr(engine, "GITHUB_CONTEXTS", ("old-gate/a", "old-gate/b"))
    monkeypatch.setattr(engine, "_github_commit_status", lambda sha: _statuses())
    with pytest.raises(engine.PromotionRefused, match="measure nothing"):
        engine._failures_at("deadbeef" * 5, "candidate", suites=(WEB, CORE))


def test_github_mode_with_no_configured_checks_refuses(engine, monkeypatch):
    monkeypatch.setattr(engine, "GITHUB_CONTEXTS", ())
    monkeypatch.setattr(engine, "_github_commit_status", lambda sha: _statuses())
    with pytest.raises(engine.PromotionRefused, match="measure nothing"):
        engine._failures_at("deadbeef" * 5, "candidate")


def test_a_no_legs_change_class_still_passes_without_waiting(engine, monkeypatch):
    # suites=() is a change class that needs no legs (e.g. docs-only): that
    # stays a pass, so the fail-closed rule above is not over-broad.
    monkeypatch.setattr(engine, "_github_commit_status", lambda sha: pytest.fail("waited"))
    assert engine._failures_at("deadbeef" * 5, "candidate", suites=()) == set()
