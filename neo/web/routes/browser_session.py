"""Live streamed-browser handoff — authorize a browser session from any device.

The problem this solves: to manage the org's social posts, Neo drives a
logged-in browser session (``neo/domain/social_browser.py``). Provisioning that
session normally needs the HttpOnly ``li_at`` / ``auth_token`` cookies, which a
bookmarklet or devtools can't read on an iPad.

This route removes the wall. Neo launches a headless Chromium *server-side*,
streams its screen to the browser (over a WebSocket, as CDP JPEG frames), and
forwards the user's taps/keystrokes back into it. The human logs into the real
site through the stream; when they tap "I'm logged in", Neo reads the session
cookies STRAIGHT OUT OF the browser context — HttpOnly ones included, because
Neo owns the browser — and persists them via
``social_browser.save_session_cookies``. No devtools, no paste, works from an
iPad. Writing the cookies file IS the authorization.

Transport: nginx already forwards WebSocket upgrades on ``location /`` to
The web app, and the web app is FastAPI/uvicorn, so a same-origin ``wss://<public host>
/ws/browser-session/<platform>`` reaches here inside the authenticated session.

Security posture:
  - Both the page and the socket require an authenticated the web app session.
  - Only the known platforms (social_browser.PLATFORMS) are drivable; the browser opens
    directly on that platform's login URL and can't be pointed elsewhere.
  - One live browser at a time (semaphore) + a hard 15-minute lifetime, so a
    forgotten tab can't leave Chromium running in the web process forever.
  - Cookie VALUES never touch a log or a response — only names/booleans.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import base64
import json
import re
import logging
import os
from neo.core.config import setting
import sys
import time
import weakref
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.websockets import WebSocketState
from ..org_settings import primary_user_email as _primary_email  # noqa: E402
from .. import pane_tabs as _tabs  # noqa: E402 — the tabs each THREAD owns
from .. import browser_broker_glue as _bglue  # noqa: E402: one browser path
from neo.domain import browser_rule as _rule  # noqa: E402: where a turn may click
from neo.domain import browser_broker as _bb  # noqa: E402
from neo.core import net_reach  # noqa: E402
from neo.domain import browser_door  # noqa: E402
from .. import pane_frame_stall as _pfs  # noqa: E402 — a device not drawing

log = logging.getLogger("neo.web.browser_session")
router = APIRouter()

# Root's HOME has no ms-playwright cache: point Playwright at the one the
# install resolves (neo.core.paths) so launch() finds chromium.
from neo.core.paths import playwright_browsers_dir as _pw_browsers  # noqa: E402
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", _pw_browsers())

# ---------------------------------------------------------------------------
# DESKTOP BRIDGE: the Neo desktop app runs a real Chrome
# on the owner's own machine (their connection, profile and logins) and exposes
# its CDP endpoint over an outbound tunnel, then registers it here. When a
# streamed-browser session starts, we prefer that desktop Chrome over launching
# headless Chromium on the VPS — so the automation runs on their own connection,
# where reCAPTCHA asks for less. Registration is a fresh
# process-memory fact (re-sent on a heartbeat); a stale entry just falls back
# to the VPS launch. Auth: a shared secret (ECHO_DESKTOP_SECRET), same posture
# as the voice inject bridge.
_DESKTOP: dict[str, Any] = {"cdp_url": None, "last_seen": 0.0, "label": None}
# The app's heartbeat cadence proved IRREGULAR in practice (macOS naps the
# timer — observed gaps of 1-18 min), so a tight 75s TTL made the
# bridge read "offline" most of the time and everything silently fell back to
# the VPS browser — whose server address LinkedIn does not accept. Treat
# the registration as fresh for much longer; a dead tunnel just fails the
# CDP connect (15s timeout) and falls back anyway.
_DESKTOP_TTL_SECS = 6 * 3600

# Paired-device tokens (zero-config pairing): the desktop app,
# holding an authenticated Neo web session, POSTs /api/desktop/pair once and
# receives a per-device token minted here — no hand-copied ECHO_DESKTOP_SECRET.
# Only SHA-256 hashes are persisted; the raw token exists once, in the pair
# response, en route to the app's chmod-600 config.
from neo.core.paths import web_data_dir as _web_data_dir  # noqa: E402 — runtime device data
_DEVICES_FILE = _web_data_dir() / "desktop_devices.json"


async def _logged_in_hint(context, platform, sb) -> bool | None:
    """Is this capture context ACTUALLY signed in? None = couldn't tell.

    Runs in the user's OWN browser context on their OWN IP, which is what
    makes it the right check for a runtime app record — a record has no
    hand-written list of "which cookies mean logged in", and guessing that is
    what captured the wrong cookies.

    Deliberately NOT sb.validate_session(): that replays the session FROM THE
    SERVER: it tells whether the site ties a session to an address. For the sites this
    whole flow exists for, a perfectly good on-device session comes back
    logged_in=False from the server — so using it as the save gate would
    reject exactly what we set out to capture.

    Never returns False on an error: an unknown answer must not be turned into
    "you're not logged in".
    """
    try:
        info = sb.PLATFORMS[platform]
        warm = info.get("warm_url") or info.get("login_url")
        if not warm or context is None:
            return None
        page = await context.new_page()
        try:
            await page.goto(warm, wait_until="domcontentloaded", timeout=20000)
            await page.wait_for_timeout(1500)  # let a client-side bounce settle
            return not sb.bounced_to_login(page.url or "", info["login_url"])
        finally:
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001 — unknown, never a false negative
        return None


def _load_devices() -> list[dict[str, Any]]:
    try:
        data = json.loads(_DEVICES_FILE.read_text())
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _save_devices(devices: list[dict[str, Any]]) -> None:
    _DEVICES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _DEVICES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(devices, indent=2))
    tmp.replace(_DEVICES_FILE)


def _auth_device(candidate: str) -> dict[str, Any] | None:
    """Authenticate a register/heartbeat call and identify WHICH device it is.

    Returns the device identity dict or None (401). Two accepted proofs:
      * a PAIRED per-device token (preferred): its stored row carries the
        device_id + the OWNER (the signed-in account that ran /pair) — so a
        heartbeat can only ever refresh ITS OWN device, bound to its owner;
      * the legacy env shared secret (ECHO_DESKTOP_SECRET): ownerless by
        construction, so it binds to the PRIMARY user's legacy device slot.
        Kept for the pre-pairing Mac installs; new installs pair.
    """
    import hashlib
    import hmac as hmac_mod

    if not candidate:
        return None
    env_secret = setting("DESKTOP_SECRET") or ""
    primary = _primary_email()
    if env_secret and hmac_mod.compare_digest(candidate, env_secret):
        return {"device_id": "legacy-env", "owner": primary, "label": None,
                "via": "env_secret"}
    digest = hashlib.sha256(candidate.encode()).hexdigest()
    for d in _load_devices():
        if hmac_mod.compare_digest(digest, d.get("sha256") or ""):
            # Pre-Phase-G rows lack device_id/owner: derive a stable id from
            # the token hash; owner = the pairing user (rows always carried
            # it) or the primary as the last resort.
            return {
                "device_id": d.get("device_id") or f"paired-{digest[:16]}",
                "owner": (d.get("owner") or d.get("user") or primary),
                "label": d.get("label"),
                "via": "paired_token",
            }
    return None


def _secret_ok(candidate: str) -> bool:
    """Back-compat boolean wrapper over _auth_device."""
    return _auth_device(candidate) is not None


# (_desktop_online removed in Phase G — device selection is requester-
# scoped via _device_for; a global single-slot check cannot tell
# whose device it is.)

def _heal_cookie_perms() -> None:
    """Startup hygiene: root-written *_browser_cookies.json files must be
    readable by the brain users (the service and turn accounts). The in-chat
    save endpoint runs as root in the web app and used to leave 0600 root files — Salesforce's
    capture locked the brain out and blocked the pre-push creds audit.
    Runs once at import, no-op when not root."""
    try:
        import glob
        import pwd
        if os.geteuid() != 0:
            return
        from neo.core import paths as _neo_paths
        creds = str(_neo_paths.creds_dir())
        from neo.core.paths import service_pw
        pw = service_pw()  # echo before neo_home_cutover, neo after
        for f in glob.glob(os.path.join(creds, "*_browser_cookies.json")):
            os.chown(f, pw.pw_uid, pw.pw_gid)
            os.chmod(f, 0o640)
    except Exception:  # noqa: BLE001 — hygiene must never block startup
        pass


_heal_cookie_perms()


# At most one live streamed browser at a time (the owner-only utility; keeps the
# web process from spawning multiple Chromiums).
_SESSION_GATE = asyncio.Semaphore(1)

# Who holds the gate right now. A sign-in is a LONG human errand — Google's
# "tap yes on your phone" step alone takes the user out of the tab — so the
# socket dying mid-flow is the NORMAL case, not the exception (a
# promotion restarted the web app 98s into a Google sign-in, and the reconnects
# that followed all bounced off the semaphore because the dead session still
# held it). A reconnect from the SAME person takes the slot back: the
# incumbent socket is closed, which unwinds its session, and the newcomer
# waits for the release. A different person still gets "busy".
#
# TAKEOVER IS SAME-PLATFORM ONLY. Until this date the rule was
# "same requester wins", full stop — so TWO cards of the SAME person on
# DIFFERENT sites evicted each other forever: their phone held one site
# while their computer held another, each client auto-reconnected on
# close, and the two sockets traded the slot about once every 1.5s. Every
# eviction also raced the loser's `_attach`, which is where the
# `RuntimeError: Cannot call "send" once a close message has been sent`
# tracebacks came from. The documented takeover case — you reopened the card
# you were already signing in on — is ALWAYS the same platform, so scoping
# the rule to that keeps the feature whole and makes the loop impossible.
# A DIFFERENT platform only displaces an incumbent that looks ABANDONED, so
# one genuinely dead socket can never strand every other site for good.
_LIVE: dict[str, Any] = {"user": None, "ws": None, "platform": None, "beat": 0.0}
_TAKEOVER_WAIT_SECS = 8.0
# No frame sent and nothing heard from the client in this long = abandoned.
# The client pings every 10s precisely so an IDLE-but-live session (human
# reading the page, no input, no repaint) never trips this.
_ABANDONED_SECS = 60.0


def _beat() -> None:
    """Mark the gate-holding session as still alive."""
    _LIVE["beat"] = time.monotonic()


def _incumbent_abandoned() -> bool:
    """True when the session holding the gate looks dead rather than busy."""
    ws = _LIVE.get("ws")
    if ws is None:
        return True
    try:
        if ws.application_state != WebSocketState.CONNECTED:
            return True
    except Exception:  # noqa: BLE001 — torn down under us is the good case
        return True
    beat = float(_LIVE.get("beat") or 0.0)
    return (time.monotonic() - beat) > _ABANDONED_SECS


def _may_take_over(requester: str | None, platform: str,
                   consented: bool = False) -> bool:
    """May a NEW socket displace the session currently holding the gate?

    Yes when it is the same person reopening the SAME site (the reconnect
    this was built for), or when the incumbent looks abandoned so nobody is
    stranded behind a dead socket. No when it is the same person's OTHER
    live window — that is a second window, and evicting it is what made the
    two clients trade the slot forever.

    ``consented`` is the third case and the reason this isn't just the two
    above: the user TAPPED "open here instead" on the busy refusal. Scoping
    automatic takeover to the same site killed the loop but
    left no way out at all — the refusal said "close that tab" about a
    window the user could not find, on another device, and a heartbeat the
    same change added keeps an idle one alive forever, so the abandoned
    valve never fires either (someone stuck behind their own forgotten
    window). A deliberate human tap cannot loop: no client
    retries with it, so there is no second socket to trade the slot with.
    """
    if not requester or _LIVE.get("user") != requester:
        return False
    if _LIVE.get("ws") is None:
        return False
    if consented:
        return True
    return _LIVE.get("platform") == platform or _incumbent_abandoned()


async def _take_gate_late(ws: WebSocket, stack, requester: str | None,
                          platform: str) -> bool:
    """Take the server-browser slot partway through an UNGATED session.

    A bridge session spends nothing here, so it skips the gate — but if the
    bridge does not answer it falls back to the server's Chromium, which is
    exactly the thing the slot rations. Taking it here keeps the exemption
    honest instead of opening a hole that only shows up as two Chromiums.
    Refuses rather than waiting forever: the user is watching a blank frame.
    """
    waited = 0.0
    while _SESSION_GATE.locked() and waited < _TAKEOVER_WAIT_SECS:
        await asyncio.sleep(0.1)
        waited += 0.1
    if _SESSION_GATE.locked():
        try:
            await ws.send_text(json.dumps({
                "t": "busy", "retry": False,
                "can_take_over": bool(requester and _LIVE.get("user") == requester),
                "holder": _LIVE.get("platform") or "",
                "msg": "Chrome on your device didn't answer, and this "
                       "server's browser is busy with another window. "
                       "Close it, or open it here instead.",
            }))
        except Exception:  # noqa: BLE001
            pass
        return False
    await stack.enter_async_context(_SESSION_GATE)
    _LIVE["user"], _LIVE["ws"] = requester, ws
    _LIVE["platform"] = platform
    _beat()
    return True


def _where(used_desktop: bool, device: dict | None) -> dict:
    """Which machine the stream is actually coming from, for the ready frame.

    Taken from the connection that was MADE, never from the runtime that was
    asked for: `auto` falls back to this server whenever the bridge is down,
    and that fallback is the single most useful thing to tell the person —
    it is the difference between their own Chrome on their own IP and a
    server browser the site will treat differently. A desktop run with
    no label still reports "device"; claiming "server" there would be a lie
    about where their password is being typed.
    """
    if not used_desktop:
        return {"where": "server", "device": "", "dev": "server"}
    label = ""
    try:
        label = (device or {}).get("label") or ""
    except Exception:  # noqa: BLE001 — a malformed record is not a location
        label = ""
    did = ""
    try:
        did = (device or {}).get("device_id") or ""
    except Exception:  # noqa: BLE001
        did = ""
    # ``dev`` keys the pane's per-device state on the client (frame cache,
    # tab strip): the same key pane_tabs files this device's tabs under.
    return {"where": "device", "device": label, "device_id": did,
            "dev": f"desktop:{did}" if did else "desktop:"}


def _needs_server_browser(requester: str | None, runtime: str,
                          task_number: int | None = None,
                          platform: str | None = None,
                          tab_rec: dict[str, Any] | None = None) -> bool:
    """Will this session spawn a Chromium ON THIS SERVER?

    The slot exists to stop the web process launching several Chromiums at
    once — that is the whole rationale in _SESSION_GATE's comment. A
    desktop-bridge run launches NOTHING here: it drives the Chrome already
    running on the user's own machine. Gating it anyway meant a window on
    the owner's Mac could be refused to protect a budget it does not spend, and
    could hold the slot against a server session that does.

    Decided from the same picker the session itself uses, so the two agree.
    A bridge run that then fails to connect falls back to the server
    browser, and _run_session takes the gate at that point instead.
    """
    if runtime in ("vps", "cloud", "server"):
        return True
    if runtime in (None, "", "auto") and _tabs.dev_key(tab_rec) == "server":
        return True  # Auto follows the thread's server tab
    try:
        if _device_for(requester, runtime, task_number=task_number,
                       platform=platform) is not None:
            return False
        # A quiet PINNED device: the pane waits for it and, failing that,
        # refuses — an explicit pick never falls back to the server browser,
        # so it must not hold a server slot while it waits.
        return _pinned_quiet(requester, runtime) is None
    except Exception:  # noqa: BLE001 — unknowable: assume it costs a slot
        return True


def _registrable(host: str) -> str:
    """Last two labels of a hostname — good enough to tell "this tab belongs to
    the site we're signing into" apart from everything else on a DEDICATED
    bridge profile. Sign-in wanders across hosts (photos.google.com ->
    accounts.google.com), so matching the exact login host would miss the tab
    at exactly the moment resuming matters most."""
    parts = [x for x in (host or "").lower().split(".") if x]
    return ".".join(parts[-2:]) if len(parts) >= 2 else ".".join(parts)


def _existing_login_tab(pages: list, login_url: str):
    """The tab THIS flow already opened for this site, if it survived.

    Resuming means re-attaching to the page the human left, not starting the
    sign-in over: a half-finished 2FA has no "start from the beginning" that
    isn't the whole errand again. Newest match wins.
    """
    dom = _registrable(login_url.split("/")[2] if "//" in login_url else login_url)
    if not dom:
        return None
    for page in reversed(list(pages or [])):
        try:
            if page.is_closed():
                continue
            if dom in _registrable((page.url or "").split("/")[2] if "//" in (page.url or "") else ""):
                return page
        except Exception:  # noqa: BLE001 — a page dying mid-scan isn't a match
            continue
    return None

MAX_SESSION_SECONDS = 15 * 60
VIEWPORT_W = 900
VIEWPORT_H = 1400

# Named (non-text) keys we forward as real key events. Everything printable
# goes through Input.insertText instead, which is far more robust across IMEs
# and the iPad on-screen keyboard.
_KEYMAP: dict[str, tuple[int, str, str]] = {
    "Enter": (13, "Enter", "Enter"),
    "Backspace": (8, "Backspace", "Backspace"),
    "Tab": (9, "Tab", "Tab"),
    "Escape": (27, "Escape", "Escape"),
    "Delete": (46, "Delete", "Delete"),
    "ArrowLeft": (37, "ArrowLeft", "ArrowLeft"),
    "ArrowRight": (39, "ArrowRight", "ArrowRight"),
    "ArrowUp": (38, "ArrowUp", "ArrowUp"),
    "ArrowDown": (40, "ArrowDown", "ArrowDown"),
    "Home": (36, "Home", "Home"),
    "End": (35, "End", "End"),
}


# Ran after a tap lands: is the remote focus now an editable field? Drives the
# client's on-screen keyboard — it should rise only when the tap focused
# something typeable, not on every tap. A focused IFRAME
# counts as editable: focus inside a cross-origin frame (SSO widgets) can't be
# inspected from here, and a needless keyboard beats being unable to type.
# WHAT IS THE PAGE ASKING FOR? (the connect-wizard protocol)
#
# ``_run_session`` already walks launching -> the human signs in -> verify ->
# captured. It just never SAID so, which is why the surface around it could
# only ever show a spinner or a browser. This probe is the missing sentence:
# it reads a small, cheap sample of the live page and classifies what the
# human is being asked for, so the wizard can render "enter the 6-digit code
# from your phone" instead of an unexplained window.
#
# Cheap on purpose — a 4 KB text sample and a couple of selector checks, on a
# slow timer. It is a HINT for copy, never a gate: a wrong guess changes the
# wording of a prompt, nothing else.
# Slow on purpose: this classifies copy, it does not gate anything, and the
# page it samples is one a human is reading.
_PROBE_INTERVAL_S = 2.5

# --- Address bar / back / forward / history --------
# The URL bar is free text typed by an authenticated user, but the browser it
# drives may be THIS SERVER's Chromium — so it is an SSRF surface. Only
# http(s) is navigable from the bar (no file:, javascript:, data:, chrome:,
# view-source: …), and on the server browser any host that resolves to a
# non-global address (loopback, RFC1918, link-local / cloud metadata, CGNAT)
# is refused. A desktop-bridge run is the requester's own Chrome on their own
# network, so private hosts stay allowed there.
_NAV_BAD_SCHEMES = (
    "javascript:", "data:", "file:", "blob:", "filesystem:", "about:",
    "chrome:", "chrome-extension:", "chrome-untrusted:", "devtools:",
    "view-source:", "edge:", "ws:", "wss:", "ftp:",
)
_NAV_SEARCH = "https://www.google.com/search?q="
_NAV_MAX_ENTRIES = 50


def _normalize_nav_url(raw: str) -> str | None:
    """Turn address-bar text into a navigable http(s) URL, or None.

    Bare words / phrases become a web search, like every browser's omnibox.
    """
    from urllib.parse import quote_plus, urlsplit

    s = (raw or "").strip()
    if not s or len(s) > 2048:
        return None
    low = s.lower()
    if low.startswith(_NAV_BAD_SCHEMES):
        return None
    if not low.startswith(("http://", "https://")):
        if "://" in s:
            return None  # some other scheme://
        host_part = s.split("/", 1)[0]
        looks_like_host = (
            " " not in s
            and ("." in host_part or host_part.split(":", 1)[0].lower() == "localhost")
        )
        if not looks_like_host:
            return _NAV_SEARCH + quote_plus(s)
        s = "https://" + s
    try:
        parts = urlsplit(s)
        _ = parts.port  # raises on a garbage port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return s


def _host_is_internal(host: str) -> bool:
    """True when ``host`` is (or resolves to) a non-global address.

    Unresolvable hosts are NOT internal — the browser will show its own
    error page for them, which is the honest answer.
    """
    return not net_reach.host_ok(host, 443, allow=())


# EVERY-REQUEST EGRESS GUARD. The checks before
# goto() above look at the FIRST URL once. A page that 302s to
# http://169.254.169.254/, a link it clicks, a fetch() it fires or a DNS name
# that re-binds after the check all went to internal addresses unchecked, and
# the member read the answer live in the screencast (on a cloud VM: instance
# credentials). So the SERVER browser's context answers every request, popup
# and websocket here, after resolution, and aborts anything that lands on a
# non-global address (loopback, RFC 1918, link-local 169.254/16 incl. cloud
# metadata, CGNAT, ULA/link-local IPv6, v4-mapped v6). Never armed on the
# requester's OWN Chrome over the bridge: their LAN is theirs to browse, and a
# route there would intercept every tab of their real browser.
#
# Exceptions are OPERATOR config only (NEO_PANE_INTERNAL_HOSTS, comma list of
# host names) -- never an app-record field, because any member can write an
# app record and would simply allow-list the metadata service.
def _pane_internal_allow() -> set[str]:
    raw = os.environ.get("NEO_PANE_INTERNAL_HOSTS") or ""
    return {h.strip().strip("[]").lower().rstrip(".") for h in raw.split(",") if h.strip()}


def _pane_may_dial(host: str, ip: str, port: int) -> bool:
    """browser_door's question for the pane: the operator's hosts, else the internet."""
    return (host.strip("[]").lower().rstrip(".") in _pane_internal_allow()
            or not _host_is_internal(ip))


_ADDR_OK_TTL = 60.0   # seconds a host's global socket address stays trusted
_ADDR_OK_MAX = 512    # bound on that per-context map (oldest evicted)


def _addr_clock() -> float:  # a seam for tests; asyncio needs the real monotonic
    return time.monotonic()


async def _arm_egress_guard(context: Any, *, resolve: Any = None,
                            door: bool = False) -> dict[str, bool]:
    """Install the per-request guard on a Playwright ``context``. Returns the
    per-host verdict cache (lives as long as the context; a test reads it).

    ``door``: the browser goes out through browser_door, which judges the address it
    dials. The look at the socket afterwards would then only see the door itself."""
    from urllib.parse import urlsplit

    is_internal = resolve or _host_is_internal
    allow = _pane_internal_allow()
    cache: dict[str, bool] = {}
    pending: set = set()
    # Per-response re-binding check, rate-limited: a host whose
    # ACTUAL socket address was checked and found global is not re-checked
    # for _ADDR_OK_TTL seconds. Each check is a Playwright round trip on the
    # web app's event loop, and a busy SPA fires hundreds a minute (seen as a
    # stall in prod). Only a GLOBAL verdict is ever stored; an internal
    # answer blanks the page every time. Request-time blocking (_route /
    # _ws_route above) is unchanged.
    addr_ok: dict[str, float] = {}

    async def _blocked(url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return True
        if parts.scheme not in ("http", "https", "ws", "wss"):
            return False  # data:, blob:, about: never leave the browser
        h = (parts.hostname or "").strip("[]").lower().rstrip(".")
        if not h:
            return True
        if h in allow:
            return False
        if h not in cache:
            try:
                cache[h] = bool(await asyncio.to_thread(is_internal, h))
            except Exception:  # noqa: BLE001 -- a broken resolver fails closed
                cache[h] = True
        return cache[h]

    async def _route(route: Any) -> None:
        url = route.request.url
        if await _blocked(url):
            log.warning("browser-pane egress guard: blocked %s", url[:200])
            try:
                await route.abort("blockedbyclient")
            except Exception:  # noqa: BLE001
                pass
            return
        try:
            await route.continue_()
        except Exception:  # noqa: BLE001 -- the page went away mid-request
            pass

    async def _ws_route(wsr: Any) -> None:
        if await _blocked(wsr.url):
            log.warning("browser-pane egress guard: blocked websocket %s", wsr.url[:200])
            try:
                await wsr.close()
            except Exception:  # noqa: BLE001
                pass
            return
        wsr.connect_to_server()

    def _on_response(resp: Any) -> None:
        # DNS re-binding: Chromium resolves again after our check. If the
        # socket it actually used is internal, blank the page at once.
        try:
            host = (urlsplit(resp.url).hostname or "").strip("[]").lower().rstrip(".")
        except Exception:  # noqa: BLE001 -- unparseable: check it, never skip
            host = ""
        if host:
            if host in allow:
                return
            seen = addr_ok.get(host)
            if seen is not None and _addr_clock() - seen < _ADDR_OK_TTL:
                return

        async def _check() -> None:
            try:
                sa = await resp.server_addr()
                addr = (sa or {}).get("ipAddress", "").strip("[]").split("%", 1)[0]
                if not addr:
                    return
                # An IP literal: the same verdict function, no DNS involved.
                if not await asyncio.to_thread(is_internal, addr):
                    if host:
                        if len(addr_ok) >= _ADDR_OK_MAX:
                            addr_ok.pop(next(iter(addr_ok)))
                        addr_ok.pop(host, None)
                        addr_ok[host] = _addr_clock()
                    return
                addr_ok.pop(host, None)
                log.warning("browser-pane egress guard: %s answered from an internal "
                            "address; blanking the page", resp.url[:200])
                frame = resp.frame
                page = frame.page if frame is not None else None
                if page is not None and not page.is_closed():
                    await page.goto("about:blank")
            except Exception:  # noqa: BLE001
                pass
        t = asyncio.ensure_future(_check())
        pending.add(t)  # a bare future can be collected before it runs
        t.add_done_callback(pending.discard)

    await context.route("**/*", _route)
    if hasattr(context, "route_web_socket"):
        await context.route_web_socket("**/*", _ws_route)
    if not door:
        context.on("response", _on_response)
    return cache


# ---------------------------------------------------------------------------
# THE BROWSER PANE: a link clicked in a thread
# opens HERE, in the same right-hand pane pinned cards use, as a live browser
# Neo can drive and the human can co-work in. It is this same streamed
# session with no sign-in to capture: platform "web", started on the clicked
# URL. Nothing is ever saved from it (no "I'm logged in" capture).
#
# Co-driving: on the desktop bridge the pane's tab lives in the requester's
# OWN Chrome, and a turn reaches that same Chrome via social_browser
# .open_bridge(). _PANES records which tab (current URL, device) each task's
# pane is showing so a turn can find and adopt it: GET /api/browser-pane/<n>.
WEB_PLATFORM = "web"
_PANES: dict[int, dict[str, Any]] = {}
# The live session behind each task's pane, so a TURN can drive it whatever
# the runtime (the server-runtime pane used to be unreachable).
_PANE_DRIVERS: dict[int, dict[str, Any]] = {}
# EVERY live session per (task, platform): the web pane AND a connect-card
# sign-in (addendum 2 — "Neo can see and steer both"). The newest
# is _PANE_DRIVERS[task]; when it ends, the next one still live takes over.
_PANE_SESSIONS: dict[tuple[int, str], dict[str, Any]] = {}
# What each (task, platform) session is showing; _PANES[task] is the newest.
_PANE_NOTES: dict[tuple[int, str], dict[str, Any]] = {}
# --------------------------------------------------------------------------- #
# FILE UPLOAD INTO THE PANE. A file input clicked in the streamed pane opened the
# native chooser on the machine RUNNING the browser (the server's headless
# Chrome, or Chrome on a paired Mac nobody is looking at), so nothing could
# ever be picked. Now the page's file chooser is intercepted (Playwright's
# "filechooser" event), the viewer is told {"t":"file_chooser"}, the person
# picks files on THEIR device, and they come back over this socket as
# {"t":"files","files":[{"name","mime","b64"}]}. They are set as in-memory
# payloads, which Playwright injects into the page itself, so it works the
# same on a remote (desktop bridge) browser where no server path exists.
# --------------------------------------------------------------------------- #
PANE_UPLOAD_MAX_FILES = 10
# Under the websocket frame cap (16 MiB) once base64'd (+33%).
PANE_UPLOAD_MAX_BYTES = 10 * 1024 * 1024


def _pane_file_payloads(files: Any) -> tuple[list[dict[str, Any]], str | None]:
    """Validate {"name","mime","b64"} items into Playwright file payloads.

    Returns (payloads, error). The name is reduced to its last path part so a
    page never sees a client-side directory."""
    if not isinstance(files, list) or not files:
        return [], "no_files"
    if len(files) > PANE_UPLOAD_MAX_FILES:
        return [], "too_many_files"
    out: list[dict[str, Any]] = []
    total = 0
    for f in files:
        if not isinstance(f, dict):
            return [], "bad_file"
        name = str(f.get("name") or "").replace("\\", "/").rsplit("/", 1)[-1].strip()[:200]
        if not name:
            return [], "bad_file"
        try:
            buf = base64.b64decode(str(f.get("b64") or ""), validate=True)
        except Exception:  # noqa: BLE001
            return [], "bad_file"
        total += len(buf)
        if total > PANE_UPLOAD_MAX_BYTES:
            return [], "too_large"
        mime = str(f.get("mime") or "") or "application/octet-stream"
        out.append({"name": name, "mimeType": mime[:100], "buffer": buf})
    return out, None


async def _pane_deliver_files(holder: dict[str, Any], msg: dict[str, Any]) -> dict[str, Any]:
    """Hand the person's picked files to the chooser the page opened.

    Only ever the chooser THIS pane's page raised (held in ``holder``), and
    only once: a second "files" without a new chooser is refused, so a stale
    client can never drop files into whatever input the page shows next."""
    fc = holder.pop("file_chooser", None)
    if fc is None:
        return {"t": "files_result", "ok": False, "error": "no_chooser"}
    payloads, err = _pane_file_payloads(msg.get("files"))
    if err:
        return {"t": "files_result", "ok": False, "error": err}
    try:
        multiple = bool(fc.is_multiple())
    except Exception:  # noqa: BLE001
        multiple = True
    if not multiple and len(payloads) > 1:
        payloads = payloads[:1]
    try:
        await fc.set_files(payloads)
    except Exception as e:  # noqa: BLE001
        log.warning("pane upload failed: %s", type(e).__name__)
        return {"t": "files_result", "ok": False, "error": "page_refused"}
    return {"t": "files_result", "ok": True, "n": len(payloads),
            "names": [p["name"] for p in payloads]}


_PANE_ACTIONS = ("goto", "click", "type", "key", "scroll", "back", "forward", "reload",
                 "wait", "read", "screenshot", "download",
                 "vault_fill", "vault_otp", "vault_signin", "vault_card_fill")
# Steps that fill from the requester's OWN vault, server-side: the plaintext never transits the turn. The route resolves the
# entry against the pane requester and hands the closure a server-set
# ``_vault_entry``; the response carries only booleans, never the secret.
_VAULT_ACTIONS = ("vault_fill", "vault_otp", "vault_signin", "vault_card_fill")


def _scroll_msg(action: dict[str, Any]) -> dict[str, Any]:
    """The ``_dispatch_input`` "wheel" message for a pane ``scroll`` step
    (on some embedded payment pages keys do not
    scroll the inner container, so the card field is unreachable). A real
    mouse wheel at (nx, ny) scrolls whatever container sits under that point.
    nx/ny default to the centre (0.5) and clamp to [0, 1]; dy defaults to 800
    (down), dx to 0, each clamped to +/-20000 px."""
    def _num(k: str, dflt: float, lo: float, hi: float) -> float:
        v = action.get(k)
        try:
            f = float(dflt if v is None or v == "" else v)
        except (TypeError, ValueError):
            f = dflt
        if f != f:  # NaN
            f = dflt
        return min(hi, max(lo, f))
    return {"t": "wheel", "nx": _num("nx", 0.5, 0.0, 1.0), "ny": _num("ny", 0.5, 0.0, 1.0),
            "dx": _num("dx", 0.0, -20000.0, 20000.0), "dy": _num("dy", 800.0, -20000.0, 20000.0)}
# What a turn can click: visible buttons/links/inputs, never input VALUES.
_PANE_CONTROLS_JS = """
() => {
  const out = [];
  document.querySelectorAll('a, button, input, select, textarea, [role="button"]').forEach((el) => {
    if (out.length >= 80) return;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return;
    out.push({
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || '',
      name: el.getAttribute('name') || el.id || '',
      text: ((el.innerText || el.getAttribute('aria-label') || el.placeholder || el.value && el.tagName !== 'INPUT' && el.value || '') + '').trim().slice(0, 80),
      href: el.tagName === 'A' ? (el.getAttribute('href') || '').slice(0, 200) : '',
    });
  });
  return out;
}
"""


def _web_start_url(raw: str | None) -> str | None:
    """The pane's start URL: an http(s) address, never a search or a scheme
    trick. Internal hosts are checked where the browser runs (see goto)."""
    s = (raw or "").strip()
    if not s.lower().startswith(("http://", "https://")):
        return None
    return _normalize_nav_url(s)


def _platform_info(sb, platform: str, start_url: str | None = None) -> dict[str, Any]:
    if platform == WEB_PLATFORM:
        host = urlparse(start_url or "").hostname or "the web"
        return {"label": host, "login_url": start_url or "about:blank"}
    return sb.PLATFORMS[platform]


def _note_pane(task_number: int | None, requester: str | None,
               platform: str = WEB_PLATFORM, **fields: Any) -> None:
    """Record what a task's browser pane is showing (in-process, best effort).

    Kept per (task, platform) so a connect-card sign-in and the web pane in
    the same task don't overwrite each other; ``_PANES[task]`` is the one a
    turn sees — the newest LIVE session (else the newest note)."""
    if not task_number:
        return
    task_number = int(task_number)
    if task_number not in _PANES:
        for k in [k for k in _PANE_NOTES if k[0] == task_number]:
            _PANE_NOTES.pop(k, None)
    key = (task_number, platform or WEB_PLATFORM)
    cur = _PANE_NOTES.get(key) or {}
    if fields.get("live") and cur.get("requester") not in (None, requester):
        cur = {}
    cur.update(fields)
    cur["requester"] = requester
    cur["task"] = task_number
    cur["platform"] = key[1]
    cur["updated_at"] = time.time()
    _PANE_NOTES[key] = cur
    mine = [v for k, v in _PANE_NOTES.items() if k[0] == task_number]
    live = [v for v in mine if v.get("live")]
    pick = max(live or mine, key=lambda v: (v.get("live_at") or 0, v.get("updated_at") or 0)
               if live else v.get("updated_at") or 0)
    _PANES[task_number] = pick


def _register_pane_session(task_number: int | None, platform: str,
                           drv: dict[str, Any]) -> None:
    """A live session joins its task: the newest becomes the turn's driver."""
    if not task_number:
        return
    _PANE_SESSIONS[(int(task_number), platform)] = drv
    _PANE_DRIVERS[int(task_number)] = drv
    ready = getattr(drv.get("ws"), "ready", None)
    if isinstance(ready, asyncio.Event):
        ready.set()  # a headless session is drivable from here on


def _drop_pane_session(task_number: int | None, platform: str, ws: Any) -> None:
    """The session ended: hand the task's driver to the next one still live."""
    if not task_number:
        return
    t = int(task_number)
    cur = _PANE_SESSIONS.get((t, platform))
    if cur is not None and cur.get("ws") is ws:
        _PANE_SESSIONS.pop((t, platform), None)
    drv = _PANE_DRIVERS.get(t)
    if drv and drv.get("ws") is ws:
        _PANE_DRIVERS.pop(t, None)
        rest = [v for k, v in _PANE_SESSIONS.items() if k[0] == t]
        if rest:
            _PANE_DRIVERS[t] = rest[-1]


def _pane_driver(task_number: int, who: str, platform: str | None) -> dict[str, Any] | None:
    """The session a turn's step lands on: the named platform's, else the
    task's newest. Only ever the requester's own."""
    if platform:
        drv = _PANE_SESSIONS.get((int(task_number), str(platform)))
    else:
        drv = _PANE_DRIVERS.get(int(task_number))
    if not drv or drv.get("requester") != who:
        return None
    return drv


# --- PARKING -----------------------------------------------------------------
# A server-runtime pane used to be torn down the moment its socket dropped —
# and iOS drops it whenever Safari is backgrounded. Switching apps to copy
# a number and coming back would find a half-filled form
# gone. Now a dropped socket PARKS the browser (context, page, cookies, the
# typed form) for a grace window, and the same requester reconnecting to the
# same task re-adopts that exact page. An explicit close still closes at once.
PANE_GRACE_DEFAULT_SECS = 10800  # 3 hours: how long a parked tab is kept
PARK_CAP_PER_REQUESTER = 3       # memory safety: newest 3 parked panes each
# Key: (task, requester) for the "web" pane; (task, requester, platform) for
# a sign-in session (a CONNECT_CARD platform) shown in the pane or its own
# window. One live tab per key, whichever surface is looking at it (P0b).
class _ParkedSlots(dict):
    """Parked panes, one slot PER DEVICE, each with its own history, URL and
    state: the key is (task,
    requester, platform, dev) with dev a ``pane_tabs.dev_key``, so parking
    the Mac mini's tab never evicts the Air's. A short pane key — (task,
    requester) for the web pane, (task, requester, platform) for a sign-in —
    still works everywhere: reading resolves it to that pane's NEWEST slot,
    writing files the entry under its own device's slot."""

    def _resolve(self, key: Any) -> Any:
        if not isinstance(key, tuple) or len(key) > 3 or len(key) < 2:
            return key
        base = _slot_base(key)
        slots = [k for k in dict.keys(self) if len(k) > 3 and k[:3] == base]
        if not slots:
            return key
        return max(slots, key=lambda k: float(dict.__getitem__(self, k).get("parked_at") or 0))

    def __contains__(self, key: Any) -> bool:
        return dict.__contains__(self, self._resolve(key))

    def __getitem__(self, key: Any) -> Any:
        return dict.__getitem__(self, self._resolve(key))

    def __setitem__(self, key: Any, entry: Any) -> None:
        if isinstance(key, tuple) and 2 <= len(key) <= 3 and isinstance(entry, dict):
            key = _slot(key, entry)
        dict.__setitem__(self, key, entry)

    def __delitem__(self, key: Any) -> None:
        dict.__delitem__(self, self._resolve(key))

    def get(self, key: Any, default: Any = None) -> Any:
        return dict.get(self, self._resolve(key), default)

    def pop(self, key: Any, *default: Any) -> Any:
        return dict.pop(self, self._resolve(key), *default)


_PARKED: dict[tuple, dict[str, Any]] = _ParkedSlots()
# The live session per (task, requester), so a second socket for the SAME
# pane (the iOS reconnect whose old socket the server hasn't noticed is dead
# yet, or "open on its own" after "open on the side") makes it park first
# and then takes over the very same tab instead of launching another.
_LIVE_PANES: dict[tuple, dict[str, Any]] = {}

# --- A PARKED PANE STAYS DRIVABLE: Neo can keep working in the browser
# when the person is not there. A turn's pane_act/pane_pilot on a pane whose
# socket dropped re-adopts the parked tab in a HEADLESS session (_NullSocket:
# no human surface) and drives it there. Nobody is looking, so Neo holds the
# wheel without the "Let Neo drive" tap. The human reconnecting displaces the
# headless session exactly like a second surface (_displace_live_pane): it
# parks the page Neo left it on and the human re-adopts that page. The wheel
# does NOT come back with it: whoever held it last still holds it (_PANE_WHEEL
# below) until someone taps. The grace window is the HUMAN's departure: Neo's steps never
# stretch it, and when it runs out the headless session closes for good.
HEADLESS_IDLE_SECS = 300.0   # no Neo step for this long: park again
HEADLESS_TICK_SECS = 5.0
_HEADLESS_LOCKS: "weakref.WeakValueDictionary[tuple, asyncio.Lock]" = weakref.WeakValueDictionary()
# ONE lock per page (pane key), shared by every session that shows it.
_ACT_LOCKS: "weakref.WeakValueDictionary[tuple, asyncio.Lock]" = weakref.WeakValueDictionary()
_HEADLESS_TASKS: set = set()

# WHO HOLDS EACH PANE'S WHEEL, across that pane's sessions.
# A pane is many sockets over its life: a phone that wakes, a
# thread reopened on another device, a headless re-adopt, a takeover. Every
# new session used to start at "you", so a reopen in the middle of Neo's work
# flipped the pane to "You're driving" with no tap and Neo's next step got
# 409 human_driving. The
# wheel moves only on a tap ({"t": "control"}) — or to Neo when nobody is
# looking (headless, viewer closed) — and a new session of the same pane
# starts with whoever held it last. Keyed like _PARKED's base key; forgotten
# after the park grace with no Neo step, and on an explicit close.
_PANE_WHEEL: dict[tuple, tuple[str, float]] = {}


def _remember_wheel(key: tuple | None, who: str) -> None:
    if key is not None:
        _PANE_WHEEL[key] = (who, _now())


def _prior_wheel(key: tuple | None) -> str | None:
    rec = _PANE_WHEEL.get(key) if key is not None else None
    if rec is None:
        return None
    if _now() - rec[1] >= _grace_secs():
        _PANE_WHEEL.pop(key, None)
        return None
    return rec[0]


# Pane step caps (from a burst diagnosis). The CLI
# (tools/neo_pane.py) gives up at STEP_DEFAULT_S=30 / STEP_MAX_S=40; a server
# step that outlives it keeps act_lock and the turn's retry queues behind an
# orphan whose answer goes to nobody. So: a screenshot gets 12s (+ one short
# retry after bringing the tab to front), and the WHOLE act is capped at
# STEP_MAX_S - 2.
_PANE_SHOT_TIMEOUT_MS = 12000
_PANE_SHOT_RETRY_MS = 6000
_PANE_ACT_CAP_S = 38.0


class _ScreenshotStalled(Exception):
    """Chrome produced no frame for the tab (hidden/occluded/backgrounded)."""


async def _pane_screenshot(p, c, mask) -> bytes:
    """``p.screenshot`` with a server timeout well under the CLI's cap. On a
    stall, bring the tab to front once and retry with a short timeout; still
    stalled raises ``_ScreenshotStalled`` (the route answers 422)."""
    try:
        return await p.screenshot(type="jpeg", quality=60, mask=mask,
                                  timeout=_PANE_SHOT_TIMEOUT_MS)
    except Exception as e:  # noqa: BLE001
        if "timeout" not in type(e).__name__.lower():
            raise
    try:
        if c is not None:
            await asyncio.wait_for(c.send("Page.bringToFront"), 3)
        else:
            await asyncio.wait_for(p.bring_to_front(), 3)
    except Exception:  # noqa: BLE001 — best effort, the retry decides
        pass
    try:
        return await p.screenshot(type="jpeg", quality=60, mask=mask,
                                  timeout=_PANE_SHOT_RETRY_MS)
    except Exception as e:  # noqa: BLE001
        if "timeout" not in type(e).__name__.lower():
            raise
        raise _ScreenshotStalled() from e


async def _capped_act(coro, kind: str, cap: float | None = None) -> tuple[int, dict[str, Any]]:
    """Run one pane act under a hard cap so it never outlives the CLI that
    asked for it. Cancelling releases act_lock (``async with``)."""
    cap = _PANE_ACT_CAP_S if cap is None else cap
    try:
        return await asyncio.wait_for(coro, cap)
    except asyncio.TimeoutError:
        log.warning("browser-pane: act %r exceeded %.0fs cap; cancelled", kind, cap)
        return 504, {"ok": False, "error": "step_timeout", "action": kind,
                     "cap_s": cap,
                     "msg": f"The {kind or 'pane'} step did not finish within {cap:.0f}s "
                            "and was stopped; check the page (read) and retry."}


# ---- pane act speed -------------------------------------------
# F1: a step that changes the page starts a screencast burst on the same relay
# and event loop as the step's own CDP replies, so the replies queue behind
# frames. Chrome sends the next frame only after an ack, so while a step holds
# act_lock in a pane NOBODY is watching (headless / viewer left) the ack is
# held back a little: frames drop to ~1 per hold, the act's round trips go
# first. The hold ends the moment the lock frees. Normal viewing is untouched.
_ACT_FRAME_ACK_HOLD_S = 0.75


def _frame_ack_delay(headless: bool, viewer_left: Any, act_locked: bool) -> float:
    """Seconds to hold a screencast frame ack: only while a step runs AND no
    human is looking; 0 otherwise (today's immediate ack)."""
    if act_locked and (headless or bool(viewer_left)):
        return _ACT_FRAME_ACK_HOLD_S
    return 0.0


async def _hold_frame_ack(delay: float, still_locked) -> None:
    """Wait at most ``delay`` s, returning early once ``still_locked()`` is
    False. Inline sleep in the caller's task: nothing spawned, nothing to leak."""
    end = time.monotonic() + max(0.0, delay)
    while still_locked():
        left = end - time.monotonic()
        if left <= 0:
            return
        await asyncio.sleep(min(0.1, left))


# F2: where an act's wall time goes. The route opens a legs dict in a context
# var; the pane closure adds its legs (ms). One INFO line for an act over
# _SLOW_ACT_S. Names and numbers only: never a selector, text or value.
_ACT_LEGS: "contextvars.ContextVar[dict | None]" = contextvars.ContextVar(
    "pane_act_legs", default=None)
_SLOW_ACT_S = 1.0
_ACT_LEG_NAMES = ("gate", "control", "lock", "step", "screenshot", "title", "after",
                  # measured: 95% of a slow act was outside the legs
                  # above. body = request parse; driver = _ensure_driver;
                  # pre = the rest of the route before the gate; tab = a
                  # background tab's page lookup + CDP session; notice = the
                  # "Neo is driving" ws send; detach = the background CDP
                  # detach; redo = the dead-browser evict + reconnect; other =
                  # total minus every leg (what is STILL unmeasured).
                  "body", "driver", "pre", "tab", "notice", "detach", "redo", "other")
# Legs timed INSIDE another leg (screenshot runs inside step): never summed
# into the remainder twice.
_NESTED_LEGS = ("screenshot",)
_KIND_RE = re.compile(r"^[a-z_]{1,24}$")


def _leg(name: str, since: float) -> float:
    """Add the ms since ``since`` to leg ``name`` of the current act (if any is
    being timed); return now, so legs chain."""
    now = time.monotonic()
    legs = _ACT_LEGS.get()
    if legs is not None:
        legs[name] = legs.get(name, 0.0) + (now - since) * 1000.0
    return now


async def _timed(name: str, coro):
    """Await ``coro`` and add its wall time to leg ``name``."""
    t = time.monotonic()
    try:
        return await coro
    finally:
        _leg(name, t)


def _leg_pre() -> None:
    """Record ``pre``: route start to now, less the body and driver legs
    already counted (legs stay disjoint so ``other`` is a true remainder)."""
    legs = _ACT_LEGS.get()
    if legs is None or "_t0" not in legs:
        return
    ms = (time.monotonic() - legs["_t0"]) * 1000.0
    legs["pre"] = max(0.0, ms - (legs.get("body") or 0.0) - (legs.get("driver") or 0.0))


def _act_kind_label(kind: Any) -> str:
    """A pane action name for the log: a known action as is; any other name
    as ``other:<name>`` only when it is a bare identifier (never a selector,
    text or value); anything else just ``other``."""
    if kind in _PANE_ACTIONS:
        return str(kind)
    if isinstance(kind, str) and _KIND_RE.match(kind):
        return f"other:{kind}"
    return "other"


def _log_slow_act(task_number: Any, kind: Any, legs: dict, total_s: float) -> bool:
    if total_s < _SLOW_ACT_S:
        return False
    k = _act_kind_label(kind)
    vals = {n: float(legs.get(n) or 0) for n in _ACT_LEG_NAMES if n != "other"}
    measured = sum(v for n, v in vals.items() if n not in _NESTED_LEGS)
    vals["other"] = max(0.0, total_s * 1000.0 - measured)
    parts = " ".join(f"{n}={int(vals.get(n) or 0)}ms" for n in _ACT_LEG_NAMES)
    log.warning("browser-pane: slow act task=%s kind=%s total=%dms %s desktop=%s",
             task_number, k, int(total_s * 1000), parts,
             "1" if legs.get("_desktop") else "0")
    return True


# F3: the title read after every act is one more CDP round trip over the
# relay. Bounded, with the last known title as the fallback; skipped for
# steps that cannot change the title when a title is already known.
_TITLE_TIMEOUT_S = 0.5
_TITLE_STABLE_KINDS = frozenset({"scroll", "screenshot", "read"})


async def _bounded_title(p, kind: str, fallback: str | None,
                         timeout: float | None = None) -> str | None:
    if fallback is not None and kind in _TITLE_STABLE_KINDS:
        return fallback
    try:
        return await asyncio.wait_for(p.title(), _TITLE_TIMEOUT_S if timeout is None else timeout)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 — timeout or a page mid-navigation
        return fallback


def _act_lock(key: tuple | None) -> asyncio.Lock:
    if key is None:
        return asyncio.Lock()
    lk = _ACT_LOCKS.get(key)
    if lk is None:
        lk = asyncio.Lock()
        _ACT_LOCKS[key] = lk
    return lk


def _opened_by_a_task(ws: Any) -> bool:
    """Is a task or a job, not a person, at the other end of this socket?"""
    from neo.web import turn_auth as _ta
    session = (getattr(ws, "scope", None) or {}).get("session") or {}
    return _ta.from_turn(session.get("user"))


class _NullSocket:
    """The surface of a headless pane session: sends go nowhere (the last
    failure is kept for the caller), receive blocks until close() and then
    reads as a disconnect, which is how the session parks again."""

    headless = True

    def __init__(self, app: Any = None) -> None:
        self.app = app
        self.application_state = WebSocketState.CONNECTED
        self.ready = asyncio.Event()
        self._closed = asyncio.Event()
        self.last_error: str | None = None

    async def send_text(self, raw: str) -> None:
        try:
            m = json.loads(raw)
        except Exception:  # noqa: BLE001
            return
        if m.get("t") == "error" or (m.get("t") == "state" and m.get("state") == "failed"):
            self.last_error = m.get("reason") or "failed"

    async def receive_text(self) -> str:
        await self._closed.wait()
        raise WebSocketDisconnect(1000)

    async def close(self, *_a: Any, **_k: Any) -> None:
        self.application_state = WebSocketState.DISCONNECTED
        self._closed.set()


# --- DEAD BROWSERS AND DEAD DEVICES -------------------
# RC-3: a relay swap (cdp_relay replaces a device's socket about every 15
# min) kills the Playwright browser a pane session holds. The cached driver
# then answered `act new_tab` with an uncaught TargetClosedError -> HTTP 500.
# Now the route spots a dead browser, ends that session (it parks the bridge
# tab like any dropped socket) and goes through the normal reconnect path.
# RC-4: a parked/pinned device that refuses connects kept being retried
# forever (about 30 attempts in 35 min on the Air). After DEVICE_DEAD_AFTER
# consecutive runtime_unreachable connects the answer is ``device_dead``,
# naming the device, so the caller moves to another one.
DEVICE_DEAD = "device_dead"
DEVICE_DEAD_AFTER = 3
_DEVICE_UNREACHABLE: dict[tuple[str, str], int] = {}
_DEAD_BROWSER_MARKERS = (
    "target page, context or browser has been closed",
    "browser has been closed", "browser has disconnected",
    "target closed", "connection closed",
)


def _is_dead_browser_error(err: Any) -> bool:
    """Whether ``err`` (an exception, or an act's error name/message) means
    the Playwright browser/context behind a session is gone."""
    if isinstance(err, BaseException):
        if type(err).__name__ == "TargetClosedError":
            return True
        text = str(err)
    else:
        text = str(err or "")
    low = text.lower()
    return low == "targetclosederror" or any(m in low for m in _DEAD_BROWSER_MARKERS)


def _browser_connected(browser: Any) -> bool:
    """False only when we KNOW the browser is disconnected."""
    if not browser:  # no live handle: let the caller try (not the fallback gate)
        return True
    try:
        return bool(browser.is_connected())
    except Exception:  # noqa: BLE001
        return True


def _is_relay_url(url: str | None) -> bool:
    try:
        from neo.web import cdp_relay as _cr
        return bool(_cr.is_relay_url(url))
    except Exception:  # noqa: BLE001
        return False


async def _close_ws_once(ws: Any) -> None:
    """Close ``ws`` at most once, and never raise.

    A relay disconnect and the session teardown both closed the same socket,
    and the first close usually landed after the client had already gone, so
    uvicorn raised "Unexpected ASGI message 'websocket.close', after sending
    'websocket.close'" from a fire-and-forget task (66 tracebacks in the prod
    journal). Every close of a pane socket goes through here."""
    if ws is None or getattr(ws, "_neo_closed", False):
        return
    try:
        ws._neo_closed = True
    except Exception:  # noqa: BLE001 — a socket that takes no attributes
        pass
    try:
        if (getattr(ws, "application_state", WebSocketState.CONNECTED) != WebSocketState.CONNECTED
                or getattr(ws, "client_state", WebSocketState.CONNECTED) == WebSocketState.DISCONNECTED):
            return
        await ws.close()
    except Exception as e:  # noqa: BLE001 — already closed under us: done
        log.debug("browser-pane: socket already closed (%s)", e)


def _watch_disconnect(browser: Any, ws: Any, task_number: Any, device_id: Any) -> None:
    """End the session on ``ws`` as soon as ``browser`` disconnects."""
    def _gone(*_a: Any) -> None:
        log.warning("browser-pane: relay browser disconnected: task=%s device=%s; "
                    "ending the session so it parks and reconnects", task_number, device_id)
        try:
            asyncio.ensure_future(_close_ws_once(ws))
        except Exception:  # noqa: BLE001
            pass
    try:
        browser.on("disconnected", _gone)
    except Exception:  # noqa: BLE001
        log.debug("browser-pane: could not watch disconnect", exc_info=True)


def _canon_device_id(who: str | None, dev: Any) -> str:
    val = str(dev or "").strip()
    if val.startswith("desktop:"):
        val = val[8:]
    if not val or not who:
        return val
    try:
        d = _find_device(val, _devices().visible_devices(who))
        if d and d.get("device_id"):
            return str(d["device_id"])
    except Exception:  # noqa: BLE001
        pass
    return val


def _note_unreachable(ws: Any, who: str | None, dev: Any) -> int:
    """One more consecutive refused connect on ``dev``; the running count.
    The socket remembers which device it was so the caller can name it."""
    dev_id = _canon_device_id(who, dev)
    if not dev_id or not who:
        return 0
    k = (str(who), dev_id)
    _DEVICE_UNREACHABLE[k] = _DEVICE_UNREACHABLE.get(k, 0) + 1
    try:
        ws.unreachable_device = dev_id
    except Exception:  # noqa: BLE001
        pass
    return _DEVICE_UNREACHABLE[k]


def _note_reachable(who: str | None, dev: Any) -> None:
    if who and dev:
        _DEVICE_UNREACHABLE.pop((str(who), str(dev)), None)


def _dead_device_reason(who: str, ns: Any, reason: str) -> str:
    """``reason``, or a ``device_dead`` reason once the device this attempt
    went to has refused DEVICE_DEAD_AFTER connects in a row."""
    dev_id = getattr(ns, "unreachable_device", None)
    if not dev_id or "runtime_unreachable" not in (reason or ""):
        return reason
    n = _DEVICE_UNREACHABLE.get((str(who), str(dev_id)), 0)
    if n < DEVICE_DEAD_AFTER:
        return reason
    label = ""
    try:
        d = _devices().find_device(who, dev_id)
        label = str((d or {}).get("label") or "")
    except Exception:  # noqa: BLE001
        pass
    return "\t".join((DEVICE_DEAD, str(dev_id), label.replace("\t", " "), str(n)))


async def _evict_dead_driver(task_number: int, drv: dict[str, Any], why: str,
                             wait: float = 10.0) -> None:
    """End ``drv``'s session (its browser is dead): it parks the bridge tab
    and drops the driver, exactly like a dropped socket. Waits (bounded)
    until the driver is gone so the next _ensure_driver reconnects."""
    log.warning("browser-pane: evicting dead driver: task=%s why=%s", task_number, why)
    ws = drv.get("ws")
    try:
        if ws is not None:
            await ws.close()
    except Exception:  # noqa: BLE001
        pass
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if all(v is not drv for v in _PANE_SESSIONS.values()) \
                and _PANE_DRIVERS.get(int(task_number)) is not drv:
            return
        await asyncio.sleep(0.1)
    # The session did not wind down in time: unhook it by hand.
    for k in [k for k, v in _PANE_SESSIONS.items() if v is drv]:
        _PANE_SESSIONS.pop(k, None)
    if _PANE_DRIVERS.get(int(task_number)) is drv:
        _PANE_DRIVERS.pop(int(task_number), None)
        rest = [v for k, v in _PANE_SESSIONS.items() if k[0] == int(task_number)]
        if rest:
            _PANE_DRIVERS[int(task_number)] = rest[-1]


def _note_cdp(device: dict[str, Any] | None, ok: bool, err: Any = None) -> None:
    """RC-1: record a real CDP attempt over a RELAY so bridge_ready stops
    claiming a device whose relay carries no working CDP. Never raises."""
    try:
        url = (device or {}).get("cdp_url")
        if device and _is_relay_url(url):
            _devices().note_cdp_attempt(device.get("device_id"), url, ok,
                                        f"{type(err).__name__}: {err}" if err else None)
    except Exception:  # noqa: BLE001
        log.debug("note_cdp_attempt failed", exc_info=True)


def _drv_dead(drv: dict[str, Any] | None) -> bool:
    try:
        return bool(drv) and "alive" in drv and not drv["alive"]()
    except Exception:  # noqa: BLE001
        return False


# --- ONE PARKED SLOT PER DEVICE: picking a device changes the view at once,
# and each device keeps its own URL and back history, never shared. A pane parks
# into (task, requester, platform, device): switching the pane from
# device A to device B parks A's tab in A's slot, and switching back
# re-adopts THAT tab, its URL and its back history — B never replaces it,
# and B's page is never carried onto A.
# The Back-history floor of every tab this server has shown, by its target
# id: a tab re-shown later — a device switch and back, or a
# turn's new_tab on the same device in between — keeps the floor it was
# first given, so its own earlier pages stay reachable with Back.
_NAV_FLOORS: dict[str, Any] = {}
_NAV_FLOORS_CAP = 512


def _remember_floor(target_id: str, floor: Any) -> None:
    _NAV_FLOORS.pop(target_id, None)
    _NAV_FLOORS[target_id] = floor
    while len(_NAV_FLOORS) > _NAV_FLOORS_CAP:
        _NAV_FLOORS.pop(next(iter(_NAV_FLOORS)))


def _slot_base(key: tuple) -> tuple:
    """(task, requester, platform) of a pane key or a parked slot key."""
    return (key[0], key[1], key[2] if len(key) > 2 else WEB_PLATFORM)


def _slot(key: tuple, entry: dict[str, Any] | None) -> tuple:
    """The parked slot a pane ``key`` + ``entry`` belongs in."""
    if len(key) > 3:
        return key
    return _slot_base(key) + (_tabs.dev_key(entry) or "server",)


def _target_dev(requester: str | None, runtime: str | None,
                want_rec: dict[str, Any] | None = None,
                pin_dev: str | None = None) -> str | None:
    """The browser (a ``pane_tabs.dev_key``) a new socket asked for, or None
    for "auto" (re-adopt whichever device parked last). An explicit device
    that can't be resolved answers a key no slot has, so nothing from another
    device is resumed in its place."""
    if pin_dev:
        return pin_dev
    if want_rec is not None:
        return _tabs.dev_key(want_rec) or None
    if runtime in (None, "", "auto"):
        return None
    if runtime in ("vps", "cloud", "server"):
        return "server"
    try:
        d = _find_device(runtime, _devices().visible_devices(requester))
    except Exception:  # noqa: BLE001
        d = None
    if d is not None and d.get("device_id"):
        return f"desktop:{d['device_id']}"
    return f"desktop:{runtime}"


def _parked_for(task_number: int, who: str, platform: str | None,
                dev: str | None = None) -> tuple | None:
    """The requester's live parked slot in this task (named platform, else
    any; named device, else any — the newest), or None."""
    keys = [k for k, v in _PARKED.items()
            if k[0] == int(task_number) and k[1] == who and _parked_alive(v)
            and (platform is None or (k[2] if len(k) > 2 else WEB_PLATFORM) == platform)
            and (dev is None or (k[3] if len(k) > 3 else "") == dev)]
    if not keys:
        return None
    return max(keys, key=lambda k: float(_PARKED[k].get("parked_at") or 0))


async def _ensure_driver(app: Any, task_number: int, who: str,
                         platform: str | None, timeout: float = 60.0,
                         want_tab: str | None = None,
                         autostart: bool = False,
                         start_url: str | None = None,
                         device: str | None = None,
                         ) -> tuple[dict[str, Any] | None, str | None]:
    """The driver a turn's step lands on: the live session if there is one,
    else a headless session re-adopting the requester's PARKED pane, else a
    headless session bound to a tab the thread owns (``want_tab``, or its
    current one). Only ever the requester's own.

    Returns ``(driver, reason)``. ``reason`` is None whenever a driver comes
    back (including None for "nothing at all to adopt" — a true 404). A
    FAILED re-adopt attempt (the parked tab is still there, but its bridge
    device refused the reconnect) answers ``(None, "<why>")`` instead of a
    bare None, so a caller can tell "still parked, try again" from "gone" —
    conflating the two used to answer a flat 404 no_pane for an unreachable
    desktop bridge and leave the agent asking the human to reopen a pane
    that was never actually closed.

    ``autostart`` (Neo can start a session browser and drive it on its own, on
    any device): with
    nothing at all to adopt, START a fresh web-pane session instead of
    answering no_pane — headless, so Neo holds the wheel from the first
    step, on the same runtime the pane's "auto" picker would choose
    (``_device_for``: this task's device, the requester's remembered pick,
    else the server browser). It is an ordinary pane session: pane_status
    shows it, and the human opening the pane displaces it and takes over
    the very same tab. Web pane only — a connect-card platform still needs
    its card.

    ``device`` (a ``pane_tabs.dev_key``): the step is for THAT
    browser — its live session, else its parked slot, else its own current
    tab, else (autostart) a fresh session there. While the human is LOOKING
    at another device the answer is ``(None, "other_device_shown")``: a
    headless session would take the pane away from them. While Neo's own
    HEADLESS session is live on another device it is ``(None,
    LIVE_ON_OTHER_DEVICE...)``: a pane holds one live session, so every path
    below would hand back that session and run the step on the WRONG device
    while answering ok (resultA2: goto device=<mini> ran on the
    Air three times)."""
    drv = _pane_driver(task_number, who, platform)
    if drv and (device is None or _drv_dev(drv) == device):
        return drv, None
    if drv and not getattr(drv.get("ws"), "headless", False):
        return None, "other_device_shown"
    if drv:
        # Never fall through to re-adopt/autostart: both return THIS driver.
        return None, _live_elsewhere(drv, device)
    await _reap_expired()
    connecting = [v for k, v in _LIVE_PANES.items()
                  if k[0] == int(task_number) and k[1] == who
                  and (platform is None or (k[2] if len(k) > 2 else WEB_PLATFORM) == platform)
                  and not getattr(v.get("ws"), "headless", False)]
    if connecting:
        # The human's pane is mid-(re)connect — e.g. moving to the device they
        # just picked. A headless re-adopt now would displace it, or drive
        # the tab on the device they left. Say so; retry shortly.
        return None, "pane_connecting"
    key = _parked_for(task_number, who, platform, dev=device)
    br = _pane_browser(task_number, who)
    if (device is None and key is not None and want_tab is None
            and not _on_pane_browser(_PARKED.get(key), br)):
        # A pane parked on the browser the pane has since moved AWAY from is
        # not the default target; only an explicit tab= reaches it.
        key = None
    if want_tab:
        rec = _tabs.get(task_number, who, want_tab)
    elif device is not None:
        rec = _tabs.current_on(task_number, who, device, platform)
    else:
        rec = _pane_current_tab(task_number, who, platform, br)
    if key is None and rec is None:
        if not autostart or (platform or WEB_PLATFORM) != WEB_PLATFORM:
            return None, None
        return await _autostart_driver(app, task_number, who, start_url, min(timeout, 45.0),
                                       runtime=_dev_runtime(device), device=device)
    if key is None:
        # No parked pane, but the thread owns a live tab (a turn handed one
        # off, or the pane was closed while another tab stayed): bind to it.
        plat = platform or rec.get("platform") or WEB_PLATFORM
        key = _pane_key(task_number, who, plat)
        want_tab = rec["id"]
    else:
        plat = key[2] if len(key) > 2 else WEB_PLATFORM
    lock = _HEADLESS_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _HEADLESS_LOCKS[key] = lock
    async with lock:  # one re-adoption per pane, however many steps race
        drv = _pane_driver(task_number, who, plat)
        if drv:
            if device is not None and _drv_dev(drv) != device:
                return None, _live_elsewhere(drv, device)
            return drv, None
        entry = _PARKED.get(key) if len(key) > 3 else None
        if entry is not None and not _parked_alive(entry):
            entry = None
        if (entry is not None and rec is not None and want_tab is not None
                and not _on_pane_browser(rec, _parked_browser(entry))):
            # The tab to bind lives in another browser than the parked pane:
            # open on the TAB's device, never resume the parked one.
            entry = None
        if entry is None and rec is None:
            return None, None
        start = (entry or {}).get("start_url") or (rec or {}).get("start_url") \
            or (rec or {}).get("url") or "about:blank"
        ns = _NullSocket(app)
        run = asyncio.create_task(_run_session(
            ns, plat, _social_browser() if plat != WEB_PLATFORM else None,
            int(task_number), requester=who,
            runtime=("auto" if entry is not None else
                     ((rec.get("device_id") or "auto") if rec.get("runtime") == "desktop"
                      else "vps")),
            start_url=start if plat == WEB_PLATFORM else None,
            want_tab=want_tab,
            # Resume THAT device's parked slot, never another's.
            **({"pin_dev": key[3]} if entry is not None and len(key) > 3 else {})))
        _HEADLESS_TASKS.add(run)
        run.add_done_callback(_HEADLESS_TASKS.discard)
        rdy = asyncio.ensure_future(ns.ready.wait())
        try:
            await asyncio.wait({run, rdy}, timeout=timeout,
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            rdy.cancel()
        if ns.ready.is_set() and not run.done():
            log.info("browser-pane headless re-adopt: task=%s platform=%s", task_number, plat)
            return _pane_driver(task_number, who, plat), None
        await ns.close()
        reason = _dead_device_reason(who, ns, ns.last_error or "timeout")
        log.warning("browser-pane headless re-adopt failed: task=%s why=%s",
                    task_number, reason)
        # Still parked (or still a thread-owned tab) — a failed reconnect
        # attempt must never read as "the pane is gone".
        return None, reason


def _may_autostart(request: Any, task_number: int) -> bool:
    """Whether this request may START a pane in ``task_number``: the task
    must exist and be one the requester can open (owner or shared — the same
    gate as every task route). Fails CLOSED: no app/store, no task, or an
    error means no new browser (an existing pane is still re-adopted)."""
    try:
        store = request.app.state.store
        task = store.get_task(int(task_number))
        if not task:
            return False
        from .tasks import _can_access_task
        return bool(_can_access_task(dict(task), request))
    except Exception:  # noqa: BLE001
        return False


LIVE_ON_OTHER_DEVICE = "pane_live_on_other_device"


def _live_elsewhere(drv: dict[str, Any], device: str | None) -> str:
    """The ``_ensure_driver`` reason for "a session is live, but on another
    device than the ``device=`` the step named" — tab-joined like DEVICE_DEAD
    so ``_no_driver_response`` can name both devices."""
    label = str(drv.get("device") or "")
    return "\t".join((LIVE_ON_OTHER_DEVICE, _drv_dev(drv), label.replace("\t", " "),
                      device or ""))


def _drv_dev(drv: dict[str, Any] | None) -> str:
    """The ``pane_tabs.dev_key`` of the browser a live session streams."""
    if not drv or not drv.get("runtime"):
        return ""
    return _tabs.dev_key({"runtime": drv.get("runtime"), "device_id": drv.get("device_id")})


def _dev_runtime(dev: str | None) -> str:
    """The runtime pick that opens a session on ``dev`` ("auto" for None)."""
    if not dev:
        return "auto"
    if dev == "server":
        return "vps"
    return dev.split(":", 1)[1] if dev.startswith("desktop:") and dev[8:] else "auto"


async def _autostart_driver(app: Any, task_number: int, who: str,
                            start_url: str | None, timeout: float,
                            runtime: str = "auto",
                            device: str | None = None,
                            ) -> tuple[dict[str, Any] | None, str | None]:
    """Start a NEW headless web-pane session for ``who`` in ``task_number``
    and return its driver (see ``_ensure_driver(autostart=True)``).
    ``device`` is the step's requested dev key: a session that went live on
    ANOTHER device while we waited for the lock is a LIVE_ON_OTHER_DEVICE
    refusal, never that session."""
    key = _pane_key(task_number, who, WEB_PLATFORM)
    lock = _HEADLESS_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _HEADLESS_LOCKS[key] = lock
    async with lock:  # one fresh session per pane, however many steps race
        drv = _pane_driver(task_number, who, WEB_PLATFORM)
        if drv:
            if device is not None and _drv_dev(drv) != device:
                return None, _live_elsewhere(drv, device)
            return drv, None
        ns = _NullSocket(app)
        run = asyncio.create_task(_run_session(
            ns, WEB_PLATFORM, None, int(task_number), requester=who,
            runtime=runtime, start_url=_web_start_url(start_url) or "about:blank"))
        _HEADLESS_TASKS.add(run)
        run.add_done_callback(_HEADLESS_TASKS.discard)
        rdy = asyncio.ensure_future(ns.ready.wait())
        try:
            await asyncio.wait({run, rdy}, timeout=timeout,
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            rdy.cancel()
        if ns.ready.is_set() and not run.done():
            log.info("browser-pane autostart: task=%s requester=%s", task_number, who)
            return _pane_driver(task_number, who, WEB_PLATFORM), None
        await ns.close()
        reason = _dead_device_reason(who, ns, ns.last_error or "timeout")
        log.warning("browser-pane autostart failed: task=%s why=%s", task_number, reason)
        if reason.startswith(DEVICE_DEAD):
            return None, reason
        return None, f"autostart_failed: {reason}"


def _device_arg(who: str, raw: Any) -> tuple[str | None, JSONResponse | None]:
    """A turn's optional ``device=`` as a ``pane_tabs.dev_key``:
    "server"/"vps"/"cloud", a device label or id, or a dev key itself.
    Absent: (None, None), the device the user is viewing. A device that is
    not one of the requester's answers 404 device_unknown, never a guess."""
    val = str(raw or "").strip()
    if not val:
        return None, None
    if val in ("server", "vps", "cloud"):
        return "server", None
    if val.startswith("desktop:"):
        val = val[8:]
    try:
        d = _find_device(val, _devices().visible_devices(who))
    except Exception:  # noqa: BLE001
        d = None
    if d is None or not d.get("device_id"):
        return None, JSONResponse({"ok": False, "error": "device_unknown", "device": val},
                                  status_code=404)
    return f"desktop:{d['device_id']}", None


def _no_driver_response(reason: str | None) -> JSONResponse:
    """The answer when ``_ensure_driver`` comes back with no driver: a true
    404 ``no_pane`` when there was nothing at all to adopt, or a 503 naming
    the real ``reason`` (the tab is still parked; its bridge device just
    refused THIS reconnect attempt) so a caller never reads "temporarily
    unreachable" as "the pane is gone" and asks the human to reopen a pane
    that was never closed."""
    if reason and reason.startswith(DEVICE_DEAD):
        # RC-4: the same device refused DEVICE_DEAD_AFTER connects in a row.
        # Name it, so the caller passes device=<another> instead of retrying.
        _, dev_id, label, n = (reason.split("\t") + ["", "", ""])[:4]
        return JSONResponse({
            "ok": False, "error": DEVICE_DEAD, "device_id": dev_id,
            "device": label or dev_id, "attempts": int(n) if n.isdigit() else None,
            "msg": (f"{label or dev_id} refused {n or DEVICE_DEAD_AFTER} connects in a row. "
                    "Retry with device=<another device> (or device=server); do not "
                    "keep retrying this one.")}, status_code=503)
    if reason and reason.startswith("autostart_failed"):
        # Nothing was open, and starting a browser failed (no reachable
        # device AND no server Chromium, a timeout): say why, verbatim.
        return JSONResponse({"ok": False, "error": reason}, status_code=503)
    if reason and reason.startswith(LIVE_ON_OTHER_DEVICE):
        _, live, label, want = (reason.split("\t") + ["", "", ""])[:4]
        return JSONResponse({
            "ok": False, "error": LIVE_ON_OTHER_DEVICE,
            "live_device": live, "live_device_label": label or live,
            "requested_device": want,
            "msg": (f"The pane's session is live on {label or live}, not {want}; the "
                    "step did NOT run. Act there (omit device=), or close/park that "
                    "session first.")}, status_code=409)
    if reason == "other_device_shown":
        return JSONResponse({"ok": False, "error": reason,
                             "msg": "The person is looking at this pane on another "
                                    "device. Act there (omit device=), or ask them to "
                                    "switch Runs on to the device you want."},
                            status_code=409)
    if reason == "pane_connecting":
        return JSONResponse({"ok": False, "error": reason, "retry_after": 3,
                             "msg": "The pane is connecting (or moving to another "
                                    "device); try again in a few seconds."},
                            status_code=503)
    if reason:
        return JSONResponse({"ok": False, "error": reason, "parked": True},
                            status_code=503)
    return JSONResponse({"ok": False, "error": "no_pane"}, status_code=404)


def _pane_key(task_number: Any, requester: str | None, platform: str) -> tuple | None:
    """The parking/re-adoption key, or None when the session can't park."""
    if not (task_number and requester):
        return None
    if platform == WEB_PLATFORM:
        return (int(task_number), requester)
    return (int(task_number), requester, platform)


def _grace_secs() -> float:
    raw = (os.environ.get("BROWSER_PANE_GRACE_SECS") or "").strip()
    try:
        val = float(raw) if raw else float(PANE_GRACE_DEFAULT_SECS)
    except ValueError:
        val = float(PANE_GRACE_DEFAULT_SECS)
    return max(val, 0.0)


def _now() -> float:
    """Wall clock for the grace window (patched in tests — never sleep)."""
    return time.time()


def _parked_alive(entry: dict[str, Any] | None) -> bool:
    return bool(entry) and (_now() - float(entry.get("parked_at") or 0)) < _grace_secs()


def _desktop_entry_drivable(who: str, entry: dict[str, Any] | None) -> tuple[bool, str | None]:
    """Whether a parked entry can actually be re-adopted right now.

    A server-side parked entry (no ``desktop`` flag) is drivable whenever it
    is alive — its Chromium is ours, sitting in this process. A desktop/bridge
    entry additionally needs its paired device's bridge to be reachable:
    ``bridge_ready`` is the same cheap, heartbeat-derived signal every other
    caller in this file uses (``_device_for``), never a live probe. Reporting
    ``drivable: True`` off elapsed time alone let a pane whose bridge was
    refusing connections still claim it could be driven, so nothing ever
    re-attached and the agent had to ask the human to reopen it by hand.
    Returns ``(drivable, reason)``."""
    if not entry or not entry.get("desktop"):
        return True, None
    device = _devices().find_device(who, entry.get("device_id"))
    if not device or not device.get("bridge_ready"):
        return False, "runtime_unreachable"
    return True, None


# A page's CDP target id never changes for the life of that Page object (a
# navigation keeps the target; a closed tab's Page is never reused), so it is
# asked of Chrome ONCE per page. Weak keys: a closed/collected page drops out.
# Staleness is impossible by construction: lookups only walk context.pages
# (the live pages of THIS context), so a closed or foreign page is never
# returned.
_PAGE_TARGET_IDS: "weakref.WeakKeyDictionary[Any, str]" = weakref.WeakKeyDictionary()


async def _target_id_of(context: Any, page: Any) -> str | None:
    """``page``'s CDP target id (its identity in Chrome), or None."""
    try:
        known = _PAGE_TARGET_IDS.get(page)
    except TypeError:  # not weak-referenceable: just ask Chrome
        known = None
    if known:
        return known
    try:
        c = await context.new_cdp_session(page)
        try:
            tid = ((await c.send("Target.getTargetInfo")).get("targetInfo") or {}).get("targetId")
        finally:
            await c.detach()
    except Exception:  # noqa: BLE001
        return None
    if tid:
        try:
            _PAGE_TARGET_IDS[page] = tid
        except TypeError:
            pass
    return tid


async def _target_info_of(context: Any, page: Any) -> dict[str, Any]:
    """``page``'s CDP targetInfo (targetId, openerId, ...), or {}."""
    try:
        c = await context.new_cdp_session(page)
        try:
            return (await c.send("Target.getTargetInfo")).get("targetInfo") or {}
        finally:
            await c.detach()
    except Exception:  # noqa: BLE001
        return {}


async def _page_by_target(context: Any, target_id: str | None):
    """The page in ``context`` whose CDP target id is ``target_id``.

    A page whose id is already known costs no CDP round trip; only a page not
    seen before opens a session (before: every page, on every call)."""
    if not target_id:
        return None
    for pg in list(context.pages):
        if await _target_id_of(context, pg) == target_id:
            return pg
    return None


# --- TASK-OWNED TABS ----------------------------
# A pane binds to the tab its THREAD owns, by CDP target id (pane_tabs), and a
# tab the thread does not own is never adopted: not the human's active tab,
# not "the last tab on the same domain", not one whose URL happens to match.
# A new task tab opens in its OWN background window on the human's Chrome, so
# it neither lands in nor takes focus from the window they are working in
# (bugs/bridge-automation-hijacks-active-tab.md).
async def _new_task_tab(context: Any, browser: Any, used_desktop: bool) -> Any:
    """A brand-new page for the thread. On the bridge: its own window, in
    the background, unfocused; a Chrome that refuses those options still
    gets a NEW page (never an existing one)."""
    if not used_desktop or browser is None:
        return await context.new_page()
    before = {id(p) for p in context.pages}
    bcdp = None
    try:
        bcdp = await browser.new_browser_cdp_session()
        tid = None
        for params in ({"url": "about:blank", "newWindow": True,
                        "background": True, "focus": False},
                       {"url": "about:blank", "newWindow": True, "background": True}):
            try:
                tid = (await bcdp.send("Target.createTarget", params)).get("targetId")
                break
            except Exception:  # noqa: BLE001 — an older Chrome: fewer options
                continue
        if tid:
            for _ in range(100):  # Playwright attaches the target shortly
                for pg in list(context.pages):
                    if id(pg) in before:
                        continue
                    if await _target_id_of(context, pg) == tid:
                        return pg
                await asyncio.sleep(0.05)
    except Exception:  # noqa: BLE001
        log.info("browser-pane: background-window tab failed; plain new page",
                 exc_info=True)
    finally:
        if bcdp is not None:
            try:
                await bcdp.detach()
            except Exception:  # noqa: BLE001
                pass
    return await context.new_page()


# The last frame each thread tab showed, so opening the pane paints at once.
# (task, target id).
_LAST_FRAME: dict[tuple[int, str], str] = {}
_LAST_FRAME_CAP = 64


def _remember_frame(task_number: int | None, tab_id: str | None, data: str) -> None:
    if not (task_number and tab_id and data):
        return
    key = (int(task_number), tab_id)
    _LAST_FRAME.pop(key, None)
    _LAST_FRAME[key] = data
    while len(_LAST_FRAME) > _LAST_FRAME_CAP:
        _LAST_FRAME.pop(next(iter(_LAST_FRAME)), None)


def _preview_other_device(rec: dict[str, Any] | None, runtime: str | None) -> bool:
    """True when ``rec`` (the thread's tab) lives somewhere other than the
    runtime this surface explicitly asked for, so its cached frame must not
    be painted as if it were the new browser."""
    if not rec or runtime in (None, "", "auto"):
        return False
    if runtime == "vps":
        return rec.get("runtime") == "desktop"
    if rec.get("runtime") != "desktop":
        return True
    return runtime != rec.get("device_id")


def _pick_elsewhere(requester: str | None, runtime: str | None,
                    rec: dict[str, Any] | None) -> bool:
    """True when an EXPLICIT runtime pick names a different browser than the
    one ``rec`` (a parked pane, or a thread tab) lives on, so the pick must
    win over re-adopting it (pick device B in "Runs on" and the pane must not keep
    streaming device A's parked tab).

    ``rec`` is a parked entry (``desktop``/``device_id``) or a thread tab
    record (``runtime``/``device_id``). "auto" (or no pick) never overrides.
    The pick may be a label or a device_id: it is resolved against the
    requester's visible devices; a pick that resolves to nothing (offline,
    not theirs) is "elsewhere", so the caller's 409 path reports it rather
    than quietly resuming the other device."""
    if not rec or runtime in (None, "", "auto"):
        return False
    on_desktop = bool(rec.get("desktop")) or rec.get("runtime") == "desktop"
    if runtime in ("vps", "cloud", "server"):
        return on_desktop
    if not on_desktop:
        return True
    have = rec.get("device_id")
    if runtime == have:
        return False
    try:
        d = _find_device(runtime, _devices().visible_devices(requester))
    except Exception:  # noqa: BLE001 — unresolvable = not the same device
        d = None
    return not (d is not None and have and d.get("device_id") == have)


# Why a tab went away -> how the pane says Neo closed it, so a tab never
# vanishes with no word. Only NEO's closes are announced;
# a tab the human closed, or Chrome lost, is not news to them.
_GONE_WHY = {
    "broker_idle": "after 15 min idle",
    "broker_review_expired": "after a day waiting on you",
    "broker_memory_pressure": "to free memory",
    "dead_hand": "after 3 h untouched",
}
GONE_NOTICE_SECS = 24 * 3600


def _gone_notice(task_number: int, requester: str,
                 listed: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """The pane's "Neo closed <host> ... Reopen" line: the last tab NEO
    closed for this thread (pane_tabs.gone), or None — when the human closed
    it, it is over a day old, or a tab on that url is open again."""
    g = _tabs.gone(task_number, requester)
    if not g or g.get("why") not in _GONE_WHY:
        return None
    if time.time() - float(g.get("at") or 0) > GONE_NOTICE_SECS:
        return None
    url = str(g.get("url") or "")
    if url and any((t.get("url") or "") == url for t in (listed or [])):
        return None
    host = (urlparse(url).hostname or "") if url else ""
    host = host[4:] if host.startswith("www.") else host
    return {"id": g.get("id"), "url": url, "why": g["why"], "at": g.get("at"),
            "msg": f"Neo closed {host or 'a tab'} {_GONE_WHY[g['why']]}"}


def _tab_payload(task_number: int, requester: str,
                 dev: str | None = None) -> dict[str, Any]:
    """The {"t": "tabs"} line a pane renders its tab strip from. ``dev``
    (a pane_tabs.dev_key) limits it to the tabs of the device that surface
    streams: the strip never mixes one device's tabs into another's.
    None: every tab (a surface whose device is not known yet)."""
    shown = None
    for (t, _p), drv in _PANE_SESSIONS.items():
        if t == int(task_number) and drv.get("requester") == requester:
            if dev is None or _drv_dev(drv) == dev:
                shown = (drv.get("tab") or (lambda: None))() or shown
    if dev:
        cur = _tabs.current_on(task_number, requester, dev)
        listed = _tabs.listing(task_number, requester, bound=shown, device=dev)
        return {"t": "tabs", "dev": dev, "current": (cur or {}).get("id"),
                "tabs": listed, "gone": _gone_notice(task_number, requester, listed)}
    listed = _tabs.listing(task_number, requester, bound=shown)
    return {"t": "tabs", "current": _tabs.current_id(task_number, requester),
            "tabs": listed, "gone": _gone_notice(task_number, requester, listed)}


async def _broadcast_tabs(task_number: int | None, requester: str | None) -> None:
    """Tell every live surface of the thread what tabs it owns now."""
    if not (task_number and requester):
        return
    for (t, _p), drv in list(_PANE_SESSIONS.items()):
        if t != int(task_number) or drv.get("requester") != requester:
            continue
        line = json.dumps(_tab_payload(int(task_number), requester, _drv_dev(drv) or None))
        try:
            await drv["ws"].send_text(line)
        except Exception:  # noqa: BLE001
            pass


async def _close_bridge_target(requester: str, device_id: str | None,
                               target_id: str) -> bool:
    """Close one bridge tab by target id with no session holding it (the
    dead hand, an explicit close of a background tab)."""
    res = await _bridge_target(requester, device_id, "Target.closeTarget", target_id)
    return res is not None and bool(res.get("success", True))


# A device that does not answer is asked less and less often, up to every
# 15 minutes. A tap on a key card that waits for it asks again at once.
_LOOK_WAIT: dict[str, tuple[float, float]] = {}    # device_id -> (not before, the wait)
LOOK_WAIT_MAX_SECS = 900.0


async def _broker_look(tabs: list[dict]) -> dict[str, dict | None]:
    """What these tabs show now, by id: {} when one is gone, None when its
    device does not say. One connection per device. A tab whose device is not
    known is unknown, never gone; one whose device was removed from Neo is out
    of its reach for good, so it counts as gone. A tab one of these opened, and
    so on down, is in the answer too."""
    out: dict[str, dict | None] = {str(t["id"]): None for t in tabs}
    by_device: dict[str, list[dict]] = {}
    for t in tabs:
        if t.get("surface") == "device" and t.get("requester") and t.get("device_id"):
            by_device.setdefault(str(t["device_id"]), []).append(t)
    for dev, ts in by_device.items():
        try:
            if await asyncio.to_thread(_devices().get_device, dev) is None:
                out.update({str(t["id"]): {} for t in ts})
                continue
        except Exception:  # noqa: BLE001 — cannot tell
            continue
        until, wait = _LOOK_WAIT.get(dev, (0.0, DEAD_HAND_TICK_SECS / 2))
        if time.monotonic() < until:
            continue
        who = next((t["requester"] for t in ts if _device_or_none(t["requester"], dev)),
                   ts[0]["requester"])
        res = await _bridge_target(who, dev, "Target.getTargets")
        if not res or "targetInfos" not in res:
            wait = min(wait * 2, LOOK_WAIT_MAX_SECS)
            _LOOK_WAIT[dev] = (time.monotonic() + wait - 5, wait)
            continue
        _LOOK_WAIT.pop(dev, None)
        shown = {i.get("targetId"): i for i in res["targetInfos"]}
        mine = {str(t["id"]) for t in ts}
        while more := {i for i, info in shown.items()
                       if info.get("openerId") in mine and i not in mine}:
            mine |= more
        out.update({i: shown.get(i) or {} for i in mine})
    return out


def _device_or_none(requester: str, device_id: str) -> dict | None:
    try:
        return _device_for(requester, device_id)
    except Exception:  # noqa: BLE001
        return None


async def _bridge_target(requester: str, device_id: str | None, method: str,
                         target_id: str | None = None) -> dict | None:
    """One browser-level command, about one bridge tab if ``target_id`` is
    given. None: no answer; an empty dict: there is no such tab (any more)."""
    device = _device_or_none(requester, device_id or "auto")
    if device is None:
        return None
    try:
        from playwright.async_api import async_playwright  # noqa: WPS433
    except ImportError:
        return None
    pw = await async_playwright().start()
    try:
        hdrs = _cdp_headers(device["cdp_url"], device.get("device_id"))
        ws_url = await _desktop_ws_endpoint(device["cdp_url"], hdrs)
        browser = await pw.chromium.connect_over_cdp(
            browser_door.device_ws(ws_url), timeout=15000, headers=hdrs or None)
        try:
            bcdp = await browser.new_browser_cdp_session()
            return await bcdp.send(method, {"targetId": target_id} if target_id else {}) or {}
        finally:
            await browser.close()  # over CDP: disconnects, Chrome stays
    except Exception as e:  # noqa: BLE001
        if "No target with given id" in str(e):
            # Already gone reads as closed, on the device it was on. When that
            # is not known, another one not having it says nothing.
            return {} if device_id else None
        log.info("browser-pane: %s on a bridge tab failed", method, exc_info=True)
        return None
    finally:
        await pw.stop()


async def _apply_tab_info(task_number: int, who: str, target_id: str | None,
                          url: str | None, title: str | None) -> None:
    """Write ONE target's url and title, read together off that target, to
    the thread's list and the broker. Never anything keyed by position."""
    if not (task_number and who and target_id):
        return
    if _tabs.get(int(task_number), who, target_id) is None:
        return
    if _tabs.update(int(task_number), target_id, url=url, title=title):
        # Nothing else tells the strip: without this it kept the previous
        # page's title until some other tab event.
        await _broadcast_tabs(int(task_number), who)
    try:
        await asyncio.to_thread(_bb.update_tab, str(target_id), url, title, False)
    except Exception:  # noqa: BLE001 — a broken store must not cost the read
        log.debug("broker update_tab failed", exc_info=True)


async def _flush_tab_urls(task_number: int, who: str) -> None:
    """Record where each live session's pages are RIGHT NOW (url only, no
    title read). The record is otherwise written asynchronously after a
    navigation, so a device pick made just after one could carry over the
    previous page."""
    for (t, _p), drv in list(_PANE_SESSIONS.items()):
        if t != int(task_number) or drv.get("requester") != who:
            continue
        urls_of = drv.get("tab_urls")
        if not callable(urls_of):
            continue
        try:
            urls = await asyncio.wait_for(urls_of(), 2.0)
        except Exception:  # noqa: BLE001 — a dying session
            continue
        for tid, url in (urls or {}).items():
            await _apply_tab_info(int(task_number), who, tid, url, None)


async def _refresh_tab_info(task_number: int, who: str, timeout: float = 3.0) -> None:
    """Re-read url + title of every thread tab a live session can see, each
    from its OWN target (a real case: status reported one tab's URL with
    another page's title). A session that does not answer in time is left
    as last recorded."""
    for (t, _p), drv in list(_PANE_SESSIONS.items()):
        if t != int(task_number) or drv.get("requester") != who:
            continue
        info_of = drv.get("tab_info")
        if not callable(info_of):
            continue
        try:
            info = await asyncio.wait_for(info_of(), timeout)
        except Exception:  # noqa: BLE001 — a dying session
            continue
        for tid, row in (info or {}).items():
            if isinstance(row, dict):
                await _apply_tab_info(int(task_number), who, tid,
                                      row.get("url"), row.get("title"))


def _forget_tab(task_number: int, target_id: str | None, why: str = "closed"
                ) -> dict[str, Any] | None:
    """Drop a tab from the thread's list AND tell the broker it is closed.
    The broker's sync re-registers every tab it still holds
    open, so a tab the pane closed but the broker did not hear about came
    straight back on the next status read: a closed pane still listed it."""
    rec = _tabs.forget(task_number, target_id, why)
    if target_id:
        try:
            _bb.tab_closed(str(target_id), why)
        except Exception:  # noqa: BLE001 — a broken store must not keep a tab open
            log.warning("broker tab_closed failed", exc_info=True)
    return rec


def let_go_tab(task_number: int, requester: str, target_id: str,
               why: str = "let_go") -> None:
    """Take a tab off THIS thread's list and leave it open: it shows Neo's own
    page, so it is the person's. A live pane still showing it must not close
    it on its way out either."""
    tn = int(task_number)
    for key, live in list(_LIVE_PANES.items()):
        if key[0] == tn and key[1] == requester:
            live.setdefault("let_go", set()).add(str(target_id))
    for key, entry in list(_PARKED.items()):
        if key[0] == tn and key[1] == requester and entry.get("desktop") \
                and entry.get("target_id") == target_id:
            _PARKED.pop(key, None)
    _tabs.forget(tn, target_id, why)
    _LAST_FRAME.pop((tn, target_id), None)
    try:
        # The broker keeps one record per tab. Another thread's record stays
        # as it is, or that thread's pane drops the tab on the next tick. A
        # record under this thread is ended, or that tick lists it here again.
        t = _bb.get_tab(str(target_id))
        if t and int(t.get("task") or 0) == tn:
            _bb.tab_closed(str(target_id), why)
    except Exception:  # noqa: BLE001 — a broken store must not stop the caller
        log.warning("broker let-go failed", exc_info=True)


async def close_tab(task_number: int, requester: str, target_id: str,
                    why: str = "closed") -> bool:
    """Close ONE of the thread's tabs — the shown one, a background one or a
    parked one — and never a sibling. False when it is not the requester's."""
    rec = _tabs.get(int(task_number), requester, target_id)
    if rec is None:
        return False
    done = False
    for (t, _p), drv in list(_PANE_SESSIONS.items()):
        if t != int(task_number) or drv.get("requester") != requester:
            continue
        closer = drv.get("close_tab")
        if closer is not None and await closer(target_id, why):
            done = True
            break
    if not done:
        for key, entry in list(_PARKED.items()):
            if key[0] != int(task_number) or key[1] != requester:
                continue
            if entry.get("desktop"):
                if entry.get("target_id") == target_id:
                    _PARKED.pop(key, None)
                continue
            ctx = entry.get("context")
            pg = await _page_by_target(ctx, target_id) if ctx is not None else None
            if pg is None:
                continue
            sib = None
            if pg is entry.get("page"):
                for r in _tabs.listing(int(task_number), requester):
                    if r["id"] != target_id and r.get("runtime") == "server":
                        sib = await _page_by_target(ctx, r["id"])
                        if sib is not None:
                            entry["page"], entry["tab_id"] = sib, r["id"]
                            break
            if pg is entry.get("page") and sib is None:
                # The parked browser's last thread tab: the browser goes too.
                _PARKED.pop(key, None)
                await _close_parked(key, entry, why)
            else:  # a sibling stays parked; close only this one
                try:
                    await pg.close()
                except Exception:  # noqa: BLE001
                    pass
            done = True
            break
    if not done and rec.get("runtime") == "desktop":
        done = await _close_bridge_target(requester, rec.get("device_id"), target_id)
    _forget_tab(int(task_number), target_id, why)
    _LAST_FRAME.pop((int(task_number), target_id), None)
    log.info("browser-pane tab closed: task=%s why=%s closed=%s", task_number, why, done)
    await _broadcast_tabs(task_number, requester)
    return True


DEAD_HAND_TICK_SECS = 60.0
_DEAD_HAND: dict[str, Any] = {"armed": False}


async def _broker_close_unlisted(t: dict) -> bool:
    """A broker tab no thread list holds (an app run's tab on a device)."""
    if t.get("surface") == "device" and t.get("requester"):
        return await _close_bridge_target(t["requester"], t.get("device_id"), t["id"])
    return False


async def _dead_hand_sweep() -> int:
    """Close every thread tab nobody touched (a step, a status read, a human
    looking) within the dead-hand window (3h). First, every tab a
    broker lease registered joins its thread's list (each page and popup of
    an app run shows in the pane), and the broker's lifecycle sweep (15 min
    idle, 1 day review, memory pressure, never a human's) closes its own."""
    n = 0
    try:
        res = await _bglue.sync_tick(_tabs, close_tab, _broker_close_unlisted,
                                     _broadcast_tabs, look=_broker_look)
        n += int(res.get("closed") or 0)
    except Exception:  # noqa: BLE001
        log.warning("browser broker tick failed", exc_info=True)
    try:
        on_neo = {t["id"] for t in _bb.neo_tabs_open()}
    except Exception:  # noqa: BLE001 — cannot tell which: close none now
        log.warning("browser broker state unreadable", exc_info=True)
        return n
    for task, rec in _tabs.expired():
        try:
            if rec.get("runtime") == "desktop" and (
                    rec["id"] in on_neo or _bb.shows_neo(rec.get("url"))):
                # one on Neo's own page is the person's to close
                let_go_tab(task, rec.get("requester") or "", rec["id"], "dead_hand")
            elif await close_tab(task, rec.get("requester") or "", rec["id"], "dead_hand"):
                n += 1
        except Exception:  # noqa: BLE001
            log.warning("browser-pane dead hand failed task=%s", task, exc_info=True)
            _forget_tab(task, rec["id"], "dead_hand")
    return n


def _arm_dead_hand() -> None:
    """Keep the sweep ticking while any thread owns a tab."""
    if _DEAD_HAND["armed"]:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _DEAD_HAND["armed"] = True

    def _tick() -> None:
        async def _go() -> None:
            try:
                await _dead_hand_sweep()
            finally:
                _DEAD_HAND["armed"] = False
                if _tabs._TABS or _broker_has_open():
                    _arm_dead_hand()
        asyncio.ensure_future(_go())
    loop.call_later(DEAD_HAND_TICK_SECS, _tick)


def _broker_has_open() -> bool:
    try:
        return bool(_bb.open_tabs() or _bb.neo_tabs_open())
    except Exception:  # noqa: BLE001
        return False


async def _close_parked(key: tuple[int, str], entry: dict[str, Any], why: str) -> None:
    log.info("browser-pane reap: task=%s requester=%s why=%s url=%s",
             key[0], key[1], why, (entry.get("url") or "")[:120])
    for closer in (entry.get("context"), entry.get("browser")):
        try:
            if closer:
                await closer.close()
        except Exception:  # noqa: BLE001
            pass
    pw = entry.get("pw")
    if pw:
        try:
            await pw.stop()
        except Exception:  # noqa: BLE001
            pass
    plat = key[2] if len(key) > 2 else WEB_PLATFORM
    if not entry.get("desktop"):
        # The server browser is gone, and every thread tab in it with it.
        # (A bridge tab outlives its park: it stays the thread's until the
        # dead hand or an explicit close.)
        for rec in list(_tabs.listing(key[0], key[1])):
            if rec["id"] == entry.get("tab_id") or (
                    rec.get("runtime") == "server" and rec.get("platform") in (None, plat)):
                _forget_tab(key[0], rec["id"], why)
                _LAST_FRAME.pop((int(key[0]), rec["id"]), None)
    cur = _PANE_NOTES.get((key[0], plat)) or _PANES.get(key[0])
    if cur and cur.get("requester") == key[1] and not cur.get("live"):
        _note_pane(key[0], key[1], plat, parked=False)


async def _reap_expired() -> None:
    for key, entry in list(_PARKED.items()):
        if not _parked_alive(entry) and _PARKED.get(key) is entry:
            _PARKED.pop(key, None)
            await _close_parked(key, entry, "grace_expired")


async def _park_pane(key: tuple[int, str], entry: dict[str, Any]) -> None:
    """Park a pane's browser instead of closing it (see above), in ITS
    device's slot: another device's parked tab is never replaced."""
    key = _slot(key, entry)
    old = _PARKED.pop(key, None)
    if old is not None and old.get("context") is not entry.get("context"):
        await _close_parked(key, old, "replaced")
    # A headless session re-parking keeps the HUMAN's departure time: Neo's
    # own steps never stretch the grace window.
    entry["parked_at"] = entry.pop("keep_parked_at", None) or _now()
    _PARKED[key] = entry
    log.info("browser-pane parked: task=%s requester=%s grace=%ss url=%s",
             key[0], key[1], int(_grace_secs()), (entry.get("url") or "")[:120])
    # The cap is MEMORY safety: only a server pane holds a browser here. A
    # parked bridge tab is a device id + target id (the tab lives in that
    # person's Chrome), so a few more of those are cheap.
    mine = sorted((v["parked_at"], k) for k, v in _PARKED.items()
                  if k[1] == key[1] and not v.get("desktop"))
    while len(mine) > PARK_CAP_PER_REQUESTER:
        _, k = mine.pop(0)
        victim = _PARKED.pop(k, None)
        if victim is not None:
            await _close_parked(k, victim, "cap")
    mine = sorted((v["parked_at"], k) for k, v in _PARKED.items()
                  if k[1] == key[1] and v.get("desktop"))
    while len(mine) > PARK_CAP_PER_REQUESTER * 4:
        _, k = mine.pop(0)
        victim = _PARKED.pop(k, None)
        if victim is not None:
            await _close_parked(k, victim, "cap")
    try:
        asyncio.get_running_loop().call_later(
            _grace_secs() + 1, lambda: asyncio.ensure_future(_reap_expired()))
    except RuntimeError:
        pass


async def _unpark(key: tuple[int, str], dev: str | None = None
                  ) -> dict[str, Any] | None:
    """Take a parked pane back for its reconnecting requester (or None):
    the slot for browser ``dev``, else (``dev`` None: "auto") the pane's
    newest parked slot on any device."""
    await _reap_expired()
    if len(key) > 3:
        slot = key
    else:
        base = _slot_base(key)
        slots = [k for k in _PARKED if len(k) > 3 and k[:3] == base
                 and (dev is None or k[3] == dev)]
        slot = max(slots, key=lambda k: float(_PARKED[k].get("parked_at") or 0)) \
            if slots else None
    entry = _PARKED.pop(slot, None) if slot is not None else None
    if entry is None:
        return None
    key = slot
    if entry.get("desktop"):
        # A bridge tab: nothing held here but its device + target id; the
        # session reconnects to that Chrome and finds the tab (or not).
        return entry
    page = entry.get("page")
    try:
        if page is None or page.is_closed():
            await _close_parked(key, entry, "page_gone")
            return None
    except Exception:  # noqa: BLE001
        await _close_parked(key, entry, "page_gone")
        return None
    log.info("browser-pane re-adopted: task=%s requester=%s parked_for=%ss",
             key[0], key[1], int(_now() - float(entry.get("parked_at") or 0)))
    return entry


async def close_pane(task_number: int, requester: str) -> bool:
    """Explicit close: the task's parked panes go away NOW, not after the
    grace — the web pane and any sign-in session shown in it — and so do
    the tabs the thread owns (they are Neo's windows, never the human's)."""
    hit = False
    for tab in _tabs.listing(int(task_number), requester):
        hit = await close_tab(int(task_number), requester, tab["id"], "explicit_close") or hit
    for key in [k for k in _PARKED if k[0] == int(task_number) and k[1] == requester]:
        entry = _PARKED.pop(key, None)
        if entry is not None:
            hit = True
            await _close_parked(key, entry, "explicit_close")
    for key, live in [(k, v) for k, v in _LIVE_PANES.items()
                      if k[0] == int(task_number) and k[1] == requester]:
        hit = True
        live["explicit"] = True
        try:
            await live["ws"].close()
        except Exception:  # noqa: BLE001
            pass
    plats = {k[1] for k in _PANE_NOTES if k[0] == int(task_number)} or {WEB_PLATFORM}
    for plat in plats:
        _note_pane(int(task_number), requester, plat, live=False, parked=False)
    for key in [k for k in _PANE_WHEEL if k[0] == int(task_number) and k[1] == requester]:
        _PANE_WHEEL.pop(key, None)
    return hit


async def _tell_elsewhere(ws: Any) -> None:
    """The tab just moved to another surface (side pane <-> its own window).
    Say so BEFORE closing, so the displaced surface does not auto-reconnect
    and take it straight back (a slot war between two of the owner's own
    windows)."""
    try:
        await ws.send_text(json.dumps({
            "t": "elsewhere", "retry": False,
            "msg": "This browser is open in another window now."}))
    except Exception:  # noqa: BLE001
        pass
    try:
        await ws.close()
    except Exception:  # noqa: BLE001
        pass


async def _displace_live_pane(key: tuple, ws: Any) -> None:
    """A second socket for the same pane: make the first one park, then go."""
    live = _LIVE_PANES.get(key)
    if not live or live.get("ws") is ws:
        return
    await _tell_elsewhere(live["ws"])
    try:
        await asyncio.wait_for(live["done"].wait(), timeout=_TAKEOVER_WAIT_SECS)
    except Exception:  # noqa: BLE001
        log.warning("browser-pane: old session for task=%s did not park in time", key[0])


@router.delete("/api/browser-pane/{task_number}")
async def browser_pane_close(request: Request, task_number: int):
    """Close THIS requester's pane in task <n> now (parked or live)."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    closed = await close_pane(int(task_number), who)
    return JSONResponse({"ok": True, "closed": closed})


@router.get("/api/browser-tabs")
def browser_tabs_index(request: Request):
    """Every browser tab THIS requester owns across all their threads and
    devices, newest first, each with its ``task``. Any pane can
    claim one with act {"action": "attach", "tab_id": ...}. Never another
    requester's tab."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    return JSONResponse({"ok": True, "tabs": _tabs.list_requester_tabs(who)})


# --- EVERY SURFACE -----------------------------
# The browser view covers everywhere Neo is using a browser, VM or device: an
# app run may be working in a (minimized) popup on a paired device while the
# pane shows only its own tab. The index below is what the pane's "All browsers" menu lists: every thread tab
# in every task, every tab/popup an app run opened on a device, each home VM
# with who holds it, and server-side app runs. Strictly the requester's own.
_SURFACE_READ_SECS = 4.0


def _surface_device_labels(who: str) -> dict[str, str]:
    try:
        return {str(d["device_id"]): str(d.get("label") or "")
                for d in _devices().visible_devices(who)}
    except Exception:  # noqa: BLE001 — labels are cosmetic
        return {}


async def _app_run_surfaces(who: str) -> list[tuple[dict[str, Any], list[dict[str, Any]] | None]]:
    """(run, its attributed tabs or None when unknown) for each of the
    requester's live/recent app runs. Device reads run in parallel."""
    from neo.domain import app_live_runs as live
    runs = live.runs_for(who)

    async def tabs_of(r: dict[str, Any]) -> list[dict[str, Any]] | None:
        if r["kind"] != "device":
            return None
        if r.get("baseline") is None:
            return None
        ws, hdrs = live.endpoint(r["id"])
        infos = await asyncio.to_thread(live.page_targets, ws, hdrs, _SURFACE_READ_SECS)
        if infos is None:  # unreachable now: the last read, if any
            return list((r.get("targets") or {}).values())
        return live.attribute(r["id"], infos)
    got = await asyncio.gather(*(tabs_of(r) for r in runs), return_exceptions=True)
    return [(r, None if isinstance(t, BaseException) else t) for r, t in zip(runs, got)]


def _vm_surfaces(who: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        from neo.domain import vm_lease, vm_pool
        for d in vm_pool.devices(who):
            st = vm_lease.state(d["device_id"], who)
            pub = vm_lease.public(st)
            lease = pub.get("lease") or {}
            driver = ""
            if lease:
                driver = (f"app {lease['slug']}" if lease.get("slug") else "")
                if lease.get("task"):
                    driver = (driver + ", " if driver else "") + f"task {lease['task']}"
                driver = driver or str(pub.get("status") or "")
            out.append({"key": f"vm:{d['device_id']}", "type": "vm",
                        "runtime": "home_vm", "device_id": d["device_id"],
                        "device": d.get("label") or "", "url": "", "title": "Home VM",
                        "driver": driver, "live": bool(lease), "viewable": True,
                        "tabs": len(st.get("tabs") or {})})
    except Exception:  # noqa: BLE001 — no VM pool = no VM rows
        log.info("browser-surfaces: vm read failed", exc_info=True)
    return out


@router.get("/api/browser-broker/{task_number}")
async def browser_broker_tabs(request: Request, task_number: int):
    """Every tab the broker holds for this thread (each page and popup of a
    lease), with its lifecycle and protection state. Requester-scoped."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    tabs = await asyncio.to_thread(_bb.list_for_thread, int(task_number), who)
    keep = ("id", "url", "title", "surface", "device_id", "popup", "human_session",
            "review", "opened", "last_active", "last_human", "slug")
    return JSONResponse({"ok": True, "tabs": [{k: t.get(k) for k in keep} for t in tabs]})


@router.post("/api/browser-broker/{task_number}/allow")
async def browser_broker_allow(request: Request, task_number: int):
    """The HUMAN'S tap (turn tokens get 403 — turn_auth.HUMAN_TAP_ROUTES):
    ``{"tab", "act": reload|navigate|close}`` allows one protected act on a
    signed-in tab for 10 min; ``{"site"}`` lifts a failed-script block
    ("Allow another try"); ``{"device", "act": "restart"}`` lets a turn
    restart that device's browser; ``{"tab", "keep": true}`` keeps a tab for
    review (1 day)."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    if _bglue.from_turn(request):
        return JSONResponse({"ok": False, "error": "human_tap_required"}, status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    body = body if isinstance(body, dict) else {}
    tab = str(body.get("tab") or "").strip()
    if body.get("site"):
        done = await asyncio.to_thread(_bb.clear_script_block, who, str(body["site"]), who)
        return JSONResponse({"ok": True, "unblocked": done})
    if body.get("device") and body.get("act") == "restart":
        mine = [d for d in _devices().visible_devices(who)
                if d.get("owned") and body["device"] in (d.get("label"), d.get("device_id"))]
        if not mine:
            return JSONResponse({"ok": False, "error": "not_your_device"}, status_code=404)
        await asyncio.to_thread(_bb.approve, f"device:{mine[0]['device_id']}", "restart", who)
        return JSONResponse({"ok": True})
    rec = await asyncio.to_thread(_bb.get_tab, tab) if tab else None
    if rec is None or rec.get("requester") != who or rec.get("task") != int(task_number):
        return JSONResponse({"ok": False, "error": "tab_unknown"}, status_code=404)
    if "keep" in body:
        await asyncio.to_thread(_bb.mark_review, tab, bool(body.get("keep")))
        return JSONResponse({"ok": True, "review": bool(body.get("keep"))})
    act = str(body.get("act") or "")
    if act not in ("reload", "navigate", "close"):
        return JSONResponse({"ok": False, "error": "bad_act"}, status_code=400)
    await asyncio.to_thread(_bb.approve, tab, act, who)
    return JSONResponse({"ok": True, "allowed": act, "secs": _bb.APPROVAL_SECS})


@router.get("/api/browser-surfaces")
async def browser_surfaces(request: Request, task: int = 0):
    """Every browser surface Neo is driving for THIS requester, for the
    pane's "All browsers" menu. ``task`` is the pane's thread:
    rows it already owns say ``here``. Rows: ``type`` tab (a pane tab or an
    app run's tab/popup on a device or this server; pick = attach), vm (a
    home VM; pick = its tab) or run (an app run with nothing streamable:
    the sandbox's server browser, or a device run whose tabs are unknown).
    Never another requester's anything."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    from neo.domain import app_live_runs as live
    labels = await asyncio.to_thread(_surface_device_labels, who)
    rows: dict[str, dict[str, Any]] = {}
    for r in _tabs.list_requester_tabs(who):
        tid = str(r.get("id") or "")
        runtime = r.get("runtime") or "server"
        dev = str(r.get("device_id") or "")
        rows[tid] = {"key": f"tab:{tid}", "type": "tab", "id": tid, "task": r.get("task"),
                     "runtime": runtime, "device_id": dev or None,
                     "device": (labels.get(dev) or dev) if runtime == "desktop" else "",
                     "url": r.get("url") or "", "title": r.get("title") or "",
                     "driver": f"task {r.get('task')}", "app": None, "popup": False,
                     "live": True, "viewable": True,
                     "here": bool(task) and int(r.get("task") or 0) == int(task),
                     "touched_at": r.get("touched_at")}
    others: list[dict[str, Any]] = []
    for run, tabs in await _app_run_surfaces(who):
        pub = live.public(run)
        drv = live.driver_label(run)
        dev = str(run.get("device_id") or "")
        dev_label = labels.get(dev) or run.get("label") or dev
        for t in tabs or []:
            row = rows.get(t["id"])
            if row is not None:  # already attached into a thread: say who drives it
                row.update(driver=drv, app=run["slug"], popup=t["popup"], run=pub)
                continue
            rows[t["id"]] = {"key": f"tab:{t['id']}", "type": "tab", "id": t["id"],
                             "task": run.get("task"), "runtime": "desktop",
                             "device_id": dev or None, "device": dev_label,
                             "url": t["url"], "title": t["title"], "driver": drv,
                             "app": run["slug"], "popup": t["popup"],
                             "live": run["state"] == "running", "viewable": True,
                             "here": False, "run": pub,
                             "touched_at": run.get("started_at")}
        if tabs:
            continue
        if run["kind"] == "vm":
            others.append({"key": f"run:{run['id']}", "type": "run", "runtime": "home_vm",
                           "device_id": dev or None, "device": dev_label, "driver": drv,
                           "app": run["slug"], "task": run.get("task"),
                           "live": run["state"] == "running", "viewable": True,
                           "url": "", "title": "Home VM", "run": pub})
            continue
        if run["state"] != "running":
            continue  # a finished run with nothing left open is not a surface
        note = ("Runs in Neo's sandboxed server browser; it has no live view."
                if run["kind"] == "server" else
                "Couldn't tell this run's tabs apart from yours on that device."
                if run.get("baseline") is None else "No tab open yet.")
        others.append({"key": f"run:{run['id']}", "type": "run",
                       "runtime": "sandbox" if run["kind"] == "server" else "desktop",
                       "device_id": dev or None,
                       "device": dev_label if run["kind"] == "device" else "Neo cloud",
                       "driver": drv, "app": run["slug"], "task": run.get("task"),
                       "live": True, "viewable": False, "note": note,
                       "url": "", "title": "", "run": pub})
    vms = await asyncio.to_thread(_vm_surfaces, who)
    tabs_out = sorted(rows.values(), key=lambda x: (not x["here"], not x.get("app"),
                                                     -float(x.get("touched_at") or 0)))
    return JSONResponse({"ok": True, "surfaces": [*tabs_out, *vms, *others]})


# When a PERSON last opened each (task, requester) pane — a viewer socket,
# never a headless one. A pilot's needs_human older than this has been seen.
_HUMAN_SEEN: dict[tuple[int, str], float] = {}


def _pane_badge(task_number: int, who: str) -> dict[str, Any]:
    """What the thread header's Browser button shows, so the pane can be opened
    without the model emitting a card. Pure read: unlike pane_status it never
    touches the thread's tabs (a UI poll must not keep the dead hand from
    ever firing) and never sweeps.

    ``session`` is true while there is anything to open: a live or parked
    pane, a tab the thread owns, or a background pilot run (running or
    stopped). ``state``: ``needs_you`` (a pilot stopped on something only the
    human can do and nobody has opened the pane since), ``neo`` (a pilot is
    driving, or Neo holds the wheel on a pane someone is watching), ``you``
    (a person has the pane open), else ``idle``."""
    t = int(task_number)
    run = _BG_PILOTS.get((t, who))
    pane = _PANES.get(t)
    if pane is not None and pane.get("requester") != who:
        pane = None
    tabs = _tabs.listing(t, who)
    parked = _parked_for(t, who, None) is not None
    live_drv = _pane_driver(t, who, None)
    session = bool(run or tabs or parked or live_drv
                   or (pane is not None and (pane.get("live") or pane.get("parked"))))
    out: dict[str, Any] = {"ok": True, "session": session}
    if not session:
        return out
    viewers = [k for k, v in _LIVE_PANES.items()
               if k[0] == t and k[1] == who and not getattr(v.get("ws"), "headless", False)]
    result = (run or {}).get("result") or {}
    if run and run.get("state") == "running":
        state = "neo"
    elif viewers:
        ctl = live_drv.get("control") if live_drv else None
        # Mid-reconnect (the new viewer is listed, its driver not registered
        # yet) the wheel is whoever held it last, never a blanket "you": a
        # reconnect is not a human taking over.
        if callable(ctl):
            neo_holds = ctl() == "neo"
        else:
            neo_holds = any(_prior_wheel(k) == "neo" for k in viewers)
        state = "neo" if neo_holds else "you"
    elif (run and result.get("needs_human")
          and float(run.get("ended") or 0) >= _HUMAN_SEEN.get((t, who), 0.0)):
        state = "needs_you"
    else:
        state = "idle"
    out["state"] = state
    cur = next((x for x in tabs if x.get("active")), None) or (tabs[-1] if tabs else None)
    url = ((pane or {}).get("url") or (cur or {}).get("url")
           or result.get("final_url") or "")
    out["url"] = url if _web_start_url(url) else ""
    plat = (pane or {}).get("platform") or WEB_PLATFORM
    out["platform"] = plat
    # The tab a tap opens: the one Neo is driving right now, else
    # the thread's current tab — so the header lands on the worker's page,
    # on the worker's browser, not on whatever Auto would pick.
    out["tab"] = _worker_tab(t, who) or (cur or {}).get("id") or None
    br = _pane_browser(t, who)
    if br is not None:
        out["runtime"] = br.get("runtime")
        out["device"] = br.get("device") if br.get("runtime") == "desktop" else None
    if run:
        out["pilot_run"] = {"id": run.get("id"), "state": run.get("state"),
                            "needs_human": result.get("needs_human") or None}
    return out


@router.get("/api/browser-pane/{task_number}/badge")
def browser_pane_badge(request: Request, task_number: int):
    """The header Browser button's poll: see ``_pane_badge``. The
    requester's own pane only; a pure read."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    return JSONResponse(_pane_badge(int(task_number), who))


@router.get("/api/browser-pane/{task_number}")
async def browser_pane_status(request: Request, task_number: int):
    """What THIS requester's browser pane in task <n> is showing, if anything.

    ``runtime`` is "desktop" when the tab lives in the requester's own Chrome
    (a turn can adopt it over the bridge: match ``url`` in the bridge
    context's pages, then ``sess.watch(page)``) and "server" when it runs in
    this server's Chromium (view/drive only from the pane itself)."""
    # A turn's X-Neo-Turn-Token is turned into this same session user by
    # turn_auth's middleware, so a turn sees exactly its requester's pane.
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    await _dead_hand_sweep()
    # Reading the status IS the thread touching its tabs: the dead hand
    # starts over for all of them.
    _tabs.touch(int(task_number), who)
    await _refresh_tab_info(int(task_number), who)
    tabs_out = _tab_status(int(task_number), who)
    run = _bg_pilot_view(int(task_number), who)
    if run is not None:
        tabs_out["pilot_run"] = run  # a background pane_pilot, running or last
    pane = _PANES.get(int(task_number))
    if not pane or pane.get("requester") != who:
        # No pane: nothing at all, unless the thread still owns a tab (a
        # handed-off one, or a sibling of a closed pane).
        if not tabs_out["tabs"]:
            return JSONResponse({"ok": True, "open": False,
                                 **({"pilot_run": run} if run else {})})
        return JSONResponse({"ok": True, "open": True, "drivable": True, **tabs_out})
    out = {k: v for k, v in pane.items() if k != "requester"}
    br = _pane_browser(int(task_number), who)
    if br is not None:
        # The browser the pane is STREAMING — the same connection its
        # "Running on" line was read off — never a lagging note.
        out["runtime"] = br["runtime"]
        out["device"] = br.get("device") if br["runtime"] == "desktop" else None
        out["device_id"] = br.get("device_id") if br["runtime"] == "desktop" else None
        if out["device_id"] and _pfs.stalled(out["device_id"]):
            out["frames_stalled"] = True
            out["frames_msg"] = _pfs.message(out.get("device"))
            alt = _drawing_alternative(who, out["device_id"])
            if alt is not None:
                out["frames_alt"] = alt  # the pane's one-tap switch
    out.update(tabs_out)
    # A PARKED pane is drivable too: a step re-adopts it headless
    # — but only when there's actually something to re-adopt IT TO: a parked
    # desktop/bridge tab whose paired device's bridge is refusing connections
    # is not drivable, whatever the grace window says.
    br_dev = _tabs.dev_key(br) if br else None
    parked_key = _parked_for(int(task_number), who, None, dev=br_dev or None)
    parked_entry = _PARKED.get(parked_key) if parked_key is not None else None
    if not _on_pane_browser(parked_entry, br):
        parked_entry = None  # parked on the device the pane moved away from
    desktop_ok, drivable_reason = _desktop_entry_drivable(who, parked_entry)
    out["drivable"] = bool((_PANE_DRIVERS.get(int(task_number)) or {}).get("requester") == who
                           or (parked_entry is not None and desktop_ok))
    # ``control`` is the wheel on the session a bare pane_act / pane_pilot
    # would LAND on — never a stale per-platform note (turn 18:
    # status said control=neo while act answered human_driving, because the
    # step went to a live connect-card session the human held). No live
    # session: a step re-adopts headless, and there Neo holds the wheel.
    live_drv = _pane_driver(int(task_number), who, None)
    if live_drv is not None and callable(live_drv.get("control")):
        out["control"] = live_drv["control"]()
        out["control_platform"] = live_drv.get("platform") or WEB_PLATFORM
    elif out["drivable"]:
        out["control"] = "neo"
    if parked_entry is not None and not desktop_ok:
        out["drivable_reason"] = drivable_reason
    # Every live session in this task (the web pane and any connect-card
    # sign-in), so a turn can aim pane_act(platform=...) at either.
    out["sessions"] = sorted(k[1] for k, v in _PANE_SESSIONS.items()
                             if k[0] == int(task_number) and v.get("requester") == who)
    # A PARKED pane (socket dropped, browser kept for the grace window) is
    # still open: the tab, its cookies and its typed form are all there.
    plat = pane.get("platform") or WEB_PLATFORM
    own_key = _parked_for(int(task_number), who, plat, dev=br_dev or None)
    own = _PARKED.get(own_key) if own_key is not None else None
    parked = _parked_alive(own) and _on_pane_browser(own, br)
    out["parked"] = parked
    out["dev"] = br_dev or None
    out["devices"] = _device_summary(int(task_number), who)
    return JSONResponse({"ok": True, "open": bool(pane.get("live")) or parked, **out})


def _act_rule(request: Request, who: str, task_number: int):
    """``await rule(urls)`` before a TURN clicks or types: None, or what to
    answer instead (neo.domain.browser_rule). ``None`` for urls: the home VM,
    whose pages Neo cannot read an address from."""
    store = request.app.state.store

    async def rule(urls: list | None) -> dict[str, Any] | None:
        names = [_rule.HOME_VM] if urls is None else _rule.sites(urls)
        return await asyncio.to_thread(_rule.may_act, store, who, task_number, names)
    return rule


def _home_vm_tab(tab: str) -> bool:
    from neo.domain import home_vm as _hv
    return _hv.is_vm_tab(tab)


async def _home_vm_act(who: str, tab: str, body: dict,
                       task_number: int | None = None, may_act=None) -> JSONResponse:
    """``neo pane <step> --tab homevm``: the step drives the requester's OWN
    home VM (the pane's Home VM tab), never another person's device. Typed
    and clipboard text is never logged; only the action name is. While
    ANOTHER thread holds the VM's exclusive lease (``neo vm lease``), any
    step but a screenshot is refused 423 "in use by task N", exactly as
    ``neo vm`` refuses it, so a pane step never moves the screen under it."""
    from neo.domain import home_vm as _hv
    vm, why = await asyncio.to_thread(_hv.vm_for_tab, who, tab)
    if vm is None:
        return JSONResponse({"ok": False, "error": "home_vm_unavailable", "message": why,
                             "tab": tab},
                            status_code=503 if why == _hv.LOOKUP_FAILED else 404)
    action = str(body.get("action") or "")
    if may_act is not None and action not in _rule.VM_FREE:
        no = await may_act(None)
        if no:
            return JSONResponse({**no, "tab": tab}, status_code=409)
    if action != "screenshot":
        # A background connection holding the VM yields to the human's pane
        # at its next step boundary; another thread's lease
        # still refuses.
        from neo.domain import vm_lease
        try:
            held = await asyncio.to_thread(vm_lease.claim_live, vm.device_id, who, task_number)
        except vm_lease.LeaseBusy as e:
            held = e.holder
        if held:
            return JSONResponse({"ok": False, "error": "vm_leased", "tab": tab,
                                 "message": vm_lease.describe_holder(held),
                                 "holder": {"task": held.get("task"),
                                            "kind": held.get("kind") or "task",
                                            "slug": held.get("slug")}}, status_code=423)
    try:
        out = await asyncio.to_thread(_hv.pane_act, vm, body)
    except (ValueError, KeyError, TypeError) as e:
        return JSONResponse({"ok": False, "error": "bad_step", "message": str(e)[:200]},
                            status_code=400)
    except _hv.HomeVMError:
        log.info("home vm pane act %s failed", action)
        return JSONResponse({"ok": False, "error": "home_vm_failed",
                             "message": "the home VM did not answer that step"},
                            status_code=502)
    log.info("home vm pane act %s", action)
    return JSONResponse({**(out or {}), "tab": tab})


@router.post("/api/browser-pane/{task_number}/act")
async def browser_pane_act(request: Request, task_number: int):
    """One pane step, timed per leg: see _browser_pane_act_impl."""
    t0 = time.monotonic()
    legs: dict = {"_t0": t0}
    tok = _ACT_LEGS.set(legs)
    try:
        return await _browser_pane_act_impl(request, task_number)
    finally:
        _ACT_LEGS.reset(tok)
        try:
            _log_slow_act(task_number, legs.get("_kind"), legs, time.monotonic() - t0)
        except Exception:  # noqa: BLE001 — timing never breaks a step
            pass


async def _browser_pane_act_impl(request: Request, task_number: int):
    """A turn takes ONE step in its requester's pane tab — any runtime.

    Body: {"action": goto|click|type|key|scroll|back|forward|reload|wait|read|
    screenshot|download|vault_fill|vault_otp|vault_signin, ...args,
    "wait_for_control": <secs>, "why": "<short>"}.
    vault_* take ``entry_id`` (the requester's OWN vault entry; anything else
    404s no_entry) and, for vault_fill, ``field`` username|password|both;
    vault_otp takes ``submit``. They fill server-side and answer only
    {ok, filled_username, filled_password, filled_otp, url, title}.
    The human holds the wheel by default: until they tap "Let Neo drive" in
    the pane this answers 409 human_driving (and the pane asks them). Scoped
    exactly like the status read: only the pane's own requester."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    _t = time.monotonic()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    _leg("body", _t)
    if not isinstance(body, dict):
        body = {}
    _legs = _ACT_LEGS.get()
    if _legs is not None:
        # Named before any early return (new_tab / switch / attach used to
        # log as a bare kind=other). _act_kind_label filters it for the log.
        _legs["_kind"] = str(body.get("action") or "")
    # ``tab`` aims the step at one of the THREAD's tabs (pane_status lists
    # them); absent, the thread's current tab. Never a tab the thread does
    # not own: an unknown or foreign id is 404 tab_unknown, not a guess.
    tab = str(body.pop("tab", None) or "").strip() or None
    if tab is not None and _home_vm_tab(tab):
        return await _home_vm_act(who, tab, body, int(task_number),
                                  _act_rule(request, who, int(task_number))
                                  if _bglue.from_turn(request) else None)
    if tab is not None and _tabs.get(int(task_number), who, tab) is None:
        return JSONResponse({"ok": False, "error": "tab_unknown", "tab": tab,
                             "gone": _tabs.gone(int(task_number), who)}, status_code=404)
    platform = body.pop("platform", None) or None
    device, bad = _device_arg(who, body.pop("device", None))
    if bad is not None:
        return bad
    if body.get("action") == "new_tab":
        url = None
        if body.get("url"):
            url = _web_start_url(str(body.get("url")))
            if not url:
                return JSONResponse({"ok": False, "error": "bad_url"}, status_code=400)
        drv, reason = await _timed("driver", _ensure_driver(
            getattr(request, "app", None), int(task_number), who, platform,
            autostart=_may_autostart(request, task_number), start_url=url, device=device))
        if not drv or "new_tab" not in drv:
            return _no_driver_response(reason)
        cur = bool(body.get("current", False))
        code, out, dead = await _timed("step", _step_or_dead(
            drv, lambda d: d["new_tab"](url, cur)))
        if dead:
            # RC-3: the browser died under the cached driver. Park, reconnect
            # through the normal path, and open the tab there (nothing was
            # opened on the dead one, so one retry is safe).
            await _evict_dead_driver(int(task_number), drv, dead)
            drv, reason = await _ensure_driver(getattr(request, "app", None), int(task_number),
                                               who, platform,
                                               autostart=_may_autostart(request, task_number),
                                               start_url=url, device=device)
            if not drv or "new_tab" not in drv:
                return _no_driver_response(reason or "runtime_unreachable")
            code, out, dead = await _step_or_dead(drv, lambda d: d["new_tab"](url, cur))
            if dead:
                await _evict_dead_driver(int(task_number), drv, dead)
                return _no_driver_response("runtime_unreachable")
        _claim_new_tab(request, int(task_number), who, code, out)
        return JSONResponse(out, status_code=code)
    if body.get("action") == "switch":
        if tab is None:
            return JSONResponse({"ok": False, "error": "tab_required"}, status_code=400)
        refused = _job_tab_gate(request, int(task_number), who, tab)
        if refused is not None:
            return refused
        code, out = await _timed("step", switch_tab(
            getattr(request, "app", None), int(task_number), who, tab))
        return JSONResponse(out, status_code=code)
    if body.get("action") == "attach":
        # Claim one of the requester's tabs indexed under ANOTHER of their
        # threads (GET /api/browser-tabs lists them) and drive it here
        # through the same reconnect path as a thread's own tab.
        # Another requester's tab is 404 tab_unknown, exactly like a typo.
        tab_id = str(body.get("tab_id") or "").strip()
        if not tab_id:
            return JSONResponse({"ok": False, "error": "tab_required"}, status_code=400)
        found = _tabs.find_any(who, tab_id)
        driven_by = None
        if found is None:
            # A tab or popup one of the requester's OWN app runs opened on
            # their device: the surfaces index attributed it.
            from neo.domain import app_live_runs as _live
            hit = _live.find_target(who, tab_id)
            if hit is not None:
                run, t = hit
                driven_by = _live.driver_label(run)
                found = (run.get("task"), {"platform": None, "runtime": "desktop",
                                           "device_id": run.get("device_id"),
                                           "url": t.get("url") or "",
                                           "title": t.get("title") or ""})
        if found is None:
            return JSONResponse({"ok": False, "error": "tab_unknown", "tab": tab_id},
                                status_code=404)
        from_task, src = found
        rec = _tabs.register(
            int(task_number), who, tab_id, platform=src.get("platform"),
            runtime=src.get("runtime"), device_id=src.get("device_id"),
            url=src.get("url") or "", title=src.get("title") or "",
            origin="attach", current=True)
        if rec is None:
            return JSONResponse({"ok": False, "error": "tab_owned_elsewhere"}, status_code=409)
        rec.setdefault("start_url", src.get("start_url") or rec.get("url") or "")
        if body.get("bind_only"):
            # The pane is about to (re)connect on the tab's own device with
            # ?tab=<id> (the "All browsers" menu): record the tab, start
            # nothing here — a headless session now would only race it.
            _arm_dead_hand()
            await _broadcast_tabs(int(task_number), who)
            return JSONResponse({"ok": True, "attached": tab_id, "from_task": from_task,
                                 "runtime": rec.get("runtime"),
                                 "device_id": rec.get("device_id"),
                                 **({"driven_by": driven_by} if driven_by else {})})
        app = getattr(request, "app", None)
        drv, reason = await _timed("driver", _ensure_driver(
            app, int(task_number), who, platform or src.get("platform"), want_tab=tab_id))
        if not drv:
            return _no_driver_response(reason)
        if "tab" in drv and drv["tab"]() != tab_id:
            # A live pane was already up on another tab: rebind it, the
            # same way a thread's own tab switch does.
            code, out = await switch_tab(app, int(task_number), who, tab_id)
            if code != 200:
                return JSONResponse(out, status_code=code)
        _arm_dead_hand()
        await _broadcast_tabs(int(task_number), who)
        return JSONResponse({"ok": True, "attached": tab_id, "from_task": from_task,
                             **({"driven_by": driven_by} if driven_by else {})})
    # ``platform`` aims the step at one session of the task (the web pane or a
    # connect-card sign-in); absent, the task's newest live session.
    # A goto with no pane at all STARTS one: Neo holds the wheel.
    goto = (body.get("action") == "goto" and tab is None
            and _may_autostart(request, task_number))
    drv, reason = await _timed("driver", _ensure_driver(
        getattr(request, "app", None), int(task_number), who, platform, want_tab=tab,
        autostart=goto, device=None if tab else device))
    if not drv:
        return _no_driver_response(reason)
    # "_"-keys are server-set (the resolved vault entry, the target tab); a
    # caller never gets to supply one.
    body = {k: v for k, v in body.items() if not str(k).startswith("_")}
    if _bglue.from_turn(request):
        body["_may_act"] = _act_rule(request, who, int(task_number))
    if tab is not None and "tab" in drv and tab != drv["tab"]():
        here = drv.get("here")
        if here is not None and not here(_tabs.get(int(task_number), who, tab)):
            return JSONResponse({"ok": False, "error": "tab_on_other_browser", "tab": tab},
                                status_code=409)
        body["_tab"] = tab  # a step in a background tab of this browser
    if str(body.get("action") or "").startswith("passkey_"):
        from neo.web import pane_passkeys as _pk  # passkey steps
        code, out = await _pk.route_act(int(task_number), who, body,
                                        is_guest=_is_guest_req(request, who))
        return JSONResponse(out, status_code=code)
    if body.get("action") in _VAULT_ACTIONS:
        refusal = _pane_vault_resolve(request, who, body, int(task_number))
        if refusal is not None:
            return refusal
        _audit_job_vault_use(request, int(task_number), who, body)
    if body.get("action") == "download":
        # Where the file goes is the server's call, never the caller's: the
        # task's own <workspace>/attachments (the "_" strip above dropped any
        # caller-supplied _save_dir).
        body["_save_dir"] = _download_dir(request, int(task_number))
    step_tab = tab or (drv["tab"]() if "tab" in drv else None)
    refused = _job_tab_gate(request, int(task_number), who, step_tab)
    if refused is not None:
        return refused
    _leg_pre()
    _t = time.monotonic()
    gate = await asyncio.to_thread(_bglue.step_gate, request, int(task_number), who,
                                   step_tab, body)
    _leg("gate", _t)
    if gate is not None:
        return JSONResponse(gate[1], status_code=gate[0])
    _tabs.touch(int(task_number), who, step_tab)
    code, out, dead = await _step_or_dead(drv, lambda d: d["act"](body))
    if dead:
        # RC-3: the browser behind this session is gone (a relay swap). Never
        # a 500: park it, reconnect through the normal path, and retry once
        # when the step is safe to repeat; otherwise say it reconnected.
        _t = time.monotonic()
        await _evict_dead_driver(int(task_number), drv, dead)
        drv, reason = await _ensure_driver(getattr(request, "app", None), int(task_number), who,
                                           platform, want_tab=tab, autostart=goto,
                                           device=None if tab else device)
        _leg("redo", _t)
        if not drv:
            return _no_driver_response(reason or "runtime_unreachable")
        if str(body.get("action") or "") not in _RETRY_SAFE_ACTIONS:
            return JSONResponse({"ok": False, "error": "browser_reconnected", "retry": True,
                                 "msg": "The browser connection dropped and was re-established; "
                                        "check the page and repeat the step."},
                                status_code=503)
        code, out, dead = await _step_or_dead(drv, lambda d: d["act"](body))
        if dead:
            await _evict_dead_driver(int(task_number), drv, dead)
            return _no_driver_response("runtime_unreachable")
    app_ = getattr(request, "app", None)
    _t = time.monotonic()
    card = await asyncio.to_thread(
        _bglue.step_after, request, int(task_number), who, step_tab, body, code,
        out if isinstance(out, dict) else {}, _tabs.get(int(task_number), who, step_tab)
        if step_tab else None,
        lambda c: (_post_pane_card(app_, int(task_number), c),
                   _notify_wall(app_, int(task_number), who, c)))
    _leg("after", _t)
    if card is not None and isinstance(out, dict):
        out = {**out, "needs_human": "stuck", "card": card}
    return JSONResponse(out, status_code=code)


def _download_dir(request: Any, task_number: int) -> str | None:
    """``<task workspace>/attachments`` for a pane ``download`` step, or
    None (no task / no workspace on this box: the step answers
    no_attachments_dir rather than inventing a directory)."""
    try:
        store = request.app.state.store
        task = store.get_task(int(task_number))
        if not task:
            return None
        from neo.web.routes.tasks import _resolve_workspace
        ws = _resolve_workspace(task)
        if not ws.is_dir():
            return None
        return str(ws / "attachments")
    except Exception:  # noqa: BLE001
        log.warning("pane download: no attachments dir for task %s", task_number,
                    exc_info=True)
        return None


# Steps that change nothing a repeat would double (RC-3's one retry).
_RETRY_SAFE_ACTIONS = ("goto", "read", "screenshot", "wait", "reload")


async def _step_or_dead(drv: dict[str, Any], call) -> tuple[int, dict[str, Any], str | None]:
    """Run one driver step. ``(code, out, None)``, or ``(0, {}, why)`` when
    the browser behind the driver is dead (disconnected before the step, a
    raised TargetClosedError, or an act that caught one and reported it)."""
    if _drv_dead(drv):
        return 0, {}, "browser_disconnected"
    try:
        code, out = await call(drv)
    except Exception as e:  # noqa: BLE001
        if _is_dead_browser_error(e):
            return 0, {}, type(e).__name__
        raise
    # An act catches its own errors. "Target ... closed" there can be ONE
    # closed tab, so only a browser that reports itself disconnected counts.
    if isinstance(out, dict) and out.get("ok") is False and _drv_dead(drv):
        return 0, {}, str(out.get("error") or "browser_disconnected")
    return code, out, None


def _audit_job_vault_use(request: Request, task_number: int, who: str, body: dict) -> None:
    """One ``job_vault_use`` audit row per vault step a detached job's own
    credential runs. Ids only: action, entry id, job, jti. Never
    a value: the fill happens server-side and nothing secret is returned."""
    try:
        from neo.web import turn_auth as _ta
        me = _ta.job_of(request)
        if not me:
            return
        st = getattr(request.app.state, "store", None)
        st = getattr(st, "_base", None) or st
        if st is None:
            return
        st.log_turn_audit(
            "job_vault_use", task_number=task_number, requester=who,
            detail=(f"action={body.get('action')} entry={body.get('entry_id') or body.get('vault_entry_id')}"
                    f" job={me.get('job')} jti={me.get('jti')}"))
    except Exception:  # noqa: BLE001 — an audit row never fails the step
        log.debug("job_vault_use audit failed", exc_info=True)


@router.post("/api/browser-pane/{task_number}/pilot")
async def browser_pane_pilot(request: Request, task_number: int):
    """Pane Pilot: drive the requester's pane toward ``goal`` in ONE call —
    the whole login (username, password, code, "Stay signed in") without a
    big-model round trip per click, which made browser steps slow.

    Body: {"goal": str, "vault_entry_id"?: str, "platform"?: str,
    "max_steps"?: int, "deadline_s"?: float}. Scoped exactly like /act: the
    pane's own requester (session or turn token); the vault entry must be
    theirs (404 no_entry otherwise; guests have no vault). A TURN's run
    waits behind the human wheel (409 human_driving); a run the human starts
    from the pane itself is their hand-over. Answers {ok, steps, final_url,
    summary, needs_human, elapsed_s}; progress streams to the pane as
    ``signin_result`` lines. Never a secret in the reply. ``background:
    true`` answers 202 {pilot_run} at once and wakes the thread with the
    outcome (409 pilot_running while one is already going)."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    tab = str(body.get("tab") or "").strip() or None
    pilot_dev, bad = _device_arg(who, body.get("device"))
    if bad is not None:
        return bad
    if tab is not None:
        # Pilot drives the tab the human can SEE: make it current first.
        if _tabs.get(int(task_number), who, tab) is None:
            return JSONResponse({"ok": False, "error": "tab_unknown", "tab": tab,
                                 "gone": _tabs.gone(int(task_number), who)}, status_code=404)
        code, out = await switch_tab(getattr(request, "app", None), int(task_number), who, tab)
        if code != 200:
            return JSONResponse(out, status_code=code)
    # No pane at all: the pilot STARTS one and drives it (
    # "let Neo drive it on its own on any device"); ``url`` is where it opens.
    # A background call answers within the client's 30s: a fresh browser
    # gets 25s of that to come up (it is seconds on the server runtime).
    # The thread's tabs BEFORE: a tab the pilot itself opens (autostart) is
    # the run's to clean up; a tab the person or a turn already had is not.
    before = ({r.get("id") for r in _tabs.listing(int(task_number), who)}
              if tab is None else None)
    drv, reason = await _ensure_driver(getattr(request, "app", None), int(task_number), who,
                                       body.get("platform") or None,
                                       timeout=25.0 if body.get("background") else 60.0,
                                       want_tab=tab,
                                       autostart=tab is None and _may_autostart(
                                           request, task_number),
                                       start_url=str(body.get("url") or "") or None,
                                       device=None if tab else pilot_dev)
    if not drv or "pilot" not in drv:
        return _no_driver_response(reason)
    opened = _pilot_opened_tab(drv, before)
    if opened and not str(body.get("url") or "").strip():
        # A fresh tab with no url starts on about:blank and the model wanders
        # off to whatever it guesses, then leaves a dead tab for the person
        # to clean up. Close it now and ask for the url.
        await close_tab(int(task_number), who, opened, "pilot_no_url")
        return JSONResponse({"ok": False, "error": "url_required",
                             "msg": "No pane was open, so the pilot would start on a "
                                    "blank tab. Pass url=<the login or start page> "
                                    "(neo pane pilot GOAL --url URL)."},
                            status_code=400)
    _tabs.touch(int(task_number), who, tab or (drv["tab"]() if "tab" in drv else None))
    req: dict[str, Any] = {
        "goal": str(body.get("goal") or "Sign in")[:500],
        "max_steps": max(1, min(int(body.get("max_steps") or 25), 60)),
        "deadline_s": max(5.0, min(float(body.get("deadline_s") or 120), 300.0)),
        "wait_for_control": body.get("wait_for_control") or 0,
        "why": body.get("why") or body.get("goal") or "",
    }
    entry_id = str(body.get("vault_entry_id") or "").strip()
    from neo.web import pane_passkeys as _pk  # passkey steps
    if entry_id and _pk.is_passkey_entry(entry_id):
        code, out = await _pk.route_act(int(task_number), who,
                                        {"action": "passkey_use", "entry_id": entry_id},
                                        is_guest=_is_guest_req(request, who))
        if code != 200:
            return JSONResponse(out, status_code=code)
        req["goal"] = _pk.pilot_goal(req["goal"], {"rp_id": out.get("rp_id")})
        entry_id = ""
    if entry_id:
        probe = {"action": "vault_signin", "entry_id": entry_id}
        refusal = _pane_vault_resolve(request, who, probe, int(task_number))
        if refusal is not None:
            return refusal
        req["_vault_entry"] = probe["_vault_entry"]
        _audit_job_vault_use(request, int(task_number), who,
                             {"action": "pilot_vault_signin", "entry_id": probe["_vault_entry"]})
        try:
            from . import vault as _vr
            e = _vr._visible_entry(_vr._vault_module(), probe["_vault_entry"], who) or {}
            req["_has_totp"] = bool(e.get("has_totp"))
        except Exception:  # noqa: BLE001
            req["_has_totp"] = False
    # A turn token marks its session user; a human tap in the pane does not.
    user = (getattr(request, "session", None) or {}).get("user") or {}
    from neo.web.turn_auth import INJECTED_MARK
    req["_human_initiated"] = bool(body.get("from_pane")) and not (
        isinstance(user, dict) and user.get(INJECTED_MARK) is not None)
    if _bglue.from_turn(request):
        req["_may_act"] = _act_rule(request, who, int(task_number))
    # Auto-vault at a sign-in wall: members only, and only when
    # the caller didn't name an entry (that one is the run's, full stop).
    req["_may_auto_vault"] = (not str(body.get("vault_entry_id") or "").strip()
                              and not _is_guest_req(request, who))
    log.info("pane pilot: task %s by %s entry=%s human=%s bg=%s", task_number, who,
             req.get("_vault_entry") or "-", req["_human_initiated"],
             bool(body.get("background")))  # ids only
    if body.get("background"):
        return _start_bg_pilot(getattr(request, "app", None), int(task_number), who,
                               drv, req, opened_tab=opened)
    code, out = await drv["pilot"](req)
    if opened and isinstance(out, dict) and _pilot_left_nothing(out):
        out = {**out, "closed_tab": await _close_failed_pilot_tab(
            int(task_number), who, opened)}
    return JSONResponse(out, status_code=code)


def _pilot_opened_tab(drv: dict[str, Any], before: set | None) -> str | None:
    """The tab id the pilot's own autostart opened, else None (it drove a
    tab that was already the thread's: never the run's to close)."""
    if before is None or "tab" not in drv:
        return None
    try:
        tid = drv["tab"]()
    except Exception:  # noqa: BLE001
        return None
    return tid if tid and tid not in before else None


def _pilot_left_nothing(out: dict[str, Any]) -> bool:
    """A failed run whose tab holds nothing for the person: not a sign-in
    wall they are asked to clear, not a needs_human hand-over, not a model
    outage Neo retries on the same tab."""
    from neo.core import pane_pilot as _pp
    return (not out.get("ok") and not out.get("wall") and not out.get("needs_human")
            and out.get("error") != _pp.MODEL_DOWN)


async def _close_failed_pilot_tab(task_number: int, who: str, tab_id: str) -> bool:
    """Close the tab a failed pilot opened itself: a failed run must close its
    own tabs, not leave them for the person."""
    try:
        done = await close_tab(int(task_number), who, tab_id, "pilot_failed")
    except Exception:  # noqa: BLE001 — the run's outcome still stands
        log.warning("pane pilot: closing its failed tab failed task=%s", task_number,
                    exc_info=True)
        return False
    if done:
        try:
            await _broadcast_tabs(int(task_number), who)
        except Exception:  # noqa: BLE001
            pass
    return bool(done)


# Background Pane Pilot runs. A turn that drives the pane in the foreground
# for minutes blocks the chat, so long runs go to the background and the chat
# stays free. ``background: true`` answers 202 at once; the run
# goes on HERE, in the app (it outlives the turn that asked), and its
# outcome comes back to the thread as a new TURN, the same dispatch a fired
# reminder uses. One run per (task, requester) at a time; pane_status shows
# it as ``pilot_run``. A service restart drops a running one (no wake): the
# pane and pane_status still show where it got to.
_BG_PILOTS: dict[tuple[int, str], dict[str, Any]] = {}
_BG_KEEP = ("ok", "summary", "final_url", "needs_human", "elapsed_s", "error", "wall",
            "auto_vault")
# A run is "going" (409 pilot_running) in any of these: it holds the pane,
# whether it is driving, waiting out a model outage, or watching a wall.
_BG_ACTIVE = ("running", "retrying", "waiting_on_you", "resumed")
# Stages the pane's signin_result line marks as NOT ok.
_PILOT_NOT_OK = ("needs_human", "waiting_on_you", "model_unavailable", "retrying",
                 "expired")

# SIGN-IN WALLS. one task's background run hit
# Google's "Verify it's you" password page, the checker model failed, and
# the thread woke to "Needs the human: The pilot model is unavailable" — the
# agent then wrote prose: no card, no link to the pane, and nothing resumed
# once the human had typed the password. Now: a model outage is retried
# here and NEVER reported as the human's job; a wall the pilot classifies
# deterministically posts a one-tap "pane" card that opens that exact live
# tab, pushes the requester, then WATCHES the tab (a cheap URL read, every
# _WALL_POLL_SECS for up to _WALL_WATCH_SECS — reading, not driving) and,
# once the URL leaves the wall, carries the original goal on by itself and
# wakes the thread with the final result. Patchable for tests.
_WALL_POLL_SECS = 5.0
_WALL_WATCH_SECS = 900.0
_WALL_MAX_ROUNDS = 3              # password, then a 2FA prompt, then one more
_MODEL_RETRY_DELAYS = (20.0, 60.0)  # whole-run retries after a model outage
_RESUME_WAIT_FOR_CONTROL = 120    # the resumed run asks for the wheel, never takes it


def _bg_pilot_view(task_number: int, who: str) -> dict[str, Any] | None:
    run = _BG_PILOTS.get((int(task_number), who))
    if not run:
        return None
    out = {k: v for k, v in run.items() if not k.startswith("_")}
    # The site is read LIVE off the thread's tab registry (which the pane
    # session updates on every navigation), never guessed from the goal.
    site = _bg_tab_site(int(task_number), who, run.get("tab"))
    if site:
        out["site"] = site
    return out


def _bg_tab_site(task_number: int, who: str, tab: Any) -> str | None:
    if not isinstance(tab, str) or not tab:
        return None
    try:
        rec = _tabs.get(int(task_number), who, tab)
    except Exception:  # noqa: BLE001
        return None
    url = str((rec or {}).get("url") or "")
    try:
        host = urlparse(url).hostname if url.startswith(("http://", "https://")) else None
    except ValueError:
        host = None
    return host[4:] if host and host.startswith("www.") else host


def _bg_note_where(run: dict[str, Any], drv: dict[str, Any]) -> None:
    """Record on the run WHICH browser and tab the pilot drives, read off the
    driver it was handed (the same fields pane_status reports): the Workers
    panel's device/tab chip (polish). Re-noted when a resume or a
    retry moves the run to another driver."""
    try:
        tab = drv["tab"]() if callable(drv.get("tab")) else None
    except Exception:  # noqa: BLE001
        tab = None
    runtime = drv.get("runtime")
    if callable(runtime):
        try:
            runtime = runtime()
        except Exception:  # noqa: BLE001
            runtime = None
    device = drv.get("device")
    if callable(device):
        try:
            device = device()
        except Exception:  # noqa: BLE001
            device = None
    run["tab"] = tab if isinstance(tab, str) and tab else None
    run["runtime"] = runtime if isinstance(runtime, str) else None
    if run["runtime"] == "server":
        run["device"] = "Neo server"
    elif isinstance(device, str) and device.strip():
        run["device"] = device.strip()[:80]
    else:
        run["device"] = None


def stop_bg_pilot(task_number: int, who: str, run_id: str) -> dict[str, Any]:
    """Stop ONE background Pane Pilot run from the Workers panel (
    polish). THE SCOPING GUARD: the run is looked up ONLY under (this task,
    this requester) — the same key it was started under — and must carry
    exactly ``run_id``; another person's run, another task's run, or a
    finished run is refused, never stopped. Cancelling the run's asyncio
    task unwinds the pilot cleanly (its act lock and the wheel hand-back
    sit in ``finally``)."""
    if not who or not run_id:
        return {"ok": False, "error": "not_found"}
    run = _BG_PILOTS.get((int(task_number), who))
    if not run or str(run.get("id")) != str(run_id):
        return {"ok": False, "error": "not_found"}
    if run.get("state") not in _BG_ACTIVE:
        return {"ok": False, "error": "not_running"}
    task = run.get("_task")
    if task is not None and not task.done():
        try:
            task.get_loop().call_soon_threadsafe(task.cancel)
        except RuntimeError:  # loop closed: nothing left to cancel
            pass
    run["state"] = "failed"
    run["status"] = "stopped"
    run["stopped_by"] = who
    run["result"] = {**(run.get("result") or {}), "ok": False, "error": "stopped",
                     "summary": "Stopped from the Workers panel."}
    run["ended"] = int(time.time())
    return {"ok": True, "run": run.get("id")}


def _card_marker(card: dict[str, Any]) -> str:
    return "[DRAFT_CARD: " + json.dumps(card, separators=(",", ":")) + "]"


def _bg_pilot_wake_text(run: dict[str, Any]) -> str:
    r = run.get("result") or {}
    from neo.core import pane_pilot as _pp
    if r.get("error") == _pp.MODEL_DOWN and not r.get("wall"):
        # A model outage is NOT a human wall: say what broke and
        # that Neo retries — never "needs the human".
        return (f"🧭 **Pane Pilot paused — its model was unavailable** (background run "
                f"{run.get('id')}): \"{str(run.get('goal', ''))[:200]}\". "
                f"{str(r.get('summary') or '')[:300]} Neo already retried "
                f"{run.get('bg_retries', 0)} more time(s). Nothing on the page needs the "
                "user. Tell them in one line that the pilot's model hiccuped and Neo "
                "will retry, then start pane_pilot(background=True) again in a minute "
                "or two. Do NOT ask the user to act.")
    head = "finished" if r.get("ok") else "stopped"
    bits = [f"🧭 **Pane Pilot {head}** (background run {run.get('id')}): "
            f"\"{run.get('goal', '')}\"."]
    if run.get("resumed"):
        bits.append(f"It resumed by itself after the user cleared {run['resumed']} "
                    "sign-in wall(s).")
    if r.get("summary"):
        bits.append(f"Summary: {r['summary']}")
    if r.get("needs_human"):
        bits.append(f"Needs the human: {r['needs_human']}")
    if r.get("error"):
        bits.append(f"Error: {r['error']}")
    if r.get("final_url"):
        bits.append(f"Page: {r['final_url']}")
    if run.get("tab") and not run.get("closed_tab"):
        # The card's "Open browser" opens THIS tab: the page the
        # pilot stopped on, in the browser it ran in.
        bits.append(f"Tab: {run['tab']}")
    if run.get("closed_tab"):
        bits.append("Neo closed the tab this run opened, so nothing is left for the "
                    "user to clean up.")
    bits.append("Look at the pane now (pane_status + read) and carry the task on; "
                "ask the user only for what the page itself needs from them.")
    return " ".join(str(b)[:400] for b in bits)


def _bg_wall_wake_text(run: dict[str, Any], card: dict[str, Any]) -> str:
    """The wake while a wall waits on the human: the card marker verbatim
    (the server already posted it; re-emitting the same draft_id updates in
    place) and an explicit "Neo resumes by itself"."""
    return (f"🔐 **Pane Pilot is waiting on a sign-in wall** (background run "
            f"{run.get('id')}): {card.get('ask')} The one-tap live-browser card is "
            "already in the thread. Re-emit it exactly as below on its own line, "
            "plus ONE short line asking them to tap it. Neo is WATCHING the pane "
            "and continues \"" + str(run.get("goal", ""))[:200] + "\" by itself the "
            "moment the page moves past the wall, then wakes this thread with the "
            "result: do NOT ask them to reply 'signed in', do NOT start another "
            "pane_pilot, do NOT describe the wall in prose instead of the card.\n"
            + _card_marker(card))


def _wake_thread(app: Any, task_number: int, who: str, text: str) -> bool:
    """Post ``text`` into task ``task_number`` as a TURN (sync; run it in a
    thread). Authored like a fired reminder: always 'reminder',
    with ``who`` as the row's principal, so the turn runs as them."""
    from . import tasks as _t
    store = getattr(getattr(app, "state", None), "store", None)
    task = store.get_task(int(task_number)) if store is not None else None
    if not task:
        return False
    _t._run_composer_message(app=app, store=store, task=task, body=text,
                             origin="reminder", author=_t.MACHINE_AUTHOR,
                             principal=((who or "").strip().lower() or None))
    return True


def _pane_card(run: dict[str, Any], task_number: int, who: str, drv: dict[str, Any],
               wall: dict[str, Any], state: str) -> dict[str, Any]:
    """The "pane" card (cards/pane.md): one tap opens THIS live tab — task,
    tab id and the browser it streams on — not a fresh pane."""
    try:
        tab = drv["tab"]() if callable(drv.get("tab")) else None
    except Exception:  # noqa: BLE001
        tab = None
    where = _pane_browser(task_number, who) or {}
    card = {"type": "pane", "draft_id": f"pane-{run.get('id')}", "run": run.get("id"),
            "task": int(task_number), "tab": tab,
            "runtime": where.get("runtime") or drv.get("runtime"),
            "device_id": where.get("device_id") or drv.get("device_id"),
            "device": where.get("device") or drv.get("device"),
            "url": str(wall.get("url") or "")[:500],
            "kind": wall.get("kind"), "site": wall.get("site"),
            "ask": str(wall.get("ask") or "")[:200],
            "title": f"Sign in to {wall.get('site') or 'continue'}",
            "goal": str(run.get("goal") or "")[:200], "state": state}
    hint = wall.get("vault_hint")
    if isinstance(hint, dict) and hint.get("ask"):
        card["vault_hint"] = str(hint["ask"])[:200]
    return card


def _keep_carded_tab(card: dict[str, Any]) -> None:
    """A tab a card hands to the human is waiting on them: mark it review so
    the broker's 15-min idle sweep never closes it under their tap.
    Every server-side pane card (sign-in wall, stuck/needs-you, home
    VM handoff) comes through ``_post_pane_card``. Best-effort."""
    tab = card.get("tab")
    if not tab or card.get("state") == "done":
        return
    try:
        from neo.domain import browser_broker as _bbk
        _bbk.mark_review(str(tab), True)
    except Exception:  # noqa: BLE001
        log.debug("keep carded tab failed tab=%s", tab, exc_info=True)


def _post_pane_card(app: Any, task_number: int, card: dict[str, Any]) -> bool:
    """Post the pane card SERVER-SIDE, so it is in the thread even if the
    woken turn never re-emits it. A state change appends a fresh row for the
    same draft_id — the thread keeps the newest row per draft (the same
    "a revision moves to the bottom" rule a re-emitted marker follows), so
    "resumed"/"done" is what the human sees next, not an edit far above."""
    _keep_carded_tab(card)
    store = getattr(getattr(app, "state", None), "store", None)
    if store is None:
        return False
    did = str(card["draft_id"])
    meta = json.dumps(card)
    store.append_vulcan_message(task_number=int(task_number), author="echo",
                                source="vulcan", kind="draft", draft_id=did,
                                draft_meta_json=meta, now=int(time.time()))
    return True


def _notify_wall(app: Any, task_number: int, who: str, card: dict[str, Any]) -> dict:
    """Push + bell the REQUESTER (not the task owner): they are the one whose
    sign-in this is. Best-effort, never raises."""
    store = getattr(getattr(app, "state", None), "store", None)
    out = {"push": 0, "bell": False}
    if store is None or not who:
        return out
    title = str(card.get("title") or "Sign-in needed")[:80]
    body = str(card.get("ask") or "Neo is waiting on a sign-in.")[:140]
    try:
        from .push import notify_user as _push
        out["push"] = _push(store, who, title, body, url=f"/app/tasks/{int(task_number)}")
    except Exception as e:  # noqa: BLE001
        log.debug("pane wall push skipped task=%s err=%s", task_number, type(e).__name__)
    try:
        from neo.core import notify_user as _nu
        try:
            from neo.core import org_config as _oc
            base = _oc.public_base_url()
        except Exception:  # noqa: BLE001
            base = ""
        task = store.get_task(int(task_number)) or {}
        out["bell"] = bool(_nu.notify_blocked(
            store, to_email=who, task_number=int(task_number),
            task_title=str(task.get("title") or ""), reason=title, base_url=base))
    except Exception as e:  # noqa: BLE001
        log.debug("pane wall bell skipped task=%s err=%s", task_number, type(e).__name__)
    return out


def _bg_platform(drv: dict[str, Any]) -> str | None:
    plat = drv.get("platform")
    return plat if plat not in (None, WEB_PLATFORM) else None


def _bg_live_driver(task_number: int, who: str, drv: dict[str, Any]) -> dict[str, Any]:
    """Whatever live session this requester's pane has NOW (the human
    opening the pane displaces a headless one), else the run's original."""
    return _pane_driver(int(task_number), who, _bg_platform(drv)) or drv


def _bg_pane_url(task_number: int, who: str, drv: dict[str, Any]) -> str | None:
    """Where the pane is NOW — a read, never a step: the live session's page,
    else the thread tab record. None when unknown."""
    d = _bg_live_driver(task_number, who, drv)
    try:
        if callable(d.get("url")):
            u = d["url"]()
            if u:
                return str(u)
    except Exception:  # noqa: BLE001
        pass
    try:
        tab = d["tab"]() if callable(d.get("tab")) else None
        rec = _tabs.get(int(task_number), who, tab) if tab else None
        if rec and rec.get("url"):
            return str(rec["url"])
    except Exception:  # noqa: BLE001
        pass
    return None


def _left_wall(url: str | None, wall: dict[str, Any]) -> bool:
    """The page has moved past the wall: a known URL that is no longer a
    sign-in wall and is not the wall page itself."""
    if not url:
        return False
    from neo.core import pane_pilot as _pp
    if _pp.wall_from_url(url) is not None:
        return False
    return url.split("#", 1)[0] != str(wall.get("url") or "").split("#", 1)[0]


async def _watch_wall(task_number: int, who: str, drv: dict[str, Any],
                      wall: dict[str, Any]) -> str | None:
    """Poll the pane's URL until it leaves ``wall`` (-> that URL) or the
    watch window ends (-> None). Reading only: control is not touched."""
    deadline = time.monotonic() + float(_WALL_WATCH_SECS)
    while time.monotonic() < deadline:
        await asyncio.sleep(float(_WALL_POLL_SECS))
        url = _bg_pane_url(task_number, who, drv)
        if _left_wall(url, wall):
            return url
    return None


async def _bg_status(task_number: int, who: str, drv: dict[str, Any], stage: str,
                     msg: str, run: dict[str, Any]) -> None:
    """One honest state transition: on the run (pane_status' pilot_run) and,
    when a session can hear it, as a signin_result line in the pane."""
    run["status"] = stage
    run.setdefault("transitions", []).append(stage)
    d = _bg_live_driver(task_number, who, drv)
    send = d.get("pilot_status")
    if callable(send):
        try:
            await send(stage, msg)
        except Exception:  # noqa: BLE001
            pass


async def _bg_run_once(drv: dict[str, Any], req: dict[str, Any]) -> dict[str, Any]:
    try:
        _code, out = await drv["pilot"](req)
    except Exception as e:  # noqa: BLE001 — a crash still wakes the thread
        out = {"ok": False, "error": f"pilot crashed: {type(e).__name__}"}
    return out if isinstance(out, dict) else {}


async def _bg_driver_for_resume(app: Any, task_number: int, who: str,
                                drv: dict[str, Any]) -> dict[str, Any] | None:
    """A driver to resume on: the live one, else re-adopt the parked pane
    (a headless session parks after its idle spell while the human signs
    in). Never autostarts a fresh browser — that would lose the sign-in."""
    cur = _pane_driver(int(task_number), who, _bg_platform(drv))
    if cur is not None:
        return cur
    try:
        got, _why = await _ensure_driver(app, int(task_number), who, _bg_platform(drv),
                                         timeout=60.0)
    except Exception:  # noqa: BLE001
        got = None
    return got if got and "pilot" in got else None


def _start_bg_pilot(app: Any, task_number: int, who: str, drv: dict[str, Any],
                    req: dict[str, Any], opened_tab: str | None = None) -> JSONResponse:
    key = (task_number, who)
    cur = _BG_PILOTS.get(key)
    if cur and cur.get("state") in _BG_ACTIVE:
        return JSONResponse({"ok": False, "error": "pilot_running",
                             "pilot_run": _bg_pilot_view(task_number, who)},
                            status_code=409)
    run: dict[str, Any] = {"id": os.urandom(4).hex(), "goal": req.get("goal") or "",
                           "state": "running", "started": int(time.time())}
    _BG_PILOTS[key] = run
    _bg_note_where(run, drv)

    async def _wake(text: str) -> bool:
        try:
            return bool(await asyncio.to_thread(_wake_thread, app, task_number, who, text))
        except Exception as e:  # noqa: BLE001
            log.warning("pane pilot bg: task %s wake failed err=%s", task_number,
                        type(e).__name__)
            return False

    async def _go() -> None:
        from neo.core import pane_pilot as _pp
        d = drv
        out = await _bg_run_once(d, req)
        # 1. A model outage is retried HERE, not handed to the human.
        tries = 0
        while (out.get("error") == _pp.MODEL_DOWN and not out.get("wall")
               and tries < len(_MODEL_RETRY_DELAYS)):
            run["state"] = "retrying"
            await _bg_status(task_number, who, d, "retrying",
                             "The pilot's model didn't answer; Neo retries shortly.", run)
            await asyncio.sleep(float(_MODEL_RETRY_DELAYS[tries]))
            tries += 1
            d = await _bg_driver_for_resume(app, task_number, who, d) or d
            _bg_note_where(run, d)
            run["state"] = "running"
            out = await _bg_run_once(d, req)
        run["bg_retries"] = tries
        # 2. A sign-in wall: card + push, then watch and resume by itself.
        rounds = 0
        while (not out.get("ok") and isinstance(out.get("wall"), dict)
               and rounds < _WALL_MAX_ROUNDS):
            rounds += 1
            wall = out["wall"]
            run["state"] = "waiting_on_you"
            run["wall"] = wall
            card = _pane_card(run, task_number, who, d, wall, "waiting_on_you")
            run["card"] = card["draft_id"]
            try:
                await asyncio.to_thread(_post_pane_card, app, task_number, card)
            except Exception as e:  # noqa: BLE001 — the wake still carries the marker
                log.warning("pane pilot bg: card post failed task=%s err=%s",
                            task_number, type(e).__name__)
            run["notified"] = await asyncio.to_thread(_notify_wall, app, task_number,
                                                      who, card)
            await _bg_status(task_number, who, d, "waiting_on_you",
                             str(wall.get("ask") or "Sign in in the live browser."), run)
            run["woke"] = await _wake(_bg_wall_wake_text(run, card))
            left = await _watch_wall(task_number, who, d, wall)
            if left is None:
                run["state"] = "failed"
                out = {**out, "summary": f"Waited {int(_WALL_WATCH_SECS // 60)} min; the "
                       f"pane is still on the {wall.get('site')} sign-in wall. "
                       "Neo stopped watching.", "error": "wall_timeout"}
                try:
                    await asyncio.to_thread(_post_pane_card, app, task_number,
                                            {**card, "state": "expired"})
                except Exception:  # noqa: BLE001
                    pass
                await _bg_status(task_number, who, d, "expired",
                                 "Stopped watching the sign-in wall.", run)
                break
            run["state"] = "resumed"
            run["resumed"] = rounds
            try:
                await asyncio.to_thread(_post_pane_card, app, task_number,
                                        {**card, "state": "resumed", "url": left[:500]})
            except Exception:  # noqa: BLE001
                pass
            await _bg_status(task_number, who, d, "resumed",
                             "Past the sign-in — Neo continues.", run)
            nd = await _bg_driver_for_resume(app, task_number, who, d)
            if nd is None:
                out = {"ok": False, "error": "pane_gone", "final_url": left,
                       "summary": "Past the sign-in, but the pane closed before Neo "
                                  "could continue."}
                break
            d = nd
            _bg_note_where(run, d)
            # The human may still hold the wheel: ASK for it (the pane shows
            # "Let Neo drive"), never take it.
            rreq = {**req, "wait_for_control": max(
                float(req.get("wait_for_control") or 0), _RESUME_WAIT_FOR_CONTROL),
                "why": f"Signed in — let Neo finish: {str(req.get('goal') or '')[:100]}"}
            out = await _bg_run_once(d, rreq)
        out = out if isinstance(out, dict) else {}
        run["result"] = {k: out[k] for k in _BG_KEEP if k in out}
        run["steps"] = len(out.get("steps") or [])
        if run["state"] != "failed" or out.get("ok"):
            run["state"] = "done" if out.get("ok") else "failed"
        run["ended"] = int(time.time())
        if opened_tab and not run.get("wall") and _pilot_left_nothing(out):
            run["closed_tab"] = await _close_failed_pilot_tab(task_number, who, opened_tab)
        if run.get("card") and out.get("ok"):
            try:
                await asyncio.to_thread(_post_pane_card, app, task_number, {
                    **_pane_card(run, task_number, who, d, run.get("wall") or {}, "done"),
                    "url": str(out.get("final_url") or "")[:500]})
            except Exception:  # noqa: BLE001
                pass
        await _bg_status(task_number, who, d, "done" if out.get("ok") else "stopped",
                         str(out.get("summary") or "")[:200], run)
        run["woke"] = await _wake(_bg_pilot_wake_text(run))

    run["_task"] = asyncio.create_task(_go())
    return JSONResponse({"ok": True, "background": True,
                         "pilot_run": _bg_pilot_view(task_number, who)}, status_code=202)


# --- ONE ANSWER TO "WHICH BROWSER IS THE PANE ON" --
# The pane can say "Runs on device B" and stream it while pane_status still
# answers device A and pane_act drives A's parked tab: the note the turn reads
# would only be rewritten at the new session's "ready" (after the carried page
# has loaded), with the old device's tabs still the default target. So the pane's browser is read off the session
# that is actually streaming (else the newest note, which a session writes
# the moment its browser connects), and a tab or parked pane on any OTHER
# browser is listed apart and is never a default target.


def _pane_browser(task_number: int, who: str) -> dict[str, Any] | None:
    """{runtime, device_id, device} of the browser this requester's pane in
    ``task_number`` is streaming: the live web session's (else the task's
    newest live session's), else the newest pane note's. None when unknown
    (no pane, or a note that predates device tracking)."""
    t = int(task_number)
    drv = _PANE_SESSIONS.get((t, WEB_PLATFORM))
    if not drv or drv.get("requester") != who or "runtime" not in drv:
        drv = _PANE_DRIVERS.get(t)
    if drv and drv.get("requester") == who and drv.get("runtime"):
        return {"runtime": drv["runtime"], "device_id": drv.get("device_id"),
                "device": drv.get("device")}
    note = _PANES.get(t)
    if note and note.get("requester") == who and note.get("runtime"):
        return {"runtime": note["runtime"], "device_id": note.get("device_id"),
                "device": note.get("device")}
    return None


def _parked_browser(entry: dict[str, Any]) -> dict[str, Any]:
    """The browser a parked pane entry lives in, in _pane_browser's shape."""
    if entry.get("desktop"):
        return {"runtime": "desktop", "device_id": entry.get("device_id")}
    return {"runtime": "server", "device_id": None}


def _on_pane_browser(rec: dict[str, Any] | None, br: dict[str, Any] | None) -> bool:
    """Does ``rec`` (a thread tab record, or a parked pane entry) live in the
    browser ``br`` the pane is streaming? Unknown ``br``: yes (old behaviour)."""
    if rec is None:
        return False
    if br is None:
        return True
    desktop = bool(rec.get("desktop")) or rec.get("runtime") == "desktop"
    if br.get("runtime") != "desktop":
        return not desktop
    if not desktop:
        return False
    have = rec.get("device_id")
    return not have or not br.get("device_id") or have == br.get("device_id")


def _device_summary(task_number: int, who: str) -> dict[str, Any]:
    """Per device (pane_tabs.dev_key): its tabs, its current tab + url and
    whether a parked session waits there. Each device keeps its own state;
    a turn reads it here and aims a step with ``device=``."""
    out: dict[str, Any] = {}
    for t in _tabs.listing(task_number, who):
        d = t.get("dev") or ""
        if not d:
            continue
        row = out.setdefault(d, {"tabs": [], "parked": False})
        row["tabs"].append({"id": t["id"], "url": t.get("url") or "",
                            "title": t.get("title") or ""})
    for k, e in list(_PARKED.items()):
        if len(k) > 3 and k[0] == task_number and k[1] == who and _parked_alive(e):
            out.setdefault(k[3], {"tabs": [], "parked": False})["parked"] = True
    for d, row in out.items():
        cur = _tabs.current_on(task_number, who, d)
        row["current_tab"] = (cur or {}).get("id")
        row["url"] = (cur or {}).get("url") or ""
        if d.startswith("desktop:"):
            row["device_id"] = d[8:]
    return out


def _tab_status(task_number: int, who: str) -> dict[str, Any]:
    """The thread's tabs for pane_status: the bound one (id + url) and the
    tabs in the browser the pane is streaming, so a turn always knows WHICH
    tab it is looking at. Tabs the thread still owns in ANOTHER browser (the
    device it was on before a "Runs on" switch) are ``other_tabs``: listed,
    reachable with an explicit ``tab=``, never the pane's."""
    bound = None
    for k, v in _PANE_SESSIONS.items():
        if k[0] == task_number and v.get("requester") == who and "tab" in v:
            if k[1] == WEB_PLATFORM or bound is None:
                bound = v["tab"]() or bound
    br = _pane_browser(task_number, who)
    cur = _pane_current_tab(task_number, who, None, br)
    tid = bound or (cur or {}).get("id")
    rec = _tabs.get(task_number, who, tid) or {}
    keys = ("id", "url", "title", "active", "shown", "runtime", "origin", "idle_secs")
    here, other = [], []
    for t in _tabs.listing(task_number, who, bound=bound):
        if t["id"] == bound or _on_pane_browser(t, br):
            here.append({k: t[k] for k in keys})
        else:
            other.append({**{k: t[k] for k in keys}, "device_id": t.get("device_id"),
                          "active": False})
    return {"tab_id": tid, "tab_url": rec.get("url") or "",
            "current_tab": (cur or {}).get("id"),
            "tabs": here, "other_tabs": other,
            "tab_gone": _tabs.gone(task_number, who),
            "gone_notice": _gone_notice(task_number, who, here + other)}


def _pane_current_tab(task_number: int, who: str, platform: str | None,
                      br: dict[str, Any] | None) -> dict[str, Any] | None:
    """The thread's current tab, limited to the pane's browser ``br``: the
    current one when it lives there, else the most recently touched one that
    does, else None — never a tab on the device the pane moved away from."""
    cur = _tabs.current(task_number, who, platform)
    if cur is None or _on_pane_browser(cur, br):
        return cur
    fit = [r for r in (_tabs.get(task_number, who, t["id"])
                       for t in _tabs.listing(task_number, who))
           if r is not None and (platform is None or r.get("platform") in (None, platform))
           and _on_pane_browser(r, br)]
    return max(fit, key=lambda r: float(r.get("touched_at") or 0)) if fit else None


async def switch_tab(app: Any, task_number: int, who: str, tid: str
                     ) -> tuple[int, dict[str, Any]]:
    """Make thread tab ``tid`` current. A live surface showing this browser
    rebinds to it (no relaunch); with none live, the next open binds it."""
    rec = _tabs.get(task_number, who, tid)
    if rec is None:
        return 404, {"ok": False, "error": "tab_unknown", "tab": tid}
    for k, v in list(_PANE_SESSIONS.items()):
        if k[0] == task_number and v.get("requester") == who and "switch" in v:
            here = v.get("here")
            if here is not None and not here(rec):
                continue
            return await v["switch"](tid)
    _tabs.switch(task_number, who, tid)
    await _broadcast_tabs(task_number, who)
    return 200, {"ok": True, "tab": tid, "url": rec.get("url") or ""}


_TARGET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


@router.post("/api/browser-pane/{task_number}/tabs")
async def browser_pane_tab_register(request: Request, task_number: int):
    """A turn hands one of ITS bridge tabs to the thread (social_browser
    ``sess.keep(page)``): {target_id, url?, title?, device_id?, platform?,
    current?}. The tab becomes one the pane binds to by id. A target
    another requester already owns is refused (409)."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    tid = str(body.get("target_id") or "").strip()
    if not _TARGET_ID_RE.match(tid):
        return JSONResponse({"ok": False, "error": "bad_target_id"}, status_code=400)
    plat = body.get("platform") or None
    if plat is not None and plat != WEB_PLATFORM and plat not in _social_browser().PLATFORMS:
        return JSONResponse({"ok": False, "error": "bad_platform"}, status_code=400)
    rec = _tabs.register(
        int(task_number), who, tid, platform=plat, runtime="desktop",
        device_id=str(body.get("device_id") or "")[:128] or None,
        url=str(body.get("url") or "")[:2000], title=str(body.get("title") or "")[:300],
        origin="handoff", current=bool(body.get("current", True)))
    if rec is None:
        return JSONResponse({"ok": False, "error": "tab_owned_elsewhere"}, status_code=409)
    rec.setdefault("start_url", rec.get("url") or "")
    _arm_dead_hand()
    await _broadcast_tabs(int(task_number), who)
    return JSONResponse({"ok": True, "tab": tid})


@router.post("/api/browser-pane/{task_number}/tabs/{tid}/switch")
async def browser_pane_tab_switch(request: Request, task_number: int, tid: str):
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    refused = _job_tab_gate(request, int(task_number), who, tid)
    if refused is not None:
        return refused
    code, out = await switch_tab(getattr(request, "app", None), int(task_number), who, tid)
    return JSONResponse(out, status_code=code)


@router.delete("/api/browser-pane/{task_number}/tabs/{tid}")
async def browser_pane_tab_close(request: Request, task_number: int, tid: str):
    """The thread closes ONE of its tabs; its siblings stay open."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    if _tabs.get(int(task_number), who, tid) is None:
        return JSONResponse({"ok": False, "error": "tab_unknown", "tab": tid}, status_code=404)
    from neo.web.turn_auth import job_of
    from neo.core import tab_owners as _to
    if job_of(request):
        # A job closes ONLY a tab it opened (a leased pane tab is not its to
        # close): the 14-job pile-up closed each other's work mid-step.
        owner, _job, _exp = _tab_owner_of(request, task_number)
        row = _to.get(tid)
        if not (row and row.get("owner") == owner and row.get("opened")
                and row.get("released_at") is None):
            return JSONResponse({"ok": False, "error": "tab_not_yours", "tab": tid,
                                 "msg": "A job may close only tabs it opened."},
                                status_code=403)
    closed = await close_tab(int(task_number), who, tid, "closed_by_thread")
    try:
        _to.release(tid, why="closed_by_thread", closed=bool(closed))
    except Exception:  # noqa: BLE001
        log.warning("tab-owner release on close failed", exc_info=True)
    return JSONResponse({"ok": True, "closed": bool(closed), "tab": tid})


# --------------------------------------------------------------------------
# PER-JOB TAB OWNERSHIP (after a Mac mini OOM). pane_tabs knows
# a THREAD's tabs, in memory; 14 detached jobs in one thread closed and
# hijacked each other's tabs and stranded every tab of a job that died. The
# ledger (neo/core/tab_owners.py, state.db) records which JOB owns which
# target; these routes sit under /api/browser-pane/<task>/ so a job's own
# credential reaches them. A job drives/closes only what it owns (or leases a
# tab nobody live holds); turns are not restricted. No tab cap.

def _tab_owner_of(request: Request, task_number: int, pid: Any = None
                  ) -> tuple[str, str | None, float | None]:
    """``(owner, job_name, owner_expires_at)`` for this caller: the job
    credential when present (expiry = the credential's), else the reporting
    process, else the turn's task."""
    from neo.web.turn_auth import job_of
    from neo.core import tab_owners as _to
    me = job_of(request)
    if me and me.get("jti"):
        exp = None
        try:
            from neo.core import job_credential as _jc
            v = _jc.verify(request.headers.get(_jc.HEADER) or "")
            exp = float(v["expires_at"]) if v else None
        except Exception:  # noqa: BLE001
            exp = None
        return _to.owner_key(job_jti=str(me["jti"])), me.get("job"), exp
    try:
        p = int(pid) if pid is not None else None
    except (TypeError, ValueError):
        p = None
    return _to.owner_key(pid=p, task=int(task_number)), None, None


def _job_tab_gate(request: Request, task_number: int, who: str,
                  target_id: str | None, *, lease: bool = True
                  ) -> JSONResponse | None:
    """For a JOB credential only: refuse a step/close on a tab another live
    job owns (409 tab_owned_by_other_job). An unowned tab is LEASED to this
    job (``lease``), so a sibling job can't take it mid-run; the lease frees
    it at job end and never closes it. Turns pass through untouched."""
    from neo.web.turn_auth import job_of
    if not target_id or not job_of(request):
        return None
    from neo.core import tab_owners as _to
    try:
        owner, job_name, exp = _tab_owner_of(request, task_number)
        ok, why, row = _to.may_drive(target_id, owner, who)
        if not ok:
            return JSONResponse({
                "ok": False, "error": "tab_owned_by_other_job", "tab": target_id,
                "reason": why, "owner_job": (row or {}).get("job_name"),
                "msg": "Another background job owns this tab. Open your own "
                       "with action new_tab."}, status_code=409)
        if lease and (row is None or row.get("owner") != owner
                      or row.get("released_at") is not None):
            rec = _tabs.get(int(task_number), who, target_id) or {}
            _to.claim(target_id, task=int(task_number), requester=who, owner=owner,
                      device_id=rec.get("device_id"), job_name=job_name,
                      owner_expires_at=exp, opened=False, url=rec.get("url") or "")
            _arm_tab_owner_sweep()
    except Exception:  # noqa: BLE001 — ledger trouble never strands a step
        log.warning("tab ownership gate failed task=%s tab=%s", task_number,
                    target_id, exc_info=True)
    return None


def _claim_new_tab(request: Request, task_number: int, who: str,
                   code: int, out: Any) -> None:
    """A tab opened by ``new_tab`` belongs to whoever opened it: the job
    (closed at its end) or, for a turn, the turn's task (TTL-bounded)."""
    try:
        tid = (out or {}).get("tab") if isinstance(out, dict) else None
        if code != 200 or not tid:
            return
        from neo.core import tab_owners as _to
        owner, job_name, exp = _tab_owner_of(request, task_number)
        rec = _tabs.get(int(task_number), who, str(tid)) or {}
        _to.claim(str(tid), task=int(task_number), requester=who, owner=owner,
                  device_id=rec.get("device_id"), job_name=job_name,
                  owner_expires_at=exp, opened=True, url=rec.get("url") or "")
        _arm_tab_owner_sweep()
    except Exception:  # noqa: BLE001
        log.warning("tab-owner claim on new_tab failed", exc_info=True)


@router.get("/api/browser-pane/{task_number}/owned-tabs")
def browser_pane_owned_tabs(request: Request, task_number: int):
    """The ledger rows for this thread: which job owns which tab."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    from neo.core import tab_owners as _to
    return JSONResponse({"ok": True, "tabs": _to.task_rows(int(task_number), who)})


@router.post("/api/browser-pane/{task_number}/owned-tabs")
def browser_pane_owned_tab_claim(request: Request, task_number: int, body: dict):
    """A job (or a turn's script) says "I opened this tab": {target_id,
    device_id?, pid?, url?, opened? (default true)}. 409 when another live
    job owns it or it is another person's."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    body = body if isinstance(body, dict) else {}
    tid = str(body.get("target_id") or "").strip()
    if not _TARGET_ID_RE.match(tid):
        return JSONResponse({"ok": False, "error": "bad_target_id"}, status_code=400)
    from neo.core import tab_owners as _to
    owner, job_name, exp = _tab_owner_of(request, task_number, body.get("pid"))
    try:
        pid = int(body["pid"]) if body.get("pid") is not None else None
    except (TypeError, ValueError):
        pid = None
    ok, out = _to.claim(
        tid, task=int(task_number), requester=who, owner=owner,
        device_id=str(body.get("device_id") or "")[:128] or None,
        job_name=job_name, pid=pid, owner_expires_at=exp,
        opened=bool(body.get("opened", True)), url=str(body.get("url") or "")[:2000])
    if not ok:
        return JSONResponse({"ok": False, "error": out, "tab": tid}, status_code=409)
    _arm_tab_owner_sweep()
    return JSONResponse({"ok": True, "tab": tid, "owner": owner})


@router.post("/api/browser-pane/{task_number}/owned-tabs/{tid}/keep")
def browser_pane_owned_tab_keep(request: Request, task_number: int, tid: str,
                                body: dict | None = None):
    """The caller's tab is a deliverable (a captcha left for the human): it
    outlives the job and closes after a short TTL from the last view."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    from neo.core import tab_owners as _to
    owner, _job, _exp = _tab_owner_of(request, task_number, (body or {}).get("pid"))
    ttl = (body or {}).get("ttl_s")
    row = _to.keep(tid, owner, float(ttl) if isinstance(ttl, (int, float)) else None)
    if row is None:
        return JSONResponse({"ok": False, "error": "tab_not_yours", "tab": tid},
                            status_code=404)
    return JSONResponse({"ok": True, "tab": tid, "kept_until": row["kept_until"]})


@router.delete("/api/browser-pane/{task_number}/owned-tabs/{tid}")
def browser_pane_owned_tab_release(request: Request, task_number: int, tid: str,
                                   closed: int = 0, pid: int | None = None):
    """The caller is done with its tab. ``closed=1``: it already closed it;
    otherwise the sweep closes it (if Neo opened it)."""
    who = _session_email(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    from neo.core import tab_owners as _to
    owner, _job, _exp = _tab_owner_of(request, task_number, pid)
    row = _to.release(tid, owner=owner, why="released_by_owner", closed=bool(closed))
    if row is None:
        return JSONResponse({"ok": False, "error": "tab_not_yours", "tab": tid},
                            status_code=404)
    if not closed:
        _arm_tab_owner_sweep()
    return JSONResponse({"ok": True, "tab": tid})


TAB_OWNER_TICK_SECS = 30.0
_TAB_OWNER_SWEEP: dict[str, Any] = {"armed": False}


async def _close_owned_target(row: dict[str, Any]) -> bool:
    """Close one released ledger tab. A tab the thread also indexes goes
    through close_tab (parked sessions, broadcasts); anything else over the
    device's HTTP endpoint (/json/close), which needs no CDP attach — a
    Playwright connect here would auto-attach every page, the very fan-out
    that buried the mini."""
    import urllib.request
    task, who, tid = int(row["task_number"]), row["requester"], row["target_id"]
    if _tabs.get(task, who, tid) is not None:
        try:
            await close_tab(task, who, tid, f"owner:{row.get('release_why') or 'released'}")
        except Exception:  # noqa: BLE001
            log.info("tab-owner reap via close_tab failed", exc_info=True)
        return True
    from starlette.concurrency import run_in_threadpool
    if row.get("device_id"):
        candidates = [row["device_id"]]
    else:  # a raw script's tab with no device recorded: try their devices
        try:
            candidates = [d["device_id"] for d in _devices().visible_devices(who)
                          if d.get("bridge_ready")]
        except Exception:  # noqa: BLE001
            candidates = []
    for did in candidates:
        try:
            dev = _device_for(who, did)
        except Exception:  # noqa: BLE001
            dev = None
        if not dev or not dev.get("cdp_url"):
            continue
        base = str(dev["cdp_url"]).rstrip("/")
        hdrs = _cdp_headers(dev["cdp_url"], dev.get("device_id")) or {}

        def _go(base=base, hdrs=hdrs) -> bool:
            req = urllib.request.Request(f"{base}/json/close/{tid}",
                                         headers={"User-Agent": "neo-tab-reaper", **hdrs})
            try:
                with browser_door.device_get(req, timeout=10) as r:
                    return 200 <= r.status < 300
            except Exception:  # noqa: BLE001 — 404 = not on this device
                return False
        if await run_in_threadpool(_go):
            return True
    return False


async def _tab_owner_sweep() -> int:
    """Release what is due (dead owners, kept TTLs) and close it."""
    from starlette.concurrency import run_in_threadpool
    from neo.core import tab_owners as _to
    ttl = _to.keep_ttl_secs()
    # A KEPT tab the human looked at in the pane: its TTL runs from that view.
    for task, tabs in list(_tabs._TABS.items()):
        for tid, rec in list(tabs.items()):
            t = float(rec.get("touched_at") or 0)
            if t:
                try:
                    await run_in_threadpool(_to.viewed, tid, ttl, t)
                except Exception:  # noqa: BLE001
                    pass
    due = await run_in_threadpool(_to.sweep)
    n = 0
    for row in due:
        try:
            if await _close_owned_target(row):
                await run_in_threadpool(_to.mark_closed, row["target_id"])
                n += 1
        except Exception:  # noqa: BLE001
            log.warning("tab-owner reap failed tab=%s", row.get("target_id"), exc_info=True)
    if due:
        log.info("tab-owner sweep: %d due, %d closed", len(due), n)
    return n


def _arm_tab_owner_sweep() -> None:
    """Keep the ownership sweep ticking while the ledger has anything to do.
    Armed by a claim and by every device heartbeat, so a restart resumes it
    (the ledger is persisted; the tick is not)."""
    if _TAB_OWNER_SWEEP["armed"]:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = _TAB_OWNER_SWEEP.get("loop")
        if loop is None or loop.is_closed():
            return
        loop.call_soon_threadsafe(_arm_tab_owner_sweep)
        return
    _TAB_OWNER_SWEEP["loop"] = loop
    _TAB_OWNER_SWEEP["armed"] = True

    def _tick() -> None:
        async def _go() -> None:
            more = True
            try:
                await _tab_owner_sweep()
                from starlette.concurrency import run_in_threadpool
                from neo.core import tab_owners as _to
                more = await run_in_threadpool(_to.any_pending)
            except Exception:  # noqa: BLE001
                log.warning("tab-owner sweep tick failed", exc_info=True)
            finally:
                _TAB_OWNER_SWEEP["armed"] = False
                if more:
                    _arm_tab_owner_sweep()
        asyncio.ensure_future(_go())
    loop.call_later(TAB_OWNER_TICK_SECS, _tick)


def _desktop_owned_targets(device_id: str) -> list[dict[str, Any]]:
    """What the heartbeat hands the device: the targets Neo still claims
    there. The desktop app (a later build) closes any target IT opened for
    Neo that is not in this list (orphans of a restart or a dead job)."""
    try:
        from neo.core import tab_owners as _to
        return [{"id": r["target_id"], "task": r["task"], "job": r["job"],
                 "kept_until": r["kept_until"]}
                for r in _to.owned_targets(device_id)]
    except Exception:  # noqa: BLE001 — additive; never fail a beat
        log.warning("owned-targets lookup failed", exc_info=True)
        return []


@router.get("/api/desktop/owned-targets")
def desktop_owned_targets(request: Request):
    """Device-authed (``Authorization: Bearer <device secret>``, the
    heartbeat's own proof): the Neo-owned targets on THIS device."""
    auth = request.headers.get("authorization") or ""
    tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    ident = _auth_device(tok)
    if ident is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    return JSONResponse({"ok": True, "device_id": ident["device_id"],
                         "targets": _desktop_owned_targets(str(ident["device_id"]))})


async def _await_neo_control(holder: dict, ws, control_evt: asyncio.Event,
                             action: dict[str, Any]) -> tuple[int, dict] | None:
    """The human holds the wheel: None once Neo has control, else the 409
    human_driving reply (after asking the pane, and waiting up to
    ``wait_for_control`` seconds for the tap). Every pane step — vault ones
    included — passes through here before touching the page."""
    if holder.get("control") == "neo":
        # Neo's step keeps its hold on the wheel fresh for later sessions.
        _remember_wheel(holder.get("wheel_key"), "neo")
        return None
    wait = min(max(float(action.get("wait_for_control") or 0), 0.0), 120.0)
    try:
        await ws.send_text(json.dumps({
            "t": "control_request",
            "why": str(action.get("why") or "")[:160]}))
    except Exception:  # noqa: BLE001
        pass
    if wait > 0:
        try:
            await asyncio.wait_for(control_evt.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass
    if holder.get("control") != "neo":
        return 409, {"ok": False, "error": "human_driving",
                     "msg": "The requester is driving. The pane now asks "
                            "them to tap 'Let Neo drive'."}
    _remember_wheel(holder.get("wheel_key"), "neo")
    return None


def _is_guest_req(request: Request, who: str) -> bool:
    """Guest (or unknown) requester: no vault. Fails closed."""
    try:
        user = request.app.state.store.get_user(who) or {}
    except Exception:  # noqa: BLE001
        return True
    return (user.get("role") or "").strip().lower() == "guest"


def _pane_vault_resolve(request: Request, who: str, body: dict[str, Any],
                        task_number: int) -> JSONResponse | None:
    """Gate a vault_* pane step: no guests, the entry must be the pane
    requester's OWN or shared with them (every vault_* step only
    READS the entry — same rule as /api/vault reveal — and a foreign or
    guessed id is 404 no_entry). On success sets ``body["_vault_entry"]``. No plaintext is
    read here; that happens in the session, after the human-wheel gate."""
    from . import vault as _vr
    try:
        user = request.app.state.store.get_user(who) or {}
    except Exception:  # noqa: BLE001 — can't tell guest from member: refuse
        return JSONResponse({"ok": False, "error": "no_vault"}, status_code=403)
    if (user.get("role") or "").strip().lower() == "guest":
        return JSONResponse({"ok": False, "error": "guest_no_vault"}, status_code=403)
    entry_id = str(body.get("entry_id") or "").strip()
    vault = _vr._vault_module()
    if not vault.is_provisioned():
        return JSONResponse({"ok": False, "error": "vault_not_provisioned"}, status_code=503)
    entry = _vr._visible_entry(vault, entry_id, who) if entry_id else None
    if entry is None:
        return JSONResponse({"ok": False, "error": "no_entry"}, status_code=404)
    if body.get("action") in ("vault_otp",) and not entry.get("has_totp"):
        return JSONResponse({"ok": False, "error": "no_totp"}, status_code=400)
    if (entry.get("kind") or "") == "passkey":  # passkey_use, not vault_*
        return JSONResponse({"ok": False, "error": "use_passkey_use"}, status_code=400)
    is_card = (entry.get("kind") or "") == "card"
    if (body.get("action") == "vault_card_fill") != is_card:
        return JSONResponse({"ok": False, "error": "not_a_card" if not is_card
                             else "not_a_login"}, status_code=400)
    body["_vault_entry"] = str(entry.get("id") or entry_id)
    log.info("pane %s: entry %s task %s by %s", body.get("action"),
             body["_vault_entry"], task_number, who)  # ids only
    return None


def _vault_entry_for_site(who: str, site: str) -> dict[str, Any] | None:
    """The requester's OWN vault login for ``site`` that Pane Pilot may use
    UNASKED at a sign-in wall: ``{"entry_id", "has_totp",
    "label"}``; ``{"hint": {...}}`` when an entry exists but policy says ask
    first (a Bitwarden import, or more than one candidate); None otherwise.

    Own entries only — a login someone SHARED with the requester is theirs
    to offer, not Neo's to pick — exact host first, then the registrable
    domain (accounts.google.com ↔ google.com). Ids and labels only: no
    secret is read here. The caller has already refused guests."""
    site = (site or "").strip().lower()
    if not who or not site:
        return None
    from . import vault as _vr
    vault = _vr._vault_module()
    if not vault.is_provisioned():
        return None
    primary = _vr._is_primary(who)
    entries = vault.list_entries(kind="login", owner=who, owner_is_primary=primary)
    try:
        meta = vault.import_meta(who, owner_is_primary=primary)
    except Exception:  # noqa: BLE001 — unknowable source: treat as ask-first
        meta = None

    def hosts(e: dict[str, Any]) -> set[str]:
        return {h for h in (vault._host_of(str(u)) for u in
                            [e.get("url") or "", *(e.get("urls") or [])] if u) if h}

    exact = [e for e in entries if site in hosts(e)]
    reg = _registrable(site)
    pool = exact or [e for e in entries if reg and reg in {_registrable(h) for h in hosts(e)}]
    if not pool:
        return None
    labels = [str(e.get("label") or "")[:80] for e in pool][:5]
    if len(pool) > 1:
        return {"hint": {"reason": "several_entries", "count": len(pool), "labels": labels,
                         "ask": f"You have {len(pool)} vault logins for {site}; "
                                "pick one in the pane or sign in yourself."}}
    e = pool[0]
    src = None if meta is None else (meta.get(str(e.get("id"))) or {}).get("source", "")
    if src is None or src == "bitwarden":
        return {"hint": {"reason": "ask_first", "entry_id": str(e.get("id")),
                         "label": labels[0], "source": src or "unknown",
                         "ask": f"Your Bitwarden login \"{labels[0]}\" matches {site}; "
                                "say the word and Neo will use it, or sign in yourself."}}
    if not e.get("has_password"):
        return None
    return {"entry_id": str(e.get("id")), "has_totp": bool(e.get("has_totp")),
            "label": labels[0]}


def _requester_card_entry(app: Any, requester: str | None, entry_id: str
                          ) -> tuple[str | None, str | None]:
    """(entry_id, None) when ``entry_id`` is the requester's OWN kind=card
    vault entry, else (None, reason). Same rules as /api/vault: no guests, a
    foreign or guessed id is simply "no_entry"."""
    from . import vault as _vr
    if not requester:
        return None, "not_signed_in"
    try:
        user = app.state.store.get_user(requester) or {}
    except Exception:  # noqa: BLE001 — can't tell guest from member: refuse
        return None, "no_vault"
    if (user.get("role") or "").strip().lower() == "guest":
        return None, "guest_no_vault"
    vault = _vr._vault_module()
    if not vault.is_provisioned():
        return None, "vault_not_provisioned"
    entry = _vr._visible_entry(vault, str(entry_id or "").strip(), requester) if entry_id else None
    if entry is None:
        return None, "no_entry"
    if (entry.get("kind") or "") != "card":
        return None, "not_a_card"
    return str(entry.get("id") or entry_id), None


async def _pane_card_fill(app: Any, requester: str | None, entry_id: str,
                          get_page) -> dict[str, Any]:
    """The human tapped a card in the pane's "Fill card" offer: fill it
    server-side and answer booleans only (no PAN/CVC/expiry ever goes back
    over the socket, which is the difference from a login Fill)."""
    eid, why = _requester_card_entry(app, requester, entry_id)
    if eid is None:
        return {"ok": False, "error": why, "filled": {}, "unreachable": []}
    log.info("pane card fill: entry %s by %s", eid, requester)  # ids only
    return await _pane_vault_step(get_page, lambda: None, "vault_card_fill", eid, {},
                                  human_tap=True)


async def _fresh_totp(vault, entry_id: str, min_left: float = 4.0) -> str:
    """The current code, or the next one when this one is about to roll."""
    left = 30 - (time.time() % 30)
    if left < min_left:
        await asyncio.sleep(left + 0.3)
    return vault.totp_now(entry_id)


async def _fill_otp(page, code: str) -> bool:
    from neo.web import vault_signin as _vs
    await _vs._clear_marks(page)
    for fr in _ordered_frames(page):
        try:
            if await fr.evaluate(_vs._OTP_FILL_JS, code):
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


# ---------------------------------------------------------------- A
# vault step types a secret into whatever page the pane shows. Threat
# model: a prompt-injected turn does goto evil.tld, then vault_fill, and a
# look-alike page could receive the password. So every vault step is
# pinned to the ENTRY's sites: the page's top-level origin must share an eTLD+1
# with the entry's url/urls, and only frames on those sites are filled.

# Public suffixes with two labels, so bank.co.uk and evil.co.uk never share a
# "registrable" domain. Not the full PSL (no dependency on this box), but the
# common ones; anything else falls back to the last two labels.
_MULTI_LABEL_SUFFIXES = frozenset("""
co.uk org.uk ac.uk gov.uk ltd.uk plc.uk me.uk net.uk sch.uk nhs.uk
com.au net.au org.au edu.au gov.au asn.au id.au co.nz org.nz net.nz govt.nz ac.nz
co.jp ne.jp or.jp ac.jp go.jp co.kr or.kr go.kr com.cn net.cn org.cn gov.cn edu.cn
com.hk org.hk com.tw org.tw com.sg org.sg edu.sg gov.sg com.my com.ph com.vn
co.in net.in org.in gov.in ac.in co.id or.id ac.id co.th in.th co.il org.il ac.il
com.br net.br org.br gov.br com.ar com.mx org.mx gob.mx com.co com.pe com.uy
co.za org.za gov.za com.tr org.tr gov.tr com.sa com.eg com.ng co.ke
github.io gitlab.io herokuapp.com vercel.app netlify.app pages.dev workers.dev
web.app firebaseapp.com appspot.com azurewebsites.net cloudfront.net
blogspot.com wordpress.com s3.amazonaws.com trycloudflare.com ngrok.io ngrok-free.app
""".split())


def _host_of_url(url: str) -> str:
    try:
        u = urlparse(str(url or "").strip())
    except ValueError:
        return ""
    if u.scheme not in ("http", "https"):
        return ""
    return (u.hostname or "").lower().rstrip(".")


def _etld1(host: str) -> str:
    """eTLD+1 of ``host`` (exact for IPs and single labels)."""
    host = (host or "").lower().rstrip(".")
    if not host:
        return ""
    try:
        import ipaddress as _ip
        _ip.ip_address(host.strip("[]"))
        return host  # an IP is its own site
    except ValueError:
        pass
    parts = [x for x in host.split(".") if x]
    if len(parts) <= 2:
        return ".".join(parts)
    if ".".join(parts[-2:]) in _MULTI_LABEL_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _vault_entry_sites(entry_id: str) -> set[str]:
    """eTLD+1s of the entry's url + urls (no secret is read)."""
    from . import vault as _vr
    try:
        e = _vr._vault_module().get_entry_safe(entry_id) or {}
    except Exception:  # noqa: BLE001 — unknowable: no sites, so refuse
        return set()
    out = set()
    for u in [e.get("url") or "", *(e.get("urls") or [])]:
        raw = str(u or "").strip()
        if raw and "//" not in raw:
            raw = "https://" + raw
        site = _etld1(_host_of_url(raw))
        if site:
            out.add(site)
    return out


def _url_on_sites(url: str, sites: set[str]) -> bool:
    site = _etld1(_host_of_url(url))
    return bool(site) and site in sites


class _SiteScopedPage:
    """The pane page, as the vault fillers see it: frames OFF the entry's
    sites do not exist, and if the top-level page leaves them mid-step (a
    redirect between username and password) there are no frames at all.
    Everything else is the real page."""

    def __init__(self, page, sites: set[str]):
        object.__setattr__(self, "_p", page)
        object.__setattr__(self, "_sites", sites)

    def _main_ok(self) -> bool:
        try:
            return _url_on_sites(self._p.main_frame.url, self._sites)
        except Exception:  # noqa: BLE001
            return False

    @property
    def main_frame(self):
        if not self._main_ok():
            raise PermissionError("vault: page left the entry's site")
        return self._p.main_frame

    @property
    def frames(self) -> list:
        if not self._main_ok():
            return []
        out = []
        for f in self._p.frames:
            try:
                if _url_on_sites(f.url, self._sites):
                    out.append(f)
            except Exception:  # noqa: BLE001
                continue
        return out

    def __getattr__(self, name):
        return getattr(self._p, name)

    def __setattr__(self, name, value):
        setattr(self._p, name, value)


def _vault_site_refusal(page, entry_id: str, kind: str, *, human_tap: bool):
    """(scoped page getter-wrapper, None) or (None, error) for a vault step."""
    sites = _vault_entry_sites(entry_id)
    if not sites:
        # A card has no site; a login with no url has nothing to pin to.
        # Only the human's own tap in the pane may use one.
        if human_tap:
            return None
        return "needs_human_tap" if kind == "vault_card_fill" else "entry_has_no_site"
    try:
        here = page.url
    except Exception:  # noqa: BLE001
        here = ""
    if not _url_on_sites(here, sites):
        return "site_mismatch"
    return None


async def _pane_vault_step(get_page, get_cdp, kind: str, entry_id: str,
                           action: dict[str, Any], *,
                           human_tap: bool = False) -> dict[str, Any]:
    """Run one vault_* step on the pane's page. Plaintext lives only in this
    frame; the return value is booleans/stages and NEVER a secret or code.

    Pinned to the entry's sites: the top-level page must share an
    eTLD+1 with the entry's url/urls, and fillers see only frames on those
    sites. A card (no site) fills only on the human's own tap."""
    from . import vault as _vr
    vault = _vr._vault_module()
    out: dict[str, Any] = {"ok": False, "filled_username": False,
                           "filled_password": False, "filled_otp": False}
    page = get_page()
    if page is None or not entry_id:
        out["error"] = "not_ready" if entry_id else "no_entry"
        return out
    why = _vault_site_refusal(page, entry_id, kind, human_tap=human_tap)
    if why is not None:
        log.warning("pane %s refused: %s (entry %s)", kind, why, entry_id)  # ids only
        if kind == "vault_card_fill":
            return {"ok": False, "filled": {}, "unreachable": [], "error": why}
        out["error"] = why
        return out
    sites = _vault_entry_sites(entry_id)
    if sites:
        _raw_get_page = get_page

        def get_page():  # noqa: F811 — every filler sees only on-site frames
            p = _raw_get_page()
            return _SiteScopedPage(p, sites) if p is not None else None
        page = get_page()
    try:
        if kind == "vault_card_fill":
            # Card: number/exp/cvc/name(+zip), SERVER-SIDE. Never presses
            # Place order / Pay / Buy — that is always the human's tap.
            from neo.web import vault_card as _vc
            e = vault.reveal(entry_id)
            try:
                res = await _vc.fill(page, e)
            finally:
                e = None  # noqa: F841 — drop the plaintext
            return {"ok": bool(res.get("ok")), "filled": res.get("filled") or {},
                    "unreachable": res.get("unreachable") or [],
                    **({"error": res["error"]} if res.get("error") else {})}
        if kind == "vault_fill":
            field = str(action.get("field") or "both").lower()
            e = vault.reveal(entry_id)
            try:
                if e.get("kind") not in (None, "login"):
                    out["error"] = "not_a_login"
                    return out
                if field in ("both", "username") and e.get("username"):
                    out["filled_username"] = await _autofill_field(
                        page, get_cdp(), "username", str(e["username"]))
                if field in ("both", "password") and e.get("password"):
                    out["filled_password"] = await _autofill_field(
                        page, get_cdp(), "password", str(e["password"]))
            finally:
                e = None  # noqa: F841 — drop the plaintext
            out["ok"] = out["filled_username"] or out["filled_password"]
        elif kind == "vault_otp":
            code = await _fresh_totp(vault, entry_id)
            try:
                out["filled_otp"] = await _fill_otp(get_page(), code)
                if out["filled_otp"] and action.get("submit"):
                    from neo.web import vault_signin as _vs
                    await _vs._submit(get_page(), "otp")
            finally:
                code = ""  # noqa: F841
            out["ok"] = out["filled_otp"]
        elif kind == "vault_signin":
            from neo.web import vault_signin as _vs
            e = vault.reveal(entry_id)
            user, pw = str(e.get("username") or ""), str(e.get("password") or "")
            has_totp = bool((e.get("totp_secret") or "").strip())
            e = None  # noqa: F841
            stages: list[dict[str, Any]] = []

            async def report(stage: str, ok: bool, text: str) -> None:
                stages.append({"stage": stage, "ok": ok, "msg": text})
                if stage == "password":
                    out["filled_password"] = True
                elif stage == "username":
                    out["filled_username"] = True

            async def want_otp() -> str | None:
                if not has_totp:
                    return None
                out["filled_otp"] = True
                return await _fresh_totp(vault, entry_id)

            try:
                out["ok"] = bool(await _vs.run_signin(get_page, get_cdp, user, pw,
                                                      report, want_otp))
            finally:
                user = pw = ""  # noqa: F841
            if out["filled_otp"] and any(s["stage"] == "otp_missing" for s in stages):
                out["filled_otp"] = False
            out["stages"] = stages
            if not out["ok"] and stages:
                out["error"] = stages[-1]["stage"]
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 — type only: a message could echo input
        out = {"ok": False, "filled_username": False, "filled_password": False,
               "filled_otp": False, "error": type(e).__name__}
    if not out["ok"] and "error" not in out:
        out["error"] = "no_field"
    return out


async def _nav_state(cdp, floor_id: int | None) -> dict[str, Any] | None:
    """Back/forward/history for the streamed tab, clipped at ``floor_id``.

    The floor is the history entry the session started on. On a shared
    desktop device an ADOPTED tab carries the device owner's earlier browsing;
    a different requester must never see it in the dropdown or reach it with
    Back, so everything before the floor is cut off.
    """
    try:
        h = await cdp.send("Page.getNavigationHistory")
    except Exception:  # noqa: BLE001 — tab navigating/closing
        return None
    entries = list(h.get("entries") or [])
    idx = int(h.get("currentIndex") or 0)
    floor = 0
    if floor_id is not None:
        for i, e in enumerate(entries):
            if e.get("id") == floor_id:
                floor = i
                break
    if idx < floor:
        floor = idx
    shown = entries[floor:]
    cur = idx - floor
    lo = max(0, len(shown) - _NAV_MAX_ENTRIES)
    out = [{"id": e.get("id"), "url": str(e.get("url") or "")[:2048],
            "title": str(e.get("title") or "")[:200]} for e in shown[lo:]]
    return {
        "t": "nav",
        "url": str((entries[idx] if 0 <= idx < len(entries) else {}).get("url") or ""),
        "can_back": cur > 0,
        "can_fwd": idx < len(entries) - 1,
        "index": cur - lo,
        "entries": out,
    }

_PROBE_JS = """
(() => {
  const t = (document.body ? (document.body.innerText || '') : '').slice(0, 4000);
  const cap = !!document.querySelector(
    'iframe[src*="recaptcha"],iframe[src*="hcaptcha"],iframe[title*="challenge"],' +
    'div.g-recaptcha,div.h-captcha,#captcha,[data-sitekey]'
  );
  return {url: location.href, host: location.host,
          title: document.title || '', text: t, captcha: cap};
})()
""".strip()

# Ordered: the first family that matches wins. CAPTCHA before 2FA because a
# challenge page often also says "verify".
_HUMAN_SIGNALS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("captcha", (
        "captcha", "are you a robot", "verify you are human",
        "verify you're human", "unusual traffic", "security challenge",
        "press and hold",
    )),
    ("2fa", (
        "verification code", "security code", "two-factor", "two factor",
        "2-step", "two-step", "authenticator", "one-time", "one time passcode",
        "otp", "enter the code", "6-digit", "six-digit", "approve the sign-in",
        "check your phone", "we texted", "we sent a code",
    )),
)


def _classify_human(probe: dict[str, Any], login_url: str) -> str:
    """Why Neo is handing control back: captcha | 2fa | sso | sign_in."""
    if probe.get("captcha"):
        return "captcha"
    hay = " ".join(str(probe.get(k) or "") for k in ("title", "text")).lower()
    for reason, needles in _HUMAN_SIGNALS:
        if any(n in hay for n in needles):
            return reason
    try:
        here = _registrable(str(probe.get("host") or ""))
        home = _registrable(urlparse(login_url).netloc)
        if here and home and here != home:
            return "sso"
    except Exception:  # noqa: BLE001 — classification is advisory
        pass
    return "sign_in"


_HUMAN_COPY: dict[str, str] = {
    "sign_in": "Sign in the way you normally would. Neo is watching for a "
               "successful session, not your password.",
    # Deliberately neutral about WHERE: this same sentence is narrated both
    # inside the sign-in window and in the Connect wizard beside it, and
    # "enter it here" is wrong in one of those two places whichever way
    # it's written.
    "2fa": "{app} is asking for a verification code. Enter it and Neo picks "
           "the sign-in back up.",
    "captcha": "{app} is asking you to prove you're human. Tap through it and "
               "Neo carries on.",
    "sso": "{app} handed you to your identity provider. Finish there and the "
           "sign-in comes back here.",
}


# KEYBOARD REVEAL. The phone keyboard
# hides the bottom of the streamed frame, and the REMOTE page has no idea:
# its own viewport is full height, so the focused field can sit right behind
# the keyboard. The client says what fraction of the remote viewport is still
# visible (``vis``, 0..1, top-anchored); this puts the focused element's top
# in the top third of that band. A short page that cannot scroll that far
# gets a temporary spacer, removed on "kb_done" (Done typing) or navigation.
_KB_SPACER_ATTR = "data-neo-kb-spacer"


def _reveal_js(vis: float) -> str:
    v = min(max(float(vis or 1.0), 0.15), 1.0)
    return """
((vis) => {
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) return {moved: false, why: 'nofocus'};
  const H = window.innerHeight, band = H * vis, ok = band / 3, want = Math.round(band * 0.12);
  let r = el.getBoundingClientRect();
  if (r.top >= 0 && r.top <= ok && r.bottom <= band) return {moved: false, top: Math.round(r.top), band: Math.round(band)};
  try { el.scrollIntoView({block: 'start', inline: 'nearest'}); } catch (e) {}
  r = el.getBoundingClientRect();
  window.scrollBy(0, r.top - want);
  r = el.getBoundingClientRect();
  let spacer = false;
  if (r.top > ok) {
    spacer = true;
    const sp = document.createElement('div');
    sp.setAttribute('%(attr)s', '');
    const need = Math.ceil(r.top - want + H + window.scrollY);
    sp.style.cssText = 'height:' + need + 'px;width:1px;pointer-events:none';
    document.body.appendChild(sp);
    window.scrollBy(0, r.top - want);
    r = el.getBoundingClientRect();
  }
  return {moved: true, top: Math.round(r.top), band: Math.round(band), spacer};
})(%(v)s)
""".strip() % {"attr": _KB_SPACER_ATTR, "v": repr(round(v, 4))}


def _tap_vis(msg: dict) -> float | None:
    """The visible share a phone tap reports (``vis`` on the "up"), or None:
    a desktop click carries none and must never scroll the page."""
    v = msg.get("vis")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if not 0 < v <= 1:
        return None
    return float(v)


_KB_DONE_JS = ("(() => { document.querySelectorAll('[%s]').forEach(n => n.remove());"
               " return true; })()" % _KB_SPACER_ATTR)


# COPY OUT of the pane. A Copy button in
# the pane's page writes to the clipboard of the machine the browser RUNS on
# (the Mac over the bridge, or this server), never the device looking at the
# pane, so a copied value was unreachable from a phone. The hook below
# reports what the page copies through a CDP binding on OUR session only, and
# the session forwards it to the viewer's socket as {"t": "clipboard"}, where
# the pane offers a one-tap "Copy to this device".
#
# The text may well be a secret:
# it is never logged, stored, cached, or put in telemetry, and it only goes to
# the human's socket. A headless (agent-driven) session's socket drops every
# send, so the agent never sees what was copied.
_COPY_BINDING = "__neoPaneCopy"
_COPY_MAX = 16384
_COPY_HOOK_JS = """
(() => {
  if (window.__neoPaneCopyHooked) return;
  window.__neoPaneCopyHooked = true;
  const B = '%s';
  const report = (t) => {
    try {
      if (typeof t === 'string' && t && typeof window[B] === 'function') window[B](t);
    } catch (_e) {}
  };
  const clip = navigator.clipboard;
  if (clip) {
    // The page's own Copy button. Report FIRST: writeText rejects in a tab
    // whose window isn't focused (the bridge's task window usually isn't),
    // and a rejected write must not lose the text or break the page's
    // "Copied!" feedback.
    if (typeof clip.writeText === 'function') {
      const orig = clip.writeText.bind(clip);
      try {
        clip.writeText = (t) => {
          report(String(t));
          return orig(t).catch(() => undefined);
        };
      } catch (_e) {}
    }
    if (typeof clip.write === 'function') {
      const origW = clip.write.bind(clip);
      try {
        clip.write = (items) => {
          try {
            for (const it of (items || [])) {
              if (it && it.types && it.types.includes('text/plain')) {
                it.getType('text/plain').then(b => b.text()).then(report, () => {});
                break;
              }
            }
          } catch (_e) {}
          return origW(items).catch(() => undefined);
        };
      } catch (_e) {}
    }
  }
  // document.execCommand('copy') and the native copy: window, bubble phase,
  // so a page handler's setData has already run.
  window.addEventListener('copy', (e) => {
    let t = '';
    try { t = (e.clipboardData && e.clipboardData.getData('text/plain')) || ''; } catch (_e) {}
    if (!t) {
      const a = document.activeElement;
      try {
        if (a && (a.tagName === 'TEXTAREA' || a.tagName === 'INPUT') &&
            typeof a.selectionStart === 'number' && a.selectionEnd > a.selectionStart) {
          t = String(a.value).slice(a.selectionStart, a.selectionEnd);
        }
      } catch (_e) {}
    }
    if (!t) { try { t = String(window.getSelection() || ''); } catch (_e) {} }
    report(t);
  });
})();
""" % _COPY_BINDING


def _copy_message(params: dict) -> dict | None:
    """The viewer message for a Runtime.bindingCalled event, or None when it
    is not our binding / carries nothing. Never logs the payload."""
    if (params or {}).get("name") != _COPY_BINDING:
        return None
    text = (params or {}).get("payload")
    if not isinstance(text, str) or not text:
        return None
    return {"t": "clipboard", "text": text[:_COPY_MAX]}


_EDITABLE_JS = """
(() => {
  const a = document.activeElement;
  if (!a) return false;
  const tag = (a.tagName || '').toUpperCase();
  if (tag === 'INPUT') {
    const t = (a.getAttribute('type') || 'text').toLowerCase();
    return !['button','submit','checkbox','radio','range','file','image','reset','color'].includes(t);
  }
  if (tag === 'IFRAME') return true;
  return tag === 'TEXTAREA' || a.isContentEditable === true;
})()
""".strip()


def _social_browser():
    """Import the Slack channel ``social_browser`` module (repo lives one dir up)."""
    from neo.domain import social_browser  # noqa: WPS433

    return social_browser


def _devices():
    """Import neo.core.devices — the Phase-G device-identity choke point."""
    from neo.core import devices  # noqa: WPS433

    return devices


def _session_email(source) -> str | None:
    """Signed-in user's email from a Request/WebSocket session dict."""
    try:
        user = source.session.get("user")
    except Exception:  # noqa: BLE001
        return None
    if isinstance(user, dict):
        e = (user.get("email") or "").strip().lower()
        return e or None
    if isinstance(user, str):
        return user.strip().lower() or None
    return None


def _task_device(requester: str | None, task_number: int | None) -> str | None:
    """The device THIS task's session is running on (or last ran on) for
    this requester: a live note first, then a parked one, then any note, then
    the device the task was last run on (persisted). "vps" = the server
    browser. None = this task has never had a session for them."""
    if not task_number:
        return None
    who = (requester or "").strip().lower()
    mine = [v for k, v in list(_PANE_NOTES.items())
            if k[0] == int(task_number) and (v.get("requester") or "") == who]
    rank = lambda v: (bool(v.get("live")), bool(v.get("parked")),  # noqa: E731
                      v.get("live_at") or 0, v.get("updated_at") or 0)
    for v in sorted(mine, key=rank, reverse=True):
        if v.get("device_id"):
            return str(v["device_id"])
        if v.get("runtime") in ("vps", "server", "cloud") and (
                v.get("live") or v.get("parked")):
            # A PARKED server pane is still this task's browser:
            # requiring "live" let an older desktop note win,
            # so Auto sent the pane to a sleeping Mac while the worker's
            # tab sat in the server browser ("Connecting…" for 113s).
            return "vps"
    return None


def _app_pinned_device(platform: str | None) -> str | None:
    """The ``device`` pin on a runtime browser_session org_apps record (written
    by _pin_capture_device), or None. Read-only and best-effort."""
    if not platform:
        return None
    try:
        from neo.domain import org_apps as _oa  # noqa: WPS433
        spec = _oa.get_spec(platform)
        if spec and spec.get("kind") == "browser_session" and spec.get("device"):
            return str(spec["device"])
    except Exception:  # noqa: BLE001 — no pin readable = no pin
        log.debug("app device pin read failed for %s", platform, exc_info=True)
    return None


def _app_owner(platform: str | None) -> str | None:
    """Who OWNS the app record ``platform`` (lowercased), or None."""
    if not platform:
        return None
    try:
        from neo.domain import org_apps as _oa  # noqa: WPS433
        return _oa._owner_of(platform)
    except Exception:  # noqa: BLE001 — unknown owner = not yours
        return None


def _app_pin_for(platform: str | None, requester: str | None) -> str | None:
    """The app record's ``device`` pin, but only for the record's OWNER.

    The pin is written by whoever captured the sign-in, onto a shared record,
    so for anyone else it is somebody else's pick: without this check a
    member's pane could land on another person's laptop."""
    who = (requester or "").strip().lower()
    if not who or (_app_owner(platform) or "") != who:
        return None
    return _app_pinned_device(platform)


_LABEL_SEP = " · "


def _host_part(label: str | None) -> str:
    """``"device-a.local · user"`` -> ``"device-a.local"``."""
    return str(label or "").split(_LABEL_SEP, 1)[0].strip()


def _find_device(want: str | None, devices: list[dict]) -> dict | None:
    """The device ``want`` names: its device_id or label, exactly; else a
    LEGACY bare-hostname label.

    Desktop 0.8.0 changed every device label from
    ``<hostname>`` to ``<hostname> · <os user>``. Labels saved before that
    (connection_runtime rows, the default_runtime baked into a stored
    CONNECT_CARD) then matched nothing: the card's <select> fell back to
    DISPLAYING "Auto" while it still SENT "device-a.local", and /open
    answered 409 "isn't reachable right now" for a Mac that was online.
    A bare hostname still resolves when exactly ONE visible device carries it
    (two OS users on one Mac is ambiguous: no guess)."""
    want = str(want or "").strip()
    if not want:
        return None
    for d in devices:
        if want in (d.get("device_id"), d.get("label")):
            return d
    if _LABEL_SEP in want:
        return None
    legacy = [d for d in devices if _host_part(d.get("label")) == want]
    return legacy[0] if len(legacy) == 1 else None


def _auto_reason(source: str, platform: str | None, avoided: str | None = None) -> str:
    """Plain-language WHY for the card's "Auto: <device> (<why>)" line.
    ``avoided``: on source "stall", the label of the device Auto skipped
    because it isn't drawing frames."""
    if source == "stall":
        return f"{_host_label(avoided)} isn't drawing, so Auto switched"
    site = _platform_name(platform) if platform else "this site"
    return {
        "pane": "this thread's browser is already on it",
        "signin": f"you last signed in to {site} here",
        "app_pin": f"your {site} sign-in lives here",
        "last_pick": "your last pick",
        "freshest": "most recently online",
        "server": "no computer of yours is online",
        # The cloud browser is a place, not somebody's pick: the old label
        # ("your last pick") read as the viewer's own choice even when the
        # choice was made by someone else.
        "vps": "the Neo cloud browser",
        "tab": "this thread's tab is open there",
    }.get(source, source)


def _platform_name(platform: str | None) -> str:
    try:
        from neo.domain import org_apps as _oa  # noqa: WPS433
        spec = _oa.get_spec(platform) if platform else None
        if spec and spec.get("display_name"):
            return str(spec["display_name"])
    except Exception:  # noqa: BLE001 — a name is cosmetic
        log.debug("display name read failed for %s", platform, exc_info=True)
    return str(platform or "this site")


def _host_label(label: str | None) -> str:
    """"device-a.local" out of "device-a.local · user"."""
    return (label or "").split(" · ")[0].strip() or "Your device"


def _drawing(d: dict | None) -> bool:
    """A device that can host a pane AND is drawing frames."""
    return bool(d and d.get("bridge_ready") and not _pfs.stalled(d.get("device_id")))


def _drawing_alternative(requester: str | None, device_id: str | None) -> dict | None:
    """The freshest OTHER visible device that is ready and drawing, as
    ``{"device_id", "label"}`` (the pane's one-tap switch), else None."""
    try:
        alts = [d for d in _devices().visible_devices(requester)
                if d.get("device_id") != device_id and _drawing(d)]
    except Exception:  # noqa: BLE001 — no alternative we can name
        return None
    if not alts:
        return None
    best = max(alts, key=lambda d: float(d.get("last_seen") or 0))
    return {"device_id": best.get("device_id"), "label": best.get("label")}


def _auto_stall_target(requester: str | None, task_number: int | None,
                       platform: str | None) -> tuple[str | None, str | None]:
    """For an "auto" pane open: when Auto would land on a device that isn't
    drawing and another device is (``_device_for`` source "stall"), the
    ``pane_tabs.dev_key`` of the drawing device plus the notice saying so;
    else ``(None, None)``. The open path re-adopts the newest PARKED tab
    before ``_device_for`` runs, so without this a reconnect went straight
    back to the frozen Air's parked tab."""
    why: dict = {}
    notes: list[str] = []
    dev = _device_for(requester, "auto", task_number=task_number, notices=notes,
                      platform=platform, why=why)
    if why.get("source") != "stall" or not dev or not dev.get("device_id"):
        return None, None
    return f"desktop:{dev['device_id']}", (notes[0] if notes else None)


def _device_for(requester: str | None, runtime: str | None = "auto",
                task_number: int | None = None,
                notices: list[str] | None = None,
                platform: str | None = None,
                why: dict | None = None,
                wait_secs: float = 0.0):
    """PHASE G CHOKE POINT × the runtime picker: which device hosts this
    session. Only devices the REQUESTER owns or was granted (device_shares)
    are ever candidates — never another person's box (one member driving a
    browser on another member's Mac). ``runtime`` narrows within that set:
    "vps"/"cloud"/"server" → None (server browser); any other explicit value
    → the visible device with that label or device_id, or None when it isn't
    theirs / isn't online (the caller reports it loudly — it must never fall
    through to someone else's).

    None/"auto" is STICKY (a reload on one device must not land on
    another). In order:
      1. the device this task's session is running on (live/parked pane);
      2. for a sign-in to ``platform``: the device the requester last
         SIGNED IN to it on (devices.signin_device), then the app record's
         ``device`` pin (a global pick made in another task must not send
         a sign-in card to a different device than last time);
      3. the device the requester last chose (per task, then per requester —
         devices.remembered_pick).
    Never "whichever bridge beat last". A preferred device that is offline
    falls through to the next, and the switch is appended to ``notices`` so
    the pane can SAY so. A pin that is not visible to the requester is
    skipped silently (it is somebody else's box; its name is not ours to
    show). With no history at all (first ever session) it takes the one
    online device.

    ``why`` (out-param): on "auto", filled with ``{"source", "label"}`` saying
    which rung picked the device (pane / signin / app_pin / last_pick /
    freshest / server / vps), so the card can say "Auto: <device> (why)".

    ``wait_secs`` applies ONLY to an explicit device (a "Runs on" pick — a
    pin): a QUIET one (devices.pinned_waitable) is polled until it beats or
    the window ends, the same wait open_bridge/app_runner give a pinned run.
    It BLOCKS, so a caller on the event loop passes 0 (the default) or runs
    this in a thread. "auto" never waits and never gets a wait."""
    if runtime in ("vps", "cloud", "server"):
        return None
    if not (requester or "").strip():
        # Multi-user phase 2: an unknown requester gets NO device, never a
        # fallback to the primary user's machines (devices.* maps None to the
        # instance owner): one person's pane must not run on another
        # person's laptop. The caller reports "no device".
        try:
            from neo.core import connections as _c  # noqa: WPS433
            _c.log_principal_failopen("browser_session._device_for", person=requester)
            if not _c.failopen_enabled():
                return None
        except Exception:  # noqa: BLE001 — unknown switch state = refuse
            return None

    def _why(source: str, dev: dict | None) -> None:
        if why is not None:
            why.update(source=source,
                       label=(dev or {}).get("label") or "the Neo cloud browser")

    try:
        dv = _devices()
        if runtime in (None, "", "auto"):
            # (device_id-or-label, is it the requester's OWN record?)
            chain: list[tuple[str | None, bool, str]] = [
                (_task_device(requester, task_number), True, "pane")]
            if platform:
                chain += [(dv.signin_device(requester, platform), True, "signin"),
                          (_app_pin_for(platform, requester), False, "app_pin")]
            chain.append((dv.remembered_pick(requester, task_number), True, "last_pick"))
            seen: set[str] = set()
            chain = [(w, own, src) for w, own, src in chain
                     if w and not (w in seen or seen.add(w))]
            visible = dv.visible_devices(requester)
            # A device that isn't drawing frames (display asleep)
            # is skipped at every rung while ANOTHER ready device draws. With
            # no such alternative Auto stays put and the pane's stall banner
            # explains; an explicit pick (below) is never second-guessed.
            any_drawing = any(_drawing(d) for d in visible)
            stalled_skip: dict | None = None

            def _skip_stalled(d: dict | None) -> bool:
                nonlocal stalled_skip
                if d is None or not d.get("bridge_ready") or _drawing(d) or not any_drawing:
                    return False
                if stalled_skip is None:
                    stalled_skip = d
                return True

            def _fallback() -> dict | None:
                fb = dv.pick_device(requester)
                if _skip_stalled(fb):
                    fb = max((d for d in visible if _drawing(d)),
                             key=lambda d: float(d.get("last_seen") or 0))
                return fb

            def _why_fb(fb: dict | None) -> None:
                if stalled_skip is not None and fb is not None:
                    _why("stall", fb)
                    if why is not None:
                        why["avoided"] = stalled_skip.get("label")
                else:
                    _why("freshest" if fb else "server", fb)

            missed: str | None = None

            def _say(using: str) -> None:
                if notices is None:
                    return
                if stalled_skip is not None:
                    host = _host_label(stalled_skip.get("label"))
                    notices.append(f"{host} isn't drawing any frames (display asleep?), "
                                   f"so Auto switched to {using}.")
                elif missed:
                    notices.append(f"{missed} is offline, using {using}.")

            if not chain:
                fb = _fallback()
                if stalled_skip is not None:
                    _say((fb or {}).get("label") or "another device")
                _why_fb(fb)
                return fb

            for want, own, src in chain:
                if want == "vps":
                    _say("the Neo cloud browser")
                    _why("vps", None)
                    return None
                known = _find_device(want, visible)
                if known is not None and known.get("bridge_ready"):
                    if _skip_stalled(known):
                        continue
                    _say(known.get("label") or "another device")
                    if stalled_skip is not None:
                        _why("stall", known)
                        if why is not None:
                            why["avoided"] = stalled_skip.get("label")
                    else:
                        _why(src, known)
                    return known
                if missed is None and (known is not None or own):
                    missed = (known or {}).get("label") or "Your last device"
            fb = _fallback()
            _say((fb or {}).get("label") or "the Neo cloud browser")
            _why_fb(fb)
            return fb
        # bridge_ready: an explicit pick whose tunnel is down must fail
        # loud (409 upstream), not be handed back as usable.
        d = _find_device(runtime, dv.visible_devices(requester))
        if d is not None and not d.get("bridge_ready") and wait_secs > 0:
            d = dv.wait_for_pinned(requester, d, wait_secs)
        return d if d is not None and d.get("bridge_ready") else None
    except Exception:  # noqa: BLE001 — device layer failure = no device
        log.warning("device pick failed for %s", requester, exc_info=True)
        return None


def _pinned_wait_secs() -> int:
    """devices.PINNED_WAIT_SECS (NEO_PINNED_DEVICE_WAIT_SECS), 0 if unreadable."""
    try:
        return int(_devices().PINNED_WAIT_SECS)
    except Exception:  # noqa: BLE001
        return 0


def _pinned_quiet(requester: str | None, runtime: str | None) -> dict | None:
    """The device an EXPLICIT pick names when it is worth waiting for —
    visible to the requester, carrying a tunnel, quiet — else None. No I/O
    beyond the presence read, so it is safe on the event loop. Never
    resolves anything but the named device."""
    if runtime in (None, "", "auto", "vps", "cloud", "server") or _pinned_wait_secs() <= 0:
        return None
    try:
        dv = _devices()
        d = _find_device(runtime, dv.visible_devices(requester))
        return d if dv.pinned_waitable(d) else None
    except Exception:  # noqa: BLE001 — unknowable = not waitable
        return None


def _record_device_pick(requester: str | None, runtime: str | None,
                        device: dict | None, task_number: int | None) -> None:
    """Write down an EXPLICIT runtime pick, server-side, so a
    reload on any tab or device honours it. A chosen machine becomes this
    task's device AND the requester's default; an explicit "server browser"
    pick sticks for this task only. "auto" records nothing here (the device
    a session actually ran on is recorded per task when it attaches)."""
    try:
        if runtime in ("vps", "cloud", "server"):
            _devices().remember_pick(requester, "vps", task_number, default=False)
        elif runtime not in (None, "", "auto") and device and device.get("device_id"):
            _devices().remember_pick(requester, device["device_id"], task_number)
    except Exception:  # noqa: BLE001 — a lost pick never fails a session
        log.warning("device pick record failed for %s", requester, exc_info=True)


def _pin_capture_device(platform: str, requester: str | None,
                        device: dict | None) -> None:
    """Record WHICH machine a just-captured session lives on, so the next
    automated run is pinned to it instead of devices.pick_device() handing
    back whichever paired box heartbeated most recently (signed in on
    device A, the next run would otherwise land on a signed-out device B,
    because nothing wrote down where the sign-in happened).

    Only applies to a runtime ``browser_session`` org_apps record — ``device``
    is one of its ALLOWED_FIELDS (neo/domain/org_apps.py) and is exactly the
    field app_runner.pinned_device()/device_browser() already read with a
    fail-loud, never-fall-back contract; this just keeps it populated. A
    capture on the VPS server browser (no real device) or a legacy
    hand-coded platform (LinkedIn/X — no org_apps record) is a no-op.
    Best-effort: a pin write must never fail the capture it rides along with.
    """
    if not device or not device.get("device_id"):
        return
    # Per requester, for EVERY platform (org_apps record or not): where
    # "Auto" opens this platform's next sign-in.
    try:
        _devices().remember_signin(requester, platform, device["device_id"])
    except Exception:  # noqa: BLE001
        log.warning("sign-in device record failed for %s (requester=%s)",
                    platform, requester, exc_info=True)
    try:
        from neo.domain import org_apps as _oa  # noqa: WPS433
        spec = _oa.get_spec(platform)
        if spec is None or spec.get("kind") != "browser_session":
            return
        if spec.get("device") == device["device_id"]:
            return  # already pinned here — nothing to write
        _oa.update_app(platform, {"device": device["device_id"]},
                       actor=requester or "")
    except Exception:  # noqa: BLE001
        log.warning("device pin write failed for %s (requester=%s)",
                    platform, requester, exc_info=True)


def _cdp_url_allowed(cdp_url: str, device_id: str | None) -> bool:
    """True when ``cdp_url`` may be stored as a device's CDP endpoint.

    A public host is fine (the quick-tunnel era). Loopback, private,
    link-local and other non-global addresses -- literal, by name, or by what
    the name resolves to -- are refused unless the URL is exactly this
    device's own relay listener (neo/web/cdp_relay.py), which is the one
    internal endpoint the server itself opened for it."""
    from urllib.parse import urlsplit
    url = (cdp_url or "").strip().rstrip("/")
    try:
        from .. import cdp_relay as _relay  # noqa: WPS433
        own = (_relay.url_for(device_id) or "").rstrip("/") if device_id else ""
    except Exception:  # noqa: BLE001
        own = ""
    if own and url == own:
        return True
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").strip().lower().rstrip(".")
        port = parts.port or (443 if parts.scheme in ("https", "wss") else 80)
    except ValueError:
        return False
    # Unresolvable here: nothing to dial. The connect path judges it again.
    return net_reach.host_ok(host, port, allow=())


@router.post("/api/desktop/register")
async def desktop_register(request: Request):
    """The Neo desktop app heartbeats its local Chrome's tunneled CDP URL
    here. Shared-secret authed (ECHO_DESKTOP_SECRET) so only the owner's app can
    register. Body: ``{"cdp_url": "...", "secret": "...", "label": "..."}``.

    ``cdp_url`` is OPTIONAL and its absence is a real, meaningful state. The
    app OMITS it on purpose whenever its tunnel doesn't answer an end-to-end
    probe (desktop/bridge.js `_beatInner`) — advertising a dead URL is worse
    than advertising none. That presence-only beat says "I'm here, my tunnel
    is down", and it carries the reason in ``bridge.lastError``.

    We used to 400 exactly that beat. Two costs, both paid in full on
    The device dropped out of presence entirely, so "Mac is off"
    and "Mac is on with a broken tunnel" looked identical (they need opposite
    fixes); and the app's own diagnosis was discarded 2,000 times over 20
    hours while the user was told to go relaunch something. A beat with no
    cdp_url now records presence WITHOUT one — `devices._online` already
    requires a cdp_url, so the device correctly reads present-but-not-online
    — and logs the bridge's reported error. Only a MALFORMED cdp_url is a
    bad request now."""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "invalid_body"}, status_code=400)
    # Every desktop app beats here for its whole lifetime, and the rest of the
    # beat is state.db WRITES (upsert_device, record_presence, the update
    # command pop). On the event loop each one waited for the write lock
    # with every other request stuck behind it (11s beats).
    from starlette.concurrency import run_in_threadpool
    resp = await run_in_threadpool(_desktop_register_sync, request, body)
    _arm_tab_owner_sweep()  # the ledger is persisted; its tick resumes here
    return resp


def _desktop_register_sync(request: Request, body) -> JSONResponse:
    ident = _auth_device(str((body or {}).get("secret") or ""))
    if ident is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    cdp_url = str((body or {}).get("cdp_url") or "").strip()
    # 0.9.0+ RELAY MODE: the app carries CDP over its own
    # authenticated WebSocket to this server (/ws/desktop/cdp-relay) instead
    # of a trycloudflare quick tunnel, and says so with ``cdp_relay: true``.
    # The endpoint it would have advertised is then OURS: the loopback
    # listener neo/web/cdp_relay.py opened for exactly this device. A device
    # whose relay is not (or no longer) connected publishes no endpoint, the
    # same as a tunnel that failed its probe.
    via_relay = False
    if not cdp_url and (body or {}).get("cdp_relay") is True:
        try:
            from .. import cdp_relay as _relay  # noqa: WPS433
            cdp_url = _relay.url_for(ident.get("device_id")) or ""
            via_relay = bool(cdp_url)
        except Exception:  # noqa: BLE001 — no relay = presence-only beat
            log.warning("cdp relay lookup failed", exc_info=True)
            cdp_url = ""
    # A PRESENCE-ONLY beat (no cdp_url) is valid and load-bearing: the app
    # beats for its whole lifetime once paired, so a Mac whose tunnel died is
    # visible as "app online — bridge off" instead of vanishing.
    if cdp_url and not cdp_url.startswith(("http://", "https://", "ws://", "wss://")):
        log.warning("desktop register: malformed cdp_url from device=%s owner=%s",
                    ident.get("device_id"), ident.get("owner"))
        return JSONResponse({"ok": False, "error": "bad_cdp_url"}, status_code=400)
    # The server dials whatever a device advertises (/json/version,
    # /json/close, the CDP WebSocket), so an endpoint on loopback / a private
    # range is a blind SSRF into this box and its network. The ONLY internal
    # endpoint a device may advertise is its OWN relay listener.
    if cdp_url and not via_relay and not _cdp_url_allowed(cdp_url, ident.get("device_id")):
        log.warning("desktop register: refused internal cdp_url from device=%s owner=%s",
                    ident.get("device_id"), ident.get("owner"))
        return JSONResponse({"ok": False, "error": "cdp_url_not_public"}, status_code=400)
    label = str((body or {}).get("label") or ident.get("label") or "Desktop")
    _bridge = (body or {}).get("bridge")
    _bridge = _bridge if isinstance(_bridge, dict) else {}
    _b_running = _bridge.get("running")
    _b_error = _bridge.get("lastError") or _bridge.get("error")
    # The tunnel's OWN output (desktop/bridge.js keeps the last few lines).
    # 'cloudflared exited before a tunnel URL appeared' names the symptom and
    # withholds the cause; the cause is in these lines. Folding the newest one
    # into the stored error is what makes the device row diagnosable from here
    # instead of from the machine's log window, which may be on a
    # machine nobody is sitting at.
    _b_log = _bridge.get("tunnelLog")
    _b_log = [str(x)[:200] for x in _b_log][-4:] if isinstance(_b_log, list) else []
    if _b_error and _b_log:
        _b_error = f"{_b_error} — {_b_log[-1]}"[:500]
    # Seconds until the device's next tunnel retry (null = nothing pending).
    # "Nothing pending while running with no tunnel" is the stuck state the
    # 0.6.4 heartbeat backstop exists for; logging it proves which case this is.
    _b_retry = _bridge.get("retryInSecs")
    _b_retry = int(_b_retry) if isinstance(_b_retry, (int, float)) else None
    # The desktop app's OTHER half — the iMessage relay (desktop/imessage.js).
    # It pushes texts to /api/desktop/imessage/inbound and has no channel for
    # its own health, so it rides this beat. Previously, it rode nothing:
    # the store sat at zero messages and "relay off", "macOS is denying
    # chat.db" and "nobody texted" were one silence. An absent key means an
    # older build, which is NOT the same as a relay reporting itself stopped.
    _im = (body or {}).get("imessage")
    _im = _im if isinstance(_im, dict) else None
    if _im and _im.get("supported") and not _im.get("running"):
        log.warning(
            "imessage relay NOT RUNNING: %s owner=%s device=%s err=%r",
            label, ident.get("owner"), ident.get("device_id"),
            str(_im.get("lastError") or "")[:300],
        )
    if not cdp_url:
        # The whole point of the presence-only beat: surface WHY it's down.
        log.warning(
            "desktop bridge DOWN: %s owner=%s device=%s running=%s retry_in=%s err=%r tunnel_log=%r",
            label, ident.get("owner"), ident.get("device_id"),
            _b_running, _b_retry, str(_b_error or "")[:300], _b_log,
        )
    # PHASE G: registration is OWNER-BOUND. The token's pairing identity (not
    # the request body) decides whose device this is; the owner never changes
    # on a heartbeat. Presence lands in the per-device bridge map; the legacy
    # single-slot fields (incl. the in-memory _DESKTOP) refresh only for the
    # PRIMARY user's box so pre-Phase-G readers keep meaning "the owner's Chrome".
    try:
        dv = _devices()
        dv.upsert_device(ident["device_id"], label=label,
                         owner_email=ident["owner"])
        dv.record_presence(
            ident["device_id"], cdp_url=(cdp_url or None), label=label,
            owner_email=ident["owner"],
            version=(str(body.get("version")) if body.get("version") else None),
            platform=(str(body.get("platform")) if body.get("platform") else None),
            arch=(str(body.get("arch")) if body.get("arch") else None),
            bridge_running=(None if _b_running is None else bool(_b_running)),
            bridge_error=_b_error,
            update=(body.get("update")
                    if isinstance(body.get("update"), dict) else None),
            imessage=_im,
            # 0.8.2+: the app's setup self-check (macOS permissions, login
            # item, old copies) — what the web app's setup card reads.
            setup=(body.get("setup")
                   if isinstance(body.get("setup"), dict) else None),
            # The desktop app's CDP gate token (0.8.0+). Stored for the
            # server's own connects only; never logged, never listed.
            cdp_token=_beat_token(body),
            net=dv.net_tag(_request_ip(request)),
            # 0.8.8+: the browser self-heal ladder and the last remote
            # command's result (restart_browser & co.).
            recovery=(_bridge.get("recovery")
                      if isinstance(_bridge.get("recovery"), dict) else None),
            command_result=(body.get("command")
                            if isinstance(body.get("command"), dict) else None),
            # 0.9.3+: an open clean sign-in window.
            clean_signin=(_bridge.get("cleanSignin")
                          if isinstance(_bridge.get("cleanSignin"), dict) else None),
            # 0.9.4+: which browser the bridge runs (Neo's own vs Google Chrome).
            browser=(_bridge.get("browser")
                     if isinstance(_bridge.get("browser"), dict) else None),
        )
    except Exception as e:  # noqa: BLE001 — registration itself still stands
        log.warning("could not persist device registration: %s", e)
    primary = _primary_email()
    if (ident.get("owner") or primary) == primary:
        # Clear rather than leave stale (Neo): _desktop_online()
        # only checks for a cdp_url, so a leftover one would keep the legacy
        # social_browser fallback dialling an endpoint that is already gone.
        _DESKTOP["cdp_url"] = cdp_url or None
        _DESKTOP["label"] = label
        _DESKTOP["last_seen"] = time.time()
    if cdp_url:
        log.info("desktop registered: %s owner=%s device=%s (%s%s)",
                 label, ident.get("owner"), ident.get("device_id"),
                 cdp_url.split("//")[-1][:40], " via relay" if via_relay else "")
    # The heartbeat is the ONLY channel from here to a Mac: it beats out, we
    # answer. So an "update now" tap becomes a field on this reply, handed
    # over exactly once (pop_update_command marks it delivered) — the app
    # installs immediately instead of waiting for its own half-hourly tick
    # and the hold that tick respects.
    command = None
    try:
        command = _devices().pop_update_command(ident["device_id"])
    except Exception:  # noqa: BLE001 — a command is additive; never fail a beat
        log.warning("update command lookup failed", exc_info=True)
    payload = {"ok": True, "ttl": _DESKTOP_TTL_SECS,
               "device_id": ident["device_id"],
               "presence_only": not cdp_url,
               # Tells a relay-capable app this server has the relay, and
               # whether ITS relay is the endpoint now being advertised.
               "cdp_relay": {"supported": True, "active": via_relay}}
    try:
        from neo.core import device_control as _dc
        payload["permissions"] = _dc.permissions(ident["device_id"])
    except Exception:  # noqa: BLE001 — additive; never fail a beat
        log.warning("device permissions lookup failed", exc_info=True)
    if command:
        log.info("desktop update commanded: device=%s -> %s force=%s",
                 ident["device_id"], command.get("version"),
                 bool(command.get("force")))
        payload["update_now"] = command
    # Recovery commands (restart_browser / reset_browser_profile /
    # relaunch_app) ride the same reply, handed over once.
    try:
        dcmd = _devices().pop_device_command(ident["device_id"])
    except Exception:  # noqa: BLE001 — additive; never fail a beat
        dcmd = None
        log.warning("device command lookup failed", exc_info=True)
    if dcmd:
        log.info("desktop command delivered: device=%s cmd=%s id=%s",
                 ident["device_id"], dcmd.get("cmd"), dcmd.get("id"))
        payload["command"] = dcmd
    # Item 5: the targets Neo still owns on this device, so the
    # app can reap any tab it opened for Neo that is not on the list.
    payload["neo_targets"] = _desktop_owned_targets(str(ident["device_id"]))
    return JSONResponse(payload)


@router.websocket("/ws/desktop/cdp-relay")
async def desktop_cdp_relay_ws(ws: WebSocket) -> None:
    """The desktop app's reverse CDP relay (0.9.0+). Auth is the
    heartbeat's own: ``Authorization: Bearer <device secret>``; the gate's
    ``X-Neo-Cdp-Token`` rides along. See neo/web/cdp_relay.py."""
    from .. import cdp_relay as _relay  # noqa: WPS433

    def _on_down(ident: dict, url: str) -> None:
        # The relay is gone: every job lease on this device ends (kept tabs
        # keep their TTL). The sweep closes what Neo opened once it can.
        try:
            from neo.core import tab_owners as _to
            if _to.release_device(str(ident["device_id"]), why="relay_down"):
                _arm_tab_owner_sweep()
        except Exception:  # noqa: BLE001
            log.warning("tab-owner release on relay down failed", exc_info=True)
        if _devices().drop_cdp_url(str(ident["device_id"]), url):
            primary = _primary_email()
            if (ident.get("owner") or primary) == primary and \
                    str(_DESKTOP.get("cdp_url") or "").rstrip("/") == url.rstrip("/"):
                _DESKTOP["cdp_url"] = None

    await _relay.serve(ws, _auth_device, on_down=_on_down)


@router.websocket("/ws/homevm/agent")
async def home_vm_agent_ws(ws: WebSocket) -> None:
    """The home VM's realtime agent: one outbound WebSocket from
    vm_agent.py inside the VM. Auth: ``Authorization: Bearer <agent token>``
    minted by HomeVM.install_agent. See neo/domain/home_vm_link.py."""
    from neo.domain import home_vm_link as _hl  # noqa: WPS433
    await _hl.serve(ws)


@router.post("/api/desktop/pair")
async def desktop_pair(request: Request):
    """Mint a per-device bridge token for the signed-in user's desktop app.

    The Electron app calls this with the user's own authenticated session
    cookie right after sign-in — the session IS the authorization, so no
    hand-copied shared secret. The raw token is returned exactly once; only
    its SHA-256 hash is stored server-side.
    """
    import hashlib
    import secrets as pysecrets

    user = request.session.get("user")
    if not user:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    import uuid as pyuuid

    label = str((body or {}).get("label") or "Desktop")[:80]
    token = pysecrets.token_urlsafe(32)
    devices = _load_devices()
    # One entry per label+user: re-pairing the same machine replaces its token.
    email = str(user.get("email") or user) if isinstance(user, (dict, str)) else "?"
    email = (email or "").strip().lower()
    # PHASE G: canonicalize the OWNER via the identity resolver and mint a
    # stable device_id — every later heartbeat binds to this identity.
    try:
        owner = _devices()._canon(email) or email  # noqa: SLF001 — owned module
    except Exception:  # noqa: BLE001
        owner = email
    prior = [d for d in devices if d.get("label") == label and (d.get("owner") or d.get("user")) in (email, owner)]
    device_id = (prior[0].get("device_id") if prior and prior[0].get("device_id")
                 else pyuuid.uuid4().hex)
    devices = [d for d in devices if not (d.get("label") == label and (d.get("owner") or d.get("user")) in (email, owner))]
    devices.append({
        "sha256": hashlib.sha256(token.encode()).hexdigest(),
        "label": label,
        "user": email,
        "owner": owner,
        "device_id": device_id,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    _save_devices(devices)
    try:  # registry row exists from pairing on (presence comes with beats)
        _devices().upsert_device(device_id, label=label, owner_email=owner)
    except Exception:  # noqa: BLE001
        log.warning("device pair: registry upsert failed", exc_info=True)
    log.info("desktop paired: label=%s owner=%s device=%s (devices=%d)",
             label, owner, device_id, len(devices))
    return JSONResponse({"ok": True, "token": token, "label": label,
                         "device_id": device_id})


def _request_ip(request: Request) -> str | None:
    """The caller's public IP behind nginx (X-Real-IP, then the first
    X-Forwarded-For hop, then the socket peer)."""
    ip = (request.headers.get("x-real-ip") or "").strip()
    if not ip:
        ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if not ip and request.client:
        ip = request.client.host or ""
    return ip or None


@router.get("/api/desktop/status")
def desktop_status(request: Request):
    """Is a desktop browser available TO THE REQUESTER? Drives the connect UI
    (on-device via desktop vs. streamed VPS fallback). Session-authed.

    PHASE G: scoped to devices the signed-in user owns or was granted —
    another person's box is invisible here (no label leak, no offer)."""
    if not request.session.get("user"):
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    me = _session_email(request)
    dev = _device_for(me)
    devices = []
    try:
        devices = _devices().visible_devices(me)
    except Exception:  # noqa: BLE001 — presence detail is additive
        log.warning("device list failed for %s", me, exc_info=True)
    # "Is this device on the network this browser is on?" — the setup card's
    # hint for which Mac the user is sitting at. The tag itself never leaves.
    try:
        here = _devices().net_tag(_request_ip(request))
        nets = _devices().device_nets() if here else {}
    except Exception:  # noqa: BLE001
        here, nets = None, {}
    for d in devices:
        net = nets.get(d.get("device_id"))
        d["same_network"] = bool(here and net and net == here)
    return JSONResponse({
        "ok": True,
        # Back-compat scalars (pre-multi-device readers use these).
        "online": bool(dev),
        "label": (dev or {}).get("label"),
        "device_id": (dev or {}).get("device_id"),
        # The web app's "Connected devices" panel and the connect card's
        # "Runs on" picker both read THIS key. Phase G dropped it and rebuilt
        # the management UI on the server-rendered /integrations page only, so
        # both React surfaces silently read undefined -> rendered empty.
        # Owner-scoped via visible_devices, so restoring the key does not
        # restore the leak it was removed to fix.
        "devices": devices,
    })


@router.post("/api/desktop/devices/{label}/update")
async def desktop_update_now(request: Request, label: str):
    """Tell one of MY devices to install the published desktop build now.

    Why a button exists at all when the app self-updates (
    "shouldn't you get the option to update an echo instance if a newer
    version is available? It should be prompted to click"): the self-update
    DEFERS while a window is open or the bridge has pages, and a leaked tab
    defers it forever. An Air sat on 0.5.0 for a day, holding every half
    hour, while 0.5.1 — the build fixing that Air's own bridge bug — was
    published. Nothing said so, because "held" and "up to date" rendered
    identically.

    Owner-scoped exactly like unpair: resolved against the CALLER'S OWN
    devices, so a label collision can never restart someone else's Mac.
    """
    if not request.session.get("user"):
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    me = _session_email(request)
    # ?force=1 (or {"force": true}): relaunch even when already current
    # (0.8.8+ apps; an older app only ever installs a NEWER build).
    force = str(request.query_params.get("force") or "").lower() in ("1", "true", "yes")
    try:
        body = await request.json()
        force = force or bool(isinstance(body, dict) and body.get("force"))
    except Exception:  # noqa: BLE001 — the button posts no body
        pass
    try:
        dv = _devices()
        mine = [d for d in dv.visible_devices(me)
                if d.get("owned") and label in (d.get("label"), d.get("device_id"))]
        if not mine:
            return JSONResponse({"ok": False, "error": "not_your_device"},
                                status_code=404)
        target = mine[0]
        if force:       # a forced one relaunches the app, so it is asked what the command is asked
            refused = _bglue.device_command_gate(
                request, me, target["device_id"], "relaunch_app",
                any(d.get("device_id") == target["device_id"] for d in _PANE_SESSIONS.values()))
            if refused is not None:
                return JSONResponse(refused, status_code=409)
        # Platform-aware: "what is published for THAT box", not "what was
        # published last". A Windows-only release used to make every Mac
        # queueable for a build with no mac asset, and the tap then died
        # silently inside the app.
        latest = dv.latest_app_version(target.get("platform"),
                                       target.get("arch"))
        if not latest:
            return JSONResponse({"ok": False, "error": "no_published_build"},
                                status_code=409)
        # An offline box is queued, not refused: the command waits for its
        # next beat (the only channel to a Mac behind a router), for a day.
        online = bool(target.get("online"))
        req = dv.request_update(
            target["device_id"], requested_by=me, version=latest,
            ttl=(None if online else dv.OFFLINE_UPDATE_REQUEST_TTL_SECS),
            force=force)
        if not req:
            return JSONResponse({"ok": False, "error": "device_not_present"},
                                status_code=409)
    except Exception as e:  # noqa: BLE001
        log.warning("desktop update request failed: %s", e, exc_info=True)
        return JSONResponse({"ok": False, "error": "update_request_failed"},
                            status_code=500)
    log.info("desktop update requested: %s -> %s by %s", label, latest, me)
    # The command rides the NEXT heartbeat (~30s), so the UI says "queued",
    # not "done": the honest state is that the Mac has not been told yet.
    return JSONResponse({"ok": True, "version": latest, "force": force,
                         "device_id": target["device_id"],
                         "when": "next_beat" if online else "next_launch"})


@router.post("/api/desktop/devices/{label}/command")
async def desktop_device_command(request: Request, label: str):
    """Queue a recovery command for one of MY devices.

    Body: {"cmd": "restart_browser" | "reset_browser_profile" | "relaunch_app"
                  | "clean_signin" | "end_clean_signin",
           "args": {"full": true}}   (reset_browser_profile)
           "args": {"url": "https://...", "timeout_mins": 20}   (clean_signin, 0.9.3+)

    Owner-scoped exactly like Update and Unpair: resolved against the
    CALLER'S OWN devices. A turn's X-Neo-Turn-Token signs in as its requester,
    so an agent can recover its requester's own Mac without a human at it
    (`neo device restart-browser <device>`), which is the point: the outage
    this exists for lasted 17 hours because only a person at the Mac could
    end it. The command rides the device's next heartbeat (~30s).
    """
    if not request.session.get("user"):
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    me = _session_email(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    body = body if isinstance(body, dict) else {}
    cmd = str(body.get("cmd") or "").strip()
    args = body.get("args") if isinstance(body.get("args"), dict) else {}
    try:
        dv = _devices()
        if cmd not in dv.DEVICE_COMMANDS:
            return JSONResponse({"ok": False, "error": "unknown_command",
                                 "allowed": list(dv.DEVICE_COMMANDS)},
                                status_code=400)
        mine = [d for d in dv.visible_devices(me)
                if d.get("owned") and label in (d.get("label"), d.get("device_id"))]
        if not mine:
            return JSONResponse({"ok": False, "error": "not_your_device"},
                                status_code=404)
        target = mine[0]
        pane_open = any(d.get("device_id") == target["device_id"]
                        for d in _PANE_SESSIONS.values())
        refused = _bglue.device_command_gate(request, me, target["device_id"], cmd,
                                             pane_open)
        if refused is not None:
            return JSONResponse(refused, status_code=409)
        if not dv.supports_commands(target.get("version"), cmd):
            # Say exactly what WILL work: an older app installs a newer build
            # on Update, and that build brings the command with it.
            return JSONResponse({
                "ok": False, "error": "app_too_old",
                "version": target.get("version"),
                "min_version": dv.command_min_version(cmd),
                "hint": ("this app predates remote recovery; tap Update (or "
                         "POST /update) to install the published build, which "
                         "relaunches it"),
            }, status_code=409)
        online = bool(target.get("online"))
        if cmd == "clean_signin":
            try:
                dv.clean_signin_args(args)
            except ValueError as e:
                return JSONResponse({"ok": False, "error": "bad_args",
                                     "detail": str(e)}, status_code=400)
        req = dv.request_command(
            target["device_id"], cmd, requested_by=me, args=args,
            # A sign-in window is for a person who is at the machine NOW:
            # never let one pop up hours later when an offline Mac wakes.
            ttl=(None if online or cmd in ("clean_signin", "end_clean_signin")
                 else dv.OFFLINE_UPDATE_REQUEST_TTL_SECS))
        if not req:
            return JSONResponse({"ok": False, "error": "device_not_present"},
                                status_code=409)
    except Exception as e:  # noqa: BLE001
        log.warning("desktop command request failed: %s", e, exc_info=True)
        return JSONResponse({"ok": False, "error": "command_request_failed"},
                            status_code=500)
    log.info("desktop command requested: %s cmd=%s args=%s by %s",
             label, cmd, req.get("args"), me)
    return JSONResponse({"ok": True, "cmd": cmd, "id": req["id"],
                         "device_id": target["device_id"],
                         "when": "next_beat" if online else "next_launch"})


@router.delete("/api/desktop/devices/{label}")
def desktop_unpair(request: Request, label: str):
    """Unpair a device by LABEL — the address the web app has always used.

    Phase G moved management to /api/devices/{device_id} and left this route
    deleted, so Settings' Unpair button 404'd. Kept as a thin owner-checked
    alias rather than changing the client: label is what a person sees, and
    resolving it against only the CALLER'S OWN devices means a label collision
    across two people's boxes can never unpair someone else's machine.
    """
    if not request.session.get("user"):
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    me = _session_email(request)
    try:
        dv = _devices()
        mine = [d for d in dv.visible_devices(me)
                if d.get("owned") and label in (d.get("label"), d.get("device_id"))]
        if not mine:
            return JSONResponse({"ok": False, "error": "not_your_device"},
                                status_code=404)
        removed = sum(dv.delete_device(d["device_id"]) for d in mine)
    except Exception as e:  # noqa: BLE001
        log.warning("desktop unpair failed: %s", e, exc_info=True)
        return JSONResponse({"ok": False, "error": "unpair_failed"}, status_code=500)
    log.info("desktop unpaired: %s by %s (rows=%d)", label, me, removed)
    return JSONResponse({"ok": True, "removed": removed})


def _of_app(platform: str) -> dict[str, Any]:
    """For ``save_session_cookies``: which app a sign-in that begins now is for.
    Nothing for a platform Neo ships, which cannot be deleted."""
    from neo.domain import org_apps  # noqa: WPS433
    from neo.domain.social_browser import _STATIC_PLATFORMS  # noqa: WPS433
    if platform == WEB_PLATFORM or platform in _STATIC_PLATFORMS:
        return {}
    return {"app_stamp": org_apps.record_stamp(platform)}


def _sign_in_begins(request: Request, platform: str) -> None:
    """Remember which app this sign-in is for: its save is another request."""
    from neo.domain import org_apps  # noqa: WPS433
    if _of_app(platform):
        began = dict(request.session.get("connect_apps") or {})
        began.pop(platform, None)
        began[platform] = org_apps._stamp_mark(platform)
        # The last ones only: the session is a cookie.
        request.session["connect_apps"] = dict(list(began.items())[-8:])


def _other_app_now(request: Request, platform: str) -> bool:
    """Was the app deleted, or replaced, since this browser began to sign in? Yes also
    when nothing says when it began: it may have been for an earlier app of this name."""
    from neo.domain import org_apps  # noqa: WPS433
    began = (request.session.get("connect_apps") or {}).get(platform)
    return bool(_of_app(platform)) and began != org_apps._stamp_mark(platform)


def _app_changed() -> JSONResponse:
    return JSONResponse({"ok": False, "error": "app_changed",
                         "detail": "This app was deleted or replaced since you began to "
                                   "sign in. Nothing was saved. Start again from its card."},
                        status_code=409)


@router.post("/api/browser-capture/{platform}/begin")
def browser_capture_begin(request: Request, platform: str):
    """The phone app says that a sign-in on the phone starts now."""
    if not request.session.get("user"):
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    if platform not in _social_browser().PLATFORMS:
        return JSONResponse({"ok": False, "error": "unknown_platform"}, status_code=404)
    _sign_in_begins(request, platform)
    return JSONResponse({"ok": True})


@router.post("/api/browser-capture/{platform}")
async def browser_capture(request: Request, platform: str):
    """Receive cookies a NATIVE app harvested from an ON-DEVICE WebView login
    (Model A). The user logged into the site on their own
    phone (their own connection and password manager), where the sign-in
    completes; the app POSTs the session cookies here. We
    persist them with the SAME server-side writer the streamed-browser flow
    uses (values never logged), then immediately validate the session from
    THIS server's IP to detect IP-binding (→ whether Model B is required for
    this connector). Body: ``{"cookies": [{name,value,domain,...}, ...]}``."""
    user = request.session.get("user")
    if not user:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    sb = _social_browser()
    if platform not in sb.PLATFORMS:
        return JSONResponse({"ok": False, "error": "unknown_platform"}, status_code=404)
    of_app = _of_app(platform)
    if _other_app_now(request, platform):
        return _app_changed()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "invalid_body"}, status_code=400)
    cookies = body.get("cookies") if isinstance(body, dict) else None
    if not isinstance(cookies, list) or not cookies:
        return JSONResponse({"ok": False, "error": "no_cookies"}, status_code=400)

    # Persist (keeps only the spec cookies; refuses a half-session). No value
    # is logged by save_session_cookies or here. PHASE B: lands in the
    # signed-in REQUESTER's own vault (primary keeps the legacy flat path).
    try:
        saved = await asyncio.to_thread(
            sb.save_session_cookies, platform, cookies, user=_session_email(request), **of_app)
    except Exception as e:  # noqa: BLE001
        log.warning("browser-capture save failed platform=%s err=%s", platform, type(e).__name__)
        return JSONResponse({"ok": False, "error": "save_failed"}, status_code=500)
    if saved.get("error"):
        return JSONResponse(saved, status_code=409)
    if not saved.get("ok"):
        return JSONResponse(
            {"ok": False, "error": "incomplete_login", "missing": saved.get("missing", [])},
            status_code=422,
        )

    # IP-binding probe (built-in audit): does the harvested session survive
    # replay from this server? Off the event loop — it launches Chromium.
    ip_bound = None
    try:
        result = await asyncio.to_thread(sb.validate_session, platform, user=_session_email(request))
        logged_in = result.get("logged_in")
        # None = probe couldn't decide; leave ip_bound unknown rather than lie.
        ip_bound = (logged_in is False) if logged_in is not None else None
    except Exception as e:  # noqa: BLE001 — never fail the capture on a probe error
        log.info("browser-capture validate skipped platform=%s err=%s", platform, type(e).__name__)

    log.info("browser-capture ok platform=%s saved=%s ip_bound=%s",
             platform, saved.get("saved"), ip_bound)
    return JSONResponse({
        "ok": True,
        "platform": platform,
        "saved": saved.get("saved", []),
        "ip_bound": ip_bound,
    })


@router.get("/browser-session/{platform}")
async def browser_session_page(request: Request, platform: str):
    from ..connect_confirm import server_name
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/", status_code=302)
    sb = _social_browser()
    web_url = ""
    if platform == WEB_PLATFORM:
        # "Open on its own" from the pane (P0b): the SAME live tab
        # in its own window — the socket re-adopts the pane's parked page.
        web_url = _web_start_url(request.query_params.get("url")) or ""
        if not web_url:
            return RedirectResponse("/app/", status_code=302)
        label = urlparse(web_url).hostname or "the web"
    elif platform not in sb.PLATFORMS:
        return RedirectResponse("/app/", status_code=302)
    else:
        label = sb.PLATFORMS[platform]["label"]
        _sign_in_begins(request, platform)
    # Optional ?task=<n>: a successful Save auto-resumes that Neo task (same
    # principle as the secret-card auto-resume) so "saved" isn't a dead end —
    # the user closes the tab and Neo just continues.
    task = request.query_params.get("task") or ""
    task = task if task.isdigit() else ""
    # Optional ?cs=<connect session>: the page forwards it on the websocket so
    # the Connect wizard that opened this window can follow what happens here.
    cs = "".join(ch for ch in (request.query_params.get("cs") or "")
                 if ch.isalnum() or ch in "-_")[:64]
    runtime = "".join(ch for ch in (request.query_params.get("runtime") or "")
                      if ch.isalnum() or ch in "-_ .")[:80]
    return request.app.state.templates.TemplateResponse(
        request,
        "browser_session.html",
        {"platform": platform, "label": label, "task": task,
         "cs": cs, "runtime": runtime, "url": web_url,
         "account": _session_email(request) or "", "server": server_name(request)},
    )


# Human input the pane drops while Neo drives. A tap, a keystroke or a
# field-reveal would fight Neo's clicks; a SCROLL ('wheel') only moves the
# view, so it always goes through — on a phone a swipe is the only way to
# read a page Neo is working on.
_BLOCKED_WHILE_NEO = frozenset({"m", "txt", "key", "reveal"})


def _human_input_blocked(t: object, control: object) -> bool:
    return control == "neo" and t in _BLOCKED_WHILE_NEO


async def _dispatch_input(cdp, msg: dict, vw: int = VIEWPORT_W, vh: int = VIEWPORT_H) -> None:
    """Translate one client input message into a CDP Input.* command.

    ``vw``/``vh`` are the REAL page viewport dims — on a desktop-bridge session
    that's the Mac Chrome window's actual CSS viewport, not the fixed
    phone-shaped constants (which would land every tap in the wrong place)."""
    t = msg.get("t")
    if t == "m":  # mouse: down / up / move
        action = msg.get("a")
        x = float(msg.get("nx", 0)) * vw
        y = float(msg.get("ny", 0)) * vh
        etype = {"down": "mousePressed", "up": "mouseReleased", "move": "mouseMoved"}.get(action)
        if not etype:
            return
        params = {"type": etype, "x": x, "y": y}
        if action in ("down", "up"):
            # "c" = click count (2 = a double tap / double-click), clamped 1..3.
            try:
                count = min(3, max(1, int(msg.get("c") or 1)))
            except (TypeError, ValueError):
                count = 1
            params.update({"button": "left", "clickCount": count, "buttons": 1 if action == "down" else 0})
        await cdp.send("Input.dispatchMouseEvent", params)
    elif t == "wheel":
        x = float(msg.get("nx", 0)) * vw
        y = float(msg.get("ny", 0)) * vh
        await cdp.send("Input.dispatchMouseEvent", {
            "type": "mouseWheel", "x": x, "y": y,
            "deltaX": float(msg.get("dx", 0)), "deltaY": float(msg.get("dy", 0)),
        })
    elif t == "txt":
        text = str(msg.get("v", ""))
        if text:
            await cdp.send("Input.insertText", {"text": text})
    elif t == "key":
        km = _KEYMAP.get(str(msg.get("k", "")))
        if not km:
            return
        vk, key, code = km
        base = {"windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "key": key, "code": code}
        if key == "Enter":
            base["text"] = "\r"
        await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", **base})
        await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", **base})


# VAULT AUTOFILL: the client only ever sees a video frame, never
# the remote DOM, so "which input is the username field" has to be answered
# HERE, server-side — then typed in through the exact same Input.insertText
# path a human's own keystrokes already take (_dispatch_input above), so a
# filled field behaves identically to one the person typed.
#
# Evaluating in the MAIN FRAME only is not enough: Apple's sign-in (like most
# SSO pages) lives in a cross-origin iframe (idmsa.apple.com). So: every
# frame (Playwright reaches OOPIFs), open shadow roots, a strict pass across
# all frames before any loose fallback (so a site search box in the parent
# never beats the real login field in the iframe), and a read-back that falls
# back to the native value setter + input/change events when insertText did
# not land (focus in a cross-origin frame is not always granted).
_FILL_FIND_JS = """
(args) => {
  const KIND = args.kind, STRICT = args.strict;
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none' && Number(cs.opacity) !== 0;
  };
  const all = [];
  const walk = (root) => {
    root.querySelectorAll('input').forEach((el) => all.push(el));
    root.querySelectorAll('*').forEach((el) => { if (el.shadowRoot) walk(el.shadowRoot); });
  };
  walk(document);
  const inputs = all.filter((el) => !el.disabled && !el.readOnly && visible(el));
  const typ = (el) => (el.getAttribute('type') || 'text').toLowerCase();
  const isPass = (el) => typ(el) === 'password';
  const labelText = (el) => {
    let t = '';
    try { (el.labels ? Array.from(el.labels) : []).forEach((l) => { t += ' ' + l.textContent; }); } catch (e) {}
    return t;
  };
  const isUserish = (el) => {
    const t = typ(el);
    if (!['text', 'email', 'tel'].includes(t)) return false;
    if (t === 'email') return true;
    const hay = [
      el.getAttribute('name'), el.getAttribute('id'), el.getAttribute('autocomplete'),
      el.getAttribute('aria-label'), el.placeholder, labelText(el),
    ].join(' ').toLowerCase();
    if (/search|query/.test(hay)) return false;
    return ['user', 'email', 'e-mail', 'login', 'identifier', 'phone', 'account'].some((w) => hay.includes(w));
  };
  let target = null;
  if (KIND === 'password') {
    target = inputs.find(isPass) || null;
  } else {
    const pwIdx = inputs.findIndex(isPass);
    const before = (pwIdx >= 0 ? inputs.slice(0, pwIdx) : inputs).slice().reverse();
    target = before.find(isUserish) || null;
    if (!target && !STRICT) {
      const ae = document.activeElement;
      target = (ae && ae.tagName === 'INPUT' && ['text', 'email', 'tel'].includes(typ(ae))) ? ae
        : (before.find((el) => typ(el) === 'text') || null);
    }
  }
  if (!target) return { found: false, focused: false };
  target.setAttribute('data-neo-vault-fill', KIND);
  target.focus();
  try { target.select(); } catch (e) {}
  // Only report focus when keystrokes would REALLY land here: a cross-origin
  // frame is not always granted focus, and a blind insertText would then go
  // to whatever field the parent page had focused.
  const focused = document.hasFocus() && target.getRootNode().activeElement === target;
  return { found: true, focused: focused };
}
"""

_FILL_CHECK_JS = """
(args) => {
  let el = null;
  const walk = (root) => {
    if (el) return;
    el = root.querySelector('[data-neo-vault-fill="' + args.kind + '"]');
    if (!el) root.querySelectorAll('*').forEach((n) => { if (n.shadowRoot) walk(n.shadowRoot); });
  };
  walk(document);
  if (!el) return false;
  el.removeAttribute('data-neo-vault-fill');
  // data-neo-filled marks WHERE the value landed, so a one-tap sign-in
  // (neo/web/vault_signin.py) can press Enter in that exact field/frame.
  const done = () => { el.setAttribute('data-neo-filled', args.kind); return true; };
  if (el.value === args.text) return done();
  if (args.force) {
    // React/Vue track the value via the prototype setter; assigning
    // el.value directly would be silently reverted on the next render.
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    el.focus();
    setter.call(el, args.text);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return el.value === args.text ? done() : false;
  }
  // Not forced: leave the marker so the forced pass can find it again.
  el.setAttribute('data-neo-vault-fill', args.kind);
  return false;
}
"""


def _ordered_frames(page) -> list:
    """Main frame first, then every child frame (cross-origin OOPIFs
    included — Playwright attaches to them over the same CDP connection)."""
    try:
        main = page.main_frame
        return [main] + [f for f in page.frames if f is not main]
    except Exception:  # noqa: BLE001
        return []


async def _autofill_field(page, cdp, kind: str, text: str) -> bool:
    """Focus the best-guess username/password field on the remote page — in
    whichever frame holds it — and type ``text``. Never submits; the human
    still taps Sign In themselves, same as every other hand-back."""
    if not text or page is None:
        return False
    frames = _ordered_frames(page)
    for strict in (True, False):
        for fr in frames:
            try:
                r = await fr.evaluate(_FILL_FIND_JS, {"kind": kind, "strict": strict})
            except Exception:  # noqa: BLE001 — detached / mid-navigation frame
                continue
            if not (isinstance(r, dict) and r.get("found")):
                continue
            try:
                if cdp is not None and r.get("focused"):
                    await cdp.send("Input.insertText", {"text": text})
                if await fr.evaluate(_FILL_CHECK_JS, {"kind": kind, "text": text, "force": False}):
                    return True
                return bool(await fr.evaluate(
                    _FILL_CHECK_JS, {"kind": kind, "text": text, "force": True}))
            except Exception:  # noqa: BLE001
                return False
    return False


def _beat_token(body: Any) -> str | None:
    """The ``cdp_token`` a heartbeat carries, bounded, or None. Never log it."""
    tok = (body or {}).get("cdp_token") if isinstance(body, dict) else None
    if not isinstance(tok, str):
        return None
    tok = tok.strip()
    return tok[:512] if tok else None


def _cdp_headers(cdp_url: str | None, device_id: str | None = None) -> dict[str, str]:
    """Bearer header for the device gate behind ``cdp_url`` ({} for an older,
    unsealed app). Failure to read the registry means no header, which a
    sealed gate answers with 401: a failed connect, never a leaked one."""
    try:
        return _devices().cdp_headers(cdp_url, device_id)
    except Exception:  # noqa: BLE001
        return {}


async def _desktop_ws_endpoint(cdp_url: str,
                               headers: dict[str, str] | None = None) -> str | None:
    """Resolve the desktop Chrome's browser-level WS endpoint THROUGH the
    tunnel: fetch /json/version, take the advertised webSocketDebuggerUrl's
    PATH, and pin it to the tunnel's host/scheme. Verified live against the
    Mac bridge (wss://<tunnel>/devtools/browser/<id>)"""
    import json as _json
    from urllib.parse import urlparse

    base = str(cdp_url or "").rstrip("/")
    if not base:
        return None

    def _fetch() -> dict:
        import urllib.request
        req = urllib.request.Request(base + "/json/version",
                                     headers=dict(headers or {}))
        with browser_door.device_get(req, timeout=10) as r:
            return _json.load(r)

    import urllib.error
    for last in (False, True):      # a slow line gets a second try, an answer does not
        try:
            info = await asyncio.get_running_loop().run_in_executor(None, _fetch)
            break
        except Exception as e:  # noqa: BLE001: no address, and the caller says so
            if last or isinstance(e, urllib.error.HTTPError):
                return None
    ws = str(info.get("webSocketDebuggerUrl") or "")
    if not ws:
        return None
    b = urlparse(base)
    if not urlparse(ws).path.startswith("/"):
        return None     # joined to the host it would name another one
    scheme = "wss" if b.scheme in ("https", "wss") else "ws"
    return f"{scheme}://{b.netloc}{urlparse(ws).path}"


# ---------------------------------------------------------------------------
# In-chat connect flow: the streamed-window handoff was
# confusing on desktop — sign in happened in the REAL local Chrome, but Save
# lived in a separate CDP-stream window. When the desktop bridge is online,
# the chat card drives this instead: "open" pops the platform's login page in
# the bridge Chrome ON the user's machine; the user signs in there; "save"
# reads the context cookies over the tunnel and persists the session. The
# streamed window remains the fallback for iPad / bridge-offline.
# ---------------------------------------------------------------------------


@router.post("/api/browser-connect/{platform}/open")
async def browser_connect_open(request: Request, platform: str):
    """The card's Connect tap. ALWAYS answers with the streamed window URL —
    the sign-in renders on the device the user is chatting from, backed by
    whichever Chrome the runtime picker chose (the stream's _run_session does
    the actual device connect). PHASE G: a pinned runtime must be a device the
    REQUESTER can see; a pinned-but-offline (or not-theirs) device is a 409 —
    an answer, never a silent fallback to someone else's browser."""
    if not request.session.get("user"):
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    sb = _social_browser()
    if platform not in sb.PLATFORMS:
        return JSONResponse({"ok": False, "error": "unknown_platform"}, status_code=400)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    requester = _session_email(request)
    runtime = str((body or {}).get("runtime") or "auto")
    # Optional task passthrough: a caller that knows its task number gets the
    # direct auto-resume on save; without it the save falls back to the
    # connect-card scan (_notify_connected).
    task = str((body or {}).get("task") or "")
    task_q = f"&task={task}" if task.isdigit() else ""
    task_n = int(task) if task.isdigit() else None
    # ``remembered``: the runtime is the connection's SAVED default, not a
    # pick the user made on this card. A saved device that is offline (or a
    # label no device carries any more) is a preference, not an order: Auto
    # takes over and says so, instead of a 409 on a card that READS "Auto".
    # A deliberate pick of an offline device still 409s.
    remembered = bool((body or {}).get("remembered"))
    notices: list[str] = []
    if runtime not in ("auto", "vps", "cloud", "server"):
        dev = _device_for(requester, runtime)
        if dev is None and not remembered:
            # A deliberate pick that is only QUIET (macOS napped its
            # heartbeat) is not offline: hand it to the stream, whose pane
            # waits for it OFF the event loop (_pinned_quiet). This route
            # never waits — it answers a click.
            quiet = _pinned_quiet(requester, runtime)
            if quiet is not None:
                dev = quiet
                notices.append(
                    f"{quiet.get('label') or runtime} hasn't checked in lately; "
                    f"the browser will wait up to {_pinned_wait_secs()}s for it.")
            else:
                return JSONResponse(
                    {"ok": False, "error": "device_offline", "label": runtime,
                     "waited_secs": 0},
                    status_code=409,
                )
        if dev is not None:
            # The stream gets the CURRENT label (a legacy one is resolved).
            runtime = dev.get("label") or runtime
        else:
            notices.append(f"{runtime} isn't reachable, so Auto is choosing.")
            runtime = "auto"
    out: dict = {"ok": True, "mode": "stream",
                 "url": f"/browser-session/{platform}?runtime={quote(runtime)}{task_q}"}
    if runtime == "auto":
        # Resolve Auto NOW with the same chain the stream will use, so the
        # card can say where it is going and why — never a silent pick.
        why: dict = {}
        _device_for(requester, "auto", task_number=task_n, notices=notices,
                    platform=platform, why=why)
        out["auto"] = {"label": why.get("label") or "the Neo cloud browser",
                       "source": why.get("source") or "server",
                       "why": _auto_reason(why.get("source") or "server", platform,
                                           avoided=why.get("avoided"))}
    if notices:
        out["notices"] = notices
    _sign_in_begins(request, platform)
    return JSONResponse(out)


@router.post("/api/browser-connect/{platform}/save")
async def browser_connect_save(request: Request, platform: str):
    if not request.session.get("user"):
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    sb = _social_browser()
    if platform not in sb.PLATFORMS:
        return JSONResponse({"ok": False, "error": "unknown_platform"}, status_code=400)
    requester = _session_email(request)
    of_app = _of_app(platform)
    if _other_app_now(request, platform):
        return _app_changed()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — an empty body is the normal first save
        body = {}
    force = bool((body or {}).get("force"))
    dev = _device_for(requester)
    if not dev:
        return JSONResponse(
            {"ok": False, "error": "no_device_available",
             "detail": "No desktop device available to you — register your "
                       "own with the Neo desktop app, or ask the owner to "
                       "share theirs in Settings."},
            status_code=409,
        )
    try:
        from playwright.async_api import async_playwright  # noqa: WPS433
        pw = await async_playwright().start()
        try:
            hdrs = _cdp_headers(dev["cdp_url"], dev.get("device_id"))
            ws_url = await _desktop_ws_endpoint(dev["cdp_url"], hdrs)
            browser = await pw.chromium.connect_over_cdp(
                browser_door.device_ws(ws_url), timeout=15000, headers=hdrs or None
            )
            context = browser.contexts[0] if browser.contexts else None
            # storage_state(), not cookies(): some sites (Relay included)
            # keep their real auth state in localStorage, which cookies()
            # alone drops (bug 4).
            state = await context.storage_state() if context else {}
            cookies = state.get("cookies") or []
            origins = state.get("origins") or []
            # PHASE B×G interplay: the captured session lands in the
            # REQUESTER's own credential vault even when the DEVICE is a
            # teammate's shared box — a member's sign-in on a shared machine
            # stays THEIR credential on someone else's (explicitly shared) hardware.
            # On a forced save the hint is already overruled, so skip the
            # probe: it costs a 20s navigation to answer a question nobody
            # is going to act on.
            hint = None if force else await _logged_in_hint(context, platform, sb)
            result = await asyncio.to_thread(
                sb.save_session_cookies,
                platform, cookies, user=requester, logged_in_hint=hint,
                force=force, origins=origins, **of_app)
            if result.get("ok") and context:
                # Tidy up: close the login tab(s) we opened for this platform.
                # The bridge profile is dedicated, so domain-matched tabs are
                # this flow's own.
                dom = sb.PLATFORMS[platform]["login_url"].split("/")[2].removeprefix("www.")
                for p in list(context.pages):
                    if dom in (p.url or ""):
                        try:
                            await p.close()
                        except Exception:  # noqa: BLE001
                            pass
            await browser.close()
        finally:
            await pw.stop()
        if result.get("ok"):
            # The saved confirmation IS the trigger: resume the asking task(s)
            # now, not when the user thinks to type "connected, continue".
            await asyncio.to_thread(
                _notify_connected, request.app, platform, sb, requester)
        # Values never in the response — names/booleans only (save guarantees it).
        return JSONResponse({**result, "mode": "desktop"})
    except Exception as e:  # noqa: BLE001
        log.warning("browser-connect save failed: %s", e)
        return JSONResponse({"ok": False, "error": "save_failed"}, status_code=500)


def _signed_in_body(platform_label: str) -> str:
    """What the requester's "I'm signed in" tap says in the thread. It is
    THEIR message (they tapped it), so it is written in their first person."""
    return (f"I'm signed in to {platform_label} now (saved from the browser "
            f"pane). Continue where you left off; don't ask me to sign in "
            f"again.")


def _auto_resume_task(app, platform_label: str, task_number: int,
                      author: str | None = None) -> bool:
    """After a successful Save, poke the originating Neo task so it continues
    on its own — the streamed-login version of the secret-card auto-resume
    ('after I click save and close it should auto proceed').

    The post is Neo's own wake (author 'reminder') FOR ``author`` (the
    requester who tapped "I'm signed in"), carried as the row's principal:
    not the task owner, who on a shared task never said it, and not a
    human-authored row either, since nobody typed this text. Returns whether the message landed, so the pane can say so instead
    of leaving the human guessing (the tap "did nothing")."""
    try:
        from .tasks import MACHINE_AUTHOR, _run_composer_message  # noqa: WPS433
        store = app.state.store
        base = store._base if hasattr(store, "_base") else store
        task = base.get_task(task_number)
        if not task:
            log.warning("browser-session auto-resume: task %s not found", task_number)
            return False
        _run_composer_message(
            app=app, store=store, task=task,
            body=_signed_in_body(platform_label),
            origin="reminder", author=MACHINE_AUTHOR,
            principal=((author or "").strip().lower() or None),
        )
        log.info("browser-session auto-resumed task %s after %s save",
                 task_number, platform_label)
        return True
    except Exception:  # noqa: BLE001
        log.warning("browser-session auto-resume failed task=%s", task_number, exc_info=True)
        return False


async def _capture_save(context, platform: str, sb, requester: str | None,
                        force: bool, of_app: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read the live context's session and write it to the requester's vault.

    Never raises: a capture that blows up (the device's Chrome went away
    mid-save, a CDP timeout) comes back as ``{"ok": False, "msg": ...}`` so
    the pane can SHOW it. An exception here used to kill the
    input loop and the human saw nothing at all."""
    try:
        # storage_state(), not cookies(): some sites (Relay included) keep
        # their real auth state in localStorage, which cookies() alone drops
        # (bug 4).
        state = await context.storage_state()
        cookies = state.get("cookies") or []
        origins = state.get("origins") or []
        # PHASE B×G: the credential lands in the REQUESTER's own vault even
        # on a shared device (the device stays the owner's; the session is
        # the requester's).
        hint = None if force else await _logged_in_hint(context, platform, sb)
        return await asyncio.to_thread(
            sb.save_session_cookies,
            platform, cookies, user=requester, logged_in_hint=hint,
            force=force, origins=origins, **(of_app or {}))
    except Exception as e:  # noqa: BLE001
        log.warning("browser-session save failed platform=%s", platform, exc_info=True)
        return {"ok": False, "error": "capture_failed",
                "msg": (f"Couldn't read the session from the browser "
                        f"({type(e).__name__}). Leave the page open and tap "
                        f"I'm signed in again.")}


def _integration_slug_for(platform: str) -> str:
    """Platform key → the integration slug its connect card carries
    (facebook → facebook_browser). Registry rows pin the mapping via
    start_route; runtime app records already use the platform key as slug."""
    try:
        from neo.core.integrations_registry import REGISTRY  # noqa: WPS433
        for integ in REGISTRY:
            if integ.start_route == f"/browser-session/{platform}":
                return integ.slug
    except Exception:  # noqa: BLE001
        pass
    return platform


def _notify_connected(app, platform: str, sb, account: str | None) -> None:
    """A session save succeeded with NO task number in hand (the card's Save
    button and the streamed window both arrive without one today). Fall back
    to the connect-card scan: ping every task whose recent connect card asked
    for this integration, so "saved" auto-continues the work instead of
    dead-ending (the saved confirmation must be what
    triggers Neo to continue)."""
    try:
        from .tasks import notify_connection_restored  # noqa: WPS433
        label = sb.PLATFORMS.get(platform, {}).get("label") or platform
        notify_connection_restored(
            app, slug=_integration_slug_for(platform),
            display_name=label, account=account,
        )
    except Exception:  # noqa: BLE001
        log.warning("browser-session connect-notify failed platform=%s",
                    platform, exc_info=True)


async def _run_session(
    ws: WebSocket, platform: str, sb,
    task_number: int | None = None, requester: str | None = None,
    runtime: str = "auto", connect_sid: str | None = None,
    gate_stack: "contextlib.AsyncExitStack | None" = None,
    start_url: str | None = None,
    want_tab: str | None = None,
    pin_dev: str | None = None,
    new_tab: bool = False,
) -> None:
    """Launch the browser, stream frames, forward input, capture on save.

    ``new_tab``: the human clicked a link in the thread. It opens
    in a NEW task tab of the same browser (cookies, sign-ins kept) and never
    re-adopts -- so never navigates -- an existing tab, above all one the
    agent or a job is driving. Ignored when ``want_tab`` names a tab.

    ``pin_dev`` (a ``pane_tabs.dev_key``): re-adopt THAT device's parked slot
    (a headless re-adopt for a turn's ``device=``), never another device's.

    ``want_tab``: the CDP target id of a tab this thread owns to bind to
    (a switch, a step aimed at a tab). Absent, the thread's current tab for
    this surface; absent that, a NEW task tab. Never a guessed tab.

    ``connect_sid`` ties this stream to a connect-wizard session: every beat
    this function already passes through (launching, handing back to the
    human, verifying, captured) is reported to ``neo.web.connect_session`` so
    the wizard can render it. Absent, the function behaves exactly as before —
    the state reporting is additive, never load-bearing.
    """
    web = platform == WEB_PLATFORM
    of_app = _of_app(platform)      # before the person signs in, which takes minutes
    info = _platform_info(sb, platform, start_url)
    login_url = info["login_url"]
    label = info.get("label") or platform
    try:
        from playwright.async_api import async_playwright  # noqa: WPS433
    except ImportError:
        # Releases before this change shipped without Playwright. Say so,
        # and tell the window to stop: no reconnect can fix a missing library.
        log.error("browser-session: playwright is not installed")
        await ws.send_text(json.dumps({
            "t": "error", "retry": False,
            "msg": "This Neo is missing its browser component. Install the "
                   "latest update from Settings > Updates, then try again.",
        }))
        return
    frame_q: asyncio.Queue = asyncio.Queue(maxsize=4)

    async def _state(state: str, *, reason: str | None = None,
                     message: str | None = None, **extra: Any) -> None:
        """Say what just happened — to this socket, and to the wizard."""
        try:
            await ws.send_text(json.dumps({
                "t": "state", "state": state, "reason": reason,
                "message": message,
            }))
        except Exception:  # noqa: BLE001 — the socket may already be gone
            pass
        if not connect_sid:
            return
        try:
            from .. import connect_session  # noqa: WPS433
            connect_session.note(connect_sid, state, reason=reason,
                                 message=message, **extra)
        except Exception:  # noqa: BLE001 — reporting must never break a sign-in
            log.warning("connect-session note failed sid=%s state=%s",
                        connect_sid, state, exc_info=True)

    pw = browser = context = page = None
    popups: list[Any] = []  # SSO popups we followed — closed in cleanup
    # Every page this session knows BY ITS OWN target id (the shown tab, its
    # siblings, each popup). A tab's url/title are read off the page of THAT
    # id, never off whatever page the stream happens to show (a
    # followed popup's URL and title were written under its opener's id).
    tid_pages: dict[str, Any] = {}
    popup_tids: list[str] = []  # thread tabs registered for popups (cleanup)
    used_desktop = False
    adopted = None
    captured = {"ok": False}  # cleanup closes the login tab ONLY once saved
    holder: dict[str, Any] = {}
    pane_key = _pane_key(task_number, requester, platform)
    resumed: dict[str, Any] | None = None
    desk_resume: dict[str, Any] | None = None  # a parked BRIDGE tab
    carry_url: str | None = None  # the page to reopen on a newly PICKED device
    target_dev: str | None = None  # the device slot this socket asked for (None = auto)
    stall_notice: str | None = None  # Auto moved off a device that isn't drawing
    bound_rec: dict[str, Any] | None = None    # the thread's tab this binds to
    tab_gone: str | None = None                # the tab asked for no longer exists
    headless = bool(getattr(ws, "headless", False))  # no human surface
    live_rec: dict[str, Any] | None = None
    fresh_tab = bool(new_tab and want_tab is None)
    try:
        await _state("launching", message=f"Opening {label}…")
        if pane_key is not None:
            # Same pane, second socket (iOS resume before the server noticed
            # the old one died, or open-on-its-own after open-on-the-side):
            # the old session parks first, then this one re-adopts its tab.
            # The old session is about to park: first record the page it is
            # on, so a device pick carries THAT page, not the last one the
            # async recorder got to.
            await _flush_tab_urls(int(task_number or 0), requester or "")
            await _displace_live_pane(pane_key, ws)
            live_rec = {"ws": ws, "done": asyncio.Event(), "explicit": False}
            _LIVE_PANES[pane_key] = live_rec
            if not getattr(ws, "headless", False):
                # A person opened this pane: a pilot's "needs you" before
                # this moment has been seen (the header badge).
                _HUMAN_SEEN[(int(task_number), requester)] = time.time()
            want_rec = _tabs.get(task_number, requester, want_tab) if want_tab else None
            # The device this socket is FOR: its own parked slot
            # is re-adopted, and only its own. Another device's parked tab
            # stays parked, untouched, for when the pane switches back.
            target_dev = _target_dev(requester, runtime, want_rec, pin_dev)
            if target_dev is None and not headless and runtime in (None, "", "auto"):
                # Auto re-adopts the newest parked tab, whatever device it is
                # on: never the one that isn't drawing while another device
                # draws. Its parked tab stays parked for later.
                target_dev, stall_notice = _auto_stall_target(
                    requester, task_number, platform)
            resumed = await _unpark(pane_key, dev=target_dev)
            if resumed is not None and resumed.get("desktop"):
                desk_resume, resumed = resumed, None
        # INSTANT OPEN: the tab this surface is about to show already has a
        # last frame — paint it now, before Chrome is even reached; the live
        # stream replaces it the moment it attaches.
        if task_number and requester:
            if want_tab:
                bound_rec = _tabs.get(task_number, requester, want_tab)
            elif target_dev is not None or resumed is not None or desk_resume is not None:
                # That device's OWN current tab, never the thread's tab on
                # another computer. Auto re-adopting a parked
                # pane is on THAT pane's device.
                on_dev = target_dev or _tabs.dev_key(resumed or desk_resume)
                bound_rec = _tabs.current_on(task_number, requester, on_dev, platform)
                if (bound_rec is None and target_dev is not None
                        and resumed is None and desk_resume is None):
                    # A device with no session in this thread yet: open the
                    # page the thread was last on (the URL only — the new
                    # tab gets its own history from here on).
                    other = _tabs.current(task_number, requester, platform)
                    carry_url = (other or {}).get("url") or None
            else:
                bound_rec = _tabs.current(task_number, requester, platform)
            first = want_tab or (resumed or desk_resume or {}).get("tab_id") \
                or (desk_resume or {}).get("target_id") or (bound_rec or {}).get("id")
            cached = _LAST_FRAME.get((int(task_number), first or ""))
            # A frame from the thread's tab on ANOTHER computer is a lie when
            # the picker named a different one (device A's last screen
            # under "Running on device B").
            if (cached and not want_tab and resumed is None and desk_resume is None
                    and _preview_other_device(bound_rec, runtime)):
                cached = None
            if cached and not headless and not fresh_tab:
                try:
                    await ws.send_text(json.dumps({"t": "frame", "data": cached,
                                                   "cached": True, "tab": first}))
                except Exception:  # noqa: BLE001
                    pass
        if resumed is not None:
            pw, browser, context = resumed["pw"], resumed["browser"], resumed["context"]
            if gate_stack is not None and not await _take_gate_late(
                    ws, gate_stack, requester, platform):
                # Put it back: the parked tab is worth more than this socket.
                await _park_pane(pane_key, resumed)
                resumed = None
                pw = browser = context = None
                await _state("failed", reason="browser_busy",
                             message="The server browser is busy.")
                return
        else:
            pw = await async_playwright().start()
        # Prefer the owner's DESKTOP Chrome (their connection, signed-in profile)
        # over VPS-launched headless Chromium — some
        # sites keep asking for a CAPTCHA on the server's address. Connect over the tunneled CDP
        # the desktop app registered; fall back to a local launch if it's
        # offline or the connect fails. `runtime` (from the card's picker)
        # pins a specific device, or "vps" forces the server browser.
        # PHASE G × runtime picker: only a device the REQUESTER owns/was
        # granted may host the session (never another person's box — the
        # forgery class); the picker narrows within that set.
        device_notices: list[str] = []
        tab_dev = ((bound_rec or {}).get("device_id")
                   if runtime in (None, "", "auto") and (bound_rec or {}).get("runtime") == "desktop"
                   else None)
        # ONE BROWSER: Auto follows the thread's
        # tab to whichever browser it lives in — the SERVER included. Only a
        # desktop tab used to count, so a worker's server-browser tab was
        # ignored and Auto picked a Mac: the pane showed a different browser
        # (or hung connecting to one) while the job drove the server tab.
        tab_srv = (runtime in (None, "", "auto") and desk_resume is None
                   and _tabs.dev_key(bound_rec) == "server")
        auto_why: dict = {}
        device = None if (resumed is not None or tab_srv) else _device_for(
            requester, (desk_resume or {}).get("device_id") or tab_dev or runtime,
            task_number=task_number, notices=device_notices, platform=platform,
            why=auto_why)
        if tab_srv and resumed is None:
            auto_why = {"source": "tab", "label": "the Neo cloud browser"}
        explicit = resumed is None and runtime not in (None, "", "auto", "vps", "cloud", "server")
        waited_secs = 0.0
        if (explicit and device is None and desk_resume is None and not tab_dev
                and _pinned_quiet(requester, runtime) is not None):
            # The user PINNED this machine and it is only quiet: wait for it
            # (in a thread — this is the event loop), never switch boxes.
            wait = _pinned_wait_secs()
            await ws.send_text(json.dumps({"t": "notice", "msg": (
                f"{runtime} hasn't checked in lately — waiting up to {wait}s "
                "for it.")}))
            t0 = time.monotonic()
            device = await asyncio.to_thread(
                _device_for, requester, runtime, wait_secs=wait)
            waited_secs = time.monotonic() - t0
        if resumed is None and not headless:
            # A person's pick only: Neo opening a device for a step never
            # rewrites what "Runs on" remembers for them.
            _record_device_pick(requester, runtime, device, task_number)
        if stall_notice and stall_notice not in device_notices:
            device_notices.insert(0, stall_notice)
        if auto_why and not device_notices:
            # Auto never picks silently: say where and why.
            device_notices.append(
                f"Auto: {auto_why.get('label')} "
                f"({_auto_reason(auto_why.get('source') or 'server', platform, avoided=auto_why.get('avoided'))}).")
        for msg in device_notices:
            # Never a silent switch: the remembered device is offline.
            await ws.send_text(json.dumps({"t": "notice", "msg": msg}))
        if explicit and device is None:
            w = int(round(waited_secs))
            waited_txt = (f" (waited {w}s for it to check in)" if w > 0
                          else " (did not wait)")
            await ws.send_text(json.dumps({
                "t": "error",
                "msg": f"{runtime} isn't reachable right now{waited_txt} — make "
                       "sure the Neo app is running on it, or pick another runtime.",
            }))
            _note_unreachable(ws, requester, runtime)
            await _state("failed", reason="runtime_unreachable",
                         message=f"{runtime} isn't reachable right now{waited_txt}.")
            return
        if device is not None:
            try:
                # connect_over_cdp(http_url) follows Chrome's advertised
                # webSocketDebuggerUrl — which says ws://localhost:9222/…, so
                # the server dialed its OWN localhost (ECONNREFUSED ::1:9222)
                # and every session silently fell back to the VPS
                # browser. Resolve the ws path ourselves and graft the TUNNEL
                # host onto it.
                hdrs = _cdp_headers(device["cdp_url"], device.get("device_id"))
                ws_url = await _desktop_ws_endpoint(device["cdp_url"], hdrs)
                browser = await pw.chromium.connect_over_cdp(
                    browser_door.device_ws(ws_url), timeout=15000,
                    headers=hdrs or None,
                )
                # Reuse the desktop's EXISTING context so his logins/cookies
                # are already present (a fresh context would be signed out).
                context = browser.contexts[0] if browser.contexts else await browser.new_context()
                used_desktop = True
                _note_reachable(requester, device.get("device_id"))
                _note_cdp(device, True)
                if _is_relay_url(device.get("cdp_url")):
                    # RC-3: the relay socket is
                    # replaced about every 15 min, which kills this browser
                    # under us. End the session the moment it drops, so it
                    # parks the bridge tab and the next step reconnects,
                    # instead of a cached dead context answering 500.
                    _watch_disconnect(browser, ws, task_number, device.get("device_id"))
                log.info("browser-session using DESKTOP chrome for %s", platform)
            except Exception as e:  # noqa: BLE001 — fall back to VPS launch
                _note_cdp(device, False, e)
                if explicit:
                    # The user pinned this device — failing loudly beats
                    # silently handing them the server's browser.
                    log.warning("desktop CDP connect failed for pinned %s: %s",
                                runtime, e)
                    _note_unreachable(ws, requester, device.get("device_id") or runtime)
                    await ws.send_text(json.dumps({
                        "t": "error",
                        "msg": f"Couldn't reach Chrome on {runtime} — restart "
                               "the Neo app there, or pick another runtime.",
                    }))
                    await _state("failed", reason="runtime_unreachable",
                                 message=f"Couldn't reach Chrome on {runtime}.")
                    return
                log.warning("desktop CDP connect failed (%s); falling back to VPS", e)
                browser = context = None
        if desk_resume is not None and headless and not used_desktop:
            # Neo re-adopting a bridge tab whose Chrome is unreachable: never
            # swap in a server browser behind the human's back. Re-park it.
            desk_resume["keep_parked_at"] = desk_resume.get("parked_at")
            _note_unreachable(ws, requester, desk_resume.get("device_id")
                              or (device or {}).get("device_id"))
            await _park_pane(pane_key, desk_resume)
            desk_resume = None
            await _state("failed", reason="runtime_unreachable",
                         message="The computer this tab is on isn't reachable.")
            return
        if browser is None:
            # This session told the gate it needed no server browser, and is
            # now about to launch one. Settle up before spawning Chromium.
            if gate_stack is not None and not await _take_gate_late(
                    ws, gate_stack, requester, platform):
                await _state("failed", reason="browser_busy",
                             message="The server browser is busy.")
                return
            # The fallback is the server's own headless browser, so a record
            # that declares `stealth` gets the desktop-Chrome values HERE too:
            # a person is using this page. The desktop path above is skipped on
            # purpose: it is a person's own Chrome and already reports its true
            # values.
            stealth = None
            try:  # noqa: WPS229 — an override is never worth a failed session
                from neo.domain import browser_stealth  # noqa: WPS433
                if browser_stealth.wanted(None if web else sb.PLATFORMS.get(platform)):
                    stealth = browser_stealth
            except Exception:  # noqa: BLE001
                log.warning("stealth lookup failed for %s", platform, exc_info=True)
            try:
                browser = await pw.chromium.launch(**browser_door.launch(
                    _pane_may_dial, headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage",
                          *(list(stealth.LAUNCH_ARGS) if stealth else [])]))
            except Exception as e:  # noqa: BLE001
                # No computer of the requester's was reachable AND this server
                # has no Chromium (a Neo release ships the library, not the
                # browser). Retrying can't fix either; say what will.
                log.warning("browser-session: server browser launch failed: %s", e)
                computer = _computer_word(ws.headers.get("user-agent", ""))
                await ws.send_text(json.dumps({
                    "t": "error", "retry": False,
                    "msg": "No computer of yours is connected, so there's no "
                           "browser to open this in. Open the Neo app on your "
                           f"{computer}, wait for Bridge ready, then try again.",
                }))
                await _state("failed", reason="no_browser",
                             message="No browser available.")
                return
            ctx_kw: dict[str, Any] = {
                "viewport": {"width": VIEWPORT_W, "height": VIEWPORT_H},
                "locale": "en-US",
            }
            if stealth:
                ctx_kw["user_agent"] = stealth.user_agent(browser.version)
            # A service worker's own fetches bypass context.route, so the
            # server browser runs without them.
            ctx_kw["service_workers"] = "block"
            context = await browser.new_context(**ctx_kw)
            await _arm_egress_guard(context, door=True)
            if stealth:
                await stealth.apply_async(context, version=browser.version)
                log.info("browser-session %s: stealth armed on the VPS browser",
                         platform)
        # RESUME: on the user's OWN Chrome, re-attach to the tab
        # this flow already opened for the site if it's still there. The
        # sign-in state lives in that tab and in Chrome's profile — not in
        # this process — so a reconnect after a restart/disconnect can pick
        # the human up mid-2FA instead of sending them back to the start.
        #
        # TASK-OWNED TABS: bind by CDP target id to a tab THIS
        # thread owns, and nothing else. The old fallbacks — the newest tab on
        # the same registrable domain, a tab whose URL equals the link — are
        # gone: on the human's real Chrome they picked THEIR tabs or a
        # sibling the thread never meant (bugs/browser-card-opens-wrong-tab).
        runtime_now = "desktop" if used_desktop else "server"
        dev_now = (device or {}).get("device_id") if used_desktop else None
        dev_label = (device or {}).get("label") if used_desktop else None
        if (want_tab is None and bound_rec is not None
                and (bound_rec.get("runtime") not in (None, runtime_now)
                     or (used_desktop and bound_rec.get("device_id") not in (None, dev_now)))):
            if carry_url is None and _pick_elsewhere(requester, runtime, bound_rec):
                carry_url = bound_rec.get("url") or None
            bound_rec = None  # the thread's tab lives on another browser
        if task_number and not headless:
            # The pane is on THIS browser from now on — say so before the
            # page loads (Teams took a minute), not at "ready".
            _note_pane(task_number, requester, platform, runtime=runtime_now,
                       device=dev_label, device_id=dev_now, connecting=True,
                       **({"url": carry_url} if carry_url else {}))
        async def _say_gone(tid: str) -> None:
            gone_rec = _forget_tab(task_number or 0, tid, "gone")
            log.info("browser-pane: thread tab gone task=%s; opening a new one",
                     task_number)
            await ws.send_text(json.dumps({
                "t": "notice", "tab_gone": tid,
                "msg": "The tab this thread was using is gone (closed in "
                       "Chrome or the browser restarted), so this opens a "
                       "new one for it."
                       + (f" It was on {(gone_rec or {}).get('url')}."
                          if (gone_rec or {}).get("url") else "")}))

        if fresh_tab:
            # A clicked link must not open over the agent's signed-in tab.
            # The browser is reused --
            # its pw/context were taken from the parked pane above -- but
            # every existing tab (parked, bound, a worker's) stays exactly
            # where it is: the link gets a NEW tab, which _bind_tab below
            # makes the thread's current one.
            resumed = desk_resume = bound_rec = None
            carry_url = None
        bind = want_tab or (bound_rec or {}).get("id")
        if bind and not (resumed is not None and (resumed.get("tab_id") == bind)) \
                and not (desk_resume is not None and desk_resume.get("target_id") == bind):
            adopted = await _page_by_target(context, bind)
            if adopted is None:
                tab_gone = bind
                await _say_gone(bind)
        if adopted is None and tab_gone is None and resumed is not None:
            # The parked page itself: same URL, same typed form, same cookies.
            adopted = resumed["page"]
        elif adopted is None and tab_gone is None and desk_resume is not None and used_desktop:
            # The parked bridge tab, by its target id: the page Neo (or the
            # human) left it on, not whichever tab still shows the start URL.
            # Gone (the human closed it in Chrome): SAY so, then a new tab —
            # never a same-site sibling.
            want_t = desk_resume.get("target_id")
            adopted = await _page_by_target(context, want_t)
            if adopted is None and want_t:
                tab_gone = want_t
                await _say_gone(want_t)
        if adopted is None and bound_rec is not None and tab_gone is None:
            bound_rec = None
        page = adopted or await _new_task_tab(context, browser, used_desktop)

        def _frame_handler(sess):
            def _on_frame(params: dict) -> None:
                # Fired on the event loop; drop frames if the client is behind
                # rather than growing an unbounded backlog. Frames carry their
                # OWN cdp session so the ack goes to the page that sent them
                # (there's a new session per followed popup).
                holder["frames"] = int(holder.get("frames") or 0) + 1
                if dev_now:
                    _pfs.clear(dev_now)  # it draws again
                try:
                    frame_q.put_nowait((sess, params))
                except asyncio.QueueFull:
                    pass
            return _on_frame

        async def _measure(p, c) -> tuple[int, int]:
            mvw, mvh = VIEWPORT_W, VIEWPORT_H
            if used_desktop:
                # Real headed Chrome on the Mac: the window is whatever size
                # it is — measure the ACTUAL CSS viewport and use it for the
                # canvas, the screencast bounds, and the input mapping, or
                # every remote tap lands in the wrong place.
                #
                # No bring_to_front() here any more: it raised and
                # focused the automation window over whatever the human was
                # doing (bugs/bridge-automation-hijacks-active-tab.md). A task
                # tab is alone in its own window, so it is that window's
                # active tab and the bridge's Chrome runs with occlusion
                # backgrounding off; _starve_check() surfaces it ONLY if the
                # screencast really does starve.
                try:
                    metrics = await c.send("Page.getLayoutMetrics")
                    vv = metrics.get("cssVisualViewport") or metrics.get("visualViewport") or {}
                    w = int(vv.get("clientWidth") or 0)
                    h = int(vv.get("clientHeight") or 0)
                    if w >= 200 and h >= 200:
                        mvw, mvh = w, h
                except Exception as e:  # noqa: BLE001
                    log.warning("could not read desktop viewport (%s); using defaults", e)
            return mvw, mvh

        # holder points the frame pump + input dispatch at the CURRENT page —
        # normally the login page, temporarily an SSO popup.
        nav_floor: dict[int, Any] = {}
        # A RESUMED tab keeps the floor it had when it parked: the
        # same requester switching devices and back keeps their Back history
        # on each device. Consumed by the first page this session streams.
        carry_floor = [((resumed or desk_resume) or {}).get("nav_floor_id")]

        async def _push_nav() -> None:
            c = holder.get("cdp")
            p = holder.get("page")
            if c is None or p is None:
                return
            st = await _nav_state(c, nav_floor.get(id(p)))
            if task_number:
                # The id OF THIS PAGE, never the bound id: while a popup is
                # shown the bound id used to be its opener's. Recorded even
                # when the history read failed (a page mid-navigation):
                # skipping it left the thread on the PREVIOUS page for good.
                await _note_page_info(task_number, _page_tid(p), p)
            if st is None:
                return
            try:
                await ws.send_text(json.dumps(st))
            except Exception:  # noqa: BLE001
                pass

        def _push_nav_soon() -> None:
            async def _go() -> None:
                for d in (0.3, 1.5):
                    await asyncio.sleep(d)
                    await _push_nav()
            asyncio.create_task(_go())

        async def _nav_step(delta: int) -> None:
            c = holder.get("cdp")
            p = holder.get("page")
            if c is None or p is None:
                return
            st = await _nav_state(c, nav_floor.get(id(p)))
            if st is None:
                return
            j = st["index"] + delta
            if 0 <= j < len(st["entries"]):
                await c.send("Page.navigateToHistoryEntry",
                             {"entryId": st["entries"][j]["id"]})

        # --- save-to-vault prompts: Bitwarden-style ----------
        async def _cred_send(m: dict) -> None:
            try:
                await ws.send_text(json.dumps(m))
            except Exception:  # noqa: BLE001
                pass

        from neo.web.pane_credentials import CredentialWatcher
        try:
            from neo.web.routes.vault import _is_primary as _vault_primary
            _cred_primary = _vault_primary(requester)
        except Exception:  # noqa: BLE001
            _cred_primary = False
        async def _cred_fill_code(entry_id: str) -> bool:
            # Setting up an authenticator: the site now wants its first code.
            # Type it (never submit; the human taps Verify).
            p = holder.get("page")
            if p is None:
                return False
            from neo.core import vault as _vlt
            code = await _fresh_totp(_vlt, entry_id)
            try:
                return await _fill_otp(p, code)
            finally:
                code = ""  # noqa: F841

        cred_watch = CredentialWatcher(
            requester, _cred_send, owner_is_primary=_cred_primary,
            enabled=os.environ.get("NEO_VAULT_SAVE_PROMPT", "1") != "0",
            auto_totp=os.environ.get("NEO_VAULT_AUTO_TOTP", "1") != "0",
            fill_code=_cred_fill_code,
            # The PANE's offers, not this socket's: an iOS background drops
            # the socket, and the Save tap arrives on the reconnect (
            # every phone save answered "expired").
            scope=pane_key)
        holder["cred_watch"] = cred_watch

        # --- one-tap sign-in + who-is-driving -----------------
        # Nobody is looking at a headless session: Neo holds the wheel. A
        # viewer (re)opening the pane keeps whoever held it last: a reconnect
        # is not a tap (see _PANE_WHEEL).
        holder["wheel_key"] = pane_key
        holder["control"] = ("neo" if headless or _prior_wheel(pane_key) == "neo"
                             else "you")
        _remember_wheel(pane_key, holder["control"])
        if headless:
            holder["last_input"] = time.monotonic()
        control_evt = asyncio.Event()
        if holder["control"] == "neo":
            control_evt.set()
            if not headless:
                _note_pane(task_number, requester, platform, control="neo")

        def _set_control(who: str) -> None:
            if who != "neo" and holder.get("viewer_left"):
                # Nobody is looking any more (the pane was closed while Neo
                # drove): there is no human to hand the wheel to.
                return
            holder["control"] = who
            _remember_wheel(holder.get("wheel_key"), who)
            if who == "neo":
                control_evt.set()
            else:
                control_evt.clear()
            _note_pane(task_number, requester, platform, control=who)

        async def _send_control(**extra: Any) -> None:
            try:
                await ws.send_text(json.dumps(
                    {"t": "control", "who": holder.get("control"), **extra}))
            except Exception:  # noqa: BLE001
                pass

        async def _signin(username: str, password: str) -> None:
            from neo.web import vault_signin as _vs

            async def report(stage: str, ok: bool, text: str) -> None:
                try:
                    await ws.send_text(json.dumps(
                        {"t": "signin_result", "stage": stage, "ok": ok, "msg": text}))
                except Exception:  # noqa: BLE001
                    pass

            async def want_otp() -> str | None:
                fut = asyncio.get_running_loop().create_future()
                holder["otp_fut"] = fut
                try:
                    await ws.send_text(json.dumps({"t": "otp_wanted"}))
                    return await asyncio.wait_for(fut, timeout=90)
                except Exception:  # noqa: BLE001 — timeout / socket gone
                    return None
                finally:
                    holder.pop("otp_fut", None)

            holder["last_input"] = time.monotonic()
            try:
                await _vs.run_signin(lambda: holder.get("page"), lambda: holder.get("cdp"),
                                     username, password, report, want_otp)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — never echo the credential
                log.warning("vault sign-in failed: %s", type(e).__name__)
                await report("error", False, "Sign-in stopped. Finish on the page.")
            finally:
                username = password = ""  # noqa: F841 — drop the plaintext refs
            _push_nav_soon()

        act_lock = _act_lock(pane_key)  # one per page, across sessions

        async def _pane_act(action: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            """One step a TURN takes in this pane (POST /api/browser-pane/<n>/act).
            Works whatever the runtime — server Chromium or the bridge — because
            it runs right here, on the session that owns the tab.

            ``_tab`` (server-set from the caller's ``tab``): a DIFFERENT tab
            the thread owns, in this same browser. The step runs there, in
            the background — the human keeps watching (and holding the wheel
            of) the tab they are on, and the stream does not move."""
            t0 = time.monotonic()
            bg_id = action.get("_tab")
            if bg_id and bg_id == holder.get("tab_id"):
                bg_id = None
            if bg_id is None:
                refused = await _await_neo_control(holder, ws, control_evt, action)
                _leg("control", t0)
                if refused is not None:
                    return refused
            # The lock + step run under the act's cap (the control wait above
            # already spent part of it), so nothing outlives the CLI.
            cap = max(5.0, _PANE_ACT_CAP_S - (time.monotonic() - t0))
            return await _capped_act(_pane_act_locked(action, bg_id),
                                     str(action.get("action") or ""), cap)

        async def _pane_act_locked(action: dict[str, Any],
                                   bg_id: str | None) -> tuple[int, dict[str, Any]]:
            _t_lock = time.monotonic()
            async with act_lock:
                _leg("lock", _t_lock)
                _legs = _ACT_LEGS.get()
                if _legs is not None:
                    _legs["_desktop"] = bool(used_desktop)
                bg_cdp = None
                if bg_id is not None:
                    _t_tab = time.monotonic()
                    try:
                        p = await _page_by_target(context, bg_id)
                        if p is None:
                            _forget_tab(task_number or 0, bg_id, "gone")
                            asyncio.create_task(_broadcast_tabs(task_number, requester))
                            return 410, {"ok": False, "error": "tab_gone", "tab": bg_id}
                        try:
                            c = bg_cdp = await context.new_cdp_session(p)
                        except Exception:  # noqa: BLE001
                            return 410, {"ok": False, "error": "tab_gone", "tab": bg_id}
                    finally:
                        _leg("tab", _t_tab)
                else:
                    p, c = holder.get("page"), holder.get("cdp")
                if p is None or c is None:
                    return 409, {"ok": False, "error": "not_ready"}
                kind = str(action.get("action") or "")
                try:
                    return await _pane_step(p, c, kind, action, bg_id)
                finally:
                    if bg_cdp is not None:
                        _t_det = time.monotonic()
                        try:
                            await asyncio.wait_for(bg_cdp.detach(), 3)
                        except Exception:  # noqa: BLE001
                            pass
                        _leg("detach", _t_det)

        async def _pane_step(p, c, kind: str, action: dict[str, Any],
                             bg_id: str | None) -> tuple[int, dict[str, Any]]:
            """One step on page ``p`` (the shown tab, or background tab
            ``bg_id``). Caller holds act_lock."""
            vw0, vh0 = holder["vw"], holder["vh"]
            may = action.get("_may_act")   # set for a turn: may it click here?
            if bg_id is None:
                _t_note = time.monotonic()
                try:
                    await ws.send_text(json.dumps({"t": "driver", "who": "neo", "what": kind}))
                except Exception:  # noqa: BLE001
                    pass
                _leg("notice", _t_note)
            out: dict[str, Any] = {"ok": True}
            _t_step = time.monotonic()
            try:
                if kind == "goto":
                    target = _normalize_nav_url(str(action.get("url") or ""))
                    if target is None:
                        return 400, {"ok": False, "error": "bad_url"}
                    if not used_desktop and await asyncio.to_thread(
                            _host_is_internal, urlparse(target).hostname or ""):
                        return 400, {"ok": False, "error": "internal_host"}
                    if may:
                        _rule.watch(p)
                    await p.goto(target, wait_until="domcontentloaded", timeout=45000)
                elif kind == "click" and (action.get("selector") or action.get("text")):
                    loc = (p.locator(str(action["selector"])) if action.get("selector")
                           else p.get_by_text(str(action["text"]))).first
                    if may is None:
                        await loc.click(timeout=8000)
                    else:
                        el, urls = await _rule.aimed(p, loc)
                        no = await may(urls)
                        if no:
                            return 409, no
                        await el.click(timeout=8000)
                elif kind == "click":
                    async with _rule.held_still(p, c, bool(may)):
                        if no := may and await may(await _rule.page_urls(p, c)):
                            return 409, no
                        n = {"nx": float(action.get("nx", 0)), "ny": float(action.get("ny", 0))}
                        for a in ("move", "down", "up"):
                            await _dispatch_input(c, {"t": "m", "a": a, **n},
                                                  vw0, vh0)
                elif kind == "type":
                    if no := may and await may(await _rule.page_urls(p, c)):
                        return 409, no
                    if action.get("selector"):
                        loc = p.locator(str(action["selector"])).first
                        if may is None:
                            await loc.click(timeout=8000)
                        else:
                            # As for a click: the page can move on after the answer above.
                            el, urls = await _rule.aimed(p, loc)
                            if no := await may(urls):
                                return 409, no
                            await el.click(timeout=8000)
                    async with _rule.held_still(p, c, bool(may)):
                        if no := may and await may(await _rule.page_urls(p, c)):
                            return 409, no if not action.get("selector") else {**no, "msg": (
                                "The click into the field went through and the page changed. "
                                "Nothing was typed. " + str(no.get("msg") or "").replace(
                                    " Nothing was clicked or typed.", ""))}
                        if action.get("clear"):
                            # Replace, don't append (the email went in twice
                            #): select the field's text first.
                            await p.keyboard.press("ControlOrMeta+A")
                            await p.keyboard.press("Delete")
                        await c.send("Input.insertText", {"text": str(action.get("text") or "")})
                elif kind == "key":
                    async with _rule.held_still(p, c, bool(may)):
                        if no := may and await may(await _rule.page_urls(p, c)):
                            return 409, no
                        await _dispatch_input(c, {"t": "key", "k": str(action.get("key") or "")},
                                              vw0, vh0)
                elif kind == "scroll":
                    sm = _scroll_msg(action)
                    await _dispatch_input(c, sm, vw0, vh0)
                    out["scrolled"] = {k: sm[k] for k in ("nx", "ny", "dx", "dy")}
                elif kind in ("back", "forward") and bg_id is not None:
                    await (p.go_back if kind == "back" else p.go_forward)(
                        wait_until="domcontentloaded", timeout=45000)
                elif kind in ("back", "forward"):
                    await _nav_step(-1 if kind == "back" else 1)
                elif kind == "reload":
                    await p.reload(wait_until="domcontentloaded", timeout=45000)
                elif kind == "wait":
                    await asyncio.sleep(min(max(float(action.get("ms") or 0), 0), 10000) / 1000)
                elif kind == "read":
                    out["text"] = (await p.evaluate(
                        "() => document.body ? document.body.innerText : ''"))[:20000]
                    out["controls"] = await p.evaluate(_PANE_CONTROLS_JS)
                elif kind == "screenshot":
                    import base64
                    # A filled card or password never reaches the turn in
                    # a picture either: those fields are masked.
                    mask = []
                    for fr in _ordered_frames(p):
                        try:
                            mask.append(fr.locator('[data-neo-card], input[type="password"]'))
                        except Exception:  # noqa: BLE001
                            pass
                    _t_shot = time.monotonic()
                    try:
                        if used_desktop:
                            # A desktop Chrome that can't produce a frame in
                            # 12 s is not drawing at all:
                            # bring-to-front does not wake a sleeping display,
                            # so answer fast and name the device.
                            img = await _pfs.bounded(
                                p.screenshot(type="jpeg", quality=60, mask=mask),
                                _pfs.SHOT_TIMEOUT)
                        else:
                            # Server Chrome: 12 s + one bring-to-front retry,
                            # well under the CLI's cap.
                            img = await _pane_screenshot(p, c, mask)
                    except asyncio.TimeoutError:
                        if not used_desktop:
                            raise
                        _pfs.note_stall(dev_now)
                        out = _pfs.error_body(dev_label)
                        out["device_id"] = dev_now
                    except _ScreenshotStalled:
                        out = {"ok": False, "error": "screenshot_stalled", "hint": "use read"}
                    else:
                        out["jpeg_b64"] = base64.b64encode(img).decode()
                    finally:
                        _leg("screenshot", _t_shot)
                elif kind == "download":
                    # Click a Download control and save the file into the
                    # TASK's attachments (pane download capture):
                    # over this tab's own CDP session, so a desktop tab works
                    # through the bridge tunnel with no device change.
                    from neo.web import pane_download as _pdl
                    out = await _pdl.capture(p, c, context, action,
                                             action.get("_save_dir"),
                                             local_downloads=not used_desktop)
                elif kind in _VAULT_ACTIONS and may and _rule.site(p.url) == _rule.SELF:
                    return 409, await may([p.url])
                elif kind in _VAULT_ACTIONS:
                    out = await _pane_vault_step(
                        (lambda: p) if bg_id else (lambda: holder.get("page")),
                        (lambda: c) if bg_id else (lambda: holder.get("cdp")), kind,
                        str(action.get("_vault_entry") or ""), action)
                else:
                    return 400, {"ok": False, "error": "unknown_action",
                                 "actions": list(_PANE_ACTIONS)}
            except _rule.PageMoving as e:
                return 409, {"ok": False, "error": "page_moving", "msg": str(e)}
            except Exception as e:  # noqa: BLE001
                out = {"ok": False, "error": type(e).__name__}
                if kind not in _VAULT_ACTIONS:
                    out["msg"] = str(e)[:300]
            _t = _leg("step", _t_step)
            holder["last_input"] = time.monotonic()
            if bg_id is None:
                _push_nav_soon()
            own_tid = bg_id or _page_tid(p)
            try:
                out["url"] = p.url
                # The fallback title is THIS page's own (keyed by its own id),
                # never the bound tab's: a stale label must not cross tabs.
                _known = (_tabs.get(task_number, requester, own_tid)
                          if (task_number and own_tid) else None)
                title = await _bounded_title(p, kind, (_known or {}).get("title"))
                if title is not None:
                    out["title"] = title
            except Exception:  # noqa: BLE001
                pass
            _leg("title", _t)
            out["tab"] = own_tid or holder.get("tab_id")
            if task_number and own_tid:
                # url and title of page ``p``, under ``p``'s own id only.
                if _tabs.update(task_number, own_tid, url=out.get("url"),
                                title=out.get("title")):
                    await _broadcast_tabs(task_number, requester)
            return (200 if out.get("ok") else 422), out

        async def _pane_pilot(req: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            """Pane Pilot: a whole multi-step run —
            the deterministic login macro, then a small model — on THIS tab.
            A turn's run waits behind the human wheel like every pane_act; a
            run the human started from the pane's own vault picker IS their
            hand-over, so Neo holds the wheel for it and gives it back at the
            end (a "Take over" tap mid-run stops it)."""
            from neo.core import pane_pilot as _pp
            human = bool(req.get("_human_initiated"))
            if not human:
                refused = await _await_neo_control(holder, ws, control_evt, req)
                if refused is not None:
                    code, body = refused
                    return code, {**body, "needs_human": "human_driving", "steps": []}
            if act_lock.locked():
                return 409, {"ok": False, "error": "busy", "needs_human": None, "steps": []}
            entry_id = str(req.get("_vault_entry") or "")
            picked = {"id": entry_id}

            async def vault_cb(kind: str, field: str) -> dict[str, Any]:
                # Only ever the entry THIS run was handed, or the
                # one site_cb picked under policy: no id, no fill
                # — whatever the model asks for.
                if not picked["id"]:
                    return {"ok": False, "error": "no_entry"}
                return await _pane_vault_step(
                    lambda: holder.get("page"), lambda: holder.get("cdp"),
                    kind, picked["id"], {"field": field or "both"},
                    human_tap=human)

            async def site_cb(site: str) -> dict[str, Any] | None:
                # At a sign-in wall: the requester's OWN Neo-vault login for
                # this site, before asking them. Bitwarden
                # imports and ambiguous matches come back as a hint only.
                if not req.get("_may_auto_vault") or not requester:
                    return None
                found = await asyncio.to_thread(_vault_entry_for_site, requester, site)
                if isinstance(found, dict) and found.get("entry_id"):
                    picked["id"] = str(found["entry_id"])
                    log.info("pane pilot: auto vault entry %s for %s task %s",
                             picked["id"], site, task_number)  # ids only
                    return {"vault": vault_cb, "has_totp": bool(found.get("has_totp")),
                            "label": found.get("label")}
                return found

            async def status_cb(stage: str, msg: str) -> None:
                try:
                    await ws.send_text(json.dumps({
                        "t": "signin_result", "stage": stage,
                        "ok": stage not in _PILOT_NOT_OK, "msg": msg[:200]}))
                    await ws.send_text(json.dumps(
                        {"t": "driver", "who": "neo", "what": f"pilot: {stage}"}))
                except Exception:  # noqa: BLE001
                    pass

            async def goto_ok(url: str) -> str | None:
                target = _normalize_nav_url(url)
                if target is None:
                    return None
                if not used_desktop and await asyncio.to_thread(
                        _host_is_internal, urlparse(target).hostname or ""):
                    return None
                return target

            # A run the human started is their hand-over for that run only:
            # afterwards the wheel goes back to whoever held it BEFORE. If Neo
            # already held it, a failed or stopped run must not hand it to
            # the human.
            prior_control = holder.get("control")
            if human:
                _set_control("neo")
                await _send_control()
            try:
                async with act_lock:
                    out = await _pp.drive(
                        _pp.PaneHandle(
                            get_page=lambda: holder.get("page"),
                            get_cdp=lambda: holder.get("cdp"),
                            neo_driving=lambda: holder.get("control") == "neo",
                            vault=vault_cb if entry_id else None,
                            has_totp=bool(req.get("_has_totp")),
                            status=status_cb, goto_ok=goto_ok, may_act=req.get("_may_act"),
                            vault_for_site=None if entry_id else site_cb),
                        str(req.get("goal") or "Sign in"),
                        vault_entry=bool(entry_id),
                        max_steps=int(req.get("max_steps") or 25),
                        deadline_s=float(req.get("deadline_s") or 120),
                        requester=requester)
            finally:
                if human and prior_control != "neo" and holder.get("control") == "neo":
                    _set_control("you")
                    await _send_control()
                holder["last_input"] = time.monotonic()
                _push_nav_soon()
            return (200 if out.get("ok") else 422), out

        def _page_tid(p) -> str | None:
            """``p``'s own target id, as this session learned it (or None)."""
            if p is None:
                return None
            for tid, known in list(tid_pages.items()):
                if known is p:
                    return tid
            return None

        async def _note_page_info(task: Any, tid: str | None, p) -> None:
            """Record page ``p``'s url and title under ITS id ``tid``."""
            if not (task and tid and p is not None):
                return
            try:
                url_now = p.url
            except Exception:  # noqa: BLE001 — a closing page
                return
            try:
                title_now = await asyncio.wait_for(p.title(), 2.0)
            except Exception:  # noqa: BLE001 — a busy page: keep the old title
                # The URL is still the truth. Dropping it with the title left
                # the record on the PREVIOUS page, which a device pick then
                # carried over to the other computer.
                title_now = None
            try:
                url_after = p.url
            except Exception:  # noqa: BLE001 — a closing page
                return
            if url_after != url_now:
                # It navigated during the title read. Recording the earlier
                # URL now would put the PREVIOUS page back over a newer
                # record; the title may be either page's, so drop it.
                url_now, title_now = url_after, None
            await _apply_tab_info(int(task), requester or "", tid, url_now, title_now)

        async def _tab_info() -> dict[str, dict[str, str]]:
            """{target id: {url, title}} for every live page this session
            knows, each read off ITS OWN page (pane_status refreshes from it)."""
            out: dict[str, dict[str, str]] = {}
            for tid, pg in list(tid_pages.items()):
                try:
                    if pg.is_closed():
                        tid_pages.pop(tid, None)
                        continue
                    row: dict[str, str] = {"url": pg.url}
                except Exception:  # noqa: BLE001
                    continue
                try:
                    row["title"] = await asyncio.wait_for(pg.title(), 2.0)
                except Exception:  # noqa: BLE001 — url alone still updates
                    pass
                out[tid] = row
            return out

        async def _tab_urls() -> dict[str, str]:
            """{target id: url} for each live page, no title read (flushed
            before a device pick). The streamed page's URL comes from the
            BROWSER (its navigation history), because Playwright's cached
            ``page.url`` only moves when this process has seen the event and
            can still show the previous page just after a navigation."""
            out: dict[str, str] = {}
            for tid, pg in list(tid_pages.items()):
                try:
                    if not pg.is_closed():
                        out[tid] = pg.url
                except Exception:  # noqa: BLE001
                    continue
            c, cur = holder.get("cdp"), holder.get("page")
            if c is not None and cur is not None:
                try:
                    st = await asyncio.wait_for(_nav_state(c, None), 1.0)
                    live_url = (st or {}).get("url")
                    if live_url:
                        for tid, pg in list(tid_pages.items()):
                            if pg is cur:
                                out[tid] = live_url
                except Exception:  # noqa: BLE001 — keep the cached url
                    pass
            return out

        def _bind_tab(p, *, origin: str = "pane") -> None:
            """``p`` (just attached) is the tab this surface shows: record it
            as the thread's, current, so every later surface and step finds
            THIS tab by id."""
            tid = holder.get("target_id")
            holder["tab_id"] = tid
            holder["main"] = p
            if not (task_number and requester and tid):
                return
            try:
                url_now, start = p.url, login_url
            except Exception:  # noqa: BLE001
                url_now, start = "", login_url
            known = _tabs.get(task_number, requester, tid)
            rec = _tabs.register(
                task_number, requester, tid,
                platform=None if known else platform,
                runtime="desktop" if used_desktop else "server",
                device_id=(device or {}).get("device_id") if used_desktop else None,
                url=url_now, origin=origin, current=True)
            if rec is not None and not rec.get("start_url"):
                rec["start_url"] = start
            _arm_dead_hand()

        def _here(rec: dict[str, Any] | None) -> bool:
            """Is the thread's tab ``rec`` in THIS session's browser?"""
            if rec is None:
                return False
            if used_desktop:
                return rec.get("runtime") in (None, "desktop") and \
                    rec.get("device_id") in (None, (device or {}).get("device_id"))
            return rec.get("runtime") in (None, "server")

        async def _switch_tab(tid: str) -> tuple[int, dict[str, Any]]:
            """Make thread tab ``tid`` the one this surface shows and the
            thread's current tab: rebind the stream to it, no relaunch."""
            nonlocal page
            rec = _tabs.get(task_number or 0, requester or "", tid) if task_number else None
            if rec is None:
                return 404, {"ok": False, "error": "no_tab"}
            if not _here(rec):
                return 409, {"ok": False, "error": "tab_on_other_browser", "tab": tid}
            if tid != holder.get("tab_id"):
                async with act_lock:
                    p = await _page_by_target(context, tid)
                    if p is None:
                        _forget_tab(task_number, tid, "gone")
                        await _broadcast_tabs(task_number, requester)
                        return 410, {"ok": False, "error": "tab_gone", "tab": tid}
                    await _attach(p)
                    page = p
                    _bind_tab(p, origin=rec.get("origin") or "pane")
            _tabs.switch(task_number, requester, tid)
            await _broadcast_tabs(task_number, requester)
            try:
                url_now = holder["page"].url
            except Exception:  # noqa: BLE001
                url_now = rec.get("url") or ""
            try:
                await ws.send_text(json.dumps({"t": "url", "url": url_now}))
            except Exception:  # noqa: BLE001
                pass
            return 200, {"ok": True, "tab": tid, "url": url_now}

        async def _open_tab(url: str | None, make_current: bool) -> tuple[int, dict[str, Any]]:
            """A NEW tab for the thread in this same browser (its own
            background window on a bridge — never the human's tab), then a
            goto through the ordinary step (same internal-host checks). It
            becomes current only when asked: opening never moves the tab
            the human is looking at, and never closes a sibling. Nor does it
            move the wheel: Neo opening a tab is not the human taking over,
            and when Neo holds it the open keeps that hold fresh."""
            if holder.get("control") == "neo":
                _remember_wheel(holder.get("wheel_key"), "neo")
            # The page event this fires is OUR new tab, not a popup: the
            # popup follower waits for this to finish and then skips it.
            holder["opening_tabs"] = int(holder.get("opening_tabs") or 0) + 1
            try:
                async with act_lock:
                    p = await _new_task_tab(context, browser, used_desktop)
                    tid = await _target_id_of(context, p)
                    if tid:
                        tid_pages[tid] = p
            finally:
                holder["opening_tabs"] = max(int(holder.get("opening_tabs") or 1) - 1, 0)
            if not tid:
                try:
                    await p.close()
                except Exception:  # noqa: BLE001
                    pass
                return 500, {"ok": False, "error": "no_tab_id"}
            _tabs.register(task_number, requester, tid, platform=platform,
                           runtime="desktop" if used_desktop else "server",
                           device_id=(device or {}).get("device_id") if used_desktop else None,
                           url="about:blank", origin="pane", current=False)
            _arm_dead_hand()
            code, out = 200, {"ok": True}
            if url:
                code, out = await _pane_act({"action": "goto", "url": url, "_tab": tid})
            if make_current and code == 200:
                await _switch_tab(tid)
            else:
                await _broadcast_tabs(task_number, requester)
            return code, {**out, "tab": tid}

        async def _close_tab_here(tid: str, why: str) -> bool:
            """Close thread tab ``tid`` if it lives in this browser. The shown
            one hands the stream to a sibling first; with no sibling left
            here the session ends (nothing else is closed)."""
            if tid == holder.get("tab_id"):
                old = holder.get("main") or holder.get("page")
                for sib in _tabs.listing(task_number or 0, requester or ""):
                    if sib["id"] != tid and _here(_tabs.get(task_number, requester, sib["id"])):
                        code, _ = await _switch_tab(sib["id"])
                        if code == 200:
                            break
                if holder.get("tab_id") == tid:
                    holder["explicit_close"] = True
                    holder["closed_tab"] = why
                try:
                    if old is not None and not old.is_closed():
                        await old.close()
                except Exception:  # noqa: BLE001
                    pass
                if holder.get("explicit_close"):
                    try:
                        # The pane's offers die with this close: clear the bar.
                        await ws.send_text(json.dumps({"t": "cred_none"}))
                        await ws.send_text(json.dumps({
                            "t": "notice", "msg": "This tab was closed (%s)." % why.replace("_", " ")}))
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        await ws.close()
                    except Exception:  # noqa: BLE001
                        pass
                return True
            if not _here(_tabs.get(task_number or 0, requester or "", tid)):
                return False
            pg = await _page_by_target(context, tid)
            if pg is None:
                return False
            try:
                await pg.close()
            except Exception:  # noqa: BLE001
                pass
            return True

        async def _starve_check(p, frames_at: int) -> None:
            """Only if the screencast truly starves (a Chrome without the
            bridge's no-occlusion flags), surface the tab — the one case a
            focus change is worth it."""
            await asyncio.sleep(2.5)
            if holder.get("page") is not p or int(holder.get("frames") or 0) > frames_at:
                return
            log.info("browser-pane: no frames from the bridge tab; bringing it forward")
            try:
                await p.bring_to_front()
            except Exception:  # noqa: BLE001
                pass
            # Still nothing: the device's Chrome is not drawing at all (its
            # display asleep / lid closed). Say so, instead of
            # leaving the viewer on "Opening <host>..." forever.
            await asyncio.sleep(_pfs.STARVE_GRACE)
            if holder.get("page") is not p or int(holder.get("frames") or 0) > frames_at:
                return
            _pfs.note_stall(dev_now)
            log.warning("browser-pane: no frames from %s after bring_to_front; "
                        "its compositor is not ticking (display asleep?)",
                        dev_label or dev_now)
            try:
                # ``stall``: the pane shows it in its persistent stall slot,
                # not the notice a reconnect's "Auto: ..." replaces (4316).
                await ws.send_text(json.dumps({"t": "notice", "stall": True,
                                               "msg": _pfs.message(dev_label)}))
            except Exception:  # noqa: BLE001
                pass

        async def _attach(p) -> None:
            old = holder.get("cdp")
            if old is not None:
                try:
                    await old.send("Page.stopScreencast")
                except Exception:  # noqa: BLE001
                    pass
            c = await context.new_cdp_session(p)
            # The tab's identity (in the human's Chrome on the bridge), for
            # re-adoption and for the thread's tab list.
            try:
                holder["target_id"] = ((await c.send("Target.getTargetInfo"))
                                       .get("targetInfo") or {}).get("targetId")
            except Exception:  # noqa: BLE001
                pass
            if holder.get("target_id"):
                tid_pages[holder["target_id"]] = p
            c.on("Page.screencastFrame", _frame_handler(c))
            try:
                await cred_watch.attach(p)
                if not holder.get("cred_resumed"):
                    holder["cred_resumed"] = True
                    # The prompt the phone still shows — or, when the pane
                    # has none any more, say so, so a stale Save bar clears
                    # instead of answering "expired".
                    if await cred_watch.resume() is None and cred_watch.enabled:
                        await _cred_send({"t": "cred_none"})
            except Exception:  # noqa: BLE001 — a prompt must never cost the stream
                pass
            try:
                # Kill passkey/WebAuthn prompts in this tab: they render as a
                # NATIVE Chrome dialog (on the Mac's physical screen for a
                # desktop-bridge run) that the screencast can't show and that
                # swallows page input — the remote user sees a dead page
                # (for example, an identity check prompt that blocks the
                # sign-in). Enabling the CDP WebAuthn env with no virtual
                # authenticators makes the page report no passkey support, so
                # sites fall back to password/OTP immediately. Scoped to OUR
                # tab only — the user's other tabs keep passkeys.
                await c.send("WebAuthn.enable", {"enableUI": False})
            except Exception:  # noqa: BLE001
                pass
            try:
                # Neo-held passkeys: a virtual authenticator on
                # THIS session, only on hosts its RP IDs cover, only for
                # entries this run may use. Logic: neo/web/pane_passkeys.py.
                from neo.web import pane_passkeys as _pk
                await _pk.attach(c, p, task_number=int(task_number or 0),
                                 requester=requester, owner_is_primary=_cred_primary,
                                 cred_watch=cred_watch)
            except Exception:  # noqa: BLE001 — a passkey must never cost the stream
                log.warning("pane passkeys: attach failed", exc_info=False)
            try:
                # FedCM (Google One Tap / "Sign in with Google" button mode)
                # ALSO renders native browser UI the screencast can't show —
                # auto-dismiss any FedCM dialog so the site falls back to its
                # popup/redirect flow instead of wedging on an invisible
                # account chooser.
                await c.send("FedCm.enable", {"disableRejectionDelay": True})

                def _fedcm_dismiss(params: dict) -> None:
                    async def _go() -> None:
                        try:
                            await c.send("FedCm.dismissDialog",
                                         {"dialogId": params.get("dialogId")})
                        except Exception:  # noqa: BLE001
                            pass
                    asyncio.create_task(_go())

                c.on("FedCm.dialogShown", _fedcm_dismiss)
            except Exception:  # noqa: BLE001
                pass
            try:
                # COPY OUT: what the page copies reaches the
                # viewer's device. Scoped to this CDP session, so the user's
                # other tabs are untouched. Never logged (see _COPY_HOOK_JS).
                def _on_copy(params: dict, _p=p) -> None:
                    if holder.get("page") is not _p or headless:
                        return
                    msg = _copy_message(params)
                    if msg is None:
                        return

                    async def _go() -> None:
                        try:
                            await ws.send_text(json.dumps(msg))
                        except Exception:  # noqa: BLE001
                            pass
                    asyncio.create_task(_go())

                c.on("Runtime.bindingCalled", _on_copy)
                await c.send("Runtime.enable")
                await c.send("Runtime.addBinding", {"name": _COPY_BINDING})
                await c.send("Page.addScriptToEvaluateOnNewDocument",
                             {"source": _COPY_HOOK_JS})
                await c.send("Runtime.evaluate", {"expression": _COPY_HOOK_JS})
            except Exception:  # noqa: BLE001 — copy-out must never cost the stream
                pass
            mvw, mvh = await _measure(p, c)
            await c.send("Page.startScreencast", {
                "format": "jpeg", "quality": 55,
                "maxWidth": mvw, "maxHeight": mvh, "everyNthFrame": 1,
            })
            holder.update(page=p, cdp=c, vw=mvw, vh=mvh)
            if used_desktop and not headless:
                asyncio.create_task(_starve_check(p, int(holder.get("frames") or 0)))
            # History floor: the entry this tab was on when the session first
            # saw it. Set ONCE per page, so restoring from a popup keeps it.
            if id(p) not in nav_floor:
                try:
                    h0 = await c.send("Page.getNavigationHistory")
                    i0 = int(h0.get("currentIndex") or 0)
                    nav_floor[id(p)] = (h0.get("entries") or [])[i0].get("id")
                    keep_floor, carry_floor[0] = carry_floor[0], None
                    tid = holder.get("target_id")
                    for cand in (_NAV_FLOORS.get(tid) if tid else None, keep_floor):
                        if cand is not None and any(
                                e.get("id") == cand
                                for e in (h0.get("entries") or [])[:i0 + 1]):
                            nav_floor[id(p)] = cand
                            break
                    if tid:
                        _remember_floor(tid, nav_floor[id(p)])
                except Exception:  # noqa: BLE001
                    nav_floor[id(p)] = None

                def _on_nav(frame, _p=p) -> None:
                    try:
                        if frame is not _p.main_frame:
                            return
                    except Exception:  # noqa: BLE001
                        return
                    if holder.get("page") is _p:
                        asyncio.create_task(_push_nav())
                try:
                    p.on("framenavigated", _on_nav)
                except Exception:  # noqa: BLE001
                    pass

                def _on_chooser(fc, _p=p) -> None:
                    # Only the page on screen: a chooser in a background tab
                    # (a Neo automation) is not the person's to answer.
                    if holder.get("page") is not _p:
                        return
                    holder["file_chooser"] = fc
                    try:
                        multiple = bool(fc.is_multiple())
                    except Exception:  # noqa: BLE001
                        multiple = False
                    asyncio.create_task(ws.send_text(json.dumps(
                        {"t": "file_chooser", "multiple": multiple,
                         "max_bytes": PANE_UPLOAD_MAX_BYTES})))
                try:
                    p.on("filechooser", _on_chooser)
                except Exception:  # noqa: BLE001
                    pass
            # The client re-sizes its canvas + input mapping on every "ready".
            # WHERE this is running, every time the canvas re-sizes. The page
            # used to say "a real browser running on Neo" unconditionally,
            # which is wrong exactly when it matters most: on a desktop-bridge
            # run the browser is the user's OWN Chrome, on their machine, with
            # their profile and their home IP, so the page has to name the
            # device it is running on. Read off the connection
            # that was actually made, never off the requested runtime — `auto`
            # silently falls back to this server when the bridge is down, and
            # that fallback is the single most useful thing to be told.
            await ws.send_text(json.dumps({
                "t": "ready", "platform": platform,
                "label": label,
                "vw": mvw, "vh": mvh, "url": p.url,
                "control": holder.get("control") or "you",
                **_where(used_desktop, device),
            }))
            if used_desktop and (device or {}).get("device_id"):
                # Whatever this task ran on is where its next "auto" resumes.
                _devices().remember_pick(requester, device["device_id"],
                                         task_number, default=False)
            _note_pane(task_number, requester, platform, live=True, url=p.url,
                           live_at=time.time(), label=label, connecting=False,
                           runtime="desktop" if used_desktop else "server",
                           device=(device or {}).get("label") if used_desktop else None,
                           device_id=(device or {}).get("device_id") if used_desktop else None)
            await _push_nav()

        def _follow_popup(p) -> None:
            # SSO buttons (Google/Apple/Facebook) window.open their flow — the
            # screencast can't see it, so the tap looks like a dead click
            # ("Sign in with Google" appears only to focus).
            # Follow the popup, then fall back to the opener on close.
            #
            # Every popup a thread tab opens — a human's tap or Neo's step,
            # window.open or target=_blank — is ALSO one of the thread's tabs
            # (a sign-in can open the real app in a new
            # window that neither pane_status nor the broker listed, so the
            # agent could not see or read it). It is registered under its own
            # target id, in the broker for this task, and closes with the run.
            async def _switch() -> None:
                opener = None
                try:
                    opener = await p.opener()
                except Exception:  # noqa: BLE001
                    pass
                if opener is None:
                    # A tab this session is opening itself (new_tab) is no
                    # popup: let that finish, then leave the page to it.
                    for _ in range(200):
                        if not holder.get("opening_tabs"):
                            break
                        await asyncio.sleep(0.05)
                    if any(known is p for known in list(tid_pages.values())):
                        return
                shown = opener is not None and (
                    opener is page or opener is holder.get("page") or opener in popups
                )
                opener_tid = _page_tid(opener) if opener is not None else None
                if opener is not None and opener_tid is None:
                    opener_tid = await _target_id_of(context, opener)
                # A popup of one of the thread's OTHER tabs (a background tab
                # Neo is working in): the thread's, but the stream stays put.
                sibling = (not shown and opener_tid is not None and task_number
                           and requester and _here(_tabs.get(task_number, requester,
                                                             opener_tid)))
                ours = shown
                if not ours and not sibling and not used_desktop:
                    # VPS browser: the context is this session's alone, so
                    # every new page is ours.
                    ours = True
                elif not ours and not sibling and opener is None:
                    # A popup can report no Playwright opener (any noopener
                    # link, or a button inside a cross-origin iframe such as
                    # a Google sign-in one). On the desktop bridge the context
                    # is the user's real Chrome, so ask CHROME who opened it:
                    # openerId survives noopener. A tab another job opens
                    # (Target.createTarget) or the human's Cmd-T has none, and
                    # adopting one made a thread close another task's tab
                    # mid-run.
                    info = await _target_info_of(context, p)
                    oid = info.get("openerId")
                    opener_page = await _page_by_target(context, oid) if oid else None
                    if _tabs.registered(info.get("targetId")):
                        ours = False  # some thread's tab already
                    elif opener_page is not None:
                        # Opened by a page: ours only when that page is.
                        ours = bool(opener_page is page or opener_page in popups
                                    or opener_page is holder.get("page"))
                        opener_tid = oid
                        sibling = (not ours and task_number and requester
                                   and _here(_tabs.get(task_number, requester, oid)))
                    else:
                        # Opened by a frame that is no page of its own: only
                        # right after remote input, born from the tap.
                        ours = (bool(oid or info.get("openerFrameId"))
                                and (time.monotonic() - float(
                                    holder.get("last_input") or 0)) < 15)
                # An opener that is someone else's page is never ours, however
                # recent the tap.
                if not ours and not sibling:
                    return  # a stray tab (e.g. the user's own, on desktop) — leave it
                popups.append(p)
                if opener_tid is None and ours:
                    opener_tid = holder.get("tab_id")
                ptid = await _target_id_of(context, p)
                if ptid:
                    tid_pages[ptid] = p
                    await _register_popup(ptid, p, opener_tid)
                if sibling:
                    return  # listed + brokered; the human's view does not move

                restored = {"done": False}

                async def _restore_login() -> None:
                    """Hand the stream back to the opener (else the login
                    tab). Idempotent."""
                    back = opener if (opener is not None and opener in
                                      tid_pages.values()) else page
                    try:
                        if back is None or back.is_closed():
                            back = page
                    except Exception:  # noqa: BLE001
                        back = page
                    if restored["done"] or back is None or back.is_closed():
                        return
                    if holder.get("page") not in (p, back):
                        return  # the stream already moved on (a tab switch)
                    restored["done"] = True
                    try:
                        await _attach(back)
                        _bind_tab(back, origin=(_tabs.get(task_number or 0, requester or "",
                                                          _page_tid(back)) or {}
                                                ).get("origin") or "pane")
                        await _broadcast_tabs(task_number, requester)
                    except Exception:  # noqa: BLE001 — tab may be gone too
                        log.warning("browser-session: restore to login failed "
                                    "platform=%s", platform, exc_info=True)
                        return
                    try:  # the opener usually picks the login up itself; reload in case
                        await back.reload(wait_until="domcontentloaded", timeout=45000)
                    except Exception:  # noqa: BLE001
                        pass

                def _back(_p) -> None:
                    async def _gone() -> None:
                        if ptid:
                            tid_pages.pop(ptid, None)
                            if task_number and _tabs.get(task_number, requester or "", ptid):
                                _forget_tab(task_number, ptid, "popup_closed")
                                await _broadcast_tabs(task_number, requester)
                        await _restore_login()
                    asyncio.create_task(_gone())

                # Wire the restore BEFORE anything that can fail. A popup that
                # dies during load or mid-attach must still hand the stream
                # back, or the tap reads as a DEAD CLICK — which is exactly
                # what happened with "Sign in with Google" on
                # the desktop bridge: the popup closed while _attach was
                # calling Page.startScreencast, TargetClosedError killed this
                # task, `p.on("close", _back)` below never ran, and the
                # screencast sat on a page nothing was driving any more.
                p.on("close", _back)
                try:
                    await p.wait_for_load_state("domcontentloaded", timeout=20000)
                except Exception:  # noqa: BLE001
                    pass
                if p.is_closed():
                    await _restore_login()
                    return
                try:
                    await _attach(p)
                except Exception:  # noqa: BLE001 — popup vanished mid-attach
                    log.info("browser-session: SSO popup closed during attach "
                             "platform=%s — restoring the login tab", platform)
                    await _restore_login()
                    return
                # Attached: the stream now shows the popup, so the BOUND tab is
                # the popup's own id — every step's url/title land on it, never
                # on its opener's.
                if ptid:
                    _bind_tab(p, origin="popup")
                    await _note_page_info(task_number, ptid, p)
                    await _broadcast_tabs(task_number, requester)
                # Attached: the popup owns the stream now, so a later close
                # must be able to restore again.
                restored["done"] = False

            async def _register_popup(ptid: str, pg, opener_tid: str | None) -> None:
                if not (task_number and requester):
                    return
                try:
                    url_now = pg.url
                except Exception:  # noqa: BLE001
                    url_now = ""
                dev_id = (device or {}).get("device_id") if used_desktop else None
                rec = _tabs.register(task_number, requester, ptid, platform=platform,
                                     runtime="desktop" if used_desktop else "server",
                                     device_id=dev_id, url=url_now, origin="popup",
                                     current=False)
                if rec is None:
                    return
                if opener_tid:
                    rec["opener"] = opener_tid
                popup_tids.append(ptid)
                try:
                    await asyncio.to_thread(
                        _bb.adopt_tab, task=int(task_number), requester=requester,
                        target_id=ptid, surface="device" if used_desktop else "server",
                        device_id=dev_id, url=url_now, popup=True, opener=opener_tid)
                except Exception:  # noqa: BLE001 — a broken store must not cost the tab
                    log.warning("broker adopt of a pane popup failed", exc_info=True)
                _arm_dead_hand()
                await _broadcast_tabs(task_number, requester)
            asyncio.create_task(_switch())

        context.on("page", _follow_popup)
        holder["popup_listener"] = _follow_popup

        # about:blank is no network address: a worker's goto that STARTS the
        # pane opens on it, and its empty host read as internal,
        # so the server browser refused every such start.
        if web and not used_desktop and login_url != "about:blank" and await asyncio.to_thread(
                _host_is_internal, urlparse(login_url).hostname or ""):
            await ws.send_text(json.dumps({
                "t": "error", "retry": False,
                "msg": "Internal and private network addresses can't be opened here.",
            }))
            return
        open_url = login_url
        if adopted is None and web and carry_url and carry_url != login_url:
            # A device switch: the page the pane was on, not the original link
            # (unless it fails the same checks the original link passed).
            cand = _web_start_url(carry_url)
            if cand and (used_desktop or not await asyncio.to_thread(
                    _host_is_internal, urlparse(cand).hostname or "")):
                open_url = cand
        if adopted is None:
            try:
                await page.goto(open_url, wait_until="domcontentloaded", timeout=45000)
            except Exception:  # noqa: BLE001
                if not web:
                    raise
                # A slow or erroring site still shows its own page — the
                # pane must not die because one page took 45s.
        else:
            log.info("browser-session resumed an existing tab for %s", platform)
        await _attach(page)
        _bind_tab(page, origin=("adopted" if adopted is not None else "pane"))
        prior = resumed if resumed is not None else (
            desk_resume if desk_resume is not None and adopted is not None else None)
        if (prior is None and bound_rec is not None and want_tab is None and web
                and bound_rec.get("origin") == "pane"):
            prior = bound_rec  # the thread's pane tab, a different link clicked
        if prior is not None and login_url != prior.get("start_url"):
            # A DIFFERENT link opened in the same task's pane: keep the
            # browser (cookies, sign-ins), go where the new link says.
            try:
                await page.goto(login_url, wait_until="domcontentloaded", timeout=45000)
            except Exception:  # noqa: BLE001
                pass
        vw, vh = holder["vw"], holder["vh"]

        async def pump_frames() -> None:
            while True:
                sess, params = await frame_q.get()
                sid = params.get("sessionId")
                try:
                    _remember_frame(task_number, holder.get("tab_id"), params.get("data", ""))
                    if not headless and not holder.get("viewer_left") and requester and task_number:
                        # A human looking at the tab keeps it alive.
                        _tabs.touch(task_number, requester, holder.get("tab_id"))
                    await ws.send_text(json.dumps({"t": "frame", "data": params.get("data", "")}))
                    if _LIVE.get("ws") is ws:
                        _beat()
                finally:
                    # Ack so Chrome sends the next frame, even if the send failed.
                    # A dead session (popup closed / screencast switched) is fine —
                    # keep pumping frames from the current one.
                    if sid is not None:
                        # A step running in a pane nobody watches
                        # goes ahead of the frame stream (bounded hold).
                        hold = _frame_ack_delay(headless, holder.get("viewer_left"),
                                                act_lock.locked())
                        if hold:
                            await _hold_frame_ack(hold, act_lock.locked)
                        try:
                            await sess.send("Page.screencastFrameAck", {"sessionId": sid})
                        except Exception:  # noqa: BLE001
                            pass

        async def _kb_probe(vis: float | None = None) -> None:
            # After a tap settles, tell the client whether the remote focus
            # landed on an editable field — only then should the phone
            # keyboard rise (it used to open on EVERY tap).
            await asyncio.sleep(0.12)
            c = holder.get("cdp")
            if c is None:
                return
            try:
                r = await c.send("Runtime.evaluate", {
                    "expression": _EDITABLE_JS, "returnByValue": True,
                })
                editable = bool((r.get("result") or {}).get("value"))
            except Exception:  # noqa: BLE001 — page mid-navigation; skip
                return
            try:
                await ws.send_text(json.dumps({"t": "kb", "on": editable}))
            except Exception:  # noqa: BLE001
                pass
            # FOCUS SCROLL: a phone tap carries ``vis``, the
            # share of the frame left visible once its keyboard is up. The
            # server lifts the focused field into that band ITSELF, the
            # moment the focus lands, instead of waiting for the client's
            # later "reveal", which only fires when the phone both detects
            # its keyboard AND still holds focus on the pane's hidden input.
            # When either failed (the thread composer took focus, a late or
            # missing visualViewport resize) the field stayed under the
            # keyboard. The client's reveal still runs as a correction.
            if not editable or vis is None:
                return
            try:
                r = await c.send("Runtime.evaluate", {
                    "expression": _reveal_js(vis), "returnByValue": True})
                res = (r.get("result") or {}).get("value")
            except Exception:  # noqa: BLE001 — page mid-navigation
                return
            try:
                await ws.send_text(json.dumps({
                    "t": "revealed", "auto": True,
                    **(res if isinstance(res, dict) else {"moved": False})}))
            except Exception:  # noqa: BLE001
                pass

        async def _viewer_left() -> None:
            """The human closed the pane while NEO holds the wheel.
            Closing the viewer does not stop the browser. Detach
            the viewer only: the session goes on HEADLESS — same page, same
            CDP session, a running pilot keeps going — and parks (never
            closes) once Neo has been idle for HEADLESS_IDLE_SECS, so a later
            step re-adopts it. The pane's pending save prompt stays, and the
            human reopening the pane displaces this headless session exactly
            like any second surface. The grace window still bounds it."""
            nonlocal ws
            old = ws
            ghost = _NullSocket(getattr(old, "app", None))
            ws = ghost
            holder["viewer_left"] = time.monotonic()
            if holder.get("control") != "neo":
                _set_control("neo")
            if live_rec is not None and live_rec.get("ws") is old:
                live_rec["ws"] = ghost
            if task_number:
                for drv in (_PANE_SESSIONS.get((int(task_number), platform)),
                            _PANE_DRIVERS.get(int(task_number))):
                    if drv is not None and drv.get("ws") is old:
                        drv["ws"] = ghost
            log.info("browser-pane: viewer closed while Neo drives; session stays "
                     "up headless task=%s platform=%s", task_number, platform)
            try:
                await old.close()
            except Exception:  # noqa: BLE001
                pass

            async def _watch() -> None:
                left = holder["viewer_left"]
                while ws is ghost and not holder.get("ended"):
                    await asyncio.sleep(HEADLESS_TICK_SECS)
                    if holder.get("ended"):
                        return
                    if time.monotonic() - left >= _grace_secs():
                        holder["explicit_close"] = True
                        await ghost.close()
                        return
                    idle = time.monotonic() - float(holder.get("last_input") or left)
                    if not act_lock.locked() and idle >= HEADLESS_IDLE_SECS:
                        await ghost.close()  # reads as a disconnect: park
                        return
            t = asyncio.create_task(_watch())
            _HEADLESS_TASKS.add(t)
            t.add_done_callback(_HEADLESS_TASKS.discard)

        async def recv_input() -> None:
            while True:
                raw = await ws.receive_text()
                # Anything at all from the client proves this window is still
                # being watched, which is what keeps a takeover from treating
                # an idle session as abandoned.
                if _LIVE.get("ws") is ws:
                    _beat()
                try:
                    msg = json.loads(raw)
                except Exception:  # noqa: BLE001
                    continue
                t = msg.get("t")
                if t == "ping":
                    # Liveness only — the beat above is the whole point.
                    continue
                if task_number and requester and t in ("switch_tab", "close_tab", "tabs"):
                    # The pane's tab strip: the human picks or
                    # closes one of the THREAD's tabs; never anyone else's.
                    holder["last_input"] = time.monotonic()
                    tid = str(msg.get("id") or "")[:128]
                    if t == "switch_tab" and tid:
                        code, out = await _switch_tab(tid)
                        if code != 200:
                            await ws.send_text(json.dumps({"t": "notice", "msg": {
                                "tab_gone": "That tab is gone (closed in Chrome).",
                                "tab_on_other_browser": "That tab is on another computer.",
                            }.get(out.get("error"), "That tab isn't available.")}))
                    elif t == "close_tab" and tid:
                        await close_tab(task_number, requester, tid, "closed_by_human")
                    else:
                        await ws.send_text(json.dumps(_tab_payload(
                            task_number, requester,
                            _drv_dev(_PANE_SESSIONS.get((task_number, platform))) or None)))
                    continue
                if t == "close" and not headless and not holder.get("viewer_left") \
                        and holder.get("control") == "neo":
                    await _viewer_left()
                    continue
                if t == "close":
                    # The human closed the pane on purpose: close the tab it
                    # shows now instead of parking it for the grace window.
                    # The thread's OTHER tabs stay: if one is in
                    # this browser the session hands over and parks with it.
                    tid = holder.get("tab_id")
                    sibs = [r for r in _tabs.listing(task_number or 0, requester or "")
                            if r["id"] != tid
                            and _here(_tabs.get(task_number, requester, r["id"]))]
                    if tid and sibs and (await _switch_tab(sibs[-1]["id"]))[0] == 200:
                        old = await _page_by_target(context, tid)
                        if old is not None:
                            try:
                                await old.close()
                            except Exception:  # noqa: BLE001
                                pass
                        _forget_tab(task_number, tid, "explicit_close")
                        _LAST_FRAME.pop((int(task_number), tid), None)
                        return
                    holder["explicit_close"] = True
                    return
                if t == "save" and web:
                    # The pane browses; it never captures a sign-in. Say so
                    # rather than dropping the tap on the floor.
                    await ws.send_text(json.dumps({
                        "t": "saved", "ok": False, "error": "web_pane",
                        "msg": "This tab isn't tied to a connection, so there "
                               "is no sign-in to save. Tell Neo in the thread."}))
                    continue
                if t == "save" and _opened_by_a_task(ws):
                    # Keeping a sign-in is the person's act, like the capture
                    # route: a task's browser may hold any account at all.
                    await ws.send_text(json.dumps({
                        "t": "saved", "ok": False, "error": "human_only",
                        "msg": "Only a person can save this sign-in, from the "
                               "window it is open in."}))
                    continue
                if t == "save":
                    await _state("verifying",
                                 message=f"Checking the {label} session…")
                    status = await _capture_save(
                        context, platform, sb, requester, bool(msg.get("force")), of_app)
                    if not status.get("ok"):
                        await ws.send_text(json.dumps({"t": "saved", **status}))
                        # Not signed in yet — this is NOT a failure, it is the
                        # same hand-back as before. Reporting it as failed
                        # would bounce the wizard down the ladder while the
                        # human is still mid-login.
                        await _state(
                            "needs_human", reason="sign_in",
                            message=(status["msg"] if status.get("error") in ("app_deleted", "busy")
                                     else f"Neo can't see a signed-in {label} "
                                     "session yet. Finish signing in."),
                        )
                        continue
                    captured["ok"] = True
                    if used_desktop:
                        _pin_capture_device(platform, requester, device)
                    await _state("connected", account=requester,
                                 message=f"{label} is connected.")
                    if task_number:
                        # NOTE: do not rebind ``label`` here. It is set
                        # once at the top of _run_session; assigning it in
                        # this nested function would make every read of it
                        # above a local, and the "verifying" line two
                        # branches up would raise UnboundLocalError on
                        # every save.
                        posted = await asyncio.to_thread(
                            _auto_resume_task, ws.app, label, task_number,
                            requester)
                    else:
                        # No task rode the stream URL (the connect card
                        # never sends one) — find the asking task by its
                        # own connect card instead.
                        await asyncio.to_thread(
                            _notify_connected, ws.app, platform, sb,
                            requester)
                        posted = None
                    # The pane shows this: say whether the thread was told.
                    await ws.send_text(json.dumps(
                        {"t": "saved", **status, "posted": posted}))
                    return  # session captured — end cleanly
                elif t == "reload":
                    try:
                        await holder["page"].reload(wait_until="domcontentloaded", timeout=45000)
                    except Exception:  # noqa: BLE001
                        pass
                elif t in ("back", "forward"):
                    try:
                        await _nav_step(-1 if t == "back" else 1)
                    except Exception:  # noqa: BLE001
                        pass
                    _push_nav_soon()
                elif t == "history_go":
                    # Only an entry the clipped list actually offered — never
                    # an arbitrary id, which could reach behind the floor.
                    c = holder.get("cdp")
                    p = holder.get("page")
                    if c is not None and p is not None:
                        st = await _nav_state(c, nav_floor.get(id(p)))
                        ids = {e["id"] for e in (st or {}).get("entries", [])}
                        if msg.get("id") in ids:
                            try:
                                await c.send("Page.navigateToHistoryEntry",
                                             {"entryId": msg.get("id")})
                            except Exception:  # noqa: BLE001
                                pass
                    _push_nav_soon()
                elif t == "goto":
                    target = _normalize_nav_url(str(msg.get("url") or ""))
                    err = None
                    if target is None:
                        err = "That isn't a web address this browser can open."
                    elif not used_desktop and await asyncio.to_thread(
                            _host_is_internal, urlparse(target).hostname or ""):
                        err = "Internal and private network addresses can't be opened here."
                    if err:
                        await ws.send_text(json.dumps({"t": "nav_error", "message": err}))
                        await _push_nav()
                        continue
                    holder["last_input"] = time.monotonic()
                    try:
                        await holder["page"].goto(target, wait_until="commit", timeout=45000)
                    except Exception:  # noqa: BLE001 — the page shows its own error
                        pass
                    _push_nav_soon()
                elif t == "nav":
                    await _push_nav()
                elif t == "home":
                    try:
                        await holder["page"].goto(login_url, wait_until="domcontentloaded", timeout=45000)
                    except Exception:  # noqa: BLE001
                        pass
                elif t == "vault_signin":
                    # ONE TAP: username → Enter → password →
                    # Enter → authenticator code. Same plaintext path as
                    # vault_fill below; runs as its own task so a slow login
                    # page never blocks this input loop.
                    prev = holder.get("signin_task")
                    if prev is not None and not prev.done():
                        prev.cancel()
                    holder["signin_task"] = asyncio.create_task(_signin(
                        str(msg.get("username") or ""), str(msg.get("password") or "")))
                elif t == "vault_card_fill":
                    async def _card(eid: str) -> None:
                        res = await _pane_card_fill(ws.app, requester, eid,
                                                    lambda: holder.get("page"))
                        try:
                            await ws.send_text(json.dumps({"t": "card_fill_result", **res}))
                        except Exception:  # noqa: BLE001
                            pass
                    holder["last_input"] = time.monotonic()
                    asyncio.create_task(_card(str(msg.get("entry_id") or "")))
                elif t == "files":
                    holder["last_input"] = time.monotonic()
                    await ws.send_text(json.dumps(await _pane_deliver_files(holder, msg)))
                elif t == "files_cancel":
                    holder.pop("file_chooser", None)
                elif t == "vault_otp":
                    fut = holder.get("otp_fut")
                    if fut is not None and not fut.done():
                        fut.set_result(str(msg.get("code") or ""))
                elif t == "cred_reply":
                    edits = msg.get("edits")
                    await _cred_send(await cred_watch.reply(
                        str(msg.get("id") or ""), str(msg.get("choice") or ""),
                        edits=edits if isinstance(edits, dict) else None))
                elif t == "cred_peek":
                    # The eye on the save bar's Details view: this offer's
                    # own pending plaintext, back to THIS human socket only.
                    await _cred_send(cred_watch.peek(str(msg.get("id") or "")))
                elif t == "cred_undo":
                    await _cred_send(await cred_watch.undo(str(msg.get("id") or "")))
                elif t == "cred_totp_add":
                    # "Add authenticator" on the card: the site's setup key or
                    # otpauth URI, for the page this session is showing.
                    p_ = holder.get("page")
                    await _cred_send(await cred_watch.add_totp(
                        getattr(p_, "url", "") or "", str(msg.get("value") or "")))
                elif t == "control":
                    _set_control("neo" if msg.get("who") == "neo" else "you")
                    await _send_control()
                elif _human_input_blocked(t, holder.get("control")):
                    # Neo has the wheel: the human's taps would fight its
                    # clicks. The pane shows "Take over" for exactly this.
                    continue
                elif t in ("reveal", "kb_done"):
                    # Keyboard up: lift the focused field into view (above).
                    c = holder.get("cdp")
                    if c is None:
                        continue
                    expr = _reveal_js(msg.get("vis") or 1.0) if t == "reveal" else _KB_DONE_JS
                    try:
                        r = await c.send("Runtime.evaluate", {
                            "expression": expr, "returnByValue": True})
                        res = (r.get("result") or {}).get("value")
                    except Exception:  # noqa: BLE001 — page mid-navigation
                        res = None
                    if t == "reveal":
                        holder["last_input"] = time.monotonic()
                        try:
                            await ws.send_text(json.dumps({
                                "t": "revealed", **(res if isinstance(res, dict) else {"moved": False})}))
                        except Exception:  # noqa: BLE001
                            pass
                elif t == "vault_fill":
                    await asyncio.to_thread(_bglue.note_human_input,
                                            holder.get("tab_id"), True)
                    # The client already fetched the plaintext over the
                    # sanctioned /api/vault/{id}/reveal hop (same auth
                    # session as this socket) — this is the same plaintext
                    # path a human's own typed password already rides
                    # (the "txt" branch below), not a new trust boundary.
                    page = holder.get("page")
                    cdp = holder.get("cdp")
                    username = str(msg.get("username") or "")
                    password = str(msg.get("password") or "")
                    filled_user = filled_pass = False
                    if page is not None:
                        if username:
                            filled_user = await _autofill_field(page, cdp, "username", username)
                        if password:
                            filled_pass = await _autofill_field(page, cdp, "password", password)
                    # Multi-step logins (Apple, Google, Microsoft) show ONE
                    # field per page: filling either half is a success the
                    # client words as "continue, then Fill again".
                    await ws.send_text(json.dumps({
                        "t": "fill_result",
                        "ok": filled_user or filled_pass,
                        "filled_username": filled_user, "filled_password": filled_pass,
                        "had_username": bool(username), "had_password": bool(password),
                    }))
                    asyncio.create_task(_kb_probe())
                else:
                    holder["last_input"] = time.monotonic()
                    if (t == "txt" or (t == "m" and msg.get("a") == "down")) and \
                            time.monotonic() - float(holder.get("_broker_human") or 0) > 5:
                        # The human's own hand — the broker never
                        # sweeps this tab while it is recent, and typing into
                        # it makes it a signed-in session a turn may not
                        # reload or navigate away from without their tap.
                        holder["_broker_human"] = time.monotonic()
                        await asyncio.to_thread(_bglue.note_human_input,
                                                holder.get("tab_id"), t == "txt")
                    await _dispatch_input(holder["cdp"], msg, holder["vw"], holder["vh"])
                    if t == "m" and msg.get("a") == "up":
                        asyncio.create_task(_kb_probe(_tap_vis(msg)))

        async def probe_human() -> None:
            """Watch what the page is asking the human for, and say it.

            The whole point of the connect wizard is that Neo drives until it
            genuinely cannot, then hands back with an explicit ask. That beat
            is THIS: the page changed to a 2FA interstitial or a CAPTCHA, and
            the surface should now say so in words instead of showing an
            unexplained browser. Only transitions are reported, so a steady
            login page emits one event, not one every tick.
            """
            last: str | None = None
            last_url: str | None = None
            while True:
                await asyncio.sleep(_PROBE_INTERVAL_S)
                c = holder.get("cdp")
                if c is None:
                    continue
                try:
                    r = await c.send("Runtime.evaluate", {
                        "expression": _PROBE_JS, "returnByValue": True,
                    })
                    probe = (r.get("result") or {}).get("value")
                except Exception:  # noqa: BLE001 — tab navigating/closing
                    continue
                if not isinstance(probe, dict):
                    continue
                # Riding the same 2.5s sample _PROBE_JS already takes — no
                # extra CDP round-trip just to tell the vault picker which
                # site it's looking at now (sign-in wanders across hosts).
                url = str(probe.get("url") or "")
                if url and url != last_url:
                    last_url = url
                    try:
                        await ws.send_text(json.dumps({"t": "url", "url": url}))
                    except Exception:  # noqa: BLE001
                        pass
                    await _push_nav()
                    _note_pane(task_number, requester, platform, url=url)
                # Tell the pane whether this page wants a sign-in (one-tap
                # "Sign in as …") or shows card fields ("Fill card") — in the
                # web pane AND a connect-card sign-in. Sent on change only.
                try:
                    from neo.web.vault_signin import page_state
                    ls = await page_state(holder.get("page"))
                except Exception:  # noqa: BLE001
                    ls = None
                if ls is not None and ls != holder.get("login_state"):
                    holder["login_state"] = ls
                    try:
                        await ws.send_text(json.dumps({"t": "login", **ls}))
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    from neo.web import vault_card as _vc
                    pay = _vc.public_state(await _vc.scan(holder.get("page")))
                except Exception:  # noqa: BLE001
                    pay = None
                if pay is not None and pay != holder.get("payment_state"):
                    holder["payment_state"] = pay
                    try:
                        await ws.send_text(json.dumps({"t": "payment", **pay}))
                    except Exception:  # noqa: BLE001
                        pass
                if web:
                    continue
                reason = _classify_human(probe, login_url)
                if reason == last:
                    continue
                last = reason
                await _state(
                    "needs_human", reason=reason,
                    message=_HUMAN_COPY.get(reason, _HUMAN_COPY["sign_in"]).format(app=label),
                )

        def _page_url_now() -> str | None:
            p = holder.get("page")
            try:
                return p.url if p is not None else None
            except Exception:  # noqa: BLE001 — a closing page
                return None

        async def _pilot_status_line(stage: str, msg: str) -> None:
            try:
                await ws.send_text(json.dumps({
                    "t": "signin_result", "stage": stage,
                    "ok": stage not in _PILOT_NOT_OK, "msg": str(msg)[:200]}))
            except Exception:  # noqa: BLE001
                pass

        if task_number:
            # The web pane AND a connect-card sign-in: a turn sees and steers
            # either, scoped to this requester, behind the same human wheel.
            _register_pane_session(task_number, platform, {
                "requester": requester, "act": _pane_act, "pilot": _pane_pilot,
                "ws": ws, "platform": platform,
                # The thread's tabs: which one this shows, how to
                # move it, how to close one, and whether a tab lives here.
                "tab": lambda: holder.get("tab_id"), "switch": _switch_tab,
                "new_tab": _open_tab,
                "close_tab": _close_tab_here, "here": _here,
                # {target id: {url, title}}, each read off ITS OWN page.
                "tab_info": _tab_info, "tab_urls": _tab_urls,
                # Who holds the wheel on THIS session, read live (
                # status said "neo" off a stale note while the step landed on
                # a connect-card session the human was driving).
                "control": lambda: holder.get("control") or "you",
                # Where this session's page is (a read; one task's wall
                # watcher polls it) and a line into the pane's status strip.
                "url": _page_url_now, "pilot_status": _pilot_status_line,
                # Which browser this session streams (pane_status's device).
                "runtime": runtime_now, "device_id": dev_now, "device": dev_label,
                # RC-3: is the Playwright browser behind this session still
                # connected? A relay swap leaves a cached dead one.
                "alive": lambda: _browser_connected(browser)})
            await _broadcast_tabs(task_number, requester)
        born = float((resumed or desk_resume or {}).get("parked_at") or 0) or None

        async def headless_watch() -> None:
            # A headless session ends when the human's grace runs out (and
            # then closes for good) or after a quiet spell (and parks again).
            while True:
                await asyncio.sleep(HEADLESS_TICK_SECS)
                if born is not None and _now() - born >= _grace_secs():
                    holder["explicit_close"] = True
                    log.info("browser-pane headless: grace expired task=%s", task_number)
                    return
                if (not act_lock.locked() and time.monotonic()
                        - float(holder.get("last_input") or 0) >= HEADLESS_IDLE_SECS):
                    return

        pumper = asyncio.create_task(pump_frames())
        receiver = asyncio.create_task(recv_input())
        prober = asyncio.create_task(probe_human())
        watched = {pumper, receiver, prober}
        if headless:
            watched.add(asyncio.create_task(headless_watch()))
        done, pending = await asyncio.wait(
            watched,
            timeout=MAX_SESSION_SECONDS,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        # Surface a receiver error (other than a clean disconnect) for the log.
        for task in done:
            exc = task.exception()
            if exc and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                log.warning("browser-session task error: %r", exc)
    finally:
        if isinstance(locals().get("holder"), dict):
            holder["ended"] = True
        cw = holder.get("cred_watch") if isinstance(locals().get("holder"), dict) else None
        if cw is not None:
            # A dropped socket parks the pane: its pending prompt waits for
            # the reconnect (bounded by OFFER_TTL). So does a finished
            # connect-card capture ("I'm signed in" ends this socket, and the
            # pane reconnects with the Save bar still up). Only an explicit
            # close forgets every pending plaintext now.
            cw.drop(keep=(pane_key is not None
                          and not holder.get("explicit_close")
                          and not (live_rec or {}).get("explicit")))
        # Displaced by a newer session of this pane (a device switch, a second
        # surface)? Its note is the successor's now: don't mark it not-live.
        superseded = (pane_key is not None
                      and _LIVE_PANES.get(pane_key) not in (None, live_rec))
        if not superseded:
            _note_pane(task_number, requester, platform, live=False)
        _drop_pane_session(task_number, platform, ws)
        parked = False
        keep_at = ({"keep_parked_at": (resumed or desk_resume or {}).get("parked_at")}
                   if headless else {})
        origin_start = (resumed or desk_resume or {}).get("start_url") or login_url
        if (pane_key is not None and not used_desktop and context is not None
                and not captured["ok"]  # a saved sign-in is DONE: close it
                and not holder.get("explicit_close")
                and not (live_rec or {}).get("explicit")):
            # SERVER pane, socket dropped: PARK, don't close.
            keep = holder.get("page")
            try:
                if keep is None or keep.is_closed():
                    keep = page
                alive = keep is not None and not keep.is_closed()
            except Exception:  # noqa: BLE001
                alive = False
            if alive:
                c = holder.pop("cdp", None)
                if c is not None:
                    try:
                        await c.send("Page.stopScreencast")
                        await c.detach()
                    except Exception:  # noqa: BLE001
                        pass
                lst = holder.get("popup_listener")
                if lst is not None:
                    try:
                        context.remove_listener("page", lst)
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    url_now = keep.url
                except Exception:  # noqa: BLE001
                    url_now = ""
                await _park_pane(pane_key, {
                    "pw": pw, "browser": browser, "context": context,
                    "page": keep, "url": url_now,
                    "start_url": origin_start, **keep_at,
                    "tab_id": holder.get("tab_id"),
                    "nav_floor_id": (locals().get("nav_floor") or {}).get(id(keep)),
                })
                if not superseded:
                    _note_pane(task_number, requester, platform, parked=True, url=url_now)
                parked = True
        elif (pane_key is not None and used_desktop and not captured["ok"]
                and holder.get("target_id")
                and not holder.get("explicit_close")
                and not (live_rec or {}).get("explicit")):
            # BRIDGE pane, socket dropped: the tab stays open in the human's
            # Chrome (as before); now its target id is parked too, so a turn
            # can keep driving it and a reconnect re-adopts THAT tab.
            try:
                url_now = (holder.get("page") or page).url
            except Exception:  # noqa: BLE001
                url_now = ""
            await _park_pane(pane_key, {
                "desktop": True, "device_id": (device or {}).get("device_id"),
                "target_id": holder["target_id"], "url": url_now,
                "start_url": origin_start, **keep_at,
                "tab_id": holder.get("tab_id"),
                "nav_floor_id": (locals().get("nav_floor") or {}).get(
                    id(holder.get("page") or page)),
            })
            if not superseded:
                _note_pane(task_number, requester, platform, parked=True, url=url_now)
        if live_rec is not None:
            if _LIVE_PANES.get(pane_key) is live_rec:
                _LIVE_PANES.pop(pane_key, None)
            live_rec["done"].set()
        tid_end = holder.get("tab_id") if isinstance(locals().get("holder"), dict) else None
        if task_number and tid_end and not parked and (
                captured["ok"] or holder.get("explicit_close")
                or (live_rec or {}).get("explicit") or not used_desktop):
            # The thread's tab ends with the session: a finished sign-in, an
            # explicit close, or a server browser being torn down. A bridge
            # tab whose socket merely dropped stays the thread's (parked).
            # A tab let go of (it shows Neo's own page) is never closed.
            let_go = tid_end in ((live_rec or {}).get("let_go") or ())
            if used_desktop and not captured["ok"] and not let_go:
                try:
                    tp = holder.get("main") or page
                    if tp is not None and not tp.is_closed():
                        await tp.close()  # Neo's own window, never a human tab
                except Exception:  # noqa: BLE001
                    pass
            if not let_go:
                _forget_tab(task_number, tid_end,
                            holder.get("closed_tab") or ("signed_in" if captured["ok"]
                                                         else "explicit_close"))
            _LAST_FRAME.pop((int(task_number), tid_end), None)
            # Its popups end with it, like every other tab of the run.
            for ptid in list(popup_tids):
                if ptid == tid_end or _tabs.get(task_number, requester or "", ptid) is None:
                    continue
                if used_desktop and not captured["ok"]:
                    pg = tid_pages.get(ptid)
                    try:
                        if pg is not None and not pg.is_closed():
                            await pg.close()
                    except Exception:  # noqa: BLE001
                        pass
                _forget_tab(task_number, ptid, "opener_closed")
                _LAST_FRAME.pop((int(task_number), ptid), None)
            try:
                await _broadcast_tabs(task_number, requester)
            except Exception:  # noqa: BLE001
                pass
        if not parked:
            # DESKTOP session: it's the owner's REAL Chrome — never close his context or
            # browser (that'd kill his tabs). Close only the page we opened, then
            # disconnect. VPS session: tear the launched browser fully down.
            if used_desktop and not captured["ok"]:
                # UNFINISHED sign-in: leave the tab and any SSO popup EXACTLY where
                # the human left them. Closing them used to be the cleanup, which
                # meant navigating back to Neo (or a web app restart) destroyed a
                # half-done 2FA — the user's own browser threw their work away.
                # A later reconnect adopts this same tab; nothing accumulates,
                # because adoption reuses it rather than opening another.
                try:
                    if browser:
                        await browser.close()  # over-CDP: disconnects, doesn't quit Chrome
                except Exception:  # noqa: BLE001
                    pass
            elif used_desktop:
                # Close any SSO popups we followed, then our own tab — never the
                # user's context (their real Chrome tabs live there).
                for extra in list(popups):
                    try:
                        if not extra.is_closed():
                            await extra.close()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    if page:
                        await page.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    if browser:
                        await browser.close()  # over-CDP: disconnects, doesn't quit Chrome
                except Exception:  # noqa: BLE001
                    pass
            else:
                for closer in (context, browser):
                    try:
                        if closer:
                            await closer.close()
                    except Exception:  # noqa: BLE001
                        pass
            if pw:
                try:
                    await pw.stop()
                except Exception:  # noqa: BLE001
                    pass


def _worker_tab(task_number: int | None, who: str | None,
                platform: str | None = None) -> str | None:
    """The tab NEO is driving in this thread right now, or None: the tab of a
    live HEADLESS session (a job's ``neo pane`` steps, a pilot), else a
    background pilot's own tab while it still exists. A human-held pane is
    not "the worker's" — the person is already looking at it."""
    if not (task_number and who):
        return None
    drv = _pane_driver(int(task_number), who, platform)
    if drv and getattr(drv.get("ws"), "headless", False) and callable(drv.get("tab")):
        try:
            tid = drv["tab"]()
        except Exception:  # noqa: BLE001 — a dying session has no tab
            tid = None
        if tid and _tabs.get(int(task_number), who, tid) is not None:
            return str(tid)
    run = _BG_PILOTS.get((int(task_number), who)) or {}
    tid = run.get("tab")
    if tid and _tabs.get(int(task_number), who, tid) is not None:
        return str(tid)
    return None


def _open_tab_for(task_number: int | None, who: str | None, platform: str,
                  runtime: str, tab_q: str | None) -> tuple[str | None, str]:
    """``(want_tab, runtime)`` for a pane socket. ``tab_q`` (the
    ``?tab=`` a card or the header passed) wins when it is the requester's
    OWN tab in this thread — never another person's, never another
    thread's — and the tab's browser decides where the pane runs, so the
    runtime becomes "auto" (which follows the bound tab). An unknown tab is
    ignored, not an error: the pane opens the way it would without it.
    Auto with no tab follows the tab a worker is driving right now."""
    tid = (tab_q or "").strip()[:128]
    if tid and task_number and who:
        rec = _tabs.get(int(task_number), who, tid)
        if rec is not None and (rec.get("platform") or WEB_PLATFORM) == platform:
            return str(rec["id"]), "auto"
    if runtime in (None, "", "auto") and platform == WEB_PLATFORM:
        drv_tab = _worker_tab(task_number, who, platform)
        if drv_tab:
            return drv_tab, "auto"
    return None, runtime


def _computer_word(user_agent: str) -> str:
    """"Mac" for a Mac's own browser, else "computer". An iPad in desktop mode
    sends a Mac's user agent and can't be told apart here."""
    return "Mac" if "Macintosh" in (user_agent or "") else "computer"


@router.websocket("/ws/browser-session/{platform}")
async def browser_session_ws(ws: WebSocket, platform: str) -> None:
    # Session cookie is loaded by SessionMiddleware for websocket scopes too.
    user = ws.session.get("user") if hasattr(ws, "session") else None
    sb = _social_browser()
    await ws.accept()
    from neo.web.origin_guard import origin_ok as _origin_ok
    if not _origin_ok(ws.headers):
        # A page on another origin (an app subdomain is the
        # same SITE, so the lax cookie rides) must not drive this browser.
        log.warning("browser-session ws refused: Origin %r", ws.headers.get("origin"))
        await ws.send_text(json.dumps({"t": "error", "retry": False,
                                       "msg": "This page can't open a browser session."}))
        await ws.close(code=4403)
        return
    if not user:
        await ws.send_text(json.dumps({"t": "error", "msg": "Not signed in."}))
        await ws.close()
        return
    start_url = None
    if platform == WEB_PLATFORM:
        start_url = _web_start_url(ws.query_params.get("url"))
        if not start_url:
            await ws.send_text(json.dumps({"t": "error", "retry": False,
                                           "msg": "That link can't be opened here."}))
            await ws.close()
            return
    elif platform not in sb.PLATFORMS:
        await ws.send_text(json.dumps({"t": "error", "msg": f"Unknown platform {platform!r}."}))
        await ws.close()
        return
    if _bglue.from_turn(ws):
        # This stream is the person's own hands: their clicks, their passwords.
        # A turn has POST /api/browser-pane/<task>/act, where each step is checked.
        await ws.send_text(json.dumps({"t": "error", "retry": False,
                                       "msg": "A turn can't open this. Use neo pane."}))
        await ws.close(code=4403)
        return
    task_q = ws.query_params.get("task") or ""
    task_number = int(task_q) if task_q.isdigit() else None
    runtime = (ws.query_params.get("runtime") or "auto")[:80]
    # ?cs=<connect session id>: ties this stream to a Connect wizard attempt
    # so every transition below is reported where the wizard can render it.
    connect_sid = (ws.query_params.get("cs") or "")[:64] or None
    requester = _session_email(ws)
    # ?takeover=1: the user TAPPED "open here instead" on a busy refusal.
    # Only a human tap ever sets it — no client retries with it — so it can
    # displace another of their windows without reopening the eviction loop.
    takeover = (ws.query_params.get("takeover") or "") == "1"
    # ?tab=<id>: open THE tab a worker is driving (the needs-you card, the
    # header button): a worker's browser and the one a user opens here are
    # one and the same. The tab names
    # its browser, so it overrides any runtime. With no tab, Auto still
    # follows a worker that is driving this pane right now.
    want_tab, runtime = _open_tab_for(task_number, requester, platform,
                                      runtime, ws.query_params.get("tab"))
    # ?newtab=1: a link the human clicked in the thread. One shot
    # from the SPA; it opens a NEW tab and never navigates an existing one.
    new_tab = platform == WEB_PLATFORM and (ws.query_params.get("newtab") or "") == "1"
    tab_rec = (_tabs.get(task_number, requester, want_tab) if want_tab
               else (_tabs.current(task_number, requester, platform)
                     if task_number and requester and runtime == "auto"
                     and _parked_for(task_number, requester, platform) is None
                     else None))
    # A desktop-bridge run drives Chrome on the user's OWN machine and costs
    # this server nothing, so it neither takes the slot nor waits for it.
    needs_server = _needs_server_browser(requester, runtime, task_number, platform,
                                         tab_rec=tab_rec)

    if needs_server and _SESSION_GATE.locked():
        # Reconnecting to YOUR OWN session for THE SAME SITE takes the slot
        # back. The incumbent is almost always a socket that died (phone
        # slept, the web app restarted) whose session is still holding the gate —
        # refusing the owner there turns one dropped frame into "start the
        # whole sign-in over". A DIFFERENT site of the same person is a
        # SECOND window, not a reconnect: displacing it is what produced the
        # eviction loop, so that only happens once the incumbent reads as
        # abandoned.
        incumbent = _LIVE.get("ws")
        if _may_take_over(requester, platform, consented=takeover):
            await _tell_elsewhere(incumbent)
            waited = 0.0
            while _SESSION_GATE.locked() and waited < _TAKEOVER_WAIT_SECS:
                await asyncio.sleep(0.1)
                waited += 0.1
        if _SESSION_GATE.locked():
            # Name the window that is holding the slot. "Another live browser
            # session is open" sent the user hunting; the label tells them
            # exactly which tab to close. retry=False stops the client's
            # auto-reconnect — retrying cannot win this one, and spinning on
            # it is indistinguishable from the bug this replaced.
            other = _LIVE.get("platform")
            other_label = ""
            try:
                other_label = (sb.PLATFORMS.get(other) or {}).get("label") or ""
            except Exception:  # noqa: BLE001
                pass
            if other_label:
                msg = (f"Your {other_label} browser window is live in another "
                       "tab. Close it, then tap Retry.")
            else:
                msg = ("Another live browser session is open. Close it, then "
                       "tap Retry.")
            # can_take_over: the holder is THIS user, so "open here
            # instead" is theirs to choose. Without it the refusal is a
            # dead end whenever the other window is on a device they are
            # not holding — which is most of the time.
            mine = bool(requester and _LIVE.get("user") == requester)
            if mine:
                msg += " Or open it here instead."
            await ws.send_text(json.dumps({
                "t": "busy", "msg": msg, "retry": False,
                "holder": other or "", "can_take_over": mine,
                "holder_label": other_label,
            }))
            await ws.close()
            return

    async with contextlib.AsyncExitStack() as stack:
        if needs_server:
            await stack.enter_async_context(_SESSION_GATE)
            _LIVE["user"], _LIVE["ws"] = requester, ws
            _LIVE["platform"] = platform
            _beat()
        try:
            await _run_session(ws, platform, sb, task_number,
                               requester=requester, runtime=runtime,
                               connect_sid=connect_sid,
                               # Ungated (bridge) sessions carry the stack so
                               # they can still take the slot if the bridge
                               # fails and they fall back to this server.
                               gate_stack=(None if needs_server else stack),
                               start_url=start_url, want_tab=want_tab,
                               new_tab=new_tab)
        except WebSocketDisconnect:
            pass
        except Exception as e:  # noqa: BLE001
            if ws.application_state != WebSocketState.CONNECTED:
                # The socket went away under a session that was still setting
                # up (a takeover closed it, or the user shut the tab). Every
                # send after that raises, and logging those as ERROR with a
                # traceback buried the one failure that WAS real under a wall
                # of noise. Not a fault: say so and unwind.
                log.info("browser-session: socket closed during setup "
                         "platform=%s (%s)", platform, e)
            else:
                log.exception("browser-session failed")
            if ws.application_state == WebSocketState.CONNECTED:
                try:
                    await ws.send_text(json.dumps({"t": "error", "msg": f"Browser session failed: {e}"}))
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if _LIVE.get("ws") is ws:
                _LIVE["user"], _LIVE["ws"] = None, None
                _LIVE["platform"], _LIVE["beat"] = None, 0.0
            await _close_ws_once(ws)


def register_router(app) -> None:
    app.include_router(router)
