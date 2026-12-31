"""The pane's wheel moves only on a tap; a reopen keeps the prior holder.

The bug: Neo was filling a form in the pane and the pane flipped to "You're
driving" with no tap from the person. Each time, a new pane socket had opened
(/ws/browser-session/web?task=..., sometimes with takeover=1)
and Neo's next /act calls answered 409 human_driving. Every
new session started at control="you", whoever had held the wheel before.

Now the wheel is remembered per pane (_PANE_WHEEL) across its sessions: a
reconnect, a reopen, a takeover all start with whoever held it last. Only a
tap ({"t": "control"}) hands it to the human, and a human-started pilot that
fails hands it back to whoever held it BEFORE the run, not always the human.

Real Chromium, as in test_browser_pane_park_drive.
"""
import asyncio
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.core import pane_pilot as pp  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_park_drive import (  # noqa: E402,F401
    REQ, _act, _clean, _open, _settle_headless, site)


async def _until(pred, secs=20.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return False


def _ready(ws):
    return next(m for m in ws.sent if m.get("t") == "ready")


async def _tap(ws, task, who):
    ws.q.put_nowait({"t": "control", "who": who})
    assert await _until(lambda: (bs._PANES.get(task) or {}).get("control") == who)


def _run(task, body):
    """Run ``body(sessions)``; whatever it asserts, tear the pane down after,
    so a failure FAILS instead of leaving Chromium sessions to hang."""
    async def go():
        sessions: list = []
        try:
            await asyncio.wait_for(body(sessions), 90)
        finally:
            try:
                await asyncio.wait_for(bs.close_pane(task, REQ), 15)
            except Exception:  # noqa: BLE001
                pass
            for s in sessions:
                if not s.done():
                    s.cancel()
            if sessions:
                await asyncio.wait(sessions, timeout=15)
    asyncio.run(go())


async def _drop(ws, run):
    """The socket dies under the pane (phone sleeps, network blips)."""
    ws.q.put_nowait(None)
    try:
        await asyncio.wait_for(run, 30)
    except asyncio.TimeoutError:
        pass


def test_reconnect_while_neo_drives_keeps_neo_driving(monkeypatch, site):
    """The incident: Neo holds the wheel, the pane's socket is replaced, and
    the new session must NOT say "You're driving"."""
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "HEADLESS_TICK_SECS", 0.05)
    task = 2786

    async def go(sessions):
        ws1, s1 = await _open(task, site + "/checkout")
        sessions.append(s1)
        assert _ready(ws1)["control"] == "you"          # fresh pane: human's
        await _tap(ws1, task, "neo")                     # "Let Neo drive"
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 200, out

        await _drop(ws1, s1)
        ws2, s2 = await _open(task, site + "/checkout")  # the reopen
        sessions.append(s2)
        await _settle_headless()
        assert _ready(ws2)["control"] == "neo"
        assert (bs._PANES.get(task) or {}).get("control") == "neo"
        code, out = await _act(task, REQ, {"action": "goto", "url": site + "/billing"})
        assert code == 200 and out["title"] == "Billing", out

        # A takeover-style displacement (a second surface opens) keeps it too.
        ws3, s3 = await _open(task, site + "/checkout")
        sessions.append(s3)
        await _settle_headless()
        assert _ready(ws3)["control"] == "neo"
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 200, out

        # Only the tap gives the human the wheel, and THAT sticks too.
        await _tap(ws3, task, "you")
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 409 and out["error"] == "human_driving"
        await _drop(ws3, s3)
        ws4, s4 = await _open(task, site + "/checkout")
        sessions.append(s4)
        await _settle_headless()
        assert _ready(ws4)["control"] == "you"
    _run(task, go)


def test_reconnect_while_the_human_drives_keeps_the_human_driving(monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    task = 2787

    async def go(sessions):
        ws1, s1 = await _open(task, site + "/checkout")
        sessions.append(s1)
        assert _ready(ws1)["control"] == "you"
        await _drop(ws1, s1)
        ws2, s2 = await _open(task, site + "/checkout")
        sessions.append(s2)
        assert _ready(ws2)["control"] == "you"
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 409 and out["error"] == "human_driving"
    _run(task, go)


def test_failed_human_pilot_does_not_hand_neos_wheel_to_the_human(monkeypatch, site):
    """A pilot the human started from the pane borrows the wheel for its run.
    When Neo ALREADY held it, the run failing must leave it with Neo."""
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)

    async def no_llm(system, user, **_kw):
        raise RuntimeError("rate limited")

    async def judge(system, user, **_kw):
        return {"verdict": "ok", "reason": "fine"}
    monkeypatch.setattr(pp, "_anthropic_llm", no_llm)
    monkeypatch.setattr(pp, "_anthropic_judge", judge)
    task = 2788

    async def go(sessions):
        ws1, s1 = await _open(task, site + "/checkout")
        sessions.append(s1)
        drv = bs._pane_driver(task, REQ, None)
        req = {"goal": "Read the heading", "max_steps": 2, "deadline_s": 10,
               "_human_initiated": True}

        # Human held it: the run borrows the wheel and gives it back.
        await drv["pilot"](dict(req))
        assert (bs._PANES.get(task) or {}).get("control") == "you"

        # Neo held it: the failed run leaves it with Neo.
        await _tap(ws1, task, "neo")
        await drv["pilot"](dict(req))
        assert (bs._PANES.get(task) or {}).get("control") == "neo"
        assert not any(m.get("t") == "control" and m.get("who") == "you"
                       for m in ws1.sent[-5:])
    _run(task, go)


def test_wheel_memory_expires_with_the_grace_and_on_explicit_close(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(bs, "_now", lambda: now[0])
    monkeypatch.setenv("BROWSER_PANE_GRACE_SECS", "60")
    key = (9001, REQ)
    bs._remember_wheel(key, "neo")
    assert bs._prior_wheel(key) == "neo"
    now[0] += 59
    assert bs._prior_wheel(key) == "neo"
    now[0] += 2
    assert bs._prior_wheel(key) is None and key not in bs._PANE_WHEEL
    bs._remember_wheel(None, "neo")                     # unparkable: no-op
    assert None not in bs._PANE_WHEEL

    bs._remember_wheel(key, "neo")
    asyncio.run(bs.close_pane(9001, REQ))
    assert bs._prior_wheel(key) is None
