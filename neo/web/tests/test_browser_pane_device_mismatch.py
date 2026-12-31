"""A step's device= is never silently ignored.

While a HEADLESS session (Neo's own) was live on one device, ``act goto
device=<other>`` answered ok:true and ran on the live device: ``_ensure_driver``
fell through to ``_autostart_driver``, whose first move ("a live driver
exists? return it") never re-checked the device (resultA2.json: goto
device=<mini> ran on the Air three times). Now every site refuses with 409
pane_live_on_other_device, and the paths that worked (device matches, or
nothing is live: parked adopt / fresh autostart on the target) are unchanged.
"""
import asyncio
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web import pane_tabs  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_park_drive import (  # noqa: E402,F401
    REQ, _Req, _clean,
)
from neo.web.tests.test_browser_pane_device_pick_wins import (  # noqa: E402
    AIR_LABEL, MINI_LABEL, _TwoDevices,
)

MINI, AIR = "desktop:mini-1", "desktop:air-1"
TASK = 3695


class _Headless:
    headless = True


@pytest.fixture(autouse=True)
def _tabs_clean():
    pane_tabs.clear()
    yield
    pane_tabs.clear()


def _live_on_air(acts=None):
    drv = {"requester": REQ, "ws": _Headless(), "tab": lambda: "A1",
           "runtime": "desktop", "device_id": "air-1", "device": AIR_LABEL,
           "act": (lambda body: acts.append(body)) if acts is not None else None}
    bs._register_pane_session(TASK, bs.WEB_PLATFORM, drv)
    return drv


def _forbid_run_session(monkeypatch):
    async def boom(*a, **k):
        raise AssertionError("a new session must not start")
    monkeypatch.setattr(bs, "_run_session", boom)


def _old_autostart(monkeypatch):
    """An _autostart_driver that behaves like the pre-fix one (hands back
    whatever is live), so the _ensure_driver guard is tested on its own."""
    calls = []

    async def spy(app, task, who, start_url, timeout, runtime="auto", **kw):
        calls.append({"runtime": runtime, **kw})
        return bs._pane_driver(task, who, bs.WEB_PLATFORM), None
    monkeypatch.setattr(bs, "_autostart_driver", spy)
    return calls


# --- site 1: _ensure_driver --------------------------------------------------

@pytest.mark.parametrize("autostart", [True, False])
def test_ensure_driver_refuses_a_step_for_another_device_while_headless_live(
        monkeypatch, autostart):
    calls = _old_autostart(monkeypatch)
    _forbid_run_session(monkeypatch)
    _live_on_air()

    async def go():
        return await bs._ensure_driver(None, TASK, REQ, None, timeout=1,
                                       autostart=autostart, device=MINI)
    drv, why = asyncio.run(go())
    assert drv is None
    assert why and why.startswith(bs.LIVE_ON_OTHER_DEVICE)
    assert calls == []  # never fell through to autostart
    r = bs._no_driver_response(why)
    assert r.status_code == 409
    out = json.loads(r.body)
    assert out["ok"] is False and out["error"] == "pane_live_on_other_device"
    assert out["live_device"] == AIR and out["requested_device"] == MINI
    assert out["live_device_label"] == AIR_LABEL


# --- site 2: _autostart_driver -----------------------------------------------

def test_autostart_rechecks_the_device_once_it_holds_the_lock(monkeypatch):
    """A session that went live on the Air while this step waited for the
    lock is a refusal for a device=<mini> step, never the Air's driver."""
    _forbid_run_session(monkeypatch)
    _live_on_air()

    async def go():
        return await bs._autostart_driver(None, TASK, REQ, None, 1.0,
                                          runtime="mini-1", device=MINI)
    drv, why = asyncio.run(go())
    assert drv is None and why.startswith(bs.LIVE_ON_OTHER_DEVICE)
    # Same device, or no device named: the live driver, as before.
    drv, why = asyncio.run(bs._autostart_driver(None, TASK, REQ, None, 1.0, device=AIR))
    assert drv is not None and why is None
    drv, why = asyncio.run(bs._autostart_driver(None, TASK, REQ, None, 1.0))
    assert drv is not None and why is None


# --- site 3: the re-adopt lock in _ensure_driver -------------------------------

def test_readopt_rechecks_the_device_once_it_holds_the_lock(monkeypatch):
    """The re-adopt path races the same way: the mini owns a tab to bind, but
    while the step waited on the pane's lock a session went live on the Air.
    The step is refused, never handed the Air's driver."""
    _forbid_run_session(monkeypatch)
    assert pane_tabs.register(TASK, REQ, "M1", platform=bs.WEB_PLATFORM, runtime="desktop",
                              device_id="mini-1", url="https://example.com",
                              origin="test", current=True) is not None
    key = bs._pane_key(TASK, REQ, bs.WEB_PLATFORM)
    lock = asyncio.Lock()
    monkeypatch.setitem(bs._HEADLESS_LOCKS, key, lock)

    async def go():
        await lock.acquire()
        step = asyncio.create_task(bs._ensure_driver(None, TASK, REQ, None, timeout=1,
                                                     device=MINI))
        await asyncio.sleep(0.05)  # the step is now parked on the lock
        assert not step.done()
        _live_on_air()
        lock.release()
        return await step
    drv, why = asyncio.run(go())
    assert drv is None and why.startswith(bs.LIVE_ON_OTHER_DEVICE)


# --- the route: the step does NOT run ----------------------------------------

def test_goto_for_another_device_answers_409_and_never_runs(monkeypatch):
    dv = _TwoDevices([{"device_id": "mini-1", "label": MINI_LABEL},
                      {"device_id": "air-1", "label": AIR_LABEL}])
    monkeypatch.setattr(bs, "_devices", lambda: dv)
    monkeypatch.setattr(bs, "_may_autostart", lambda r, t: True)
    _forbid_run_session(monkeypatch)
    acts = []
    _live_on_air(acts)

    async def go():
        r = await bs.browser_pane_act(
            _Req(REQ, {"action": "goto", "url": "https://example.com", "device": MINI_LABEL}),
            TASK)
        return r.status_code, json.loads(r.body)
    code, out = asyncio.run(go())
    assert code == 409, out
    assert out["error"] == "pane_live_on_other_device"
    assert out["requested_device"] == MINI and out["live_device"] == AIR
    assert acts == []  # the goto did NOT execute on the Air


# --- unchanged paths ---------------------------------------------------------

def test_matching_or_absent_device_still_gets_the_live_driver(monkeypatch):
    calls = _old_autostart(monkeypatch)
    _forbid_run_session(monkeypatch)
    live = _live_on_air()

    async def go(dev):
        return await bs._ensure_driver(None, TASK, REQ, None, timeout=1,
                                       autostart=True, device=dev)
    for dev in (AIR, None):
        drv, why = asyncio.run(go(dev))
        assert drv is live and why is None
    assert calls == []


def test_device_with_nothing_live_still_autostarts_on_that_device(monkeypatch):
    calls = _old_autostart(monkeypatch)

    async def go():
        return await bs._ensure_driver(None, TASK, REQ, None, timeout=1,
                                       autostart=True, device=MINI)
    drv, why = asyncio.run(go())
    assert why is None
    assert calls == [{"runtime": "mini-1", "device": MINI}]


def test_fresh_autostart_on_the_target_device_returns_its_session(monkeypatch):
    """The real _autostart_driver, nothing live: it opens the session on the
    requested device's runtime and hands that session back."""
    seen = []

    async def fake_run(ws, platform, social, task, requester=None, runtime="auto", **kw):
        seen.append(runtime)
        bs._register_pane_session(task, platform, {
            "requester": requester, "ws": ws, "tab": lambda: "M1",
            "runtime": "desktop", "device_id": runtime, "device": MINI_LABEL})
        ws.ready.set()
        await asyncio.sleep(30)
    monkeypatch.setattr(bs, "_run_session", fake_run)

    async def go():
        try:
            return await bs._ensure_driver(None, TASK, REQ, None, timeout=2,
                                           autostart=True, device=MINI)
        finally:
            for t in list(bs._HEADLESS_TASKS):
                t.cancel()
    drv, why = asyncio.run(go())
    assert why is None and seen == ["mini-1"]
    assert drv is not None and bs._drv_dev(drv) == MINI
