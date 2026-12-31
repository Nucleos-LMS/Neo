"""ClickUp task view for the web app / Neo.

Read-only V1: list tasks from the configured ClickUp workspace, with
filter chips (status, assignee, updated-since). Reuses the same
``request.session['user']`` allowlist gate as ``/tasks`` — there is no
per-user ClickUp permission since the wrapper uses a single account-level
PAT.

The card grid lives in a partial so HTMX chip clicks can swap just the
grid without a full page reload.
"""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse


router = APIRouter()
log = logging.getLogger("neo.web.clickup")


# The assignee chips: names ``find_member`` can resolve, from the org setting
# clickup_known_assignees (comma-separated). Names not in it aren't
# selectable from the chip row; unknown values still pass through as raw
# substrings so the URL stays hackable. Unset = no chips.
def _known_assignees() -> tuple[str, ...]:
    try:
        from ..org_settings import csv
        return tuple(csv("clickup_known_assignees"))
    except Exception:  # noqa: BLE001
        return ()


# Status chip → ClickUp status strings the workspace actually uses. The
# wrapper passes these through verbatim, so they must match what's in
# the team's status set.
STATUS_GROUPS: dict[str, list[str]] = {
    "open": ["open", "in progress", "todo"],
    "in-progress": ["in progress"],
    "done": ["closed", "complete", "done"],
}


UPDATED_SINCE_WINDOWS: dict[str, int | None] = {
    "24h": 1,
    "7d": 7,
    "30d": 30,
    "all": None,
}


def _clickup_module():
    """Lazy import of ``neo.domain.clickup`` so tests can monkeypatch it.

    Makes sure the repo root is on sys.path before importing.
    """
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from neo.domain import clickup as clickup_mod  # noqa: WPS433

    return clickup_mod


def _resolve_assignee_ids(name: str | None, clickup_mod) -> list[str] | None:
    """Resolve a chip-selected name (e.g. ``a teammate``) into ClickUp user ids.

    Returns ``None`` for the "any" case so the wrapper omits the filter.
    A resolvable name that returns zero matches yields ``[]`` so the page
    can show "no tasks for this assignee" rather than the unfiltered list.
    """
    if not name:
        return None
    try:
        matches = clickup_mod.find_member(name) or []
    except clickup_mod.ClickUpDisabled:
        raise
    return [str(m.get("id")) for m in matches if m.get("id") is not None]


def _epoch_seconds_for_window(window: str | None) -> str | None:
    """Translate ``24h`` / ``7d`` / ``30d`` to an ISO date the wrapper
    accepts as ``updated_after``. ``all`` and unknown values → no filter."""
    days = UPDATED_SINCE_WINDOWS.get(window or "", "missing")
    if days == "missing":
        return None
    if days is None:
        return None
    cutoff = datetime.now(tz=timezone.utc) - timedelta(days=int(days))
    return cutoff.date().isoformat()


def _format_due(due_date_ms: str | int | None) -> str | None:
    """ClickUp returns due dates as ms-since-epoch strings. Render as
    ``YYYY-MM-DD`` so the card stays compact; the full timestamp is
    available on hover via the ``datetime`` attr on <time>."""
    if not due_date_ms:
        return None
    try:
        ms = int(due_date_ms)
    except (TypeError, ValueError):
        return None
    return (
        datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
        .date()
        .isoformat()
    )


def _card_from_task(t: dict) -> dict:
    """Project the wrapper's raw task dict into the fields the template
    actually uses. Keep this thin — the template renders missing fields
    as empty strings rather than crashing.
    """
    status_obj = t.get("status") or {}
    priority_obj = t.get("priority") or {}
    folder = (t.get("folder") or {}).get("name")
    list_obj = (t.get("list") or {}).get("name")
    assignees = []
    for a in t.get("assignees") or []:
        name = a.get("username") or a.get("email") or ""
        if name:
            assignees.append({
                "name": name,
                "initials": "".join(p[:1].upper() for p in name.split()[:2]) or "?",
            })
    return {
        "id": t.get("id"),
        "name": t.get("name") or "(untitled)",
        "url": t.get("url") or "",
        "status": status_obj.get("status") or "unknown",
        "status_color": status_obj.get("color") or "",
        "priority": (priority_obj.get("priority") or "").lower() or None,
        "due_date": _format_due(t.get("due_date")),
        "due_date_raw": t.get("due_date") or "",
        "assignees": assignees,
        "list_name": list_obj,
        "folder_name": folder,
        "task_number": t.get("custom_id") or t.get("id"),
    }


@router.get("/clickup", response_class=HTMLResponse)
def clickup_view(request: Request):
    # Per ticket vulcan-tech-debt-csp-and-ux-cleanup #5b,
    # ClickUp is no longer a top-level nav tab — ClickUp items show up
    # filtered inside /tasks. The route stays so existing links (and
    # PWA shortcuts) keep landing somewhere useful: 301 to /tasks with
    # ?source=clickup so /tasks can render the ClickUp filter chip
    # selected if/when it grows that surface.
    return RedirectResponse(
        "/tasks?source=clickup",
        status_code=301,
    )


async def _legacy_clickup_view(request: Request):
    """The older ClickUp grid handler.

    Kept here so swarm reviews + future re-introduction of a dedicated
    page can see exactly what the prior surface was. Unwired from the
    router on purpose; do NOT re-register without re-checking the
    nav-cleanup ticket.
    """
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login", status_code=302)

    status_chip = (request.query_params.get("status") or "any").lower()
    assignee_chip = request.query_params.get("assignee") or ""
    window_chip = (request.query_params.get("updated_since") or "7d").lower()
    is_htmx = request.headers.get("HX-Request") == "true"

    clickup_mod = _clickup_module()
    templates = request.app.state.templates

    statuses = STATUS_GROUPS.get(status_chip)
    updated_after = _epoch_seconds_for_window(window_chip)

    error: str | None = None
    cards: list[dict] = []
    try:
        assignee_ids = _resolve_assignee_ids(assignee_chip, clickup_mod)
        # An empty list means "name was supplied but resolved to no member" —
        # honor it by passing through so the wrapper returns zero tasks
        # rather than the unfiltered list.
        raw = clickup_mod.list_tasks(
            assignees=assignee_ids,
            statuses=statuses,
            updated_after=updated_after,
            include_closed=(status_chip == "done"),
        )
        cards = [_card_from_task(t) for t in raw]
    except clickup_mod.ClickUpDisabled as e:
        log.info("clickup_disabled email=%s reason=%s", user.get("email"), e)
        error = (
            "ClickUp access not enabled — drop a clickup_enabled.flag in "
            "the instance's credentials directory to turn it on."
        )
    except Exception as e:  # pragma: no cover — defensive
        log.warning("clickup_fetch_failed email=%s err=%s", user.get("email"), e)
        error = f"ClickUp fetch failed: {e}"

    ctx = {
        "user": user,
        "cards": cards,
        "error": error,
        "status_chip": status_chip,
        "assignee_chip": assignee_chip,
        "updated_since_chip": window_chip,
        "known_assignees": _known_assignees(),
        "status_chips": ("any", "open", "in-progress", "done"),
        "window_chips": ("24h", "7d", "30d", "all"),
    }

    if is_htmx:
        return templates.TemplateResponse(
            request, "clickup_grid.html", ctx,
        )
    return templates.TemplateResponse(request, "clickup.html", ctx)
