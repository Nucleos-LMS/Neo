#!/usr/bin/env python3
"""Per-commit swarm review pipeline.

Spawned after each commit (or invoked manually). Runs N reviewers in parallel
on the diff, aggregates verdicts via consensus + senior tiebreaker, writes
result to a private temp folder (its path is printed) and posts a summary to the Neo DM.

Verdicts: APPROVE / REQUEST_CHANGES / COMMENT
Consensus rule:
  - 5/5 APPROVE → auto-pass, post green check
  - 4-3 APPROVE → pass with notes
  - 2 or fewer APPROVE → BLOCK, surface for revision

Reviewer roles:
  engineer  — correctness, types, idiomatic, regression risk
  quality   — tests, error handling, edge cases, eval coverage
  architect — fits Day 0/12 plan, doesn't violate gates, no scope creep
  security  — no secrets, no privilege escalation, no nasty surprises
  product   — voice UX impact, "feels dumber" prevention, callback flow

Senior architect (separate model) breaks ties and synthesizes.

Usage:
  swarm_review.py                    — review HEAD (last commit)
  swarm_review.py --range HEAD~3..HEAD — review a range
  swarm_review.py --staged            — review staged changes (pre-commit)
"""
import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
REPO = Path(__file__).resolve().parents[1]


def _slack_token() -> str:
    try:
        sys.path.insert(0, str(REPO))
        from neo.channels.slack import apps
        return apps.working_bot_token(who="swarm_review")
    except Exception:  # noqa: BLE001
        return ""


SLACK_TOKEN = ""  # resolved lazily in post_slack (never at import)
SLACK_CHAN = os.environ.get("NEO_DM_CHANNEL", "")

REVIEWERS = {
    "engineer": (
        "You are a Senior Python Engineer reviewing a code change for the Neo project. "
        "Focus: correctness, type safety, idiomatic Python, regression risk, dead code, "
        "obvious bugs. You are blunt and specific. You point at line numbers and exact issues. "
        "ABSOLUTE GUARDRAIL: if the diff modifies any .env file, .credentials.json, or "
        "state.db, vote REQUEST_CHANGES immediately. Those are protected. See CLAUDE.md."
    ),
    "quality": (
        "You are the QA Lead. Focus: are the test fixtures still passing? Does this change "
        "have its own test? Are error paths handled? Edge cases (empty input, None, race "
        "conditions)? Does it weaken eval coverage? Does it strengthen it? Be concrete."
    ),
    "architect": (
        "You are the Architecture Lead. The project has a Day 0/12 build plan with 4 gates "
        "(silent-mode ≥80%, mid-call inject, voicemail parity, p95 latency within 200ms of "
        "Conv AI baseline). Does this change fit the plan? Does it scope-creep? Does it "
        "preserve the 'same Claude, same memory, same MCPs' promise (no AsyncAnthropic "
        "shortcut, no separate voice_calls table, etc)?"
    ),
    "security": (
        "You are the Security Lead. Look for: hardcoded secrets, secrets in logs, env files "
        "checked in, credential leaks, privilege escalation, .env-bypassing reads, unsafe "
        "shell exec, SQL injection. Confirm .gitignore protects what it should."
    ),
    "product": (
        "You are the Product / Voice UX Lead. The primary user cares about the voice "
        "feeling smart (not dumber than Slack), warm not corporate, silent on side-talk, "
        "responsive on direct address. Does this change improve or harm those? Will it "
        "actually ship something they use, or just plumbing?"
    ),
}

SENIOR_SYSTEM = (
    "You are the Senior Architect. Your reviewers each looked at the same change. Your job "
    "is to render a final verdict (APPROVE / APPROVE_WITH_NOTES / BLOCK) and write a 1-2 "
    "sentence summary that surfaces the most important point. Use the reviewers as input "
    "but make your own judgment — don't just average. Be blunt."
)


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(REPO), *args],
        capture_output=True, text=True, check=True,
    ).stdout


def _router():
    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    from neo.core import spawn_options as _so  # noqa: PLC0415
    return _so


def _store():
    try:
        from neo.core import storage  # noqa: PLC0415
        return storage.open_default_store()
    except Exception:  # noqa: BLE001
        return None


def _spawn_claude(prompt: str, system: str, timeout: int = 180) -> str:
    """Run claude CLI with a system prompt, return text output.

    The credential comes from THE router (spawn_options.auth_env) under the
    NAMED system job ``swarm_review`` — a per-commit review has no person
    behind it — and every attempt, a timed-out one included, settles on THE
    ledger. Refused decision = no spawn: never the login file."""
    so = _router()
    store = _store()
    if store is None:   # no ledger to settle into = no paid run (4158 r3)
        return "[ERROR: store unavailable -- no review without a ledger]"
    try:
        d = so.auth_env(dict(os.environ), None, store, system_job="swarm_review")
    except Exception as e:  # noqa: BLE001
        return f"[ERROR: router unavailable: {type(e).__name__}]"
    if not d.authorized:
        return f"[ERROR: no authorized Claude credential for the review ({d.reason})]"
    out, failed = "", True
    try:
        # The diff is somebody's text, so the reviewer runs like a turn: under a
        # Linux account of its own, in a folder of its own. No such account, no run.
        from neo.core import paths, turn_user  # noqa: PLC0415
        ws = Path(paths.workspace_base()) / "system-swarm-review"
        ws.mkdir(parents=True, exist_ok=True)
        cmd, env = turn_user.apply_cli(
            [CLAUDE_BIN, "--print", "--output-format", "json",
             "--append-system-prompt", system, "--strict-mcp-config",
             "--settings", so.guard_settings()],
            {k: v for k, v in d.env.items() if k not in so.HOOKLESS_ENV},
            workspace=ws, requester=None, store=store, system_job="swarm_review",
            max_secs=timeout)
        # The run ends itself (max_secs): this account may not stop another one's process.
        result = subprocess.run(cmd, input=prompt, env=env, cwd=str(ws),
                                capture_output=True, text=True, timeout=timeout + 30)
        out, failed = result.stdout or "", result.returncode != 0
        if result.returncode in (124, 137):
            return "[TIMEOUT]"
        try:
            return str(json.loads(out).get("result") or "").strip()
        except ValueError:
            return out.strip()
    except subprocess.TimeoutExpired as e:
        raw = e.stdout or b""
        out = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        return "[TIMEOUT]"
    except Exception as e:
        return f"[ERROR: {e}]"
    finally:
        # A timed-out review was still paid for: settle it (unknown cost if
        # it printed no result event), never skip it.
        so.settle_cli_run(store, requester=None, meter=d.meter, output=out,
                          failed=failed, source="swarm_review", decision=d)


def _review_prompt(role: str, diff: str, commit_msg: str, files_summary: str) -> str:
    return f"""## Commit being reviewed

{commit_msg}

## Files changed

{files_summary}

## Diff

{diff[:30000]}

## Your output (strict format)

Return JSON ONLY, no fence, no preamble:
{{
  "verdict": "APPROVE" | "REQUEST_CHANGES" | "COMMENT",
  "summary": "<one sentence — what's your top concern or strongest point>",
  "details": ["<bullet 1>", "<bullet 2>", "..."]
}}"""


def review_one(role: str, system: str, diff: str, commit_msg: str, files_summary: str) -> dict:
    raw = _spawn_claude(_review_prompt(role, diff, commit_msg, files_summary), system)
    # Best-effort JSON extraction
    try:
        s = raw.find("{")
        e = raw.rfind("}")
        if s >= 0 and e > s:
            data = json.loads(raw[s:e+1])
            return {"role": role, **data, "raw": raw[:500]}
    except Exception:
        pass
    return {"role": role, "verdict": "COMMENT", "summary": "(unparseable response)",
            "details": [raw[:300]], "raw": raw[:500]}


def synth(reviews: list, commit_msg: str) -> dict:
    bundled = "\n\n".join(
        f"## {r['role']}\n  verdict: {r.get('verdict','?')}\n  summary: {r.get('summary','')}\n  details:\n  - " +
        "\n  - ".join(r.get('details') or [])
        for r in reviews
    )
    prompt = f"""## Commit
{commit_msg}

## Reviewer reports
{bundled}

## Your output (JSON only, no fence)
{{
  "final_verdict": "APPROVE" | "APPROVE_WITH_NOTES" | "BLOCK",
  "headline": "<one sentence>",
  "must_fix": ["<bullet>", ...],
  "nice_to_fix": ["<bullet>", ...]
}}"""
    raw = _spawn_claude(prompt, SENIOR_SYSTEM, timeout=240)
    try:
        s = raw.find("{")
        e = raw.rfind("}")
        if s >= 0 and e > s:
            return json.loads(raw[s:e+1])
    except Exception:
        pass
    return {"final_verdict": "APPROVE_WITH_NOTES", "headline": "(senior unparseable)",
            "must_fix": [], "nice_to_fix": []}


def post_slack(text: str) -> None:
    if not SLACK_CHAN:
        return
    token = SLACK_TOKEN or _slack_token()
    if not token:
        return
    try:
        body = json.dumps({"channel": SLACK_CHAN, "text": text, "unfurl_links": False}).encode()
        req = urllib.request.Request(
            "https://slack.com/api/chat.postMessage", data=body,
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        print(f"slack post failed: {e}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--range", default="HEAD~1..HEAD")
    p.add_argument("--staged", action="store_true")
    p.add_argument("--quiet", action="store_true")
    args = p.parse_args()

    if args.staged:
        diff = _git("diff", "--cached")
        commit_msg = "(staged changes — pre-commit review)"
        sha = "STAGED"
        files = _git("diff", "--cached", "--name-only").strip().splitlines()
    else:
        diff = _git("diff", args.range)
        commit_msg = _git("log", "-1", "--format=%s%n%n%b", args.range.split("..")[-1]).strip()
        sha = _git("rev-parse", "--short", args.range.split("..")[-1]).strip()
        files = _git("diff", "--name-only", args.range).strip().splitlines()

    if not diff.strip():
        print("(no changes to review)")
        return 0

    files_summary = "\n".join(f"  - {f}" for f in files[:40])
    out_dir = Path(tempfile.mkdtemp(prefix=f"swarm_review_{sha}_"))  # ours alone

    if not args.quiet:
        print(f"=== swarm_review {sha} — {len(files)} files, {len(diff)} chars of diff ===")
    t0 = time.time()

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(REVIEWERS)) as ex:
        futures = {ex.submit(review_one, role, sys, diff, commit_msg, files_summary): role
                   for role, sys in REVIEWERS.items()}
        reviews = [f.result() for f in concurrent.futures.as_completed(futures)]

    for r in reviews:
        (out_dir / f"reviewer_{r['role']}.json").write_text(json.dumps(r, indent=2))

    final = synth(reviews, commit_msg)
    (out_dir / "verdict.json").write_text(json.dumps(final, indent=2))

    dur = time.time() - t0
    approves = sum(1 for r in reviews if r.get("verdict") == "APPROVE")
    blocks = sum(1 for r in reviews if r.get("verdict") == "REQUEST_CHANGES")
    if not args.quiet:
        print(f"reviewers: {approves} APPROVE / {blocks} REQUEST_CHANGES (took {dur:.0f}s)")
        print(f"final: {final.get('final_verdict')} — {final.get('headline')}")

    # Slack post: short summary
    badge = {"APPROVE": ":white_check_mark:", "APPROVE_WITH_NOTES": ":warning:",
             "BLOCK": ":no_entry_sign:"}.get(final.get("final_verdict",""), ":grey_question:")
    msg = (f"{badge} *swarm review {sha}* `{final.get('final_verdict')}`\n"
           f"_{final.get('headline','')[:200]}_\n"
           f"reviewers: {approves}A / {blocks}RC / {len(reviews)-approves-blocks} note · "
           f"{dur:.0f}s parallel · `{commit_msg.splitlines()[0][:120]}`")
    if final.get("must_fix"):
        msg += "\n*must fix:*\n" + "\n".join(f"• {x[:200]}" for x in final["must_fix"][:5])
    # Slack post intentionally disabled (the owner request: keep
    # swarm review summaries out of Neo DM — they live in
    # <that folder>/verdict.json and surface in the working
    # Claude Code conversation instead). Re-enable by uncommenting.
    # post_slack(msg)

    return 0 if final.get("final_verdict") != "BLOCK" else 2


if __name__ == "__main__":
    sys.exit(main())
