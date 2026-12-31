import asyncio
import logging
import time

import pytest

from neo.web import looptiming as lt


class _Rec:
    def __init__(self):
        self.lines = []

    def info(self, fmt, *a):
        self.lines.append(fmt % a)


def _busy(sec):
    end = time.thread_time() + sec
    while time.thread_time() < end:
        pass


def slow_cpu_step():
    _busy(0.06)
    return 7


def quick_step():
    return "ok"


def boom_step():
    raise ValueError("x")


def test_slow_step_logged_with_name_and_counts(monkeypatch):
    monkeypatch.setattr(lt, "CPU_LOG_S", 0.05)
    log = _Rec()

    async def go():
        pt = lt.PassTimer()
        assert await pt.run(slow_cpu_step) == 7
        await pt.run(quick_step)
        pt.note("slow_cpu_step", tasks=3, rows=42)
        pt.report(log)

    asyncio.run(go())
    assert len(log.lines) == 1
    line = log.lines[0]
    assert "slow_cpu_step" in line and "quick_step" not in line
    assert "tasks=3 rows=42" in line and "1/2 steps slow" in line
    assert "cpu=0.1s" in line or "cpu=0.0s" in line or "cpu=" in line


def test_wall_threshold(monkeypatch):
    monkeypatch.setattr(lt, "WALL_LOG_S", 0.05)
    log = _Rec()

    async def go():
        pt = lt.PassTimer()
        await pt.run(time.sleep, 0.08)
        pt.report(log)

    asyncio.run(go())
    assert len(log.lines) == 1 and "sleep" in log.lines[0]


def test_quiet_pass_logs_nothing():
    log = _Rec()

    async def go():
        pt = lt.PassTimer()
        await pt.run(quick_step)
        pt.report(log)

    asyncio.run(go())
    assert log.lines == []


def test_step_exception_propagates_unchanged():
    async def go():
        pt = lt.PassTimer()
        with pytest.raises(ValueError, match="x"):
            await pt.run(boom_step)
        assert len(pt.steps) == 1

    asyncio.run(go())


def test_cancellation_propagates():
    async def go():
        pt = lt.PassTimer()
        t = asyncio.create_task(pt.run(time.sleep, 0.3))
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(go())


def test_timing_failure_never_breaks_step(monkeypatch):
    def bad():
        raise OSError("no clock")

    monkeypatch.setattr(lt.time, "thread_time", bad)

    class BadLog:
        def info(self, *a):
            raise RuntimeError("log down")

    async def go():
        pt = lt.PassTimer()
        assert await pt.run(quick_step) == "ok"
        pt.steps.append(("x", 99.0, 99.0))
        pt.report(BadLog())  # must not raise

    asyncio.run(go())


def test_reconcile_active_reports_rows_read(tmp_path, monkeypatch):
    from neo.web import reconcile as rec

    class S:
        def list_vulcan_messages(self, n):
            return [{"body": "a"}, {"body": "b"}]

    monkeypatch.setattr("neo.channels.slack.slack_api.fetch_thread",
                        lambda c, t: [{"ts": "1.0", "text": "a", "author": "u"}])
    stats = {}
    assert rec.reconcile_task(S(), {"conversation_id": "C", "thread_ts": "1.0",
                                    "task_number": 1}, stats) == 0
    assert stats == {"rows_read": 2}
