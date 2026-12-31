"""Problem A: _page_by_target must not open a CDP session per open page per call."""
import asyncio
import gc
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))
import neo.web.routes.browser_session as bs  # noqa: E402

SRC = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
assert os.path.realpath(bs.__file__).startswith(SRC), "imported a different neo tree"

RTT = float(os.environ.get("FAKE_RTT", "0"))  # simulated relay round trip (s)


class FakeCDP:
    def __init__(self, ctx, page):
        self.ctx, self.page = ctx, page

    async def send(self, method, params=None):
        self.ctx.calls += 1
        await asyncio.sleep(RTT)
        assert method == "Target.getTargetInfo"
        return {"targetInfo": {"targetId": self.page.tid}}

    async def detach(self):
        self.ctx.calls += 1
        await asyncio.sleep(RTT)


class FakePage:
    def __init__(self, tid):
        self.tid = tid


class FakeCtx:
    def __init__(self, tids):
        self.pages = [FakePage(t) for t in tids]
        self.calls = 0

    async def new_cdp_session(self, page):
        self.calls += 1
        await asyncio.sleep(RTT)
        return FakeCDP(self, page)


def run(c):
    return asyncio.run(c)


def test_second_lookup_costs_no_cdp_round_trips():
    ctx = FakeCtx([f"T{i}" for i in range(8)])
    assert run(bs._page_by_target(ctx, "T7")) is ctx.pages[7]
    first = ctx.calls
    assert first == 8 * 3
    ctx.calls = 0
    assert run(bs._page_by_target(ctx, "T7")) is ctx.pages[7]
    assert run(bs._page_by_target(ctx, "T0")) is ctx.pages[0]
    assert ctx.calls == 0


def test_closed_page_is_never_returned():
    ctx = FakeCtx(["A", "B", "C"])
    assert run(bs._page_by_target(ctx, "B")) is ctx.pages[1]
    gone = ctx.pages.pop(1)  # tab closed: Playwright drops it from context.pages
    assert run(bs._page_by_target(ctx, "B")) is None
    assert gone not in ctx.pages


def test_new_page_with_same_slot_is_looked_up_fresh():
    ctx = FakeCtx(["A", "B"])
    run(bs._page_by_target(ctx, "B"))
    ctx.pages.pop(1)
    ctx.pages.append(FakePage("D"))
    ctx.calls = 0
    assert run(bs._page_by_target(ctx, "D")) is ctx.pages[1]
    assert ctx.calls == 3  # only the unseen page was asked


def test_same_target_id_in_other_context_is_not_confused():
    c1, c2 = FakeCtx(["X"]), FakeCtx(["X"])
    assert run(bs._page_by_target(c1, "X")) is c1.pages[0]
    assert run(bs._page_by_target(c2, "X")) is c2.pages[0]
    assert run(bs._page_by_target(c1, "X")) is not c2.pages[0]


def test_failed_lookup_is_not_cached_and_unknown_id_is_none():
    ctx = FakeCtx(["A"])
    assert run(bs._page_by_target(ctx, "nope")) is None
    assert run(bs._page_by_target(ctx, "")) is None
    assert run(bs._page_by_target(ctx, None)) is None


def test_cache_does_not_keep_pages_alive():
    ctx = FakeCtx(["A"])
    run(bs._page_by_target(ctx, "A"))
    gc.collect()    # pages left by earlier tests must not be counted
    n = len(bs._PAGE_TARGET_IDS)
    ctx.pages.clear()
    gc.collect()
    assert len(bs._PAGE_TARGET_IDS) == n - 1


def test_target_id_of_uses_cache():
    ctx = FakeCtx(["A"])
    assert run(bs._target_id_of(ctx, ctx.pages[0])) == "A"
    ctx.calls = 0
    assert run(bs._target_id_of(ctx, ctx.pages[0])) == "A"
    assert ctx.calls == 0


def test_timing_repeated_lookup_with_relay_rtt():
    global RTT
    RTT = 0.02
    try:
        ctx = FakeCtx([f"T{i}" for i in range(10)])
        t = time.monotonic()
        run(bs._page_by_target(ctx, "T9"))
        cold = time.monotonic() - t
        t = time.monotonic()
        run(bs._page_by_target(ctx, "T9"))
        warm = time.monotonic() - t
        print(f"cold={cold*1000:.0f}ms warm={warm*1000:.0f}ms")
        assert warm < cold / 5
    finally:
        RTT = 0.0
