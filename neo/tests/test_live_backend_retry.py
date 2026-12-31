"""The Layer-2 live tests must not go red because the box was busy.

Why this exists. ``neo/tests/integration/test_real_*``
drive a REAL Claude run to catch one thing: a component that looks alive but
never invokes a tool. Driving a real backend means every way the backend can
be unreachable is also a way for them to fail — and on this 2-core box, which
runs the promotion gate's three suites, that happened inside a gate run while
the same two tests passed 4/4 when re-run minutes later on both trees. The
gate caches one measurement of the deploy branch, so that single unlucky roll
refused FOUR different branches in ninety minutes and nothing could ship.

The fix retries a transport-class outcome and, if it never clears, SKIPS with
the detail. The tests below pin the half that makes it safe: a component
failure is never retried and never skipped.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from neo.tests.integration import _util

HERE = Path(__file__).resolve().parent


# --- classification ---------------------------------------------------------

@pytest.mark.parametrize("err", [
    "Request timed out after 120s",
    "anthropic.APIConnectionError: Connection error",
    "API Error: 529 overloaded_error",
    "Claude Code process exited with code 143",
    TimeoutError("deadline exceeded"),
    ConnectionResetError("ECONNRESET"),
])
def test_transport_trouble_is_classified_transient(err):
    with pytest.raises(_util.TransientBackend):
        _util.raise_if_transient(err, context="probe")


@pytest.mark.parametrize("err", [
    None,
    "the model declined to use a tool",
    "no tool call was made",
    ValueError("unexpected block shape"),
])
def test_a_component_failure_is_not_classified_transient(err):
    """The signal these tests exist for must survive the classifier. If
    'zero tool calls' were ever treated as weather, the live tests would
    retry the false-fixed incident into a green suite."""
    _util.raise_if_transient(err, context="probe")  # does not raise


def test_a_missing_cli_binary_is_not_weather():
    """CLINotFoundError means the bundled CLI is GONE. That is a real break
    and must stay a failure, which is why it is excluded by name."""
    sdk = pytest.importorskip("claude_agent_sdk")
    _util.raise_if_transient(
        sdk.CLINotFoundError("CLI not found"), context="probe")


# --- the retry loop ---------------------------------------------------------

@pytest.fixture(autouse=True)
def _no_backoff_sleep(monkeypatch):
    import time
    monkeypatch.setattr(time, "sleep", lambda *_a, **_k: None)


def test_a_clean_run_is_not_retried():
    calls = []
    out = _util.live_attempt(
        lambda: (calls.append(1), "done")[1], context="probe")
    assert out == "done"
    assert len(calls) == 1


def test_a_transient_attempt_is_retried_and_the_test_still_passes():
    calls = []

    def _flaky():
        calls.append(1)
        if len(calls) < 3:
            raise _util.TransientBackend("attempt died: timed out")
        return "done"

    assert _util.live_attempt(_flaky, context="probe", attempts=3) == "done"
    assert len(calls) == 3, "the retry is what makes the flake survivable"


def test_a_component_failure_is_raised_on_the_FIRST_attempt():
    """THE GUARANTEE. Retrying an assertion would turn a real regression
    into a pass on the second roll — the exact way a gate becomes
    decorative."""
    calls = []

    def _broken():
        calls.append(1)
        raise AssertionError("real SDK run produced ZERO tool calls")

    # Catch Skipped EXPLICITLY. Without this the guard is worthless: an
    # implementation that retries every exception swallows the
    # AssertionError, exhausts its attempts and raises Skipped — which
    # escapes pytest.raises(AssertionError), marks this test SKIPPED rather
    # than failed, and the promotion gate (which counts failures, not skips)
    # ships the mutation. Verified by mutating `except TransientBackend` to
    # `except Exception`: 16 passed, 1 SKIPPED, exit 0.
    try:
        with pytest.raises(AssertionError, match="ZERO tool calls"):
            _util.live_attempt(_broken, context="probe", attempts=3)
    except pytest.skip.Exception as e:  # noqa: PT012
        pytest.fail(f"a component failure was retried into a SKIP: {e}")
    assert len(calls) == 1, (
        f"a component failure was retried {len(calls)} times — the live "
        "tests would then pass whenever the backend got lucky once")


def test_exhausted_retries_skip_and_name_every_attempt():
    """A test that could not reach the backend has no verdict to give, so it
    skips — and the skip carries the evidence, or nobody can tell a busy box
    from a dead one."""
    def _always_transient():
        raise _util.TransientBackend("timed out")

    with pytest.raises(pytest.skip.Exception) as got:
        _util.live_attempt(_always_transient, context="probe", attempts=2)
    msg = str(got.value)
    assert "attempt 1" in msg and "attempt 2" in msg
    assert "transport, not behaviour" in msg


def test_a_timeout_raised_out_of_the_attempt_counts_as_transient():
    """asyncio.wait_for raises TimeoutError, which is how the 120s budget
    actually expires — it must reach the retry, not the report."""
    calls = []

    def _slow():
        calls.append(1)
        if len(calls) < 2:
            raise TimeoutError()
        return "done"

    assert _util.live_attempt(_slow, context="probe", attempts=2) == "done"


def test_the_live_tests_are_wired_through_the_retry():
    """A helper nothing calls is decoration. Pin the wiring, because the
    whole point was the two ids that refused four branches."""
    for name in ("test_real_claude_sdk.py", "test_real_runner.py"):
        src = (HERE / "integration" / name).read_text()
        assert "_util.live_attempt(" in src, f"{name} does not retry"
        assert "_util.raise_if_transient(" in src, f"{name} does not classify"
