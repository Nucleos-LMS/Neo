"""`improve_myself` tool — Neo files a change to its OWN code/config/infra.

The live Neo runs sandboxed as its service user and (by design) can't edit
root-owned code, fix permissions, restart services, etc. This tool lets it
*file* such a change when it hits a wall. It does NOT execute anything — it
records a request that a separate root-privileged executor (P2) drafts as a
diff for the super admin to review. Per the super admin: EVERY change is approved by
The super admin before it's applied; the surface is full superuser; sensitive touches
(.env / credentials / systemd / security gates) are not hard-blocked but are
flagged clearly in the diff so the super admin knows what he's greenlighting.

This module is P1: the tool registration + request filing + the super admin
notification. The root executor that drafts + applies diffs is P2.
"""
from __future__ import annotations


def _neo_oc():
    """org_config (deployment identity: owner, mailbox, domains, public URL)."""
    from neo.core import org_config
    return org_config

import logging
import os
import time
import uuid
from typing import Any

log = logging.getLogger("neo.core.self_improve")


def _owner_ids() -> list[str]:
    """Configured data-owner Slack ids, primary first (env, else org setting)."""
    from neo.domain import org_people
    first = org_people.slack_primary_user_id()
    rest = sorted(org_people.slack_owner_user_ids() - {first})
    return ([first] if first else []) + rest


def file_change_request(
    store, *, requester_id: str, channel_id: str, thread_ts: str,
    summary: str, details: str,
) -> str:
    """Persist a change request and return its id."""
    return _file(store, requester_id=requester_id, channel_id=channel_id,
                 thread_ts=thread_ts, summary=summary, details=details)[0]


def _file(store, *, requester_id: str, channel_id: str, thread_ts: str,
          summary: str, details: str, by_turn: bool = False) -> tuple[str, bool]:
    """(its id, whether the super admins may get a notice about it)"""
    request_id = "chg_" + uuid.uuid4().hex[:16]
    notice = store.create_change_request(
        request_id=request_id, requester_id=requester_id,
        channel_id=channel_id, thread_ts=thread_ts,
        summary=summary, details=details, now=int(time.time()),
        turn_limit=TURN_NOTICES_AN_HOUR if by_turn else None,
    )
    return request_id, notice


def _notify_owner(client, *, request_id: str, requester_id: str,
                  summary: str, details: str) -> None:
    """The text is a turn's, so only the requester gets it in a message; every
    other owner gets fixed words and reads it in the request."""
    for oid in _owner_ids():
        said = (f"*{summary}*\n{(details or '')[:600]}" if oid == requester_id
                else TURN_NOTICE)
        note = (
            f":wrench: *Self-improvement request* `{request_id}` from "
            f"<@{requester_id}>:\n{said}\n\n"
            f"_Echo will draft a diff for your review — nothing is applied until "
            f"you approve._"
        )
        try:
            client.chat_postMessage(channel=oid, text=note)
        except Exception:
            log.exception("self_improve: notify owner %s failed", oid)


def _slack_uid_to_email(uid: str) -> str | None:
    if not uid:
        return None
    try:
        from neo.channels.slack import slack_api  # noqa: WPS433
        return slack_api.user_email(uid)
    except Exception:  # noqa: BLE001 — fall back to the raw id
        log.warning("self_improve: could not resolve %s to an email", uid)
        return None


def _improve_myself_handler(
    summary: str = "", details: str = "",
    event: dict | None = None, client: Any = None, store: Any = None, **_kw: Any,
) -> str:
    """Tool entry point: file the request + notify the super admin. Executes nothing."""
    event = event or {}
    slack_uid = event.get("user") or ""
    # Store the requester's EMAIL, like every other surface does — a raw Slack
    # id rendered as "<user id>" on the Build page and never matched the
    # requester's own login, so they could not see or manage their request.
    # The Slack id is kept for the <@mention> in the notify.
    requester_id = _slack_uid_to_email(slack_uid) or slack_uid
    channel_id = event.get("channel") or ""
    thread_ts = event.get("thread_ts") or event.get("ts") or ""
    if not summary:
        return "Couldn't file the improvement request — no summary provided."
    if store is None:
        log.warning("self_improve: no store provided; cannot file request")
        return "Couldn't file the improvement request right now."
    rid, notice = _file(
        store, requester_id=requester_id, channel_id=channel_id,
        thread_ts=thread_ts, summary=summary, details=details, by_turn=True,
    )
    if client is not None and notice:
        _notify_owner(
            client, request_id=rid, requester_id=slack_uid or requester_id,
            summary=summary, details=details,
        )
    log.info("self_improve: filed %s by %s: %s", rid, requester_id, summary[:80])
    return (
        f"Filed a self-improvement request ({rid}). A super admin will review the "
        f"proposed change before anything is applied."
        + ("" if notice else f" {NO_NOTICE}")
    )


def super_admin_emails(store) -> list[str]:
    """Everyone who may approve a change to Neo — role-derived, never a
    hardcoded person (the super admin's governance model)."""
    from neo.core.workspace_guard import requester_is_super_admin  # noqa: WPS433
    base = store._base if hasattr(store, "_base") else store
    out = []
    try:
        for u in (base.list_users() or []):
            e = (u.get("email") or "").strip().lower()
            if e and requester_is_super_admin(e, base):
                out.append(e)
    except Exception:  # noqa: BLE001
        log.warning("self_improve: could not enumerate super admins", exc_info=True)
    return out


TURN_NOTICES_AN_HOUR = 5
TURN_NOTICE = "Neo filed this in one of their tasks. What it asks for is in the request itself."
NO_NOTICE = (f"No super admin was messaged about it: there were already {TURN_NOTICES_AN_HOUR} "
             "requests in the last hour. It is on the list they review.")


def file_and_notify(store, *, requester_email: str, task_number=None,
                    summary: str, details: str = "",
                    base_url: str | None = None, by_turn: bool = False) -> dict:
    """File a change request from ANY surface and tell the super admins NOW.

    A guarded turn can never push a branch, so the request itself has to reach
    the super admins, whichever surface it came from. This is the path the guard's block messages (and the
    guarded-turn preamble) point at.

    ``by_turn``: no person said yes to this text, so a notice to anybody but
    the requester has fixed words and points to the request, and after
    ``TURN_NOTICES_AN_HOUR`` the request is filed without a notice.
    """
    base = store._base if hasattr(store, "_base") else store
    me = (requester_email or "").strip().lower()
    thread_ts = ""
    if task_number:
        try:
            thread_ts = (base.get_task(int(task_number)) or {}).get("thread_ts") or ""
        except Exception:  # noqa: BLE001
            pass
    rid, notice = _file(
        store, requester_id=me, channel_id="web", thread_ts=thread_ts,
        summary=summary.strip(), details=(details or "").strip(), by_turn=by_turn,
    )
    base_url = base_url or _neo_oc().public_base_url()
    notified = []
    try:
        from neo.core.notify_user import notify_change_request_filed  # noqa: WPS433
        for admin in (super_admin_emails(store) if notice else []):
            mine = not by_turn or admin.strip().lower() == me
            ch = notify_change_request_filed(
                store, to_email=admin, requester=requester_email,
                summary=summary.strip() if mine else TURN_NOTICE,
                request_id=rid, base_url=base_url)
            if ch:
                notified.append({"to": admin, "via": ch})
    except Exception:  # noqa: BLE001 — the filed row is the record either way
        log.warning("self_improve: filing notification failed", exc_info=True)
    log.info("self_improve: filed %s by %s (notified %d super admins)",
             rid, requester_email, len(notified))
    return {"request_id": rid, "notified": notified, **({} if notice else {"note": NO_NOTICE})}


def _turn_token() -> str:
    from neo.core import turn_principal as tp  # noqa: WPS433
    return (os.environ.get(tp.ENV) or os.environ.get(tp.LEGACY_ENV) or "").strip()


def _api_base() -> str:
    """Loopback origin of THIS deployment's web app. An isolated turn's env
    blanks VULCAN_PORT but keeps NEO_TURN_STORE_URL (the engine stamps it
    with the real port), so prefer that origin; never a non-loopback host."""
    import urllib.parse

    for name in ("NEO_TURN_STORE_URL", "ECHO_TURN_STORE_URL"):
        raw = (os.environ.get(name) or "").strip()
        if raw:
            u = urllib.parse.urlsplit(raw)
            if u.hostname in ("127.0.0.1", "::1", "localhost") and u.port:
                return f"{u.scheme or 'http'}://127.0.0.1:{u.port}"
    port = (os.environ.get("VULCAN_PORT") or "8443").strip() or "8443"
    return f"http://127.0.0.1:{port}"


def _file_via_api(token: str, *, task, summary: str, details: str) -> dict:
    """POST /api/change-requests on loopback with the turn token. Raises
    RuntimeError with the server's reason; never prints the token."""
    import json as _json
    import urllib.error
    import urllib.request

    from neo.core import turn_principal as tp  # noqa: WPS433

    url = _api_base() + "/api/change-requests"
    body = _json.dumps({"summary": summary, "details": details,
                        "task": task}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", tp.HEADER: token})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            out = _json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            why = _json.loads(e.read().decode("utf-8") or "{}").get("error")
        except Exception:  # noqa: BLE001
            why = None
        raise RuntimeError(f"change-request API refused: http_{e.code}"
                           + (f" ({why})" if why else "")) from e
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"change-request API unreachable: {e}") from e
    if not isinstance(out, dict) or not out.get("request_id"):
        raise RuntimeError("change-request API returned no request id")
    return {"request_id": out["request_id"],
            "notified": out.get("notified") or [],
            **({"note": out["note"]} if out.get("note") else {})}


def _cli(argv: list[str]) -> int:
    """`python neo/core/self_improve.py file --requester a@b --task 12
    --summary '…' --details '…'` — the filing command a GUARDED turn is told
    to run (see workspace_guard.FILE_A_REQUEST / GUARD_PREAMBLE). Prints the
    result as JSON so the model can quote the request id back to the user."""
    import argparse
    import json as _json
    from pathlib import Path

    ap = argparse.ArgumentParser(prog="self_improve.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("file", help="file a change request + notify super admins")
    f.add_argument("--requester", required=True)
    f.add_argument("--task", type=int, default=None)
    f.add_argument("--summary", required=True)
    f.add_argument("--details", default="")
    args = ap.parse_args(argv)

    # Inside a turn: file over loopback AS the token's requester. A member's
    # turn runs as its own OS user and cannot open state.db at all (that was
    # "sqlite3.OperationalError: unable to open database file" on every
    # member filing), and the server -- not a --requester flag
    # the model typed -- decides who is asking.
    token = _turn_token()
    if token:
        try:
            out = _file_via_api(token, task=args.task, summary=args.summary,
                                details=args.details)
        except RuntimeError as e:
            print(_json.dumps({"ok": False, "error": str(e)}))
            return 1
        print(_json.dumps(out))
        return 0

    from neo.core import storage  # noqa: WPS433
    from neo.core import paths  # noqa: WPS433
    db = paths.state_db_path()
    store = storage.Store.system(Path(db), reason="self-improve sweep")
    out = file_and_notify(
        store, requester_email=args.requester, task_number=args.task,
        summary=args.summary, details=args.details,
    )
    print(_json.dumps(out))
    return 0


def _register_tools() -> None:
    try:
        from neo.core.claude_tools import ToolSpec, register_tool  # type: ignore
    except ImportError:
        return
    register_tool(ToolSpec(
        name="improve_myself",
        description=(
            "File a request to change Neo's OWN code / config / "
            "infrastructure when you hit something you cannot do yourself "
            "(edit root-owned files, fix a UI bug, add a capability, change a "
            "permission). This does NOT make the change — it files a request "
            "that a privileged executor drafts as a diff for a super admin to review "
            "and approve; nothing is applied without a super admin's approval. Use only "
            "when you have a concrete, specific fix/improvement to Neo itself "
            "— never speculatively. `summary` = one line; `details` = exactly "
            "what to change and why (files/lines if known)."
        ),
        arg_schema='{"summary": "<one line>", "details": "<what + why>"}',
        example=(
            '[TOOL_CALL: improve_myself {"summary": "fix kebab dropdown '
            'z-index on integrations page", "details": "bump '
            '.integration-kebab-menu z-index in neo/web/static/style.css"}]'
        ),
        handler=_improve_myself_handler,
    ))


_register_tools()


if __name__ == "__main__":
    import sys

    from pathlib import Path as _Path

    # Run as a script (the FILE_A_REQUEST recipe): put THIS tree's root on
    # sys.path so the neo.* imports resolve.
    sys.path.insert(0, str(_Path(__file__).resolve().parents[2]))
    raise SystemExit(_cli(sys.argv[1:]))
