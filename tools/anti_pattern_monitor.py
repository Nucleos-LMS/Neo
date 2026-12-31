#!/usr/bin/env python3
"""Layer 4 — production anti-pattern monitor (test-framework-phase1).

Fires every 15 min from the monitor timer (unit("monitor")). Each fire:

  a. Tails `journalctl --since "15 minutes ago"` across the prod services.
  b. Greps the logs for failure signatures (LOG_ANTI_PATTERNS).
  c. Scans recent state.db `tasks` rows (summary + user_message) for the
     user-facing failure phrases (SLACK_ANTI_PATTERNS) — these are the
     phrases the owner would have seen in a bot reply.
  d. If anything matched, posts ONE alert to TEST_ALERT_CHANNEL with the
     match count, an excerpt, which service it came from, and a suggested
     next step.

Hard rule (ticket §1d): this NEVER posts to the primary user's DM
(NEO_DM_CHANNEL). The alert channel comes from TEST_ALERT_CHANNEL and has
no DM default; if it is unset or points at the DM, the monitor logs and
refuses to post.

The module is import-friendly: the scan/build helpers are pure functions so
neo/tests/test_anti_pattern_monitor.py can exercise them with stubs, and
preflight_smoke.sh reuses the pattern set via `--scan-stdin`.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
if str(REPO) not in sys.path:  # neo.* lives at the repo root
    sys.path.insert(0, str(REPO))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s anti_pattern_monitor | %(message)s",
)
log = logging.getLogger("anti_pattern_monitor")

# The primary user's live DM with the bot (same env the Slack surface uses). The
# monitor must never post there — alerts go to a dedicated test channel so
# they don't pollute the real conversation. Unset = nothing extra to refuse.
PRIMARY_DM = os.environ.get("NEO_DM_CHANNEL", "").strip()

# Services whose journals we tail every fire.
def _unit(role: str) -> str:
    """Installed unit for a role — the table is neo/core/units.py."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_neo_core_units", Path(__file__).resolve().parents[1] / "neo" / "core" / "units.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.unit(role)


SERVICES = [f"{_unit(r)}.service" for r in ("slack", "voice", "triage", "web")]

# Failure signatures that appear in service LOGS (journalctl). Matched
# case-insensitively as substrings.
LOG_ANTI_PATTERNS = [
    "MCP starvation",
    "module not found",
    "module 'claude_agent_sdk' not installed",
    "permission denied",
    "bridge unreachable",
    "No module named",
    "mcp_servers=[]",
    "Failed to authenticate",
    "401 Invalid authentication",
    "I cannot reach",
    "I don't have access",
]

# User-facing failure phrases that should never appear in a bot reply /
# task summary stored in state.db.
SLACK_ANTI_PATTERNS = [
    # Patterns are matched against ACTUAL user-visible reply text (final_text
    # from bot replies, triage Slack posts). Use phrases distinctive enough
    # NOT to match infrastructure log lines. "subprocess" alone was too broad
    # — matched the legitimate "Using bundled Claude Code CLI: subprocess_cli"
    # log line on every successful run.
    "MCP starvation",
    "from this subprocess",
    "I cannot reach",
    "I don't have access",
    "permission denied",
    "tier paywall",
    "bridge unreachable",
    "MCP bridge is dead",
    "claude.ai MCP bridge",
]


@dataclass
class Match:
    source: str  # e.g. "neo-triage.service" or "state.db tasks"
    pattern: str  # the anti-pattern that matched
    excerpt: str  # the matching log line / task text (trimmed)


def scan_text(text: str, patterns: list[str]) -> list[tuple[str, str]]:
    """Return (pattern, matching_line) for every line that contains any
    anti-pattern. Case-insensitive substring match. A line that hits more
    than one pattern yields one tuple per distinct pattern."""
    if not text:
        return []
    hits: list[tuple[str, str]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        for pat in patterns:
            if pat.lower() in low:
                hits.append((pat, line))
    return hits


def tail_journal(
    service: str,
    *,
    since: str = "15 minutes ago",
    runner=None,
) -> str:
    """Return the journal text for `service` since `since`.

    `runner` is an injection point for tests — a callable taking the argv
    list and returning captured stdout (str). Defaults to journalctl via
    subprocess. Returns "" on any failure (a missing journal must not crash
    the monitor)."""
    argv = [
        "journalctl",
        "-u",
        service,
        "--since",
        since,
        "--no-pager",
        "-o",
        "cat",
    ]
    if runner is not None:
        try:
            return runner(argv) or ""
        except Exception as e:  # noqa: BLE001
            log.warning("journal runner failed for %s: %s", service, e)
            return ""
    try:
        out = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return out.stdout or ""
    except Exception as e:  # noqa: BLE001
        log.warning("journalctl failed for %s: %s", service, e)
        return ""


def scan_journals(
    services: list[str],
    *,
    since: str = "15 minutes ago",
    runner=None,
) -> list[Match]:
    """Tail + scan each service journal. Returns a flat list of matches."""
    matches: list[Match] = []
    for svc in services:
        text = tail_journal(svc, since=since, runner=runner)
        for pat, line in scan_text(text, LOG_ANTI_PATTERNS):
            matches.append(Match(source=svc, pattern=pat, excerpt=line[:300]))
    return matches


def scan_tasks(store, *, since_secs: int = 900, now: int | None = None) -> list[Match]:
    """Scan recent state.db `tasks` rows for user-facing failure phrases.

    The bot's posted reply isn't persisted verbatim, so we scan the two
    closest user-facing fields we do store: `summary` (the one-line recap
    of the run) and `user_message`. Rows active within `since_secs`
    (default 15 min, matching the timer cadence) are considered."""
    now = int(time.time()) if now is None else now
    cutoff = now - since_secs
    matches: list[Match] = []
    with store._conn() as c:  # noqa: SLF001 — internal helper, same package
        rows = c.execute(
            """
            SELECT task_number, summary, user_message, last_active_at
            FROM tasks
            WHERE last_active_at >= ?
            ORDER BY last_active_at DESC
            """,
            (cutoff,),
        ).fetchall()
    for task_number, summary, user_message, _ in rows:
        blob = "\n".join(p for p in (summary, user_message) if p)
        for pat, line in scan_text(blob, SLACK_ANTI_PATTERNS):
            matches.append(
                Match(
                    source=f"state.db tasks (#{task_number})",
                    pattern=pat,
                    excerpt=line[:300],
                )
            )
    return matches


def build_alert(matches: list[Match]) -> str:
    """Render the matches into a Slack-ready alert message."""
    n = len(matches)
    services = sorted({m.source for m in matches})
    lines = [
        f":rotating_light: *Anti-pattern monitor* — {n} match"
        f"{'es' if n != 1 else ''} in the last 15 min.",
        f"Sources: {', '.join(services)}",
        "",
    ]
    # Show up to 8 excerpts so a noisy window doesn't blow up the post.
    for m in matches[:8]:
        lines.append(f"• [{m.source}] `{m.pattern}` — {m.excerpt}")
    if n > 8:
        lines.append(f"… and {n - 8} more.")
    lines.append("")
    lines.append(
        "*Investigate:* check the named service's journal "
        "(`journalctl -u <service> --since '20 min ago'`), confirm MCP "
        "loadout / venv deps / credential ACLs, then run "
        "`tools/preflight_smoke.sh`."
    )
    return "\n".join(lines)


def post_alert(
    text: str,
    *,
    channel: str | None,
    token: str | None,
    poster=None,
) -> bool:
    """Post `text` to `channel`. Refuses if the channel is missing or is
    the owner's DM. `poster` is an injection point for tests — a callable taking
    (channel, text, token) and returning a truthy value on success.

    Returns True if a post was made, False if it was refused/failed."""
    if not channel:
        log.error("TEST_ALERT_CHANNEL not set — refusing to post (won't fall back to DM)")
        return False
    if PRIMARY_DM and channel == PRIMARY_DM:
        log.error("alert channel resolves to the primary user's DM (%s) — refusing to post", PRIMARY_DM)
        return False
    if poster is not None:
        try:
            return bool(poster(channel, text, token))
        except Exception as e:  # noqa: BLE001
            log.exception("alert poster failed: %s", e)
            return False
    return _post_slack(channel, text, token)


def _post_slack(channel: str, text: str, token: str | None) -> bool:
    if not token:
        log.error("no Slack token available — cannot post alert")
        return False
    payload = json.dumps(
        {
            "channel": channel,
            "text": text,
            "unfurl_links": False,
            "unfurl_media": False,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if not data.get("ok"):
                log.error("slack post failed: %s", data)
                return False
            return True
    except urllib.error.URLError as e:
        log.exception("slack post crashed: %s", e)
        return False


def run_monitor(
    *,
    services: list[str] | None = None,
    since: str = "15 minutes ago",
    since_secs: int = 900,
    channel: str | None = None,
    token: str | None = None,
    journal_runner=None,
    store=None,
    poster=None,
    service_sweeper=None,
) -> int:
    """Single monitor fire. Returns the number of matches found (0 = clean).

    All external deps are injectable so the whole fire can be unit-tested."""
    services = services if services is not None else SERVICES
    # Box hygiene rides the same 15-minute fire: sweep /tmp + idle workspace
    # scrap, and turn LOW DISK into an alert instead of an ENOSPC surprise.
    # Best-effort; a hygiene failure never blocks the scan.
    hygiene_note = None
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import box_hygiene  # noqa: WPS433
        hy = box_hygiene.run()
        d = hy["disk_after"]
        log.info("hygiene: tmp -%s (%.0fMB) workspaces -%s (%.0fMB); disk %.1fGB free (%.1f%%)",
                 len(hy["tmp"]["removed"]), hy["tmp"]["freed_mb"],
                 len(hy["workspaces"]["removed"]), hy["workspaces"]["freed_mb"],
                 d["disk_free_gb"], d["disk_pct_free"])
        if d["disk_low"]:
            hygiene_note = (f"LOW DISK on this box: {d['disk_free_gb']} GB free "
                            f"({d['disk_pct_free']}%). Neo's shell dies at 0 — "
                            f"see `python3 tools/box_hygiene.py --dry-run` and du.")
    except Exception as e:  # noqa: BLE001
        log.warning("hygiene sweep failed: %s", e)
    # Hosted app services ride the same fire. systemd's Restart=always fires
    # on process EXIT, and the failure mode here is a HANG: active to systemd,
    # deaf to every caller. Only an outside caller asking on a timer catches
    # that, so the sweep probes each one, restarts the deaf, and reports both
    # the ones still down AND the ones a restart fixed.
    service_notes: list[tuple[str, str]] = []
    try:
        if str(Path(__file__).resolve().parent.parent) not in sys.path:  # neo.* lives at the repo root
            sys.path.append(str(Path(__file__).resolve().parent.parent))
        from neo.domain import app_service  # noqa: WPS433
        rows = service_sweeper() if service_sweeper else app_service.sweep()
        service_notes = app_service.sweep_findings(rows)
        log.info("service sweep: %s", ", ".join(
            f"{r['slug']}={r['state']}" for r in rows) or "no service apps")
    except Exception as e:  # noqa: BLE001
        log.warning("service sweep failed: %s", e)
    matches = scan_journals(services, since=since, runner=journal_runner)
    if hygiene_note:
        matches.append(Match(source="box", pattern="low_disk", excerpt=hygiene_note))
    for kind, note in service_notes:
        matches.append(Match(source="app-service", pattern=kind, excerpt=note))
    if store is not None:
        matches.extend(scan_tasks(store, since_secs=since_secs))
    if not matches:
        log.info("clean — no anti-patterns in last 15 min")
        return 0
    log.warning("%d anti-pattern match(es) found", len(matches))
    text = build_alert(matches)
    post_alert(text, channel=channel, token=token, poster=poster)
    return len(matches)


def _scan_stdin() -> int:
    """preflight reuse: scan stdin against the full pattern set. If any
    match, print the first matched pattern to stdout and exit 1; else exit
    0. Lets preflight_smoke.sh reuse this single source of truth instead of
    duplicating the pattern list in bash."""
    text = sys.stdin.read()
    hits = scan_text(text, LOG_ANTI_PATTERNS + SLACK_ANTI_PATTERNS)
    if hits:
        # Print the first matched pattern so the caller can name it.
        print(hits[0][0])
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Anti-pattern monitor")
    parser.add_argument(
        "--scan-stdin",
        action="store_true",
        help="scan stdin for anti-patterns; exit 1 + print first match if found",
    )
    parser.add_argument("--since", default="15 minutes ago")
    args = parser.parse_args(argv)

    if args.scan_stdin:
        return _scan_stdin()

    channel = os.environ.get("TEST_ALERT_CHANNEL")
    token = None
    if channel:
        try:
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            from neo.channels.slack import apps as _slack_apps  # noqa: PLC0415
            token = _slack_apps.working_bot_token(who="anti_pattern_monitor") or None
        except Exception as e:  # noqa: BLE001
            log.warning("anti_pattern_monitor: Slack app token unavailable: %s", type(e).__name__)

    store = None
    try:
        from neo.core.storage import Store  # noqa: PLC0415

        from neo.core import paths  # noqa: PLC0415

        store = Store.system(Path(paths.state_db_path()), reason="anti-pattern monitor")
    except Exception as e:  # noqa: BLE001
        log.warning("could not open state.db for task scan: %s", e)

    n = run_monitor(
        since=args.since,
        channel=channel,
        token=token,
        store=store,
    )
    # Exit 0 regardless of matches — the monitor's job is to alert, not to
    # fail the timer. A non-zero would mark the systemd unit failed and mask
    # the next fire.
    return 0 if n >= 0 else 1


if __name__ == "__main__":
    sys.exit(main())
