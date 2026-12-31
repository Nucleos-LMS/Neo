"""code_engines_enabled: engines are switched on in the DATA layer.

Tri-state: unset follows ECHO_CODE_ENGINES; an explicit True/False wins over
env either way. A broken settings read falls back to env, never wider.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

from neo.core import engines, org_config  # noqa: E402


@pytest.fixture
def db(tmp_path, monkeypatch):
    p = tmp_path / "state.db"
    p.touch()
    monkeypatch.delenv("ECHO_CODE_ENGINES", raising=False)
    org_config.configure(p)
    org_config.ensure_table(p)
    yield p
    org_config.configure(None)


def test_key_is_registered_admin_only_tristate():
    typ, default, _desc, admin_only = org_config.REGISTRY["code_engines_enabled"]
    assert typ is bool and default is None and admin_only is True


def test_unset_follows_env(db, monkeypatch):
    assert engines.enabled() is False
    monkeypatch.setenv("ECHO_CODE_ENGINES", "1")
    assert engines.enabled() is True


def test_org_true_turns_on_without_env(db):
    org_config.set("code_engines_enabled", True, by="admin@example.com", db=db)
    org_config._clear_cache()
    assert engines.enabled() is True


def test_org_false_overrides_env(db, monkeypatch):
    monkeypatch.setenv("ECHO_CODE_ENGINES", "1")
    org_config.set("code_engines_enabled", False, by="admin@example.com", db=db)
    org_config._clear_cache()
    assert engines.enabled() is False


def test_null_returns_to_env(db, monkeypatch):
    org_config.set("code_engines_enabled", True, by="admin@example.com", db=db)
    org_config.set("code_engines_enabled", None, by="admin@example.com", db=db)
    org_config._clear_cache()
    assert engines.enabled() is False
    monkeypatch.setenv("ECHO_CODE_ENGINES", "yes")
    assert engines.enabled() is True


def test_settings_read_failure_falls_back_to_env(db, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db gone")
    monkeypatch.setattr(org_config, "get", boom)
    assert engines.enabled() is False
    monkeypatch.setenv("ECHO_CODE_ENGINES", "1")
    assert engines.enabled() is True
