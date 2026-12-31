"""Per-step wall + thread-CPU timing for the 90s reconcile loop (diagnostic).

Logs one compact line per pass, only when a step used >=1s CPU or >=5s wall.
Names and numbers only: never task titles, bodies, people or ids."""
from __future__ import annotations

import asyncio
import time

CPU_LOG_S = 1.0
WALL_LOG_S = 5.0


class PassTimer:
    def __init__(self) -> None:
        self.steps: list[tuple[str, float, float]] = []  # name, wall, cpu
        self.counts: dict[str, dict] = {}

    async def run(self, fn, *args, **kw):
        """Same as ``asyncio.to_thread(fn, ...)``, plus timing. Exceptions and
        cancellation propagate unchanged; timing never raises."""
        box: list[float] = []

        def _call():
            try:
                c0 = time.thread_time()
            except Exception:  # noqa: BLE001
                return fn(*args, **kw)
            try:
                return fn(*args, **kw)
            finally:
                try:
                    box.append(time.thread_time() - c0)
                except Exception:  # noqa: BLE001
                    pass

        w0 = time.monotonic()
        try:
            return await asyncio.to_thread(_call)
        finally:
            try:
                name = getattr(fn, "__name__", None) or "step"
                self.steps.append((name, time.monotonic() - w0, box[0] if box else 0.0))
            except Exception:  # noqa: BLE001
                pass

    def note(self, name: str, **counts: int) -> None:
        self.counts[name] = counts

    def report(self, log) -> None:
        try:
            slow = [s for s in self.steps if s[2] >= CPU_LOG_S or s[1] >= WALL_LOG_S]
            if not slow:
                return
            slow.sort(key=lambda s: (s[2], s[1]), reverse=True)
            parts = []
            for name, wall, cpu in slow[:5]:
                p = f"{name} wall={wall:.1f}s cpu={cpu:.1f}s"
                c = self.counts.get(name)
                if c:
                    p += " " + " ".join(f"{k}={v}" for k, v in c.items())
                parts.append(p)
            log.info("loop-timing: %d/%d steps slow: %s",
                     len(slow), len(self.steps), "; ".join(parts))
        except Exception:  # noqa: BLE001
            pass
