"""Load the vite preview page once, before any test is timed on it.

The preview server compiles on demand: the first page load after it starts
pays for ~235 modules (and, in a tree that never ran it, the dependency
bundle). On a busy server at low priority that load alone measured 21-31 s
and the dependency bundle up to 64 s, against Playwright's 30 s limit, so the
first test in a file could fail with every request still progressing. A second
load of the same server took a third of the time.

So the fixture pays that cost here, under its own limit. The tests keep their
30 s limit on a compiled page, and a page that truly hangs still fails: here,
naming the requests that never finished.
"""
from __future__ import annotations

import time

# About twice the slowest first load seen (64 s bundle + 31 s page).
FIRST_LOAD_LIMIT_S = 180


def warm(url: str, limit_s: float = FIRST_LOAD_LIMIT_S) -> float:
    """Load ``url`` in a throwaway browser; the seconds it took. Raises
    AssertionError, with the unfinished requests, if it never loads."""
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Error:  # no browser here: the tests decide whether to skip
            return 0.0
        try:
            page = browser.new_page()
            pending: dict = {}
            page.on("request", lambda r: pending.__setitem__(r, r.url))
            page.on("requestfinished", lambda r: pending.pop(r, None))
            page.on("requestfailed", lambda r: pending.pop(r, None))
            t0 = time.monotonic()
            try:
                page.goto(url, timeout=limit_s * 1000)
            except Error as e:
                raise AssertionError(
                    f"the preview page did not load in {limit_s:.0f} s; unfinished: "
                    f"{sorted(pending.values())[:10]}; {str(e).splitlines()[0]}") from e
            return time.monotonic() - t0
        finally:
            browser.close()
