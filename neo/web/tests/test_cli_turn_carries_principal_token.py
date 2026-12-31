"""The legacy CLI turn carries the requester's NEO_TURN_TOKEN.

A user saved a card through a SECRET_CARD, and the
automatic "secret saved, continue" turn ran with an EMPTY NEO_TURN_TOKEN
(/api/vault -> unauthenticated, pane_status -> "no turn token"). That turn
never reached the session worker (it is absent from session_turns.jsonl); it
fell back to neo_worker -> runner.run -> run_claude, the CLI shape, whose env
was built by auth_env + _with_requester and never minted the token. Only the
SDK/session shape (engine._turn_env) did.

These tests drive the real run_claude up to the Popen and read the env it
would have spawned with.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import runner  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402

OWNER = "owner@example.com"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.delenv("NEO_TURN_TOKEN", raising=False)
    monkeypatch.setenv("ECHO_TURN_USERS", "0")
    # The router only authorises a launch it can pay for: a
    # store that answers "no seat" + an org key in the service env.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-test-principal")


class _NoSeatStore:
    def get_user(self, email):  # the router checks the requester is a user (4158 r3)
        return {"email": email}

    def get_user_settings(self, who):
        return {}

    def get_seat_token(self, who):
        return None

    def seat_status(self, who):
        return {}


def _spawned_env(monkeypatch, tmp_path, **kw) -> dict:
    seen: dict = {}

    def _popen(cmd, **kwargs):
        seen.update(kwargs.get("env") or {})
        raise FileNotFoundError("no claude here")  # stop right at the spawn

    monkeypatch.setattr(runner.subprocess, "Popen", _popen)
    monkeypatch.setattr(runner, "_arm_wrapup_query", lambda ws: None)
    res = runner.run_claude("[auto] card is saved and in place. Continue.",
                            tmp_path, claude_bin="/nonexistent/claude",
                            store=_NoSeatStore(), **kw)
    assert res.error  # the stub really did stop it at Popen
    assert seen, "run_claude never reached Popen"
    return seen


def test_the_auto_continue_cli_turn_carries_the_requesters_token(monkeypatch, tmp_path):
    env = _spawned_env(monkeypatch, tmp_path, task_number=3894, requester=OWNER)
    claims = tp.verify(env.get("NEO_TURN_TOKEN"))
    assert claims is not None, "CLI turn spawned without a valid NEO_TURN_TOKEN"
    assert claims["task_number"] == 3894
    assert claims["requester"] == OWNER


def test_an_inherited_token_for_another_turn_is_replaced(monkeypatch, tmp_path):
    # The parent process must never lend its own principal to this turn.
    monkeypatch.setenv("NEO_TURN_TOKEN", tp.mint(17, "someone-else@example.com"))
    env = _spawned_env(monkeypatch, tmp_path, task_number=3894, requester=OWNER)
    claims = tp.verify(env["NEO_TURN_TOKEN"])
    assert (claims["task_number"], claims["requester"]) == (3894, OWNER)


def test_no_task_no_token(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_TURN_TOKEN", tp.mint(17, "someone-else@example.com"))
    env = _spawned_env(monkeypatch, tmp_path, task_number=None, requester=OWNER)
    assert "NEO_TURN_TOKEN" not in env


def test_the_session_shape_still_carries_it():
    from neo.core import engine
    env = engine._turn_env(requester=OWNER, store=_NoSeatStore(), task_number=3894)
    assert tp.verify(env["NEO_TURN_TOKEN"])["requester"] == OWNER
