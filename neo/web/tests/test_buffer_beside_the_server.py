"""Scheduling in Buffer: beside the server, and never forgetting the later post.

Buffer is a stand-in; nothing leaves the test.
"""
from __future__ import annotations

import asyncio
import threading

from neo.web.tests.test_grants_borrow import ALEX, app  # noqa: F401 - fixture
from neo.web.tests.test_only_what_was_approved import _meta, queue  # noqa: F401 - fixture
from neo.web.tests.test_shared_publishing_asks import _schedule, out  # noqa: F401 - fixture


def test_a_slow_buffer_does_not_hold_up_everybody_else(app, queue, monkeypatch):  # noqa: F811
    """Neither the new post nor taking the old one back runs on the server's own loop."""
    from neo.domain import buffer
    n, order, _fail = queue
    where = {}

    def noting(name, real):
        def call(self, *a, **k):
            try:
                asyncio.get_running_loop()
                where[name] = "on the loop"
            except RuntimeError:
                where[name] = "beside it"
            return real(self, *a, **k)
        return call
    for name in ("publish", "delete_post"):
        monkeypatch.setattr(buffer.BufferClient, name, noting(name, getattr(buffer.BufferClient, name)))
    assert _schedule(app, n, ALEX).status_code == 200
    assert order == ["gone p1", "new"]
    assert where == {"publish": "beside it", "delete_post": "beside it"}


def test_the_server_answers_while_buffer_is_asked(app, queue, monkeypatch):  # noqa: F811
    """The same thing as a person meets it: another page opens meanwhile."""
    import httpx

    from neo.domain import buffer
    n, _order, _fail = queue
    asked, go_on = threading.Event(), threading.Event()
    real = buffer.BufferClient.publish

    def slow(self, *a, **k):
        asked.set()
        assert go_on.wait(20), "the server did not answer anybody while Buffer was asked"
        return real(self, *a, **k)
    monkeypatch.setattr(buffer.BufferClient, "publish", slow)
    from neo.web.tests.test_grants_borrow import _as
    signed_in = _as(app, ALEX)

    async def both():
        import time
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=str(signed_in.base_url),
                                     cookies=dict(signed_in.cookies), headers=signed_in.headers) as c:
            first = asyncio.create_task(c.post(f"/api/tasks/{n}/drafts/c1/schedule",
                                               json={"send_at": int(time.time()) + 3600}))
            while not asked.is_set() and not first.done():
                await asyncio.sleep(.01)
            other = await c.get(f"/api/tasks/{n}")
            waiting = not first.done()
            go_on.set()
            return other, waiting, await first
    other, waiting, first = asyncio.run(both())
    assert other.status_code == 200 and waiting and first.status_code == 200, first.text


def test_a_half_failed_move_keeps_the_later_time(app, queue):  # noqa: F811
    """The old post still waits. The card must keep it and its time, and plan no second one."""
    n, order, fail = queue
    fail.add("old")
    assert _schedule(app, n, ALEX).status_code >= 400
    m = _meta(app.state.t_base, n, "c1")
    assert m["buffer_post_ids"] == ["p1"] and m["buffer_due_at"].startswith("2999") and order == []


def test_a_half_failed_move_to_a_later_time_keeps_the_time_of_the_post_that_waits(app, queue):  # noqa: F811
    n, order, fail = queue
    fail.add("old")
    assert _schedule(app, n, ALEX, at=32535216000 + 86400 * 400).status_code >= 400     # in 3002
    m = _meta(app.state.t_base, n, "c1")
    assert m["buffer_due_at"].startswith("2999") and m["buffer_post_ids"] == ["p1"] and order == []
