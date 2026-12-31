"""Auto-scaffolded contract test for the Hotels.com (browser session) integration.

Pins:
  - the REGISTRY row exists with kind='browser_session'
  - the wrapper raises HotelsBrowserDisabled when the flag is absent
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


def test_registry_row_exists_with_kind(creds):
    from neo.core import integrations_registry as reg
    importlib.reload(reg)
    integ = reg.get_integration("hotels_browser")
    assert integ is not None, "hotels_browser missing from REGISTRY"
    assert integ.kind == "browser_session"


def test_wrapper_disabled_without_flag(creds):
    from neo.domain import hotels_browser as wrapper
    importlib.reload(wrapper)
    with pytest.raises(wrapper.HotelsBrowserDisabled):
        wrapper.HotelsBrowserConfig.load("alex@example.com")
