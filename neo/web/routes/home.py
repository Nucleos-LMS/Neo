"""Home view (the Neo object architecture).

At-a-glance feed at ``/`` — what Neo is working on, how many drafts are
pending, how many meetings are today, what changed since last triage,
plus the top 5 recent tasks. Numbers come straight from
``neo_aggregator.home_summary`` which builds them from the same data
underneath ``/tasks`` so the criterion "home counts match underlying
views" holds by construction.
"""
from __future__ import annotations

import asyncio
import re
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from ..neo_aggregator import home_summary_cached as home_summary


router = APIRouter()

# The product's signed-out landing page. A template, not a static file: the
# assistant's name and the org's name come from org settings, so an install
# that never set them shows the neutral product, not another org's brand.
_LANDING_PAGE = Path(__file__).resolve().parent.parent / "templates" / "landing.html"


from neo.core import paths as _paths  # noqa: E402

# Tracked shots ship in the code tree; an install may stage its own under the
# data dir's static/, and a staged shot with the same name wins.
_LANDING_SHOTS = _paths.static_dir() / "echo-landing" / "shots"
_RUNTIME_LANDING_SHOTS = _paths.runtime_static_dir() / "echo-landing" / "shots"


def _landing_shots() -> list[dict]:
    """Product screenshots for the landing page, in file-name order.

    Drop ``NN-slug.png`` (+ optional ``NN-slug.txt`` caption) into
    static/echo-landing/shots/ and the gallery appears; with none, the section
    is omitted rather than shipping empty frames. Shots must be staged,
    fictional data, never a real account: this page is public.
    """
    out: list[dict] = []
    by_name: dict[str, Path] = {}
    for d in (_LANDING_SHOTS, _RUNTIME_LANDING_SHOTS):
        try:
            for f in list(d.glob("*.png")) + list(d.glob("*.webp")):
                by_name[f.name] = f
        except OSError:
            continue
    for f in sorted(by_name.values(), key=lambda x: x.name):
        cap = f.with_suffix(".txt")
        try:
            caption = cap.read_text(encoding="utf-8").strip() if cap.is_file() else ""
        except OSError:
            caption = ""
        out.append({"src": f"/static/echo-landing/shots/{f.name}", "caption": caption})
    return out


_NO_DOWNLOADS = {"mac": False, "win": False, "win_installer": None, "version": None,
                 "mac_zip_arm64": None, "mac_zip_x64": None}


def _downloads() -> dict:
    """What THIS server can actually serve (desktop_install.availability, the
    same answer the SPA's download page reads), so the landing never links a
    build that 404s halfway through someone's install."""
    try:
        from .desktop_install import availability
        dl = dict(availability())
    except Exception:  # noqa: BLE001 — unreadable: offer the browser only
        return dict(_NO_DOWNLOADS)
    v = str(dl.get("version") or "")
    dl["version"] = v if re.fullmatch(r"[0-9][0-9A-Za-z.\-]{0,20}", v) else None
    return dl


def _landing_context(request: Request | None = None) -> dict:
    try:
        from neo.core import org_config
        org_name = str(org_config.get("org_name") or "").strip()
        org_domain = str(org_config.get("brand_org_logo_domain") or "").strip().lower()
    except Exception:  # noqa: BLE001 — a settings hiccup shows the neutral page
        org_name, org_domain = "", ""
    if not re.fullmatch(r"([a-z0-9-]+\.)+[a-z]{2,}", org_domain):
        org_domain = ""
    # The install one-liners name THIS server (the same origin install.sh /
    # install.ps1 are rendered with), never a hardcoded host.
    origin = ""
    if request is not None:
        try:
            from .desktop_install import _origin
            origin = _origin(request).rstrip("/")
        except Exception:  # noqa: BLE001 — no origin: landing.js fills it in
            origin = ""
    return {"org_name": org_name, "org_domain": org_domain,
            "install_origin": origin, "dl": _downloads(),
            "screenshots": _landing_shots()}


def _wants_json(request: Request) -> bool:
    return request.headers.get("accept", "").startswith("application/json")


@router.get("/")
async def home_view(request: Request):
    user = request.session.get("user")
    templates = request.app.state.templates
    if not user:
        if _wants_json(request):
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        # Signed-out visitors get the Neo marketing landing page; the
        # sign-in form lives at /login (auth.py) and the landing CTAs
        # point there.
        if _LANDING_PAGE.is_file():
            return templates.TemplateResponse(request, "landing.html", _landing_context(request))
        from .auth import login_instance, provider_configured

        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "google_configured": provider_configured("google"),
                "microsoft_configured": provider_configured("microsoft"),
                "instance": login_instance(request),
            },
        )

    # JSON clients still get the home summary (the React /app/home reads it).
    # home_summary does a LIVE calendar fetch (blocking) — offload off the event
    # loop and bound it, same posture as /api/home, so a slow calendar can't hang
    # the root route.
    if _wants_json(request):
        # SCOPED store — this HTML route previously used the unscoped base store,
        # so home_summary's aggregators surfaced the owner's tasks/meetings/threads to
        # every signed-in user. Scope it like /api/home does.
        from .api import _scoped_store
        store = _scoped_store(request)
        email = user.get("email") or ""
        try:
            summary = await asyncio.wait_for(
                asyncio.to_thread(home_summary, store=store, user_email=email),
                timeout=12,
            )
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            summary = {
                "tasks_in_flight": 0, "drafts_pending": 0, "meetings_today": 0,
                "new_since_triage": 0, "recent": [], "meetings": [],
                "task_errors": {"home": "timed out gathering data"},
            }
        return JSONResponse(summary)

    # Browsers: send signed-in users to the new React app — the canonical UI.
    # The legacy Jinja home is superseded by /app/home.
    return RedirectResponse("/app/", status_code=302)


def register_router(app) -> None:
    app.include_router(router)
