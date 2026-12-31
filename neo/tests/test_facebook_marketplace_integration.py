"""Contract test for the Facebook Marketplace browser-session integration.

Pins the safety model without needing a live browser or FB login:
  - the REGISTRY row exists as kind="browser_session" in the Commerce category
  - the wrapper is flag-gated (Config.load raises Disabled with no flag)
  - draft builders are pure (return dicts, touch nothing)
  - commit_* refuse without an explicit confirm=True (draft-first gate)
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


def test_registry_row_is_browser_session(creds):
    from neo.core import integrations_registry as reg
    importlib.reload(reg)
    integ = reg.get_integration("facebook_marketplace")
    assert integ is not None, "facebook_marketplace missing from REGISTRY"
    assert integ.kind == "browser_session"
    assert integ.category == "Commerce"
    assert integ.token_file == "facebook_marketplace_session.json"
    assert integ.flag_file == "facebook_marketplace_enabled.flag"


def test_wrapper_disabled_without_flag(creds):
    from neo.domain.app_plugins.facebook_marketplace import client as fb
    importlib.reload(fb)
    with pytest.raises(fb.FacebookMarketplaceDisabled):
        fb.FacebookMarketplaceConfig.load("alex@example.com")


def test_draft_builders_are_pure(creds):
    from neo.domain.app_plugins.facebook_marketplace import client as fb
    importlib.reload(fb)
    lst = fb.draft_listing("Oak table", 120, "Solid oak, great shape",
                           category="Furniture", location="SF")
    assert lst["kind"] == "facebook_listing"
    assert lst["status"] == "draft"
    assert lst["price"] == "120"
    msg = fb.draft_message("https://www.facebook.com/marketplace/item/123/", "Still available?")
    assert msg["kind"] == "facebook_message"
    assert msg["status"] == "draft"


def test_commit_refuses_without_confirm(creds):
    from neo.domain.app_plugins.facebook_marketplace import client as fb
    importlib.reload(fb)
    # Build a client without entering the browser context (no login needed).
    client = fb.FacebookMarketplaceClient(cfg=fb.FacebookMarketplaceConfig(session_file="x"))
    with pytest.raises(fb.FacebookMarketplaceDisabled):
        client.commit_listing(fb.draft_listing("t", 1, "d"), confirm=False)
    with pytest.raises(fb.FacebookMarketplaceDisabled):
        client.commit_message(
            fb.draft_message("https://www.facebook.com/marketplace/item/1/", "hi"),
            confirm=False,
        )
