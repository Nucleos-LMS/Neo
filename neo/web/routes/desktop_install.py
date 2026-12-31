"""``/static/desktop/install.sh`` + ``install.ps1`` — the desktop installers,
told which server they came from.

The one-liners (``curl -fsSL <origin>/static/desktop/install.sh | bash``)
run a script that has to download the app from, and point the app at, THIS
server. The scripts used to name one org's hostname; now they carry a
``__NEO_SERVER__`` placeholder and this route fills it with the instance's
public origin (``oauth_state.public_origin``: VULCAN_PUBLIC_URL / org setting
``public_base_url`` → the proxy's forwarded host → the request). The URL is
unchanged: these paths are inserted AHEAD of the ``/static`` mount.

The app files themselves are answered here too: a release only carries their
signed list, and ``neo.core.desktop_files`` gets and checks each one the first
time somebody needs it. Anything else under /static/desktop is still served
by StaticFiles.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from html import escape
from pathlib import Path

from fastapi import Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, PlainTextResponse,
                               Response)
from starlette.concurrency import run_in_threadpool
from starlette.routing import Route

from ..static_files import MultiStaticFiles, static_roots

log = logging.getLogger("neo.web.desktop_install")

from neo.core import desktop_files  # noqa: E402
from neo.core import paths as _paths  # noqa: E402

# Published desktop builds (archives, manifest, Neo-Setup.exe) are untracked
# and live under the data dir; the tracked installer scripts ship in the code
# tree. A published copy wins over the tracked one.
_DIR = _paths.runtime_static_dir() / "desktop"
_TRACKED_DIR = _paths.static_dir() / "desktop"
PLACEHOLDER = "__NEO_SERVER__"
_FILES = {"install.sh": "text/x-shellscript; charset=utf-8",
          "install.ps1": "text/plain; charset=utf-8"}


def _origin(request: Request) -> str:
    """The server the installer points a device at. The configured base,
    except after the Echo -> Neo rename: an ``echo.<org>`` base gives its
    ``neo.<org>`` twin when that is a configured alias, or when the request
    itself came in on the twin (nginx routed it here, so it IS this instance)
    — an installer must not write echo.<org> into a new device.
    """
    from ..oauth_state import public_origin
    from neo.release import desktop_local
    try:
        configured = desktop_local.public_base(probe=False)
    except Exception:  # noqa: BLE001 — unreadable settings: fall through
        configured = ""
    twin = desktop_local.neo_twin(configured)
    if twin:
        # The proxy's forwarded host (trusted: the app binds loopback only).
        headers = getattr(request, "headers", {}) or {}
        host = (headers.get("x-forwarded-host") or "").split(",")[0].strip()
        proto = (headers.get("x-forwarded-proto") or "https").split(",")[0].strip()
        if host and f"{proto}://{host}".lower() == twin.lower():
            return twin
    return public_origin(request, configured or None)


def _path(name: str) -> Path:
    """The served copy of ``name``: the published one, else the tracked one."""
    published = _DIR / name
    if published.is_file():
        return published
    return _TRACKED_DIR / name


def render(name: str, origin: str) -> str | None:
    path = _path(name)
    try:
        body = path.read_text(encoding="utf-8")
    except OSError:
        return None
    return body.replace(PLACEHOLDER, origin.rstrip("/"))


def _endpoint_for(fname: str):
    async def _endpoint(request: Request) -> Response:
        body = render(fname, _origin(request))
        if body is None:
            return PlainTextResponse("not found\n", status_code=404)
        return Response(body, media_type=_FILES[fname],
                        headers={"Cache-Control": "no-store"})
    return _endpoint


# An app or script waits this long for a download to finish before it is told
# to come back (the app looks again by itself; the install scripts loop).
HOLD_SECS = 45
MAX_HELD = 20  # at once; anyone after that is told to come back right away
_held = 0
_TEXTS = {"manifest.json": "application/json", "manifest.json.sig": "text/plain",
          desktop_files.BUILD_INFO: "application/json"}


def _first(*names: str) -> str | None:
    """The first of ``names`` this server can give: put in place on it, else
    one the running release has or lists."""
    own = (_DIR / "manifest.json").is_file()
    for n in names:
        if (_DIR / n).is_file() or (not own and desktop_files.offered(n)):
            return n
    return None


def _json(name: str) -> dict:
    try:
        raw = ((_DIR / name).read_bytes() if (_DIR / "manifest.json").is_file()
               or (_DIR / name).is_file() else desktop_files.offered_text(name))
        d = json.loads(raw or b"{}")
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def availability() -> dict:
    """Which desktop downloads THIS instance can actually serve.

    The web app offered ``curl …/install.sh | bash``
    and an ``Echo-Setup.exe`` link on every instance, and on every instance
    but the publisher's the app archives did not exist — a 404 halfway
    through someone's install. The SPA reads this and hides what is missing.
    The mac/win flags mirror what install.sh / install.ps1 fetch (Neo-*
    first, the pre-0.7.0 Echo-* names as the fallback they also take); a file
    NAME handed to the SPA to link is always a Neo-* one."""
    mac_arm = _first("Neo-mac-AppleSilicon.tgz", "Echo-mac-AppleSilicon.tgz")
    mac_x64 = _first("Neo-mac-Intel.tgz", "Echo-mac-Intel.tgz")
    # The one-click macOS download. A signed Neo.app
    # in a .zip, described by desktop-build.json (publish_desktop.sh). The
    # Gatekeeper "Open Anyway" steps show while the build is not notarized;
    # no build info (an older build) means show them: it is the safe default.
    info = _json(desktop_files.BUILD_INFO)

    def win(*names: str) -> str | None:
        """Windows builds a release only lists are offered once the release
        says its Windows installer is signed. Until then the pages say
        "coming soon". Files put in place on this server still count."""
        if info.get("windows_signed") is True:
            return _first(*names)
        return next((n for n in names if (_DIR / n).is_file()), None)

    win_tgz = win("Neo-windows-x64.tgz", "Echo-windows-x64.tgz")
    return {
        "mac": bool((mac_arm or mac_x64) and _path("install.sh").is_file()),
        "mac_arm64": bool(mac_arm),
        "mac_x64": bool(mac_x64),
        "win": bool(win_tgz and _path("install.ps1").is_file()),
        # Neo-* only (Avery: the apps "can't still say echo").
        # Echo-Setup.exe stays on disk for links pasted before 0.7.0, but it
        # is never OFFERED: on the publisher it was a stale 0.6.5 Echo build,
        # and a Windows install made from it keeps Echo.exe for good.
        "win_installer": win("Neo-Setup.exe"),
        "version": _json("manifest.json").get("version"),
        "mac_zip_arm64": _first("Neo-mac-AppleSilicon.zip"),
        "mac_zip_x64": _first("Neo-mac-Intel.zip"),
        "mac_gatekeeper_steps": info.get("gatekeeper_steps") is not False,
    }


async def _availability_endpoint(request: Request) -> Response:
    def look() -> dict:
        desktop_files.tidy_once()
        return availability()
    return JSONResponse(await run_in_threadpool(look), headers={"Cache-Control": "no-store"})


def _mb(n: int) -> str:
    return f"{n / 1e6:.0f} MB"


def _message(a: desktop_files.Answer, name: str) -> tuple[str, str]:
    """(headline, sentence) for the page or line a person sees."""
    if a.state == "downloading":
        return ("Still downloading",
                f"This server is getting {name} for the first time: "
                f"{_mb(a.done)} of {_mb(a.total)} so far.")
    if a.state == "ready":
        return "Your download has started", f"{name} is in your browser's downloads."
    if a.state == "failed":
        when = (f"in {a.retry_in} seconds" if a.retry_in < 120
                else f"in {a.retry_in // 60 + 1} minutes" if a.retry_in < 7200
                else f"in {a.retry_in // 3600 + 1} hours")
        return "Download failed", f"{a.reason[:1].upper()}{a.reason[1:]}. Try again {when}."
    return "Not available for this server", f"This server does not have {name}."


_PAGE_CSS = """
body{font:16px/1.5 system-ui,sans-serif;margin:0;display:grid;place-items:center;min-height:100vh;
background:#fff;color:#1a1a1a}main{max-width:26rem;padding:1.5rem}h1{font-size:1.4rem;margin:0 0 .5rem}
progress{width:100%;margin:1rem 0}a{color:inherit}
@media (prefers-color-scheme:dark){body{background:#161616;color:#eee}}
"""
# The app-wide policy blocks inline styles, so this page names its own by hash
# and allows nothing else: no script, no outside address.
_PAGE_CSP = ("default-src 'none'; style-src 'sha256-"
             + base64.b64encode(hashlib.sha256(_PAGE_CSS.encode()).digest()).decode()
             + "'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">{refresh}
<title>{title}</title><style>{css}</style></head><body><main><h1>{title}</h1><p>{text}</p>{more}
<p><a href="/">Back to Neo</a></p></main></body></html>"""


def _page(a: desktop_files.Answer, name: str) -> Response:
    title, text = _message(a, name)
    refresh = more = ""
    if a.state == "downloading":
        refresh = '<meta http-equiv="refresh" content="3;url=?wait=1">'
        more = (f'<progress max="{a.total}" value="{a.done}"></progress>'
                "<p>Your download starts by itself when it is ready. "
                "You can close this page after that.</p>")
    elif a.state == "ready":  # end the wait on a page that says so, then hand it over
        refresh = f'<meta http-equiv="refresh" content="0;url=/static/desktop/{escape(name)}">'
        more = f'<p><a href="/static/desktop/{escape(name)}">Download again</a></p>'
    elif a.state == "failed":
        more = f'<p><a href="/static/desktop/{escape(name)}">Try again</a></p>'
    return HTMLResponse(_PAGE.format(title=escape(title), text=escape(text), refresh=refresh,
                                     more=more, css=_PAGE_CSS),
                        status_code=404 if a.state == "unavailable" else 200,
                        headers={"Cache-Control": "no-store",
                                 "Content-Security-Policy": _PAGE_CSP})


def _is_page_load(request: Request) -> bool:
    """A person's browser going to the address (not a script, an app, or a
    link that would save whatever comes back as the app)."""
    return ("text/html" in request.headers.get("accept", "")
            and request.headers.get("sec-fetch-dest", "document") == "document")


async def _file_endpoint(request: Request) -> Response:
    global _held
    name = request.path_params["name"]
    if name in _TEXTS and not (_DIR / "manifest.json").is_file():
        body = await run_in_threadpool(desktop_files.offered_text, name)
        if name == "manifest.json" and request.method == "GET":
            await run_in_threadpool(desktop_files.start_update)
        if body is None:
            return PlainTextResponse("not found\n", status_code=404)
        return Response(body, media_type=_TEXTS[name], headers={"Cache-Control": "no-cache"})
    if (not desktop_files.APP_NAME_RE.match(name) or (_DIR / name).is_file()
            or (_DIR / "manifest.json").is_file()):
        files = MultiStaticFiles(directories=static_roots(), html=True)
        return await files.get_response(f"desktop/{name}", request.scope)

    start = request.method == "GET"
    page = _is_page_load(request)
    a = await run_in_threadpool(desktop_files.get, name, start)
    if start and not page and _held < MAX_HELD:
        _held += 1
        try:
            until = time.monotonic() + HOLD_SECS
            while a.state == "downloading" and time.monotonic() < until:
                if await request.is_disconnected():
                    break
                await asyncio.sleep(1)
                a = await run_in_threadpool(desktop_files.get, name, start)
        finally:
            _held -= 1
    if page and a.state == "ready" and "wait" in request.query_params:
        return _page(a, name)
    if a.state == "ready" and a.path is not None:
        return FileResponse(a.path, media_type="application/octet-stream", filename=name,
                            headers={"Cache-Control": "no-cache"})
    if page:
        return _page(a, name)
    title, text = _message(a, name)
    if a.state == "unavailable":
        return PlainTextResponse(f"{title}. {text}\n", status_code=404)
    wait = 5 if a.state == "downloading" else max(1, a.retry_in)
    return PlainTextResponse(f"{title}. {text}\n", status_code=503 if a.state == "downloading" else 424,
                             headers={"Retry-After": str(wait), "Cache-Control": "no-store"})


def register_router(app) -> None:
    """Insert the desktop routes AHEAD of the /static mount (Starlette
    matches in order, and the mount is added before any router)."""
    app.router.routes.insert(
        0, Route("/static/desktop/{name}", _file_endpoint,
                 methods=["GET", "HEAD"], name="desktop_file"))
    for name in _FILES:
        app.router.routes.insert(
            0, Route(f"/static/desktop/{name}", _endpoint_for(name),
                     methods=["GET", "HEAD"], name=f"desktop_{name}"))
    app.router.routes.insert(
        0, Route("/static/desktop/available.json", _availability_endpoint,
                 methods=["GET", "HEAD"], name="desktop_available"))
