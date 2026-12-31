"""Browser-session-backed contact lookups, shared by the apps that need one.

The unified contact card (``neo/web/routes/contacts.py``) resolves a person
against each connected source. Some services have no API token a server can
use: they are authorized with a *browser* login instead of an OAuth app. This
module opens that session; what is asked in the page is the app's own
(``neo/domain/app_plugins/<slug>/contacts_browser.py``).

Design constraints:

  - NON-INVASIVE: this always uses a dedicated **server-side headless**
    Chromium loaded from the saved ``*_browser_cookies.json`` storage-state.
    It deliberately does NOT drive the user's real desktop-bridge Chrome — a
    passive card-open must never pop tabs on their Mac.
  - FAIL-SOFT: a missing / expired / logged-out session answers
    ``{"status": "needs_login"}`` rather than raising, so the card renders a
    reconnect affordance instead of an error.
  - SERIALIZED: browser launches are heavy; one module-level lock keeps
    parallel card opens from spawning several Chromiums at once. Results are
    cached upstream (10 min), so this runs rarely.
  - QUIET: cookie values never enter a log, a return value, or an exception.

An app's ``resolve(email, name, user)`` answers ``status``: ``found`` ·
``none`` · ``needs_login`` · ``error`` (or ``link``).
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Any, Iterator

from neo.domain import browser_door

# Serialize browser access across concurrent card lookups (one Chromium at a
# time in the web process). The lock is intentionally coarse; lookups are
# cached upstream so contention is rare.
_BROWSER_LOCK = threading.Lock()
_LOCK_TIMEOUT_S = 45.0

# Per-launch budget. A dead session should fail fast, not hang the card.
NAV_TIMEOUT_MS = 30000


def _social_browser():
    """Import the sibling ``social_browser`` module (session loading + specs)."""
    from neo.domain import social_browser  # noqa: WPS433

    return social_browser


def _load_storage_state(platform: str, user: str | None = None) -> dict[str, Any] | str | None:
    """Return a Playwright storage-state for ``user``'s session, or None if
    they have none they may use / it's unreadable. Never raises, never logs a
    value.

    ``user`` is REQUIRED in practice: load(platform, user=None) means "the
    primary's session", and the contact card runs in the web app for whoever
    is signed in (a guest's card was driving the
    primary's sessions). load(user=...) applies the shared-session
    rule, so a session not shared with them reads as absent here.
    """
    if not user:
        return None
    sb = _social_browser()
    try:
        cfg = sb.SocialBrowserConfig.load(platform, user=user)
    except Exception:  # noqa: BLE001 — SocialBrowserDisabled or a bad file
        return None
    return cfg.storage_state or cfg.session_file


@contextmanager
def page(state) -> Iterator[Any]:
    """A headless page signed in with ``state``, always closed afterwards.
    The caller holds ``_BROWSER_LOCK``."""
    pw = browser = None
    try:
        pw = _social_browser()._require_playwright()().start()  # noqa: SLF001 — owned sibling
        browser = pw.chromium.launch(**browser_door.launch(
            headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"]))
        yield browser.new_context(storage_state=state, locale="en-US").new_page()
    finally:
        for close in (browser and browser.close, pw and pw.stop):
            try:
                if close:
                    close()
            except Exception:  # noqa: BLE001
                pass
