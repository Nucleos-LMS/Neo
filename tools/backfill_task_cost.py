#!/usr/bin/env python3
"""Reconstruct per-task spend from the session transcripts.

WHY THIS EXISTS
---------------
Today every finished turn folds its own cost into
``tasks.cost_usd`` (spawn_options.record_turn_cost), so the thread header and
the task list can show what a thread has cost. That only covers turns taken
AFTER the change — every thread already on the box would read $0, which is
worse than no badge because it looks like the work was free.

The history is recoverable: the Claude CLI writes one JSONL per session under
``~/.claude/projects/<encoded cwd>/`` and every assistant record carries its
``usage``. The project dir IS the run's working directory, so every worker
session a thread spawned and every subagent sidechain it ran land in that
thread's own workspace — summing a workspace gives the thread's true cost,
not just its visible turns.

Run it once after deploying the cost column, and any time you want the
totals re-derived (it SETS rather than adds, so it is idempotent):

    python3 tools/backfill_task_cost.py --apply
    python3 tools/backfill_task_cost.py --apply --since 2026-09-01

Without --apply it prints what it would write and changes nothing.
"""
from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import sys


def _env_get(name, default=None, environ=None):
    """NEO_<x> first, legacy ECHO_<x> second (stdlib copy of neo.core.config.env_get)."""
    e = os.environ if environ is None else environ
    b = name[4:] if name.startswith("NEO_") else name[5:] if name.startswith("ECHO_") else name
    return e["NEO_" + b] if "NEO_" + b in e else e.get("ECHO_" + b, default)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# The live DB + workspaces belong to the DEPLOYED tree, not to whatever
# checkout this script is running from: the gate runs the suite in a detached
# worktree, which has neither. NEO_HOME / NEO_DATA say where they are.
if REPO not in sys.path:  # neo.* lives at the repo root
    sys.path.insert(0, REPO)
from neo.core import paths  # noqa: E402

# $/MTok (input, output). Cache write (5m) bills 1.25x input, a 1h write 2x,
# and a cache read 0.10x. Reconciled against the Anthropic console to within
# 3% over one week. Live turns do NOT use this table — they use the
# cost the CLI itself reports — so drift here only affects backfilled history.
PRICE = {
    "fable-5":  (10.0, 50.0),
    "opus-5":   (5.0, 25.0),
    "opus-4":   (5.0, 25.0),
    "sonnet-5": (3.0, 15.0),
    "sonnet-4": (3.0, 15.0),
    "haiku-4":  (1.0, 5.0),
    "haiku-3":  (0.8, 4.0),
}
DEFAULT_PRICE = (5.0, 25.0)


def _price(model: str | None) -> tuple[float, float]:
    m = (model or "").lower()
    for key, val in PRICE.items():
        if key in m:
            return val
    return DEFAULT_PRICE


def _cost(model: str | None, u: dict) -> float:
    pin, pout = _price(model)
    cc = u.get("cache_creation") or {}
    w5 = cc.get("ephemeral_5m_input_tokens", 0)
    w1 = cc.get("ephemeral_1h_input_tokens", 0)
    if not (w5 or w1):
        w5 = u.get("cache_creation_input_tokens", 0) or 0
    return (
        u.get("input_tokens", 0) * pin
        + u.get("cache_read_input_tokens", 0) * pin * 0.10
        + w5 * pin * 1.25
        + w1 * pin * 2.0
        + u.get("output_tokens", 0) * pout
    ) / 1_000_000


def _is_turn_start(e: dict) -> bool:
    """True for a record that begins a TURN, i.e. a real prompt.

    ``cost_turns`` is incremented once per finished turn by the live path
    (spawn_options.record_turn_cost), so the backfill has to count the same
    unit. Counting assistant records instead counts API CALLS: one turn is a
    whole tool loop, so a sweeper thread reads 5,421 "turns" where a human
    sent 187 prompts. Everything else in a session file is the loop talking
    to itself: tool_result payloads, sidechains, and the CLI's own meta rows.
    """
    if e.get("type") != "user" or e.get("isSidechain") or e.get("isMeta"):
        return False
    content = (e.get("message") or {}).get("content")
    if isinstance(content, str):
        return True
    if isinstance(content, list):
        return not any(isinstance(b, dict) and b.get("type") == "tool_result"
                       for b in content)
    return False


def _workspace_map(store) -> dict[str, int]:
    """workspace dir name -> task number, by every route we have."""
    ws2task: dict[str, int] = {}
    with store._conn() as c:
        rows = c.execute(
            "SELECT task_number, thread_ts, result_jsonl_path FROM tasks"
        ).fetchall()
    for tn, ts, path in rows:
        if ts:
            # The bot's rule: workspace = thread-<ts with '.' -> '_'>. Email
            # threads keep the bare key as their dir name, so map both.
            ws2task.setdefault("thread-" + ts.replace(".", "_"), tn)
            ws2task.setdefault(ts.replace(".", "_"), tn)
        if path:  # ephemeral spawn dirs (meeting turns get a random mtg-*)
            ws2task.setdefault(os.path.basename(os.path.dirname(path)), tn)
    # On-disk marker: a workspace holding task_<N>.jsonl belongs to task N.
    # Workspaces the disk reaper moved to another disk are reached through the
    # links it leaves; REAPER_OFFLOAD_ROOT covers one whose link is gone.
    offload = os.environ.get("REAPER_OFFLOAD_ROOT", "").strip()
    for base in filter(None, (str(paths.workspace_base()), offload)):
        for mark in glob.glob(os.path.join(base, "*", "task_*.jsonl")):
            try:
                tn = int(os.path.basename(mark)[5:-6])
            except ValueError:
                continue
            ws2task.setdefault(os.path.basename(os.path.dirname(mark)), tn)
    return ws2task


def _resolve(cwd: str, ws2task: dict[str, int]) -> int | None:
    """Walk the cwd upward to the nearest dir that maps to a task. Runs chdir
    into their own subdirectories (attachments/, build/), so the basename
    alone misses them."""
    parts = cwd.rstrip("/").split("/")
    for i in range(len(parts), 1, -1):
        tn = ws2task.get(parts[i - 1])
        if tn is not None:
            return tn
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write the totals")
    ap.add_argument("--since", default="", help="ISO date floor, e.g. 2026-09-01")
    ap.add_argument("--projects", default=os.path.expanduser("~/.claude/projects"))
    ap.add_argument("--db", default=paths.state_db_path())
    ap.add_argument("--top", type=int, default=20)
    args = ap.parse_args()

    from pathlib import Path

    from neo.core.storage import Store

    store = Store.system(
        Path(args.db),
        reason="re-derives per-task spend across every owner's threads",
    )
    ws2task = _workspace_map(store)

    per_task: collections.Counter = collections.Counter()
    turns: collections.Counter = collections.Counter()
    unattributed = 0.0
    seen: set = set()
    for path in glob.glob(os.path.join(args.projects, "*", "*.jsonl")):
        for line in open(path, errors="replace"):
            if '"assistant"' not in line and '"user"' not in line:
                continue
            try:
                e = json.loads(line)
            except Exception:  # noqa: BLE001 — a truncated tail is normal
                continue
            if _is_turn_start(e):
                # Resume replays earlier prompts into the new file; the
                # record uuid is what makes a prompt unique.
                uid = e.get("uuid")
                if uid in seen:
                    continue
                seen.add(uid)
                if args.since and (e.get("timestamp") or "")[:10] < args.since:
                    continue
                tn = _resolve(e.get("cwd") or os.path.dirname(path), ws2task)
                if tn is not None:
                    turns[tn] += 1
                continue
            if e.get("type") != "assistant":
                continue
            msg = e.get("message") or {}
            usage = msg.get("usage") or {}
            if not usage:
                continue
            # One API call can appear in several files (resume, replay);
            # the message id is what the bill is keyed on.
            mid = msg.get("id") or e.get("requestId") or e.get("uuid")
            if mid in seen:
                continue
            seen.add(mid)
            if args.since and (e.get("timestamp") or "")[:10] < args.since:
                continue
            usd = _cost(msg.get("model"), usage)
            tn = _resolve(e.get("cwd") or os.path.dirname(path), ws2task)
            if tn is None:
                unattributed += usd
                continue
            per_task[tn] += usd

    total = sum(per_task.values())
    print(f"{len(per_task):,} tasks  ${total:,.2f} attributed  "
          f"${unattributed:,.2f} unattributed (shared triage / tests / strays)")
    for tn, usd in per_task.most_common(args.top):
        print(f"  #{tn:<6} ${usd:>9,.2f}  {turns[tn]:>5} turns")
    if not args.apply:
        print("\n(dry run — pass --apply to write)")
        return 0
    wrote = 0
    for tn, usd in per_task.items():
        try:
            store.set_task_cost(tn, usd, turns[tn])
            wrote += 1
        except Exception as exc:  # noqa: BLE001
            print(f"  !! #{tn}: {exc}")
    print(f"wrote {wrote:,} task totals")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
