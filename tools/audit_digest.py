#!/usr/bin/env python3
"""Daily audit digest for super admins (Lane 9).

Once a day (an E1 scheduled job — see the ``audit_digest`` row in
``neo/domain/scheduled_jobs.SEED_JOBS``) this reads the last 24 h of
``turn_audit`` — isolation refusals, missing/invalid turn tokens, env
scrubs, blocked self-drive claims — plus promotion refusals from
``selfmod_promotions``, groups them by event, and posts the digest to every
super admin as a NORMAL ECHO MESSAGE in a dedicated per-admin task (found
or created by a stable (conversation_id, local_task_id) key). No bell row
(the bell is for things waiting on you), and never email: the digest is a standing in-app record, not inbox
traffic.

Zero rows in the window is still a post — a one-line "all quiet" — so a
silent day is distinguishable from a dead job.

Runs as the session worker's subprocess (user ``echo``, full env), so it
opens the store directly via ``storage.Store.system`` like every other
scheduled script. Exit 0 on success (including "all quiet"), non-zero when
the store itself is unreachable.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

REPO = Path(__file__).resolve().parent.parent

WINDOW_SECS = 24 * 3600
# Stable task identity: one dedicated task per super admin, reused daily.
CONVERSATION_ID = "audit-digest"
AUDIT_FETCH_CAP = 20000      # rows per window; far above any sane day
SAMPLES_PER_EVENT = 3
SUPER_ADMIN_ROLES = ("super_admin", "owner")


def _paths() -> None:
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))


def _state_db() -> Path:
    _paths()
    from neo.core import paths
    return Path(paths.state_db_path())


def super_admins(store: Any) -> list[str]:
    """Every users-table row whose role is super_admin (legacy 'owner'
    counts, same as the selfmod gate)."""
    out = set()
    for u in store.list_users():
        if (u.get("role") or "").strip().lower() in SUPER_ADMIN_ROLES:
            email = (u.get("email") or "").strip().lower()
            if email:
                out.add(email)
    return sorted(out)


def promotion_refusals(db_path: Path, since: int) -> list[dict]:
    """Refused promotions in the window, straight off the ledger
    ``tools/neo_promote.py`` writes. Missing table (fresh deployment that
    never promoted) is an empty list, not an error."""
    try:
        conn = sqlite3.connect(str(db_path), timeout=15)
    except sqlite3.Error:
        return []
    try:
        try:
            rows = conn.execute(
                "SELECT branch, sha, approver, detail, created_at"
                " FROM selfmod_promotions WHERE status = 'refused'"
                " AND created_at >= ? ORDER BY id DESC", (int(since),)
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        keys = ("branch", "sha", "approver", "detail", "created_at")
        return [dict(zip(keys, r)) for r in rows]
    finally:
        conn.close()


def _sample_line(row: dict) -> str:
    who = (row.get("requester") or "?").strip() or "?"
    tn = row.get("task_number")
    where = f" task #{tn}" if tn else ""
    detail = (row.get("detail") or "").strip().replace("\n", " ")
    if len(detail) > 140:
        detail = detail[:139] + "…"
    return f"  - {who}{where}" + (f": {detail}" if detail else "")


def build_digest(audit_rows: list[dict], refusals: list[dict], *,
                 since: int, now: int) -> tuple[str, bool]:
    """Render the digest body (markdown). Returns (body, quiet)."""
    a = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%d %H:%M")
    b = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d %H:%M")
    window = f"{a} → {b} UTC"
    if not audit_rows and not refusals:
        return (f"**Daily audit digest** ({window}): all quiet — no "
                f"turn_audit rows and no promotion refusals in the last 24 h.",
                True)
    by_event: dict[str, list[dict]] = {}
    for row in audit_rows:
        by_event.setdefault(str(row.get("event") or "?"), []).append(row)
    lines = [f"**Daily audit digest** ({window})", ""]
    total = len(audit_rows)
    lines.append(f"{total} turn_audit row{'s' if total != 1 else ''} "
                 f"across {len(by_event)} event{'s' if len(by_event) != 1 else ''}:")
    lines.append("")
    for event, rows in sorted(by_event.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        lines.append(f"- **{event}** × {len(rows)}")
        for row in rows[:SAMPLES_PER_EVENT]:
            lines.append(_sample_line(row))
        if len(rows) > SAMPLES_PER_EVENT:
            lines.append(f"  - … and {len(rows) - SAMPLES_PER_EVENT} more")
    if refusals:
        lines.append("")
        lines.append(f"**Promotion refusals** × {len(refusals)}:")
        for r in refusals:
            detail = (r.get("detail") or "").strip().replace("\n", " ")
            if len(detail) > 140:
                detail = detail[:139] + "…"
            lines.append(f"  - {r.get('branch')} @ {str(r.get('sha') or '')[:12]}"
                         + (f": {detail}" if detail else ""))
    return "\n".join(lines), False


def deliver(store: Any, body: str, *, now: Optional[int] = None,
            admins: Optional[list[str]] = None) -> list[tuple[str, int]]:
    """Post the digest into each super admin's dedicated task (found or
    created by the stable key) and ring their bell. Returns
    [(email, task_number), ...] for what was actually posted."""
    now = int(now if now is not None else time.time())
    out: list[tuple[str, int]] = []
    _paths()
    from neo.core import public_urls
    base_url = (os.environ.get("VULCAN_PUBLIC_URL") or public_urls.base_url()).rstrip("/")
    for email in (admins if admins is not None else super_admins(store)):
        tn, _created = store.get_or_create_task(
            thread_ts=f"audit-digest-{email}",
            session_uuid=str(uuid.uuid4()),
            conversation_id=CONVERSATION_ID,
            local_task_id=f"digest:{email}",
            user_message="Daily audit digest",
            now=now, task_kind="dm_claude", owner_email=email)
        store.append_vulcan_message(
            task_number=int(tn), author="echo", source="vulcan",
            kind="message", body=body, now=now)
        # No bell row: a daily digest is a record to read when
        # you want it, not something waiting on you. The bell rings only for
        # notify_user.SIGNAL_KINDS.
        out.append((email, int(tn)))
    return out


def run(store: Any = None, *, now: Optional[int] = None,
        db_path: Optional[Path] = None, dry_run: bool = False) -> dict:
    _paths()
    now = int(now if now is not None else time.time())
    since = now - WINDOW_SECS
    db = Path(db_path) if db_path else _state_db()
    if store is None:
        from neo.core import storage  # noqa: WPS433
        store = storage.Store.system(db, reason="daily audit digest")
    rows = store.list_turn_audit(limit=AUDIT_FETCH_CAP, since=since)
    refusals = promotion_refusals(db, since)
    body, quiet = build_digest(rows, refusals, since=since, now=now)
    delivered = [] if dry_run else deliver(store, body, now=now)
    return {"quiet": quiet, "rows": len(rows), "refusals": len(refusals),
            "delivered": delivered, "body": body}


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="print the digest, post nothing")
    args = ap.parse_args(argv)
    try:
        res = run(dry_run=args.dry_run)
    except Exception as e:  # noqa: BLE001
        print(f"audit_digest: FAILED: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(res["body"])
    for email, tn in res["delivered"]:
        print(f"posted to {email} (task #{tn})")
    if args.dry_run:
        print("(dry run — nothing posted)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
