"""Shared contract + plumbing for the Layer-3 journey smokes (J1-J6).

Every journey ships two seams:

  * ``evaluate(...) -> JourneyOutcome`` — the pure assertion logic. It takes
    the user-visible artifact (the posted text, the tool-call list, the HTTP
    responses, ...) and decides pass/fail. This is the part that catches
    yesterday's prod failures, so it is unit-tested directly with BOTH a
    good sample (passes) and bad samples (anti-patterns / empty MCP loadout /
    missing dependency → fails). See ``neo/tests/test_journeys.py``.

  * ``run(live=False, ...) -> JourneyResult`` — wires the real code path to
    feed ``evaluate``. In the default deterministic mode it drives the real
    in-process handlers (``bot._process``, ``triage.main``, the web app's
    ``TestClient``, the message-shortcut handler) with a stubbed Claude
    runner + stub Slack client so it runs offline, costs $0, and is
    idempotent. ``live=True`` swaps the stubs for real Anthropic / Slack /
    Whisper calls (opt-in; needs creds + network).

The default mode mirrors the team's existing in-process smoke style
(``neo/tests/integration/share_flow_smoke.py``): deterministic,
network-free, runnable inside the pytest gate.

Contract (per ``bugs/test-framework-phase2-journey-tests.md``):

  * exit 0 = pass, 1 = fail
  * prints ``{journey, pass, duration_sec, anti_patterns_found, cost_usd}``
  * idempotent: two runs in a row give the same result
  * never posts to Avery's DM (the channel guard enforces this)
  * cost budget ≤ $0.10 per journey per run
"""
from __future__ import annotations

import dataclasses
import json
import os
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any, Callable

# Repo layout: tools/journeys/_harness.py → repo root is two parents up.
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
VOICE_DIR = REPO_ROOT / "neo" / "channels" / "voice"


# ---------------------------------------------------------------------------
# Anti-pattern signatures (from bugs/test-framework-production-grade.md,
# Layer 2). Any of these appearing in a user-visible artifact means the
# journey produced a failure the user would actually see.
# ---------------------------------------------------------------------------

ANTI_PATTERNS: tuple[str, ...] = (
    "MCP starvation",
    "module not found",
    "no module named",
    "modulenotfounderror",
    "permission denied",
    "bridge unreachable",
    "no tool call",
    "i cannot reach",
    "i don't have access to",
    "i do not have access to",
)


def scan_anti_patterns(*texts: str | None) -> list[str]:
    """Return the anti-pattern phrases found across ``texts`` (case-insensitive,
    de-duplicated, in declaration order)."""
    hay = "\n".join(t for t in texts if t).lower()
    return [p for p in ANTI_PATTERNS if p.lower() in hay]


# ---------------------------------------------------------------------------
# Channel guard — journeys MUST post to a TEST channel, never the primary user's DM.
# ---------------------------------------------------------------------------

# Extra protected DM channel ids (comma-separated env), on top of the live
# NEO_DM_CHANNEL checked below. No org's channel id lives in code.
PROTECTED_DM_CHANNEL_IDS: frozenset[str] = frozenset(
    c.strip() for c in os.environ.get("NEO_PROTECTED_DM_CHANNELS", "").split(",") if c.strip()
)

# Deterministic stand-in for a test channel used by the offline mode.
TEST_CHANNEL_ID = "C_ECHO_TEST"


class ChannelGuardError(RuntimeError):
    """Raised when a journey is about to target the primary user's DM channel."""


def resolve_test_channel() -> str:
    """The channel journeys post to. ``TEST_SLACK_CHANNEL`` overrides the
    deterministic default. The result is always guard-checked."""
    chan = os.environ.get("TEST_SLACK_CHANNEL", "").strip() or TEST_CHANNEL_ID
    assert_test_channel(chan)
    return chan


def assert_test_channel(channel: str) -> None:
    """Raise if ``channel`` is empty or resolves to the primary user's DM."""
    if not channel:
        raise ChannelGuardError("journey target channel is empty")
    if channel in PROTECTED_DM_CHANNEL_IDS:
        raise ChannelGuardError(
            f"refusing to target a protected DM channel {channel!r} — "
            "journeys must post to a TEST channel"
        )
    # Also block whatever the live NEO_DM_CHANNEL points at.
    live_dm = os.environ.get("NEO_DM_CHANNEL", "").strip()
    if live_dm and channel == live_dm:
        raise ChannelGuardError(
            f"target channel {channel!r} equals the live NEO_DM_CHANNEL"
        )


# ---------------------------------------------------------------------------
# Result envelope
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class JourneyOutcome:
    """The verdict from a journey's pure ``evaluate``."""

    passed: bool
    anti_patterns_found: list[str] = dataclasses.field(default_factory=list)
    detail: str = ""


@dataclasses.dataclass
class JourneyResult:
    journey: str
    passed: bool
    duration_sec: float = 0.0
    anti_patterns_found: list[str] = dataclasses.field(default_factory=list)
    cost_usd: float = 0.0
    detail: str = ""
    error: str = ""

    # ≤ this per the ticket. Exceeding it is itself a failure.
    COST_BUDGET_USD = 0.10

    def to_contract_dict(self) -> dict[str, Any]:
        """The exact structured shape the ticket mandates."""
        return {
            "journey": self.journey,
            "pass": self.passed,
            "duration_sec": round(self.duration_sec, 2),
            "anti_patterns_found": list(self.anti_patterns_found),
            "cost_usd": round(self.cost_usd, 4),
        }

    def to_json(self) -> str:
        d = self.to_contract_dict()
        if self.detail:
            d["detail"] = self.detail
        if self.error:
            d["error"] = self.error
        return json.dumps(d)


# ---------------------------------------------------------------------------
# Slack channel import bootstrap
# ---------------------------------------------------------------------------
#
# bot.py does ``App(token=os.environ["SLACK_BOT_TOKEN"])`` at import time,
# which calls Slack's auth.test. Mirror neo/tests/conftest.py so the
# standalone journey scripts (run OUTSIDE pytest) can import bot/triage with
# a placeholder token and a throwaway state.db.

_BOOTSTRAPPED = False


def bootstrap_slack_bot() -> None:
    """Idempotently make importing the Slack channel / triage safe offline."""
    global _BOOTSTRAPPED
    if _BOOTSTRAPPED:
        return

    os.environ.setdefault("SLACK_BOT_TOKEN", "xoxb-journey-placeholder")
    os.environ.setdefault("SLACK_APP_TOKEN", "xapp-journey-placeholder")
    os.environ.setdefault("RUNNER_BACKEND", "cli")
    os.environ.setdefault("TRIAGE_HOURS", "0-23")

    if not os.environ.get("NEO_STATE_DB"):
        fd, db_path = tempfile.mkstemp(prefix="journeys-", suffix=".db")
        os.close(fd)
        try:
            os.unlink(db_path)  # let Store() create a fresh schema
        except OSError:
            pass
        os.environ["NEO_STATE_DB"] = db_path

    if str(REPO_ROOT) not in sys.path:  # neo.* lives at the repo root
        sys.path.insert(0, str(REPO_ROOT))

    # Patch slack_bolt.App so token verification is skipped (no network at
    # import). No-op if already imported under pytest's conftest.
    try:
        import slack_bolt  # type: ignore

        if not getattr(slack_bolt.App.__init__, "_journey_patched", False):
            _real_init = slack_bolt.App.__init__

            def _patched(self, *args, **kwargs):  # type: ignore[no-untyped-def]
                kwargs.setdefault("token_verification_enabled", False)
                return _real_init(self, *args, **kwargs)

            _patched._journey_patched = True  # type: ignore[attr-defined]
            slack_bolt.App.__init__ = _patched  # type: ignore[assignment]
    except Exception:
        # slack_bolt may be absent in a minimal env (e.g. voice-only J4);
        # journeys that need bot import will surface the ImportError then.
        pass

    _BOOTSTRAPPED = True


def make_run_result(
    *,
    final_text: str = "",
    tool_calls: list[dict] | None = None,
    error: str | None = None,
    session_id: str = "journey-sess",
    raw_lines: list[str] | None = None,
):
    """Build a ``runner.RunResult`` for stubbing ``run_claude``. Importing
    RunResult lazily keeps the harness importable without slack deps."""
    bootstrap_slack_bot()
    from neo.core.runner import RunResult  # type: ignore

    return RunResult(
        final_text=final_text,
        session_id=session_id,
        tool_calls=list(tool_calls or []),
        error=error,
        raw_lines=list(raw_lines or []),
    )


# ---------------------------------------------------------------------------
# Minimal Slack stub for driving bot._process offline.
# ---------------------------------------------------------------------------


class StubSlack:
    """Records posts; returns benign dicts for the read calls bot._process
    makes. Reaction calls are swallowed by bot._safe_react, so we only need
    chat.postMessage + conversations.replies + chat.getPermalink."""

    def __init__(self, *, history: list[dict] | None = None):
        self.posts: list[dict] = []
        self._history = list(history or [])
        self._ts = 1700001000.0

    def _new_ts(self) -> str:
        self._ts += 1.0
        return f"{self._ts:.6f}"

    def chat_postMessage(self, **kwargs):
        ts = self._new_ts()
        self.posts.append({"ts": ts, **kwargs})
        return {"ok": True, "ts": ts, "channel": kwargs.get("channel", "")}

    def chat_update(self, **kwargs):
        return {"ok": True, "ts": kwargs.get("ts", "")}

    def conversations_replies(self, **kwargs):
        return {"ok": True, "messages": list(self._history)}

    def conversations_history(self, **kwargs):
        return {"ok": True, "messages": list(self._history)}

    def chat_getPermalink(self, **kwargs):
        return {
            "ok": True,
            "permalink": f"https://slack.test/{kwargs.get('channel','')}/p",
        }

    def reactions_add(self, **kwargs):
        return {"ok": True}

    def reactions_remove(self, **kwargs):
        return {"ok": True}

    # Posts whose text is the final reply (not status/footer noise).
    def reply_texts(self) -> list[str]:
        return [p.get("text", "") for p in self.posts if p.get("text")]


# ---------------------------------------------------------------------------
# CLI driver
# ---------------------------------------------------------------------------


def run_main(journey_name: str, run_fn: Callable[..., JourneyResult]) -> int:
    """Standard ``__main__`` entrypoint: parse ``--live``, run, print the
    contract JSON, exit 0/1."""
    live = "--live" in sys.argv[1:]
    start = time.monotonic()
    try:
        result = run_fn(live=live)
    except Exception as e:  # pragma: no cover — defensive
        result = JourneyResult(
            journey=journey_name,
            passed=False,
            duration_sec=time.monotonic() - start,
            error=f"{type(e).__name__}: {e}",
            detail=traceback.format_exc(),
        )
    print(result.to_json())
    return 0 if result.passed else 1


def finalize(
    journey_name: str,
    *,
    start: float,
    outcome: JourneyOutcome,
    cost_usd: float,
) -> JourneyResult:
    """Assemble a JourneyResult, enforcing the cost budget as a hard gate."""
    duration = time.monotonic() - start
    passed = outcome.passed
    detail = outcome.detail
    if cost_usd > JourneyResult.COST_BUDGET_USD:
        passed = False
        detail = (
            f"cost ${cost_usd:.4f} exceeds budget "
            f"${JourneyResult.COST_BUDGET_USD:.2f}; {detail}"
        ).strip()
    return JourneyResult(
        journey=journey_name,
        passed=passed,
        duration_sec=duration,
        anti_patterns_found=list(outcome.anti_patterns_found),
        cost_usd=cost_usd,
        detail=detail,
    )
