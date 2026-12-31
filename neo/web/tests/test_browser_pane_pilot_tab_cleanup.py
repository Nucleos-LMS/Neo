"""A pane pilot never leaves a failed tab for the person to clean up.

The failure this guards: a ``pane pilot`` started with no url autostarted a tab on
about:blank, the model wandered to a marketing page, the run failed, and the
tab stayed parked with "Neo is driving".

The real browser_session pilot route behind the real TurnTokenAuthMiddleware;
the driver is a fake whose tab id is NEW to the thread (the pilot's own
autostart) unless a test says the thread already had it. Proves:
  - no url + a tab the pilot had to open -> 400 url_required, tab closed;
  - a failed background run closes the tab it opened, and the wake says so;
  - a failed synchronous run closes it too (closed_tab in the reply);
  - a run that hands off (needs_human / sign-in wall) keeps its tab;
  - a tab the thread already had is never the run's to close;
  - a run that succeeds keeps its tab.
"""
import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.core import turn_principal as tp  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_turn_drive import REQ, _app  # noqa: E402

TASK = 9101
NEW_TAB = "TAB-NEW-1"


@pytest.fixture
def env(monkeypatch):
    httpx = pytest.importorskip("httpx")
    monkeypatch.delenv("VULCAN_SESSION_SECRET", raising=False)
    monkeypatch.setenv("NEO_TURN_API_AUTH", "1")
    bs._BG_PILOTS.clear()
    state = {"out": {"ok": False, "error": "gave_up", "summary": "Could not find the form."},
             "had": set()}
    closed: list[tuple] = []
    wakes: list[str] = []

    async def pilot(req):
        return (200 if state["out"].get("ok") else 422), dict(state["out"])

    drv = {"requester": REQ, "pilot": pilot, "tab": lambda: NEW_TAB}

    async def ensure(app, tn, who, platform, timeout=60.0, want_tab=None, **_kw):
        return (drv, None) if who == REQ else (None, None)

    async def close_tab(tn, who, tid, why="closed"):
        closed.append((tn, who, tid, why))
        return True

    async def broadcast(*_a, **_k):
        return None

    monkeypatch.setattr(bs, "_ensure_driver", ensure)
    monkeypatch.setattr(bs, "close_tab", close_tab)
    monkeypatch.setattr(bs, "_broadcast_tabs", broadcast)
    monkeypatch.setattr(bs._tabs, "listing",
                        lambda tn, who, **_k: [{"id": t} for t in state["had"]])
    monkeypatch.setattr(bs._tabs, "touch", lambda *a, **k: None)
    monkeypatch.setattr(bs, "_wake_thread",
                        lambda app, tn, who, text: wakes.append(text) or True)
    return httpx, state, closed, wakes


async def _settle(pred, n=300):
    for _ in range(n):
        if pred():
            return True
        await asyncio.sleep(0.01)
    return False


def _post(httpx, body):
    async def go():
        transport = httpx.ASGITransport(app=_app(), client=("127.0.0.1", 50126))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            return await c.post(f"/api/browser-pane/{TASK}/pilot",
                                headers={"X-Neo-Turn-Token": tp.mint(TASK, REQ)}, json=body)
    return go()


def test_no_url_on_a_tab_the_pilot_opened_is_refused_and_the_tab_closed(env):
    httpx, _state, closed, _w = env
    r = asyncio.run(_post(httpx, {"goal": "Sign in", "background": True}))
    assert r.status_code == 400 and r.json()["error"] == "url_required"
    assert "--url" in r.json()["msg"]
    assert closed == [(TASK, REQ, NEW_TAB, "pilot_no_url")]
    assert bs._BG_PILOTS == {}  # nothing started


def test_failed_background_run_closes_the_tab_it_opened(env):
    httpx, _state, closed, wakes = env

    async def go():
        r = await _post(httpx, {"goal": "Sign in", "background": True,
                                "url": "https://login.example.test/"})
        assert r.status_code == 202, r.text
        assert await _settle(lambda: len(wakes) == 1)
        return r
    asyncio.run(go())
    assert closed == [(TASK, REQ, NEW_TAB, "pilot_failed")]
    run = bs._BG_PILOTS[(TASK, REQ)]
    assert run["state"] == "failed" and run["closed_tab"] is True
    assert "closed the tab this run opened" in wakes[0]


def test_failed_sync_run_closes_the_tab_it_opened(env):
    httpx, _state, closed, _w = env
    r = asyncio.run(_post(httpx, {"goal": "Sign in", "url": "https://login.example.test/"}))
    assert r.status_code == 422 and r.json()["closed_tab"] is True
    assert closed == [(TASK, REQ, NEW_TAB, "pilot_failed")]


@pytest.mark.parametrize("out", [
    {"ok": False, "needs_human": "Type the code from your phone."},
    {"ok": True, "summary": "Signed in."},
])
def test_a_handed_off_or_successful_run_keeps_its_tab(env, out):
    httpx, state, closed, _w = env
    state["out"] = out
    r = asyncio.run(_post(httpx, {"goal": "Sign in", "url": "https://login.example.test/"}))
    assert r.status_code in (200, 422) and "closed_tab" not in r.json()
    assert closed == []


def test_a_tab_the_thread_already_had_is_never_closed(env):
    httpx, state, closed, wakes = env
    state["had"] = {NEW_TAB}

    async def go():
        r = await _post(httpx, {"goal": "Sign in", "background": True})  # no url: fine here
        assert r.status_code == 202, r.text
        assert await _settle(lambda: len(wakes) == 1)
    asyncio.run(go())
    assert closed == []
    assert "closed_tab" not in bs._BG_PILOTS[(TASK, REQ)]
