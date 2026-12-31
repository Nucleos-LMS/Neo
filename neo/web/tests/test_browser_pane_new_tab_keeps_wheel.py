"""An agent-opened tab never hands the pane's wheel to the human.

Report: "it always switches to me driving when a browser tab is opened even
if it's not the case." Neo held the wheel, a turn ran ``neo pane act new_tab
url=...``, and the pane read "You're driving" with no tap from the human.

The server kept the wheel; what flipped was every surface that re-derived it
from scratch on a reconnect: the pane (BrowserPane reset ``control`` to 'you'
on every (re)connect and remount — the bridge relay drops right after Neo
opens a window, and the header button remounts the pane on the tab Neo just
opened) and the header badge (a viewer listed before its driver registered
read as "you"). Both now use the last known holder.

Here, server side: an agent ``new_tab`` (background or made current) and the
viewer reconnect that follows keep Neo's wheel, the badge says "neo" while
the new viewer is still connecting, and a human tap ("Take over") still
hands the wheel to the human — after which Neo's steps answer 409.

Real Chromium, as in test_browser_pane_park_drive.
"""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_park_drive import (  # noqa: E402,F401
    REQ, _act, _clean, _open, _settle_headless, site)
from neo.web.tests.test_browser_pane_control_sticky import (  # noqa: E402
    _drop, _ready, _run, _tap)


def _ctl(task):
    return (bs._PANES.get(task) or {}).get("control")


def _handed_to_human(ws, since):
    return [m for m in ws.sent[since:]
            if (m.get("t") == "control" and m.get("who") != "neo")
            or (m.get("t") == "ready" and m.get("control") != "neo")]


def test_agent_new_tab_keeps_neo_driving_and_a_tap_still_takes_over(monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    task = 4401

    async def go(sessions):
        ws1, s1 = await _open(task, site + "/checkout")
        sessions.append(s1)
        await _tap(ws1, task, "neo")                          # "Let Neo drive"
        n = len(ws1.sent)

        # A background tab, then one made current: the stream moves, the
        # wheel does not.
        code, out = await _act(task, REQ, {"action": "new_tab", "url": site + "/billing"})
        assert code == 200 and out.get("tab"), out
        code, out = await _act(task, REQ, {"action": "new_tab", "url": site + "/login",
                                           "current": True})
        assert code == 200 and out.get("tab"), out
        assert _ctl(task) == "neo"
        assert bs._prior_wheel(bs._pane_key(task, REQ, bs.WEB_PLATFORM)) == "neo"
        assert not _handed_to_human(ws1, n), ws1.sent[n:]
        assert bs._pane_badge(task, REQ)["state"] == "neo"
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 200, out

        # The viewer's socket drops and comes back (the relay drop that
        # follows a new bridge window; a header-button remount on the new tab).
        await _drop(ws1, s1)
        ws2, s2 = await _open(task, site + "/checkout")
        sessions.append(s2)
        await _settle_headless()
        assert _ready(ws2)["control"] == "neo"
        assert _ctl(task) == "neo"
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 200, out

        # A real human input — the Take over tap — still takes the wheel.
        await _tap(ws2, task, "you")
        assert bs._pane_badge(task, REQ)["state"] == "you"
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 409 and out["error"] == "human_driving", out
    _run(task, go)


def test_badge_mid_reconnect_keeps_the_last_holder(monkeypatch):
    """A viewer listed before its driver registers: the badge reads the
    remembered wheel, not "you"."""
    task = 4403
    key = bs._pane_key(task, REQ, bs.WEB_PLATFORM)

    class _Viewer:
        headless = False

    monkeypatch.setitem(bs._LIVE_PANES, key, {"ws": _Viewer()})
    monkeypatch.setattr(bs, "_pane_driver", lambda *_a, **_k: None)
    monkeypatch.setattr(bs._tabs, "listing", lambda *_a, **_k: [{"id": "T1", "active": True}])
    try:
        bs._remember_wheel(key, "neo")
        assert bs._pane_badge(task, REQ)["state"] == "neo"
        bs._remember_wheel(key, "you")
        assert bs._pane_badge(task, REQ)["state"] == "you"
        bs._PANE_WHEEL.pop(key, None)                       # nobody ever tapped
        assert bs._pane_badge(task, REQ)["state"] == "you"
    finally:
        bs._PANE_WHEEL.pop(key, None)
