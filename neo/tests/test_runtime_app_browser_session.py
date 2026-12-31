"""A RUNTIME app record becomes drivable with no commit and no restart.

This is the route CLAUDE.md and the promotion gate both prescribe for one
org's tool: register it in the runtime layer (``org_apps``) and let it use
the shared services, instead of committing a wrapper module. These tests
pin that the route actually works end to end — a ``browser_session`` record
appears in ``social_browser.PLATFORMS`` and resolves to the session
filenames the Connect card really writes.

The second test is a regression with teeth: an earlier committed wrapper
read ``<slug>_session.json`` while the card writes
``<slug>_browser_session.json``, so signing in succeeded and the tool still
reported "not provisioned". Deriving the names from the shared layer, rather
than restating them in app code, is what makes that class of bug impossible.

BILL Spend & Expense is used as the example record because it is the one
that exposed the bug. Nothing here imports app code.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest




# --------------------------------------------------------------------------
# 2. The session filename must be the one Connect writes
# --------------------------------------------------------------------------

@pytest.fixture
def registered_bill(monkeypatch, tmp_path):
    """Register BILL as a runtime app record in a THROWAWAY state.db.

    Deliberately NOT asserting against the live database: the record is
    deployment data, and the promotion gate runs this suite in a detached
    worktree whose state.db is empty. A test that read prod's db would pass
    here and fail in the gate (the ownership-test trap). What is
    worth pinning is the CODE path: a browser_session record resolves into
    social_browser with the filenames the Connect card actually writes.
    """
    import importlib

    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.domain import org_apps
    importlib.reload(org_apps)
    org_apps.add_app({
        "slug": "bill_spend", "display_name": "BILL Spend & Expense",
        "kind": "browser_session", "identity_mode": "personal",
        "category": "Finance",
        "login_url": "https://app.example.com/login",
        "warm_url": "https://app.example.com/transactions",
    }, created_by="tester@example.com")
    from neo.domain import social_browser
    importlib.reload(social_browser)
    yield social_browser
    importlib.reload(org_apps)
    importlib.reload(social_browser)


def test_runtime_record_resolves_into_social_browser(registered_bill):
    """BILL is a RUNTIME app record — it must become drivable with no
    committed registry row and no restart."""
    assert "bill_spend" in registered_bill.PLATFORMS


def test_session_filename_matches_the_connect_card_writer(registered_bill):
    """The old wrapper read bill_spend_session.json while the card writes
    bill_spend_browser_session.json — sign-in succeeded and the scraper
    still reported 'not provisioned'."""
    cfg = registered_bill.PLATFORMS["bill_spend"]
    assert cfg["session"] == "bill_spend_browser_session.json"
    assert cfg["cookies"] == "bill_spend_browser_cookies.json"
