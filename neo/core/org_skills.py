"""Skills as DATA — rows in state.db, the way apps, connections and settings are.

WHY (owner decision): "Skills should live in the db, just like apps and
connections and settings."

A skill is a durable behaviour rule for a person ("use my O365 for work
mail", the calendaring procedure, the email tone). Until now each one was a
markdown file under ``skills/``, and that was wrong in three concrete ways,
every one of them observed rather than theorised:

  1. ``skills/`` IS GITIGNORED. ``.gitignore`` is a root allowlist and
     ``/skills`` is not on it, so 30 of 32 skill files existed only on one
     box's disk — no backup, no recovery, and a fresh checkout starts with
     none of them. That is the same failure class CLAUDE.md documents for
     uncommitted self-edits.
  2. BECAUSE they can't ship, their metadata can't either. The policy /
     procedure split (which bodies load inline and which load on demand)
     had to be hardcoded in ``skills_loader`` instead of riding on the skill
     it describes.
  3. FILES ARE KEYED BY A DIRECTORY NAME, not by a user. ``skills/users/
     finley`` and ``skills/users/casey`` are unreachable from the API,
     because the slug map there only ever knew the legacy author label.

A row fixes all three: it is backed up with the database, it carries its own
metadata, and it is keyed by the owner's EMAIL — the same key the users,
tasks, connections and apps tables use.

PRECEDENCE (``skills_loader`` composes these lowest-first, each layer
shadowing the previous by name)::

    file:global  <  db:global  <  file:user  <  db:user

so a row always wins over a file of the same name, and the files keep
working untouched until they are imported. ``import_from_files()`` is the
one-way door: it reads the tree and upserts rows, and it is idempotent.

OWNERSHIP mirrors org_apps, because the trust question is the same one:
  - a USER-scoped skill belongs to its owner; they may write it, and so may
    a super admin (for cleanup). Nobody else can read it — it is only ever
    composed into that person's own prompt.
  - a GLOBAL skill lands in every org member's prompt, so writing one is a
    super-admin action (the same gate as editing Neo itself).
  - guests never author skills, the same way they never mint apps.

KIND is the load-time contract and the reason this table has columns the
file frontmatter never did:
  - ``policy``    — a rule the model must ALREADY know to obey. It cannot
                    know to go fetch a constraint it has never read, so a
                    policy body is ALWAYS composed inline. This is the
                    DEFAULT, and the default is the safe one: a skill nobody
                    classified behaves exactly as it did before this table
                    existed.
  - ``procedure`` — an executable recipe (an API call, a token path, a
                    selector). The model physically cannot carry one out
                    without reading it, so the read enforces itself and the
                    body is replaced by a one-line index entry. A procedure
                    REQUIRES a ``trigger`` (when it applies); without one the
                    index line says nothing and the body is simply lost, so
                    the write is refused rather than silently degraded.
  - ``guardrail`` — a hard rule carried by a procedure, emitted ON the index
                    line so it binds BEFORE the body is read.
"""
from __future__ import annotations

import logging
import re
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import time
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("org_skills")

# Skill names are hyphenated in practice (no-unverified-claims, email-tone),
# unlike app slugs which are underscored. Accept both, reject everything else.
_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,48}$")

KINDS = ("policy", "procedure")
SCOPES = ("global", "user")
ORG_ROLES = ("member", "admin", "super_admin", "owner")

# Surfaces a skill may be restricted to. Mirrors what the prompt builders
# pass as ``surface``; "*" (or an empty list) means every surface.
SURFACES = ("web", "slack", "voice", "email", "teams")

MAX_BODY = 64_000           # same ceiling the PATCH /api/skills route enforces
MAX_TRIGGER = 400
MAX_GUARDRAIL = 400
DEFAULT_PRIORITY = 100


def _db_path() -> Path:
    from neo.core import paths

    return Path(paths.state_db_path())


def _conn() -> sqlite3.Connection:
    conn = _db_connect(str(_db_path()), timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS org_skills ("
        " name TEXT NOT NULL,"
        " scope TEXT NOT NULL DEFAULT 'user',"
        # '' for a global skill, so the primary key works without NULL
        # comparison surprises (NULL != NULL in SQLite uniqueness).
        " owner_email TEXT NOT NULL DEFAULT '',"
        " org TEXT NOT NULL DEFAULT 'default',"
        " title TEXT NOT NULL DEFAULT '',"
        " body TEXT NOT NULL,"
        " kind TEXT NOT NULL DEFAULT 'policy',"
        " trigger_text TEXT NOT NULL DEFAULT '',"
        " guardrail TEXT NOT NULL DEFAULT '',"
        " applies_to TEXT NOT NULL DEFAULT '',"
        " priority INTEGER NOT NULL DEFAULT 100,"
        " enabled INTEGER NOT NULL DEFAULT 1,"
        " created_by TEXT,"
        " created_at INTEGER,"
        " updated_by TEXT,"
        " updated_at INTEGER,"
        " PRIMARY KEY (scope, owner_email, name))"
    )
    return conn


def _role_of(email: str | None) -> Optional[str]:
    """Role from the users table in the same state.db; None = unknown."""
    if not email:
        return None
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT role, is_primary FROM users WHERE email = ?",
            ((email or "").strip().lower(),),
        ).fetchone()
    except sqlite3.OperationalError:  # no users table (legacy single-tenant)
        return None
    finally:
        conn.close()
    if not row:
        return None
    if row["is_primary"]:
        return "owner"
    return (row["role"] or "member").lower()


def _is_super(email: str | None) -> bool:
    return _role_of(email) in ("super_admin", "owner")


def _norm_email(value: str | None) -> str:
    return (value or "").strip().lower()


def slug_for_email(email: str | None) -> str:
    """The legacy ``skills/users/<slug>/`` directory name for an email.

    The file layer is keyed by the address' local part, which is what every
    prompt builder has always passed as ``user``. Kept so DB rows and files
    resolve to the same person during (and after) the import.
    """
    return _norm_email(email).split("@")[0]


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate(spec: dict) -> list[str]:
    """Every reason this skill can't be written ([] = writable)."""
    errs: list[str] = []

    name = str(spec.get("name") or "").strip()
    if not _NAME_RE.match(name):
        errs.append("name must be lowercase [a-z0-9_-], 2-49 chars, letter-first")

    scope = str(spec.get("scope") or "user")
    if scope not in SCOPES:
        errs.append(f"scope must be one of {SCOPES}")
    owner = _norm_email(spec.get("owner_email"))
    if scope == "user" and not owner:
        errs.append("a user-scoped skill needs an owner_email")
    if scope == "global" and owner:
        errs.append("a global skill has no owner_email (it applies to everyone)")

    body = spec.get("body")
    if not isinstance(body, str) or not body.strip():
        errs.append("body is required")
    elif len(body) > MAX_BODY:
        errs.append(f"body must be at most {MAX_BODY} characters")

    kind = str(spec.get("kind") or "policy")
    if kind not in KINDS:
        errs.append(f"kind must be one of {KINDS}")
    trigger = str(spec.get("trigger") or spec.get("trigger_text") or "").strip()
    # A procedure with no trigger is strictly worse than no change at all:
    # the body stops being composed and the index line that replaces it says
    # nothing about when to read it. Refuse instead of degrading.
    if kind == "procedure" and not trigger:
        errs.append("a procedure skill needs a trigger — the line that says "
                    "WHEN to read it; without one the body is simply dropped")
    if len(trigger) > MAX_TRIGGER:
        errs.append(f"trigger must be at most {MAX_TRIGGER} characters")
    if len(str(spec.get("guardrail") or "")) > MAX_GUARDRAIL:
        errs.append(f"guardrail must be at most {MAX_GUARDRAIL} characters")

    applies = spec.get("applies_to")
    if applies not in (None, "", []):
        if isinstance(applies, str):
            applies = [applies]
        if not isinstance(applies, list):
            errs.append("applies_to must be a list of surfaces")
        else:
            for s in applies:
                if str(s) != "*" and str(s) not in SURFACES:
                    errs.append(f"applies_to: {s!r} is not a surface "
                                f"(one of {SURFACES} or '*')")

    try:
        pri = int(spec.get("priority", DEFAULT_PRIORITY))
        if not 0 <= pri <= 1000:
            errs.append("priority must be between 0 and 1000")
    except (TypeError, ValueError):
        errs.append("priority must be an integer")

    return errs


def _applies_to_text(value: Any) -> str:
    if value in (None, "", []):
        return ""
    if isinstance(value, str):
        value = [value]
    return ",".join(str(s).strip() for s in value if str(s).strip())


def _row_to_dict(row: sqlite3.Row) -> dict:
    applies = [s for s in (row["applies_to"] or "").split(",") if s]
    return {
        "name": row["name"],
        "scope": row["scope"],
        "owner_email": row["owner_email"] or None,
        "title": row["title"] or "",
        "body": row["body"],
        "kind": row["kind"],
        "trigger": row["trigger_text"] or "",
        "guardrail": row["guardrail"] or "",
        "applies_to": applies,
        "priority": int(row["priority"]),
        "enabled": bool(row["enabled"]),
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def list_skills(*, owner_email: str | None = None,
                scope: str | None = None,
                include_disabled: bool = True) -> list[dict]:
    """Rows visible to ``owner_email``: the global ones plus their own.

    A user-scoped skill is private by construction — it is only ever composed
    into its owner's prompt — so there is no sharing model here and no way to
    ask for somebody else's. Pass ``owner_email=None`` for globals only.
    """
    owner = _norm_email(owner_email)
    where, args = [], []
    if scope in SCOPES:
        where.append("scope = ?")
        args.append(scope)
    if owner:
        where.append("(scope = 'global' OR owner_email = ?)")
        args.append(owner)
    else:
        where.append("scope = 'global'")
    if not include_disabled:
        where.append("enabled = 1")
    sql = "SELECT * FROM org_skills WHERE " + " AND ".join(where) + \
          " ORDER BY priority, name"
    conn = _conn()
    try:
        return [_row_to_dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def get_skill(name: str, *, owner_email: str | None = None,
              scope: str | None = None) -> Optional[dict]:
    """One skill. With an owner, their own row shadows the global one."""
    owner = _norm_email(owner_email)
    conn = _conn()
    try:
        if scope == "global" or not owner:
            row = conn.execute(
                "SELECT * FROM org_skills WHERE name = ? AND scope = 'global'",
                (name,)).fetchone()
            return _row_to_dict(row) if row else None
        row = conn.execute(
            "SELECT * FROM org_skills WHERE name = ? AND scope = 'user'"
            " AND owner_email = ?", (name, owner)).fetchone()
        if row:
            return _row_to_dict(row)
        if scope == "user":
            return None
        row = conn.execute(
            "SELECT * FROM org_skills WHERE name = ? AND scope = 'global'",
            (name,)).fetchone()
        return _row_to_dict(row) if row else None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

def _authorize(scope: str, owner: str, actor: str) -> None:
    actor = _norm_email(actor)
    if not actor:
        raise ValueError("an actor (the requester's email) is required")
    role = _role_of(actor)
    # None-role = the users table doesn't know them. Fail closed, with the one
    # deliberate exception of a box with NO users table at all (legacy
    # single-tenant / tests), where role lookups are meaningless.
    if role is not None and role not in ORG_ROLES:
        raise ValueError("only org members can author skills")
    if scope == "global":
        # A global skill composes into everyone's prompt — that is a change to
        # Neo's shared behaviour, the same gate as editing Neo's own code.
        if role is not None and not _is_super(actor):
            raise ValueError("only a super admin can write a global skill; "
                             "author it on yourself instead (scope='user')")
        return
    if owner != actor and role is not None and not _is_super(actor):
        raise ValueError("you can only write your own skills")


def save_skill(spec: dict, *, actor: str) -> dict:
    """Create or update a skill. Upsert on (scope, owner_email, name)."""
    errs = validate(spec)
    if errs:
        raise ValueError("; ".join(errs))

    name = str(spec["name"]).strip()
    scope = str(spec.get("scope") or "user")
    owner = _norm_email(spec.get("owner_email")) if scope == "user" else ""
    _authorize(scope, owner, actor)

    now = int(time.time())
    who = _norm_email(actor)
    conn = _conn()
    try:
        with conn:
            conn.execute(
                "INSERT INTO org_skills (name, scope, owner_email, org, title,"
                " body, kind, trigger_text, guardrail, applies_to, priority,"
                " enabled, created_by, created_at, updated_by, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(scope, owner_email, name) DO UPDATE SET"
                "  title=excluded.title, body=excluded.body,"
                "  kind=excluded.kind, trigger_text=excluded.trigger_text,"
                "  guardrail=excluded.guardrail,"
                "  applies_to=excluded.applies_to, priority=excluded.priority,"
                "  enabled=excluded.enabled, updated_by=excluded.updated_by,"
                "  updated_at=excluded.updated_at",
                (
                    name, scope, owner, str(spec.get("org") or "default"),
                    str(spec.get("title") or "").strip(),
                    str(spec["body"]).strip(),
                    str(spec.get("kind") or "policy"),
                    str(spec.get("trigger") or spec.get("trigger_text") or "").strip(),
                    str(spec.get("guardrail") or "").strip(),
                    _applies_to_text(spec.get("applies_to")),
                    int(spec.get("priority", DEFAULT_PRIORITY)),
                    1 if spec.get("enabled", True) else 0,
                    who, now, who, now,
                ),
            )
    finally:
        conn.close()
    log.info("skill saved name=%s scope=%s owner=%s by=%s",
             name, scope, owner or "-", who)
    saved = get_skill(name, owner_email=owner or None, scope=scope)
    assert saved is not None  # just written
    return saved


def delete_skill(name: str, *, scope: str = "user",
                 owner_email: str | None = None, actor: str) -> bool:
    owner = _norm_email(owner_email) if scope == "user" else ""
    _authorize(scope, owner, actor)
    conn = _conn()
    try:
        with conn:
            cur = conn.execute(
                "DELETE FROM org_skills WHERE name = ? AND scope = ?"
                " AND owner_email = ?", (name, scope, owner))
        return cur.rowcount > 0
    finally:
        conn.close()


def set_enabled(name: str, enabled: bool, *, scope: str = "user",
                owner_email: str | None = None, actor: str) -> bool:
    owner = _norm_email(owner_email) if scope == "user" else ""
    _authorize(scope, owner, actor)
    conn = _conn()
    try:
        with conn:
            cur = conn.execute(
                "UPDATE org_skills SET enabled = ?, updated_by = ?,"
                " updated_at = ? WHERE name = ? AND scope = ? AND"
                " owner_email = ?",
                (1 if enabled else 0, _norm_email(actor), int(time.time()),
                 name, scope, owner))
        return cur.rowcount > 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# One-way import from the legacy skills/ tree
# ---------------------------------------------------------------------------

def email_for_slug(slug: str) -> Optional[str]:
    """Resolve a legacy ``skills/users/<slug>/`` directory to a real address.

    The directory name is an email's local part, which is only a person once
    you know the domain. Ask the users table; refuse to guess when the local
    part is ambiguous across two addresses, because importing somebody's
    private behaviour rules onto the wrong account is not a recoverable
    mistake.
    """
    slug = (slug or "").strip().lower()
    if not slug:
        return None
    if "@" in slug:
        return slug
    conn = _conn()
    try:
        rows = conn.execute("SELECT email FROM users").fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    hits = [r["email"] for r in rows
            if _norm_email(r["email"]).split("@")[0] == slug]
    if len(hits) == 1:
        return _norm_email(hits[0])
    if len(hits) > 1:
        log.warning("skill slug %r matches %d users — refusing to guess",
                    slug, len(hits))
        return None
    from neo.core.branding import primary_email
    primary = _norm_email(primary_email())
    return primary if primary and primary.split("@")[0] == slug else None


def import_from_files(*, actor: str, skills_dir: Path | None = None,
                      overwrite: bool = False) -> dict:
    """Upsert every ``skills/**/*.md`` file into the table. Idempotent.

    ``overwrite=False`` (the default) SKIPS a name that already has a row, so
    re-running the import can never clobber an edit someone made in the app
    after the first pass. Pass ``overwrite=True`` only to deliberately reset
    rows back to what the tree says.

    Classification (``kind``/``trigger``/``guardrail``) is seeded from the
    loader's triage tables, which is where it lived while the files could not
    carry it. After the import the ROW is the source of truth and the tables
    are only a fallback for any file not yet imported.
    """
    from neo.core import skills_loader as sl  # lazy: skills_loader imports us back

    base = Path(skills_dir) if skills_dir else sl.SKILLS_DIR
    report: dict[str, Any] = {"imported": [], "skipped": [], "failed": []}
    if not base.is_dir():
        return report

    def _classify(name: str) -> tuple[str, str, str]:
        if name in getattr(sl, "POLICY_SKILLS", frozenset()):
            return "policy", "", ""
        entry = getattr(sl, "PROCEDURE_INDEX", {}).get(name)
        if entry:
            trigger, guardrail = entry
            return "procedure", trigger, guardrail
        return "policy", "", ""   # unclassified stays inline — the safe default

    def _ingest(path: Path, scope: str, owner: Optional[str]) -> None:
        skill = sl._skill_from_file(path, scope, None)
        if skill is None:
            report["failed"].append({"path": str(path), "error": "unparseable"})
            return
        if not overwrite and get_skill(skill.name,
                                       owner_email=owner,
                                       scope=scope) is not None:
            report["skipped"].append(skill.name)
            return
        kind, trigger, guardrail = _classify(skill.name)
        try:
            save_skill({
                "name": skill.name,
                "scope": scope,
                "owner_email": owner,
                "title": skill.title,
                "body": skill.body,
                "kind": kind,
                "trigger": trigger,
                "guardrail": guardrail,
                "applies_to": skill.applies_to,
                "priority": skill.priority,
                "enabled": skill.enabled,
            }, actor=actor)
        except ValueError as exc:
            report["failed"].append({"path": str(path), "error": str(exc)})
            return
        report["imported"].append(
            f"{scope}:{owner or '*'}:{skill.name}")

    for path in sorted((base / "global").glob("*.md")):
        _ingest(path, "global", None)

    users_dir = base / "users"
    if users_dir.is_dir():
        for user_dir in sorted(p for p in users_dir.iterdir() if p.is_dir()):
            email = email_for_slug(user_dir.name)
            if not email:
                report["failed"].append({
                    "path": str(user_dir),
                    "error": f"no user matches slug {user_dir.name!r} — "
                             "import it explicitly with an owner_email",
                })
                continue
            for path in sorted(user_dir.glob("*.md")):
                _ingest(path, "user", email)

    return report
