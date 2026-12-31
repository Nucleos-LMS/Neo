"""Booking.com (browser session) browser-automation wrapper for Neo (auto-scaffolded).

There is NO REST API here — this integration drives a LOGGED-IN BROWSER
SESSION via Playwright. Access is gated exactly like the other wrappers:

  - ``booking_browser_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``BookingBrowserDisabled``.
  - ``booking_browser_session.json`` — a Playwright storage-state blob (cookies +
    localStorage) captured ONCE by logging in via ``capture_session()``.

DRAFT-FIRST DISCIPLINE (do not remove): read/search is free, but anything
that POSTS, MESSAGES, or otherwise mutates state on the target site must be a
``draft_*`` (returns a dict, no browser action) that a human approves before
a ``commit_*`` (gated behind ``confirm=True``) runs it. No bulk actions;
``_human_pause()`` between steps to stay human-paced.

PROVISIONING: run ``python3 -m neo.domain.booking_browser capture`` on a machine
WITH A DISPLAY, log in when the window opens, and it saves the session +
flag. This wrapper otherwise only READS them.
"""
from __future__ import annotations

from neo.core.paths import venv_cmd as _venv_cmd  # noqa: E402

import json
import os
import random
import time
from dataclasses import dataclass
from pathlib import Path
from neo.core.paths import creds_dir as _paths_creds_dir  # NEO_CREDS_DIR > NEO_DATA > config
from neo.domain import browser_door
from typing import Any


def _creds_dir() -> Path:
    return _paths_creds_dir()


SESSION_FILENAME = "booking_browser_session.json"
FLAG_FILENAME = "booking_browser_enabled.flag"


def _session_file() -> Path:
    return _creds_dir() / SESSION_FILENAME


def _flag_file() -> Path:
    return _creds_dir() / FLAG_FILENAME


class BookingBrowserDisabled(RuntimeError):
    """Raised when the flag is missing or no session has been captured."""


class BookingBrowserNotInstalled(RuntimeError):
    """Raised when Playwright (or its browser) isn't installed in the venv."""


@dataclass
class BookingBrowserConfig:
    session_file: str

    @classmethod
    def load(cls, user: str | None = None,
             account: str | None = None) -> "BookingBrowserConfig":
        """The sign-in for ``user`` (else the turn's person): their own, else
        the shared one when its sharing rule allows it. Refused when nobody is
        named."""
        from neo.core import connections
        try:
            session, flag = connections.browser_session_files(
                "booking_browser", SESSION_FILENAME, FLAG_FILENAME, user=user, account=account)
        except connections.CredentialDenied as e:
            raise BookingBrowserDisabled(str(e)) from e
        if session == _session_file():
            denied = connections.shared_file_denial("booking_browser", user)
            if denied:
                raise BookingBrowserDisabled(denied)
        if not flag.exists():
            raise BookingBrowserDisabled(
                f"booking_browser_enabled.flag missing at {flag} — "
                f"Booking.com (browser session) access is not authorized. Capture a "
                f"session first (python3 -m neo.domain.booking_browser capture)."
            )
        if not session.exists():
            raise BookingBrowserDisabled(
                f"booking_browser_session.json missing at {session} — no "
                f"logged-in session captured yet."
            )
        return cls(session_file=str(session))


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright  # noqa: WPS433
    except ImportError as e:
        raise BookingBrowserNotInstalled(
            "Playwright isn't installed in Neo's venv. Install it "
            "locally (NOT auto-installed — it downloads a browser): "
            f"{_venv_cmd('pip')} install playwright && "
            f"{_venv_cmd('playwright')} install chromium"
        ) from e
    return sync_playwright


class BookingBrowserClient:
    """Playwright client backed by the captured session. Use as a context
    manager so the browser is always closed::

        with BookingBrowserClient() as c:
            hits = c.search("dining table")
    """

    def __init__(self, cfg: BookingBrowserConfig | None = None, headless: bool = True,
                 *, user: str | None = None):
        self.cfg = cfg or BookingBrowserConfig.load(user)
        self.headless = headless
        self._pw = None
        self._browser = None
        self._context = None
        self.page = None

    def __enter__(self) -> "BookingBrowserClient":
        sync_playwright = _require_playwright()
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(**browser_door.launch(headless=self.headless))
        self._context = self._browser.new_context(storage_state=self.cfg.session_file)
        self.page = self._context.new_page()
        return self

    def __exit__(self, *exc: Any) -> None:
        for closer in (self._context, self._browser):
            try:
                if closer:
                    closer.close()
            except Exception:
                pass
        if self._pw:
            try:
                self._pw.stop()
            except Exception:
                pass

    @staticmethod
    def _human_pause(lo: float = 0.8, hi: float = 2.4) -> None:
        """Sleep a randomized human-like interval between actions."""
        time.sleep(random.uniform(lo, hi))

    # ----- READ (free) -----------------------------------------------------

    def search(self, query: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Read-only search. TODO: navigate + scrape result cards for
        Booking.com (browser session). Returns a list of result dicts."""
        raise NotImplementedError("implement search() selectors for Booking.com (browser session)")

    # ----- DRAFT (no browser action) --------------------------------------

    def draft_action(self, **fields: Any) -> dict[str, Any]:
        """Build a draft dict a human approves before commit_action runs it.
        Pure — touches no browser, sends nothing."""
        return {"kind": "booking_browser_action", "status": "draft", **fields}

    # ----- COMMIT (gated) --------------------------------------------------

    def commit_action(self, draft: dict[str, Any], confirm: bool = False) -> dict[str, Any]:
        """Execute an approved draft against Booking.com (browser session). Refuses
        unless ``confirm=True`` — Neo must never call this on its own."""
        if not confirm:
            raise BookingBrowserDisabled(
                "commit_action requires confirm=True — this mutates "
                "Booking.com (browser session); a human must approve the draft first."
            )
        raise NotImplementedError("implement commit_action() for Booking.com (browser session)")


def capture_session(headless: bool = False) -> str:
    """Open a browser, let the human log in, then save the storage-state +
    flag so the wrapper can reuse the session. RUN THIS LOCALLY (needs a
    display). Writes to the creds dir — the ONE provisioning step."""
    sync_playwright = _require_playwright()
    session = _session_file()
    session.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        context = browser.new_context()
        page = context.new_page()
        print("Log in to Booking.com (browser session) in the window, then press Enter here...")
        input()
        context.storage_state(path=str(session))
        browser.close()
    _flag_file().write_text("")
    return str(session)


def _main(argv: list[str] | None = None) -> int:
    import sys
    args = argv if argv is not None else sys.argv[1:]
    if args and args[0] == "capture":
        path = capture_session()
        print(f"OK: saved session to {path} and created the enable flag.")
        return 0
    from neo.core.connections import command_line_person
    cfg = BookingBrowserConfig.load(command_line_person())
    print(f"OK: Booking.com (browser session) session loaded ({cfg.session_file})")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
