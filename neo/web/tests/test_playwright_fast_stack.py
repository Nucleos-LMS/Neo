"""Playwright's per-call stack capture is cheap and says the same thing
(busy-loop burst).

``playwright._impl._connection.Connection.wrap_api_call`` ran
``inspect.stack(0)`` on every API call, ~14 ms of event-loop CPU each, and an
open pane's card scan + screencast acks drove neo-web's loop to 60-100% busy.
``neo.web.playwright_fast_stack.install()`` swaps in a stack walk with no
source lookups. These tests pin: same frames, same apiName, much faster,
fail-open on an unexpected module shape, and that neo-web installs it.
"""
from __future__ import annotations

import ast
import asyncio
import contextvars
import inspect
import sys
import time
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.web import playwright_fast_stack as pfs  # noqa: E402

pw_conn = pytest.importorskip("playwright._impl._connection")
import playwright  # noqa: E402


@pytest.fixture
def restore_conn():
    orig = pw_conn.inspect
    try:
        yield
    finally:
        pw_conn.inspect = orig


# A stand-in for a Playwright impl class (Page.evaluate), compiled with a
# filename INSIDE the playwright package so the real parser treats its frame
# as playwright-internal, exactly like the real Page.evaluate frame.
_FAKE_IMPL_SRC = '''
class Page:
    def __init__(self, conn):
        self._conn = conn
    def evaluate_sync(self, cb):
        return self._conn.wrap_api_call_sync(cb)
    async def evaluate(self, cb):
        return await self._conn.wrap_api_call(cb)
'''
_ns: dict = {}
exec(compile(_FAKE_IMPL_SRC,
             str(Path(playwright.__file__).parent / "_impl" / "_neo_fake_page.py"),
             "exec"), _ns)
FakePage = _ns["Page"]


class FakeConn:
    """Carries just what Connection.wrap_api_call(_sync) touches; the real
    methods run unbound on it."""

    wrap_api_call = pw_conn.Connection.wrap_api_call
    wrap_api_call_sync = pw_conn.Connection.wrap_api_call_sync

    def __init__(self, loop=None):
        self._api_zone = contextvars.ContextVar("zone", default=None)
        self._loop = loop


def _user_code_sync():
    loop = asyncio.new_event_loop()  # sync API: a loop that is not running
    try:
        conn = FakeConn(loop)
        page = FakePage(conn)
        return page.evaluate_sync(lambda: conn._api_zone.get())
    finally:
        loop.close()


def _user_code_async():
    async def run():
        conn = FakeConn(asyncio.get_running_loop())
        page = FakePage(conn)
        return await page.evaluate(lambda: _ret(conn._api_zone.get()))

    async def _ret(v):
        return v

    return asyncio.run(run())


def _deep(n, fn):
    if n <= 0:
        return fn()
    return _deep(n - 1, fn)


# (a) -----------------------------------------------------------------------
def test_fast_stack_matches_inspect_stack():
    def probe():
        real, fast = inspect.stack(0), pfs.fast_stack(0)
        return real, fast

    real, fast = _deep(12, probe)
    assert len(real) == len(fast) > 12
    for r, f in zip(real, fast):
        assert f.frame is r.frame
        assert (f.filename, f.lineno, f.function) == (r.filename, r.lineno, r.function)
        assert f[0] is r[0]
        assert isinstance(f, inspect.FrameInfo)


# (b) -----------------------------------------------------------------------
@pytest.mark.parametrize("runner", [_user_code_sync, _user_code_async])
def test_api_name_and_frames_unchanged_by_patch(restore_conn, runner):
    before = runner()
    assert before["apiName"] in {"Page.evaluate_sync", "Page.evaluate"}
    assert pfs.install() is True
    assert pfs.is_installed(pw_conn)
    assert pw_conn.inspect.stack is pfs.fast_stack
    after = runner()
    assert after["apiName"] == before["apiName"]
    assert after["title"] == before["title"]
    assert len(after["frames"]) == len(before["frames"])
    for a, b in zip(after["frames"], before["frames"]):
        if a["function"] == "test_api_name_and_frames_unchanged_by_patch":
            # this test calls runner() from two different lines
            assert (a["file"], a["function"]) == (b["file"], b["function"])
            continue
        assert a == b
    assert after["frames"], "user frames must still be recorded"
    assert after["frames"][0]["function"] in {"_user_code_sync", "run"}


def test_proxy_delegates_everything_else(restore_conn):
    assert pfs.install() is True
    proxy = pw_conn.inspect
    assert proxy.FrameInfo is inspect.FrameInfo
    assert proxy.getframeinfo is inspect.getframeinfo
    assert proxy.isclass is inspect.isclass


def test_install_is_idempotent(restore_conn):
    assert pfs.install() is True
    first = pw_conn.inspect
    assert pfs.install() is True
    assert pw_conn.inspect is first


# (c) -----------------------------------------------------------------------
def test_patched_stack_is_at_least_10x_faster_at_40_deep(restore_conn):
    assert pfs.install() is True

    def best(fn, reps=5):
        out = float("inf")
        for _ in range(reps):
            t = time.perf_counter()
            _deep(40, fn)
            out = min(out, time.perf_counter() - t)
        return out

    slow = best(lambda: inspect.stack(0))
    fast = best(lambda: pw_conn.inspect.stack(0))
    assert fast * 10 <= slow, f"patched {fast*1e3:.3f} ms vs inspect {slow*1e3:.3f} ms"


# (d) -----------------------------------------------------------------------
def test_fail_open_when_inspect_attr_missing():
    mod = types.ModuleType("fake_conn")
    mod.Connection = pw_conn.Connection
    mod._extract_stack_trace_information_from_stack = (
        pw_conn._extract_stack_trace_information_from_stack)
    assert pfs.install(mod) is False
    assert not hasattr(mod, "inspect")


def test_fail_open_when_shape_differs():
    mod = types.ModuleType("fake_conn")
    mod.inspect = inspect
    mod.Connection = type("Connection", (), {})  # no wrap_api_call
    assert pfs.install(mod) is False
    assert mod.inspect is inspect

    mod2 = types.ModuleType("fake_conn2")
    sentinel = types.ModuleType("not_inspect")
    mod2.inspect = sentinel
    mod2.Connection = pw_conn.Connection
    mod2._extract_stack_trace_information_from_stack = (
        pw_conn._extract_stack_trace_information_from_stack)
    assert pfs.install(mod2) is False
    assert mod2.inspect is sentinel


def test_fail_open_when_playwright_missing(monkeypatch):
    monkeypatch.setattr(pfs, "_TARGET", "neo_no_such_module_xyz._impl._connection")
    assert pfs.install() is False


# neo-web installs it -------------------------------------------------------
def test_create_app_installs_fast_stack():
    src = (ROOT / "neo" / "web" / "app.py").read_text()
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.FunctionDef) and n.name == "create_app")
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == "install"
             and isinstance(n.func.value, ast.Name)
             and n.func.value.id == "playwright_fast_stack"]
    assert calls, "create_app() must call playwright_fast_stack.install()"
