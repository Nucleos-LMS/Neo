"""A tab waiting on a HUMAN is never idle-closed.

When Neo opens a login tab and asks the user to sign in, the browser broker's
15-min idle sweep must not close it before they come back. A sign-in tab and a tab a pane card handed to the human are kept like
review tabs (a day); a plain idle tab still closes at 15 min.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

WHO = "avery@example.com"


@pytest.fixture()
def bb(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_BROWSER_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.core import org_config
    org_config.ensure_table()           # as on every install: no tab is closed without Neo's settings
    from neo.domain import browser_broker
    return browser_broker


def _adopt(bb, tid, url):
    bb.adopt_tab(task=4341, requester=WHO, target_id=tid, surface="device",
                 device_id="air", url=url)


@pytest.mark.parametrize("url", [
    "https://e.portal.example/app/#/login",               # SPA fragment route
    "https://portal.example/signin?next=/home",
    "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
    "https://site.example/auth/callback",
    "https://idp.example/sso/saml",
])
def test_signin_url_is_recognised(bb, url):
    assert bb.looks_like_signin(url)


@pytest.mark.parametrize("url", [
    "", "https://news.example/12", "https://blog.example/author/jane",
    "https://shop.example/catalog#/items", "https://e.portal.example/app/#/accounts",
])
def test_plain_url_is_not_signin(bb, url):
    assert not bb.looks_like_signin(url)


def test_login_tab_and_carded_tab_survive_idle_plain_tab_closes(bb):
    now = time.time()
    _adopt(bb, "Portal-LOGIN", "https://e.portal.example/app/#/login")
    _adopt(bb, "CARDED", "https://portal.example/dashboard")
    _adopt(bb, "PLAIN", "https://news.example/1")

    from neo.web.routes import browser_session as bs
    card = {"type": "pane", "draft_id": "pane-x", "task": 4341, "tab": "CARDED",
            "state": "waiting_on_you", "title": "Sign in to portal"}
    assert bs._post_pane_card(object(), 4341, card) is False   # no store; tab still kept
    assert bb.get_tab("CARDED")["review"] is True

    closing = {t["id"]: t["closing"] for t in bb.sweep(now=now + bb.IDLE_SECS + 60)}
    assert closing == {"PLAIN": "idle"}, closing
    bb.tab_closed("PLAIN", "broker_idle")

    # memory pressure does not evict them either
    mp = bb.sweep(now=now + bb.IDLE_SECS + 60, mem_pressure=True, keep_max=0)
    assert mp == [], mp

    # they are not immortal: a day later they go like any review tab
    day = {t["id"]: t["closing"] for t in bb.sweep(now=now + bb.REVIEW_SECS + 60)}
    assert day == {"Portal-LOGIN": "review_expired", "CARDED": "review_expired"}, day


def test_done_card_does_not_mark_review(bb):
    _adopt(bb, "DONE", "https://portal.example/home")
    from neo.web.routes import browser_session as bs
    bs._post_pane_card(object(), 4341, {"type": "pane", "draft_id": "pane-y",
                                        "task": 4341, "tab": "DONE", "state": "done"})
    assert bb.get_tab("DONE")["review"] is False


def test_tab_that_navigates_off_login_becomes_idle_closable(bb):
    now = time.time()
    _adopt(bb, "T", "https://e.portal.example/app/#/login")
    bb.update_tab("T", url="https://e.portal.example/app/#/accounts", active=False)
    closing = {t["id"]: t["closing"] for t in bb.sweep(now=now + bb.IDLE_SECS + 60)}
    assert closing == {"T": "idle"}, closing


def test_stuck_card_marks_tab_review(bb):
    from neo.web import browser_broker_glue as glue
    _adopt(bb, "STUCK", "https://portal.example/form")
    posted = []
    req = type("R", (), {"headers": {"x-neo-turn-token": "t"}})()
    import unittest.mock as um
    with um.patch.object(glue, "from_turn", return_value=True):
        card = None
        for _ in range(bb.STEP_FAIL_LIMIT):
            card = glue.step_after(req, 4341, WHO, "STUCK", {"action": "click"}, 500,
                                   {"ok": False}, {"url": "https://portal.example/form"},
                                   posted.append)
    assert card and card["kind"] == "stuck" and posted
    assert bb.get_tab("STUCK")["review"] is True
    later = time.time() + bb.IDLE_SECS + 60
    assert "STUCK" not in {t["id"] for t in bb.sweep(now=later)}
