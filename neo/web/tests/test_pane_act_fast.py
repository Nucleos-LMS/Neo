"""Pane acts over a desktop relay took 2.5-4.9s.

Three small fixes, pinned here:
  F1  while a step holds act_lock in a pane NOBODY is watching, the screencast
      frame ack is held (bounded, ends when the lock frees), so frame bursts
      stop crowding the step's CDP round trips. A watched pane, or any pane
      with no step in flight, acks immediately exactly as before.
  F2  an act over 1s logs ONE info line with its legs (gate, control, lock,
      step, screenshot, title, after) and never a selector, text or value.
  F3  the post-act title read is time-bounded and falls back to the last
      known title; steps that cannot change the title skip the round trip.
"""
import ast
import asyncio
import json
import logging
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web.routes import browser_session as bs  # noqa: E402

SRC = pathlib.Path(bs.__file__).read_text()


def _fn(name):
    tree = ast.parse(SRC)
    return next(n for n in ast.walk(tree)
                if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == name)


# ---- F1 ------------------------------------------------------------------

@pytest.mark.parametrize("headless,viewer_left,locked,held", [
    (True, None, True, True),        # job-driven headless pane, step running
    (False, 123.0, True, True),      # viewer closed, step running
    (False, None, True, False),      # a human is watching: never held
    (False, None, False, False),     # normal viewing, no step: as today
    (True, None, False, False),      # headless, idle: as today
    (False, 123.0, False, False),
])
def test_frame_ack_held_only_while_a_step_runs_and_nobody_watches(
        headless, viewer_left, locked, held):
    d = bs._frame_ack_delay(headless, viewer_left, locked)
    if held:
        assert 0.5 <= d <= 1.0
    else:
        assert d == 0.0


def test_hold_is_bounded_and_ends_when_the_lock_frees():
    async def go():
        lock = asyncio.Lock()
        t = time.monotonic()
        await bs._hold_frame_ack(0.75, lock.locked)          # not locked: no wait
        assert time.monotonic() - t < 0.05
        await lock.acquire()
        t = time.monotonic()
        await bs._hold_frame_ack(0.3, lock.locked)           # locked: bounded
        assert 0.25 <= time.monotonic() - t < 0.6
        asyncio.get_running_loop().call_later(0.1, lock.release)
        t = time.monotonic()
        await bs._hold_frame_ack(5.0, lock.locked)           # freed: early out
        assert time.monotonic() - t < 0.5
        assert len(asyncio.all_tasks()) == 1                 # nothing spawned
    asyncio.run(go())


def test_pump_frames_holds_the_ack_through_the_gate():
    fn = _fn("pump_frames")
    src = ast.unparse(fn)
    assert "_frame_ack_delay(headless, holder.get('viewer_left'), act_lock.locked())" in src
    assert "await _hold_frame_ack(hold, act_lock.locked)" in src
    assert src.index("_hold_frame_ack") < src.index("Page.screencastFrameAck")
    assert "create_task" not in src


# ---- F2 ------------------------------------------------------------------

class _Req:
    app = None

    def __init__(self, body):
        self._b = body
        self.headers = {}
        self.cookies = {}

    async def json(self):
        return dict(self._b)


SECRET = "hunter2-SECRET-typed"
SELECTOR = "#password-field-xyz"


def _wire(monkeypatch, act):
    monkeypatch.setattr(bs, "_session_email", lambda r: "req@example.com")
    monkeypatch.setattr(bs, "_device_arg", lambda who, d: (None, None))

    async def ensure(*a, **k):
        return {"act": act}, None
    monkeypatch.setattr(bs, "_ensure_driver", ensure)
    monkeypatch.setattr(bs, "_may_autostart", lambda *a: False)
    monkeypatch.setattr(bs, "_job_tab_gate", lambda *a, **k: None)
    monkeypatch.setattr(bs, "_drv_dead", lambda d: False)
    monkeypatch.setattr(bs._bglue, "step_gate", lambda *a, **k: None)
    monkeypatch.setattr(bs._bglue, "step_after", lambda *a, **k: None)


def test_slow_act_logs_its_legs_without_typed_values(monkeypatch, caplog):
    async def act(body):
        t = time.monotonic()
        await asyncio.sleep(0.12)
        t = bs._leg("step", t)
        await asyncio.sleep(0.03)
        bs._leg("title", t)
        return 200, {"ok": True, "url": "https://x.test/", "title": "X"}
    _wire(monkeypatch, act)
    monkeypatch.setattr(bs, "_SLOW_ACT_S", 0.1)
    caplog.set_level(logging.INFO, logger=bs.log.name)
    body = {"action": "type", "selector": SELECTOR, "text": SECRET}
    r = asyncio.run(bs.browser_pane_act(_Req(body), 4262))
    assert r.status_code == 200 and json.loads(r.body)["title"] == "X"
    lines = [m.getMessage() for m in caplog.records if "slow act" in m.getMessage()]
    assert len(lines) == 1, lines
    line = lines[0]
    assert "kind=type" in line and "task=4262" in line
    for leg in ("gate", "control", "lock", "step", "screenshot", "title", "after"):
        assert f" {leg}=" in line
    step_ms = int(line.split(" step=")[1].split("ms")[0])
    assert step_ms >= 100
    assert SECRET not in line and SELECTOR not in line and "password" not in line
    assert bs._ACT_LEGS.get() is None   # the context var is reset


def test_fast_act_logs_nothing_and_unknown_kinds_are_not_echoed(monkeypatch, caplog):
    async def act(body):
        return 200, {"ok": True}
    _wire(monkeypatch, act)
    caplog.set_level(logging.INFO, logger=bs.log.name)
    asyncio.run(bs.browser_pane_act(_Req({"action": "click", "text": SECRET}), 1))
    assert not [m for m in caplog.records if "slow act" in m.getMessage()]
    assert bs._log_slow_act(1, SECRET, {}, 2.0)
    assert SECRET not in caplog.records[-1].getMessage()
    assert "kind=other" in caplog.records[-1].getMessage()


def test_pane_closure_records_every_leg():
    src = SRC
    for leg in ("control", "lock", "step", "screenshot", "title"):
        assert f'_leg("{leg}"' in src, leg
    impl = ast.unparse(_fn("_browser_pane_act_impl"))
    assert "_leg('gate'" in impl and "_leg('after'" in impl


# ---- F3 ------------------------------------------------------------------

class _Page:
    def __init__(self, delay, title="Live"):
        self.delay, self._t, self.calls = delay, title, 0

    async def title(self):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return self._t


def test_title_read_is_time_bounded_and_falls_back():
    async def go():
        slow = _Page(5.0)
        t = time.monotonic()
        assert await bs._bounded_title(slow, "click", "Cached") == "Cached"
        assert time.monotonic() - t < 1.0
        assert await bs._bounded_title(_Page(5.0), "click", None) is None
        assert await bs._bounded_title(_Page(0), "click", "Cached") == "Live"
        steady = _Page(0)
        assert await bs._bounded_title(steady, "scroll", "Cached") == "Cached"
        assert steady.calls == 0
        assert await bs._bounded_title(steady, "screenshot", None) == "Live"
    asyncio.run(go())


def test_pane_step_reads_the_title_through_the_bound():
    src = ast.unparse(_fn("_pane_step"))
    assert "await p.title()" not in src
    assert "_bounded_title(p, kind" in src


# ---- F2 round 2: the line accounts for the whole total -------------------

def _legs_of(line):
    out = {}
    for tok in line.split():
        if "=" in tok and tok.endswith("ms") and not tok.startswith("total="):
            n, v = tok.split("=", 1)
            out[n] = int(v[:-2])
    return out


def _slow_lines(caplog):
    return [m.getMessage() for m in caplog.records if "slow act" in m.getMessage()]


def test_kind_label_names_only_bare_identifiers():
    assert bs._act_kind_label("goto") == "goto"
    assert bs._act_kind_label("new_tab") == "other:new_tab"
    assert bs._act_kind_label("switch") == "other:switch"
    for bad in (SECRET, SELECTOR, "New_Tab", "a" * 25, "x y", "", None, 3):
        assert bs._act_kind_label(bad) == "other", bad


def test_remainder_is_total_minus_disjoint_legs(caplog):
    caplog.set_level(logging.INFO, logger=bs.log.name)
    legs = {"step": 100.0, "screenshot": 60.0, "gate": 10.0, "driver": 200.0,
            "tab": 30.0, "detach": 40.0, "notice": 5.0, "pre": 15.0, "_kind": "click"}
    assert bs._log_slow_act(7, "click", legs, 1.0)
    got = _legs_of(_slow_lines(caplog)[-1])
    for n in bs._ACT_LEG_NAMES:
        assert n in got, n
    # screenshot is inside step: subtracted once, not twice.
    assert got["other"] == 1000 - (100 + 10 + 200 + 30 + 40 + 5 + 15)
    assert sum(v for n, v in got.items() if n not in bs._NESTED_LEGS) in range(998, 1001)


def test_slow_driver_and_pre_are_measured_and_other_is_small(monkeypatch, caplog):
    async def act(body):
        return 200, {"ok": True, "url": "https://x.test/"}
    _wire(monkeypatch, act)

    async def slow_ensure(*a, **k):
        await asyncio.sleep(0.15)
        return {"act": act}, None
    monkeypatch.setattr(bs, "_ensure_driver", slow_ensure)

    def slow_gate_tab(*a, **k):
        time.sleep(0.06)   # unmeasured pre-gate work lands in "pre"
        return None
    monkeypatch.setattr(bs, "_job_tab_gate", slow_gate_tab)
    monkeypatch.setattr(bs, "_SLOW_ACT_S", 0.1)
    caplog.set_level(logging.INFO, logger=bs.log.name)
    r = asyncio.run(bs.browser_pane_act(_Req({"action": "goto", "url": "https://x.test/"}), 9))
    assert r.status_code == 200
    line = _slow_lines(caplog)[-1]
    got = _legs_of(line)
    assert got["driver"] >= 140
    assert got["pre"] >= 50
    assert got["other"] < 30, line   # everything is accounted for


def test_early_return_kinds_are_named_and_timed(monkeypatch, caplog):
    async def act(body):
        return 200, {"ok": True}

    async def new_tab(url, cur):
        await asyncio.sleep(0.15)
        return 200, {"ok": True, "tab": "T1"}
    _wire(monkeypatch, act)

    async def ensure(*a, **k):
        return {"act": act, "new_tab": new_tab}, None
    monkeypatch.setattr(bs, "_ensure_driver", ensure)
    monkeypatch.setattr(bs, "_claim_new_tab", lambda *a, **k: None)
    monkeypatch.setattr(bs, "_SLOW_ACT_S", 0.1)
    caplog.set_level(logging.INFO, logger=bs.log.name)
    r = asyncio.run(bs.browser_pane_act(_Req({"action": "new_tab"}), 9))
    assert r.status_code == 200
    line = _slow_lines(caplog)[-1]
    assert "kind=other:new_tab" in line
    got = _legs_of(line)
    assert got["step"] >= 140
    assert got["other"] < 30, line


def test_pane_closure_times_tab_detach_notice_and_redo():
    for leg in ("tab", "detach", "notice"):
        assert f'_leg("{leg}"' in SRC, leg
    impl = ast.unparse(_fn("_browser_pane_act_impl"))
    assert "_leg('redo'" in impl and "_leg('body'" in impl
    assert "_leg_pre()" in impl
    assert impl.index("_leg_pre()") < impl.index("step_gate")
    locked = ast.unparse(_fn("_pane_act_locked"))
    assert locked.index("_leg('tab'") < locked.index("_pane_step(")
    assert locked.index("bg_cdp.detach()") < locked.index("_leg('detach'")
