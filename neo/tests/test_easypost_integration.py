"""Auto-scaffolded contract test for the EasyPost integration.

Pins:
  - the REGISTRY row exists with kind='api_key'
  - the wrapper raises EasypostDisabled when the flag is absent
    (using a tmp NEO_CREDS_DIR — never the real creds dir)
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest



@pytest.fixture
def creds(monkeypatch, tmp_path):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    return d


def test_shipped_record_describes_the_connection(creds):
    """EasyPost is a shipped app RECORD (not a registry row): the same token
    and flag file names the old row used, and a key check in its plugin."""
    from neo.core import app_plugins, integrations_registry as reg
    from neo.domain import app_seed, org_apps
    spec = app_seed.seeds()["easypost"]["spec"]
    assert org_apps.validate_spec(spec) == []
    integ = org_apps.spec_to_integration(spec)
    assert integ.kind == "api_key"
    assert integ.token_file == "easypost_token.json"
    assert integ.flag_file == "easypost_enabled.flag"
    assert integ.identity_mode == "split"
    assert app_plugins.hook("easypost", "validate_key")
    assert "easypost" not in {i.slug for i in reg.REGISTRY}


def test_wrapper_disabled_without_flag(creds):
    from neo.domain.app_plugins.easypost import client as wrapper
    importlib.reload(wrapper)
    with pytest.raises(wrapper.EasypostDisabled):
        wrapper.EasypostConfig.load()
