"""Old /static/ URLs, and app UIs an org has chosen to publish.

An org's own static sites (marketing previews, collateral, a demo page) used
to be committed into ``neo/web/static/`` and served at ``/static/<dir>/``. That
put one organisation's content into every deployment of the product. Those
sites are runtime apps now: an ``org_apps`` record of kind "app" with its files
in ``app_ui``, served from the app's own subdomain. This module holds the two
pieces of glue the move needs. Both are driven by org DATA, so a fresh install
has neither:

1. ``legacy_static_redirects`` (org key) — ``{"/static/<old>/": "<slug>"}``.
   A GET for an old path that the tree no longer serves gets a 301 to the
   app. An unset map, or a path matching no entry, falls through to the
   static mount, which gives its ordinary neutral 404. The longest matching
   prefix wins, so one file can be mapped on its own; a target may name a
   path inside the app (``"<slug>/<path>"``) for a file that was renamed on
   the way in, and may be an ``https://`` URL. Nothing else is accepted, so
   the map can never become an open redirect.

2. ``apps_public`` (org key) — ``{"<slug>": ["<overflow slug>", ...]}``.
   Every app UI is behind a capability token, and the record-level
   "public" visibility is still refused (org_apps). But a site that was
   public when it lived in the tree has to stay public once it is an app, or
   moving it changes what the org's visitors see. So a super admin may list
   the app here, and its files are then served without a token at
   ``https://<slug-host>/<path>``. The guard rails:

   * kind "app" only (static files; a ``service`` is a running process);
   * not archived, checked through ``is_archived`` (the spec has no flag);
   * cookies are already stripped on app hosts, and only plain file GETs
     are answered here: no ``/t/`` token, so there is no ``_echo`` data API
     and no viewer identity;
   * the same CSP an app page always gets (``app_csp``: off-origin only to
     the record's own ``egress_domains``, and no frames).

   OVERFLOW: an app's files are capped (80 files / 24 MB, 4 MB each), and those
   caps are a deliberate blast radius. A larger site is split across several
   records with the same owner and served as one origin. A path the primary
   app lacks is looked up in its overflow apps, in order, so relative links
   inside the site keep working byte-for-byte and no cap is raised.
"""
from __future__ import annotations

import json
import re
import logging
from pathlib import Path
from urllib.parse import quote

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

log = logging.getLogger("neo.web.legacy_static")

STATIC_PREFIX = "/static/"

# Product paths that moved inside the product itself. Not org data: every
# install had these URLs, so every install keeps them working.
PRODUCT_MOVED = {
    # The signed-out landing page is a template served at "/" now.
    "/static/echo-landing/": "/",
    "/static/echo-landing/index.html": "/",
}
_MAX_OVERFLOW = 8


def _org_json(key: str, want: type):
    """An org key's JSON value, or an empty ``want`` when it's unset or bad."""
    try:
        from neo.core import org_config
        raw = org_config.get(key)
    except Exception:  # noqa: BLE001 — a settings hiccup is "not configured"
        return want()
    if not raw or not str(raw).strip():
        return want()
    try:
        val = json.loads(raw)
    except ValueError:
        log.warning("org key %s is not valid JSON; treating it as empty", key)
        return want()
    return val if isinstance(val, want) else want()


# --- 1. the redirect map ---------------------------------------------------


def redirect_map() -> dict[str, str]:
    out: dict[str, str] = {}
    for prefix, target in _org_json("legacy_static_redirects", dict).items():
        if (isinstance(prefix, str) and isinstance(target, str)
                and prefix.startswith(STATIC_PREFIX) and target.strip()):
            out[prefix] = target.strip()
    return out


def _tree_serves(path: str) -> bool:
    """Would the /static mount answer this path with a real file?"""
    from ..static_files import find_static
    cand = find_static(path[len(STATIC_PREFIX):])
    if cand is None:
        return False
    if cand.is_file():
        return True
    return cand.is_dir() and (cand / "index.html").is_file()


_SLUG = re.compile(r"^[a-z0-9_]{2,41}$")


def _slug_target(slug: str, rest: str) -> str | None:
    from neo.web.routes import app_ui as app_ui_routes
    if not _SLUG.match(slug):
        return None            # not a slug: refuse rather than guess
    if slug in public_apps():
        host = app_ui_routes.app_host(slug)
        if host:
            return f"https://{host}/{rest}"
    # Not public: the launcher signs the visitor in and opens the app there.
    origin = app_ui_routes.main_origin()
    return f"{origin}/app/apps/{quote(slug)}" if origin else None


def redirect_target(path: str, query: str = "") -> str | None:
    """Where an old /static/ path lives now, or None (let the mount 404)."""
    if not path.startswith(STATIC_PREFIX):
        return None
    if path in PRODUCT_MOVED:
        return PRODUCT_MOVED[path]
    mapping = redirect_map()
    if not mapping:
        return None
    match = max((p for p in mapping if path.startswith(p) or path + "/" == p),
                key=len, default=None)
    if match is None:
        return None
    rest = path[len(match):] if path.startswith(match) else ""
    target = mapping[match]
    if target.startswith("https://"):
        url = target + rest if target.endswith("/") or not rest else f"{target}/{rest}"
    elif target.startswith(("http://", "/")) or "://" in target:
        return None            # only https or an app slug; never an open redirect
    else:
        slug, _, inner = target.partition("/")
        if inner:
            rest = inner + rest if inner.endswith("/") or not rest else inner
        url = _slug_target(slug, rest)
        if not url:
            return None
    return f"{url}?{query}" if query and "?" not in url else url


class LegacyStaticRedirectMiddleware(BaseHTTPMiddleware):
    """301 an old /static/ path the tree no longer has to its new home."""

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if (request.method in ("GET", "HEAD") and path.startswith(STATIC_PREFIX)
                and not _tree_serves(path)):
            try:
                url = redirect_target(path, request.url.query)
            except Exception:  # noqa: BLE001 — never 500 a static request
                log.warning("legacy static redirect failed for %s", path, exc_info=True)
                url = None
            if url:
                return RedirectResponse(url, status_code=301,
                                        headers={"Cache-Control": "public, max-age=3600"})
        return await call_next(request)


# --- 2. public app UIs -----------------------------------------------------


def public_apps() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for slug, extra in _org_json("apps_public", dict).items():
        if not isinstance(slug, str):
            continue
        if not isinstance(extra, list):
            extra = []
        out[slug] = [s for s in extra if isinstance(s, str) and s != slug][:_MAX_OVERFLOW]
    return out


def file_stores(slug: str) -> list[str]:
    """Where ``slug``'s files are looked up, in order: itself, then overflow.

    An overflow record counts only if it is a live kind="app" record with the
    SAME owner, so listing someone else's app here can never splice their
    files into this origin.
    """
    pub = public_apps()
    if slug not in pub or not pub[slug]:
        return [slug]
    try:
        from neo.web.routes import app_ui as app_ui_routes
        org_apps, _ = app_ui_routes._mods()
        owner = org_apps._owner_of(slug)
        stores = [slug]
        for extra in pub[slug]:
            xs = org_apps.get_spec(extra)
            if (owner and "\ufffd" not in owner      # damaged: could be anybody
                    and xs and xs.get("kind") == "app"
                    and org_apps._owner_of(extra) == owner
                    and not app_ui_routes._retired(org_apps, extra)):
                stores.append(extra)
        return stores
    except Exception:  # noqa: BLE001 — overflow is a bonus, the app still serves
        log.warning("overflow lookup failed for %s", slug, exc_info=True)
        return [slug]


# Resolving a public app's record and overflow stores goes through
# org_apps.get_spec, which scans every app row (hundreds of sqlite
# connections). Paid on every anonymous file request it made a published
# site take 0.4-1.5 s per asset, so the RESOLUTION is cached briefly, keyed
# on the apps_public value so an edit to the list takes effect at once.
# Archiving the primary is still checked on every request (is_archived is a
# single-row read), so retiring a public site never waits on this cache.
_STORES_TTL = 30.0
_stores_cache: dict[tuple[str, str], tuple[float, tuple[dict, list[str]] | None]] = {}


def _clear_stores_cache() -> None:
    _stores_cache.clear()


def _public_stores(slug: str) -> tuple[dict, list[str]] | None:
    """(spec, [slug, *overflow]) when ``slug`` may be served publicly."""
    import time
    from neo.web.routes import app_ui as app_ui_routes
    pub = public_apps()
    if not slug or slug not in pub:
        return None
    org_apps, _ = app_ui_routes._mods()
    if app_ui_routes._retired(org_apps, slug):
        return None
    key = (slug, json.dumps(pub, sort_keys=True))
    now = time.monotonic()
    hit = _stores_cache.get(key)
    if hit and now - hit[0] < _STORES_TTL:
        return hit[1]
    spec = org_apps.get_spec(slug)
    got = None
    if spec and spec.get("kind") == "app":
        got = (spec, file_stores(slug))
    if len(_stores_cache) > 256:
        _stores_cache.clear()
    _stores_cache[key] = (now, got)
    return got


_FRAME_HOSTS = ("youtube.com", "youtube-nocookie.com", "player.vimeo.com")


def _public_frame_src(spec: dict) -> list[str]:
    """frame-src entries for a PUBLIC app: video players its record declares."""
    out: list[str] = []
    for d in (spec.get("egress_domains") or []):
        d = str(d).strip().lower()
        if any(d == h or d.endswith("." + h) for h in _FRAME_HOSTS):
            for src in (f"https://{d}", f"https://www.{d}"):
                if src not in out:
                    out.append(src)
    return out


def public_response(request: Request, slug: str) -> Response | None:
    """The response for an anonymous GET on a public app's host, else None.

    None means "this app isn't public", and the caller falls back to its usual
    refusal, so nothing here can make a private app answer.
    """
    if request.method not in ("GET", "HEAD"):
        return None
    got = _public_stores(slug)
    if not got:
        return None
    spec, stores = got
    from neo.web.routes import app_ui as app_ui_routes
    _, app_ui = app_ui_routes._mods()
    path = request.url.path.lstrip("/")
    if path == "" or path.endswith("/"):
        if path == "":
            path = app_ui.entry_for(slug) or ""
        else:
            path = path + "index.html"
        if not path:
            return app_ui_routes._nf()
    row = None
    for store in stores:
        try:
            row = app_ui.get_file(store, path)
        except Exception:  # noqa: BLE001 — a malformed path is just "not here"
            row = None
        if row:
            break
    if not row or not app_ui.servable_over_http(row["path"]):
        return app_ui_routes._nf()
    headers = app_ui_routes._app_headers(spec)
    csp = headers.get("Content-Security-Policy", "")
    frames = _public_frame_src(spec)
    if frames and "frame-src 'none'" in csp:
        # A published site may embed players from the domains its record
        # already declares (the old tree served these pages with YouTube
        # embeds). Nothing is framed that the record doesn't name.
        headers["Content-Security-Policy"] = csp.replace(
            "frame-src 'none'", "frame-src " + " ".join(frames))
    headers["Cache-Control"] = "public, max-age=300"
    headers["ETag"] = '"' + str(row["sha256"])[:32] + '"'
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    body = b"" if request.method == "HEAD" else bytes(row["content"])
    return Response(content=body, media_type=row["content_type"], headers=headers)


def register_router(app) -> None:
    app.add_middleware(LegacyStaticRedirectMiddleware)
