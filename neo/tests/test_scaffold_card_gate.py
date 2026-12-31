"""Tests for neo/core/scaffold_integration.py's generated-wrapper auth gate.

Every wrapper the scaffolder emits (the "+ Add connection" flow) must
self-authorize the SAME way the metabase app does: authorized when EITHER
a terminal-made ``<slug>_enabled.flag`` exists OR the token was provisioned
through a human-submitted vault card (recorded in ``.card_written.json``).
That card submission is the human act the flag used to represent, so a new
connection added via a card needs no terminal step.

These pin all three gate paths on a freshly-rendered wrapper without touching
disk outside a tmp creds dir.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest


from neo.core import scaffold_integration as scaffold  # noqa: E402


def _load_generated_wrapper(creds_dir: Path, monkeypatch):
    """Render an api_key wrapper, write it under creds_dir, import it."""
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds_dir))
    spec = scaffold.IntegrationSpec(
        identity_mode="org",
        slug="zztest",
        display_name="ZZ Test",
        kind="api_key",
        category="Other",
        api_base_url="https://api.zz.test",
    )
    src = scaffold.render_wrapper(spec)
    mod_path = creds_dir / "zztest_wrapper.py"
    mod_path.write_text(src)
    sp = importlib.util.spec_from_file_location("zztest_wrapper", mod_path)
    mod = importlib.util.module_from_spec(sp)
    sys.modules["zztest_wrapper"] = mod  # dataclass annotation resolution
    sp.loader.exec_module(mod)
    return mod


def test_generated_wrapper_unauthorized_without_flag_or_card(tmp_path, monkeypatch):
    mod = _load_generated_wrapper(tmp_path, monkeypatch)
    with pytest.raises(mod.ZztestDisabled, match="not authorized"):
        mod.ZztestConfig.load("alex@example.com")


def test_generated_wrapper_authorizes_via_card_manifest(tmp_path, monkeypatch):
    mod = _load_generated_wrapper(tmp_path, monkeypatch)
    (tmp_path / "zztest_token.json").write_text(
        json.dumps({"base_url": "https://api.zz.test", "api_key": "k"})
    )
    (tmp_path / ".card_written.json").write_text(json.dumps(["zztest_token.json"]))
    cfg = mod.ZztestConfig.load("alex@example.com")
    assert cfg.api_key == "k"
    assert cfg.base_url == "https://api.zz.test"


def test_generated_wrapper_authorizes_via_legacy_flag(tmp_path, monkeypatch):
    mod = _load_generated_wrapper(tmp_path, monkeypatch)
    (tmp_path / "zztest_token.json").write_text(
        json.dumps({"base_url": "https://api.zz.test", "api_key": "k"})
    )
    (tmp_path / "zztest_enabled.flag").write_text("")
    cfg = mod.ZztestConfig.load("alex@example.com")
    assert cfg.api_key == "k"
