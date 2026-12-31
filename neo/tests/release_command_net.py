"""No test may start the promotion engine's delayed retry for real.

WHY. After an environmental refusal ``tools/neo_promote.py`` starts
``bash -c 'sleep 300; exec ... neo_promote.py --branch X
--env-retry-attempt 2'`` in its own session. A test that drives ``main()``
into such a refusal left that command behind: it outlived pytest, held the
test's environment, and ran the engine five minutes later.

WHY AN AUDIT HOOK. Patching ``_spawn_detached`` does not hold: the engine is
loaded under several module names and ``importlib.reload`` puts the real
function back after the fixtures ran. The hook sees the process launch
itself, whichever copy of the engine makes it.

WHY IT ALSO RECORDS. ``main()`` arms the retry inside
``suppress(Exception)``, so an ordinary exception would vanish. The hook
raises pytest's own failure (a BaseException) and keeps a record that the
conftest fixture checks after each test.

A test about the retry passes ``spawn=`` or replaces ``_spawn_detached``.
Limit: the hook covers this process, not an engine run as a child process.

Loaded by path from both conftests under one module name, so there is one hook and one
record per run. Tests are excluded from releases, so this never ships.
"""
from __future__ import annotations

import os
import sys

_ATTEMPTS: list[str] = []
_ARMED = False

MESSAGE = ("this test tried to start the REAL delayed release command "
           "(tools/neo_promote.py --env-retry-attempt); it was stopped before "
           "it started. Pass spawn= to _maybe_arm_env_retry, or replace "
           "neo_promote._spawn_detached with a recorder.")


def is_release_retry(args) -> bool:
    """True for a command line that is the engine's own delayed retry."""
    if isinstance(args, (str, bytes, os.PathLike)):
        args = [args]
    try:
        text = [os.fsdecode(a) for a in args]
    except TypeError:
        return False
    return (any("neo_promote" in a for a in text)
            and any("--env-retry-attempt" in a for a in text))


def _hook(event, args):
    if event != "subprocess.Popen" or not is_release_retry(args[1]):
        return
    _ATTEMPTS.append(os.environ.get("PYTEST_CURRENT_TEST", "outside a test"))
    import pytest
    raise pytest.fail.Exception(MESSAGE, pytrace=False)


def arm() -> None:
    global _ARMED
    if not _ARMED:
        sys.addaudithook(_hook)      # cannot be removed, so add it once
        _ARMED = True


def take() -> list[str]:
    """The attempts since the last call, and forget them."""
    out = list(_ATTEMPTS)
    _ATTEMPTS.clear()
    return out
