"""Deploy-to-staging for selfmod branches (the super admin: "deploy this to
staging first please — I need that option in a card if a connected staging
server is set").

The engine is ``tools/stage_deploy.py``; the card's button is only an HTTP
wrapper around it. What matters here is the gate behaviour: a deployment with
no staging config has NO staging feature anywhere, refusals happen before
anything is touched, and a crashed run can never leave the card spinning.
No test opens a real ssh connection — the network edge is monkeypatched.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools"))

import stage_deploy  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for k in ("ECHO_STAGING_SSH", "ECHO_STAGING_URL", "ECHO_STAGING_REPO",
              "ECHO_STAGING_SERVICES"):
        monkeypatch.delenv(k, raising=False)
    for k in ("NEO_STAGING_SSH", "NEO_STAGING_URL", "NEO_STAGING_REPO",
              "NEO_STAGING_SERVICES"):
        monkeypatch.delenv(k, raising=False)
    # Each test gets its own ledger, code dir and env file, so a developer
    # box's real config can't leak into the assertions.
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("NEO_HOME", str(tmp_path / "repo"))
    monkeypatch.setenv("NEO_ENV_FILE", str(tmp_path / "data" / "neo.env"))
    monkeypatch.setattr(stage_deploy, "REPO", tmp_path / "repo")


def _configure(monkeypatch, ssh="deploy@staging.example.com",
               url="https://staging.example.com"):
    monkeypatch.setenv("ECHO_STAGING_SSH", ssh)
    monkeypatch.setenv("ECHO_STAGING_URL", url)


# ---------------------------------------------------------------------------
# staging_config — the existence of the feature
# ---------------------------------------------------------------------------

def test_unconfigured_means_no_staging():
    assert stage_deploy.staging_config() is None


def test_config_from_env(monkeypatch, tmp_path):
    _configure(monkeypatch)
    cfg = stage_deploy.staging_config()
    assert cfg is not None
    assert cfg.push_url == f"ssh://deploy@staging.example.com{tmp_path / 'repo'}"
    assert cfg.services == ("neo-web", "neo-sessions")
    assert cfg.url == "https://staging.example.com"


def test_config_from_env_file(monkeypatch, tmp_path):
    """Terminal runs don't get systemd's EnvironmentFile — the tool reads the
    same file itself."""
    envdir = tmp_path / "data"
    envdir.mkdir(parents=True)
    (envdir / "neo.env").write_text(
        "ECHO_STAGING_SSH=deploy@staging.example.com\n"
        "ECHO_STAGING_URL=https://staging.example.com/\n")
    cfg = stage_deploy.staging_config()
    assert cfg is not None and cfg.url == "https://staging.example.com"


@pytest.mark.parametrize("ssh", [
    "-oProxyCommand=evil@host",      # option smuggling
    "root@host extra",                # a second word
    "root@host;id",                   # shell metacharacters
    "ssh://deploy@host",              # a URL is not user@host
])
def test_malformed_ssh_target_disables_staging(monkeypatch, ssh):
    _configure(monkeypatch, ssh=ssh)
    assert stage_deploy.staging_config() is None


def test_non_http_url_disables_staging(monkeypatch):
    _configure(monkeypatch, url="ftp://staging.example.com")
    assert stage_deploy.staging_config() is None


# ---------------------------------------------------------------------------
# Refusals — before anything is touched
# ---------------------------------------------------------------------------

def test_stage_refuses_when_unconfigured():
    with pytest.raises(stage_deploy.StagingRefused, match="staging_not_configured"):
        stage_deploy.stage("selfmod/x", None, "alex@example.com")


@pytest.mark.parametrize("branch", [
    "main",                            # not a selfmod branch
    "selfmod/x;rm -rf /",              # shell metacharacters
    "selfmod/x y",                     # whitespace
    "-selfmod/x",                      # flag injection
])
def test_stage_refuses_bad_branches(monkeypatch, branch):
    _configure(monkeypatch)
    with pytest.raises(stage_deploy.StagingRefused):
        stage_deploy.stage(branch, None, None)


def test_stage_refuses_malformed_sha(monkeypatch):
    _configure(monkeypatch)
    with pytest.raises(stage_deploy.StagingRefused, match="malformed"):
        stage_deploy.stage("selfmod/x", "zzzz", None)


def test_stage_refuses_moved_branch_before_recording(monkeypatch):
    """An approval-style pin: the deploy targets the commit the human looked
    at, or it refuses — and a refusal must leave no ledger row behind."""
    _configure(monkeypatch)
    monkeypatch.setattr(stage_deploy, "_git",
                        lambda *a, **k: "f" * 40 if a[0] == "rev-parse" else "")
    with pytest.raises(stage_deploy.StagingRefused, match="branch_moved"):
        stage_deploy.stage("selfmod/x", "abcd1234", None)
    assert stage_deploy.last_for_branch("selfmod/x") is None


# ---------------------------------------------------------------------------
# Ledger — what the card polls
# ---------------------------------------------------------------------------

def test_ledger_round_trip():
    rid = stage_deploy._record("selfmod/x", "a" * 40, "alex@example.com")
    run = stage_deploy.last_for_branch("selfmod/x")
    assert run and run["status"] == "staging" and run["sha"] == "a" * 40
    stage_deploy._settle(rid, "staged")
    run = stage_deploy.last_for_branch("selfmod/x")
    assert run and run["status"] == "staged" and run["at"]


def test_stale_running_row_reads_as_failed(monkeypatch):
    """A run that died without settling must give the button back — the same
    self-heal the promotion card's spinner has."""
    stage_deploy._record("selfmod/x", "a" * 40, None)
    future = time.time() + stage_deploy.STALE_RUN_SECS + 60
    monkeypatch.setattr(stage_deploy.time, "time", lambda: future)
    run = stage_deploy.last_for_branch("selfmod/x")
    assert run and run["status"] == "failed"


def test_unknown_branch_has_no_run():
    assert stage_deploy.last_for_branch("selfmod/never") is None


# ---------------------------------------------------------------------------
# The deploy path — ssh mocked, order asserted
# ---------------------------------------------------------------------------

def _fake_remote(calls):
    """A staging box: answers rev-parse, records everything else."""
    def ssh(cfg, command, timeout=120):
        calls.append(command)
        if "rev-parse HEAD" in command:
            return "b" * 40 + "\nselfmod/old"
        return ""
    return ssh


def test_successful_deploy_settles_staged(monkeypatch):
    _configure(monkeypatch)
    sha = "a" * 40
    calls: list[str] = []
    git_calls: list[tuple] = []

    def fake_git(*a, **k):
        git_calls.append(a)
        if a[0] == "rev-parse":
            return sha
        return "web/src/x.ts" if a[0] == "diff" else ""

    monkeypatch.setattr(stage_deploy, "_git", fake_git)
    monkeypatch.setattr(stage_deploy, "_ssh", _fake_remote(calls))
    monkeypatch.setattr(stage_deploy, "_healthy", lambda cfg, wait_secs=0: True)

    out = stage_deploy.stage("selfmod/x", sha[:12], "alex@example.com")
    assert out["ok"] and out["sha"] == sha and out["spa_rebuilt"]
    run = stage_deploy.last_for_branch("selfmod/x")
    assert run and run["status"] == "staged"
    # The candidate travels on its own ref — never a checked-out branch.
    assert any(a[0] == "push" and "refs/staging/candidate" in a[-1] for a in git_calls)
    joined = "\n".join(calls)
    assert f"git checkout -q -B selfmod/x {sha}" in joined
    assert "deploy_spa.sh" in joined and "systemctl restart" in joined


def test_unhealthy_deploy_rolls_back_and_settles_failed(monkeypatch):
    _configure(monkeypatch)
    sha = "a" * 40
    calls: list[str] = []
    monkeypatch.setattr(stage_deploy, "_git",
                        lambda *a, **k: sha if a[0] == "rev-parse" else "")
    monkeypatch.setattr(stage_deploy, "_ssh", _fake_remote(calls))
    monkeypatch.setattr(stage_deploy, "_healthy", lambda cfg, wait_secs=0: False)

    out = stage_deploy.stage("selfmod/x", None, None)
    assert not out["ok"]
    run = stage_deploy.last_for_branch("selfmod/x")
    assert run and run["status"] == "failed" and "rolled back" in (run["detail"] or "")
    # It went back to the PREVIOUS branch and sha, then restarted again.
    assert any("checkout -q -B selfmod/old " + "b" * 40 in c for c in calls)
    assert sum("systemctl restart" in c for c in calls) == 2


def test_exploding_deploy_never_leaves_the_row_open(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setattr(stage_deploy, "_git",
                        lambda *a, **k: "a" * 40 if a[0] == "rev-parse" else "")

    def boom(cfg, command, timeout=120):
        raise stage_deploy.StagingRefused("staging ssh failed (cd…): no route")

    monkeypatch.setattr(stage_deploy, "_ssh", boom)
    with pytest.raises(stage_deploy.StagingRefused):
        stage_deploy.stage("selfmod/x", None, None)
    run = stage_deploy.last_for_branch("selfmod/x")
    assert run and run["status"] == "failed"


def test_spa_rebuild_skipped_when_mocks_untouched(monkeypatch):
    _configure(monkeypatch)
    sha = "a" * 40
    calls: list[str] = []
    monkeypatch.setattr(stage_deploy, "_git",
                        lambda *a, **k: sha if a[0] == "rev-parse" else "")
    monkeypatch.setattr(stage_deploy, "_ssh", _fake_remote(calls))
    monkeypatch.setattr(stage_deploy, "_healthy", lambda cfg, wait_secs=0: True)
    out = stage_deploy.stage("selfmod/x", None, None)
    assert out["ok"] and not out["spa_rebuilt"]
    assert not any("deploy_spa.sh" in c for c in calls)


def test_unknown_previous_sha_rebuilds_spa():
    """Unknown ⇒ rebuild: an extra build is cheap, a missed one is the
    'the fix shipped but nothing changed' trap."""
    assert stage_deploy._spa_changed("", "a" * 40) is True


# ---------------------------------------------------------------------------
# The single slot — warn before replacing someone else's branch (
# two selfmod streams silently stomped each other's staging builds)
# ---------------------------------------------------------------------------

def test_empty_ledger_has_no_occupant():
    assert stage_deploy.occupant() is None


def test_occupant_is_newest_staged_run_across_branches():
    rid = stage_deploy._record("selfmod/theirs", "b" * 40, "gray@example.com")
    stage_deploy._settle(rid, "staged")
    # A later FAILED run does not take the slot — the box still runs theirs.
    rid2 = stage_deploy._record("selfmod/broken", "c" * 40, "alex@example.com")
    stage_deploy._settle(rid2, "failed", "unhealthy")
    occ = stage_deploy.occupant()
    assert occ and occ["branch"] == "selfmod/theirs"
    assert occ["requested_by"] == "gray@example.com"


def _occupy(branch="selfmod/theirs", who="gray@example.com"):
    rid = stage_deploy._record(branch, "b" * 40, who)
    stage_deploy._settle(rid, "staged")


def _deployable(monkeypatch, sha):
    _configure(monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(stage_deploy, "_git",
                        lambda *a, **k: sha if a[0] == "rev-parse" else "")
    monkeypatch.setattr(stage_deploy, "_ssh", _fake_remote(calls))
    monkeypatch.setattr(stage_deploy, "_healthy", lambda cfg, wait_secs=0: True)
    return calls


def test_stage_refuses_when_another_branch_holds_staging(monkeypatch):
    _deployable(monkeypatch, "a" * 40)
    _occupy()
    with pytest.raises(stage_deploy.StagingRefused) as e:
        stage_deploy.stage("selfmod/mine", None, "alex@example.com")
    msg = str(e.value)
    assert "staging_occupied" in msg
    assert "selfmod/theirs" in msg and "gray@example.com" in msg
    assert "--take-over" in msg
    # Refused BEFORE recording — the candidate branch gained no ledger row.
    assert stage_deploy.last_for_branch("selfmod/mine") is None


def test_same_branch_redeploy_never_trips_the_occupancy_gate(monkeypatch):
    """Iterating on your own staged branch is the normal loop."""
    _deployable(monkeypatch, "a" * 40)
    _occupy(branch="selfmod/mine", who="alex@example.com")
    out = stage_deploy.stage("selfmod/mine", None, "alex@example.com")
    assert out["ok"]


def test_take_over_bumps_the_occupant(monkeypatch):
    _deployable(monkeypatch, "a" * 40)
    _occupy()
    out = stage_deploy.stage("selfmod/mine", None, "alex@example.com",
                             take_over=True)
    assert out["ok"]
    occ = stage_deploy.occupant()
    assert occ and occ["branch"] == "selfmod/mine"
