"""Skills view + toggle (vulcan-echo-object-architecture).

The catalogue of what Neo can do — MCP connectors, the Slack channel wrappers,
intent tools — with an on/off toggle per row. Toggling writes to
``state.db.skills_disabled``; the spawned-bot prompt composition reads
this and omits the dropped tool from MCP_TOOL_ACCESS so the bot truly
can't reach for it.

Per the Neo Functional Spec §10 the Skills page surfaces, per skill:
  (a) an on/off toggle (writes ``skills_disabled``),
  (b) per-skill preferences (e.g. "default email tool: Gmail"),
  (c) the Connection(s) the skill depends on (Gmail/Superhuman, …),
  (d) last-used activity, read from the ``skills_usage`` table.

(b) is rendered present-but-read-only for now: persisting a user's
preference choice needs a ``skills_prefs`` schema in state.db, and this
PR is scoped to the web app only (no destructive storage changes). The
defaults shown here come from Neo's product behaviour (e.g. Gmail is
the default draft tool — see the "use Gmail for drafts" memory) so the
section is informative today and the POST endpoint is a clean follow-up.
"""
from __future__ import annotations

import html
import secrets
import time

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ..neo_aggregator import known_skill_names, list_skills


router = APIRouter()


# ---------------------------------------------------------------------------
# Static skill → Connection dependency map (MVP)
# ---------------------------------------------------------------------------
#
# Which Connection(s) (the Integrations-page credentials) each skill leans
# on. Shown on each card so the user can see, e.g., that disabling Gmail's
# Connection would also starve the draft-email intent. Display names match
# the Integrations surface ("Connections", not "Integrations" — Neo IA).
# Skills absent from this map fall back to "—" so a new catalogue entry
# never crashes the page.
SKILL_CONNECTIONS: dict[str, tuple[str, ...]] = {
    # MCP connectors map 1:1 to their own Connection.
    "mcp.gmail": ("Gmail",),
    "mcp.superhuman": ("Superhuman", "Microsoft 365"),
    "mcp.google_calendar": ("Google Calendar",),
    "mcp.google_drive": ("Google Drive",),
    "mcp.microsoft_365": ("Microsoft 365",),
    "mcp.slack": ("Slack",),
    "mcp.clickup": ("ClickUp",),
    "mcp.notion": ("Notion",),
    "mcp.hubspot": ("HubSpot",),
    "mcp.quickbooks": ("QuickBooks",),
    "mcp.figma": ("Figma",),
    "mcp.webflow": ("Webflow",),
    # Wrappers ride the same Connection as their MCP twin.
    "wrapper.clickup": ("ClickUp",),
    "wrapper.ms_graph": ("Microsoft 365",),
    "wrapper.notion": ("Notion",),
    "wrapper.github_app": ("GitHub",),
    # Intents fan out across the Connections they can drive.
    "intent.share_thread": ("Slack",),
    "intent.draft_email": ("Gmail", "Superhuman"),
    "intent.send_email": ("Gmail", "Superhuman"),
    "intent.create_calendar_event": ("Google Calendar",),
}


# ---------------------------------------------------------------------------
# Per-skill preferences (read-only for MVP — see module docstring)
# ---------------------------------------------------------------------------
#
# Each entry is a list of {key, value, note} dicts. ``value`` is the
# current effective default; ``note`` is a one-liner explaining it. These
# render in the card's "Preferences" section. Persisting a user override
# is a follow-up (needs a skills_prefs table); until then the section is
# informative + read-only and the template marks it as such.
SKILL_PREFERENCES: dict[str, tuple[dict[str, str], ...]] = {
    "intent.draft_email": (
        {
            "key": "Default draft tool",
            "value": "Gmail",
            "note": "Gmail edits drafts in place; Superhuman spawns a new thread per edit.",
        },
    ),
    "intent.send_email": (
        {
            "key": "Confirm before send",
            "value": "Always",
            "note": "Neo never sends email without an explicit greenlight.",
        },
    ),
    "intent.create_calendar_event": (
        {
            "key": "Check calendar first",
            "value": "On",
            "note": "Offer 2-3 conflict-free options instead of committing a time.",
        },
    ),
}


def _wants_json(request: Request) -> bool:
    return request.headers.get("accept", "").startswith("application/json")


def _csrf(request: Request) -> str:
    tok = request.session.get("skills_csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
        request.session["skills_csrf"] = tok
    return tok


def _csrf_ok(request: Request, posted: str | None) -> bool:
    expected = request.session.get("skills_csrf")
    return bool(expected and posted and secrets.compare_digest(expected, posted))


def _humanize_ago(epoch_secs: int | None, *, now: int | None = None) -> str | None:
    """Render a last-used epoch as a compact "5m ago" / "3d ago" string.

    Reads straight off ``skills_usage`` (via the row's ``last_used_at``);
    returns ``None`` when the skill has never been used so the template
    can show "Never used" rather than a fake timestamp.
    """
    if not epoch_secs:
        return None
    ref = int(time.time()) if now is None else int(now)
    delta = ref - int(epoch_secs)
    if delta < 0:
        delta = 0
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    if delta < 7 * 86400:
        return f"{delta // 86400}d ago"
    return f"{delta // (7 * 86400)}w ago"


# Display label for the three skill buckets, used to group the cards.
_SOURCE_GROUPS: tuple[tuple[str, str], ...] = (
    ("mcp", "Connectors"),
    ("wrapper", "Wrappers"),
    ("intent", "Intents"),
)


def _enrich(rows: list[dict], *, now: int | None = None) -> list[dict]:
    """Fold connection + preference + humanized-last-used onto each row.

    Non-destructive: returns new dicts so the JSON view and the aggregator
    output keep their original shape for back-compat consumers.
    """
    from neo.core import app_capabilities
    of_apps = {r.name: r.connections for r in app_capabilities.skill_rows()}
    out: list[dict] = []
    for r in rows:
        name = r.get("name", "")
        enriched = dict(r)
        enriched["connections"] = list(SKILL_CONNECTIONS.get(name) or of_apps.get(name, ()))
        enriched["preferences"] = [dict(p) for p in SKILL_PREFERENCES.get(name, ())]
        enriched["last_used_ago"] = _humanize_ago(r.get("last_used_at"), now=now)
        out.append(enriched)
    return out


def _group(rows: list[dict]) -> list[dict]:
    """Bucket enriched rows by source for the grouped card layout."""
    groups: list[dict] = []
    for source, title in _SOURCE_GROUPS:
        members = [r for r in rows if r.get("source") == source]
        if not members:
            continue
        enabled = sum(1 for r in members if r.get("enabled"))
        groups.append({
            "source": source,
            "title": title,
            "rows": members,
            "enabled": enabled,
            "total": len(members),
        })
    return groups


@router.get("/skills")
def skills_view(request: Request):
    user = request.session.get("user")
    if not user:
        if _wants_json(request):
            return JSONResponse({"error": "unauthenticated"}, status_code=401)
        return RedirectResponse("/login", status_code=302)

    # LEGACY UI RETIRED ("why do we have an old page at
    # all — kill it all"). The React app is the ONLY human surface; a second
    # server-rendered implementation of the same screen is how the two drift
    # and how a Connect button ejected people into a different-looking page.
    # JSON callers (tests, native clients) still get JSON from this route —
    # only browsers are redirected.
    if not _wants_json(request):
        return RedirectResponse("/app/skills", status_code=302)
    store = request.app.state.store
    email = user.get("email") or ""
    rows = _enrich(list_skills(store=store, user_email=email))

    if _wants_json(request):
        return JSONResponse({"skills": rows})

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "skills.html",
        {
            "user": user,
            "skills": rows,
            "groups": _group(rows),
            "csrf": _csrf(request),
        },
    )


@router.post("/skills/{skill_name}/toggle", response_class=HTMLResponse)
def skills_toggle(
    request: Request,
    skill_name: str,
    csrf_token: str = Form(...),
    disabled: str = Form(""),
):
    """Flip a skill on or off for the current user.

    ``disabled=1`` writes a row to skills_disabled; any other value
    removes any existing row. Unknown skill names are rejected so a
    typo'd POST can't smuggle an arbitrary string into state.db.
    """
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not _csrf_ok(request, csrf_token):
        return HTMLResponse("CSRF token mismatch", status_code=400)
    if skill_name not in known_skill_names():
        return HTMLResponse(f"Unknown skill: {html.escape(skill_name)}", status_code=404)

    want_disabled = disabled in ("1", "true", "on", "yes")
    store = request.app.state.store
    email = user.get("email") or ""
    store.set_skill_disabled(
        user_email=email,
        skill_name=skill_name,
        disabled=want_disabled,
        source=skill_name.split(".", 1)[0],
    )
    return RedirectResponse("/skills", status_code=303)


def register_router(app) -> None:
    app.include_router(router)
