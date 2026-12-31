"""Skills layer loader for Neo.

A *skill* is a modular, hand-editable unit of assistant behavior
(calendaring, email, CRM, ...). Skills live as YAML-frontmatter markdown
files under ``skills/`` and are composed into the spawn system prompt at
runtime, replacing rules that used to be buried in one giant prompt
(``neo/core/shared_prompts.py``).

Layout (relative to repo root ``skills/``)::

    skills/
      global/<skill>.md          # global default, applies to every user
      users/<user>/<skill>.md    # per-user override, beats the global file

File format -- YAML frontmatter between ``---`` fences, then a markdown
body of rules::

    ---
    name: calendaring            # identity; user file with same name overrides global
    title: Calendaring & Scheduling
    scope: global                # informational
    applies_to: ["web", "voice"]  # surfaces; omit or ["*"] for all
    priority: 50                 # lower composes earlier (default 100)
    enabled: true                # set false to disable without deleting
    ---
    <markdown rules body...>

Resolution rules:
  * A skill is keyed by its ``name``.
  * For a given ``user``, a user file shadows the global file of the same
    name (full replace, not merge -- keeps v0 simple and predictable).
  * Disabled skills (``enabled: false``) are dropped. A user can disable a
    global skill by shipping a same-named file with ``enabled: false``.
  * ``applies_to`` filters by surface ("web" / "voice"); a skill with no
    ``applies_to`` (or containing "*") applies everywhere.

Public API:
  * ``load_skills(user=None, surface=None) -> str`` -- composed prompt
    section (empty string if no skills match).
  * ``iter_skills(user=None, surface=None) -> list[Skill]`` -- resolved
    skill objects, for introspection / tests.
"""

from __future__ import annotations

import logging
import os
from neo.core.config import setting
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

log = logging.getLogger("skills_loader")

try:
    import yaml  # PyYAML
except Exception:  # pragma: no cover - yaml is a hard dep (see requirements.txt)
    yaml = None  # type: ignore[assignment]
    # NEVER let this degrade silently. Without PyYAML every skill's
    # frontmatter is dropped, which is not "slightly worse" — it is a
    # correctness failure: `enabled: false` stops disabling, `applies_to`
    # stops filtering by surface, and `priority` stops ordering. That
    # shipped unnoticed to prod once precisely because this
    # fallback was quiet.
    log.error(
        "PyYAML is NOT installed — skill frontmatter cannot be parsed, so "
        "enabled/applies_to/priority are being IGNORED for every skill. "
        "Install it: pip install -r requirements.txt"
    )


# skills/ and tools/ sit at the repo root — anchored on neo.core.paths now
# that this module's own __file__ lives under neo/core/ (E2, docs/history/MOVES.md rule 3).
from neo.core.paths import CODE_ROOT as _REPO_ROOT
SKILLS_DIR = Path(setting("SKILLS_DIR", _REPO_ROOT / "skills"))

DEFAULT_PRIORITY = 100

_SECTION_HEADER = "=== SKILLS ==="
_INDEX_HEADER = "=== SKILL INDEX — procedures you MUST read before using them ==="

# Surfaces whose model can actually read a file. Indexing a procedure on a
# surface with no file tool would hide the recipe behind a `cat` it cannot
# run, so those surfaces keep every body inline (today's behaviour).
# A chat app's own surface joins through its plugin (``indexed_surfaces``).
_INDEXED_SURFACES = frozenset({"web", "email", "teams"})

# --- Skill triage -------------------------------------------------------
#
# Every skill body used to ship on EVERY api call: 126KB / ~37k tokens of
# which a measured 0.2-52% was ever used in a session. Carrying context is
# ~87% of the bill, so the bodies were the single largest line item.
#
# The split is by what a body IS, not by how often it is used:
#
#   POLICY    — a rule the model must ALREADY know to obey. It cannot know
#               to go fetch a constraint it has never read, so a policy body
#               is never safe to index. These stay inline, forever.
#   PROCEDURE — an executable recipe (an API call, a token path, a sequence).
#               The model physically cannot carry one out without reading it,
#               so the read enforces itself. These become one index line.
#
# The index line names the TRIGGER (when this applies), never the steps —
# a line that summarises the HOW invites improvising instead of reading.
# Where a procedure also carries a hard rule, that rule rides along as a
# GUARDRAIL so the binding constraint stays visible with the body on disk.
#
# Anything NOT listed here stays inline. A new or unrecognised skill is
# therefore unchanged by this mechanism until it is deliberately triaged.
POLICY_SKILLS = frozenset({
    "email-tone",
    "no-unverified-claims",
    "no-spending",
    "echo-governance",
    "outbound-card-policy",
    "brand-naming",
    "task-tracking",
})

# name -> (trigger, guardrail or "")
PROCEDURE_INDEX: dict[str, tuple[str, str]] = {
    "email": (
        "reading or searching the requester's mail (`neo mail`, any "
        "provider); creating or updating a mail draft",
        "Neo drafts, the human sends. Never call send_draft yourself.",
    ),
    "calendaring": (
        "any meeting, availability, time slot, or scheduling reply — "
        "accepting, declining, or proposing a time",
        "Never state availability or a conflict you did not read off BOTH "
        "calendars THIS turn. Proposing times also needs a schedule DRAFT_CARD.",
    ),
    "document-creation": (
        "creating a document, spreadsheet, or deliverable (.xlsx/.docx/.pptx) "
        "in SharePoint",
        "M365 is the default surface, not Google Drive. Hand back a minted "
        "link, never a hand-built SharePoint path.",
    ),
    "inbox-replies": (
        "a task that opens 'Draft a reply to this email from my inbox'",
        "The reply goes out from the REQUESTER's own mailbox via the local "
        "draft broker — never the default GraphClient (that is the primary user's mailbox).",
    ),
    "meeting-prep": (
        "a task stamped STAGE=PREP or STAGE=POST for a calendar meeting", ""),
    "browser-recording": (
        "driving an ALREADY-authenticated remote or headless browser — "
        "Playwright, the desktop bridge, a portal automation, a scraping run",
        "One card per sequence: reuse the same run_id, and never build a second "
        "recorder on a bridge session that already owns one. 'Sign in to X' / "
        "'connect X' / 'let me control the browser for X' is NOT this skill — "
        "that is CONNECT_CARD (connect.md), on the first reply.",
    ),
    "word-comments": (
        "adding a Word review comment to a .docx, or minting an edit link for "
        "a SharePoint doc",
        "Capture the eTag at download and pass if_match — never blind-overwrite.",
    ),
    "vault": (
        "using a stored login or credit card inside a browser automation",
        "Never ask for a password in chat, and never surface reveal() output.",
    ),
    # Per-service wrapper recipes moved out of the always-on tool-access
    # block. Each guardrail is the one rule a turn must not
    # break even before it reads the body.
    "m365-wrapper": (
        "Microsoft 365 via ms_graph.py: SharePoint/OneDrive files, Drive-to-SharePoint mirror, Outlook drafts",
        "Drafts only, reply-all by default; shared-state changes DRY-RUN first and wait for an explicit confirm.",
    ),
    "clickup-notion-wrappers": (
        "ClickUp tasks or Notion pages through the owned wrappers; how an MCP probe works for no-wrapper services",
        "The wrappers are the path; a missing flag file is surfaced verbatim, never as 'no access'.",
    ),
    "email-drafts": (
        "creating, revising or sending an email draft: Gmail/Outlook draft ids, the HTML/anchor MIME recipe",
        "UPDATE the existing draft, never duplicate; every URL is an <a href> anchor in an HTML body.",
    ),
    "call-followup": (
        "following up on a call, or pulling the technical asks out of a "
        "meeting transcript", ""),
    "marketing-collateral": (
        "designing a flyer, postcard, one-pager, social square, or print "
        "collateral",
        "Render it and actually LOOK at the PNG before calling it done.",
    ),
    "esignature": (
        "sending a contract for e-signature via Dropbox Sign / HelloSign",
        "Place a field on EVERY blank, and look at the rendered PDF first.",
    ),
    "user-onboarding": ("onboarding or provisioning a new teammate", ""),
    "user-offboarding": (
        "offboarding a departing teammate, or revoking someone's access",
        "Revoke access first; preserve and transfer data before any delete.",
    ),
}


def _app_skill_tables() -> None:
    """Fold each shipped app plugin's skill-index rows and indexed surfaces
    into the tables above (``neo.core.app_prompts``) -- plugin CODE only,
    never a record field. A failure leaves the generic tables as they are."""
    global _INDEXED_SURFACES
    try:
        from neo.core import app_prompts

        PROCEDURE_INDEX.update(app_prompts.procedure_index())
        _INDEXED_SURFACES = _INDEXED_SURFACES | frozenset(
            app_prompts.indexed_surfaces())
    except Exception:  # noqa: BLE001 — never break skill loading
        import logging

        logging.getLogger("neo.skills_loader").warning(
            "skills_loader: app skill tables unavailable", exc_info=True)


_app_skill_tables()

_INDEX_PREAMBLE = """\
The skills below are NOT loaded. Each line says WHEN that procedure applies —
it deliberately does not say HOW. Before doing any work that matches a
trigger, read the file first:

    cat <path>

These files hold exact API calls, token paths, selectors and hard-won
gotchas you cannot guess. Improvising the steps from a trigger line instead
of reading the file is a defect, not a shortcut. A GUARDRAIL line is a rule
that binds even before you read the file."""


@dataclass
class Skill:
    name: str
    body: str
    title: str = ""
    scope: str = "global"
    user: Optional[str] = None
    applies_to: list[str] = field(default_factory=list)
    priority: int = DEFAULT_PRIORITY
    enabled: bool = True
    source_path: Optional[Path] = None
    # Set on DB-backed skills (origin="db"), where the triage lives ON the
    # row instead of in the module tables below. A file-backed skill leaves
    # these blank and is classified at compose time — see _triage().
    kind: str = ""
    trigger: str = ""
    guardrail: str = ""
    origin: str = "file"            # "file" | "db"

    def applies_to_surface(self, surface: Optional[str]) -> bool:
        if not self.applies_to or "*" in self.applies_to:
            return True
        if surface is None:
            return True
        return surface in self.applies_to

    def read_command(self) -> str:
        """How the model fetches this body when it is indexed, not inlined.

        A file-backed skill is a path, so `cat` it. A row has no path, so it
        is read through the CLI that reads the table. Mixed state is normal
        during the import, hence two shapes rather than one.
        """
        if self.origin == "db":
            # `neo skill read` (tools/neo_cli.py → tools/skill.py): the turn
            # has bin/ on PATH, and the status line shows this text verbatim.
            cmd = f"neo skill read {self.name}"
            if self.scope == "user" and self.user:
                # The slug, not the address: it resolves to the same row and
                # this line is repeated on every call of every turn, so the
                # 20 characters are real money.
                cmd += f" --user {str(self.user).split('@')[0]}"
            return cmd
        return f"cat {self.source_path or f'skills/global/{self.name}.md'}"


def _parse_frontmatter(text: str) -> tuple[dict, str]:
    """Split a frontmatter doc into (metadata dict, body str).

    Tolerant: a file with no frontmatter is treated as an all-body skill.
    """
    stripped = text.lstrip("\ufeff")  # strip BOM if present
    if stripped.startswith("---"):
        parts = stripped.split("---", 2)
        # parts[0] is "" (before first fence)
        if len(parts) == 3:
            front_raw, body = parts[1], parts[2]
            meta = {}
            if yaml is not None and front_raw.strip():
                loaded = yaml.safe_load(front_raw)
                if isinstance(loaded, dict):
                    meta = loaded
            return meta, body.strip()
    return {}, stripped.strip()


def _skill_from_file(path: Path, default_scope: str, user: Optional[str]) -> Optional[Skill]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    meta, body = _parse_frontmatter(raw)
    name = str(meta.get("name") or path.stem).strip()
    if not name:
        return None
    applies_to = meta.get("applies_to") or []
    if isinstance(applies_to, str):
        applies_to = [applies_to]
    priority = meta.get("priority", DEFAULT_PRIORITY)
    try:
        priority = int(priority)
    except (TypeError, ValueError):
        priority = DEFAULT_PRIORITY
    return Skill(
        name=name,
        body=body,
        title=str(meta.get("title") or "").strip(),
        scope=str(meta.get("scope") or default_scope),
        user=meta.get("user") or user,
        applies_to=[str(s) for s in applies_to],
        priority=priority,
        enabled=bool(meta.get("enabled", True)),
        source_path=path,
    )


def _load_dir(directory: Path, default_scope: str, user: Optional[str]) -> dict[str, Skill]:
    out: dict[str, Skill] = {}
    if not directory.is_dir():
        return out
    for path in sorted(directory.glob("*.md")):
        skill = _skill_from_file(path, default_scope, user)
        if skill is not None:
            out[skill.name] = skill
    return out


def _org_skills():
    """The skills table module (``neo.core.org_skills``)."""
    from neo.core import org_skills  # type: ignore

    return org_skills


def _skill_from_row(row: dict) -> Skill:
    return Skill(
        name=row["name"],
        body=row["body"],
        title=row.get("title") or "",
        scope=row.get("scope") or "global",
        user=row.get("owner_email"),
        applies_to=list(row.get("applies_to") or []),
        priority=int(row.get("priority", DEFAULT_PRIORITY)),
        enabled=bool(row.get("enabled", True)),
        source_path=None,
        kind=row.get("kind") or "policy",
        trigger=row.get("trigger") or "",
        guardrail=row.get("guardrail") or "",
        origin="db",
    )


def _load_db(email: Optional[str]) -> tuple[dict[str, Skill], dict[str, Skill]]:
    """(global rows, this user's rows) from the org_skills table.

    Best-effort on purpose: a database that is missing, locked or on an older
    schema must degrade to the files, never take down prompt assembly. The
    files are still there until the import has run everywhere.
    """
    try:
        rows = _org_skills().list_skills(owner_email=email)
    except Exception as exc:  # noqa: BLE001
        log.warning("org_skills read failed, falling back to files: %s", exc)
        return {}, {}
    globals_, users_ = {}, {}
    for row in rows:
        skill = _skill_from_row(row)
        (users_ if skill.scope == "user" else globals_)[skill.name] = skill
    return globals_, users_


def _resolve_user(user: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Split whatever a caller passed as ``user`` into (dir slug, email).

    Every prompt builder has historically passed the address' LOCAL PART
    (the legacy author label), because that is the directory name under skills/users/. Rows
    are keyed by the real address, like every other table. Accept either and
    resolve the missing half, so a caller can be updated to pass the full
    address without the file layer noticing.
    """
    if not user:
        return None, None
    value = user.strip()
    if "@" not in value:
        try:
            return value, _org_skills().email_for_slug(value)
        except Exception:  # noqa: BLE001
            return value, None

    email = value.lower()
    slug = email.split("@")[0]
    # The directory name is only a local part, so two addresses in different
    # domains claim the same folder. Use it only when it unambiguously means
    # THIS person; otherwise fall back to global + rows, because loading one
    # person's private behaviour rules into another's prompt is not a
    # recoverable mistake.
    try:
        resolved = _org_skills().email_for_slug(slug)
    except Exception:  # noqa: BLE001
        resolved = None
    if resolved and resolved != email:
        return None, email
    return slug, email


def iter_skills(
    user: Optional[str] = None, surface: Optional[str] = None
) -> list[Skill]:
    """Resolve effective skills for ``user`` on ``surface``.

    Four layers, each shadowing the previous BY NAME::

        file:global  <  db:global  <  file:user  <  db:user

    so a row always beats a file of the same name, and a skill the user owns
    always beats the global one — which is exactly what the file tree did
    before rows existed. Returns enabled skills that apply to the surface,
    sorted by (priority, name).
    """
    slug, email = _resolve_user(user)
    db_global, db_user = _load_db(email)

    resolved: dict[str, Skill] = _load_dir(
        SKILLS_DIR / "global", default_scope="global", user=None
    )
    resolved.update(db_global)
    if slug:
        # User file fully replaces the global of the same name.
        resolved.update(_load_dir(
            SKILLS_DIR / "users" / slug, default_scope="user", user=slug
        ))
    resolved.update(db_user)

    skills = [
        s
        for s in resolved.values()
        if s.enabled and s.applies_to_surface(surface)
    ]
    skills.sort(key=lambda s: (s.priority, s.name))
    return skills


def skill_user_for(identifier: Optional[str]) -> Optional[str]:
    """The key to ask :func:`iter_skills` for this person's own skills.

    That key used to be the ``skills/users/<slug>/`` directory name, and the
    map was a hardcoded legacy author label — which is why ``skills/users/finley/`` and
    ``skills/users/casey/`` existed on disk and never loaded for anybody.
    Rows are keyed by EMAIL, like every other table, so the email IS the key
    and there is nothing left to hardcode. ``iter_skills`` still resolves the
    legacy directory from it, so file-backed skills keep working.

    Returns ``None`` only for a missing or non-address identifier, where
    there is no person to scope to and global skills are the whole answer.
    """
    if not identifier:
        return None
    key = identifier.strip().lower()
    if "@" in key:
        return key
    # A bare slug (the legacy author label) is what older callers pass. Resolve it to the
    # address if the users table knows one, else keep it as a directory name.
    try:
        return _org_skills().email_for_slug(key) or key
    except Exception:  # noqa: BLE001
        return key


def _triage(skill: Skill) -> tuple[str, str, str]:
    """(kind, trigger, guardrail) for one skill — the ROW first, then the
    module tables.

    A DB-backed skill carries its own classification, which is the whole
    point of moving skills into the table: the metadata travels with the
    thing it describes. The tables below stay as the answer for any file
    that has not been imported yet, so behaviour is identical either side of
    the import. Anything unclassified is POLICY, i.e. inline — the failure
    mode of guessing wrong here is a rule silently not loading, so the
    default has to be the one that loads it.
    """
    if skill.origin == "db":
        kind = skill.kind or "policy"
        return kind, skill.trigger, skill.guardrail
    if skill.name in POLICY_SKILLS:
        return "policy", "", ""
    entry = PROCEDURE_INDEX.get(skill.name)
    if entry:
        return "procedure", entry[0], entry[1]
    return "policy", "", ""


def load_skills(user: Optional[str] = None, surface: Optional[str] = None) -> str:
    """Compose the skills prompt section for ``user`` / ``surface``.

    Returns an empty string when no skills match (so callers can append it
    unconditionally without adding stray tokens).
    """
    skills = iter_skills(user=user, surface=surface)
    if not skills:
        return ""

    # Only index where the model can actually open a file (see
    # _INDEXED_SURFACES). Everywhere else every body stays inline.
    indexing = surface in _INDEXED_SURFACES

    inline: list[Skill] = []
    indexed: list[tuple[Skill, str, str]] = []
    for skill in skills:
        kind, trigger, guardrail = _triage(skill)
        if indexing and kind == "procedure" and trigger:
            indexed.append((skill, trigger, guardrail))
        else:
            inline.append(skill)

    blocks: list[str] = [_SECTION_HEADER, ""]
    for skill in inline:
        heading = skill.title or skill.name
        blocks.append(f"## {heading}")
        blocks.append(skill.body.strip())
        blocks.append("")

    if indexed:
        blocks.append(_INDEX_HEADER)
        blocks.append("")
        blocks.append(_INDEX_PREAMBLE)
        blocks.append("")
        for skill, trigger, guardrail in indexed:
            blocks.append(f"- {trigger}")
            blocks.append(f"  → {skill.read_command()}")
            if guardrail:
                blocks.append(f"  GUARDRAIL: {guardrail}")
        blocks.append("")

    return "\n".join(blocks).rstrip() + "\n"
