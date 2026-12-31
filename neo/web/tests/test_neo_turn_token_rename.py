"""NEO_TURN_TOKEN is the turn token's name.

The old name survives only as a transitional mirror, so a session that started
before the rename (or a saved skill using the old name) keeps working.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import engine, spawn_options, turn_principal as tp  # noqa: E402
from neo.web import turn_auth  # noqa: E402


def test_the_canonical_name_is_neo():
    assert tp.ENV == "NEO_TURN_TOKEN" and tp.HEADER == "X-Neo-Turn-Token"


def test_stamp_sets_neo_and_mirrors_legacy(monkeypatch):
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret")
    env = engine.stamp_turn_principal({}, 42, "a@example.com")
    assert tp.verify(env["NEO_TURN_TOKEN"])["task_number"] == 42
    assert env["ECHO_TURN_TOKEN"] == env["NEO_TURN_TOKEN"]
    cleared = engine.stamp_turn_principal(env, None, "a@example.com")
    assert "NEO_TURN_TOKEN" not in cleared and "ECHO_TURN_TOKEN" not in cleared


def test_an_isolated_turn_keeps_the_token():
    out, _ = spawn_options.scrub_turn_env(
        {"NEO_TURN_TOKEN": "v1.x.y", "ECHO_TURN_TOKEN": "v1.x.y"})
    assert out["NEO_TURN_TOKEN"] == "v1.x.y" and out["ECHO_TURN_TOKEN"] == "v1.x.y"


def test_loopback_auth_reads_either_header():
    for name in (b"x-neo-turn-token", b"x-echo-turn-token"):
        scope = {"headers": [(name, b"v1.tok")]}
        got = (turn_auth._header(scope, turn_auth.HEADER)
               or turn_auth._header(scope, turn_auth.LEGACY_HEADER))
        assert got == "v1.tok"
