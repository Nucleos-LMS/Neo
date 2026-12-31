"""neo.core.env_guard.assert_can_send: raises off-prod, raises under pytest, no-op on prod.

THE INTERLOCK. The guard used to key off ``VULCAN_ENV`` alone.
``VULCAN_ENV=prod`` is exported in prod's ordinary shell and on every
``echo-*.service``, and no conftest overrode it, so a plain ``pytest``
ran the whole suite with this guard silently returning. These tests pin that
being under pytest wins over any environment.
"""
import sys
from pathlib import Path

import pytest
from neo.core import env_guard  # noqa: E402


def _not_under_test(monkeypatch):
    """Simulate a non-pytest interpreter.

    Both signals must go: the env var AND the imported-module sentinel.
    """
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(env_guard, "under_test", lambda: False)


def test_raises_when_staging(monkeypatch):
    _not_under_test(monkeypatch)
    monkeypatch.setenv("VULCAN_ENV", "staging")
    with pytest.raises(RuntimeError, match="outbound send blocked"):
        env_guard.assert_can_send("email")


def test_raises_when_unset(monkeypatch):
    _not_under_test(monkeypatch)
    monkeypatch.delenv("VULCAN_ENV", raising=False)
    with pytest.raises(RuntimeError, match="outbound send blocked"):
        env_guard.assert_can_send("slack")


def test_noop_when_prod(monkeypatch):
    _not_under_test(monkeypatch)
    monkeypatch.setenv("VULCAN_ENV", "prod")
    env_guard.assert_can_send("email")  # must not raise
    env_guard.assert_can_send("call")


# --- the interlock itself ---------------------------------------------------

def test_under_test_beats_prod_env(monkeypatch):
    """THE REGRESSION TEST. VULCAN_ENV=prod must NOT re-open the send path
    while pytest is running — that combination is precisely what shipped."""
    monkeypatch.setenv("VULCAN_ENV", "prod")
    monkeypatch.delenv("ECHO_ALLOW_TEST_SEND", raising=False)
    with pytest.raises(RuntimeError, match="under pytest"):
        env_guard.assert_can_send("draft")


def test_under_test_detected_without_the_env_var(monkeypatch):
    """``PYTEST_CURRENT_TEST`` is unset at import/collection time, so the
    sys.modules sentinel has to carry the check on its own."""
    monkeypatch.setenv("VULCAN_ENV", "prod")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("ECHO_ALLOW_TEST_SEND", raising=False)
    assert env_guard.under_test() is True
    with pytest.raises(RuntimeError, match="under pytest"):
        env_guard.assert_can_send("email")


def test_integration_escape_hatch(monkeypatch):
    """``neo/tests/integration/`` really does transmit (to a dedicated
    test channel) and opts out explicitly."""
    monkeypatch.setenv("VULCAN_ENV", "prod")
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")
    env_guard.assert_can_send("slack")  # must not raise


def test_escape_hatch_is_inert_outside_pytest(monkeypatch):
    """The hatch answers "may this TEST send?" and nothing else.

    Inside pytest it fully permits, so a marked test needs no other env
    edits. Outside pytest it must be inert: a staging box that happens to
    export the variable still gets refused by the environment check, so the
    hatch can never become a way to send from a non-prod deployment."""
    _not_under_test(monkeypatch)
    monkeypatch.setenv("ECHO_ALLOW_TEST_SEND", "1")
    monkeypatch.setenv("VULCAN_ENV", "staging")
    with pytest.raises(RuntimeError, match="VULCAN_ENV != prod"):
        env_guard.assert_can_send("email")


# --- narrow staging Slack allowance -----------------------------
#
# Testing the hosted Slack intake end to end needs the STAGING bot to answer
# in its own allowlisted channels. The allowance is deliberately tiny: exactly
# VULCAN_ENV=staging, exactly kind="slack", exactly a channel listed in
# ECHO_STAGING_SLACK_CHANNELS, and never under pytest.

def test_staging_slack_allowed_for_allowlisted_channel(monkeypatch):
    _not_under_test(monkeypatch)
    monkeypatch.setenv("VULCAN_ENV", "staging")
    monkeypatch.setenv("ECHO_STAGING_SLACK_CHANNELS", "C0TEST1, C0TEST2")
    env_guard.assert_can_send("slack", target="C0TEST1")  # must not raise
    env_guard.assert_can_send("slack", target="C0TEST2")


def test_staging_slack_blocked_for_other_channel(monkeypatch):
    _not_under_test(monkeypatch)
    monkeypatch.setenv("VULCAN_ENV", "staging")
    monkeypatch.setenv("ECHO_STAGING_SLACK_CHANNELS", "C0TEST1")
    with pytest.raises(RuntimeError, match="outbound send blocked"):
        env_guard.assert_can_send("slack", target="C0REAL")


def test_staging_slack_blocked_without_target(monkeypatch):
    """A send path that doesn't know its destination stays blocked."""
    _not_under_test(monkeypatch)
    monkeypatch.setenv("VULCAN_ENV", "staging")
    monkeypatch.setenv("ECHO_STAGING_SLACK_CHANNELS", "C0TEST1")
    with pytest.raises(RuntimeError, match="outbound send blocked"):
        env_guard.assert_can_send("slack")


def test_staging_allowance_is_slack_only(monkeypatch):
    _not_under_test(monkeypatch)
    monkeypatch.setenv("VULCAN_ENV", "staging")
    monkeypatch.setenv("ECHO_STAGING_SLACK_CHANNELS", "C0TEST1")
    with pytest.raises(RuntimeError, match="outbound send blocked"):
        env_guard.assert_can_send("email", target="C0TEST1")


def test_staging_allowance_requires_staging_env(monkeypatch):
    """Unset VULCAN_ENV stays fully blocked even with an allowlist present."""
    _not_under_test(monkeypatch)
    monkeypatch.delenv("VULCAN_ENV", raising=False)
    monkeypatch.setenv("ECHO_STAGING_SLACK_CHANNELS", "C0TEST1")
    with pytest.raises(RuntimeError, match="outbound send blocked"):
        env_guard.assert_can_send("slack", target="C0TEST1")


def test_staging_allowance_never_applies_under_pytest(monkeypatch):
    """under_test() wins over the allowance — same interlock as prod."""
    monkeypatch.setenv("VULCAN_ENV", "staging")
    monkeypatch.setenv("ECHO_STAGING_SLACK_CHANNELS", "C0TEST1")
    monkeypatch.delenv("ECHO_ALLOW_TEST_SEND", raising=False)
    with pytest.raises(RuntimeError, match="under pytest"):
        env_guard.assert_can_send("slack", target="C0TEST1")
