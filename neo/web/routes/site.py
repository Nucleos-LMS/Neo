"""Public (unauthenticated) endpoints for an org's website.

1. Public FORMS. An org's marketing site (wherever it is hosted, including as
   one of this instance's apps) posts its "request a demo" / lead forms to
   ``/api/site/form/<slug>``, and the submission is emailed to the address
   that form is configured for. Which forms exist is org DATA (org key
   ``site_forms``); a fresh install has none, so the endpoint sends nothing.

   It is deliberately PUBLIC, so it does NOT use the session gate the rest of
   ``/api`` relies on. Because it is an unauthenticated send path, abuse
   containment is baked into the shared path:
     * The recipient is FIXED per form in org data. The submitter picks a
       form SLUG, never a destination, so this can't be an open relay. An
       unknown slug is rejected before any mail is built.
     * A hidden honeypot field ("website") is silently accepted-and-dropped.
     * Per-IP rate limiting (a few submissions per hour).
     * Per-field length caps AND a total-payload-size guard.
     * CORS reflects only this instance's own origin, its app subdomains and
       the origins in org key ``site_form_origins``. No credentials are used.

2. The satellite TILE PROXY for the world-tour globe engine
   (``/static/world-tour/``).
"""
from __future__ import annotations

import html as _html
import logging
import re
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

router = APIRouter(prefix="/api/site")
log = logging.getLogger("neo.web.site")


# --------------------------------------------------------------------------- #
# Form registry — add a form by adding a FormSpec, nothing else.
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Field:
    """One field on a public form."""
    key: str
    label: str
    cap: int = 200            # max chars kept (longer is truncated)
    required: bool = False
    is_email: bool = False    # validate as an email + use as the reply-to
    multiline: bool = False   # render as a paragraph block, not a table row


@dataclass(frozen=True)
class FormSpec:
    slug: str
    label: str                # human label, for logs + the email body intro
    recipient: str            # HARD-CODED destination; submitter never controls it
    subject: str              # .format(name=…, **field_values)
    fields: tuple[Field, ...]
    intro: str                # first line of the email body

    def field(self, key: str) -> Field | None:
        return next((f for f in self.fields if f.key == key), None)


# Shared contact-shaped field set reused by the current forms.
_CONTACT_FIELDS: tuple[Field, ...] = (
    Field("fname", "First name", cap=120, required=True),
    Field("lname", "Last name", cap=120, required=True),
    Field("email", "Work email", cap=254, required=True, is_email=True),
    Field("org", "Organization", cap=200, required=True),
    Field("role", "Role", cap=80, required=True),
    Field("sector", "Sector", cap=80, required=True),
    Field("msg", "What they're trying to accomplish", cap=4000,
          required=True, multiline=True),
)

# The field sets a form may use. Product code: what a contact form or an
# agency lead form collects is the same for every org. WHICH forms exist, and
# where each one's mail goes, is org data (org key ``site_forms``).
_LEAD_FIELDS: tuple[Field, ...] = (
    Field("contact_name", "Contact", cap=200, required=True),
    Field("contact_role", "Role", cap=200),
    Field("contact_email", "Email", cap=254, required=True, is_email=True),
    Field("contact_phone", "Phone", cap=60),
    Field("agency_name", "Agency", cap=200, required=True),
    Field("program_name", "Program", cap=200),
    Field("agency_type", "Agency type", cap=120),
    Field("state", "State", cap=120),
    Field("population_size", "Population size", cap=120),
    Field("goals", "Goals", cap=500),
    Field("infrastructure", "Infrastructure", cap=500),
    Field("budget_range", "Budget range", cap=120),
    Field("grant_experience", "Grant experience", cap=120),
    Field("timeline", "Timeline", cap=120),
    Field("existing_partners", "Existing partners", cap=500),
    Field("readiness_score", "Readiness score", cap=40),
    Field("priority", "Priority", cap=40),
    Field("request_type", "Request type", cap=60),
    Field("source", "Source", cap=120),
)

SHAPES: dict[str, tuple[Field, ...]] = {
    "contact": _CONTACT_FIELDS,
    "lead": _LEAD_FIELDS,
}

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@([a-z0-9-]+\.)+[a-z]{2,}$", re.I)


def forms() -> dict[str, FormSpec]:
    """The org's public forms, from org key ``site_forms`` (JSON).

    Read per request, so a Settings change applies without a restart. An entry
    that is malformed (unknown shape, no valid recipient) is skipped rather
    than guessed at; an unset or unparseable key means NO forms, so a fresh
    install's endpoint sends no mail at all.
    """
    import json
    try:
        from neo.core import org_config
        raw = org_config.get("site_forms")
        data = json.loads(raw) if raw and str(raw).strip() else {}
    except Exception:  # noqa: BLE001 — a bad setting is "no forms"
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, FormSpec] = {}
    for slug, cfg in data.items():
        if not (isinstance(slug, str) and _SLUG_RE.match(slug) and isinstance(cfg, dict)):
            continue
        recipient = str(cfg.get("recipient") or "").strip()
        fields = SHAPES.get(str(cfg.get("shape") or "contact"))
        if not fields or not _EMAIL_RE.match(recipient):
            continue
        label = str(cfg.get("label") or slug.replace("-", " "))[:80]
        out[slug] = FormSpec(
            slug=slug, label=label, recipient=recipient,
            subject=str(cfg.get("subject") or f"Website {label} \u2014 {{name}}")[:200],
            fields=fields,
            intro=str(cfg.get("intro") or f"A new {label} came in from the website.")[:300],
        )
    return out


# --------------------------------------------------------------------------- #
# Security machinery, shared by every form.
# --------------------------------------------------------------------------- #
_MAX_BODY_BYTES = 64 * 1024      # a contact form is a few KB; cap the payload.

# Naive per-IP rate limit: at most _RL_MAX submissions per _RL_WINDOW seconds.
_RL_WINDOW = 3600
_RL_MAX = 5
_rl: dict[str, list[float]] = {}

def _origin_allowed(origin: str) -> bool:
    """May this browser origin POST a form cross-origin?

    This instance's own origin and its app subdomains always may (an org's
    site served as an app posts back to the main host). Anything else comes
    from org key ``site_form_origins``: exact origins, or ``https://*.example.com``
    for that domain's subdomains. No credentials are ever used on these
    requests, so reflecting an allowlisted origin is safe.
    """
    origin = (origin or "").strip().lower()
    if not origin:
        return False
    if origin == _own_origin().lower():
        return True
    if origin.startswith("https://"):
        try:
            from . import app_ui as app_ui_routes
            if app_ui_routes.slug_from_host(origin[len("https://"):]) is not None:
                return True
        except Exception:  # noqa: BLE001
            pass
    try:
        from neo.core import org_config
        raw = str(org_config.get("site_form_origins") or "")
    except Exception:  # noqa: BLE001
        raw = ""
    for entry in (e.strip().lower().rstrip("/") for e in raw.split(",")):
        if not entry:
            continue
        if "://*." in entry:
            scheme, dom = entry.split("://*.", 1)
            if (origin.startswith(scheme + "://") and "/" not in dom
                    and origin.endswith("." + dom)
                    and re.fullmatch(r"[a-z0-9.-]+", origin[len(scheme) + 3:])):
                return True
        elif origin == entry:
            return True
    return False


def _rate_limited(ip: str) -> bool:
    now = time.time()
    hits = [t for t in _rl.get(ip, []) if now - t < _RL_WINDOW]
    if len(hits) >= _RL_MAX:
        _rl[ip] = hits
        return True
    hits.append(now)
    _rl[ip] = hits
    return False


def _own_origin() -> str:
    """This instance's public origin (org setting ``public_base_url``)."""
    try:
        from neo.core import public_urls
        return public_urls.base_url()
    except Exception:  # noqa: BLE001 — never break the form over a setting
        return ""


def _cors(origin: str | None) -> dict[str, str]:
    headers = {
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Vary": "Origin",
    }
    if origin and _origin_allowed(origin):
        headers["Access-Control-Allow-Origin"] = origin
    # No ACAO header for a non-allowlisted origin -> the browser blocks the
    # cross-origin read. Same-origin (no Origin header) is unaffected.
    return headers


def _client_ip(request: Request) -> str:
    # This used the LEFTMOST X-Forwarded-For entry,
    # which is whatever the client typed -- a fresh value per request was a
    # fresh rate-limit bucket. Use the shared rule instead: XFF only from a
    # trusted proxy peer, read from the RIGHT (the hop that proxy appended).
    from neo.web.routes.neo_feed import client_ip

    ip = client_ip(request)
    return ip if ip and ip != "?" else "unknown"


def _esc(s: str) -> str:
    return _html.escape(s).replace("\n", "<br>")


def _build_email(spec: FormSpec, fields: dict[str, str], name: str) -> tuple[str, str]:
    """Return (subject, html_body) for a validated submission."""
    try:
        subject = spec.subject.format(name=name, **fields)
    except Exception:
        subject = f"Website {spec.label} — {name}"

    rows, blocks = [], []
    for f in spec.fields:
        val = fields.get(f.key, "")
        if not val:
            continue
        if f.multiline:
            blocks.append(f"<p><strong>{_esc(f.label)}</strong><br>{_esc(val)}</p>")
        elif f.is_email:
            rows.append(f"<tr><td><strong>{_esc(f.label)}</strong></td><td>"
                        f"<a href='mailto:{_esc(val)}'>{_esc(val)}</a></td></tr>")
        else:
            rows.append(f"<tr><td><strong>{_esc(f.label)}</strong></td>"
                        f"<td>{_esc(val)}</td></tr>")

    body = (
        f"<p>{_esc(spec.intro)}</p>"
        "<table cellpadding='6' style='border-collapse:collapse;font-family:sans-serif'>"
        + "".join(rows) + "</table>"
        + "".join(blocks)
        + "<p style='color:#888;font-size:12px'>Sent automatically by the "
        f"website {_esc(spec.label)} form. Reply to this email to reach "
        "the requester directly.</p>"
    )
    return subject, body


async def _handle(request: Request, spec: FormSpec) -> JSONResponse:
    cors = _cors(request.headers.get("origin"))

    raw = await request.body()
    if len(raw) > _MAX_BODY_BYTES:
        return JSONResponse({"ok": False, "error": "too_large"},
                            status_code=413, headers=cors)
    try:
        import json
        data = json.loads(raw or b"{}")
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid_body"},
                            status_code=400, headers=cors)
    if not isinstance(data, dict):
        return JSONResponse({"ok": False, "error": "invalid_body"},
                            status_code=400, headers=cors)

    # Honeypot: a real user never fills the hidden "website" field. Pretend it
    # worked so bots don't learn they were caught.
    if str(data.get("website", "")).strip():
        log.info("site form %s: honeypot tripped, dropping silently", spec.slug)
        return JSONResponse({"ok": True}, headers=cors)

    fields: dict[str, str] = {}
    for f in spec.fields:
        fields[f.key] = str(data.get(f.key, "") or "").strip()[:f.cap]

    missing = [f.key for f in spec.fields if f.required and not fields[f.key]]
    if missing:
        return JSONResponse({"ok": False, "error": "missing_fields",
                             "fields": missing}, status_code=422, headers=cors)

    reply_to = ""
    for f in spec.fields:
        if f.is_email and fields[f.key]:
            v = fields[f.key]
            if "@" not in v or "." not in v.split("@")[-1]:
                return JSONResponse({"ok": False, "error": "invalid_email"},
                                    status_code=422, headers=cors)
            reply_to = reply_to or v

    ip = _client_ip(request)
    if _rate_limited(ip):
        log.warning("site form %s: rate limited ip=%s", spec.slug, ip)
        return JSONResponse({"ok": False, "error": "rate_limited"},
                            status_code=429, headers=cors)

    name = f"{fields.get('fname', '')} {fields.get('lname', '')}".strip() or reply_to
    subject, body_html = _build_email(spec, fields, name)

    try:
        from neo.domain.ms_graph import GraphClient
        GraphClient().send_mail(
            to=spec.recipient,
            subject=subject,
            html=body_html,
            reply_to=reply_to or None,
        )
    except Exception as ex:  # GraphDisabled, GraphAPIError, network, etc.
        log.exception("site form %s: send failed: %s", spec.slug, ex)
        return JSONResponse({"ok": False, "error": "send_failed"},
                            status_code=502, headers=cors)

    log.info("site form %s: emailed %s for %r (%s)",
             spec.slug, spec.recipient, name, reply_to)
    return JSONResponse({"ok": True}, headers=cors)


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
@router.options("/form/{slug}")
def form_preflight(slug: str, request: Request) -> JSONResponse:
    return JSONResponse({}, headers=_cors(request.headers.get("origin")))


@router.post("/form/{slug}")
async def form_submit(slug: str, request: Request) -> JSONResponse:
    cors = _cors(request.headers.get("origin"))
    spec = forms().get(slug)
    if spec is None:
        return JSONResponse({"ok": False, "error": "unknown_form"},
                            status_code=404, headers=cors)
    return await _handle(request, spec)


# Back-compat alias for older site builds, which post to /api/site/demo-request.
# It is just the form registered under this slug, so an org without one 404s.
_ALIAS_SLUG = "demo-request"


@router.options("/demo-request")
def demo_request_preflight(request: Request) -> JSONResponse:
    return JSONResponse({}, headers=_cors(request.headers.get("origin")))


@router.post("/demo-request")
async def demo_request(request: Request) -> JSONResponse:
    return await form_submit(_ALIAS_SLUG, request)


# --------------------------------------------------------------------------- #
# Satellite tile proxy for the world-tour globe engine (/static/world-tour/).
# The site-wide CSP pins img-src to 'self', so the page can't fetch map tiles
# off-origin; this same-origin proxy relays Esri World Imagery XYZ tiles and
# caches them on disk. Public like the rest of this router (a tour page is
# made to be shared). Abuse containment: the upstream is HARD-CODED (not an
# open relay), z/x/y are validated ints, and responses are long-cacheable.
# --------------------------------------------------------------------------- #
_TILE_CACHE = Path("/var/tmp/tour_tiles")
_TILE_UPSTREAM = ("https://server.arcgisonline.com/ArcGIS/rest/services/"
                  "World_Imagery/MapServer/tile/{z}/{y}/{x}")
_TILE_HEADERS = {"Cache-Control": "public, max-age=2592000, immutable"}
# The tile route is public, so an uncapped cache let a stranger
# fill the disk by walking z/x/y. Past this budget tiles are still relayed,
# just not written. Override with NEO_TOUR_TILE_CACHE_MB.
_TILE_CACHE_MAX_BYTES = 512 * 1024 * 1024
_tile_cache_bytes: int | None = None   # lazily measured once per process


def _tile_cache_budget() -> int:
    import os
    try:
        return int(float(os.environ.get("NEO_TOUR_TILE_CACHE_MB", "")) * 1024 * 1024)
    except ValueError:
        return _TILE_CACHE_MAX_BYTES


def _tile_cache_used() -> int:
    global _tile_cache_bytes
    if _tile_cache_bytes is None:
        total = 0
        try:
            for p in _TILE_CACHE.rglob("*.jpg"):
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
        except OSError:
            pass
        _tile_cache_bytes = total
    return _tile_cache_bytes


@router.get("/tour-tile/{z}/{x}/{y}")
def tour_tile(z: int, x: int, y: int) -> Response:
    n = 1 << z if 0 <= z <= 19 else 0
    if not (0 <= x < n and 0 <= y < n):
        return Response(status_code=404)
    cached = _TILE_CACHE / str(z) / str(x) / (str(y) + ".jpg")
    if not cached.exists():
        req = urllib.request.Request(
            _TILE_UPSTREAM.format(z=z, y=y, x=x),
            headers={"User-Agent": "neo-tour-tiles/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = resp.read()
        except Exception as ex:  # upstream hiccup — let Leaflet retry
            log.warning("tour-tile %s/%s/%s upstream failed: %s", z, x, y, ex)
            return Response(status_code=502)
        if not data.startswith(b"\xff\xd8\xff") and not data.startswith(b"\x89PNG"):
            return Response(status_code=502)
        global _tile_cache_bytes
        if _tile_cache_used() + len(data) > _tile_cache_budget():
            return Response(content=data, media_type="image/jpeg",
                            headers=_TILE_HEADERS)
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(cached)
        _tile_cache_bytes = _tile_cache_used() + len(data)
    return Response(content=cached.read_bytes(), media_type="image/jpeg",
                    headers=_TILE_HEADERS)


def register_router(app) -> None:
    """Mount the public marketing-site endpoints (house-style registration)."""
    app.include_router(router)
