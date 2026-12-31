"""Regression test for triage's SLACK_PROMPT inheritance.

What this guards: the triage runner once spawned Claude with just its inline
PROMPT — no MCP_TOOL_ACCESS section, no PRE_PROVISIONED_IDENTITIES OAuth
fallback teaching. ToolSearch returned empty for every MCP keyword (consistent
subprocess-mode behavior), and without the fallback teaching the model
surrendered and posted "MCPs unreachable" to Slack, leaving the inbox
un-triaged.

The fix in triage.py passes the shared Slack system prompt as the
system-prompt suffix, so triage gets the same OAuth-fallback teaching that
bot.py and bg_task_runner.py already use.

Originally that suffix was the static ``SLACK_PROMPT`` constant;
it is the composed ``build_slack_prompt(user=<primary email>)`` (see the
comment above the tests). This file pins the contract both statically (the
run_claude call MUST include `--append-system-prompt`) and at runtime (the
composed value MUST still contain the MCP + identity blocks).
"""
from __future__ import annotations

import sys
from pathlib import Path


from neo.domain import meeting_scan  # noqa: E402  (a stub at the old path since E2 B8)
from neo.domain import triage  # noqa: E402
from neo.core.shared_prompts import SLACK_PROMPT, MCP_TOOL_ACCESS, PRE_PROVISIONED_IDENTITIES  # noqa: E402

# Per-service recipes moved from the always-on block into indexed
# PROCEDURE skills; the corpus is the inline block plus those bodies — what a
# turn that touches the service actually reads.
from neo.core.shared_prompts import tool_access_corpus as _tool_access_corpus  # noqa: E402
MCP_TOOL_ACCESS = _tool_access_corpus()
from neo.core.shared_prompts import MCP_TOOL_ACCESS as _MCP_INLINE  # noqa: E402  (the always-on block itself)
from neo.core.shared_prompts import SLACK_PROMPT as _SLACK_INLINE  # noqa: E402
SLACK_PROMPT = _SLACK_INLINE + MCP_TOOL_ACCESS


# "Unified response engine": triage stopped
# importing the static SLACK_PROMPT constant and switched to the composed
# build_slack_prompt(user=<primary email>). That is an UPGRADE, not a loss — the
# composed prompt is a strict superset (it still contains SECURITY_POLICY,
# MCP_TOOL_ACCESS and PRE_PROVISIONED_IDENTITIES verbatim, and adds the live
# Pacific-time header, confirm-before-acting, prior-work and the per-user
# skills section). ~54 KB -> ~180 KB. The tests below therefore pin the new
# call site AND, more importantly, verify at RUNTIME that the identity/MCP
# teaching genuinely reaches triage — a stronger guarantee than the old
# static string match, which could pass while the constant itself was gutted.


def test_triage_imports_composed_slack_prompt():
    """Static check: triage must import the composed prompt builder (not
    just inline its own truncated prompt)."""
    src = Path(__file__).resolve().parents[2].joinpath("neo/domain/triage.py").read_text()
    assert "from neo.core.shared_prompts import build_slack_prompt" in src, (
        "triage.py must import build_slack_prompt to inherit the shared "
        "MCP/identity teaching"
    )


def test_triage_passes_slack_prompt_to_run_claude():
    """The actual call site must wire the composed prompt into extra_flags
    so the spawned Claude sees the OAuth-fallback rule."""
    src = Path(__file__).resolve().parents[2].joinpath("neo/domain/triage.py").read_text()
    assert (
        'extra_flags=["--append-system-prompt", build_slack_prompt(user=_primary_email() or None)]' in src
    ), "triage.py must pass build_slack_prompt(user=<primary>) via extra_flags"


def test_triage_prompt_actually_carries_mcp_and_identity_teaching():
    """The point of the fix: whatever triage appends MUST carry
    the MCP tool-access rules and the pre-provisioned-identity/OAuth
    fallback teaching. Verified on the composed value, not on source text,
    so this fails if a section is ever dropped from the composition.

    Identity correctness matters here specifically: triage runs unattended
    and drafts mail as the primary user, so it must never lose the block that tells it
    whose credentials it is holding.
    """
    from neo.core.shared_prompts import build_slack_prompt, SECURITY_POLICY

    composed = build_slack_prompt(user=None)
    assert SECURITY_POLICY in composed
    assert _MCP_INLINE in composed
    assert PRE_PROVISIONED_IDENTITIES in composed
    # Superset of the legacy constant's teaching, never a subset.
    assert len(composed) >= len(_SLACK_INLINE)


def test_slack_prompt_has_never_surrender_rule():
    """The CRITICAL FALLBACK RULE we added — model must never
    report 'MCPs unreachable' on ToolSearch empty; must fall through to
    the OAuth path."""
    # Case-insensitive — the literal phrase has wandered between
    # "never surrender" / "Never surrender" as the prompt evolves.
    body_lower = MCP_TOOL_ACCESS.lower()
    needles = [
        "never surrender",
        "toolsearch returns 0 results",
        "do not report",
        "oauth-token bash pattern",
    ]
    for n in needles:
        assert n in body_lower, (
            f"MCP_TOOL_ACCESS lost the never-surrender directive: {n!r}"
        )


def test_oauth_fallback_path_is_described_in_identities():
    """The fallback the never-surrender rule points at must actually exist
    in PRE_PROVISIONED_IDENTITIES — concrete OAuth pattern, not abstract."""
    from neo.core import shared_prompts as _sp
    render = getattr(_sp, "render_pre_provisioned", None)
    block = PRE_PROVISIONED_IDENTITIES if render is None else render([{
        "email": "alex@example.com", "token_file": "oauth_tokens.json",
        "primary": True}])
    assert "oauth_tokens.json" in block
    # The recipe reads through the service: it opens no token file itself.
    assert "GoogleKey" in block and "refresh_token" not in block
    assert "build" in block  # googleapiclient.discovery.build


# ---------------------------------------------------------------------------
# --meetings-only: the Sunday-evening scan
# ---------------------------------------------------------------------------
#
# The meeting-prep scan lived only inside weekday triage, so weekend meetings
# became one burst at 8:07 AM Monday and Monday-morning briefs were minted
# minutes before their meetings. meetings_only() is the Sunday timer's entry:
# JUST the scan — no inbox triage, no Slack post, no brain spawn, no gate.

def test_meetings_only_runs_scan_and_nothing_else(monkeypatch):
    from neo.domain import triage
    calls = []
    monkeypatch.setattr(triage, "_maybe_scan_meeting_tasks",
                        lambda force=False: calls.append(("scan", force)))
    monkeypatch.setattr(triage, "_post_slack",
                        lambda *a, **k: calls.append(("slack",)))
    monkeypatch.setattr(triage, "run_claude",
                        lambda *a, **k: calls.append(("spawn",)))
    rc = triage.meetings_only()
    assert rc == 0
    assert calls == [("scan", True)], (
        "meetings_only must run the scan FORCED (bypassing the once-a-day "
        "guard) and touch nothing else — no Slack, no brain"
    )


def test_meetings_only_flag_is_wired():
    src = (Path(__file__).resolve().parents[2] / "neo/domain/triage.py").read_text()
    assert "--meetings-only" in src
    assert "sys.exit(meetings_only())" in src


def test_calendar_scan_runs_seven_days_a_week_not_on_a_weekly_timer():
    """The scan must NOT hang off any day-of-week schedule.

    The scan used to ride the email-triage timer, which is weekdays only. New
    tasks are only minted once a meeting is inside a 36-hour window, so a
    Monday 8am meeting became eligible ~Saturday 8pm with nothing running to
    notice -- the task appeared on Monday morning and its prep brief landed
    under an hour before the meeting, every week.

    The first fix was an `OnCalendar=Sun ... 17:07` unit. That was wrong for
    the same class of reason: a single weekly instant still misses anything
    booked after it, hardcodes a day that is wrong on a holiday or a shifted
    week, and needed two entries to survive DST. Both units are deleted.

    It now runs from `neo.web.automations meetings` -- every 15 min, 7 days a
    week, already the owner of the meeting lifecycle.
    """
    d = Path(__file__).resolve().parents[1]
    assert not (d / "echo-meeting-scan.service").exists(), (
        "the weekly unit is deleted; the scan is not schedule-specific"
    )
    assert not (d / "echo-meeting-scan.timer").exists()

    # the scan has ONE home, and it does not need Slack (triage once did
    # os.environ["SLACK_BOT_TOKEN"] at import, which would crash the
    # automations subprocess)
    #
    # Read the source off the IMPORTED module, not (d / "meeting_scan.py"):
    # since the E2 B8 move the old flat path held only a re-export stub, and
    # every assertion below would then pass over a file with none of this in
    # it -- a vacuous green, which is worse than a red. __file__ follows the
    # move.
    scan_src = Path(meeting_scan.__file__).read_text()
    assert "def scan_and_create_meeting_tasks(" in scan_src
    assert "import zoneinfo" in scan_src, (
        "the extraction once dropped this and silently parsed every "
        "non-UTC meeting as UTC"
    )
    # BEHAVIOURAL, not a text grep: the automations subprocess imports this
    # without any Slack env, so a fresh interpreter with SLACK_BOT_TOKEN
    # unset must import it cleanly (importing triage there raises KeyError).
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "SLACK_BOT_TOKEN"}
    r = subprocess.run(
        [sys.executable, "-c",
         "from neo.domain import meeting_scan as m; "
         "assert m.scan_and_create_meeting_tasks; print('ok')"],
        capture_output=True, text=True, env=env, timeout=60, cwd=str(d.parent),
    )
    assert r.returncode == 0 and "ok" in r.stdout, (
        f"meeting_scan must import with no Slack env: {r.stderr[-400:]}"
    )

    # the 7-day poll calls it, BEFORE the lifecycle so a newly-eligible
    # meeting gets its task and its brief in the same pass
    auto = (d.parent / "neo" / "web" / "automations.py").read_text()
    assert "scan_and_create_meeting_tasks(store)" in auto
    # ...and OBSERVABLY: automations configures no logging, so a log.info from
    # the scan is dropped and a successful run leaves no trace in
    # data/automations.log. It must print, and the scan must return counts.
    assert "calendar scan " in auto and "print(" in auto
    assert "counts['created']" in auto, "the poll must report what the scan did"
    assert "return {\"created\": created" in scan_src, (
        "the scan must RETURN counts, not only log them"
    )
    assert auto.index("scan_and_create_meeting_tasks(store)") < \
        auto.index("process_meetings(store, runner, build_slack_prompt)"), \
        "reconcile the calendar before driving the lifecycle"

    # and the Mon-Fri job must NOT drive it any more
    triage_src = (d.parent / "neo/domain/triage.py").read_text()
    body = triage_src[triage_src.index("def main("):]
    assert "_maybe_scan_meeting_tasks()" not in body, (
        "triage's Mon..Fri timer must no longer own the scan schedule"
    )


def test_no_day_of_week_hardcoding_survives_anywhere():
    """Guard against the pattern coming back in any form."""
    d = Path(__file__).resolve().parents[1]
    # meeting_scan moved to neo/domain (E2 B8) -- read it off the imported
    # module so this guard follows the file instead of auditing its stub.
    # triage.py (neo/domain since S2) is still read by path; it cannot be
    # imported here for its source, because importing it needs Slack env.
    sources = {
        "meeting_scan.py": Path(meeting_scan.__file__).read_text(),
        "triage.py": (d.parent / "neo/domain/triage.py").read_text(),
    }
    for name, src in sources.items():
        code = "\n".join(
            ln for ln in src.splitlines()
            if not ln.lstrip().startswith("#")
        )
        for bad in ("weekday() == 6", "OnCalendar=Sun", "isoweekday() == 7"):
            assert bad not in code, f"{name} reintroduced a day-of-week gate: {bad}"
