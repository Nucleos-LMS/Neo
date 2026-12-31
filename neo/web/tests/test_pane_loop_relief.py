"""The server browser pane's Playwright traffic runs on the web
app's event loop (a prod stall). Two reliefs, each pinned:

F1b  the per-response re-binding check (``resp.server_addr()``) runs once per
     host per 60s once that host's socket address was found GLOBAL; an
     internal answer is never cached and blanks the page every time.
F2   ``pane_pilot._settle`` polls the TOP frame only, at >= 0.5s, and takes
     the all-frame snapshot once, after the page has settled.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from neo.core import pane_pilot as pp  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402


# --------------------------------------------------------------------- F1b

class _Ctx:
    def __init__(self):
        self.events = {}

    async def route(self, pattern, h):
        pass

    async def route_web_socket(self, pattern, h):
        pass

    def on(self, ev, h):
        self.events[ev] = h


class _Page:
    def __init__(self):
        self.gotos = []

    def is_closed(self):
        return False

    async def goto(self, url):
        self.gotos.append(url)


class _Frame:
    def __init__(self, page):
        self.page = page


class _Resp:
    calls = 0

    def __init__(self, url, ip, page):
        self.url, self._ip, self.frame = url, ip, _Frame(page)

    async def server_addr(self):
        _Resp.calls += 1
        return {"ipAddress": self._ip, "port": 443}


def _fire(ctx, resps):
    async def go():
        for r in resps:
            ctx.events["response"](r)
            for _ in range(20):  # let the scheduled _check (incl. to_thread) finish
                await asyncio.sleep(0.005)
    asyncio.run(go())


def _armed(monkeypatch, clock):
    monkeypatch.setenv("NEO_PANE_INTERNAL_HOSTS", "")
    monkeypatch.setattr(bs, "_addr_clock", lambda: clock[0])
    ctx = _Ctx()
    asyncio.run(bs._arm_egress_guard(ctx, resolve=bs._host_is_internal))
    _Resp.calls = 0
    return ctx


def test_global_host_checks_server_addr_once_per_60s(monkeypatch):
    clock = [1000.0]
    ctx = _armed(monkeypatch, clock)
    page = _Page()
    _fire(ctx, [_Resp(f"https://cloud.example.com/api/{i}", "93.184.216.34", page) for i in range(25)])
    assert _Resp.calls == 1, "a global host is re-checked at most once per 60s"
    clock[0] += 59
    _fire(ctx, [_Resp("https://cloud.example.com/x", "93.184.216.34", page)])
    assert _Resp.calls == 1
    clock[0] += 2  # past the 60s window: checked again
    _fire(ctx, [_Resp("https://cloud.example.com/y", "93.184.216.34", page)])
    assert _Resp.calls == 2
    # A different host is its own entry.
    _fire(ctx, [_Resp("https://other.example.org/", "93.184.216.34", page)])
    assert _Resp.calls == 3 and page.gotos == []


def test_internal_server_addr_blanks_every_time_and_is_never_cached(monkeypatch):
    clock = [1000.0]
    for ip in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "::1"):
        ctx = _armed(monkeypatch, clock)
        page = _Page()
        _fire(ctx, [_Resp(f"https://rebind.example.com/{i}", ip, page) for i in range(5)])
        assert _Resp.calls == 5, ip
        assert page.gotos == ["about:blank"] * 5, ip


def test_host_that_rebinds_to_internal_after_window_is_blocked(monkeypatch):
    clock = [1000.0]
    ctx = _armed(monkeypatch, clock)
    page = _Page()
    _fire(ctx, [_Resp("https://flip.example.com/", "93.184.216.34", page)])
    assert page.gotos == []
    clock[0] += 61
    _fire(ctx, [_Resp("https://flip.example.com/", "127.0.0.1", page)])
    _fire(ctx, [_Resp("https://flip.example.com/", "127.0.0.1", page)])
    # The internal verdict dropped the OK entry: the second one is checked too.
    assert page.gotos == ["about:blank", "about:blank"] and _Resp.calls == 3


def test_addr_ok_map_is_bounded(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(bs, "_ADDR_OK_MAX", 4)
    ctx = _armed(monkeypatch, clock)
    page = _Page()
    _fire(ctx, [_Resp(f"https://h{i}.example.com/", "93.184.216.34", page) for i in range(10)])
    _Resp.calls = 0
    _fire(ctx, [_Resp("https://h0.example.com/", "93.184.216.34", page)])  # evicted
    _fire(ctx, [_Resp("https://h9.example.com/", "93.184.216.34", page)])  # still held
    assert _Resp.calls == 1


# ---------------------------------------------------------------------- F2

class _PFrame:
    def __init__(self, name, page):
        self.name, self.page = name, page

    async def evaluate(self, js, i):
        self.page.evals.append(self.name)
        if self.name == "main":
            moved = self.page.main_polls() > self.page.move_after
            return {"url": "https://x.test/2" if moved else "https://x.test/1", "title": "",
                    "text": "", "inputs": [], "buttons": [], "errors": []}
        return {"url": "about:blank", "text": "iframe", "inputs": [
            {"ref": f"f{i}:1", "kind": "password", "readonly": False}], "buttons": [], "errors": []}


class _PPage:
    def __init__(self, move_after):
        self.evals, self.move_after = [], move_after
        self.main_frame = _PFrame("main", self)
        self.frames = [self.main_frame, _PFrame("child", self)]
        self.url = "https://x.test/1"

    def main_polls(self):
        return self.evals.count("main")


def _run_settle(monkeypatch, move_after, timeout=12.0):
    sleeps = []
    real_sleep = asyncio.sleep

    async def fake_sleep(d, *a, **k):
        sleeps.append(d)
        await real_sleep(0)
    monkeypatch.setattr(pp.asyncio, "sleep", fake_sleep)
    page = _PPage(move_after)

    async def go():
        before = await pp.snapshot(page)
        page.evals.clear()
        run = pp._Run(goal="t", t0=0, deadline=pp.time.monotonic() + 60)
        return await pp._settle(lambda: page, before, run, timeout=timeout)
    s = asyncio.run(go())
    return page, s, sleeps


def test_settle_polls_main_frame_only_at_half_second(monkeypatch):
    page, s, sleeps = _run_settle(monkeypatch, move_after=4)
    # Waiting: only the main frame was read, until the page moved.
    first_child = page.evals.index("child")
    assert first_child >= 4 and set(page.evals[:first_child]) == {"main"}
    poll_sleeps = [d for d in sleeps if d not in (0.15, 0.4)]
    assert poll_sleeps and min(poll_sleeps) >= 0.5
    # Settled: the returned snapshot covers every frame (the iframe's field).
    assert s["url"] == "https://x.test/2"
    assert any(i["ref"].startswith("f1:") for i in s["inputs"])


def test_settle_timeout_still_returns_an_all_frame_snapshot(monkeypatch):
    page, s, _ = _run_settle(monkeypatch, move_after=10 ** 9, timeout=0.5)
    assert s["url"] == "https://x.test/1"
    assert any(i["ref"].startswith("f1:") for i in s["inputs"]), "final snapshot spans all frames"


def test_iframe_inputs_in_before_do_not_count_as_a_change(monkeypatch):
    """The main-only poll compares against the MAIN frame's signature of
    ``before`` -- otherwise an iframe field would read as 'settled' at once."""
    page, s, _ = _run_settle(monkeypatch, move_after=3)
    assert page.main_polls() >= 4
