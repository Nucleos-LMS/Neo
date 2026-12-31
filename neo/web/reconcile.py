"""Slack <-> the web app thread reconciliation.

The live mirror (bot.py for Slack turns, routes/tasks.py for web turns) writes
to both surfaces instantly, but instant writes are fragile: a service restart
can kill an in-flight run, a Slack post can transiently fail, etc. This module
is the belt-and-suspenders second pass — it pulls each Slack-linked task's
thread from Slack and backfills any turns the web thread is missing, so the two
surfaces converge even when an instant write slipped.

Order-safety: vulcan_thread_messages renders in insertion (id) order, so we
only ever APPEND. We backfill a message only when it's newer than the newest
row already in the task's thread (or the thread is empty, in which case the
whole Slack history is appended in order). Missing middle gaps are left alone
rather than risk reordering — the live path keeps the tail correct going
forward.

Runnable as a one-shot backfill (``python -m neo.web.reconcile``) and called on
a timer from the app startup hook.
"""
from __future__ import annotations

import logging
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import time

log = logging.getLogger("neo.web.reconcile")


_legacy_noted: list[bool] = []  # log the legacy .env read once per process


def _slack_token_in_vault() -> bool:
    """Does the vault hold the Slack bot token (``app:slack:bot``)? slack_api
    reads it from there itself, so nothing needs to go into os.environ."""
    try:
        from neo.domain import app_credentials  # noqa: WPS433
        return bool(app_credentials.org_token("slack", "bot"))
    except Exception:  # noqa: BLE001 -- vault unreadable: legacy path
        return False


def _ensure_slack_token() -> None:
    """Make the Slack bot token reachable for slack_api inside the web app
    process (whose env file doesn't carry it).

    The vault (``app:slack:bot``, seeded by ``tools/org_seed.py providers``)
    is the home: when it holds the token we do nothing. Only an install that
    has not been seeded yet still falls back to READING the env file into
    os.environ (never writing any .env)."""
    import os
    from pathlib import Path

    if os.environ.get("SLACK_BOT_TOKEN"):
        return
    if _slack_token_in_vault():
        return
    if not _legacy_noted:
        _legacy_noted.append(True)
        log.info("reconcile: Slack bot token not in the vault; reading the "
                 "env file (run tools/org_seed.py providers to move it)")
    from neo.core import paths as _paths
    env = Path(_paths.env_file())
    try:
        for line in env.read_text().splitlines():
            if line.startswith("SLACK_BOT_TOKEN="):
                os.environ["SLACK_BOT_TOKEN"] = line.split("=", 1)[1].strip().strip('"').strip("'")
                return
    except OSError:
        pass


import re

# The web->Slack mirror prefix tasks._run_composer_message writes:
# "*<display name> (via web|iMessage|<url|web>):* body".
_MIRROR_PREFIX = re.compile(r"\(via (?:web|iMessage|<[^|>\s]+\|web>)\):")

# The scaffold marker names its author now (``Latest message from
# Sam Member:``); every row written before that says "the owner". Match BOTH, or a
# turn stored with the named marker stops deduping against its bare form and
# the thread doubles. Mirrors neo.core.thread_context._marker_name.
_SCAFFOLD_MARKER_RE = re.compile(r"Latest message from [^\n:]{1,80}:")
_ALNUM = re.compile(r"[^a-z0-9]+")
# Slack markup tokens. Mentions/channels/specials (<@U…>, <#C…|name>, <!here>)
# must be DROPPED before the alnum key — otherwise the bot's own mention id
# (e.g. "<@user-id> what's up") survives as "useridwhatsup" and never
# dedups against the same turn stored without the mention ("whatsup"). That
# divergence is what doubled every mention-prefixed Slack message in a thread.
_SLACK_MENTION = re.compile(r"<[@#!][^>]+>")     # <@U123>, <#C1|name>, <!here>
_SLACK_LINK = re.compile(r"<[^>|]+\|([^>]+)>")   # <url|label> -> keep label
_SLACK_BARE_LINK = re.compile(r"<[^>]+>")        # <url>


def _norm(body: str) -> str:
    """Format-insensitive dedup key: strip any 'Latest message from <author>:'
    scaffolding, strip Slack markup tokens (mentions/links), lowercase, drop
    everything non-alphanumeric, take a prefix. Alphanumeric-only so the same
    turn dedups whether it's stored as Slack mrkdwn (*bold*) or Markdown
    (**bold**), and mention-insensitive so a turn dedups with or without a
    leading "<@bot>" mention."""
    s = body or ""
    last = None
    for last in _SCAFFOLD_MARKER_RE.finditer(s):
        pass
    if last is not None:
        s = s[last.end():]
    s = _SLACK_MENTION.sub("", s)
    s = _SLACK_LINK.sub(r"\1", s)
    s = _SLACK_BARE_LINK.sub("", s)
    # Only the first 140 characters survive, so stop cleaning once we have them
    # (this runs over every stored body on every 90s pass). Chunking is exact:
    # which [a-z0-9] a character lowercases to never depends on its neighbours.
    key = ""
    for i in range(0, len(s), 512):
        key += _ALNUM.sub("", s[i:i + 512].lower())
        if len(key) >= 140:
            break
    return key[:140]


def reconcile_task(store, task: dict, stats: dict | None = None) -> int:
    """Backfill Slack turns missing from one task's web thread. Returns the
    number of messages appended. Best-effort: never raises."""
    channel = task.get("conversation_id")
    thread_ts = task.get("thread_ts")
    task_number = task.get("task_number")
    if not channel or not thread_ts or not task_number:
        return 0
    try:
        from neo.channels.slack import slack_api

        slack_msgs = slack_api.fetch_thread(channel, thread_ts)
    except Exception as e:  # pragma: no cover - network/credential dependent
        log.warning("reconcile: fetch_thread failed task=%s err=%s", task_number, e)
        return 0
    if not slack_msgs:
        return 0

    existing = store.list_vulcan_messages(task_number)
    if stats is not None:
        stats["rows_read"] = stats.get("rows_read", 0) + len(existing)
    seen = {_norm(m.get("body") or "") for m in existing}

    added = 0
    for m in slack_msgs:
        # Skip the web->Slack mirror of a user's own messages ("<Name> (via
        # web): …", posted by the bot token). Re-importing it would create a
        # spurious 'echo' row that masks the unanswered web message from the
        # composer reaper (feedback loop). The original web message is already
        # in the thread.
        # Match "<Name> (via web):", the linked form "<Name> (via <url|web>):"
        # and "(via iMessage):" -- whatever display name the mirror used.
        if _MIRROR_PREFIX.search(m.get("text") or ""):
            continue
        try:
            ts = float(m["ts"])
        except (TypeError, ValueError, KeyError):
            continue
        # Backfill ANY Slack turn missing from the web thread (dedup by body).
        # The web thread now renders in created_at order, so a backfilled row
        # written with its Slack ts slots into the correct chronological place
        # — middle gaps close, not just the tail.
        norm = _norm(m["text"])
        if norm in seen:
            continue
        store.append_vulcan_message(
            task_number=task_number,
            author=m["author"],
            source="slack",
            body=m["text"],
            now=int(ts),
        )
        seen.add(norm)
        added += 1
    if added:
        log.info("reconcile: task=%s backfilled %d Slack turn(s)", task_number, added)
        # Bump last_active_at to the thread's newest message so the task list
        # (sorted by last_active_at) reflects the last MESSAGE, not the last
        # run. append_vulcan_message doesn't touch the task row, so without
        # this a thread that just got new Slack turns wouldn't rise.
        try:
            newest = max(
                (m.get("created_at") or 0) for m in store.list_vulcan_messages(task_number)
            )
            cur = (store.get_task(task_number) or {}).get("last_active_at") or 0
            if newest > cur:
                store.update_task(task_number, now=newest)
        except Exception:
            pass
    return added


def reconcile_active(store, *, since_secs: int = 3600, max_tasks: int = 100) -> dict:
    """Reconcile Slack-linked tasks active within ``since_secs``. Returns a
    summary dict ``{"tasks": n, "appended": m}``."""
    _ensure_slack_token()
    now = int(time.time())
    cutoff = now - since_secs
    # PLACEHOLDER JANITOR — MUST run BEFORE the stale-pending
    # sweep, or that sweep closes an aged empty shell as done-with-an-
    # interrupted-note first, which is the wrong story for a thread nobody
    # ever spoke in. Empty "New conversation" shells —
    # no messages ever, still carrying the placeholder title — are taps
    # that never became conversations (often doubles from a hung app).
    # After a day they are noise with a misleading status; soft-delete
    # them the same way the user's own Delete does. Scoped hard: the
    # placeholder title, zero thread messages, and >24h old.
    try:
        jconn = _db_connect(str(store.db_path), timeout=15)
        jconn.execute("PRAGMA busy_timeout=15000")
        gone = jconn.execute(
            "UPDATE tasks SET status='deleted' "
            "WHERE user_message = 'New conversation' "
            "  AND status IN ('pending','idle') "
            "  AND started_at < ? "
            "  AND NOT EXISTS (SELECT 1 FROM vulcan_thread_messages m "
            "                  WHERE m.task_number = tasks.task_number)",
            (now - 86400,),
        ).rowcount
        jconn.commit()
        jconn.close()
        if gone:
            log.info("reconcile: swept %d empty placeholder task(s)", gone)
    except Exception as e:  # noqa: BLE001
        log.warning("reconcile: placeholder sweep failed err=%s", e)

    # Resolve stale 'pending' tasks — a run that died mid-flight (crash,
    # deploy) never reached its status='done' write, leaving the task stuck
    # rendering as "thinking" forever. IMPORTANT:
    # "idle >15min" alone is NOT death — real runs now think for 15–50 min
    # without touching last_active_at, and this sweep tombstoned a LIVE run
    # mid-work (status flipped done, the progress note finalized to "Done",
    # and the owner read the thread as dropped while the worker kept going). A
    # task is only stale when it's old-idle AND has no live worker process
    # AND its transcript has stopped growing.
    try:
        rconn = _db_connect(str(store.db_path), timeout=15)
        candidates = [r[0] for r in rconn.execute(
            "SELECT task_number FROM tasks "
            "WHERE status='pending' AND last_active_at < ?",
            (now - 900,),
        ).fetchall()]
        stale = 0
        for tn in candidates:
            try:
                from .routes.tasks import _live_worker_ages, _run_output_is_fresh
                if _live_worker_ages(tn):
                    continue  # worker process alive — not stale, just slow
                task = store.get_task(tn)
                if task and _run_output_is_fresh(task, fresh_secs=900):
                    continue  # transcript still growing — a worker owns it
            except Exception:  # noqa: BLE001 — fall through to resolving
                pass
            # BLANK-DONE GUARD: when the dead run never
            # delivered ANY renderable message, closing it silently produces a
            # thread that says "done" and renders empty — progress rows are
            # hidden from the client, so there is nothing to see and nothing
            # to tap. Leave a visible, honest row so every closed task has at
            # least one message and the reader knows to retry.
            try:
                n_render = rconn.execute(
                    "SELECT COUNT(*) FROM vulcan_thread_messages "
                    "WHERE task_number = ? AND kind != 'progress'",
                    (tn,),
                ).fetchone()[0]
                if n_render == 0:
                    rconn.execute(
                        "INSERT INTO vulcan_thread_messages "
                        "(task_number, author, source, kind, body, created_at) "
                        "VALUES (?, 'echo', 'vulcan', 'message', ?, ?)",
                        (tn,
                         "⚠️ This run was interrupted (a crash or deploy) "
                         "before it could deliver anything. Reply here and "
                         "I'll pick it back up.",
                         now),
                    )
            except Exception:  # noqa: BLE001 — the note is best-effort
                pass
            rconn.execute(
                "UPDATE tasks SET status='done', completed_at=COALESCE(completed_at, ?) "
                "WHERE task_number = ? AND status='pending'",
                (now, tn),
            )
            stale += 1
        rconn.commit()
        rconn.close()
        if stale:
            log.info("reconcile: resolved %d stale-pending task(s) -> done", stale)

    except Exception as e:  # pragma: no cover
        log.warning("reconcile: stale-pending sweep failed err=%s", e)
    try:
        conn = _db_connect(str(store.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT task_number, conversation_id, thread_ts
            FROM tasks
            WHERE thread_ts GLOB '[0-9]*.[0-9]*'
              AND conversation_id IS NOT NULL
              AND last_active_at >= ?
            ORDER BY last_active_at DESC
            LIMIT ?
            """,
            (cutoff, max_tasks),
        ).fetchall()
        conn.close()
    except Exception as e:  # pragma: no cover
        log.warning("reconcile_active: task scan failed err=%s", e)
        return {"tasks": 0, "appended": 0}

    appended = 0
    stats: dict = {}
    for r in rows:
        appended += reconcile_task(store, dict(r), stats)
    return {"tasks": len(rows), "appended": appended,
            "rows_read": stats.get("rows_read", 0)}


if __name__ == "__main__":  # one-shot backfill
    import argparse
    import os
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parent.parent.parent
    sys.path.insert(0, str(repo_root))            # so `neo.*` resolves
    from neo.core import paths as _paths
    from neo.core.storage import Store  # type: ignore

    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=30, help="reconcile tasks active in the last N days")
    ap.add_argument("--max", type=int, default=2000)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    db = os.environ.get("NEO_STATE_DB") or _paths.state_db_path()
    store = Store.system(Path(db), reason="reconcile job")
    summary = reconcile_active(store, since_secs=args.days * 86400, max_tasks=args.max)
    print(f"reconciled {summary['tasks']} task(s), backfilled {summary['appended']} message(s)")
