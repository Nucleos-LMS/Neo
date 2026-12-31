"""When NEO closes a pane tab, the pane says so, with Reopen.

If the broker's sweep closes a user's sign-in tab and the pane shows
nothing, the tab has silently vanished.
The {"t": "tabs"} line the SPA renders its strip from (and pane_status for
a turn) now carries ``gone``: which tab Neo closed, its url and a one-line
"Neo closed e.portal.example after 15 min idle". A tab the HUMAN closed is not
announced, and a url that is open again clears it.
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

WHO = "avery@example.com"
TASK = 4341
TAB_URL = "https://e.portal.example/app/#/accounts"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_BROWSER_BROKER_DIR", str(tmp_path / "broker"))
    from neo.domain import browser_broker as bb
    from neo.web import pane_tabs
    from neo.web.routes import browser_session as bs
    pane_tabs.clear()
    yield bb, pane_tabs, bs
    pane_tabs.clear()


def _sweep(bb, bs, now):
    from neo.web import browser_broker_glue as glue

    async def _noop(*_a):
        return None

    async def _unlisted(_t):
        return False
    return asyncio.run(glue.sync_tick(bs._tabs, bs.close_tab, _unlisted, _noop, now=now))


def test_broker_idle_close_reaches_the_tabs_line_and_pane_status(env):
    bb, pane_tabs, bs = env
    bb.adopt_tab(task=TASK, requester=WHO, target_id="tab-1", surface="server", url=TAB_URL)
    pane_tabs.register(TASK, WHO, "tab-1", runtime="server", url=TAB_URL, origin="pane")
    assert bs._tab_payload(TASK, WHO)["gone"] is None

    res = _sweep(bb, bs, time.time() + bb.IDLE_SECS + 60)
    assert res["closed"] == 1, res
    assert pane_tabs.get(TASK, WHO, "tab-1") is None

    line = bs._tab_payload(TASK, WHO)            # what the SPA reads (ws "tabs")
    g = line["gone"]
    assert g["id"] == "tab-1" and g["url"] == TAB_URL and g["why"] == "broker_idle"
    assert g["msg"] == "Neo closed e.portal.example after 15 min idle"
    # the per-device line a surface gets carries it too
    assert bs._tab_payload(TASK, WHO, "server")["gone"]["id"] == "tab-1"
    # and pane_status (what a turn reads)
    assert bs._tab_status(TASK, WHO)["gone_notice"]["msg"] == g["msg"]


def test_reopened_url_clears_the_notice(env):
    _bb, pane_tabs, bs = env
    pane_tabs.register(TASK, WHO, "A", runtime="server", url=TAB_URL, origin="pane")
    pane_tabs.forget(TASK, "A", "broker_review_expired")
    assert bs._tab_payload(TASK, WHO)["gone"]["msg"].endswith("after a day waiting on you")
    pane_tabs.register(TASK, WHO, "B", runtime="server", url=TAB_URL, origin="pane")
    assert bs._tab_payload(TASK, WHO)["gone"] is None


@pytest.mark.parametrize("why", ["closed_by_human", "explicit_close", "gone", "page_gone"])
def test_a_close_neo_did_not_make_is_not_announced(env, why):
    _bb, pane_tabs, bs = env
    pane_tabs.register(TASK, WHO, "A", runtime="server", url=TAB_URL, origin="pane")
    pane_tabs.forget(TASK, "A", why)
    assert bs._tab_payload(TASK, WHO)["gone"] is None


def test_a_day_old_close_is_not_news(env, monkeypatch):
    _bb, pane_tabs, bs = env
    pane_tabs.register(TASK, WHO, "A", runtime="server", url=TAB_URL, origin="pane")
    pane_tabs.forget(TASK, "A", "dead_hand")
    assert bs._tab_payload(TASK, WHO)["gone"]["why"] == "dead_hand"
    pane_tabs._GONE[(TASK, WHO)]["at"] -= bs.GONE_NOTICE_SECS + 1
    assert bs._tab_payload(TASK, WHO)["gone"] is None


def test_another_requesters_close_never_shows(env):
    _bb, pane_tabs, bs = env
    pane_tabs.register(TASK, "other@example.com", "A", runtime="server", url=TAB_URL, origin="pane")
    pane_tabs.forget(TASK, "A", "broker_idle")
    assert bs._tab_payload(TASK, WHO)["gone"] is None
