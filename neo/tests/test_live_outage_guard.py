"""The live-SDK outage guard: auth breakage FAILS LOUDLY, capacity skips.

Rows 474-479: the box's ~/.claude OAuth expired while the
cached gate baseline remembered the live-SDK tests passing, so every
promotion refused with an unexplained "2 tests fail". The first fix made
those tests SKIP on any outage; Alex rejected that — "it should notify me
I need to re-auth", a silent skip just loses the signal. The contract now:

  1. The tests resolve the same org ANTHROPIC_API_KEY production runs on
     (ensure_sdk_auth_env), so auth "just works" wherever Neo works.
  2. If auth STILL fails, the test fails with AUTH_OUTAGE_MARKER in the
     message and the gate notifies the super admins to re-auth.
  3. Capacity blips (quota/overload) skip — they self-heal, nobody is owed
     an action.

Mutation-tested per feedback_mutation_test_every_guard: each branch of the
classifier is exercised, not just the happy path.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from _pytest.outcomes import Failed, Skipped

from neo.tests.integration import _util  # noqa: E402
from neo.core import notify_user  # noqa: E402


# --- guard_live_outage: the three-way classifier ---------------------------------

def test_auth_failure_FAILS_with_marker_and_cure():
    with pytest.raises(Failed) as exc:
        _util.guard_live_outage("Failed to authenticate: OAuth session expired")
    msg = str(exc.value)
    assert _util.AUTH_OUTAGE_MARKER in msg
    assert "setup-token" in msg  # the cure rides the failure message


@pytest.mark.parametrize("detail", [
    "API error: authentication_error — invalid x-api-key",
    "oauth token has expired, please re-login",
])
def test_other_auth_signatures_also_fail(detail):
    with pytest.raises(Failed):
        _util.guard_live_outage(detail)


@pytest.mark.parametrize("detail", [
    "rate_limit_error: Number of request tokens has exceeded your limit",
    "overloaded_error: Anthropic is temporarily overloaded",
    "Your credit balance is too low",
])
def test_capacity_outage_SKIPS(detail):
    with pytest.raises(Skipped):
        _util.guard_live_outage(detail)


@pytest.mark.parametrize("detail", [
    None,
    "",
    "TypeError: 'NoneType' object is not iterable",  # a real regression
    "tool call never happened",
])
def test_clean_or_regression_output_passes_through(detail):
    assert _util.guard_live_outage(detail) is None


# --- ensure_sdk_auth_env: the runner auths the way Neo does ---------------------

def test_env_key_resolves_from_deployment_env_file(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    envf = tmp_path / ".env"
    envf.write_text('ANTHROPIC_API_KEY="sk-ant-org-real-key"\n')
    import os
    assert _util.ensure_sdk_auth_env(env_file=envf) == "api-key"
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-org-real-key"


def test_placeholder_env_key_does_not_shadow_the_file(tmp_path, monkeypatch):
    """conftest placeholders (and the EMPTY key, see
    reference_tests_inside_echo_empty_api_key) must not mask the real one."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    envf = tmp_path / ".env"
    envf.write_text("ANTHROPIC_API_KEY=sk-ant-org-real-key\n")
    import os
    assert _util.ensure_sdk_auth_env(env_file=envf) == "api-key"
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-org-real-key"


def test_real_env_key_wins_without_touching_the_file(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-already-here")
    envf = tmp_path / ".env"
    envf.write_text("ANTHROPIC_API_KEY=sk-ant-org-file-key\n")
    import os
    assert _util.ensure_sdk_auth_env(env_file=envf) == "api-key"
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-already-here"


def test_no_credential_anywhere_returns_none(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))  # no ~/.claude here
    envf = tmp_path / ".env"
    envf.write_text("OTHER=1\n")
    assert _util.ensure_sdk_auth_env(env_file=envf) is None


# --- notify_auth_outage: the alarm Alex asked for --------------------------------

class _Store:
    def __init__(self):
        self.bells = []

    def get_user(self, email):  # the router checks the requester is a user (4158 r3)
        return {"email": email}

    def seat_status(self, email):  # router seat lookup (4158 r3)
        return {"connected": False, "exhausted_until": 0}

    def get_user_settings(self, email):
        return {}

    def add_notification(self, **kw):
        self.bells.append(kw)


def test_notify_auth_outage_writes_the_bell_row():
    store = _Store()
    # No email/Slack channel is reachable from a test env (env_guard blocks
    # sends there by design), so the return is None — but the in-app bell
    # must land regardless: that is the "I got no alert" failure class.
    notify_user.notify_auth_outage(store, to_email="alex@example.com",
                                   detail="gate could not authenticate")
    assert len(store.bells) == 1
    bell = store.bells[0]
    assert bell["user_email"] == "alex@example.com"
    assert "re-auth" in bell["title"].lower()
