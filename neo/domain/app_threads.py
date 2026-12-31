"""App-bound threads: "Ask Neo" from inside any Neo app.

One thread per (viewer, app). Two entry points share it: the docked panel on
the app page (``web/src/pages/AppPage.tsx``) and the Ask Neo button on
the app's Home card. Both call ``POST /api/org/apps/{slug}/ask``, which calls
``bound_task`` and mints a thread only when there is none.

Three things hang off the binding:

  1. ``bound_task``   — reuse the viewer's live thread for this app, or None.
  2. ``context_block`` — what each turn in that thread is told about the app
     (slug, name, record, how to reach its files and data), so the person
     never has to re-describe the app they are looking at.
  3. ``lock_for``      — whether this turn's requester is a VIEWER of the app
     rather than a manager. ``workspace_guard`` turns that into a sidecar the
     PreToolUse hook (``guard_rules``) enforces: a viewer's turn may read and
     run the app but not rewrite its UI files, scripts or record.

Generic platform code: nothing here knows about any particular app.
"""
from __future__ import annotations

import logging
from typing import Optional

log = logging.getLogger(__name__)


def _base(store):
    return getattr(store, "_base", store)


def _org_apps():
    from neo.domain import org_apps
    return org_apps


def bound_task(store, viewer: str, slug: str) -> Optional[int]:
    """The viewer's live thread for ``slug``, or None.

    A binding to a thread that was deleted, or that is no longer the
    viewer's (ownership moved), is treated as absent — the caller mints a
    fresh one and rebinds. Archived threads are still the thread.
    """
    base = _base(store)
    n = base.app_thread_for(viewer, slug)
    if not n:
        return None
    try:
        task = base.get_task(int(n)) or {}
    except Exception:  # noqa: BLE001
        task = {}
    if not task:
        return None
    if int(task.get("deleted_at") or 0) > 0:
        return None
    owner = (task.get("owner_email") or "").strip().lower()
    if owner and owner != (viewer or "").strip().lower():
        return None
    return int(n)


def binding(store, task_number) -> Optional[dict]:
    try:
        return _base(store).app_binding_for_task(int(task_number))
    except Exception:  # noqa: BLE001 — a missing table/odd id is "not bound"
        return None


def lock_for(store, task_number, requester: str) -> Optional[dict]:
    """The write-lock a turn in an app-bound task runs under, or None.

    None when the task is not app-bound, or when the requester can manage the
    app (owner, co-owner, super admin — ``org_apps.can_manage``). Otherwise
    ``{"slug": ..., "paths": [<the app's git tree>]}`` — the targets this
    turn must not write.
    """
    b = binding(store, task_number)
    if not b:
        return None
    slug = b["slug"]
    who = (requester or "").strip().lower()
    try:
        if who and _org_apps().can_manage(slug, who):
            return None
    except Exception:  # noqa: BLE001 — fail CLOSED: can't tell = locked
        log.warning("app_threads: can_manage(%s, %s) failed; locking", slug, who)
    paths: list[str] = []
    try:
        from neo.domain import app_git
        paths.append(str(app_git.repo_path(slug)))
    except Exception:  # noqa: BLE001
        pass
    return {"slug": slug, "paths": paths}


def context_block(store, task_number, requester: str = "") -> str:
    """Prompt text describing the bound app, or "" for an ordinary task."""
    b = binding(store, task_number)
    if not b:
        return ""
    slug = b["slug"]
    oa = _org_apps()
    try:
        # Checked live: the slug may belong to another person's app by now.
        spec = oa.get_spec(slug) if oa.can_view(
            slug, (requester or b.get("viewer") or "").strip().lower()) else None
    except Exception:  # noqa: BLE001
        spec = None
    if not spec:
        return (f"=== APP CONTEXT ===\nThis thread was opened from the app `{slug}`, "
                "which no longer exists or is no longer visible. Say so if asked "
                "about it.\n=== END APP CONTEXT ===")
    who = (requester or b.get("viewer") or "").strip().lower()
    try:
        manage = bool(who) and oa.can_manage(slug, who)
    except Exception:  # noqa: BLE001
        manage = False
    name = str(spec.get("display_name") or slug)
    lines = [
        "=== APP CONTEXT (this thread is bound to one Neo app) ===",
        f"The requester opened this thread from inside the app **{name}** (slug `{slug}`)"
        " and is looking at it now. Questions like \"this\", \"here\" or \"the app\""
        " mean this app.",
    ]
    facts = [f"kind: {spec.get('kind') or 'app'}"]
    for key in ("category", "description", "url"):
        if spec.get(key):
            facts.append(f"{key}: {str(spec[key])[:500]}")
    try:
        owner = oa._owner_of(slug)
        if owner:
            facts.append(f"owner: {owner}")
    except Exception:  # noqa: BLE001
        pass
    for key in ("egress_domains", "permissions"):
        if spec.get(key):
            facts.append(f"{key}: {', '.join(map(str, spec[key]))}")
    lines.append("Record — " + "; ".join(facts) + ".")
    lines.append(
        "Reach it over loopback as the requester (header X-Neo-Turn-Token: "
        "$NEO_TURN_TOKEN, base http://127.0.0.1:${VULCAN_PORT:-8443}):\n"
        f"  - GET /api/org/apps/{slug}/permissions, GET /api/apps/{slug}/ui "
        "(the app's UI files + versions), GET /api/apps/{slug}/summary, "
        f"GET /api/apps/{slug}/automation (its stored script)\n"
        f"  - run its automation: neo app {slug} --task <this task>\n"
        f"  - list its UI files: neo app {slug} --list-ui"
    )
    if manage:
        lines.append("The requester MANAGES this app (owner, co-owner or super admin): "
                     "changes to its UI, script and record are allowed on their say-so.")
    else:
        lines.append(
            "The requester can SEE this app but does NOT manage it. Help them use and "
            "understand it, read its files and data, and run it — but do not change its "
            "UI files, script, permissions or record (the runtime refuses those writes). "
            f"If they want a change, point them to Suggest a change (POST /api/org/apps/{slug}/suggest), "
            "which asks the owner.")
    lines.append("=== END APP CONTEXT ===")
    return "\n".join(lines)
