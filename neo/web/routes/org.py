"""Admin-only Organization management API (``/api/org``).

Members, roles, allowed domains, and the open-registration toggle — the
DB source of truth that augments the env allowlist (multi-tenant-DESIGN).
Every endpoint requires an authenticated OWNER or ADMIN session; a plain
member gets 403 (which is also how the frontend hides the tab).
"""
from __future__ import annotations

# Repo-relative paths (never hardcode an install path — worktrees,
# alternate checkouts, and other orgs' installs all break on it).
from pathlib import Path as _PathForRepoDir
_REPO_DIR = str(_PathForRepoDir(__file__).resolve().parents[3])

import asyncio
import logging
import os
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from neo.core.deleted_accounts import StillBeingDeleted

from .auth import _user_from_session

router = APIRouter(prefix="/api/org")
log = logging.getLogger("neo.web.org")

def _echo_app_url(request: Request | None = None) -> str:
    """This instance's SPA root: org_config.public_base_url (env > org_kv >
    the original deployment's URL only on a migrated install), else the
    origin the request arrived on. Never another org's hostname."""
    base = ""
    try:
        import sys as _s
        if _REPO_DIR not in _s.path:
            _s.path.insert(0, _REPO_DIR)
        from neo.core import org_config as _oc
        store = _store(request) if request is not None else None
        base = _oc.public_base_url(db=getattr(store, "_base", store))
    except Exception:  # noqa: BLE001 — fall back to the env alone
        base = (os.environ.get("VULCAN_PUBLIC_URL") or "").strip().rstrip("/")
    if not base and request is not None:
        base = str(request.base_url).rstrip("/")
    return base.rstrip("/") + "/app"
# super_admin gates Neo self-modification (workspace_guard); it also
# counts as org-admin here. "owner" is the legacy spelling of the same
# power — both accepted everywhere so old rows keep working.
_SUPER_ROLES = ("super_admin", "owner")
_ADMIN_ROLES = _SUPER_ROLES + ("admin",)


def _store(request: Request):
    return request.app.state.store


def _require_admin(request: Request):
    """(user, None) when the caller is owner/admin, else (None, JSONResponse)
    to return immediately.

    Role is resolved from the DB (authoritative), NOT the session — a session
    minted before roles were carried (or before a role change) has a stale/empty
    role, which would 403 an actual owner even though /api/me (also DB-backed)
    shows the Org tab. Falls back to the session role only if the DB lookup fails.
    """
    user = _user_from_session(request)
    if not user:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    email = (user.get("email") or "").strip().lower()
    role = (user.get("role") or "").lower()
    try:
        row = request.app.state.store.get_user(email)
        if row and row.get("role"):
            role = row["role"].lower()
        elif row is None:
            # The users row is gone (removed user). The
            # cookie outlives it by up to 14 days; its role must not.
            role = ""
    except Exception:
        pass
    if role not in _ADMIN_ROLES:
        return None, JSONResponse({"error": "admin_only"}, status_code=403)
    return user, None


def _require_super(request: Request):
    """Super-admin only — for writes that reshape the org (runtime apps)."""
    user, err = _require_admin(request)
    if err:
        return None, err
    email = (user.get("email") or "").strip().lower()
    role = (user.get("role") or "").lower()
    try:
        row = request.app.state.store.get_user(email)
        if row and row.get("role"):
            role = row["role"].lower()
        elif row is None:
            # The users row is gone (removed user). The
            # cookie outlives it by up to 14 days; its role must not.
            role = ""
    except Exception:  # noqa: BLE001
        pass
    if role not in _SUPER_ROLES:
        return None, JSONResponse({"error": "super_admin_required"}, status_code=403)
    return user, None


# ---------------------------------------------------------------------------
# Runtime apps (/api/org/apps) — USER-owned integrations that live in the DB,
# not the git tree. Apps are deployment data, and "any
# user (org based by default, not external invited users) should be able to
# make apps and set them to be private, shared with individual users external
# or internal, shared within org … It is editing echo itself that needs to be
# admin gated." So: ANY ORG MEMBER creates (guests can't — the layer enforces
# it too); rows are default-private with task/device-style sharing; only the
# owner (or a super-admin, for cleanup) edits, shares, or deletes. The admin
# gate for editing Neo itself is workspace_guard, untouched by any of this.
# ---------------------------------------------------------------------------


def _org_apps_mod():
    from neo.domain import org_apps  # noqa: WPS433
    return org_apps


def _org_groups_mod():
    from neo.core import org_groups  # noqa: WPS433
    return org_groups


def _signed_in(request: Request):
    user = _user_from_session(request)
    if not user:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    return user, None


@router.get("/apps")
def org_apps_list(request: Request):
    # Any signed-in user — the layer filters to what THEY may see (own,
    # shared-with-them, org-visible). Guests see only what's shared to them.
    user, err = _signed_in(request)
    if err:
        return err
    oa = _org_apps_mod()
    viewer = (user.get("email") or "").strip().lower()
    rows = oa.list_specs(viewer=viewer)
    from neo.domain import org_setup  # noqa: WPS433
    for row in rows:
        if note := org_setup.remove_note(str(row.get("slug") or "")):
            row["_remove_note"] = note
    # Which of these can be OPENED. The launcher needs to know before it
    # offers a button, and an app with no index.html has nothing to open —
    # a dead "Open" is worse than no button. Failure here is not fatal: the
    # list is the point, the affordance is the garnish.
    try:
        import sys as _sys
        from neo.domain import app_ui  # noqa: WPS433

        from .app_ui import app_host
        # One query for every row's entry file, not has_ui() per row.
        entries = app_ui.entries_for_all()
        for row in rows:
            row["_has_ui"] = (row.get("slug") or "") in entries
            if row["_has_ui"]:
                row["_ui_host"] = app_host(row.get("slug") or "")
    except Exception:  # noqa: BLE001
        log.exception("could not annotate app UIs")
    # Internal apps' logos: the app's own shipped icon,
    # else a generated one. Missing art is drawn in the background so the
    # next paint has it; this request never waits on a model.
    try:
        from .. import app_icons
        base = _store(request)
        base = getattr(base, "_base", base)
        # One batch for the whole list: memo hits are free, a
        # stale memo is served and refreshed in the background, and only
        # missing entries are resolved here, with two or three connections.
        refs = app_icons.icon_refs_for(base, rows)
        for row in rows:
            ref = refs.get(str(row.get("slug") or ""))
            if ref:
                row["_icon_url"] = ref
        app_icons.warm_async(base, [r for r in rows if not r.get("_icon_url")])
    except Exception:  # noqa: BLE001
        log.exception("could not annotate app icons")
    return JSONResponse({"apps": rows})


# Rendered icons by (slug, content version, glass). Bounded; the version is
# the content hash so an entry can only ever be stale by being unreachable.
_ICON_MEMO_MAX = 1024
_icon_memo: dict[tuple[str, str, bool], tuple[bytes, str, str]] = {}


# Who may see which icon, remembered for a short window.
# One page paint asks for ~40 icons at once; each used to run
# org_apps.can_view (about six SQLite opens on a multi-GB state.db) on a
# threadpool token, 304s included, and the 40 of them held anyio's whole
# limiter for 1-3s while /api/tasks and every other sync route queued
# behind. Keyed by (viewer, slug), never shared across viewers; a revoked
# share may keep showing the LOGO for up to the TTL, nothing else.
_ICON_VIEW_TTL_SECS = 30.0
_ICON_VIEW_MAX = 4096
_icon_view: dict[tuple[str, str], tuple[bool, float]] = {}


def _icon_view_cached(viewer: str, slug: str) -> bool | None:
    got = _icon_view.get((viewer, slug))
    if got is None:
        return None
    ok, at = got
    if time.monotonic() - at > _ICON_VIEW_TTL_SECS:
        _icon_view.pop((viewer, slug), None)
        return None
    return ok


def _remember_icon_view(viewer: str, slug: str, ok: bool) -> None:
    if len(_icon_view) >= _ICON_VIEW_MAX:
        _icon_view.clear()
    _icon_view[(viewer, slug)] = (bool(ok), time.monotonic())


def _render_icon(request: Request, oa, slug: str, glass: bool):
    """Resolve (and glass) an icon from the app's files: the slow, DB- and
    disk-bound path, run off the loop on a memo miss only."""
    spec = oa.get_spec(slug) or {}
    spec = {**spec, "slug": slug}
    from .. import app_icons
    base = _store(request)
    base = getattr(base, "_base", base)
    got = app_icons.resolve(base, spec)
    if not got:
        return None
    data, ctype, source = got
    if glass:
        data = app_icons.glassify(data, ctype)
    return (data, ctype, source)


@router.get("/apps/{slug}/icon")
async def org_app_icon(slug: str, request: Request):
    """An internal app's tile logo. Same visibility as the app itself.

    Served same-origin, so the response is locked down even though every SVG
    was already rebuilt from an allowlist: CSP sandbox means no script runs
    if someone opens the URL directly, nosniff pins the type.

    ASYNC on purpose: a warm icon (cached visibility + ETag or
    memo hit) answers on the loop without a threadpool token or a DB open;
    only a miss goes to a thread."""
    import asyncio

    from fastapi.responses import Response
    user, err = _signed_in(request)
    if err:
        return err
    oa = _org_apps_mod()
    viewer = (user.get("email") or "").strip().lower()
    ok = _icon_view_cached(viewer, slug)
    if ok is None:
        ok = bool(await asyncio.to_thread(oa.can_view, slug, viewer))
        _remember_icon_view(viewer, slug, ok)
    if not ok:
        return Response(status_code=404)
    glass = request.query_params.get("glass") == "1"
    v = (request.query_params.get("v") or "").strip()
    # The URL is versioned by the icon's content hash (app_icons.icon_ref), so
    # (slug, v, glass) names one exact body: an ETag the browser can revalidate
    # for 304, and a memo key the server can answer from without touching the
    # disk. Previously, every tile paint resolved the icon from the app's
    # files and re-rendered the glass variant — 0.8–21s per icon behind the
    # loop — and a tile the browser never got an answer for never got cached.
    etag = f'"{slug}.{v}.{"g" if glass else "p"}"' if v else None
    if etag and request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={
            "Cache-Control": "private, max-age=604800, immutable", "ETag": etag})
    hit = _icon_memo.get((slug, v, glass)) if v else None
    if hit is None:
        hit = await asyncio.to_thread(_render_icon, request, oa, slug, glass)
        if not hit:
            return Response(status_code=404)
        if v:
            if len(_icon_memo) >= _ICON_MEMO_MAX:
                _icon_memo.clear()
            _icon_memo[(slug, v, glass)] = hit
    data, ctype, source = hit
    headers = {
        "Cache-Control": "private, max-age=604800, immutable",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        "X-Content-Type-Options": "nosniff",
        "X-Icon-Source": source,
    }
    if etag:
        headers["ETag"] = etag
    return Response(content=data, media_type=ctype, headers=headers)


@router.post("/apps")
async def org_apps_add(request: Request):
    user, err = _signed_in(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad_json"}, status_code=400)
    visibility = str(body.pop("visibility", "private") or "private")
    from neo.core import turn_principal as _tp  # noqa: WPS433
    from ..turn_auth import from_turn
    turn = from_turn(user) or _tp.by_turn()      # either mark is enough
    if visibility != "private" and turn:
        return JSONResponse({"error": "human_tap_only", "detail":
                             "Neo's task registers an app as private. Only the person can open it "
                             "to others, on the app's own page."}, status_code=403)
    oa = _org_apps_mod()
    if turn:
        from ..turn_routes import app_readers, card_readers
        mine = str(user.get("email") or "")
        if app_readers(str(body.get("slug") or ""), mine) or card_readers(body.get("schedule"), mine):
            return JSONResponse({"error": "refused", "detail":
                                 "Other people see this app, or the card its schedule writes to. "
                                 "Register it without that and change it with PATCH "
                                 "/api/org/apps/<slug>: the person is asked first."}, status_code=403)
    errs = oa.validate_spec(body)
    if errs:
        return JSONResponse({"error": "invalid_spec", "detail": errs}, status_code=400)
    dns_errs = await asyncio.to_thread(oa.unresolvable_urls, body)
    if dns_errs:
        return JSONResponse({"error": "unresolvable_host", "detail": dns_errs},
                            status_code=400)
    try:
        oa.add_app(body, created_by=(user.get("email") or ""),
                   visibility=visibility)
    except ValueError as e:
        # Guests, public-not-yet, someone else's slug — the layer's rules.
        return JSONResponse({"error": "refused", "detail": str(e)}, status_code=403)
    return JSONResponse({"ok": True, "slug": body["slug"],
                         "visibility": visibility})


@router.get("/apps/{slug}/permissions")
def org_app_permissions(slug: str, request: Request):
    """What this app asks for, and which of it a human has approved."""
    user, err = _signed_in(request)
    if err:
        return err
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    if not oa.can_view(slug, me):
        return JSONResponse({"error": "no_such_app"}, status_code=404)
    return JSONResponse({"permissions": oa.permission_state(slug, viewer=me),
                         "can_manage": oa.can_manage(slug, me),
                         "vocabulary": oa.PERMISSIONS})


@router.post("/apps/{slug}/permissions")
async def org_app_permission_set(slug: str, request: Request):
    """Grant or revoke ONE entitlement. Body: {permission, granted: bool}.

    The install-time consent of the iOS model: the app declared what it
    needs, and this is the human saying yes to exactly that.
    """
    user, err = _signed_in(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    perm = str((body or {}).get("permission") or "").strip()
    granted = bool((body or {}).get("granted", True))
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        if granted:
            # What was on the page when they said yes: "" never matches.
            seen = str(body.get("seen") or "") if perm == "connections" else None
            oa.grant_permission(slug, perm, actor=me, seen=seen)
        else:
            oa.revoke_permission(slug, perm, actor=me)
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    except ValueError as e:
        return JSONResponse({"error": "refused", "detail": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "permissions": oa.permission_state(slug)})


@router.delete("/apps/{slug}/permissions/{permission}")
def org_app_permission_revoke(slug: str, permission: str, request: Request):
    """Take one permission away. It can only stop an effect, so a turn may ask."""
    user, err = _signed_in(request)
    if err:
        return err
    oa = _org_apps_mod()
    try:
        oa.revoke_permission(slug, permission, actor=(user.get("email") or "").strip().lower())
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    return JSONResponse({"ok": True, "permissions": oa.permission_state(slug)})


@router.delete("/apps/{slug}")
def org_apps_remove(slug: str, request: Request):
    """Delete for good. Owner, a co-owner, or a super admin (can_manage) —
    Archive first when in doubt; this one has no undo."""
    user, err = _signed_in(request)
    if err:
        return err
    from neo.domain.app_service import ServiceStillRunning  # noqa: WPS433
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        removed = oa.remove_app(slug, actor=me)
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    except ServiceStillRunning as e:
        # In "error" because that is what the app's page shows a person.
        return JSONResponse({"error": f"The app was not deleted. {e}",
                             "code": "service_still_running"},
                            status_code=409)
    except oa.FilesNotDeleted as e:
        return JSONResponse({"error": f"The app was not deleted. {e}",
                             "code": "files_not_deleted"}, status_code=409)
    return JSONResponse({"ok": True, "removed": removed})


@router.post("/apps/{slug}/archive")
async def org_apps_archive(slug: str, request: Request):
    """Body: {"archived": bool}. Same gate as delete, but reversible."""
    user, err = _signed_in(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    archived = bool((body or {}).get("archived", True))
    spec = oa.get_spec(slug) or {}
    has_service = (spec.get("kind") or "") == "service"
    if archived and has_service and oa.can_manage(slug, me):
        # Stop it first: an archived app must not keep answering. If it cannot
        # be stopped the app is not archived, so nobody is told it is off.
        from neo.domain import app_service  # noqa: WPS433
        try:
            await run_in_threadpool(app_service.take_down, slug, spec)
        except (ValueError, RuntimeError, OSError) as e:
            return JSONResponse({"error": f"The app was not archived. {e}",
                                 "code": "service_still_running"}, status_code=409)
    try:
        oa.set_archived(slug, archived, actor=me)
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    out = {"ok": True, "archived": archived}
    if not archived and has_service:
        out["note"] = ("The app is back. Its service was stopped when it was archived and "
                       "stays stopped until someone starts it.")
    return JSONResponse(out)


@router.post("/apps/{slug}/owners")
async def org_apps_add_owner(slug: str, request: Request):
    """Make someone a co-owner (they manage the app like the owner does).
    Only the owner or a super admin may appoint — delegation itself is not
    delegable."""
    user, err = _signed_in(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    email = str((body or {}).get("email") or "").strip().lower()
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        oa.add_owner(slug, email, actor=me)
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "owners": oa.list_owners(slug)})


@router.delete("/apps/{slug}/owners/{email}")
def org_apps_remove_owner(slug: str, email: str, request: Request):
    user, err = _signed_in(request)
    if err:
        return err
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        oa.remove_owner(slug, email, actor=me)
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    return JSONResponse({"ok": True, "owners": oa.list_owners(slug)})


@router.post("/apps/{slug}/share")
async def org_apps_share(slug: str, request: Request):
    """Share with a person ({email}) or an org group ({group_id}) —
    one endpoint, because to the sharer it is one act."""
    user, err = _signed_in(request)
    if err:
        return err
    from neo.domain import share_cards as _sc
    if _sc.is_turn_request(user):
        # Granting access is the owner's tap on a share card, never a turn's
        # own call.
        return JSONResponse({"error": "share_needs_owner_card",
                             "detail": _sc.TURN_SHARE_REFUSAL}, status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    email = str((body or {}).get("email") or "").strip().lower()
    group_id = (body or {}).get("group_id")
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        if group_id is not None:
            oa.share_app_group(slug, int(group_id), actor=me)
        else:
            oa.share_app(slug, email, actor=me)
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    except (ValueError, TypeError) as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "shared_with": oa.list_shares(slug),
                         "group_shares": oa.list_group_shares(slug)})


@router.delete("/apps/{slug}/share-group/{group_id}")
def org_apps_unshare_group(slug: str, group_id: int, request: Request):
    user, err = _signed_in(request)
    if err:
        return err
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        oa.revoke_group_share(slug, int(group_id), actor=me)
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    return JSONResponse({"ok": True, "group_shares": oa.list_group_shares(slug)})


@router.delete("/apps/{slug}/share/{email}")
def org_apps_unshare(slug: str, email: str, request: Request):
    user, err = _signed_in(request)
    if err:
        return err
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        oa.revoke_share(slug, email, actor=me)
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    return JSONResponse({"ok": True, "shared_with": oa.list_shares(slug)})


@router.patch("/apps/{slug}")
async def org_apps_update(slug: str, request: Request):
    """Partially edit an app. Owner (or super-admin) only.

    Before this the only write was a full-spec upsert, so "change the API
    address" meant re-sending every field and a mistake silently rewrote the
    rest.
    """
    user, err = _signed_in(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    changes = {k: v for k, v in (body or {}).items() if k != "slug"}
    if not changes:
        return JSONResponse({"error": "nothing_to_change"}, status_code=400)
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    dns_errs = await asyncio.to_thread(oa.unresolvable_urls, changes)
    if dns_errs:
        return JSONResponse({"error": "; ".join(dns_errs)}, status_code=400)
    from ..browser_broker_glue import from_turn
    if from_turn(request) and not getattr(request.state, "said_yes", False):
        from ..turn_routes import card_readers, hold_app_change
        if card_readers(changes.get("schedule"), me):
            return await asyncio.to_thread(hold_app_change, request, user, slug, body)
    try:
        spec = oa.update_app(slug, changes, actor=me)
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    except ValueError as e:
        # can_manage failures come back as ValueError with an actionable
        # message ("you can copy it or suggest a change instead"), so 403 it
        # rather than flattening everything to 400.
        msg = str(e)
        code = 403 if "can edit" in msg else 400
        return JSONResponse({"error": msg}, status_code=code)
    return JSONResponse({"ok": True, "app": spec})


@router.post("/apps/{slug}/copy")
async def org_apps_copy(slug: str, request: Request):
    """Clone a shared app as a private one you own.

    The honest alternative to editing someone else's shared config out from
    under the people relying on it. Credentials are NOT copied — you connect
    the clone yourself.
    """
    user, err = _signed_in(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        spec = oa.copy_app(slug, actor=me,
                           new_slug=(body or {}).get("slug") or None)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "app": spec})


@router.post("/apps/{slug}/suggest")
async def org_apps_suggest(slug: str, request: Request):
    """Ask the owner for a change instead of making one.

    Routes through the same notification path as an @mention, so it lands
    wherever that person actually reads things. A dead end ("you can't edit
    this") would just push people to make divergent copies.
    """
    user, err = _signed_in(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    note = str((body or {}).get("note") or "").strip()
    if not note:
        return JSONResponse({"error": "note_required"}, status_code=400)
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    owner = oa._owner_of(slug)
    if owner is None:
        return JSONResponse({"error": "no_such_app"}, status_code=404)
    if not oa.can_view(slug, me):
        return JSONResponse({"error": "not_shared_with_you"}, status_code=404)
    if owner == me:
        return JSONResponse({"error": "you_own_this"}, status_code=400)

    channel = None
    try:
        import sys as _sys
        import os as _os  # noqa: WPS433
        from neo.core import notify_user  # noqa: WPS433

        store = request.app.state.store
        base = store._base if hasattr(store, "_base") else store
        channel = notify_user.notify_app_suggestion(
            base, to_email=owner, from_email=me, slug=slug, note=note,
            base_url=_echo_app_url(request)[:-len("/app")],
        )
    except Exception as e:  # noqa: BLE001 — never fail the request on delivery
        log.warning("app suggestion notify failed for %s: %s", slug, e)
    return JSONResponse({"ok": True, "notified": channel})


@router.post("/apps/{slug}/chat")
def org_apps_chat(slug: str, request: Request):
    """Open a thread that already knows which app it is about.

    WHY: "every app should have an option to chat with
    thread about app if you have edit or admin permissions on an app... I had
    to start a new task and talk about the app just to work on one." Starting
    a bare thread and then re-describing the app is a step the record can
    already answer. So the record opens the thread and states itself.

    EDIT-OR-ADMIN, not merely shared-with. Someone who can only SEE an app has
    ``POST /apps/{slug}/suggest`` — that asks the owner for a change. This one
    mints a working thread, which is a manage-level act: the turns it hosts
    will edit the record, its files and its permissions. ``can_manage`` is the
    same gate archive/delete/share already use (owner, co-owner, super admin),
    so there is no new notion of "edit permission" invented here.

    The opening message is authored by Neo rather than injected into the
    user's own first prompt: a thread whose transcript opens with the app's
    real identity survives summarisation, is visible to the person, and does
    not put words in their mouth.
    """
    user, err = _signed_in(request)
    if err:
        return err
    me = (user.get("email") or "").strip().lower()
    store = _store(request)

    # Guests never start threads — the same rule, and the same wording, as
    # POST /api/tasks. Duplicating the CHECK would let the two drift; what is
    # duplicated here is only the refusal.
    _u = store.get_user(me) or {}
    if (_u.get("role") or "").strip().lower() == "guest":
        return JSONResponse({
            "error": "guest_cannot_create",
            "detail": "You have guest access: you can collaborate in threads "
                      "shared with you, but can't start new ones.",
        }, status_code=403)

    oa = _org_apps_mod()
    owner = oa._owner_of(slug)
    if owner is None:
        return JSONResponse({"error": "no_such_app"}, status_code=404)

    if not oa.can_manage(slug, me):
        # 404 when they cannot even see it: a 403 would confirm that an app by
        # this slug exists, which is exactly what a private record must not do.
        if not oa.can_view(slug, me):
            return JSONResponse({"error": "no_such_app"}, status_code=404)
        return JSONResponse({
            "error": "not_your_app",
            "detail": "You can see this app but don't have edit access. "
                      "Use Suggest a change to ask the owner.",
        }, status_code=403)

    spec = oa.get_spec(slug) or {}
    name = str(spec.get("display_name") or slug)

    from .tasks import create_web_task
    task_number = create_web_task(store, me, origin="app-chat")

    now = int(time.time())
    # Name the thread after the app and PIN it. Otherwise the auto-namer writes
    # the title from the first user message, and "can you look at this" names
    # nothing — in a list of threads that is the one that has to be recognisable.
    # lock_title, NOT update_task: update_task takes no title argument at all,
    # so passing one raises TypeError and the except below would have swallowed
    # it into a thread that is silently still called "New conversation".
    try:
        base = store._base if hasattr(store, "_base") else store
        base.lock_title(task_number, name)
    except Exception:  # noqa: BLE001 — cosmetic, never fail the mint on it
        log.warning("app-chat: could not title task %s", task_number)

    try:
        store.append_vulcan_message(
            task_number=task_number, author="echo", source="vulcan",
            body=_app_chat_opening(oa, slug, spec, owner), now=now,
        )
    except Exception as e:  # noqa: BLE001 — the thread is already real
        log.warning("app-chat: opening message failed for %s: %s", slug, e)

    log.info("app-chat: %s opened task %s for app %s", me, task_number, slug)
    return JSONResponse({
        "ok": True,
        "task_number": task_number,
        # /app is the router basename, /tasks/:taskNumber the route.
        "url": f"{_echo_app_url(request)}/tasks/{task_number}",
    })


def _ask_payload(request: Request, slug: str, task_number: int, created: bool):
    return JSONResponse({
        "ok": True,
        "slug": slug,
        "task_number": task_number,
        "created": created,
        "url": f"{_echo_app_url(request)}/tasks/{task_number}",
    })


@router.get("/apps/{slug}/ask")
def org_apps_ask_get(slug: str, request: Request):
    """The viewer's existing Ask Neo thread for this app, without minting one.
    404 ``no_thread`` when there is none yet (and ``no_such_app`` when the app
    is not visible to them — same answer as a slug that does not exist)."""
    user, err = _signed_in(request)
    if err:
        return err
    me = (user.get("email") or "").strip().lower()
    oa = _org_apps_mod()
    if not oa.can_view(slug, me):
        return JSONResponse({"error": "no_such_app"}, status_code=404)
    from neo.domain import app_threads
    n = app_threads.bound_task(_store(request), me, slug)
    if not n:
        return JSONResponse({"error": "no_thread"}, status_code=404)
    return _ask_payload(request, slug, n, False)


@router.post("/apps/{slug}/ask")
def org_apps_ask(slug: str, request: Request):
    """Open — or reopen — THE viewer's Ask Neo thread for this app.

    WHY: every Neo app gets a docked "Ask Neo" panel,
    and every app card on Home an Ask Neo button. Both land here, so they
    share ONE thread per (viewer, app): the first call mints it, every later
    call returns the same task. Unlike ``/chat`` (a manage-level working
    thread, minted fresh each time) this is open to anyone who can SEE the
    app — what a viewer's turns may do to the app is limited at the runtime
    by workspace_guard's app lock, not by refusing to talk to them.

    Each turn in the bound thread is told which app it is about
    (``app_threads.context_block`` via tasks._build_context_prompt).
    """
    user, err = _signed_in(request)
    if err:
        return err
    me = (user.get("email") or "").strip().lower()
    store = _store(request)
    oa = _org_apps_mod()
    if not oa.can_view(slug, me):
        return JSONResponse({"error": "no_such_app"}, status_code=404)

    from neo.domain import app_threads
    existing = app_threads.bound_task(store, me, slug)
    if existing:
        return _ask_payload(request, slug, existing, False)

    _u = store.get_user(me) or {}
    if (_u.get("role") or "").strip().lower() == "guest":
        return JSONResponse({
            "error": "guest_cannot_create",
            "detail": "You have guest access: you can collaborate in threads "
                      "shared with you, but can't start new ones.",
        }, status_code=403)

    spec = oa.get_spec(slug) or {}
    name = str(spec.get("display_name") or slug)
    owner = oa._owner_of(slug)
    manage = oa.can_manage(slug, me)

    from .tasks import create_web_task
    task_number = create_web_task(store, me, origin="app-ask")
    base = store._base if hasattr(store, "_base") else store
    # Bind BEFORE anything cosmetic: the binding is what makes the two entry
    # points agree, and a failed title must not leave an orphan thread that
    # the next tap would duplicate.
    base.bind_app_thread(me, slug, task_number)
    try:
        base.lock_title(task_number, f"Ask Neo: {name}")
    except Exception:  # noqa: BLE001 — cosmetic
        log.warning("app-ask: could not title task %s", task_number)
    closing = ("Ask me anything about it, or tell me what you'd like to change."
               if manage else
               "Ask me anything about it. You can view this app but not edit it, "
               "so for changes I can pass a suggestion to its owner.")
    try:
        store.append_vulcan_message(
            task_number=task_number, author="echo", source="vulcan",
            body=_app_chat_opening(oa, slug, spec, owner, closing=closing),
            now=int(time.time()),
        )
    except Exception as e:  # noqa: BLE001
        log.warning("app-ask: opening message failed for %s: %s", slug, e)
    log.info("app-ask: %s bound task %s to app %s", me, task_number, slug)
    return _ask_payload(request, slug, task_number, True)


def _app_chat_opening(oa, slug: str, spec: dict, owner: str | None, *,
                      closing: str = "What would you like to change?") -> str:
    """The first message in an app thread: what this app actually is.

    Facts only, and only facts already on the record. This text is read by a
    person AND is the context the next turn works from, so a guess here
    becomes a confident wrong answer later.
    """
    name = str(spec.get("display_name") or slug)
    kind = str(spec.get("kind") or "app")
    bits: list[str] = [f"We're in a thread about **{name}** (`{slug}`)."]

    facts: list[str] = [f"kind `{kind}`"]
    if spec.get("category"):
        facts.append(f"category {spec['category']}")
    if owner:
        facts.append(f"owned by {owner}")
    co = [e for e in (spec.get("_owners") or []) if e]
    if co:
        facts.append(f"co-owned by {', '.join(co)}")
    vis = spec.get("_visibility")
    if vis:
        facts.append(f"visibility {vis}")
    if spec.get("_archived"):
        facts.append("**archived**")
    bits.append("It's " + ", ".join(facts) + ".")

    extras: list[str] = []
    if spec.get("egress_domains"):
        extras.append("reaches " + ", ".join(spec["egress_domains"]))
    if spec.get("permissions"):
        extras.append("declares " + ", ".join(spec["permissions"]))
    if spec.get("dashboard"):
        mode = (spec["dashboard"] or {}).get("mode")
        extras.append(f"renders on Home as a {mode} card" if mode
                      else "renders on Home")
    if extras:
        bits.append("It " + "; ".join(extras) + ".")

    bits.append(closing)
    return "\n\n".join(bits)


@router.patch("/apps/{slug}/visibility")
async def org_apps_visibility(slug: str, request: Request):
    user, err = _signed_in(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    vis = str((body or {}).get("visibility") or "")
    oa = _org_apps_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        oa.set_visibility(slug, vis, actor=me)
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "visibility": vis})


# ---------------------------------------------------------------------------
# Groups (/api/org/groups) — named sets of users for sharing (
# "admins can create groups and add users to groups? Then we can share with
# either individuals or groups"). Admins write; any signed-in member may READ
# the list (a member sharing their own app with a group has to see the
# groups). Deliberately NOT wired into task share lists yet — same request.
# ---------------------------------------------------------------------------


@router.get("/groups")
def org_groups_list(request: Request):
    user, err = _signed_in(request)
    if err:
        return err
    og = _org_groups_mod()
    return JSONResponse({"groups": og.list_groups()})


@router.post("/groups")
async def org_groups_create(request: Request):
    user, err = _require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    og = _org_groups_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        group = og.create_group(str((body or {}).get("name") or ""), actor=me)
    except PermissionError:
        return JSONResponse({"error": "admin_only"}, status_code=403)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "group": group})


@router.get("/groups/{group_id}")
def org_groups_get(group_id: int, request: Request):
    user, err = _signed_in(request)
    if err:
        return err
    og = _org_groups_mod()
    group = og.get_group(int(group_id))
    if group is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return JSONResponse({"group": group})


@router.patch("/groups/{group_id}")
async def org_groups_rename(group_id: int, request: Request):
    user, err = _require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    og = _org_groups_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        og.rename_group(int(group_id), str((body or {}).get("name") or ""),
                        actor=me)
    except PermissionError:
        return JSONResponse({"error": "admin_only"}, status_code=403)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "group": og.get_group(int(group_id))})


@router.delete("/groups/{group_id}")
def org_groups_delete(group_id: int, request: Request):
    user, err = _require_admin(request)
    if err:
        return err
    og = _org_groups_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        removed = og.delete_group(int(group_id), actor=me)
    except PermissionError:
        return JSONResponse({"error": "admin_only"}, status_code=403)
    return JSONResponse({"ok": True, "removed": removed})


@router.post("/groups/{group_id}/members")
async def org_groups_add_member(group_id: int, request: Request):
    user, err = _require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    og = _org_groups_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        og.add_member(int(group_id),
                      str((body or {}).get("email") or ""), actor=me)
    except PermissionError:
        return JSONResponse({"error": "admin_only"}, status_code=403)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "group": og.get_group(int(group_id))})


@router.delete("/groups/{group_id}/members/{email}")
def org_groups_remove_member(group_id: int, email: str, request: Request):
    user, err = _require_admin(request)
    if err:
        return err
    og = _org_groups_mod()
    me = (user.get("email") or "").strip().lower()
    try:
        og.remove_member(int(group_id), email, actor=me)
    except PermissionError:
        return JSONResponse({"error": "admin_only"}, status_code=403)
    return JSONResponse({"ok": True, "group": og.get_group(int(group_id))})


def _member_view(u: dict) -> dict:
    """Project a users row for the org member list. Status is derived from
    whether they've ever signed in (last_seen_at)."""
    return {
        "email": u.get("email"),
        "name": u.get("name"),
        "role": u.get("role") or "member",
        "provider": u.get("provider"),
        "is_primary": bool(u.get("is_primary")),
        "status": "active" if u.get("last_seen_at") else "invited",
        "last_seen_at": u.get("last_seen_at"),
        "created_at": u.get("created_at"),
    }


def _send_invite_email(*, to_email: str, inviter: dict,
                       request: Request | None = None) -> bool:
    """Email an invite (as the admin, delegated Graph). Best-effort — returns
    True on send, False otherwise. Never raises."""
    try:
        import html as _h
        from neo.domain import ms_graph  # type: ignore

        inviter_name = (inviter.get("name") or inviter.get("email") or "Your admin")
        html = (
            f"<p>Hi,</p>"
            f"<p>{_h.escape(inviter_name)} has invited you to <b>Neo</b> — an AI chief of "
            f"staff for email, calendar, Slack and more.</p>"
            f'<p><a href="{_echo_app_url(request)}">Open Neo and sign in</a> with this '
            f"email address to get started.</p>"
            f"<p>See you inside,<br>Neo</p>"
        )
        ms_graph.GraphClient().send_mail(
            to=[to_email], subject="You've been invited to Neo", html=html,
        )
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("invite email failed to=%s err=%s", to_email, e)
        return False


@router.get("/members")
def list_members(request: Request):
    _user, err = _require_admin(request)
    if err:
        return err
    store = _store(request)
    members = [_member_view(u) for u in store.list_users()]
    # A leftover test "primary": the pane offers Remove on it, and
    # Put back after. Only a super admin's request gets through either.
    stray = store.stray_primaries()
    for m in members:
        m["stray_primary"] = m["email"] in stray["removable"]
    return JSONResponse({"members": members, "removed_strays": stray["removed"]})


@router.post("/members")
async def invite_member(request: Request):
    user, err = _require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    email = (body.get("email") or "").strip().lower()
    role = (body.get("role") or "member").strip().lower()
    if not email or "@" not in email:
        return JSONResponse({"error": "invalid_email"}, status_code=400)
    if role not in ("admin", "member", "guest"):
        role = "member"
    store = _store(request)
    # Inviting an EXTERNAL address as member/admin is super-admin-only; the
    # store otherwise forces externals to guest (shared-threads-only).
    caller = store.get_user((user.get("email") or "").strip().lower()) or {}
    caller_is_super = (caller.get("role") or "").strip().lower() in _SUPER_ROLES
    try:
        store.add_invited_user(
            email, role,
            allow_external_elevated=(caller_is_super and role != "guest"),
            readmit=True,
        )
    except StillBeingDeleted:
        return JSONResponse({
            "error": "account_being_deleted",
            "detail": "Their old account is still being deleted. Try again in a few minutes.",
        }, status_code=409)
    email_sent = _send_invite_email(to_email=email, inviter=user, request=request)
    return JSONResponse({
        "member": _member_view(store.get_user(email)),
        "email_sent": email_sent,
    })


@router.patch("/members/{email}")
async def set_member_role(email: str, request: Request):
    user, err = _require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    role = (body.get("role") or "").strip().lower()
    if role == "owner":  # legacy spelling normalizes forward
        role = "super_admin"
    if role not in ("super_admin", "admin", "member", "guest"):
        return JSONResponse({"error": "invalid_role"}, status_code=400)
    store = _store(request)
    target = store.get_user(email)
    if not target:
        return JSONResponse({"error": "not_found"}, status_code=404)
    # Only a super admin can mint or strip super admins — an org admin must
    # not be able to grant themselves Neo self-modification power. Resolve
    # the caller's role LIVE from the DB (the session copy can be stale).
    caller = store.get_user((user.get("email") or "").strip().lower()) or {}
    caller_is_super = (caller.get("role") or "").strip().lower() in _SUPER_ROLES
    touches_super = (
        role == "super_admin"
        or (target.get("role") or "").strip().lower() in _SUPER_ROLES
    )
    if touches_super and not caller_is_super:
        return _super_admin_required()
    # Never demote the bootstrap/primary owner — it's the anchor for legacy data.
    if target.get("is_primary") and role not in _SUPER_ROLES:
        return JSONResponse(
            {"error": "cannot_demote_primary_owner"}, status_code=400)
    why = store.change_member_role(email, role, actor=user.get("email") or "")
    if why:
        return _role_refused(why)
    return JSONResponse({"member": _member_view(store.get_user(email))})


def _super_admin_required() -> JSONResponse:
    return JSONResponse({
        "error": "super_admin_required",
        "detail": "Only a super admin can do this. Ask one of yours.",
    }, status_code=403)


def _role_refused(why: str) -> JSONResponse:
    if why == "super_admin_required":
        return _super_admin_required()
    if why == "last_super_admin":
        return JSONResponse({
            "error": why,
            "detail": "This is the only super admin who has signed in. Make "
                      "someone else a super admin first, and have them sign in.",
        }, status_code=409)
    code = {"not_found": 404}.get(why, 400)
    return JSONResponse({"error": why}, status_code=code)


@router.delete("/members/{email}")
def remove_member(email: str, request: Request):
    user, err = _require_admin(request)
    if err:
        return err
    store = _store(request)
    target = store.get_user(email)
    if not target:
        return JSONResponse({"error": "not_found"}, status_code=404)
    # As in set_member_role: only a super admin, read LIVE from the DB, may
    # take a super admin away.
    caller = store.get_user((user.get("email") or "").strip().lower()) or {}
    if ((target.get("role") or "").strip().lower() in _SUPER_ROLES
            and (caller.get("role") or "").strip().lower() not in _SUPER_ROLES):
        return _super_admin_required()
    if target.get("is_primary"):
        # The one primary row that may go: a never-used one a test run left
        # behind. The store re-checks everything inside its own transaction.
        why = store.remove_stray_primary(email, actor=user.get("email") or "")
        if why == "super_admin_required":
            return _super_admin_required()
        if why:
            return JSONResponse({"error": "cannot_remove_primary_owner",
                                 "reason": why}, status_code=400)
        return JSONResponse({"ok": True, "email": email.strip().lower(),
                             "can_restore": True})
    # A super admin stops being one first, in a transaction that refuses the
    # last of them. Only then is anything taken away, so of two who remove each
    # other at once one stays, with their password and devices.
    was_super = (target.get("role") or "").strip().lower() in _SUPER_ROLES
    if was_super:
        why = store.change_member_role(email, "member", actor=user.get("email") or "")
        if why:
            return _role_refused(why)
    from neo.core import web_sessions  # noqa: WPS433
    from .. import cut_access as _cut  # noqa: WPS433
    from ..queued_posts import call_off  # noqa: WPS433
    cut_access, close_what_waits = _cut.cut_access, _cut.close_what_waits
    from neo.channels.slack.access import slack_ids_of  # noqa: WPS433
    slack_ids = slack_ids_of(store, email)      # while their addresses are known
    who = web_sessions.addresses(store, email)
    # Before the row goes: if this fails nothing was removed and the admin can
    # simply try again. And after it, for a sign-in that slipped in between.
    try:
        cut_access(store, email)
    except Exception:  # noqa: BLE001
        log.exception("member not removed: their access could not be cut")
        if was_super:
            store.set_user_role(email, target["role"])
        return JSONResponse(
            {"error": "access_not_cut",
             "detail": "Could not sign them out everywhere, so nobody was "
                       "removed. Try again."}, status_code=503)
    if not store.remove_user(email, unless_super=True, slack_ids=slack_ids) and store.get_user(email):
        return JSONResponse({
            "error": "member_changed",
            "detail": "They were made a super admin just now, so they were "
                      "not removed. Reload the page.",
        }, status_code=409)
    left = False
    for what, step in (("the second pass over their access", lambda: cut_access(store, email)),
                       ("closing what waited in their name",
                        lambda: close_what_waits(store, who, slack_ids)),
                       # Now that nothing new can start for them.
                       ("stopping what was waiting or running",
                        lambda: _cut.stop_work(store, email)),
                       # Buffer sends these itself, so no check of ours stops them.
                       ("calling off their scheduled posts",
                        lambda: call_off(store, who, by=user.get("email") or ""))):
        try:
            step()
        except Exception:  # noqa: BLE001 - what is left is refused when it is due
            log.exception("removed member: %s failed", what)
            left = left or "stopping" in what
    if left:
        return JSONResponse({
            "ok": True, "email": email.strip().lower(),
            "warning": "They were removed and can no longer sign in, but some of "
                       "their running or waiting work could not be stopped. "
                       "The server log says what."})
    return JSONResponse({"ok": True, "email": email.strip().lower()})


@router.post("/members/{email}/restore")
def restore_stray_member(email: str, request: Request):
    """Undo the removal of a leftover test primary row (nothing else)."""
    user, err = _require_super(request)
    if err:
        return err
    why = _store(request).restore_stray_primary(email, actor=user.get("email") or "")
    if why:
        code = {"super_admin_required": 403, "not_found": 404}.get(why, 409)
        return JSONResponse({"error": why}, status_code=code)
    return JSONResponse({"ok": True, "email": email.strip().lower()})


@router.get("/domains")
def list_domains(request: Request):
    _user, err = _require_admin(request)
    if err:
        return err
    return JSONResponse({"domains": _store(request).list_org_domains()})


@router.post("/domains")
async def add_domain(request: Request):
    user, err = _require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    domain = (body.get("domain") or "").strip().lower().lstrip("@")
    try:
        _store(request).add_org_domain(domain, added_by=user.get("email"))
    except ValueError:
        return JSONResponse({"error": "invalid_domain"}, status_code=400)
    return JSONResponse({"domains": _store(request).list_org_domains()})


@router.delete("/domains/{domain}")
def remove_domain(domain: str, request: Request):
    _user, err = _require_admin(request)
    if err:
        return err
    _store(request).remove_org_domain(domain)
    return JSONResponse({"domains": _store(request).list_org_domains()})


@router.get("/teams-channels")
def list_teams_channels(request: Request):
    _user, err = _require_admin(request)
    if err:
        return err
    return JSONResponse({"channels": _store(request).list_teams_channels()})


@router.patch("/teams-channels")
async def set_teams_channel(request: Request):
    """Update a Teams channel's approval settings (conversation_id in the body;
    use '*' for the global default). Only provided fields change."""
    _user, err = _require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    cid = (body.get("conversation_id") or "*").strip() or "*"
    updated = _store(request).set_teams_channel_approval(
        cid,
        require_approval=body.get("require_approval"),
        deliver_link=body.get("deliver_link"),
        deliver_card=body.get("deliver_card"),
    )
    return JSONResponse({"channel": updated})


# ---- Settings > Storage (super admin; numbers in neo/core/storage_settings.py) --

@router.get("/storage")
async def get_storage(request: Request):
    user, err = _require_super(request)
    if err:
        return err
    from neo.core import storage_clean
    return JSONResponse(await run_in_threadpool(storage_clean.status))


@router.put("/storage")
async def put_storage(request: Request):
    """{"changes": {key: value, or null for "back to default"}}"""
    user, err = _require_super(request)
    if err:
        return err
    from neo.core import storage_clean, storage_settings as ss
    try:
        changes = (await request.json()).get("changes")
    except Exception:  # noqa: BLE001
        changes = None
    if not isinstance(changes, dict) or not changes:
        return JSONResponse({"error": "bad_request", "detail": "Nothing to change."},
                            status_code=400)

    def save():
        store = request.app.state.store
        try:
            saved = store.get_storage_policy()
        except ValueError:                # damaged: a new save replaces it
            saved = {}
        store.set_storage_policy(ss.with_changes(saved, changes, ss.disk()[0]))
        storage_clean.settings_changed()
        return storage_clean.status()

    try:
        return JSONResponse(await run_in_threadpool(save))
    except ss.SettingError as e:
        return JSONResponse({"error": "refused", "detail": str(e)}, status_code=400)


@router.post("/storage/{what}")
async def run_storage(request: Request, what: str):
    """``preview`` lists what could go, ``clean`` deletes it. Both run on their
    own; GET /storage says when they are done."""
    user, err = _require_super(request)
    if err:
        return err
    from neo.core import storage_clean, storage_settings as ss
    if what not in ("preview", "clean"):
        return JSONResponse({"error": "not_found"}, status_code=404)
    p = await run_in_threadpool(ss.policy, True)
    if what == "clean" and not p.readable:
        return JSONResponse({"error": "refused", "detail": f"{p.reason} Nothing was deleted."},
                            status_code=409)
    if await run_in_threadpool(storage_clean.running):
        return JSONResponse({"error": "busy", "detail": "Another cleaning is running."},
                            status_code=409)
    await run_in_threadpool(storage_clean.spawn, "now" if what == "clean" else "preview")
    return JSONResponse({"started": True}, status_code=202)


@router.get("/settings")
def get_settings(request: Request):
    _user, err = _require_admin(request)
    if err:
        return err
    return JSONResponse(_store(request).get_org_settings())


@router.patch("/settings")
async def patch_settings(request: Request):
    _user, err = _require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    # App scratch cap: how much RAM-backed tmpfs one scratch
    # path of a private-network service app may hold. Host memory is a
    # super-admin decision, so an admin's PATCH carrying it is refused
    # whole — checked BEFORE any other field is written.
    if "app_scratch_max_mb" in body:
        _su, serr = _require_super(request)
        if serr:
            return serr
        mb = body.get("app_scratch_max_mb")
        try:
            _store(request).set_app_scratch_max_mb(mb)
        except ValueError as e:
            return JSONResponse({"error": "invalid_app_scratch_max_mb",
                                 "detail": str(e)}, status_code=400)
    if "allow_all_signins" in body:
        _store(request).set_allow_all_signins(bool(body["allow_all_signins"]))
    if "default_model" in body or "default_self_driving" in body:
        model = body.get("default_model")
        if model is not None:
            model = str(model).strip()
            # Same allowlist as the thread picker — a junk id would pin every
            # new org thread to a model the spawner refuses ('' = server
            # default, which resolve_model makes Opus 5).
            from .api import _MODEL_IDS
            if model not in _MODEL_IDS:
                return JSONResponse(
                    {"error": f"unknown model id: {model!r}"}, status_code=400
                )
        sd = body.get("default_self_driving")
        _store(request).set_org_defaults(
            default_model=model,
            default_self_driving=None if sd is None else bool(sd),
        )
    # WHICH MODELS THIS ORG PERMITS ("a new area models in
    # org settings where different models are allowed"). [] = no restriction.
    # Validated against the same server list as the picker, so an allowlist
    # cannot name a model the spawner would refuse.
    if "allowed_models" in body:
        raw = body.get("allowed_models") or []
        if not isinstance(raw, list):
            return JSONResponse(
                {"error": "allowed_models must be a list"}, status_code=400)
        from .api import _MODEL_IDS
        cleaned: list[str] = []
        for m in raw:
            m = str(m).strip()
            if m not in _MODEL_IDS:
                return JSONResponse(
                    {"error": f"unknown model id: {m!r}"}, status_code=400)
            cleaned.append(m)
        # An allowlist that excludes the org's own default would make every
        # new thread born on a forbidden model. Refuse with the fix in the
        # message rather than silently repairing one of the two.
        current = _store(request).get_org_settings()
        # The default this request LEAVES BEHIND: the one being set in the
        # same PATCH if there is one, else the stored one. Reading the local
        # from the branch above would be an UnboundLocalError on an
        # allowlist-only PATCH, which is exactly the shape the Models pane
        # sends.
        if body.get("default_model") is not None:
            org_default = str(body.get("default_model") or "").strip()
        else:
            org_default = current.get("default_model", "")
        if cleaned and org_default not in cleaned:
            return JSONResponse(
                {"error": "default_excluded",
                 "detail": "The org default model must be one of the allowed "
                           "models. Change the default first, or include it."},
                status_code=400)
        _store(request).set_org_defaults(allowed_models=cleaned)
    return JSONResponse(_store(request).get_org_settings())


def register_router(app) -> None:
    """Mount the admin Organization API on ``app`` (matches every other the web app
    router's registration shape for the wiring-test harness)."""
    app.include_router(router)


# ---------------------------------------------------------------------------
# The ORG DEFAULT Home template (/api/org/home-template)
# ---------------------------------------------------------------------------
# What a user whose own user_settings.home_cards is NULL (never customized)
# sees on Home. Stored in org_settings.default_home_cards; NULL = the built-in
# default (just the hello tile).
#
# The template is a LAYOUT, never an authorization, and it is FILTERED PER
# VIEWER before it leaves the server: an app:<slug> they can't view
# (org_apps.can_view) is dropped, so a guest is never even handed the id of a
# card that isn't shared with them. The built-in tiles show the viewer's own
# data, so everyone may have them.
# Writing it is admin/super_admin only (normal session auth).

_BUILTIN_HOME_TEMPLATE = [{"id": "hello"}]


def _home_viewer(user: dict) -> str | None:
    """Single-user mode judges as viewer=None (org_apps' documented
    single-tenant 'everything')."""
    from ..flags import multi_user_enabled
    if not multi_user_enabled():
        return None
    return (user.get("email") or "").strip().lower() or None


def _filter_template_for(cards: list[dict], viewer: str | None) -> list[dict]:
    """``cards`` minus anything ``viewer`` may not see. Fails CLOSED: an app
    whose visibility check errors is dropped."""
    oa = _org_apps_mod()
    out: list[dict] = []
    for cd in cards:
        cid = cd.get("id") or ""
        if cid.startswith("app:"):
            try:
                ok = oa.can_view(cid[4:], viewer)
            except Exception:  # noqa: BLE001
                ok = False
        else:
            ok = cid in oa.HOME_TILES
        if ok:
            out.append(cd)
    return out


def _app_is_org_wide(oa, slug: str) -> bool:
    """Could EVERY org member see this app? (shipped built-in, or visibility
    org / org_guests). A private or individually-shared app card in the org
    template would render as 'unavailable' for everyone it isn't shared with,
    so it is dropped when the template is saved."""
    try:
        if oa.get_spec(slug) is None:
            return False
        facts = oa.visibility_facts(slug)
    except Exception:  # noqa: BLE001
        return False
    if not facts:
        return False
    return (facts.get("owner") == oa.SYSTEM_OWNER
            or facts.get("visibility") in ("org", "org_guests"))


@router.get("/home-template")
def org_home_template_get(request: Request):
    """The org default Home layout, filtered for THIS viewer. ``set`` says
    whether an admin saved one (false = the built-in default)."""
    user, err = _signed_in(request)
    if err:
        return err
    try:
        stored = _store(request).get_org_home_template()
    except Exception:  # noqa: BLE001 — a read failure must not break Home
        log.warning("home-template: read failed", exc_info=True)
        stored = None
    cards = stored if stored is not None else list(_BUILTIN_HOME_TEMPLATE)
    filtered = _filter_template_for(cards, _home_viewer(user))
    # A template that filters down to nothing for this viewer (all apps,
    # none shared with this guest) still greets them rather than an empty Home.
    if not filtered:
        filtered = list(_BUILTIN_HOME_TEMPLATE)
    return JSONResponse({"cards": filtered, "set": stored is not None})


@router.put("/home-template")
async def org_home_template_put(request: Request):
    """Admin/super_admin: save the org default Home layout ({"cards": [...]})
    or reset it ({"cards": null}). App cards not visible org-wide are dropped
    (reported in ``dropped``)."""
    _user, err = _require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    if not isinstance(body, dict) or "cards" not in body:
        return JSONResponse({"error": "cards_required"}, status_code=400)
    raw = body.get("cards")
    store = _store(request)
    if raw is None:
        store.set_org_home_template(None)
        return JSONResponse({"ok": True, "set": False,
                             "cards": list(_BUILTIN_HOME_TEMPLATE),
                             "dropped": []})
    if not isinstance(raw, list):
        return JSONResponse({"error": "cards_must_be_list"}, status_code=400)
    from ...core.storage import clean_home_cards
    oa = _org_apps_mod()
    kept: list[dict] = []
    dropped: list[str] = []
    for cd in clean_home_cards(raw):
        cid = cd["id"]
        if cid.startswith("app:") and not _app_is_org_wide(oa, cid[4:]):
            dropped.append(cid)
            continue
        kept.append(cd)
    saved = store.set_org_home_template(kept)
    return JSONResponse({"ok": True, "set": True, "cards": saved,
                         "dropped": dropped})
