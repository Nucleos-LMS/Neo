"""How long a pane test waits for its browser before it says it cannot run.

The pane tests start a real session and skip when it never becomes ready. Where
no Playwright Chromium is installed (a fresh checkout, GitHub's runners) each
one used to wait the full minute to reach that same skip, and together they
used up a large part of the job's time limit. With any Chromium present the
wait stays a minute, so a slow start on a busy machine is not taken for a
missing browser.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path


def ready_wait_s(executable: str | None) -> float:
    """60 seconds unless Playwright's folder holds no Chromium of any kind.

    The folder is searched, not only ``executable`` itself: a machine with just
    the headless build can run these tests too.
    """
    if not executable:
        return 60.0
    exe = Path(executable)
    if exe.exists():
        return 60.0
    # <browsers>/chromium-1234/chrome-linux/chrome, and deeper on a Mac
    build = next((p for p in exe.parents if p.name.startswith("chromium")), None)
    if build is None:
        return 60.0
    browsers = build.parent
    return 60.0 if any(browsers.glob("chromium*")) else 1.0


def _playwright_chromium() -> str | None:
    try:
        # Imported first: it is what points Playwright at the install's browsers.
        import neo.web.routes.browser_session  # noqa: F401
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return p.chromium.executable_path
    except Exception:  # noqa: BLE001 - cannot tell, so keep the long wait
        return None


READY_WAIT_S = ready_wait_s(_playwright_chromium())


def _is_playwrights_own(task: asyncio.Task) -> bool:
    code = getattr(task.get_coro(), "cr_code", None)
    pw = sys.modules.get("playwright")
    return code is not None and pw is not None and Path(pw.__file__).parent in Path(code.co_filename).parents


async def cancel_leftover_tasks(timeout: float) -> None:
    """Cancel what a pane test left running, but not Playwright's own tasks.

    One of those reads the answers from the browser driver. With it cancelled,
    ``browser.close()`` and ``pw.stop()`` never return, and the test leaves a
    whole Chromium behind.
    """
    me = asyncio.current_task()
    rest = [t for t in asyncio.all_tasks() if t is not me and not _is_playwrights_own(t)]
    for t in rest:
        t.cancel()
    if rest:
        await asyncio.wait(rest, timeout=timeout)
