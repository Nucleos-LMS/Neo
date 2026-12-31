"""After a turn: say out loud what the foreground limit did, and give every
detached job its progress card.

Two silent failures:

1. A turn ran into the 60s foreground limit, its calls were refused, and the
   reply said nothing. The person saw a normal-looking answer while the work
   (in an earlier task, a whole game engine) never happened. Now a turn that ENDS
   with refusals and no detach launch gets one short visible note naming
   how many calls were refused and where any refused write was saved
   (``neo.core.foreground_budget.rescue``).
2. A job launched with ``neo detach launch`` had a progress card only if the
   model remembered to emit one. ``tools/detach.py`` now writes a default
   feed (``attachments/progress-job-<name>.json``, naming the job so the
   card asks the server whether it is alive), and this module appends the
   card for every launched job whose feed exists and that the reply did not
   already carry a progress card for.

Deterministic, in code, and FAIL OPEN: :func:`apply` never raises and
returns the text unchanged on any error.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("turn_epilogue")

FEED_PREFIX = "progress-job-"
ATTACHMENTS = "attachments"
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# Trailer / marker lines that must stay LAST in the reply.
_TAIL_LINE = re.compile(r"^\[(?:TOOLS|SUMMARY|TITLE|BLOCKED|DRAFT_CARD|CONNECT_CARD|"
                        r"SECRET_CARD)\s*:.*\]\s*$")


def feed_name(job: str) -> str:
    return f"{FEED_PREFIX}{job}.json"


def card_marker(job: str, title: Optional[str] = None) -> str:
    meta = {"type": "progress", "title": title or f"Background job: {job}",
            "file": feed_name(job), "poll_secs": 10,
            "draft_id": f"progress-job-{job}", "job": job}
    return "[DRAFT_CARD: " + json.dumps(meta) + "]"


def launches_from_tool_calls(tool_calls: Any) -> list:
    """Job names a turn's recorded Bash calls launched (fallback when no
    budget report exists). Only a Bash ``command`` that IS a detach hand-off
    counts; a Write whose content merely mentions ``neo detach launch`` does
    not (review)."""
    out: list = []
    try:
        from neo.core import foreground_budget as fb
    except Exception:  # noqa: BLE001
        return out
    for tc in tool_calls or []:
        try:
            if not isinstance(tc, dict):
                continue
            name, ti = tc.get("name"), tc.get("input")
            if fb.classify(name, ti) != fb.HANDOFF:
                continue
            n = fb.launch_name(name, ti)
            if n and n not in out:
                out.append(n)
        except Exception:  # noqa: BLE001
            continue
    return out


def launches_from_job_records(workspace: Any, task_number: Any,
                              since: Any) -> list:
    """Job names the detach runner itself recorded as launched from this
    workspace, for this task, at or after ``since`` (epoch seconds).

    A launch can sit mid-script (``python3 run.py`` that calls ``neo detach
    launch``), where no Bash command looks like a hand-off. The runner writes
    ``<workspace>/.echo-jobs/<name>/job.json`` (name, task_number, created_at)
    for every launch, so that record is the evidence: a command that only
    MENTIONS the words leaves none. Never raises."""
    out: list = []
    try:
        since_f = float(since)
    except (TypeError, ValueError):
        return out
    try:
        tn = int(task_number) if task_number not in (None, "") else None
    except (TypeError, ValueError):
        tn = None
    try:
        root = Path(str(workspace)) / ".echo-jobs"
        for jf in sorted(root.glob("*/job.json")):
            try:
                job = json.loads(jf.read_text(encoding="utf-8"))
                name = job.get("name")
                if not isinstance(name, str) or name in out:
                    continue
                if float(job.get("created_at") or 0) < since_f - 2:
                    continue
                jt = job.get("task_number")
                if tn is not None and jt is not None and int(jt) != tn:
                    continue
                out.append(name)
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return out


def _progress_cards(text: str) -> list:
    try:
        from neo.core.claude_tools import parse_draft_cards
        _, drafts = parse_draft_cards(text or "")
    except Exception:  # noqa: BLE001
        drafts = []
        for m in re.finditer(r"\[DRAFT_CARD:\s*(\{.*?\})\s*\]", text or ""):
            try:
                drafts.append(json.loads(m.group(1)))
            except Exception:  # noqa: BLE001
                continue
    return [d for d in drafts if str(d.get("type") or "").lower() == "progress"]


def _covered(job: str, cards: list, workspace: Path) -> bool:
    """Does the reply already carry a progress card for ``job``?"""
    for c in cards:
        if c.get("job") == job or c.get("file") == feed_name(job) \
                or c.get("draft_id") == f"progress-job-{job}":
            return True
        f = str(c.get("file") or "")
        if f and "/" not in f and ".." not in f:
            try:
                d = json.loads((workspace / ATTACHMENTS / f).read_text(encoding="utf-8"))
                if isinstance(d, dict) and d.get("job") == job:
                    return True
            except Exception:  # noqa: BLE001
                pass
    return False


def _insert_before_tail(text: str, block: str) -> str:
    """Put ``block`` above the trailing run of trailer/marker lines."""
    lines = (text or "").rstrip("\n").split("\n")
    i = len(lines)
    while i > 0 and (not lines[i - 1].strip() or _TAIL_LINE.match(lines[i - 1].strip())):
        i -= 1
    head = "\n".join(lines[:i]).rstrip()
    tail = "\n".join(ln for ln in lines[i:] if ln.strip())
    out = (head + "\n\n" if head else "") + block
    return out + ("\n\n" + tail if tail else "")


def _shown_path(p: str, workspace: Optional[Path]) -> str:
    if not p:
        return ""
    try:
        if workspace is not None:
            rel = os.path.relpath(p, str(workspace))
            if not rel.startswith(".."):
                return rel
    except Exception:  # noqa: BLE001
        pass
    return os.path.basename(p)


def _work_refused(report: dict) -> bool:
    """Did the limit refuse anything that was WORK (a write, a build, a
    command)? A turn whose only refusals were spare status checks (an extra
    ``ls`` after the grace ran out) finished its work: no alarm for that."""
    if int(report.get("refusals") or 0) <= 0:
        return False
    events = report.get("events") or []
    if not events:
        return True
    return any(e.get("kind", "work") != "status" for e in events)


def _refused_steps(report: dict) -> list:
    out = []
    for e in report.get("events") or []:
        if e.get("kind", "work") == "status":
            continue
        tool = str(e.get("tool") or "tool")
        tgt = e.get("target") or e.get("command") or e.get("summary") or ""
        out.append(f"{tool} {str(tgt)[:120]}".strip())
    return out


def limit_note(report: dict, workspace: Optional[Path],
               pickup: Optional[dict] = None) -> str:
    """The visible note for a turn that hit the limit with no hand-off.

    Avery: "You should never have to say continue." When the
    automatic pickup (``pickup``, from :func:`neo.core.auto_continue.schedule`)
    is registered the note is one line; it never asks the person to say
    continue. Only a paused loop or a failed registration says so, and
    then only that the refused calls were not run; what the reply itself
    finished stands, so it never claims the whole answer is missing."""
    from neo.core import auto_continue as _ac
    events = report.get("events") or []
    saved = [e for e in events if e.get("rescued")]
    lost = [e for e in events if e.get("tool") in ("Write", "Edit", "MultiEdit",
                                                    "NotebookEdit", "write_file",
                                                    "edit_file")
            and not e.get("rescued")]
    if _ac.ok(pickup or {}):
        lines = [_ac.PICKUP_NOTE]
        if lost:
            lines.append(f"{len(lost)} refused write(s) could not be saved and "
                         "will be regenerated.")
        return " ".join(lines)
    n = sum(1 for e in events if e.get("kind", "work") != "status") \
        or int(report.get("refusals") or 0)
    budget = int(report.get("budget_s") or 60)
    s = "" if n == 1 else "s"
    lines = [f"Note: this turn reached the {budget}s foreground limit, so {n} "
             f"tool call{s} {'was' if n == 1 else 'were'} refused and not run."]
    if saved:
        items = "; ".join(
            f"`{_shown_path(e['rescued'], workspace)}` (meant for "
            f"`{os.path.basename(e.get('target') or '') or 'unknown'}`)"
            for e in saved[:5])
        more = f" and {len(saved) - 5} more" if len(saved) > 5 else ""
        lines.append(f"Refused writes were saved, not lost: {items}{more}.")
    if lost:
        lines.append(f"{len(lost)} refused write(s) could NOT be saved; that "
                     "content needs to be regenerated.")
    lines.append(_ac.fallback_line(pickup or {}))
    return " ".join(lines)


def apply(text: str, workspace: Any, report: Optional[dict] = None, *,
          tool_calls: Any = None, task_number: Any = None,
          requester: Optional[str] = None) -> str:
    """Return ``text`` with the limit note and missing progress cards added.
    Never raises; any error returns ``text`` unchanged."""
    try:
        if not workspace:
            return text
        ws = Path(str(workspace))
        report = report or {}
        launches: list = []
        for n in (list(report.get("launches") or [])
                  + launches_from_tool_calls(tool_calls)
                  + launches_from_job_records(ws, task_number, report.get("first_at"))):
            if isinstance(n, str) and _NAME_RE.match(n) and n not in launches:
                launches.append(n)
        out = text or ""
        from neo.core import auto_continue as _ac
        if _work_refused(report) and not launches:
            pickup = _ac.schedule(
                task_number, reason=f"hit the {int(report.get('budget_s') or 60)}s "
                "foreground limit with steps refused and nothing handed off",
                refused=_refused_steps(report),
                rescued=[_shown_path(e["rescued"], ws)
                         for e in report.get("events") or [] if e.get("rescued")],
                user_email=requester)
            out = _insert_before_tail(out, limit_note(report, ws, pickup))
            log.warning("metric foreground_limit_unhanded task=%s refusals=%s "
                        "rescued=%s pickup=%s", task_number, report.get("refusals"),
                        sum(1 for e in report.get("events") or [] if e.get("rescued")),
                        pickup.get("status"))
        elif _ac.asks_to_continue(out):
            # The model's own closing "say continue" / "want me to continue?":
            # Avery always wants the work to continue, so wake the thread
            # instead of waiting on him. A launched detach job already wakes
            # the thread when it finishes, so then the ask is just dropped.
            stripped = _ac.strip_continue_ask(out)
            if launches:
                out = stripped
            else:
                pickup = _ac.schedule(
                    task_number, reason="ended by asking the person to say continue",
                    user_email=requester)
                if _ac.ok(pickup):
                    out = _insert_before_tail(stripped, "Picking this up "
                                              "automatically.")
                    log.info("metric auto_continue_model_ask task=%s", task_number)
        if launches:
            cards = _progress_cards(out)
            add = []
            for job in launches:
                if not (ws / ATTACHMENTS / feed_name(job)).is_file():
                    continue
                if _covered(job, cards, ws):
                    continue
                add.append(card_marker(job))
            if add:
                log.info("turn epilogue: auto progress card task=%s jobs=%s",
                         task_number, [a for a in launches])
                out = (out.rstrip("\n") + "\n" + "\n".join(add)).lstrip("\n")
        return out
    except Exception:  # noqa: BLE001 - never touches a turn on error
        log.exception("turn epilogue failed task=%s; reply unchanged", task_number)
        return text


def apply_from_budget(text: str, budget: Any, workspace: Any = None, *,
                      tool_calls: Any = None, task_number: Any = None,
                      report: Optional[dict] = None,
                      requester: Optional[str] = None) -> str:
    """:func:`apply` with the report read off a ``TurnBudget`` (or given)."""
    try:
        if report is None and budget is not None:
            report = budget.turn_report()
        ws = workspace or getattr(budget, "workspace", None)
        return apply(text, ws, report, tool_calls=tool_calls, task_number=task_number,
                     requester=requester)
    except Exception:  # noqa: BLE001
        log.exception("turn epilogue (budget) failed task=%s", task_number)
        return text
