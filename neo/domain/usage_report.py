"""Weekly Neo usage report across the org.

Aggregates from state.db (tasks, vulcan_thread_messages, users,
pending_email_sends, task_shares) plus the integrations registry, and
renders a markdown report: requests + messages by user, where they came
from (slack / web / email / voice / teams), onboarding status, connected
apps, and the email-channel ledger.

Run:  <Neo's venv python> -m neo.domain.usage_report [--days 7]
Read-only — never mutates the DB. Never prints tokens or credential
contents; the integrations section reports slugs/status only.
"""

from __future__ import annotations

import argparse
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
from neo.core import paths as _paths

DB = _paths.state_db_path()

# Task rows that are test fixtures, not real usage.
def _test_filter() -> str:
    """Task rows that are test fixtures, not real usage. QA/synthetic owner
    accounts come from the org setting ``mail_excluded_report_owners``."""
    try:
        from neo.domain import org_people
        owners = org_people.setting_list("mail_excluded_report_owners")
    except Exception:  # noqa: BLE001 — a report never fails on config
        owners = []
    clause = "task_kind != 'test' AND thread_ts NOT LIKE 'test-%'"
    quoted = ",".join("'" + o.replace("'", "''") + "'" for o in owners)
    if quoted:
        clause += f" AND lower(COALESCE(owner_email,'')) NOT IN ({quoted})"
    return clause


_TEST_FILTER = _test_filter()

_SOURCE_CASE = """CASE
  WHEN thread_ts LIKE 'web-%' THEN 'web'
  WHEN thread_ts LIKE 'teams-%' THEN 'teams'
  WHEN thread_ts LIKE 'email-%' THEN 'email'
  WHEN thread_ts LIKE 'meeting-%' THEN 'meeting (auto)'
  WHEN thread_ts LIKE 'voice-%' OR task_kind = 'voice_bg' THEN 'voice'
  WHEN thread_ts GLOB '[0-9]*' THEN 'slack'
  ELSE 'other' END"""


def _con() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _fmt_ts(ts) -> str:
    if not ts:
        return "never"
    return datetime.fromtimestamp(int(ts), PACIFIC).strftime("%b %-d")


def _org_integrations() -> list[str]:
    """Org-level (primary-user) connected integrations, by registry status.

    Slugs only — never reads token contents. Skips anything unreadable.
    """
    connected = []
    try:
        from neo.core import integrations_registry as reg
        for integ in reg.INTEGRATIONS:
            try:
                st = reg.status_for(integ)
                if st.get("status") in ("connected", "ok", "paused"):
                    connected.append(integ.slug)
            except Exception:  # noqa: BLE001 — per-integration best effort
                continue
    except Exception:  # noqa: BLE001 — registry shape drifted; fall back
        try:
            from neo.core import integrations_registry as reg
            base = reg.creds_dir()
            for f in sorted(base.glob("*_enabled.flag")):
                connected.append(f.name.replace("_enabled.flag", ""))
        except Exception:  # noqa: BLE001
            pass
    return connected


def build_report(days: int = 7, style: str = "md") -> str:
    now = int(time.time())
    since = now - days * 86400
    con = _con()
    lines: list[str] = []
    win_start = datetime.fromtimestamp(since, PACIFIC).strftime("%a %b %-d")
    win_end = datetime.fromtimestamp(now, PACIFIC).strftime("%a %b %-d, %Y")
    lines.append(f"# Neo usage report — {win_start} to {win_end}")
    lines.append("")

    # ---- org totals -------------------------------------------------
    total_tasks = con.execute(
        f"SELECT COUNT(*) FROM tasks WHERE started_at >= ? AND {_TEST_FILTER}",
        (since,)).fetchone()[0]
    total_msgs = con.execute(
        "SELECT COUNT(*) FROM vulcan_thread_messages WHERE created_at >= ? "
        "AND kind='message' AND author NOT IN ('echo','reminder')", (since,)).fetchone()[0]
    src_rows = con.execute(
        f"SELECT {_SOURCE_CASE} src, COUNT(*) n FROM tasks "
        f"WHERE started_at >= ? AND {_TEST_FILTER} GROUP BY 1 ORDER BY n DESC",
        (since,)).fetchall()
    srcs = ", ".join(f"{r['src']} {r['n']}" for r in src_rows) or "none"
    active_authors = con.execute(
        "SELECT COUNT(DISTINCT author) FROM vulcan_thread_messages "
        "WHERE created_at >= ? AND kind='message' AND author NOT IN ('echo','reminder')",
        (since,)).fetchone()[0]
    lines.append(f"**{total_tasks} requests (tasks started)** · "
                 f"**{total_msgs} human messages** · "
                 f"**{active_authors} active people**")
    lines.append(f"By source: {srcs}")
    lines.append("")

    # ---- weekly trend (last 4 weeks) --------------------------------
    lines.append("## Trend (tasks started per week)")
    for w in range(3, -1, -1):
        w_end = now - w * 7 * 86400
        w_start = w_end - 7 * 86400
        n = con.execute(
            f"SELECT COUNT(*) FROM tasks WHERE started_at >= ? AND "
            f"started_at < ? AND {_TEST_FILTER}", (w_start, w_end)).fetchone()[0]
        label = datetime.fromtimestamp(w_start, PACIFIC).strftime("%b %-d")
        lines.append(f"- week of {label}: {n}")
    lines.append("")

    # ---- by user ----------------------------------------------------
    lines.append("## Activity by person (this window)")
    md = style == "md"
    if md:
        lines.append("| Person | Messages | Sources | Last active |")
        lines.append("|---|---|---|---|")
    ppl = con.execute(
        "SELECT author, COUNT(*) n, GROUP_CONCAT(DISTINCT source) srcs, "
        "MAX(created_at) last FROM vulcan_thread_messages "
        "WHERE created_at >= ? AND kind='message' AND author NOT IN ('echo','reminder') "
        "GROUP BY author ORDER BY n DESC", (since,)).fetchall()
    for r in ppl:
        srcs_h = (r["srcs"] or "").replace("vulcan", "web")
        if md:
            lines.append(f"| {r['author']} | {r['n']} | {srcs_h} | "
                         f"{_fmt_ts(r['last'])} |")
        else:
            lines.append(f"- {r['author']} — {r['n']} messages ({srcs_h}), "
                         f"last active {_fmt_ts(r['last'])}")
    if not ppl:
        lines.append("- (no activity)" if not md else "| (no activity) | | | |")
    lines.append("")

    # ---- email channel ----------------------------------------------
    lines.append("## Email channel (echo@) — requests this window")
    em = con.execute(
        "SELECT requester, status, COUNT(*) n FROM pending_email_sends "
        "WHERE created_at >= ? GROUP BY 1,2 ORDER BY requester", (since,)
    ).fetchall()
    if em:
        for r in em:
            lines.append(f"- {r['requester']}: {r['n']} ({r['status']})")
    else:
        lines.append("- none")
    lines.append("")

    # ---- registered users / onboarding ------------------------------
    lines.append("## Users — onboarding status")
    if md:
        lines.append("| User | Signed in via | First seen | Last seen |")
        lines.append("|---|---|---|---|")
    for r in con.execute(
            "SELECT email, name, provider, role, created_at, last_seen_at "
            "FROM users ORDER BY last_seen_at IS NULL, last_seen_at DESC"):
        who = r["name"] or r["email"]
        prov = r["provider"] or "**invited, never signed in**"
        if md:
            lines.append(f"| {who} ({r['email']}) | {prov} | "
                         f"{_fmt_ts(r['created_at'])} | "
                         f"{_fmt_ts(r['last_seen_at'])} |")
        else:
            lines.append(f"- {who} ({r['email']}): {prov}, "
                         f"last seen {_fmt_ts(r['last_seen_at'])}")
    lines.append("")

    # ---- integrations -----------------------------------------------
    lines.append("## Apps connected")
    org = _org_integrations()
    lines.append(f"**Org-level (primary account):** "
                 f"{', '.join(org) if org else 'unable to read registry'}")
    grants = con.execute(
        "SELECT borrower_email, provider, status FROM connection_grants "
        "ORDER BY borrower_email").fetchall()
    if grants:
        lines.append("**Shared/borrowed connections:**")
        for g in grants:
            lines.append(f"- {g['borrower_email']}: {g['provider']} "
                         f"({g['status']})")
    lines.append("(Per-user personal connections live in root-only per-user "
                 "credential dirs; sign-in provider above shows each user's "
                 "own identity connection.)")
    con.close()
    return "\n".join(lines)


def _to_mrkdwn(text: str) -> str:
    """Rough markdown → Slack mrkdwn: headers and bold become *bold*."""
    out = []
    for ln in text.splitlines():
        if ln.startswith("#"):
            ln = "*" + ln.lstrip("# ") + "*"
        out.append(ln.replace("**", "*"))
    return "\n".join(out)


def post_weekly_to_slack() -> None:
    import os
    from neo.core.config import setting
    from neo.channels.slack import slack_api
    channel = (os.environ.get("NEO_DM_CHANNEL")
               or setting("OWNER_USER_ID"))
    if not channel:
        raise RuntimeError("no NEO_DM_CHANNEL/NEO_OWNER_USER_ID in env")
    text = _to_mrkdwn(build_report(days=7, style="slack"))
    slack_api.post_message(channel, text)


_STAMP = _paths.data() / ".usage_report_last_sent"


def serve(poll_seconds: int = 1800) -> None:
    """Loop forever; post the weekly report Monday morning Pacific (once)."""
    while True:
        now = datetime.now(PACIFIC)
        week = now.strftime("%G-W%V")
        last = _STAMP.read_text().strip() if _STAMP.exists() else ""
        if now.weekday() == 0 and now.hour >= 8 and last != week:
            try:
                post_weekly_to_slack()
                _STAMP.write_text(week)
            except Exception:  # noqa: BLE001 — retry next poll
                import traceback
                traceback.print_exc()
        time.sleep(poll_seconds)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--style", choices=("md", "slack"), default="md")
    ap.add_argument("--post", action="store_true",
                    help="post the weekly report to the owner Slack DM now")
    ap.add_argument("--serve", action="store_true",
                    help="run the Monday-morning weekly poster loop")
    args = ap.parse_args()
    if args.serve:
        serve()
    elif args.post:
        post_weekly_to_slack()
    else:
        print(build_report(days=args.days, style=args.style))
