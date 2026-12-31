"""Environment guard for outbound sends (staging send-isolation).

Staging boxes must NEVER deliver real messages: no email, no Slack posts to
third parties, no phone calls. Every outbound send path calls
``assert_can_send(kind)`` at its top; the call is a no-op on the production
deployment (``VULCAN_ENV=prod``) and raises everywhere else — including when
``VULCAN_ENV`` is unset, which is the safe default.

A TEST MAY NEVER SEND, whatever the environment says. The
guard used to key off ``VULCAN_ENV`` ALONE -- and ``VULCAN_ENV=prod`` is
exported in prod's ordinary login shell and on every ``echo-*.service``
unit, while no conftest overrode it. So the normal way to run the suite,
``pytest`` from the deployed tree, executed every test with this guard returning
silently: a real send from a test would have gone out. A
test once reached a live mail path through this same hole, which was only
ever patched in ``email_app``.

So the under-test check runs FIRST and is not satisfiable by environment:
being inside pytest is read off the interpreter (``"pytest" in
sys.modules``) as well as off ``PYTEST_CURRENT_TEST``. Both are needed --
``PYTEST_CURRENT_TEST`` is set only during setup/call/teardown, so it is
absent at import and collection time, which is exactly when a module-level
send would fire.

The single escape is ``ECHO_ALLOW_TEST_SEND``, for the integration
tests -- those tests are credential-skip-guarded and deliberately
transmit to a dedicated test channel.

NOTE for prod rollout: the guard keys off ``VULCAN_ENV``, so every
prod process that sends (the Slack channel, the web app, the email-send timer)
must have ``VULCAN_ENV=prod`` in its environment before this module lands
there.

Import is side-effect free — importing this module never raises, so it is a
no-op import under ``VULCAN_ENV=prod``.
"""
from __future__ import annotations

import logging
import os
import sys

log = logging.getLogger("neo.core.env_guard")


def under_test() -> bool:
    """True when this interpreter is running the test suite.

    Two signals because neither alone is sufficient: ``PYTEST_CURRENT_TEST``
    exists only while a test item is executing (absent during import and
    collection), and ``"pytest" in sys.modules`` covers the whole process but
    would also be true of a process that merely imported pytest -- which no
    prod service does.
    """
    return "pytest" in sys.modules or bool(
        os.environ.get("PYTEST_CURRENT_TEST")
    )


def _staging_slack_channels() -> frozenset[str]:
    """Channel ids staging may post to (NEO_/ECHO_STAGING_SLACK_CHANNELS, comma-
    separated). Read per call; empty/unset means no allowance at all."""
    raw = (os.environ.get("NEO_STAGING_SLACK_CHANNELS")
           or os.environ.get("ECHO_STAGING_SLACK_CHANNELS", ""))
    return frozenset(c.strip() for c in raw.split(",") if c.strip())


def assert_can_send(kind: str, *, target: str | None = None) -> None:
    """Raise ``RuntimeError`` unless this process may really transmit.

    ``kind`` is a short label for the send path ("email", "slack", "draft",
    "call", ...) used only for logging. ``target`` is the destination where
    the caller knows it (a Slack channel id); it exists solely for the narrow
    staging allowance below and changes nothing on prod or under pytest.
    """
    # FIRST, and deliberately not overridable by VULCAN_ENV: a test never
    # sends. See the module docstring -- prod's own exported environment
    # used to switch this guard off for the whole suite.
    if under_test():
        if os.environ.get("ECHO_ALLOW_TEST_SEND"):
            # Explicitly permitted: the integration tests, and the few
            # tests that drive a send path to assert its request SHAPE with
            # the transport mocked. This answers "may this test send?" in
            # full, so such a test needs no other environment edits -- an
            # earlier draft also required VULCAN_ENV=prod, which quietly
            # switched unrelated prod-only behaviour on inside the test.
            # Outside pytest the variable does nothing: under_test() is
            # false, so a staging box that exports it still falls through
            # to the environment check below.
            return
        log.warning("env_guard: BLOCKED outbound %s send (under pytest)", kind)
        raise RuntimeError(
            f"outbound send blocked: {kind} attempted under pytest"
        )
    env = os.environ.get("VULCAN_ENV", "")
    if env == "prod":
        return
    # Narrow staging allowance: testing the hosted Slack intake
    # end to end needs the staging bot to answer in ITS OWN test channels.
    # Scope: VULCAN_ENV must be exactly "staging" (unset stays fully blocked),
    # kind must be "slack", and the destination channel must be explicitly
    # allowlisted in ECHO_STAGING_SLACK_CHANNELS. A send path that doesn't
    # know its destination passes no target and stays blocked. Tests are
    # handled above and never reach this branch.
    if (
        env == "staging"
        and kind == "slack"
        and target
        and target in _staging_slack_channels()
    ):
        log.warning(
            "env_guard: staging slack send ALLOWED to allowlisted channel %s",
            target,
        )
        return
    log.warning(
        "env_guard: BLOCKED outbound %s send (VULCAN_ENV=%r, not 'prod')",
        kind, env,
    )
    raise RuntimeError("outbound send blocked: VULCAN_ENV != prod")
