"""Facebook Marketplace wrapper for Neo (browser-session integration).

Facebook has NO public API for consumer Marketplace (the Graph commerce
endpoints are for business Shops, not peer-to-peer listings, search, or
Messenger-to-sellers). The ONLY way to automate it is to drive a logged-in
browser session. The user opts in to this tradeoff: automating a personal
account can go against the site's terms and lead to the account being
restricted, so actions are few, slow and approved by a person.

Access is flag-gated exactly like the other wrappers:

  - ``facebook_marketplace_enabled.flag`` (empty file) — gates all access.
    Absent  ->  every call raises ``FacebookMarketplaceDisabled``.
  - ``facebook_marketplace_session.json`` — a Playwright storage-state blob
    (cookies + localStorage) captured ONCE by logging in via
    ``capture_session()``. This is the "credential"; treat it like a token.

=== SAFETY MODEL (do not weaken) ===

1. DRAFT-FIRST. ``search()`` is read-only and free. Anything that MUTATES
   Facebook (posting a listing, messaging a seller) is split into a
   ``draft_*`` (pure, returns a dict, touches no browser) that a human
   approves, and a ``commit_*`` that is GATED behind ``confirm=True``. Neo
   must NEVER call a ``commit_*`` on its own — it surfaces the draft as a
   DRAFT_CARD for Avery to approve, same discipline as email/Slack sends.

2. HUMAN-PACED, NO BULK. ``_human_pause()`` between every interaction; a
   process-level minimum interval between commits; a hard cap on how many
   results we scrape per search. We do not loop-fire posts or messages.

3. READS ONLY THE SESSION. This wrapper never writes the creds dir. The
   one provisioning step is ``capture_session()``, run by Avery locally
   (``python3 -m neo.domain.app_plugins.facebook_marketplace capture``) on a machine with
   a display — the browser-session analog of an OAuth callback.

Playwright is an OPTIONAL heavy dependency (it downloads a browser) and is
NOT installed automatically. If it's missing, calls raise
``FacebookMarketplaceNotInstalled`` with the exact install command.
"""
from __future__ import annotations

from neo.core.paths import venv_cmd as _venv_cmd  # noqa: E402

import json
import os
import random
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from neo.core.paths import creds_dir as _paths_creds_dir  # NEO_CREDS_DIR > NEO_DATA > config
from neo.domain import browser_door
from typing import Any


# ---------------------------------------------------------------------------
# Paths / flag gate (mirrors clickup.py / notion.py / the scaffolder)
# ---------------------------------------------------------------------------


def _creds_dir() -> Path:
    """Credentials dir, honoring the test-only env override."""
    return _paths_creds_dir()


SESSION_FILENAME = "facebook_marketplace_session.json"
FLAG_FILENAME = "facebook_marketplace_enabled.flag"

MARKETPLACE_BASE = "https://www.facebook.com/marketplace"

# Conservative guardrails (few, slow actions). Tunable, but do not remove.
MAX_SEARCH_RESULTS = 30          # never scrape more than this per search
MIN_COMMIT_INTERVAL_S = 45.0     # min seconds between any two commits (process-wide)


def _session_file() -> Path:
    return _creds_dir() / SESSION_FILENAME


def _flag_file() -> Path:
    return _creds_dir() / FLAG_FILENAME


class FacebookMarketplaceDisabled(RuntimeError):
    """Raised when the flag is missing, no session captured, or a commit is
    attempted without an explicit human confirm."""


class FacebookMarketplaceNotInstalled(RuntimeError):
    """Raised when Playwright / its browser isn't installed in the venv."""


@dataclass
class FacebookMarketplaceConfig:
    session_file: str

    @classmethod
    def load(cls, user: str | None = None,
             account: str | None = None) -> "FacebookMarketplaceConfig":
        """The sign-in for ``user`` (else the turn's person): their own, else
        the shared one when its sharing rule allows it. Refused when nobody is
        named."""
        from neo.core import connections
        try:
            session, flag = connections.browser_session_files(
                "facebook_marketplace", SESSION_FILENAME, FLAG_FILENAME, user=user, account=account)
        except connections.CredentialDenied as e:
            raise FacebookMarketplaceDisabled(str(e)) from e
        if session == _session_file():
            denied = connections.shared_file_denial("facebook_marketplace", user)
            if denied:
                raise FacebookMarketplaceDisabled(denied)
        if not flag.exists():
            raise FacebookMarketplaceDisabled(
                f"facebook_marketplace_enabled.flag missing at {flag} — "
                f"Facebook Marketplace access is not authorized. Capture a "
                f"session first: python3 -m neo.domain.app_plugins.facebook_marketplace capture"
            )
        if not session.exists():
            raise FacebookMarketplaceDisabled(
                f"facebook_marketplace_session.json missing at {session} — "
                f"no logged-in Facebook session captured yet."
            )
        return cls(session_file=str(session))


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright  # noqa: WPS433
    except ImportError as e:
        raise FacebookMarketplaceNotInstalled(
            "Playwright isn't installed in Neo's venv. It's an "
            "opt-in heavy dependency (downloads a browser), so install it "
            "locally:\n"
            f"  {_venv_cmd('pip')} install playwright\n"
            f"  {_venv_cmd('playwright')} install chromium"
        ) from e
    return sync_playwright


# ---------------------------------------------------------------------------
# Draft builders (PURE — no browser, no network, safe for Neo to call)
# ---------------------------------------------------------------------------


def draft_listing(
    title: str,
    price: float | int | str,
    description: str,
    *,
    category: str = "",
    condition: str = "",
    location: str = "",
    photos: list[str] | None = None,
) -> dict[str, Any]:
    """Build a listing draft dict. Touches nothing — hand this to a human,
    then pass it to ``FacebookMarketplaceClient.commit_listing(draft,
    confirm=True)`` once approved."""
    return {
        "kind": "facebook_listing",
        "status": "draft",
        "title": title.strip(),
        "price": str(price).strip(),
        "description": description.strip(),
        "category": category.strip(),
        "condition": condition.strip(),
        "location": location.strip(),
        "photos": list(photos or []),
    }


def draft_message(listing_url: str, body: str) -> dict[str, Any]:
    """Build a seller-message draft dict. Pure. Approve, then
    ``commit_message(draft, confirm=True)``."""
    return {
        "kind": "facebook_message",
        "status": "draft",
        "listing_url": listing_url.strip(),
        "body": body.strip(),
    }


# ---------------------------------------------------------------------------
# Browser client
# ---------------------------------------------------------------------------


class FacebookMarketplaceClient:
    """Playwright client backed by the captured FB session.

    Use as a context manager so the browser is always torn down::

        with FacebookMarketplaceClient() as fb:
            hits = fb.search("dining table", location="san-francisco", max_price=200)

    Selectors on facebook.com change frequently and vary by locale/rollout.
    We prefer role/text locators over brittle class names, and every mutating
    step is best-effort + human-paced. If a selector goes stale, the fix is
    here — not a redesign.
    """

    # process-wide last-commit timestamp for the rate guard
    _last_commit_ts: float = 0.0

    def __init__(self, cfg: FacebookMarketplaceConfig | None = None, headless: bool = True,
                 *, user: str | None = None):
        self.cfg = cfg or FacebookMarketplaceConfig.load(user)
        self.headless = headless
        self._pw = None
        self._browser = None
        self._context = None
        self.page = None

    def __enter__(self) -> "FacebookMarketplaceClient":
        sync_playwright = _require_playwright()
        self._pw = sync_playwright().start()
        # Desktop UA and viewport, with the current headless mode.
        self._browser = self._pw.chromium.launch(**browser_door.launch(headless=self.headless))
        self._context = self._browser.new_context(
            storage_state=self.cfg.session_file,
            viewport={"width": 1280, "height": 900},
            locale="en-US",
        )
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

    # ----- pacing / gating -------------------------------------------------

    @staticmethod
    def _human_pause(lo: float = 0.8, hi: float = 2.4) -> None:
        time.sleep(random.uniform(lo, hi))

    @classmethod
    def _rate_guard(cls) -> None:
        """Block until MIN_COMMIT_INTERVAL_S has elapsed since the last commit
        anywhere in this process. Cheap anti-bulk backstop."""
        elapsed = time.time() - cls._last_commit_ts
        if elapsed < MIN_COMMIT_INTERVAL_S:
            time.sleep(MIN_COMMIT_INTERVAL_S - elapsed)
        cls._last_commit_ts = time.time()

    def _check_logged_in(self) -> None:
        """Raise if the captured session is no longer valid (logged out /
        checkpointed). Cheap check: the login form is only present when we're
        NOT authenticated."""
        try:
            if self.page.query_selector("input[name='email']"):
                raise FacebookMarketplaceDisabled(
                    "Facebook session looks logged out or checkpointed — "
                    "re-capture with: python3 -m neo.domain.app_plugins.facebook_marketplace capture"
                )
        except FacebookMarketplaceDisabled:
            raise
        except Exception:
            pass

    # ----- READ (free) -----------------------------------------------------

    def search(
        self,
        query: str,
        *,
        location: str = "",
        max_price: int | None = None,
        min_price: int | None = None,
        max_results: int = MAX_SEARCH_RESULTS,
    ) -> list[dict[str, Any]]:
        """Read-only Marketplace search. Returns a list of listing dicts
        ``{title, price, url, image, location}``. Capped at MAX_SEARCH_RESULTS.

        ``location`` is a Marketplace place slug (e.g. "sanfrancisco") or left
        blank to use the session's default locale.
        """
        cap = min(int(max_results or MAX_SEARCH_RESULTS), MAX_SEARCH_RESULTS)
        params: dict[str, Any] = {"query": query}
        if max_price is not None:
            params["maxPrice"] = int(max_price)
        if min_price is not None:
            params["minPrice"] = int(min_price)
        loc = (location or "").strip().strip("/")
        path = f"/{loc}/search" if loc else "/search"
        url = f"{MARKETPLACE_BASE}{path}?{urllib.parse.urlencode(params)}"

        self.page.goto(url, wait_until="domcontentloaded")
        self._human_pause()
        self._check_logged_in()

        # Scroll a few times to lazy-load result cards, human-paced.
        seen: dict[str, dict[str, Any]] = {}
        for _ in range(6):
            for card in self._scrape_result_cards():
                if card["url"] not in seen:
                    seen[card["url"]] = card
                    if len(seen) >= cap:
                        break
            if len(seen) >= cap:
                break
            self.page.mouse.wheel(0, 2200)
            self._human_pause(0.6, 1.6)

        return list(seen.values())[:cap]

    def _scrape_result_cards(self) -> list[dict[str, Any]]:
        """Extract listing cards currently in the DOM. Marketplace item links
        all point at ``/marketplace/item/<id>/`` — anchor off that, then read
        the nearby text nodes for price/title/location (order: price, title,
        location in FB's card layout, but we stay defensive)."""
        out: list[dict[str, Any]] = []
        anchors = self.page.query_selector_all("a[href*='/marketplace/item/']")
        for a in anchors:
            try:
                href = a.get_attribute("href") or ""
                if "/marketplace/item/" not in href:
                    continue
                full = href if href.startswith("http") else f"https://www.facebook.com{href}"
                full = full.split("?")[0]
                lines = [
                    ln.strip()
                    for ln in (a.inner_text() or "").splitlines()
                    if ln.strip()
                ]
                price = next((ln for ln in lines if "$" in ln or ln.lower() == "free"), "")
                # title is usually the first non-price line
                title = next((ln for ln in lines if ln != price), "")
                location = lines[-1] if len(lines) >= 3 and lines[-1] not in (price, title) else ""
                img_el = a.query_selector("img")
                image = img_el.get_attribute("src") if img_el else ""
                out.append(
                    {
                        "title": title,
                        "price": price,
                        "url": full,
                        "image": image or "",
                        "location": location,
                    }
                )
            except Exception:
                continue
        return out

    # ----- COMMIT (GATED — human confirm required) -------------------------

    def commit_listing(self, draft: dict[str, Any], confirm: bool = False) -> dict[str, Any]:
        """Post an approved listing draft to Marketplace. Refuses unless
        ``confirm=True``. Best-effort against the "Create new listing → Item
        for sale" flow; human-paced; rate-guarded.

        Returns ``{"status": "posted", "url": <listing url or ''>}``.
        """
        if not confirm:
            raise FacebookMarketplaceDisabled(
                "commit_listing requires confirm=True — posting to Facebook is "
                "an outward action; a human must approve the draft first."
            )
        if draft.get("kind") != "facebook_listing":
            raise ValueError("commit_listing expects a draft from draft_listing()")
        self._rate_guard()
        page = self.page

        page.goto(f"{MARKETPLACE_BASE}/create/item", wait_until="domcontentloaded")
        self._human_pause(1.2, 2.6)
        self._check_logged_in()

        # Photos first (FB requires >=1). Uses the hidden file input.
        photos = [p for p in draft.get("photos", []) if p and os.path.exists(p)]
        if photos:
            try:
                page.set_input_files("input[type='file'][accept*='image']", photos[:10])
                self._human_pause(1.5, 3.0)
            except Exception:
                pass

        self._fill_labeled(page, "Title", draft.get("title", ""))
        self._fill_labeled(page, "Price", draft.get("price", ""))
        if draft.get("category"):
            self._select_labeled(page, "Category", draft["category"])
        if draft.get("condition"):
            self._select_labeled(page, "Condition", draft["condition"])
        self._fill_labeled(page, "Description", draft.get("description", ""))
        if draft.get("location"):
            self._fill_labeled(page, "Location", draft["location"])

        # Next -> Publish. Two-step wizard; click Next if present, then Publish.
        self._human_pause()
        self._click_button(page, "Next")
        self._human_pause(1.0, 2.2)
        self._click_button(page, "Publish")
        self._human_pause(2.0, 3.5)

        return {"status": "posted", "url": page.url}

    def commit_message(self, draft: dict[str, Any], confirm: bool = False) -> dict[str, Any]:
        """Send an approved message to a listing's seller. Refuses unless
        ``confirm=True``. Human-paced; rate-guarded."""
        if not confirm:
            raise FacebookMarketplaceDisabled(
                "commit_message requires confirm=True — messaging a seller is "
                "an outward action; a human must approve the draft first."
            )
        if draft.get("kind") != "facebook_message":
            raise ValueError("commit_message expects a draft from draft_message()")
        self._rate_guard()
        page = self.page

        page.goto(draft["listing_url"], wait_until="domcontentloaded")
        self._human_pause(1.2, 2.6)
        self._check_logged_in()

        # Open the message composer (button text varies: "Message"/"Send").
        self._click_button(page, "Message")
        self._human_pause()
        box = page.query_selector("div[contenteditable='true'], textarea")
        if not box:
            raise FacebookMarketplaceDisabled(
                "couldn't find the message composer on this listing — the "
                "layout may have changed, or messaging is disabled for it."
            )
        box.click()
        self._type_human(box, draft["body"])
        self._human_pause()
        page.keyboard.press("Enter")
        self._human_pause(1.0, 2.0)
        return {"status": "sent", "listing_url": draft["listing_url"]}

    # ----- low-level UI helpers (defensive) --------------------------------

    def _fill_labeled(self, page, label: str, value: str) -> None:
        if not value:
            return
        try:
            page.get_by_label(label, exact=False).first.fill(str(value))
            self._human_pause(0.4, 1.1)
            return
        except Exception:
            pass
        try:
            el = page.query_selector(f"[aria-label='{label}']")
            if el:
                el.fill(str(value))
                self._human_pause(0.4, 1.1)
        except Exception:
            pass

    def _select_labeled(self, page, label: str, value: str) -> None:
        try:
            combo = page.get_by_label(label, exact=False).first
            combo.click()
            self._human_pause(0.4, 1.0)
            page.get_by_text(value, exact=False).first.click()
            self._human_pause(0.4, 1.0)
        except Exception:
            pass

    def _click_button(self, page, name: str) -> None:
        try:
            page.get_by_role("button", name=name, exact=False).first.click()
        except Exception:
            try:
                page.get_by_text(name, exact=False).first.click()
            except Exception:
                pass

    def _type_human(self, element, text: str) -> None:
        """Type char-by-char with small jitter (less bot-like than fill)."""
        for ch in text:
            element.type(ch, delay=random.uniform(20, 90))


# ---------------------------------------------------------------------------
# One-time provisioning (RUN LOCALLY — writes the session + flag)
# ---------------------------------------------------------------------------


def capture_session(headless: bool = False) -> str:
    """Open a browser, let Avery log in to Facebook, then save the storage
    state + create the enable flag. RUN THIS LOCALLY (needs a display). This
    is the ONE step that writes the creds dir — the browser-session analog of
    an OAuth callback. Never invoked by Neo from Slack/web."""
    sync_playwright = _require_playwright()
    session = _session_file()
    session.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        context = browser.new_context(locale="en-US")
        page = context.new_page()
        page.goto("https://www.facebook.com/login", wait_until="domcontentloaded")
        print(
            "Log in to Facebook in the window (complete any 2FA), open "
            "Marketplace once to warm the session, then press Enter here..."
        )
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
        print(f"OK: saved Facebook session to {path} and created the enable flag.")
        return 0
    from neo.core.connections import command_line_person
    cfg = FacebookMarketplaceConfig.load(command_line_person())
    print(f"OK: Facebook Marketplace session loaded ({cfg.session_file})")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
