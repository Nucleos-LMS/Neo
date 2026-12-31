"""A shared device is a RUNTIME, not an identity.

By default a device is usable only by its owner's account. An owner can share
it with specific people, and then it only runs THEIR connections with THEIR
permissions.

So a bridge run must never drive ``browser.contexts[0]`` (the owner's live
Chrome profile, logins and all) for someone else's turn, and it must consult
the device registry (owners, device_shares). These tests pin the service that
does this: ``social_browser.open_bridge(requester)``.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.core import devices as dv          # noqa: E402
from neo.domain import social_browser as sb  # noqa: E402

ALEX = "alex@example.com"
HARP = "harp@example.com"


class FakeContext:
    def __init__(self, name):
        self.name, self.closed, self.pages = name, False, []

    def new_page(self):
        p = SimpleNamespace(closed=False)
        p.close = lambda: setattr(p, "closed", True)
        self.pages.append(p)
        return p

    def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self):
        self.contexts = [FakeContext("owner-profile")]
        self.new_contexts: list[dict] = []
        self.disconnected = False

    def new_context(self, **kw):
        self.new_contexts.append(kw)
        return FakeContext("isolated")

    def close(self):
        self.disconnected = True


class FakePW:
    def __init__(self):
        self.browser = FakeBrowser()
        self.connected_to: list[str] = []
        self.chromium = SimpleNamespace(connect_over_cdp=self._connect)

    def _connect(self, ws, timeout=None):
        self.connected_to.append(ws)
        return self.browser


@pytest.fixture()
def wired(monkeypatch):
    monkeypatch.setattr(sb, "_bridge_ws_endpoint", lambda cdp: "ws://tunnel/devtools")
    return FakePW()


def _rt(owner, requester, **extra):
    return {"device_id": "mac-1", "label": "Alex's Mac", "cdp_url": "https://t.example",
            "owner_email": owner, "requester": requester, "is_owner": owner == requester, **extra}


def test_the_owner_runs_in_their_own_profile(wired, monkeypatch):
    monkeypatch.setattr(dv, "runtime_for", lambda r, device_id=None: _rt(ALEX, ALEX))
    sess = sb.open_bridge(wired, requester=ALEX, storage_state={"cookies": []})
    assert sess is not None and sess.owned_context is False
    assert sess.context is wired.browser.contexts[0], "their logged-in Chrome IS their session"
    assert wired.browser.new_contexts == []
    page = sess.context.new_page()
    sb.close_bridge(sess, page)
    assert page.closed and not sess.context.closed, "close our tab, never the owner's context"
    assert wired.browser.disconnected


def test_a_shared_device_gets_an_isolated_context_with_the_requesters_own_session(wired, monkeypatch):
    """The borrowed-machine case: the machine is borrowed, the cookies are not."""
    monkeypatch.setattr(dv, "runtime_for", lambda r, device_id=None: _rt(ALEX, HARP))
    mine = {"cookies": [{"name": "li_at", "value": "harp-token"}]}
    sess = sb.open_bridge(wired, requester=HARP, storage_state=mine)
    assert sess is not None and sess.owned_context is True
    assert sess.context is not wired.browser.contexts[0], "never the owner's profile"
    assert wired.browser.new_contexts == [{"storage_state": mine}]
    page = sess.context.new_page()
    sb.close_bridge(sess, page)
    assert sess.context.closed, "the isolated context is ours to close whole"
    assert not wired.browser.contexts[0].closed


def test_a_shared_device_with_no_saved_session_starts_logged_out(wired, monkeypatch):
    monkeypatch.setattr(dv, "runtime_for", lambda r, device_id=None: _rt(ALEX, HARP))
    sess = sb.open_bridge(wired, requester=HARP, storage_state=None)
    assert sess is not None and sess.owned_context is True
    assert wired.browser.new_contexts == [{}], "fresh context — no cookies from anyone"


def test_no_device_the_requester_may_use_means_no_connection_at_all(wired, monkeypatch):
    monkeypatch.setattr(dv, "runtime_for", lambda r, device_id=None: None)
    assert sb.open_bridge(wired, requester=HARP) is None
    assert wired.connected_to == [], "never another person's box"


def test_runtime_for_reports_ownership_from_the_registry(monkeypatch):
    seen = {}

    def fake_pick(who):
        seen["who"] = who
        return {"device_id": "mac-1", "label": "Alex's Mac", "cdp_url": "https://t",
                "owner_email": ALEX, "user": ALEX}

    monkeypatch.setattr(dv, "pick_device", fake_pick)
    monkeypatch.setattr(dv, "_canon", lambda e: (e or "").strip().lower() or None)
    monkeypatch.setattr(dv, "_primary", lambda: ALEX)
    assert dv.runtime_for(ALEX)["is_owner"] is True
    assert dv.runtime_for(HARP)["is_owner"] is False and seen["who"] == HARP
    assert dv.runtime_for(None) is None, "no requester is refused, never the primary's"
    monkeypatch.setenv("NEO_PRINCIPAL_FAILOPEN", "1")
    assert dv.runtime_for(None)["is_owner"] is True, "rollback switch: the primary-user surface"
    monkeypatch.delenv("NEO_PRINCIPAL_FAILOPEN")
    monkeypatch.setattr(dv, "pick_device", lambda who: None)
    assert dv.runtime_for(HARP) is None


def test_the_run_path_no_longer_reads_the_legacy_bridge_file():
    """bridge_state() is the primary user's Mac by construction. Neither
    client may pick a device from it any more."""
    for f in ("neo/domain/social_browser.py",):
        src = (_REPO / f).read_text()
        body = src[src.index("def __enter__"):]
        assert "bridge_state()" not in body, f
        assert "contexts[0]" not in body or "open_bridge" in body, f
    ds = (_REPO / "neo" / "domain" / "draft_send.py").read_text()
    assert "SocialBrowserClient(platform, requester=requester)" in ds, \
        "the card's Send passes who tapped it"
