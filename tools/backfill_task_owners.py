#!/usr/bin/env python3
"""Backfill task ownership + Read.AI recap shares from an ownership
audit (<workspaces>/ownership_audit/). DRY-RUN BY DEFAULT — prints
exactly what WOULD change and touches nothing until --apply is passed.

Two modes:

  1. Owner backfill (default): the audit's mismatches.csv rows with
     origin_surface=slack (tasks an older version assigned to the primary user
     because the Slack surface passed no owner).
     Re-points tasks.owner_email at the true requester the audit proved
     (session-creator Slack uid → users_info email, alias-mapped).
     POLICY (the owner): humans own what they initiate — Slack rows only. The
     readai rows in the CSV are NOT owner-flipped: automation-spawned recaps
     stay owned by the automation's account; attendees get SHARES instead.

  2. --share-recaps: for every EXISTING readai-* task, auto-share with the
     meeting's attendees who are registered org users (non-guest), exactly
     what neo/web/automations.py now does for new recaps
     (share_task via='readai-attendee'; owner unchanged).

NOTE: even in dry-run, opening the Store applies the ADDITIVE schema
migrations (CREATE TABLE IF NOT EXISTS incl. user_aliases + the alias seed).
Against a state.db that must stay byte-untouched (prod before the identity
layer ships there), run this on a COPY (--db /path/to/copy.db).

Safety rails:
  * dry-run default; --apply required to write, and each owner mutation
    re-checks the row's CURRENT owner still equals the audit's db_owner
    (someone may have fixed/reassigned it since the snapshot) — mismatches
    are skipped loudly, never clobbered.
  * the true requester is alias-mapped through the identity layer before
    writing, so an alias in the CSV can never mint an owner that doesn't
    match users.email.

Usage (from the repo root):
  python3 tools/backfill_task_owners.py                    # dry-run, slack rows
  python3 tools/backfill_task_owners.py --apply            # mutate owners
  python3 tools/backfill_task_owners.py --share-recaps           # dry-run shares
  python3 tools/backfill_task_owners.py --share-recaps --apply   # write shares
  --csv / --db override the audit CSV and state.db paths.
"""
from __future__ import annotations

import argparse
import csv
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.core import paths  # noqa: E402

DEFAULT_CSV = paths.workspace_base() / "ownership_audit" / "mismatches.csv"


def _store(db_path: str):
    from neo.core.storage import Store
    return Store.system(Path(db_path), reason="owner backfill tool")


def backfill_owners(store, csv_path: Path, *, apply: bool) -> int:
    from neo.core import identity

    rows = list(csv.DictReader(csv_path.open()))
    slack_rows = [r for r in rows if (r.get("origin_surface") or "").strip() == "slack"]
    print(f"{'APPLY' if apply else 'DRY-RUN'}: {len(slack_rows)} slack-origin "
          f"mismatches (of {len(rows)} total in {csv_path})")
    changed = 0
    for r in slack_rows:
        tn = int(r["task_number"])
        db_owner = (r["db_owner"] or "").strip().lower()
        target = identity.resolve_email(r["true_requester"], store=store) or \
            (r["true_requester"] or "").strip().lower()
        task = store.get_task(tn)
        if not task:
            print(f"  #{tn}: SKIP — task no longer in store")
            continue
        current = (task.get("owner_email") or "").strip().lower()
        if current == target:
            print(f"  #{tn}: OK — already owned by {target}")
            continue
        if current != db_owner:
            print(f"  #{tn}: SKIP — current owner {current!r} != audit snapshot "
                  f"{db_owner!r} (changed since audit; not clobbering)")
            continue
        print(f"  #{tn}: {current} -> {target}"
              f"  [{(r.get('confidence') or '?')}] {(r.get('evidence') or '')[:90]}")
        if apply:
            with store._conn() as c:  # noqa: SLF001 — deliberate surgical write
                c.execute(
                    "UPDATE tasks SET owner_email = ? WHERE task_number = ? "
                    "AND owner_email = ?",
                    (target, tn, current),
                )
        changed += 1
    if apply:
        print(f"updated: {changed} rows")
    else:
        print(f"would update: {changed} rows "
              f"(dry-run complete — re-run with --apply to write)")
    return changed


def share_recaps(store, *, apply: bool) -> int:
    """Attendee auto-share for EXISTING readai-* tasks (owner unchanged)."""
    from neo.web.automations import share_recap_with_attendees

    with store._conn() as c:  # noqa: SLF001 — read-only enumeration
        tasks = c.execute(
            "SELECT task_number, thread_ts FROM tasks "
            "WHERE thread_ts LIKE 'readai-%' ORDER BY task_number"
        ).fetchall()
    print(f"{'APPLY' if apply else 'DRY-RUN'}: {len(tasks)} existing readai tasks")
    total = 0
    for tn, thread_ts in tasks:
        mid = thread_ts[len("readai-"):]
        with store._conn() as c:  # noqa: SLF001
            row = c.execute(
                "SELECT owner_email, participants_json, title "
                "FROM readai_meetings WHERE id = ?", (mid,),
            ).fetchone()
        if not row:
            continue
        meeting = {"owner_email": row[0], "participants_json": row[1], "title": row[2]}
        shared = share_recap_with_attendees(store, int(tn), meeting, apply=apply)
        if shared:
            verb = "shared" if apply else "would share"
            print(f"  #{tn} ({(row[2] or 'Meeting')[:48]}): {verb} with "
                  f"{', '.join(shared)}")
            total += len(shared)
    print(f"{'new share rows' if apply else 'share rows that would be added'}: {total}")
    return total


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--csv", default=str(DEFAULT_CSV),
                    help="ownership-audit mismatches.csv")
    ap.add_argument("--db", default=paths.state_db_path())
    ap.add_argument("--apply", action="store_true",
                    help="actually write (default: dry-run)")
    ap.add_argument("--share-recaps", action="store_true",
                    help="attendee auto-share for existing readai tasks "
                         "instead of the owner backfill")
    args = ap.parse_args()

    store = _store(args.db)
    if args.share_recaps:
        share_recaps(store, apply=args.apply)
        return 0
    csv_path = Path(args.csv)
    if not csv_path.exists():
        print(f"CSV not found: {csv_path}", file=sys.stderr)
        return 2
    backfill_owners(store, csv_path, apply=args.apply)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
