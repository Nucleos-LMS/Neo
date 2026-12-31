"""Measure replies that say a detached job is running when it is not.

Turns told Avery "retrying every 30s" about a
job that had exited 127, and "building now" about one that never got a job
dir or a process. The launcher now proves a start (tools/detach.py start
check + ``--wait-start``) and the prompt says QUEUED until status shows
alive. This module is the MEASUREMENT half: after a turn, find job names the
reply claims are running/building and check them against the job's own
state. A false claim is LOGGED as a metric line -- the reply is never
changed, so this can ship before anyone trusts it.

AUDIT-ONLY: ``audit`` never raises and never alters the reply.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

log = logging.getLogger("detach_honesty")

JOBS_DIRNAME = ".echo-jobs"
METRIC = "metric detach_claim_unverified"

# "running" in the present tense of work. "queued" is the honest word and is
# never a claim; "not running" / "isn't running" are negations.
_CLAIM = re.compile(
    r"\b(running|building|retrying|in progress|kicked off|underway|under way|"
    r"is now live|started|working on it)\b", re.I)
_NEGATED = re.compile(r"\b(not|isn't|isnt|wasn't|never|no longer|hasn't)\s+"
                      r"(yet\s+)?(been\s+)?(running|building|retrying|started)\b", re.I)
_LAUNCH_RE = re.compile(r"detach(?:\.py)?\s+launch\s+([A-Za-z0-9][A-Za-z0-9._-]{0,63})")
_SENTENCE = re.compile(r"[^.!?\n]+")


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, ValueError, TypeError, OSError):
        return False


def job_state(workspace, name: str) -> str:
    """``alive`` | ``done`` | ``queued`` | ``dead`` | ``no_dir``."""
    jd = Path(workspace) / JOBS_DIRNAME / name
    try:
        job = json.loads((jd / "job.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return "no_dir"
    if (jd / "DONE").exists():
        return "done"
    st = job.get("state")
    if st == "queued":
        return "queued"
    if st == "running" and _pid_alive(job.get("runner_pid")):
        return "alive"
    return "dead"


def candidate_names(workspace, tool_calls=None) -> set[str]:
    """Job names this turn could be talking about: every job dir in the
    workspace plus every name the turn's tool calls launched (a launch that
    never wrote a dir is exactly the 12-14 case)."""
    names: set[str] = set()
    root = Path(workspace or ".") / JOBS_DIRNAME
    try:
        for d in root.iterdir():
            if d.is_dir() and not re.search(r"\.\d{9,}$", d.name) and d.name != "spool":
                names.add(d.name)
    except OSError:
        pass
    if tool_calls:
        try:
            blob = json.dumps(tool_calls, default=str)
        except Exception:  # noqa: BLE001
            blob = str(tool_calls)
        names.update(_LAUNCH_RE.findall(blob))
    return names


def false_claims(text: str, workspace, tool_calls=None) -> list[dict]:
    """``[{"job", "state", "sentence"}]`` for every sentence that names a job
    alongside a running-claim while that job is not alive."""
    if not text or not workspace:
        return []
    names = candidate_names(workspace, tool_calls)
    if not names:
        return []
    out, seen = [], set()
    for m in _SENTENCE.finditer(text):
        s = m.group(0)
        if not _CLAIM.search(s) or _NEGATED.search(s) or re.search(r"\bqueued\b", s, re.I):
            continue
        for n in names:
            if n in seen or not re.search(rf"(?<![\w.-]){re.escape(n)}(?![\w-])", s):
                continue
            st = job_state(workspace, n)
            if st in ("alive", "done"):
                continue
            seen.add(n)
            out.append({"job": n, "state": st, "sentence": s.strip()[:160]})
    return out


def audit(text: str, workspace, *, task_number=None, tool_calls=None) -> list[dict]:
    """Log one metric line per false claim. Never raises; returns the hits."""
    try:
        hits = false_claims(text, workspace, tool_calls)
        for h in hits:
            log.warning("%s task=%s job=%s state=%s sentence=%r", METRIC, task_number,
                        h["job"], h["state"], h["sentence"])
        return hits
    except Exception:  # noqa: BLE001 — a measurement never touches the turn
        log.debug("detach honesty audit skipped", exc_info=True)
        return []
