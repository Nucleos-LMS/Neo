"""Neo starts its own browser and drives it, on any device.

Before this, pane_act / pane_pilot with no pane open answered 404 no_pane:
Neo could only
drive a browser a human had opened first. Pinned here:

1. goto / pilot with nothing open STARTS a headless session (Neo holds the
   wheel) through the normal session path, and the viewer can still open the
   pane and take it over.
2. Only for a task the requester can open: no task / another tenant's task
   never starts a browser (fails closed).
3. A pilot run with NO vault entry never touches the vault, even when the
   model asks for vault_fill three times (the 21:09Z Teams run), and is not
   even offered the vault tools.
4. pane_status reports the control of the session a step will land on, not a
   stale note (status said neo, act said human_driving).

Real Chromium throughout; only the model is faked.
"""
import asyncio
import http.server
import json
import pathlib
import sys
import threading
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from fastapi import WebSocketDisconnect  # noqa: E402

from neo.core import pane_pilot as pp  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S, cancel_leftover_tasks

REQ = "owner@example.com"
OTHER = "intruder@example.com"
PAGES = {
    "/start": b"<html><head><title>Start</title></head><body><h1>Start</h1></body></html>",
    "/next": b"<html><head><title>Next</title></head><body><h1>Welcome</h1></body></html>",
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES, bs._PANE_WHEEL):
        d.clear()
    monkeypatch.delenv("VULCAN_MULTI_USER", raising=False)
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    yield
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES, bs._PANE_WHEEL):
        d.clear()


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = PAGES.get(self.path.split("?")[0], PAGES["/start"])
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


class _Store:
    def __init__(self, tasks):
        self.tasks = tasks          # task_number -> owner email

    def get_task(self, n):
        owner = self.tasks.get(int(n))
        return {"task_number": int(n), "owner_email": owner} if owner else None

    def task_shared_with(self, n, email):
        return False


def _app(tasks):
    return types.SimpleNamespace(state=types.SimpleNamespace(store=_Store(tasks)))


class _Req:
    def __init__(self, who, body=None, app=None):
        self.session = {"user": {"email": who}}
        self._body = body or {}
        self.app = app

    async def json(self):
        return dict(self._body)


class _WS:
    """The human's pane socket."""

    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.app = None
        self.ready = asyncio.Event()

    async def send_text(self, text):
        m = json.loads(text)
        if m.get("t") != "frame":
            self.sent.append(m)
        if m.get("t") == "ready":
            self.ready.set()

    async def receive_text(self):
        item = await self.q.get()
        if item is None:
            raise WebSocketDisconnect(code=1001)
        return json.dumps(item)

    async def close(self):
        self.q.put_nowait(None)


async def _act(task, who, body, app):
    r = await bs.browser_pane_act(_Req(who, body, app), task)
    return r.status_code, json.loads(r.body)


async def _status(task, who, app=None):
    r = await bs.browser_pane_status(_Req(who, None, app), task)
    return json.loads(r.body)


async def _settle_headless():
    for t in list(bs._HEADLESS_TASKS):
        try:
            await asyncio.wait_for(t, 30)
        except Exception:  # noqa: BLE001
            pass


async def _teardown(task):
    """Close the pane and anything still running, so a failed assert shows
    up as a failure instead of asyncio.run waiting on a live session."""
    try:
        await bs.close_pane(task, REQ)
    except Exception:  # noqa: BLE001
        pass
    await cancel_leftover_tasks(10)


def _run(coro_fn, task):
    async def wrapped():
        try:
            await coro_fn()
        finally:
            await _teardown(task)
    asyncio.run(wrapped())


def _skip_if_no_chromium(code, out):
    if code == 503 and "autostart_failed" in str(out.get("error")):
        pytest.skip(f"chromium unavailable: {out}")


# --- 1. goto with nothing open starts Neo's own browser ----------------------

def test_goto_with_no_pane_starts_a_browser_neo_drives_and_the_human_can_take_over(site):
    pytest.importorskip("playwright.async_api")
    task = 4044
    app = _app({task: REQ})

    async def go():
        assert bs._pane_driver(task, REQ, None) is None
        code, out = await _act(task, REQ, {"action": "goto", "url": site + "/start"}, app)
        _skip_if_no_chromium(code, out)
        assert code == 200 and out["title"] == "Start", out
        drv = bs._pane_driver(task, REQ, None)
        assert drv is not None and drv["ws"].headless is True
        # Neo holds the wheel: no "Let Neo drive" tap needed, and status says so.
        st = await _status(task, REQ, app)
        assert st["control"] == "neo" and st["drivable"] is True, st
        code, out = await _act(task, REQ, {"action": "goto", "url": site + "/next"}, app)
        assert code == 200 and out["title"] == "Next", out

        # The viewer opens the pane: same page, and Neo KEEPS the wheel it
        # held (a reopen must not say "You're driving" untapped).
        ws = _WS()
        run = asyncio.create_task(bs._run_session(ws, bs.WEB_PLATFORM, None, task,
                                                  requester=REQ, start_url=site + "/start"))
        await asyncio.wait_for(ws.ready.wait(), 60)
        for _ in range(200):  # the driver registers just after "ready"
            if (bs._PANE_SESSIONS.get((task, bs.WEB_PLATFORM)) or {}).get("ws") is ws:
                break
            await asyncio.sleep(0.05)
        await _settle_headless()
        ready = next(m for m in ws.sent if m.get("t") == "ready")
        assert ready["url"] == site + "/next" and ready["control"] == "neo", ready
        code, out = await _act(task, REQ, {"action": "read"}, app)
        assert code == 200, out
        # The human takes over only by tapping.
        ws.q.put_nowait({"t": "control", "who": "you"})
        for _ in range(200):
            if (bs._PANES.get(task) or {}).get("control") == "you":
                break
            await asyncio.sleep(0.05)
        code, out = await _act(task, REQ, {"action": "read"}, app)
        assert code == 409 and out["error"] == "human_driving"
        # ...and status agrees with act (BUG 3).
        assert (await _status(task, REQ, app))["control"] == "you"
        ws.q.put_nowait(None)
        await asyncio.wait_for(run, 30)
        assert await bs.close_pane(task, REQ) is True
    _run(go, task)


def test_a_read_alone_never_starts_a_browser(site):
    """Only goto / new_tab / pilot open one: a bare read on nothing stays 404."""
    task = 4045
    app = _app({task: REQ})

    async def go():
        code, out = await _act(task, REQ, {"action": "read"}, app)
        assert code == 404 and out["error"] == "no_pane"
        assert bs._pane_driver(task, REQ, None) is None
    asyncio.run(go())


# --- 2. the task-access gate ------------------------------------------------

def test_no_task_or_someone_elses_task_never_starts_a_browser(monkeypatch, site):
    started = []
    real = bs._autostart_driver

    async def spy(*a, **k):
        started.append(a)
        return await real(*a, **k)
    monkeypatch.setattr(bs, "_autostart_driver", spy)
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")

    async def go():
        # No such task.
        code, out = await _act(4100, REQ, {"action": "goto", "url": site}, _app({}))
        assert code == 404 and out["error"] == "no_pane"
        # Another tenant's task.
        code, out = await _act(4101, OTHER, {"action": "goto", "url": site},
                               _app({4101: REQ}))
        assert code == 404 and out["error"] == "no_pane"
        # No app on the request at all (fails closed).
        code, out = await _act(4102, REQ, {"action": "goto", "url": site}, None)
        assert code == 404 and out["error"] == "no_pane"
        r = await bs.browser_pane_pilot(_Req(OTHER, {"goal": "Sign in"}, _app({4101: REQ})), 4101)
        assert r.status_code == 404
        assert started == []

    async def all_closed():
        try:
            await go()
        finally:
            for n in (4100, 4102):
                await _teardown(n)
            try:
                await bs.close_pane(4101, OTHER)
            except Exception:  # noqa: BLE001
                pass
    asyncio.run(all_closed())


def test_may_autostart_is_owner_or_shared_only(monkeypatch):
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    app = _app({7: REQ})
    assert bs._may_autostart(_Req(REQ, None, app), 7) is True
    assert bs._may_autostart(_Req(OTHER, None, app), 7) is False
    assert bs._may_autostart(_Req(REQ, None, app), 8) is False
    assert bs._may_autostart(_Req(REQ, None, None), 7) is False


# --- 1b. the pilot route starts one too ---------------------------------------

def test_pilot_with_no_pane_starts_a_browser_and_drives_it(monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    task = 4046
    app = _app({task: REQ})
    seen = []

    async def fake_llm(system, user):
        seen.append(user)
        return "done", {"summary": "Landed"}

    async def fake_judge(system, user):
        return {"verdict": "ok", "reason": "fine"}
    monkeypatch.setattr(pp, "_anthropic_llm", fake_llm)
    monkeypatch.setattr(pp, "_anthropic_judge", fake_judge)

    async def go():
        r = await bs.browser_pane_pilot(
            _Req(REQ, {"goal": "Open the start page", "url": site + "/start"}, app), task)
        out = json.loads(r.body)
        _skip_if_no_chromium(r.status_code, out)
        assert r.status_code == 200, out
        assert out.get("final_url", "").startswith(site + "/start"), out
        drv = bs._pane_driver(task, REQ, None)
        assert drv is not None and drv["ws"].headless is True
        assert await bs.close_pane(task, REQ) is True
    _run(go, task)


# --- 3. no vault entry -> the vault is never touched -------------------------

def test_no_vault_entry_means_no_vault_tools_offered():
    names = {t["name"] for t in pp.tools_for(False)}
    assert "vault_fill" not in names and "vault_otp" not in names
    names = {t["name"] for t in pp.tools_for(True)}
    assert {"vault_fill", "vault_otp"} <= names


def test_a_model_asking_for_vault_fill_without_an_entry_is_refused():
    """The 21:09Z Teams run: entry=-, the model picked vault_fill 3 times.
    Even with a vault callback wired (worst case), nothing is filled."""
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    calls = []
    asked = []

    async def vault_cb(kind, field):
        calls.append((kind, field))
        return {"ok": True}

    async def llm(system, user):
        asked.append(user)
        return "vault_fill", {"field": "both"}

    async def judge(system, user):
        return {"verdict": "ok", "reason": "fine"}

    async def go():
        async with async_playwright() as p:
            try:
                b = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            page = await b.new_page()
            await page.set_content("<html><head><title>Teams</title></head><body>"
                                   "<h1>Pick an account</h1></body></html>")
            res = await pp.drive(pp.PaneHandle(get_page=lambda: page, vault=vault_cb),
                                 "Open Teams", vault_entry=False, deadline_s=30,
                                 llm=llm, judge=judge)
            await b.close()
            return res
    res = asyncio.run(go())
    assert calls == [], calls
    assert res["ok"] is False and res["needs_human"], res
    steps = json.dumps(res["steps"])
    assert "refused:vault_fill" in steps
    assert steps.count("refused:vault_fill") == 2      # stops on the second ask
    assert "VAULT ENTRY SELECTED: no" in asked[0]


# --- 4. status reports the session a step lands on ---------------------------

def test_status_control_is_the_live_sessions_not_a_stale_note(site):
    pytest.importorskip("playwright.async_api")
    task = 4047

    async def go():
        ws = _WS()
        run = asyncio.create_task(bs._run_session(ws, bs.WEB_PLATFORM, None, task,
                                                  requester=REQ, start_url=site + "/start"))
        try:
            await asyncio.wait_for(ws.ready.wait(), READY_WAIT_S)
        except asyncio.TimeoutError:
            run.cancel()
            pytest.skip("chromium unavailable")
        for _ in range(200):
            if bs._pane_driver(task, REQ, None) is not None:
                break
            await asyncio.sleep(0.05)
        # A stale note claims Neo has the wheel (the BUG 3 shape).
        for k, note in list(bs._PANES.items()):
            if isinstance(note, dict):
                note["control"] = "neo"
        st = await _status(task, REQ)
        code, out = await _act(task, REQ, {"action": "read"}, None)
        assert code == 409 and out["error"] == "human_driving"
        assert st["control"] == "you", st
        ws.q.put_nowait(None)
        await asyncio.wait_for(run, 30)
        await bs.close_pane(task, REQ)
    _run(go, task)
