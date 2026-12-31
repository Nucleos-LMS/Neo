"""JSON ``/api`` layer for the Neo chat surface (React production UI).

PURELY ADDITIVE: this router mirrors the existing server-rendered chat
endpoints in ``routes/tasks.py`` one-for-one, but always speaks JSON and is
mounted under ``/api``. The HTML routes, templates, and ``task_detail.js``
are unchanged — this is the data layer the new React UI (option B) talks to.

Every response body is built by REUSING the projection / header / composer
helpers from ``routes/tasks.py`` so the JSON matches what the HTML templates
already render. The side-effecting endpoints (post message, draft send,
action confirm) call the SAME extracted helpers the HTML POST routes call —
there is exactly one runner-trigger / store-write code path per action.

Auth: same allowlist-session gate as the rest of Neo. An unauthenticated
request returns ``401 {"error": "unauthenticated"}`` (never a 302 to /login)
so the SPA fails fast instead of silently following a redirect into HTML.
A missing task / draft / action returns a JSON 404.

CSRF: matches the existing chat POSTs in ``routes/tasks.py`` — those rely on
the same-origin session cookie alone (no CSRF token; only the /skills and
/integrations *form* POSTs mint one). The SPA sends the session cookie
same-origin, so behavior is identical and no new gating is introduced.
"""
from __future__ import annotations


def _neo_oc():
    """org_config, importable from both the repo root and neo/core on sys.path
    (deployment identity: owner, mailbox, domains, public URL)."""
    from neo.core import org_config
    return org_config

# Repo-relative paths (never hardcode an install path — worktrees,
# alternate checkouts, and other orgs' installs all break on it).
from neo.core import safe_files
from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
from pathlib import Path as _PathForRepoDir
_REPO_DIR = str(_PathForRepoDir(__file__).resolve().parents[3])

import threading
import uuid
import asyncio
import anyio
import contextlib
import datetime
import hashlib
import html
import json
import logging
import os
from neo.core.config import setting
import re
import sqlite3
import time

import base64

from fastapi import APIRouter, Request, WebSocket
from starlette.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

from neo.domain import provider_breaker as _provider_breaker
from neo.domain.model_routing import CLAUDE_OPTIONS, _SUCCESSOR, picker_options
from .auth import _user_from_session
from .tasks import (
    _card_meta as _row_meta,
    _SYNTHETIC_DRAFT_PREFIXES,
    _confirm_task_action,
    _discard_task_draft,
    _is_live,
    _is_legacy_primary_author,
    _project_message,
    _resolve_workspace,
    _run_composer_message,
    _send_task_draft,
    planned_not_sent,
    _shared_send_denial,
    _summary_for,
    _task_header,
    _update_task_draft,
    cancel_changed_send,
    BUFFER_UNKNOWN,
)
from neo.core import paths as _neo_paths  # instance layout (NEO_DATA)
from .. import card_seen, org_connection_gate
from neo.core import card_state
from ..org_settings import primary_user_email as _primary_email  # noqa: E402
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry


router = APIRouter(prefix="/api")
log = logging.getLogger("neo.web.api")


def _unauth() -> JSONResponse:
    return JSONResponse({"error": "unauthenticated"}, status_code=401)


# Cap per-file size so a runaway upload can't fill the disk. 25 MB matches the
# common mail-attachment ceiling and is plenty for images/PDFs/docs. Still the
# cap for voice notes and other non-file form parts.
_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024

# Chat-composer FILE uploads get their own, much larger cap, because phone
# screen recordings run to hundreds of MB. nginx's
# client_max_body_size must be at least this for it to reach us. Anything
# above _LARGE_UPLOAD_BYTES is recorded in attachments/.large_uploads and
# rotated out by tools/disk_reaper.py (reap_large_uploads) after
# REAPER_UPLOAD_DAYS, so big videos can't accumulate forever.
# ONE server-definable setting drives this, nginx's client_max_body_size
# (neo/core/upload_limit.py renders neo-upload.conf) and the SPA's pre-upload
# check (/api/me -> limits.max_upload_mb): NEO_MAX_UPLOAD_MB, default 1024.
# NEO_MAX_UPLOAD_BYTES still overrides it; a bad value logs + uses the default.
from neo.core import upload_limit as _upload_limit
_MAX_UPLOAD_BYTES = _upload_limit.max_upload_bytes()

# Cross-task agent posts: how many consecutive agent-authored ("task:<n>")
# messages a thread accepts with no human message before further agent posts
# stop waking the brain (they still store). Guards against two collaborating
# agents answering each other forever on the owner's dime.
_AGENT_PINGPONG_CAP = int(setting("AGENT_PINGPONG_CAP", "6") or 6)


def _unattended_agent_chain(rows) -> int:
    """How many agent posts ("task:<n>" authors) have landed in this thread
    since the last HUMAN message. Neo's own replies don't break the chain —
    only a human row does."""
    n = 0
    for m in reversed(rows or []):
        if (m.get("kind") or "message") != "message":
            continue
        a = (m.get("author") or "").strip().lower()
        if a in ("echo", "vulcan", "reminder", ""):
            continue
        if a.startswith("task:"):
            n += 1
            continue
        break  # a real human row — the chain is attended
    return n
_LARGE_UPLOAD_BYTES = _MAX_ATTACHMENT_BYTES
LARGE_UPLOAD_LEDGER = ".large_uploads"
_COPY_CHUNK = 4 * 1024 * 1024

# Free-space guard: an upload may not leave less free than the server's own
# "Always keep free" setting (Settings > Storage, neo/core/storage_settings.py).
# When it would, Neo first clears temporary files (_make_room) and refuses only
# if there is still no room. Checked before the copy and again every
# _FREE_CHECK_EVERY bytes while streaming, because the size of a multipart part
# is not always known up front.
_FREE_CHECK_EVERY = 64 * 1024 * 1024
LOW_SPACE_REASON = "not saved: the server is low on disk space"


def _upload_free_floor(total: int) -> int:
    """Bytes that must stay free on a volume of ``total`` bytes."""
    from neo.core import storage_settings
    return storage_settings.policy().keep_free(total)


_CLEAN_START_S = 10     # a started cleaning shows up within this time
MAKING_ROOM = ("The server is making room for your file by clearing temporary files. "
               "It is sent by itself as soon as there is room.")


async def _make_room(need: int) -> dict | None:
    """Before a save: None when ``need`` bytes fit (or fit after a cleaning),
    else the refusal. Waits at most the set time, off the send path's own
    threads; ``making_room`` means the cleaning goes on and the app retries."""
    from neo.core import storage_clean as sc, storage_settings
    try:
        p = await asyncio.to_thread(storage_settings.policy, True)
        if await asyncio.to_thread(sc.fits, need, p):
            return None
        if await asyncio.to_thread(sc.can_make_room, p):
            if not await asyncio.to_thread(sc.running):
                await asyncio.to_thread(sc.spawn, "upload", need)
            t0, seen = time.monotonic(), False
            while True:
                works = await asyncio.to_thread(sc.running)
                if await asyncio.to_thread(sc.fits, need, p):
                    return None
                seen = seen or works
                waited = time.monotonic() - t0
                if not works and (seen or waited > _CLEAN_START_S):
                    break                       # it ran, and there is still no room
                if waited >= p["upload_wait_seconds"]:
                    return {"ok": False, "error": "making_room", "detail": MAKING_ROOM}
                await asyncio.sleep(0.5)
        return {"ok": False, "error": "server_low_on_space",
                "detail": await asyncio.to_thread(sc.refusal, need, p)}
    except Exception as e:  # noqa: BLE001 -- the save has its own check
        log.warning("could not make room for an upload: %r", e)
        return None


def _would_breach_free_floor(path, incoming: int) -> bool:
    """True when writing ``incoming`` more bytes under ``path`` would drop the
    volume's free space below the floor. Fails OPEN (False) when the volume
    can't be measured: an unreadable statvfs must not block every upload --
    a genuinely full disk still surfaces as ENOSPC, mapped to the same
    reason below."""
    try:
        import shutil as _sh
        u = _sh.disk_usage(str(path))
    except Exception:  # noqa: BLE001
        return False
    return u.free - max(0, int(incoming)) < _upload_free_floor(u.total)


def _is_no_space(e: BaseException) -> bool:
    import errno as _errno
    return isinstance(e, OSError) and getattr(e, "errno", None) in (
        _errno.ENOSPC, getattr(_errno, "EDQUOT", -1))


class _LowSpace(Exception):
    """Raised mid-save when the free-space floor would be breached."""


def _safe_attachment_name(name: str) -> str:
    """Sanitize a client-supplied filename to a bare, path-traversal-safe base
    name (no directories, no leading dots). Falls back to ``file`` when empty."""
    import os
    import re

    base = os.path.basename((name or "").replace("\\", "/")).strip()
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base).lstrip(".")
    return base or "file"


def _skipped_uploads_list(skipped: list[dict]) -> str:
    return ", ".join(
        f"{(s.get('name') or 'file')} ({s.get('reason') or 'not saved'})"
        for s in skipped)


def _skipped_uploads_detail(skipped: list[dict], total: int) -> str:
    """Human copy for a send where attached files did not arrive."""
    n = len(skipped)
    of = f" of {total}" if total and total != n else ""
    if any(s.get("reason") == LOW_SPACE_REASON for s in skipped):
        # Resending won't help until space is freed -- say so plainly.
        return (f"The server is low on disk space, so {n}{of} attached "
                f"file{'s' if n != 1 else ''} could not be saved: "
                f"{_skipped_uploads_list(skipped)}. Nothing is wrong with "
                f"the file{'s' if n != 1 else ''}. A super admin can see what "
                f"takes the space in Settings > Storage.")
    return (f"{n}{of} attached file{'s' if n != 1 else ''} did not arrive: "
            f"{_skipped_uploads_list(skipped)}. Please attach "
            f"{'them' if n != 1 else 'it'} again and resend.")


def _skipped_uploads_note(skipped: list[dict], total: int) -> str:
    """The line folded into the STORED message so the brain knows what is
    missing (and the person sees it on their own bubble)."""
    n = len(skipped)
    of = f" of {total}" if total and total != n else ""
    return (f"[Upload note: {n}{of} attached file{'s' if n != 1 else ''} did "
            f"not arrive and {'are' if n != 1 else 'is'} not in this message: "
            f"{_skipped_uploads_list(skipped)}. Neo: tell the person which "
            f"file{'s are' if n != 1 else ' is'} missing and ask them to resend.]")


def _save_task_attachments(task: dict, uploads: list,
                           skipped: list | None = None) -> list[str]:
    """Persist uploaded files under the task workspace's ``attachments/`` dir and
    return their absolute paths. Mirrors the Slack image path (workspace-scoped
    files the brain Read-tools). Never raises for an individual bad file.

    A file that is NOT saved (empty, over the cap, a write error) is never
    dropped silently any more (a person sent several iPhone photos
    in an earlier task, two arrived, and nothing anywhere said the rest were gone).
    Each skip is logged and, when the caller passes a ``skipped`` list,
    appended to it as ``{"name", "reason", "bytes"}`` so the send path can put
    it in the stored message and the response."""
    if not uploads:
        return []
    tn = (task or {}).get("task_number")
    real_dir = _resolve_workspace(task) / "attachments"
    real_dir.parent.mkdir(parents=True, exist_ok=True)
    # The turn owns this folder too: hold on to it, so a swap for a link while
    # we write cannot send a file somewhere else.
    with safe_files.pinned(real_dir, make=True) as out_dir:
        return _save_uploads(tn, uploads, skipped, real_dir, out_dir)


def _save_uploads(tn, uploads: list, skipped: list | None, real_dir, out_dir) -> list[str]:
    """``_save_task_attachments`` in ``out_dir``, which is ``real_dir`` held open."""
    # the web app runs as root, so it creates the workspace root:root — but the
    # neo_worker runs as the service user and can't write there, so an
    # attachment task's run died instantly (no reply, reaper re-dispatch loop).
    # Hand what THIS SAVE created to that user so the worker can write.
    #
    # NEVER walk the workspace here. This used to be
    # a recursive os.walk + chown of the WHOLE workspace, twice per upload, on
    # the send path. one task's workspace had grown to 1.5M files (swarm
    # lanes with node_modules), so every screenshot sat ~18 min before its
    # bytes hit disk and another ~30 min before its message row was inserted
    # — the composer gave up at 120 s ("Your message was NOT sent") while the
    # walks, one per retry, piled up in the shared to_thread pool and starved
    # every sync GET. Cost must be O(files in this message), not O(workspace).
    _chown_paths_to_echo([real_dir.parent, real_dir])
    saved: list[str] = []
    for up in uploads:
        fname = _safe_attachment_name(getattr(up, "filename", "") or "")
        # Avoid clobbering same-named files within one message.
        # Every iPhone photo arrives as "image.jpg", so the suffix counter is
        # built from the ORIGINAL stem: image_1, image_2, image_3 (not the
        # old compounding image_1_2_3.jpg).
        base = _PathForRepoDir(fname)
        dest = out_dir / fname
        part = dest.with_name(dest.name + ".part")
        size = 0
        n = 1
        fh = None
        try:
            # CLAIM the name by creating its .part exclusively (O_EXCL): two
            # overlapping sends (an auto-retry racing a slow first attempt)
            # both carrying "image.jpg" must never pick the same file and
            # interleave their bytes into it.
            while True:
                if not dest.exists():
                    try:
                        fh = open(part, "xb")
                        break
                    except FileExistsError:
                        pass
                dest = out_dir / f"{base.stem}_{n}{base.suffix}"
                part = dest.with_name(dest.name + ".part")
                n += 1
            # STREAM to disk: with a 1 GB cap, up.file.read() would pull the
            # whole video into the web app's memory. Enforce the cap as we go, and
            # only rename into place when it's complete.
            try:
                up.file.seek(0)
            except Exception:  # noqa: BLE001
                pass
            declared = getattr(up, "size", None)
            if not isinstance(declared, int) or declared < 0:
                declared = 0
            if _would_breach_free_floor(out_dir, declared):
                raise _LowSpace()
            next_check = _FREE_CHECK_EVERY
            with fh:
                while True:
                    chunk = up.file.read(_COPY_CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > _MAX_UPLOAD_BYTES:
                        raise ValueError("over cap")
                    if size >= next_check:
                        next_check = size + _FREE_CHECK_EVERY
                        if _would_breach_free_floor(out_dir, len(chunk)):
                            raise _LowSpace()
                    fh.write(chunk)
            if size == 0:
                raise ValueError("empty")
            os.replace(part, dest)
        except Exception as e:  # noqa: BLE001
            if fh is not None:  # only remove a .part THIS call created
                try:
                    part.unlink()
                except OSError:
                    pass
            raw_name = str(getattr(up, "filename", "") or "") or fname
            if isinstance(e, _LowSpace) or _is_no_space(e):
                reason = LOW_SPACE_REASON
            elif isinstance(e, ValueError) and str(e) == "empty":
                reason = "empty (0 bytes)"
            elif isinstance(e, ValueError) and str(e) == "over cap":
                reason = f"over the {_MAX_UPLOAD_BYTES // (1024 * 1024)}MB limit"
            else:
                reason = f"could not be saved ({type(e).__name__})"
            log.warning("attachment skipped task=%s name=%r bytes=%d reason=%s err=%r",
                        tn, raw_name, size, reason, e)
            if skipped is not None:
                skipped.append({"name": raw_name, "reason": reason, "bytes": size})
            continue
        if size > _LARGE_UPLOAD_BYTES:
            try:
                with open(out_dir / LARGE_UPLOAD_LEDGER, "a",
                          opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW, 0o664)) as led:
                    led.write(json.dumps({"file": dest.name, "bytes": size,
                                          "saved_at": int(time.time())}) + "\n")
            except Exception:  # noqa: BLE001
                pass
        saved.append(str(real_dir / dest.name))
    # Only the files just written (+ the ledger), never the rest of the tree.
    _chown_paths_to_echo([*saved, real_dir / LARGE_UPLOAD_LEDGER])
    return saved


# The composer's attachment save runs here instead of the event loop's shared
# default executor (asyncio.to_thread), so a burst of slow to_thread work
# elsewhere can never hold a person's message hostage. Small: a save is a
# streamed copy of the files in ONE message plus a handful of chowns.
from concurrent.futures import ThreadPoolExecutor as _ThreadPoolExecutor  # noqa: E402
_SEND_PATH_EXECUTOR = _ThreadPoolExecutor(max_workers=4,
                                          thread_name_prefix="neo-send-path")


def _chown_paths_to_echo(paths) -> None:
    """chown exactly ``paths`` (NOT recursively) to the service user so the
    (echo-run) neo_worker can write them — the web app runs as root and would
    otherwise leave them root:root. Skips missing paths and ones already
    owned correctly. No-op when the service user is absent; never raises.

    Deliberately non-recursive: the send path must cost O(files in this
    message). A recursive walk of a task workspace is unbounded (1.5M files
    in one, ~30 min per walk under load — see _save_task_attachments).
    """
    try:
        from neo.core.paths import service_pw
        p = service_pw()  # echo before neo_home_cutover, neo after
    except Exception:  # noqa: BLE001
        return
    for path in paths:
        try:
            st = os.lstat(str(path))
            if st.st_uid == p.pw_uid and st.st_gid == p.pw_gid:
                continue
            os.chown(str(path), p.pw_uid, p.pw_gid, follow_symlinks=False)
        except Exception:  # noqa: BLE001 — missing / not root: best-effort
            pass


def _not_found(what: str = "not_found") -> JSONResponse:
    return JSONResponse({"error": what}, status_code=404)


def _no_access(task: dict, user: dict) -> JSONResponse:
    """A thread that EXISTS but isn't yours (Avery opened one).

    Was a bare 404, which the SPA painted as "Couldn't load this task" inside
    the full thread chrome — and then cached as an empty thread. An org member
    now gets a 403 naming the thread by its TITLE ONLY (no messages, no
    summary, no owner, no participants) plus their own request's status, so
    the page can show "You don't have access" with a Request-access button.
    Anyone else (guest, outsider) keeps the plain 404: existence is never
    disclosed to someone outside the org."""
    from neo.domain import access_requests as ar
    viewer = (user.get("email") or "").strip().lower()
    if not ar.is_org_member(viewer):
        return _not_found()
    from .tasks import _title_for
    n = int(task.get("task_number"))
    req = None
    try:
        row = ar.latest_for(viewer, "thread", str(n))
        if row and row.get("status") in ("pending", "denied"):
            from .access_requests import _person_name
            req = {"id": row["id"], "status": row["status"],
                   # The requester learned who it went to when they filed it.
                   "owner_name": _person_name(row["owner"]),
                   "created_at": row.get("created_at"),
                   "decided_at": row.get("decided_at")}
    except Exception:  # noqa: BLE001 — the screen still works without it
        log.warning("task %s: access request lookup failed", n, exc_info=True)
    return JSONResponse({"error": "task_no_access", "task_number": n,
                         "title": _title_for(task), "request": req},
                        status_code=403)


def _list_id(rows: list[dict], default: int = 0) -> int:
    return max((r["id"] for r in rows if r.get("id")), default=default)


def _scope(request: Request) -> str | None:
    """Owner-scope email for this request (multi-tenant). None = unscoped
    (flag OFF → today's behavior). Reuses the HTML routes' resolver so the
    JSON API and the server-rendered pages partition identically."""
    from .tasks import _scope_email
    return _scope_email(request)


def _scoped_store(request: Request):
    """Store scoped to the session owner — used for the task LIST so a
    signed-in user only sees their own tasks (ScopedStore filters the list;
    flag OFF returns the store unchanged)."""
    return request.app.state.store.for_owner(_scope(request))


def _is_primary_scope(scope: str | None) -> bool:
    """True if this owner-scope is the bootstrap/primary user (the owner). Legacy
    NULL-owner rows belong to them alone."""
    if not scope:
        return False
    import os
    primary = _primary_email()
    return bool(primary) and scope == primary


def _scoped_graph_client(request: Request):
    """A delegated ms_graph client bound to THIS requester's own mailbox.

    Flag-off → the default token (single tenant). Otherwise the requester's
    OWN connection (connections.own_token_path) — never the primary user's, so
    a teammate reading a thread hits THEIR mailbox, not the owner's. Returns
    None for anyone with no own M365 connection (caller decides how to surface
    the connect nudge)."""
    import sys as _sys
    from neo.domain.ms_graph import GraphClient  # type: ignore

    scope = _scope(request)
    if scope is None:
        return GraphClient()  # multi-user flag off: single-tenant, today's client
    # Everyone — the primary included — gets THEIR OWN connection. The
    # primary's legacy token is their own grant, so this is the same client
    # they always had; nobody else can ever resolve to it.
    from neo.domain.ms_graph import client_for
    return client_for(scope)


def _can_access(task: dict, request: Request) -> bool:
    """Per-task ownership gate. ScopedStore only filters list reads, so every
    single-task endpoint (detail / poll / post / draft-send / confirm) must
    check ownership explicitly or a user could reach another tenant's task by
    number. Flag OFF → always True (today's behavior). Flag ON → the task's
    owner must match the requester; legacy NULL-owner rows are visible to the
    PRIMARY user only (so invited testers start on a clean slate)."""
    scope = _scope(request)
    if scope is None:
        return True
    owner = (task.get("owner_email") or "").strip().lower() or None
    if owner == scope:
        return True
    # Shared with this person? (Neo sent them the task via email/invite, or an
    # owner shared it explicitly.) They get access once they can sign in.
    tn = task.get("task_number")
    if tn is not None:
        try:
            if request.app.state.store.task_shared_with(tn, scope):
                return True
        except Exception:  # noqa: BLE001 — never let a share check crash the gate
            pass
    return owner is None and _is_primary_scope(scope)


# ---------------------------------------------------------------------------
# 1. GET /api/tasks — Echo-native task list
# ---------------------------------------------------------------------------
#
# The list is the Echo-native tasks (state.db ``tasks`` table), which are the
# rows the per-task chat endpoints below operate on. We resolve each via
# ``store.get_task`` so the row carries ``task_kind`` + ``slack_task_thread_ts``
# (``list_recent_tasks`` alone omits both) and the surfaces chip is correct.


# Ranked search answers, per viewer scope and query (round 2).
# The Haiku rerank costs ~1-1.8s even for a short answer (it reads ~24k input
# tokens on every call) and 4-6s when an answer runs long, and nothing was
# cached: the same query typed twice paid it twice. Key = owner scope +
# viewer + normalized query, so one tenant's answer is never served to
# another; every hit is ALSO re-checked through the owner-gated get_tasks, so
# a share revoked inside the window drops out at once. Only a real model
# answer is cached (never the substring fallback), and any task write this
# process makes clears it (_forget_task_list).
_SEARCH_CACHE_SECS = 120.0
_SEARCH_CACHE_MAX = 512
_SEARCH_CACHE: dict[str, tuple[float, list[int]]] = {}
_SEARCH_LOCKS: dict[str, threading.Lock] = {}
_SEARCH_GUARD = threading.Lock()


def _search_key(request: Request, q: str) -> str:
    norm = " ".join(q.lower().split())
    return f"{_scope(request) or ''}|{_viewer_of(request)}|{norm}"


def _search_cached(store, key: str) -> list[int] | None:
    """A fresh cached ranked answer, re-gated through the scoped store."""
    with _SEARCH_GUARD:
        hit = _SEARCH_CACHE.get(key)
    if not hit or time.monotonic() - hit[0] >= _SEARCH_CACHE_SECS:
        return None
    visible = _get_tasks(store, hit[1]) if hit[1] else {}
    return [n for n in hit[1] if n in visible]


def _search_ranked(store, key: str, q: str, requester: str | None) -> list[int]:
    """Single-flight + cache around task_search.search (runs in a thread)."""
    with _SEARCH_GUARD:
        lock = _SEARCH_LOCKS.setdefault(key, threading.Lock())
    with lock:
        cached = _search_cached(store, key)
        if cached is not None:
            return cached
        from .. import task_search
        info: dict = {}
        nums = task_search.search(store, q, requester=requester, info=info)
        if info.get("ranked"):
            now = time.monotonic()
            with _SEARCH_GUARD:
                if len(_SEARCH_CACHE) >= _SEARCH_CACHE_MAX:
                    stale = [k for k, (t, _) in _SEARCH_CACHE.items()
                             if now - t >= _SEARCH_CACHE_SECS]
                    for k in stale or list(_SEARCH_CACHE):
                        _SEARCH_CACHE.pop(k, None)
                        if k != key:
                            _SEARCH_LOCKS.pop(k, None)
                _SEARCH_CACHE[key] = (now, list(nums))
        return nums


def _search_fast(store, key: str, q: str) -> tuple[list[int], bool]:
    """(numbers, ranked): the cached ranked answer if there is one, else the
    retrieval-only preview — never a model call."""
    cached = _search_cached(store, key)
    if cached is not None:
        return cached, True
    from .. import task_search
    return task_search.retrieve(store, q), False


@router.get("/tasks/search")
async def api_tasks_search(request: Request, q: str = "", fast: int = 0):
    """Semantic task search — returns task_numbers ranked by relevance to ``q``.

    ``fast=1`` answers in SQLite time with the retrieval preview (FTS +
    keyword hits, no model) unless a ranked answer is cached; ``ranked`` in
    the reply says which. The SPA shows it, then replaces it with the plain
    (ranked) call's answer. Both read through the same scoped store."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    if not q.strip():
        return JSONResponse({"task_numbers": [], "ranked": True})
    store = _scoped_store(request)
    # Task-number fast path: "1883" / "#1883" means THAT task, not a semantic
    # rank (which can't match numbers, so "1883" returned 0 results). The
    # scoped store's get_task is owner-gated, so this can't leak a task the
    # viewer doesn't own or share.
    qnum = q.strip().lstrip("#")
    if qnum.isdigit():
        t = await asyncio.to_thread(store.get_task, int(qnum))  # SQLite: off the loop
        return JSONResponse({"task_numbers": [int(qnum)] if t else [],
                             "ranked": True})
    key = _search_key(request, q)
    if fast:
        try:
            nums, ranked = await asyncio.wait_for(
                asyncio.to_thread(_search_fast, store, key, q), timeout=10)
        except Exception:  # noqa: BLE001  (includes TimeoutError)
            nums, ranked = [], False
        return JSONResponse({"task_numbers": nums, "ranked": ranked})
    # task_search.search makes a synchronous Anthropic Haiku HTTP call — keep it
    # OFF the event loop (same fix as api_home) so a slow/hung rank can't freeze
    # the whole server. Bounded so a wedged LLM call degrades to "no results".
    # The bound must stay ABOVE _rank's own 20s budget (neo/web/task_search.py)
    # — an 8s outer timeout raced a call that was still well inside its
    # allowance and silently discarded a correct result as "0 results" (the
    # "search is broken" report).
    try:
        nums = await asyncio.wait_for(
            asyncio.to_thread(_search_ranked, store, key, q,
                              (user.get("email") or None)),
            timeout=25,
        )
    except Exception:  # noqa: BLE001  (includes TimeoutError)
        nums = []
    return JSONResponse({"task_numbers": nums})


def _attach_message_tools(messages: list[dict], store) -> list[dict]:
    """Resolve each message's raw ``turn_tools`` (JSON app keys used that turn)
    into {key,label,icon_url} chips for the per-reply tools footer, then drop
    the raw key. Icons are cache-only (fetch=False), same as the header strip."""
    try:
        from .. import turn_meta
        base = store._base if hasattr(store, "_base") else store
    except Exception:  # noqa: BLE001
        base = None
    for m in messages:
        raw = m.pop("turn_tools", None)
        if raw and base is not None:
            try:
                chips = turn_meta.chips(base, raw)
                if chips:
                    m["tools"] = chips
            except Exception:  # noqa: BLE001
                pass
    return messages


def _attach_message_reactions(messages: list[dict], store, viewer_email: str,
                              conn=None) -> list[dict]:
    """Attach the aggregated emoji-reaction list to every message row (one
    batch query), with `mine` set for the viewer's own reactions so the pill
    can render filled/highlighted. Reminder chips and cards aren't reactable
    — only real `message` kind rows carry a reactions list."""
    base = store._base if hasattr(store, "_base") else store
    ids = [m["id"] for m in messages
           if m.get("kind") == "message" and isinstance(m.get("id"), int)]
    if not ids:
        return messages
    try:
        by_id = (base.get_reactions_for_messages(ids, conn=conn) if conn is not None
                 else base.get_reactions_for_messages(ids))
    except Exception:  # noqa: BLE001 — a reactions failure must not break the thread
        return messages
    viewer = (viewer_email or "").strip().lower()
    for m in messages:
        rows = by_id.get(m.get("id"))
        if rows:
            m["reactions"] = [
                {**r, "mine": viewer in r.get("reactors", [])} for r in rows
            ]
    _attach_message_edits(messages, base, ids, conn=conn)
    # Thumbs feedback rides the same attach pass so every message-serving
    # route (detail, poll, tail, shared view) carries it without a fifth
    # call site to forget.
    try:
        fb_by_id = (base.get_feedback_for_messages(ids, conn=conn) if conn is not None
                    else base.get_feedback_for_messages(ids))
    except Exception:  # noqa: BLE001 — a feedback failure must not break the thread
        return messages
    for m in messages:
        rows = fb_by_id.get(m.get("id"))
        if rows:
            m["feedback"] = [
                {**r, "mine": r.get("rater") == viewer} for r in rows
            ]
    return messages


def _displayed_body(raw: str, author: str, task_number) -> str:
    """The text a person SEES for a stored user-row body: the same
    attachment-preamble strip + clean_user_text _project_message applies, so
    an edit's history and its editor work on what was typed, never on the
    "The user attached…" directive the brain reads."""
    row = {"kind": "message", "author": author or "", "body": raw or "",
           "task_number": task_number}
    # viewer == author makes it the viewer's own row, which is the branch
    # that cleans the body.
    a = (author or "").strip().lower()
    viewer = a if "@" in a else (_primary_email() if _is_legacy_primary_author(a) else a)
    return _project_message(row, viewer_email=viewer).get("body") or ""


def _attach_message_edits(messages: list[dict], base, ids: list[int], conn=None) -> None:
    """EDITED MESSAGES: stamp ``edited_at`` and ``edits`` (the
    prior versions, oldest first, as displayed text) onto rows that were
    edited. Every caller passes ONE task's rows; projected rows don't carry
    task_number, so it is resolved off the first id, and the edits query is
    keyed on it (an id from another task simply matches nothing).
    Best-effort — an edits lookup failure never breaks a thread."""
    if not ids:
        return
    try:
        kw = {} if conn is None else {"conn": conn}
        tn = base._task_number_for_message(ids[0], **kw)
        if tn is None:
            return
        found = base.get_message_edits(ids, task_number=tn, **kw)
    except Exception:  # noqa: BLE001
        log.info("message edits attach failed", exc_info=True)
        return
    for m in messages:
        rows = found.get(m.get("id")) if found else None
        if not rows:
            continue
        author = m.get("author") or ""
        m["edited_at"] = rows[-1]["edited_at"]
        m["edits"] = [
            {"body": _displayed_body(r["old_body"], author, tn),
             "edited_at": r["edited_at"]}
            for r in rows
        ]


def _viewer_of(request: Request) -> str:
    """The signed-in viewer's email (lowercased), or "" — what the app-icon
    tier of the task icon is gated on (org_logos.app_icon_ref)."""
    try:
        user = _user_from_session(request) or {}
    except Exception:  # noqa: BLE001
        return ""
    return (user.get("email") or "").strip().lower()


def _enrich_header(header: dict, task: dict, store, viewer: str | None = None,
                   conn=None) -> dict:
    """Attach icon_url, blank, and the tools-used chips to a task header — each
    INDEPENDENTLY. Previously all three shared one try/except, so if a logo
    lookup threw, the ``tools`` key was never set and the web UI silently showed
    no tools-used strip. Now a failure in one field can't drop the others.
    ``viewer`` gates the app-icon tier: a task linked to an org app wears its
    tile icon only for a viewer who can see that app. ``conn``: the task
    list's one connection; None opens one per read as before."""
    base = store._base if hasattr(store, "_base") else store
    kw = {} if conn is None else {"conn": conn}
    try:
        from .. import org_logos
        try:
            header["icon_url"] = org_logos.task_icon_ref(base, task, viewer, **kw)
        except Exception:  # noqa: BLE001
            header["icon_url"] = None
        try:
            header["blank"] = org_logos.is_blank_meeting(base, task, **kw)
        except Exception:  # noqa: BLE001
            header["blank"] = False
    except Exception:  # noqa: BLE001
        header.setdefault("icon_url", None)
    try:
        from .. import turn_meta
        header["tools"] = turn_meta.chips(base, task.get("tools_used"))
    except Exception:  # noqa: BLE001
        header["tools"] = []
    return header


@router.get("/logo/{domain}")
async def api_logo(domain: str, request: Request):
    """Serve a brand/org logo as an image with an immutable long cache.

    Task/chip payloads reference this by URL (org_logos.logo_ref) instead of
    embedding data URIs, so the JSON stays small and the browser caches each
    logo once. Public — logos aren't sensitive — so it's cacheable without a
    session. Cache-only first; warms off the loop on a miss (rare)."""
    from .. import org_logos
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    try:
        uri = org_logos.resolve(base, domain, fetch=False)
        if not uri:
            # Single-flight on a private pool: concurrent misses
            # for one domain share ONE fetch, and a slow site never parks the
            # shared default executor. shield: a timed-out waiter must not
            # cancel the fetch other waiters joined.
            fut = org_logos.fetch_single_flight(base, domain)
            uri = None if fut is None else await asyncio.wait_for(
                asyncio.shield(asyncio.wrap_future(fut)), timeout=8)
    except Exception:  # noqa: BLE001
        uri = None
    if not uri or "," not in uri:
        return Response(status_code=404)
    head, b64 = uri.split(",", 1)
    ctype = "image/png"
    if head.startswith("data:") and ";" in head:
        ctype = head[5:].split(";", 1)[0] or "image/png"
    try:
        data = base64.b64decode(b64)
    except Exception:  # noqa: BLE001
        return Response(status_code=404)
    return Response(
        content=data, media_type=ctype,
        headers={"Cache-Control": "public, max-age=604800, immutable"},
    )


# ---------------------------------------------------------------------------
# GET /api/tasks/{n}/attachments/{filename} — serve a saved chat attachment
# ---------------------------------------------------------------------------
#
# Auth-gated like every other /api endpoint and scoped to the task. Serves the
# file the composer uploaded (saved by _save_task_attachments under the task
# workspace's attachments/ dir). Default is INLINE (so an image previews in a
# browser tab); ``?download=1`` forces a download. PATH-SAFE: only the basename
# is used and the resolved path must stay inside the attachments dir, so a
# ``../`` or absolute filename can't escape the workspace.

# Extension → media type for the small set of things the composer accepts.
# mimetypes.guess_type covers the long tail; this pins a few it gets wrong/
# misses (heic, svg) and keeps images inline-previewable.
# Attachments are served from the APP
# origin, so a scriptable file opened in a tab runs with the viewer's session.
# Every attachment gets nosniff (a .txt/.png can never be sniffed into HTML);
# the scriptable non-HTML types (SVG, XML/XHTML, a .js opened directly) are
# served in an opaque-origin sandbox: scripts may run, but never as this
# origin, so they cannot read /api/* or ride the session cookie.
#
# .html/.htm ARE in the set now: a page.html plus
# a sibling page.js ('self') ran as the app origin with full /api/* access.
# The catch was sibling files: a sandboxed (opaque-origin) document does not
# send the SameSite=Lax session cookie on its css/js/image sub-requests. So an
# inline HTML open is REDIRECTED to a capability path,
#   /api/tasks/N/attachments/~v/<token>/page.html
# and its relative siblings resolve under the same ~v/<token>/ prefix, where
# the token (not a cookie) authorizes them. Every ~v response is sandboxed too,
# so a sibling .js runs in the page's opaque origin and never as Neo.
# ?download=1 is unchanged (attachment disposition, no redirect).
_SANDBOXED_ATTACHMENT_EXTS = frozenset({
    ".svg", ".svgz", ".xml", ".xhtml", ".xht", ".xsl", ".xslt",
    ".js", ".mjs", ".html", ".htm",
})
_HTML_EXTS = (".html", ".htm")
ATTACHMENT_SANDBOX_CSP = "sandbox allow-scripts allow-forms allow-popups"


# The browser acts on the TYPE we send, not on the name, and many more names
# than the ones above are sent as a page: .shtml is text/html, .rdf, .rss and
# .kml are XML (an XML page can load a script). So the type decides too.
_SCRIPTABLE_CTYPE = re.compile(
    r"html|script|[/+-]xml$|/xsl|^multipart/|^message/", re.IGNORECASE)


def _attachment_ctype(name: str) -> str:
    """The type a saved attachment is sent as.

    A compressed file is sent as plain bytes. ``guess_type`` calls
    ``page.html.gz`` "text/html, compressed with gzip"; sent without the
    second half, a file that was never compressed opened as a page of Neo."""
    import mimetypes
    ext = os.path.splitext(name)[1].lower()
    if ext in _ATTACHMENT_CTYPE_OVERRIDES:
        return _ATTACHMENT_CTYPE_OVERRIDES[ext]
    ctype, packed = mimetypes.guess_type(name)
    return "application/octet-stream" if packed or not ctype else ctype


def _attachment_security_headers(ext: str, ctype: str = "") -> dict[str, str]:
    headers = {"X-Content-Type-Options": "nosniff"}
    if (ext or "").lower() in _SANDBOXED_ATTACHMENT_EXTS or _SCRIPTABLE_CTYPE.search(ctype or ""):
        headers["Content-Security-Policy"] = ATTACHMENT_SANDBOX_CSP
    return headers


_ATTACHMENT_CTYPE_OVERRIDES = {
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
}

# --- Attachment links: login-gated by default, signed ONLY when shared ------
#
# Thread artifacts are visible to THREAD MEMBERS (owner + task_shares) and
# nobody else. Auto-signing every projected link with a long-lived ?sig= would
# open the file for ANYONE (and a signed .html also mints a cookie unlocking
# the task's other files), making every thread artifact effectively public. So
# a signature exists only when the file is shared as "anyone with the link";
# otherwise a link is login-gated and restricted to thread members.
#
# Now:
#   * A link carries a sig only when the file has an "anyone with the link"
#     row (Store.attachment_public_shares), made explicitly by the task owner
#     or a super admin (POST /api/tasks/{n}/attachment-shares) or by an
#     approved publish whose recipient must fetch it unauthenticated (Buffer).
#   * The sig binds the share's created_at, and verification re-reads the row
#     on EVERY request: unsharing revokes every link at once, and re-sharing
#     mints a new generation rather than reviving the old links.
#   * Everyone else follows the plain URL: a logged-out browser is redirected
#     to /login?next=<url>, and after sign-in a thread member gets the file
#     while a non-member gets a 404.
#
# The salts were bumped from "echo-attach" / "echo-attach-page" to "-v2" so
# every link signed under the old public-by-default rule is dead. Do NOT
# "fix" a revocation by rotating VULCAN_SESSION_SECRET — that logs everyone out.
_ATTACH_SALT = "echo-attach-v2"
_ATTACH_PAGE_SALT = "echo-attach-page-v2"
_ATTACH_URL_RE = re.compile(
    r"/api/tasks/(\d+)/attachments/([A-Za-z0-9._\-%]+)"
)


def _attach_serializer():
    import os as _os
    from itsdangerous import URLSafeTimedSerializer
    from neo.core.config import signing_secret as _signing_secret
    secret = _signing_secret()
    return URLSafeTimedSerializer(secret, salt=_ATTACH_SALT)


def _sign_attach(task_number: int, filename: str, generation: int) -> str:
    """Sig for ONE shared file. ``generation`` is the share row's created_at;
    a sig only verifies against the row that minted it."""
    return _attach_serializer().dumps([int(task_number), filename, int(generation)])


def _verify_attach(token: str, store) -> tuple | None:
    """(task_number, filename) for a sig whose share row is live and of the
    same generation, else None. Expiry is the share row's, not the token's: a
    link lives exactly as long as the owner leaves the file shared."""
    if not token or store is None:
        return None
    try:
        data = _attach_serializer().loads(token)
        tn, fn, gen = int(data[0]), str(data[1]), int(data[2])
    except Exception:  # noqa: BLE001 — bad/old-salt/old-shape token
        return None
    base = store._base if hasattr(store, "_base") else store
    try:
        row = base.attachment_public_share(tn, fn)
    except Exception:  # noqa: BLE001 — fail closed
        return None
    if not row or int(row.get("created_at") or -1) != gen:
        return None
    return (tn, fn)


# A shared link authorizes ONE file — but when that file is an HTML page, the
# page is unusable without its own css/js/data, which the browser fetches as
# bare relative URLs that carry no sig (older card links in
# a task). Serving a validly signed .html also sets a short-lived cookie scoped
# to that task's attachments path, accepted for the task's other files. The
# cookie names the PAGE's share generation and is re-checked against the live
# row on every use, so unsharing the page kills the cookie too.
_ATTACH_PAGE_MAX_AGE = 12 * 3600


def _page_serializer():
    import os as _os
    from itsdangerous import URLSafeTimedSerializer
    from neo.core.config import signing_secret as _signing_secret
    secret = _signing_secret()
    return URLSafeTimedSerializer(secret, salt=_ATTACH_PAGE_SALT)


def _sign_attach_page(task_number: int, page: str, generation: int) -> str:
    return _page_serializer().dumps([int(task_number), page, int(generation)])


def _verify_attach_page(token: str, task_number: int, store) -> bool:
    if not token or store is None:
        return False
    try:
        data = _page_serializer().loads(token, max_age=_ATTACH_PAGE_MAX_AGE)
        tn, page, gen = int(data[0]), str(data[1]), int(data[2])
    except Exception:  # noqa: BLE001
        return False
    if tn != int(task_number):
        return False
    base = store._base if hasattr(store, "_base") else store
    try:
        row = base.attachment_public_share(tn, page)
    except Exception:  # noqa: BLE001
        return False
    return bool(row) and int(row.get("created_at") or -1) == gen


# The sibling capability for a sandboxed HTML view (see
# _SANDBOXED_ATTACHMENT_EXTS). [task, kind, who, gen]: kind "u" = a signed-in
# viewer (who = their owner scope, "" when multi-user is off), kind "s" = a
# public share (who = page filename, gen = share generation). Re-checked on
# every sibling request; 12h max.
_ATTACH_VIEW_SALT = "neo-attach-view-v1"
_ATTACH_VIEW_MAX_AGE = 12 * 3600


def _view_serializer():
    from itsdangerous import URLSafeTimedSerializer
    from neo.core.config import signing_secret as _signing_secret
    return URLSafeTimedSerializer(_signing_secret(), salt=_ATTACH_VIEW_SALT)


def _sign_attach_view(task_number: int, kind: str, who: str, gen: int = 0) -> str:
    return _view_serializer().dumps([int(task_number), kind, who or "", int(gen)])


def _email_can_access(task: dict, scope: str, store) -> bool:
    """_can_access for a scope with no request (a sibling of a sandboxed page)."""
    owner = (task.get("owner_email") or "").strip().lower() or None
    if owner == scope:
        return True
    try:
        if store.task_shared_with(task.get("task_number"), scope):
            return True
    except Exception:  # noqa: BLE001 — fail closed
        return False
    return owner is None and _is_primary_scope(scope)


def _verify_attach_view(token: str, task: dict, store) -> bool:
    if not token or store is None or not task:
        return False
    try:
        tn, kind, who, gen = _view_serializer().loads(token, max_age=_ATTACH_VIEW_MAX_AGE)
        tn, gen = int(tn), int(gen)
    except Exception:  # noqa: BLE001 — bad/expired/forged
        return False
    if tn != int(task.get("task_number") or -1):
        return False
    base = store._base if hasattr(store, "_base") else store
    if kind == "s":
        try:
            row = base.attachment_public_share(tn, str(who))
        except Exception:  # noqa: BLE001
            return False
        return bool(row) and int(row.get("created_at") or -1) == gen
    if kind == "u":
        if not who:
            return True  # single-user deployment: any signed-in viewer
        return _email_can_access(task, str(who).strip().lower(), base)
    return False


_ATTACH_URL_Q_RE = re.compile(
    r"/api/tasks/(\d+)/attachments/([A-Za-z0-9._\-%]+)(\?[A-Za-z0-9._%\-=&]*)?"
)


def _public_shares_for(store, task_number: int, cache: dict | None = None) -> dict:
    """{filename: live share row} for a task, memoized per call site."""
    if cache is not None and task_number in cache:
        return cache[task_number]
    shares: dict = {}
    if store is not None:
        base = store._base if hasattr(store, "_base") else store
        try:
            shares = base.list_attachment_public_shares(int(task_number)) or {}
        except Exception:  # noqa: BLE001 — fail closed: nothing is shared
            shares = {}
    if cache is not None:
        cache[task_number] = shares
    return shares


def _sign_attach_urls_in_text(text: str, store=None, _cache: dict | None = None) -> str:
    """Append a sig to every /api/tasks/N/attachments/FILE URL in a string
    WHOSE FILE IS SHARED with "anyone with the link". Every other URL is left
    exactly as written: it is a login-gated link that a thread member opens
    after the /login?next= bounce. No store → nothing is signed (fail closed).
    URLs that already carry a query get '&sig=' appended; already-signed URLs
    are left untouched."""
    if not text or "/attachments/" not in text or store is None:
        return text
    cache = _cache if _cache is not None else {}

    def _repl(m: "re.Match") -> str:
        whole = m.group(0)
        q = m.group(3) or ""
        if "sig=" in q:
            return whole  # already signed
        try:
            import urllib.parse as _up
            tn = int(m.group(1))
            fname = _up.unquote(m.group(2))
            row = _public_shares_for(store, tn, cache).get(fname)
            if not row:
                return whole  # not shared: stays login-gated
            sig = _sign_attach(tn, fname, int(row["created_at"]))
        except Exception:  # noqa: BLE001
            return whole
        return f"{whole}{'&' if q else '?'}sig={sig}"

    return _ATTACH_URL_Q_RE.sub(_repl, text)


def _sign_message_attachments(messages: list, store=None) -> list:
    """Sign the SHARED attachment URLs in a projected message list (inline
    body links + the structured attachments[].url tiles) and mark each tile
    ``public`` so the UI can show the "Anyone with link" state. Unshared files
    stay plain, login-gated URLs. Mutates in place + returns it."""
    cache: dict = {}
    for msg in messages:
        body = msg.get("body")
        if isinstance(body, str):
            msg["body"] = _sign_attach_urls_in_text(body, store, cache)
        for att in (msg.get("attachments") or []):
            u = att.get("url") or ""
            m = _ATTACH_URL_Q_RE.search(u) if u else None
            if m:
                try:
                    import urllib.parse as _up
                    att["public"] = bool(_public_shares_for(
                        store, int(m.group(1)), cache,
                    ).get(_up.unquote(m.group(2))))
                except Exception:  # noqa: BLE001
                    att["public"] = False
            if u and "sig=" not in u:
                att["url"] = _sign_attach_urls_in_text(u, store, cache)
    return messages


class _Attachment:
    """One attachment, held open. A turn can swap the name for a link to a file
    only Neo may read, so what is served is this very file, not its path."""

    def __init__(self, fh, name: str):
        self.fh, self.name, self.suffix = fh, name, os.path.splitext(name)[1]
        self.path = f"/proc/self/fd/{fh.fileno()}"

    def response(self, **kw):
        from starlette.responses import FileResponse
        resp = FileResponse(self.path, stat_result=os.fstat(self.fh.fileno()), **kw)
        resp.held = self  # open until the answer is out
        return resp


def _attachment_file(task: dict, filename: str) -> _Attachment | None:
    """A task attachment, or None. PATH-SAFE: a bare basename only, in the
    workspace's attachments/ or slack_attachments/, through no link of a turn."""
    base = os.path.basename((filename or "").replace("\\", "/"))
    if (not base or base in (".", "..") or "/" in filename or "\\" in filename
            or ".." in filename):
        return None
    ws = _resolve_workspace(task)
    for _sub in ("attachments", "slack_attachments"):
        try:
            return _Attachment(safe_files.open_read(ws / _sub / base), base)
        except OSError:
            continue
    return None


# ---------------------------------------------------------------------------
# GET /api/tasks/{n}/browser-runs/{run}/state
# ---------------------------------------------------------------------------
#
# Live / finished / died for a browser card, so a dead run can be told from a
# live one. Computed by the server from
# the manifest + /proc (neo.domain.browser_run_state), never from what the
# run says about itself. Login-gated and task-scoped like job-liveness (no
# ?sig: a public frame link does not extend to probing the task's processes);
# the run id is confined to THIS task's attachments dir.
@router.get("/tasks/{task_number}/browser-runs/{run}/state")
def api_task_browser_run_state(task_number: int, run: str, request: Request):
    from neo.domain import browser_run_state as _brs

    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    bstore = store._base if hasattr(store, "_base") else store
    task = bstore.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    try:
        data = _brs.run_state(_resolve_workspace(task) / "attachments", run)
    except _brs.RunStateRefused as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if data is None:
        return _not_found()
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


def _is_browser_navigation(request: Request) -> bool:
    """A HUMAN opening the URL in a browser tab (typed, tapped, opened in
    Safari from the iOS app), as opposed to a fetch()/<img>/HEAD preflight.

    GET only (Buffer's HEAD preflight keeps its JSON). Fetch metadata wins
    when the browser sends it: Sec-Fetch-Dest "document" (or mode "navigate"
    for a top-level/iframe load) is a navigation, and any other explicit Dest
    ("image", "empty" for fetch()) is NOT, even if its Accept lists text/html.
    Without fetch metadata, fall back to Accept: text/html, which browsers
    send on navigations and fetch()/<img> do not."""
    if request.method != "GET":
        return False
    dest = (request.headers.get("sec-fetch-dest") or "").strip().lower()
    mode = (request.headers.get("sec-fetch-mode") or "").strip().lower()
    if dest in ("document", "iframe", "frame") or mode == "navigate":
        return True
    if dest:
        return False
    return "text/html" in (request.headers.get("accept") or "")


def _attachment_unavailable_page(request: Request, user: dict | None,
                                 status_code: int = 404):
    """The Neo page a human gets instead of raw {"error":"not_found"} JSON
    (the iOS app opened an image in Safari, whose
    cookie jar held a DIFFERENT account, and Avery saw 21 bytes of JSON).

    ONE page for "not yours" and "missing": it must never disclose whether
    another tenant's task or file exists. It names the signed-in account and
    offers Switch account (sign out, then back to this exact URL) + Open Neo."""
    from urllib.parse import quote

    here = request.url.path + (("?" + request.url.query) if request.url.query else "")
    email = ""
    if isinstance(user, dict):
        email = (user.get("email") or "").strip()
    switch_url = ("/logout?next=" + quote(here, safe="")) if email else ""
    return request.app.state.templates.TemplateResponse(
        request,
        "attachment_unavailable.html",
        {"email": email, "switch_url": switch_url},
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


# GET + HEAD: Buffer's image fetcher HEADs the URL before downloading it —
# a GET-only route 405'd the preflight and every Buffer publish with an
# image died with a 502 (the owner's two Publish taps).
@router.api_route(
    "/tasks/{task_number}/attachments/{filename}", methods=["GET", "HEAD"]
)
def api_task_attachment(task_number: int, filename: str, request: Request):
    import os

    # Signed link (?sig=…): authorizes THIS file without a session, so an
    # attachment link works in any browser/tab (the Neo desktop app opens links
    # in the external browser, which isn't signed in as the owner → 404 before).
    # The signature binds task_number+filename and expires, so it can't be
    # tampered to reach other files/tasks.
    # Only a file shared "anyone with the link" has a sig that verifies; the
    # share row is re-read here on every request, so unsharing revokes.
    sig = request.query_params.get("sig")
    _vstore = request.app.state.store
    signed_ok = bool(sig and _verify_attach(sig, _vstore) == (task_number, filename))
    # Sub-resource of a shared page (see _sign_attach_page): the cookie the
    # signed HTML set authorizes this task's other files while the page stays
    # shared.
    page_cookie = request.cookies.get(f"echo_att_{int(task_number)}")
    page_ok = bool(page_cookie and _verify_attach_page(page_cookie, task_number, _vstore))

    if not signed_ok and not page_ok:
        user = _user_from_session(request)
        if not user:
            # A human opening the link in a fresh/incognito tab (browser
            # navigation, Accept: text/html) gets sent to sign-in and then
            # back to this exact URL — a bare {"error":"unauthenticated"}
            # is a dead end for them. SPA/API fetches (Accept: */*, images,
            # Buffer's HEAD preflight) keep the fast JSON 401.
            if _is_browser_navigation(request):
                from urllib.parse import quote

                nxt = request.url.path
                if request.url.query:
                    nxt += "?" + request.url.query
                from starlette.responses import RedirectResponse

                return RedirectResponse(
                    "/login?next=" + quote(nxt, safe=""), status_code=302
                )
            return _unauth()

    store = _scoped_store(request)
    # Base store + _can_access: a scoped get_task returns None for a task you
    # don't OWN, which would 404 an attachment in a task legitimately SHARED
    # with you. Access = owner OR shared; a task you can't access still 404s
    # (so you never see attachments outside your tasks).
    bstore = store._base if hasattr(store, "_base") else store
    # A human navigation gets a Neo page for every refusal below, never raw
    # JSON; the SAME page for "not yours" and "missing" (no existence leak).
    # fetch()/<img>/HEAD keep the JSON 404 exactly as before.
    _nav = _is_browser_navigation(request)

    def _refuse():
        if _nav:
            return _attachment_unavailable_page(request, _user_from_session(request))
        return _not_found()

    task = bstore.get_task(task_number)
    if not task:
        return _refuse()
    if not (signed_ok or page_ok) and not _can_access(task, request):
        return _refuse()

    # PATH-SAFE basename + containment (see _attachment_file). Files live
    # under "attachments" (web uploads) and "slack_attachments" (images posted
    # in the linked Slack thread).
    target = _attachment_file(task, filename)
    if target is None:
        return _refuse()
    base = target.name

    ext = target.suffix.lower()
    ctype = _attachment_ctype(base)
    download = request.query_params.get("download") in ("1", "true", "yes")
    disposition = "attachment" if download else "inline"
    if ext in _HTML_EXTS and not download and request.method == "GET":
        # View it sandboxed, with its siblings under a capability path.
        from urllib.parse import quote as _q
        from starlette.responses import RedirectResponse
        if signed_ok:
            _row = _vstore.attachment_public_share(task_number, filename) or {}
            tok = _sign_attach_view(task_number, "s", filename,
                                    int(_row.get("created_at") or 0))
        elif page_ok:
            tok = _sign_attach_view(task_number, "s", _page_of_cookie(page_cookie),
                                    _page_gen_of_cookie(page_cookie))
        else:
            tok = _sign_attach_view(task_number, "u", _scope(request) or "")
        redirect = RedirectResponse(
            f"/api/tasks/{int(task_number)}/attachments/~v/{tok}/{_q(base)}",
            status_code=302, headers={"Cache-Control": "no-store",
                                      "Referrer-Policy": "no-referrer"})
        if signed_ok:
            _set_page_cookie(redirect, _vstore, task_number, filename)
        return redirect
    # Uploaded media (images/PDFs) is immutable once saved, so a long immutable
    # cache keeps re-previews instant. But html/css/js attachments are LIVE app
    # surfaces Neo iterates on in place (e.g. an interactive review page)
    # — an immutable cache pinned users to week-old UI until they
    # got a brand-new URL. Those revalidate instead (FileResponse sends
    # ETag/Last-Modified, so an unchanged file is a cheap 304).
    if target.suffix.lower() in (".html", ".htm", ".css", ".js", ".json"):
        cache = "private, no-cache"
    else:
        cache = "private, max-age=604800, immutable"
    headers = {
        "Cache-Control": cache,
        "Content-Disposition": f'{disposition}; filename="{base}"',
        **_attachment_security_headers(ext, ctype),
    }
    resp = target.response(media_type=ctype, headers=headers)
    if signed_ok and ext in (".html", ".htm"):
        _set_page_cookie(resp, _vstore, task_number, filename)
    return resp


def _set_page_cookie(resp, _vstore, task_number: int, filename: str) -> None:
    """The page grant (see _sign_attach_page): its relative css/js/data
    requests carry this cookie instead of a per-file sig. Bound to the
    page's live share generation."""
    _row = _vstore.attachment_public_share(task_number, filename) or {}
    resp.set_cookie(
        f"echo_att_{int(task_number)}",
        _sign_attach_page(task_number, filename, int(_row.get("created_at") or 0)),
        max_age=_ATTACH_PAGE_MAX_AGE,
        path=f"/api/tasks/{int(task_number)}/attachments",
        httponly=True, secure=True, samesite="lax",
    )


def _page_of_cookie(token: str) -> str:
    try:
        return str(_page_serializer().loads(token, max_age=_ATTACH_PAGE_MAX_AGE)[1])
    except Exception:  # noqa: BLE001
        return ""


def _page_gen_of_cookie(token: str) -> int:
    try:
        return int(_page_serializer().loads(token, max_age=_ATTACH_PAGE_MAX_AGE)[2])
    except Exception:  # noqa: BLE001
        return -1


@router.api_route(
    "/tasks/{task_number}/attachments/~v/{token}/{filename}", methods=["GET", "HEAD"]
)
def api_task_attachment_view(task_number: int, token: str, filename: str,
                             request: Request):
    """A sandboxed HTML attachment and its siblings. The token in the
    path is the whole authorization (the sandboxed page sends no cookie);
    every response is sandboxed and never leaks the token as a Referer."""

    bstore = request.app.state.store
    base_store = bstore._base if hasattr(bstore, "_base") else bstore
    task = base_store.get_task(task_number)
    if not task or not _verify_attach_view(token, task, base_store):
        return _not_found()
    try:
        _kind, _who = _view_serializer().loads(token, max_age=_ATTACH_VIEW_MAX_AGE)[1:3]
    except Exception:  # noqa: BLE001
        return _not_found()
    target = _attachment_file(task, filename)
    if target is None:
        return _not_found()
    ext = target.suffix.lower()
    ctype = _attachment_ctype(target.name)
    headers = {
        "Cache-Control": "private, no-cache",
        "Content-Disposition": f'inline; filename="{target.name}"',
        "Referrer-Policy": "no-referrer",
        **_attachment_security_headers(ext, ctype),
        # Siblings included: whatever this path serves is opaque-origin.
        "Content-Security-Policy": ATTACHMENT_SANDBOX_CSP,
    }
    resp = target.response(media_type=ctype, headers=headers)
    if _kind == "s" and ext in _HTML_EXTS and str(_who) == target.name:
        # The shared page itself: keep the legacy page cookie for links
        # that reach its siblings by the plain path.
        _set_page_cookie(resp, base_store, task_number, target.name)
    return resp


# ---------------------------------------------------------------------------
# GET /api/tasks/{n}/job-liveness?job=<detach name>&watch=<rel path>...
# ---------------------------------------------------------------------------
#
# The truth line on a progress card: whether the underlying job is alive.
# Computed by
# the server from /proc + the job's own files, never from what the feed says.
# Login-gated and task-scoped like attachments (no ?sig: a public link to a
# feed does not extend to stat-ing the task's workspace); every name and path
# is confined to THIS task's workspace by neo.core.job_liveness.
@router.get("/tasks/{task_number}/job-liveness")
def api_task_job_liveness(task_number: int, request: Request):
    from neo.core import job_liveness as _jl

    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    bstore = store._base if hasattr(store, "_base") else store
    task = bstore.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    job = request.query_params.get("job") or None
    watch = request.query_params.getlist("watch")
    # The access check above runs on EVERY request; only the /proc + file
    # walk behind it is shared, for a few seconds, across viewers of the same
    # (task, job, watch). Opening a long thread fires dozens of these at once:
    # each is cheap alone, the pile queued the threadpool.
    key = (int(task_number), job, tuple(watch))
    data = _liveness_cache_get(key)
    if data is None:
        try:
            data = _liveness_single_flight(
                key, lambda: _jl.liveness(_resolve_workspace(task), job, watch))
        except _jl.LivenessRefused as e:
            return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


LIVENESS_CACHE_TTL_SECS = 3.0
_LIVENESS_CACHE_MAX = 2048
_liveness_cache: dict = {}
_liveness_cache_lock = threading.Lock()
_liveness_clock = time.monotonic  # test seam


def _liveness_cache_get(key):
    now = _liveness_clock()
    with _liveness_cache_lock:
        hit = _liveness_cache.get(key)
        if hit is not None and now - hit[0] < LIVENESS_CACHE_TTL_SECS:
            return hit[1]
    return None


_liveness_inflight: dict = {}


def _liveness_single_flight(key, compute):
    """``compute()`` once per key at a time (slow_diag11).

    The 3s cache above is filled only AFTER the walk, so every request that
    arrives while the first walk is still running (a thread opened in several
    tabs, each polling several cards) misses and walks the same tree again.
    Each walk is thousands of GIL-releasing stat calls, and on a loaded box
    each release can cost a scheduler slice, so the duplicates pile up and
    make each other slower. Followers wait for the leader's answer instead;
    if the leader fails (or takes over 15s) a follower computes for itself,
    so an error is never shared and nobody waits unboundedly."""
    with _liveness_cache_lock:
        flight = _liveness_inflight.get(key)
        leader = flight is None
        if leader:
            flight = _liveness_inflight[key] = {"done": threading.Event(),
                                                "data": None}
    if not leader:
        if flight["done"].wait(15.0) and flight["data"] is not None:
            return flight["data"]
        data = compute()
        _liveness_cache_put(key, data)
        return data
    try:
        data = compute()
        flight["data"] = data
        _liveness_cache_put(key, data)
        return data
    finally:
        with _liveness_cache_lock:
            _liveness_inflight.pop(key, None)
        flight["done"].set()


def _liveness_cache_put(key, data) -> None:
    now = _liveness_clock()
    with _liveness_cache_lock:
        if len(_liveness_cache) >= _LIVENESS_CACHE_MAX:
            for k in [k for k, v in _liveness_cache.items()
                      if now - v[0] >= LIVENESS_CACHE_TTL_SECS]:
                _liveness_cache.pop(k, None)
            if len(_liveness_cache) >= _LIVENESS_CACHE_MAX:
                _liveness_cache.clear()
        _liveness_cache[key] = (now, data)


# ---------------------------------------------------------------------------
# "Anyone with the link" — per-attachment public sharing
# ---------------------------------------------------------------------------
#
#   GET    /api/tasks/{n}/attachment-shares            thread members: which
#                                                      files are public
#   POST   /api/tasks/{n}/attachment-shares            {filename, expires_in_days?}
#   DELETE /api/tasks/{n}/attachment-shares/{filename}
#
# Writes are for the task OWNER or a SUPER ADMIN only — a sharee can read the
# thread's files but cannot publish them to the world. The POST returns the
# absolute signed link; unsharing kills every link minted for that file.


def _may_publish_attachments(task: dict, request: Request) -> bool:
    scope = _scope(request)
    if scope is None:
        return True  # single-tenant / primary-user surface
    owner = (task.get("owner_email") or "").strip().lower() or None
    if owner == scope or (owner is None and _is_primary_scope(scope)):
        return True
    try:
        base = request.app.state.store
        role = ((base.get_user(scope) or {}).get("role") or "").strip().lower()
    except Exception:  # noqa: BLE001 — fail closed
        return False
    return role in ("super_admin", "owner")


def _public_attachment_url(task_number: int, filename: str, row: dict) -> str:
    import urllib.parse as _up
    base_url = _neo_oc().public_base_url().rstrip("/")
    return (f"{base_url}/api/tasks/{int(task_number)}/attachments/"
            f"{_up.quote(filename)}?sig="
            f"{_sign_attach(task_number, filename, int(row['created_at']))}")


def _attachment_share_target(task_number: int, request: Request):
    """(user, base, task) or a JSONResponse to return."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    base = request.app.state.store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    return user, base, task


@router.get("/tasks/{task_number}/attachment-shares")
def api_attachment_shares(task_number: int, request: Request):
    got = _attachment_share_target(task_number, request)
    if isinstance(got, JSONResponse):
        return got
    _user, base, task = got
    rows = base.list_attachment_public_shares(task_number)
    return JSONResponse({
        "can_manage": _may_publish_attachments(task, request),
        "shares": [
            {"filename": fn, "created_by": r.get("created_by"),
             "created_at": r.get("created_at"), "expires_at": r.get("expires_at")}
            for fn, r in sorted(rows.items())
        ],
    })


@router.post("/tasks/{task_number}/attachment-shares")
async def api_attachment_share(task_number: int, request: Request):
    got = _attachment_share_target(task_number, request)
    if isinstance(got, JSONResponse):
        return got
    user, base, task = got
    if not _may_publish_attachments(task, request):
        return JSONResponse({
            "ok": False, "error": "owner_publishes_attachments",
            "detail": "Only the thread's owner (or a super admin) can make a "
                      "file viewable by anyone with the link.",
        }, status_code=403)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    filename = str((payload or {}).get("filename") or "").strip()
    target = _attachment_file(task, filename) if filename else None
    if target is None:
        return _not_found("attachment_not_found")
    expires_at = None
    days = (payload or {}).get("expires_in_days")
    if days not in (None, "", 0):
        try:
            d = float(days)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "bad_expiry"}, status_code=400)
        if d <= 0 or d > 3650:
            return JSONResponse({"ok": False, "error": "bad_expiry"}, status_code=400)
        expires_at = int(time.time() + d * 86400)
    row = base.share_attachment_public(
        task_number, target.name,
        created_by=(user.get("email") or "").strip().lower() or None,
        expires_at=expires_at,
    )
    log.info("attachment made public: task=%s file=%s by=%s expires=%s",
             task_number, target.name, user.get("email"), row.get("expires_at"))
    return JSONResponse({
        "ok": True, "filename": target.name,
        "created_at": row["created_at"], "expires_at": row.get("expires_at"),
        "url": _public_attachment_url(task_number, target.name, row),
    })


@router.delete("/tasks/{task_number}/attachment-shares/{filename}")
def api_attachment_unshare(task_number: int, filename: str, request: Request):
    got = _attachment_share_target(task_number, request)
    if isinstance(got, JSONResponse):
        return got
    user, base, task = got
    if not _may_publish_attachments(task, request):
        return JSONResponse({
            "ok": False, "error": "owner_publishes_attachments",
            "detail": "Only the thread's owner (or a super admin) can change "
                      "who can open this file.",
        }, status_code=403)
    removed = base.unshare_attachment_public(task_number, filename)
    log.info("attachment unshared: task=%s file=%s by=%s removed=%s",
             task_number, filename, user.get("email"), removed)
    return JSONResponse({"ok": True, "removed": bool(removed)})


def _share_initials(email: str | None, name: str | None = None) -> str:
    """Up to two letters for a sharee's avatar: first + last word of their
    display name when the users table has one, else the email local part split
    on . _ - after dropping any +tag ("jordan.rivera@x" -> "JR",
    "jordan@x" -> "J")."""
    import re
    words = [w for w in re.split(r"[\s]+", (name or "").strip()) if w]
    if not words:
        local = (email or "").split("@", 1)[0].split("+", 1)[0]
        words = [w for w in re.split(r"[._+\-]+", local) if w]
    words = [w for w in words if w[0].isalnum()] or words
    if not words:
        return "?"
    first = words[0][0]
    last = words[-1][0] if len(words) > 1 else ""
    return (first + last).upper()


def _msg_counts(base, nums, conn=None) -> dict:
    """Messages per thread, in ONE grouped query over the whole set (never an
    N+1 over the visible page).

    Shared by the list and the detail endpoint on purpose: the list sorts by
    this number, and a search hit older than the loaded page is fetched from
    the detail endpoint. If only the list counted, such a row would sort as
    though it had no messages at all.
    """
    nums = [int(n) for n in nums if n is not None]
    if not nums:
        return {}
    qmarks = ",".join("?" * len(nums))
    import contextlib
    with (base._conn() if conn is None else contextlib.nullcontext(conn)) as c:
        rows = c.execute(
            f"SELECT task_number, COUNT(*) FROM vulcan_thread_messages "
            f"WHERE kind = 'message' AND task_number IN ({qmarks}) "
            f"GROUP BY task_number", nums,
        ).fetchall()
    return {int(r[0]): int(r[1]) for r in rows}


# One task-list computation per viewer per short window. Every
# open device polls this list every few seconds; with the handler in the
# threadpool those polls ran CONCURRENTLY, each re-doing ~0.7 s of SQLite,
# and the box's CPU and the shared pool went with them. The first poll in a
# window computes, the others wait for and share its result. The window is
# shorter than any poll interval, so nobody sees a stale list.
_TASKS_SINGLE_FLIGHT_SECS = 2.0
_TASKS_FLIGHT: dict[str, tuple[float, bytes]] = {}
_TASKS_FLIGHT_LOCKS: dict[str, threading.Lock] = {}
_TASKS_FLIGHT_GUARD = threading.Lock()


def _forget_task_list() -> None:
    """Drop every in-flight/cached task list: a write this process just made
    must show on the very next poll, not after the 2s window (a purge then a
    list within the window returned the purged task)."""
    with _TASKS_FLIGHT_GUARD:
        _TASKS_FLIGHT.clear()
    # Search answers too: a task created/deleted/shared here must not wait
    # out the search cache window (_SEARCH_CACHE above).
    with _SEARCH_GUARD:
        _SEARCH_CACHE.clear()


def _busts_task_list(fn):
    """Wrap a task-mutating handler so the cached list is dropped after it
    runs, whether the handler is a coroutine or a plain function."""
    import functools
    import inspect

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def _async(*a, **kw):
            try:
                return await fn(*a, **kw)
            finally:
                _forget_task_list()
        return _async

    @functools.wraps(fn)
    def _sync(*a, **kw):
        try:
            return fn(*a, **kw)
        finally:
            _forget_task_list()
    return _sync


def _single_flight(key: str, compute):
    """Return compute()'s JSON bytes, shared with every caller of ``key``
    inside the window. Callers that arrive while one computes block on the
    key's lock and then read the fresh value instead of recomputing."""
    with _TASKS_FLIGHT_GUARD:
        lock = _TASKS_FLIGHT_LOCKS.setdefault(key, threading.Lock())
    with lock:
        hit = _TASKS_FLIGHT.get(key)
        if hit and time.monotonic() - hit[0] < _TASKS_SINGLE_FLIGHT_SECS:
            return hit[1]
        body = compute()
        _TASKS_FLIGHT[key] = (time.monotonic(), body)
        return body


@router.get("/tasks")
def api_tasks(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    # Viewer in the key: the app-icon tier is per-viewer (org_logos.
    # app_icon_ref), so a body computed for one viewer must never be served to
    # another — even when the scope is shared (single-tenant: scope is None).
    key = (f"{_scope(request) or ''}|{_viewer_of(request)}|"
           f"{(request.query_params.get('view') or '').strip().lower()}|"
           f"{_tasks_limit(request) or ''}")
    body = _single_flight(key, lambda: _api_tasks_body(request))
    # The list is polled every few seconds by every open tab and is ~300KB;
    # most polls find nothing changed. A content ETag lets the browser send
    # If-None-Match and take a 304 instead of the body.
    etag = f'"{hashlib.sha1(body).hexdigest()[:20]}"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/json", headers=headers)


# Upper bound on the main list (the recents read below caps at 200 anyway).
_TASKS_LIMIT_MAX = 500


def _tasks_limit(request: Request) -> int | None:
    """``?limit=N`` on GET /api/tasks, clamped to 1.._TASKS_LIMIT_MAX; None
    when absent or unparseable (the full list, as before). The param used to
    be ignored entirely: ``limit=2`` returned every task (~320KB), so a widget
    asking for a handful paid for the whole list (user sweep)."""
    raw = (request.query_params.get("limit") or "").strip()
    if not raw:
        return None
    try:
        n = int(raw)
    except ValueError:
        return None
    if n <= 0:
        return None
    return min(n, _TASKS_LIMIT_MAX)


def _get_tasks(store, nums, conn=None) -> dict:
    """``{n: task}`` through the store's batched, owner-gated get_tasks (one
    connection for the whole page). A store without it (a test
    double) falls back to get_task per number — same rows, same gate."""
    batched = getattr(type(store), "get_tasks", None)
    if batched is not None:
        if conn is not None:
            return store.get_tasks(nums, conn=conn)
        return store.get_tasks(nums)
    out = {}
    for n in nums:
        if n is None:
            continue
        t = store.get_task(n)
        if t:
            out[n] = t
    return out


def _api_tasks_body(request: Request) -> bytes:
    # ONE SQLite connection for the whole computation: every
    # store read below used to open its own (connect + PRAGMA + close), 9 per
    # list plus 2-3 per meeting row. Reads only, no cache, same gates
    # and the same bytes; closed in finally. A store without ``_conn`` (a
    # test double) keeps the per-read connections.
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    cm = None
    conn = None
    opener = getattr(base, "_conn", None)
    if callable(opener) and callable(getattr(base, "_use", None)):
        try:
            cm = opener()
            conn = cm.__enter__()
        except Exception:  # noqa: BLE001 — fall back to a connection per read
            cm, conn = None, None
    try:
        return _api_tasks_compute(request, store, base, conn)
    finally:
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                log.debug("task-list connection close failed", exc_info=True)


def _api_tasks_compute(request: Request, store, base, conn) -> bytes:
    kw = {} if conn is None else {"conn": conn}
    # SYNC on purpose: this handler awaits nothing and does
    # ~200 task reads plus enrichment per call. As ``async def`` that work
    # ran ON the event loop — 2 s per call, called ~5x/min by every open
    # device — and every other request on the box queued behind it
    # (/healthz loop_stalled_secs 4.9). A plain ``def`` runs in Starlette's
    # threadpool, like api_draft_status, and the loop keeps serving.
    viewer = _viewer_of(request)

    # The Archived and Deleted bins are the same rows through a different
    # predicate, so they are a view of THIS endpoint rather than two more
    # endpoints — the enrichment below (unread, needs-you, counts) is the
    # expensive part and a bin wants none of it.
    view = (request.query_params.get("view") or "").strip().lower()
    if view in ("archived", "deleted"):
        from neo.web import task_lifecycle
        rows = store.list_lifecycle_tasks(view, limit=500, **kw)
        bin_tasks = _get_tasks(store, [r.get("task_number") for r in rows], conn)
        bin_out = []
        for r in rows:
            task = bin_tasks.get(r.get("task_number"))
            if not task:
                continue
            hdr = _enrich_header(_task_header(task), task, store, viewer, conn)
            if view == "deleted":
                hdr["purge_in_days"] = task_lifecycle.days_until_purge(task)
            bin_out.append(hdr)
        return json.dumps({
            "tasks": bin_out, "view": view,
            "purge_after_days": task_lifecycle.PURGE_AFTER_DAYS,
        }).encode()

    out: list[dict] = []
    seen: set = set()
    # 200 (was 50): the meeting-prep automation adds a task per calendar meeting,
    # so ~30 of the most-recent tasks are auto standups — a 50 cap meant you
    # couldn't scroll back to older real threads. 200 keeps them reachable.
    limit = _tasks_limit(request)
    recents = store.list_recent_tasks(limit=min(200, limit or 200), **kw)
    tasks_by_n = _get_tasks(store, [r.get("task_number") for r in recents], conn)
    for recent in recents:
        number = recent.get("task_number")
        task = tasks_by_n.get(number) if number is not None else None
        if not task:
            continue
        seen.add(number)
        out.append(_enrich_header(_task_header(task), task, store, viewer, conn))

    # Tasks shared WITH this user (Neo sent them the task, or an owner shared
    # it). Fetched via the BASE store since they're owned by someone else, then
    # flagged so the UI can badge them as shared-with-me.
    scope = _scope(request)
    if scope:
        try:
            shared_nums = [tn for tn in base.shared_task_numbers(scope, **kw)
                           if tn not in seen]
            shared_tasks = _get_tasks(base, shared_nums, conn)
            for tn in shared_nums:
                if tn in seen:
                    continue
                task = shared_tasks.get(tn)
                if not task:
                    continue
                seen.add(tn)
                hdr = _enrich_header(_task_header(task), task, base, viewer, conn)
                hdr["shared_with_me"] = True
                out.append(hdr)
            # Newest-active first so shared tasks slot in by recency, not tacked
            # on at the end.
            out.sort(key=lambda h: h.get("last_active_at") or 0, reverse=True)
        except Exception:  # noqa: BLE001 — never break the list over sharing
            pass
    # ?limit=N: the newest N, cut BEFORE the per-row enrichment below so a
    # small page also costs less to build.
    if limit is not None and len(out) > limit:
        out = out[:limit]

    # Message count per thread ("how much has happened here") for the list
    # rows. One grouped query over the visible page — not a per-task N+1.
    try:
        counts = _msg_counts(base, [h.get("task_number") for h in out], conn)
        for h in out:
            h["msg_count"] = int(counts.get(h.get("task_number"), 0))
    except Exception:  # noqa: BLE001 — counts are additive, never break the list
        pass

    # Who each row is shared with (the list's "shared with" chip —
    # overlapping initials + "+N"). One batched query over the visible page,
    # never a per-task N+1. Only rows already in ``out`` are asked about, so
    # this widens nothing: the thread header already returns ``shared_with``
    # to anyone who can open the thread. Rows with no shares get no key.
    try:
        shares = base.task_shares_for([h.get("task_number") for h in out], **kw)
        for h in out:
            rows = shares.get(h.get("task_number"))
            if rows:
                h["shares"] = [
                    {"email": r["email"], "name": r.get("name"),
                     "initials": _share_initials(r["email"], r.get("name"))}
                    for r in rows
                ]
    except Exception:  # noqa: BLE001 — additive, never break the list
        log.debug("task-list shares failed", exc_info=True)

    # Unread indicator: a task is unread for this viewer when its newest message
    # is newer than their last-read marker AND authored by someone else (Neo or
    # another participant — not the viewer's own messages). Opening the thread
    # advances the marker (see api_task_detail), reverting it to read/done.
    nums = [h.get("task_number") for h in out if h.get("task_number")]
    if scope:
        try:
            reads = base.last_reads_for(scope, **kw)
            newest = base.newest_messages(nums, **kw)
            own_labels = {LEGACY_PRIMARY_AUTHOR} if _is_primary_scope(scope) else set()
            try:
                u = base.get_user(scope, **kw)
                if u and (u.get("name") or "").strip():
                    own_labels.add(u["name"].strip().lower())
            except Exception:  # noqa: BLE001
                pass
            for h in out:
                nm = newest.get(h.get("task_number"))
                author = (nm["author"].strip().lower() if nm else "")
                h["unread"] = bool(
                    nm and nm["id"] > reads.get(h.get("task_number"), 0)
                    and author and author not in own_labels
                )
        except Exception:  # noqa: BLE001 — never break the list over unread calc
            pass

    # NEEDS-YOU indicator: what the task-list ring actually claims — "this
    # thread is waiting on YOU". Unread is a far weaker fact and was driving
    # the ring, so the ring was too often wrong. Every
    # false one was a thread that had merely MOVED: a watcher posting its
    # hourly "still quiet", a finished run nobody had opened, a mid-turn
    # narration beat.
    #
    # So the ring now means exactly one structural thing: a card in this thread
    # is still awaiting a tap (approve / cart / connect / secret / schedule /
    # confirm). That is a fact, not a guess about prose, and it is the thing a
    # person can actually act on from the list.
    #
    # KNOWN UNDER-FLAG, deliberately: a thread where Neo asked a question in
    # PROSE and emitted no card does not ring (for example one
    # that ends by asking which option to take). Deriving that from the text was tried and dropped —
    # scanning the closing paragraph for a question mark missed such asks anyway
    # (an ask can be followed by a sources block) while re-lighting every meeting
    # prep brief that happened to contain a question. A guess that is wrong in
    # both directions is worse than a narrow fact. The honest fix is for the
    # turn that asks to say so when it writes; until then the ring under-claims
    # rather than over-claims.
    try:
        cards = base.newest_cards(nums, **kw)
        for h in out:
            awaiting = False
            for row in cards.get(h.get("task_number"), ()):  # noqa: PLC0206
                try:
                    meta = json.loads(row.get("draft_meta_json") or "{}")
                except Exception:  # noqa: BLE001
                    meta = {}
                if not isinstance(meta, dict):
                    meta = {}
                if _card_is_pending(row.get("kind") or "", meta, row.get("confirmed") or 0):
                    awaiting = True
                    break
            h["needs_you"] = awaiting
    except Exception:  # noqa: BLE001 — never break the list over the ring
        pass

    # Starred tasks pin to the top of the list by default. Stable sort, so it
    # only promotes starred rows and otherwise preserves the recency order
    # already established above. This is the ONLY place starring affects
    # ordering — /api/tasks/search returns bare task numbers ranked by
    # task_search.py, which never reads the starred column, so a search never
    # sees this pin.
    out.sort(key=lambda h: not h.get("starred"))
    return json.dumps({"tasks": out}).encode()


# ---------------------------------------------------------------------------
# 1b. POST /api/tasks — start a NEW web conversation
# ---------------------------------------------------------------------------
#
# Web-native thread: no Slack channel/thread_ts, so it never mirrors to Slack
# and runs in a per-task workspace. Owned by the signed-in user. The page then
# navigates into it and the first composer message drives the Neo run.


def _is_personal_account(email: str, store) -> bool:
    """A free personal account owns its own tasks even though its
    role is guest: it has no org to borrow threads from. Fails closed."""
    try:
        from neo.core import personal_accounts
        return bool(email) and personal_accounts.is_personal(email, store)
    except Exception:  # noqa: BLE001
        return False


@router.post("/tasks")
@_busts_task_list
async def api_create_task(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = request.app.state.store
    # GUESTS (external collaborators invited via a shared thread) cannot open
    # new conversations — this instance's Neo works for the org; guests get
    # the threads shared with them.
    _u = store.get_user((user.get("email") or "").strip().lower()) or {}
    if ((_u.get("role") or "").strip().lower() == "guest"
            and not _is_personal_account(_u.get("email") or "", store)):
        return JSONResponse({
            "error": "guest_cannot_create",
            "detail": "You have guest access: you can collaborate in threads "
                      "shared with you, but can't start new ones. Ask the "
                      "person who invited you to share a thread or upgrade "
                      "your access.",
        }, status_code=403)
    email = (user.get("email") or "").strip().lower()
    # ONE mint path, shared with the call transport (routes/calls.py) so a
    # thread started by voice is the same row as a thread started by typing.
    from .tasks import create_web_task
    task_number = create_web_task(store, email, origin="composer")
    return JSONResponse({"task_number": task_number})


# ---------------------------------------------------------------------------
# 1c. DELETE /api/tasks/{n} — hide a thread from the list (soft delete)
# ---------------------------------------------------------------------------
@router.delete("/tasks/{task_number}")
@_busts_task_list
def api_delete_task(task_number: int, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = request.app.state.store
    task = store.get_task(task_number)
    if not task:
        return _not_found()
    if not _can_access(task, request):
        return _not_found()  # don't leak existence of another tenant's task
    # STOP THE WORK FIRST, then hide the row. Previously, this endpoint
    # was only the hide: the thread's worker kept running and, far worse, its
    # reminders kept firing into it on a clock, so a deleted thread came
    # straight back (the owner: "I delete it but it keeps coming back"). The kill
    # has to precede the row change — a worker that outlives the delete goes
    # on writing into a thread the person believes is gone.
    from neo.web import task_lifecycle
    stopped = task_lifecycle.stop_task_work(store, task)
    # Soft delete: hides from lists, keeps the row + messages. Reversible for
    # 30 days from the Deleted tab, then the auto-purge takes it.
    store.soft_delete_task(task_number)
    # Cascade: a task is one end of a thread that may span Teams/Slack/etc.
    # Deleting it here deletes the connected thread in those channels too, so it
    # doesn't linger where it was started/mirrored. All soft/recoverable. Skips
    # 'web' (this task) and 1:1 Teams DMs (the confirm channel, not the thread).
    cascade = _cascade_delete_connected_channels(request, task)
    return JSONResponse({"ok": True, "task_number": task_number,
                         "cascaded": cascade, "stopped": stopped,
                         "purge_after_days": task_lifecycle.PURGE_AFTER_DAYS})


def _cascade_delete_connected_channels(request: Request, task: dict) -> dict:
    """Delete the thread in every connected channel (Teams, Slack, …). Best-
    effort per channel; returns {kind: result}."""
    from .tasks import connected_channels, _teams_is_group
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    out: dict = {}
    for ch in connected_channels(base, task):
        kind, addr = ch["kind"], ch["address"]
        if kind == "web":
            continue
        try:
            if kind == "teams" and addr.get("conversation_id") and addr.get("service_url"):
                if not _teams_is_group(addr):
                    continue  # a 1:1 confirm DM isn't the thread — leave it
                from .teams import delete_teams_thread
                out["teams"] = delete_teams_thread(
                    addr["service_url"], addr["conversation_id"],
                    team_group_id=addr.get("team_group_id"),
                )
            elif kind == "slack" and addr.get("channel") and addr.get("thread_ts"):
                from neo.channels.slack import slack_api
                out["slack"] = slack_api.delete_thread(addr["channel"], addr["thread_ts"])
        except Exception as e:  # noqa: BLE001
            log.warning("cascade delete ->%s failed task=%s err=%s",
                        kind, task.get("task_number"), e)
            out[kind] = {"error": str(e)[:120]}
    if out:
        log.info("task %s delete cascaded: %s", task.get("task_number"), out)
    return out


# ---------------------------------------------------------------------------
# 1d. Thread lifecycle — archive / restore / purge, one and many
# ---------------------------------------------------------------------------
#
# Four states, one rule: anything that takes a thread out of
# the live list STOPS ITS WORK on the way out — its worker, its reminders, its
# self-driving poller, its scheduled sends. See neo/web/task_lifecycle.py for
# why that is the whole point and not a detail.
#
#   DELETE /api/tasks/{n}            -> Deleted bin, auto-purged after 30 days
#   POST   /api/tasks/{n}/archive    -> Archived, kept forever
#   POST   /api/tasks/{n}/restore    -> back to the live list (from either bin)
#   POST   /api/tasks/{n}/purge      -> HARD delete, irreversible
#   POST   /api/tasks/lifecycle      -> the same four, over a multi-selection


def _lifecycle_target(task_number: int, request: Request):
    """(task, store, error_response). One ownership gate for every lifecycle
    route, so none of them can be the one that forgets."""
    user = _user_from_session(request)
    if not user:
        return None, None, _unauth()
    store = _scoped_store(request)
    task = store.get_task(task_number)
    if not task or not _can_access(task, request):
        # Same 404 for "missing" and "not yours": never confirm that another
        # tenant's task number exists.
        return None, None, _not_found()
    return task, store, None


@router.post("/tasks/{task_number}/archive")
@_busts_task_list
def api_archive_task(task_number: int, request: Request):
    task, store, err = _lifecycle_target(task_number, request)
    if err:
        return err
    from neo.web import task_lifecycle
    stopped = task_lifecycle.stop_task_work(store, task)
    ok = store.archive_task(task_number)
    return JSONResponse({"ok": bool(ok), "task_number": task_number,
                         "lifecycle": "archived", "stopped": stopped})


@router.post("/tasks/{task_number}/restore")
@_busts_task_list
def api_restore_task(task_number: int, request: Request):
    """Back to the live list, from Archived or Deleted. Restores the ROW, not
    the work: self-driving stays off and nothing re-dispatches. The next
    message is what makes the thread run again."""
    task, store, err = _lifecycle_target(task_number, request)
    if err:
        return err
    ok = store.restore_task(task_number)
    return JSONResponse({"ok": bool(ok), "task_number": task_number,
                         "lifecycle": "active"})


@router.post("/tasks/{task_number}/purge")
@_busts_task_list
def api_purge_task(task_number: int, request: Request):
    """HARD delete — the row, its messages, its workspace. Irreversible, and
    the UI asks before calling it."""
    task, store, err = _lifecycle_target(task_number, request)
    if err:
        return err
    from neo.web import task_lifecycle
    try:
        report = task_lifecycle.purge_task(store, task)
    except task_lifecycle.StillRunning as e:
        return JSONResponse({"error": "still_running", "detail": str(e)}, status_code=409)
    return JSONResponse({"ok": True, "task_number": task_number,
                         "purged": report})


@router.post("/tasks/lifecycle")
@_busts_task_list
async def api_tasks_lifecycle(request: Request):
    """Multi-select: one action over many threads, or over a whole bin.

    Body: {"action": "archive|delete|restore|purge",
           "task_numbers": [..]}            — an explicit selection, or
          {"action": "purge", "scope": "deleted|archived"}  — empty the bin.

    The scope form is the "hard delete all" button. It resolves the bin
    SERVER-SIDE through the owner-scoped store, so emptying a bin can only
    ever reach this user's own threads however the client asks."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    action = (body.get("action") or "").strip().lower()
    if action not in ("archive", "delete", "restore", "purge"):
        return JSONResponse({"error": "bad_action"}, status_code=400)

    scope = (body.get("scope") or "").strip().lower()
    if scope in ("deleted", "archived"):
        numbers = [r["task_number"] for r in store.list_lifecycle_tasks(scope, limit=1000)]
    else:
        numbers = body.get("task_numbers") or []
        if not isinstance(numbers, list):
            return JSONResponse({"error": "bad_task_numbers"}, status_code=400)
        # Ownership per task, before anything is stopped or dropped. The
        # scoped store would refuse the write anyway; this makes the refusal
        # legible in the response instead of a silent no-op.
        allowed, denied = [], []
        for n in numbers[:500]:
            try:
                n = int(n)
            except (TypeError, ValueError):
                continue
            t = store.get_task(n)
            if t and _can_access(t, request):
                allowed.append(n)
            else:
                denied.append(n)
        numbers = allowed

    from neo.web import task_lifecycle
    # Stopping processes blocks on a SIGTERM grace window per task, so a
    # 50-thread bulk belongs off the event loop.
    result = await asyncio.to_thread(task_lifecycle.bulk, store, action, numbers)
    if scope not in ("deleted", "archived"):
        result["denied"] = denied
    return JSONResponse(result)


# ---------------------------------------------------------------------------
# 2. GET /api/tasks/{task_number} — full chat thread
# ---------------------------------------------------------------------------


# FULL-THREAD LOADS ARE CAPPED AT 2 IN FLIGHT.
# A tail-less GET /api/tasks/{n} projects the WHOLE thread: 1.8-3.9 s of pure
# Python CPU and 0.5-2.4 MB of JSON on a big thread. The tab bar's background
# prefetch used to fire one per open tab at once, and since every sync handler
# shares one GIL, 3-5 of them together stretched every cheap request
# (/api/tasks, /api/notifications) to 1-3 s. Waiting here costs no threadpool
# token: the wait is on the event loop, only the 2 admitted loads hold a thread.
# Tail opens (?tail=N) are cheap and bounded, so they never queue behind this.
_FULL_DETAIL_LIMITER = anyio.CapacityLimiter(2)


def _detail_tail(request: Request) -> int:
    try:
        return max(0, int(request.query_params.get("tail") or 0))
    except (TypeError, ValueError):
        return 0


@router.get("/tasks/{task_number}")
async def api_task_detail(task_number: int, request: Request):
    """Async shell over :func:`_api_task_detail_sync`: a full (tail=0) load
    runs under ``_FULL_DETAIL_LIMITER``; a tail open runs on the default
    threadpool exactly as before. Default tail semantics are unchanged."""
    if _detail_tail(request):
        return await anyio.to_thread.run_sync(
            _api_task_detail_sync, task_number, request)
    return await anyio.to_thread.run_sync(
        _api_task_detail_sync, task_number, request,
        limiter=_FULL_DETAIL_LIMITER)


def _api_task_detail_sync(task_number: int, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    # Fetch via the BASE store + explicit _can_access: scoped get_task returns
    # None for a task you don't OWN, which would 404 a task legitimately SHARED
    # with you (the web link Neo emails). _can_access allows owner + shares.
    task = base.get_task(task_number)
    if not task:
        return _not_found()
    if not _can_access(task, request):
        return _no_access(task, user)

    # Progress rows are transient status (they feed the live pill via
    # page.activity), never client messages — excluding them here keeps the
    # initial load consistent with /since and off the scroll-churn path.
    # TAIL LOADING (a 300+ message thread shipped, projected
    # and rendered IN FULL on every open — "it should start at last X and lazy
    # load the rest as user scrolls back"). ?tail=N returns only the newest N;
    # older pages come from GET /messages?before=<id>. The slice happens BEFORE
    # projection/signing, so a tail open of a huge thread does a fraction of
    # the work too. tail=0 (default) keeps the full-thread behavior for
    # existing callers. has_more_before tells the client whether to offer the
    # scroll-back fetch at all.
    _tail = _detail_tail(request)
    # The tail is read with ONE bounded query: a 5,700-row thread
    # used to load, dict-build and discard every row on each ?tail=60 open.
    has_more_before = False
    if _tail:
        raw, has_more_before = _bounded_tail(base, task_number, _tail)
    else:
        raw = [m for m in base.list_vulcan_messages(task_number, since_id=0)
               if (m.get("kind") or "") != "progress"]
    # PENDING CARDS ARE NEVER OFF-SCREEN: 8 real,
    # unsent email cards sat ~1,500 rows up-thread, outside the phone's
    # ?tail=60 window — the reply's prose pointed at them and the reader saw
    # zero Send buttons. The fix is DETERMINISTIC and lives in the read path:
    # every tail fetch also returns the thread's still-pending actionable
    # cards that fell outside the window (same _card_is_pending predicate the
    # threadcard and pin dock use), so the client can render them no matter
    # what the model wrote. Full fetches (tail=0) already carry every row.
    pending_cards: list = []
    if has_more_before:
        window_ids = {m.get("id") for m in raw}
        pending_cards = [m for m in _pending_action_rows(
                             _pending_candidate_rows(base, task_number))
                         if m.get("id") not in window_ids]
    _viewer = (user.get("email") or "").strip().lower()
    raw = card_seen.saw(request, user, _for_viewer(raw, _viewer))
    pending_cards = card_seen.saw(request, user, _for_viewer(pending_cards, _viewer))
    messages = _attach_message_reactions(
        _sign_message_attachments(
            _attach_message_tools(
                [_project_message(m, viewer_email=_viewer, store=base) for m in raw],
                base,
            ),
            base,
        ),
        base, _viewer,
    )
    last_id = _list_id(messages, default=0)
    header = _enrich_header(_task_header(task), task, base, _viewer)
    # Same message count the list rows carry. Search can surface a thread older
    # than the loaded page, and the row is then built from THIS payload — so
    # without it that row would sort to the bottom of "most messages" no matter
    # how long the thread actually is.
    try:
        header["msg_count"] = int(_msg_counts(base, [task_number]).get(task_number, 0))
    except Exception:  # noqa: BLE001 — additive, never break opening a thread
        pass
    # Sharing visibility: who the task is shared with (owner sees the list), and
    # whether the current viewer is here via a share (UI badges "Shared").
    try:
        shares = base.list_task_shares(task_number)
        header["shared_with"] = [s["email"] for s in shares]
        sc = _scope(request)
        owner = (task.get("owner_email") or "").strip().lower() or None
        header["shared_with_me"] = bool(sc and sc != owner and base.task_shared_with(task_number, sc))
    except Exception:  # noqa: BLE001
        pass
    # Opening the thread marks it read up to the newest message — clears the
    # unread indicator (reverts to the done/green state on the list).
    _sc = _scope(request)
    if _sc:
        try:
            base.mark_task_read(_sc, task_number, last_id)
        except Exception:  # noqa: BLE001
            pass
    cards_out = []
    if pending_cards:
        cards_out = _attach_message_reactions(
            _sign_message_attachments(
                _attach_message_tools(
                    [_project_message(m, viewer_email=_viewer, store=base)
                     for m in pending_cards],
                    base,
                ),
                base,
            ),
            base, _viewer,
        )
    return JSONResponse({
        "task": header,
        "messages": messages,
        "last_id": last_id,
        "is_live": _is_live(task),
        "has_more_before": has_more_before,
        # Actionable cards older than the tail window — still live, still
        # wanting a tap. Rendered by the client as the fixed "awaiting your
        # action" strip; absent/empty when the window already holds them all.
        "pending_cards": cards_out,
    })


@router.get("/tasks/{task_number}/card")
def api_task_card(task_number: int, request: Request):
    """Lightweight reference-card metadata for a task — icon, title, subtitle,
    message count, status. When one thread references
    another task (``#2040``), the chat renders a jump card from THIS instead
    of the full detail payload. All fields are already generated; this just
    projects them cheaply (no message list). 404 (or not-accessible) so the
    caller can fall back to rendering the bare ``#NNNN`` as plain text."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    header = _enrich_header(_task_header(task), task, base, _viewer_of(request))
    try:
        import sqlite3 as _sq
        conn = _sq.connect(str(base.db_path), timeout=10)
        msg_count = conn.execute(
            "SELECT COUNT(*) FROM vulcan_thread_messages "
            "WHERE task_number = ? AND kind IN ('message','draft')",
            (task_number,),
        ).fetchone()[0]
        conn.close()
    except Exception:  # noqa: BLE001
        msg_count = None
    return JSONResponse({
        "task_number": task_number,
        "title": header.get("title"),
        "subtitle": header.get("summary"),
        "icon_url": header.get("icon_url"),
        "status": header.get("status"),
        "msg_count": msg_count,
    })


# ---------------------------------------------------------------------------
# GET /api/tasks/{n}/threadcard — one thread, as a card you can act on
# ---------------------------------------------------------------------------
# Running ~12 threads at once out of one hub thread: *"a
# response card that shows the last thread from Neo, clicking on it to open
# that thread directly. If it does have any cards, it shows it with that last
# message too. And then leaves a response field for me to do a next step."*
#
# The hub card does NOT copy the target thread's content into its own meta —
# a copy is stale the moment the target moves, and that is exactly the failure
# mode of a digest. The card meta carries only a POINTER (``task``) plus the
# suggested next step; everything the card displays is fetched live from here.
# So the ONE access check that matters happens on every render, against the
# viewer's own session, on the target task — not on the hub thread that
# happens to mention it.

_THREADCARD_PENDING_KINDS = ("draft", "connect", "secret", "action_confirm")


# Selfmod cards are never stamped settled on their row: the tap runs the
# promotion ENGINE, which writes the selfmod_promotions ledger — the card's
# "live status" is resolved from that ledger at poll time (card_status_payload)
# and the stored meta stays untouched. So the pending predicate must consult
# the same ledger, or every promoted card counts "awaiting your action"
# forever (owner: the strip led "to cards that have already had an
# action completing them taken"). Latest ledger row per branch wins, matching
# card_status_payload: a fresh 'asked' row after a refusal makes the card
# pending again.
_SELFMOD_TERMINAL_STATUSES = (
    "promoted", "rolled_back", "retired", "refused", "superseded", "killed")
_SETTLED_SELFMOD_TTL_SECS = 30
_settled_selfmod_cache: tuple = (0.0, frozenset())


def _settled_selfmod_branches() -> frozenset:
    """Branches whose LATEST selfmod_promotions row is terminal. Cached ~30s;
    on a ledger error the stale cache (or empty set) is returned, so a broken
    DB shows too many pending cards rather than hiding live ones."""
    global _settled_selfmod_cache  # noqa: PLW0603
    now = time.time()
    ts, cached = _settled_selfmod_cache
    if now - ts < _SETTLED_SELFMOD_TTL_SECS:
        return cached
    try:
        from . import selfmod as _sm
        conn = _sm._promoter()._conn()  # noqa: SLF001 — same ledger as the card poll
        try:
            rows = conn.execute(
                "SELECT branch, status FROM selfmod_promotions ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        latest: dict = {}
        shipped: set = set()
        for branch, status in rows:
            b, st = str(branch or ""), str(status or "").lower()
            latest[b] = st
            if st == "promoted":
                shipped.add(b)
        # 'promoted' ANYWHERE in a branch's history means it shipped (the
        # rule selfmod._branch_outcomes already uses — selfmod branches are
        # never reused). Latest-row-only misread the stray 'asked' row a card
        # re-check writes seconds AFTER a promotion: shipped cards then
        # read as pending, and held Full Autopilot back.
        settled = frozenset(
            b for b, s in latest.items()
            if b and (s in _SELFMOD_TERMINAL_STATUSES or b in shipped))
    except Exception:  # noqa: BLE001 — fail open: show, never hide
        return cached
    _settled_selfmod_cache = (now, settled)
    return settled


def _card_is_pending(kind: str, meta: dict, confirmed: int) -> bool:
    """Does this card still want a human? Settled = sent, dismissed, confirmed,
    or superseded by a newer card for the same thing."""
    if confirmed:
        return False
    if meta.get("sent") or meta.get("dismissed") or meta.get("superseded_by"):
        return False
    # A booked schedule card stamps ``booked`` (not ``sent``) — settled too.
    if meta.get("booked"):
        return False
    # A cart that has been ordered or cancelled is a receipt, not an ask.
    if str(meta.get("status") or "").lower() in {"ordered", "cancelled"}:
        return False
    # Browser run cards are a viewer, never an approval — they'd otherwise
    # show up "pending" forever on every thread that drove a browser. A
    # nested thread card is a pointer, never an ask — rendering it inside
    # another thread card would surface a phantom email draft with a live
    # Send button. An app card is a launcher, the same shape: opening an app
    # is not an approval, and it is never "done".
    if kind == "draft" and str(meta.get("type") or "").lower() in {
            "browser", "thread", "app", "progress", "status", "otp", "pane"}:
        return False
    # A selfmod card whose branch already reached a terminal promotion state
    # (shipped, rolled back, retired, refused, …) is a record, not an ask.
    if kind == "draft" and str(meta.get("type") or "").lower() == "selfmod":
        if str(meta.get("branch") or "") in _settled_selfmod_branches():
            return False
    return True


def _bounded_tail(base, task_number: int, limit: int, before_id: int = 0):
    """(rows, has_more) — the newest ``limit`` non-progress rows (id <
    before_id when given), oldest first, and whether older ones exist. One
    bounded query (limit+1 rows) instead of reading the whole thread.
    Stores without the bounded read (test fakes) take the old path, so
    the answer is identical either way."""
    fn = getattr(base, "list_vulcan_messages_tail", None)
    if callable(fn):
        rows = list(fn(task_number, limit + 1, before_id=before_id))
        if len(rows) > limit:
            return rows[1:] if limit else [], True
        return rows, False
    allrows = [m for m in base.list_vulcan_messages(task_number, since_id=0)
               if (m.get("kind") or "") != "progress"
               and (not before_id or int(m.get("id") or 0) < before_id)]
    page = allrows[-limit:] if limit else []
    return page, len(allrows) > len(page)


def _pending_candidate_rows(base, task_number: int) -> list:
    """The thread's rows of the card kinds _pending_action_rows looks at, in
    thread order — all it ever reads, without loading the prose around them."""
    fn = getattr(base, "list_vulcan_messages_of_kinds", None)
    if callable(fn):
        return list(fn(task_number, _THREADCARD_PENDING_KINDS))
    return [m for m in base.list_vulcan_messages(task_number, since_id=0)
            if (m.get("kind") or "") in _THREADCARD_PENDING_KINDS]


def _newest_row(base, task_number: int, *, kind: str, author=None, conn=None):
    """Newest row of ``kind`` (and author, case-insensitive), or None."""
    fn = getattr(base, "newest_vulcan_message", None)
    kw = {} if conn is None else {"conn": conn}
    if callable(fn):
        return fn(task_number, kind=kind, author=author, **kw)
    for m in reversed(base.list_vulcan_messages(task_number, since_id=0, **kw)):
        if (m.get("kind") or "") != kind:
            continue
        if author is not None and (m.get("author") or "").lower() != author.lower():
            continue
        return m
    return None


def _pending_action_rows(rows: list) -> list:
    """Every card in ``rows`` that still wants a human: newest row per card id
    (the same supersede rule get_vulcan_draft uses), settled ones dropped via
    _card_is_pending, cross-id retirements honored (a replacement card names
    the ids it retires in ``supersedes`` — the replaced card may not share a
    draft_id). Oldest-first by row id. Pure function of the rows —
    deterministic, no model involvement anywhere (post-mortem:
    anything that fires off prose phrasing is a heuristic, not a fix)."""
    newest: dict = {}
    retired: set = set()
    for m in rows:
        kind = (m.get("kind") or "")
        if kind not in _THREADCARD_PENDING_KINDS:
            continue
        key = (kind, m.get("draft_id") or m.get("action_id") or f"row-{m.get('id')}")
        newest[key] = m
        if kind == "draft":
            try:
                meta = json.loads(m.get("draft_meta_json") or "{}")
            except Exception:  # noqa: BLE001
                meta = {}
            if isinstance(meta, dict):
                for s in meta.get("supersedes") or []:
                    retired.add(str(s))
    pending_rows = []
    for m in newest.values():
        if (m.get("kind") or "") == "draft" and str(m.get("draft_id") or "") in retired:
            continue
        try:
            meta = json.loads(m.get("draft_meta_json") or "{}")
        except Exception:  # noqa: BLE001
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        if _card_is_pending(m.get("kind") or "", meta, m.get("confirmed") or 0):
            pending_rows.append(m)
    pending_rows.sort(key=lambda m: m.get("id") or 0)
    return pending_rows


@router.get("/tasks/{task_number}/threadcard")
def api_task_threadcard(task_number: int, request: Request):
    """Live content for a hub 'thread' card: the target's latest Neo message,
    its still-pending cards, and whether it is unread for this viewer.

    Read-only. The card's reply box posts through the ordinary
    ``POST /api/tasks/{n}/messages`` so a reply from the hub is indistinguishable
    from one typed in the thread itself (same auth, same dispatch, same
    mirroring to Slack/Teams) — there is deliberately no second write path."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()

    _viewer = (user.get("email") or "").strip().lower()
    all_rows = base.list_vulcan_messages(task_number, since_id=0)
    raw = [m for m in all_rows if (m.get("kind") or "") != "progress"]

    # Latest ECHO prose — the "last message" the card leads with. Fall back to
    # the newest message of any author so a thread awaiting Neo still renders.
    last_msg = None
    for m in reversed(raw):
        if (m.get("kind") or "") == "message" and (m.get("author") or "") == "echo":
            last_msg = m
            break
    if last_msg is None and raw:
        last_msg = raw[-1]

    # Conversation TAIL (after replying from a hub card and
    # watching his reply vanish: "it should show my response still in the
    # thread status card and the thinking status and replies going forward").
    # The tail is Neo's latest message plus every real message after it —
    # i.e. the viewer-visible exchange since Neo last spoke. When Neo
    # answers, the new message becomes the tail's head and the replies it
    # answered roll off: the card stays a status, not a transcript.
    def _is_prose(m: dict) -> bool:
        return (
            (m.get("kind") or "") == "message"
            and bool((m.get("body") or "").strip())
            and (m.get("author") or "") != "reminder"
        )

    tail_rows: list = []
    if last_msg is not None and _is_prose(last_msg):
        after = [m for m in raw
                 if (m.get("id") or 0) > (last_msg.get("id") or 0) and _is_prose(m)]
        tail_rows = [last_msg] + after
    elif raw:
        # No Neo prose yet — show the asker's trailing messages.
        tail_rows = [m for m in raw if _is_prose(m)]
    tail_rows = tail_rows[-8:]

    # Live working beat: the newest progress stamp, surfaced only while the
    # worker is actually running AND the stamp is newer than the last real
    # message — a stale "⏳ Working — using Bash" from a finished run is not
    # a thinking status.
    working = None
    if _is_live(task):
        newest_prog = next(
            (m for m in reversed(all_rows) if (m.get("kind") or "") == "progress"), None)
        newest_msg_id = max(
            (m.get("id") or 0 for m in raw if (m.get("kind") or "") == "message"),
            default=0)
        if newest_prog is not None and (newest_prog.get("id") or 0) > newest_msg_id:
            working = (newest_prog.get("body") or "").strip() or None

    # Pending cards: newest row per draft_id wins (the same supersede rule
    # get_vulcan_draft uses), then drop everything already settled.
    pending_rows = _pending_action_rows(raw)

    projected = _sign_message_attachments(
        [_project_message(m, viewer_email=_viewer, store=base)
         for m in ([last_msg] if last_msg else []) + tail_rows
         + card_seen.saw(request, user, pending_rows)],
        base,
    )
    n_last = 1 if last_msg else 0
    last_out = projected[0] if last_msg else None
    tail_out = projected[n_last:n_last + len(tail_rows)]
    cards_out = projected[n_last + len(tail_rows):]

    unread = False
    sc = _scope(request)
    if sc and last_msg:
        try:
            own = {LEGACY_PRIMARY_AUTHOR} if _is_primary_scope(sc) else set()
            u = base.get_user(sc)
            if u and (u.get("name") or "").strip():
                own.add(u["name"].strip().lower())
            newest_any = raw[-1]
            author = (newest_any.get("author") or "").strip().lower()
            unread = bool(
                newest_any.get("id", 0) > base.last_reads_for(sc).get(task_number, 0)
                and author and author not in own
            )
        except Exception:  # noqa: BLE001 — unread is a nicety, never a 500
            unread = False

    header = _enrich_header(_task_header(task), task, base, _viewer_of(request))
    return JSONResponse({
        "ok": True,
        "task_number": task_number,
        "title": header.get("title"),
        "subtitle": header.get("summary"),
        "icon_url": header.get("icon_url"),
        "status": header.get("status"),
        "is_live": _is_live(task),
        "unread": unread,
        "url": f"/app/tasks/{task_number}",
        "last": last_out,
        "tail": tail_out,
        "working": working,
        "cards": cards_out,
    })


# ---------------------------------------------------------------------------
# GET /api/voice/open-cards — "what's waiting on me EVERYWHERE" (hands-free).
# Every still-pending draft card across the threads the
# requester OWNS, so voice can list them numbered and "go to number 2" can
# navigate there. Read-only; acting on a card still happens in its own thread
# through the same Send / Approve & ship endpoint and spoken confirm.
#
# SCOPE IS THE REQUESTER, NEVER WIDER: threads shared WITH them are excluded
# (those cards belong to another owner), and every task is re-checked against
# the owner scope even though the scoped store already filtered the list.
# ---------------------------------------------------------------------------

_VOICE_OPEN_CARDS_MAX_TASKS = 15


def _voice_owns(task: dict, scope: str | None) -> bool:
    """True when ``task`` belongs to the requester ``scope``. Flag-off (no
    scope) is single-tenant: every task is the one user's. Legacy NULL-owner
    rows belong to the primary user alone (same rule as ScopedStore)."""
    if not scope:
        return True
    owner = (task.get("owner_email") or "").strip().lower()
    if owner:
        return owner == scope.strip().lower()
    return _is_primary_scope(scope)


@router.get("/voice/open-cards")
def api_voice_open_cards(request: Request):
    # SYNC on purpose: per-task reads run in the threadpool, never on the loop.
    user = _user_from_session(request)
    if not user:
        return _unauth()
    scope = _scope(request)
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    viewer = (user.get("email") or "").strip().lower()

    owned: list = []
    for recent in store.list_recent_tasks(limit=200):
        number = recent.get("task_number")
        task = base.get_task(number) if number is not None else None
        if not task or not _voice_owns(task, scope):
            continue
        owned.append((int(number), task))

    # One batched query decides which threads have anything pending at all;
    # only those pay for a full message read.
    try:
        hot = base.newest_cards([n for n, _ in owned])
    except Exception:  # noqa: BLE001 — an older store: read every thread
        hot = None

    def _maybe_pending(n: int) -> bool:
        if hot is None:
            return True
        for row in hot.get(n, ()):
            if (row.get("kind") or "") != "draft":
                continue
            try:
                meta = json.loads(row.get("draft_meta_json") or "{}")
            except Exception:  # noqa: BLE001
                meta = {}
            if isinstance(meta, dict) and _card_is_pending(
                    "draft", meta, row.get("confirmed") or 0):
                return True
        return False

    out: list = []
    for n, task in owned:
        if len(out) >= _VOICE_OPEN_CARDS_MAX_TASKS:
            break
        if not _maybe_pending(n):
            continue
        rows = [m for m in base.list_vulcan_messages(n, since_id=0)
                if (m.get("kind") or "") != "progress"]
        pending = [m for m in _pending_action_rows(rows)
                   if (m.get("kind") or "") == "draft"]
        if not pending:
            continue
        out.append({
            "task_number": n,
            "title": _task_header(task).get("title") or f"Task {n}",
            "cards": [_project_message(m, viewer_email=viewer, store=base)
                      for m in card_seen.saw(request, user, pending)],
        })
    return JSONResponse({"tasks": out})


# ---------------------------------------------------------------------------
# Pinned cards: cards a person wants to keep seeing without scrolling up for
# them, in a right-side collapsible dock.
# A pin is a POINTER {task, card_id} in the viewer's own settings, never a
# copy. GET resolves every pointer to the card's NEWEST row at read time (the
# same supersede rule the thread card uses), so the dock always shows live
# state — settled included: a pinned email card honestly says "sent", a
# pinned progress card keeps updating. Access is re-checked against the
# viewer's session on EVERY read; a pin to a task they can no longer see
# renders as unavailable, never as that task's content.
# ---------------------------------------------------------------------------

_PIN_CARD_KINDS = ("draft", "connect", "secret", "action_confirm")
# "Pin anything": a plain chat message pins as
# card_id "msg:<row id>", and the thread's right-pane browser pins itself as
# card_id "pane" so a reload / Back can reopen it from the dock.
_PIN_MSG_PREFIX = "msg:"
_PIN_MSG_KINDS = ("message",)
PANE_PIN_ID = "pane"


def _pins_of(base, email: str) -> list[dict]:
    pins = (base.get_user_settings(email) or {}).get("pinned_cards")
    return [p for p in pins if isinstance(p, dict)] if isinstance(pins, list) else []


def _newest_card_row(base, task_number: int, card_id: str, *,
                     conn=None) -> dict | None:
    """The newest vulcan_thread_messages row carrying this card identity.

    A "msg:<id>" pointer is ONE chat message: that exact row, and only when it
    is a plain message (a card is pinned by its card id, never by row).

    Indexed LIMIT 1 lookups: this used to read the
    whole thread to keep one row. ``_newest_card_row_scan`` below is the old
    reading, kept as the reference the equivalence test checks against."""
    if card_id.startswith(_PIN_MSG_PREFIX):
        want = card_id[len(_PIN_MSG_PREFIX):]
        # The old scan compared str(row id) == want, so "007" never matched.
        if not want.isdigit() or str(int(want)) != want:
            return None
        return base.vulcan_message_in_task(
            task_number, int(want), kinds=_PIN_MSG_KINDS, conn=conn)
    if not card_id:
        # Identity "" is matched by rows whose draft/action ids are blank;
        # rare and odd, so answer it exactly the old way.
        return _newest_card_row_scan(base, task_number, card_id, conn=conn)
    return base.newest_vulcan_card(
        task_number, card_id, kinds=_PIN_CARD_KINDS, conn=conn)


def _newest_card_row_scan(base, task_number: int, card_id: str, *,
                          conn=None) -> dict | None:
    """The pre-4262 full-thread reading of _newest_card_row (reference)."""
    rows = base.list_vulcan_messages(task_number, since_id=0, conn=conn)
    if card_id.startswith(_PIN_MSG_PREFIX):
        want = card_id[len(_PIN_MSG_PREFIX):]
        if not want.isdigit():
            return None
        for m in rows:
            if (str(m.get("id")) == want
                    and (m.get("kind") or "") in _PIN_MSG_KINDS):
                return m
        return None
    newest = None
    for m in rows:
        if (m.get("kind") or "") not in _PIN_CARD_KINDS:
            continue
        if (m.get("draft_id") or m.get("action_id")) == card_id:
            newest = m
    return newest


class _PinReadStore:
    """The base store, seen by _project_message during ONE GET /api/pins:
    get_task answers from the batch already read and get_user reads on the
    dock's open connection (memoised per request), so projecting a draft card
    costs no connections. Everything else is the base store itself."""

    def __init__(self, base, tasks: dict, conn):
        self._pin_base = base
        self._pin_tasks = tasks
        self._pin_conn = conn
        self._pin_users: dict = {}

    def __getattr__(self, name):
        return getattr(self._pin_base, name)

    def get_task(self, task_number, *, conn=None):
        try:
            tn = int(task_number)
        except (TypeError, ValueError):
            tn = None
        if tn is not None and tn in self._pin_tasks:
            return dict(self._pin_tasks[tn])
        return self._pin_base.get_task(task_number, conn=conn or self._pin_conn)

    def get_user(self, email, *, conn=None):
        key = (email or "").strip().lower()
        if key not in self._pin_users:
            self._pin_users[key] = self._pin_base.get_user(
                email, conn=conn or self._pin_conn)
        hit = self._pin_users[key]
        return dict(hit) if isinstance(hit, dict) else hit


@router.get("/pins")
def api_list_pins(request: Request):
    """The viewer's pinned cards, each resolved to its live newest row.

    One connection for the whole dock: it used to open
    one per pin for get_task and read every card pin's whole thread -- 44
    connections and ~270 ms for a 30-pin dock on an idle box, 1-2.5 s under
    load, because each new connection re-parses the 47 KB schema."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    email = (user.get("email") or "").strip().lower()
    _viewer = email
    out = []
    with base._use(None) as conn:
        pins = []
        for pin in _pins_of(base, email):
            try:
                tn = int(pin.get("task") or 0)
            except (TypeError, ValueError):
                continue
            pins.append((tn, pin))
        try:
            tasks = base.get_tasks([tn for tn, _p in pins], conn=conn)
        except Exception:  # noqa: BLE001 -- fall back to one read per pin
            tasks = None
        reader = _PinReadStore(base, tasks or {}, conn)
        for tn, pin in pins:
            cid = str(pin.get("card_id") or "")
            item = {"task": tn, "card_id": cid,
                    "pinned_at": pin.get("pinned_at") or 0,
                    "url": f"/app/tasks/{tn}", "available": False,
                    "title": f"Task {tn}", "message": None}
            try:
                task = (tasks.get(tn) if tasks is not None
                        else base.get_task(tn, conn=conn))
            except Exception:  # noqa: BLE001 — one bad pin must not 500 the dock
                task = None
            # Unreadable = the bare pointer only (same rule as the thread card):
            # never the target's title, never its content.
            if task and _can_access(task, request):
                item["title"] = (task.get("title") or task.get("summary")
                                 or f"Task {tn}")
                if cid == PANE_PIN_ID:
                    if pin.get("url"):
                        item["available"] = True
                        item["pane"] = {k: pin[k] for k in
                                        ("url", "platform", "runtime") if pin.get(k)}
                    out.append(item)
                    continue
                row = _newest_card_row(base, tn, cid, conn=conn)
                if row is not None:
                    item["available"] = True
                    item["message"] = _sign_message_attachments(
                        [_project_message(m, viewer_email=_viewer, store=reader)
                         for m in card_seen.saw(request, user, [row], {tn: task})],
                        base,
                    )[0]
            out.append(item)
    return JSONResponse({"ok": True, "pins": out})


@router.post("/pins")
async def api_add_pin(request: Request):
    """Pin one card: {task, card_id}. Verified against the viewer's access
    and the card's existence before it is stored."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    try:
        tn = int((body or {}).get("task") or 0)
    except (TypeError, ValueError):
        tn = 0
    cid = str((body or {}).get("card_id") or "").strip()
    if tn <= 0 or not cid:
        return JSONResponse({"error": "bad_pin"}, status_code=400)
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(tn)
    if not task or not _can_access(task, request):
        return _not_found()
    import time as _time
    if cid == PANE_PIN_ID:
        # The browser pane is no row: the pin carries where to reopen it.
        url = str((body or {}).get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")) or len(url) > 2048:
            return JSONResponse({"error": "bad_pin"}, status_code=400)
        new_pin = {"task": tn, "card_id": cid, "kind": "pane", "url": url,
                   "pinned_at": int(_time.time())}
        for f in ("platform", "runtime"):
            v = str((body or {}).get(f) or "").strip()
            if v:
                new_pin[f] = v
    else:
        row = _newest_card_row(base, tn, cid)
        if row is None:
            return JSONResponse({"error": "no_such_card"}, status_code=404)
        new_pin = {"task": tn, "card_id": cid,
                   "kind": row.get("kind") or "draft",
                   "pinned_at": int(_time.time())}
    email = (user.get("email") or "").strip().lower()
    pins = [p for p in _pins_of(base, email)
            if not (p.get("task") == tn and p.get("card_id") == cid)]
    pins.insert(0, new_pin)
    merged = base.set_user_settings(
        email, {"pinned_cards": pins}, now=int(_time.time()))
    return JSONResponse({"ok": True,
                         "pinned_cards": merged.get("pinned_cards") or []})


@router.post("/pins/remove")
async def api_remove_pin(request: Request):
    """Unpin one card: {task, card_id}. Removing a pointer needs no access
    check — the viewer is only editing their own layout."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    try:
        tn = int((body or {}).get("task") or 0)
    except (TypeError, ValueError):
        tn = 0
    cid = str((body or {}).get("card_id") or "").strip()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    email = (user.get("email") or "").strip().lower()
    import time as _time
    pins = [p for p in _pins_of(base, email)
            if not (p.get("task") == tn and p.get("card_id") == cid)]
    merged = base.set_user_settings(
        email, {"pinned_cards": pins}, now=int(_time.time()))
    return JSONResponse({"ok": True,
                         "pinned_cards": merged.get("pinned_cards") or []})


@router.get("/tasks/{task_number}/cards/{card_id}")
def api_get_card(task_number: int, card_id: str, request: Request):
    """ONE card, resolved to its newest row: what a popped-out card window
    renders (the card popped out into its own window).
    Same access rule and projection as a pin, so a popout can never show
    more than the thread itself would."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=card_id)
    if _deny is not None:
        return _deny
    row = _newest_card_row(base, task_number, str(card_id or ""))
    if row is None:
        return JSONResponse({"error": "no_such_card"}, status_code=404)
    viewer = (user.get("email") or "").strip().lower()
    msg = _sign_message_attachments(
        [_project_message(m, viewer_email=viewer, store=base)
         for m in card_seen.saw(request, user, [row])], base)[0]
    return JSONResponse({"ok": True, "task": task_number,
                         "title": task.get("title") or task.get("summary")
                         or f"Task {task_number}",
                         "message": msg})


# ---------------------------------------------------------------------------
# Multi-channel threads: a thread's connected channels (view + add/remove).
# ---------------------------------------------------------------------------
_CHANNEL_LABELS = {"slack": "Slack", "teams": "Teams", "web": "Neo web"}


@router.get("/tasks/{task_number}/channels")
def api_task_channels(task_number: int, request: Request):
    """The channels connected to this thread (messages fan out to all of them)."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    from .tasks import connected_channels
    chans = connected_channels(base, task)
    out = [
        {"kind": c["kind"], "label": _CHANNEL_LABELS.get(c["kind"], c["kind"]),
         "removable": c["kind"] != "web"}
        for c in chans
    ]
    return JSONResponse({"channels": out})


@router.post("/tasks/{task_number}/channels")
async def api_task_channel_connect(task_number: int, request: Request):
    """Connect a channel to this thread. Body: {kind, address?}."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    kind = (body.get("kind") or "").strip().lower()
    if kind not in ("slack", "teams", "web"):
        return JSONResponse({"error": "kind must be slack|teams|web"}, status_code=400)
    if kind == "teams":
        from .teams import is_teams_service
        address = body.get("address")
        if address and not (isinstance(address, dict) and is_teams_service(address.get("service_url"))):
            return JSONResponse({"error": "not a Microsoft Teams address"}, status_code=400)
    base.connect_channel(
        task.get("thread_ts") or "", kind, body.get("address") or {},
        added_by=(_scope(request) or user.get("email")),
    )
    return JSONResponse({"ok": True})


@router.delete("/tasks/{task_number}/channels/{kind}")
def api_task_channel_disconnect(task_number: int, kind: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    if kind == "web":
        return JSONResponse({"error": "the web channel can't be removed"}, status_code=400)
    ok = base.disconnect_channel(task.get("thread_ts") or "", kind)
    return JSONResponse({"ok": ok})


@router.get("/tasks/{task_number}/teams-members")
def api_task_teams_members(task_number: int, request: Request):
    """The roster of the task's connected Teams conversation — so a Teams draft
    card can pick @mentions from the real channel members (and flag names that
    aren't in it). [{id, name, first}]."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    tk = task.get("thread_ts") or ""
    ctx = base.get_teams_ctx(tk) if tk else None
    if not (ctx and ctx.get("conversation_id") and ctx.get("service_url")):
        return JSONResponse({"members": []})
    try:
        from .teams import conversation_members
        roster = conversation_members(ctx["service_url"], ctx["conversation_id"])
    except Exception:  # noqa: BLE001
        roster = []
    seen: set = set()
    out = []
    for m in roster:
        nm = (m.get("name") or "").strip()
        mid = m.get("id")
        if not (nm and mid) or nm.lower() in seen:
            continue
        seen.add(nm.lower())
        out.append({"id": mid, "name": nm, "first": _first_name(nm)})
    # Merge the TEAM's Graph membership: it reflects an add IMMEDIATELY, while
    # the connector roster above lags minutes+ behind — without this, someone
    # just added via the card kept reading "not in channel" (the add looked
    # like it didn't stick).
    team_id = (ctx or {}).get("team_group_id")
    if team_id:
        try:
            from neo.domain.ms_graph import GraphClient
            gmembers = GraphClient().list_team_members(team_id)
        except Exception:  # noqa: BLE001
            gmembers = []
        for gm in gmembers:
            nm = (gm.get("displayName") or "").strip()
            gid = gm.get("userId") or gm.get("id")
            if not (nm and gid) or nm.lower() in seen:
                continue
            seen.add(nm.lower())
            out.append({"id": str(gid), "name": nm, "first": _first_name(nm)})
    return JSONResponse({"members": out})


@router.get("/integrations/{slug}/status")
def api_integration_status(slug: str, request: Request):
    """Connection state for ONE integration. Powers the ConnectCard's live
    indicator AND its per-integration action menu: the card checks on mount and
    re-checks when the OAuth popup closes, so 'Connected ✓' shows up without a
    reload. Alongside {connected, status} we return the integration's available
    ``actions`` (connect/refresh/disconnect/…), so the card can offer reauth,
    refresh, and disconnect even while connected — which of those it shows
    depends on the integration. Never returns the token/api-key value."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        import sys as _sys
        from neo.core.integrations_registry import get_integration, status_for  # type: ignore
        integ = get_integration(slug, viewer=_integrations_canon(request))
        if integ is None and google_card_slug(slug):
            # A Gmail / Google card named by product, not by row: send it to
            # the per-user Google connect rather than a 404 the card turns
            # into the "add a new app" screen.
            slug = google_card_slug(slug)
            integ = get_integration(slug, viewer=_integrations_canon(request))
        if integ is None:
            return _not_found()
        shown_for, may_change = org_connection_gate.view_for(
            request, integ, (user or {}).get("email"))
        st = status_for(integ, shown_for)
        if not may_change:
            st = _member_view(st)
    except Exception as e:  # noqa: BLE001
        return JSONResponse(
            {"error": "status_unavailable", "detail": str(e)}, status_code=502,
        )
    status = str(st.get("status") or "")
    # THE SAME DEAD BUTTON, SECOND SURFACE. The Connections page
    # now reads a method LADDER, but a [CONNECT_CARD] in a thread is keyed on
    # ONE slug — so a card for a slug whose org client was never provisioned
    # still rendered a live Connect that could only 503. Hand the card the
    # same two facts the page gets: why this one is blocked, and which method
    # on the same app actually works.
    blocked_reason = st.get("blocked_reason")
    alternative = None
    app_id = slug
    try:
        from .. import app_catalog, connect_flow
        app_id = app_catalog.SLUG_TO_APP.get(slug, slug)
        if blocked_reason:
            from neo.core.integrations_registry import list_groups  # type: ignore
            canon = _integrations_canon(request)
            rows = [
                r for r in (list_groups(canon).get("rows") or [])
                if app_catalog.SLUG_TO_APP.get(str(r.get("slug") or ""),
                                               str(r.get("slug") or "")) == app_id
            ]
            ladder = connect_flow.ladder_for(app_id, rows)
            chosen = ladder.get("chosen") or {}
            if chosen.get("slug") and chosen.get("slug") != slug:
                alternative = chosen
    except Exception as exc:  # noqa: BLE001 — the card degrades to today
        log.warning("connect alternative lookup failed slug=%s: %s", slug, exc)
    return JSONResponse({
        "slug": slug,
        "connected": status == "connected",
        "status": status,
        "display_name": st.get("display_name"),
        "kind": st.get("kind"),
        "identity": st.get("identity"),
        "actions": st.get("actions") or [],
        "disconnect_note": st.get("disconnect_note"),
        "has_refresh_token": bool(st.get("has_refresh_token")),
        "start_route": st.get("start_route"),
        "last_refresh_error": st.get("last_refresh_error"),
        "app_id": app_id,
        "blocked_reason": blocked_reason,
        "who_can_fix": st.get("who_can_fix"),
        "alternative": alternative,
        "status_label": st.get("status_label"),
        "signed_in_only": bool(st.get("signed_in_only")),
        "connect_action": st.get("connect_action"),
        "refresh_health": st.get("refresh_health"),
        "accounts": st.get("accounts") or [],
        "connection": connection_detail(st),
    })


# Names an agent (or a person) gives a Google connect card that are not a
# registry slug. Every one of them means "this person's own Google" -- the
# per-user row. Org Google slots (google_admin, google_youtube, the pinned
# secondary identities) are real slugs and never reach this map.
_GOOGLE_CARD_ALIASES = frozenset({
    "google", "gmail", "googlemail", "google_mail", "google_gmail",
    "gmail_personal", "google_calendar", "gcal", "google_drive",
    "google_contacts", "personal_google", "google_account",
})


def google_card_slug(slug: str | None) -> str | None:
    """``google_personal`` for a Google/Gmail alias, else None."""
    s = (slug or "").strip().lower().replace("-", "_").replace(" ", "_")
    return "google_personal" if s in _GOOGLE_CARD_ALIASES else None


def connection_detail(row: dict) -> dict:
    """What the app detail page's connection panel shows for one row:
    WHICH account is connected, its live
    refresh health, granted vs required scopes, and the hrefs for Grant more
    access / Reauthorize / Switch account / Add another account. Disconnect is
    the existing POST /api/integrations/<slug>/disconnect.

    Required scopes and the hrefs exist only for a Google connect target
    (the flows this request is about); every other row gets the generic
    shape with ``required_scopes`` empty. Never raises."""
    slug = str(row.get("slug") or "")
    granted = [str(x) for x in (row.get("scopes") or [])]
    out: dict = {
        "account": row.get("identity"),
        "refresh_health": row.get("refresh_health"),
        "refresh_label": row.get("refresh_label"),
        "signed_in_only": bool(row.get("signed_in_only")),
        "can_read_mail": bool(row.get("can_read_mail")),
        "granted_scopes": granted,
        "required_scopes": [],
        "missing_scopes": [],
        "accounts": row.get("accounts") or [],
        "actions": {},
    }
    try:
        from .auth import GOOGLE_CONNECT_TARGETS
        cfg = GOOGLE_CONNECT_TARGETS.get(slug)
    except Exception:  # noqa: BLE001 -- detail is garnish, never a 500
        cfg = None
    if not cfg:
        if row.get("signed_in_only") and row.get("connect_action"):
            out["actions"]["connect_gmail"] = row["connect_action"]["href"]
        return out
    required = [str(x) for x in cfg.get("scopes") or []]
    out["required_scopes"] = required
    out["missing_scopes"] = [x for x in required if x not in granted]
    start = f"/auth/google/connect/{slug}"
    acct = str(row.get("identity") or "").strip().lower()
    from urllib.parse import quote as _quote
    hint = f"?login_hint={_quote(acct, safe='@')}" if "@" in acct else ""
    acts = out["actions"]
    if row.get("token_present") and not row.get("signed_in_only"):
        acts["reauthorize"] = start + hint
        if out["missing_scopes"]:
            # Same account, the full ask: Google shows only what is new.
            acts["grant_more"] = start + hint
    if cfg.get("per_user"):
        # The picker (prompt=select_account) with no hint IS "another one".
        acts["switch_account"] = start
        acts["add_account"] = start
    if not row.get("token_present") or row.get("signed_in_only"):
        acts["connect"] = (row.get("connect_action") or {}).get("href") or start
    return out


def _first_name(display: str) -> str:
    """First ALPHABETIC token of a display name — 'robin.abel' → 'robin',
    'Jordan Rivera' → 'Jordan'. Guests often have dotted display names;
    a plain split() left @Robin unmatchable against 'robin.abel', so the card
    kept flagging them 'not in channel' after a successful add."""
    m = re.match(r"[A-Za-z]+", display or "")
    return m.group(0) if m else (display or "")


@router.get("/teams/channels")
def api_teams_channels(request: Request):
    """Every channel a Teams draft could target — the owner's joined teams × their
    channels, via delegated Graph. Flat, sorted by team then channel:
    ``{channels: [{team, team_id, channel, channel_id}]}``. Powers the draft
    card's channel picker."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        from neo.domain.ms_graph import GraphClient
        chans = GraphClient().list_joined_channels()
    except Exception as e:  # noqa: BLE001
        return JSONResponse(
            {"error": "graph_unavailable", "detail": str(e)}, status_code=502,
        )
    chans.sort(key=lambda r: (r["team"].lower(), r["channel"].lower()))
    return JSONResponse({"channels": chans})


@router.get("/slack/channels")
async def api_slack_channels(request: Request):
    """Every Slack channel a draft could target — public channels plus the
    private ones Neo is in: ``{channels: [{id, name, is_private,
    is_member}]}``, sorted by name. Powers the Slack draft card's destination
    picker AND its id->name label, so the card shows ``#qa`` rather than the
    raw ``<channel-id>`` the brain wrote into the marker."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        import sys as _sys
        from neo.channels.slack import slack_api  # type: ignore
        chans = await asyncio.to_thread(slack_api.list_channels)
    except Exception as e:  # noqa: BLE001
        return JSONResponse(
            {"error": "slack_unavailable", "detail": str(e)}, status_code=502,
        )
    return JSONResponse({"channels": chans})


def _task_team_ctx(request: Request, task_number: int):
    """(task, teams_ctx) for a task the caller can access, or (resp, None) with
    an error JSONResponse to return. Shared by the add-to-channel endpoints."""
    user = _user_from_session(request)
    if not user:
        return _unauth(), None
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found(), None
    tk = task.get("thread_ts") or ""
    ctx = base.get_teams_ctx(tk) if tk else None
    if not ctx:
        # Web-born task: no thread→Teams mapping exists (it's recorded only
        # when Neo is @mentioned in the channel), but the task's Teams draft
        # names its target channel. Resolve name → ids via Graph and cache, so
        # add-to-channel works without the "@mention Neo once" dance.
        from .tasks import resolve_teams_channel_by_name
        chan = base.latest_teams_draft_channel(task_number)
        resolved = resolve_teams_channel_by_name(base, chan) if chan else None
        if resolved:
            if tk:
                base.set_teams_ctx(
                    tk, resolved["conversation_id"], resolved["service_url"],
                    team_group_id=resolved.get("team_group_id"),
                )
            ctx = resolved
    return task, (ctx or {})


@router.get("/tasks/{task_number}/teams-members/resolve")
def api_task_teams_resolve(task_number: int, request: Request):
    """Resolve a typed @name to real directory people so the card can offer the
    right person to add to the channel. [{name, email}] — may be several (two
    Matthews) for the user to disambiguate, or [] when nothing matches / the
    People.Read scope isn't consented yet."""
    task, ctx = _task_team_ctx(request, task_number)
    if ctx is None:
        return task  # error response
    q = (request.query_params.get("q") or "").strip()
    if len(q) < 2:
        return JSONResponse({"candidates": []})
    user = _user_from_session(request) or ""
    email_addr = user.get("email", "") if isinstance(user, dict) else str(user)
    tenant_domain = email_addr.split("@")[-1].lower() if "@" in email_addr else ""
    try:
        rows = _contacts_ms_graph(q, email_addr)
    except Exception:  # noqa: BLE001 — missing scope / transient → empty
        rows = []
    base = _scoped_store(request)
    base = base._base if hasattr(base, "_base") else base
    cands = []
    for r in rows:
        em = (r.get("email") or "").lower()
        # Three tiers: a tenant member adds directly; someone from an APPROVED
        # partner org (Org settings → Domains) can be invited as a guest; anyone else is
        # blocked (flagged, no add) so we never pull a random outsider in.
        internal = bool(tenant_domain) and em.endswith("@" + tenant_domain)
        allowed_org = internal or base.domain_is_allowed_org(em)
        cands.append({"name": r["name"], "email": r["email"],
                      "internal": internal, "allowed_org": allowed_org})
    # Members first, then approved-org guests, then blocked — the person you'll
    # actually add floats to the top.
    cands.sort(key=lambda c: (not c["internal"], not c["allowed_org"], c["name"].lower()))
    return JSONResponse({"candidates": cands})


@router.post("/tasks/{task_number}/teams-members/add")
async def api_task_teams_add(task_number: int, request: Request):
    """Add a person to the channel's team so an @mention actually pings them.
    Body: {email, as_owner?}. Adds as a plain member unless as_owner is true.
    Attributed to the primary's delegated Graph token, bounded by what they can
    manage. Returns {ok, added:{name,email,role}} or a precise error."""
    task, ctx = _task_team_ctx(request, task_number)
    if ctx is None:
        return task  # error response
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    email = (payload.get("email") or "").strip()
    as_owner = bool(payload.get("as_owner"))
    allow_guest = bool(payload.get("allow_guest"))
    if not email:
        return JSONResponse({"error": "email required"}, status_code=400)
    from neo.domain.ms_graph import GraphClient, GraphAPIError

    gc = GraphClient()
    team_id = ctx.get("team_group_id")
    if not team_id and ctx.get("conversation_id"):
        # Backfill for threads created before channelData.team capture: match the
        # channel across the owner's teams, then cache it so the next add is instant.
        try:
            team_id = gc.find_team_for_channel(ctx["conversation_id"])
        except Exception:  # noqa: BLE001
            team_id = None
        if team_id:
            try:
                store = _scoped_store(request)
                base = store._base if hasattr(store, "_base") else store
                tk = (task.get("thread_ts") or "")
                if tk:
                    base.set_teams_ctx(
                        tk, ctx["conversation_id"], ctx["service_url"],
                        reply_to_id=ctx.get("reply_to_id"), team_group_id=team_id,
                    )
            except Exception:  # noqa: BLE001
                log.debug("teams add: team-id cache write failed", exc_info=True)
    if not team_id:
        return JSONResponse(
            {"error": "no_team",
             "detail": "Couldn't map this thread to its Teams channel. @mention "
                       "Neo once in the channel, then try again."},
            status_code=409,
        )
    _ = allow_guest  # kept for back-compat; approved-org invites are automatic now
    display_name = (payload.get("name") or "").strip() or None
    # Resolve to the directory user (member OR existing guest). resolve_user is an
    # exact key lookup that MISSES guests (mangled #EXT# UPN), so fall back to a
    # mail filter that finds them.
    hit = None
    try:
        hit = gc.resolve_user(email)
    except Exception:  # noqa: BLE001
        hit = None
    if hit is None:
        hit = gc.find_user_by_mail(email)
    name = (hit or {}).get("displayName") or display_name or email
    guest_invited = False
    add_id = (hit or {}).get("id") or email

    # Not in the directory at all → an external we may need to invite. Only pull
    # in people from an APPROVED partner org (the domain allowlist); gate is server-side so
    # the client can't bypass it. For an approved org we invite automatically —
    # the click IS the consent, and the domain allowlist is the guardrail.
    if hit is None:
        store_b = _scoped_store(request)
        store_b = store_b._base if hasattr(store_b, "_base") else store_b
        if not store_b.domain_is_allowed_org(email):
            dom = email.rsplit("@", 1)[-1] if "@" in email else email
            return JSONResponse(
                {"error": "domain_not_allowed",
                 "detail": f"{dom} isn't an approved partner org. An admin can add "
                           "it under Org settings → Domains, then anyone can invite "
                           "people from it."},
                status_code=403,
            )
        try:
            guest_id = gc.invite_guest(email, display_name=display_name)
            guest_invited = True
            if guest_id:
                add_id = guest_id  # bind the freshly-created guest by object id
        except GraphAPIError as e:
            msg = str(e)
            if "HTTP 403" in msg:
                return JSONResponse(
                    {"error": "invite_scope",
                     "detail": "Neo can't invite guests yet — reconnect Microsoft "
                               "so it picks up the User.Invite.All permission."},
                    status_code=403,
                )
            log.warning("teams guest invite failed: %s", msg)
            return JSONResponse({"error": "invite", "detail": msg[:200]}, status_code=502)

    try:
        gc.add_team_member(team_id, add_id, as_owner=as_owner)
    except GraphAPIError as e:
        msg = str(e)
        if "HTTP 403" in msg:
            return JSONResponse(
                {"error": "scope",
                 "detail": "Neo can't add members yet — reconnect Microsoft so "
                           "it picks up the TeamMember.ReadWrite.All permission."},
                status_code=403,
            )
        if "HTTP 404" in msg:
            # A just-invited guest can lag in the directory a beat; otherwise the
            # id simply isn't addable.
            detail = (f"Invited {email} as a guest — they may take a moment to "
                      "appear; try adding again shortly."
                      if guest_invited else
                      f"{email} isn't in the directory — can't add them here.")
            return JSONResponse(
                {"error": "not_in_tenant", "invited": guest_invited, "detail": detail},
                status_code=404 if not guest_invited else 202,
            )
        if "HTTP 409" in msg or "already" in msg.lower():
            return JSONResponse({"ok": True, "already": True,
                                 "added": {"name": name, "email": email,
                                           "role": "owner" if as_owner else "member"}})
        log.warning("teams add_member failed: %s", msg)
        return JSONResponse({"error": "graph", "detail": msg[:200]}, status_code=502)
    return JSONResponse({"ok": True, "guest": guest_invited,
                         "added": {"name": name, "email": email,
                                   "role": "owner" if as_owner else "member"}})


def _voice_permission(user, service: str, store) -> str | None:
    """None when this person agreed to the company behind ``service``, else
    the error code the app turns into "choose in Settings". Read before any
    sound or text leaves this server (neo/core/ai_consent.py)."""
    from neo.core import ai_consent
    return None if ai_consent.allows(_session_email(user), service, db=store) else "ai_permission"


@router.post("/transcribe")
async def api_transcribe(request: Request):
    """Voice → text: accepts a recorded audio clip (multipart 'audio' + optional
    'mime', 'language') and returns {text} via Deepgram (server-side,
    session-gated). 'language' is a BCP-47 code for non-English audio ("it");
    omit it for the English default the voice composer wants."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    if await run_in_threadpool(_voice_permission, user, "deepgram", request.app.state.store):
        return JSONResponse({"error": "ai_permission"}, status_code=403)
    try:
        # max_part_size: Starlette caps parts at 1MB by default, which would
        # truncate any real recording — lift it to the attachment cap.
        form = await request.form(max_part_size=_MAX_ATTACHMENT_BYTES)
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_form"}, status_code=400)
    up = form.get("audio")
    if up is None or not hasattr(up, "read"):
        return JSONResponse({"error": "no_audio"}, status_code=400)
    try:
        audio = await up.read()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "no_audio"}, status_code=400)
    if not audio:
        return JSONResponse({"error": "empty_audio"}, status_code=400)
    if len(audio) > _MAX_ATTACHMENT_BYTES:
        return JSONResponse({"error": "audio_too_large"}, status_code=413)
    mime = form.get("mime")
    content_type = (
        (mime if isinstance(mime, str) and mime.strip() else None)
        or getattr(up, "content_type", None)
        or "application/octet-stream"
    )
    lang = form.get("language")
    language = lang.strip() if isinstance(lang, str) and lang.strip() else None
    from .. import transcribe
    text, err = await transcribe.transcribe_audio(audio, content_type, language)
    if err:
        return JSONResponse({"error": err}, status_code=502)
    return JSONResponse({"text": text})


def _ws_same_origin(ws: WebSocket) -> bool:
    """True unless the socket carries an Origin for a DIFFERENT host. No
    Origin (non-browser clients, tests) passes: the session cookie is the
    gate; this only stops a page on another site riding that cookie."""
    from urllib.parse import urlsplit
    origin = ws.headers.get("origin")
    if not origin:
        return True
    o_host = (urlsplit(origin).netloc or "").lower()
    hosts = {
        (h.split(",")[0].strip().lower())
        for h in (ws.headers.get("x-forwarded-host"), ws.headers.get("host"))
        if h
    }
    return bool(o_host) and o_host in hosts


@router.websocket("/transcribe/live")
async def api_transcribe_live(ws: WebSocket):
    """Voice → text, LIVE: binary audio chunks in, {interim|final, text} JSON
    out, as the words are recognized (transcribe_live.py). Session-gated
    exactly like POST /transcribe — SessionMiddleware loads the cookie for
    websocket scopes too (same as /ws/browser-session). Anonymous sockets are
    accepted only to be told why, then closed: a bare 403 on the upgrade is
    indistinguishable, client-side, from nginx refusing it."""
    await ws.accept()
    try:
        user = ws.session.get("user")
    except Exception:  # noqa: BLE001 — no SessionMiddleware in scope
        user = None
    if not user:
        await ws.send_text('{"type": "error", "error": "unauthenticated"}')
        await ws.close(code=4401)
        return
    if not _ws_same_origin(ws):
        # Cross-site WebSocket: the cookie is Lax, but don't lean on that alone.
        await ws.send_text('{"type": "error", "error": "bad_origin"}')
        await ws.close(code=4403)
        return
    if await run_in_threadpool(_voice_permission, user, "deepgram", ws.app.state.store):
        await ws.send_text('{"type": "error", "error": "ai_permission"}')
        await ws.close(code=4403)
        return
    from .. import transcribe_live
    # Per-user cap (transcribe_live.MAX_LIVE_PER_USER): a third simultaneous
    # socket is told why and closed; the slot is given back however the
    # relay ends (stop, disconnect, ceiling, upstream death, exception).
    email = (user.get("email") if isinstance(user, dict) else str(user)) or ""
    if not transcribe_live.acquire_slot(email):
        await ws.send_text('{"type": "error", "error": "too_many"}')
        await ws.close(code=4429)
        return
    try:
        await transcribe_live.relay(ws)
    finally:
        transcribe_live.release_slot(email)


@router.post("/tts")
async def api_tts(request: Request):
    """Text → voice: {text} in, MP3 out (audio/mpeg body). Backs the play
    button on Neo's replies in the web thread; session-gated like /transcribe.
    Speaks with the SAME ElevenLabs voice as the phone agent (tts.py), so Neo
    sounds identical on a call and in the app."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    if await run_in_threadpool(_voice_permission, user, "elevenlabs", request.app.state.store):
        return JSONResponse({"error": "ai_permission"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "bad_json"}, status_code=400)
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return JSONResponse({"error": "no_text"}, status_code=400)
    from .. import tts
    speech = tts.speakable_text(text)
    if not speech:
        return JSONResponse({"error": "no_text"}, status_code=400)
    # {timestamps: true} (hands-free's word cursor): also return the text
    # actually spoken and, when ElevenLabs gave one, its character alignment,
    # so the SPA can highlight the word being read. Only with as_url — the
    # raw-bytes mode has nowhere to put it.
    want_times = bool(payload.get("timestamps")) and bool(payload.get("as_url"))
    alignment = None
    if want_times:
        audio, alignment, err = await tts.synthesize_with_timestamps(speech)
    else:
        audio, err = await tts.synthesize(speech)
    if err:
        return JSONResponse({"error": err}, status_code=502)
    owner = _session_email(user)
    if want_times:
        key = tts.stash_audio(audio, owner=owner)
        return JSONResponse({"url": f"/api/tts/audio/{key}", "speech": speech, "alignment": alignment})
    # The app's CSP (default-src 'self', no media-src) means an <audio>
    # element may only play SAME-ORIGIN sources — a blob: of these bytes is
    # refused by the browser with zero sound (the iOS bug). So the
    # SPA asks for a URL: stash the audio and hand back a same-origin GET the
    # element is allowed to load. The raw-bytes mode stays for compat.
    if payload.get("as_url"):
        key = tts.stash_audio(audio, owner=owner)
        return JSONResponse({"url": f"/api/tts/audio/{key}"})
    # Same text → same audio; let the browser cache replays instead of
    # re-billing ElevenLabs (the SPA also keeps the fetched blob in memory).
    return Response(
        content=audio,
        media_type="audio/mpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get("/tts/audio/{key}")
def api_tts_audio(request: Request, key: str):
    """The stashed MP3 behind a POST /tts {as_url} response. Session-gated;
    404 after the stash TTL (the SPA re-POSTs on a failed replay, and the
    browser's private cache covers replays within the hour anyway). Bound to
    the session that made it: another user's key is the same 404 as an
    unknown one."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    from .. import tts
    audio = tts.stashed_audio(key, owner=_session_email(user))
    if audio is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return Response(
        content=audio,
        media_type="audio/mpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


def _session_email(user) -> str | None:
    """The signed-in email a TTS clip is bound to (tts.stash_audio owner)."""
    if isinstance(user, dict):
        return (user.get("email") or "").strip().lower() or None
    if isinstance(user, str):
        return user.strip().lower() or None
    return None


@router.post("/tts/stream")
async def api_tts_stream(request: Request):
    """Hands-free's TTS, STREAMED when it can be (voice design P3, tts.py's
    streaming relay): {text} in, {url, speech, alignment, streamed} out.

    streamed=true: the url is /api/tts/stream/<key>, whose GET relays
    ElevenLabs' streaming MP3 as it is synthesized (synthesis already started
    here); alignment is null, so the SPA estimates word times from the clip.
    streamed=false (NEO_TTS_STREAM off — the default): exactly POST /tts
    {timestamps, as_url}. Session-gated; the clip is bound to this user."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    if await run_in_threadpool(_voice_permission, user, "elevenlabs", request.app.state.store):
        return JSONResponse({"error": "ai_permission"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "bad_json"}, status_code=400)
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        return JSONResponse({"error": "no_text"}, status_code=400)
    from .. import tts
    speech = tts.speakable_text(text)
    if not speech:
        return JSONResponse({"error": "no_text"}, status_code=400)
    owner = _session_email(user)
    if not tts.stream_enabled():
        audio, alignment, err = await tts.synthesize_with_timestamps(speech)
        if err:
            return JSONResponse({"error": err}, status_code=502)
        key = tts.stash_audio(audio, owner=owner)
        return JSONResponse({"url": f"/api/tts/audio/{key}", "speech": speech,
                             "alignment": alignment, "streamed": False})
    if not tts._eleven_key():
        return JSONResponse({"error": "tts_unconfigured"}, status_code=502)
    key = tts.start_stream(speech, owner)
    return JSONResponse({"url": f"/api/tts/stream/{key}", "speech": speech,
                         "alignment": None, "streamed": True})


@router.get("/tts/stream/{key}")
async def api_tts_stream_audio(request: Request, key: str):
    """Relay one streamed clip: every byte from the start, as it arrives
    (all GETs of a key share one upstream synthesis). 404 for unknown,
    expired or another user's key; 502 when the upstream produced nothing.
    Once complete the clip is also a plain stash entry, served whole."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    from .. import tts
    from fastapi.responses import StreamingResponse
    owner = _session_email(user)
    job = tts.stream_job(key, owner)
    if job is None:
        audio = tts.stashed_audio(key, owner=owner)
        if audio is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return Response(content=audio, media_type="audio/mpeg",
                        headers={"Cache-Control": "private, max-age=3600"})
    err = await tts.first_bytes(job)
    if err:
        return JSONResponse({"error": err}, status_code=502)
    return StreamingResponse(
        tts.read_stream(job), media_type="audio/mpeg",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.post("/translate")
async def api_translate(request: Request):
    """Translate one subtitle chunk: {text, source_lang, target_lang, context}
    → {text}. Backs the live-subtitles page; session-gated like /transcribe.

    An empty result is a SUCCESS, not an error — silence and chunk-overlap
    duplicates both translate to nothing (see translate.py)."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    if await run_in_threadpool(_voice_permission, user, "anthropic", request.app.state.store):
        return JSONResponse({"error": "ai_permission"}, status_code=403)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "bad_json"}, status_code=400)
    text = payload.get("text")
    if not isinstance(text, str):
        return JSONResponse({"error": "no_text"}, status_code=400)
    from .. import translate as translate_mod
    out, err = await translate_mod.translate(
        text,
        source_lang=str(payload.get("source_lang") or "it"),
        target_lang=str(payload.get("target_lang") or "en"),
        context=str(payload.get("context") or ""),
        requester=(user.get("email") or None),
    )
    if err:
        code = 400 if err == "bad_lang" else 502
        return JSONResponse({"error": err}, status_code=code)
    return JSONResponse({"text": out})


@router.patch("/tasks/{task_number}/summary")
@_busts_task_list
async def api_task_summary(task_number: int, request: Request):
    """Human edit of the task summary. Locks it so later AI summaries never
    overwrite the wording."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    task = store.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    summary = (body.get("summary") or "").strip()
    base = store._base if hasattr(store, "_base") else store
    base.set_summary_human(task_number, summary)
    return JSONResponse({"ok": True, "summary": summary, "summary_locked": True})


@router.patch("/tasks/{task_number}/title")
@_busts_task_list
async def api_task_title(task_number: int, request: Request):
    """Human rename of the task/thread title. Locks it so the auto-namer's
    checkpoint reviews never overwrite the wording."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    task = store.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    title = (body.get("title") or "").strip()
    if not title:
        return JSONResponse({"error": "title required"}, status_code=400)
    base = store._base if hasattr(store, "_base") else store
    base.lock_title(task_number, title)
    return JSONResponse({"ok": True, "title": title[:120], "title_locked": True})


# Which models a task may run on. Opus is the default (Opus 5.6,
# the docs' recommended default); Sonnet 5.6 is the
# speed/intelligence balance, Haiku 5.5 the fastest, and Fable 5.2 stays
# SELECTABLE for the occasional task that wants it, just not as the default. Kept server-side so the picker can't
# set an arbitrary/unsupported model string. The empty id means "whatever
# spawn_options.resolve_model() resolves to" — keep this label in step with it.
SELECTABLE_MODELS = [
    # The default row's label is REWRITTEN per request from resolve_model()
    # (selectable_models_labelled) — "Opus 5.6" is only the fallback.
    {"id": "", "label": "Opus 5.6", "sub": "Default — deep reasoning", "provider": "anthropic"},
    {"id": "claude-opus-5-6", "label": "Opus 5.6", "sub": "Deep reasoning", "provider": "anthropic"},
    {"id": "claude-sonnet-5-6", "label": "Sonnet 5.6", "sub": "Fast, capable", "provider": "anthropic"},
    {"id": "claude-haiku-5-5", "label": "Haiku 5.5", "sub": "Fastest, cheapest", "provider": "anthropic"},
    {"id": "claude-fable-5-2", "label": "Fable 5.2", "sub": "Most capable, pricier", "provider": "anthropic"},
]
# Every older id: offered under the pickers' collapsed "More models" section,
# and accepted, so a task pinned before a refresh still validates.
_LEGACY_MODELS = [
    {**{k: o[k] for k in ("id", "label", "sub")}, "provider": "anthropic", "legacy": True}
    for o in picker_options() if o.get("legacy")
]
_LEGACY_MODEL_IDS = {m["id"] for m in _LEGACY_MODELS}
_MODEL_IDS = {m["id"] for m in SELECTABLE_MODELS} | _LEGACY_MODEL_IDS


def default_model_label(resolved: str | None = None) -> str:
    """What the "" (server default) row actually runs, as a picker label.

    The row used to say "Opus 5" while the ``agent_turn`` route had already
    moved the default to Opus 5.5 (owner: make Opus the thread
    default for everyone without a preference — and say which one). The
    label is read from the same resolver every turn uses, so it cannot drift
    from what a thread with no pin runs. Falls back to the static label on any
    error: a label lookup must never empty the picker.
    """
    try:
        if resolved is None:
            from neo.core import spawn_options as _so  # noqa: WPS433 — lazy
            resolved = _so.resolve_model(None)
        rid = (resolved or "").strip()
        for o in CLAUDE_OPTIONS:
            if o["id"] == rid:
                return o["label"]
        return rid or SELECTABLE_MODELS[0]["label"]
    except Exception:  # noqa: BLE001
        return SELECTABLE_MODELS[0]["label"]


def _resolved_default_model() -> str:
    """The id an unpinned thread runs right now, or "" when it can't be read."""
    try:
        from neo.core import spawn_options as _so  # noqa: WPS433 — lazy
        return (_so.resolve_model(None) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def selectable_models_labelled(default_id: str = "") -> list[dict]:
    """SELECTABLE_MODELS with the default row labelled by what it resolves to,
    then the older models, marked ``legacy`` for the "More models" section.

    The default row also carries that id as ``resolves_to``, so a picker can
    show one row when the same model is listed explicitly too. The
    explicit row is always still returned: its id stays a valid pin. No
    ``resolves_to`` when the resolver fails — the picker then folds nothing.

    ``default_id`` is what "" means when that is not the server default.
    """
    rows = [dict(m) for m in SELECTABLE_MODELS + _LEGACY_MODELS]
    rid = default_id or _resolved_default_model()
    for m in rows:
        if m["id"] == "":
            m["label"] = default_model_label(rid)
            if rid:
                m["resolves_to"] = rid
            # The folded row is the only one left to describe the model.
            sub = next((o["sub"] for o in rows if rid and o["id"] == rid), "")
            if sub:
                m["sub"] = f"Default — {sub[0].lower()}{sub[1:]}"
    return rows


def _org_allowed_models(request: Request) -> list[str]:
    """The org's model allowlist, or [] meaning "no restriction".

    Fails OPEN: if the setting can't be read, every model stays offered. A
    billing policy must never be able to empty the picker.
    """
    try:
        store = request.app.state.store
        base = store._base if hasattr(store, "_base") else store
        allowed = (base.get_org_settings() or {}).get("allowed_models") or []
        out = [str(x) for x in allowed]
        # An allowlist written before the refresh names the ids the
        # picker offered then; allowing a model allows its successor, or that
        # org's picker would silently lose Sonnet / Fable.
        for m in list(out):
            nxt = _SUCCESSOR.get(m)
            if nxt and nxt not in out:
                out.append(nxt)
        return out
    except Exception:  # noqa: BLE001
        return []


def _org_default_model(base) -> str:
    """The org's model for new threads, or "" for the server default."""
    try:
        return ((base.get_org_settings() or {}).get("default_model") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _external_models(request: Request) -> list[dict]:
    """The non-Claude models THIS requester can actually run.

    Neo owns its connection layer so it works under any model, and the
    multi-provider backend (neo/core/providers.py) has been complete and
    UNREACHABLE — no importer at all — because nothing ever listed its models
    anywhere a person could pick one. This is that list.

    It is per-requester on purpose: providers.selectable_models only returns a
    row when a key for it resolves for THIS user (env, their own connection,
    or the org keyfile). Someone else's BYOK key must not put a model in your
    picker that every one of your turns would fail on.
    """
    try:
        from neo.core import providers  # the owned backend
        user = _user_from_session(request) or {}
        return providers.selectable_models(user.get("email"))
    except Exception:  # noqa: BLE001 — the picker keeps working without them
        return []


def _models_for_org(request: Request, *, default_id: str = "") -> list[dict]:
    """Everything on offer — the Claude rows plus whatever providers this
    requester has connected — filtered to what the org permits. An allowlist
    that matches nothing we offer is treated as no allowlist: a typo must not
    leave the picker empty."""
    rows_all = selectable_models_labelled(default_id) + _external_models(request)
    allowed = _org_allowed_models(request)
    if not allowed:
        return rows_all
    rows = [m for m in rows_all if m["id"] in allowed]
    return rows or rows_all


@router.get("/models")
def api_models(request: Request):
    if not _user_from_session(request):
        return _unauth()
    # ``labels`` names every Claude id, so a thread pinned to one the org's
    # allowlist has since dropped still shows what it runs.
    return JSONResponse({"models": _models_for_org(request),
                         "labels": {o["id"]: o["label"] for o in CLAUDE_OPTIONS}})


@router.patch("/tasks/{task_number}/model")
async def api_task_model(task_number: int, request: Request):
    """Pin (or clear) the per-task model override. Body: {"model": "<id>"} —
    "" clears back to the default. Only server-listed models are accepted."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    task = store.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    model = (body.get("model") or "").strip()
    # A server-listed id: a Claude row, a legacy pin, or an external model
    # this requester has the key for. The last clause is what lets the picker
    # offer GPT without the id having to be hardcoded in two places.
    if model not in _MODEL_IDS and not any(
            m["id"] == model for m in _external_models(request)):
        return JSONResponse({"error": "unsupported_model"}, status_code=400)
    # The org allowlist binds the per-thread picker too, or "allowed models"
    # would only be a suggestion the thread picker could step around.
    allowed = _org_allowed_models(request)
    if allowed and model not in allowed:
        return JSONResponse(
            {"error": "model_not_allowed",
             "detail": "Your organization does not permit that model."},
            status_code=400)
    base = store._base if hasattr(store, "_base") else store
    base.set_task_model(task_number, model or None)
    return JSONResponse({"ok": True, "model": model})


@router.patch("/tasks/{task_number}/runtime")
async def api_task_runtime(task_number: int, request: Request):
    """Per-thread runtime override. Body: {"runtime": ""} for
    the Claude Code harness (the default on every new and existing thread;
    Neo's loop is an option, not the default) or
    {"runtime": "neo"} to opt THIS thread into Neo's loop. "claude_code" is
    still accepted (cutover-era rows) and means the same as the default.
    There is deliberately no org-wide knob behind this: the column and this
    route are the whole surface."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    task = store.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    runtime = (body.get("runtime") or "").strip().lower()
    from neo.core import engine as _engine_mod  # noqa: WPS433 — lazy, same as elsewhere
    if runtime not in _engine_mod.RUNTIMES:
        return JSONResponse({"error": "unsupported_runtime"}, status_code=400)
    base = store._base if hasattr(store, "_base") else store
    base.set_task_runtime(task_number, runtime or None)
    return JSONResponse({"ok": True, "runtime": runtime})


@router.patch("/tasks/{task_number}/app")
@_busts_task_list
async def api_task_app(task_number: int, request: Request):
    """Link (or clear) the org app this task belongs to. Body:
    {"app_slug": "<slug>"}; "" or null clears. A linked task wears the app's
    tile icon (org_logos.app_icon_ref) for viewers who can see the app.

    Only the task's owner or a super admin may change it. Setting requires
    the slug to name an org app the REQUESTER can see — a link must never be
    a way to learn of (or tag a thread with) an app hidden from them.
    Clearing is always allowed."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    task = store.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    email = (user.get("email") or "").strip().lower()
    base = store._base if hasattr(store, "_base") else store
    owner = (task.get("owner_email") or "").strip().lower() or None
    is_owner = bool(email) and (
        owner == email or (owner is None and _is_primary_scope(email)))
    if not is_owner:
        try:
            from neo.core import workspace_guard
            is_admin = workspace_guard.requester_is_super_admin(email, base)
        except Exception:  # noqa: BLE001 — a lookup failure is not a yes
            is_admin = False
        if not is_admin:
            return JSONResponse(
                {"error": "forbidden",
                 "detail": "Only the task's owner or a super admin can link it to an app."},
                status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    slug = str((body or {}).get("app_slug") or "").strip()
    if slug:
        try:
            from neo.domain import org_apps
            # bool(email) first: can_view(slug, None/"") answers for the
            # legacy single-tenant surfaces and would say yes.
            visible = bool(email) and org_apps.can_view(slug, email)
        except Exception:  # noqa: BLE001 — can't check = can't link
            visible = False
        if not visible:
            # One answer for "no such app" and "not yours to see": the
            # distinction would itself reveal the app exists.
            return JSONResponse(
                {"error": "unknown_app",
                 "detail": f"No app '{slug}' that you can see."},
                status_code=400)
    base.set_task_app_slug(task_number, slug or None)
    return JSONResponse({"ok": True, "app_slug": slug or None})


@router.patch("/tasks/{task_number}/star")
@_busts_task_list
async def api_task_star(task_number: int, request: Request):
    """Star or unstar a task. Body: {"starred": bool}. Starred tasks pin to
    the top of the (non-search) task list — see the sort in GET /tasks."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    task = store.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    starred = bool(body.get("starred"))
    base = store._base if hasattr(store, "_base") else store
    base.set_task_starred(task_number, starred)
    return JSONResponse({"ok": True, "starred": starred})


def _standing_yes_is_a_tap(user: dict) -> JSONResponse | None:
    """A switch that lets Neo act later without asking is the person's own
    yes, given in advance. A turn that could turn it on would answer itself."""
    from neo.web.turn_auth import from_turn
    if not from_turn(user):
        return None
    return JSONResponse({"error": "human_tap_only",
                         "detail": "Only the person can switch this on, in Neo itself."}, status_code=403)


@router.post("/tasks/{task_number}/self-driving")
async def api_task_self_driving(task_number: int, request: Request):
    """Arm or disarm this thread's steering wheel.

    Body: ``{"enabled": bool, "minutes": int?, "mode": "drafts"|"auto"?}`` —
    minutes is the re-check cadence (default 2, clamped 1..1440 by the store).
    In both modes the poller parks Neo's suggested next message as an
    approval card whenever Neo has the last word; it never sends one on its
    own (G1: a hands-free message would be a synthesized owner-authored
    turn, which could carry an approval claim no human made). "auto" (Full Autopilot) is no longer
    coerced to drafts: it is the ONLY mode ``self_driving_auto_commit`` is
    honoured in, which lets the thread approve its own selfmod cards without
    a tap — a real, Echo-attributed action, not a
    fabricated human one, and always labelled as autopilot's own.
    """
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    enabled = bool(body.get("enabled"))
    if enabled or body.get("auto_commit"):
        refused = _standing_yes_is_a_tap(user)      # a turn may only switch it off
        if refused:
            return refused
    minutes = body.get("minutes")
    mode = (body.get("mode") or "").strip().lower() or None
    if mode not in (None, "drafts", "auto"):
        return JSONResponse({"ok": False, "error": "bad_mode"}, status_code=400)
    caller = (user.get("email") or "").strip().lower()
    owner = (task.get("owner_email") or "").strip().lower()
    # The wheel's settings panel. Every field is optional:
    # a POST that carries none of them is the old arm/disarm call, unchanged.
    _PANEL = ("max_streak", "on_seat", "resume", "persona", "prompt",
              "prompt_edited", "auto_commit")
    panel = {k: body[k] for k in _PANEL if k in body}
    # Full Autopilot's posture, its ceiling, its seat-billing gate and its
    # auto-commit toggle are the owner's to set — the thread speaks in their
    # name (hands-free in "auto", a card tap in "drafts"), and auto-commit
    # ships code on their authority. Drafts mode stays open to anyone who can
    # reach the thread: a card still waits for a human there either way.
    current_mode = ("auto" if int(task.get("self_driving") or 0) >= 2
                    else ("drafts" if task.get("self_driving") else None))
    effective_mode = mode or current_mode
    if panel and effective_mode == "auto" and (not owner or caller != owner):
        return JSONResponse(
            {"ok": False, "error": "auto_owner_only"}, status_code=403)
    # AUTO-APPROVE COMMITS is the one autonomous action left: it ships code,
    # so it may only be switched on by a super admin, on their own thread —
    # the same gate the engine re-checks at approval time (defense in depth,
    # not a substitute for it). A non-admin flipping it would just watch it
    # silently never fire; refusing here is the honest answer.
    #
    # The principal is the CALLER, never the thread owner: the owner-only
    # check above applies only when the effective mode is "auto", so a
    # drafts-mode POST from a shared-thread member used to reach this gate
    # and be judged on the OWNER's role — letting anyone on a super admin's
    # thread arm code-shipping on the owner's authority. Both halves are
    # required: it must be their own thread AND they must hold the role.
    if panel.get("auto_commit"):
        try:
            from neo.core import workspace_guard  # noqa: WPS433
            is_admin = (bool(caller) and caller == owner
                        and workspace_guard.requester_is_super_admin(
                            caller, base))
        except Exception:  # noqa: BLE001 — a lookup failure is not a yes
            is_admin = False
        if not is_admin:
            return JSONResponse(
                {"ok": False, "error": "auto_commit_super_admin_only",
                 "detail": "Auto-approving commits is only available to a "
                           "super admin, on their own thread."},
                status_code=403)
        # ...and only while the org allows Neo to modify itself at all. The
        # tick re-checks allow_neo_mods before shipping, but arming it while
        # the switch is off would leave a toggle that reads ON and never
        # fires. Unreadable setting: refuse (arming is not a turn to protect).
        try:
            from neo.core import org_config as _oc  # noqa: WPS433
            mods_on = bool(_oc.neo_mods_allowed(db=base))
        except Exception:  # noqa: BLE001 — a lookup failure is not a yes
            mods_on = False
        if not mods_on:
            return JSONResponse(
                {"ok": False, "error": "neo_mods_off",
                 "detail": "Self-modification is switched off for this "
                           "organization (Settings → Organization → allow "
                           "Neo mods), so auto-approving commits can't be "
                           "armed."},
                status_code=403)
    # "Only while my Claude seat is paying" with no seat billing anything can
    # never open, and a thread waiting on it would stall silently — which is
    # indistinguishable from Neo being dead. Refuse it at the door instead.
    # The poller clears the same condition if the seat is disconnected later;
    # this just stops it being armed into that state on purpose.
    if panel.get("on_seat"):
        try:
            from neo.core import spawn_options as _spawn  # noqa: WPS433
            state, _resets = _spawn.seat_gate_state(owner or caller, base)
            billable = state != _spawn.SEAT_UNAVAILABLE
        except Exception:  # noqa: BLE001 — a store failure is not a no
            billable = True
        if not billable:
            return JSONResponse(
                {"ok": False, "error": "no_seat_connected",
                 "detail": "No Claude seat is billing your turns, so this "
                           "would never run. Connect your Claude account in "
                           "Settings → Claude seat and switch on \"use my "
                           "seat first\", then turn this on."},
                status_code=400)
    # G1 still stands: no mode ever sends a message
    # suggestion on its own, so there is nothing left to coerce "auto" out
    # of. It persists as armed and is left to the poller, which simply never
    # auto-sends a message regardless of mode and only auto-commit (gated
    # above) does anything autonomous at all.
    state = base.set_self_driving(
        task_number, enabled=enabled,
        minutes=minutes if minutes is not None else None,
        mode=mode,
        max_streak=panel.get("max_streak"),
        on_seat=(bool(panel["on_seat"]) if "on_seat" in panel else None),
        resume=(bool(panel["resume"]) if "resume" in panel else None),
        persona=panel.get("persona"),
        prompt=panel.get("prompt"),
        prompt_edited=(bool(panel["prompt_edited"])
                       if "prompt_edited" in panel else None),
        auto_commit=(bool(panel["auto_commit"])
                     if "auto_commit" in panel else None),
        now=int(time.time()),
    )
    log.info("self-driving: task=%s enabled=%s mode=%s mins=%s panel=%s by=%s",
             task_number, state["enabled"], state.get("mode"),
             state["minutes"], sorted(panel), (user.get("email") or "?"))
    payload = {"ok": True, "self_driving": state["enabled"], **state}
    return JSONResponse(payload)


@router.post("/tasks/{task_number}/self-driving/prompt")
async def api_task_self_driving_prompt(task_number: int, request: Request):
    """Auto-generate the posture prompt for one thread.

    Body: ``{"persona": "assertive"}``. Returns ``{"prompt": "..."}`` — a
    SUGGESTION, written into nothing. The panel drops it in its editable box
    and the person keeps, edits or discards it before anything is saved."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    from .tasks import (SELF_DRIVE_PERSONAS, self_drive_persona_seed,
                        self_drive_tailor_prompt, _self_drive_prose)
    persona = (body.get("persona") or "").strip().lower()
    if persona not in SELF_DRIVE_PERSONAS:
        return JSONResponse({"ok": False, "error": "bad_persona"},
                            status_code=400)
    try:
        rows = _self_drive_prose(base.list_vulcan_messages(task_number, since_id=0))
        text = self_drive_tailor_prompt(dict(task), rows, persona)
    except Exception as e:  # noqa: BLE001 — the seed is always a usable answer
        log.info("self-driving: prompt generation failed task=%s err=%s",
                 task_number, e)
        text = self_drive_persona_seed(persona)
    return JSONResponse({"ok": True, "persona": persona, "prompt": text})


# ---------------------------------------------------------------------------
# 3. POST /api/tasks/{task_number}/messages — composer
# ---------------------------------------------------------------------------
#
# Body: ``{"body": "..."}``. Appends the user row, triggers the Neo run via
# the SAME ``_run_composer_message`` helper the HTML composer uses, and
# returns the new ids. ``last_id`` is the id the client should poll /since
# from next.


@router.post("/tasks/{task_number}/messages")
async def api_post_message(task_number: int, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()

    # AGENT POST: a turn token posting here is an agent (another thread's, or
    # this one's own), not the requester. Attribute the row to the ORIGIN TASK ("task:<n>") so it
    # renders as "Task <n>" with a link back, never as the human — otherwise
    # two agents' coordination posts are stored as the
    # owner's own words. Scope is unchanged: the token signs as the
    # requester, so only tasks they own or are shared on are reachable.
    from ..turn_auth import INJECTED_MARK
    _origin_task = user.get(INJECTED_MARK)
    agent_author: str | None = None
    if _origin_task is not None:
        agent_author = f"task:{int(_origin_task)}"

    # The composer sends JSON for a plain text message, and multipart/form-data
    # when the user attached files (the paperclip picker or drag-and-drop). Parse
    # whichever arrived so both paths hit the same run.
    saved_paths: list[str] = []
    skipped_uploads: list[dict] = []
    n_uploads = 0
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("multipart/form-data"):
        # Starlette defaults max_part_size to 1MB — far below our _MAX_ATTACHMENT_
        # BYTES cap — so without this every real attachment (a screenshot!) blew
        # up mid-parse. Raise it to the real cap and turn an over-limit part into
        # a clean 413 (the composer shows it inline) instead of a 500.
        try:
            form = await request.form(max_part_size=_MAX_ATTACHMENT_BYTES)
        except Exception as e:  # noqa: BLE001 — MultiPartException / size overflow
            log.warning("multipart parse failed task=%s err=%s", task_number, e)
            # Starlette spools parts to a temp file; a full disk fails HERE,
            # and calling that "too large" sent people hunting for a smaller
            # file. Say what actually happened.
            _cause = e.__cause__ or e.__context__
            if _is_no_space(e) or (_cause is not None and _is_no_space(_cause)):
                try:
                    size = int(request.headers.get("content-length") or 0)
                except ValueError:
                    size = 0
                refusal = await _make_room(size)
                # Room again, but these bytes are lost: the app sends once more.
                return JSONResponse(refusal or {"ok": False, "error": "making_room",
                                                "detail": MAKING_ROOM}, status_code=507)
            mb = _MAX_UPLOAD_BYTES // (1024 * 1024)
            return JSONResponse(
                {"ok": False, "error": "upload_too_large",
                 "detail": f"An attachment is too large (limit {mb}MB per file)."},
                status_code=413,
            )
        body = (str(form.get("body") or "")).strip()
        _fn = str(form.get("force_new") or "").lower() in ("1", "true", "yes")
        uploads = [f for f in form.getlist("files") if hasattr(f, "filename")]
        # A TRUNCATED multipart body parses as an EMPTY form — Starlette reads
        # what arrived and does NOT raise, so a dropped upload is indistinguish-
        # able from a complete request until you count the parts. It fell
        # through to "empty_body" below, which told a user who had just attached
        # a screenshot that they'd sent nothing (common on a weak mobile
        # connection: the bytes never finish leaving the device). The composer
        # ALWAYS sends a
        # `body` part (empty string included) plus `force_new`, so zero parts
        # from a multipart request means the upload died in transit.
        if "body" not in form and not uploads:
            log.warning(
                "multipart upload incomplete task=%s content_length=%s parts=%d "
                "ctype=%r", task_number,
                request.headers.get("content-length"), len(form), ctype,
            )
            return JSONResponse(
                {"ok": False, "error": "upload_incomplete",
                 "detail": "Your message didn't finish uploading — check your "
                           "connection and resend."},
                status_code=400,
            )
        if uploads:
            refusal = await _make_room(sum(getattr(u, "size", None) or 0 for u in uploads))
            if refusal:
                return JSONResponse(refusal, status_code=507)
        try:
            # Off the event loop: a 1 GB copy would stall every other request.
            # On the SEND PATH's own executor, not asyncio.to_thread's shared
            # default pool: a person's message must not queue behind unrelated
            # slow sync work (see _save_task_attachments).
            n_uploads = len(uploads)
            saved_paths = await asyncio.get_running_loop().run_in_executor(
                _SEND_PATH_EXECUTOR, _save_task_attachments, task, uploads,
                skipped_uploads)
        except Exception as e:  # noqa: BLE001
            log.warning("attachment save failed task=%s err=%s", task_number, e)
            saved_paths = []
            if not skipped_uploads:
                skipped_uploads = [
                    {"name": str(getattr(u, "filename", "") or "file"),
                     "reason": "could not be saved", "bytes": 0}
                    for u in uploads]
        if n_uploads:
            log.info("attachments task=%s received=%d saved=%d skipped=%d",
                     task_number, n_uploads, len(saved_paths),
                     len(skipped_uploads))
        payload = {"body": body, "force_new": _fn}
    else:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        body = (payload.get("body") or "").strip()
    # Another task's AGENT posting here links images the same way a reply
    # does; the same check applies: a link to an attachment that
    # isn't in THIS task is copied in from its workspace or shown as missing.
    if agent_author and body:
        try:
            from .. import attachment_refs
            body = attachment_refs.resolve(body, task_number, _resolve_workspace(task))
        except Exception:  # noqa: BLE001 — never block a post
            pass
    # A message must carry either text or at least one attachment. When files
    # WERE attached but none could be saved, say so by name: "empty_body"
    # would tell someone who just sent four photos that they sent nothing.
    if not body and not saved_paths:
        if skipped_uploads:
            return JSONResponse(
                {"ok": False, "error": "upload_empty",
                 "detail": _skipped_uploads_detail(skipped_uploads, n_uploads),
                 "attachments_saved": 0,
                 "attachments_skipped": skipped_uploads},
                status_code=400,
            )
        return JSONResponse({"error": "empty_body"}, status_code=400)

    # --- Unified thread routing -------------------------------------------
    # On the OPENING message of a fresh web thread, check whether it strongly
    # matches a prior task and, if so, ask the user before running — the same
    # behaviour as Slack incoming DMs, via the SAME shared route_message core.
    # Only fires on the first message (no prior rows). ``force_new`` (set by the
    # "start new here" button in the picker) bypasses it.
    force_new = bool(payload.get("force_new"))
    prior = store.list_vulcan_messages(task_number, since_id=0)
    # An agent post never hits the topic router: the disambiguation JSON is a
    # UI affordance, and the posting agent targeted this task on purpose.
    # Nor does a send that carried FILES: they are already saved in THIS
    # task's workspace, and the "where does this belong?" picker re-sends
    # only the text, so routing it elsewhere dropped every attached photo.
    if not prior and not force_new and not agent_author and not n_uploads:
        from neo.core.topic_router import build_web_candidates
        candidates = build_web_candidates(
            store, body, exclude_task=task_number)
        recent = [{"task_number": int(c["thread_id"]),
                   "summary": c["summary"], "user_message": None,
                   "ai_title": None}
                  for c in candidates]
        if candidates:
            from neo.core.topic_router import route_message, ROUTER_TIMEOUT_SEC
            try:
                decision = await asyncio.wait_for(
                    asyncio.to_thread(
                        route_message, body, candidates,
                        surface="web", identity_key=(user.get("email") or None),
                        requester=(user.get("email") or None),
                    ),
                    timeout=ROUTER_TIMEOUT_SEC + 2,
                )
            except Exception:  # noqa: BLE001  (TimeoutError etc) — fail safe to "new"
                decision = None
            log.info(
                "web_route task=%s candidates=%d action=%s thread=%s conf=%.2f",
                task_number, len(candidates),
                decision.action if decision else "error(new)",
                decision.thread_ts if decision else None,
                decision.confidence if decision else 0.0,
            )
            if decision and decision.action in ("existing", "ask") and decision.thread_ts:
                by_num = {t["task_number"]: t for t in recent}
                if decision.action == "existing":
                    match_nums = [int(decision.thread_ts)]
                else:  # ask: surface the candidate set route_topic considered
                    match_nums = [
                        int(c.get("thread_ts") or c.get("thread_id"))
                        for c in (decision.candidates or [])
                        if (c.get("thread_ts") or c.get("thread_id"))
                    ]
                cards = []
                for n in match_nums:
                    t = by_num.get(n)
                    if not t:
                        continue
                    cards.append({
                        "task_number": n,
                        "title": (t.get("summary") or t.get("user_message")
                                  or f"Thread #{n}")[:80],
                    })
                if cards:
                    # Don't run the brain — let the user confirm/redirect first.
                    return JSONResponse({
                        "ok": True,
                        "needs_disambiguation": True,
                        "action": decision.action,
                        "confidence": round(decision.confidence, 2),
                        "candidates": cards,
                    })

    typed_body = body  # what the person typed, before the attachment preamble

    # Fold any saved attachment paths into the message the brain sees, mirroring
    # the Slack image-attachment convention (bot.py) so Neo Read-tools each file.
    # The worker re-reads the stored user row as its prompt, so the directive
    # must live in the stored body (not just a transient prompt).
    if saved_paths:
        attach_lines = "\n".join(f"  - {p}" for p in saved_paths)
        plural = "s" if len(saved_paths) != 1 else ""
        prefix = (
            f"The user attached {len(saved_paths)} file{plural} to this message. "
            f"Use the Read tool on each path below to see the content:\n"
            f"{attach_lines}"
        )
        body = f"{prefix}\n\n{body}" if body else prefix
    # LOUD, never silent: name every attached file that did not
    # make it, in the stored row the brain reads, so Neo tells the person
    # instead of answering as if it saw everything.
    if skipped_uploads:
        note = _skipped_uploads_note(skipped_uploads, n_uploads)
        body = f"{body}\n\n{note}" if body else note

    # G1 — FREE-TEXT APPROVAL (host-owned arming): a typed "yes send it"
    # arms the pending card exactly like its Send button — resolved by a
    # single-shot small model that sees only the message and the cards'
    # labels, dispatched by the HOST as the session user. Anything short of
    # an unconditional match falls through to the normal turn. Skipped when
    # files are attached: a message with attachments is never a bare
    # approval. An AGENT post can never arm a card — approvals are a human
    # tap, and another thread's agent writing "yes send it" must not count.
    # A send whose files were ALL skipped (skipped_uploads) still carried
    # attachments, so it is not a bare approval either.
    if not saved_paths and not agent_author:
        armed = None
        if not skipped_uploads:
            from .tasks import try_freetext_approval  # noqa: WPS433 (circular)
            armed = await asyncio.to_thread(
                try_freetext_approval, store=store, task=task, body=body,
                author=(user.get("email") or "").strip().lower() or None,
            )
        if armed is not None:
            return JSONResponse({
                "ok": True,
                "message_id": armed.get("user_message_id"),
                "last_id": armed.get("user_message_id") or 0,
                "approval_resolved": armed.get("approval_resolved"),
            })

    # @MENTIONS: mentioning a user notifies them on their
    # preferred channel (user_settings.notify.mention; email default, slack
    # fallback — see neo/core/notify_user.py). Candidates are the task's
    # participants plus org members; matching is deliberately conservative
    # (an ambiguous first name notifies NOBODY — pinging the wrong teammate is
    # the failure class). Computed BEFORE the brain dispatch (moved
    # earlier) so the audience gate right below can decide whether Neo's
    # turn should run at all — detection itself stays best-effort and must
    # never break the post.
    mentioned: list[str] = []
    cands: dict[str, str] = {}
    me = (user.get("email") or "").strip().lower()
    # Never for an agent's post: a name in it would mail a person who does not
    # read this thread and whom no yes named.
    if "@" in (body or "") and not agent_author:
        try:
            import sys as _sys
            from neo.core import notify_user  # noqa: WPS433
            base = store._base if hasattr(store, "_base") else store
            for sh in (base.list_task_shares(task_number) or []):
                if sh.get("email"):
                    cands[sh["email"]] = sh.get("email").split("@")[0]
            own = (task.get("owner_email") or "").strip().lower()
            if own:
                cands.setdefault(own, own.split("@")[0])
            try:
                for u in (base.list_users() or []):
                    if u.get("email"):
                        cands[u["email"]] = u.get("name") or u["email"].split("@")[0]
            except Exception:  # noqa: BLE001
                pass
            cands.pop(me, None)  # never notify yourself
            mentioned = notify_user.find_mentions(body, cands)
        except Exception:  # noqa: BLE001 — detection must not break the post
            log.warning("mention detect failed task=%s", task_number, exc_info=True)

    # MENTION-ADDRESSED GATE: "@Sam checking for any
    # update" is plainly a note FOR Sam, not a question for Neo — today
    # mention-detection only notifies, it never stops Neo's own reply.
    # Narrow single-shot classifier (neo/core/mention_gate.py, same G1 shape
    # as the free-text-approval resolver above): sees only this message and
    # the names it already conservatively matched, never the thread. Any
    # ambiguity or classifier failure defaults run_brain back to True —
    # Neo replies exactly as before this gate existed.
    run_brain = True
    if mentioned:
        try:
            from neo.core import mention_gate as _mg
            skip = await asyncio.to_thread(
                _mg.addressed_to_mentioned_only, body,
                [cands.get(m, m) for m in mentioned],
                requester=me or None,
                store=store._base if hasattr(store, "_base") else store,
            )
            if skip:
                run_brain = False
        except Exception:  # noqa: BLE001 — gate failure must never silence Neo
            log.info("mention_gate failed task=%s", task_number, exc_info=True)

    # LOOP GUARD for agent-to-agent threads: two collaborating agents may
    # answer each other indefinitely, and every turn costs real money. After
    # _AGENT_PINGPONG_CAP consecutive agent posts with no human message in
    # this thread, further agent posts are STORED (a human can read and
    # resume them) but stop waking the brain until a human writes something.
    throttled = False
    if agent_author and run_brain:
        unattended = _unattended_agent_chain(prior)
        if unattended >= _AGENT_PINGPONG_CAP:
            run_brain = False
            throttled = True
            log.info("agent post throttled task=%s from=%s (%d unattended)",
                     task_number, agent_author, unattended)

    # PLAN FEEDBACK: in a bot's home thread, a message while
    # its plan awaits sign-off IS feedback on that plan. Store it, skip the chat
    # brain, and replan with it (the card's Ask for changes path).
    plan_wait = None
    if not agent_author and body:
        try:
            from neo.domain import bots_loop as _bl
            plan_wait = await asyncio.to_thread(_bl.awaiting_plan, base, me, task_number)
        except Exception:  # noqa: BLE001 — feedback detection must not break a post
            log.warning("plan feedback detect failed task=%s", task_number, exc_info=True)
    if plan_wait is not None:
        run_brain = False
    ids = _run_composer_message(
        app=request.app, store=store, task=task, body=body,
        author=agent_author or (user.get("email") or "").strip().lower() or None,
        run_brain=run_brain,
    )
    if plan_wait is not None:
        fb = await asyncio.to_thread(_bl.request_plan_changes, base, me, task_number,
                                     body, app=request.app)
        return JSONResponse({**fb, "message_id": ids.get("user_message_id")},
                            status_code=200 if fb.get("ok") else 409)

    if mentioned:
        try:
            base = store._base if hasattr(store, "_base") else store
            import os as _os
            _burl = _neo_oc().public_base_url()
            _title = (task.get("ai_title") or task.get("summary")
                      or task.get("user_message") or "")
            _from = user.get("name") or me.split("@")[0] or "Someone"
            for m in mentioned:
                await asyncio.to_thread(
                    notify_user.notify_mention, base,
                    to_email=m, from_name=_from,
                    task_number=int(task_number), task_title=_title,
                    excerpt=body, base_url=_burl,
                )
        except Exception:  # noqa: BLE001 — notification must not break the post
            log.warning("mention notify failed task=%s", task_number, exc_info=True)

    # The page polls from last_id; echo_message_id (when the synchronous run
    # already produced a reply) is the freshest row, else the user row.
    last_id = ids.get("echo_message_id") or ids.get("user_message_id") or 0
    out = {
        "ok": True,
        "message_id": ids.get("user_message_id"),
        "last_id": last_id,
    }
    if n_uploads:
        # The composer compares these with what it sent and warns by name.
        out["attachments_saved"] = len(saved_paths)
        out["attachments_skipped"] = skipped_uploads
    # QUICK REACTION: Neo may tap an emoji on the message so the
    # app feels like it heard you while the turn spins up. The rule path is
    # synchronous (microseconds) and rides back on this response so the
    # client paints it at once; otherwise the fast model decides off-thread
    # and its pick arrives via the poll's reactions_version. Humans only, and
    # only when Neo is actually going to answer.
    if (run_brain and not agent_author and typed_body
            and ids.get("user_message_id")):
        try:
            from neo.core import quick_react as _qr
            if _qr.enabled():
                _base = store._base if hasattr(store, "_base") else store
                _mid = int(ids["user_message_id"])
                _emoji = _qr.rule_ack(typed_body)
                if _emoji:
                    _qr.add_neo_reaction(_base, task_number=task_number,
                                         message_id=_mid, emoji=_emoji)
                    out["neo_reaction"] = {"message_id": _mid, "emoji": _emoji}
                else:
                    threading.Thread(
                        target=_qr.ack_in_background, args=(_base,),
                        kwargs={"task_number": task_number, "message_id": _mid,
                                "body": typed_body, "requester": me or None},
                        daemon=True, name="quick-react-ack",
                    ).start()
        except Exception:  # noqa: BLE001 — a reaction must never fail a post
            log.info("quick_react ack wiring failed task=%s", task_number,
                     exc_info=True)
    if agent_author:
        # Tell the posting agent how its message landed: who it posted as,
        # and whether the other thread's agent will actually answer.
        out["posted_as"] = agent_author
        out["ran_brain"] = run_brain
        if throttled:
            out["throttled"] = ("too many consecutive agent-to-agent posts "
                                "with no human message — stored, but the "
                                "other agent will not run until a human "
                                "writes in that thread")
    return JSONResponse(out)


# ---------------------------------------------------------------------------
# 4. GET /api/tasks/{task_number}/messages?since={event_id} — poll tail
# ---------------------------------------------------------------------------


@router.get("/tasks/{task_number}/messages")
def api_poll_messages(task_number: int, request: Request,
                            since: int = 0, before: int = 0, limit: int = 0):
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    # ONE SQLite connection for the whole poll (slow_diag6): each
    # Store call used to open its own (connect + PRAGMA + close), ~14 per poll
    # on the busiest route. Reads only, no cache, same gates; closed in finally.
    cm = None
    conn = None
    opener = getattr(base, "_conn", None)
    if callable(opener):
        try:
            cm = opener()
            conn = cm.__enter__()
        except Exception:  # noqa: BLE001 — fall back to a connection per query
            cm, conn = None, None
    try:
        return _poll_messages_body(task_number, request, since, before, limit,
                                   user, store, base, conn)
    finally:
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                log.debug("poll connection close failed", exc_info=True)


def _for_viewer(rows, viewer_email):
    """Per-person read filter: drop rows whose audience is
    someone else. A shared thread shows each person the conversation plus
    their OWN cards, never another member's."""
    from .tasks import visible_rows
    return visible_rows(rows, viewer_email)


def _poll_messages_body(task_number, request, since, before, limit,
                        user, store, base, conn):
    task = base.get_task(task_number, conn=conn)
    if not task or not _can_access(task, request):
        return _not_found()

    # OLDER PAGE (?before=<id>&limit=N): the scroll-back half of tail loading.
    # Returns the newest N messages strictly OLDER than `before`, ascending,
    # plus has_more_before. Mutually exclusive with the since-poll — a request
    # that sets `before` is a history fetch, not a poll, so it skips the
    # activity/tools/live extras entirely.
    if before > 0:
        lim = min(max(limit or 60, 1), 200)
        page, _more = _bounded_tail(base, task_number, lim, before_id=before)
        _viewer = (user.get("email") or "").strip().lower()
        page = card_seen.saw(request, user, _for_viewer(page, _viewer))
        msgs = _attach_message_reactions(
            _sign_message_attachments(
                _attach_message_tools(
                    [_project_message(m, viewer_email=_viewer, store=store)
                     for m in page],
                    store,
                ),
                store,
            ),
            store, _viewer,
        )
        return JSONResponse({
            "messages": msgs,
            "has_more_before": _more,
        })

    # EXCLUDE progress rows from the client stream: the
    # session daemon writes a `kind='progress'` row every few seconds; sending
    # them on every /since poll churned the message array and fired the scroll-
    # restore, yanking the view off the bottom mid-run. Progress is transient
    # status — the live pill (page.activity, read server-side from these rows)
    # is the client's channel for it, so the rows themselves must never reach
    # the client as messages. last_id still advances off real messages only.
    raw = [m for m in store.list_vulcan_messages(task_number, since_id=since, conn=conn)
           if (m.get("kind") or "") != "progress"]
    _viewer = (user.get("email") or "").strip().lower()
    raw = card_seen.saw(request, user, _for_viewer(raw, _viewer))
    messages = _attach_message_reactions(
        _sign_message_attachments(
            _attach_message_tools(
                [_project_message(m, viewer_email=_viewer, store=store) for m in raw],
                store,
            ),
            store,
        ),
        store, _viewer, conn=conn,
    )
    last_id = _list_id(messages, default=since)
    # Reactions don't bump a message's id (no new vulcan_thread_messages row),
    # so a since-poll alone would never notice one landing on a message the
    # client already has. reactions_version is a cheap MAX(id) over this
    # task's reaction rows; the client refetches reactions for its visible
    # messages whenever this advances (see GET /tasks/{n}/reactions).
    try:
        reactions_version = base.reactions_version(task_number, conn=conn)
    except Exception:  # noqa: BLE001
        reactions_version = 0
    # Same shape for EDITS: an edit rewrites an existing row, so
    # the since-poll never re-sends it; the client refetches edited rows when
    # this advances.
    try:
        edits_version = base.edits_version(task_number, conn=conn)
    except Exception:  # noqa: BLE001
        edits_version = 0
    # tools_used is populated AFTER the run finishes (apply_turn_meta), but the
    # header only fetched tools on the initial load — so the tools-used strip
    # never appeared for a freshly-run task until a manual reload. Surface it on
    # the poll (same fix as status) so it fills in live as Neo uses apps.
    tools: list[dict] = []
    try:
        from .. import turn_meta
        base = store._base if hasattr(store, "_base") else store
        tools = turn_meta.chips(base, task.get("tools_used"))
    except Exception:  # noqa: BLE001
        tools = []
    # Live narration for the "Working on it…" pill: the newest transcript
    # event (tool / text / reasoning) so a long think shows WHAT it's doing.
    activity = None
    if _is_live(task):
        # Everything below is gated on the CURRENT turn's start: the task
        # row's result_jsonl_path (and old progress rows) survive from
        # PREVIOUS runs, and without the gate the pill narrated hours-old
        # transcript text as if it were live.
        from .tasks import read_live_activity, turn_start_ts
        try:
            turn_start = turn_start_ts(base, task, conn=conn)
        except Exception:  # noqa: BLE001
            turn_start = None
        # ONE STATUS SOURCE (unification item 3): every surface
        # now writes the same rewritable progress row (progress_rows.py), so
        # the row IS the live status. The transcript-tail reader survives
        # only as a fallback for runs started before this deploy.
        if not activity:
            try:
                # Only the newest progress row is ever read: one bounded
                # query, not the whole thread on every live poll.
                _newest_progress = _newest_row(base, task_number, kind="progress", conn=conn)
                for m in ([_newest_progress] if _newest_progress else []):
                    if turn_start and (m.get("created_at") or 0) < int(turn_start) - 5:
                        break  # newest progress row is from an EARLIER turn
                    body = (m.get("body") or "").strip()
                    if not body or body.startswith("✅"):
                        break  # newest progress is the "done" marker → not live
                    # "⏳ Working — using ToolSearch" → "using ToolSearch".
                    # MUST match read_live_activity's shape ({kind,label,
                    # idle_secs}) — the client reads `page.activity?.label`, so
                    # a bare string here left .label undefined and the pill fell
                    # back to generic "Working on it".
                    from neo.core.activity_line import plain_status_label
                    label = plain_status_label(body)
                    if label:
                        activity = {
                            "kind": "text",
                            "label": label,
                            "idle_secs": 0,
                        }
                    break
            except Exception:  # noqa: BLE001
                pass
        if not activity:
            # No fresh progress row yet (the first seconds of a turn, or a
            # writer that never ran). NEVER fall back to Neo's own posted
            # messages: they are already on screen, so the box parroted them.
            # Say a safe, true line instead.
            try:
                from neo.core.activity_line import NEXT_STEP_LABEL, READING_LABEL
                _newest_narr = _newest_row(base, task_number, kind="message", author="echo", conn=conn)
                _posted = bool(_newest_narr) and not (
                    turn_start and (_newest_narr.get("created_at") or 0) < int(turn_start) - 5)
                activity = {"kind": "text", "label": NEXT_STEP_LABEL if _posted else READING_LABEL,
                            "idle_secs": 0}
            except Exception:  # noqa: BLE001
                activity = None
        if not activity:
            try:
                activity = read_live_activity(task, newer_than=turn_start)
            except Exception:  # noqa: BLE001
                activity = None
    payload = {
        "messages": messages,
        "last_id": last_id,
        "is_live": _is_live(task),
        # Surface status so the header pill flips working→done without a manual
        # reload once the run finishes.
        "status": task.get("status"),
        "tools": tools,
        "activity": activity,
        "reactions_version": reactions_version,
        "edits_version": edits_version,
    }
    # Live header: Neo rewrites the title/summary mid-thread, and the client
    # only read them on first load, so the header went stale until a manual
    # refresh. Same helpers as _task_header.
    try:
        from .tasks import _title_for, _ai_summary
        payload["title"] = _title_for(task)
        payload["summary"] = _ai_summary(task)
    except Exception:  # noqa: BLE001 — header freshness never breaks the poll
        pass
    # F1 live preview (ECHO_STREAM_PREVIEW, default OFF): the scrubbed
    # provisional text of the reply currently streaming. ADDITIVE — the key
    # exists only when a live preview does, so flag-off (prod today) and
    # idle-task responses are byte-identical to before. Read through the
    # scoped store so tenant isolation holds on the preview too.
    if _is_live(task):
        try:
            from neo.core import live_preview as _lp
            _pv = _lp.poll_payload(store, task_number, conn=conn)
            if _pv is not None:
                payload["preview"] = _pv
        except Exception:  # noqa: BLE001 — preview is cosmetic, never breaks a poll
            pass
    return JSONResponse(payload)


# ---------------------------------------------------------------------------
# 4b. Message reactions — POST toggle, GET batch refresh
# ---------------------------------------------------------------------------

# Default quick-reaction set offered before an account has used any emoji
# here yet (Slack's classic six).
_DEFAULT_QUICK_EMOJIS = ["👍", "❤️", "😂", "😮", "😢", "🙏"]

# Sanity bound, not a real emoji validator: rejects obvious junk (a pasted
# sentence, a script tag) without maintaining an allowed-emoji table that
# would need updating every Unicode release.
_MAX_EMOJI_LEN = 8


@router.post("/tasks/{task_number}/messages/{message_id}/reactions")
async def api_toggle_reaction(task_number: int, message_id: int, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    emoji = str((body or {}).get("emoji") or "").strip()
    if not emoji or len(emoji) > _MAX_EMOJI_LEN:
        return JSONResponse({"error": "invalid_emoji"}, status_code=400)

    # The message must actually belong to this (already access-checked) task
    # — message_id is caller-supplied, so without this a guessed id could
    # attach a reaction row to a task the viewer can see but that message
    # doesn't belong to.
    if base._task_number_for_message(message_id) != int(task_number):
        return _not_found()

    email = (user.get("email") or "").strip().lower()
    now = int(time.time())
    added, reactions = base.toggle_reaction(
        message_id=message_id, task_number=task_number,
        reactor=email, emoji=emoji, now=now,
    )
    if added:
        try:
            base.bump_emoji_usage(email, emoji, now=now)
        except Exception:  # noqa: BLE001 — the reaction itself already landed
            log.warning("bump_emoji_usage failed user=%s", email, exc_info=True)
        # NEO NOTICES: a person's reaction goes to the fast
        # model, which may add Neo's own reaction to the same message
        # (usually it won't). Every reaction is ALSO folded into the next
        # turn's prompt (quick_react.reactions_digest), so nothing is lost
        # when it stays quiet.
        try:
            from neo.core import quick_react as _qr
            if _qr.enabled():
                threading.Thread(
                    target=_qr.react_back_in_background, args=(base,),
                    kwargs={"task_number": task_number, "message_id": message_id,
                            "emoji": emoji, "reactor": email,
                            "reactor_name": (user.get("name") or email.split("@")[0])},
                    daemon=True, name="quick-react-back",
                ).start()
        except Exception:  # noqa: BLE001
            log.info("quick_react back wiring failed task=%s", task_number,
                     exc_info=True)
    viewer = email
    return JSONResponse({
        "ok": True,
        "added": added,
        "reactions": [{**r, "mine": viewer in r.get("reactors", [])} for r in reactions],
    })


@router.get("/tasks/{task_number}/reactions")
def api_get_reactions(task_number: int, request: Request, ids: str = ""):
    """Batch refresh for messages already on screen, used when the poll's
    `reactions_version` advances without new messages (see api_poll_messages)."""
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()

    try:
        message_ids = [int(x) for x in ids.split(",") if x.strip()][:500]
    except ValueError:
        return JSONResponse({"error": "invalid_ids"}, status_code=400)
    by_id = base.get_reactions_for_messages(
        message_ids, task_number=task_number) if message_ids else {}
    viewer = (user.get("email") or "").strip().lower()
    return JSONResponse({
        "reactions": {
            str(mid): [{**r, "mine": viewer in r.get("reactors", [])} for r in rows]
            for mid, rows in by_id.items()
        },
    })


# ---------------------------------------------------------------------------
# 4c. Editing a sent message — PATCH the text, GET edited rows
# ---------------------------------------------------------------------------

# A message body is a chat message, not a document; same order of magnitude
# as what the composer accepts in practice.
_MAX_EDIT_CHARS = 20000


def _message_author_email(author: str) -> str | None:
    a = (author or "").strip().lower()
    if "@" in a:
        return a
    if _is_legacy_primary_author(a):  # legacy rows: the primary user (see _project_message)
        return (_primary_email() or "").strip().lower() or None
    return None


def can_edit_message(row: dict | None, viewer_email: str | None, *,
                     task_number: int) -> bool:
    """THE author-only gate. A message is editable by exactly one person:
    the human who wrote it. Never Neo's rows, reminders, cross-task agent
    posts ("task:<n>"), cards, tool rows, or anyone else's message."""
    if not row or int(row.get("task_number") or -1) != int(task_number):
        return False
    if (row.get("kind") or "message") != "message":
        return False
    viewer = (viewer_email or "").strip().lower()
    author = _message_author_email(row.get("author") or "")
    return bool(viewer) and author is not None and author == viewer


@router.patch("/tasks/{task_number}/messages/{message_id}")
async def api_edit_message(task_number: int, message_id: int, request: Request):
    """Edit the viewer's OWN message. Body ``{"body": "<new text>"}``.

    The row's body is replaced (thread, Slack-less cold prompts and search
    all read the new text), the old text is kept in message_edits, and Neo
    gets a background note on its next turn — plus a woken turn when the
    edit is material and changes what Neo already said
    (tasks.after_message_edit)."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    # A turn token signs AS the requester, but the agent holding it is not
    # the author of their words: an agent never rewrites a human's message.
    from ..turn_auth import INJECTED_MARK
    if user.get(INJECTED_MARK) is not None:
        return JSONResponse({"error": "agents_cannot_edit"}, status_code=403)

    row = base.get_vulcan_message(message_id)
    if not row or int(row.get("task_number") or -1) != int(task_number):
        return _not_found()
    viewer = (user.get("email") or "").strip().lower()
    if not can_edit_message(row, viewer, task_number=task_number):
        return JSONResponse({"error": "not_author"}, status_code=403)

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    from neo.core import message_edits as _me
    new_text = _me.normalize_text(str((payload or {}).get("body") or ""))
    if not new_text.strip():
        return JSONResponse({"error": "empty_body"}, status_code=400)
    if len(new_text) > _MAX_EDIT_CHARS:
        return JSONResponse({"error": "too_long"}, status_code=413)

    # The person edits what they SEE; the stored body may carry an
    # attachment preamble in front of it. Keep that prefix byte-for-byte.
    raw = row.get("body") or ""
    shown = _displayed_body(raw, row.get("author") or "", task_number)
    if raw == shown:
        new_raw = new_text
    elif not shown.strip():
        new_raw = f"{raw.rstrip()}\n\n{new_text}"
    elif raw.endswith(shown):
        new_raw = raw[: len(raw) - len(shown)] + new_text
    else:
        # A legacy mirror whose stored text isn't "prefix + what you see":
        # rewriting it would mangle the rest. Refuse rather than guess.
        return JSONResponse({"error": "not_editable"}, status_code=409)
    if new_text == _me.normalize_text(shown):
        return JSONResponse({"ok": True, "unchanged": True})

    material = _me.is_material(shown, new_text)
    edit = base.edit_vulcan_message(
        message_id=message_id, task_number=task_number, editor=viewer,
        new_body=new_raw, material=material, now=int(time.time()),
    )
    if not edit:
        return JSONResponse({"ok": True, "unchanged": True})
    log.info("message edited task=%s msg=%s by=%s material=%s",
             task_number, message_id, viewer, material)

    woke = False
    try:
        from .tasks import after_message_edit  # noqa: WPS433 (circular)
        woke = after_message_edit(
            app=request.app, store=base, task=dict(task), edit=edit,
            shown_before=shown, shown_after=new_text, material=material,
            requester=viewer,
        )
    except Exception:  # noqa: BLE001 — the edit itself already landed
        log.warning("after_message_edit failed task=%s msg=%s",
                    task_number, message_id, exc_info=True)

    projected = _attach_message_reactions(
        _sign_message_attachments(
            [_project_message(m, viewer_email=viewer, store=base)
             for m in base.list_vulcan_messages(task_number,
                                                since_id=message_id - 1)
             if m.get("id") == message_id],
            base,
        ),
        base, viewer,
    )
    return JSONResponse({"ok": True, "message": projected[0] if projected else None,
                         "material": material, "woke": woke})


@router.get("/tasks/{task_number}/edits")
def api_get_edited_messages(task_number: int, request: Request, ids: str = ""):
    """Refetch the given (already-loaded) messages that have edits — called
    when the poll's ``edits_version`` advances. Returns fully projected rows
    the client merges by id."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    try:
        message_ids = [int(x) for x in ids.split(",") if x.strip()][:500]
    except ValueError:
        return JSONResponse({"error": "invalid_ids"}, status_code=400)
    edited = set(base.get_message_edits(message_ids, task_number=task_number))
    if not edited:
        return JSONResponse({"messages": []})
    want = [m for m in base.list_vulcan_messages(task_number, since_id=0)
            if m.get("id") in edited]
    viewer = (user.get("email") or "").strip().lower()
    msgs = _attach_message_reactions(
        _sign_message_attachments(
            _attach_message_tools(
                [_project_message(m, viewer_email=viewer, store=base)
                 for m in card_seen.saw(request, user, want)],
                base,
            ),
            base,
        ),
        base, viewer,
    )
    return JSONResponse({"messages": msgs})


@router.post("/tasks/{task_number}/messages/{message_id}/feedback")
async def api_set_message_feedback(
    task_number: int, message_id: int, request: Request,
):
    """Thumbs up/down on a Neo message (the debugging widget).
    Body: {"verdict": "up"|"down"|null, "comment"?: str}. Repeating the
    stored verdict toggles it off; the opposite verdict replaces it."""
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    verdict = (body or {}).get("verdict")
    if verdict is not None:
        verdict = str(verdict).strip().lower()
        if verdict not in ("up", "down"):
            return JSONResponse({"error": "invalid_verdict"}, status_code=400)
    comment = (body or {}).get("comment")
    if comment is not None:
        comment = str(comment)[:2000]

    # Same belt as reactions: message_id is caller-supplied, so pin it to
    # this (already access-checked) task before writing anything.
    if base._task_number_for_message(message_id) != int(task_number):
        return _not_found()

    email = (user.get("email") or "").strip().lower()
    base.set_message_feedback(
        message_id=message_id, task_number=task_number, rater=email,
        verdict=verdict, comment=comment, channel="web",
        now=int(time.time()),
    )
    rows = base.get_feedback_for_messages(
        [message_id], task_number=task_number).get(message_id, [])
    return JSONResponse({
        "ok": True,
        "feedback": [{**r, "mine": r.get("rater") == email} for r in rows],
    })


@router.get("/feedback")
def api_list_feedback(
    request: Request, limit: int = 200, task: int | None = None,
    since: int | None = None,
):
    """The feedback review feed (debugging): a super admin reads everyone's
    thumbs; anyone else reads only their own votes. This is also the feed
    the planned weekly feedback-reviewer will consume."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    base = request.app.state.store
    base = base._base if hasattr(base, "_base") else base
    email = (user.get("email") or "").strip().lower()
    try:
        from neo.core import workspace_guard
        is_admin = workspace_guard.requester_is_super_admin(email, base)
    except Exception:  # noqa: BLE001 — a lookup failure is not a yes
        is_admin = False
    rows = base.list_message_feedback(
        rater=None if is_admin else email,
        task_number=task, since=since, limit=limit,
    )
    return JSONResponse({"ok": True, "is_admin": is_admin, "feedback": rows})


@router.get("/emojis/recent")
def api_recent_emojis(request: Request):
    """The signed-in user's top-used reaction emoji, account-scoped (not
    per-browser) — what the picker's 'Frequently used' row shows first."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    base = request.app.state.store
    base = base._base if hasattr(base, "_base") else base
    email = (user.get("email") or "").strip().lower()
    try:
        top = base.top_emojis(email, limit=10)
    except Exception:  # noqa: BLE001
        top = []
    return JSONResponse({"emojis": top or _DEFAULT_QUICK_EMOJIS})


# ---- /status result cache + single-flight ----------------------
# The card polls /status every 5 s per open card, and every poll paid three
# sequential Graph calls (prod p50 5.8 s, worst 8 s). A result now lives for
# _STATUS_TTL_S per (requester scope, task, draft) and concurrent polls of the
# same draft share ONE Graph round (single-flight). Freshness:
#   - every route that edits/sends/schedules/deletes a draft invalidates it
#     (``@_invalidates_draft_status``), after it finishes, so the next poll
#     reflects the change;
#   - the key also carries a fingerprint of the stored draft row + pending
#     schedule, so a change made anywhere else (the agent re-emitting the
#     card, the scheduler firing a send) misses the cache at once;
#   - an entry is stamped with the time its computation STARTED, so a send
#     made outside Neo is never reported later than the TTL.
_STATUS_TTL_S = 4.0
_STATUS_WAIT_S = 30.0          # a follower's wait for the leader, then its own
_STATUS_SLOW_S = 1.0           # log per-call Graph timings above this total
_STATUS_CACHE_MAX = 2000
_STATUS_CACHE: dict[tuple, tuple] = {}     # (scope, task, draft) -> (at, fp, code, body)
_STATUS_INFLIGHT: dict[tuple, "_StatusFlight"] = {}  # (scope, task, draft, fp)
_STATUS_LOCK = threading.Lock()


class _StatusFlight:
    __slots__ = ("done", "result", "stale")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: tuple | None = None
        self.stale = False


def _draft_status_cache_clear() -> None:
    with _STATUS_LOCK:
        _STATUS_CACHE.clear()
        for f in _STATUS_INFLIGHT.values():
            f.stale = True
        _STATUS_INFLIGHT.clear()


def draft_status_invalidate(task_number, draft_id) -> None:
    """Forget every cached /status answer for this draft (all requesters), and
    keep any computation already in flight from storing its now-stale result.
    A poll that arrives after this starts a fresh Graph round."""
    td = (int(task_number), str(draft_id))
    with _STATUS_LOCK:
        for k in [k for k in _STATUS_CACHE if k[1:] == td]:
            del _STATUS_CACHE[k]
        for k in [k for k in _STATUS_INFLIGHT if k[1:3] == td]:
            _STATUS_INFLIGHT.pop(k).stale = True


def _invalidates_draft_status(fn):
    """Route decorator: invalidate the draft's /status cache before AND after
    the route runs (after is the one that matters: a poll that raced the edit
    may have cached the old answer), including when it raises."""
    import functools
    import inspect as _inspect

    def _td(args, kwargs):
        tn = kwargs.get("task_number", args[0] if args else None)
        did = kwargs.get("draft_id", args[1] if len(args) > 1 else None)
        return tn, did

    def _inv(args, kwargs):
        tn, did = _td(args, kwargs)
        if tn is None or did is None:
            return
        try:
            draft_status_invalidate(tn, did)
        except Exception:  # noqa: BLE001 — a cache, never a 500
            log.warning("draft-status: invalidate failed task=%s draft=%s", tn, did)

    if _inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def _async_route(*args, **kwargs):
            _inv(args, kwargs)
            try:
                return await fn(*args, **kwargs)
            finally:
                _inv(args, kwargs)
        _async_route._invalidates_draft_status = True
        return _async_route

    @functools.wraps(fn)
    def _sync_route(*args, **kwargs):
        _inv(args, kwargs)
        try:
            return fn(*args, **kwargs)
        finally:
            _inv(args, kwargs)
    _sync_route._invalidates_draft_status = True
    return _sync_route


# ---------------------------------------------------------------------------
# 5. POST /api/tasks/{task_number}/drafts/{draft_id}/send
# ---------------------------------------------------------------------------


def _card_audience_403(base, task_number: int, user: dict | None, *,
                       draft_id: str | None = None,
                       action_id: str | None = None):
    """403 when the card a tap names belongs to someone else.
    Thread access only says you may READ the conversation; acting on a card
    — Send, Schedule, Confirm, Dismiss, saving a secret — is for the person
    the card was made for. Unaudienced (legacy/shared) cards stay open."""
    import sqlite3 as _sq
    from .tasks import card_audience_refusal
    col, val = (("draft_id", draft_id) if draft_id else ("action_id", action_id))
    if not val:
        return None
    try:
        conn = _sq.connect(str(base.db_path), timeout=15)
        try:
            row = conn.execute(
                f"SELECT audience FROM vulcan_thread_messages "
                f"WHERE task_number = ? AND {col} = ? "
                f"ORDER BY id DESC LIMIT 1",
                (task_number, val),
            ).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — a fake store without a db path
        getter = getattr(base, "get_vulcan_draft", None)
        row = None
        if draft_id and callable(getter):
            r = getter(task_number, draft_id) or {}
            row = (r.get("audience"),)
    if not row:
        return None
    why = card_audience_refusal({"audience": row[0]},
                                (user or {}).get("email"))
    if why:
        return JSONResponse({"ok": False, "error": why}, status_code=403)
    return None


def _as_displayed(store, base, task: dict, draft_id: str, user, payload):
    """Hold a tap on Send or Schedule to the card the person was looking at.

    The body of the tap carries ``snapshot`` (the fields as the card displayed
    them, applied to the draft first) and ``shown`` (the whole card it
    displayed). A turn can rewrite the row at any moment, so everything else on
    the row must still equal ``shown``. A tab opened before ``shown`` existed
    sends none and is held to the card the service last showed this person.

    Returns ``(approval, None)`` or ``(None, response)``.
    """
    from neo.web.draft_voice import _REVOICED
    payload = payload if isinstance(payload, dict) else {}
    who = str((user.get("email") if isinstance(user, dict) else user) or "").strip().lower()
    shown = payload.get("shown") if isinstance(payload.get("shown"), dict) else None
    snapshot = payload.get("snapshot") if isinstance(payload.get("snapshot"), dict) else {}
    fields = {k: v for k, v in snapshot.items()
              if k in ("to", "cc", "bcc", "subject", "body", "body_html")}
    before = base.get_vulcan_draft(task["task_number"], draft_id)
    if shown is None and before and card_seen.unseen(who, task, before):
        out = {"ok": False, **card_seen.CHANGED}
        return None, JSONResponse(out, status_code=out.pop("status"))

    def changed(row: dict) -> bool:
        served = _project_message(row, viewer_email=who, store=store).get("draft_meta") or {}
        return (card_seen.differs(served, shown, fields)
                or card_seen.files_changed(task, _row_meta(row), shown, fields))

    if shown is not None and before and changed(before):
        # Before anything is saved: what a refused tap sent back is not kept.
        out = {"ok": False, **card_seen.CHANGED}
        return None, JSONResponse(out, status_code=out.pop("status"))
    if fields:
        sync = _update_task_draft(store=store, task=task, draft_id=draft_id,
                                  fields=fields, exact=shown is not None)
        if "error" in sync:
            status = sync.pop("status", 400)
            return None, JSONResponse(
                {"ok": False, "stage": "snapshot_sync", **sync}, status_code=status)
    task_number = task["task_number"]
    row = before if shown is None and not fields else base.get_vulcan_draft(task_number, draft_id)
    if not row:
        return None, JSONResponse({"ok": False, "error": "draft_not_found"}, status_code=404)
    if {"body", "body_html"} & set(fields) and who and \
            base.get_draft_materialization(task_number, draft_id, who):
        # Their own version of the text is what they just sent back.
        try:
            text = json.loads(row.get("draft_meta_json") or "{}").get("body") or ""
        except (ValueError, TypeError, AttributeError):
            text = ""
        if text:
            base.put_draft_materialization(
                task_number, draft_id, who, body=text, voice=_REVOICED,
                source_hash=base.draft_body_hash(text))
    if shown is not None and changed(row):      # rewritten in between
        out = {"ok": False, **card_seen.CHANGED}
        return None, JSONResponse(out, status_code=out.pop("status"))
    return card_seen.approval(task, row, who), None


@router.post("/tasks/{task_number}/drafts/{draft_id}/send")
@_invalidates_draft_status
async def api_draft_send(task_number: int, draft_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny

    # A self-modification approval card: its "Send" is the super admin's
    # approval — the same one as Settings → Approve & ship. Nothing below
    # (snapshot sync, mail senders) applies to it.
    _pre = base.get_vulcan_draft(task_number, draft_id)
    if _pre:
        try:
            _pm = json.loads(_pre.get("draft_meta_json") or "{}")
        except (ValueError, TypeError):
            _pm = {}
        if (_pm.get("type") or "").lower() == "selfmod":
            from . import selfmod as _sm
            return await _sm.approve_from_card(request, dict(task), draft_id, _pm)
        if (_pm.get("type") or "").lower() != "selfdrive":
            # Before the edit below is saved: who may not send changes nothing
            # in the owner's mailbox either, and what went out stays as it went.
            denied = _guest_may_not_send(base, request)
            if denied is not None:
                return denied
            if _pm.get("sent"):
                return JSONResponse({"ok": True})
            why = _shared_send_denial(
                (_pm.get("type") or "email").lower(),
                user.get("email") if isinstance(user, dict) else None)
            if why:
                return JSONResponse({"ok": False, "error": "not_allowed", "detail": why},
                                    status_code=403)

    # WYSIWYG SEND: the client may include a `snapshot` of
    # exactly what the card displayed (to/cc/bcc/subject/body). Apply it via
    # the normal update path BEFORE transmitting, so a send always transmits
    # what the user reviewed — never a version the brain patched underneath
    # them mid-turn (a recipient added seconds before the Send may be the right
    # outcome by the wrong mechanism — the send must be pinned to the reviewed
    # state).
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    snapshot = payload.get("snapshot") if isinstance(payload, dict) else None
    if isinstance(snapshot, dict) and snapshot:
        _was = _card_meta(base, task_number, draft_id)
        if _was.get("sent") and (_was.get("type") or "").lower() == "selfdrive":
            return JSONResponse({"ok": True})  # a second tap, nothing to store
        from neo.web import draft_gate
        if draft_gate.sending(task_number, draft_id):
            return JSONResponse({"ok": False, "error": "already_sending",
                                 "detail": "This card is being sent right now."},
                                status_code=409)
    # And whatever the browser cannot send back as an edit (the destination, who
    # it goes out as, an image) must still be what it displayed.
    approved, refused = await asyncio.to_thread(
        _as_displayed, store, base, dict(task), draft_id, user, payload)
    if refused is not None:
        return refused

    # A SELF-DRIVING suggestion. Its Send is INWARD: the drafted text is the
    # human's own next message, so it goes through the ordinary composer path
    # and starts a normal Neo turn — the same bytes, the same dispatch, the
    # same author as if they had typed it. Nothing leaves the building, so
    # draft_send (which is the outward-send pipeline) is deliberately not
    # involved. Read the draft AFTER the snapshot sync above so an edit made
    # on the card is what actually posts.
    if (_card_meta(base, task_number, draft_id).get("type") or "").lower() == "selfdrive":
        from neo.web import draft_gate
        with draft_gate.only_once(task_number, draft_id) as free:
            _sm_meta = _card_meta(base, task_number, draft_id)
            if not free or _sm_meta.get("sent"):
                return JSONResponse({"ok": True})  # idempotent double-tap
            # Only the text they said yes to: a turn can write the card until now.
            _row = base.get_vulcan_draft(task_number, draft_id)
            _by = str((user.get("email") if isinstance(user, dict) else user) or "").strip().lower()
            if not _row or card_seen.digest(dict(task), _row, _by) != json.loads(approved)["card"]:
                out = {"ok": False, **card_seen.CHANGED}
                return JSONResponse(out, status_code=out.pop("status"))
            _sm_meta = json.loads(_row.get("draft_meta_json") or "{}")
            text = (_sm_meta.get("body") or "").strip()
            if not text:
                return JSONResponse({"ok": False, "error": "empty_body"},
                                    status_code=400)
            from .tasks import _run_composer_message  # noqa: WPS433 (circular)
            ids = await asyncio.to_thread(
                _run_composer_message,
                app=request.app, store=store, task=dict(task), body=text,
                author=(user.get("email") or "").strip().lower() or None,
            )
            try:
                _sm_meta["sent"] = True
                _sm_meta["sent_at"] = int(time.time())
                base.update_vulcan_draft(
                    task_number, draft_id,
                    draft_meta_json=json.dumps(_sm_meta),
                )
            except Exception:  # noqa: BLE001 — the message already posted
                log.warning("self-driving: mark-sent failed task=%s draft=%s",
                            task_number, draft_id)
            return JSONResponse({
                "ok": True,
                "message_id": ids.get("user_message_id"),
                "last_id": ids.get("echo_message_id") or ids.get("user_message_id") or 0,
            })

    # Worker thread, NOT the event loop: the send pipeline is synchronous —
    # and the social_delete path drives SYNC Playwright, which refuses to run
    # inside a live asyncio loop ("use the Async API instead", every DELETE
    # POST card). A thread also stops long sends from freezing
    # every concurrent poll.
    # A card's Send TRANSMITS — mail, a Slack DM, a live social post. A guest
    # takes part in the thread; they do not speak outward for the org.
    # Blocked before the executor so nothing is sent.
    denied = _guest_may_not_send(base, request)
    if denied is not None:
        return denied

    import asyncio as _asyncio
    # WHO TAPPED SEND is who it goes out as — never the thread's owner.
    _clicker = (user.get("email") or "").strip().lower() if isinstance(user, dict) else None
    outcome = await _asyncio.get_running_loop().run_in_executor(
        None, lambda: planned_not_sent(store, task_number, draft_id, _send_task_draft(
            store=store, task=task, draft_id=draft_id,
            sender_email=_clicker, approved=approved))
    )
    if "error" in outcome:
        status = outcome.pop("status", 400)
        # draft_not_found stays a 404; everything else (send_failed,
        # send_path_unavailable) carries its own status from the helper.
        return JSONResponse({"ok": False, **outcome}, status_code=status)
    return JSONResponse(outcome)


def _queued_post_denial(request, user, meta: dict) -> JSONResponse | None:
    """A post queued outside was put there by somebody who may publish on the
    organization's account; only such a person takes it back, never a turn."""
    if not meta.get("buffer_scheduled"):
        return None
    why = ("Taking back a scheduled post is a person's own press on the card."
           if card_seen.is_turn(request) else
           _shared_send_denial("buffer", user.get("email") if isinstance(user, dict) else None))
    return JSONResponse({"ok": False, "error": "not_allowed", "detail": why},
                        status_code=403) if why else None


@router.post("/tasks/{task_number}/drafts/{draft_id}/schedule")
@_invalidates_draft_status
async def api_draft_schedule(task_number: int, draft_id: str, request: Request):
    """Defer a draft's send to a future time. Body: {send_at} (epoch seconds).
    The background poller fires it via the same send path once due."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = (_card_audience_403(base, task_number, user, draft_id=draft_id)
             or _guest_may_not_send(base, request))
    if _deny is not None:
        return _deny
    draft = base.get_vulcan_draft(task_number, draft_id)
    if not draft:
        return JSONResponse({"error": "draft_not_found"}, status_code=404)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    try:
        send_at = int(payload.get("send_at"))
    except (TypeError, ValueError):
        return JSONResponse({"error": "send_at required (epoch seconds)"}, status_code=400)
    if send_at <= int(time.time()) + 30:
        return JSONResponse({"error": "send_at must be in the future"}, status_code=400)

    def card() -> tuple[dict, str]:
        try:
            meta = json.loads((base.get_vulcan_draft(task_number, draft_id) or {})
                              .get("draft_meta_json") or "{}")
        except (ValueError, TypeError):
            meta = {}
        return meta, (meta.get("type") or "email").lower()

    # Before what the tap sent back is saved.
    why = _shared_send_denial(
        card()[1], user.get("email") if isinstance(user, dict) else None)
    if why:
        return JSONResponse({"ok": False, "error": "not_allowed", "detail": why},
                            status_code=403)
    approved, refused = await asyncio.to_thread(
        _as_displayed, store, base, dict(task), draft_id, user, payload)
    if refused is not None:
        return refused

    # Buffer social posts schedule DIFFERENTLY from email/teams: rather than
    # parking the send in Neo's own poller (invisible in Buffer until it
    # fires), create the post in Buffer NOW as a customScheduled post with the
    # future dueAt — so it lands in Buffer's queue immediately and can be
    # confirmed there ahead of time, and Buffer (not Neo) fires it at the time.
    from neo.web import draft_gate
    draft = base.get_vulcan_draft(task_number, draft_id) or draft
    meta, dtype = card()
    if draft_gate.gone_out(task_number, draft_id, meta, draft.get("id")):
        return JSONResponse({"ok": False, "error": "already_sent",
                             "detail": "This card went out already."}, status_code=409)
    # Again: what the tap sent back may have changed what kind of card it is.
    why = _shared_send_denial(
        dtype, user.get("email") if isinstance(user, dict) else None)
    if why:
        return JSONResponse({"ok": False, "error": "not_allowed", "detail": why},
                            status_code=403)
    if dtype == "buffer":
        # Before anything is taken off Buffer: may this person send it at all?
        no = draft_gate.refusal(base, draft, (user.get("email") or "").strip().lower())
        if no is not None:
            status = no.pop("status", 403)
            return JSONResponse({"ok": False, **no}, status_code=status)
        # Another time for a card planned before: the send path takes the old
        # posts off Buffer first, and plans nothing new when it cannot.
        iso = datetime.datetime.fromtimestamp(
            send_at, tz=datetime.timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        outcome = await asyncio.to_thread(
            _send_task_draft,
            store=base, task=task, draft_id=draft_id, scheduled_at=iso,
            sender_email=(user.get("email") if isinstance(user, dict) else None),
            approved=approved,
        )
        if "error" in outcome:
            status = outcome.pop("status", 502)
            return JSONResponse({"ok": False, **outcome}, status_code=status)
        return JSONResponse({"ok": True, "scheduled_at": send_at,
                             "buffer_post_ids": outcome.get("buffer_post_ids", [])})

    base.schedule_draft_send(
        task_number, draft_id, send_at,
        created_by=str((user.get("email") if isinstance(user, dict) else user) or ""),
        approved=approved,
    )
    return JSONResponse({"ok": True, "scheduled_at": send_at})


# --- Reminders ------------------------------------------------------------
# One-off and repeating "tell me this, then". Always scoped
# to the SIGNED-IN user: you may only create, see and cancel your own. Times
# are naive local wall clock plus a zone, never an offset — see
# neo/core/reminders.py for why that distinction is load-bearing.
def _reminders_engine():
    import sys as _sys
    from neo.core import reminders as _rem  # type: ignore
    return _rem


@router.get("/reminders")
def api_reminders_list(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    rem = _reminders_engine()
    email = (user.get("email") or "").strip().lower()
    return JSONResponse({
        "reminders": rem.upcoming(base, email),
        "timezone": rem.resolve_tz(base, email),
    })


def _turn_reminder_refused(base, user: dict, email: str, target) -> str:
    """A reminder posts into its thread later, so a turn may not aim one at a
    thread that other people read (the post itself is held for a yes)."""
    if user.get("_turn_token") is None and not user.get("_job_cred"):
        return ""
    from ..turn_routes import reminder_refused
    return reminder_refused(base, email, int(user.get("_turn_token") or 0), target)


@router.post("/reminders")
async def api_reminders_create(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    rem = _reminders_engine()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}

    task_number = payload.get("task_number")
    if task_number:
        # Never let a reminder post into a thread the requester can't see.
        task = base.get_task(int(task_number))
        if not task or not _can_access(task, request):
            return _not_found()

    email = (user.get("email") or "").strip().lower()
    why = _turn_reminder_refused(base, user, email, task_number)
    if why:
        return JSONResponse({"error": "refused", "detail": why}, status_code=403)
    try:
        out = rem.schedule(
            base, user_email=email, text=payload.get("text") or "",
            when_local=payload.get("when_local"),
            at_epoch=payload.get("at_epoch"),
            tz=payload.get("tz"), repeat=payload.get("repeat"),
            task_number=int(task_number) if task_number else None,
            created_by=email,
        )
    except rem.ReminderError as e:
        # The message names what was wrong with the request (past time,
        # unknown zone, bad rule) — surface it rather than a bare 400.
        return JSONResponse({"error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "reminder": out})


@router.patch("/reminders/{reminder_id}")
async def api_reminders_update(reminder_id: int, request: Request):
    """Edit a reminder in place — the Scheduled tab's flick-to-edit. Accepts
    any subset of {text, when_local, tz, repeat, paused}; ownership is
    enforced inside the engine so a guessed id 404s rather than editing
    someone else's schedule."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    rem = _reminders_engine()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    email = (user.get("email") or "").strip().lower()
    row = base.get_reminder(int(reminder_id))
    if row and row.get("user_email") == email:
        why = _turn_reminder_refused(base, user, email, row.get("task_number"))
        if why:
            return JSONResponse({"error": "refused", "detail": why}, status_code=403)
    try:
        out = rem.update(
            base, int(reminder_id), user_email=email,
            text=payload.get("text"),
            when_local=payload.get("when_local"),
            tz=payload.get("tz"),
            # "repeat" absent = leave the rule alone; present-and-null = once.
            repeat=payload["repeat"] if "repeat" in payload else rem.UNSET,
            paused=payload.get("paused"),
        )
    except rem.ReminderError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if out is None:
        return _not_found()
    return JSONResponse({"ok": True, "reminder": out})


@router.delete("/reminders/{reminder_id}")
def api_reminders_cancel(reminder_id: int, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    email = (user.get("email") or "").strip().lower()
    # Ownership is enforced in the UPDATE itself, so a guessed id is a 404
    # rather than someone else's cancelled reminder.
    if not base.cancel_reminder(int(reminder_id), user_email=email):
        return _not_found()
    return JSONResponse({"ok": True})


@router.delete("/tasks/{task_number}/drafts/{draft_id}/schedule")
@_invalidates_draft_status
def api_draft_unschedule(task_number: int, draft_id: str, request: Request):
    """Cancel a scheduled send (the draft stays; it just won't auto-fire)."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny
    denied = (_guest_may_not_send(base, request)
              or _queued_post_denial(request, user, _card_meta(base, task_number, draft_id)))
    if denied is not None:
        return denied
    base.cancel_scheduled_draft_send(task_number, draft_id)
    # Buffer posts live in Buffer's queue (not Neo's) — cancelling means
    # deleting them from Buffer so they don't publish. One that Buffer keeps
    # will go out: say so.
    from .tasks import _unplan_task_draft
    outcome = _unplan_task_draft(store=base, task_number=task_number, draft_id=draft_id,
                                 who=user.get("email"))
    if "error" in outcome:
        status = outcome.pop("status", 502)
        return JSONResponse({"ok": False, **outcome}, status_code=status)
    left = _row_meta(base.get_vulcan_draft(task_number, draft_id)).get("buffer_unknown") or {}
    if left.get("due"):     # Buffer never answered: nothing here can take that one back
        return JSONResponse({"ok": False, "error": "outcome_unknown", "detail": BUFFER_UNKNOWN},
                            status_code=409)
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------------------
# Polled Graph routes answer from memory while Microsoft is degraded.
# The breaker itself lives in neo.domain.provider_breaker and
# the Graph clients' poll mode (GraphClient.for_polling); this is the route
# side: the key, the per-card memo of the last good payload, and the shape
# of a degraded answer — 200, ``degraded: "microsoft"``, the store's facts.
#
# Why: during the Exchange Online outage every open draft card
# polled /status, /thread and /attachments every 5 s, each made several
# blocking Graph calls behind a 60 s socket timeout, and Graph answered
# 502/503/504 after 3-30 s. One poll took 20-80 s; the cards stacked them;
# on HTTP/1.1 those hung polls were every connection Safari had, and the
# message box reported "Send timed out" for a server answering in 20 ms.
# ---------------------------------------------------------------------------

GRAPH_PROVIDER = "microsoft"
_POLL_LAST: dict[tuple[str, int, str], dict] = {}
_POLL_LAST_MAX = 4000


def _graph_breaker_key(request: Request) -> str:
    """The breaker scope for this request: the owner scope, so one tenant's
    outage never blanks another's view."""
    try:
        return (_scope(request) or "primary").strip().lower() or "primary"
    except Exception:  # noqa: BLE001 — a key, never a 500
        return "primary"


def _graph_breaker_open(key: str) -> bool:
    return _provider_breaker.is_open(GRAPH_PROVIDER, key)


def _graph_breaker_reset() -> None:
    """Tests: close every Microsoft breaker and forget the memo."""
    _provider_breaker.reset(GRAPH_PROVIDER)
    _POLL_LAST.clear()
    _draft_status_cache_clear()
    with _THREAD_CACHE_LOCK:
        _THREAD_CACHE.clear()
    _trail_disk_clear()


def _poll_graph(request: Request, key: str, *, scoped: bool = False):
    """The Graph client a POLLED route uses, in poll mode: 8 s per call and
    the (microsoft, scope) breaker — open breaker means no network call,
    just GraphDegraded. ``scoped`` picks the requester's own mailbox
    (``_scoped_graph_client``); None when they have no connection."""
    if scoped:
        inner = _scoped_graph_client(request)
    else:
        import sys as _sys
        from neo.domain.ms_graph import GraphClient  # type: ignore
        inner = GraphClient()
    if inner is None:
        return None
    return inner.for_polling(key)


def _poll_remember(route: str, task_number: int, draft_id: str, resp: dict) -> None:
    if len(_POLL_LAST) >= _POLL_LAST_MAX:
        _POLL_LAST.clear()
    _POLL_LAST[(route, int(task_number), str(draft_id))] = dict(resp)


def _poll_last(route: str, task_number: int, draft_id: str) -> dict | None:
    row = _POLL_LAST.get((route, int(task_number), str(draft_id)))
    return dict(row) if row else None


def _degraded(payload: dict) -> JSONResponse:
    payload = dict(payload)
    payload["degraded"] = GRAPH_PROVIDER
    return JSONResponse(payload)


def _draft_status_fingerprint(draft: dict, scheduled_at) -> str:
    h = hashlib.sha1()
    for part in (draft.get("draft_meta_json") or "", draft.get("body") or "",
                 str(scheduled_at), str(draft.get("updated_at") or "")):
        h.update(str(part).encode("utf-8", "replace"))
        h.update(b"\0")
    return h.hexdigest()


def _status_response(code: int, body: bytes) -> Response:
    return Response(content=body, status_code=code, media_type="application/json")


def _draft_status_cached(scope: str, task_number: int, draft_id: str, fp: str,
                         compute) -> Response:
    """Serve a fresh cached answer, join a computation already in flight for
    the same (scope, draft, fingerprint), or lead one."""
    key = (str(scope), int(task_number), str(draft_id))
    fkey = key + (fp,)
    with _STATUS_LOCK:
        hit = _STATUS_CACHE.get(key)
        if hit and hit[1] == fp and time.monotonic() - hit[0] < _STATUS_TTL_S:
            return _status_response(hit[2], hit[3])
        flight = _STATUS_INFLIGHT.get(fkey)
        leader = flight is None
        if leader:
            flight = _StatusFlight()
            _STATUS_INFLIGHT[fkey] = flight
    if not leader:
        if flight.done.wait(_STATUS_WAIT_S) and flight.result is not None:
            return _status_response(*flight.result)
        return compute()  # the leader failed or hung: answer for ourselves
    started = time.monotonic()
    try:
        resp = compute()
        code = int(getattr(resp, "status_code", 200))
        body = bytes(getattr(resp, "body", b"") or b"")
        flight.result = (code, body)
        with _STATUS_LOCK:
            # A degraded answer is "could not look": never let it outlive the
            # breaker's own memo.
            if not flight.stale and code == 200 and b'"degraded"' not in body:
                if len(_STATUS_CACHE) >= _STATUS_CACHE_MAX:
                    _STATUS_CACHE.clear()
                _STATUS_CACHE[key] = (started, fp, code, body)
        return resp
    finally:
        with _STATUS_LOCK:
            if _STATUS_INFLIGHT.get(fkey) is flight:
                del _STATUS_INFLIGHT[fkey]
        flight.done.set()


def _timed(_t: list, name: str, fn, *args, **kwargs):
    """Run one Graph call and record (name, seconds) for the slow-poll log."""
    s = time.monotonic()
    try:
        return fn(*args, **kwargs)
    finally:
        _t.append((name, time.monotonic() - s))


class _TimedGraph:
    """Times the sent-items scan's calls (list_mail -> list_sent, get_mail ->
    get_sent) into the poll's timing list; everything else passes through."""
    _NAMES = {"list_mail": "list_sent", "get_mail": "get_sent"}

    def __init__(self, g, t: list) -> None:
        self._g, self._t = g, t

    @classmethod
    def wrap(cls, g, t: list):
        return g if isinstance(g, cls) else cls(g, t)

    def __getattr__(self, name):
        attr = getattr(self._g, name)
        label = self._NAMES.get(name)
        if label is None or not callable(attr):
            return attr
        return lambda *a, **kw: _timed(self._t, label, attr, *a, **kw)


def _draft_status_fetch(g, pid: str) -> dict:
    """The draft message AND its attachment metadata in one call when the
    client supports it; a plain get_mail (no ``attachments`` key) otherwise."""
    fn = getattr(g, "get_mail_with_attachments", None)
    if callable(fn):
        return fn(pid)
    return g.get_mail(pid)


def _same_mailbox(a, b) -> bool:
    """Do two Graph clients read the same mailbox (same token file, same API
    base)? The unscoped client and the requester's scoped one are the SAME
    mailbox for the primary user, so the draft read once serves both."""
    if a is None or b is None:
        return False
    if a is b:
        return True
    try:
        pa, pb = getattr(a, "token_path", None), getattr(b, "token_path", None)
        if pa is None or pb is None:
            return False
        if getattr(a, "graph_base", None) != getattr(b, "graph_base", None):
            return False
        return os.path.realpath(str(pa)) == os.path.realpath(str(pb))
    except Exception:  # noqa: BLE001
        return False


def _draft_status_degraded(task_number: int, draft_id: str, meta: dict,
                           scheduled_at) -> dict:
    """What /status answers while the breaker is open: the last payload this
    process computed for the card, or the store's own facts."""
    last = _poll_last("status", task_number, draft_id) or {}
    if "sent" not in last:
        last["sent"] = bool(meta.get("sent"))
    last["scheduled_at"] = None if last["sent"] else scheduled_at
    last["degraded"] = GRAPH_PROVIDER
    return last


@router.get("/tasks/{task_number}/drafts/{draft_id}/status")
def api_draft_status(task_number: int, draft_id: str, request: Request):
    # SYNC ON PURPOSE: this poller does blocking Graph I/O. As an
    # async handler it froze the whole event loop for every Outlook roundtrip
    # — images took 90s to serve while cards polled. Plain `def` makes FastAPI
    # run it in the threadpool. Same for the other Graph-touching GETs.
    """Has this email draft been SENT — including from an external client
    (Superhuman/Outlook)? The card polls this ~5s so its state tracks reality:
    if the backing Outlook draft has left the Drafts folder (isDraft False, or
    a matching message now sits in Sent), the send happened elsewhere → we
    persist meta.sent and report it so the card flips to Sent."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny
    draft = base.get_vulcan_draft(task_number, draft_id)
    if not draft:
        return JSONResponse({"sent": False})
    # A pending scheduled send (if any) so the card can show "Scheduled for …".
    sched = base.get_scheduled_draft_send(task_number, draft_id)
    scheduled_at = sched["send_at"] if sched and sched.get("status") == "pending" else None
    try:
        meta = json.loads(draft.get("draft_meta_json") or "{}")
    except (ValueError, TypeError):
        meta = {}
    if (meta.get("type") or "").lower() == "selfmod":
        from . import selfmod as _sm
        _viewer = (user.get("email") if isinstance(user, dict) else user) or None
        return JSONResponse(_sm.card_status_payload(meta, str(_viewer or "").lower() or None))
    # Buffer posts queued directly into Buffer's queue (customScheduled) carry
    # their fire time in meta, not in Neo's scheduled_draft_sends table.
    if scheduled_at is None and meta.get("buffer_scheduled"):
        from neo.web import draft_gate
        due = draft_gate.when(meta.get("buffer_due_at"))    # Buffer's own answer first
        if due is None:
            due = draft_gate.when(meta.get("scheduled_at"))
        if due is not None:
            return JSONResponse({"sent": False, "scheduled_at": due})
    # Everything below talks to Graph. While the breaker is open, answer from
    # memory instead — in 20 ms, not 80 s (see _BreakerGraph above).
    _bkey = _graph_breaker_key(request)
    if _graph_breaker_open(_bkey):
        return JSONResponse(_draft_status_degraded(task_number, draft_id, meta, scheduled_at))
    resp = _draft_status_cached(
        _bkey, task_number, draft_id,
        _draft_status_fingerprint(draft, scheduled_at),
        lambda: _draft_status_graph(task_number, draft_id, request, base, task,
                                    draft, meta, scheduled_at, _bkey))
    _files_shown(request, user, task_number, draft_id, resp, draft)
    return resp


def _files_shown(request, user, task_number, draft_id, resp, draft=None) -> None:
    """Remember the files, and the draft's text, that this answer puts in front of a person."""
    try:
        got = json.loads(resp.body)
    except (ValueError, AttributeError):
        return
    if isinstance(got, dict) and "degraded" not in got and not got.get("errors"):
        card_seen.remember(request, user, task_number, draft_id, got.get("attachments"))
        if draft is not None:       # the answers about files alone carry no text
            card_seen.covered(request, user, task_number, draft, got.get("draft"), _html_to_text)


def _draft_status_graph(task_number, draft_id, request, base, task, draft,
                        meta, scheduled_at, _bkey):
    """The Graph-backed part of /status (cached + single-flight above). Logs
    each Graph call's duration when the whole thing took over _STATUS_SLOW_S,
    so the next slow poll names the slow call."""
    _t: list = []
    t0 = time.monotonic()
    try:
        return _draft_status_graph_inner(task_number, draft_id, request, base,
                                         task, draft, meta, scheduled_at,
                                         _bkey, _t)
    finally:
        total = time.monotonic() - t0
        if total > _STATUS_SLOW_S:
            log.info("draft-status slow: task=%s draft=%s total=%.2fs graph=[%s]",
                     task_number, draft_id, total,
                     ", ".join(f"{n}={d:.2f}s" for n, d in _t) or "none")


def _draft_status_graph_inner(task_number, draft_id, request, base, task,
                              draft, meta, scheduled_at, _bkey, _t):
    if meta.get("sent"):
        # SENT/RECEIVED cards surface the real message's attachments — a sent
        # mail that says "attached here" rendered with no chips.
        # The send path doesn't know the SENT copy's id (the
        # draft id is consumed), so resolve it once from the conversation
        # (newest message from the owner) and PERSIST it for future polls,
        # the reply button, and the lens system.
        out = {"sent": True, "scheduled_at": None}
        aid = str(meta.get("native_message_id") or meta.get("message_id") or "").strip()
        gg = None
        try:
            gg = _poll_graph(request, _bkey, scoped=True)
            if gg is not None and not aid and meta.get("conversation_key"):
                me = (task.get("owner_email") or _neo_oc().primary_user_email()).lower()
                msgs = [m for m in _timed(_t, "list_conversation",
                                          gg.list_conversation,
                                          meta["conversation_key"])
                        if not m.get("isDraft")]
                for m in reversed(msgs):
                    frm = ((m.get("from") or {}).get("emailAddress") or {}).get("address", "")
                    if frm.lower() == me:
                        aid = m.get("id") or ""
                        break
                if aid:
                    meta["native_message_id"] = aid
                    base.update_vulcan_draft(task_number, draft_id,
                                             draft_meta_json=json.dumps(meta))
            if gg is not None and aid and not aid.startswith(_SYNTHETIC_DRAFT_PREFIXES):
                out["attachments"] = _timed(_t, "list_attachments",
                                            _visible_atts, gg, aid)
        except Exception:  # noqa: BLE001 — chips are garnish, never a 500
            pass
        # Cards sent before sent cards kept their rich body show tables and
        # numbered lists flattened. Read the real sent message ONCE and pin its
        # HTML (email_html.backfill_from_sent refuses a different message).
        try:
            from neo.domain import email_html as _eh
            _via_s = str(meta.get("send_via") or "").strip().lower()
            if (gg is not None and aid and not _via_s.startswith("google")
                    and not aid.startswith(_SYNTHETIC_DRAFT_PREFIXES)
                    and not meta.get("sent_rich_checked")
                    and not _eh.rich_html(meta)
                    and not _graph_breaker_open(_bkey)):
                _sm = _timed(_t, "get_mail", gg.get_mail, aid)
                if _eh.backfill_from_sent(meta, _sm or {}, _html_to_text):
                    base.update_vulcan_draft(task_number, draft_id,
                                             draft_meta_json=json.dumps(meta))
            _rh = _eh.rich_html(meta)
            if _rh:
                out["draft"] = {"subject": meta.get("subject") or "",
                                "to": meta.get("to") or [], "cc": meta.get("cc") or [],
                                "body": meta.get("body") or "", "body_html": _rh}
        except Exception:  # noqa: BLE001 — display garnish, never a 500
            pass
        if _graph_breaker_open(_bkey):
            return _degraded(out)
        _poll_remember("status", task_number, draft_id, out)
        return JSONResponse(out)

    pid = str(meta.get("draft_id") or "").strip()
    sent = False
    # The real sent message, when we manage to find it. Initialised HERE and
    # not inside a branch: the Gmail leg and the synthetic-slug leg both skip
    # the Outlook block below, and the sent-body code further down must not
    # NameError on them.
    _sent_msg = None
    # The draft as call 1 read it (body + attachment metadata), reused by the
    # live mirror below instead of reading the same message twice more.
    _first_msg = None
    g = None
    draft_missing = False
    _via = str(meta.get("send_via") or "").strip().lower()
    # Only a REAL provider draft id can be checked (synthetic slugs have no
    # provider draft — they're composed at send time).
    _gmail_mirror = None
    if pid and _via.startswith("google") and not pid.startswith(_SYNTHETIC_DRAFT_PREFIXES):
        # Gmail-backed card: the draft lives in the connected Google account,
        # not Outlook. Sending (from Neo or the Gmail app) CONSUMES the draft
        # id, so a vanished draft means it was sent. While it is still open,
        # the SAME fetch feeds the live mirror below — the card reflects
        # body/recipient edits and ATTACHMENTS from the Gmail app, exactly as
        # the Outlook branch has always done (this used to be skipped with
        # "the card is authoritative", which is why Gmail cards never showed
        # attachments and never picked up Gmail-side edits).
        try:
            import sys as _sys
            from neo.domain import draft_send as _ds  # type: ignore
            svc = _ds._gmail_client(
                {"_sender_email": (task.get("owner_email") or "")}, _via)
            _gmail_mirror = _timed(_t, "gmail_draft", _ds._gmail_fetch_draft, svc, pid)
        except Exception as e:  # noqa: BLE001
            es = str(e)
            if "404" in es or "not found" in es.lower():
                sent = True
    elif pid and not pid.startswith(("emailreply-", "cal-", "draft-", "web-", "slack-", "teams-", "triage-src-")):
        import re as _re
        import sys as _sys

        def _norm_subj(s: str) -> str:
            s = (s or "").strip().lower()
            while True:
                s2 = _re.sub(r"^(re|fwd|fw)\s*:\s*", "", s)
                if s2 == s:
                    return s.strip()
                s = s2

        g = None
        try:
            g = _poll_graph(request, _bkey)
            m = _timed(_t, "get_mail", _draft_status_fetch, g, pid)
            _first_msg = m
            # Draft still in Drafts and unsent → not sent. isDraft False → sent.
            if m is not None and not m.get("isDraft", True):
                sent = True
                _sent_msg = m
        except Exception:  # noqa: BLE001
            # 404: the draft id is GONE. Two very different causes:
            #   (a) it was CONSUMED by a send from a client (Superhuman/Outlook),
            #       which moves it to Sent under a NEW id; or
            #   (b) it was DELETED, or the client sent a DIFFERENT message.
            # Subject alone CANNOT tell these apart, and treating a subject hit
            # as proof of send is a lie the card then persists forever: the user's
            # own reply from another client carries the identical
            # "RE: <subject>", so a card
            # whose body never left the draft folder displayed SENT. Superhuman
            # composes its OWN message at send time (internetMessageId
            # @we.are.superhuman.com, createdDateTime == sentDateTime), so the
            # card's Outlook draft is not what went out.
            # So: subject is only a PREFILTER. Confirm with the card's own body.
            draft_missing = True
            try:
                if g is None:
                    g = _poll_graph(request, _bkey)
                if _graph_breaker_open(_bkey):
                    # The id did not 404 — Graph failed. A dead service is
                    # not a consumed draft, and the Sent scan below would be
                    # another four hung calls.
                    raise RuntimeError("graph degraded")
                want = _norm_subj(meta.get("subject") or "")
                # SUBJECT IS ONLY A PREFILTER. Every reply on a
                # thread carries the same "RE: <subject>", so matching on it
                # alone attributed one real send to every same-subject draft
                # whose provider id had vanished — and ids vanish routinely,
                # because Superhuman composes its OWN message at send time
                # and leaves the card's Outlook draft behind.
                #
                # The body is what identifies the message, with the quoted
                # trail cut first (the trail is shared by the whole thread, so
                # leaving it in inflates every comparison). Fuzzy, not equal:
                # editing in Superhuman before sending is still this message.
                # On the real rows the lying card scores 0.23 and a genuine
                # send 1.00.
                #
                # Then three cheap corroborations, because a body can still
                # coincide: recipients must match, a message sent before the
                # draft existed cannot be it, and one send may back only ONE
                # card (storage.claimed_sent_message_ids) — the pair of rows
                # 13122/13134 on an earlier task both pointed at the same send.
                fp = _body_fingerprint(draft.get("body") or meta.get("body") or "")
                claimed = set()
                try:
                    claimed = base.claimed_sent_message_ids(task_number)
                except Exception:  # noqa: BLE001
                    pass
                _drow = base.get_vulcan_draft(task_number, draft_id) or {}
                _born = int(_drow.get("created_at") or 0)

                def _addr_set(msg, key):
                    return {
                        str(((r or {}).get("emailAddress") or {})
                            .get("address") or "").strip().lower()
                        for r in (msg.get(key) or [])
                    } - {""}

                want_to = {str(a).strip().lower()
                           for a in (meta.get("to") or [])} - {""}
                # A SUPERSEDED card never claims a send: its provider draft
                # is gone because a revision REPLACED it, not because it went
                # out, and its body is a near-copy of the card that did send,
                # so the overlap check cannot tell the two apart (one
                # email, two cards, both reading Sent).
                # The deterministic check above still stands: if this very
                # draft actually left the Drafts folder, it is sent.
                if want and fp and not meta.get("superseded_by"):
                    g = _TimedGraph.wrap(g, _t)   # times list_mail / get_mail
                    for s in g.list_mail(folder="sentitems", top=20):
                        if _norm_subj(s.get("subject") or "") != want:
                            continue
                        if str(s.get("id") or "") in claimed:
                            continue          # another card owns this send
                        if want_to and _addr_set(s, "toRecipients") != want_to:
                            continue
                        if _born and str(s.get("sentDateTime") or ""):
                            try:
                                # module-level `import datetime`; the `_dt`
                                # alias exists only inside another function,
                                # and a NameError here would be swallowed by
                                # the outer handler as "not sent".
                                _sd = datetime.datetime.fromisoformat(
                                    str(s["sentDateTime"]).replace("Z", "+00:00"))
                                if _sd.timestamp() + 120 < _born:
                                    continue  # sent BEFORE this draft existed
                            except (ValueError, TypeError):
                                pass
                        cand = s.get("body") or {}
                        if not (cand.get("content") or ""):
                            try:
                                cand = (g.get_mail(s.get("id") or "")
                                        or {}).get("body") or {}
                            except Exception:  # noqa: BLE001
                                cand = {}
                        if _body_overlap(fp, cand.get("content") or "") >= 0.6:
                            sent = True
                            # KEEP the match, don't just count it: this scan
                            # already located the real message and discarded
                            # it, so a sent card kept rendering its composed
                            # draft instead of what went out.
                            _sent_msg = dict(s)
                            if cand.get("content"):
                                _sent_msg["body"] = cand
                            break
            except Exception:  # noqa: BLE001
                sent = False
    if sent:
        # WHAT WENT OUT, not what was composed: a sent card must show the
        # email that was sent, never an earlier draft.
        #
        # The live-sync below mirrors the real Outlook draft onto the card,
        # which is why the card was RIGHT until the moment of sending: that
        # mirror is `if not sent`, and afterwards the card fell back to the
        # body captured when Neo composed it. Any edit made in Outlook or
        # Superhuman — or a send made from there — then showed as an earlier
        # draft, labelled sent.
        #
        # Done once and persisted: the sent message is immutable, so there is
        # no reason to re-read it on every poll, and persisting means the card
        # is also correct in the Slack/thread renderings that never call this.
        if _sent_msg is not None and not meta.get("body_source"):
            try:
                full = _sent_msg
                # list_mail returns bodyPreview, not body — fetch the whole
                # message when the scan is what found it. `g` can legitimately
                # be None here (the Gmail leg never builds one), so ask for it
                # rather than assuming.
                if not ((_sent_msg.get("body") or {}).get("content")):
                    if g is None:
                        g = _poll_graph(request, _bkey)
                    g = _TimedGraph.wrap(g, _t)
                    full = g.get_mail(_sent_msg.get("id")) or _sent_msg

                def _sent_addrs(key):
                    return [
                        a for a in (
                            ((r or {}).get("emailAddress") or {}).get("address")
                            for r in (full.get(key) or [])
                        ) if a
                    ]

                _b = full.get("body") or {}
                _content = _b.get("content") or ""
                _text = (_html_to_text(_content)
                         if str(_b.get("contentType") or "").lower() == "html"
                         or "<" in _content else _content)
                if _text.strip():
                    if _text.strip() != (meta.get("body") or "").strip():
                        meta["body_at_compose"] = meta.get("body")
                        meta["edited_outside_echo"] = True
                    meta["body"] = _text
                    # Keep the rich (table) rendering of what went out.
                    try:
                        from neo.domain import email_html as _eh
                        _eh.repin_to_sent(
                            meta,
                            _content if str(_b.get("contentType") or "").lower() == "html" else "",
                            _text)
                    except Exception:  # noqa: BLE001
                        meta.pop("body_html", None)
                        meta.pop("body_html_basis", None)
                    meta["body_source"] = "outlook_sent_items"
                    for _k, _v in (("subject", full.get("subject")),
                                   ("to", _sent_addrs("toRecipients")),
                                   ("cc", _sent_addrs("ccRecipients"))):
                        if _v:
                            meta[_k] = _v
                    if full.get("id"):
                        meta["sent_message_id"] = full["id"]
            except Exception:  # noqa: BLE001 — display truth is best-effort
                log.info("sent-body: could not read the sent message for "
                         "task=%s draft=%s", task_number, draft_id)
        try:
            meta["sent"] = True
            meta.setdefault("sent_at", int(time.time()))
            base.update_vulcan_draft(task_number, draft_id, draft_meta_json=json.dumps(meta))
        except Exception:  # noqa: BLE001
            pass
    resp = {"sent": sent, "scheduled_at": None if sent else scheduled_at}
    if sent and meta.get("body_source"):
        # Hand the corrected copy back on THIS response, so the open card
        # fixes itself without a reload.
        resp["draft"] = {"subject": meta.get("subject") or "",
                         "to": meta.get("to") or [], "cc": meta.get("cc") or [],
                         "body": meta.get("body") or ""}
        try:
            from neo.domain import email_html as _eh
            _rh = _eh.rich_html(meta)
            if _rh:
                resp["draft"]["body_html"] = _rh
        except Exception:  # noqa: BLE001
            pass
        resp["edited_outside_echo"] = bool(meta.get("edited_outside_echo"))
    # Tell the truth about the third state: the provider draft is gone but we
    # could NOT confirm this card's body actually went out. The card must say
    # so rather than silently reading as an ordinary unsent draft (whose Send
    # button would now fail against a dead id).
    if draft_missing and not sent and not _graph_breaker_open(_bkey):
        resp["draft_missing"] = True
    if not sent and _gmail_mirror is not None:
        try:
            resp["attachments"] = _gmail_mirror_attachments(_gmail_mirror)
            _hdr = _gmail_mirror.get("headers") or {}

            from neo.core.card_view import mail_list as _split_addrs

            resp["draft"] = {
                "subject": _hdr.get("Subject") or (meta.get("subject") or ""),
                "to": _split_addrs(_hdr.get("To")) or _split_addrs(meta.get("to")),
                "cc": _split_addrs(_hdr.get("Cc")) or _split_addrs(meta.get("cc")),
                "body": _gmail_mirror.get("text") or "",
            }
        except Exception:  # noqa: BLE001 — mirror is best-effort
            pass
    # Live sync: while the draft is still open + unsent, mirror the REAL Outlook
    # draft so the card reflects edits/attachments made in Superhuman/Outlook
    # without leaving Neo. Scoped to the requester's own mailbox. (Gmail-backed
    # cards skip this — their draft isn't in Outlook; the card is authoritative.)
    if not sent and pid and not _via.startswith("google") and not pid.startswith(_SYNTHETIC_DRAFT_PREFIXES) and not _graph_breaker_open(_bkey):
        try:
            gg = _poll_graph(request, _bkey, scoped=True)
            dm = None
            if gg is not None and _same_mailbox(g, gg) and (
                    _first_msg is not None or draft_missing):
                # Call 1 already read THIS message in THIS mailbox: reuse it
                # (the mirror used to read it twice more). A
                # draft that call 1 found gone has no attachments either.
                dm = _first_msg
                if dm is None:
                    resp["attachments"] = []
            elif gg is not None:
                try:
                    dm = _timed(_t, "mirror_get_mail", _draft_status_fetch, gg, pid)
                except Exception:  # noqa: BLE001
                    resp.setdefault("attachments", [])
                    raise
            if dm is not None:
                if isinstance(dm.get("attachments"), list):
                    resp["attachments"] = [_att_row(a) for a in dm["attachments"]
                                           if _shown_att(a)]
                else:
                    resp["attachments"] = _timed(_t, "list_attachments",
                                                 _visible_atts, gg, pid)
                if dm and dm.get("isDraft", True):
                    def _addrs(k):
                        return [
                            ((r.get("emailAddress") or {}).get("address"))
                            for r in (dm.get(k) or [])
                            if (r.get("emailAddress") or {}).get("address")
                        ]
                    b = dm.get("body") or {}
                    content = b.get("content") or ""
                    body_text = (
                        _html_to_text(content)
                        if (b.get("contentType") or "").lower() == "html"
                        else content.strip()
                    )
                    resp["draft"] = {
                        "subject": dm.get("subject") or "",
                        "to": _addrs("toRecipients"),
                        "cc": _addrs("ccRecipients"),
                        "body": body_text,
                    }
        except Exception:  # noqa: BLE001 — sync is best-effort, never fails the poll
            pass
    if _graph_breaker_open(_bkey):
        # Computed while Graph was failing: a "not sent, no draft" answer
        # that is really "could not look". Answer with what the card last
        # knew instead, flagged, and do not memo this one.
        return JSONResponse(_draft_status_degraded(task_number, draft_id, meta, scheduled_at))
    _poll_remember("status", task_number, draft_id, resp)
    return JSONResponse(resp)


# ---------------------------------------------------------------------------
# 5a2. GET /tasks/{n}/drafts/{id}/thread — prior emails in this conversation,
#      for the collapsed-trail ("Gmail") view above a reply draft. Oldest→newest.
# ---------------------------------------------------------------------------


def _addr(obj) -> dict:
    """Graph recipient {emailAddress:{name,address}} → {name,email}."""
    ea = (obj or {}).get("emailAddress") or {}
    email = (ea.get("address") or "").strip()
    name = (ea.get("name") or "").strip() or (email.split("@")[0] if email else "")
    return {"name": name, "email": email}


def _html_to_text(html_body: str) -> str:
    """Graph HTML body → clean plain text (the card renders text, not raw HTML —
    never inject a remote mailbox's markup into the DOM). Keeps <a href> as
    [label](url) markdown so links survive + render via EmailBodyEditor."""
    import re as _re
    import html as _h
    s = html_body or ""
    s = _re.sub(r"(?is)<(script|style)\b.*?</\1>", "", s)
    s = _re.sub(r'(?is)<a\b[^>]*\bhref=["\']([^"\']+)["\'][^>]*>(.*?)</a>', r"[\2](\1)", s)
    s = _re.sub(r"(?i)<\s*br\s*/?>", "\n", s)
    # </p> is a PARAGRAPH boundary → blank line ("\n\n"), matching the card's
    # spacing contract. Mapping it to a single \n squished every hydrated
    # draft body a few seconds after mount (the card rendered right, then the
    # live-sync pass replaced it with the collapsed copy). <div>/<tr> stay single-line breaks: Outlook's
    # div-per-line dialect writes blank lines as <div><br></div>, where the
    # <br> rule above already supplies the second \n.
    s = _re.sub(r"(?i)</\s*(p|h[1-6])\s*>", "\n\n", s)
    s = _re.sub(r"(?i)</\s*(div|tr)\s*>", "\n", s)
    # Lists: every <li> is its own line with a bullet/number marker, and the
    # list block gets a blank line after it. Without these, hydration fused
    # "First item" + "Second item" + … into one run-on line.
    s = _re.sub(r"(?i)<\s*li\b[^>]*>", "- ", s)
    s = _re.sub(r"(?i)</\s*li\s*>", "\n", s)
    s = _re.sub(r"(?i)</\s*(ul|ol)\s*>", "\n", s)
    s = _re.sub(r"<[^>]+>", "", s)
    s = _h.unescape(s)
    return _re.sub(r"\n{3,}", "\n\n", s).strip()


def _actual_sender_ea(m: dict) -> dict:
    """Graph-shaped ``{name, address}`` of whoever actually sent ``m``, for the
    call sites that read ``frm.get("name")`` / ``frm.get("address")``."""
    from neo.domain.ms_graph import actual_sender
    who = actual_sender(m)
    return {"name": who["name"], "address": who["address"]}


def _thread_from(m: dict) -> dict:
    """The trail row's sender: who actually SENT it (``sender``), not the
    ``from`` principal a forwarded invite keeps. See ms_graph.actual_sender."""
    from neo.domain.ms_graph import actual_sender
    who = actual_sender(m)
    email = who["address"]
    name = who["name"] or (email.split("@")[0] if email else "")
    out = {"name": name, "email": email}
    if who["on_behalf_of"]:
        out["on_behalf_of"] = who["on_behalf_of"]
    return out


def _graph_msg_to_thread_item(m: dict, atts: list[dict]) -> dict:
    body = m.get("body") or {}
    ctype = (body.get("contentType") or "").lower()
    content = body.get("content") or ""
    text = _html_to_text(content) if ctype == "html" else content.strip()
    item = {
        "id": m.get("id"),
        "from": _thread_from(m),
        "to": [_addr(r) for r in (m.get("toRecipients") or [])],
        "cc": [_addr(r) for r in (m.get("ccRecipients") or [])],
        "date": m.get("sentDateTime") or m.get("receivedDateTime") or "",
        "subject": m.get("subject") or "",
        "snippet": (m.get("bodyPreview") or "").strip(),
        "body": text,
        "is_draft": bool(m.get("isDraft")),
        "attachments": [
            {
                "id": a.get("id"),
                "name": a.get("name") or "attachment",
                "contentType": a.get("contentType") or "",
                "size": a.get("size") or 0,
                "inline": bool(a.get("isInline")),
            }
            for a in (atts or [])
            if not a.get("isInline")  # inline images aren't real attachments
        ],
    }
    rich = _thread_rich_html(content) if ctype == "html" else ""
    if rich:
        item["body_html"] = rich
    return item


def _thread_rich_html(content: str) -> str:
    """Sanitized rich body for a trail message whose layout is a TABLE.

    The plain ``body`` strips <td> boundaries, so a sent table reads
    "ItemOwnerStatus..." with every cell run together
    even though the card's own body_html was right: the trail
    above a later card renders the conversation from Graph, not the card.
    Only table mail gets the rich body; prose keeps the plain text render.
    Same allowlist as the card (email_html.sanitize_html), never raw markup."""
    if not content or "<table" not in content.lower():
        return ""
    try:
        from neo.domain import email_html as _eh
        clean = _eh.sanitize_html(content)
    except Exception:  # noqa: BLE001 - plain body is always a valid fallback
        return ""
    return clean if "<table" in clean.lower() else ""


@router.get("/tasks/{task_number}/drafts/{draft_id}/thread")
def api_draft_thread(task_number: int, draft_id: str, request: Request):
    """Prior messages in the Outlook conversation this draft replies into, so the
    card can show the collapsed trail above the reply (oldest→newest, each with
    its attachments). Scoped to the requester's OWN mailbox."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny
    draft = base.get_vulcan_draft(task_number, draft_id)
    if not draft:
        return JSONResponse({"messages": [], "errors": {}})
    try:
        meta = json.loads(draft.get("draft_meta_json") or "{}")
    except (ValueError, TypeError):
        meta = {}

    _bkey = _graph_breaker_key(request)
    # The mailbox this request reads is the requester's own (_scoped_graph_client
    # binds to _scope), and _bkey IS that scope — so it leads every memo key here.
    # A person the task is shared with reads THEIR mailbox and must never be
    # handed the owner's thread from memory.
    ckey = _thread_cache_key(_bkey, task_number, draft_id, meta)
    with _THREAD_CACHE_LOCK:
        cold = ckey not in _THREAD_CACHE  # never seen by THIS process (restart)
    fresh = _thread_cache_get(ckey)
    if fresh is not None:
        return JSONResponse(fresh)
    _memo = f"thread|{_bkey}"
    if _graph_breaker_open(_bkey):
        return _degraded(_poll_last(_memo, task_number, draft_id)
                         or _trail_disk_get(ckey)
                         or {"messages": [], "errors": {}})
    g = _poll_graph(request, _bkey, scoped=True)
    if g is None:
        return JSONResponse({
            "messages": [],
            "errors": {"thread": "Connect your Microsoft 365 account to see the thread."},
        })
    if cold:
        # Stale-while-revalidate across a restart (burst1145 s.3b:
        # 3.1 s for the first card mount after a restart, all of it Graph).
        # The last good trail for this exact key is served now; Graph is
        # asked in the background and the next mount gets the fresh one.
        stale = _trail_disk_get(ckey)
        if stale is not None:
            _trail_refresh_async(ckey, g, meta, _memo, _bkey, task_number, draft_id)
            return JSONResponse(stale)
    resp = _trail_fetch(ckey, g, meta, _memo, _bkey, task_number, draft_id)
    if resp is None:
        return _degraded(_poll_last(_memo, task_number, draft_id)
                         or _trail_disk_get(ckey)
                         or {"messages": [], "errors": {}})
    return JSONResponse(resp)


def _trail_fetch(ckey, g, meta, memo, bkey, task_number, draft_id) -> dict | None:
    """One Graph read of the trail; a good answer lands in every memo (the
    breaker memo, the fresh cache, the persisted copy). None = degraded."""
    try:
        resp = _draft_thread_payload(g, meta)
    except _provider_breaker.ProviderDegraded:
        return None
    if _graph_breaker_open(bkey):
        # A call inside tripped it and was swallowed as "no thread": say so.
        return None
    if not resp.get("errors"):
        _poll_remember(memo, task_number, draft_id, resp)
        _thread_cache_put(ckey, resp)
        _trail_disk_put(ckey, resp)
    return resp


_TRAIL_REFRESHING: set = set()


def _trail_refresh_async(ckey, g, meta, memo, bkey, task_number, draft_id) -> None:
    """Refresh one trail off the request path; one refresh per key at a time."""
    with _THREAD_CACHE_LOCK:
        if ckey in _TRAIL_REFRESHING:
            return
        _TRAIL_REFRESHING.add(ckey)

    def _run():
        try:
            _trail_fetch(ckey, g, meta, memo, bkey, task_number, draft_id)
        except Exception:  # noqa: BLE001 - a background refresh never raises
            log.warning("draft trail background refresh failed", exc_info=True)
        finally:
            with _THREAD_CACHE_LOCK:
                _TRAIL_REFRESHING.discard(ckey)

    threading.Thread(target=_run, name="trail-refresh", daemon=True).start()


# Fresh-serve memo for the draft-thread trail (slow_diag9 s.2). The
# card fetches the trail on every mount, with no client cache, and one healthy
# request was 2-12 sequential Graph calls (1.5-5 s). The trail shows PRIOR
# messages only (the draft itself is excluded), so serving it for up to
# THREAD_CACHE_TTL is safe: a new inbound reply shows within that window, and a
# draft whose conversation/anchor changes gets a new key. Error payloads are
# never stored. Keyed by mailbox scope first — see api_draft_thread.
THREAD_CACHE_TTL = 120.0
_THREAD_CACHE_MAX = 2000
_THREAD_CACHE: dict[tuple, tuple[float, dict]] = {}
_THREAD_CACHE_LOCK = threading.Lock()


def _thread_cache_key(scope: str, task_number: int, draft_id: str, meta: dict) -> tuple:
    conv = str(meta.get("conversation_key") or meta.get("conversation_id") or "").strip()
    anchor = str(meta.get("reply_message_id") or meta.get("draft_id") or "").strip()
    return (str(scope or "").strip().lower(), int(task_number), str(draft_id), conv, anchor)


def _thread_cache_get(key: tuple) -> dict | None:
    now = time.monotonic()
    with _THREAD_CACHE_LOCK:
        row = _THREAD_CACHE.get(key)
        if row is None:
            return None
        if now - row[0] >= THREAD_CACHE_TTL:
            _THREAD_CACHE.pop(key, None)
            return None
        return json.loads(json.dumps(row[1]))  # a copy: callers may mutate


def _thread_cache_put(key: tuple, resp: dict) -> None:
    if resp.get("errors"):
        return
    snap = json.loads(json.dumps(resp))
    with _THREAD_CACHE_LOCK:
        if len(_THREAD_CACHE) >= _THREAD_CACHE_MAX:
            _THREAD_CACHE.clear()
        _THREAD_CACHE[key] = (time.monotonic(), snap)


# PERSISTED LAST-GOOD TRAIL (burst1145 s.3b). The fresh cache above
# is memory only, so every restart (each promotion restarts the web app) made
# the next card mount wait on Graph again. The last good trail per key is
# kept in a small sqlite file in the RUNTIME home (never a tracked file) and
# served on a cold cache while Graph refreshes it in the background. Same key
# as the fresh cache, so the same invalidation applies: a draft whose
# conversation/anchor changes, or another reader's mailbox scope, is a miss.
# Error payloads are never stored. Every failure here falls back to Graph.
TRAIL_DISK_MAX_AGE_S = 14 * 86400.0
_TRAIL_DISK_MAX_ROWS = 5000
# The SHAPE of a persisted trail item. Bump it whenever _graph_msg_to_thread_item
# gains or changes a field the SPA renders: a copy written by older code is
# then a miss instead of being served on the first mount after the deploy's
# restart. V2 added body_html for table mail, and
# the first mount after the restart still got the pre-v2 plain-text copy from disk,
# so the sent blockers table ran its cells together until a background refresh
# landed.
TRAIL_PAYLOAD_VERSION = 2


def _trail_disk_k(key: tuple) -> str:
    return json.dumps([f"trail-v{TRAIL_PAYLOAD_VERSION}", *key])


def _trail_disk_path() -> str:
    v = os.environ.get("NEO_TRAIL_CACHE_DB", "").strip()
    if v:
        return v
    return str(_neo_paths.data() / "trail_cache.db")


def _trail_disk_conn():
    path = _trail_disk_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fresh = not os.path.exists(path)
    con = _db_connect(path, timeout=0.5)
    if fresh:
        try:
            os.chmod(path, 0o600)  # mail content: the web app's user only
        except OSError:
            pass
    con.execute("CREATE TABLE IF NOT EXISTS draft_trail ("
                "k TEXT PRIMARY KEY, payload TEXT NOT NULL, saved_at REAL NOT NULL)")
    return con


def _trail_disk_get(key: tuple) -> dict | None:
    try:
        con = _trail_disk_conn()
        try:
            row = con.execute("SELECT payload, saved_at FROM draft_trail WHERE k = ?",
                              (_trail_disk_k(key),)).fetchone()
        finally:
            con.close()
        if not row or time.time() - float(row[1]) > TRAIL_DISK_MAX_AGE_S:
            return None
        out = json.loads(row[0])
        return out if isinstance(out, dict) and not out.get("errors") else None
    except Exception:  # noqa: BLE001 - a cache miss, never a 500
        log.debug("draft trail disk read failed", exc_info=True)
        return None


def _trail_disk_put(key: tuple, resp: dict) -> None:
    if resp.get("errors"):
        return
    try:
        con = _trail_disk_conn()
        try:
            with con:
                con.execute("INSERT OR REPLACE INTO draft_trail (k, payload, saved_at) "
                            "VALUES (?, ?, ?)",
                            (_trail_disk_k(key), json.dumps(resp), time.time()))
                con.execute("DELETE FROM draft_trail WHERE saved_at < ? OR k NOT IN "
                            "(SELECT k FROM draft_trail ORDER BY saved_at DESC LIMIT ?)",
                            (time.time() - TRAIL_DISK_MAX_AGE_S, _TRAIL_DISK_MAX_ROWS))
        finally:
            con.close()
    except Exception:  # noqa: BLE001 - persistence is best effort
        log.debug("draft trail disk write failed", exc_info=True)


def _trail_disk_clear() -> None:
    try:
        con = _trail_disk_conn()
        try:
            with con:
                con.execute("DELETE FROM draft_trail")
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        pass


# Everything the trail row renders, in the conversation listing itself, so the
# route needs no per-row get_mail. from+sender feed _thread_from/actual_sender.
THREAD_SELECT = (
    "id,conversationId,sentDateTime,receivedDateTime,subject,from,sender,"
    "toRecipients,ccRecipients,body,bodyPreview,isDraft,hasAttachments"
)


def _draft_thread_payload(g, meta: dict) -> dict:
    """The thread route's Graph work, separated so a GraphDegraded raised by
    any of its calls reaches the route in one place."""
    # Find the conversation: prefer an explicit id, else derive from the message
    # this draft replies to (or the real backing draft's own conversation).
    conv = (meta.get("conversation_key") or meta.get("conversation_id") or "").strip()
    anchor = str(meta.get("reply_message_id") or meta.get("draft_id") or "").strip()
    is_synthetic = anchor.startswith(("emailreply-", "cal-", "draft-", "web-", "slack-", "teams-", "triage-src-"))
    try:
        if not conv and anchor and not is_synthetic:
            m0 = g.get_mail(anchor)
            conv = (m0.get("conversationId") or "").strip()
    except _provider_breaker.ProviderDegraded:
        raise
    except Exception:  # noqa: BLE001
        conv = conv or ""
    if not conv:
        return {"messages": [], "errors": {}}

    try:
        rows = g.list_conversation_messages(conv, top=25, select=THREAD_SELECT)
    except _provider_breaker.ProviderDegraded:
        raise
    except Exception as e:  # noqa: BLE001
        return {"messages": [], "errors": {"thread": str(e)}}

    # Each row already carries body/recipients/hasAttachments (THREAD_SELECT),
    # so the only per-row call left is attachment metadata, where there is some.
    items = []
    for r in rows:
        mid = r.get("id")
        if not mid:
            continue
        # Skip the draft itself (it's rendered as the editable card below).
        if r.get("isDraft"):
            continue
        atts = g.list_attachments(mid) if r.get("hasAttachments") else []
        items.append(_graph_msg_to_thread_item(r, atts))
    # Oldest → newest so the card stacks the most recent nearest the draft.
    items.sort(key=lambda it: it.get("date") or "")
    return {"messages": items, "errors": {}}


# ---------------------------------------------------------------------------
# 5a3. Draft attachments — view / add / remove / download, so the card mirrors
#      the real Outlook draft (never leave Neo to check Superhuman/Outlook).
# ---------------------------------------------------------------------------



# Quoted-trail markers: everything from here down is the thread history, which
# every reply on a conversation shares. Fingerprinting must ignore it, or two
# different replies on one thread look identical.
_QUOTE_CUT = re.compile(
    r"(?:^|\n)\s*(?:-{2,}\s*original message|from:\s|on\s.{0,60}\bwrote:)",
    re.IGNORECASE,
)


def _body_fingerprint(body: str) -> set[str]:
    """Distinctive word set for a draft body, used to prove a message in Sent
    really is THIS card's draft.

    A normalized subject is not identity: every reply on a thread carries the
    same "RE: <subject>", so subject-matching a card against Sent fires on the
    user's own unrelated reply (twice). The
    body is what actually distinguishes them.
    """
    import html as _h
    txt = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", body or "",
                 flags=re.IGNORECASE | re.DOTALL)
    # Block boundaries become NEWLINES before tags are stripped. The quoted
    # trail is detected line-anchored ("From:", "On … wrote:"), and collapsing
    # <p>/<br> to spaces would erase the anchor and leave the whole history in
    # the fingerprint — making every reply on a thread look like every other.
    txt = re.sub(r"(?i)<br\s*/?>|</(?:p|div|tr|li|h[1-6]|blockquote)\s*>",
                 "\n", txt)
    txt = re.sub(r"<[^>]+>", " ", txt)
    txt = _h.unescape(txt).lower()
    txt = _QUOTE_CUT.split(txt)[0]
    # Words of 4+ chars carry the signal; short function words are noise that
    # would inflate overlap between any two English emails.
    return {w for w in re.findall(r"[a-z0-9']{4,}", txt)}


def _body_overlap(fp: set[str], candidate_html: str) -> float:
    """Fraction of the draft's distinctive words present in a candidate sent
    message. 1.0 = sent verbatim; ~0 = a different message that merely shares
    the subject line.

    Deliberately fuzzy (not equality): the user may lightly edit in Superhuman
    before sending, and that is still the same message. The threshold trades a
    rare false NEGATIVE (card reads unsent though it went) for never again
    telling the user something was sent when it was not.
    """
    if not fp:
        return 0.0
    cand = _body_fingerprint(candidate_html)
    if not cand:
        return 0.0
    return len(fp & cand) / len(fp)


def _real_draft_id(base, task_number: int, draft_id: str) -> str | None:
    """The backing Outlook message id for a card's draft, or None for a
    synthetic slug (composed at send time — no provider draft yet)."""
    draft = base.get_vulcan_draft(task_number, draft_id)
    if not draft:
        return None
    try:
        meta = json.loads(draft.get("draft_meta_json") or "{}")
    except (ValueError, TypeError):
        meta = {}
    pid = str(meta.get("draft_id") or draft_id or "").strip()
    if not pid or pid.startswith(_SYNTHETIC_DRAFT_PREFIXES):
        return None
    return pid


def _conversation_for_draft(base, task_number: int, meta: dict) -> str:
    """The Outlook conversation a card's email belongs to.

    Preferred source is the draft's own meta (stamped at send time). Older
    cards predate that, so fall back to the reply-watch row the same send
    registered — read regardless of ``active``, because watches expire after
    two weeks while the attachment chip has to keep working forever.
    """
    conv = str(meta.get("conversation_id") or "").strip()
    if conv:
        return conv
    try:
        row = base.email_reply_watch_for_task(task_number)
    except Exception:  # noqa: BLE001 — a missing watch is not an error
        return ""
    return str((row or {}).get("conversation_id") or "").strip()


def _resolve_sent_message_id(base, task_number: int, draft_id: str,
                             meta: dict, g) -> str | None:
    """Outlook id of the SENT copy of a card's email, resolved and cached.

    THE BUG THIS FIXES: opening an attachment on a card returned a 404 right
    after its email was sent.

    Graph consumes a draft id at send: the message leaves Drafts and lands in
    Sent Items under a BRAND-NEW id. The card still stores the draft id, so
    every attachment call afterwards asks Graph for an object that no longer
    exists. Sending the mail is what broke its own attachment chip, which is
    why it looked like a fluke rather than a rule.

    The conversation id survives the send (it is how reply-watching already
    works), and a card's mail is one message in that conversation, so the sent
    copy resolves uniquely from it. Cache the answer on the row so this costs
    one Graph call per card, ever. Returns None when it cannot be resolved —
    the caller then keeps the old behaviour rather than inventing an id.
    """
    conv = _conversation_for_draft(base, task_number, meta)
    if not conv or g is None:
        return None
    try:
        import urllib.parse as _up
        qs = _up.quote(conv, safe="")
        res = g._graph_call(
            "GET",
            f"/me/mailFolders/sentitems/messages?$filter=conversationId%20eq%20'{qs}'"
            "&$select=id,sentDateTime&$orderby=sentDateTime%20desc&$top=1",
        )
        mid = str(((res.get("value") or [{}])[0]).get("id") or "").strip()
    except Exception as e:  # noqa: BLE001 — a dead chip beats a 500
        log.info("sent-attachments: resolve failed task=%s draft=%s err=%s",
                 task_number, draft_id, e)
        return None
    if not mid:
        return None
    try:
        meta["sent_message_id"] = mid
        if conv:
            meta.setdefault("conversation_id", conv)
        base.update_vulcan_draft(
            task_number, draft_id, draft_meta_json=json.dumps(meta),
        )
    except Exception as e:  # noqa: BLE001 — caching is an optimisation
        log.info("sent-attachments: cache failed task=%s err=%s", task_number, e)
    return mid


def _readable_message_id(base, task_number: int, draft_id: str, g) -> str | None:
    """The message id to READ a card's attachments from.

    Same as :func:`_real_draft_id` while the draft is live. Once the card has
    been sent that id is gone, so resolve the sent copy instead. Read paths
    only: a sent message is immutable, so add/delete keep using the draft id
    and fail honestly rather than pretending to edit history.
    """
    draft = base.get_vulcan_draft(task_number, draft_id)
    if not draft:
        return None
    try:
        meta = json.loads(draft.get("draft_meta_json") or "{}")
    except (ValueError, TypeError):
        meta = {}
    pid = str(meta.get("draft_id") or draft_id or "").strip()
    if not pid or pid.startswith(_SYNTHETIC_DRAFT_PREFIXES):
        return None
    if not meta.get("sent"):
        return pid
    cached = str(meta.get("sent_message_id") or "").strip()
    if cached:
        return cached
    return _resolve_sent_message_id(base, task_number, draft_id, meta, g) or pid


def _att_row(a: dict) -> dict:
    return {
        "id": a.get("id"), "name": a.get("name") or "attachment",
        "size": a.get("size") or 0, "contentType": a.get("contentType") or "",
        "inline": bool(a.get("isInline")),
    }


def _shown_att(a: dict) -> bool:
    """Only a picture inside the text goes without a chip. A turn can mark any
    file "inline", and that file must not leave unseen."""
    return not (a.get("isInline")
                and str(a.get("contentType") or "").lower().startswith("image/"))


def _gmail_mirror_attachments(mirror: dict) -> list[dict]:
    """Attachment chips for a Gmail-backed draft's status poll.

    Must keep each attachment's "gmail:<index>" id (dropping it
    here left the card's chip with id=undefined, so the preview/content route
    — which DOES know how to serve a Gmail attachment — got asked for an
    attachment literally named "undefined" and 404'd).
    """
    return [
        {"id": a.get("id"), "name": a["name"], "size": a["size"],
         "contentType": a["contentType"], **({"mark": a["mark"]} if a.get("mark") else {})}
        for a in mirror.get("attachments") or []
    ]


def _visible_atts(g, pid: str) -> list[dict]:
    return [_att_row(a) for a in g.list_attachments(pid) if _shown_att(a)]


@router.get("/tasks/{task_number}/drafts/{draft_id}/attachments")
def api_draft_attachments(task_number: int, draft_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny
    _bkey = _graph_breaker_key(request)
    _last = _poll_last("attachments", task_number, draft_id) or {"attachments": [], "errors": {}}
    if _graph_breaker_open(_bkey):
        return _degraded(_last)
    g = _poll_graph(request, _bkey, scoped=True)
    if g is None:
        return JSONResponse({"attachments": [], "errors": {"attachments": "Connect your Microsoft 365 account."}})
    try:
        pid = _readable_message_id(base, task_number, draft_id, g)
        if not pid:
            return JSONResponse({"attachments": [], "errors": {}})
        resp = {"attachments": _visible_atts(g, pid), "errors": {}}
    except _provider_breaker.ProviderDegraded:
        return _degraded(_last)
    except Exception as e:  # noqa: BLE001
        if _graph_breaker_open(_bkey):
            return _degraded(_last)
        return JSONResponse({"attachments": [], "errors": {"attachments": str(e)}})
    if _graph_breaker_open(_bkey):
        # A call inside tripped it and was swallowed as "no attachments".
        return _degraded(_last)
    _poll_remember("attachments", task_number, draft_id, resp)
    out = JSONResponse(resp)
    _files_shown(request, user, task_number, draft_id, out)
    return out


@router.post("/tasks/{task_number}/drafts/{draft_id}/attachments")
@_invalidates_draft_status
async def api_draft_attachment_add(task_number: int, draft_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny
    denied = _guest_may_not_send(base, request)
    if denied is not None:
        return denied
    pid = _real_draft_id(base, task_number, draft_id)
    if not pid:
        return JSONResponse(
            {"error": "This draft has no mailbox backing yet — save it first."},
            status_code=409,
        )
    try:
        form = await request.form()
        up = form.get("file")
        content = await up.read()
        name = getattr(up, "filename", None) or "attachment"
        ctype = getattr(up, "content_type", None) or None
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "No file uploaded."}, status_code=400)
    if not content:
        return JSONResponse({"error": "Empty file."}, status_code=400)
    if len(content) > 3 * 1024 * 1024:
        return JSONResponse(
            {"error": "File too large — 3 MB max for now."}, status_code=413,
        )
    g = _scoped_graph_client(request)
    if g is None:
        return JSONResponse({"error": "Connect your Microsoft 365 account."}, status_code=400)
    try:
        g.add_file_attachment(pid, name=name, content=content, content_type=ctype)
        out = JSONResponse({"ok": True, "attachments": _visible_atts(g, pid)})
        _files_shown(request, user, task_number, draft_id, out)
        return out
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"Couldn't attach the file: {e}"}, status_code=502)


@router.delete("/tasks/{task_number}/drafts/{draft_id}/attachments/{attachment_id}")
@_invalidates_draft_status
def api_draft_attachment_delete(task_number: int, draft_id: str, attachment_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny
    denied = _guest_may_not_send(base, request)
    if denied is not None:
        return denied
    pid = _real_draft_id(base, task_number, draft_id)
    if not pid:
        return JSONResponse({"error": "no_mailbox_draft"}, status_code=409)
    g = _scoped_graph_client(request)
    if g is None:
        return JSONResponse({"error": "Connect your Microsoft 365 account."}, status_code=400)
    try:
        g.delete_attachment(pid, attachment_id)
        out = JSONResponse({"ok": True, "attachments": _visible_atts(g, pid)})
        _files_shown(request, user, task_number, draft_id, out)
        return out
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"error": f"Couldn't remove the attachment: {e}"}, status_code=502)


def _draft_attachment_payload(
    base, task: dict, task_number: int, draft_id: str, attachment_id: str,
    request: Request,
) -> tuple[str, str, bytes] | None:
    """(name, content_type, raw bytes) of one draft-card attachment, from
    whichever mailbox backs the draft. None when it can't be fetched."""
    pid = _real_draft_id(base, task_number, draft_id)
    if not pid:
        return None

    # GMAIL-backed draft: its attachments live in the Google account, not
    # Outlook, and carry "gmail:<index>" ids — the Graph path 404'd them
    # (clicking a chip gave {"error":"not_found"}).
    try:
        _draft = base.get_vulcan_draft(task_number, draft_id)
        _meta = json.loads((_draft or {}).get("draft_meta_json") or "{}")
    except (ValueError, TypeError):
        _meta = {}
    if str(attachment_id).startswith("gmail:") or        str(_meta.get("send_via") or "").strip().lower().startswith("google"):
        try:
            import sys as _sys
            from neo.domain import draft_send as _ds  # type: ignore
            _meta.setdefault("_sender_email", (task.get("owner_email") or ""))
            return _ds.gmail_attachment_content(_meta, attachment_id)
        except Exception:  # noqa: BLE001
            return None

    g = _scoped_graph_client(request)
    if g is None:
        return None
    # Once the card has been sent, ``pid`` is a consumed draft id — read the
    # sent copy instead (see _resolve_sent_message_id).
    pid = _readable_message_id(base, task_number, draft_id, g) or pid
    try:
        return g.get_attachment_content(pid, attachment_id)
    except Exception:  # noqa: BLE001
        return None


# Types a browser can actually paint in a tab. Everything else served
# "inline" renders as a BLANK PAGE (a .docx chip hangs
# white) — and inline text/html from a mailbox would execute
# attacker-supplied markup on this origin, so HTML is deliberately absent,
# as is image/svg+xml (scriptable).
# Video: the browser's native player is not scriptable, and with
# nosniff it plays only the declared type — so mp4/webm/mov chips play inline
# (range-served below; Safari/iOS will not play a <video> without 206s).
_INLINE_CTYPES = {"application/pdf", "text/plain",
                  "video/mp4", "video/webm", "video/quicktime", "video/x-m4v"}
# Pictures, named one by one. The type comes from the mailbox, and a browser
# opens every "image/<anything>+xml" as an XML page that can run a script.
_PICTURE_CTYPES = {"image/png", "image/jpeg", "image/jpg", "image/pjpeg",
                   "image/gif", "image/webp", "image/avif", "image/bmp",
                   "image/x-ms-bmp", "image/x-icon", "image/vnd.microsoft.icon",
                   "image/heic", "image/heif", "image/tiff"}
_INLINE_EXTS = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".txt",
                ".mp4", ".m4v", ".webm", ".mov"}
# What LibreOffice can turn into a PDF for the /preview route.
_OFFICE_EXTS = {".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
                ".odt", ".ods", ".odp", ".rtf"}


def _renders_in_browser(name: str, ctype: str) -> bool:
    from pathlib import Path as _P
    ct = (ctype or "").lower().split(";")[0].strip()
    if ct in _INLINE_CTYPES:
        return True
    if ct in _PICTURE_CTYPES:
        return True
    return _P(name or "").suffix.lower() in _INLINE_EXTS


def _range_header(request) -> str | None:
    headers = getattr(request, "headers", None)
    return headers.get("range") if headers is not None else None


def _parse_byte_range(range_header: str | None, size: int):
    """One ``bytes=`` range → (start, end) inclusive; None = serve the whole
    body (absent, malformed, or multi-range); "unsatisfiable" = 416."""
    import re as _re
    if not range_header:
        return None
    m = _re.fullmatch(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*", range_header)
    if not m or (m.group(1) == "" and m.group(2) == ""):
        return None
    if m.group(1) == "":  # suffix: the last N bytes
        n = int(m.group(2))
        if n == 0 or size == 0:
            return "unsatisfiable"
        return (max(0, size - n), size - 1)
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else size - 1
    if start >= size or end < start:
        return "unsatisfiable"
    return (start, min(end, size - 1))


def _attachment_response(name: str, ctype: str, raw: bytes,
                         range_header: str | None = None) -> Response:
    """Serve attachment bytes with an honest disposition: inline only for
    types the browser renders; everything else downloads. Honours a single
    ``Range: bytes=`` request with a 206 (Safari/iOS will not play
    a video served without range support)."""
    import urllib.parse as _up
    disp = "inline" if _renders_in_browser(name, ctype) else "attachment"
    media = ctype or "application/octet-stream"
    if disp == "inline" and not _safe_inline_ctype(media):
        # Inline was granted on the FILENAME (".png") but the mailbox-supplied
        # content type is something else (text/html, image/svg+xml): never
        # serve attacker-chosen markup inline on this origin.
        # Re-derive the type from the extension we vetted.
        import mimetypes as _mt
        from pathlib import Path as _P
        guessed = _mt.guess_type(name or "")[0] or ""
        if _P(name or "").suffix.lower() in _INLINE_EXTS and _safe_inline_ctype(guessed):
            media = guessed
        else:
            disp = "attachment"
            media = "application/octet-stream"
    headers = {
        "Content-Disposition": f'{disp}; filename="{_up.quote(name)}"',
        "X-Content-Type-Options": "nosniff",
        "Accept-Ranges": "bytes",
    }
    size = len(raw)
    rng = _parse_byte_range(range_header, size)
    if rng == "unsatisfiable":
        headers["Content-Range"] = f"bytes */{size}"
        return Response(status_code=416, media_type=media, headers=headers)
    if rng is not None:
        start, end = rng
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        return Response(content=raw[start:end + 1], status_code=206,
                        media_type=media, headers=headers)
    return Response(content=raw, media_type=media, headers=headers)


def _safe_inline_ctype(ctype: str) -> bool:
    ct = (ctype or "").lower().split(";")[0].strip()
    if ct in _INLINE_CTYPES:
        return True
    return ct in _PICTURE_CTYPES


def _pdf_preview_bytes(name: str, raw: bytes, who: str = "") -> bytes:
    """Office document → PDF, cached by content hash so a re-click is instant.
    neo/domain/doc_convert.py converts it in a sandbox; its NotConverted carries
    the reason (caller falls back to a plain download)."""
    import hashlib
    from pathlib import Path as _P
    from neo.domain import doc_convert

    # Not in /tmp: these are people's documents, and every account opens /tmp.
    cache_dir = _neo_paths.web_data_dir() / "attachment-previews"
    try:
        cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        # "3-": the ones LibreOffice made outside the sandbox are not shown again.
        cached = cache_dir / ("3-" + hashlib.sha256(raw).hexdigest()[:40] + ".pdf")
        if cached.exists():
            return cached.read_bytes()
    except OSError:
        cached = None
    data = doc_convert.to_pdf(_P(name).suffix.lower(), raw, who)
    if cached is not None:
        try:
            # Whole or not at all: half a file would be shown from then on.
            part = cached.with_name(f"{cached.name}.{uuid.uuid4().hex}")
            part.write_bytes(data)
            part.replace(cached)
        except OSError:
            part.unlink(missing_ok=True)
    return data


@router.get("/tasks/{task_number}/drafts/{draft_id}/attachments/{attachment_id}/content")
def api_draft_attachment_content(task_number: int, draft_id: str, attachment_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny
    got = _draft_attachment_payload(base, task, task_number, draft_id, attachment_id, request)
    if got is None:
        return _not_found()
    name, ctype, raw = got
    return _attachment_response(name, ctype, raw, _range_header(request))


@router.get("/tasks/{task_number}/drafts/{draft_id}/attachments/{attachment_id}/preview")
def api_draft_attachment_preview(task_number: int, draft_id: str, attachment_id: str, request: Request):
    """Browser-renderable view of a draft attachment — what the card's chips
    open. Office documents are converted to PDF (every browser paints PDF
    natively, including the iOS PWA); already-renderable types pass through;
    anything else downloads. THE BUG THIS FIXES: chips
    served a .docx with Content-Disposition: inline, which browsers show as
    a white page that never resolves."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny
    got = _draft_attachment_payload(base, task, task_number, draft_id, attachment_id, request)
    if got is None:
        return _not_found()
    name, ctype, raw = got
    return _draft_attachment_preview_response(name, ctype, raw, request.url.path,
                                              _range_header(request), user.get("email") or "")


def _preview_html_response(name: str, html_doc: str) -> Response:
    """Inline, script-free HTML preview. The document is built
    from escaped/sanitized untrusted input; the CSP is the second wall."""
    import urllib.parse as _up
    from pathlib import Path as _P
    from neo.web import attachment_preview as _ap
    headers = dict(_ap.PREVIEW_HEADERS)
    headers["Content-Disposition"] = (
        f'inline; filename="{_up.quote(_P(name or "attachment").stem + ".html")}"')
    return Response(content=html_doc.encode("utf-8"),
                    media_type="text/html; charset=utf-8", headers=headers)


def _draft_attachment_preview_response(name: str, ctype: str, raw: bytes,
                                       preview_path: str,
                                       range_header: str | None = None,
                                       who: str = "") -> Response:
    """What the card's chip opens. Order: browser-native types pass through;
    spreadsheets / .eml render as read-only HTML with NO LibreOffice
    dependency (this host has no libreoffice-calc, and the old
    download fallback painted a blank page in the iOS in-app browser); other
    office files try soffice → PDF. A preview that FAILS answers with an
    inline page naming the file and linking the real download — never a
    silent download. Types we never preview keep the old behaviour."""
    from pathlib import Path as _P
    from neo.web import attachment_preview as _ap
    if _renders_in_browser(name, ctype):
        return _attachment_response(name, ctype, raw, range_header)
    ext = _P(name or "").suffix.lower()
    if _ap.handles(name, ctype):
        doc = _ap.render(name, ctype, raw)
        if doc:
            return _preview_html_response(name, doc)
    why = ""
    if ext in _OFFICE_EXTS:
        from neo.domain.doc_convert import NotConverted
        try:
            pdf = _pdf_preview_bytes(name, raw, who)
        except NotConverted as e:
            pdf, why = None, f"{e}."
        if pdf:
            import urllib.parse as _up
            pdf_name = _up.quote(_P(name).stem + ".pdf")
            return Response(
                content=pdf, media_type="application/pdf",
                headers={"Content-Disposition": f'inline; filename="{pdf_name}"',
                         "X-Content-Type-Options": "nosniff"},
            )
    if ext in _OFFICE_EXTS or _ap.handles(name, ctype):
        # A preview was expected and could not be made: say so, with a link.
        path = preview_path or ""
        href = (path[: -len("/preview")] + "/content") if path.endswith("/preview") else "content"
        return _preview_html_response(name, _ap.fallback_page(name, href, len(raw), why))
    # Never previewed (zip, binaries…): hand over the original as a download.
    return _attachment_response(name, ctype, raw)


# ---------------------------------------------------------------------------
# 5b. PATCH /api/tasks/{task_number}/drafts/{draft_id} — editable artifact (B2)
# ---------------------------------------------------------------------------
#
# Body: ``{"to"?: [...], "cc"?: [...], "subject"?: "...", "body"?: "..."}`` —
# all fields optional; only provided fields change. Edits the draft IN PLACE:
# the stored vulcan_thread_messages draft row's draft_meta/body AND (if the
# draft is provider-backed) the Outlook/Gmail draft itself, via the same
# backend-resolution seam ``_send_task_draft`` uses. NEVER creates a new draft
# (the documented Outlook/Superhuman dupe-draft hazard). Returns the updated
# projection: ``{"ok": True, "draft": {draft_id, to, cc, subject, body}}``.


# Coworker free/busy for MEMBER turns.
#
# THE GAP: availability was primary-only (403 for everyone else), so a member
# could confirm a meeting was not on THEIR calendar but not whether it was
# on a coworker's, and Neo had to send them to Slack to ask. getSchedule is a
# free/busy primitive — the fix is to let any requester call it THROUGH THEIR
# OWN CONNECTION, for SAME-TENANT addresses only, and to project the result to
# (start, end, status). Never subject/attendees/location/body, never the
# shared primary token as a fallback for a member.

_SCHEDULE_MAX_ATTENDEES = 20
_CALENDAR_MAX_WINDOW_DAYS = 62


def _email_domain(email: str | None) -> str:
    e = (email or "").strip().lower()
    return e.rsplit("@", 1)[1] if "@" in e else ""


def _same_tenant(requester: str | None, email: str) -> bool:
    """A free/busy target is in the requester's tenant: same mail domain as
    the requester. Deliberately the requester's OWN domain, not the org-wide
    allow-list — a mailbox on another allowed domain may be a different tenant (a Teams
    DM there is unreachable via Graph for the same reason)."""
    d = _email_domain(email)
    return bool(d) and d == _email_domain(requester)


def _own_calendar(request: Request, account: str | None = None):
    """The REQUESTER's own calendar, whichever connected app provides it.

    Provider-neutral: resolves through ``calendars.for_user`` so a
    member whose calendar is Google (or any app declaring
    ``calendar:<protocol>``) is served exactly like one on Microsoft 365. OWN
    grants only; None means "not connected", and the caller shows a connect
    nudge, never someone else's calendar. Runs server-side, where the DB and
    token files are readable, so an isolated turn reaches it with its
    X-Neo-Turn-Token (turn_auth) and never touches a token itself.

    Flag-off (single tenant, ``_scope`` None) with no selector keeps today's
    default client, as before."""
    from neo.domain import calendars
    scope = _scope(request)
    email = scope or ((_user_from_session(request) or {}).get("email") or "").strip().lower()
    try:
        return calendars.for_user(email or None, account or None)
    except calendars.NoCalendarAccount:
        if scope is None and not account:
            g = _scoped_graph_client(request)
            if g is not None:
                from neo.domain.calendar_adapters import for_protocol
                return for_protocol("microsoft_graph")(slug="default", client=g)
        return None


def _needs_calendar_connection(account: str | None = None) -> JSONResponse:
    from neo.domain import calendars
    try:
        connect = calendars.providers()
    except Exception:  # noqa: BLE001
        connect = []
    return JSONResponse(
        {"error": "calendar_not_connected",
         "detail": (f"No connected calendar matches {account!r}." if account
                    else "Connect a calendar to read it."),
         "connect": connect},
        status_code=409,
    )


def _event_row(e) -> dict:
    """The /api/calendar + availability event shape (start/end wall-clock in
    the asked zone, code-computed local_label)."""
    return {
        "start": e.start, "end": e.end, "subject": e.subject,
        "local_label": e.local_label, "all_day": e.all_day,
        "show_as": e.show_as, "id": e.id, "location": e.location,
        "join_url": e.join_url, "web_link": e.web_link,
    }


def _valid_tz(tz: str) -> str | None:
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(tz)
        return tz
    except Exception:  # noqa: BLE001
        return None


def _window_ok(start: str, end: str) -> bool:
    from datetime import datetime as _dt
    try:
        a = _dt.fromisoformat(start.replace("Z", "+00:00")[:19])
        b = _dt.fromisoformat(end.replace("Z", "+00:00")[:19])
    except ValueError:
        return False
    return a < b and (b - a).days <= _CALENDAR_MAX_WINDOW_DAYS


@router.get("/tasks/{task_number}/availability")
def api_availability(
    task_number: int, request: Request,
    start: str = "", end: str = "", attendees: str = "", account: str = "",
):
    """Ground truth for the schedule card's expanded week view: the
    requester's own events (code-computed local labels) + every attendee's
    busy blocks (getSchedule). Deterministic — the model never renders a
    calendar by hand.

    Primary / flag-off: unchanged (the default token). A MEMBER: their own
    connection only (None → 409, never the primary token), and attendees must
    be in their own tenant (403 otherwise). Coworkers come back as
    free/busy only."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    if not start or not end:
        return JSONResponse({"error": "start and end required (ISO)"}, status_code=400)
    if not _window_ok(start, end):
        return JSONResponse(
            {"error": f"bad window (ISO, start<end, <= {_CALENDAR_MAX_WINDOW_DAYS} days)"},
            status_code=400)
    scope = _scope(request)
    member = scope is not None and not _is_primary_scope(scope)
    emails = [a.strip() for a in attendees.split(",") if a.strip()]
    if len(emails) > _SCHEDULE_MAX_ATTENDEES:
        return JSONResponse(
            {"error": f"at most {_SCHEDULE_MAX_ATTENDEES} attendees"}, status_code=400)
    if member:
        foreign = [e for e in emails if not _same_tenant(scope, e)]
        if foreign:
            return JSONResponse(
                {"error": "not_same_tenant", "emails": foreign}, status_code=403)

    tz = "America/Los_Angeles"
    cal = _own_calendar(request, account or None)
    if cal is None:
        return _needs_calendar_connection(account or None)
    try:
        events = [_event_row(e) for e in cal.list_events(start, end, tz, top=100)]
        busy = cal.free_busy(emails, start, end, tz)
    except Exception as e:  # noqa: BLE001
        log.warning("availability failed task=%s err=%s", task_number, e)
        return JSONResponse({"error": "calendar_failed"}, status_code=502)
    return JSONResponse({"events": events, "busy": busy, "time_zone": tz,
                         "account": cal.key, "provider": cal.protocol})


@router.get("/calendar/accounts")
def api_calendar_accounts(request: Request):
    """The requester's OWN connected calendars: [{key, slug, provider,
    address}], default first. Pass ``key`` back as ``?account=``."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    from neo.domain import calendars
    email = (_scope(request) or user.get("email") or "").strip().lower()
    try:
        accts = calendars.accounts_for(email or None)
    except Exception:  # noqa: BLE001
        log.warning("calendar accounts failed", exc_info=True)
        accts = []
    return JSONResponse({"accounts": [
        {"key": a.key, "slug": a.slug, "provider": a.protocol,
         "address": a.address} for a in accts],
        "connect": [] if accts else calendars.providers()})


@router.get("/calendar")
def api_calendar(request: Request, start: str = "", end: str = "",
                 tz: str = "America/Los_Angeles", account: str = ""):
    """The REQUESTER's own calendar over an arbitrary window (<= 62 days).

    /api/home carries only today and /api/meetings is [] for a member, so a
    member turn could not answer "what does my week look like" even for the
    person asking. Resolves through the caller's OWN connection, whichever
    app provides it (_own_calendar): with none, 409 + what to connect, never
    the primary's calendar. ``account`` picks one of several (see
    /api/calendar/accounts)."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    if not start or not end or not _window_ok(start, end):
        return JSONResponse(
            {"error": f"start and end required (ISO, start<end, <= {_CALENDAR_MAX_WINDOW_DAYS} days)"},
            status_code=400)
    if not _valid_tz(tz):
        return JSONResponse({"error": "unknown time zone"}, status_code=400)
    cal = _own_calendar(request, account or None)
    if cal is None:
        return _needs_calendar_connection(account or None)
    try:
        events = [_event_row(e) for e in cal.list_events(start, end, tz, top=250)]
    except Exception as e:  # noqa: BLE001
        log.warning("calendar failed err=%s", e)
        return JSONResponse({"error": "calendar_failed"}, status_code=502)
    return JSONResponse({"events": events, "time_zone": tz,
                         "account": cal.key, "provider": cal.protocol})


@router.post("/tasks/{task_number}/schedule/{row_id}/book")
async def api_schedule_book(task_number: int, row_id: int, request: Request):
    """Book one slot from a schedule card: creates the real calendar event
    (invites go out via Exchange) and flips the card meta to booked. The tap
    on Create invite IS the human confirmation — nothing books without it."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    # The meeting is booked on the TASK OWNER's own calendar, by the owner.
    # Someone the thread is shared with can see the card but not send invites
    # from the owner's calendar (or their own, on the owner's card).
    scope = _scope(request)
    g = None
    if scope is not None:
        owner = (task.get("owner_email") or "").strip().lower()
        if owner != scope and not (not owner and _is_primary_scope(scope)):
            return JSONResponse({"error": "not_authorized"}, status_code=403)
        g = _scoped_graph_client(request)
        if g is None:
            return JSONResponse({"error": "connect_ms_graph", "connect": "ms_graph"},
                                status_code=409)

    rows = base.list_vulcan_messages(task_number, since_id=row_id - 1)
    row = next((r for r in rows if r.get("id") == row_id), None)
    if not row or row.get("kind") != "draft":
        return JSONResponse({"error": "card_not_found"}, status_code=404)
    try:
        meta = json.loads(row.get("draft_meta_json") or "{}")
    except (ValueError, TypeError):
        meta = {}
    if (meta.get("type") or "").lower() != "schedule":
        return JSONResponse({"error": "not_a_schedule_card"}, status_code=400)
    if meta.get("booked"):
        return JSONResponse({"ok": True, "already": True, "meta": meta})

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    slot = (payload or {}).get("slot") or {}
    s_start, s_end = str(slot.get("start") or ""), str(slot.get("end") or "")
    if not s_start or not s_end:
        return JSONResponse({"error": "slot required"}, status_code=400)

    from neo.web import draft_gate
    with draft_gate.only_once(task_number, f"book-{row_id}") as free:
        # Two presses, one meeting: the second finds it being booked, or booked.
        if not free:
            return JSONResponse({"error": "already_booking"}, status_code=409)
        row = next((r for r in base.list_vulcan_messages(task_number, since_id=row_id - 1)
                    if r.get("id") == row_id), None)
        try:
            meta = json.loads((row or {}).get("draft_meta_json") or "{}")
        except (ValueError, TypeError):
            meta = {}
        if (meta.get("type") or "").lower() != "schedule":
            return JSONResponse({"error": "card_not_found"}, status_code=404)
        if draft_gate.gone_out(task_number, f"book-{row_id}", {"sent": meta.get("booked")}, ""):
            return JSONResponse({"ok": True, "already": True, "meta": meta})

        title = str(meta.get("title") or "Meeting")
        attendees = [a for a in (meta.get("attendees") or []) if isinstance(a, str)]
        try:
            import sys as _sys
            from neo.domain import ms_graph  # type: ignore
            if g is None:  # multi-user flag off: single tenant, today's client
                g = ms_graph.GraphClient()
            ev = await asyncio.to_thread(
                g.create_event,
                subject=title,
                start=s_start, end=s_end,
                attendees=attendees,
                body=str(meta.get("description") or ""),
                is_online_meeting=True,
            )
        except Exception as e:  # noqa: BLE001
            log.warning("schedule book failed task=%s err=%s", task_number, e)
            return JSONResponse({"error": "create_failed"}, status_code=502)

        meta["booked"] = {
            "start": s_start, "end": s_end,
            "event_id": ev.get("id"),
            "web_link": ev.get("webLink"),
            "join_url": ((ev.get("onlineMeeting") or {}).get("joinUrl")),
        }
        try:
            base.update_vulcan_draft_meta(row_id, json.dumps(meta))
        except AttributeError:
            import sqlite3 as _sq
            try:
                conn = _sq.connect(str(base.db_path), timeout=15)
                conn.execute(
                    "UPDATE vulcan_thread_messages SET draft_meta_json = ? WHERE id = ?",
                    (json.dumps(meta), row_id),
                )
                conn.commit(); conn.close()
            except _sq.Error:  # booked, but the card does not say so
                draft_gate.remember(task_number, f"book-{row_id}", "")
        try:
            base.append_vulcan_message(
                task_number=task_number, author="echo", source="vulcan", kind="message",
                body=f"📅 Booked **{title}** — invites sent to {', '.join(attendees) or 'no attendees'}.",
                now=int(time.time()),
            )
        except Exception:  # noqa: BLE001
            pass
        return JSONResponse({"ok": True, "meta": meta})


def _open_reply_drafts(base, task_number: int, source_draft_id: str) -> list[dict]:
    """Unsent reply drafts already spawned from the card ``source_draft_id``
    (newest first). Sent, scheduled and superseded drafts don't count: once a
    reply went out, the next tap starts a new one."""
    import sqlite3 as _sq

    conn = _sq.connect(str(base.db_path), timeout=15)
    try:
        rows = conn.execute(
            "SELECT id, draft_id, draft_meta_json FROM vulcan_thread_messages "
            "WHERE task_number = ? AND kind = 'draft' AND draft_meta_json LIKE ? "
            "ORDER BY id DESC",
            (task_number, '%"reply_to"%'),
        ).fetchall()
    finally:
        conn.close()
    out: list[dict] = []
    seen: set[str] = set()
    for row_id, did, raw in rows:
        if not did or did in seen:
            continue
        seen.add(did)
        try:
            meta = json.loads(raw or "{}")
        except (ValueError, TypeError):
            continue
        if meta.get("reply_to") != source_draft_id:
            continue
        if meta.get("sent") or meta.get("scheduled_at") or meta.get("superseded_by"):
            continue
        out.append({"row_id": row_id, "draft_id": did, "meta": meta})
    return out


@router.post("/tasks/{task_number}/drafts/{draft_id}/reply")
async def api_draft_reply(task_number: int, draft_id: str, request: Request):
    """Reply / Reply-all / Forward from a rendered email card (the owner's split
    button). Fully deterministic: Exchange computes the recipient
    set and quoted chain via createReply/createReplyAll/createForward — the
    model types nothing. Appends a fresh editable draft card to the thread."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny
    denied = _guest_may_not_send(base, request)
    if denied is not None:
        return denied

    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    mode = str((payload or {}).get("mode") or "reply").lower()
    endpoint = {
        "reply": "createReply",
        "reply_all": "createReplyAll",
        "forward": "createForward",
    }.get(mode)
    if not endpoint:
        return JSONResponse({"ok": False, "error": "bad_mode"}, status_code=400)

    src = base.get_vulcan_draft(task_number, draft_id)
    if not src:
        return JSONResponse({"ok": False, "error": "card_not_found"}, status_code=404)
    try:
        src_meta = json.loads(src.get("draft_meta_json") or "{}")
    except (ValueError, TypeError):
        src_meta = {}
    mid = str(
        src_meta.get("native_message_id") or src_meta.get("message_id")
        or src_meta.get("draft_id") or ""
    ).strip()
    if not mid or mid.startswith(("emailreply-", "cal-", "draft-", "web-", "slack-", "teams-", "buffer-", "triage-src-")):
        return JSONResponse({"ok": False, "error": "not_a_mailbox_message"}, status_code=400)

    # ONE reply draft per email card: repeated taps must not
    # start new ones. Each tap used to call createReply again and
    # append another detached card. Now a tap first looks for the open reply
    # this card already spawned: same mode -> hand that card back untouched;
    # a different mode (Reply -> Reply all) -> replace it with the new
    # recipient set, carrying over anything already typed.
    prior = _open_reply_drafts(base, task_number, draft_id)
    carry_body = ""
    for p in prior:
        if p["meta"].get("reply_mode") == mode:
            return JSONResponse({
                "ok": True, "draft_id": p["draft_id"], "row_id": p["row_id"],
                "reused": True,
            })
    for p in prior:
        carry_body = carry_body or str(p["meta"].get("body") or "").strip()

    try:
        import urllib.parse as _up
        from .tasks import _owner_graph_clients

        def _create(g, from_mid: str) -> dict:
            return g._graph_call(
                "POST", f"/me/messages/{_up.quote(from_mid, safe='')}/{endpoint}"
            ) or {}

        def _graph_work_one(g):
            try:
                created = _create(g, mid)
            except Exception:  # noqa: BLE001 — stale id (e.g. a SENT card
                # whose pre-send draft id was consumed). Reply to the NEWEST
                # message in the card's conversation instead — which is also
                # correct reply etiquette (the chain stays complete).
                conv = str(src_meta.get("conversation_key") or "").strip()
                if not conv:
                    raise
                msgs = [m for m in g.list_conversation(conv) if not m.get("isDraft")]
                if not msgs:
                    raise
                created = _create(g, msgs[-1].get("id"))
            rid = created.get("id")
            if not rid:
                raise RuntimeError(f"{endpoint} returned no id")
            return rid, g.get_mail(rid)

        def _graph_work():
            # The source message lives in whichever mailbox its card was
            # drafted from: the task owner's own (from-me inbox replies) or
            # the legacy default. Try each; keep the client that resolved it
            # so the follow-up PATCH hits the same mailbox.
            last_err: Exception | None = None
            for _g in _owner_graph_clients(dict(task)):
                try:
                    return (*_graph_work_one(_g), _g)
                except Exception as e:  # noqa: BLE001
                    last_err = e
            raise last_err if last_err else RuntimeError("no graph client")

        # Off the event loop: 2-3 Graph roundtrips must never stall the server.
        rid, d, g = await asyncio.to_thread(_graph_work)
        if mode != "forward":
            # A REPLY starts with a BLANK body: the card
            # renders the chain via its collapsible trail, and Neo's reply
            # drafts have always sent typed-text-only (threading rides the
            # headers). Graph's createReply pre-fills the quoted chain — blank
            # it on the real draft too so the card and Outlook agree.
            # Forwards keep the original content by definition.
            await asyncio.to_thread(g.update_draft, rid, body=carry_body)
            d["body"] = {"contentType": "text", "content": carry_body}
        # Retire the reply this one replaces (mode switch): its mailbox draft
        # and its card both go, so exactly one reply card stays open.
        for p in prior:
            try:
                await asyncio.to_thread(g.delete_message, p["draft_id"])
            except Exception as e:  # noqa: BLE001 — card still retires
                log.warning("card-reply: old draft delete failed task=%s err=%s",
                            task_number, e)
    except Exception as e:  # noqa: BLE001
        log.warning("card-reply failed task=%s mode=%s err=%s", task_number, mode, e)
        return JSONResponse({"ok": False, "error": "graph_failed"}, status_code=502)

    def _addrs(k):
        return [((r.get("emailAddress") or {}).get("address"))
                for r in (d.get(k) or [])
                if ((r.get("emailAddress") or {}).get("address"))]
    b = d.get("body") or {}
    text = (
        _html_to_text(b.get("content") or "")
        if (b.get("contentType") or "").lower() == "html"
        else (b.get("content") or "").strip()
    )
    meta = {
        "type": "email",
        "draft_id": rid,
        "subject": d.get("subject") or "",
        "to": _addrs("toRecipients"),
        "cc": _addrs("ccRecipients"),
        "body": text,
        "send_as": "user",
        "conversation_key": (d.get("conversationId") or "").strip() or None,
        "reply_mode": mode,
        # The card this reply answers: the SPA renders the reply directly
        # under it, and the next tap on that card reuses this draft.
        "reply_to": draft_id,
    }
    if prior:
        meta["supersedes"] = [p["draft_id"] for p in prior]
        for p in prior:
            base.delete_vulcan_draft(task_number, p["draft_id"])
    row_id = base.append_vulcan_message(
        task_number=task_number, author="echo", source="vulcan",
        kind="draft", draft_id=rid, draft_meta_json=json.dumps(meta),
        now=int(time.time()),
    )
    return JSONResponse({"ok": True, "draft_id": rid, "row_id": row_id})


#: Card fields that decide where or as whom a draft goes.
_NOT_FOR_A_TURN = {"channel", "channels", "send_as", "send_via", "video_provider"}


@router.patch("/tasks/{task_number}/drafts/{draft_id}")
@_invalidates_draft_status
async def api_draft_edit(task_number: int, draft_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny
    denied = _guest_may_not_send(base, request)
    if denied is not None:
        return denied

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    by_turn = card_seen.is_turn(request)
    if by_turn and _NOT_FOR_A_TURN & set(payload):
        # The tap on Send vouches for the text and the people it displayed, not
        # for these. A new card shows them.
        return JSONResponse(
            {"ok": False, "error": "emit_a_new_card",
             "detail": "Where and as whom a draft is sent is changed by emitting the card again."},
            status_code=403)
    held = base.get_scheduled_draft_send(task_number, draft_id)
    wrote: dict = {}

    outcome = _update_task_draft(
        store=store, task=task, draft_id=draft_id, fields=payload, wrote=wrote,
    )
    if wrote and not by_turn:
        card_seen.edited(request, user, task, wrote["before"], wrote["after"])
    if wrote and card_state.say_queued_stays(
            base, task_number, _row_meta(wrote["before"]), _row_meta(wrote["after"])):
        outcome["queued_unchanged"] = True
    if wrote and held and held["status"] == "pending":
        # The yes was to the card as it was. Whoever edits it, also the person
        # who gave it, it takes another press on Schedule.
        by = held["created_by"] or ""
        was, now = [await asyncio.to_thread(card_seen.digest, task, wrote[k], by)
                    for k in ("before", "after")]
        if was != now:
            cancel_changed_send(base, task_number, draft_id)
            outcome["schedule_canceled"] = True
    if "error" in outcome:
        status = outcome.pop("status", 400)
        # draft_not_found stays a 404; update_failed carries its own status.
        return JSONResponse({"ok": False, **outcome}, status_code=status)
    return JSONResponse(outcome)


# ---------------------------------------------------------------------------
# 5c. DELETE /api/tasks/{task_number}/drafts/{draft_id} — discard a draft
# ---------------------------------------------------------------------------
#
# Removes the draft card from the thread and deletes the backing Outlook draft
# (if provider-backed) so it doesn't linger in the mailbox. Nothing was sent.


@router.delete("/tasks/{task_number}/drafts/{draft_id}")
@_invalidates_draft_status
def api_draft_discard(task_number: int, draft_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=draft_id)
    if _deny is not None:
        return _deny
    denied = _guest_may_not_send(base, request)
    if denied is not None:
        return denied

    # A post already queued outside would still go out after its card is gone, so
    # discarding takes it back: that is not everybody's to do.
    from neo.web.task_lifecycle import still_waiting
    meta = _card_meta(base, task_number, draft_id)
    if meta.get("buffer_post_ids") and still_waiting(meta.get("buffer_due_at")):
        denied = _queued_post_denial(request, user, meta)
        if denied is not None:
            return denied

    outcome = _discard_task_draft(
        store=store, task=task, draft_id=draft_id,
        clicker=(user.get("email") or "").strip().lower() or None)
    if "error" in outcome:
        status = outcome.pop("status", 400)
        return JSONResponse({"ok": False, **outcome}, status_code=status)
    return JSONResponse(outcome)


# ---------------------------------------------------------------------------
# 6. POST /api/tasks/{task_number}/actions/{action_id}/confirm
# ---------------------------------------------------------------------------


@router.post("/tasks/{task_number}/actions/{action_id}/confirm")
def api_action_confirm(task_number: int, action_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, action_id=action_id)
    if _deny is not None:
        return _deny
    denied = _guest_may_not_send(base, request)
    if denied is not None:
        return denied

    outcome = _confirm_task_action(store=store, task=task, action_id=action_id,
                                   who=user.get("email"))
    if "error" in outcome:
        status = outcome.pop("status", 400)
        return JSONResponse({"ok": False, **outcome}, status_code=status)
    return JSONResponse(outcome)


@router.post("/tasks/{task_number}/actions/{action_id}/dismiss")
def api_action_dismiss(task_number: int, action_id: str, request: Request):
    """Decline a confirm card (the share-proposal card had
    only CONFIRM — no way to say no). Stamps ``dismissed`` into the card's
    meta so it renders as declined and never executes; the underlying action
    is simply not performed."""
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, action_id=action_id)
    if _deny is not None:
        return _deny
    denied = _guest_may_not_send(base, request)
    if denied is not None:
        return denied

    import sqlite3 as _sq

    conn = _sq.connect(str(base.db_path), timeout=15)
    try:
        row = conn.execute(
            "SELECT id, draft_meta_json FROM vulcan_thread_messages "
            "WHERE task_number = ? AND action_id = ? AND kind = 'action_confirm'",
            (task_number, action_id),
        ).fetchone()
        if not row:
            return _not_found("action_not_found")
        try:
            meta = json.loads(row[1] or "{}")
        except (ValueError, TypeError):
            meta = {}
        if meta.get("dismissed"):
            return JSONResponse({"ok": True, "action_id": action_id, "dismissed": True})
        # A post held for this card: close it too, or the link in the message
        # about it would still let it out.
        held = base.get_pending_approval(action_id)
        if held and held.get("task_number") == task_number:
            if not base.resolve_pending_approval(
                    action_id, "denied", (user.get("email") or "").strip().lower(),
                    int(time.time())):
                now = (base.get_pending_approval(action_id) or {}).get("status")
                if now in ("approved", "posted"):
                    return JSONResponse(
                        {"ok": False, "error": "already_confirmed",
                         "detail": "This was approved already, so it can't be declined."},
                        status_code=409)
        meta["dismissed"] = True
        meta["dismissed_by"] = (user.get("email") or "").strip().lower()
        done = conn.execute(
            "UPDATE vulcan_thread_messages SET draft_meta_json = ? "
            "WHERE id = ? AND COALESCE(confirmed, 0) = 0",
            (json.dumps(meta), row[0]),
        ).rowcount
        conn.commit()
        if not done:
            return JSONResponse(
                {"ok": False, "error": "already_confirmed",
                 "detail": "This was approved already, so it can't be declined."},
                status_code=409)
    finally:
        conn.close()
    return JSONResponse({"ok": True, "action_id": action_id, "dismissed": True})


# ---------------------------------------------------------------------------
# POST /api/tasks/{task_number}/secret/{card_id} — submit a SECRET_CARD value
# ---------------------------------------------------------------------------
#
# The inline vault card: the owner types a credential (OAuth client id/secret, an
# API key, a login) STRAIGHT into the card and it POSTs the value here. THIS
# server code writes it to the card's allowlisted target — the value never
# re-enters the language model's context; it is never stored in a message,
# echoed back, or logged. Only a redacted confirmation is persisted.
#
# Security: the TARGET is read from the SERVER-STORED card descriptor, never
# from the request body, so a tampered client can't redirect the write to an
# arbitrary path. Restricted to the primary user.


@router.post("/tasks/{task_number}/secret/{card_id}")
async def api_secret_submit(task_number: int, card_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    _deny = _card_audience_403(base, task_number, user, draft_id=card_id)
    if _deny is not None:
        return _deny

    scope = _scope(request)
    row = base.get_vulcan_secret_card(task_number, card_id)
    if not row:
        return JSONResponse({"ok": False, "error": "card_not_found"}, status_code=404)
    try:
        meta = json.loads(row.get("draft_meta_json") or "{}")
    except (ValueError, TypeError):
        meta = {}
    target = meta.get("target") or {}

    # Who may save. The primary user may save any card type, as before. A
    # non-guest MEMBER the thread is shared with may save a VAULT card only
    # (dropping a login into a thread they were
    # shared on). The entry lands in the THREAD OWNER's vault, so it is the
    # owner's credential, not the member's. creds_file / env targets write
    # host-level files and stay primary-only.
    vault_owner = ""
    if scope is not None and not _is_primary_scope(scope):
        if (target.get("kind") or "") != "vault":
            return JSONResponse({"ok": False, "error": "not_authorized"}, status_code=403)
        try:
            role = ((base.get_user(scope) or {}).get("role") or "").strip().lower()
        except Exception:  # noqa: BLE001 — a broken lookup must not open the gate
            role = "guest"
        if role == "guest":
            return JSONResponse({"ok": False, "error": "not_authorized"}, status_code=403)
        # A legacy NULL-owner task is the primary user's, and "" is how the
        # vault spells primary-owned.
        vault_owner = (task.get("owner_email") or "").strip().lower()
    fields = meta.get("fields") or []
    declared = {
        str(f.get("key")): f
        for f in fields
        if isinstance(f, dict) and f.get("key")
    }

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "invalid_body"}, status_code=400)
    supplied = body.get("values") if isinstance(body, dict) else None
    if not isinstance(supplied, dict) or not supplied:
        return JSONResponse({"ok": False, "error": "no_values"}, status_code=400)

    # Only accept keys the card declared; enforce required, non-empty fields.
    values: dict[str, str] = {}
    for key, spec in declared.items():
        raw = supplied.get(key)
        val = "" if raw is None else str(raw)
        if not val and not spec.get("optional"):
            return JSONResponse(
                {"ok": False, "error": "missing_field", "field": key},
                status_code=400,
            )
        if val:
            values[key] = val
    if not values:
        return JSONResponse({"ok": False, "error": "no_values"}, status_code=400)

    # Trusted server-side writer. NOTE: no value is logged in this block.
    try:
        import sys as _sys
        if _REPO_DIR not in _sys.path:
            _sys.path.insert(0, _REPO_DIR)
        from neo.core.secret_write import apply_secret, SecretWriteError  # type: ignore
    except Exception as exc:  # noqa: BLE001
        log.warning("secret-card writer import failed task=%s err=%s", task_number, exc)
        return JSONResponse({"ok": False, "error": "writer_unavailable"}, status_code=500)

    from neo.domain import org_apps  # noqa: WPS433
    try:
        for_apps = meta.get("for_apps")     # None: no credential file, or an old card
        with (contextlib.nullcontext() if for_apps is None
              else org_apps.still_using_credential(
                  for_apps, str(target.get("file") or "").strip())):
            summary = apply_secret(target, values, vault_owner=vault_owner)
    except org_apps.DeletedMeanwhile:
        # Saved now, it would wait for whoever registers that name next.
        return JSONResponse({"ok": False, "error": "The app this was for has been deleted. "
                             "Nothing was saved."}, status_code=409)
    except org_apps.TakenMeanwhile:
        return JSONResponse({"ok": False, "error": "An app added after this card was made uses "
                             "that name. Nothing was saved. Ask Neo for a new card."},
                            status_code=409)
    except sqlite3.Error:
        return JSONResponse({"ok": False, "error": "Neo's database is busy. Nothing was saved. "
                             "Try again in a minute."}, status_code=503)
    except SecretWriteError as exc:
        # Safe to surface — SecretWriteError messages never contain a value.
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception:  # noqa: BLE001 — never let the value reach a log line
        log.warning("secret-card write failed task=%s card=%s", task_number, card_id)
        return JSONResponse({"ok": False, "error": "write_failed"}, status_code=500)

    base.confirm_vulcan_secret(task_number, card_id)
    title = str(meta.get("title") or "credential")
    try:
        base.append_vulcan_message(
            task_number=task_number, author="echo", source="vulcan",
            kind="message",
            body=f"🔐 {title} saved. {summary} — it went straight to disk; "
                 f"I never saw the value.",
            now=int(time.time()),
        )
    except Exception:  # noqa: BLE001
        pass
    # The key drop unblocks whatever Neo was mid-flight on — resume the task
    # automatically (same principle as the reconnect auto-resume) instead of
    # leaving "saved" as a dead end.
    _secret_auto_resume(request.app, store, task, title,
                        (user.get("email") or "").strip().lower() or None)
    return JSONResponse({"ok": True, "card_id": card_id, "confirmed": True})


def _secret_auto_resume(app, store, task: dict, title: str, who: str | None) -> None:
    """Wake the task after a secret card is saved. Neo's own wake: author
    'reminder', principal = the person who submitted the card (multi-user
    phase 2). It used to post with no author, which the composer recorded
    as the task OWNER having typed it."""
    try:
        from .tasks import _run_composer_message
        _run_composer_message(
            app=app, store=store, task=task,
            body=(f"[auto] {title} is saved and in place. Continue where you "
                  f"left off — do NOT ask for the credential again."),
            origin="reminder", author="reminder",
            principal=(who or (task.get("owner_email") or "").strip().lower() or None),
        )
    except Exception:  # noqa: BLE001
        log.warning("secret auto-resume failed task=%s", task.get("task_number"), exc_info=True)


# ---------------------------------------------------------------------------
# GET /api/skills — Neo's skill layer for the React Skills surface (B3)
# ---------------------------------------------------------------------------
#
# Skills are Neo's per-user behavior memory (neo/core/skills_loader.py):
# YAML-frontmatter markdown under skills/ that composes into the spawn prompt.
# This exposes them as JSON so the React app can SHOW what Neo knows about
# the user (and which skills are toggled off via the existing
# skills_disabled gate). Read-only here; the on/off toggle stays on the
# existing /skills form POST so there is one write path.


def _skill_summary(body: str, *, limit: int = 200) -> str:
    """First meaningful line(s) of a skill body, for a card preview."""
    for line in (body or "").splitlines():
        s = line.strip()
        if s and not s.startswith("#") and not s.startswith("==="):
            return s[:limit]
    return ""


@router.get("/skills")
def api_skills(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    email = (user.get("email") or "").strip()

    # Lazy import, kept local so a skills
    # import hiccup can never break module load for the rest of /api.
    try:
        from neo.core.skills_loader import iter_skills, skill_user_for
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("skills_loader import failed: %s", exc)
        return JSONResponse({"skills": [], "user": None, "error": "skills_unavailable"})

    slug = skill_user_for(email)
    skills = iter_skills(user=slug)

    store = _scoped_store(request)
    try:
        disabled = store.list_disabled_skills(email) if email else set()
    except Exception:
        disabled = set()

    out = []
    for s in skills:
        out.append({
            "name": s.name,
            "title": s.title or s.name,
            "scope": s.scope,                 # "global" | "user"
            "user": s.user,
            "applies_to": s.applies_to or ["*"],
            "priority": s.priority,
            "enabled": bool(s.enabled and s.name not in disabled),
            "disabled_by_user": s.name in disabled,
            "summary": _skill_summary(s.body),
            "body": s.body,
        })
    return JSONResponse({"skills": out, "user": slug})


# ---------------------------------------------------------------------------
# GET /api/home — at-a-glance dashboard for the React landing surface
# ---------------------------------------------------------------------------
#
# Mirrors the server-rendered Home view (routes/home.py): both call
# ``neo_aggregator.home_summary`` so the JSON the SPA consumes is the exact
# same shape the Jinja home.html renders (counts + recent-activity list +
# per-source error annotations). Read-only; no new data source.


# ---------------------------------------------------------------------------
# Per-source gatherers + the source-health envelope
# ---------------------------------------------------------------------------
#
# Home renders its panels from nine independent fetches and nothing ever
# joined them, so "this client's usage fell AND they filed three tickets this
# week" was a sentence no code path could reach — the two facts never met in
# one place. ``GET /api/home/snapshot`` (below) is that meeting point.
#
# Each gatherer returns ``(payload, health)``. ``payload`` is EXACTLY the JSON
# body the single-source endpoint has always returned — those endpoints are
# now thin wrappers over these — so the snapshot composes ONE scoping path
# instead of a second copy that drifts out of step. That matters: a naive
# merge would need its own copy of the triage-item ownership checks. Sharing the
# code means any change to them in /api/triage lands in the snapshot at the
# same moment.
#
# ``health`` is ``{ok, stale_secs, error}``, and it is the actual bug this
# fixes: a timed-out /api/home returns ``tasks_in_flight: 0``, which is
# INDISTINGUISHABLE from a genuinely empty queue. The user sees a confident
# zero when the truth is "we could not find out" — and every count on Home has
# that property today. A source that failed now says so.


def _health_ok(stale_secs: int = 0) -> dict[str, Any]:
    return {"ok": True, "stale_secs": int(stale_secs), "error": None}


def _health_failed(error: str, stale_secs: int | None = None) -> dict[str, Any]:
    """A source that could not be refreshed.

    ``stale_secs`` is set when we are still serving real (just older) data for
    it, and None when we have nothing — in which case the payload's zeros are
    placeholders, not counts.
    """
    return {"ok": False, "stale_secs": stale_secs, "error": error}


def _home_degraded() -> dict[str, Any]:
    """The zero-filled shape /api/home has always degraded to on timeout. The
    snapshot reuses it as a placeholder, but there it rides an ``ok: false``
    envelope, so those zeros can no longer be read as real counts."""
    return {
        "tasks_in_flight": 0, "drafts_pending": 0, "meetings_today": 0,
        "new_since_triage": 0, "recent": [], "meetings": [],
        "task_errors": {"home": "timed out gathering data"},
    }


async def _source_home(request: Request) -> tuple[dict[str, Any], dict[str, Any]]:
    # Lazy import: keep neo_aggregator out of module-load so an aggregator
    # import hiccup can't break the rest of /api (same posture as /skills).
    from ..neo_aggregator import home_summary_cached as home_summary

    user = _user_from_session(request) or {}
    store = _scoped_store(request)
    email = (user.get("email") or "").strip()
    # home_summary does a LIVE calendar fetch (slow, blocking I/O). Run it OFF
    # the event loop — otherwise it froze every other request while it ran, and
    # since Home is the default page that hung the whole app. Bounded so a slow
    # calendar can't hang Home either; partial data degrades gracefully.
    try:
        summary = await asyncio.wait_for(
            asyncio.to_thread(home_summary, store=store, user_email=email),
            timeout=12,
        )
    except asyncio.TimeoutError:
        return _home_degraded(), _health_failed("timed out gathering data")
    return summary, _health_ok()


@router.get("/home")
async def api_home(request: Request):
    if not _user_from_session(request):
        return _unauth()
    payload, _health = await _source_home(request)
    return JSONResponse(payload)


# ---------------------------------------------------------------------------
# GET /api/meetings — today's calendar, full detail, for the Home widget
# ---------------------------------------------------------------------------
#
# The Home tile only had a COUNT; the widget needs the actual meetings: start/
# end times, participants (with response state), the video-conference join
# URL, and the notes/body preview — plus the task_number of the meeting-prep
# thread (created by the triage calendar scan) so a row clicks through into
# its thread. Live Graph fetch, cached briefly so Home revalidation doesn't
# hammer the calendar.

# ``who`` is the viewer the cached day belongs to: the widget shows each
# person their OWN calendar, so a hit for someone else is a miss.
_MEETINGS_CACHE: dict = {"at": 0.0, "data": None, "who": ""}
_MEETINGS_CACHE_TTL = 120  # seconds


def _fetch_today_meetings(base_store, client=None, can_see=None) -> list[dict]:
    """Today's events from ``client`` (the viewer's own Graph client; the
    default client only on the single-tenant flag-off path). ``can_see(n)``
    filters the prep-thread link: a meeting shared with someone else has the
    same iCalUId, and their thread is not this viewer's to be pointed at."""
    import datetime as _dt
    import sys as _sys
    from zoneinfo import ZoneInfo

    from neo.domain.ms_graph import GraphClient  # noqa: WPS433

    tz = ZoneInfo("America/Los_Angeles")
    day0 = _dt.datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    day1 = day0 + _dt.timedelta(days=1)
    events = (client if client is not None else GraphClient()).list_calendar_events(
        start=day0.astimezone(_dt.timezone.utc).isoformat(),
        end=day1.astimezone(_dt.timezone.utc).isoformat(),
        top=50,
    )

    def _epoch_ms(part: dict | None) -> int | None:
        # Graph calendarView returns naive UTC "2026-07-14T17:00:00.0000000".
        raw = (part or {}).get("dateTime") or ""
        if not raw:
            return None
        try:
            raw = raw.split(".")[0]  # trim 7-digit fraction fromisoformat rejects
            return int(_dt.datetime.fromisoformat(raw)
                       .replace(tzinfo=_dt.timezone.utc).timestamp() * 1000)
        except (ValueError, TypeError):
            return None

    out: list[dict] = []
    for ev in events or []:
        if not isinstance(ev, dict) or ev.get("isCancelled") or ev.get("isAllDay"):
            continue
        subject = (ev.get("subject") or "").strip()
        if not subject:
            continue
        eid = ev.get("iCalUId") or ev.get("id") or ""
        attendees = []
        for a in ev.get("attendees") or []:
            addr = (a.get("emailAddress") or {}) if isinstance(a, dict) else {}
            if not addr.get("address"):
                continue
            attendees.append({
                "name": addr.get("name") or addr.get("address"),
                "email": addr.get("address"),
                "response": ((a.get("status") or {}).get("response") or "none"),
            })
        join_url = ((ev.get("onlineMeeting") or {}).get("joinUrl")
                    or ev.get("onlineMeetingUrl") or None)
        task_number = None
        try:
            task_number = base_store.find_meeting_task(eid) if eid else None
            if task_number is not None and can_see is not None and not can_see(task_number):
                task_number = None
        except Exception:  # noqa: BLE001
            task_number = None
        out.append({
            "id": eid,
            "title": subject,
            "start": _epoch_ms(ev.get("start")),
            "end": _epoch_ms(ev.get("end")),
            "organizer": ((ev.get("organizer") or {}).get("emailAddress") or {}).get("address"),
            "attendees": attendees,
            "join_url": join_url,
            # RSVP support: the Graph event id (iCalUId
            # can't drive /accept), my current response, and whether I'm the
            # organizer (organizers can't RSVP their own event).
            "event_id": ev.get("id") or None,
            "my_response": ((ev.get("responseStatus") or {}).get("response") or "none"),
            "is_organizer": bool(ev.get("isOrganizer")),
            "notes": (ev.get("bodyPreview") or "").strip()[:600] or None,
            "location": ((ev.get("location") or {}).get("displayName") or "").strip() or None,
            "web_link": ev.get("webLink") or None,
            "task_number": task_number,
        })
    out.sort(key=lambda m: m.get("start") or 0)
    return out


@router.get("/phone")
def api_phone_get(request: Request):
    """The signed-in user's phone connection: their Neo number (if claimed),
    primary callback number, and allowed-caller list."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = request.app.state.store
    base = getattr(store, "_base", store)
    cfg = (base.get_user_settings(user.get("email")) or {}).get("phone") or {}
    return JSONResponse({
        "echo_number": cfg.get("echo_number"),
        "callback_number": cfg.get("callback_number"),
        "allowed_callers": cfg.get("allowed_callers") or [],
    })


@router.patch("/phone")
async def api_phone_patch(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    store = request.app.state.store
    base = getattr(store, "_base", store)
    email = user.get("email")
    settings = base.get_user_settings(email) or {}
    cfg = settings.get("phone") or {}
    if "callback_number" in payload:
        cfg["callback_number"] = str(payload.get("callback_number") or "").strip() or None
    if "allowed_callers" in payload:
        raw = payload.get("allowed_callers")
        cfg["allowed_callers"] = [str(x).strip() for x in raw if str(x).strip()] if isinstance(raw, list) else []
    base.set_user_settings(email, {"phone": cfg}, now=int(time.time()))
    return JSONResponse({"ok": True, "phone": cfg})


@router.get("/phone/available")
async def api_phone_available(request: Request, area_code: str = ""):
    """Search purchasable Neo numbers by US area code (Twilio inventory)."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    if not (area_code.isdigit() and len(area_code) == 3):
        return JSONResponse({"error": "area_code must be 3 digits"}, status_code=400)

    def _search():
        import os as _os, urllib.request as _ur, base64 as _b64, json as _json
        _neo_paths.load_env()
        sid, tok = _os.environ["TWILIO_ACCOUNT_SID"], _os.environ["TWILIO_AUTH_TOKEN"]
        req = _ur.Request(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/AvailablePhoneNumbers/US/Local.json?AreaCode={area_code}&VoiceEnabled=true&PageSize=8")
        req.add_header("Authorization", "Basic " + _b64.b64encode(f"{sid}:{tok}".encode()).decode())
        return _json.load(_ur.urlopen(req, timeout=20))
    try:
        d = await asyncio.to_thread(_search)
    except Exception as e:  # noqa: BLE001
        log.warning("phone available search failed: %s", e)
        return JSONResponse({"error": "twilio_failed"}, status_code=502)
    return JSONResponse({"numbers": [
        {"number": n.get("phone_number"), "friendly": n.get("friendly_name"),
         "locality": n.get("locality") or "", "region": n.get("region") or ""}
        for n in d.get("available_phone_numbers", [])
    ]})


@router.post("/phone/claim")
async def api_phone_claim(request: Request):
    """Purchase the chosen number (a paid monthly number on the org Twilio
    account), point it at the voice webhook, and bind it to this user. The
    tap in the UI is the purchase consent."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    number = str((payload or {}).get("number") or "").strip()
    if not number.startswith("+"):
        return JSONResponse({"error": "number required (E.164)"}, status_code=400)

    def _buy():
        import os as _os, urllib.request as _ur, urllib.parse as _up, base64 as _b64, json as _json
        _neo_paths.load_env()
        sid, tok = _os.environ["TWILIO_ACCOUNT_SID"], _os.environ["TWILIO_AUTH_TOKEN"]
        # Voice URL: the live tunnel host Twilio currently uses for the main line.
        req0 = _ur.Request(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/IncomingPhoneNumbers.json?PageSize=5")
        req0.add_header("Authorization", "Basic " + _b64.b64encode(f"{sid}:{tok}".encode()).decode())
        existing = _json.load(_ur.urlopen(req0, timeout=20)).get("incoming_phone_numbers", [])
        voice_url = next((n.get("voice_url") for n in existing if n.get("voice_url")), None)
        if not voice_url:
            raise RuntimeError("no template voice_url on the account")
        data = _up.urlencode({"PhoneNumber": number, "VoiceUrl": voice_url, "VoiceMethod": "POST"}).encode()
        req = _ur.Request(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/IncomingPhoneNumbers.json", data=data)
        req.add_header("Authorization", "Basic " + _b64.b64encode(f"{sid}:{tok}".encode()).decode())
        return _json.load(_ur.urlopen(req, timeout=30))
    try:
        bought = await asyncio.to_thread(_buy)
    except Exception as e:  # noqa: BLE001
        log.warning("phone claim failed number=%s err=%s", number, e)
        return JSONResponse({"error": "purchase_failed"}, status_code=502)

    store = request.app.state.store
    base = getattr(store, "_base", store)
    email = user.get("email")
    settings = base.get_user_settings(email) or {}
    cfg = settings.get("phone") or {}
    cfg["echo_number"] = bought.get("phone_number") or number
    base.set_user_settings(email, {"phone": cfg}, now=int(time.time()))
    log.info("phone claim: %s -> %s", email, cfg["echo_number"])
    return JSONResponse({"ok": True, "echo_number": cfg["echo_number"]})


def stop_task_run(base, task_number: int, task: dict, who: str) -> int:
    """THE Stop path, shared by the Stop button (POST /tasks/{n}/stop) and
    the mid-turn responder (neo/web/mid_turn_responder.py) when the user
    types "stop" into a running thread. Kills the task's worker processes,
    clears the in-flight marker, posts the stop note and marks the task
    done. Returns how many processes were signalled. The caller has already
    checked access."""
    killed = 0
    try:
        from .tasks import _resolve_workspace
        import subprocess as _sp
        import signal as _sig
        import os as _os
        ws = str(_resolve_workspace(dict(task)))
        out = _sp.run(["pgrep", "-f", ws], capture_output=True, text=True, timeout=10)
        for pid_s in (out.stdout or "").split():
            try:
                pid = int(pid_s)
                if pid == _os.getpid():
                    continue
                try:
                    _os.killpg(pid, _sig.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    _os.kill(pid, _sig.SIGTERM)
                killed += 1
            except Exception:  # noqa: BLE001
                continue
    except Exception as e:  # noqa: BLE001
        log.warning("task stop: worker kill failed task=%s err=%s", task_number, e)

    # Clear the in-flight marker too, not just the killed process — otherwise
    # a restart/drain between now and the next turn finds this row and
    # resume_inflight() silently re-dispatches the exact turn the user just
    # stopped (neo/web/session_worker.py:resume_inflight, see the
    # inflight_turns table in neo/core/storage.py).
    try:
        base.clear_turn_inflight(task_number)
    except Exception as e:  # noqa: BLE001
        log.warning("task stop: clear_turn_inflight failed task=%s err=%s", task_number, e)

    now = int(time.time())
    base.append_vulcan_message(
        task_number=task_number, author="echo", source="vulcan", kind="message",
        body=f"⏹ Run stopped by {who}. Nothing will auto-respawn; message me to pick the work back up.",
        now=now,
    )
    base.update_task(task_number, status="done", now=now)
    log.info("task stop: task=%s killed=%d by=%s", task_number, killed, who)
    return killed


@router.post("/tasks/{task_number}/stop")
def api_task_stop(task_number: int, request: Request):
    """Stop a running turn NOW. Kills the task's worker processes, marks the task done, and
    posts a stop note — which also masks the unanswered message from the
    recovery reaper so nothing silently respawns."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()

    who = (user.get("email") or "you").split("@")[0]
    killed = stop_task_run(base, task_number, dict(task), who)
    return JSONResponse({"ok": True, "killed": killed})


@router.get("/tasks/{task_number}/workers")
def api_task_workers(task_number: int, request: Request):
    """Visibility into what's actually running this thread right now.
    Reuses the same process-identity scan the reaper and the Stop button key
    off of, so what this reports is exactly what Stop would kill —
    ``scan_failed`` means the /proc scan itself couldn't run (never treat
    that as "no workers"), empty ``workers`` means none are running."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    # Per-step wall time (a 4.2 s poll at 20:16Z with no cause in
    # any log). One INFO line names every step when the total is slow.
    steps: dict = {}
    t_all = t = time.perf_counter()

    def _lap(name: str) -> None:
        nonlocal t
        now_ = time.perf_counter()
        steps[name] = steps.get(name, 0.0) + (now_ - t) * 1000.0
        t = now_

    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    _lap("get_task")
    if not task or not _can_access(task, request):
        return _not_found()

    from .tasks import _live_worker_ages
    _lap("access")
    ages = _live_worker_ages(task_number)
    _lap("proc_scan")
    inflight = None
    try:
        inflight = base.get_turn_inflight(task_number)
    except Exception:  # noqa: BLE001
        pass
    _lap("inflight")
    # The worker panel: turn + detach jobs + background Pane
    # Pilot runs for THIS task, each a tile. Additive: the fields above are
    # unchanged for older callers. A failure here never hides scan_failed.
    items: list = []
    items_error = None
    try:
        from neo.core import task_workers as _tw
        workspace = _resolve_workspace(dict(task))
        roots = _tw.default_job_roots()
        _lap("roots")
        pilots = _task_pilot_runs(task_number, request)
        _lap("pilot_runs")
        items = _tw.collect(
            dict(task), ages=ages, inflight=inflight,
            workspace=workspace, extra_roots=roots, pilot_runs=pilots)
        _lap("collect")
    except Exception as e:  # noqa: BLE001 — the panel must not take the route down
        _lap("collect")
        log.warning("task workers: items failed task=%s err=%r", task_number, e)
        items_error = "items_unavailable"
    total = (time.perf_counter() - t_all) * 1000.0
    if total > _WORKERS_SLOW_LOG_MS:
        log.info("task workers slow: task=%s total_ms=%d items=%d %s", task_number,
                 total, len(items), " ".join(f"{k}_ms={v:.0f}" for k, v in steps.items()))
    return JSONResponse({
        "task_number": task_number,
        "scan_failed": ages is None,
        "workers": [{"pid": pid, "age_secs": age} for pid, age in (ages or [])],
        "inflight": bool(inflight),
        "items": items,
        **({"items_error": items_error} if items_error else {}),
        "now": int(time.time()),
    }, headers={"Cache-Control": "no-store"})


_WORKERS_SLOW_LOG_MS = 1000.0  # api_task_workers logs its step timings above this


@router.get("/tasks/{task_number}/workers/{worker_id}")
def api_task_worker_detail(task_number: int, worker_id: str, request: Request):
    """One worker's drill-in: what it was asked to do, its
    progress stages, its redacted log tail, its result / files / ship verdict.
    SAME scope as the list: a task the viewer cannot see is 404, and the id
    must be one this task's own list returns (task_workers.detail), so a job
    from another task, a path, or a made-up id is 404 too."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    from .tasks import _live_worker_ages
    from neo.core import task_workers as _tw
    inflight = None
    try:
        inflight = base.get_turn_inflight(task_number)
    except Exception:  # noqa: BLE001
        pass
    try:
        d = _tw.detail(
            dict(task), str(worker_id or ""), ages=_live_worker_ages(task_number),
            inflight=inflight, workspace=_resolve_workspace(dict(task)),
            extra_roots=_tw.default_job_roots(),
            pilot_runs=_task_pilot_runs(task_number, request))
    except Exception as e:  # noqa: BLE001
        log.warning("task worker detail failed task=%s err=%r", task_number, e)
        return JSONResponse({"ok": False, "error": "detail_unavailable"}, status_code=500)
    if d is None:
        return _not_found()
    return JSONResponse({"task_number": task_number, **d, "now": int(time.time())},
                        headers={"Cache-Control": "no-store"})


def _task_pilot_runs(task_number: int, request: Request) -> list:
    """The VIEWER's own background Pane Pilot run for this task (a pane is
    per requester; a sharee never sees the owner's pilot goal)."""
    try:
        from . import browser_session as _bs
    except Exception:  # noqa: BLE001
        return []
    who = _bs._session_email(request)
    if not who:
        return []
    view = _bs._bg_pilot_view(int(task_number), who)
    return [view] if view else []


@router.post("/tasks/{task_number}/workers/{worker_id}/stop")
def api_task_worker_stop(task_number: int, worker_id: str, request: Request):
    """Stop ONE worker from the panel. ``job:<name>`` signals only that
    detach job's own runner (verified in /proc, see task_workers.stop_job);
    ``turn:*`` is the existing whole-task Stop; ``pane:<run id>`` cancels the
    VIEWER's own background Pane Pilot run on this task, matched by run id
    (browser_session.stop_bg_pilot) — never another person's."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    kind, _, ident = (worker_id or "").partition(":")
    who = (user.get("email") or "you").split("@")[0]
    if kind == "turn":
        killed = stop_task_run(base, task_number, dict(task), who)
        return JSONResponse({"ok": True, "kind": "turn", "killed": killed})
    if kind == "pane" and ident:
        from . import browser_session as _bs
        res = _bs.stop_bg_pilot(int(task_number), _bs._session_email(request), ident)
        if not res.get("ok"):
            code = 404 if res.get("error") == "not_found" else 409
            return JSONResponse(res, status_code=code)
        log.info("task worker stop: task=%s pane run=%s by=%s", task_number, ident, who)
        return JSONResponse({"ok": True, "kind": "pane", "run": res.get("run")})
    if kind != "job" or not ident:
        return JSONResponse({"ok": False, "error": "not_stoppable"}, status_code=400)
    from neo.core import task_workers as _tw
    found = _tw.find_job(task_number, ident, _resolve_workspace(dict(task)),
                         _tw.default_job_roots())
    if not found:
        return _not_found()
    try:
        res = _tw.stop_job(found[1])
    except _tw.StopRefused as e:
        return JSONResponse({"ok": False, "error": e.reason}, status_code=409)
    log.info("task worker stop: task=%s job=%s pid=%s by=%s",
             task_number, ident, res.get("pid"), who)
    return JSONResponse({"ok": True, "kind": "job", **res})


@router.get("/tasks/{task_number}/participants")
def api_participants(task_number: int, request: Request):
    """Who's on this task: owner + shared participants (the owner's multiplayer
    model — email-chain members land here automatically)."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    shares = base.list_task_shares(task_number)
    owner = task.get("owner_email") or _neo_oc().primary_user_email()

    def _name(email) -> str:
        """The person's own name, the one their messages carry; "" when none
        is on file (the chip then falls back to the address)."""
        try:
            return ((base.get_user(email) or {}).get("name") or "").strip() if email else ""
        except Exception:  # noqa: BLE001 -- a name is decoration; the roster stands
            return ""

    out = {
        "owner": owner,
        "owner_name": _name(owner),
        "participants": [
            {"email": r.get("email"), "name": _name(r.get("email")), "via": r.get("via")}
            for r in shares
        ],
    }
    # Guest links: only with the org setting on does the response
    # carry the extra fields, so with it off this payload is unchanged.
    try:
        from neo.core import guest_links as _gl
        if _gl.enabled(base):
            gstat = _gl.status(base, task_number)
            for p in out["participants"]:
                st = gstat.get((p.get("email") or "").strip().lower())
                p["guest_link"] = st["state"] if st else None
            out["guest_links_enabled"] = True
    except Exception:  # noqa: BLE001 -- advisory; the roster stands
        log.warning("guest link status failed task=%s", task_number, exc_info=True)
    return JSONResponse(out)


def _card_meta(base, task_number: int, draft_id: str) -> dict:
    row = base.get_vulcan_draft(task_number, draft_id) or {}
    try:
        meta = json.loads(row.get("draft_meta_json") or "{}")
    except (ValueError, TypeError):
        meta = {}
    return meta if isinstance(meta, dict) else {}


def _guest_may_not_send(base, request) -> JSONResponse | None:
    """A guest may read and reply inside a shared thread; they may not make
    Neo TRANSMIT on the org's behalf.

    Tapping Send on a card is not thread participation — it sends real mail,
    posts a Slack DM, publishes a live social post. The sender is now the
    clicker, so a guest's tap would try to send from the guest's own account;
    for an external collaborator that is not a thing the org should offer, and
    for a card carrying the org's voice it is plainly wrong. Fail CLOSED on an
    unresolvable identity — this gate guards transmission.
    """
    scope = _scope(request)
    return None if scope is None else _guest_refusal(base, scope)   # None: single-tenant surface


def _guest_refusal(base, email: str) -> JSONResponse | None:
    from .tasks import GUEST_CANNOT_SEND, is_guest  # noqa: WPS433 (circular)
    return JSONResponse({"ok": False, **GUEST_CANNOT_SEND}, status_code=403) if is_guest(base, email) else None


def _guest_may_not_manage_participants(base, request) -> JSONResponse | None:
    """Guests read and reply in a shared thread; they do not decide WHO ELSE
    is on it.

    Participation was the only gate on add/remove, so a guest could pull
    anyone into a thread they were a guest on — and, now that a share
    provisions its recipient, mint further guest accounts off a thread they
    do not own. Returns a 403 response to return, or None to continue.
    """
    scope = _scope(request)
    if scope is None:
        return None  # single-tenant / primary-user surface
    try:
        role = ((base.get_user(scope) or {}).get("role") or "").strip().lower()
    except Exception:  # noqa: BLE001 — a broken lookup must not open the gate
        role = "guest"  # fail CLOSED: unknown identity is not trusted here
    if role != "guest":
        return None
    return JSONResponse({
        "ok": False,
        "error": "guest_cannot_manage_participants",
        "detail": "You have guest access: you can take part in this thread, "
                  "but only the thread's owner can add or remove people.",
    }, status_code=403)


def _only_owner_manages_participants(task, request, *, target_email=None,
                                     allow_self=False) -> JSONResponse | None:
    """The thread OWNER decides who's on it; a sharee may act only on THEMSELVES.

    Defense in depth beside the ScopedStore share/unshare overrides (which
    enforce the same rule at the data layer): without this, a refused write
    would fall through as a silent, misleading 200. Mirrors
    ``ScopedStore._owns_row`` exactly, legacy NULL-owner → primary user
    included. Returns a 403 to return, or None to continue.

    Closes two holes a mere sharee had (both found on staging): a
    member re-sharing a thread they don't own, and a member evicting a peer.
    The guest gate above only covered guests; a member sharee sailed through.
    """
    scope = _scope(request)
    if scope is None:
        return None  # single-tenant / primary-user surface
    owner = (task.get("owner_email") or "").strip().lower() or None
    if owner == scope or (owner is None and _is_primary_scope(scope)):
        return None  # the owner may manage anyone
    if allow_self and (target_email or "").strip().lower() == scope:
        return None  # a sharee removing THEMSELVES
    return JSONResponse({
        "ok": False,
        "error": "owner_manages_participants",
        "detail": "Only the thread's owner can change who's on it. You can "
                  "remove yourself, but not add or remove other people.",
    }, status_code=403)


@router.post("/tasks/{task_number}/participants")
async def api_participant_add(task_number: int, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    denied = _guest_may_not_manage_participants(base, request)
    if denied is not None:
        return denied
    denied = _only_owner_manages_participants(task, request)
    if denied is not None:
        return denied
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    email = str((payload or {}).get("email") or "").strip().lower()
    if "@" not in email:
        return JSONResponse({"ok": False, "error": "email required"}, status_code=400)
    # Scoped writer, not ``base``: the ScopedStore.share_task override is the
    # data-layer owner check (the precheck above gives the clean 403).
    fresh = store.share_task(task_number, email, shared_by=(user.get("email") or None),
                             via="manual", invite=True)
    # Being added must NOTIFY (a teammate was added and never got
    # a link). New in-app adds get an invite email from echo@ with the thread
    # link; repeats stay silent (share_task is idempotent).
    invited = False
    if fresh:
        try:
            import sys as _sys
            from neo.domain import email_app  # type: ignore
            import os as _os
            base_url = _neo_oc().public_base_url().rstrip("/")
            url = f"{base_url}/app/tasks/{task_number}"
            title = (task.get("ai_title") or task.get("summary") or task.get("user_message") or f"Task #{task_number}")[:90]
            adder = (user.get("email") or "someone").split("@")[0]
            from ..org_settings import assistant_name as _assistant_name
            _assistant = _assistant_name()
            # Guest link: None unless the org setting is on, so
            # with it off the mail is byte-identical to before.
            from neo.core import guest_links as _gl
            _glink = _gl.link_for_invite(base, task_number, email,
                                         issued_by=user.get("email"), base_url=base_url)
            _gpara = _gl.invite_paragraph_html(_glink) if _glink else ""
            await asyncio.to_thread(
                email_app.AppOnlyGraphClient().send_mail,
                to=[email],
                subject=f"{adder} added you to a{'n' if _assistant[:1].lower() in 'aeiou' else ''} {_assistant} thread: {title}",
                body_html=(
                    f"<p>{html.escape(adder)} added you to the {html.escape(_assistant)} thread "
                    f"<b>{html.escape(title)}</b>.</p>"
                    f"<p>Follow it and reply here: <a href=\"{url}\">{url}</a><br>"
                    f"Sign in with this email address ({html.escape(email)}).</p>"
                    f"{_gpara}"
                    f"<p style=\"color:#6b7280;font-size:12px\">&mdash; {html.escape(_assistant)}, your team's AI teammate</p>"
                ),
            )
            invited = True
        except Exception as e:  # noqa: BLE001 — the share stands even if mail fails
            log.warning("participant invite mail failed task=%s to=%s err=%s", task_number, email, e)
    # ORG-INVITE PROMOTION: sharing with someone who has no
    # org account leaves them unable to sign in at all. Tell an admin+ sharer
    # so the UI can offer "add to org" in place; suggested_role follows the
    # domain rule (org domain → member, external → guest / shared-threads-only).
    recipient_in_org = False
    can_invite = False
    suggested_role = "guest"
    try:
        recipient_in_org = bool(base.get_user(email))
        sharer = base.get_user((user.get("email") or "").strip().lower()) or {}
        can_invite = (sharer.get("role") or "").strip().lower() in (
            "super_admin", "owner", "admin",
        )
        if base.is_org_domain_email(email):
            suggested_role = "member"
    except Exception:  # noqa: BLE001 — advisory only, the share stands
        pass
    return JSONResponse({
        "ok": True,
        "invited": invited,
        "recipient_in_org": recipient_in_org,
        "can_invite_to_org": can_invite and not recipient_in_org,
        "suggested_role": suggested_role,
    })


@router.delete("/tasks/{task_number}/participants/{email}")
def api_participant_remove(task_number: int, email: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    denied = _guest_may_not_manage_participants(base, request)
    if denied is not None:
        return denied
    denied = _only_owner_manages_participants(
        task, request, target_email=email, allow_self=True)
    if denied is not None:
        return denied
    # Scoped writer, not ``base``: ScopedStore.unshare_task lets the owner
    # revoke anyone and a sharee remove only themselves.
    store.unshare_task(task_number, email.strip().lower())
    return JSONResponse({"ok": True})


NOT_YOURS_TO_SET = "Only this connection's owner can change this."


def _may_set_connection(request: Request, slug: str) -> bool:
    """Who decides about a connection: the primary user (built-in connections
    belong to the deployment), or a runtime app's own owner. Unknown = no."""
    scope = _scope(request)
    if scope is None or _is_primary_scope(scope):
        return True
    actor = _integrations_canon(request)
    try:
        from neo.domain import org_apps  # noqa: WPS433
        return bool(actor) and bool(org_apps.can_manage(slug, actor))
    except Exception:  # noqa: BLE001
        return False


def _sharing_access(request: Request, slugs: list[str], policies: dict) -> dict:
    """slug -> what THIS viewer can do about its shared sign-in, so the page
    offers only what the server would accept (it still decides on every call).

    ``can_change``: may set who uses it. Otherwise ``state``: "open" (everyone
    may), "approved", "asked", "declined", "ask" (they can ask), "closed" (the
    owner keeps it), and ``owner``, who answers. A slug that is absent has no
    shared sign-in this viewer could use or decide about."""
    from neo.core import connections as c  # noqa: WPS433
    from neo.domain import access_requests as ar  # noqa: WPS433
    me = _integrations_canon(request) or ""
    asked: dict[str, str] = {}
    for r in ar.connection_requests(me)[1]:     # newest first
        asked.setdefault(r["rid"], r["status"])
    out: dict[str, dict] = {}
    for slug in slugs:
        try:
            if c.identity_mode(slug) == "personal":
                continue
            if _may_set_connection(request, slug):
                out[slug] = {"can_change": True}
                continue
            policy = policies.get(slug) or "approve"
            if policy == "personal":
                state = "closed"
            elif ar._connection_refusal(slug, me):  # noqa: SLF001
                continue
            elif policy == "org":
                state = "open"
            elif c.shared_use_approved(me, slug):
                state = "approved"
            else:
                state = {"pending": "asked", "denied": "declined"}.get(
                    asked.get(slug, ""), "ask")
            out[slug] = {"can_change": False, "state": state,
                         "owner": next(iter(c.connection_approvers(slug)), None)}
        except Exception as exc:  # noqa: BLE001 — unknown: offer nothing
            log.warning("sharing access for %s failed: %s", slug, exc)
    return out


@router.patch("/connections/{slug}/runtime")
async def api_connection_runtime(slug: str, request: Request):
    """Remember which browser runtime this connection should default to.

    Same authority rule as the sharing policy: the primary user for built-in
    connections (they belong to the deployment), or a runtime app's own owner.
    """
    user = _user_from_session(request)
    if not user:
        return _unauth()
    if not _may_set_connection(request, slug):
        return JSONResponse({"ok": False, "error": "not_authorized",
                             "detail": NOT_YOURS_TO_SET}, status_code=403)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    runtime = str((payload or {}).get("runtime") or "auto").strip()
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    try:
        base.set_connection_runtime(slug, runtime,
                                    set_by=(user.get("email") or "?"))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    return JSONResponse({"ok": True, "slug": slug, "runtime": runtime})


@router.patch("/integrations/{slug}/sharing")
async def api_connection_sharing(slug: str, request: Request):
    """Set a connection's sharing policy: personal | approve | org.
    Only whoever decides about the connection sets it (_may_set_connection)."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    if not _may_set_connection(request, slug):
        return JSONResponse({"ok": False, "error": "not_authorized",
                             "detail": NOT_YOURS_TO_SET}, status_code=403)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    policy = str((payload or {}).get("policy") or "").strip().lower()
    if policy not in ("personal", "approve", "org"):
        return JSONResponse({"ok": False, "error": "policy must be personal|approve|org"}, status_code=400)
    refused = _standing_yes_is_a_tap(user)      # who shares it, wider or narrower, is the person's own choice
    if refused:
        return refused
    scope = _scope(request)
    if policy != "personal" and scope is not None and not _is_primary_scope(scope):
        from neo.domain import org_apps  # noqa: WPS433
        try:
            await asyncio.to_thread(org_apps.require_may_steer, slug, _integrations_canon(request))
        except ValueError as e:     # a key that is not the app's own
            return JSONResponse({"ok": False, "error": "not_authorized", "detail": str(e)}, status_code=403)
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    had = _SHARED_WITH.get(base.get_connection_sharing(slug), 0)
    fewer = _SHARED_WITH[policy] < had
    base.set_connection_sharing(slug, policy, set_by=(user.get("email") or "?"))
    note = await asyncio.to_thread(_after_sharing_change, slug, fewer)
    return JSONResponse({"ok": True, "slug": slug, "policy": policy}
                        | ({"warning": note} if note else {}))


_SHARED_WITH = {"personal": 0, "approve": 1, "org": 2}


def _after_sharing_change(slug: str, fewer: bool) -> str:
    """The apps that run on this connection's key get it, or lose it, now. Returns
    what the person must know, without naming apps: they may be someone else's."""
    from neo.core import connections, integrations_registry
    from neo.domain import app_service_keys, org_apps
    files, lost, unknown = [], [], []
    try:
        files = connections.org_key_files(slug)
        if fewer:
            lost = org_apps.withdraw_borrow_approvals(slug, files)
    except Exception:  # noqa: BLE001 (the change was made already; say so all the same)
        log.warning("sharing of %s: could not look up the apps that borrow its key", slug, exc_info=True)
        unknown = ["?"]
    note = integrations_registry.still_running_note(
        {"still_running": app_service_keys.changed(slug, files) + unknown}).lstrip(". ")
    if lost:
        note = ". ".join(filter(None, [note, "Another app that borrows this key gets it again only "
                                       "when a super admin approves that"]))
    return note


async def _source_meetings(request: Request) -> tuple[dict[str, Any], dict[str, Any]]:
    # Each viewer sees THEIR OWN calendar: their own Microsoft 365 connection,
    # or an empty widget with a connect hint. Never the primary's calendar on
    # someone else's behalf (per-user everywhere).
    scope = _scope(request)
    client = None
    if scope is not None:
        # Off the loop: resolving the viewer's own connection
        # reads state.db (canonical_user, sharing policy, role).
        client = await asyncio.to_thread(_scoped_graph_client, request)
        if client is None:
            return {"meetings": [], "connect": "ms_graph"}, _health_ok()
    who = scope or ""
    now = time.time()
    if (_MEETINGS_CACHE["data"] is not None
            and _MEETINGS_CACHE.get("who", "") == who
            and now - _MEETINGS_CACHE["at"] < _MEETINGS_CACHE_TTL):
        return (
            {"meetings": _MEETINGS_CACHE["data"], "cached": True},
            _health_ok(int(now - _MEETINGS_CACHE["at"])),
        )
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store

    def _can_see(n: int) -> bool:
        t = base.get_task(n)
        return bool(t) and _can_access(t, request)

    # Flag off (single tenant): the original call, no per-viewer arguments.
    args = (base,) if scope is None else (base, client, _can_see)
    try:
        meetings = await asyncio.wait_for(
            asyncio.to_thread(_fetch_today_meetings, *args),
            timeout=10,
        )
    except Exception:  # noqa: BLE001 (includes TimeoutError)
        # Serve stale cache over nothing — but report that the refresh failed,
        # so an empty widget is never mistaken for "no meetings today".
        mine = _MEETINGS_CACHE.get("who", "") == who
        stale = _MEETINGS_CACHE["data"] if mine else None
        age = int(now - _MEETINGS_CACHE["at"]) if stale is not None else None
        return (
            {"meetings": stale or [], "cached": True},
            _health_failed("fetch_failed", age),
        )
    _MEETINGS_CACHE.update(at=now, data=meetings, who=who)
    return {"meetings": meetings}, _health_ok()


@router.get("/meetings")
async def api_meetings(request: Request):
    if not _user_from_session(request):
        return _unauth()
    payload, _health = await _source_meetings(request)
    return JSONResponse(payload)


# GET /api/inbox — the signed-in user's OWN inbox, for the Home widget
# ---------------------------------------------------------------------------
#
# LEAK-PROOF BY CONSTRUCTION: the mailbox is resolved through the mail
# interface (``neo.domain.mail.for_user``), which accepts ONLY the requester's
# OWN grant from whichever connected app declares ``mail:<protocol>`` —
# Microsoft 365, Google, or a runtime record (no provider is named
# in these routes). No own mailbox → ``connected: false`` (the widget renders
# a connect affordance). There is NO fallback from a teammate to the primary
# token, so nobody ever sees another person's mail. ``?account=`` picks one
# of several (GET /api/mail/accounts). An isolated turn reaches all of this
# with its X-Neo-Turn-Token (turn_auth); the tokens never leave the server.

_INBOX_CACHE: dict[str, dict[str, Any]] = {}  # email -> {"at": ts, "data": [...]}
_INBOX_CACHE_TTL = 60  # seconds — Home polls on focus; keep Graph traffic sane
# email -> {"n": failures in a row, "until": epoch}. A mailbox whose fetch just
# failed is NOT retried on the next poll. Previously, a dead Graph token
# (a Home tab left open on a dead account) re-fetched on every poll,
# and each attempt held a shared-pool thread for the full 60s Graph timeout
# while the request itself gave up at 12s. The pool is small and every send,
# router call and approval check waits on it — so the app froze with the CPU
# idle and the composer said "Send timed out — weak connection". Backoff
# doubles from 5 minutes to an hour; one success clears it.
_INBOX_FAILED: dict[str, dict[str, float]] = {}
_INBOX_BACKOFF_BASE = 300.0
_INBOX_BACKOFF_MAX = 3600.0


def _inbox_backoff_active(email: str, now: float) -> bool:
    f = _INBOX_FAILED.get(email)
    return bool(f) and now < f["until"]


def _inbox_note_failure(email: str, now: float) -> None:
    n = int((_INBOX_FAILED.get(email) or {}).get("n", 0)) + 1
    wait = min(_INBOX_BACKOFF_BASE * (2 ** (n - 1)), _INBOX_BACKOFF_MAX)
    _INBOX_FAILED[email] = {"n": n, "until": now + wait}


def _mail_requester(request: Request) -> str:
    user = _user_from_session(request) or {}
    return (user.get("email") or "").strip().lower()


def _own_mailbox(email: str, account: str | None = None):
    """The requester's OWN mailbox (mail.for_user), or None if they have none
    / none matches ``account``. Blocking (reads state.db): call off-loop."""
    from neo.domain import mail
    try:
        return mail.for_user(email or None, account or None)
    except mail.NoMailAccount:
        return None


def _mail_row(m) -> dict[str, Any]:
    """A mail.Message as the inbox surfaces render it (any provider)."""
    return {
        "id": m.id,
        "thread_id": m.thread_id,
        "subject": m.subject or "(no subject)",
        "from_name": m.sender_name or m.sender or "?",
        "from_email": m.sender or "",
        "received": m.received_at,
        "unread": bool(m.unread),
        "preview": (m.preview or "")[:180],
        "web_link": m.web_link or None,
    }


def _inbox_key(email: str, account: str | None, acct) -> str:
    """Cache/backoff key: the bare email for the default mailbox (what the
    archive routes invalidate), email|key for an explicitly chosen one."""
    return email if not account else f"{email}|{acct.key}"


def _inbox_forget(email: str) -> None:
    for k in [k for k in _INBOX_CACHE if k == email or k.startswith(email + "|")]:
        _INBOX_CACHE.pop(k, None)


async def _source_inbox(request: Request, account: str | None = None
                        ) -> tuple[dict[str, Any], dict[str, Any]]:
    if os.environ.get("VULCAN_DISABLE_INBOX_POLL"):
        # Emergency stop: fetches for dead mailboxes
        # hang the shared to_thread executor 12s+ per poll and every endpoint
        # queues behind them — an app-wide freeze at idle CPU. Off means the
        # widget shows its connect affordance; nothing else changes.
        return {"connected": False, "messages": []}, _health_ok()
    email = _mail_requester(request)

    try:
        # Off the loop: connection resolution reads state.db.
        # run_in_threadpool, not asyncio.to_thread: to_thread is the fetch's
        # hop below, and test_inbox_backoff stubs it as exactly that.
        from starlette.concurrency import run_in_threadpool
        acct = await run_in_threadpool(_own_mailbox, email, account)
    except Exception:  # noqa: BLE001 — resolution failure must not 500 Home
        log.warning("api_inbox: mailbox resolution failed", exc_info=True)
        return {"connected": False, "messages": []}, _health_failed("no_connection")
    if acct is None:
        # Not an error: this user simply has no mailbox connected. ok=true, so
        # the widget renders its connect affordance instead of a failure.
        out: dict[str, Any] = {"connected": False, "messages": []}
        if account:
            out["error"] = "unknown_account"
        return out, _health_ok()

    key = _inbox_key(email, account, acct)
    ident = {"account": acct.key, "provider": acct.protocol}
    now = time.time()
    cached = _INBOX_CACHE.get(key)
    if cached and now - cached["at"] < _INBOX_CACHE_TTL:
        return (
            {"connected": True, "messages": cached["data"], "cached": True, **ident},
            _health_ok(int(now - cached["at"])),
        )
    if _inbox_backoff_active(key, now):
        # Known-dead mailbox: answer from what we have without touching the
        # pool. The widget shows the stale list (or nothing) as "fetch_failed",
        # which is the truth, and the thread that would have hung is not spent.
        stale = (cached or {}).get("data")
        return (
            {"connected": True, "messages": stale or [], "cached": True,
             "backoff": True, **ident},
            (_health_failed("fetch_failed", int(now - cached["at"])) if cached
             else _health_failed("fetch_failed")),
        )

    def _fetch() -> list[dict[str, Any]]:
        # What needs the person: the adapter decides what "already answered"
        # means for its protocol (mail.MailAccount.inbox).
        return [_mail_row(m) for m in acct.inbox(top=10)]

    try:
        msgs = await asyncio.wait_for(asyncio.to_thread(_fetch), timeout=12)
    except Exception:  # noqa: BLE001 (includes TimeoutError)
        _inbox_note_failure(key, now)
        log.warning("api_inbox: fetch failed for %s (backing off until +%ds)",
                    key, int(_INBOX_FAILED[key]["until"] - now), exc_info=True)
        stale = (cached or {}).get("data")
        if stale is not None:
            return (
                {"connected": True, "messages": stale, "cached": True, **ident},
                _health_failed("fetch_failed", int(now - cached["at"])),
            )
        return (
            {"connected": True, "messages": [], "error": "fetch_failed", **ident},
            _health_failed("fetch_failed"),
        )
    _INBOX_FAILED.pop(key, None)
    _INBOX_CACHE[key] = {"at": now, "data": msgs}
    return {"connected": True, "messages": msgs, **ident}, _health_ok()


@router.get("/inbox")
async def api_inbox(request: Request, account: str = ""):
    if not _user_from_session(request):
        return _unauth()
    payload, _health = await _source_inbox(request, account or None)
    return JSONResponse(payload)


@router.get("/mail/accounts")
async def api_mail_accounts(request: Request):
    """The requester's OWN connected mailboxes: [{key, slug, provider,
    address}], default first. Pass ``key`` back as ``?account=`` to
    /api/inbox, /api/inbox/{id}, /api/mail/search."""
    if not _user_from_session(request):
        return _unauth()
    email = _mail_requester(request)
    from neo.domain import mail

    def _list():
        return ([{"key": a.key, "slug": a.slug, "provider": a.protocol,
                  "address": a.address} for a in mail.accounts_for(email or None)],
                mail.providers())
    try:
        from starlette.concurrency import run_in_threadpool
        accts, provs = await run_in_threadpool(_list)
    except Exception:  # noqa: BLE001
        log.warning("api_mail_accounts failed", exc_info=True)
        accts, provs = [], []
    return JSONResponse({"accounts": accts, "connect": [] if accts else provs})


_MAIL_SEARCH_MAX = 50


@router.get("/mail/search")
async def api_mail_search(request: Request, q: str = "", account: str = "",
                          top: int = 10):
    """Search the requester's OWN mailbox. ``q`` is passed to the provider's
    own search (KQL-ish on Microsoft 365, Gmail operators on Gmail — the
    response's ``provider`` says which). One relevance-ranked query proves
    nothing about absence: sweep several phrasings before saying "no email"."""
    if not _user_from_session(request):
        return _unauth()
    if not q.strip():
        return JSONResponse({"error": "q required"}, status_code=400)
    top = max(1, min(int(top or 10), _MAIL_SEARCH_MAX))
    email = _mail_requester(request)
    from starlette.concurrency import run_in_threadpool
    acct = await run_in_threadpool(_own_mailbox, email, account or None)
    if acct is None:
        return _needs_mail_connection(account or None)
    try:
        found = await asyncio.wait_for(
            asyncio.to_thread(lambda: [_mail_row(m) for m in acct.search(q, top=top)]),
            timeout=20)
    except Exception:  # noqa: BLE001
        log.warning("api_mail_search failed for %s", email, exc_info=True)
        return JSONResponse({"error": "search_failed"}, status_code=502)
    return JSONResponse({"messages": found, "account": acct.key,
                         "provider": acct.protocol})


def _needs_mail_connection(account: str | None = None) -> JSONResponse:
    from neo.domain import mail
    try:
        connect = mail.providers()
    except Exception:  # noqa: BLE001
        connect = []
    return JSONResponse(
        {"error": "not_connected",
         "detail": (f"No connected mailbox matches {account!r}." if account
                    else "Connect a mailbox to read mail."),
         "connect": connect},
        status_code=404,
    )


def _inbox_html_to_text(html: str) -> str:
    """Crude-but-safe HTML → text for feeding an email body to Neo:
    drop style/script blocks, break on block tags, strip the rest.

    NOT named _html_to_text: a same-name module-level def here shadowed the
    markdown-preserving _html_to_text above (last def wins at import), which
    stripped links + squashed spacing in every draft card's live-sync body
    (the owner's screen recording)."""
    import html as _html
    import re as _re
    s = _re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", " ", html or "")
    s = _re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", s)
    s = _re.sub(r"(?s)<[^>]+>", " ", s)
    s = _html.unescape(s)
    s = _re.sub(r"[ \t]+", " ", s)
    s = _re.sub(r"\n\s*\n\s*\n+", "\n\n", s)
    return s.strip()


@router.get("/inbox/{message_id}")
async def api_inbox_message(message_id: str, request: Request, account: str = ""):
    """One full message from the signed-in user's OWN mailbox (body included).
    Same leak-proof posture as /api/inbox: own grant only, no fallback."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    email = _mail_requester(request)
    try:
        from starlette.concurrency import run_in_threadpool
        acct = await run_in_threadpool(_own_mailbox, email, account or None)
    except Exception:  # noqa: BLE001
        acct = None
    if acct is None:
        return _not_found("not_connected")

    def _fetch() -> dict[str, Any]:
        m = acct.get(message_id)
        text = (_inbox_html_to_text(m.body) if m.body_type == "html"
                else (m.body or ""))
        row = _mail_row(m)
        row.update({"to": list(m.to), "cc": list(m.cc),
                    "body_text": text[:20000],
                    "account": acct.key, "provider": acct.protocol})
        return row

    try:
        msg = await asyncio.wait_for(asyncio.to_thread(_fetch), timeout=12)
    except Exception:  # noqa: BLE001
        log.warning("api_inbox_message: fetch failed for %s", email, exc_info=True)
        return _not_found("message_not_found")
    return JSONResponse(msg)


# POST /api/inbox/{message_id}/archive — move a message to the Archive folder
# ---------------------------------------------------------------------------
# Same leak-proof posture as the other /inbox routes: acts on the signed-in
# user's OWN mailbox via their per-user token, never anyone else's.


async def _inbox_move(request: Request, message_id: str, account: str,
                      verb: str) -> JSONResponse:
    """archive / unarchive on the requester's OWN mailbox, any provider."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    email = _mail_requester(request)
    try:
        from starlette.concurrency import run_in_threadpool
        acct = await run_in_threadpool(_own_mailbox, email, account or None)
    except Exception:  # noqa: BLE001
        acct = None
    if acct is None:
        return _not_found("not_connected")
    from neo.domain.mail import MailNotSupported
    try:
        new_id = await asyncio.wait_for(
            asyncio.to_thread(getattr(acct, verb), message_id), timeout=12)
    except MailNotSupported as e:
        return JSONResponse({"ok": False, "error": "not_supported",
                             "detail": str(e)}, status_code=409)
    except Exception:  # noqa: BLE001
        log.warning("api_inbox_%s: failed for %s", verb, email, exc_info=True)
        return JSONResponse({"ok": False, "error": f"{verb}_failed"}, status_code=502)
    _inbox_forget(email)  # next widget load reflects the move
    return JSONResponse({"ok": True, "new_id": new_id})


@router.post("/inbox/{message_id}/archive")
async def api_inbox_archive(message_id: str, request: Request, account: str = ""):
    return await _inbox_move(request, message_id, account, "archive")


# POST /api/inbox/{message_id}/unarchive — Undo for the widget's Archive:
# move the message (by its post-move id) back to the Inbox folder. Same
# leak-proof per-user-token posture as the rest of /inbox.


@router.post("/inbox/{message_id}/unarchive")
async def api_inbox_unarchive(message_id: str, request: Request, account: str = ""):
    """Undo for the widget's Archive: by the post-move id, back to Inbox."""
    return await _inbox_move(request, message_id, account, "unarchive")


# GET /api/home/tiles — the BUILT-IN Home tiles. The picker renders exactly this
# list; the grid hides a stored card whose tile isn't in it. App cards
# ("app:<slug>") are not here: they ride GET /api/org/apps.


@router.get("/home/tiles")
def api_home_tiles(request: Request):
    if not _user_from_session(request):
        return _unauth()
    from neo.domain import org_apps
    return JSONResponse({"tiles": org_apps.home_tiles()})


@router.post("/meetings/respond")
async def api_meeting_respond(request: Request):
    """RSVP to a calendar event from the Home widget (accept / tentative /
    decline). Organizer-sent response goes out via Exchange; the meetings
    cache is busted so the widget reflects it immediately."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    # The RSVP goes out from the VIEWER's own calendar — the same one the
    # widget listed this event from. No own Microsoft 365 → nothing to answer.
    g = _scoped_graph_client(request)
    if g is None:
        return JSONResponse({"ok": False, "error": "connect_ms_graph",
                             "connect": "ms_graph"}, status_code=409)
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        payload = {}
    event_id = str((payload or {}).get("event_id") or "").strip()
    response = str((payload or {}).get("response") or "").strip().lower()
    action = {"accept": "accept", "tentative": "tentativelyAccept", "decline": "decline"}.get(response)
    if not event_id or not action:
        return JSONResponse({"ok": False, "error": "event_id and response (accept|tentative|decline) required"}, status_code=400)
    try:
        import sys as _sys
        import urllib.parse as _up
        await asyncio.to_thread(
            g._graph_call, "POST",
            f"/me/events/{_up.quote(event_id, safe='')}/{action}",
            json_body={"sendResponse": True},
            expect_json=False,
        )
    except Exception as e:  # noqa: BLE001
        log.warning("meeting respond failed err=%s", e)
        return JSONResponse({"ok": False, "error": "graph_failed"}, status_code=502)
    _MEETINGS_CACHE.update(at=0, data=None)  # bust so the widget refreshes
    return JSONResponse({"ok": True, "response": response})


# ---------------------------------------------------------------------------
# GET /api/triage — the persisted, prioritized triage inbox for Home
# ---------------------------------------------------------------------------
#
# Items are written by the hourly triage run (neo/domain/triage.py) and read
# here for the web "Triage" section. Owner-scoped via the same convention as
# tasks: the store methods take owner_email and AND in (owner = ? OR NULL).
# We sweep expired/dismissed rows here too (cheap self-heal) before reading.


def _triage_owner(request: Request) -> str:
    """Resolve the owner email for triage reads/writes. Uses the request scope
    when the multi-user flag is on; otherwise falls back to the primary user
    (single-tenant the owner), so items written by triage (owned by the primary
    user) are visible on the flag-OFF path too."""
    import os as _os
    return _scope(request) or _primary_email()


def _owned_triage_item(item_id: int, request: Request, base) -> dict | None:
    """The triage item `item_id`, but ONLY if this requester owns it.

    The read paths (/api/triage, dismiss-all) are owner-scoped, but the
    per-item WRITE paths took a bare id and acted on it, so any signed-in user
    could dismiss/keep/open anyone else's items by number (a cross-user
    write). Same shape as api._can_access:
    flag OFF (scope None) stays permissive so single-tenant behaviour is
    unchanged; flag ON returns None -> the caller 404s. A NULL-owner row is a
    legacy row belonging to the primary user alone, matching
    Store._triage_owner_pred."""
    item = base.get_triage_item(item_id)
    if not item:
        return None
    scope = _scope(request)
    if scope is None:  # flag OFF - single-tenant, unchanged
        return item
    owner = (item.get("owner_email") or "").strip().lower() or None
    if owner == scope:
        return item
    if owner is None and _is_primary_scope(scope):
        return item
    return None


async def _source_triage(request: Request) -> tuple[dict[str, Any], dict[str, Any]]:
    # The whole read runs OFF the event loop. It used to run ON
    # it, sweep included — and the sweep is a DELETE, which waits for the
    # state.db write lock (busy_timeout 15s) even when it deletes nothing.
    # While any other process held that lock, every request in the app
    # waited behind Home's triage panel and finished in the same instant.
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    owner = _triage_owner(request)
    return await asyncio.to_thread(_triage_payload, base, owner)


def _triage_payload(base, owner) -> tuple[dict[str, Any], dict[str, Any]]:
    now = int(time.time())
    try:
        base.sweep_expired_triage_items(now)
    except Exception:  # noqa: BLE001 — self-heal is best-effort
        pass
    counts = base.triage_priority_counts(owner)
    items = base.list_triage_items(owner)
    # Enrich task-linked items with live task status so Home can show the same
    # working-status cycler on triage rows Neo is actively handling. An item
    # links to a task via source_ref "/tasks/N", or (once opened) a task with
    # thread_ts "triage-<id>". Best-effort; the list renders fine without it.
    try:
        import sqlite3
        conn = _db_connect(str(base.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        for it in items:
            ref = (it.get("source_ref") or "").strip()
            row = None
            if ref.startswith("/tasks/"):
                try:
                    tn = int(ref.rsplit("/", 1)[1])
                    row = conn.execute(
                        "SELECT task_number, status FROM tasks WHERE task_number = ?",
                        (tn,),
                    ).fetchone()
                except (ValueError, IndexError):
                    row = None
            if row is None:
                row = conn.execute(
                    "SELECT task_number, status FROM tasks WHERE thread_ts = ?",
                    (f"triage-{it.get('id')}",),
                ).fetchone()
            if row:
                it["task_number"] = row["task_number"]
                it["task_status"] = row["status"]
                # Most recent message time (recency key) + message count for
                # the thread-size chip, in one pass.
                m = conn.execute(
                    "SELECT MAX(created_at), COUNT(*) FROM vulcan_thread_messages "
                    "WHERE task_number = ? AND kind = 'message'",
                    (row["task_number"],),
                ).fetchone()
                if m and m[0]:
                    it["task_last_msg_at"] = m[0]
                if m:
                    it["msg_count"] = int(m[1] or 0)
        conn.close()
    except Exception:  # noqa: BLE001 — enrichment is additive
        pass
    return {"counts": counts, "items": items}, _health_ok()


@router.get("/triage")
async def api_triage(request: Request):
    if not _user_from_session(request):
        return _unauth()
    payload, _health = await _source_triage(request)
    return JSONResponse(payload)


# ---------------------------------------------------------------------------
# GET /api/home/snapshot — every Home panel in ONE response
# ---------------------------------------------------------------------------

# How long any single source may hold up the snapshot. The per-source fetches
# have their own (longer) internal budgets, and a dashboard call cannot wait on
# those. Blowing this deadline is not a lost fetch: the underlying work is a
# thread we cannot cancel, so it keeps running and lands in that source's own
# warm cache, which the next snapshot picks up.
_SNAPSHOT_SOURCE_TIMEOUT = float(
    os.environ.get("VULCAN_HOME_SNAPSHOT_TIMEOUT", "12")
)


def _snapshot_sources() -> dict[str, tuple[Any, Any]]:
    """name -> (gatherer, empty-payload factory).

    Built lazily so each gatherer can live next to the endpoint it backs
    rather than being hoisted into one block far from its context.
    """
    return {
        "home": (_source_home, _home_degraded),
        "meetings": (_source_meetings, lambda: {"meetings": []}),
        "triage": (_source_triage, lambda: {"counts": {}, "items": []}),
        "inbox": (_source_inbox, lambda: {"connected": True, "messages": []}),
    }


async def _gather_source(request: Request, name: str, gather, empty) -> dict[str, Any]:
    """One source, bounded and isolated.

    A source that blows its deadline or raises comes back ``ok: false`` with a
    placeholder payload, so it can never blank the rest of the dashboard — the
    degrade-gracefully posture /api/home already had, applied PER SOURCE.
    """
    try:
        payload, health = await asyncio.wait_for(
            gather(request), timeout=_SNAPSHOT_SOURCE_TIMEOUT,
        )
    except (asyncio.TimeoutError, TimeoutError):
        log.warning("home snapshot: source %s timed out", name)
        return {**_health_failed("timed_out"), "data": empty()}
    except Exception:  # noqa: BLE001 — one bad source must not 500 the page
        log.warning("home snapshot: source %s failed", name, exc_info=True)
        return {**_health_failed("fetch_failed"), "data": empty()}
    return {**health, "data": payload}


@router.get("/home/snapshot")
async def api_home_snapshot(request: Request):
    """Every Home panel in one response, each wrapped in {ok, stale_secs,
    error}.

    Two things this deliberately does NOT do:

    1. It adds no cache of its own. Each source keeps consulting its own warm
       cache at its own TTL (meetings 120s, inbox 60s). A single
       snapshot-wide TTL would either hammer the calendar or serve stale
       mail, and both are worse than today's behavior.
    2. It does not re-implement scoping. Every source is fetched through the
       same gatherer its own endpoint uses, so per-source scoping (the
       primary-user calendar check, the per-user inbox token, the triage
       owner) is enforced in exactly one place.

    ``?sources=a,b`` fetches a subset.
    """
    if not _user_from_session(request):
        return _unauth()
    table = _snapshot_sources()
    only = (request.query_params.get("sources") or "").strip()
    wanted = (
        [s.strip() for s in only.split(",") if s.strip() in table]
        if only else list(table)
    )
    results = await asyncio.gather(*(
        _gather_source(request, n, table[n][0], table[n][1]) for n in wanted
    ))
    sources = dict(zip(wanted, results))
    return JSONResponse({
        "generated_at": int(time.time()),
        "sources": sources,
        # The one-glance read for the UI: which panels are telling the truth.
        "degraded": sorted(n for n, e in sources.items() if not e["ok"]),
    })


@router.post("/triage/dismiss-all")
async def api_triage_dismiss_all(request: Request):
    """Clear every open triage item in one stroke — optionally only the
    priorities the user has selected (body: {"priorities": ["medium","low"]};
    empty/absent = all). Returns how many were dismissed."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    pris = body.get("priorities") if isinstance(body, dict) else None
    if not isinstance(pris, list):
        pris = None
    n = base.dismiss_all_triage_items(_triage_owner(request), pris)
    return JSONResponse({"ok": True, "dismissed": n})


@router.post("/triage/{item_id}/dismiss")
def api_triage_dismiss(item_id: int, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    if _owned_triage_item(item_id, request, base) is None:
        return _not_found()
    base.dismiss_triage_item(item_id)
    return JSONResponse({"ok": True})


@router.post("/triage/{item_id}/keep")
def api_triage_keep(item_id: int, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    if _owned_triage_item(item_id, request, base) is None:
        return _not_found()
    base.keep_triage_item(item_id, int(time.time()))
    return JSONResponse({"ok": True})


@router.post("/triage/{item_id}/open")
async def api_triage_open(item_id: int, request: Request):
    """Open a triage item as a real task/thread — so you can talk it through with
    Neo and get in-app confirm cards, instead of a dead external Outlook link.
    Idempotent (thread_ts=triage-<id>); if the item already points at a task,
    returns that. Seeds a fresh task with the item's context."""
    import uuid as _uuid
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    item = _owned_triage_item(item_id, request, base)
    if not item:
        return _not_found()

    ref = (item.get("source_ref") or "").strip()
    if ref.startswith("/tasks/"):
        try:
            return JSONResponse({"ok": True, "task_number": int(ref.rsplit("/", 1)[1])})
        except (ValueError, IndexError):
            pass  # fall through to create a task

    now = int(time.time())
    thread_ts = f"triage-{item_id}"
    # OWNERSHIP: CLEAN:
    # owner is copied from the triage item's inbox owner, passed explicitly
    # (identity layer: the automation's item owner IS the right human here).
    tn, created = base.get_or_create_task(
        thread_ts=thread_ts, session_uuid=str(_uuid.uuid4()),
        conversation_id=thread_ts, local_task_id=thread_ts,
        user_message=(item.get("title") or "Triage item")[:200], now=now,
        task_kind="dm_claude", owner_email=item.get("owner_email"),
    )
    if created:
        src = item.get("source_ref") or ""
        # An email-backed item renders the EMAIL AS A CARD — never a bare OWA
        # link (the Outlook link survives only as an option inside it).
        email_meta = None
        if src.startswith("http") and "outlook" in src and "itemid=" in src.lower():
            # The fetch must hit the ITEM OWNER's own mailbox. A
            # bare GraphClient() (the primary user's token) for everyone would
            # read the wrong mailbox for a member. None (no own connection) means
            # no card, rather than a cross-mailbox read.
            gc = _scoped_graph_client(request)
            if gc is not None:
                email_meta = _owa_link_to_email_card(
                    src, f"triage-src-{item_id}", item, gc)
        srcline = ""
        if not email_meta and src.startswith("http"):
            srcline = f"\n\nSource: {src}"
        base.append_vulcan_message(
            task_number=tn, author="echo", source="triage",
            body=(f"From triage · {item.get('priority') or 'normal'} priority\n\n"
                  f"**{item.get('title') or 'Item'}**\n\n{item.get('summary') or ''}"
                  f"{srcline}\n\nTell me how you'd like to handle this — I'll draft "
                  f"it right here for your review (nothing sends without you)."),
            now=now,
        )
        if email_meta:
            base.append_vulcan_message(
                task_number=tn, author="echo", source="triage", kind="draft",
                draft_id=email_meta["draft_id"],
                draft_meta_json=json.dumps(email_meta), body="", now=now,
            )
    return JSONResponse({"ok": True, "task_number": tn})


def _owa_link_to_email_card(
    owa_url: str, draft_id: str, item: dict, client=None,
) -> dict | None:
    """OWA deep link → read-only email-card meta. The ItemID query param IS
    the Graph message id in STANDARD base64 (+, /); Graph's REST ids use the
    URL-safe alphabet (-, _), so convert and fetch. None on any failure —
    callers fall back to the plain link rather than losing the reference.

    `client` is the mailbox to read from and should ALWAYS be the item owner's
    own (_scoped_graph_client). The bare GraphClient() fallback is the PRIMARY
    user's token, kept only for flag-OFF / single-tenant callers."""
    try:
        import sys as _sys
        import urllib.parse as _up
        from neo.domain.ms_graph import GraphClient  # noqa: WPS433

        qs = _up.parse_qs(_up.urlsplit(owa_url).query)
        raw = (qs.get("ItemID") or qs.get("ItemId") or qs.get("itemid") or [""])[0]
        if not raw:
            return None
        gc = client if client is not None else GraphClient()
        # OWA ItemIDs are EWS ids — translate to a Graph REST id (the naive
        # base64-alphabet swap 404s; verified live on triage item 126).
        try:
            tr = gc._graph_call("POST", "/me/translateExchangeIds", json_body={
                "inputIds": [raw], "sourceIdType": "ewsId", "targetIdType": "restId",
            })
            gid = (tr.get("value") or [{}])[0].get("targetId") or ""
        except Exception:  # noqa: BLE001 — fall back to the alphabet swap
            gid = ""
        if not gid:
            gid = raw.replace("+", "-").replace("/", "_")
        msg = gc.get_mail(gid)
        frm = _actual_sender_ea(msg)
        tos = [
            ((r or {}).get("emailAddress") or {}).get("address")
            for r in (msg.get("toRecipients") or [])
        ]
        ccs = [
            ((r or {}).get("emailAddress") or {}).get("address")
            for r in (msg.get("ccRecipients") or [])
        ]
        # A mailbox DRAFT gets an EDITABLE card whose Send fires THAT draft —
        # NOT a sent-flagged one. (A draft must never render as sent, so
        # sent:true is never stamped here.)
        if msg.get("isDraft"):
            import html as _html
            import re as _re
            b = msg.get("body") or {}
            text = b.get("content") or msg.get("bodyPreview") or ""
            if (b.get("contentType") or "").lower() == "html":
                text = _re.sub(r"<(br|/p|/div)\s*/?>", "\n", text, flags=_re.I)
                text = _re.sub(r"<[^>]+>", "", text)
                text = _html.unescape(text)
            text = _re.sub(r"\n{3,}", "\n\n", text).strip()
            return {
                "type": "email",
                "draft_id": gid,  # the REAL Outlook draft id — Send sends it
                "subject": msg.get("subject") or (item.get("title") or ""),
                "to": [t for t in tos if t],
                "cc": [c for c in ccs if c],
                "body": text,
                "send_as": "user",
            }
        preview = (msg.get("bodyPreview") or "").strip()
        # FULL body, not Graph's 255-char bodyPreview — the preview cut emails
        # mid-word and hid the actual
        # content behind an Outlook round-trip. HTML → readable text, bounded
        # only at a size where the card itself stops being useful.
        import html as _html
        import re as _re
        b = msg.get("body") or {}
        text = (b.get("content") or "").strip()
        if (b.get("contentType") or "").lower() == "html":
            text = _re.sub(r"<(?:style|script)[^>]*>.*?</(?:style|script)>", "",
                           text, flags=_re.I | _re.S)
            text = _re.sub(r"<(br|/p|/div|/tr)\s*/?>", "\n", text, flags=_re.I)
            text = _re.sub(r"<[^>]+>", "", text)
            text = _html.unescape(text)
        text = _re.sub(r"\n{3,}", "\n\n", text).strip()
        if not text:
            text = preview
        truncated = len(text) > 12000
        if truncated:
            text = text[:12000].rsplit("\n", 1)[0]
        received = str(msg.get("receivedDateTime") or "")[:16].replace("T", " ")
        header = f"From: {frm.get('name') or frm.get('address') or 'unknown'}"
        if received:
            header += f" · {received} UTC"
        body = (
            f"{header}\n\n{text}"
            + ("\n\n… (long email truncated — full copy in Outlook)" if truncated else "")
            + f"\n\n[Open in Outlook]({owa_url})"
        )
        return {
            "type": "email",
            "sent": True,  # read-only card — this is a real SENT/received email
            "draft_id": draft_id,
            "from": frm.get("address"),
            "from_name": frm.get("name") or frm.get("address"),
            "subject": msg.get("subject") or (item.get("title") or ""),
            "to": [t for t in tos if t],
            "cc": [c for c in ccs if c],
            "body": body,
            "web_link": owa_url,
            # Real Graph id: EmailThreadTrail renders the conversation trail
            # above the card, and /thread anchors on reply_message_id.
            "native_message_id": gid,
            "reply_message_id": gid,
        }
    except Exception:  # noqa: BLE001 — card is an upgrade, never a blocker
        return None


# ---------------------------------------------------------------------------
# GET /api/me — the signed-in identity for the app header / account menu
# ---------------------------------------------------------------------------
#
# Tiny read of the session so the React shell can show who's signed in and
# offer a "Sign out" affordance. Logout itself stays the existing /logout
# route (session.clear → /login); this only exposes identity, never mutates.


@router.get("/me")
def api_me(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    email = (user.get("email") or "").strip()
    # Resolve role from the DB so it reflects live role changes even if the
    # session predates them; fall back to the session value, else 'member'.
    role = user.get("role")
    try:
        row = request.app.state.store.get_user(email)
        if row and row.get("role"):
            role = row["role"]
        elif row is None:
            # The users row is gone (removed user). The
            # cookie outlives it by up to 14 days; its role must not.
            role = ""
    except Exception:
        pass
    # Multi-account roster: every identity signed in on this browser, so the
    # account menu can switch / sign out individually.
    accounts = [
        {"email": a.get("email"), "name": a.get("name") or "", "provider": a.get("provider") or ""}
        for a in (request.session.get("accounts") or [])
        if isinstance(a, dict) and a.get("email")
    ]
    if not any((a.get("email") or "").lower() == email.lower() for a in accounts):
        accounts.append({"email": email, "name": (user.get("name") or "").strip(),
                         "provider": user.get("provider") or ""})
    # Org identity the SPA renders (assistant name, its mailbox, the org's own
    # mail domains) — configured values, never a literal in the bundle.
    try:
        from ..org_settings import org_summary as _org_summary
        org = _org_summary()
    except Exception:  # noqa: BLE001 — /api/me must never 500 over config
        org = {"assistant_name": "Neo", "product_name": "Neo",
               "assistant_mailbox": "", "internal_domains": []}
    # This instance's own hosts, so a message link to the public base URL or
    # a legacy hostname navigates in-app instead of opening the remote
    # browser pane. Configured values only; "" / [] when unset,
    # which leaves the SPA trusting its current origin alone.
    try:
        from neo.core import public_urls as _pu_me
        org["public_base_url"] = _pu_me.base_url()
        org["legacy_hosts"] = _pu_me.legacy_hosts()
    except Exception:  # noqa: BLE001
        org["public_base_url"], org["legacy_hosts"] = "", []
    # The org's display name, so the account menu's workspace switcher can
    # label THIS workspace (multi-workspace). The same configured
    # value the sign-in page already shows unauthenticated.
    try:
        from neo.core import org_config as _oc_me
        org["org_name"] = str(_oc_me.get("org_name") or "").strip()
    except Exception:  # noqa: BLE001
        org["org_name"] = ""
    return JSONResponse(
        {
            "email": email,
            "name": (user.get("name") or "").strip(),
            "provider": user.get("provider") or "",
            "accounts": accounts,
            "role": role or "member",
            "org": org,
            # This server's upload cap, so the composer refuses an
            # oversize file BEFORE spending minutes uploading it. The same
            # number the save path enforces -- never a literal in the bundle.
            "limits": {"max_upload_mb": -(-_MAX_UPLOAD_BYTES // (1024 * 1024))},
        }
    )


# ---------------------------------------------------------------------------
# GET/PATCH /api/settings — per-user settings (channel prefs, etc.)
# ---------------------------------------------------------------------------


@router.get("/settings")
def api_get_settings(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    email = (user.get("email") or "").strip().lower()
    # SEAT STATUS, never the token. seat_status() is the only reader a route
    # is allowed to call: get_seat_token is for the spawn path.
    try:
        seat = base.seat_status(email)
    except Exception:  # noqa: BLE001 — an older store must not 500 Settings
        seat = {"connected": False, "exhausted": False}
    return JSONResponse({
        "settings": base.get_user_settings(email),
        "seat": seat,
        "valid_channels": ["web", "slack", "teams"],
        # The full contacts-capable slug set. The UI
        # intersects this with connected apps from /api/integrations to render
        # only connected, contacts-capable toggles.
        "contacts_app_options": list(_contact_sources()),
        # The same list the per-thread picker uses, so Settings can render the
        # new-thread default-model choice without a second round-trip — org
        # allowlist applied, so Settings cannot offer what the org forbids.
        # Here "" means "no preference", which a new thread fills from the org
        # default first (tasks.apply_new_thread_defaults), so say that model.
        "model_options": _models_for_org(request, default_id=_org_default_model(base)),
        # Only people who may approve a ship see the auto-ship toggle.
        "can_auto_ship": _can_auto_ship(base, email),
    })


@router.patch("/settings")
async def api_patch_settings(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    if any(body.get(k) for k in ("selfdrive_full_enabled", "auto_ship_own_promotions",
                                 "default_self_driving")):
        refused = _standing_yes_is_a_tap(user)
        if refused:
            return refused
    if "email_footers" in body and card_seen.is_turn(request):
        # A footer goes out under every mail the person sends and no card shows it.
        return JSONResponse(
            {"error": "not_for_a_turn",
             "detail": "The email footer is changed by the person in Settings."},
            status_code=403)
    # The new-thread default model is vocabulary-checked HERE, against the same
    # list the per-thread picker offers — storage only shape-checks it. An id
    # we do not offer would pin every future thread to a model the spawner
    # refuses, so refuse it loudly instead of silently keeping the old value.
    if "default_model" in body:
        want = (body.get("default_model") or "").strip()
        if want not in _MODEL_IDS:
            return JSONResponse({"error": "unsupported_model"}, status_code=400)
        allowed = _org_allowed_models(request)
        if allowed and want not in allowed:
            return JSONResponse(
                {"error": "model_not_allowed",
                 "detail": "Your organization does not permit that model."},
                status_code=400)
    # SEAT-FIRST needs a seat. Turning it on with nothing stored would be a
    # switch that silently does nothing — the turn would quietly keep billing
    # the org key and the person would believe their seat was in use.
    if body.get("seat_first"):
        store_chk = request.app.state.store
        base_chk = store_chk._base if hasattr(store_chk, "_base") else store_chk
        email_chk = ((user.get("email") or "").strip().lower())
        try:
            connected = bool(base_chk.seat_status(email_chk).get("connected"))
        except Exception:  # noqa: BLE001
            connected = False
        if not connected:
            return JSONResponse(
                {"error": "no_seat",
                 "detail": "Connect your Anthropic seat token first."},
                status_code=400)
    import time as _time
    # HANDS-FREE GATE: turning selfdrive_full_enabled ON
    # requires an explicit risk acknowledgment in the same request — the UI
    # shows the risks and sends acknowledge_risks: true only from that flow.
    # The ack timestamp is stamped HERE, server-side; a client-supplied value
    # is dropped so the stored time is always the moment this route saw the
    # acknowledgment. Turning it OFF needs no ceremony.
    body.pop("selfdrive_full_ack_at", None)
    if body.get("selfdrive_full_enabled"):
        if body.get("acknowledge_risks") is not True:
            return JSONResponse(
                {"error": "ack_required",
                 "detail": "Turning on Full Autopilot requires acknowledging "
                           "the risks."},
                status_code=400)
        body["selfdrive_full_ack_at"] = int(_time.time())
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    email = (user.get("email") or "").strip().lower()
    # AUTO-SHIP MY PROMOTIONS approves changes to Neo's own code: only a
    # super admin may turn it ON (turning it off needs nothing). The poller
    # re-checks the role every tick, so this is the front door, not the lock.
    if body.get("auto_ship_own_promotions") and not _can_auto_ship(base, email):
        return JSONResponse(
            {"error": "super_admin_only",
             "detail": "Only a super admin can auto-ship promotions."},
            status_code=403)
    merged = base.set_user_settings(email, body, now=int(_time.time()))
    return JSONResponse({"ok": True, "settings": merged})


def _can_auto_ship(base, email: str) -> bool:
    """Whether Settings may offer "Auto-ship my promotions" to ``email``:
    the instance auto-ship switch is on, they are a super admin, and the
    instance allows Neo mods. Fails closed."""
    try:
        from neo.core import workspace_guard as _wg
        from .tasks import auto_ship_config
        return bool(email) and auto_ship_config(base)["enabled"] \
            and _wg.requester_is_super_admin(email, base) \
            and bool(_wg.mods_allowed(base))
    except Exception:  # noqa: BLE001 — a lookup failure is not a yes
        return False


# ---------------------------------------------------------------------------
# GET /api/notifications, POST /api/notifications/read — the bell.
# Channel/event-type ON-OFF preferences ride on the existing
# GET/PATCH /api/settings (notify_channels / notify_events keys); this is
# just the read side of the bell itself plus mark-read.
# ---------------------------------------------------------------------------


@router.get("/notifications")
def api_list_notifications(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = request.app.state.store
    email = (user.get("email") or "").strip().lower()
    from neo.core import notify_user as _nu  # noqa: WPS433
    qp = request.query_params
    try:
        limit = min(max(int(qp.get("limit", 30)), 1), 200)
    except (TypeError, ValueError):
        limit = 30
    # Close whatever got done since the last look (a sent email, a shipped
    # promotion, an answered blocker) BEFORE counting, so the badge never
    # shows work that is already finished. Never raises. Shared: concurrent
    # and rapid polls (every tab, every 15s) reuse ONE pass, for at most a
    # short TTL (c=30 polls had serialized to a 15s p50).
    _nu.reconcile_open_shared(store, email)
    kinds = [k for k in (qp.get("kind") or "").split(",")
             if k.strip() in _nu.SIGNAL_KINDS]
    kinds = [k.strip() for k in kinds] or list(_nu.SIGNAL_KINDS)
    # Default = UNREAD: a read row drops out of the list (owner:
    # "the read ones should remove themselves from the notification lists").
    # state=open / closed / all keep the history reachable.
    state = (qp.get("state") or "unread").strip().lower()
    state = state if state in ("unread", "open", "closed") else None
    order = "oldest" if (qp.get("order") or "").strip().lower() == "oldest" else "newest"
    rows = store.list_notifications(email, limit=limit, kinds=kinds,
                                    state=state, order=order)
    unread = store.count_unread_notifications(email, kinds=list(_nu.SIGNAL_KINDS))
    return JSONResponse({"notifications": rows, "unread_count": unread})


@router.post("/notifications/read")
async def api_mark_notifications_read(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    ids = body.get("ids")
    if ids is not None:
        if not isinstance(ids, list):
            return JSONResponse({"error": "ids must be a list"}, status_code=400)
        try:
            ids = [int(i) for i in ids]
        except (TypeError, ValueError):
            return JSONResponse({"error": "ids must be integers"}, status_code=400)
    store = request.app.state.store
    email = (user.get("email") or "").strip().lower()
    import time as _time
    now = int(_time.time())
    touched = store.mark_notifications_read(email, ids=ids, now=now)
    # Informational rows (a reminder, a mention, a thread-less alert) are
    # done the moment they are read — close them NOW, not at the next poll.
    from neo.core import notify_user as _nu  # noqa: WPS433
    closed = _nu.close_seen(store, email, ids=ids, now=now)
    # The user just acted on the bell: the next poll reconciles for real.
    _nu.invalidate_reconcile(store, email)
    return JSONResponse({"ok": True, "marked": touched, "closed": closed})


@router.get("/notifications/channels")
def api_notification_channels(request: Request):
    """Which delivery channels can actually reach THIS user right now — for
    the Settings -> Channels card to grey out what isn't live instead of
    offering a toggle that would silently do nothing. Teams/iMessage have no
    notify_user.py send path yet (see neo/core/notify_user.py), so they
    always report unavailable rather than guessing at a connection state."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    email = (user.get("email") or "").strip().lower()
    import sys as _sys
    from neo.core import notify_user  # noqa: WPS433
    return JSONResponse({"channels": {
        "inapp": True,
        "email": notify_user._email_available(email),
        "slack": notify_user._slack_available(email),
        "teams": False,
        "imessage": False,
    }})


# ---------------------------------------------------------------------------
# Seat-first billing — the token in, and the measurement out
# ---------------------------------------------------------------------------
#
# The token is WRITE-ONLY across this boundary: it arrives here once and no
# endpoint ever returns it. Same discipline as the vault and the SECRET_CARD
# flow — a credential the user supplies is not a credential the assistant,
# or any GET, gets to read back.


@router.post("/settings/seat")
async def api_set_seat_token(request: Request):
    """Store the signed-in person's OWN Anthropic seat token.

    Only ever their own: a seat is licensed to a person, so there is no path
    here for one user to attach a seat to somebody else's account.
    """
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    token = str((body or {}).get("token") or "")
    if not token.strip():
        return JSONResponse({"error": "missing_token"}, status_code=400)
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    email = (user.get("email") or "").strip().lower()
    # set_seat_token is the choke point: it cleans the paste, checks the
    # shape, asks Anthropic once (up to 8s — off the event loop) and seals
    # the token. A refusal's message is written for the person and never
    # contains the token.
    from neo.core.seat_token import SeatTokenError
    try:
        status = await asyncio.to_thread(
            base.set_seat_token, email, token,
            label=str((body or {}).get("label") or "")[:60])
    except SeatTokenError as e:
        return JSONResponse({"error": "bad_token", "detail": str(e)},
                            status_code=400)
    return JSONResponse({"ok": True, "seat": status})


@router.delete("/settings/seat")
def api_clear_seat_token(request: Request):
    """Disconnect the seat AND turn seat-first off — leaving the flag on with
    no token would be a setting that lies about what is happening."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    email = (user.get("email") or "").strip().lower()
    removed = base.clear_seat_token(email)
    try:
        import time as _t
        base.set_user_settings(email, {"seat_first": False}, now=int(_t.time()))
    except Exception:  # noqa: BLE001
        pass
    return JSONResponse({"ok": True, "removed": removed,
                         "seat": base.seat_status(email)})


@router.get("/settings/seat/usage")
def api_seat_usage(request: Request):
    """The experiment's readout: tokens and dollars by meter, plus every
    rate-limit event, for this person over the last N days (default 14).

    This is the only way to learn a seat's real included tier — Anthropic
    publishes seat limits in hours and usage, never in tokens, so the ceiling
    has to be measured by running load at one and watching where it stops.
    """
    user = _user_from_session(request)
    if not user:
        return _unauth()
    import time as _t
    try:
        days = max(1, min(90, int(request.query_params.get("days", "14"))))
    except Exception:  # noqa: BLE001
        days = 14
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    email = (user.get("email") or "").strip().lower()
    since = int(_t.time()) - days * 86400
    return JSONResponse(base.seat_meter_rollup(user_email=email, since=since))


# ---------------------------------------------------------------------------
# GET /api/contacts — federated people typeahead for draft-card address fields
# ---------------------------------------------------------------------------
#
# Fans a short query out to the user's enabled contacts sources (per the
# ``contacts_apps`` setting), merges + dedupes + ranks, and returns at most 8
# rows. Every source call is isolated: a broken/absent/raising wrapper is
# skipped, never fatal — the endpoint MUST NOT 500 on a bad source. Queries
# under 2 chars never fan out.


def _contacts_ms_graph(q: str, email: str) -> list[dict]:
    """Fuzzy people search via Graph ``/me/people?$search`` (name OR email),
    falling back to an exact tenant-email resolve. Fuzzy needs the People.Read
    scope; if it's absent the search degrades to [] and the exact-email path
    still works."""
    from neo.domain.ms_graph import GraphClient
    from neo.web.routes.contacts import own_graph

    gc = GraphClient()
    # /me/people is a mailbox's own correspondents — personal data, so it is
    # read from the VIEWER's own Microsoft 365 or not at all.
    # Everyone gets the tenant directory (company contacts) via the exact
    # resolve below.
    mine = own_graph(email)
    rows = mine.search_people(q) if mine is not None else []
    if not rows and "@" in q:
        hit = gc.resolve_user(q)
        if hit:
            addr = (hit.get("mail") or hit.get("userPrincipalName") or "").strip().lower()
            if addr:
                rows = [{"name": hit.get("displayName") or addr, "email": addr}]
    return [{"name": r["name"], "email": r["email"], "source": "ms_graph"} for r in rows]


def _contacts_slack(q: str, email: str) -> list[dict]:
    """Fuzzy Slack directory search — matches ``q`` as a substring against member
    name/email (workspace members that have an email). Falls back to nothing when
    the token lacks the email scope."""
    from neo.channels.slack.slack_api import search_users

    return [
        {"name": r["name"], "email": r["email"], "source": "slack"}
        for r in search_users(q)
    ]


def _contacts_org(q: str, email: str) -> list[dict]:
    """People Neo ALREADY knows locally — registered org users, their known
    aliases, and prior task participants. Needs NO external credential, so
    the typeahead works on a fresh org (and on staging) instead of silently
    returning nothing when Microsoft/Slack aren't connected yet. Matches on email or
    name, case-insensitive substring."""
    import os as _os
    import sqlite3 as _sq
    from pathlib import Path as _P

    needle = (q or "").strip().lower()
    if len(needle) < 2:
        return []
    db = _os.environ.get("NEO_STATE_DB") or _neo_paths.state_db_path()
    rows: dict[str, str] = {}
    try:
        conn = _sq.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except Exception:  # noqa: BLE001
        return []
    try:
        for sql, args in (
            ("SELECT email, COALESCE(name,'') FROM users", ()),
            ("SELECT DISTINCT email, '' FROM task_shares", ()),
            ("SELECT alias, canonical FROM user_aliases", ()),
        ):
            try:
                for a, b in conn.execute(sql, args):
                    addr = (a or "").strip().lower()
                    name = (b or "").strip()
                    # user_aliases rows can be name→email; keep the address.
                    if "@" not in addr and "@" in (name or ""):
                        addr, name = name.strip().lower(), a
                    if "@" not in addr:
                        continue
                    rows.setdefault(addr, name)
                    if name and not rows[addr]:
                        rows[addr] = name
            except Exception:  # noqa: BLE001 — table may not exist yet
                continue
    finally:
        conn.close()
    out = []
    for addr, name in rows.items():
        if needle in addr or (name and needle in name.lower()):
            out.append({"name": name or addr.split("@")[0], "email": addr,
                        "source": "org"})
    return out


def _contacts_directory(d, q: str, email: str) -> list[dict]:
    """An app's DIRECTORY: every person in the org (``d`` is the
    ``app_capabilities.Directory`` its plugin returns).

    It rides the connection the org already made for that app, so it needs NO
    new consent and covers the whole company, not just people someone has
    emailed.

    Org-scope note: this reads NAMES + WORK ADDRESSES of colleagues — the
    directory is an org-shared resource by definition (the same list every
    employee sees in the mail composer). It exposes no one's mail or files.
    The sign-in is still the organization's, so its sharing rule is asked
    first, before the shared cache is read.
    The roster is cached briefly so a typeahead never re-hits the API per
    keystroke."""
    import time as _t

    needle = (q or "").strip().lower()
    if len(needle) < 2:
        return []
    from neo.core import connections as _conn
    if _conn.shared_session_denial(email, "google_admin"):
        return []
    now = _t.time()
    slot = _DIR_CACHE.setdefault(d.source, {"at": 0.0, "rows": None})
    cached = slot.get("rows")
    if cached is None or now - slot.get("at", 0) > _DIR_CACHE_TTL:
        try:
            rows = [
                {"name": (u.get("name") or "").strip(),
                 "email": (u.get("email") or "").strip().lower()}
                for u in d.list_users(email)
                if u.get("email") and not u.get("suspended")
            ]
        except Exception as e:  # noqa: BLE001 — not connected / no scope / API down
            log.info("contacts: directory %s unavailable (%s)", d.source, e)
            rows = []
            # Cache the miss briefly too: a disconnected org must not pay a
            # failing round-trip on every keystroke.
        slot.update(at=now, rows=rows)
        cached = rows
    return [
        {"name": r["name"] or r["email"].split("@")[0], "email": r["email"],
         "source": d.source}
        for r in cached
        if needle in r["email"] or needle in (r["name"] or "").lower()
    ]


# Roster cache per directory source (name+email only) — shared across requests.
_DIR_CACHE: dict = {}
_DIR_CACHE_TTL = 600  # seconds


def _contacts_google(q: str, email: str) -> list[dict]:
    """PERSONAL Google contacts + prior correspondents via the People API
    (``otherContacts.search`` + ``people.searchContacts``).

    Scope-gated: returns [] unless the token on file actually carries
    ``contacts.readonly`` / ``contacts.other.readonly``. Granting them means
    connecting with the contacts scope — ``?scopes=contacts`` on the per-user
    flow (/auth/google/connect/google_personal). The WORKSPACE directory — the
    org-wide list — comes from the directory apps (_contacts_directory) and needs none of
    this."""
    needle = (q or "").strip()
    if len(needle) < 2:
        return []
    try:
        import json as _json
        import sys as _sys
        from neo.core import connections as _conn  # type: ignore
        # THEIR OWN Google first. ``google_personal`` is the per-user row
        # (users/<email>/...), so a teammate who connected their own account
        # gets their own contacts; ``google_primary`` stays the fallback for
        # the primary's long-standing token. Without this ordering a
        # non-primary user's per-user connect would be invisible to the one
        # consumer that already reads per-user Google.
        # own_token_path accepts only a grant the viewer OWNS (and refuses an
        # empty viewer, whose token_path would be the primary's).
        tp = _conn.own_token_path(email or None, "google_personal", "google_primary",
                                  action="contacts_typeahead")
        if tp is None:
            return []
        blob = _json.loads(tp.read_text())
        scopes = (blob.get("scope") or blob.get("scopes") or "")
        scopes = scopes.split() if isinstance(scopes, str) else list(scopes)
        if not any("contacts" in sc for sc in scopes):
            return []  # not granted — the connect card can offer the re-auth
        from google.oauth2.credentials import Credentials  # type: ignore
        from googleapiclient.discovery import build  # type: ignore
        creds = Credentials(
            token=blob.get("access_token"), refresh_token=blob.get("refresh_token"),
            token_uri=blob.get("token_uri") or "https://oauth2.googleapis.com/token",
            client_id=blob.get("client_id"), client_secret=blob.get("client_secret"),
            scopes=scopes,
        )
        svc = build("people", "v1", credentials=creds, cache_discovery=False)
        out: list[dict] = []
        for call in (
            lambda: svc.otherContacts().search(
                query=needle, readMask="names,emailAddresses", pageSize=8).execute(),
            lambda: svc.people().searchContacts(
                query=needle, readMask="names,emailAddresses", pageSize=8).execute(),
        ):
            try:
                for hit in (call().get("results") or []):
                    person = hit.get("person") or {}
                    addrs = person.get("emailAddresses") or []
                    names = person.get("names") or []
                    addr = (addrs[0].get("value") if addrs else "").strip().lower()
                    if not addr:
                        continue
                    nm = (names[0].get("displayName") if names else "") or addr.split("@")[0]
                    out.append({"name": nm, "email": addr, "source": "google"})
            except Exception:  # noqa: BLE001 — one endpoint may be unavailable
                continue
        return out
    except Exception as e:  # noqa: BLE001 — never break the typeahead
        log.info("contacts: google people lookup skipped (%s)", e)
        return []


# slug -> callable(query, user_email) -> list[{name,email,source}]. A slug in
# ``contacts_apps`` but absent here is simply skipped.
_CONTACT_SOURCES = {
    # Local, credential-free, and always enabled (see api_contacts): the
    # people Neo already knows. Everything below needs a connection.
    "org": _contacts_org,
    "ms_graph": _contacts_ms_graph,
    "slack": _contacts_slack,
    "google_primary": _contacts_google,
    # The per-user Google row. Same reader — it prefers whichever of the two
    # tokens this person actually has — but listing it here is what puts a
    # toggle in Settings for someone whose ONLY Google is their own.
    "google_personal": _contacts_google,
}


def _contact_sources() -> dict:
    """Every source, best first (the order decides which one wins a duplicate
    address): the org's own list, each directory app, the rest above, then
    every other app that can search its people."""
    from neo.core import app_capabilities  # noqa: WPS433
    out = {k: v for k, v in _CONTACT_SOURCES.items() if k == "org"}
    for d in app_capabilities.directories():
        out[d.source] = lambda q_, e_, d=d: _contacts_directory(d, q_, e_)
    for k, v in _CONTACT_SOURCES.items():
        out.setdefault(k, v)
    for c in app_capabilities.contact_sources():
        if c.search is not None:
            out.setdefault(c.source, c.search)
    return out


def _rank(rows: list[dict], q: str) -> list[dict]:
    """Stable-sort rows into relevance tiers against ``q``:
    0 exact-email match, 1 prefix match (email local-part or name),
    2 substring match (email or name), 3 everything else. Stable within a tier.
    """
    ql = q.strip().lower()
    local = ql.split("@", 1)[0]

    def tier(r: dict) -> int:
        addr = (r.get("email") or "").lower()
        name = (r.get("name") or "").lower()
        addr_local = addr.split("@", 1)[0]
        if addr == ql:
            return 0
        if addr_local.startswith(local) or name.startswith(ql):
            return 1
        if ql in addr or ql in name:
            return 2
        return 3

    return sorted(rows, key=tier)


async def _federate_contacts(q: str, email: str, enabled: set) -> list[dict]:
    """Fan ``q`` out to the enabled sources, merge/dedupe by lowercased email,
    rank, and cap at 8. Never raises: a failing source is logged and skipped."""
    out: list[dict] = []
    seen: set = set()
    for slug, fn in _contact_sources().items():
        if slug not in enabled:
            continue
        try:
            # Sources are sync HTTP wrappers — run each in a threadpool so a
            # slow/blocking call can't stall the loop, while still isolating
            # failures per-source.
            rows = await asyncio.to_thread(fn, q, email)
        except Exception as e:  # noqa: BLE001
            log.warning("contacts source %s failed: %s", slug, e)
            continue
        for r in rows or []:
            addr = (r.get("email") or "").strip().lower()
            if not addr or addr in seen:
                continue
            seen.add(addr)
            out.append({"name": r.get("name") or addr, "email": addr, "source": slug})
    return _rank(out, q)[:8]


@router.get("/contacts")
async def api_contacts(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    q = (request.query_params.get("q") or "").strip()
    if len(q) < 2:
        return JSONResponse({"contacts": []})  # too-short queries never fan out

    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    email = (user.get("email") or "").strip().lower()
    # DEFAULT SOURCES (the "invite dropdown disappeared" report):
    # an unset contacts_apps used to mean ZERO sources — every typeahead
    # (participants row, draft To/Cc) silently returned nothing for any user
    # who never visited Settings. Default to the two working directory
    # sources; an explicit (even empty) setting still wins.
    _prefs = base.get_user_settings(email).get("contacts_apps")
    enabled = set(_prefs) if _prefs is not None else {"ms_graph", "slack"}
    enabled.add("org")  # local directory is always available (no credential)
    # A directory app rides the org's existing connection — no per-user
    # setup, so it's on unless explicitly removed.
    from neo.core import app_capabilities  # noqa: WPS433
    for _d in app_capabilities.directories():
        if _prefs is None or _d.source in (_prefs or []):
            enabled.add(_d.source)

    results = await _federate_contacts(q, email, enabled)
    return JSONResponse({"contacts": results})


# ---------------------------------------------------------------------------
# GET /api/integrations — credential/integration list for the React surface
# ---------------------------------------------------------------------------
#
# Mirrors the server-rendered /integrations dashboard (routes/integrations.py):
# both call ``integrations_registry.list_groups`` scoped to the signed-in
# user's connection namespace, so the JSON carries the same grouped rows the
# HTML page builds (group title + per-row status / scopes / expires_at /
# identity / actions). Read-only; the connect/refresh/disconnect writes stay
# on the existing /integrations form POSTs so there is one write path.


ORG_MANAGED_NOTE = "Set up for the whole organization. An administrator manages it."


def _member_view(row: dict) -> dict:
    """An organization connection as a non-administrator sees it: no buttons
    that would be refused, and who to ask."""
    return dict(row, actions=[], start_route=None, org_managed=True, address=None,
                note=ORG_MANAGED_NOTE)


def _show_org_rows(request: Request, payload: dict, email: str | None) -> None:
    """Organization rows show the ORGANIZATION's connection to an
    administrator (their own folder holds nothing for these), and no actions
    to anybody else."""
    from neo.core import integrations_registry as reg  # noqa: WPS433

    def one(row: dict) -> dict:
        if row.get("identity_mode") != "org":
            return row
        integ = reg.get_integration(row.get("slug") or "", viewer=email)
        if integ is None:
            return row
        shown_for, may_change = org_connection_gate.view_for(request, integ, email)
        if not may_change:
            return _member_view(row)
        return row if shown_for == email else {**row, **reg.status_for(integ, shown_for)}

    payload["rows"] = [one(r) for r in payload.get("rows", [])]
    for grp in payload.get("groups", []):
        grp["rows"] = [one(r) for r in grp.get("rows", [])]


@router.get("/integrations")
def api_integrations(request: Request):
    # Deliberately SYNC (FastAPI runs it on the threadpool): the registry walk
    # underneath is all sqlite + file stats. As an async handler it ran on the
    # event loop, and when the org_apps table grew it held the loop for 9-14s
    # per request — every other API call (skills, tasks, home) queued behind
    # it and the whole app read as "not loading".
    user = _user_from_session(request)
    if not user:
        return _unauth()

    # Lazy import, kept local so a registry import hiccup can't break the
    # rest of /api (same posture as /skills).
    try:
        from neo.core import integrations_registry
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("integrations_registry import failed: %s", exc)
        return JSONResponse(
            {"groups": [], "rows": [], "summary": {}, "error": "integrations_unavailable"}
        )

    # Scope to the signed-in account's connection namespace, matching the
    # HTML dashboard's _canonical_user (lower-cased email; primary → legacy).
    email = user.get("email")
    canon = email.strip().lower() if email else None
    payload = integrations_registry.list_groups(canon)
    _show_org_rows(request, payload, canon)

    # GENERALIZE FOR NON-PRIMARY USERS: the
    # registry's display names carry the PRIMARY user's history ("legacy
    # account", "<owner> personal") — meaningless or
    # misleading for anyone else. For a non-primary viewer: generic catalog
    # names, no primary-flavored notes, and hide the primary's idiosyncratic
    # extra slots unless the viewer actually has a connection on one.
    scope = _scope(request)
    if scope is not None and not _is_primary_scope(scope):
        try:
            from .. import app_catalog
            def _clean(row: dict, seen: set) -> dict | None:
                slug = row.get("slug") or ""
                app_id = app_catalog.SLUG_TO_APP.get(slug, slug)
                app = app_catalog.APPS.get(app_id)
                connected = (row.get("status") or "") == "connected"
                multi = bool(app.multi_account) if app else False
                # multi_account apps (facebook, airbnb, salesforce) fold
                # several DIFFERENT connection methods onto one app_id on
                # purpose — hiding the unconnected ones here doesn't declutter
                # a spare slot, it deletes the only working way in for anyone
                # whose first-seen row (oauth) was never set up: they would hit a
                # dead-end Salesforce oauth page with no browser-session
                # fallback in sight.
                if not multi and not connected and app_id in seen:
                    return None  # primary's extra single-account slots stay invisible
                seen.add(app_id)
                row = dict(row)
                row["display_name"] = (app.name if app else (row.get("display_name") or slug))
                # The registry's note is primary-flavored history ON A
                # CONNECTED row ("legacy account"), so that's the only
                # case worth replacing with the generic blurb. On a row the
                # viewer hasn't connected yet, the note is instructional —
                # how to connect, or (via oauth_client_configured above) why
                # they can't yet — and dropping it for a non-primary viewer
                # would leave that viewer with no explanation and no
                # visible path to the Salesforce browser-session fallback.
                if connected:
                    row["note"] = (app.description if app else "") or ""
                return row

            _seen_g: set = set()
            for grp in payload.get("groups", []):
                grp["rows"] = [r for r in (
                    _clean(r, _seen_g) for r in grp.get("rows", [])
                ) if r]
            payload["groups"] = [g for g in payload.get("groups", []) if g.get("rows")]
            if payload.get("rows"):
                _seen_r: set = set()
                payload["rows"] = [r for r in (
                    _clean(dict(r), _seen_r) for r in payload.get("rows", [])
                ) if r]
        except Exception as exc:  # noqa: BLE001 — worst case: primary labels
            log.warning("non-primary integrations generalization failed: %s", exc)

    # Attach real logos from the federated pipeline. VERIFIED ONLY: a row gets an
    # icon_url only when the cache holds a logo that passes org_logos.judge
    # (real mark, square, big enough, not a placeholder). Everything else is
    # searched in the background (every source, best candidate wins) and the
    # tile shows its glyph until the next load picks the logo up.
    try:
        from .. import org_logos
        store = request.app.state.store
        base = getattr(store, "_base", store)
        _pending: list = []
        for row in payload.get("rows", []):
            dom = _integration_domain(row)
            row["icon_url"] = _verified_logo_ref(base, dom, _pending)
            # Apps grid tap: where "This device" opens, and the
            # streamed-browser platform behind "On Neo" / "On <your device>".
            row["open_url"] = _integration_open_url(row)
            row["browser_platform"] = (
                _integration_platform(row) if row.get("kind") == "browser_session" else None)
        # groups carry their own row dicts — mirror by slug.
        by_slug = {r.get("slug"): r for r in payload.get("rows", [])}
        for grp in payload.get("groups", []):
            for row in grp.get("rows", []):
                src = by_slug.get(row.get("slug")) or {}
                for k in ("icon_url", "open_url", "browser_platform"):
                    row[k] = src.get(k)
        org_logos.warm_async(base, _pending)
    except Exception as exc:  # noqa: BLE001
        log.warning("integration logo enrich failed: %s", exc)
    # The app detail page's connection panel.
    for row in payload.get("rows", []):
        row["connection"] = connection_detail(row)
    for grp in payload.get("groups", []):
        for row in grp.get("rows", []):
            row["connection"] = connection_detail(row)
    # Catalog layer: fold connection rows into APPS (generic name/description,
    # multi-account grouping — e.g. the four Google rows are ONE app with four
    # accounts) plus the catalog apps this user hasn't connected yet.
    try:
        from .. import app_catalog
        payload["catalog"] = app_catalog.catalog_payload(payload)
        # METHOD LADDER. Each app carries every way in, ranked,
        # each with its own status — including ``unavailable`` with a reason
        # and who can fix it. The page can then show ONE Connect button whose
        # status is the best method's, instead of one row per credential
        # method with a button that may be a dead end.
        from .. import connect_flow
        connect_flow.attach(payload["catalog"])
    except Exception as exc:  # noqa: BLE001
        log.warning("app catalog fold failed: %s", exc)
    try:
        base = store._base if hasattr(store, "_base") else store
        payload["sharing"] = base.all_connection_sharing()  # slug -> policy
        slugs = {str(r.get("slug") or "") for r in payload.get("rows", [])} | {
            str(r.get("slug") or "") for g in payload.get("groups", [])
            for r in g.get("rows", [])}
        payload["sharing_access"] = _sharing_access(
            request, sorted(slugs - {""}), payload["sharing"])
        # Only what this person's page lists: a policy names its app.
        payload["sharing"] = {k: v for k, v in payload["sharing"].items() if k in slugs}
        # slug -> default browser runtime ("auto" when unset). The picker
        # was per-sign-in state, so a site that MUST run on a real device
        # had to be re-chosen every time.
        payload["runtime"] = {
            k: v for k, v in base.all_connection_runtime().items() if k in slugs}
    except Exception:  # noqa: BLE001 — absent table = defaults everywhere
        payload.setdefault("sharing", {})
    return JSONResponse(payload)


# Map each connection to the domain whose logo represents it (federated pipeline).
_INTEGRATION_DOMAINS = {
    "google_primary": "google.com", "google_gmail_compose": "gmail.com",
    "google_drive_sa": "google.com",
    "google_personal": "google.com",
    "ms_graph": "microsoft.com", "clickup": "clickup.com",
    "salesforce": "salesforce.com", "notion": "notion.so", "github": "github.com",
    "google_admin": "google.com",
}


def _record_catalog(field: str) -> dict:
    """The same fact for apps that ship as records (``app_records/<slug>.json``,
    ``catalog`` block): an app says it itself, so no table here names it."""
    from neo.domain import app_seed  # noqa: WPS433
    return app_seed.catalog_values(field)


def _verified_logo_ref(store, dom: str | None, pending: list) -> str | None:
    """The /api/logo ref for ``dom`` ONLY if the cache holds a logo that passes
    org_logos.judge; otherwise None, and ``dom`` is queued for a background
    search. A ref to an unverified logo is what let a placeholder render."""
    from .. import org_logos
    if not dom:
        return None
    if org_logos.resolve(store, dom, fetch=False):
        return org_logos.logo_ref(dom)
    pending.append(dom)
    return None


# Hosts that belong to a brand under another name: a vendor's dynamic-DNS
# address is that vendor, a managed cluster's API server is Kubernetes.
_HOST_BRAND = {"dynamic-m.com": "meraki.com", "azmk8s.io": "kubernetes.io"}


# Where "open on this device" lands for connections whose login page isn't on
# record (OAuth / API-key rows). Browser-session apps carry their own URL.
_INTEGRATION_OPEN_URLS = {
    "google_primary": "https://drive.google.com", "google_gmail_compose": "https://mail.google.com",
    "google_drive_sa": "https://drive.google.com", "google_personal": "https://drive.google.com",
    "google_youtube": "https://studio.youtube.com",
    "ms_graph": "https://www.office.com",
    "clickup": "https://app.clickup.com", "salesforce": "https://login.salesforce.com",
    "notion": "https://www.notion.so", "github": "https://github.com",
    "slack": "https://app.slack.com",
    "anthropic_cost": "https://console.anthropic.com",
}
# Hosts whose last two labels are not the brand (registrable suffixes).
_TWO_LABEL_SUFFIXES = {"co.uk", "com.au", "co.nz", "co.jp", "com.br", "co.in"}


def _registrable(host: str) -> str | None:
    host = (host or "").strip().lower().split(":")[0].strip(".")
    parts = [p for p in host.split(".") if p]
    if len(parts) < 2:
        return None
    n = 3 if ".".join(parts[-2:]) in _TWO_LABEL_SUFFIXES and len(parts) >= 3 else 2
    return ".".join(parts[-n:])


def _integration_platform(row: dict) -> str | None:
    """The streamed-browser platform behind a browser-session row: the one its
    start_route names (/browser-session/airbnb for slug airbnb_browser), else
    a runtime record keyed by its own slug."""
    try:
        from .browser_session import _social_browser
        plats = _social_browser().PLATFORMS
    except Exception:  # noqa: BLE001 — logos/links must never break the page
        return None
    route = str(row.get("start_route") or "")
    cand = route.split("/browser-session/", 1)[1].split("?", 1)[0] if "/browser-session/" in route else ""
    for p in (cand, str(row.get("slug") or "")):
        try:
            if p and p in plats:
                return p
        except Exception:  # noqa: BLE001
            return None
    return None


def _integration_login_url(row: dict) -> str | None:
    """The site a browser-session connection signs into: its platform's
    login_url, else the runtime app record's. None for OAuth/API-key rows."""
    plat = _integration_platform(row)
    if plat:
        try:
            from .browser_session import _social_browser
            u = _social_browser().PLATFORMS[plat].get("login_url")
            if u:
                return str(u)
        except Exception:  # noqa: BLE001
            pass
    try:
        from neo.domain import org_apps
        spec = org_apps.get_spec(str(row.get("slug") or "")) or {}
        if spec.get("login_url"):
            return str(spec["login_url"])
        eg = spec.get("egress_domains") or []
        if eg:
            return f"https://{eg[0]}"
    except Exception:  # noqa: BLE001
        pass
    return None


def _integration_open_url(row: dict) -> str | None:
    """A plain https URL for "open on this device" — never an internal route.
    Neo's own marker params (?echo_login=1) are dropped."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    slug = (row.get("slug") or "").lower()
    url = (_INTEGRATION_OPEN_URLS.get(slug) or _record_catalog("open_url").get(slug)
           or _integration_login_url(row))
    if not url:
        return None
    u = urlsplit(url)
    if u.scheme != "https" or not u.netloc:
        return None
    q = urlencode([(k, v) for k, v in parse_qsl(u.query) if k != "echo_login"])
    return urlunsplit((u.scheme, u.netloc, u.path, q, ""))


def _integration_domain(row: dict) -> str | None:
    slug = (row.get("slug") or "").lower()
    if slug in _INTEGRATION_DOMAINS:
        return _INTEGRATION_DOMAINS[slug]
    if dom := _record_catalog("domain").get(slug):
        return dom
    from ..org_settings import is_secondary_google_slug
    if is_secondary_google_slug(slug):
        return "google.com"
    # The site the connection actually signs into (guessing from
    # the display name minted "slacksearchyourdms.com", "airbnbbrowsersession.com"
    # and "salesforceacmeorg.com", which all came back as letter placeholders).
    url = (_INTEGRATION_OPEN_URLS.get(slug) or _record_catalog("open_url").get(slug)
           or _integration_login_url(row))
    if url:
        from urllib.parse import urlsplit
        d = _registrable(urlsplit(url).netloc)
        if d:
            return _HOST_BRAND.get(d, d)
    # No address on record: NO GUESS. Guessing "<name>.com" from the display
    # name put an unrelated company's logo on Product13 (opsboard.example) and minted
    # placeholder domains (devicelab.com, googleworkspaceadmin.com). A row
    # with no known site shows its glyph instead of someone else's brand.
    return None


# ---------------------------------------------------------------------------
# POST /api/integrations/{slug}/refresh | /disconnect — connection actions
# ---------------------------------------------------------------------------
#
# JSON twins of the Jinja /integrations form POSTs (routes/integrations.py),
# so the React surface can refresh/disconnect a connection in-place instead
# of bouncing to the legacy page. Both call the SAME registry methods scoped
# to the signed-in user's namespace (_integrations_canon → registry), so a
# user only ever touches their own credentials. (connect = the browser
# navigating to the row's start_route /auth/<provider>/login; no endpoint.)
# CSRF: same posture as the other /api POSTs — same-origin session cookie.


def _integrations_canon(request: Request) -> str | None:
    user = _user_from_session(request) or {}
    email = user.get("email")
    return email.strip().lower() if email else None


def _acting_on(request: Request, integration: Any) -> str | None:
    """Whose connection this change lands on; raises Refused for somebody who
    may not change the organization's."""
    return org_connection_gate.acting_identity(
        request, integration, _user_from_session(request))


@router.post("/integrations/{slug}/refresh")
async def api_integration_refresh(slug: str, request: Request):
    if not _user_from_session(request):
        return _unauth()
    try:
        from neo.core import integrations_registry
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("integrations_registry import failed: %s", exc)
        return JSONResponse({"error": "integrations_unavailable"}, status_code=503)
    integration = integrations_registry.get_integration(
        slug, viewer=_integrations_canon(request))
    if integration is None:
        return _not_found("unknown_integration")
    try:
        acting = _acting_on(request, integration)
    except org_connection_gate.Refused as e:
        return JSONResponse({"ok": False, "slug": slug, "error": str(e)},
                            status_code=403)
    # refresh_oauth_token does a blocking urllib token POST (20s timeout) — keep
    # it off the event loop so a slow OAuth provider can't freeze the server.
    try:
        await asyncio.wait_for(
            asyncio.to_thread(
                integrations_registry.refresh_oauth_token,
                integration,
                acting,
            ),
            timeout=25,
        )
    except integrations_registry.RefreshError as e:
        return JSONResponse(
            {"ok": False, "slug": slug, "error": str(e)}, status_code=502,
        )
    except asyncio.TimeoutError:
        return JSONResponse(
            {"ok": False, "slug": slug, "error": "refresh timed out"}, status_code=504,
        )
    return JSONResponse(
        {"ok": True, "slug": slug, "message": f"{integration.display_name}: refreshed"}
    )


@router.post("/integrations/{slug}/disconnect")
def api_integration_disconnect(slug: str, request: Request, account: str | None = None):
    """``?account=<address>`` disconnects ONE address of a multi-account row
    (a person's second Google); without it, the default slot as before."""
    if not _user_from_session(request):
        return _unauth()
    try:
        from neo.core import integrations_registry
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("integrations_registry import failed: %s", exc)
        return JSONResponse({"error": "integrations_unavailable"}, status_code=503)
    integration = integrations_registry.get_integration(
        slug, viewer=_integrations_canon(request))
    if integration is None:
        return _not_found("unknown_integration")
    try:
        acting = _acting_on(request, integration)
    except org_connection_gate.Refused as e:
        return JSONResponse({"ok": False, "slug": slug, "error": str(e)},
                            status_code=403)
    try:
        result = integrations_registry.disconnect(
            integration, user=acting,
            account=(account or "").strip().lower() or None)
    except ValueError:
        return JSONResponse({"error": "bad_account"}, status_code=400)
    return JSONResponse({"ok": True, "slug": slug,
                         **integrations_registry.disconnect_answer(integration, result)})


# ---------------------------------------------------------------------------
# POST /api/skills/{name}/toggle — flip a skill on/off (JSON twin of the
# Jinja /skills/{name}/toggle form POST in routes/skills.py)
# ---------------------------------------------------------------------------
#
# Body: ``{"disabled": bool}``. ``disabled=true`` writes a row to
# skills_disabled (the spawn-prompt composition omits that skill); false
# removes it. Same write path the HTML form uses (store.set_skill_disabled),
# scoped to the signed-in user's email, and the name is validated against
# known_skill_names() so a typo can't smuggle an arbitrary string into
# state.db. Returns ``{ok, name, disabled}``.


@router.post("/skills/{name}/toggle")
async def api_skill_toggle(name: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()

    # Lazy import (same posture as GET /api/skills): keep the aggregator out of
    # module-load so an import hiccup can't break the rest of /api.
    try:
        from ..neo_aggregator import known_skill_names
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("known_skill_names import failed: %s", exc)
        return JSONResponse({"error": "skills_unavailable"}, status_code=503)

    # The aggregator catalogue only knows connector/tool names; the markdown
    # skills (skills_loader) were never in it, so toggling e.g. "example-skill"
    # 404'd with a red "unknown_skill" under the card.
    # Union in the md-skill names visible to this user.
    valid = set(known_skill_names())
    try:
        from neo.core.skills_loader import iter_skills, skill_user_for

        valid |= {
            s.name
            for s in iter_skills(user=skill_user_for((user.get("email") or "").strip()))
        }
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("skills_loader names unavailable for toggle: %s", exc)
    if name not in valid:
        return _not_found("unknown_skill")

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    disabled = bool(payload.get("disabled"))

    store = _scoped_store(request)
    email = (user.get("email") or "").strip()
    store.set_skill_disabled(
        user_email=email,
        skill_name=name,
        disabled=disabled,
        source=name.split(".", 1)[0],
    )
    return JSONResponse({"ok": True, "name": name, "disabled": disabled})


# ---------------------------------------------------------------------------
# PATCH /api/skills/{name} — edit a skill, saving it to the database
# ---------------------------------------------------------------------------
#
# Skills are rows (neo/core/org_skills.py), like apps, connections and
# settings. They used to be markdown files, and this route used to rewrite
# the file in place — which meant an edit made in the app lived only on that
# box's disk, under a gitignored directory, with no backup (30 of 32 skill
# files were in exactly that state).
#
# A skill that still comes from a file is COPIED ON WRITE: the edit is saved
# as a row, which shadows the file by name from the next prompt build on. So
# the file tree is never mutated here and never needs to be.
#
# Scoping is org_skills' and not this route's: your own skills are yours to
# write, a global one is super-admin only (it composes into everyone's
# prompt). That replaces the old ECHO_PRIMARY_USER check, per the
# requester-centric governance rule — the gate is the ROLE, not a name.


@router.patch("/skills/{name}")
async def api_skill_edit(name: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    email = (user.get("email") or "").strip()

    try:
        from neo.core import org_skills
        from neo.core.skills_loader import iter_skills, skill_user_for
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("skills layer import failed: %s", exc)
        return JSONResponse({"error": "skills_unavailable"}, status_code=503)

    skill = next(
        (s for s in iter_skills(user=skill_user_for(email)) if s.name == name),
        None,
    )
    if skill is None:
        return _not_found("unknown_skill")

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    new_body = payload.get("body")
    new_title = payload.get("title")
    if new_body is None and new_title is None:
        return JSONResponse({"error": "nothing_to_update"}, status_code=400)
    if new_body is not None:
        if not isinstance(new_body, str) or not new_body.strip():
            return JSONResponse({"error": "body_must_be_nonempty"}, status_code=400)
        if len(new_body) > org_skills.MAX_BODY:
            return JSONResponse({"error": "body_too_large"}, status_code=400)
    if new_title is not None and (
        not isinstance(new_title, str) or not new_title.strip() or len(new_title) > 200
    ):
        return JSONResponse({"error": "bad_title"}, status_code=400)

    # Everything not being edited is carried over verbatim — including the
    # kind/trigger/guardrail that decide whether this body loads inline or
    # behind an index line. Dropping those on a body edit would silently
    # change how the skill loads.
    spec = {
        "name": skill.name,
        "scope": skill.scope,
        "owner_email": (skill.user or email) if skill.scope == "user" else None,
        "title": (new_title.strip() if new_title is not None
                  else (skill.title or "")),
        "body": new_body if new_body is not None else skill.body,
        "kind": getattr(skill, "kind", "") or "policy",
        "trigger": getattr(skill, "trigger", "") or "",
        "guardrail": getattr(skill, "guardrail", "") or "",
        "applies_to": skill.applies_to,
        "priority": skill.priority,
        "enabled": skill.enabled,
    }
    if spec["kind"] == "policy" and not spec["trigger"]:
        # A file-backed skill has no row metadata yet; take the classification
        # from the loader's triage so copy-on-write preserves how it loads.
        try:
            from neo.core.skills_loader import _triage

            spec["kind"], spec["trigger"], spec["guardrail"] = _triage(skill)
        except Exception:  # pragma: no cover - defensive
            pass

    try:
        saved = org_skills.save_skill(spec, actor=email)
    except ValueError as exc:
        status = 403 if "super admin" in str(exc) or "your own" in str(exc) else 400
        return JSONResponse({"error": str(exc)}, status_code=status)

    log.info("skill %s saved to db by %s (%d bytes)", name, email, len(saved["body"]))
    return JSONResponse({"ok": True, "name": name, "scope": saved["scope"]})


# ---------------------------------------------------------------------------
# POST /api/integrations/{slug}/key | /pause | /enable — connection actions
# ---------------------------------------------------------------------------
#
# JSON twins of the Jinja /integrations form POSTs (routes/integrations.py).
# Each calls the SAME registry method scoped to the signed-in user's
# connection namespace (_integrations_canon → registry), so a user only ever
# touches their own credentials. CSRF: same posture as the other /api POSTs
# (same-origin session cookie).


@router.post("/integrations/{slug}/key")
async def api_integration_rotate_key(slug: str, request: Request):
    if not _user_from_session(request):
        return _unauth()
    try:
        from neo.core import integrations_registry
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("integrations_registry import failed: %s", exc)
        return JSONResponse({"error": "integrations_unavailable"}, status_code=503)
    integration = integrations_registry.get_integration(
        slug, viewer=_integrations_canon(request))
    if integration is None:
        return _not_found("unknown_integration")
    try:
        acting = _acting_on(request, integration)
    except org_connection_gate.Refused as e:
        return JSONResponse({"ok": False, "slug": slug, "error": str(e)},
                            status_code=403)

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    api_key = (payload.get("api_key") or "").strip()
    if not api_key:
        return JSONResponse(
            {"ok": False, "slug": slug, "error": "missing_api_key"}, status_code=400,
        )

    # rotate_api_key validates the key with a blocking urllib call (validate_fn,
    # 20s timeout) — offload so a slow vendor endpoint can't stall the loop.
    try:
        await asyncio.wait_for(
            asyncio.to_thread(
                integrations_registry.rotate_api_key,
                integration,
                api_key,
                acting,
                str(payload.get("address") or "") or None,
                key_for=str(payload.get("key_for") or "") or None,
            ),
            timeout=25,
        )
    except integrations_registry.KeyRotationError as e:
        return JSONResponse(
            {"ok": False, "slug": slug, "error": str(e)}, status_code=400,
        )
    except asyncio.TimeoutError:
        return JSONResponse(
            {"ok": False, "slug": slug, "error": "validation timed out"}, status_code=504,
        )
    return JSONResponse(
        {"ok": True, "slug": slug, "message": f"{integration.display_name}: key rotated"}
    )


@router.post("/integrations/{slug}/pause")
def api_integration_pause(slug: str, request: Request):
    if not _user_from_session(request):
        return _unauth()
    try:
        from neo.core import integrations_registry
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("integrations_registry import failed: %s", exc)
        return JSONResponse({"error": "integrations_unavailable"}, status_code=503)
    integration = integrations_registry.get_integration(
        slug, viewer=_integrations_canon(request))
    if integration is None:
        return _not_found("unknown_integration")
    try:
        acting = _acting_on(request, integration)
    except org_connection_gate.Refused as e:
        return JSONResponse({"ok": False, "slug": slug, "error": str(e)},
                            status_code=403)
    result = integrations_registry.pause(integration, acting)
    return JSONResponse(
        {"ok": True, "slug": slug, "message": f"{integration.display_name}: paused"
         + integrations_registry.still_running_note(result)}
    )


@router.post("/integrations/{slug}/enable")
def api_integration_enable(slug: str, request: Request):
    if not _user_from_session(request):
        return _unauth()
    try:
        from neo.core import integrations_registry
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("integrations_registry import failed: %s", exc)
        return JSONResponse({"error": "integrations_unavailable"}, status_code=503)
    integration = integrations_registry.get_integration(
        slug, viewer=_integrations_canon(request))
    if integration is None:
        return _not_found("unknown_integration")
    try:
        acting = _acting_on(request, integration)
    except org_connection_gate.Refused as e:
        return JSONResponse({"ok": False, "slug": slug, "error": str(e)},
                            status_code=403)
    try:
        integrations_registry.enable(integration, acting)
    except ValueError as e:     # the app was deleted meanwhile
        return JSONResponse({"error": str(e)}, status_code=409)
    return JSONResponse(
        {"ok": True, "slug": slug, "message": f"{integration.display_name}: enabled"}
    )


# ---------------------------------------------------------------------------
# GET /api/files — unified Files list for the React Files surface
# ---------------------------------------------------------------------------
#
# Mirrors the server-rendered /files view (routes/files.py): both call
# ``neo_aggregator.unified_files`` and project the same rows + per-source
# error annotations. Honors the same ``?source=`` chip (all | drive |
# sharepoint | onedrive | notion). Read-only; no new data source.


@router.get("/files")
def api_files(request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()

    # Lazy import: keep the aggregator out of module-load (same posture as
    # /skills + /home) so an import hiccup can't break the rest of /api.
    from ..neo_aggregator import FILE_SOURCES, unified_files

    source_chip = (request.query_params.get("source") or "all").lower()
    if source_chip == "all" or source_chip not in FILE_SOURCES:
        wanted = set(FILE_SOURCES)
    else:
        wanted = {source_chip}

    scope = _scope(request)
    # Flag off → single tenant: all sources on the instance's connection.
    if scope is None:
        payload = unified_files(sources=tuple(wanted))
        return JSONResponse({"files": payload["rows"], "errors": payload["errors"], "source": source_chip})

    # Everyone else — the primary included — sees THEIR OWN files: SharePoint
    # and OneDrive from their own Microsoft 365, Drive from their own Google
    # (per-user everywhere). Notion is one workspace integration,
    # not a person's account, so it keeps its primary-only rule until it has a
    # per-user connection of its own.
    from ..neo_aggregator import _drive_recent_files, own_drive_token
    from neo.domain.ms_graph import client_for

    gc = client_for(scope)
    has_drive = own_drive_token(scope) is not None
    use = set()
    if gc is not None:
        use |= {"sharepoint", "onedrive"} & wanted
    if has_drive:
        use |= {"drive"} & wanted
    if _is_primary_scope(scope):
        use |= {"notion"} & wanted
    if gc is None and not has_drive and not use:
        return JSONResponse({
            "files": [],
            "errors": {"files": "Connect your Microsoft 365 or Google account to see your files here."},
            "source": source_chip,
        })
    if not use:
        return JSONResponse({"files": [], "errors": {}, "source": source_chip})
    payload = unified_files(
        sources=tuple(sorted(use)),
        graph_client_factory=(lambda: gc) if gc is not None else (lambda: None),
        drive_fetcher=lambda limit=25: _drive_recent_files(limit, viewer=scope),
    )
    return JSONResponse({"files": payload["rows"], "errors": payload["errors"], "source": source_chip})


# ---------------------------------------------------------------------------
# Per-task review data — GET/POST /api/tasks/{n}/review/{name}
# ---------------------------------------------------------------------------
#
# Small generic JSON store scoped to a task's workspace (``review/`` subdir).
# Powers interactive review surfaces served from the task's own attachments
# (e.g. a card-by-card review page): the page fetches its
# dataset and persists progress here under the same session auth + task
# scoping as every other /api endpoint. Neo reads the files straight off the
# workspace on its next turn. Names sanitize to a bare slug; payloads are
# JSON, size-capped, written atomically.

_REVIEW_MAX_BYTES = 2 * 1024 * 1024


def _review_path(task: dict, name: str):
    from pathlib import Path

    slug = re.sub(r"[^A-Za-z0-9._-]", "_", (name or "").strip()).lstrip(".")
    if not slug:
        return None
    return Path(_resolve_workspace(dict(task))) / "review" / f"{slug}.json"


@router.get("/tasks/{task_number}/review/{name}")
def api_review_get(task_number: int, name: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    path = _review_path(task, name)
    if path is None:
        return _not_found()
    try:
        with safe_files.open_read(path) as fh:
            return JSONResponse(json.loads(fh.read()))
    except FileNotFoundError:
        return _not_found()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "unreadable"}, status_code=500)


@router.post("/tasks/{task_number}/review/{name}")
async def api_review_save(task_number: int, name: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = _scoped_store(request)
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(task_number)
    if not task or not _can_access(task, request):
        return _not_found()
    raw = await request.body()
    if len(raw) > _REVIEW_MAX_BYTES:
        return JSONResponse({"error": "too_large"}, status_code=413)
    try:
        data = json.loads(raw or b"null")
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    path = _review_path(task, name)
    if path is None:
        return _not_found()
    path.parent.parent.mkdir(parents=True, exist_ok=True)
    safe_files.put(path.parent, path.name, json.dumps(data, separators=(",", ":")))
    return JSONResponse({"ok": True, "bytes": len(raw)})


# ---------------------------------------------------------------------------
# Wiring helper — invoked from neo.web.app.create_app()
# ---------------------------------------------------------------------------


def register_router(app) -> None:
    """Mount the JSON ``/api`` router on ``app``.

    Exposed as a callable (rather than the bare ``router``) so the wiring
    test harness can spy the create_app -> module edge, matching every other
    the web app router's registration shape.
    """
    app.include_router(router)
