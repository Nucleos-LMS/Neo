"""Pane recovery after a relay drop, and honest device health.

RC-3  A paired device's CDP relay is replaced periodically. The pane's
      cached Playwright browser dies with it, and the next ``act new_tab``
      raised TargetClosedError out of the route as an HTTP 500.
      Now a dead browser evicts the session (it parks like a dropped socket)
      and the step goes through the normal reconnect path. Never a 500.
RC-4  A parked/pinned device refusing every connect was retried without
      limit and never failed over. After DEVICE_DEAD_AFTER consecutive
      runtime_unreachable connects the answer is ``device_dead``, naming it.
RC-1  ``bridge_ready`` was heartbeat-only, so the device list said True the
      whole time. A failed real CDP attempt over the current relay now makes
      it False with a bridge_error; a success or a newer relay clears it.
"""
import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.core import devices  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402

REQ = "owner@example.com"
TASK = 2786
AIR = "paired-0000000000000001"


class TargetClosedError(Exception):
    """Stand-in with playwright's class name (the route matches by name)."""


@pytest.fixture(autouse=True)
def _clean():
    tables = (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES, bs._PANE_WHEEL, bs._DEVICE_UNREACHABLE)
    for d in tables:
        d.clear()
    yield
    for d in tables:
        d.clear()


class _Req:
    def __init__(self, who, body=None):
        self.session = {"user": {"email": who}}
        self._body = body or {}
        self.app = None

    async def json(self):
        return dict(self._body)


class _Sock(bs._NullSocket):
    """A session socket whose close ends the session the way _run_session's
    finally does: the driver is dropped."""

    def __init__(self):
        super().__init__()
        self.closed = 0

    async def close(self, *a, **k):
        self.closed += 1
        await super().close()
        bs._drop_pane_session(TASK, bs.WEB_PLATFORM, self)


def _driver(*, new_tab=None, act=None, alive=True):
    ws = _Sock()
    drv = {"requester": REQ, "ws": ws, "platform": bs.WEB_PLATFORM,
           "alive": (lambda: alive)}
    if new_tab is not None:
        drv["new_tab"] = new_tab
    if act is not None:
        drv["act"] = act
    bs._register_pane_session(TASK, bs.WEB_PLATFORM, drv)
    return drv


def _patch_ensure(monkeypatch, results):
    calls = []

    async def fake(app, task_number, who, platform, **kw):
        calls.append(kw)
        r = results.pop(0)
        if callable(r):
            r = r()
        return r
    monkeypatch.setattr(bs, "_ensure_driver", fake)
    return calls


async def _act(body):
    r = await bs.browser_pane_act(_Req(REQ, body), TASK)
    return r.status_code, json.loads(r.body)


# ------------------------------------------------------------------ RC-3

def test_new_tab_on_a_dead_context_reconnects_instead_of_500(monkeypatch):
    async def dead_new_tab(url, current):
        raise TargetClosedError("BrowserContext.new_page: Target page, context or "
                                "browser has been closed")

    async def good_new_tab(url, current):
        return 200, {"ok": True, "tab": "T2"}

    async def go():
        old = _driver(new_tab=dead_new_tab)
        fresh = {}
        calls = _patch_ensure(monkeypatch, [
            (old, None),
            lambda: (fresh.setdefault("d", _driver(new_tab=good_new_tab)), None)])
        code, out = await _act({"action": "new_tab"})
        return old, calls, code, out
    old, calls, code, out = asyncio.run(go())
    assert (code, out) == (200, {"ok": True, "tab": "T2"})
    assert old["ws"].closed == 1, "the dead session was ended (parks like a drop)"
    assert len(calls) == 2, "the reconnect went through _ensure_driver"
    assert bs._PANE_DRIVERS[TASK] is not old


def test_new_tab_dead_and_device_unreachable_is_503_not_500(monkeypatch):
    async def dead_new_tab(url, current):
        raise TargetClosedError("Target page, context or browser has been closed")

    async def go():
        old = _driver(new_tab=dead_new_tab)
        _patch_ensure(monkeypatch, [(old, None), (None, "runtime_unreachable")])
        return await _act({"action": "new_tab"})
    code, out = asyncio.run(go())
    assert code == 503
    assert out["error"] == "runtime_unreachable" and out["parked"] is True


def test_an_unrelated_error_is_not_swallowed(monkeypatch):
    async def broken(url, current):
        raise ValueError("a real bug")

    async def go():
        old = _driver(new_tab=broken)
        _patch_ensure(monkeypatch, [(old, None)])
        return await _act({"action": "new_tab"})
    with pytest.raises(ValueError):
        asyncio.run(go())


def test_act_on_a_disconnected_browser_retries_a_safe_step(monkeypatch):
    seen = []

    async def never(body):
        seen.append(("old", body["action"]))
        return 200, {"ok": True}

    async def fresh_act(body):
        seen.append(("new", body["action"]))
        return 200, {"ok": True, "text": "hello"}

    async def go():
        old = _driver(act=never, alive=False)
        _patch_ensure(monkeypatch, [(old, None), lambda: (_driver(act=fresh_act), None)])
        return old, await _act({"action": "read"})
    old, (code, out) = asyncio.run(go())
    assert (code, out["ok"]) == (200, True)
    assert seen == [("new", "read")], "never stepped on the dead browser"
    assert old["ws"].closed == 1


def test_act_click_is_not_repeated_after_a_reconnect(monkeypatch):
    seen = []

    async def dies(body):
        seen.append("old")
        drv_state["alive"] = False
        return 200, {"ok": False, "error": "TargetClosedError",
                     "msg": "Target page, context or browser has been closed"}

    async def fresh_act(body):
        seen.append("new")
        return 200, {"ok": True}
    drv_state = {"alive": True}

    async def go():
        old = _driver(act=dies)
        old["alive"] = lambda: drv_state["alive"]
        _patch_ensure(monkeypatch, [(old, None), lambda: (_driver(act=fresh_act), None)])
        return await _act({"action": "click", "selector": "#pay"})
    code, out = asyncio.run(go())
    assert code == 503 and out["error"] == "browser_reconnected" and out["retry"] is True
    assert seen == ["old"], "a click is never silently repeated"


def test_a_closed_tab_on_a_live_browser_is_just_an_answer(monkeypatch):
    async def tab_gone(body):
        return 200, {"ok": False, "error": "TargetClosedError", "msg": "page closed"}

    async def go():
        old = _driver(act=tab_gone)  # browser still connected
        _patch_ensure(monkeypatch, [(old, None)])
        return old, await _act({"action": "read"})
    old, (code, out) = asyncio.run(go())
    assert code == 200 and out["error"] == "TargetClosedError"
    assert old["ws"].closed == 0, "one closed tab never ends the whole session"


def test_relay_disconnect_ends_the_session_at_once():
    class _Browser:
        def __init__(self):
            self.handlers = {}

        def on(self, ev, fn):
            self.handlers[ev] = fn

    async def go():
        ws = _Sock()
        br = _Browser()
        bs._watch_disconnect(br, ws, TASK, AIR)
        br.handlers["disconnected"](br)
        await asyncio.sleep(0)
        return ws
    assert asyncio.run(go()).closed == 1


def test_dead_browser_error_matching():
    assert bs._is_dead_browser_error(TargetClosedError("x"))
    assert bs._is_dead_browser_error(RuntimeError("Browser has been closed"))
    assert not bs._is_dead_browser_error(ValueError("timeout 30000ms exceeded"))
    assert bs._browser_connected(None) is True


# ------------------------------------------------------------------ RC-4

class _Devs:
    def visible_devices(self, who):
        return [{"device_id": AIR, "label": "Owners-MacBook-Air.local"}]

    def find_device(self, who, ref):
        return {"device_id": AIR, "label": "Owners-MacBook-Air.local"} if ref == AIR else None


def test_three_refused_connects_name_the_dead_device(monkeypatch):
    monkeypatch.setattr(bs, "_devices", lambda: _Devs())

    async def fake_session(ns, *a, **k):
        bs._note_unreachable(ns, REQ, AIR)
        await ns.send_text(json.dumps({"t": "state", "state": "failed",
                                       "reason": "runtime_unreachable"}))
    monkeypatch.setattr(bs, "_run_session", fake_session)

    async def go():
        out = []
        for _ in range(3):
            out.append(await bs._autostart_driver(None, TASK, REQ, None, 5.0, runtime=AIR))
        return out
    res = asyncio.run(go())
    assert [r[1] for r in res[:2]] == ["autostart_failed: runtime_unreachable"] * 2
    reason = res[2][1]
    assert reason.startswith(bs.DEVICE_DEAD)
    r = bs._no_driver_response(reason)
    body = json.loads(r.body)
    assert r.status_code == 503 and body["error"] == "device_dead"
    assert body["device_id"] == AIR and body["device"] == "Owners-MacBook-Air.local"
    assert body["attempts"] == 3 and "device=" in body["msg"]


def test_a_success_resets_the_count(monkeypatch):
    monkeypatch.setattr(bs, "_devices", lambda: _Devs())
    ns = bs._NullSocket()
    for _ in range(2):
        bs._note_unreachable(ns, REQ, AIR)
    bs._note_reachable(REQ, AIR)
    bs._note_unreachable(ns, REQ, AIR)
    assert bs._dead_device_reason(REQ, ns, "runtime_unreachable") == "runtime_unreachable"
    bs._note_unreachable(ns, REQ, AIR)
    bs._note_unreachable(ns, REQ, AIR)
    assert bs._dead_device_reason(REQ, ns, "runtime_unreachable").startswith("device_dead")
    # another person's failures never count against this one
    assert bs._DEVICE_UNREACHABLE.get(("blair@example.com", AIR)) is None


# ------------------------------------------------------------------ RC-1

@pytest.fixture
def creds(monkeypatch, tmp_path):
    d = tmp_path / "creds"
    d.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(d))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "relay-test.db"))
    monkeypatch.setattr(devices, "_grant_bridge_read", lambda p: None)
    devices.upsert_device(AIR, label="Owners-MacBook-Air.local", owner_email=REQ)
    return d


def _air():
    return next(d for d in devices.visible_devices(REQ) if d["device_id"] == AIR)


def _beat(url):
    devices.record_presence(AIR, cdp_url=url, label="Owners-MacBook-Air.local",
                            owner_email=REQ, bridge_running=True)


def test_a_failed_cdp_attempt_over_the_relay_clears_bridge_ready(creds):
    relay = "http://127.0.0.1:41234"
    _beat(relay)
    assert _air()["bridge_ready"] is True
    devices.note_cdp_attempt(AIR, relay, False,
                             "TimeoutError: BrowserType.connect_over_cdp: Timeout 15000ms exceeded")
    _beat(relay)  # the heartbeat keeps coming: it must not paper over it
    d = _air()
    assert d["bridge_ready"] is False
    assert "CDP via relay failed" in d["bridge_error"] and "15000ms" in d["bridge_error"]
    devices.note_cdp_attempt(AIR, relay, True)
    assert _air()["bridge_ready"] is True


def test_a_newer_relay_or_an_old_failure_is_not_held_against_it(creds, monkeypatch):
    _beat("http://127.0.0.1:41234")
    devices.note_cdp_attempt(AIR, "http://127.0.0.1:41234", False, "timeout")
    _beat("http://127.0.0.1:50000")  # the relay was replaced
    assert _air()["bridge_ready"] is True
    _beat("http://127.0.0.1:41234")
    assert _air()["bridge_ready"] is False
    now = time.time()
    monkeypatch.setattr(devices.time, "time", lambda: now + devices.CDP_PROBE_FAIL_SECS + 1)
    _beat("http://127.0.0.1:41234")
    assert _air()["bridge_ready"] is True, "the window passed: try it again"


def test_the_pane_only_records_relay_attempts(monkeypatch):
    seen = []

    class _D:
        def note_cdp_attempt(self, *a):
            seen.append(a)
    monkeypatch.setattr(bs, "_devices", lambda: _D())
    monkeypatch.setattr(bs, "_is_relay_url", lambda u: u.startswith("http://127.0.0.1"))
    bs._note_cdp({"device_id": AIR, "cdp_url": "https://tunnel.example.com"}, False, "x")
    bs._note_cdp({"device_id": AIR, "cdp_url": "http://127.0.0.1:41234"}, False,
                 TimeoutError("Timeout 15000ms exceeded"))
    assert seen == [(AIR, "http://127.0.0.1:41234", False,
                     "TimeoutError: Timeout 15000ms exceeded")]
