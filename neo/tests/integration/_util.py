"""Shared helpers for Layer-2 component-integration tests.

These tests exercise each Neo component against its REAL external
dependency (live Slack API, live claude_agent_sdk, live Gmail/Read.AI via
the SDK's MCP connectors). The only mocks allowed are *controllable
inputs* — a synthetic Slack event payload, a fixed prompt — never the
external service itself (per bugs/test-framework-phase3-component-integration.md).

Because the credentials live ONLY in a deployment's instance env file
(never in git, see CLAUDE.md), every test here is skip-guarded: it runs for
real when the relevant credential is present, and skips cleanly otherwise
so the unit suite stays green in a credential-less worktree / CI.

`load_real_env()` mirrors neo/channels/voice/tests/test_elevenlabs_tts.py: it
reads the env file straight from disk rather than trusting os.environ,
because neo/tests/conftest.py installs placeholder SLACK_BOT_TOKEN /
RUNNER_BACKEND values at import time that would otherwise mask the real
credentials. That conftest also points NEO_DATA at a temp dir, so it records
the deployment's env file first (NEO_TEST_DEPLOYMENT_ENV_FILE).
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

# Repo layout: this file is <code>/neo/tests/integration/_util.py
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]


# The user-visible failure signatures from
# bugs/test-framework-production-grade.md (Layer 2 acceptance). If any of
# these strings shows up in a component's output, the component is broken
# in exactly the way that shipped to prod three times the week of
# So they are hard assertions, not warnings.
ANTI_PATTERNS = (
    "MCP starvation",
    "module not found",
    "No module named",
    "permission denied",
    "bridge unreachable",
    "no tool call",
    "I cannot reach",
    "I don't have access to",
)


def load_real_env() -> dict[str, str]:
    """Return credentials parsed straight from the deployment's env file.

    Reading the file directly bypasses the placeholder values that
    conftest.py sets via ``os.environ.setdefault`` at collection time.
    Returns an empty dict if there is no env file (credential-less env).
    """
    try:
        from dotenv import dotenv_values
    except Exception:  # pragma: no cover - dotenv is a runtime dep
        return {}
    envf = _deployment_env_file()
    if envf is None:
        return {}
    return {k: v for k, v in (dotenv_values(envf) or {}).items() if v is not None}


def real_value(name: str) -> str:
    """Real credential for ``name`` — disk .env wins over os.environ
    placeholders, with os.environ as the fallback for values that are only
    ever injected at runtime (e.g. the swarm dispatcher's per-agent vars)."""
    return load_real_env().get(name) or os.environ.get(name, "")


def require(name: str) -> str:
    """Return the real credential or skip the test if it's absent/placeholder."""
    val = real_value(name)
    if not val or val.startswith(("xoxb-test", "xapp-test", "synthetic", "test-")):
        pytest.skip(f"{name} not configured with a real value; skipping live test")
    return val


# "sk-ant-api03-test-fixture" is the conftest's fake org key: the
# router needs SOME payer for a hermetic worktree run, but a live test must
# still resolve the deployment's real key over it.
_PLACEHOLDER_PREFIXES = ("sk-test", "test", "synthetic", "placeholder", "xoxb-test",
                         "sk-ant-api03-test-fixture")


def _real(val: str | None) -> str:
    """The value if it is a real credential, else ''."""
    val = (val or "").strip()
    if not val or val.lower().startswith(_PLACEHOLDER_PREFIXES):
        return ""
    return val


def _env_file_for(code_root: Path) -> Path:
    """``paths.env_file()`` as the install whose code dir is ``code_root``
    resolves it: its ``.neo-layout`` (NEO_ENV_FILE, else NEO_DATA, else
    NEO_HOME), else the developer-checkout default ``<code>/.neo-data``."""
    lay: dict[str, str] = {}
    try:
        for line in (code_root / ".neo-layout").read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                lay[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    if lay.get("NEO_ENV_FILE"):
        return Path(lay["NEO_ENV_FILE"])
    home = Path(lay.get("NEO_HOME") or code_root)
    data = Path(lay.get("NEO_DATA") or home / ".neo-data")
    return data / "neo.env"


def _deployment_env_file() -> Path | None:
    """The instance env file of the DEPLOYMENT this checkout belongs to.

    First the path neo/tests/conftest.py recorded before it pointed NEO_DATA
    at a temp dir (NEO_TEST_DEPLOYMENT_ENV_FILE), then this checkout's own
    layout. The env file is never in git, so the promotion gate's detached
    worktrees resolve to nothing — but every gate worktree is cut from the
    deployed repo, whose common git dir sits in the deployed code dir and
    whose ``.neo-layout`` names the live env file. Resolving it via git keeps
    this generic for any deployment (no hardcoded tree path, which the gate's
    lint rightly refuses in test files).
    """
    recorded = (os.environ.get("NEO_TEST_DEPLOYMENT_ENV_FILE") or "").strip()
    if recorded and Path(recorded).is_file():
        return Path(recorded)
    local = _env_file_for(REPO_ROOT)
    if local.is_file():
        return local
    try:
        import subprocess
        r = subprocess.run(
            ["git", "-C", str(HERE), "rev-parse", "--git-common-dir"],
            capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return None
        common = Path(r.stdout.strip())
        if not common.is_absolute():
            common = (HERE / common).resolve()
        env = _env_file_for(common.parent)
        return env if env.is_file() else None
    except Exception:  # noqa: BLE001 — no git / no deployment = no env file
        return None


def ensure_sdk_auth_env(env_file: Path | None = None) -> str | None:
    """Make the SDK authenticate the way Neo's own services do.

    Neo's production sessions bill against the org ANTHROPIC_API_KEY from
    the instance env file — NOT the box's ~/.claude OAuth file, which can go stale
    (it expired once and sat broken while every service kept working).
    A test runner that silently depends on the stale file fails for reasons
    prod never sees, so: if the environment lacks a real key, pull it from
    the deployment's env file and export it for the SDK subprocess. Returns the
    auth mode in effect ('api-key' / 'oauth-token' / 'oauth-file'), or None
    when this machine has no usable credential at all.
    """
    if _real(os.environ.get("ANTHROPIC_API_KEY")):
        return "api-key"
    envf = env_file if env_file is not None else _deployment_env_file()
    if envf is not None:
        try:
            from dotenv import dotenv_values
            key = _real(dotenv_values(envf).get("ANTHROPIC_API_KEY"))
        except Exception:  # noqa: BLE001 — unreadable env file = no key
            key = ""
        if key:
            # Plain assignment, not setdefault: a placeholder/empty value
            # already in the environment must not shadow the real key.
            os.environ["ANTHROPIC_API_KEY"] = key
            return "api-key"
    if _real(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")):
        return "oauth-token"
    if (Path.home() / ".claude" / ".credentials.json").exists():
        return "oauth-file"
    return None


def require_sdk_auth() -> None:
    """Resolve real SDK auth (see ensure_sdk_auth_env) or skip.

    Skipping is ONLY for machines that have no Neo deployment and no
    credential anywhere — a bare CI clone. On a deployment the key always
    resolves, and an auth failure in the live call itself is then an
    OUTAGE that guard_live_outage() fails loudly (never skips).
    """
    pytest.importorskip("claude_agent_sdk")
    if ensure_sdk_auth_env() is None:
        pytest.skip(
            "no Claude credential anywhere (environment, deployment "
            "env file, ~/.claude) — not a Neo deployment; "
            "skipping live SDK test"
        )


# Marker string the promotion gate greps for in suite output to recognise an
# environment outage and notify the super admins. Keep in sync with
# tools/neo_promote.py (_AUTH_OUTAGE_RE).
AUTH_OUTAGE_MARKER = "ECHO-GATE-AUTH-OUTAGE"

# Signatures that mean the live backend REFUSED OUR CREDENTIALS. With
# ensure_sdk_auth_env() resolving the same org key production runs on, this
# can only mean the box's auth is genuinely broken — a human must re-auth.
# These FAIL (never skip): a skip here hides the breakage until every gate
# refuses on it with no explanation. The admin should be told to re-auth.
_AUTH_OUTAGE_SIGNATURES = (
    "failed to authenticate",
    "oauth session expired",
    "oauth token has expired",
    "authentication_error",
    "invalid x-api-key",
    "invalid api key",
    "invalid bearer token",
)

# Signatures that mean the backend is merely out of CAPACITY right now —
# quota, rate limit, Anthropic-side overload. These self-heal with no human
# action owed, so they SKIP. Keep each one specific: a generic match would
# hide a real regression behind a skip.
_CAPACITY_OUTAGE_SIGNATURES = (
    "credit balance",
    "usage limit",
    "rate limit",
    "rate_limit_error",
    "overloaded_error",
)


def guard_live_outage(detail: object) -> None:
    """Classify a live-SDK error BEFORE asserting the run was clean.

    Auth failure → pytest.fail with the cure in the message (the gate greps
    AUTH_OUTAGE_MARKER and notifies the super admins to re-auth).
    Capacity blip → pytest.skip (transient, nothing for a human to do).
    Anything else → return normally so real regressions fail on their own
    assertions.
    """
    hay = str(detail or "").lower()
    for sig in _AUTH_OUTAGE_SIGNATURES:
        if sig in hay:
            pytest.fail(
                f"{AUTH_OUTAGE_MARKER}: the live SDK call could not "
                f"authenticate ({str(detail)[:200]}). The box's Claude auth "
                "is broken — run `claude setup-token`, or restore "
                "ANTHROPIC_API_KEY in the instance env file (neo.env). This is an environment "
                "outage needing a re-auth, NOT a code regression."
            )
    for sig in _CAPACITY_OUTAGE_SIGNATURES:
        if sig in hay:
            pytest.skip(
                "live SDK capacity outage (self-healing, not a code "
                "regression): " + str(detail)[:200]
            )


# --------------------------------------------------------------------------- #
# Transport trouble is not a component defect                                  #
# --------------------------------------------------------------------------- #
#
# These tests exist to catch ONE thing: a component that looks alive while
# never invoking a tool (the false-fixed incident). They catch it
# by driving the REAL backend — which means every way the backend can be
# unreachable is also a way for them to go red, saying nothing whatever about
# the component.
#
# That is not hypothetical. Each of these spawns a real Claude run inside a
# 120s budget, on the same 2-core box that runs the promotion gate's three
# test suites. Once, the two SDK tests below failed inside the gate's
# suite run and passed 4/4 when re-run alone, minutes later, on both the
# candidate and the deploy tree — and because the gate caches one
# measurement of the deploy branch, that one unlucky roll refused FOUR
# different branches in ninety minutes. Nothing could ship off the box.
#
# So a transport-class outcome is RETRIED, and if it never clears, the test
# SKIPS with the detail attached — the same thing require_sdk_auth() already
# does for a missing credential, and for the same reason: a test that could
# not observe the component has no verdict to give.
#
# What is NOT retried and NOT skipped: the backend ran and the component was
# wrong — zero tool calls, a missing marker, an anti-pattern in the output.
# That is the signal these tests are for, and it still fails the suite on the
# first occurrence.
LIVE_ATTEMPTS = int(os.environ.get("ECHO_LIVE_TEST_ATTEMPTS", "3") or 3)

# Substrings that mean "we never got a clean round-trip to the backend".
# Deliberately does NOT include the SDK's CLINotFoundError: a missing CLI
# binary is a real break, not weather.
_TRANSPORT_SIGNATURES = (
    "timed out", "timeout", "deadline",
    "connection", "econnreset", "econnrefused", "broken pipe", "eof",
    "overloaded", "rate limit", "rate_limit", "too many requests",
    "429", "500", "502", "503", "504", "529",
    "api error", "internal server error", "service unavailable",
    "usage limit", "credit balance",
    "process exited with code", "killed", "signal",
)


class TransientBackend(Exception):
    """The live backend never gave a clean round-trip this attempt."""


def _is_transport_text(text: str) -> bool:
    low = (text or "").lower()
    return any(sig in low for sig in _TRANSPORT_SIGNATURES)


def raise_if_transient(err: object, *, context: str) -> None:
    """Turn a transport-class error into TransientBackend so ``live_attempt``
    retries it. Anything else is left alone for the test to assert on.

    Refused CREDENTIALS are checked first and fail loudly via
    guard_live_outage: a dead key never self-heals, so retrying it would
    only convert the alarm the gate greps for into a silent skip — the
    exact failure mode this guard exists for.
    """
    if err is None:
        return
    hay = str(err).lower()
    if any(sig in hay for sig in _AUTH_OUTAGE_SIGNATURES):
        guard_live_outage(err)
    if isinstance(err, BaseException):
        try:
            from claude_agent_sdk import CLINotFoundError  # type: ignore
        except Exception:  # noqa: BLE001
            CLINotFoundError = ()  # type: ignore[assignment]
        if CLINotFoundError and isinstance(err, CLINotFoundError):  # type: ignore[arg-type]
            return
        if isinstance(err, (TimeoutError, ConnectionError, OSError)):
            raise TransientBackend(f"{context}: {type(err).__name__}: {err}")
    text = err if isinstance(err, str) else f"{type(err).__name__}: {err}"
    if _is_transport_text(text):
        raise TransientBackend(f"{context}: {text}")


def live_attempt(fn, *, context: str, attempts: int | None = None):
    """Run ``fn`` until it returns without a transport-class failure.

    ``fn`` signals one by raising TransientBackend (usually via
    ``raise_if_transient``); a TimeoutError raised out of ``fn`` counts too.
    Every other exception — including a failed assertion — propagates on the
    FIRST attempt, so the component signal is never retried into silence.
    """
    import time as _time

    tries = attempts or LIVE_ATTEMPTS
    seen: list[str] = []
    for i in range(1, tries + 1):
        try:
            return fn()
        except TransientBackend as e:
            seen.append(f"attempt {i}: {e}")
        except TimeoutError as e:
            seen.append(f"attempt {i}: {type(e).__name__}: {e}")
        if i < tries:
            _time.sleep(min(5.0 * i, 15.0))
    pytest.skip(
        f"{context}: the live backend never completed a clean round-trip in "
        f"{tries} attempts, so this test has no verdict on the component. "
        "This is transport, not behaviour — a component that RAN and made no "
        "tool call still fails. Attempts:\n  " + "\n  ".join(seen)
    )


def assert_no_anti_patterns(text: str, *, context: str = "output") -> None:
    """Fail if ``text`` contains any user-visible failure signature."""
    hay = (text or "").lower()
    hits = [p for p in ANTI_PATTERNS if p.lower() in hay]
    assert not hits, (
        f"{context} contains anti-pattern string(s) {hits!r} — this is the "
        f"user-visible failure mode Layer 2 exists to catch. Full {context}:\n"
        f"{text}"
    )
