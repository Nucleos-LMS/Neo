#!/usr/bin/env python3
"""release_qa.py — pre-deploy gate that runs tools/RELEASE_QA.md.

Reads the markdown checklist, runs each `required` row through pytest
(per-component, with the same venv layout the dev gate uses), then
prints a section-by-section + overall green/red summary.

The script is HERMETIC by design:
  - No new credentials or tokens are required to run it.
  - No live Slack / Twilio / Anthropic call happens unless the row's
    underlying pytest fixture itself reaches one (none in the default
    checklist do — they're all mock-leafs).
  - When a Slack app is connected + NEO_QA_CHANNEL is set, the summary is
    posted to that channel for the audit trail. Without them, the
    runner is silent on Slack — that's the CI default.

Exit codes:
  0  every required row passed (or the run was PREFLIGHT_BYPASS'd)
  1  one or more required rows failed
  2  the checklist itself is malformed (parse error / unknown component)

Usage:
  python3 tools/release_qa.py                      # run everything
  python3 tools/release_qa.py --section Voice      # one section
  python3 tools/release_qa.py --dry-run            # parse + print, don't run
  python3 tools/release_qa.py --json               # machine-readable
  PREFLIGHT_BYPASS=1 python3 tools/release_qa.py   # emergency override

Env vars:
  RELEASE_QA_CHECKLIST     path to RELEASE_QA.md  (default: alongside this file)
  RELEASE_QA_PYTEST        pytest invocation         (default: python3 -m pytest)
  RELEASE_QA_TIMEOUT_SEC   per-row pytest timeout    (default: 180)
  RELEASE_QA_NEO_DIR       neo/ dir                  (default: repo/neo)
  RELEASE_QA_VOICE_DIR     voice channel dir         (default: repo/neo/channels/voice)
  RELEASE_QA_BYPASS_LOG    bypass-log path           (default: tools/.release_qa_bypasses.log)
  PREFLIGHT_BYPASS         "1" -> red rows do not block (audit trail)
  (the org's Slack app)    for posting the summary to Slack (no env token needed)
  NEO_QA_CHANNEL      target channel id (e.g. C0...)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
DEFAULT_CHECKLIST = HERE / "RELEASE_QA.md"
DEFAULT_BYPASS_LOG = HERE / ".release_qa_bypasses.log"


@dataclass
class Row:
    """One row of the checklist."""
    section: str
    scenario: str
    expected: str
    fixture: str
    status: str  # "required" | "skip"

    # Filled in after pytest runs:
    ran: bool = False
    passed: Optional[bool] = None
    duration_sec: float = 0.0
    detail: str = ""

    @property
    def component(self) -> str:
        """Either 'voice' or 'neo'."""
        return self.fixture.split("::", 1)[0]

    @property
    def pytest_target(self) -> str:
        """Everything after the component prefix — what pytest takes."""
        return self.fixture.split("::", 1)[1] if "::" in self.fixture else ""


# ---------------------------------------------------------------------------
# Markdown parser
# ---------------------------------------------------------------------------


_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$")
_ROW_RE = re.compile(r"^\|\s*(.+?)\s*\|\s*(.+?)\s*\|\s*(.+?)\s*\|\s*(.+?)\s*\|\s*$")
# Header / separator detection — these are also `|`-bounded, so the row
# regex would happily eat them; we filter by cell content.
_HEADER_CELLS = {"scenario", "expected behavior", "fixture", "status"}
_SEPARATOR_RE = re.compile(r"^\|[\s:-]+\|[\s:-]+\|[\s:-]+\|[\s:-]+\|\s*$")


def parse_checklist(path: Path) -> list[Row]:
    """Parse RELEASE_QA.md into a flat list of Row objects.

    Sections are `## <name>` headings. Rows are 4-column pipe-tables.
    Skips header rows ("| Scenario | Expected | ... |"), separator
    rows ("|---|---|"), and the in-document gap matrix that sits in an
    HTML comment.
    """
    if not path.exists():
        raise FileNotFoundError(f"checklist not found at {path}")
    rows: list[Row] = []
    section = "(unsectioned)"
    in_html_comment = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip()
        # Skip everything inside `<!-- ... -->` so the gap matrix in the
        # file header doesn't get parsed as a row.
        if "<!--" in line and "-->" not in line:
            in_html_comment = True
            continue
        if in_html_comment:
            if "-->" in line:
                in_html_comment = False
            continue
        if "<!--" in line and "-->" in line:
            continue

        m_section = _SECTION_RE.match(line)
        if m_section:
            section = m_section.group(1).strip()
            continue

        if _SEPARATOR_RE.match(line):
            continue

        m_row = _ROW_RE.match(line)
        if not m_row:
            continue
        scenario, expected, fixture, status = (g.strip() for g in m_row.groups())
        if scenario.lower() in _HEADER_CELLS:
            continue
        if not fixture:
            continue
        rows.append(Row(
            section=section, scenario=scenario, expected=expected,
            fixture=fixture, status=status.lower(),
        ))
    return rows


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def _component_cwd(component: str) -> Path:
    """Map a fixture's component prefix to the dir pytest must run in."""
    if component == "voice":
        return Path(os.environ.get("RELEASE_QA_VOICE_DIR", REPO / "neo" / "channels" / "voice"))
    if component == "neo":
        return Path(os.environ.get("RELEASE_QA_NEO_DIR", REPO / "neo"))
    raise ValueError(
        f"unknown component {component!r} (must be voice or neo)"
    )


def _pytest_cmd(row: Row) -> list[str]:
    base = os.environ.get("RELEASE_QA_PYTEST", f"{sys.executable} -m pytest")
    target = row.pytest_target
    # Quote the target as-is — pytest accepts `<path>::<name>` directly.
    return base.split() + [target, "-q", "--tb=short", "--no-header", "-p", "no:cacheprovider"]


def run_row(row: Row, *, timeout_sec: int) -> Row:
    """Invoke pytest for one row, populate the Row's ran/passed/detail fields."""
    if row.status != "required":
        row.ran = False
        row.passed = None
        row.detail = f"status={row.status}"
        return row
    if not row.pytest_target:
        row.ran = False
        row.passed = False
        row.detail = "fixture column had no pytest target after component prefix"
        return row
    cwd = _component_cwd(row.component)
    if not cwd.exists():
        row.ran = False
        row.passed = False
        row.detail = f"component dir not found: {cwd}"
        return row

    cmd = _pytest_cmd(row)
    start = time.monotonic()
    env = dict(os.environ)
    env.setdefault("CI_MODE", "1")
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd), env=env,
            capture_output=True, text=True, timeout=timeout_sec,
        )
        row.ran = True
        row.passed = proc.returncode == 0
        if not row.passed:
            # Keep the failure tail short; pytest's `-q --tb=short` is
            # already compact, but very chatty fixtures can still flood.
            tail = "\n".join((proc.stdout + proc.stderr).strip().splitlines()[-15:])
            row.detail = tail or f"pytest exited {proc.returncode}"
        else:
            row.detail = "ok"
    except subprocess.TimeoutExpired:
        row.ran = True
        row.passed = False
        row.detail = f"timed out after {timeout_sec}s"
    except FileNotFoundError as e:
        row.ran = False
        row.passed = False
        row.detail = f"pytest command not found: {e}"
    finally:
        row.duration_sec = time.monotonic() - start
    return row


# ---------------------------------------------------------------------------
# Reporter
# ---------------------------------------------------------------------------


def section_score(rows: list[Row]) -> tuple[int, int, int]:
    """Return (passed, total_required, skipped) for one section."""
    required = [r for r in rows if r.status == "required"]
    skipped = [r for r in rows if r.status != "required"]
    passed = sum(1 for r in required if r.passed)
    return passed, len(required), len(skipped)


def render_text_summary(rows: list[Row], *, dry_run: bool = False) -> tuple[str, bool]:
    """Build the human-readable summary block; return (text, overall_ok)."""
    sections: dict[str, list[Row]] = {}
    for r in rows:
        sections.setdefault(r.section, []).append(r)

    out: list[str] = []
    out.append("Release QA " + ("(dry-run)" if dry_run else "results"))
    out.append("")
    overall_passed = 0
    overall_required = 0
    overall_skipped = 0
    all_required_pass = True
    for section, rs in sections.items():
        p, total, skipped = section_score(rs)
        overall_passed += p
        overall_required += total
        overall_skipped += skipped
        if total and p < total:
            all_required_pass = False
        if dry_run:
            mark = ""
        else:
            mark = "OK" if p == total else "FAIL"
        skip_tail = f"  ({skipped} skip)" if skipped else ""
        out.append(f"  {section:<22} {p}/{total} {mark}{skip_tail}".rstrip())
        if not dry_run:
            for r in rs:
                if r.status != "required":
                    out.append(f"    - skip   {r.scenario}  [{r.fixture}]")
                    continue
                tag = "PASS" if r.passed else "FAIL"
                line = f"    - {tag:<6} {r.scenario}  ({r.duration_sec:.1f}s)"
                out.append(line)
                if not r.passed and r.detail:
                    for d in r.detail.splitlines():
                        out.append(f"        {d}")
        out.append("")
    out.append("-" * 50)
    if dry_run:
        overall_mark = ""
    else:
        overall_mark = "OK" if all_required_pass else "FAIL"
    out.append(
        f"  Overall: {overall_passed}/{overall_required} {overall_mark}".rstrip()
        + (f"  ({overall_skipped} skip)" if overall_skipped else "")
    )
    return "\n".join(out), all_required_pass


def render_compact_summary(rows: list[Row]) -> str:
    """One-line section roll-up matching the ticket's example output."""
    sections: dict[str, list[Row]] = {}
    for r in rows:
        sections.setdefault(r.section, []).append(r)
    parts: list[str] = []
    for section, rs in sections.items():
        p, total, _ = section_score(rs)
        parts.append(f"{p}/{total} {section.lower().split()[0]}")
    overall_p = sum(section_score(rs)[0] for rs in sections.values())
    overall_t = sum(section_score(rs)[1] for rs in sections.values())
    parts.append(f"{overall_p}/{overall_t} OVERALL")
    return " · ".join(parts)


# ---------------------------------------------------------------------------
# Bypass-log
# ---------------------------------------------------------------------------


def append_bypass_entries(rows: list[Row], *, log_path: Path) -> int:
    """Write one line per failed-required row to the bypass log.

    Returns the count of entries written. The log is append-only — the
    NEXT release-qa run scans it to emit the yellow-warning summary
    section.
    """
    failed = [r for r in rows if r.status == "required" and r.passed is False]
    if not failed:
        return 0
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    with log_path.open("a", encoding="utf-8") as f:
        for r in failed:
            f.write(
                json.dumps({
                    "ts": ts, "section": r.section, "scenario": r.scenario,
                    "fixture": r.fixture, "detail_tail": r.detail[-200:],
                }) + "\n"
            )
    return len(failed)


def read_pending_bypasses(log_path: Path) -> list[dict]:
    """Return all bypass entries from the log so the next run can show them."""
    if not log_path.exists():
        return []
    out: list[dict] = []
    for raw in log_path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            out.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return out


# ---------------------------------------------------------------------------
# Slack audit-trail post
# ---------------------------------------------------------------------------


def post_to_slack(*, text: str, channel: str, token: str) -> bool:
    """Post the summary to Slack. Returns True on ok=True.

    No-ops (returns False) when either credential is missing — that's
    the CI default. Failures here MUST NOT block the gate.
    """
    if not token or not channel:
        return False
    payload = json.dumps({
        "channel": channel, "text": text,
        "unfurl_links": False, "unfurl_media": False,
    }).encode()
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage", data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }, method="POST",
    )
    try:
        body = urllib.request.urlopen(req, timeout=10).read()
        return json.loads(body or b"{}").get("ok", False)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--checklist",
        default=os.environ.get("RELEASE_QA_CHECKLIST", str(DEFAULT_CHECKLIST)),
        help="path to RELEASE_QA.md (default: alongside this script)",
    )
    parser.add_argument("--section", help="run only one section by name")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="parse + print the checklist without invoking pytest",
    )
    parser.add_argument(
        "--json", action="store_true", dest="emit_json",
        help="emit machine-readable JSON instead of the human summary",
    )
    parser.add_argument(
        "--timeout", type=int,
        default=int(os.environ.get("RELEASE_QA_TIMEOUT_SEC", "180")),
        help="per-row pytest timeout in seconds",
    )
    args = parser.parse_args(argv)

    checklist_path = Path(args.checklist)
    try:
        rows = parse_checklist(checklist_path)
    except FileNotFoundError as e:
        print(f"release_qa: {e}", file=sys.stderr)
        return 2

    if args.section:
        rows = [r for r in rows if r.section == args.section]
        if not rows:
            print(
                f"release_qa: no rows in section {args.section!r}",
                file=sys.stderr,
            )
            return 2

    if not args.dry_run:
        for r in rows:
            run_row(r, timeout_sec=args.timeout)

    text, ok = render_text_summary(rows, dry_run=args.dry_run)
    compact = render_compact_summary(rows)

    if args.emit_json:
        out = {
            "ok": ok,
            "compact": compact,
            "rows": [
                {
                    "section": r.section, "scenario": r.scenario,
                    "fixture": r.fixture, "status": r.status,
                    "ran": r.ran, "passed": r.passed,
                    "duration_sec": round(r.duration_sec, 2),
                    "detail": r.detail,
                }
                for r in rows
            ],
        }
        print(json.dumps(out, indent=2))
    else:
        print(text)
        print()
        print(compact)
        # Surface pending bypasses from the prior run as a yellow warning
        # block so a previous emergency push doesn't get forgotten.
        bypass_log = Path(os.environ.get("RELEASE_QA_BYPASS_LOG", str(DEFAULT_BYPASS_LOG)))
        pending = read_pending_bypasses(bypass_log)
        if pending:
            print()
            print(f"WARNING: {len(pending)} unresolved release-qa bypass(es) in {bypass_log}:")
            for b in pending[-5:]:
                ago_min = int((time.time() - b.get("ts", 0)) / 60)
                print(f"  - {b.get('section','?')} :: {b.get('scenario','?')}  ({ago_min}m ago)")

    # --dry-run is for parsing/diagnostics only and must always exit 0
    # even though no rows have been executed.
    if args.dry_run:
        return 0

    # PREFLIGHT_BYPASS escape: emit the audit log entry, post the
    # summary, and return 0 so the push can complete.  The NEXT run
    # surfaces the bypass.
    if not ok and os.environ.get("PREFLIGHT_BYPASS") == "1":
        bypass_log = Path(os.environ.get("RELEASE_QA_BYPASS_LOG", str(DEFAULT_BYPASS_LOG)))
        n = append_bypass_entries(rows, log_path=bypass_log)
        if not args.emit_json:
            print(
                f"PREFLIGHT_BYPASS=1 set; logged {n} bypass(es) to {bypass_log}; "
                "returning 0 (next run will surface them)"
            )
        ok = True

    # Audit-trail Slack post (best effort, never blocks the gate).
    channel = os.environ.get("NEO_QA_CHANNEL", "")
    token = _slack_token() if channel else ""
    if token and channel:
        post_to_slack(text=text, channel=channel, token=token)

    return 0 if ok else 1


def _slack_token() -> str:
    """The org's working Slack app token ('' = none; the post is skipped)."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from neo.channels.slack import apps
        return apps.working_bot_token(who="release_qa summary")
    except Exception:  # noqa: BLE001 - audit post is best effort
        return ""


if __name__ == "__main__":
    sys.exit(main())
