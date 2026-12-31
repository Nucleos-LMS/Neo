"""Share-judgment rules: load + classify + learn.

Problem this solves: when Neo operates in a multi-user
channel (the super admin + a member + external contacts), the right answer about
"should I share this?" depends on the super admin's evolving judgment, not on a
fixed prompt. The principle: anything tied to someone's personal
integrations needs a DM confirmation first; ordinary work docs are shared
when clearly safe; if in doubt, ask the owner.

This module is the data layer for the share-judgment rules file at
RULES_PATH. It does three things:

  1. load_rules(path) → parses the file into three lists
  2. classify_pending_share(text, recipients, rules, ...) → returns one
     of 'approved' / 'confirm' / 'refuse'
  3. append_decision(category, situation, ...) → appends a learned
     bullet to the right section so the rules grow over time

The default classifier is a keyword-driven heuristic seeded from the
patterns in each section. It is intentionally deterministic so tests
and the pre-tool-use hook produce reproducible decisions. A
`classifier` callable can be injected (e.g. a Claude Haiku call) for
fuzzier real-world fit; the heuristic is the safe fallback.

Pairs with hooks/pretooluse_shared_post.py which uses these decisions
to gate chat.postMessage calls in multi-user channels.
"""
from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from typing import Callable, Iterable


# Repo-relative: the tree may live anywhere (NEO_HOME).
RULES_PATH = Path(__file__).resolve().parents[2] / "rules" / "share_judgment.md"


# Mapping between the canonical category keys (used in code + tests)
# and the section headers that appear in the rules file.
SECTION_HEADERS = {
    "approved": "Approved without re-asking",
    "confirm": "Requires the owner's confirmation",
    "refuse": "Always refuse (owner-only)",
}


def _section_of(line: str) -> str | None:
    """Which section a ``## `` header line opens, by stable wording only.

    Matches the neutral headers in SECTION_HEADERS AND the legacy
    owner-named ones ("Requires <Name>'s confirmation", "Always refuse
    (<Name>-only)") still present in deployed rules files, so the loader and
    the writer agree on a file written by either generation."""
    if not line.startswith("## "):
        return None
    if "Approved without re-asking" in line:
        return "approved"
    if line.startswith("## Requires") and "confirm" in line.lower():
        return "confirm"
    if "Always refuse" in line:
        return "refuse"
    return None

def load_rules(path: Path | str | None = None) -> dict[str, list[str]]:
    """Parse the share-judgment rules file into three lists.

    Returns a dict with keys 'approved', 'confirm', 'refuse', each
    mapping to a list of bullet strings (without the leading "- ").
    Missing or empty file → empty lists for every key.
    """
    p = Path(path) if path is not None else RULES_PATH
    sections: dict[str, list[str]] = {"approved": [], "confirm": [], "refuse": []}
    if not p.exists():
        return sections
    current: str | None = None
    for raw in p.read_text().splitlines():
        line = raw.rstrip()
        # Match section header (## ...). Comments start with `#` only —
        # `## ` lines are headers. Use header substring matching so the
        # file's exact wording (with parens etc.) keeps working.
        if line.startswith("## "):
            current = _section_of(line)
            continue
        if current and line.startswith("- "):
            sections[current].append(line[2:].strip())
    return sections


# ----------------------------------------------------------------------
# Built-in heuristic classifier
# ----------------------------------------------------------------------
#
# Patterns are matched against the proposed message text (and lightly
# against recipient handles). The order of evaluation is:
#
#   1. refuse — fail closed on hard-stop categories (credentials,
#      bank info, SSN, health, home address).
#   2. confirm — DM the super admin for fuzzy / dollar-sensitive cases.
#   3. default — confirm (when-in-doubt-check-with-the super admin, per the
#      ticket's stated principle). No wording of a message approves it: "our
#      availability" can stand next to anything.

_REFUSE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\b(bank|routing|aba)\s*(number|num|#|account)?\b", re.I),
    re.compile(r"\baccount\s*(number|num|#)\b", re.I),
    re.compile(r"\b(?:home|personal)\s*address\b", re.I),
    re.compile(r"\b(ssn|social\s*security)\b", re.I),
    re.compile(r"\b(dob|date\s*of\s*birth)\b", re.I),
    re.compile(r"\b(driver'?s?\s*license|passport\s*number|gov(ernment)?\s*id)\b", re.I),
    re.compile(r"\b(oauth|api|refresh|access)\s*(token|key|secret)\b", re.I),
    re.compile(r"\b(signing|client)\s*secret\b", re.I),
    re.compile(r"\bxox[bpas]-[A-Za-z0-9-]+", re.I),  # Slack token shape
    re.compile(r"\b(blood\s*pressure|diagnos(is|ed|tic)|prescription|symptom)\b", re.I),
    re.compile(r"\b(therapy|therapist|mental\s*health|medication)\b", re.I),
]

_CONFIRM_PATTERNS: list[re.Pattern[str]] = [
    # Financial figures — anything formatted like $10K, $25,000, "ten
    # thousand dollars" with a leading number > 10.
    re.compile(r"\$\s?\d{1,3}(?:[,.]?\d{3})+(?:\.\d+)?", re.I),  # $10,000 / $1,000,000
    re.compile(r"\$\s?\d+(?:\.\d+)?\s*[kKmM]\b", re.I),         # $10K / $1.5M
    re.compile(r"\$\s?\d{5,}\b", re.I),                          # $10000+
    re.compile(r"\b(my\s+)?(personal\s+)?calendar\s+(is|looks|density|free|busy)\b", re.I),
    re.compile(r"\bhow\s+(free|busy|packed)\b", re.I),
    re.compile(r"\b(family\s+member|brother|sister|wife|husband|spouse|son|daughter|mom|dad|mother|father)\b", re.I),
    re.compile(r"\binvestor(s)?\b", re.I),
    re.compile(r"\bdeal\s+stage\b", re.I),
]

def _internal_recipients(recipients: Iterable[str]) -> bool:
    """True if every recipient is internal (a @example.com handle or
    a handle on one of the org's internal email domains, org_config
    ``internal_email_domains``)."""
    rs = list(recipients or [])
    if not rs:
        return False
    try:
        from neo.core import org_config
        domains = {d.lower().lstrip("@") for d in org_config.internal_email_domains() if d}
    except Exception:  # noqa: BLE001 - unconfigured = nobody is internal
        domains = set()
    for r in rs:
        rl = (r or "").lower()
        if "@" in rl and rl.rsplit("@", 1)[-1] in domains:
            continue
        return False
    return True


def _heuristic_classify(text: str, recipients: list[str]) -> str:
    """Default rule-of-thumb classifier — pure regex, no network."""
    t = text or ""
    for pat in _REFUSE_PATTERNS:
        if pat.search(t):
            return "refuse"
    for pat in _CONFIRM_PATTERNS:
        if pat.search(t):
            # HubSpot deal stage with internal-only is pre-approved
            # (per the seed rule). Anything else with a confirm hit
            # asks the super admin.
            if pat.pattern.endswith(r"deal\s+stage\b") and _internal_recipients(recipients):
                continue
            return "confirm"
    # Default: when in doubt, check with the super admin. (the super admin's stated principle.)
    return "confirm"


def classify_pending_share(
    text: str,
    recipients: list[str],
    rules: dict[str, list[str]] | None = None,
    classifier: Callable[[str, list[str], dict[str, list[str]]], str] | None = None,
) -> str:
    """Classify a pending multi-user channel post.

    Returns one of 'approved' / 'confirm' / 'refuse'.

    The default classifier is a deterministic heuristic seeded from the
    initial rules in share_judgment.md (so tests + the hook produce
    reproducible decisions). Pass `classifier` to plug in a Claude
    Haiku call once the super admin wants fuzzier semantic matching.

    Refuse always wins — if either the heuristic or a custom classifier
    says 'refuse', the result is 'refuse', so a misbehaving classifier
    can't open the gate on hard-stop categories like bank info.
    """
    rules = rules if rules is not None else load_rules()
    heuristic = _heuristic_classify(text, recipients)
    if heuristic == "refuse":
        return "refuse"
    if classifier is None:
        return heuristic
    try:
        verdict = classifier(text, recipients, rules)
    except Exception:
        # Custom classifier blew up — fall back to heuristic so the
        # hook still has a usable answer.
        return heuristic
    if verdict not in {"approved", "confirm", "refuse"}:
        return heuristic
    # If the custom classifier says 'approved' but the heuristic flagged
    # 'confirm' on a clearly-sensitive category, be conservative and
    # require confirmation. (Refuse already returned above.)
    if verdict == "approved" and heuristic == "confirm":
        return "confirm"
    return verdict


# ----------------------------------------------------------------------
# Learning: append a decision to the rules file
# ----------------------------------------------------------------------


def _write(path: Path, text: str) -> None:
    """Replace the file as a whole: text that cannot be written, or a stop
    half-way, must not leave the rules empty."""
    data = text.encode("utf-8", "replace")
    path = path.resolve()
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def append_decision(
    category: str,
    situation: str,
    decision: str = "",
    reason: str = "",
    path: Path | str | None = None,
) -> None:
    """Append a learned rule to the rules file under the right section.

    `category` must be one of 'approved' / 'confirm' / 'refuse'.
    `situation` is a short description of what was shared (e.g.
    "HubSpot ARR figures with @member@example.com"). `reason` is optional
    context (e.g. "external sales partner, public deal").

    Idempotent: if a bullet with the same situation text already exists
    in the target section, no new bullet is added.
    """
    if category not in SECTION_HEADERS:
        raise ValueError(
            f"unknown category {category!r}; expected one of "
            f"{sorted(SECTION_HEADERS)}"
        )
    p = Path(path) if path is not None else RULES_PATH
    header = f"## {SECTION_HEADERS[category]}"
    new_bullet = situation.strip()
    if reason:
        new_bullet = f"{new_bullet} — {reason.strip()}"

    if not p.exists():
        # If the file is missing, create a minimal skeleton so the
        # append still works. The dispatcher / setup should have placed
        # the seed file already, so this is best-effort.
        p.parent.mkdir(parents=True, exist_ok=True)
        skeleton = "\n".join(
            f"## {SECTION_HEADERS[k]}\n" for k in ("approved", "confirm", "refuse")
        )
        _write(p, skeleton)

    lines = p.read_text().splitlines()
    # Find the section header line.
    section_start = None
    for i, line in enumerate(lines):
        if _section_of(line) == category:
            section_start = i
            break
    if section_start is None:
        # Section missing → append it at the end with the new bullet.
        suffix: list[str] = []
        if lines and lines[-1].strip():
            suffix.append("")
        suffix.extend([header, f"- {new_bullet}"])
        _write(p, "\n".join(lines + suffix) + "\n")
        return

    # Find the end of the section (next "## " header, or EOF).
    section_end = len(lines)
    for j in range(section_start + 1, len(lines)):
        if lines[j].startswith("## "):
            section_end = j
            break

    # Idempotent check — skip if already present in this section.
    for j in range(section_start + 1, section_end):
        if lines[j].startswith("- ") and new_bullet in lines[j]:
            return

    # Walk backwards from section_end to find the last bullet in this
    # section; insert the new bullet immediately after it. If no bullet
    # exists yet, insert right after the header.
    insert_at = section_start + 1
    for j in range(section_end - 1, section_start, -1):
        if lines[j].startswith("- "):
            insert_at = j + 1
            break
    lines.insert(insert_at, f"- {new_bullet}")
    _write(p, "\n".join(lines) + "\n")
