"""The engine a card tap launches must run its suites where the operator
said — on GitHub — not fall back to local pytest on the serving box.

Six promotions in a row, then every tap took 50+ minutes. The
launcher forwards an allowlist of env names to the engine (secrets must not
ride along), and ECHO_PROMOTE_SUITES_ON was never on it, so card-launched
engines ran three local suites each and queued on the suite lock, while
the same engine from a terminal used GitHub Actions.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def test_the_gate_mode_rides_to_the_card_launched_engine(monkeypatch):
    from neo.web.routes import selfmod as S

    for k in ("ECHO_PROMOTE_SUITES_ON", "ECHO_PROMOTE_GITHUB_CONTEXTS", "ECHO_PROMOTE_GITHUB_WAIT"):
        assert k in S._ENV_PASS, k
    monkeypatch.setenv("ECHO_PROMOTE_SUITES_ON", "github")
    monkeypatch.setenv("ECHO_PROMOTE_GITHUB_CONTEXTS", "neo-gate/web")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-must-not-travel")
    owner = type("O", (), {"home": "/nonexistent/service-home"})()
    env = S._engine_env(owner)
    assert env["ECHO_PROMOTE_SUITES_ON"] == "github"
    assert env["ECHO_PROMOTE_GITHUB_CONTEXTS"] == "neo-gate/web"
    assert "SLACK_BOT_TOKEN" not in env
