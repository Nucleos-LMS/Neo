"""Cross-source aggregation for the Neo Object IA.

The web app's top-level surfaces (Home / Tasks / Files / Skills) all draw from
the same underlying object stores — Neo's native task table, ClickUp,
Slack threads, Calendar, meetings, Drive, SharePoint, OneDrive, Notion, and
the MCP / wrapper / intent skill catalogues. This module is the seam where
those independent sources merge into a single shape.

Design notes:
  * Source modules (neo.domain.clickup, neo.domain.ms_graph, etc.) are imported lazily so a missing flag/credential isolates to ONE
    source rather than breaking the whole page. Each aggregator function
    catches per-source errors and folds them into the result with a
    ``source_error`` annotation; the caller renders an inline notice but
    still shows every other source's rows.
  * ClickUp lookups are cached for 5 min (ticket: DO NOT CACHE > 5 min;
    stale assignments are a real cost). The cache key is the immediate
    query shape so the chip-row filter UI stays responsive without hitting
    ClickUp's rate limit on every reload.
  * Aggregator output is a plain list of dicts (no model classes). That
    lets the route hand straight to Jinja and lets tests assert shape with
    dict equality.
"""
from __future__ import annotations

import json
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable
from neo.core import app_capabilities
from .org_settings import primary_user_email as _primary_email  # noqa: E402


log = logging.getLogger("neo.web.neo_aggregator")


_MEETINGS = app_capabilities.meeting_source()

# Canonical source identifiers used in chip filters AND row dicts. Keeping
# them in one tuple lets the template iterate without hardcoding the list.
TASK_SOURCES = ("echo", "clickup", "slack", "calendar",
                *((_MEETINGS.source,) if _MEETINGS else ()))
FILE_SOURCES = ("drive", "sharepoint", "onedrive", "notion")


CLICKUP_CACHE_TTL_SECS = 300  # 5 minutes — ticket cap.


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def _safe_error(e: Exception) -> str:
    """Sanitize a per-source error before it reaches the rendered page.

    Raw ``str(e)`` for filesystem/permission failures leaks credential paths
    and the literal text "permission denied" into the UI (the j5 web-UI
    journey's anti-pattern scanner correctly flags this). Degrade missing
    creds / unreadable paths to a neutral "not connected"; collapse anything
    else to its exception type so we never surface a raw OS message or path.
    """
    if isinstance(e, (FileNotFoundError, PermissionError, OSError)):
        return "not connected"
    # A source whose module doesn't import on THIS instance (an integration
    # this deployment never set up: a fresh box's Home read
    # "Calendar — ModuleNotFoundError") is not set up, not a crash. Never
    # put an exception class name in front of a user for that.
    if isinstance(e, ImportError):
        return NOT_SET_UP
    return type(e).__name__


NOT_SET_UP = "not set up"


def _add_repo_root_to_path() -> None:
    root = str(_repo_root())
    if root not in sys.path:
        sys.path.insert(0, root)


# ---------------------------------------------------------------------------
# ClickUp 5-min cache
# ---------------------------------------------------------------------------


@dataclass
class _ClickUpCache:
    """One-slot cache keyed by the (status,assignee,window) chip triple.

    The ticket constraint is "DO NOT cache ClickUp data longer than 5
    minutes". A single shared slot is fine because the web app is single-tenant
    (the owner). When the chip selection changes, the entry under the old key
    quietly ages out on its own timer — no eviction needed.
    """

    entries: dict[tuple, tuple[float, list[dict]]] = field(default_factory=dict)

    def get(self, key: tuple) -> list[dict] | None:
        hit = self.entries.get(key)
        if not hit:
            return None
        ts, rows = hit
        if (time.monotonic() - ts) > CLICKUP_CACHE_TTL_SECS:
            self.entries.pop(key, None)
            return None
        return rows

    def put(self, key: tuple, rows: list[dict]) -> None:
        self.entries[key] = (time.monotonic(), list(rows))

    def clear(self) -> None:
        self.entries.clear()


CLICKUP_CACHE = _ClickUpCache()


# ---------------------------------------------------------------------------
# Tasks aggregator
# ---------------------------------------------------------------------------


def _clickup_module():
    _add_repo_root_to_path()
    from neo.domain import clickup as mod  # noqa: WPS433

    return mod


def _meeting_storage(store):
    """Meetings already cached locally by the meeting app's sync job."""
    # storage.readai_meetings_since takes a ms epoch; pull last 14 days.
    since_ms = int((time.time() - 14 * 86400) * 1000)
    return store.readai_meetings_since(since_ms)


def _calendar_events_next_7_days(token_path=None) -> list[dict]:
    """Pull the next 7 days of calendar events for the action-item lane.
    ``token_path`` selects whose calendar (the viewer's own per-user token, or
    None for the default/shared token).

    Production reads from triage._fetch_calendar_events_next_7_days; we
    reuse the same helper so the chip row shows the same set the daily
    triage scan sees. The helper raises on missing credentials, which we
    convert into an empty list + source_error annotation upstream.
    """
    _add_repo_root_to_path()
    from neo.domain import triage  # noqa: WPS433
    fn = getattr(triage, "_fetch_calendar_events_next_7_days", None)
    if fn is None:
        return []
    return list(fn(token_path=token_path) or [])


# The scaffold marker names its author now (``Latest message from
# Sam Member:``); rows written before that all say "the owner". Parse BOTH — the DB
# is full of the legacy literal and those turns must keep cleaning correctly.
# Mirrors neo.core.thread_context._marker_name, which keeps every name it
# stamps inside this shape.
_LATEST_MARKER_RE = re.compile(r"Latest message from [^\n:]{1,80}:")


def clean_user_text(text: str | None) -> str:
    """Strip the Slack continuation-flow prompt scaffolding from a mirrored
    user message.

    The bot prepends prior-thread context to the prompt Claude sees — e.g.
    ``Prior thread history (oldest first): ...`` and one or more
    ``Context from the prior thread (Haiku summary...)`` / ``Latest message
    from <author>:`` blocks — and (legacy) mirrored that whole prompt into the
    web thread as the owner's message. That misattributed Neo's own prior reply to
    the owner and buried the real ask at the end. The actual message is whatever
    follows the LAST ``Latest message from <author>:`` marker; return just that.
    """
    s = (text or "").strip()
    last = None
    for last in _LATEST_MARKER_RE.finditer(s):
        pass
    if last is not None:
        s = s[last.end():].strip()
    return s


def _fmt_dt(epoch_secs: int | float | None) -> str | None:
    if not epoch_secs:
        return None
    try:
        return (
            datetime.fromtimestamp(int(epoch_secs), tz=timezone.utc)
            .isoformat()
        )
    except (TypeError, ValueError, OSError):
        return None


def _echo_task_row(r: dict) -> dict:
    """Project a state.db ``tasks`` row into the unified shape.

    Neo rows ALSO carry the legacy JSON keys (``summary``,
    ``last_active_at``, ``kind``, ``thread_ts``) so external JSON
    consumers wired in the pre-Echo-Object IA keep working — see the
    PWA hygiene shape test in test_vulcan_cross_platform_pwa.py.
    """
    summary = (r.get("summary") or "").strip()
    # Strip the Slack continuation-flow scaffolding so the task title is the
    # real ask ("Continue the launch plan") not the injected prior-thread dump.
    body = summary or clean_user_text(r.get("user_message")) or "(no message)"
    if len(body) > 100:
        body = body[:97].rstrip() + "…"
    return {
        "source": "echo",
        "id": f"echo-{r.get('task_number')}",
        "title": body,
        "status": (r.get("status") or "unknown").lower(),
        "owner": "Echo",
        "freshness": _fmt_dt(r.get("last_active_at")),
        "freshness_raw": r.get("last_active_at"),
        "url": (
            f"https://slack.com/app_redirect?message_ts={r.get('slack_task_thread_ts')}"
            if r.get("slack_task_thread_ts") else ""
        ),
        "task_number": r.get("task_number"),
        "kind": r.get("task_kind"),
        # Meeting-prep tasks: identified by a meeting start time (additive —
        # task_kind stays 'dm_claude'). Lets the task list filter authoritatively
        # by type ("Meetings") and by date ("Today").
        "is_meeting": r.get("meeting_start_ms") is not None,
        "meeting_start": r.get("meeting_start_ms"),
        "meeting_end": r.get("meeting_end_ms"),
        "meeting_stage": r.get("meeting_stage"),
        # Back-compat with the older JSON shape.
        "summary": body,
        "last_active_at": r.get("last_active_at"),
        "thread_ts": r.get("thread_ts"),
    }


def _clickup_task_row(t: dict) -> dict:
    """Project a ClickUp task dict into the unified row shape."""
    status_obj = t.get("status") or {}
    assignees = t.get("assignees") or []
    owner = ""
    if assignees:
        a0 = assignees[0]
        owner = a0.get("username") or a0.get("email") or ""
    updated_ms = t.get("date_updated") or t.get("date_created")
    updated_secs = None
    try:
        updated_secs = int(updated_ms) // 1000 if updated_ms else None
    except (TypeError, ValueError):
        updated_secs = None
    return {
        "source": "clickup",
        "id": f"clickup-{t.get('id')}",
        "title": t.get("name") or "(untitled ClickUp task)",
        "status": (status_obj.get("status") or "unknown").lower(),
        "owner": owner,
        "freshness": _fmt_dt(updated_secs),
        "freshness_raw": updated_secs,
        "url": t.get("url") or "",
        "clickup_id": t.get("id"),
    }


def _slack_task_row(r: dict) -> dict:
    """Slack thread → task row.

    Title is the persisted topic summary when present, otherwise a stable
    "thread <ts>" stub. Owner is left blank — Slack threads don't have an
    assignee concept in our schema; the chip row distinguishes them via
    source=slack.
    """
    title = (r.get("last_topic_summary") or "").strip()
    if not title:
        title = f"Slack thread {r.get('thread_ts', '?')}"
    if len(title) > 100:
        title = title[:97].rstrip() + "…"
    channel = r.get("channel_id") or ""
    thread_ts = r.get("thread_ts") or ""
    return {
        "source": "slack",
        "id": f"slack-{thread_ts}",
        "title": title,
        "status": "open",
        "owner": "",
        "freshness": _fmt_dt(r.get("last_seen_at")),
        "freshness_raw": r.get("last_seen_at"),
        "url": (
            f"https://slack.com/app_redirect?channel={channel}&message_ts={thread_ts}"
            if channel and thread_ts else ""
        ),
        "thread_ts": thread_ts,
    }


def _calendar_task_row(ev: dict) -> dict:
    """Calendar event → action-item-style task row."""
    # M365/Graph names the title `subject`; Google uses `summary`.
    title = ev.get("subject") or ev.get("summary") or ev.get("title") or "(untitled event)"
    start = ev.get("start") or {}
    when = start.get("dateTime") or start.get("date") or ""
    # Parse to epoch where possible so freshness sorts alongside the
    # other lanes; fall back to raw string otherwise.
    when_epoch: int | None = None
    if when:
        try:
            when_epoch = int(
                datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp()
            )
        except (TypeError, ValueError):
            when_epoch = None
    return {
        "source": "calendar",
        "id": f"cal-{ev.get('id', '?')}",
        "title": title,
        "status": "scheduled",
        "owner": (ev.get("organizer") or {}).get("email") or "",
        "freshness": when or None,
        "freshness_raw": when_epoch,
        "url": ev.get("htmlLink") or "",
    }


def _meeting_action_rows(meeting: dict, source: str) -> list[dict]:
    """One row per action_item in a cached meeting."""
    import json

    raw = meeting.get("action_items_json")
    if not raw:
        return []
    try:
        items = json.loads(raw) if isinstance(raw, str) else (raw or [])
    except (TypeError, ValueError):
        return []
    if not isinstance(items, list):
        return []
    rows: list[dict] = []
    end_ts = meeting.get("end_time_ms")
    end_secs = int(end_ts) // 1000 if end_ts else None
    for idx, item in enumerate(items):
        if isinstance(item, dict):
            txt = item.get("text") or item.get("action") or str(item)
        else:
            txt = str(item)
        if not txt:
            continue
        rows.append({
            "source": source,
            "id": f"{source}-{meeting.get('id')}-{idx}",
            "title": txt[:200],
            "status": "open",
            "owner": "",
            "freshness": _fmt_dt(end_secs),
            "freshness_raw": end_secs,
            "url": meeting.get("report_url") or "",
            "meeting_title": meeting.get("title"),
        })
    return rows


def _fetch_clickup_rows(
    *,
    statuses: list[str] | None = None,
    assignees: list[str] | None = None,
    updated_after: str | None = None,
    include_closed: bool = False,
    max_pages: int | None = None,
    order_by: str | None = None,
    cache: _ClickUpCache | None = None,
    fetcher: Callable[..., Iterable[dict]] | None = None,
) -> list[dict]:
    """Cached ClickUp paginate.

    Tests inject ``fetcher`` so they don't have to monkeypatch the
    neo.domain.clickup module. Production lets fetcher default to
    neo.domain.clickup.list_tasks.

    ``max_pages`` + ``order_by`` support the Home fast-path: the workspace
    holds thousands of open tasks, and paginating them ALL (18+ sequential
    HTTP round-trips) is what blew Home past its 12s timeout. When the caller
    only needs the freshest N rows (Home caps ClickUp at 12), it passes
    ``order_by="updated"`` + ``max_pages=1`` so ClickUp returns the 100
    most-recently-updated tasks server-side in a single request. Full views
    (Tasks page) still paginate everything by leaving these ``None``.
    """
    key = (
        tuple(statuses or ()),
        tuple(assignees or ()),
        updated_after,
        bool(include_closed),
        max_pages,
        order_by,
    )
    cache = cache or CLICKUP_CACHE
    cached = cache.get(key)
    if cached is not None:
        return cached
    if fetcher is None:
        mod = _clickup_module()
        fetcher = mod.list_tasks
    kwargs: dict[str, Any] = {
        "statuses": statuses,
        "assignees": assignees,
        "updated_after": updated_after,
        "include_closed": include_closed,
    }
    # order_by rides through list_tasks' extra_params passthrough; max_pages
    # is a first-class arg. Only pass them when set so the test fetchers
    # (which take a fixed kwarg signature) keep working unchanged.
    if max_pages is not None:
        kwargs["max_pages"] = max_pages
        # Fast-path callers cap pages ON PURPOSE (freshest page only), so stop
        # cleanly at the cap rather than raising the runaway-query guard.
        kwargs["raise_on_cap"] = False
    if order_by is not None:
        kwargs["extra_params"] = {"order_by": order_by}
    try:
        raw = list(fetcher(**kwargs) or [])
    except TypeError:
        # Test-injected fetchers may not accept max_pages/extra_params; retry
        # with just the core filter kwargs so the fast-path degrades cleanly.
        raw = list(fetcher(
            statuses=statuses,
            assignees=assignees,
            updated_after=updated_after,
            include_closed=include_closed,
        ) or [])
    cache.put(key, raw)
    return raw


def unified_tasks(
    *,
    store,
    sources: Iterable[str] | None = None,
    limit_per_source: int = 25,
    clickup_fetcher: Callable[..., Iterable[dict]] | None = None,
    calendar_fetcher: Callable[[], Iterable[dict]] | None = None,
    clickup_cache: _ClickUpCache | None = None,
    clickup_max_pages: int | None = None,
    clickup_order_by: str | None = None,
    gather_timeout: float | None = None,
    viewer_email: str | None = None,
) -> dict:
    """Aggregate Tasks rows across every source.

    Returns ``{"rows": [...], "errors": {source: msg, ...}}``. Per-source
    errors are surfaced inline; a failing source doesn't drop the page.

    The four live/remote sources (Neo/Slack are local SQLite; ClickUp and
    Calendar hit the network) are gathered in parallel threads so the page's
    wall-clock is the SLOWEST source, not their sum. ``clickup_max_pages`` /
    ``clickup_order_by`` let a latency-sensitive caller (Home) ask ClickUp
    for only the freshest page instead of paginating the whole workspace.

    ``gather_timeout`` (seconds) is a per-source wall-clock budget. ClickUp's
    task endpoint intermittently takes ~5s even for a single ordered page, so
    Home passes a budget: any source that overruns is dropped with a soft
    "slow" annotation instead of dragging the whole page past its own timeout.
    The overrunning worker keeps running in the pool's daemon thread and is
    simply not awaited — its result (and the cache write it performs) is just
    ignored for this render, warming the cache for the next load.
    """
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FTimeout

    wanted = set(sources or TASK_SOURCES)
    rows: list[dict] = []
    errors: dict[str, str] = {}

    # Each gatherer returns (rows, errors) so a per-source failure folds into
    # the annotation map without dropping the page.
    def _gather_echo() -> tuple[list[dict], dict[str, str]]:
        try:
            return [_echo_task_row(r) for r in store.list_recent_tasks(limit=limit_per_source)], {}
        except Exception as e:  # pragma: no cover - defensive
            return [], {"echo": _safe_error(e)}

    def _gather_clickup() -> tuple[list[dict], dict[str, str]]:
        try:
            if viewer_email:
                # Read with the org's shared sign-in and kept for everybody:
                # only for somebody who may act through it, asked every time.
                from neo.core.connections import shared_session_denial
                if shared_session_denial(viewer_email, "clickup"):
                    return [], {}
            raw = _fetch_clickup_rows(
                cache=clickup_cache,
                fetcher=clickup_fetcher,
                max_pages=clickup_max_pages,
                order_by=clickup_order_by,
            )
            return [_clickup_task_row(t) for t in raw[:limit_per_source]], {}
        except Exception as e:
            mod = None
            try:
                mod = _clickup_module()
            except Exception:
                pass
            disabled_exc = getattr(mod, "ClickUpDisabled", None) if mod else None
            if disabled_exc is not None and isinstance(e, disabled_exc):
                # ClickUp isn't configured for this viewer/instance: that is
                # an integration they don't use, not a failing source. A
                # fresh instance's Home showed "ClickUp — not connected" to
                # people who have never heard of it. The
                # integrations page is where connecting it is offered.
                return [], {}
            return [], {"clickup": _safe_error(e)}

    def _gather_slack() -> tuple[list[dict], dict[str, str]]:
        try:
            return [_slack_task_row(r) for r in store.list_thread_tasks(limit=limit_per_source)], {}
        except Exception as e:  # pragma: no cover - defensive
            return [], {"slack": _safe_error(e)}

    def _gather_calendar() -> tuple[list[dict], dict[str, str]]:
        # PER-USER calendar, leak-proof. The primary (the owner) uses the flat/default
        # token (his own). Any other viewer gets calendar ONLY from a connection
        # that is verifiably THEIR OWN — resolve_connection must return source
        # 'own' AND owner == the viewer's own canonical id. This rejects both the
        # None-fallback-to-primary case (owner is None → no match) and 'borrowed'
        # (owner is the donor, not the viewer → no match; borrow-with-approval is
        # future work), so a viewer can never see someone else's calendar.
        cal_token_path = None
        if viewer_email:
            import os as _os
            _primary = _primary_email()
            if (viewer_email or "").strip().lower() != _primary:
                try:
                    from .user_tokens import resolve_connection_for
                    from neo.core import connections as _conn
                    cal_token_path = _conn.own_token_path(viewer_email, "ms_graph")
                    r = None if cal_token_path else resolve_connection_for(viewer_email, "ms_graph")
                    if cal_token_path is not None:
                        pass                                 # verifiably their own
                    elif (
                        r is not None and r.source == "borrowed" and r.owner and r.token_path
                        and store is not None
                        and store.connection_granted(viewer_email, r.owner, "ms_graph")
                        and _conn.shared_use_approved(viewer_email, "ms_graph")
                    ):
                        cal_token_path = r.token_path        # APPROVED borrow of a teammate's
                    else:
                        return [], {}                        # none/ungranted-borrow/fallback → no calendar
                except Exception:  # noqa: BLE001 — fail closed to no calendar
                    return [], {}
        try:
            events = (
                list(calendar_fetcher())
                if calendar_fetcher
                else _calendar_events_next_7_days(token_path=cal_token_path)
            )
            return [_calendar_task_row(ev) for ev in events[:limit_per_source]], {}
        except Exception as e:
            return [], {"calendar": _safe_error(e)}

    def _gather_meetings() -> tuple[list[dict], dict[str, str]]:
        try:
            out: list[dict] = []
            for m in _meeting_storage(store):
                out.extend(_meeting_action_rows(m, _MEETINGS.source))
            return out, {}
        except Exception as e:
            return [], {_MEETINGS.source: _safe_error(e)}

    gatherers = {
        "echo": _gather_echo,
        "clickup": _gather_clickup,
        "slack": _gather_slack,
        "calendar": _gather_calendar,
    }
    if _MEETINGS:
        gatherers[_MEETINGS.source] = _gather_meetings
    active = {name: fn for name, fn in gatherers.items() if name in wanted}
    if active:
        # Don't use the pool as a context manager: its __exit__ blocks on
        # shutdown(wait=True), which would re-join any source we deliberately
        # abandoned on timeout. Submit, await each with the shared budget, then
        # shut down without waiting so a slow source can't extend wall-clock.
        pool = ThreadPoolExecutor(max_workers=len(active))
        try:
            futures = {name: pool.submit(fn) for name, fn in active.items()}
            deadline = None if gather_timeout is None else time.monotonic() + gather_timeout
            for name, fut in futures.items():
                remaining = None
                if deadline is not None:
                    remaining = max(0.0, deadline - time.monotonic())
                try:
                    src_rows, src_errs = fut.result(timeout=remaining)
                    rows.extend(src_rows)
                    errors.update(src_errs)
                except _FTimeout:
                    errors[name] = "slow"
        finally:
            pool.shutdown(wait=False)

    rows.sort(
        key=lambda r: r.get("freshness_raw") or 0,
        reverse=True,
    )
    return {"rows": rows, "errors": errors}


# ---------------------------------------------------------------------------
# Files aggregator
# ---------------------------------------------------------------------------


def _ms_graph_client():
    _add_repo_root_to_path()
    from neo.domain.ms_graph import GraphClient  # noqa: WPS433

    return GraphClient()


_DRIVE_READ_SCOPES = (
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/drive.metadata.readonly",
)


def own_drive_token(viewer: str | None):
    """The viewer's OWN Google token that can list Drive, else None.

    ``google_personal`` is the per-user row anyone connects; ``google_primary``
    is the primary's legacy token and resolves as "own" for them alone."""
    _add_repo_root_to_path()
    from neo.core import connections
    for slug in ("google_personal", "google_primary"):
        tp = connections.own_token_path(viewer, slug, action="files_list")
        if tp is None:
            continue
        try:
            blob = json.loads(tp.read_text())
        except Exception:  # noqa: BLE001
            continue
        scopes = blob.get("scope") or blob.get("scopes") or ""
        scopes = scopes.split() if isinstance(scopes, str) else list(scopes)
        if any(sc in _DRIVE_READ_SCOPES for sc in scopes):
            return tp
    return None


def _drive_recent_files(limit: int = 25, *, viewer: str | None = None) -> list[dict]:
    """Recent files in the VIEWER's own Google Drive.

    Their own connection or nothing — no viewer (the unscoped path) is
    nothing, because the only token that would answer is the primary's.
    (The triage helper this used to call no longer exists, so previously,
    the Drive lane was empty for everyone.) Never raises."""
    try:
        tp = own_drive_token(viewer)
        if tp is None:
            return []
        blob = json.loads(tp.read_text())
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        scopes = blob.get("scope") or blob.get("scopes") or ""
        creds = Credentials(
            token=blob.get("access_token") or blob.get("token"),
            refresh_token=blob.get("refresh_token"),
            token_uri=blob.get("token_uri") or "https://oauth2.googleapis.com/token",
            # Refresh with the client that ISSUED the token (it is in the file).
            client_id=blob.get("client_id"),
            client_secret=blob.get("client_secret"),
            scopes=scopes.split() if isinstance(scopes, str) else list(scopes),
        )
        drive = build("drive", "v3", credentials=creds, cache_discovery=False)
        resp = drive.files().list(
            pageSize=max(1, min(int(limit), 100)),
            orderBy="modifiedTime desc",
            q="trashed = false and mimeType != 'application/vnd.google-apps.folder'",
            fields="files(id,name,webViewLink,modifiedTime)",
        ).execute()
        return list(resp.get("files") or [])
    except Exception:  # noqa: BLE001 — Files aggregation never raises
        logging.getLogger(__name__).info("files: drive lane skipped", exc_info=True)
        return []


def _file_row(*, source: str, name: str, url: str,
              modified: Any = None, folder: str = "") -> dict:
    modified_ts = None
    if isinstance(modified, (int, float)):
        modified_ts = int(modified)
    elif isinstance(modified, str) and modified:
        try:
            modified_ts = int(
                datetime.fromisoformat(modified.replace("Z", "+00:00")).timestamp()
            )
        except (TypeError, ValueError):
            modified_ts = None
    return {
        "source": source,
        "name": name or "(unnamed)",
        "url": url or "",
        "folder": folder or "",
        "modified": _fmt_dt(modified_ts) if modified_ts else (modified or ""),
        "modified_raw": modified_ts or 0,
    }


def unified_files(
    *,
    sources: Iterable[str] | None = None,
    limit_per_source: int = 25,
    graph_client_factory: Callable[[], Any] | None = None,
    drive_fetcher: Callable[..., Iterable[dict]] | None = None,
    notion_fetcher: Callable[..., Iterable[dict]] | None = None,
) -> dict:
    """Aggregate Files rows across Drive/SharePoint/OneDrive/Notion.

    Each source is independently caught — a missing token / flag in one
    source only blanks its lane.
    """
    wanted = set(sources or FILE_SOURCES)
    rows: list[dict] = []
    errors: dict[str, str] = {}

    if "drive" in wanted:
        try:
            fetcher = drive_fetcher or _drive_recent_files
            for f in list(fetcher(limit=limit_per_source))[:limit_per_source]:
                rows.append(_file_row(
                    source="drive",
                    name=f.get("name") or f.get("title") or "",
                    url=f.get("webViewLink") or f.get("url") or "",
                    modified=f.get("modifiedTime") or f.get("modified_at"),
                    folder=(f.get("parents") or [{}])[0].get("name", "") if isinstance(f.get("parents"), list) else "",
                ))
        except Exception as e:
            errors["drive"] = _safe_error(e)

    if "sharepoint" in wanted or "onedrive" in wanted:
        try:
            gc = (graph_client_factory or _ms_graph_client)()
        except Exception as e:
            errors.setdefault("sharepoint", _safe_error(e))
            errors.setdefault("onedrive", _safe_error(e))
            gc = None

        if gc is not None and "sharepoint" in wanted:
            try:
                sites = gc.list_sites() or []
                for site in sites[:5]:  # cap site fan-out
                    site_id = site.get("id")
                    site_name = site.get("displayName") or ""
                    if not site_id:
                        continue
                    drive = gc.get_drive_root(site_id) or {}
                    drive_id = drive.get("id")
                    if not drive_id:
                        continue
                    for item in (gc.list_folder(drive_id) or [])[:limit_per_source]:
                        rows.append(_file_row(
                            source="sharepoint",
                            name=item.get("name") or "",
                            url=item.get("webUrl") or "",
                            modified=item.get("lastModifiedDateTime"),
                            folder=site_name,
                        ))
            except Exception as e:
                errors["sharepoint"] = _safe_error(e)

        if gc is not None and "onedrive" in wanted:
            try:
                # OneDrive lives under the user's own drive — exposed by
                # GraphClient via the /me/drive endpoint. We don't have a
                # dedicated helper yet, so fall through to the generic
                # _graph_call path.
                me_drive = getattr(gc, "_graph_call", lambda *a, **k: {})(
                    "GET", "/me/drive/root/children?$top=" + str(limit_per_source)
                ) or {}
                for item in (me_drive.get("value") or [])[:limit_per_source]:
                    rows.append(_file_row(
                        source="onedrive",
                        name=item.get("name") or "",
                        url=item.get("webUrl") or "",
                        modified=item.get("lastModifiedDateTime"),
                        folder="OneDrive",
                    ))
            except Exception as e:
                errors["onedrive"] = _safe_error(e)

    if "notion" in wanted:
        try:
            if notion_fetcher is None:
                _add_repo_root_to_path()
                from neo.domain import notion as notion_mod  # noqa: WPS433
                lister = getattr(notion_mod, "list_recent_pages", None)
                if lister is None:
                    raise RuntimeError("neo.domain.notion.list_recent_pages missing")
                pages = list(lister(limit=limit_per_source) or [])
            else:
                pages = list(notion_fetcher(limit=limit_per_source) or [])
            for p in pages[:limit_per_source]:
                rows.append(_file_row(
                    source="notion",
                    name=p.get("title") or p.get("name") or "(untitled page)",
                    url=p.get("url") or "",
                    modified=p.get("last_edited_time") or p.get("modified"),
                    folder="Notion",
                ))
        except Exception as e:
            errors["notion"] = _safe_error(e)

    rows.sort(key=lambda r: r.get("modified_raw") or 0, reverse=True)
    return {"rows": rows, "errors": errors}


# ---------------------------------------------------------------------------
# Skills catalogue
# ---------------------------------------------------------------------------


# Known MCP connectors exposed to spawned-Claude subprocesses. Pulled from
# the claude.ai connector inventory referenced in shared_prompts.py +
# CLAUDE.md. We name connectors and their headline tool surface rather
# than enumerating every individual tool — the toggle is per-connector,
# matching how the owner talks about them ("disable Slack auto-draft").
MCP_CONNECTORS: tuple[tuple[str, str, str, str], ...] = (
    # (skill_name, display_name, category, required_scope)
    ("mcp.gmail", "Gmail (personal)", "email", "gmail.readonly + gmail.compose"),
    ("mcp.superhuman", "Superhuman (work email)", "email", "ms_graph + superhuman"),
    ("mcp.google_calendar", "Google Calendar", "calendar", "calendar.events"),
    ("mcp.google_drive", "Google Drive", "files", "drive.readonly + drive.file"),
    ("mcp.microsoft_365", "Microsoft 365 (SharePoint/Outlook)", "files+email", "Files.ReadWrite.All + Mail.ReadWrite"),
    ("mcp.slack", "Slack", "messaging", "slack:bot"),
    ("mcp.clickup", "ClickUp", "tasks", "clickup:pk"),
    ("mcp.notion", "Notion", "files", "notion:workspace"),
    ("mcp.hubspot", "HubSpot", "crm", "hubspot:api"),
    ("mcp.quickbooks", "QuickBooks", "finance", "quickbooks:read"),
    ("mcp.figma", "Figma", "design", "figma:read"),
    ("mcp.webflow", "Webflow", "web", "webflow:api"),
)

# Neo's owned python wrappers that ride alongside the MCP path (called by
# the bot directly when MCPs aren't available, e.g. in the spawned
# subprocess where MCPs require ToolSearch).
OWNED_WRAPPERS: tuple[tuple[str, str, str, str], ...] = (
    ("wrapper.clickup", "ClickUp wrapper", "tasks", "clickup_enabled.flag"),
    ("wrapper.ms_graph", "Microsoft Graph wrapper", "files+email", "ms_graph_enabled.flag"),
    ("wrapper.notion", "Notion wrapper", "files", "notion_enabled.flag"),
    ("wrapper.github_app", "GitHub broker", "code", "github_enabled.flag"),
)

# Neo intent tools surfaced to Claude as named tool intents.
INTENT_TOOLS: tuple[tuple[str, str, str, str], ...] = (
    ("intent.share_thread", "Share thread / forward DM", "messaging", "slack:bot"),
    ("intent.draft_email", "Draft email", "email", "gmail.compose + superhuman"),
    ("intent.send_email", "Send email", "email", "gmail.compose + superhuman"),
    ("intent.create_calendar_event", "Create calendar event", "calendar", "calendar.events"),
)


def _with_app_rows(rows: tuple, prefix: str) -> list[tuple[str, str, str, str]]:
    """``rows`` plus the ones shipped apps bring, each where its app asks."""
    out = list(rows)
    for r in app_capabilities.skill_rows():
        if not r.name.startswith(prefix) or any(row[0] == r.name for row in out):
            continue
        at = next((i + 1 for i, row in enumerate(out) if row[0] == r.after), len(out))
        out.insert(at, (r.name, r.display, r.category, r.scope))
    return out


def list_skills(*, store, user_email: str) -> list[dict]:
    """Return the unified skill catalogue with toggle + last-used state."""
    disabled = store.list_disabled_skills(user_email)
    last_used = store.get_skill_last_used()

    rows: list[dict] = []
    for name, display, category, scope in _with_app_rows(MCP_CONNECTORS, "mcp."):
        rows.append({
            "name": name,
            "display": display,
            "owner": "claude.ai MCP connector",
            "source": "mcp",
            "category": category,
            "scope": scope,
            "enabled": name not in disabled,
            "last_used_at": last_used.get(name),
            "last_used": _fmt_dt(last_used.get(name)),
        })
    for name, display, category, scope in _with_app_rows(OWNED_WRAPPERS, "wrapper."):
        rows.append({
            "name": name,
            "display": display,
            "owner": "Neo wrapper",
            "source": "wrapper",
            "category": category,
            "scope": scope,
            "enabled": name not in disabled,
            "last_used_at": last_used.get(name),
            "last_used": _fmt_dt(last_used.get(name)),
        })
    for name, display, category, scope in INTENT_TOOLS:
        rows.append({
            "name": name,
            "display": display,
            "owner": "Neo intent",
            "source": "intent",
            "category": category,
            "scope": scope,
            "enabled": name not in disabled,
            "last_used_at": last_used.get(name),
            "last_used": _fmt_dt(last_used.get(name)),
        })
    return rows


def known_skill_names() -> set[str]:
    """Every skill the catalogue knows. Used by the toggle endpoint to
    reject bogus skill names before writing to state.db."""
    out: set[str] = set()
    for name, *_ in _with_app_rows(MCP_CONNECTORS, "mcp."):
        out.add(name)
    for name, *_ in _with_app_rows(OWNED_WRAPPERS, "wrapper."):
        out.add(name)
    for name, *_ in INTENT_TOOLS:
        out.add(name)
    return out


# ---------------------------------------------------------------------------
# Home summary
# ---------------------------------------------------------------------------


_HOME_CACHE: dict = {}          # viewer key -> (monotonic_at, summary)
_HOME_INFLIGHT: dict = {}       # viewer key -> threading.Event + result box
_HOME_CACHE_LOCK = __import__("threading").Lock()
HOME_CACHE_TTL = 30.0


def home_summary_cached(*, store, user_email: str, ttl: float | None = None) -> dict:
    """``home_summary`` with a short per-VIEWER cache and single-flight.

    The key is the viewer's email (home_summary reads only that viewer's data),
    so one user's home is never served to another. Concurrent calls for the same
    viewer share one build; a failed build is not cached and re-raises to every
    waiter's own retry."""
    import threading as _th
    key = (user_email or "").strip().lower()
    ttl = HOME_CACHE_TTL if ttl is None else ttl
    while True:
        with _HOME_CACHE_LOCK:
            hit = _HOME_CACHE.get(key)
            if hit and time.monotonic() - hit[0] < ttl:
                return hit[1]
            flight = _HOME_INFLIGHT.get(key)
            if flight is None:
                flight = _HOME_INFLIGHT[key] = {"ev": _th.Event(), "val": None}
                leader = True
            else:
                leader = False
        if not leader:
            flight["ev"].wait(timeout=15)
            if flight["val"] is not None:
                return flight["val"]
            continue  # leader failed/timed out: loop, maybe become leader
        try:
            val = home_summary(store=store, user_email=user_email)
            with _HOME_CACHE_LOCK:
                _HOME_CACHE[key] = (time.monotonic(), val)
                if len(_HOME_CACHE) > 512:
                    for k in sorted(_HOME_CACHE, key=lambda k: _HOME_CACHE[k][0])[:256]:
                        _HOME_CACHE.pop(k, None)
            flight["val"] = val
            return val
        finally:
            with _HOME_CACHE_LOCK:
                _HOME_INFLIGHT.pop(key, None)
            flight["ev"].set()


def pending_drafts_count(store, user_email: str) -> int:
    """Home's "N drafts to review": cards in the viewer's OWN tasks that still
    want their tap, by the SAME rule the thread's pending list uses
    (routes.api._card_is_pending on the newest row per draft id).

    The old query counted every distinct ``kind='draft'`` id touched in 14
    days that no row marked sent. But most draft-kind rows are not drafts at
    all: progress bars, browser-run viewers, pane cards and already-shipped
    selfmod cards ride the same kind, and a dismissed card was never "sent".
    Home showed 1,277 (user sweep) when a handful needed a tap.
    Legacy NULL-owner rows still belong to the primary user. Only drafts
    whose newest row is within 14 days count — a months-old abandoned draft is
    not on anyone's review list.
    """
    from neo.web.routes.api import _card_is_pending  # lazy: routes import us

    owner = (user_email or "").strip().lower()
    is_primary = 1 if owner and owner == _primary_email() else 0
    base = store._base if hasattr(store, "_base") else store
    with base._conn() as c:
        rows = c.execute(
            "SELECT m.id, m.draft_id, m.draft_meta_json, m.confirmed "
            "FROM vulcan_thread_messages m "
            "JOIN tasks t ON t.task_number = m.task_number "
            "WHERE m.kind = 'draft' AND COALESCE(m.draft_id, '') != '' "
            "AND m.created_at >= strftime('%s', 'now', '-14 days') "
            "AND (LOWER(COALESCE(t.owner_email, '')) = ? "
            "     OR (t.owner_email IS NULL AND ? = 1)) "
            "ORDER BY m.id",
            (owner, is_primary),
        ).fetchall()
    newest: dict = {}
    retired: set = set()
    ever_sent: set = set()
    for row in rows:
        _id, draft_id, meta_raw, confirmed = row[0], row[1], row[2], row[3]
        try:
            meta = json.loads(meta_raw or "{}")
        except (TypeError, ValueError):
            meta = {}
        if not isinstance(meta, dict):
            meta = {}
        newest[draft_id] = (meta, confirmed)
        if meta.get("sent"):
            ever_sent.add(draft_id)
        for sid in meta.get("supersedes") or []:
            retired.add(str(sid))
    n = 0
    for draft_id, (meta, confirmed) in newest.items():
        if draft_id in retired or draft_id in ever_sent:
            continue
        if _card_is_pending("draft", meta, confirmed or 0):
            n += 1
    return n


def home_summary(*, store, user_email: str) -> dict:
    """Build the at-a-glance feed for ``/``.

    Counts are derived from the same aggregators the sub-views render
    against, so the criterion "home counts match underlying views" holds
    by construction. We re-call into unified_tasks (with a small cap) to
    avoid duplicating the source-fan-out logic.
    """
    # Home caps ClickUp at 12 rows and only uses them for the recency sort —
    # none of the home COUNTS derive from ClickUp (tasks_in_flight /
    # new_since_triage read Neo task statuses; drafts read state.db). So we
    # ask ClickUp for just the freshest page (order_by=updated, max_pages=1)
    # instead of paginating a large workspace, which is what made
    # this exceed the route's 12s timeout. unified_tasks also fans the sources
    # out in parallel so the wall-clock is the single slowest source.
    tasks_payload = unified_tasks(
        store=store,
        limit_per_source=12,
        clickup_max_pages=1,
        clickup_order_by="updated",
        gather_timeout=4.0,
        viewer_email=(user_email or None),
    )
    rows = tasks_payload["rows"]
    today_secs = int((time.time() // 86400) * 86400)

    def _is_real_meeting_today(r: dict) -> bool:
        # Real meetings come from the CALENDAR source. The meeting app's
        # rows are action items ("X will do Y"), not meetings — don't count those here.
        title = (r.get("title") or "").strip()
        return (
            r.get("source") == "calendar"
            and today_secs <= (r.get("freshness_raw") or 0) < today_secs + 86400
            and title not in ("", "(untitled event)")
        )

    meetings_today = [r for r in rows if _is_real_meeting_today(r)]
    meetings_today.sort(key=lambda r: r.get("freshness_raw") or 0)
    in_flight = [r for r in rows if r.get("status") in {"pending", "running"}]
    new_since_triage = [r for r in rows if r.get("status") == "new"]
    # Real count of draft cards awaiting review (not a title keyword guess).
    try:
        drafts_count = pending_drafts_count(store, user_email)
    except Exception:  # noqa: BLE001
        drafts_count = 0
    # Recent activity = real Neo task threads (the conversational work), not
    # calendar holds or raw meeting action-item rows.
    recent = [r for r in rows if r.get("source") == "echo"][:6]

    # Triage inbox — persisted, prioritized items written by the hourly triage
    # run (state.db `triage_items`). Owner-scoped by user_email, defaulting to
    # the primary user (single-tenant) so items owned by the owner surface on the
    # flag-OFF path too. Fail-open: any error yields an empty inbox rather than
    # breaking Home. Reads go through the base store (methods take owner_email
    # directly, so no ScopedStore wrapper is needed).
    triage = {"counts": {"high": 0, "medium": 0, "low": 0}, "items": []}
    try:
        import os as _os
        base = store._base if hasattr(store, "_base") else store
        owner = (user_email or "").strip().lower() or _primary_email()
        base.sweep_expired_triage_items(int(time.time()))
        triage = {
            "counts": base.triage_priority_counts(owner),
            "items": base.list_triage_items(owner),
        }
    except Exception:  # noqa: BLE001
        pass

    return {
        "tasks_in_flight": len(in_flight),
        "drafts_pending": drafts_count,
        "meetings_today": len(meetings_today),
        "new_since_triage": len(new_since_triage),
        "recent": recent,
        "meetings": meetings_today[:6],
        "triage": triage,
        "task_errors": tasks_payload["errors"],
    }
