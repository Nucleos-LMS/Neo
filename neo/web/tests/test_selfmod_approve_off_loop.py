"""Approving a selfmod must not freeze the web app.

The thread
card's Approve & ship (`approve_from_card`) and the Settings button
(`POST /api/selfmod/promote`) called the synchronous `approve_and_launch`
straight on the event loop. That is a `git fetch` plus two `neo_promote`
subprocess runs (one with a 300s timeout), so every tap froze the whole web
process for 5-6s for every user, and a slow fetch or catch-up merge could
hold the loop past the 120s stall watchdog, which kills neo-web mid-approval.

The fix runs `approve_and_launch` in a worker thread. These tests stub it
with a blocking sleep and prove a concurrent asyncio task keeps ticking
while it runs, for BOTH entry points, and that the response shape is the
same as before.
"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

ADMIN = "admin@example.org"
BRANCH = "selfmod/example-2026-12-17"
SHA = "a" * 40
BLOCK_SECS = 0.5


class _Base:
    def __init__(self):
        self.updates = []

    def update_vulcan_draft(self, task_number, draft_id, **kw):
        self.updates.append((task_number, draft_id, kw))


class _Req:
    """Just enough Request for the two routes."""

    def __init__(self, body=None, base=None):
        self._body = body or {}

        class _State:
            store = base

        class _App:
            state = _State()

        self.app = _App()

    async def json(self):
        return self._body


@pytest.fixture()
def mod(monkeypatch):
    from neo.web.routes import selfmod as m

    calls = []

    def _blocking(branch, want, email, **kw):
        calls.append((branch, want, email))
        time.sleep(BLOCK_SECS)  # stands in for git fetch + the engine runs
        return 200, {"ok": True, "approval_id": 7, "branch": branch, "sha": want}

    monkeypatch.setattr(m, "approve_and_launch", _blocking)
    monkeypatch.setattr(m, "_require_mod_shipper", lambda req: (ADMIN, None))
    monkeypatch.setattr(m, "_require_super_admin", lambda req: (ADMIN, None))
    m._test_calls = calls
    return m


async def _ticks_during(coro_fn) -> tuple[int, object]:
    """Run the route while a ticker counts loop iterations. A loop blocked by
    a synchronous sleep gets ~0 ticks; a free loop gets dozens."""
    ticks = 0
    stop = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    t = asyncio.create_task(ticker())
    await asyncio.sleep(0)  # let the ticker start
    start_ticks = ticks
    try:
        result = await coro_fn()
    finally:
        stop.set()
        await t
    return ticks - start_ticks, result


def test_promote_does_not_block_the_event_loop(mod):
    req = _Req({"branch": BRANCH, "sha": SHA})
    ticks, out = asyncio.run(_ticks_during(lambda: mod.promote(req)))
    assert mod._test_calls == [(BRANCH, SHA, ADMIN)]
    # 0.5s blocked at 10ms per tick: a free loop gets ~50. Blocked: <= 2.
    assert ticks >= 10, f"event loop froze during promote ({ticks} ticks)"
    assert out == {"ok": True, "approval_id": 7, "branch": BRANCH, "sha": SHA}


def test_approve_from_card_does_not_block_the_event_loop(mod):
    base = _Base()
    req = _Req(base=base)
    meta = {"branch": BRANCH, "sha": SHA}
    task = {"task_number": 4262}
    ticks, out = asyncio.run(_ticks_during(
        lambda: mod.approve_from_card(req, task, "selfmod-x", meta)))
    assert mod._test_calls == [(BRANCH, SHA, ADMIN)]
    assert ticks >= 10, f"event loop froze during card approve ({ticks} ticks)"
    assert out == {"ok": True, "approval_id": 7, "branch": BRANCH, "sha": SHA}
    # The card meta is still stamped after the off-loop approval.
    assert base.updates and base.updates[0][0] == 4262


def test_refusal_shape_unchanged(mod, monkeypatch):
    monkeypatch.setattr(mod, "approve_and_launch",
                        lambda b, w, e, **kw: (409, {"error": "refused", "detail": "x"}))
    r1 = asyncio.run(mod.promote(_Req({"branch": BRANCH, "sha": SHA})))
    r2 = asyncio.run(mod.approve_from_card(_Req(base=_Base()), {"task_number": 1},
                                           "d", {"branch": BRANCH, "sha": SHA}))
    for r in (r1, r2):
        assert r.status_code == 409
        assert b'"refused"' in r.body
