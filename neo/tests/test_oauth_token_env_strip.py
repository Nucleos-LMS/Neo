"""The DEFAULT spawn meter is the org API key, and the OAuth token is
stripped (shipped; policy moved to spawn_options).

Real failure (an 8h debugging cycle):

  Neo's spawned Claude subprocesses kept reporting that Read.AI,
  ClickUp, Notion, Webflow, Figma, Slack, and Superhuman MCPs weren't
  loaded — even on FRESH sessions. Direct env diff revealed: when
  CLAUDE_CODE_OAUTH_TOKEN is set in the subprocess environment, the
  claude_code CLI authenticates via that token and BYPASSES the
  file-based session at ~/.claude/.credentials.json which holds the
  claude.ai connector grants. Result: mcp_servers=[].

  Reproduced cleanly with `env -i + CLAUDE_CODE_OAUTH_TOKEN` → 0
  servers; same env minus the var → 14 servers, 11 connected.

WHY THIS FILE CHANGED SHAPE. The strip used to be a dict
comprehension inline in runner.py, and these tests grepped runner.py's
source for it. The decision now lives in ONE place —
spawn_options.auth_env — shared by the CLI path, the SDK path and the
session daemon, because seat-first billing needed the same choke point
and three copies of a billing rule is how you get three behaviours.

So the tests assert the BEHAVIOUR at its new home rather than a string
in a particular file: with no opted-in requester, the env a spawn gets
has no CLAUDE_CODE_OAUTH_TOKEN and keeps everything else. That is a
stronger check than the grep ever was — the grep passed on a file that
mentioned the variable, not on one that removed it.
"""
from __future__ import annotations

import sys
from pathlib import Path
import pytest  # noqa: E402

from neo.core import spawn_options  # noqa: E402

# No requester here: these are SYSTEM spawns, which the router pays for only
# when they name themselves. The org key comes from the service
# env, never from the env handed in.
JOB = {"system_job": "triage"}


@pytest.fixture(autouse=True)
def _org_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-fake")


def _env_with_token() -> dict:
    return {
        "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-fake",
        "ANTHROPIC_API_KEY": "sk-ant-api-fake",
        "PATH": "/usr/bin",
        "HOME": "/home/svc",
        "SLACK_BOT_TOKEN": "xoxb-fake",
    }


def test_default_env_strips_oauth_token():
    """No requester, no opt-in → the token is gone. Without this strip the
    CLI uses the env-var token (no connector grants) instead of the
    file-based session."""
    env, meter = spawn_options.auth_env(_env_with_token(), **JOB)
    assert not env.get("CLAUDE_CODE_OAUTH_TOKEN")   # blanked: the SDK merges os.environ back
    assert meter == spawn_options.API_METER


def test_strip_is_surgical_other_vars_pass_through():
    """Only CLAUDE_CODE_OAUTH_TOKEN goes. PATH, HOME, ANTHROPIC_API_KEY and
    SLACK_BOT_TOKEN must still reach the subprocess."""
    env, _ = spawn_options.auth_env(_env_with_token(), **JOB)
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-api-fake"
    assert env["SLACK_BOT_TOKEN"] == "xoxb-fake"
    assert env["PATH"] == "/usr/bin"
    assert env["HOME"] == "/home/svc"


def test_auth_env_does_not_mutate_the_caller_env():
    """A spawn decision must not reach back and edit os.environ (or whatever
    mapping it was handed) — that would strip the token process-wide."""
    src = _env_with_token()
    spawn_options.auth_env(src, **JOB)
    assert src["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat-fake"


def test_sdk_env_has_no_token_by_default(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-fake")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-fake")
    env = spawn_options.sdk_env(**JOB)
    assert not env.get("CLAUDE_CODE_OAUTH_TOKEN")   # blanked: the SDK merges os.environ back
    assert env.get("ANTHROPIC_API_KEY") == "sk-ant-api-fake"


def test_an_unnamed_system_spawn_gets_no_env_at_all():
    with pytest.raises(spawn_options.Unauthorized):
        spawn_options.sdk_env()


def test_runner_popen_uses_the_policy_env_not_raw_environ():
    """runner.py must hand Popen the env auth_env built, not {**os.environ}
    — otherwise the strip is a no-op no matter where it lives."""
    src = (Path(__file__).resolve().parents[2] / "neo" / "core" / "runner.py").read_text()
    popen_idx = src.find("subprocess.Popen(")
    assert popen_idx > 0, "runner.py must call subprocess.Popen for the claude subprocess"
    env_idx = src.find("env=", popen_idx, popen_idx + 1500)
    assert env_idx > 0, "Popen call must include env= kwarg"
    after_env = src[env_idx:env_idx + 80]
    assert "subprocess_env" in after_env, (
        "Popen env= must reference the env auth_env returned"
    )
    assert "{**os.environ}" not in after_env


def test_policy_explains_why_in_comment():
    """The strip is non-obvious — anyone reading it needs to know WHY, or a
    future refactor 'fixes' the apparent omission."""
    src = (Path(__file__).resolve().parents[2] / "neo" / "core" / "spawn_options.py").read_text()
    idx = src.find("CLAUDE_CODE_OAUTH_TOKEN")
    assert idx > 0
    context = src[max(0, idx - 2500):idx + 2500].lower()
    assert "mcp_servers" in context or "connector" in context, (
        "the policy must explain that this env var bypasses the "
        "connector-grant-bearing OAuth session"
    )
    assert "credentials" in context or "file-based" in context, (
        "the policy must reference the file-based session"
    )


# --- the CLI's auto-compact window rides every child env --------

def test_child_env_caps_the_auto_compact_window_by_default(monkeypatch):
    monkeypatch.delenv("ECHO_AUTO_COMPACT_WINDOW", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
    env = spawn_options.sdk_env(**JOB)
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"
    env2, _meter = spawn_options.sdk_env_metered(**JOB)
    assert env2["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"


def test_auto_compact_window_is_configurable_and_can_be_turned_off(monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", raising=False)
    monkeypatch.setenv("ECHO_AUTO_COMPACT_WINDOW", "150000")
    assert spawn_options.sdk_env(**JOB)["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "150000"
    monkeypatch.setenv("ECHO_AUTO_COMPACT_WINDOW", "0")
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in spawn_options.sdk_env(**JOB)
    monkeypatch.setenv("ECHO_AUTO_COMPACT_WINDOW", "garbage")
    assert spawn_options.sdk_env(**JOB)["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"


def test_an_operator_pinned_window_is_left_alone(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "123456")
    monkeypatch.setenv("ECHO_AUTO_COMPACT_WINDOW", "150000")
    assert spawn_options.sdk_env(**JOB)["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "123456"
