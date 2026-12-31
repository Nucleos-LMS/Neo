"""Shared helpers for the phone agent's Layer-2 component-integration tests.

Same contract as neo/tests/integration/_util.py: each test exercises
one voice component (Deepgram STT, ElevenLabs TTS) against its REAL
external dependency, and skips cleanly when the relevant credential isn't
present (the instance env file lives only on a deployed box — see
CLAUDE.md).

Credentials are read straight from disk via dotenv, NOT os.environ, because
test_pipeline_synthetic.py force-sets synthetic DEEPGRAM_API_KEY /
ELEVENLABS_API_KEY at import time; trusting os.environ would make every
live test here run against a fake key and fail with a 401.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from neo.core import paths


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
    try:
        from dotenv import dotenv_values
    except Exception:  # pragma: no cover
        return {}
    merged: dict[str, str] = {}
    for k, v in (dotenv_values(paths.env_file()) or {}).items():
        if v is not None:
            merged[k] = v
    return merged


_PLACEHOLDER_PREFIXES = ("sk-test", "synthetic", "placeholder", "xoxb-test", "test-")


def real_value(name: str) -> str:
    return load_real_env().get(name) or os.environ.get(name, "")


def disk_value(name: str) -> str:
    """Credential read ONLY from the on-disk env file — never os.environ.

    Live-API keys (DEEPGRAM_API_KEY, ELEVENLABS_API_KEY) are the single
    most-polluted env vars in this suite: ~a dozen test modules do
    ``os.environ.setdefault("DEEPGRAM_API_KEY", "dg-test")`` at import time.
    Falling back to os.environ would make a live test pick up "dg-test" and
    fail against the real API. The env file is the authoritative source
    of a *real* credential (the services load them via load_dotenv) and no
    test ever writes to them.
    """
    return load_real_env().get(name, "")


def require(name: str) -> str:
    val = real_value(name)
    if not val or val.lower().startswith(_PLACEHOLDER_PREFIXES):
        pytest.skip(f"{name} not configured with a real value; skipping live test")
    return val


def require_disk(name: str) -> str:
    """Skip unless ``name`` is present in the on-disk .env (pollution-proof)."""
    val = disk_value(name)
    if not val or val.lower().startswith(_PLACEHOLDER_PREFIXES):
        pytest.skip(f"{name} not in .env with a real value; skipping live test")
    return val


def require_sdk_auth() -> None:
    pytest.importorskip("claude_agent_sdk")
    creds_file = Path.home() / ".claude" / ".credentials.json"
    if creds_file.exists():
        return
    for var in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
        val = (os.environ.get(var) or "").strip()
        if val and not val.lower().startswith(_PLACEHOLDER_PREFIXES):
            return
    pytest.skip(
        "no real claude_agent_sdk auth (no ~/.claude/.credentials.json and no "
        "real token); skipping live SDK test"
    )


def assert_no_anti_patterns(text: str, *, context: str = "output") -> None:
    hay = (text or "").lower()
    hits = [p for p in ANTI_PATTERNS if p.lower() in hay]
    assert not hits, (
        f"{context} contains anti-pattern string(s) {hits!r}. Full {context}:\n{text}"
    )
