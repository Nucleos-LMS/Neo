"""Regression tests for the auto-refresh content-hash signature.

Real attempts being replicated, both from this session:

1. Initial bug: file mtime was used. A timer's no-op file copies bumped
   mtime every 15 min, triggering false-positive "MCP changed, drop the
   resume" — which killed Slack thread context every quarter hour.

2. Second iteration: hashed the WHOLE claude.json. But claude-code itself
   writes session metadata (numStartups, promptQueueUseCount, recent
   sessions) on every spawn, so the hash mutated every Slack turn.
   Fix: hash ONLY the MCP-relevant subset (claudeAiMcpEverConnected +
   projects.mcpServers + officialMarketplaceAutoInstalled).

This test pins the contract: the signature must change ONLY when the
MCP connector list changes, not on no-op file copies or per-spawn
metadata bumps.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


from neo.core.runner import _current_claude_json_signature  # noqa: E402


def _write_claude_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data))


def test_signature_stable_across_per_spawn_metadata_bumps():
    """Real bug: claude-code writes numStartups++ on every spawn. The
    signature MUST ignore this so we don't drop session resume every turn."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        path = Path(f.name)
    try:
        with patch("neo.core.runner._claude_json_path", return_value=str(path)):
            _write_claude_json(path, {
                "numStartups": 1,
                "promptQueueUseCount": 5,
                "claudeAiMcpEverConnected": ["Slack", "Gmail"],
                "projects": {},
                "tipsHistory": ["a", "b"],
            })
            sig1 = _current_claude_json_signature()

            # Per-spawn metadata churn — none of this is MCP-related
            _write_claude_json(path, {
                "numStartups": 47,            # bumped
                "promptQueueUseCount": 200,   # bumped
                "claudeAiMcpEverConnected": ["Slack", "Gmail"],  # unchanged
                "projects": {},
                "tipsHistory": ["a", "b", "c", "d"],  # bumped
                "recentSession": "uuid-deadbeef",      # added
            })
            sig2 = _current_claude_json_signature()

            assert sig1 == sig2, (
                "Per-spawn metadata churn must not change the MCP signature"
            )
    finally:
        path.unlink(missing_ok=True)


def test_signature_changes_when_mcp_connector_added():
    """Real intent: when Alex authorizes a new claude.ai connector,
    THIS signature MUST flip so existing sessions get refreshed."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        path = Path(f.name)
    try:
        with patch("neo.core.runner._claude_json_path", return_value=str(path)):
            _write_claude_json(path, {
                "claudeAiMcpEverConnected": ["Slack", "Gmail"],
                "projects": {},
            })
            sig1 = _current_claude_json_signature()

            _write_claude_json(path, {
                "claudeAiMcpEverConnected": ["Slack", "Gmail", "HubSpot"],
                "projects": {},
            })
            sig2 = _current_claude_json_signature()

            assert sig1 != sig2, "Adding an MCP connector must bump the signature"
    finally:
        path.unlink(missing_ok=True)


def test_signature_changes_when_project_mcp_servers_change():
    """Local stdio MCP configs (per-project mcpServers) also matter."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        path = Path(f.name)
    try:
        with patch("neo.core.runner._claude_json_path", return_value=str(path)):
            _write_claude_json(path, {
                "claudeAiMcpEverConnected": [],
                "projects": {"/foo": {"mcpServers": {}}},
            })
            sig1 = _current_claude_json_signature()

            _write_claude_json(path, {
                "claudeAiMcpEverConnected": [],
                "projects": {"/foo": {"mcpServers": {"local-x": {"command": "x"}}}},
            })
            sig2 = _current_claude_json_signature()

            assert sig1 != sig2
    finally:
        path.unlink(missing_ok=True)


def test_signature_returns_zero_on_missing_file():
    """Defensive: missing file must not crash, must return 0.0 as sentinel."""
    with patch("neo.core.runner._claude_json_path", return_value="/nonexistent/path.json"):
        assert _current_claude_json_signature() == 0.0


def test_signature_returns_zero_on_malformed_json():
    """Truncated/corrupt claude.json must not crash."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        path = Path(f.name)
        f.write("{not valid json at all")
    try:
        with patch("neo.core.runner._claude_json_path", return_value=str(path)):
            assert _current_claude_json_signature() == 0.0
    finally:
        path.unlink(missing_ok=True)


def test_signature_survives_persistence_roundtrip():
    """We persist this as a REAL column in SQLite then compare on next spawn.
    The same input must produce the same float, and that float must survive
    the str→float boundary SQLite uses for REAL persistence."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        path = Path(f.name)
    try:
        with patch("neo.core.runner._claude_json_path", return_value=str(path)):
            _write_claude_json(path, {"claudeAiMcpEverConnected": ["a", "b", "c"]})
            sig1 = _current_claude_json_signature()
            sig2 = _current_claude_json_signature()
            assert sig1 == sig2, "deterministic for identical input"
            # JSON round-trip (how SQLite serializes REAL via repr)
            assert float(json.loads(json.dumps(sig1))) == sig1
            # repr round-trip (matches sqlite3 module's REAL handling)
            assert float(repr(sig1)) == sig1
    finally:
        path.unlink(missing_ok=True)
