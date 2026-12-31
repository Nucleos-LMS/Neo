"""Tests for the cart draft card's send path (``draft_send._send_cart``).

A cart card is the shopping analogue of an email draft: Neo fills the cart,
the human checks out. Send opens the merchant's checkout page on the
requester's OWN paired browser — it must never place an order, must refuse
loudly when there's no device rather than silently doing nothing, and must
leave the tab it opened behind (the tab is the deliverable).
"""
import json
import sys
from pathlib import Path

import pytest


from neo.domain import draft_send  # noqa: E402

CART = {
    "type": "cart",
    "merchant": "Amazon",
    "checkout_url": "https://www.amazon.com/gp/cart/view.html",
    "items": [{"title": "Example item", "price": "$10.00", "qty": 1}],
    "subtotal": "$9.83",
    "_sender_email": "alex@example.com",
}


class _Page:
    def __init__(self):
        self.url = None
        self.fronted = False
        self.closed = False

    def goto(self, url, **_kw):
        self.url = url

    def bring_to_front(self):
        self.fronted = True

    def close(self):
        self.closed = True


class _Sess:
    owned_context = False

    def __init__(self, page):
        self.page = page
        self.context = type("C", (), {"new_page": lambda _s: page})()
        self.browser = type("B", (), {"close": lambda _s: None})()
        self.kept: list = []
        self.finished = False

    def keep(self, page):
        self.kept.append(page)
        return page

    def finish(self, **_kw):
        self.finished = True


@pytest.fixture
def bridge(monkeypatch):
    """Stub social_browser + playwright so no real Chrome is touched."""
    page = _Page()
    state = {"page": page, "requester": None, "closed_with_page": "unset",
             "sess": None}

    class _FakeSB:
        SocialBrowserDisabled = RuntimeError

        @staticmethod
        def open_bridge(_pw, *, requester, storage_state=None, record=True,
                        run_id=None, title=None, attachments_dir=None):
            state["requester"] = requester
            if state["sess"] is False:
                return None
            state["sess"] = _Sess(page)
            return state["sess"]

        @staticmethod
        def close_bridge(_sess, pg=None):
            state["closed_with_page"] = pg

        @staticmethod
        def restore_page_window(_page, _browser=None):
            return True

    class _FakePW:
        def __enter__(self):
            return object()

        def __exit__(self, *_a):
            return False

    import neo.domain as _domain
    monkeypatch.setitem(sys.modules, "neo.domain.social_browser", _FakeSB)
    monkeypatch.setattr(_domain, "social_browser", _FakeSB, raising=False)
    monkeypatch.setitem(
        sys.modules, "playwright.sync_api",
        type("M", (), {"sync_playwright": staticmethod(lambda: _FakePW())}),
    )
    return state


def test_opens_the_checkout_url_on_the_requesters_device(bridge):
    draft_send._send_cart(dict(CART))
    assert bridge["page"].url == CART["checkout_url"]
    # WHOSE device: the person who tapped Send, never a default user.
    assert bridge["requester"] == "alex@example.com"


def test_leaves_the_opened_tab_behind(bridge):
    draft_send._send_cart(dict(CART))
    # The open tab IS the deliverable: it must be keep()-ed so the session's
    # tab sweep (finish/close_bridge now close everything a run opened)
    # spares it, and close_bridge gets page=None so it disconnects only.
    assert bridge["sess"].kept == [bridge["page"]]
    assert bridge["closed_with_page"] is None
    assert bridge["page"].closed is False


def test_refuses_when_no_device_is_connected(bridge):
    bridge["sess"] = False
    with pytest.raises(draft_send.DraftSendError) as e:
        draft_send._send_cart(dict(CART))
    assert "Check out link" in str(e.value)


@pytest.mark.parametrize("url", ["", "http://amazon.com/cart", "javascript:alert(1)"])
def test_refuses_a_non_https_checkout_url(bridge, url):
    meta = dict(CART, checkout_url=url)
    with pytest.raises(draft_send.DraftSendError):
        draft_send._send_cart(meta)
    assert bridge["page"].url is None


def test_send_draft_routes_cart_type(bridge, monkeypatch):
    monkeypatch.setattr(draft_send, "assert_can_send", lambda _k: None)
    draft_send.send_draft(
        task={"task_number": 3027, "owner_email": "alex@example.com"},
        draft={"draft_meta_json": json.dumps(CART)},
    )
    assert bridge["page"].url == CART["checkout_url"]


def test_prompt_documents_the_rich_cart_fields():
    """The card contract lives in the carved cart policy file (read on demand
    via the card-policy index): rich fields + the rules that keep them safe
    (masked payment, same-origin images, receipt state)."""
    from pathlib import Path
    text = (Path(__file__).resolve().parents[2]
            / "neo" / "core" / "cards" / "cart.md").read_text()
    for needle in (
        '"shipping"', '"tax"', '"total"', '"ship_to"', '"payment"',
        '"billing"', '"arrives"', '"status":"ordered"', '"status":"cancelled"',
        "last-4 only", "same-origin URL", "re-emit the FULL updated cart card",
    ):
        assert needle in text, f"cart card prompt lost: {needle}"
