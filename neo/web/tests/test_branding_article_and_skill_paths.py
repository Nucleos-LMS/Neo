"""Integration fixes for an earlier task: the persona rename keeps the indefinite
article right, and inlined skills get the deployment's real creds dir."""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.core.branding import apply_brand  # noqa: E402
from neo.core import shared_prompts as sp  # noqa: E402


def test_article_follows_persona_name():
    assert apply_brand("a Neo-voiced message", "Atlas") == "an Atlas-voiced message"
    assert apply_brand("A Neo app", "Atlas") == "An Atlas app"
    assert apply_brand("an Neo x", "Kai") == "a Kai x"
    assert apply_brand("a Neo-voiced message", "Neo") == "a Neo-voiced message"
    # Unrelated articles and identifiers are untouched.
    assert apply_brand("an apple; neo/core; X-Neo-Turn", "Atlas") == "an apple; neo/core; X-Neo-Turn"


def test_inlined_skill_paths_resolve(monkeypatch):
    monkeypatch.setattr(sp, "_creds_dir", lambda: "/srv/example/creds")
    body = ("Flag:  <creds_dir>/clickup_enabled.flag   (<creds_dir> = neo.core.paths.creds_dir())\n"
            "Token: <creds_dir>/clickup_token.json\n"
            "`<creds_dir>/readai_token.json` with <creds_dir> = neo.core.paths.creds_dir(), auto-refreshed")
    out = sp._render_skill_paths(body)
    assert "<creds_dir>" not in out
    assert "neo.core.paths" not in out
    assert "/srv/example/creds/clickup_enabled.flag" in out
    assert "/srv/example/creds/readai_token.json`, auto-refreshed" in out
    assert sp._render_skill_paths("") == ""
