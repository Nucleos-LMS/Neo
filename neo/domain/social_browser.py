"""Browser-session wrappers for LinkedIn + X (Twitter) post deletion.

Neither platform gives us a usable API for the thing Avery actually wants —
pulling DOWN already-published posts:

  - LinkedIn: deleting org-page posts needs the *restricted* Community
    Management API (application + approval gate), and even once approved it
    can only delete posts the APPROVED APP itself created — NOT the
    Buffer-authored posts on the Product11 page. Dead end for existing posts.
  - X: the v2 delete endpoint needs a PAID developer tier (~$100/mo write
    access) plus per-account authorization.

So, as with Facebook Marketplace, the ONLY path that reaches a live, third-party-authored post
is to drive a logged-in browser session and click the same ⋯ -> Delete a
human would. This module is the LinkedIn/X analog of
``facebook_marketplace.py``: one captured Playwright storage-state per
platform, flag-gated, draft-first, every mutation gated behind
``confirm=True`` and typed at a slow, varied pace. A site's terms may restrict
automated use, and it can limit an account for it, so check the terms first and
keep the volume low.

Access per platform is flag-gated exactly like the other wrappers:

  LinkedIn  flag=linkedin_browser_enabled.flag  session=linkedin_browser_session.json
  X         flag=x_browser_enabled.flag         session=x_browser_session.json

There are TWO ways to provision a logged-in session; either one authorizes
the platform (no ``*_enabled.flag`` is required for the cookie path — the
human-submitted cookies file IS the authorization, exactly like an OAuth
callback writing a token file):

  1. COOKIE PASTE (works from ANY device, incl. iPad — the default now).
     The user drops their logged-in session cookie(s) into a Neo SECRET_CARD;
     the trusted server-side writer lands them at
     ``<platform>_browser_cookies.json`` in the creds dir. This module then
     builds a Playwright storage-state from those cookies IN MEMORY at run
     time — nothing about the value ever reaches the model. Required cookie
     per platform: LinkedIn ``li_at``; X ``auth_token`` (``ct0`` recommended).
  2. LOCAL CAPTURE (needs a display). ``capture_session(<platform>)`` opens
     a browser, Avery logs in, and it writes ``<platform>_browser_session.json``
     + the enable flag. This is the original path; still supported.

Neo never captures the session and never sees the credential values in
either path.

Playwright is an OPTIONAL heavy dependency (downloads a browser) and is NOT
installed automatically; if missing, calls raise ``SocialBrowserNotInstalled``
with the exact install command.
"""
from __future__ import annotations

from neo.core.paths import venv_cmd as _venv_cmd  # noqa: E402

import atexit
import json
import os
import random
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from neo.core.paths import creds_dir as _paths_creds_dir  # NEO_CREDS_DIR > NEO_DATA > config
from neo.domain import browser_door
import logging
from collections.abc import Mapping
from typing import Any


# ---------------------------------------------------------------------------
# Paths / flag gate (mirrors facebook_marketplace.py)
# ---------------------------------------------------------------------------


def _creds_dir() -> Path:
    return _paths_creds_dir()


# One row per supported platform. Keep in sync with integrations_registry.
log = logging.getLogger("social_browser")


_STATIC_PLATFORMS: dict[str, dict[str, str]] = {
    "linkedin": {
        "flag": "linkedin_browser_enabled.flag",
        "session": "linkedin_browser_session.json",
        "cookies": "linkedin_browser_cookies.json",
        "login_url": "https://www.linkedin.com/login",
        "warm_url": "https://www.linkedin.com/feed/",
        "label": "LinkedIn",
    },
    "x": {
        "flag": "x_browser_enabled.flag",
        "session": "x_browser_session.json",
        "cookies": "x_browser_cookies.json",
        "login_url": "https://x.com/login",
        "warm_url": "https://x.com/home",
        "label": "X (Twitter)",
    },
    "facebook": {
        "flag": "facebook_browser_enabled.flag",
        "session": "facebook_browser_session.json",
        "cookies": "facebook_browser_cookies.json",
        "login_url": "https://www.facebook.com/login",
        "warm_url": "https://www.facebook.com/",
        "label": "Facebook",
    },
    "salesforce": {
        "flag": "salesforce_browser_enabled.flag",
        "session": "salesforce_browser_session.json",
        "cookies": "salesforce_browser_cookies.json",
        "login_url": "https://login.salesforce.com/",
        "warm_url": "https://login.salesforce.com/",
        "label": "Salesforce",
    },
    "airbnb": {
        "flag": "airbnb_browser_enabled.flag",
        "session": "airbnb_browser_session.json",
        "cookies": "airbnb_browser_cookies.json",
        "login_url": "https://www.airbnb.com/login",
        # /trips redirects to /login when unauthenticated, so it doubles as
        # the logged-in probe for validate_session().
        "warm_url": "https://www.airbnb.com/trips/v1",
        "label": "Airbnb",
    },
    "booking": {
        "flag": "booking_browser_enabled.flag",
        "session": "booking_browser_session.json",
        "cookies": "booking_browser_cookies.json",
        "login_url": "https://account.booking.com/sign-in",
        # /mytrips redirects to account sign-in when unauthenticated.
        "warm_url": "https://secure.booking.com/mytrips.html",
        "label": "Booking.com",
    },
    "hotels": {
        "flag": "hotels_browser_enabled.flag",
        "session": "hotels_browser_session.json",
        "cookies": "hotels_browser_cookies.json",
        "login_url": "https://www.hotels.com/signin",
        "warm_url": "https://www.hotels.com/trips",
        "label": "Hotels.com",
    },
}

# Which cookies make a logged-in session for each platform, and how to shape
# them into a Playwright storage-state cookie entry. Only the ``required`` set
# must be present; the rest ride along if supplied. Values NEVER get logged.
_STATIC_COOKIE_SPECS: dict[str, dict[str, Any]] = {
    "linkedin": {
        "required": ["li_at"],
        "cookies": {
            "li_at": {"domain": ".linkedin.com", "httpOnly": True},
            "JSESSIONID": {"domain": ".linkedin.com", "httpOnly": False},
            "li_a": {"domain": ".linkedin.com", "httpOnly": True},
        },
    },
    "x": {
        "required": ["auth_token"],
        "cookies": {
            "auth_token": {"domain": ".x.com", "httpOnly": True},
            "ct0": {"domain": ".x.com", "httpOnly": False},
        },
    },
    "facebook": {
        "required": ["c_user", "xs"],
        "cookies": {
            "c_user": {"domain": ".facebook.com", "httpOnly": False},
            "xs": {"domain": ".facebook.com", "httpOnly": True},
            "fr": {"domain": ".facebook.com", "httpOnly": True},
            "datr": {"domain": ".facebook.com", "httpOnly": True},
        },
    },
    "salesforce": {
        # "sid" is the Salesforce session cookie; it appears on several
        # SF domains (.salesforce.com, the org's my.salesforce.com, .force.com)
        # — any of them present means the login completed. The bridge Chrome
        # profile is the real execution surface; this file is the signal.
        "required": ["sid"],
        "cookies": {
            "sid": {"domain": ".salesforce.com", "httpOnly": True},
            "sid_Client": {"domain": ".salesforce.com", "httpOnly": False},
            "oid": {"domain": ".salesforce.com", "httpOnly": False},
        },
    },
    "airbnb": {
        # "_aat" is Airbnb's auth token (HttpOnly). "bev" is the device id —
        # carrying it along reduces re-challenge friction on replay.
        "required": ["_aat"],
        "cookies": {
            "_aat": {"domain": ".airbnb.com", "httpOnly": True},
            "_airbed_session_id": {"domain": ".airbnb.com", "httpOnly": True},
            "li": {"domain": ".airbnb.com", "httpOnly": False},
            "_user_attributes": {"domain": ".airbnb.com", "httpOnly": False},
            "bev": {"domain": ".airbnb.com", "httpOnly": False},
        },
    },
    "booking": {
        # "bkng" is Booking.com's long-lived auth cookie (HttpOnly). The
        # bkng_sso_* pair rides along from the account.booking.com SSO hop.
        "required": ["bkng"],
        "cookies": {
            "bkng": {"domain": ".booking.com", "httpOnly": True},
            "bkng_sso_session": {"domain": ".account.booking.com", "httpOnly": True},
            "bkng_sso_auth": {"domain": ".account.booking.com", "httpOnly": True},
        },
    },
    "hotels": {
        # Expedia Group session token — present once signed in on hotels.com.
        "required": ["EG_SESSIONTOKEN"],
        "cookies": {
            "EG_SESSIONTOKEN": {"domain": ".hotels.com", "httpOnly": True},
            "MC1": {"domain": ".hotels.com", "httpOnly": False},
            "DUAID": {"domain": ".hotels.com", "httpOnly": False},
            "tpid": {"domain": ".hotels.com", "httpOnly": False},
        },
    },
}


# ---------------------------------------------------------------------------
# Runtime app records join PLATFORMS
# ---------------------------------------------------------------------------
#
# WHY: every entry point for streamed sign-in checks `platform not in
# PLATFORMS`, and PLATFORMS was a module-level literal — so a site could only
# be signed into if someone had committed it to this file. That is the gate
# that forced a whole integration into the codebase just to add a new
# connection, which should be data rather than code.
#
# PLATFORMS is now a lazy Mapping over {**runtime_records, **static}. Every one
# of the ~30 call sites uses only `in`, `[key]` and iteration, so a Mapping
# satisfies all of them and NONE of them change — including the test fakes
# that replace the attribute with a plain dict.
#
# STATIC ALWAYS WINS on a key collision. A record must never be able to
# repoint LinkedIn's login URL at somewhere that harvests the password.
_RUNTIME_TTL = 30.0
_runtime_cache: dict[str, Any] = {"at": 0.0, "platforms": {}, "specs": {}}


def bump_runtime_platforms() -> None:
    """Drop the cache — called when an app record is added or removed."""
    _runtime_cache["at"] = 0.0


def _runtime_platforms() -> tuple[dict, dict]:
    """(platforms, cookie_specs) contributed by browser_session app records.

    Fail-open to empty: a database hiccup must not take down sign-in for the
    built-in platforms, which is the same posture as
    integrations_registry.all_integrations.
    """
    now = time.time()
    if now - _runtime_cache["at"] < _RUNTIME_TTL:
        return _runtime_cache["platforms"], _runtime_cache["specs"]
    platforms: dict[str, dict[str, str]] = {}
    specs: dict[str, dict[str, Any]] = {}
    try:
        from neo.domain import org_apps  # noqa: WPS433 — lazy, avoids an import cycle

        for rec in org_apps.browser_platforms():
            slug = rec["slug"]
            # Re-validate the URLs at READ time, not just at write time. The
            # invariant this file claims ("the browser opens directly on that
            # platform's login URL and can't be pointed elsewhere") now rests
            # on validation rather than on the dict being a literal, so a row
            # written by raw SQL must not slip through.
            bad = org_apps._url_problem(rec.get("login_url") or "", "login_url")
            # Registrable domains of the record's declared egress hosts.
            # A federated login (Azure portal -> login.microsoftonline.com)
            # keeps its session on a host outside the login_url's domain;
            # the record already names those hosts for the sandbox's
            # egress allowlist, so the capture filter honours the same
            # declaration rather than guessing.
            try:
                extra = sorted({
                    d for d in (
                        org_apps._registrable_domain(f"https://{h}")
                        for h in (rec.get("egress_domains") or [])
                    ) if d
                })
            except ValueError as e:     # "[x" is no host: this app's loss alone
                bad = bad or f"egress_domains: {e}"
            if bad:
                log.warning("social_browser: dropping runtime platform %s (%s)",
                            slug, bad)
                continue
            platforms[slug] = {
                "flag": rec["flag"],
                "session": rec["session"],
                "cookies": rec["cookies"],
                "login_url": rec["login_url"],
                "warm_url": rec.get("warm_url") or rec["login_url"],
                "label": rec["label"],
                "stealth": bool(rec.get("stealth")),
            }
            # No per-site cookie list for a record: capture everything for the
            # login domain and let the logged-in probe decide. See
            # save_session_cookies for why the replay probe is NOT the gate.
            specs[slug] = {
                "required": [],
                "cookies": {},
                "capture_all": True,
                "domain": org_apps._registrable_domain(rec["login_url"]),
                "extra_domains": extra,
            }
    except Exception as e:  # noqa: BLE001 — fail open to the built-ins
        log.warning("social_browser: runtime platforms unavailable (%s)", e)
        platforms, specs = {}, {}
    _runtime_cache.update(at=now, platforms=platforms, specs=specs)
    return platforms, specs


class _MergedMap(Mapping):
    """Static entries layered OVER runtime ones, resolved on every access."""

    def __init__(self, static: dict, which: int):
        self._static = static
        self._which = which  # 0 = platforms, 1 = cookie specs

    def _runtime(self) -> dict:
        return _runtime_platforms()[self._which]

    def __getitem__(self, key):
        if key in self._static:
            return self._static[key]
        return self._runtime()[key]

    def __iter__(self):
        seen = dict(self._runtime())
        seen.update(self._static)
        return iter(seen)

    def __len__(self) -> int:
        return len(set(self._runtime()) | set(self._static))

    def __repr__(self) -> str:
        return f"<merged platforms: {sorted(self)}>"


PLATFORMS: Mapping = _MergedMap(_STATIC_PLATFORMS, 0)
COOKIE_SPECS: Mapping = _MergedMap(_STATIC_COOKIE_SPECS, 1)


# Conservative anti-flagging guardrails. Tunable, do not remove.
MIN_COMMIT_INTERVAL_S = 30.0     # min seconds between any two mutations (process-wide)
MAX_DELETES_PER_RUN = 25         # hard cap on deletes in a single client session
MAX_COMMENTS_PER_RUN = 10        # hard cap on comments in a single client session


class SocialBrowserDisabled(RuntimeError):
    """Flag missing, no session captured, or a mutation attempted without an
    explicit human confirm."""


class PinnedDeviceOffline(RuntimeError):
    """A session is pinned to one machine (SocialBrowserConfig.device_id /
    open_bridge's device_id) and that machine isn't reachable right now.

    Raised, never silently swallowed into a None return, because the whole
    point of a pin is that a DIFFERENT box is the wrong answer, not merely a
    worse one (a session captured on one Mac would be
    replayed on another, signed-out Mac). The caller must surface this, not
    fall back to another device or to a VPS-launched browser."""


class SocialBrowserNotInstalled(RuntimeError):
    """Playwright / its browser isn't installed in the venv."""


def _flag_file(platform: str) -> Path:
    return _creds_dir() / PLATFORMS[platform]["flag"]


def _session_file(platform: str) -> Path:
    return _creds_dir() / PLATFORMS[platform]["session"]


def _cookies_file(platform: str) -> Path:
    return _creds_dir() / PLATFORMS[platform]["cookies"]


def _per_user_path(
    platform: str, user: str | None, which: str, account: str | None = None,
) -> Path:
    """The one place a per-user browser-session path is built.

    ``account`` is the second account one PERSON holds with the
    same site -- a second account next to the default one. It lands
    in that person's own accounts/<account>/ namespace, which is why a second
    account no longer needs a second shipped row.

    A named account is ALWAYS per-user, even for the primary user: the flat
    creds dir is the single default slot and must not grow a second
    occupant. No account + primary/None keeps the legacy flat path.
    """
    name = PLATFORMS[platform][which]
    try:
        from neo.core import connections
        if account:
            return connections.account_dir(user, platform, account) / name
        key = connections.canonical_user(email=user) if user else None
        if key and key != connections.PRIMARY_USER:
            return connections.user_creds_dir(key) / name
    except Exception:  # noqa: BLE001 — resolver unavailable: legacy path
        pass
    return _creds_dir() / name


def _is_primary_user(user: str | None) -> bool:
    """True when ``user`` is the primary (whose capture IS the flat files).
    Unresolvable -> False: the shared-session gate then decides, closed."""
    if not user:
        return True
    try:
        from neo.core import connections
        key = connections.canonical_user(email=user) or user.strip().lower()
        return key == connections.PRIMARY_USER
    except Exception:  # noqa: BLE001
        return False


def _session_file_for(
    platform: str, user: str | None, account: str | None = None,
) -> Path:
    """Per-user local-capture storage-state, falling back to the flat path."""
    return _per_user_path(platform, user, "session", account)


def _flag_file_for(
    platform: str, user: str | None, account: str | None = None,
) -> Path:
    return _per_user_path(platform, user, "flag", account)


def _cookies_file_for(
    platform: str, user: str | None, account: str | None = None,
) -> Path:
    """WHERE a captured session lands: the requester's per-user vault for a
    non-primary user; the legacy flat file for the primary/None (back-compat).
    Canonicalizes via connections so a person's alias accounts pool."""
    return _per_user_path(platform, user, "cookies", account)


def _pinned_device_for(platform: str) -> str | None:
    """The device a ``browser_session`` org_apps record is pinned to, if any —
    the SAME field ``neo.web.routes.browser_session._pin_capture_device``
    writes at capture time and ``app_runner.pinned_device`` reads for a
    sandboxed app run. None for a hand-coded legacy platform (LinkedIn/X —
    no org_apps record) or an unpinned record, exactly as before."""
    try:
        from neo.domain import org_apps as _oa  # noqa: WPS433
        spec = _oa.get_spec(platform)
    except Exception:  # noqa: BLE001 — registry unavailable: unpinned
        return None
    if spec is None or spec.get("kind") != "browser_session":
        return None
    return (spec.get("device") or "").strip() or None



# ---------------------------------------------------------------------------
# Desktop bridge (the Neo desktop app's Chrome on the user's own machine)
# ---------------------------------------------------------------------------
# Server-launched headless Chromium runs on the server's own address,
# where LinkedIn does not keep a session: one that worked at capture time got 302-looped
# (cookies rewritten on every request) ~25 min later. The desktop
# app's bridge Chrome runs on the user's own connection with their own
# signed-in profile, so whenever it's reachable we drive THAT over tunneled
# CDP instead. The web app persists each /api/desktop/register heartbeat to
# ``desktop_bridge.json`` in the creds dir so any process can find it.

BRIDGE_STATE_MAX_AGE_S = 6 * 3600  # heartbeats are irregular; we probe before use


def _bridge_file() -> Path:
    return _creds_dir() / "desktop_bridge.json"


def bridge_state() -> dict[str, Any] | None:
    """The bridge Chrome's tunneled CDP url + label, if plausibly current.
    Freshness here is deliberately loose (the app's heartbeat cadence is
    irregular when the Mac naps) — callers must treat a failed connect as
    offline and fall back."""
    try:
        data = json.loads(_bridge_file().read_text() or "{}")
    except Exception:  # noqa: BLE001
        return None
    cdp = str(data.get("cdp_url") or "").strip()
    seen = float(data.get("last_seen") or 0)
    if not cdp.startswith(("http://", "https://", "ws://", "wss://")):
        return None
    if (time.time() - seen) > BRIDGE_STATE_MAX_AGE_S:
        return None
    return {"cdp_url": cdp, "label": str(data.get("label") or "Desktop")}


@dataclass
class BridgeSession:
    """A live connection to a device's Chrome, plus WHOSE context we hold.
    ``owned_context`` True = an isolated context we created for a requester
    who is not the device's owner — close it whole on exit. False = the
    owner's real profile — close only our tab, never their context.

    ``recorder`` is the run's :class:`browser_recorder.BrowserRecorder`, wired
    by :func:`open_bridge` — see its docstring for why it is not the caller's
    job to remember.

    THE SESSION ALSO OWNS ITS TABS. Every page the run opens (wrapped
    ``new_page`` + popups of our pages) is tracked, and ``finish()`` /
    ``close_bridge()`` close whatever the run has not ``keep()``-ed. Leaving
    tab hygiene to each script is how 30 leaked tabs wedged the bridge
    WebSocket and held the desktop auto-update, and how Avery
    found his Mac carpeted in stale automation windows. A tab
    that is the DELIVERABLE — a checkout page opened for the human — is the
    exception the script declares with ``keep(page)``, never the default.
    """
    browser: Any
    context: Any
    owned_context: bool
    device: dict[str, Any]
    recorder: Any = None
    # stealth=True (open_bridge(stealth=True)): pages this run opens get the
    # script that removes automation markers, the window parks at a desktop size,
    # and ``human`` is a browser_stealth.Human: typing and clicks with varied timing.
    stealth: bool = False
    human: Any = None

    def watch(self, page: Any, *, auto: bool = False) -> Any:
        """Record ``page`` into this run's player card. Fail-open.

        Called for you (``auto=True``) on every page the automation opens;
        call it by hand only when you ADOPT a tab that was already open, or to
        put an earlier tab back on the card.

        THE CARD FOLLOWS ONE TAB. The recorder films one page at a
        time, and which page is the session's call:

        * an explicit ``watch(page)`` puts ``page`` on the card, including a
          tab this run already showed earlier (previously, a second
          watch of a seen page was a no-op, so an earlier tab could never be
          brought back);
        * ``hand_off(page)`` (and so ``keep``) PINS the card to the tab the
          human is given. Pages the run then opens on its own (``new_page``,
          popups) are still remembered and tracked for cleanup, but they
          do not take the card from the pinned tab; an explicit watch or a
          new hand_off moves the pin. Without a pin, the newest page the run
          opened is the one shown, as before.
        """
        rec = self.recorder
        if rec is None or page is None:
            return page
        try:
            seen = self._watched
        except AttributeError:
            seen = self._watched = []
        first = not any(p is page for p in seen)
        if first:
            seen.append(page)
        elif auto:
            return page  # an automatic re-watch never moves the card
        pin = self._live_pin()
        if auto and pin is not None and pin is not page:
            pass  # pinned elsewhere: tracked, not shown
        else:
            if not auto and pin is not None:
                self._pinned = page
            if getattr(self, "_shown", None) is not page:
                try:
                    rec.attach(page)
                    self._shown = page
                except Exception:  # noqa: BLE001 - a recording never breaks a run
                    log.debug("bridge: could not record a page", exc_info=True)
        if not first:
            return page  # screenshot already wrapped on the first watch
        try:
            # Stills ride the player, not the thread: a
            # script's own page.screenshot(path=…) checkpoints of a RECORDED
            # page are stills of this session, so register each with the run
            # as it is saved. recorder.still() takes only images saved into
            # the run's own directory — a downloaded ticket or cropped proof
            # is a deliverable and still posts in the thread.
            inner_shot = getattr(page, "screenshot", None)
            if callable(inner_shot):
                def _shot(*a: Any, **kw: Any) -> Any:
                    out = inner_shot(*a, **kw)
                    pth = kw.get("path")
                    if pth:
                        try:
                            rec.still(pth)
                        except Exception:  # noqa: BLE001
                            pass
                    return out

                page.screenshot = _shot  # type: ignore[method-assign]
        except Exception:  # noqa: BLE001 — unwrappable page: stills just post
            log.debug("bridge: page.screenshot not wrappable", exc_info=True)
        return page

    def _live_pin(self) -> Any:
        """The page the card is pinned to by ``hand_off``, or None. A pinned
        tab that has since closed releases the pin (fail-open)."""
        pin = getattr(self, "_pinned", None)
        if pin is None:
            return None
        try:
            is_closed = getattr(pin, "is_closed", None)
            if callable(is_closed) and is_closed():
                self._pinned = None
                return None
        except Exception:  # noqa: BLE001
            pass
        return pin

    def new_page(self) -> Any:
        """``context.new_page()`` that is already being recorded (and, on a
        stealth session, already cleared of automation markers)."""
        page = self.context.new_page()
        if self.stealth:
            try:
                from neo.domain import browser_stealth as _bs
                _bs.apply_bridge_page(page)
            except Exception:  # noqa: BLE001
                log.debug("bridge: stealth arm failed", exc_info=True)
        return self.watch(page, auto=True)

    def stash_window(self, page: Any) -> str:
        """Get the automation window out of the human's way — the ONE call a
        bridge script should make after opening a page.

        Which move is right depends on whether this run is being filmed, and
        a script should not have to know that. A RECORDED run parks the window
        small in a corner, because minimizing it stops Chrome compositing and
        the recording goes blank (see ``park_page_window``). An unrecorded run
        minimizes outright, which is tidier for the person.

        Returns what it did: "parked", "minimized" or "none".
        """
        size = (520, 380)
        if self.stealth:
            try:
                from neo.domain import browser_stealth as _bs  # noqa: WPS433
                size = _bs.BRIDGE_PARK_SIZE
            except Exception:  # noqa: BLE001
                pass
        if self.recorder is not None and park_page_window(page, self.browser,
                                                          size=size):
            return "parked"
        return "minimized" if minimize_page_window(page, self.browser) else "none"

    def _track_opened(self, page: Any, *, claim: bool = True) -> Any:
        """Remember that THIS run opened ``page``, so the session can close
        it when the run ends. Never tracks adopted tabs — those pre-existed
        the run, and whether they close is the adopter's call.

        ``claim``: also record it in the server's tab-ownership ledger,
        so the tab is closed for us if this job dies or times out
        before ``close_opened`` runs. Popups seen in a Playwright event
        handler pass ``claim=False`` (no sync CDP round-trip inside the
        handler); they are claimed at the run's next claim point."""
        if page is None:
            return page
        try:
            opened = self._opened
        except AttributeError:
            opened = self._opened = []
        if not any(p is page for p in opened):
            opened.append(page)
        if claim:
            for p in list(opened):
                self._claim_tab(p)
        return page

    def _claim_tab(self, page: Any) -> str | None:
        """POST the page's target to /api/browser-pane/<task>/owned-tabs as
        opened by this job (or this pid, for a raw script in a turn). Once
        per page; fail-open and quick — ownership is cleanup, never a gate
        on the run."""
        claimed = getattr(self, "_claimed", None)
        if claimed is None:
            claimed = self._claimed = {}
        if id(page) in claimed:
            return claimed[id(page)]
        task = _ledger_task()
        if not task or not _pane_auth_headers():
            return None
        tid = page_target_id(page)
        claimed[id(page)] = tid
        if not tid:
            return None
        try:
            url = page.url
        except Exception:  # noqa: BLE001
            url = ""
        dev = (getattr(self, "device", None) or {}).get("device_id")
        out = _pane_call("POST", f"/api/browser-pane/{int(task)}/owned-tabs",
                         {"target_id": tid, "device_id": dev, "url": url,
                          "pid": os.getpid(), "opened": True}, timeout=5.0)
        if not out.get("ok"):
            log.debug("bridge: tab claim refused: %s", out.get("error"))
        return tid

    def keep(self, page: Any) -> Any:
        """Mark ``page`` as the run's DELIVERABLE: a tab the human is meant
        to be left holding (the cart card's checkout page). Kept tabs survive
        ``finish()`` / ``close_bridge()``; every other tab the run opened
        closes with the run."""
        self._opened = [p for p in getattr(self, "_opened", [])
                        if p is not page]
        self.hand_off(page)
        # Kept is not forever: the ledger gives the tab a short
        # TTL that each human view restarts, then the sweep closes it.
        tid = (getattr(self, "_claimed", None) or {}).get(id(page))
        task = _ledger_task()
        if tid and task:
            _pane_call("POST", f"/api/browser-pane/{int(task)}/owned-tabs/{tid}/keep",
                       {"pid": os.getpid()}, timeout=5.0)
        return page

    def hand_off(self, page: Any, *, task_number: int | None = None,
                 platform: str | None = None, current: bool = True) -> str | None:
        """Give ``page`` to the THREAD: record its CDP target id
        against the task so the right-pane browser binds to exactly this tab
        — never a same-site tab of the human's — and pane_act(tab=...) can
        drive it. Returns the tab id, or None (no task / no turn token /
        the call failed: never fatal). ``keep()`` calls this.

        With ``current`` (the default) this tab also becomes the one the run's
        player card films, PINNED there: tabs the run opens afterwards on its
        own do not take the card from it (see ``watch``)."""
        if current and page is not None:
            self._pinned = page
            self.watch(page)
        task = task_number
        if task is None:
            try:
                from neo.core.config import env_get
                task = int(env_get("NEO_TASK_NUMBER") or 0) or None
            except ValueError:
                task = None
        if not task or not _pane_auth_headers():
            return None
        tid = page_target_id(page)
        if not tid:
            return None
        try:
            url = page.url
        except Exception:  # noqa: BLE001
            url = ""
        dev = (getattr(self, "device", None) or {}).get("device_id")
        out = _pane_call("POST", f"/api/browser-pane/{int(task)}/tabs",
                         {"target_id": tid, "url": url, "device_id": dev,
                          "platform": platform, "current": current}, timeout=10.0)
        return tid if out.get("ok") else None

    def close_opened(self) -> int:
        """Close every tab this run opened and did not ``keep()``.
        Idempotent and fail-open; returns how many actually closed."""
        pages, self._opened = list(getattr(self, "_opened", [])), []
        claimed = getattr(self, "_claimed", None) or {}
        task = _ledger_task() if claimed else None
        closed = 0
        for p in pages:
            tid = claimed.pop(id(p), None)
            gone = False
            try:
                is_closed = getattr(p, "is_closed", None)
                if callable(is_closed) and is_closed():
                    gone = True
                else:
                    p.close()
                    closed += 1
                    gone = True
            except Exception:  # noqa: BLE001 — a dead page is already gone
                pass
            if tid and task:
                # Released either way; closed=1 tells the sweep not to retry.
                _pane_call("DELETE", f"/api/browser-pane/{int(task)}/owned-tabs/{tid}"
                           f"?closed={1 if gone else 0}&pid={os.getpid()}", timeout=5.0)
        if closed:
            log.info("bridge: closed %d tab(s) the run opened", closed)
        return closed

    def finish(self, *, outcome: str = "done", error: str | None = None,
               video: str | None = None) -> None:
        """End the run: stop the recording (card leaves 'live') and close
        every tab it opened except ones ``keep()``-ed as deliverables."""
        rec = self.recorder
        if rec is not None:
            self.recorder = None
            try:
                rec.finish(video=video, outcome=outcome, error=error)
            except Exception:  # noqa: BLE001
                log.debug("bridge: could not finish the recording",
                          exc_info=True)
        self.close_opened()


def _auto_recorder(run_id: str | None, title: str | None,
                   attachments_dir: Any) -> Any:
    """Build the recorder a bridge run gets whether or not it asked for one.

    Defaults are chosen so the common case needs no arguments: frames land in
    the current task workspace's ``attachments/``, and the run id is derived
    from that workspace so every bridge step in a task shares ONE player card
    (the one-card-per-sequence rule in ``browser_recorder``) instead of
    stacking a card per script.
    """
    try:
        from neo.domain.browser_recorder import BrowserRecorder  # noqa: PLC0415
    except Exception:  # noqa: BLE001 — recorder unavailable: run unrecorded
        return None
    try:
        if attachments_dir is None:
            cwd = Path.cwd()
            attachments_dir = cwd / "attachments" if (cwd / "attachments").is_dir() \
                else (cwd if cwd.name == "attachments" else cwd / "attachments")
        attachments_dir = Path(attachments_dir)
        if not run_id:
            # ONE CARD PER TASK (Avery: "recorded the whole thing
            # even with pauses and breaks in one recording card"): an argless
            # run RESUMES the task's newest existing recording instead of
            # inventing a parallel id — a named run ('pens-3103') followed by
            # an unnamed step (a card-tap checkout open) used to make two
            # cards for one piece of work. Explicit run_id still separates
            # genuinely distinct work.
            try:
                from neo.domain.browser_recorder import run_of_manifest  # noqa: PLC0415
                mans = sorted(attachments_dir.glob("bw_*.json"),
                              key=lambda p: p.stat().st_mtime, reverse=True)
                for m in mans:
                    r = run_of_manifest(m.name)
                    if r:
                        run_id = r
                        break
            except Exception:  # noqa: BLE001 — fall through to the stem id
                pass
        if not run_id:
            stem = attachments_dir.parent.name or "bridge"
            run_id = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-") or "bridge"
        rec = BrowserRecorder(attachments_dir, run_id=run_id,
                              title=title or "Browser automation")
        atexit.register(_finish_quietly, rec)
        return rec
    except Exception:  # noqa: BLE001
        log.debug("bridge: could not start a recording", exc_info=True)
        return None


def _finish_quietly(rec: Any) -> None:
    """Never leave a card stuck on 'live' because a script forgot to finish."""
    try:
        rec.finish()
    except Exception:  # noqa: BLE001
        pass


def _close_opened_quietly(sess: BridgeSession) -> None:
    """Never leave a run's tabs on the person's Chrome because a script
    forgot to finish (the wedge: 30 leaked tabs killed the CDP
    WebSocket and deferred the desktop auto-update forever)."""
    try:
        sess.close_opened()
    except Exception:  # noqa: BLE001
        pass


def _new_page_own_window(context: Any, browser: Any, fallback: Any) -> Any:
    """A new page that forces Chrome to open a BRAND NEW OS window for the
    tab, instead of landing it in whatever window CDP picks by default.

    On the owner's real profile ``context`` is their one single browser
    context — shared by every window already open on their desktop — so a
    plain ``Target.createTarget`` (what ``context.new_page()`` does under
    the hood) can open the new tab in the window that already has OS focus:
    the one the person is actively using. The automation's own
    ``minimize_page_window`` call right after ``new_page()`` would then
    minimize the PERSON'S window while they type in it, because the new tab
    had opened inside it.

    ``Target.createTarget`` with ``newWindow: True`` is the CDP-level way to
    insist on a fresh window; Playwright's Python API has no public
    ``new_page(new_window=True))``, so this issues the raw CDP call on a
    browser-level session and captures the resulting Page via
    ``context.expect_page()``, which Playwright's own attach machinery
    resolves once the new target shows up. Best-effort: a Chrome build that
    refuses ``newWindow`` (or any other failure) falls back to ``fallback``
    — the UN-wrapped ``context.new_page`` captured by the caller, never
    ``context.new_page`` itself (which, by the time this runs, IS this
    wrapper — calling it back would recurse forever).
    """
    try:
        bcdp = browser.new_browser_cdp_session()
    except Exception:  # noqa: BLE001
        return fallback()
    # ``background`` + ``focus: False``: the new
    # window must not take focus from the window the human is typing in.
    # bridge.js launches Chrome with --disable-backgrounding-occluded-windows
    # and --disable-renderer-backgrounding, so a background window still
    # renders (screencast frames, screenshots). An older Chrome that rejects
    # ``focus`` gets the same call without it.
    for params in ({"url": "about:blank", "newWindow": True, "background": True,
                    "focus": False},
                   {"url": "about:blank", "newWindow": True, "background": True}):
        try:
            with context.expect_page(timeout=10_000) as pinfo:
                bcdp.send("Target.createTarget", params)
            return pinfo.value
        except Exception:  # noqa: BLE001
            log.debug("bridge: createTarget %s refused", sorted(params), exc_info=True)
    try:
        return fallback()
    except Exception:  # noqa: BLE001
        log.debug("bridge: newWindow target create failed, falling back to "
                  "context.new_page()", exc_info=True)
        return fallback()
    finally:
        try:
            bcdp.detach()
        except Exception:  # noqa: BLE001
            pass


def _autowatch(session: BridgeSession) -> None:
    """Make recording AND tab ownership the default, not an opt-in the
    author can forget.

    Two hooks, both fail-open:

    * ``context.new_page`` is wrapped, so EVERY existing caller that opens a
      tab the normal way (``sess.context.new_page()``) is recorded with no
      code change at all — and tracked as the run's own tab, so the session
      closes it when the run ends. This is the hook that matters — it is how
      almost every automation gets its page.

      On the OWNER's real profile (``owned_context`` False — their live
      Chrome, shared with whatever windows they already have open) this also
      routes through ``_new_page_own_window`` instead of a plain
      ``context.new_page()``, so the new tab always gets its own fresh
      window and never lands in — and later gets minimized along with — a
      window the person is actively using. An isolated context created for
      a shared device (``owned_context`` True) doesn't need this: nothing
      of the human's lives in that context to begin with.
    * ``context.on("page")`` picks up POPUPS, but only a page whose
      ``opener()`` is one of ours. On the owner's real profile the same
      event also fires for tabs the HUMAN opens next to the automation;
      those have no opener of ours and must never be filmed into a task
      thread nor closed by us.
    """
    ctx = session.context
    try:
        inner = ctx.new_page
        shared_profile = not session.owned_context

        def _new_page(*a, **kw):
            if shared_profile and not a and not kw:
                page = _new_page_own_window(ctx, session.browser, inner)
            else:
                page = inner(*a, **kw)
            return session.watch(session._track_opened(page), auto=True)

        ctx.new_page = _new_page       # type: ignore[assignment]
    except Exception:  # noqa: BLE001 — not patchable: explicit watch() still works
        log.debug("bridge: context.new_page not wrappable", exc_info=True)
    try:
        def _on_page(page: Any) -> None:
            try:
                opener = page.opener()
            except Exception:  # noqa: BLE001
                return
            ours = list(getattr(session, "_watched", [])) \
                + list(getattr(session, "_opened", []))
            if opener is not None and any(p is opener for p in ours):
                session.watch(session._track_opened(page, claim=False),
                              auto=True)

        ctx.on("page", _on_page)
    except Exception:  # noqa: BLE001 — fake/odd contexts have no .on
        log.debug("bridge: context has no page event", exc_info=True)


def open_bridge(pw: Any, *, requester: str | None,
                storage_state: Any = None, record: bool = True,
                run_id: str | None = None, title: str | None = None,
                attachments_dir: Any = None,
                device_id: str | None = None,
                stealth: bool = False,
                pinned_wait_secs: float | None = None) -> BridgeSession | None:
    """Connect a Playwright run to the requester's device — their own, or
    one shared with them — and hand back a context that is THEIRS.

    Previously, every bridge run read the single legacy bridge file
    (the primary user's Mac) and drove ``browser.contexts[0]``: the owner's
    live Chrome profile, logins and all, for whoever's turn it was. The
    device registry (owner, device_shares) existed and was never consulted
    here. Now:

      * no device the requester owns/was granted → None (the caller falls
        back to a server browser or refuses) — never another person's box;
      * the OWNER's own device → their real profile, as before: their
        logged-in Chrome is their session;
      * a SHARED device → a fresh isolated context on that Chrome, seeded
        only with the requester's OWN saved session (``storage_state``) —
        the machine and its IP are borrowed, the owner's cookies are not.

    ``device_id`` PINS the run to one machine — pass the connection's own
    recorded device (``SocialBrowserConfig.device_id``) when the caller knows
    it. A session lives in exactly one Chrome profile, so with two paired
    Macs online, "whichever heartbeated last" is a coin flip: someone
    connects a site on one Mac, and the next
    bridge run lands signed-out on the other. Pinned and unreachable
    raises ``PinnedDeviceOffline`` — it NEVER degrades to another box, which
    is ``devices.runtime_for``'s documented contract and the entire point of
    recording a pin in the first place.

    THE RUN RECORDS ITSELF: any browser automation that is part of a task
    shows as a live card and is recorded. Recording used to be three things a script had to remember — build a
    ``BrowserRecorder``, ``attach`` it to the page, and finish it — so a run
    that skipped any of them was invisible: the person who asked for the work
    watched a browser they could not see, on a Mac they were sitting at. The
    recorder now comes WITH the browser. Getting a page is the choke point
    every automation passes through, so that is where the card is armed:
    ``open_bridge`` opens the player card the moment it connects (the card
    posts itself from ``BrowserRecorder.__init__``), wraps ``new_page`` so
    tabs record without a line of script, and registers an ``atexit`` finish
    so a card never hangs on "live" because a run died.

    ``stealth=True`` is for sites that react to input timing (Amazon): see the
    BRIDGE PATH section of ``neo/domain/browser_stealth.py``. It leaves the
    browser's own values alone, removes automation markers from the pages
    this run opens and hands back ``session.human`` for input with varied timing.

    A pinned device that is merely QUIET (heard from, but not in the last
    few minutes — macOS naps the heartbeat) is waited for up to
    ``pinned_wait_secs`` (default ``devices.PINNED_WAIT_SECS``, env
    NEO_PINNED_DEVICE_WAIT_SECS) before refusing. This BLOCKS the calling
    thread; every caller uses sync Playwright, which cannot run on an
    asyncio loop thread anyway. Pass 0 to refuse immediately.

    Pass ``record=False`` to opt out, or ``run_id``/``title`` to name the
    card. An ADOPTED tab — one already open, which no hook can see — is the
    one case still worth a line: ``session.watch(page)``.
    """
    waited = {"secs": 0.0}

    def _refuse(reason: str | None = None) -> None:
        """A pin exists but can't be honored — raise rather than hand the
        caller an ambiguous None it might fall back from onto another box."""
        if device_id is None:
            return
        label = None
        try:
            from neo.core import devices as _dv2  # noqa: WPS433
            d = _dv2.find_device(requester, device_id)
            label = (d or {}).get("label")
        except Exception:  # noqa: BLE001
            pass
        w = int(round(waited["secs"]))
        waited_txt = (f" after waiting {w}s for it to check in" if w > 0
                      else " (did not wait)")
        raise PinnedDeviceOffline(
            f"this session was connected on {label or device_id!r}, which "
            f"is offline{' (' + reason + ')' if reason else ''}{waited_txt} — "
            "start the Neo app there, or reconnect this session on another "
            "device."
        )

    try:
        from neo.core import devices as _dv
        if device_id is None:
            rt = _dv.runtime_for(requester, device_id=None)
        else:
            wait = (_dv.PINNED_WAIT_SECS if pinned_wait_secs is None
                    else max(0.0, float(pinned_wait_secs)))
            t0 = time.monotonic()
            try:
                rt = _dv.runtime_for(requester, device_id=device_id,
                                     wait_secs=wait)
            finally:
                waited["secs"] = time.monotonic() - t0
    except Exception:  # noqa: BLE001 — registry unavailable = no device
        log.warning("bridge: device registry unavailable", exc_info=True)
        _refuse("device registry unavailable")
        return None
    if not rt or not rt.get("cdp_url"):
        _refuse()
        return None
    # The desktop app's CDP gate (0.8.0+) demands the bearer token it sent on
    # its heartbeat; an older app's open port takes no header ({}).
    try:
        cdp_hdrs = _dv.cdp_headers(rt["cdp_url"], rt.get("device_id"))
    except Exception:  # noqa: BLE001
        cdp_hdrs = {}
    # Only a sealed app's beat carries a token; a legacy one keeps the exact
    # call shape it always had.
    hdr_kw: dict[str, Any] = {"headers": cdp_hdrs} if cdp_hdrs else {}
    ws_url = (_bridge_ws_endpoint(rt["cdp_url"], cdp_hdrs) if cdp_hdrs
              else _bridge_ws_endpoint(rt["cdp_url"]))
    if not ws_url:
        _refuse()
        return None
    try:
        browser = pw.chromium.connect_over_cdp(
            browser_door.device_ws(ws_url), timeout=15000, **hdr_kw)
    except Exception:  # noqa: BLE001 — tunnel up, Chrome not answering
        _refuse("its tunnel is up but Chrome isn't answering")
        return None
    try:
        if rt["is_owner"]:
            ctxs = browser.contexts
            context = ctxs[0] if ctxs else browser.new_context()
            owned = False
        else:
            kwargs: dict[str, Any] = {}
            if storage_state is not None:
                kwargs["storage_state"] = storage_state
            context = browser.new_context(**kwargs)
            owned = True
            log.info(
                "bridge: %s runs on %s's device %r in an ISOLATED context (%s)",
                rt["requester"], rt["owner_email"], rt.get("label"),
                "their own saved session" if storage_state is not None
                else "no saved session — they must connect their own",
            )
    except Exception:  # noqa: BLE001
        try:
            browser.close()
        except Exception:  # noqa: BLE001
            pass
        return None
    session = BridgeSession(browser=browser, context=context,
                            owned_context=owned, device=rt)
    if stealth:
        try:
            from neo.domain import browser_stealth as _bs  # noqa: WPS433
            session.stealth = True
            session.human = _bs.Human()
        except Exception:  # noqa: BLE001 — degrade to a plain run, loudly
            log.warning("bridge: stealth requested but unavailable",
                        exc_info=True)
    # Backstop for a script that exits without finish()/close_bridge(): close
    # its tabs at interpreter exit (registered FIRST, so LIFO runs it after
    # the recorder's own finish backstop). Best-effort — if Playwright
    # already shut down, the closes fail silently and tools/bridge_tab_gc.py
    # is the broom.
    atexit.register(_close_opened_quietly, session)
    if record:
        session.recorder = _auto_recorder(run_id, title, attachments_dir)
    # Hook new_page/popup tracking even when unrecorded: tab OWNERSHIP (close
    # what the run opened) must not depend on whether a recorder came up.
    _autowatch(session)
    return session


def _foreign_tabs_share_window(browser: Any, window_id: Any,
                               mine_target_id: str | None) -> bool:
    """True if any OTHER page target lives in ``window_id`` — minimizing it
    would also minimize a tab this run never opened. FAILS CLOSED: if this
    can't be verified (no browser handle, Chrome refuses the calls), assume
    the window IS shared rather than risk minimizing it.

    This is the guard a window-reuse bug skipped:
    ``ctx.new_page()`` on a person's own live Chrome profile can land the new
    tab in whatever window CDP picks — the one already in front, i.e. the
    one the person is using — and the old code minimized that window
    unconditionally. Opening automation pages in their own fresh window
    (see ``_new_page_new_window``) is the real fix; this is the backstop for
    any path that still hands this function a page in a shared window.
    """
    if browser is None:
        return True
    try:
        bcdp = browser.new_browser_cdp_session()
    except Exception:  # noqa: BLE001
        return True
    try:
        targets = bcdp.send("Target.getTargets").get("targetInfos", [])
        for t in targets:
            if t.get("type") != "page":
                continue
            tid = t.get("targetId")
            if not tid or tid == mine_target_id:
                continue
            try:
                w = bcdp.send("Browser.getWindowForTarget", {"targetId": tid})
            except Exception:  # noqa: BLE001 — can't place this one target;
                continue       # don't let an unrelated tab's error block us
            if w.get("windowId") == window_id:
                return True
        return False
    except Exception:  # noqa: BLE001
        return True
    finally:
        try:
            bcdp.detach()
        except Exception:  # noqa: BLE001
            pass


def minimize_page_window(page: Any, browser: Any = None) -> bool:
    """Minimize the OS window that ``page`` lives in — bridge Chrome only.

    A page created over CDP on a person's real desktop Chrome opens a real
    window, and macOS/Windows shove it in front of whatever they were doing —
    every automation step yanked focus. Minimizing right
    after creation keeps the machine usable while the run stays watchable on
    demand: the Dock/taskbar restores the window, and the live browser card
    in the thread is the primary viewer anyway. Best-effort by design — a
    run must never fail over window dressing, and on a headless server
    browser there is no window to move (the calls just no-op/raise).

    REFUSES to minimize a window that also holds a tab this run did not
    open (``_foreign_tabs_share_window``) — minimizing "the automation's
    window" is only safe when every tab in it is the automation's (Avery:
    automation reusing his own frontmost window minimized it
    while he was typing in it).
    """
    cdp = None
    try:
        cdp = page.context.new_cdp_session(page)
        win = cdp.send("Browser.getWindowForTarget")
        window_id = win["windowId"]
        try:
            mine = cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        except Exception:  # noqa: BLE001
            mine = None
        b = browser or page.context.browser
        if _foreign_tabs_share_window(b, window_id, mine):
            log.info("bridge: window %r holds a tab this run didn't open — "
                      "refusing to minimize it", window_id)
            return False
        cdp.send(
            "Browser.setWindowBounds",
            {"windowId": window_id, "bounds": {"windowState": "minimized"}},
        )
        return True
    except Exception:  # noqa: BLE001
        # Some Chrome builds refuse Browser.* on a page session — retry at
        # browser level with the explicit target id.
        try:
            tid = cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
            b = browser or page.context.browser
            bcdp = b.new_browser_cdp_session()
            try:
                win = bcdp.send("Browser.getWindowForTarget", {"targetId": tid})
                window_id = win["windowId"]
                if _foreign_tabs_share_window(b, window_id, tid):
                    log.info("bridge: window %r holds a tab this run didn't "
                              "open — refusing to minimize it", window_id)
                    return False
                bcdp.send(
                    "Browser.setWindowBounds",
                    {"windowId": window_id,
                     "bounds": {"windowState": "minimized"}},
                )
            finally:
                bcdp.detach()
            return True
        except Exception:  # noqa: BLE001
            return False
    finally:
        try:
            if cdp is not None:
                cdp.detach()
        except Exception:  # noqa: BLE001
            pass


def _set_window_bounds(cdp: Any, window_id: int, bounds: dict) -> None:
    """``Browser.setWindowBounds``, normalising state first.

    Chrome refuses geometry on a window that is minimized/maximized, so the
    state is set on its own before the rectangle.
    """
    cdp.send("Browser.setWindowBounds",
             {"windowId": window_id, "bounds": {"windowState": "normal"}})
    cdp.send("Browser.setWindowBounds", {"windowId": window_id, "bounds": bounds})


def park_page_window(page: Any, browser: Any = None,
                     size: tuple[int, int] = (520, 380)) -> bool:
    """Shrink ``page``'s window into a screen corner INSTEAD of minimizing it.

    A minimized macOS Chrome window is not composited, and Chrome only emits
    ``Page.screencastFrame`` for composited frames. So ``minimize_page_window``
    silently kills the run's recording one line after ``new_page()`` armed it:
    the recorder captures the blank about:blank frame in between and then
    nothing, for the rest of the run. Measured over the bridge —
    identical workload, only the window state differing: 55 frames visible,
    3 minimized, 23 again once restored. Seventeen cards on an earlier task are one
    white frame each because of this (Avery: "why didn't the recording work i
    can't check it").

    There is NO capture path off a minimized window to fall back on:
    ``Page.captureScreenshot`` against one does not return blank, it NEVER
    RETURNS (the "screenshots over the bridge hang" folklore is this same
    bug), and ``fromSurface: false`` — the headless escape hatch — is refused
    outright by headful Chrome ("Unable to capture screenshot"). A recorded
    run therefore has to leave its window composited, and the most we can do
    for the human is make it small and push it into a corner.

    Strictly on-screen by construction: an off-screen origin is not a safe
    alternative — parking a window at left=-2400 on a Mac mini closed the
    target outright (same session). Best-effort like its sibling; a run must
    never fail over window dressing.
    """
    cdp = None
    try:
        w, h = int(size[0]), int(size[1])
        try:
            avail = page.evaluate(
                "() => [screen.availWidth, screen.availHeight,"
                " screen.availLeft || 0, screen.availTop || 0]")
            aw, ah, al, at = (int(v) for v in avail)
        except Exception:  # noqa: BLE001 — no screen metrics: assume 1280x800
            aw, ah, al, at = 1280, 800, 0, 0
        w, h = min(w, max(240, aw - 40)), min(h, max(200, ah - 40))
        # Bottom-right, a margin in from the edges — wholly inside the screen.
        left, top = max(al, al + aw - w - 12), max(at, at + ah - h - 12)
        cdp = page.context.new_cdp_session(page)
        win = cdp.send("Browser.getWindowForTarget")
        _set_window_bounds(cdp, win["windowId"],
                           {"left": left, "top": top, "width": w, "height": h})
        return True
    except Exception:  # noqa: BLE001
        try:
            tid = cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
            b = browser or page.context.browser
            bcdp = b.new_browser_cdp_session()
            try:
                win = bcdp.send("Browser.getWindowForTarget", {"targetId": tid})
                _set_window_bounds(bcdp, win["windowId"],
                                   {"left": left, "top": top,
                                    "width": w, "height": h})
            finally:
                bcdp.detach()
            return True
        except Exception:  # noqa: BLE001
            return False
    finally:
        try:
            if cdp is not None:
                cdp.detach()
        except Exception:  # noqa: BLE001
            pass


def restore_page_window(page: Any, browser: Any = None) -> bool:
    """Un-minimize and surface the OS window ``page`` lives in.

    The inverse of ``minimize_page_window``, for the one case where the HUMAN
    asked for the window: a cart card's open-checkout tap, or any card button
    whose whole point is "show me this tab". Automation runs minimize the
    window so it can't steal focus — which means ``bring_to_front()`` alone is
    not enough afterwards: it switches the ACTIVE TAB inside a window still
    minimized in the Dock, and the person who clicked "open" sees nothing
    happen. Best-effort like its twin — never fail a send
    over window dressing.
    """
    restored = False
    cdp = None
    try:
        cdp = page.context.new_cdp_session(page)
        win = cdp.send("Browser.getWindowForTarget")
        cdp.send(
            "Browser.setWindowBounds",
            {"windowId": win["windowId"], "bounds": {"windowState": "normal"}},
        )
        restored = True
    except Exception:  # noqa: BLE001 — retry at browser level (same as minimize)
        try:
            tid = cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
            b = browser or page.context.browser
            bcdp = b.new_browser_cdp_session()
            try:
                win = bcdp.send("Browser.getWindowForTarget", {"targetId": tid})
                bcdp.send(
                    "Browser.setWindowBounds",
                    {"windowId": win["windowId"],
                     "bounds": {"windowState": "normal"}},
                )
                restored = True
            finally:
                bcdp.detach()
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            if cdp is not None:
                cdp.detach()
        except Exception:  # noqa: BLE001
            pass
    try:
        page.bring_to_front()
        restored = True
    except Exception:  # noqa: BLE001
        pass
    return restored


def page_target_id(page: Any) -> str | None:
    """The CDP target id of ``page`` — the stable id a thread's tab goes by
    (pane_status()["tabs"][i]["id"])."""
    try:
        c = page.context.new_cdp_session(page)
    except Exception:  # noqa: BLE001
        return None
    try:
        return ((c.send("Target.getTargetInfo") or {}).get("targetInfo") or {}).get("targetId")
    except Exception:  # noqa: BLE001
        return None
    finally:
        try:
            c.detach()
        except Exception:  # noqa: BLE001
            pass


def _ledger_task() -> int | None:
    """The task a tab claim is filed under: the turn's ``NEO_TASK_NUMBER``,
    else the one the job credential names (routing only — the server checks
    the credential's own task)."""
    try:
        from neo.core.config import env_get
        t = int(env_get("NEO_TASK_NUMBER") or 0)
        if t:
            return t
    except (ValueError, Exception):  # noqa: BLE001
        pass
    tok = os.environ.get("NEO_JOB_TOKEN") or ""
    if tok:
        try:
            from neo.core import job_credential as _jc
            return _jc.peek_task(tok)
        except Exception:  # noqa: BLE001
            return None
    return None


def _pane_auth_headers() -> dict:
    """The loopback auth header for a pane call: a detached job's own
    credential (``NEO_JOB_TOKEN`` — pane-only, vault fills
    server-side, audited, revoked when the job ends) when present, else the
    turn's token. {} when neither is set."""
    from neo.core import job_credential as _jc
    job = _jc.current_token()  # re-read per call: a rearm refreshes env.json
    if job:
        return {"X-Neo-Job-Token": job}
    tok = os.environ.get("NEO_TURN_TOKEN") or ""
    return {"X-Neo-Turn-Token": tok} if tok else {}


_NO_TOKEN = "no turn token (and no NEO_JOB_TOKEN)"


def _pane_call(method: str, path: str, payload: dict | None = None, *,
               timeout: float = 30.0) -> dict:
    """One loopback call to the pane API AS the turn's requester."""
    import urllib.error
    import urllib.request
    auth = _pane_auth_headers()
    if not auth:
        return {"ok": False, "error": _NO_TOKEN}
    port = os.environ.get("VULCAN_PORT") or "8443"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={**auth, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 — loopback
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:200]}


def pane_switch(task_number: int, tab: str) -> dict:
    """Make thread tab ``tab`` (an id from pane_status()["tabs"]) the
    current one: the pane shows it and steps without ``tab=`` go there."""
    return _pane_call("POST", f"/api/browser-pane/{int(task_number)}/tabs/{tab}/switch")


def pane_close_tab(task_number: int, tab: str) -> dict:
    """Close ONE of the thread's tabs now; its siblings stay open. (Tabs the
    thread stops touching close on their own after 3h — the dead hand.)"""
    return _pane_call("DELETE", f"/api/browser-pane/{int(task_number)}/tabs/{tab}")


def pane_status(task_number: int, *, timeout: float = 10.0) -> dict:
    """What the requester's browser pane in ``task_number`` shows, read over
    loopback AS the turn's requester (X-Neo-Turn-Token). {"open": False}
    on anything unexpected — the pane is a convenience, never a hard dep.

    Tabs: ``tab_id``/``tab_url`` is the tab the pane is bound to,
    ``tabs`` the thread's tabs in the browser the pane is streaming (id, url,
    title, active, shown), ``other_tabs`` the ones it still owns on ANOTHER
    device (e.g. before a "Runs on" switch: reachable only with an explicit
    ``tab=``, never the default), and
    ``tab_gone`` the last one that went away and why — a gone tab is gone:
    say so, never pick another by URL. ``device``/``device_id``/``runtime`` are
    the browser the pane is streaming right now — the same one its "Running
    on" line names; a pane_act answering 503 ``pane_connecting``
    means the pane is mid-switch: retry in a few seconds. Reading this touches every tab (the
    3h dead hand starts over). ``BridgeSession.keep(page)`` hands a bridge
    page to the thread; ``pane_close_tab`` closes one tab, never a sibling."""
    import urllib.request
    auth = _pane_auth_headers()
    if not auth:
        return {"open": False, "error": _NO_TOKEN}
    port = os.environ.get("VULCAN_PORT") or "8443"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/browser-pane/{int(task_number)}",
        headers=dict(auth))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 — loopback only
            return json.loads(r.read().decode() or "{}")
    except Exception as e:  # noqa: BLE001
        return {"open": False, "error": str(e)[:200]}


def pane_act(task_number: int, action: str, *, timeout: float = 60.0,
             **args: Any) -> dict:
    """Take ONE step in the requester's right-pane browser, WHATEVER its
    runtime (a server-runtime pane used to be unreachable).

    ``action`` is goto(url) | click(selector= | text= | nx=,ny=) |
    type(text, selector=, clear=True to REPLACE the field's text — plain
    type appends) | key(key) | back | forward | reload | wait(ms) |
    read (page text + visible controls) | screenshot (jpeg_b64) |
    download(click= | selector= | text=, save_as=, wait=) (click a Download
    control; the file is saved into the task's attachments/ and the answer is
    {ok, filename, bytes, path, source}) |
    vault_fill(entry_id, field="both"|"username"|"password") |
    vault_otp(entry_id, submit=False) | vault_signin(entry_id) |
    vault_card_fill(entry_id) (a kind="card" entry: number/exp/cvc/name and
    billing zip; answers only per-field booleans and NEVER presses Place
    order / Pay / Buy — that tap is always the human's) (ids from the
    redacted GET /api/vault list). ``platform=`` aims the step at one session
    of the task — "web" (the link pane) or a connect-card sign-in such as
    "linkedin"; pane_status()["sessions"] lists them, and absent it goes to
    the newest. The vault
    steps fill from the requester's OWN vault server-side and return only
    filled_username/filled_password/filled_otp — use them instead of
    reveal + type, which drags plaintext through the turn. The human
    holds the wheel: until they tap "Let Neo drive" this returns
    {"ok": False, "error": "human_driving"} and the pane asks them; pass
    ``wait_for_control=<secs>`` (<=120) to wait for that tap and ``why=``
    to say what for. ``tab=<id>`` (from pane_status()["tabs"]) aims the step
    at one of the THREAD's tabs — absent, its current tab; a step in a tab
    the human is not looking at runs in the background without the wheel,
    and every vault rule still holds. ``action="switch", tab=<id>`` makes
    that tab current; ``action="new_tab", url=...`` opens another task tab
    (background, never the human's; ``current=True`` also shows it).
    With NO pane open, ``goto`` and ``new_tab`` start a session browser
    themselves with Neo holding the wheel — no tap needed.
    PASSKEYS: ``passkey_register`` arms a Neo virtual
    authenticator in the pane for 10 min; the human then runs the site's own
    "add a passkey" flow there and a Save bar offers to keep it (a
    kind="passkey" vault entry; Neo never sees or prints the key).
    ``passkey_use(entry_id)`` lets this pane use that ONE passkey on hosts
    its rp_id covers (pane_pilot with that id does it for you);
    ``passkey_status`` / ``passkey_stop``. Answers carry ids and booleans.
    Loopback, as the turn's requester only."""
    import urllib.error
    import urllib.request
    auth = _pane_auth_headers()
    if not auth:
        return {"ok": False, "error": _NO_TOKEN}
    port = os.environ.get("VULCAN_PORT") or "8443"
    body = json.dumps({"action": action, **args}).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/browser-pane/{int(task_number)}/act",
        data=body, method="POST",
        headers={**auth, "Content-Type": "application/json"})
    wait = float(args.get("wait_for_control") or 0)
    try:
        with urllib.request.urlopen(req, timeout=timeout + wait) as r:  # noqa: S310 — loopback
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:200]}


def list_requester_tabs(timeout: float = 10.0) -> list[dict]:
    """Every browser tab the turn's requester owns across ALL their threads
    and devices, newest first: id, task, url, title, runtime,
    device_id, platform. Read over loopback AS the turn's requester; [] on
    anything unexpected. Claim one into this thread with ``attach_tab``."""
    import urllib.request
    auth = _pane_auth_headers()
    if not auth:
        return []
    port = os.environ.get("VULCAN_PORT") or "8443"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/browser-tabs",
        headers=dict(auth))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 — loopback only
            out = json.loads(r.read().decode() or "{}")
    except Exception:  # noqa: BLE001
        return []
    tabs = out.get("tabs") if isinstance(out, dict) else None
    return tabs if isinstance(tabs, list) else []


def attach_tab(task_number: int, tab_id: str, *, timeout: float = 60.0) -> dict:
    """Bind one of the requester's tabs from ANOTHER of their threads
    (an id from ``list_requester_tabs()``) to this thread's pane and make it
    current; then drive it with ``pane_act`` as usual. Answers {ok, attached,
    from_task}; a tab that is not the requester's own is
    {"error": "tab_unknown"}. Loopback, as the turn's requester only."""
    return pane_act(task_number, "attach", tab_id=tab_id, timeout=timeout)


def pane_pilot(task_number: int, goal: str, vault_entry_id: str | None = None, *,
               platform: str | None = None, tab: str | None = None, max_steps: int = 25,
               deadline_s: float = 120.0, wait_for_control: float = 0,
               timeout: float | None = None, background: bool = False,
               url: str | None = None) -> dict:
    """Hand a WHOLE multi-step pane job to Pane Pilot in one call
    instead of chaining pane_act — e.g.
    ``pane_pilot(3894, "Sign in", vault_entry_id="<id>")`` runs the entire
    Microsoft/Google/generic login (username, password, authenticator code,
    "Stay signed in?") server-side: a deterministic macro types, a small fast
    model confirms every step (and takes over when a step looks wrong or the
    page is unknown; secrets reach it only as "<filled n chars>"). If the
    checker can't answer, the run STOPS. Answers {ok, steps, model_ms,
    final_url, summary, needs_human, elapsed_s}; ``needs_human`` carries the
    page's own words (a CAPTCHA, an approval prompt, "Your account or
    password is incorrect") or "human_driving" when the requester holds the
    wheel (pass ``wait_for_control=<secs>`` to wait for their tap). Never
    clicks Pay/Buy/Place order/Delete account. Loopback, as the turn's
    requester; ``vault_entry_id`` must be their own.

    ``background=True`` (the chat must never block on the pane)
    returns at once with {ok, background, pilot_run: {id, goal, state}}; the
    run continues server-side and its outcome arrives in this thread as a
    NEW turn ("Pane Pilot finished/stopped ..."). Tell the user what it is
    doing and end the turn — don't poll. ``pane_status()["pilot_run"]``
    shows it (state running|retrying|waiting_on_you|resumed|done|failed, result); a second background run
    while one is going answers {"error": "pilot_running"}.

    NO PANE NEEDED: when the requester has no pane
    open in this task, the pilot STARTS a session browser itself (on the
    device the pane's "auto" picker would choose, else the server browser),
    opened at ``url`` when given, with Neo holding the wheel from the start;
    the requester can open the pane to watch or take over. Vault steps run
    with the ``vault_entry_id`` passed here; without one, at a sign-in wall
    the pilot may use the requester's OWN Neo-vault login for that site
    (exactly one match; Bitwarden imports are ask-first), else it stops.

    SIGN-IN WALLS AND MODEL OUTAGES: a wall the
    pilot recognises from the URL/page (Google "Verify it's you",
    login.microsoftonline.com, a password / 2FA / CAPTCHA form) answers
    ``needs_human`` = the ask AND ``wall`` = {kind, site, ask, url}. In the
    background it posts a one-tap "pane" card (cards/pane.md), pushes the
    requester, WATCHES the pane and, once the page leaves the wall, carries
    the goal on itself — pilot_run.state running → waiting_on_you → resumed
    → done. A model that doesn't answer is retried, then the fallback model;
    still nothing → ``error="pilot_model_unavailable"``, ``needs_human=None``:
    retry later, never ask the human."""
    import urllib.error
    import urllib.request
    auth = _pane_auth_headers()
    if not auth:
        return {"ok": False, "error": _NO_TOKEN}
    port = os.environ.get("VULCAN_PORT") or "8443"
    payload: dict[str, Any] = {"goal": goal, "max_steps": max_steps,
                               "deadline_s": deadline_s,
                               "wait_for_control": wait_for_control, "why": goal}
    if vault_entry_id:
        payload["vault_entry_id"] = vault_entry_id
    if platform:
        payload["platform"] = platform
    if tab:
        payload["tab"] = tab  # pilot switches the pane to it first
    if background:
        payload["background"] = True
    if url:
        payload["url"] = url
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/browser-pane/{int(task_number)}/pilot",
        data=json.dumps(payload).encode(), method="POST",
        headers={**auth, "Content-Type": "application/json"})
    budget = timeout if timeout is not None else (
        30.0 if background else deadline_s + float(wait_for_control or 0) + 75)
    try:
        with urllib.request.urlopen(req, timeout=budget) as r:  # noqa: S310 — loopback
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode() or "{}")
        except Exception:  # noqa: BLE001
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)[:200]}


def adopt_pane(pw: Any, *, requester: str, task_number: int,
               title: str | None = None) -> tuple[BridgeSession, Any] | None:
    """Drive the SAME tab the requester has open in this task's right-pane
    browser ("click the link and it opens in a browser
    pane that it can also control and drive and we can co work in it").

    Binds by the pane's TAB ID (its CDP target id), not by URL:
    two same-site tabs — or the human's own tab on the same page — are
    never confused. A pane with no tab id falls back to an exact-URL match.

    Returns ``(sess, page)`` — the page is already ``sess.watch``-ed so the
    run records — or None when there is nothing to co-drive: no open pane,
    or the pane runs on this server's Chromium (runtime "server") — drive
    that one step by step with ``pane_act`` instead (it works for both). Only an EXACT current-URL match is adopted, never a
    same-site guess: on the owner's real profile a near match is one of
    their own unrelated tabs. The pane's tab is the human's; it is never
    closed by ``sess.finish()`` (adopted tabs are left alone)."""
    st = pane_status(task_number)
    if not st.get("open") or st.get("runtime") != "desktop" or not st.get("url"):
        return None
    try:
        sess = open_bridge(pw, requester=requester, title=title,
                           device_id=st.get("device_id") or None)
    except PinnedDeviceOffline:
        return None
    if sess is None:
        return None
    want = st["url"]
    want_id = st.get("tab_id")
    contexts = list(getattr(sess.browser, "contexts", None) or [sess.context])
    for ctx in contexts:
        for page in reversed(list(getattr(ctx, "pages", []) or [])):
            if want_id:
                if page_target_id(page) != want_id:
                    continue
            elif getattr(page, "url", None) != want:
                continue
            sess.watch(page)
            return sess, page
    close_bridge(sess)
    return None


def close_bridge(sess: BridgeSession | None, page: Any = None) -> None:
    if sess is None:
        return
    try:
        # Every tab this run opened and did not keep() — passing page=None no
        # longer leaves the run's tabs on the device (the old
        # leak: each automation left its tab, until the pile wedged the CDP
        # WebSocket). A tab meant to be LEFT for the human is declared with
        # sess.keep(page) before closing the bridge.
        sess.close_opened()
    except Exception:  # noqa: BLE001
        pass
    try:
        if sess.owned_context:
            sess.context.close()          # ours: the whole isolated context
        elif page is not None:
            page.close()                  # theirs: only the tab we opened
    except Exception:  # noqa: BLE001
        pass
    try:
        sess.browser.close()              # connected-over-CDP: disconnects only
    except Exception:  # noqa: BLE001
        pass


def _bridge_ws_endpoint(cdp_url: str,
                        headers: dict[str, str] | None = None) -> str | None:
    """Resolve the bridge Chrome's browser-level WS endpoint THROUGH the
    tunnel: Chrome's /json/version advertises ws://localhost:9222/…, so keep
    only the PATH and graft the tunnel's host/scheme onto it (same fix as
    the web app's _desktop_ws_endpoint). Returns None when the tunnel
    is unreachable — that IS the liveness probe. ``headers`` carries the
    gate's bearer token (devices.cdp_headers); without it a sealed bridge
    answers 401, which reads as unreachable."""
    import urllib.request
    from urllib.parse import urlparse

    base = str(cdp_url or "").rstrip("/")
    if not base:
        return None
    try:
        req = urllib.request.Request(base + "/json/version",
                                     headers=dict(headers or {}))
        with browser_door.device_get(req, timeout=8) as r:
            info = json.load(r)
    except Exception:  # noqa: BLE001
        return None
    ws = str(info.get("webSocketDebuggerUrl") or "")
    if not ws:
        return None
    b = urlparse(base)
    if not urlparse(ws).path.startswith("/"):
        return None     # joined to the host it would name another one
    scheme = "wss" if b.scheme in ("https", "wss") else "ws"
    return f"{scheme}://{b.netloc}{urlparse(ws).path}"


def _normalize_cookie_values(provided: dict[str, str]) -> dict[str, str]:
    """Be forgiving about what Avery pastes into the card. Accept either
    per-cookie fields ({"li_at": "AQ..."}) OR a whole ``k=v; k2=v2`` cookie
    header pasted into a single field. Strips an accidental ``name=`` prefix
    on a single value too. Never logs a value."""
    out: dict[str, str] = {}
    for key, raw in provided.items():
        val = str(raw or "").strip().strip('"')
        if not val:
            continue
        # A full "a=1; b=2" cookie header pasted into one field → split it out.
        if ";" in val and "=" in val:
            for part in val.split(";"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    k, v = k.strip(), v.strip().strip('"')
                    if k and v:
                        out[k] = v
            continue
        # A single "li_at=AQ..." value → strip the redundant name= prefix.
        if val.startswith(f"{key}="):
            val = val[len(key) + 1:].strip().strip('"')
        out[key] = val
    return out


def _storage_state_from_cookies(platform: str, cookies: dict[str, Any]) -> dict[str, Any]:
    """Build a Playwright storage-state (cookies-only) from a name->value map.
    Raises ``SocialBrowserDisabled`` if a required cookie is missing. Never
    logs a cookie value."""
    spec = COOKIE_SPECS[platform]
    label = PLATFORMS[platform]["label"]
    # v2 (runtime records, capture-all): the blob already carries each cookie's
    # domain/path/httpOnly, because with no per-site spec there is nowhere else
    # to put that metadata. Pass it straight to Playwright. v1 files — every
    # built-in platform — are a flat {name: value} map and keep the
    # spec-driven path below, untouched and unmigrated.
    if isinstance(cookies, dict) and cookies.get("_v") == 2:
        entries = [
            {
                "name": c["name"], "value": c["value"],
                "domain": c.get("domain") or "",
                "path": c.get("path") or "/",
                "httpOnly": bool(c.get("httpOnly", False)),
                "secure": bool(c.get("secure", True)),
                "sameSite": "None", "expires": -1,
            }
            for c in (cookies.get("cookies") or [])
            if c.get("name") and c.get("value")
        ]
        if not entries:
            raise SocialBrowserDisabled(
                f"{label} session is empty — re-capture it in the Neo card."
            )
        # A session captured before the localStorage fix has no "origins"
        # key at all — that's fine, it replays exactly as before (cookies
        # only). A malformed value is never trusted over an empty list.
        origins = cookies.get("origins")
        if not isinstance(origins, list):
            origins = []
        return {"cookies": entries, "origins": origins}
    provided = _normalize_cookie_values(
        {str(k): v for k, v in (cookies or {}).items()}
    )
    missing = [c for c in spec["required"] if c not in provided]
    if missing:
        raise SocialBrowserDisabled(
            f"{label} session cookie(s) missing: {', '.join(missing)}. "
            f"Re-enter the {label} session in the Neo card."
        )
    entries: list[dict[str, Any]] = []
    for name, meta in spec["cookies"].items():
        if name not in provided:
            continue
        entries.append({
            "name": name,
            "value": provided[name],
            "domain": meta["domain"],
            "path": "/",
            "httpOnly": bool(meta.get("httpOnly", False)),
            "secure": True,
            "sameSite": "None",
            "expires": -1,
        })
    return {"cookies": entries, "origins": []}


@dataclass
class SocialBrowserConfig:
    platform: str
    session_file: str | None = None       # local-capture path (storage-state on disk)
    storage_state: dict[str, Any] | None = None   # built in-memory from a cookies card
    device_id: str | None = None          # the machine this session was captured on, if any

    @classmethod
    def load(
        cls, platform: str, user: str | None = None,
        account: str | None = None,
    ) -> "SocialBrowserConfig":
        """Resolve a usable session for ``user`` (None = primary/legacy).

        THE WRITE HAS ALWAYS BEEN PER-USER (save_session_cookies takes
        user=requester and lands a non-primary capture in that person's own
        vault) but the READ was not — load() only ever looked at the flat
        path. So a teammate could sign in, their cookies would be stored
        correctly, and nothing would ever read them: a write-only credential.
        That is what "teammates connect their own accounts" was missing
        (R3; the F7 asymmetry in docs/IDENTITY_V2_PLAN.md).

        Own vault first, then the shared/legacy flat file — so a person who
        has connected themselves always acts as themselves, and one who
        hasn't falls back to the org's session exactly as before.
        """
        if platform not in PLATFORMS:
            raise ValueError(f"unknown platform {platform!r}; expected one of {list(PLATFORMS)}")
        if user is None:
            # No explicit user means "whoever this turn is for" — the same
            # seam ECHO_TASK_NUMBER rides (connections.current_principal).
            # Unset (automation, tests) stays None and resolves the shared
            # session exactly as before.
            try:
                from neo.core import connections
                user = connections.current_principal()
            except Exception:  # noqa: BLE001 — resolver absent: legacy path
                user = None
        if not (user or "").strip():
            # Nobody named: the flat files are the PRIMARY's capture. Reading
            # them for an unnamed caller is acting as the primary. An org job
            # that really means that passes AUTOMATION_PRINCIPAL().
            from neo.core import connections  # noqa: WPS433
            if not connections.failopen_enabled():
                connections.log_principal_failopen(
                    "social_browser.load", person=user, app=platform)
                raise SocialBrowserDisabled(
                    f"{PLATFORMS[platform]['label']} session requested with no "
                    "person named; refusing to use the shared session.")
        flag = _flag_file_for(platform, user, account)
        session = _session_file_for(platform, user, account)
        cookies = _cookies_file_for(platform, user, account)
        if account and not (session.exists() or cookies.exists()):
            # An EXPLICIT account that is not connected is a miss, never a
            # fallback -- acting as one person's account when asked for another's is
            # the whole bug the account dimension exists to prevent.
            raise SocialBrowserDisabled(
                f"no connected '{account}' account for "
                f"{PLATFORMS[platform]['label']} -- connect it at "
                f"/browser-session/{platform}?account={account}"
            )
        if user and not (session.exists() or cookies.exists()):
            # This person hasn't connected their own. The shared flat files
            # ARE the primary's capture, so falling back to them means acting
            # as the primary — allowed only when the connection is shared
            # with this person in Neo, decided by code.
            if not _is_primary_user(user):
                from neo.core import connections  # noqa: WPS433
                why = connections.shared_session_denial(user, platform)
                if why:
                    raise SocialBrowserDisabled(
                        f"no {PLATFORMS[platform]['label']} session of your "
                        f"own — connect it at /browser-session/{platform}. {why}"
                    )
            flag = _flag_file(platform)
            session = _session_file(platform)
            cookies = _cookies_file(platform)
        label = PLATFORMS[platform]["label"]

        # Path 1 — local capture: flag + captured storage-state on disk.
        if flag.exists() and session.exists():
            return cls(platform=platform, session_file=str(session))

        # Path 2 — cookie paste: a human submitted the session via the Neo
        # SECRET_CARD, which the trusted server-side writer landed here. That
        # submit IS the authorization, so no separate flag is needed.
        if cookies.exists():
            try:
                data = json.loads(cookies.read_text() or "{}")
            except Exception as e:  # noqa: BLE001 — never surface the file body
                raise SocialBrowserDisabled(
                    f"{PLATFORMS[platform]['cookies']} is unreadable — re-enter "
                    f"the {label} session in the Neo card."
                ) from e
            # Raises SocialBrowserDisabled if a required cookie is absent.
            state = _storage_state_from_cookies(platform, data)
            return cls(platform=platform, storage_state=state,
                      device_id=_pinned_device_for(platform))

        # Neither path provisioned.
        raise SocialBrowserDisabled(
            f"{label} browser access is not provisioned. Provide your logged-in "
            f"{label} session in the Neo card (writes "
            f"{PLATFORMS[platform]['cookies']}), or capture locally with: "
            f"python3 -m neo.domain.social_browser capture {platform}"
        )


def _org_principal() -> str:
    """The named org-job identity for status-only checks (the primary)."""
    from neo.core import connections  # noqa: WPS433
    return connections.AUTOMATION_PRINCIPAL()


def is_provisioned(platform: str) -> bool:
    """True if a session is available (either provisioning path). Reads no
    value into a returnable/loggable form — just a boolean."""
    try:
        SocialBrowserConfig.load(platform, user=_org_principal())
        return True
    except (SocialBrowserDisabled, ValueError):
        return False


def provision_status() -> dict[str, bool]:
    """Which platforms are ready to drive. Booleans only — never a value."""
    return {p: is_provisioned(p) for p in PLATFORMS}


_ANY_APP = object()     # no question asked: a platform Neo ships has no record


def save_session_cookies(platform: str, browser_cookies: list[dict[str, Any]],
                         *, user: str | None = None,
                         account: str | None = None,
                         logged_in_hint: bool | None = None,
                         force: bool = False,
                         origins: list[dict[str, Any]] | None = None,
                         app_stamp: Any = _ANY_APP) -> dict[str, Any]:
    """Persist a logged-in session captured from a LIVE streamed-browser handoff.

    This is the server-side end of the "stream a browser to the iPad" flow: Neo
    drives a headless browser, the human logs into the real site through the
    stream, and Neo reads the resulting session cookies STRAIGHT OUT OF the
    browser context — including HttpOnly ones (``li_at`` / ``auth_token``) that a
    devtools/bookmarklet path can never reach on an iPad. Writing the file IS the
    authorization, exactly like the cookie-paste SECRET_CARD path.

    ``browser_cookies`` is the list Playwright's ``context.cookies()`` returns
    (dicts with ``name``/``value``/``domain``/...). We keep ONLY the cookies named
    in this platform's spec, write them as a ``{name: value}`` map to
    ``<platform>_browser_cookies.json`` (the SAME shape the paste card writes, so
    the existing load path picks it up unchanged), and return a values-free
    status. A cookie value NEVER enters the return value or a log.

    ``force`` overrides the logged-in HEURISTIC only (a human who can see the
    page saying they are signed in). It never conjures a session out of
    nothing: with no usable cookie the save is still refused.

    PHASE B (identity model): browser sessions are PERSONAL-mode
    credentials. Pass ``user`` (the signed-in requester's email) and a
    NON-PRIMARY user's session lands in THEIR per-user vault
    (``users/<email>/<platform>_browser_cookies.json``) — even when the
    capture ran on a teammate's SHARED device (Phase G): the device stays
    the owner's, the credential is the requester's. The primary (or an
    unknown user, single-tenant back-compat) keeps the legacy flat path.

    ``origins`` is Playwright's ``context.storage_state()["origins"]`` —
    the per-origin localStorage entries a cookie-only capture drops. Several
    sites (Relay included) keep their actual auth state in localStorage
    (Firebase ID tokens) and only use cookies as a secondary signal; without
    this, a headless replay of the saved session loads signed in for one
    paint and then gets its auth cleared, because the JS that reads
    localStorage on load finds nothing there. Stored only on the v2
    (capture-all / runtime-app) path below, since that is the shape used for
    records with no hand-written cookie spec.

    ``app_stamp`` is ``org_apps.record_stamp(platform)`` from when the sign-in
    began. Nothing is saved when the app was deleted since: the next one of
    that name would find the session.
    """
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}")
    spec = COOKIE_SPECS[platform]
    if spec.get("capture_all"):
        # A RUNTIME app record has no hand-written cookie list — nobody knows
        # which cookies constitute a session for an arbitrary site, and
        # guessing captures the wrong cookies. So keep every cookie on the
        # record's own domain and write a self-describing v2 blob.
        #
        # NB the write is NOT gated on the replay probe (validate_session):
        # that probe answers "does this session survive from the SERVER",
        # i.e. whether the site ties it to an address. For the sites this flow exists
        # for, a perfectly good on-device session returns logged_in=False, so
        # using it as the gate would reject exactly what we set out to capture.
        # `logged_in_hint` (a warm-URL check made in the capture context, on
        # the user's own IP) is the real signal; absent it, having cookies at
        # all is the floor.
        dom = (spec.get("domain") or "").lower()
        # The record's own registrable domain PLUS those of its declared
        # egress hosts. Sites with a federated sign-in park the session on a
        # different registrable domain than the portal itself —
        # portal.azure.com's real session lives in login.microsoftonline.com's
        # ESTS cookies, and dropping those made every server-side replay
        # bounce to the sign-in page. The egress list
        # is a declaration a human already approved for this app's sandbox,
        # so the capture keeps exactly the same perimeter: nothing is kept
        # from a domain the app may not even talk to.
        allowed = {dom} | {
            str(d).lower() for d in (spec.get("extra_domains") or []) if d
        }
        allowed.discard("")

        def _cookie_allowed(c: dict) -> bool:
            if not allowed:
                return True
            host = str(c.get("domain") or dom).lower().lstrip(".")
            reg = ".".join(host.split(".")[-2:]) if host else ""
            return reg in allowed

        kept = [
            {
                "name": c.get("name"),
                "value": c.get("value"),
                "domain": c.get("domain") or f".{dom}",
                "path": c.get("path") or "/",
                "httpOnly": bool(c.get("httpOnly", False)),
                "secure": bool(c.get("secure", True)),
            }
            for c in (browser_cookies or [])
            if c.get("name") and c.get("value") and _cookie_allowed(c)
        ]
        if logged_in_hint is False and not force:
            # A HEURISTIC said "still looks like a sign-in page" — it is wrong
            # often enough to trap people (a signed-in site can show its own
            # re-auth page, and then every Save comes back "not logged in"). So the
            # hint refuses ONCE and hands back `can_force`; the human standing
            # at the browser, who can SEE they are signed in, overrides it with
            # Save anyway. Their tap is the authorization, exactly as writing
            # the file is in the paste-card path.
            return {"ok": False, "missing": ["login"], "saved": [],
                    "can_force": bool(kept)}
        if not kept:
            return {"ok": False, "missing": ["any cookie for " + (dom or "the site")],
                    "saved": []}
        kept_origins = [
            o for o in (origins or [])
            if isinstance(o, dict) and o.get("origin") and o.get("localStorage")
        ]
        payload: Any = {"_v": 2, "cookies": kept, "origins": kept_origins}
        names = sorted(c["name"] for c in kept)
        return _write_session_blob(platform, user, payload, names, account, app_stamp)

    wanted = set(spec["cookies"])
    found: dict[str, str] = {}
    for c in browser_cookies or []:
        name = c.get("name")
        if name in wanted and c.get("value"):
            found[name] = c["value"]
    missing = [c for c in spec["required"] if c not in found]
    if missing:
        # Do NOT write a half-session — the human isn't logged in yet.
        return {"ok": False, "missing": missing, "saved": sorted(found)}
    return _write_session_blob(platform, user, found, sorted(found), account, app_stamp)


def _write_session_blob(platform: str, user: str | None, payload: Any,
                        names: list[str],
                        account: str | None = None,
                        app_stamp: Any = _ANY_APP) -> dict[str, Any]:
    """Atomically persist a session blob (v1 flat map or v2 list) + bookkeeping.

    Extracted so the capture-all path can't drift from the spec-driven one on
    the parts that matter: 0o640, atomic replace, and the card manifest that
    makes status_for render Connected without a terminal-created flag.
    """
    # A named ``account`` lands beside the person's other accounts for this
    # site rather than overwriting their default slot — connecting a second
    # account must not sign the person out of the first.
    path = _cookies_file_for(platform, user, account)
    if app_stamp is not _ANY_APP:
        from neo.domain import org_apps  # noqa: WPS433 — lazy, avoids an import cycle
        try:
            with org_apps.still_registered(platform, app_stamp):
                if app_stamp is None:       # deleted before the sign-in began
                    raise org_apps.DeletedMeanwhile(platform)
                return _write_session_file(path, payload, names)
        except org_apps.DeletedMeanwhile:
            return {"ok": False, "missing": [], "saved": [], "error": "app_deleted",
                    "msg": "This app has been deleted. The sign-in was not saved."}
        except sqlite3.Error:
            return {"ok": False, "missing": [], "saved": [], "error": "busy",
                    "msg": "Neo's database is busy. The sign-in was not saved. "
                           "Try again in a minute."}
    return _write_session_file(path, payload, names)


def _write_session_file(path: Path, payload: Any, names: list[str]) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload))
    try:
        # 0o640, not 0o600: the creds dir carries a default ACL granting the
        # ``echo`` user read, and on an ACL'd file the group bits ARE the mask.
        # 0o600 zeroes the mask, so a root-written file (the web app's /save route)
        # becomes unreadable to the wrapper's own user. Named-user ACL + mask
        # r-- keeps it private to root+echo; "other" stays 0.
        os.chmod(tmp, 0o640)
    except OSError:
        pass
    tmp.replace(path)
    # Dashboard parity: this save only happens when the human performed the
    # login themselves (streamed window / on-device capture) — that IS the
    # authorization, same as typing a key into a secret card. Record it in
    # the card manifest so status_for() renders Connected without requiring
    # a terminal-created flag file.
    try:
        try:
            from neo.core.secret_write import _remember_card_wrote  # noqa: WPS433
        except ImportError:
            from neo.core.secret_write import _remember_card_wrote  # noqa: WPS433
        _remember_card_wrote(path.name)
    except Exception:  # noqa: BLE001 — manifest is best-effort bookkeeping
        pass
    return {"ok": True, "missing": [], "saved": names}


def bounced_to_login(final_url: str, login_url: str) -> bool:
    """Did a navigation land on (or get bounced to) a sign-in surface?

    Shared by two callers that must not disagree:
      * validate_session — the replay probe, run FROM THE SERVER, which is the
        IP-binding detector;
      * the capture paths — run in the user's own browser context on their own
        IP, where this is the real "are you actually signed in" check.

    Same rule, one implementation, so a session can't be judged logged-in by
    one and logged-out by the other.
    """
    low = (final_url or "").split("://", 1)[-1].rstrip("/").lower()
    login_host_path = (login_url or "").split("://", 1)[-1].rstrip("/").lower()
    # "You landed where the login lives" only means anything when the login
    # URL names a PLACE. A bare host (account.apple.com, pay.google.com — three
    # of the runtime records) makes every page on the site prefix-match its own
    # login URL, so a signed-in user's home page was read as a sign-in page and
    # Save refused forever. Require a path segment before
    # the prefix rule gets a vote; the keyword tests below still cover a real
    # bounce to a bare-host login.
    lands_on_login_url = bool(
        login_host_path
        and "/" in login_host_path
        and low.startswith(login_host_path)
    )
    return bool(
        "login" in low
        or "signin" in low
        or "sign-in" in low
        or "checkpoint" in low
        or "challenge" in low
        or lands_on_login_url
    )


def validate_session(platform: str, *, timeout_ms: int = 20000,
                     user: str | None = None) -> dict[str, Any]:
    """Load the saved session headless and report whether it's still logged in
    FROM THIS SERVER'S IP. It tells whether a site ties a session to an address,
    for the on-device capture flow: a user signs in on their own phone, the app
    sends the cookies here, then THIS checks whether the session also works
    from the server.

      - logged_in True  → cookies work server-side → Model A holds for this
        connector (harvest on device, automate on server).
      - logged_in False → the site bound the session to the origin IP/device →
        Model B needed (the on-device browser must also be the execution
        surface, not just the login step).

    Never logs or returns a cookie value. Best-effort: any launch/nav failure
    returns ``logged_in=None`` (unknown) rather than a false negative."""
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}")
    try:
        cfg = SocialBrowserConfig.load(
            platform, user=user if user is not None else _org_principal())
    except SocialBrowserDisabled as e:
        return {"logged_in": False, "reason": str(e)}
    info = PLATFORMS[platform]
    warm_url = info["warm_url"]
    login_host_path = info["login_url"].split("://", 1)[-1].rstrip("/")
    sync_playwright = _require_playwright()
    pw = browser = None
    try:
        pw = sync_playwright().start()
        browser = pw.chromium.launch(**browser_door.launch(headless=True))
        ctx = browser.new_context(
            storage_state=cfg.storage_state or cfg.session_file,
            viewport={"width": 1280, "height": 900},
            locale="en-US",
        )
        page = ctx.new_page()
        page.goto(warm_url, wait_until="domcontentloaded", timeout=timeout_ms)
        page.wait_for_timeout(1500)  # let a client-side auth bounce settle
        final = (page.url or "").split("://", 1)[-1].rstrip("/")
        bounced = bounced_to_login(final, info["login_url"])
        return {"logged_in": not bounced, "landed": final}
    except Exception as e:  # noqa: BLE001 — unknown, not a false negative
        return {"logged_in": None, "reason": type(e).__name__}
    finally:
        try:
            if browser:
                browser.close()
        finally:
            if pw:
                pw.stop()


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright  # noqa: WPS433
    except ImportError as e:
        raise SocialBrowserNotInstalled(
            "Playwright isn't installed in Neo's venv. It's an opt-in "
            "heavy dependency (downloads a browser):\n"
            f"  {_venv_cmd('pip')} install playwright\n"
            f"  {_venv_cmd('playwright')} install chromium"
        ) from e
    return sync_playwright


# ---------------------------------------------------------------------------
# Draft builder (PURE — no browser, no network; safe for Neo to call)
# ---------------------------------------------------------------------------


def draft_delete(platform: str, post_url: str, *, note: str = "") -> dict[str, Any]:
    """Build a delete-post draft dict. Touches nothing. Hand it to a human,
    then pass it to ``SocialBrowserClient(platform).commit_delete(draft,
    confirm=True)`` once approved."""
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}")
    return {
        "kind": "social_delete",
        "status": "draft",
        "platform": platform,
        "post_url": post_url.strip(),
        "note": note.strip(),
    }


def draft_comment(platform: str, post_url: str, text: str, *, note: str = "") -> dict[str, Any]:
    """Build a comment/reply draft dict. Touches nothing. Hand it to a human,
    then pass it to ``SocialBrowserClient(platform).commit_comment(draft,
    confirm=True)`` once approved."""
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}")
    if not (text or "").strip():
        raise ValueError("comment text is empty")
    return {
        "kind": "social_comment",
        "status": "draft",
        "platform": platform,
        "post_url": post_url.strip(),
        "text": text.strip(),
        "note": note.strip(),
    }


# ---------------------------------------------------------------------------
# Browser client
# ---------------------------------------------------------------------------


class SocialBrowserClient:
    """Playwright client backed by a captured LinkedIn/X session.

    Use as a context manager so the browser is always torn down::

        with SocialBrowserClient("linkedin") as li:
            li.commit_delete(draft, confirm=True)

    Selectors on both sites change frequently and vary by rollout/locale. We
    prefer role/text locators over class names, and every mutating step is
    best-effort + human-paced. If a selector goes stale, the fix is here.
    """

    _last_commit_ts: float = 0.0

    def __init__(self, platform: str, cfg: SocialBrowserConfig | None = None,
                 headless: bool = True, requester: str | None = None):
        """``requester`` (a signed-in email) selects WHOSE saved session is
        used: their own vault if they have connected themselves, else the
        shared/legacy one. Optional and defaulting to None, so every existing
        caller behaves exactly as before — threading it through the social
        delete/comment handlers is Phase L of docs/IDENTITY_V2_PLAN.md, and
        the DEVICE side (pick_device) is separate again. This parameter exists
        so per-user connect is reachable now rather than blocked behind that.
        """
        self.platform = platform
        self.requester = requester
        if cfg is None:
            try:
                cfg = SocialBrowserConfig.load(platform, user=requester)
            except SocialBrowserDisabled:
                # No saved session — still drivable on the requester's OWN
                # device: their logged-in Chrome IS the session. On a shared
                # device it is not (isolated context), and _check_logged_in
                # says so at act time.
                try:
                    from neo.core import devices as _dv  # noqa: WPS433
                    _rt = _dv.runtime_for(requester)
                except Exception:  # noqa: BLE001
                    _rt = None
                if _rt is None:
                    raise
                cfg = SocialBrowserConfig(platform=platform)
        self.cfg = cfg
        self.headless = headless
        self._deletes_this_run = 0
        self._comments_this_run = 0
        self._pw = None
        self._browser = None
        self._context = None
        self._bridge = False
        self._bridge_sess: BridgeSession | None = None
        self.page = None

    def __enter__(self) -> "SocialBrowserClient":
        sync_playwright = _require_playwright()
        self._pw = sync_playwright().start()

        # Path A — a device the REQUESTER owns or was granted (its
        # own Chrome and connection). Preferred when reachable; from the server's
        # address some sites loop or end the session. See open_bridge for whose
        # context this is — never another person's profile.
        sess = open_bridge(
            self._pw, requester=self.requester,
            storage_state=(self.cfg.storage_state
                           if self.cfg.storage_state is not None
                           else self.cfg.session_file),
            device_id=self.cfg.device_id,
        )
        if sess is not None:
            try:
                self._bridge_sess = sess
                self._browser = sess.browser
                self._context = sess.context
                self.page = self._context.new_page()
                # Out of the person's face: the run is watched from the live
                # browser card, not by commandeering their screen.
                minimize_page_window(self.page, self._browser)
                self._bridge = True
                return self
            except Exception:  # noqa: BLE001 — fall back to local launch
                close_bridge(sess)
                self._bridge_sess = None
                self._browser = None
                self._context = None

        # Path B — local headless launch off the saved session.
        if self.cfg.storage_state is None and self.cfg.session_file is None:
            try:
                self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            raise SocialBrowserDisabled(
                f"{PLATFORMS[self.platform]['label']}: the desktop bridge is "
                f"offline/unreachable and no saved session exists. Start the "
                f"Neo desktop app (menu bar → browser bridge) or provision a "
                f"session, then retry."
            )
        self._browser = self._pw.chromium.launch(**browser_door.launch(headless=self.headless))
        # storage_state accepts either a path (local-capture) or a dict
        # (built in-memory from the cookies card) — Playwright handles both.
        storage_state = (
            self.cfg.storage_state
            if self.cfg.storage_state is not None
            else self.cfg.session_file
        )
        self._context = self._browser.new_context(
            storage_state=storage_state,
            viewport={"width": 1280, "height": 900},
            locale="en-US",
        )
        self.page = self._context.new_page()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._bridge:
            # Owner's real profile → close only our tab; our isolated context
            # on a shared device → close it whole. close_bridge knows which.
            close_bridge(self._bridge_sess, self.page)
        else:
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
        elapsed = time.time() - cls._last_commit_ts
        if elapsed < MIN_COMMIT_INTERVAL_S:
            time.sleep(MIN_COMMIT_INTERVAL_S - elapsed)
        cls._last_commit_ts = time.time()

    def _check_logged_in(self) -> None:
        """Raise if the captured session is no longer valid (logged out /
        checkpointed). The login form only shows when we're NOT authed."""
        try:
            sel = "input[name='session_key'], input#username, input[name='text'], input[name='email'], input[name='pass']"
            if self.page.query_selector(sel):
                label = PLATFORMS[self.platform]["label"]
                if self._bridge and not (self._bridge_sess and self._bridge_sess.owned_context):
                    fix = f"sign into {label} in the desktop app's bridge Chrome, then retry"
                else:
                    # A shared device or the server browser: only THEIR saved
                    # session counts — the device owner's login is not theirs.
                    fix = ("connect your own {} session at {}"
                           .format(label, __import__("neo.core.public_urls", fromlist=["url"]).url(f"/browser-session/{self.platform}")))
                raise SocialBrowserDisabled(
                    f"{label} session looks logged out or checkpointed — {fix}."
                )
        except SocialBrowserDisabled:
            raise
        except Exception:
            pass

    # ----- COMMIT (GATED — human confirm required) -------------------------

    def commit_delete(self, draft: dict[str, Any], confirm: bool = False) -> dict[str, Any]:
        """Delete an approved post. Refuses unless ``confirm=True``. Deleting
        a live post is an outward, effectively irreversible action; a human
        must approve first. Human-paced; rate-guarded; per-run capped.

        Returns ``{"status": "deleted"|"not_found", "post_url": ...}``.
        """
        if not confirm:
            raise SocialBrowserDisabled(
                "commit_delete requires confirm=True — removing a live post is "
                "an outward, irreversible action; a human must approve first."
            )
        if draft.get("kind") != "social_delete":
            raise ValueError("commit_delete expects a draft from draft_delete()")
        if draft.get("platform") != self.platform:
            raise ValueError(
                f"draft platform {draft.get('platform')!r} != client platform {self.platform!r}"
            )
        if self._deletes_this_run >= MAX_DELETES_PER_RUN:
            raise SocialBrowserDisabled(
                f"per-run delete cap ({MAX_DELETES_PER_RUN}) reached — start a "
                f"fresh client session to continue."
            )
        self._rate_guard()
        self._deletes_this_run += 1

        if self.platform == "linkedin":
            return self._delete_linkedin(draft["post_url"])
        if self.platform == "x":
            return self._delete_x(draft["post_url"])
        raise SocialBrowserDisabled(
            f"delete isn't implemented for {self.platform!r}"
        )

    def commit_comment(self, draft: dict[str, Any], confirm: bool = False) -> dict[str, Any]:
        """Post an approved comment/reply on a live post. Refuses unless
        ``confirm=True`` — a public comment is outward-facing; a human must
        approve the text first. Human-paced; rate-guarded; per-run capped.

        Returns ``{"status": "commented"|"not_found", "post_url": ...,
        "screenshot": <path>}`` (screenshot for after-the-fact verification).
        """
        if not confirm:
            raise SocialBrowserDisabled(
                "commit_comment requires confirm=True — a public comment is an "
                "outward-facing action; a human must approve the text first."
            )
        if draft.get("kind") != "social_comment":
            raise ValueError("commit_comment expects a draft from draft_comment()")
        if draft.get("platform") != self.platform:
            raise ValueError(
                f"draft platform {draft.get('platform')!r} != client platform {self.platform!r}"
            )
        if self._comments_this_run >= MAX_COMMENTS_PER_RUN:
            raise SocialBrowserDisabled(
                f"per-run comment cap ({MAX_COMMENTS_PER_RUN}) reached — start "
                f"a fresh client session to continue."
            )
        self._rate_guard()
        self._comments_this_run += 1

        impl = {
            "linkedin": self._comment_linkedin,
            "x": self._comment_x,
            "facebook": self._comment_facebook,
        }[self.platform]
        result = impl(draft["post_url"], draft["text"])
        # Screenshot AFTER the attempt so a human can verify what actually landed.
        try:
            shot = f"/tmp/social_comment_{self.platform}_{int(time.time())}.png"
            self.page.screenshot(path=shot, full_page=False)
            result["screenshot"] = shot
        except Exception:
            pass
        return result

    # ----- comment implementations ------------------------------------------

    def _type_comment(self, text: str) -> None:
        """Slow, varied-pace typing into the currently focused editor."""
        self.page.keyboard.type(text, delay=random.uniform(25, 70))

    def _comment_linkedin(self, url: str, text: str) -> dict[str, Any]:
        page = self.page
        page.goto(url, wait_until="domcontentloaded")
        self._human_pause(1.5, 3.0)
        self._check_logged_in()

        # Open the comment editor (the post page sometimes shows it already).
        editor = page.locator(".comments-comment-box .ql-editor, .comments-comment-texteditor .ql-editor")
        if not editor.count():
            self._click_first(page, [
                ("button", "Comment"),
                ("aria", "Comment"),
            ])
            self._human_pause()
            editor = page.locator(".comments-comment-box .ql-editor, .comments-comment-texteditor .ql-editor")
        if not editor.count():
            return {"status": "not_found", "post_url": url,
                    "reason": "could not find the comment editor"}
        editor.first.click(timeout=6000)
        self._human_pause(0.4, 1.0)
        self._type_comment(text)
        self._human_pause()
        posted = self._click_first(page, [
            ("css", "button.comments-comment-box__submit-button--cr"),
            ("css", "button[class*='comments-comment-box__submit']"),
            ("button", "Comment"),
        ])
        if not posted:
            return {"status": "not_found", "post_url": url,
                    "reason": "typed the comment but found no submit button"}
        self._human_pause(1.5, 3.0)
        return {"status": "commented", "post_url": url, "text": text}

    def _comment_x(self, url: str, text: str) -> dict[str, Any]:
        page = self.page
        page.goto(url, wait_until="domcontentloaded")
        self._human_pause(1.5, 3.0)
        self._check_logged_in()

        # The tweet permalink page has an inline reply editor; fall back to
        # the reply button (opens the compose dialog).
        editor = page.locator("[data-testid='tweetTextarea_0']")
        if not editor.count():
            self._click_first(page, [("testid", "reply")])
            self._human_pause()
            editor = page.locator("[data-testid='tweetTextarea_0']")
        if not editor.count():
            return {"status": "not_found", "post_url": url,
                    "reason": "could not find the reply editor"}
        editor.first.click(timeout=6000)
        self._human_pause(0.4, 1.0)
        self._type_comment(text)
        self._human_pause()
        posted = self._click_first(page, [
            ("testid", "tweetButtonInline"),
            ("testid", "tweetButton"),
        ])
        if not posted:
            return {"status": "not_found", "post_url": url,
                    "reason": "typed the reply but found no post button"}
        self._human_pause(1.5, 3.0)
        return {"status": "commented", "post_url": url, "text": text}

    def _comment_facebook(self, url: str, text: str) -> dict[str, Any]:
        page = self.page
        page.goto(url, wait_until="domcontentloaded")
        self._human_pause(1.5, 3.0)
        self._check_logged_in()

        editor = page.locator("div[contenteditable='true'][aria-label*='omment']")
        if not editor.count():
            self._click_first(page, [
                ("aria", "Leave a comment"),
                ("aria", "Comment"),
            ])
            self._human_pause()
            editor = page.locator("div[contenteditable='true'][aria-label*='omment']")
        if not editor.count():
            return {"status": "not_found", "post_url": url,
                    "reason": "could not find the comment box"}
        editor.first.click(timeout=6000)
        self._human_pause(0.4, 1.0)
        self._type_comment(text)
        self._human_pause()
        # Facebook submits a comment on Enter.
        page.keyboard.press("Enter")
        self._human_pause(1.5, 3.0)
        return {"status": "commented", "post_url": url, "text": text}

    # ----- LinkedIn --------------------------------------------------------

    def _delete_linkedin(self, url: str) -> dict[str, Any]:
        page = self.page
        page.goto(url, wait_until="domcontentloaded")
        self._human_pause(1.5, 3.0)
        self._check_logged_in()

        # The post's control menu is a "…" / "Open control menu" button on the
        # post card. Open it, then click "Delete post", then confirm.
        opened = self._click_first(page, [
            ("button", "Open control menu"),
            ("button", "More"),
            ("aria", "Open control menu"),
        ])
        if not opened:
            return {"status": "not_found", "post_url": url,
                    "reason": "could not open the post control menu"}
        self._human_pause()
        picked = self._click_first(page, [
            ("text", "Delete post"),
            ("text", "Delete"),
            ("menuitem", "Delete post"),
        ])
        if not picked:
            return {"status": "not_found", "post_url": url,
                    "reason": "no Delete option in the control menu"}
        self._human_pause()
        # Confirmation dialog: a "Delete" button.
        self._click_first(page, [
            ("button", "Delete"),
            ("dialog_button", "Delete"),
        ])
        self._human_pause(1.5, 3.0)
        return {"status": "deleted", "post_url": url}

    # ----- X (Twitter) -----------------------------------------------------

    def _delete_x(self, url: str) -> dict[str, Any]:
        page = self.page
        page.goto(url, wait_until="domcontentloaded")
        self._human_pause(1.5, 3.0)
        self._check_logged_in()

        # The tweet's caret ("More") opens a dropdown with "Delete".
        opened = self._click_first(page, [
            ("aria", "More"),
            ("button", "More"),
            ("testid", "caret"),
        ])
        if not opened:
            return {"status": "not_found", "post_url": url,
                    "reason": "could not open the tweet caret menu"}
        self._human_pause()
        picked = self._click_first(page, [
            ("menuitem", "Delete"),
            ("text", "Delete"),
        ])
        if not picked:
            return {"status": "not_found", "post_url": url,
                    "reason": "no Delete option in the caret menu"}
        self._human_pause()
        # Confirm sheet: a "Delete" button (testid confirmationSheetConfirm).
        self._click_first(page, [
            ("testid", "confirmationSheetConfirm"),
            ("button", "Delete"),
        ])
        self._human_pause(1.5, 3.0)
        return {"status": "deleted", "post_url": url}

    # ----- low-level UI helpers (defensive) --------------------------------

    def _click_first(self, page, candidates: list[tuple[str, str]]) -> bool:
        """Try each (strategy, value) locator in order; click the first that
        resolves. Returns True on a successful click."""
        for strategy, value in candidates:
            try:
                loc = None
                if strategy == "button":
                    loc = page.get_by_role("button", name=value, exact=False)
                elif strategy == "menuitem":
                    loc = page.get_by_role("menuitem", name=value, exact=False)
                elif strategy == "dialog_button":
                    loc = page.get_by_role("dialog").get_by_role("button", name=value, exact=False)
                elif strategy == "text":
                    loc = page.get_by_text(value, exact=False)
                elif strategy == "aria":
                    loc = page.locator(f"[aria-label*='{value}']")
                elif strategy == "testid":
                    loc = page.locator(f"[data-testid='{value}']")
                elif strategy == "css":
                    loc = page.locator(value)
                if loc is None:
                    continue
                loc.first.click(timeout=4000)
                return True
            except Exception:
                continue
        return False


# ---------------------------------------------------------------------------
# One-time provisioning (RUN LOCALLY — writes the session + flag)
# ---------------------------------------------------------------------------


def capture_session(platform: str, headless: bool = False) -> str:
    """Open a browser, let Avery log in, then save the storage state + create
    the enable flag. RUN LOCALLY (needs a display). The ONE step that writes
    the creds dir — the browser-session analog of an OAuth callback. Never
    invoked by Neo from Slack/web."""
    if platform not in PLATFORMS:
        raise ValueError(f"unknown platform {platform!r}; expected one of {list(PLATFORMS)}")
    sync_playwright = _require_playwright()
    session = _session_file(platform)
    session.parent.mkdir(parents=True, exist_ok=True)
    info = PLATFORMS[platform]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless)
        context = browser.new_context(locale="en-US")
        page = context.new_page()
        page.goto(info["login_url"], wait_until="domcontentloaded")
        print(
            f"Log in to {info['label']} in the window (complete any 2FA), open "
            f"{info['warm_url']} once to warm the session, then press Enter here..."
        )
        input()
        context.storage_state(path=str(session))
        browser.close()
    _flag_file(platform).write_text("")
    return str(session)


def _main(argv: list[str] | None = None) -> int:
    import sys
    args = argv if argv is not None else sys.argv[1:]
    if args and args[0] == "capture":
        platform = args[1] if len(args) > 1 else ""
        if platform not in PLATFORMS:
            print(f"usage: python3 -m neo.domain.social_browser capture {{{'|'.join(PLATFORMS)}}}")
            return 2
        path = capture_session(platform)
        print(f"OK: saved {PLATFORMS[platform]['label']} session to {path} and created the enable flag.")
        return 0
    # status: report which platforms are provisioned
    for platform in PLATFORMS:
        try:
            cfg = SocialBrowserConfig.load(platform, user=_org_principal())
            print(f"OK: {PLATFORMS[platform]['label']} session loaded ({cfg.session_file})")
        except SocialBrowserDisabled as e:
            print(f"-- {PLATFORMS[platform]['label']}: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
