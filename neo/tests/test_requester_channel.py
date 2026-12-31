"""Tests for requester_channel.resolve_confirm_channel — picks the best
available channel to confirm an email draft with, per the user's priority."""
from __future__ import annotations

import sys
import types

import pytest



_STUBBED = (
    ("neo.channels.slack", "slack_api"),
    ("neo.core", "connections"),
)


@pytest.fixture(autouse=True)
def _restore_stubbed_modules():
    """Put the real ``slack_api`` / ``connections`` back after every test.

    ``_stub`` below drops bare ModuleType placeholders into ``sys.modules``
    and onto their parent packages. Left there, every LATER test file that
    imports either module gets the placeholder instead of the real one, which
    is how a green file turns a dozen unrelated tests red ("module
    'connections' has no attribute 'credentials_for'") and why full-suite
    failures didn't reproduce when you ran the failing file on its own.
    """
    import importlib
    saved = []
    for pkg_name, attr in _STUBBED:
        pkg = importlib.import_module(pkg_name)
        full = f"{pkg_name}.{attr}"
        saved.append((pkg, attr, full, sys.modules.get(full),
                      pkg.__dict__.get(attr, _MISSING)))
    try:
        yield
    finally:
        for pkg, attr, full, mod, pkg_attr in saved:
            if mod is None:
                sys.modules.pop(full, None)
            else:
                sys.modules[full] = mod
            if pkg_attr is _MISSING:
                pkg.__dict__.pop(attr, None)
            else:
                setattr(pkg, attr, pkg_attr)


_MISSING = object()


def _install(pkg_name, attr, fake):
    """Stub ``pkg_name.attr`` where requester_channel looks it up: both the
    sys.modules entry and the parent package attribute (``from pkg import
    attr`` reads the attribute first)."""
    import importlib
    sys.modules[f"{pkg_name}.{attr}"] = fake
    setattr(importlib.import_module(pkg_name), attr, fake)


class FakeStore:
    def __init__(self, prefs, owner_emails=()):
        self._prefs = prefs
        self._owners = {e.lower() for e in owner_emails}

    def get_user_settings(self, email):
        return {"draft_confirm_channels": self._prefs}

    def has_owner_tasks(self, email):
        return (email or "").lower() in self._owners


def _stub(*, slack_users=(), primary=None):
    fake_slack = types.ModuleType("neo.channels.slack.slack_api")
    fake_slack.resolve_user = lambda e: "U1" if e in slack_users else None
    _install("neo.channels.slack", "slack_api", fake_slack)
    fake_conn = types.ModuleType("neo.core.connections")
    fake_conn.is_primary = lambda e: e == primary
    _install("neo.core", "connections", fake_conn)


def _resolve(store, email):
    from neo.core import requester_channel
    return requester_channel.resolve_confirm_channel(store, email)


def test_primary_user_gets_web_first():
    _stub(primary="alex@example.com")
    store = FakeStore(["web", "slack", "teams"])
    assert _resolve(store, "alex@example.com") == "web"


def test_falls_to_slack_when_no_web_but_has_slack():
    _stub(slack_users=("jordan@example.org",), primary="alex@example.com")
    store = FakeStore(["web", "slack", "teams"])  # not primary, no owner tasks → no web
    assert _resolve(store, "jordan@example.org") == "slack"


def test_web_via_owner_tasks():
    _stub(primary="alex@example.com")
    store = FakeStore(["web", "slack"], owner_emails=["dana@example.com"])
    assert _resolve(store, "dana@example.com") == "web"


def test_priority_order_respected():
    # slack first in prefs, and available → slack even though web is too.
    _stub(slack_users=("alex@example.com",), primary="alex@example.com")
    store = FakeStore(["slack", "web"])
    assert _resolve(store, "alex@example.com") == "slack"


def test_email_fallback_when_nothing_available():
    _stub(primary="alex@example.com")
    store = FakeStore(["web", "slack", "teams"])  # external, no web/slack/teams
    assert _resolve(store, "mailbox1136@mail.example") == "email"


def test_teams_is_skipped_v1():
    # teams unavailable in v1 → falls through to email.
    _stub(primary="alex@example.com")
    store = FakeStore(["teams"])
    assert _resolve(store, "someone@example.org") == "email"
