"""Per-user connection (credential) store — the multi-tenant foundation.

Today Neo is single-tenant: every connection is one fixed file in
``<creds dir>/`` (the super admin's tokens + service accounts),
and the dashboard shows that one global set to whoever logs in. The product
is meant to be multi-user: each person signs in and sees/connects only THEIR
own accounts; in a thread Neo can borrow a teammate's connection (gated by
the sensitivity gate) when the requester lacks one.

This module is P1: the foundation that makes connections user-scoped WITHOUT
breaking the existing single-tenant consumers.

Design:
  * A user is identified by a canonical key = their login email (lowercased).
    External identities (Slack user-id, phone) map to it via an identity
    registry (``user_identity.json``).
  * Per-user tokens live at ``credentials/users/<email>/<token_file>``.
  * The PRIMARY user (owner decision) keeps the LEGACY flat paths so every current
    consumer (runner, ms_graph, github_app, gmail) keeps reading the
    exact same files — zero migration risk. New/other users get the new
    per-user layout.
  * Service-account / org-shared connections resolve to ``credentials/`` (or
    ``credentials/shared/``) regardless of user.

Later phases scope the web app dashboard + OAuth callbacks (P2), the brain's
identity resolution + cross-user borrow (P3), and migrate consumers (P4).
"""
from __future__ import annotations

import json
import logging
import os
from neo.core.config import setting, env_get
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from neo.core.branding import assistant_name as _brand
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry

def _primary() -> str:
    """The instance's primary user (env → org_config → ""). Resolved per call:
    no org's address lives in code, and a box that changes it in Settings must
    not need a restart."""
    try:
        from neo.core import org_config
        return org_config.primary_user_email()
    except Exception:  # noqa: BLE001
        return (os.environ.get("NEO_PRIMARY_USER")
                or setting("PRIMARY_USER") or "").strip().lower()


def __getattr__(name: str):  # PEP 562: keep ``connections.PRIMARY_USER`` working
    if name == "PRIMARY_USER":
        return _primary()
    raise AttributeError(name)


def _base() -> Path:
    """Credentials dir — single source of truth is the registry's creds_dir()
    (honors the NEO_CREDS_DIR test override)."""
    return _registry().creds_dir()


def _users_dir() -> Path:
    return _base() / "users"


def _identity_file() -> Path:
    return _base() / "user_identity.json"


def _norm(email: str | None) -> str | None:
    return email.strip().lower() if email else None


# --- identity registry: external id -> canonical email ----------------------

def _load_identity() -> dict[str, Any]:
    try:
        return json.loads(_identity_file().read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def _save_identity(data: dict[str, Any]) -> None:
    _identity_file().parent.mkdir(parents=True, exist_ok=True)
    tmp = _identity_file().with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, _identity_file())


def register_identity(
    email: str, *, slack_uid: str | None = None, phone: str | None = None,
    aliases: list[str] | None = None,
) -> str:
    """Link external identities to a canonical PERSON (keyed by email).

    A person can own multiple accounts: ``aliases`` are secondary login
    emails (e.g. adm-jane@) that resolve to this same person, so all their
    connections pool together. Idempotent; merges. Returns the canonical key.
    """
    key = _norm(email)
    if not key:
        raise ValueError("email required")
    data = _load_identity()
    rec = data.get(key, {"email": key, "slack_uids": [], "phones": [], "aliases": []})
    rec.setdefault("aliases", [])
    if slack_uid and slack_uid not in rec["slack_uids"]:
        rec["slack_uids"].append(slack_uid)
    if phone and phone not in rec["phones"]:
        rec["phones"].append(phone)
    for a in (aliases or []):
        an = _norm(a)
        if an and an != key and an not in rec["aliases"]:
            rec["aliases"].append(an)
    data[key] = rec
    _save_identity(data)
    return key


def canonical_user(
    *, email: str | None = None, slack_uid: str | None = None,
    phone: str | None = None,
) -> str | None:
    """Resolve any external identity to the canonical PERSON key (email).

    A login email that is a registered ALIAS of a person resolves to that
    person (so a person's multiple accounts pool their connections). An
    unregistered email resolves to itself. slack_uid / phone scan the
    registry. Returns None if unknown.

    Emails also consult the DB-backed alias map
    (``user_aliases`` in state.db via identity.db_alias) — the ownership
    audit found people appearing under non-org addresses (Slack workspace
    profiles, old employers). This EXTENDS the seam in place, so every
    existing consumer (token_path/flag_path/is_primary, Teams sender
    mapping) picks up aliases with no call-site change.
    """
    data = _load_identity()
    if email:
        e = _norm(email)
        if e in data:
            return e
        for key, rec in data.items():
            if e in [_norm(a) for a in rec.get("aliases", [])]:
                return key
        try:
            from neo.core.identity import db_alias  # lazy: avoid import cycle at load
            hit = db_alias(e)
            if hit:
                return _norm(hit)
        except Exception:  # noqa: BLE001 — alias map is best-effort
            pass
        return e
    for key, rec in data.items():
        if slack_uid and slack_uid in rec.get("slack_uids", []):
            return key
        if phone and phone in rec.get("phones", []):
            return key
    return None


# --- connection path resolution ---------------------------------------------

def _registry():
    from neo.core import integrations_registry  # noqa: WPS433
    return integrations_registry


def _legacy_filename(conn_slug: str) -> str | None:
    """The flat token filename the single-tenant store uses for this slug."""
    reg = _registry()
    ig = reg.get_integration(conn_slug)
    return ig.token_file if ig else None


def _flag_filename(conn_slug: str) -> str | None:
    reg = _registry()
    ig = reg.get_integration(conn_slug)
    return ig.flag_file if ig else None


def user_creds_dir(user: str) -> Path:
    n = _norm(user)
    if not n:
        # No user and no configured primary user: the shared base dir is the
        # neutral answer (it is where an unowned/legacy token lives) — never
        # crash on a None path segment, never invent an owner.
        return _base()
    return _users_dir() / n


# --- the ACCOUNT dimension -------------------------------------
#
# WHY THIS EXISTS. token_path(user, slug) is keyed (person, slug) -> ONE token.
# So holding a second account with the same provider REQUIRED a second registry
# slug, which is how a person's second login turns into another shipped row, and
# how a per-person browser slug appears. A shipped row named after one human
# is the anti-pattern the runtime-app layer exists to stop.
#
# The fix is a third key, not a fourth slug: (person, slug, ACCOUNT). One
# `google` row holds a person's work AND personal Google; one `airbnb_browser`
# row holds several people's sessions.
#
#   account=None  -> the person's DEFAULT slot. Byte-identical to the old
#                    path, so every existing caller is untouched.
#   account="x"   -> users/<person>/accounts/<x>/<token_file>
#
# Named accounts ALWAYS live in the per-user namespace, even for the primary
# user: the flat creds dir is the single-tenant default slot and must not grow
# a second occupant.

_ACCOUNT_MAX = 128


def safe_account(account: str) -> str:
    """Normalize an account label into ONE path segment, or raise.

    The label is usually an email the user controls, so it is untrusted input
    that becomes a directory name. Everything that could escape the namespace
    is refused rather than rewritten: a silently-rewritten label would resolve
    two different accounts to one token file.
    """
    a = (account or "").strip().lower()
    if not a:
        raise ValueError("account label is empty")
    if len(a) > _ACCOUNT_MAX:
        raise ValueError(f"account label longer than {_ACCOUNT_MAX} chars")
    if a in (".", ".."):
        raise ValueError("account label may not be a path reference")
    if any(c in a for c in ("/", "\\", "\0")) or a.startswith("."):
        raise ValueError(
            f"account label {account!r} may not contain a path separator or "
            "start with a dot"
        )
    # Belt: whatever the checks above missed must still be one quiet segment.
    if not re.fullmatch(r"[a-z0-9._+@-]+", a):
        raise ValueError(
            f"account label {account!r} has characters outside "
            "a-z 0-9 . _ + @ -"
        )
    return a


def account_dir(user: str | None, conn_slug: str, account: str) -> Path:
    """Directory holding ``user``'s credential for a NAMED account.

    Grouped by ACCOUNT, not by slug: ``users/<person>/accounts/<account>/``
    holds everything that identity has connected, and providers are told
    apart by the token FILENAME inside it (already provider-unique). So
    ``conn_slug`` does NOT appear in the path. It stays in the signature
    because every caller has it, because `account_dir(user, slug, account)`
    reads the same way as the `token_path(user, slug, account=...)` beside
    it, and because a future per-slug layout would need it -- not because
    it is used here.
    """
    key = canonical_user(email=user) or _norm(user) or _primary()
    return user_creds_dir(key) / "accounts" / safe_account(account)


def _per_user_only(conn_slug: str) -> bool:
    """True when this integration's credential must NEVER resolve to the
    legacy flat path — not even for the primary user (Integration.per_user_only,
    the read-never belt for e.g. the shared slack_user_token.json)."""
    reg = _registry()
    ig = reg.get_integration(conn_slug)
    return bool(ig and getattr(ig, "per_user_only", False))


def identity_mode(conn_slug: str) -> str:
    """The integration's declared identity_mode ("personal" | "org" |
    "split"). An unknown slug or unset mode fails CLOSED to "personal" —
    the strictest interpretation (own credential only, no sharing)."""
    reg = _registry()
    ig = reg.get_integration(conn_slug)
    mode = (getattr(ig, "identity_mode", "") or "").strip().lower() if ig else ""
    return mode if mode in ("personal", "org", "split") else "personal"


def flag_path(
    user: str | None, conn_slug: str, *, account: str | None = None,
) -> Path | None:
    """Path to ``user``'s enable-flag for ``conn_slug`` (None if no flag).

    Primary/None → legacy flat path; other users → per-user namespace.
    per_user_only integrations resolve to the per-user namespace for EVERYONE
    (primary included) — the flat flag is read-never.

    ``account`` selects one of several accounts this person holds with the
    same provider; None is their default slot (see the ACCOUNT dimension note
    above).
    """
    fname = _flag_filename(conn_slug)
    if not fname:
        return None
    if account is not None:
        return account_dir(user, conn_slug, account) / fname
    # Resolve aliases first: a person's secondary login (e.g. adm-jane@)
    # must pool with the primary's connections, not get an empty namespace.
    key = canonical_user(email=user) or _norm(user)
    if key is None:
        # Phase I-0 telemetry: the None->primary branch, recorded not changed.
        log_principal_failopen("flag_path", person=user, app=conn_slug)
    if _per_user_only(conn_slug):
        return user_creds_dir(key or _primary()) / fname
    if key is None or key == _primary():
        return _base() / fname
    return user_creds_dir(key) / fname


def token_path(
    user: str | None, conn_slug: str, *, account: str | None = None,
) -> Path:
    """Path to ``user``'s token file for ``conn_slug``.

    PRIMARY user (or an unknown/None user that we treat as primary for
    back-compat) resolves to the LEGACY flat path so existing consumers are
    untouched. Any other user resolves to their per-user namespace.

    EXCEPTION (identity/gating): a per_user_only integration (e.g.
    slack) resolves to the per-user namespace for EVERYONE, primary included.
    The legacy flat file for those slugs is read-never by construction.

    ``account`` selects WHICH of this person's accounts with this
    provider — None is their default slot and resolves exactly as before.
    """
    fname = _legacy_filename(conn_slug) or f"{conn_slug}.json"
    if account is not None:
        return account_dir(user, conn_slug, account) / fname
    # Resolve aliases first (see flag_path): adm-jane@ → jane@ → legacy files.
    key = canonical_user(email=user) or _norm(user)
    if key is None:
        # Phase I-0 telemetry: an unresolvable user resolves to the PRIMARY's
        # flat token file here. Recorded, not changed (see the block at
        # the foot of this module).
        log_principal_failopen("token_path", person=user, app=conn_slug)
    if _per_user_only(conn_slug):
        return user_creds_dir(key or _primary()) / fname
    if key is None or key == _primary():
        return _base() / fname
    return user_creds_dir(key) / fname


def is_primary(user: str | None) -> bool:
    if not user:
        # Phase I-1: nobody is not the primary. ECHO_PRINCIPAL_FAILOPEN=1
        # restores the old answer.
        log_principal_failopen("is_primary", person=user)
        return failopen_enabled()
    return (canonical_user(email=user) or _norm(user)) == _primary()


def require_person(person: str | None) -> str:
    """The named person behind a credential WRITE or other file-level act.

    token_path / flag_path / list_accounts answer the PRIMARY's flat file for
    None or "" (they are path helpers: dashboards, OAuth callbacks and tools
    use them, and the grant itself is decided by credentials_for). A caller
    that OPENS, OVERWRITES or MOVES that file on someone's behalf must first
    know who that someone is, or a blank sender silently lands on the
    primary's file. Raises CredentialDenied for None, blank and
    "unverified:<x>"; an org job names itself with AUTOMATION_PRINCIPAL().
    ECHO_PRINCIPAL_FAILOPEN=1 restores the old behaviour (returns "")."""
    p = (person or "").strip()
    if (not p or p.lower().startswith("unverified:")) and not failopen_enabled():
        log_principal_failopen("require_person", person=person)
        raise CredentialDenied(_UNRESOLVED_REASON)
    return p


def _default_pointer(user: str | None, conn_slug: str) -> Path:
    key = canonical_user(email=user) or _norm(user) or _primary()
    return user_creds_dir(key) / "accounts" / f"{conn_slug}.default"


def default_account(user: str | None, conn_slug: str) -> str | None:
    """Which named account is this person's DEFAULT for ``conn_slug``.

    None means "the unnamed default slot" — the legacy path. A pointer at a
    deleted account is treated as absent rather than followed into a missing
    file, so removing an account can never strand the provider.
    """
    try:
        name = _default_pointer(user, conn_slug).read_text().strip()
    except OSError:
        return None
    if not name:
        return None
    try:
        safe = safe_account(name)
    except ValueError:
        return None
    return safe if account_dir(user, conn_slug, safe).exists() else None


def set_default_account(
    user: str | None, conn_slug: str, account: str | None,
) -> None:
    """Point this person's default for ``conn_slug`` at ``account``.

    ``account=None`` clears the pointer (back to the unnamed default slot).
    """
    ptr = _default_pointer(user, conn_slug)
    if account is None:
        ptr.unlink(missing_ok=True)
        return
    safe = safe_account(account)
    ptr.parent.mkdir(parents=True, exist_ok=True)
    tmp = ptr.with_suffix(".default.tmp")
    tmp.write_text(safe)
    os.replace(tmp, ptr)


def list_accounts(user: str | None, conn_slug: str) -> list[dict[str, Any]]:
    """Every account ``user`` holds with ``conn_slug``, newest-agnostic order.

    Each entry: ``{account, path, is_default, label}``. ``account`` is None
    for the unnamed default slot — the one every single-account person has
    and the one the legacy flat path points at. ``label`` prefers the
    provider-reported address recorded in the token blob (the OAuth callback
    stamps ``account``), falling back to the directory name, so the dashboard
    can show "member@example.com" rather than a slug.
    """
    out: list[dict[str, Any]] = []
    fname = _legacy_filename(conn_slug) or f"{conn_slug}.json"
    chosen = default_account(user, conn_slug)

    base = token_path(user, conn_slug)
    base_label = ""
    if base and base.exists():
        base_label = (_account_label(base) or "").strip().lower()
        out.append({
            "account": None,
            "path": base,
            "is_default": chosen is None,
            "label": _account_label(base) or "default",
        })

    key = canonical_user(email=user) or _norm(user) or _primary()
    adir = user_creds_dir(key) / "accounts"
    if adir.exists():
        for d in sorted(adir.iterdir()):
            if not d.is_dir() or not (d / fname).exists():
                continue
            if base_label and d.name == base_label:
                # ONE ROW PER ADDRESS: the Google
                # connect writes a named slot for every address AND keeps the
                # unnamed default slot for the first one. Both files are the
                # same address; listing it twice would show one Google
                # account as two. The unnamed slot is the one readers refresh.
                if chosen == d.name:
                    out[0]["is_default"] = True
                continue
            out.append({
                "account": d.name,
                "path": d / fname,
                "is_default": chosen == d.name,
                "label": _account_label(d / fname) or d.name,
            })
    return out


def _account_label(path: Path) -> str | None:
    """The provider-reported address inside a token blob, if it is JSON that
    carries one. Best-effort: a cookie jar or an api-key file has none."""
    try:
        blob = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(blob, dict):
        return None
    for field in ("account", "email", "username", "login"):
        val = blob.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def resolve_account(
    user: str | None, conn_slug: str, account: str | None = None,
) -> str | None:
    """The account to actually use: the explicit one, else this person's
    default pointer, else None (the unnamed slot)."""
    if account is not None:
        return safe_account(account)
    return default_account(user, conn_slug)


# --- P3: cross-person connection resolution + borrow ------------------------
#
# Policy (the coherent model):
#   1. The requesting PERSON's OWN connection is used freely (their multiple
#      accounts pool via the identity registry) — no approval.
#   2. If they don't have it, Neo BORROWS a teammate's connection — which
#      requires that owner's approval (reuse the approvals magic-link flow).
#   3. If nobody has it, there's nothing to use.

@dataclass
class Resolution:
    slug: str
    requester: str | None          # canonical key of the asking person
    owner: str | None              # whose connection will be used
    token_path: Path | None
    source: str                    # "own" | "borrowed" | "none"
    requires_approval: bool        # borrowed → owner must approve
    deny_reason: str | None = None  # human-friendly message when denied outright


def find_owners(conn_slug: str) -> list[str]:
    """Canonical users who currently have a token for ``conn_slug``.

    Primary (legacy flat file) first, then per-user namespaces.
    """
    owners: list[str] = []
    primary_tp = token_path(_primary(), conn_slug)
    if primary_tp and primary_tp.exists():
        owners.append(_primary())
    ud = _users_dir()
    fname = _legacy_filename(conn_slug) or f"{conn_slug}.json"
    if ud.exists():
        for d in sorted(ud.iterdir()):
            if d.is_dir() and d.name != _primary() and (d / fname).exists():
                owners.append(d.name)
    return owners


def resolve_connection(requester: str | None, conn_slug: str) -> Resolution:
    """Decide which connection Neo should use for ``requester`` needing
    ``conn_slug``: their own (free), else a borrowed teammate's (needs the
    owner's approval), else none. ``requester`` is a canonical key (or an
    email/identity that resolves to one)."""
    canon = canonical_user(email=requester) if requester and "@" in str(requester) else (
        requester if requester is None else (canonical_user(slack_uid=requester) or canonical_user(email=requester))
    )
    own = token_path(canon, conn_slug)
    if own and own.exists():
        return Resolution(conn_slug, canon, canon, own, "own", False)
    donors = [o for o in find_owners(conn_slug) if o != canon]
    if donors:
        donor = donors[0]
        # Sharing policy (owner decision): the DONOR's per-connection knob.
        #   personal -> not borrowable at all
        #   approve  -> borrowable, each borrower needs the owner's approval
        #   org      -> any org member resolves it freely, no approval
        policy = _sharing_policy(conn_slug)
        if policy == "personal":
            return Resolution(conn_slug, canon, None, None, "none", False)
        # GUEST EXCLUSION (owner decision identity layer): 'org' means "any
        # ORG MEMBER" — a guest (external collaborator on shared threads) is
        # registered but NOT an org member, so the org-wide free grant must
        # not apply to them. Deny outright with a friendly message rather
        # than silently downgrading to approval — a guest reaching for the
        # org's shared tokens is out of scope, full stop. ('approve'-policy
        # borrowing is untouched: the owner's explicit approval still gates
        # each use, guest or not.)
        if policy == "org" and _user_role(canon) == "guest":
            return Resolution(
                conn_slug, canon, None, None, "none", False,
                deny_reason=(
                    "This connection is shared with this org's members only. "
                    f"You have guest access, so {_brand()} can't use it on your "
                    "behalf — ask your contact in the org to run this step, "
                    "or to upgrade your access."
                ),
            )
        needs_approval = policy != "org"
        return Resolution(conn_slug, canon, donor, token_path(donor, conn_slug), "borrowed", needs_approval)
    return Resolution(conn_slug, canon, None, None, "none", False)


def _state_db() -> Path:
    """state.db location — honors the NEO_STATE_DB override the rest of
    the codebase (identity, tests) already uses."""
    from neo.core import paths
    return Path(paths.state_db_path())


def _sharing_policy(conn_slug: str) -> str:
    """Read the connection's sharing policy from state.db (default:
    'approve' — the pre-policy behavior was borrow-with-approval, so absent
    an explicit setting nothing gets more open OR more closed than before)."""
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{_state_db()}?mode=ro", uri=True, timeout=5)
        row = conn.execute(
            "SELECT policy FROM connection_sharing WHERE slug = ?", (conn_slug,)
        ).fetchone()
        conn.close()
        return (row[0] if row else "approve") or "approve"
    except Exception:  # noqa: BLE001 — table may not exist yet
        return "approve"


# --- "Ask me first": who may say yes, and whether they said it ----------------

def connection_approvers(app: str) -> list[str]:
    """Whose yes lets somebody else act through ``app``'s shared sign-in.

    An app a person registered answers to its owner and the co-owners they
    appointed, as long as they are still members. Everything else (a built-in,
    a shipped record, an app whose owners all left) answers to the primary
    user. [] when even that is unknown: then nobody can approve."""
    from neo.domain import org_apps  # noqa: WPS433 (it imports this module)
    owner = org_apps._owner_of(app)  # noqa: SLF001
    named = [] if owner in (None, "", org_apps.SYSTEM_OWNER) else [
        owner, *org_apps.list_owners(app)]
    primary = _primary()
    out: list[str] = []
    for person in named:
        e = (person or "").strip().lower()
        if e and e not in out and (
                e == primary or _user_role(e) not in (None, "guest")):
            out.append(e)
    return out or ([primary] if primary else [])


def shared_use_approved(canon: str | None, app: str) -> bool:
    """Did a CURRENT owner of ``app`` say yes to ``canon`` using its shared
    sign-in, and does that yes still stand? Read live on every use. It ends when
    it is taken back, when whoever gave it no longer owns the app, when the app
    is deleted (one registered later under the same name starts with no yes) and
    when the borrower stops being a member. Any fault is a no."""
    import sqlite3
    who = _norm(canon)
    slug = (app or "").strip().lower()
    if not who or not slug:
        return False
    try:
        conn = sqlite3.connect(f"file:{_state_db()}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT policy FROM connection_sharing WHERE slug = ?",
                               (slug,)).fetchone()
            if row and (row[0] or "approve") != "approve":
                return False
            role = conn.execute("SELECT role FROM users WHERE email = ?",
                                (who,)).fetchone()
            if not role or (role[0] or "").strip().lower() in ("", "guest"):
                return False
            grants = conn.execute(
                "SELECT * FROM connection_grants WHERE"
                " borrower_email = ? AND provider = ? AND status = 'active'",
                (who, slug)).fetchall()
        finally:
            conn.close()
        if not grants:
            return False
        from neo.domain import org_apps  # noqa: WPS433
        approvers = connection_approvers(slug)
        return any(g["owner_email"] in approvers and org_apps.same_registration(
            slug, g["app_mark"] if "app_mark" in g.keys() else None, g["updated_at"])
            for g in grants)
    except Exception:  # noqa: BLE001 — unknown is not a yes
        return False


def org_credential_file(app: str) -> Path:
    """Where ``app``'s one shared sign-in is kept (it may not exist)."""
    named = _base() / (_legacy_filename(app) or f"{app}.json")
    return _browser_capture_fallback(named, app) or named


def has_org_credential(app: str) -> bool:
    return _stat_state(org_credential_file(app)) == "ok"


# --- identity/gating: THE credential choke point ---------------------
#
# Rule 2 of the model: Neo-for-X uses ONLY X's credentials. Every consumer
# that loads a token on behalf of a requester goes through credentials_for();
# it dispatches on the integration's declared identity_mode:
#
#   personal → X's own per-user credential or NOTHING (the caller emits a
#              CONNECT_CARD for X). There is NO shared-token fallback and no
#              borrowing — another person's token is never returned.
#   org      → the single org credential behind the existing sharing policy
#              (personal/approve/org; guests ALWAYS denied). Every resolved
#              use is attributed in connection_use_log.
#   split    → personal leg first; org leg as the fallback under org rules.

@dataclass
class CredentialGrant:
    """The choke point's answer: which credential (if any) requester may use.

    ``source``: "own" | "org" | "none". ``token_path`` is None unless the
    grant is usable right now (an org grant that still needs the owner's
    approval carries requires_approval=True and NO token_path — the approval
    flow, not the caller, hands out the token after consent)."""
    slug: str
    requester: str | None            # canonical email of the asking person
    owner: str | None                # whose credential: requester, or "org"
    token_path: Path | None
    mode: str                        # integration identity_mode
    source: str                      # "own" | "org" | "none"
    requires_approval: bool = False
    deny_reason: str | None = None

    @property
    def available(self) -> bool:
        return self.token_path is not None and not self.requires_approval


# (canon, app) -> (monotonic time, reason-or-None). See _app_hidden_from.
_hidden_memo: dict[tuple[str | None, str], tuple[float, str | None]] = {}


def _app_hidden_from(canon: str | None, app: str) -> str | None:
    """Reason this person may not use ``app``, or None.

    Only speaks about RUNTIME app records: built-in integrations belong to the
    deployment, not to a person, so they have no visibility to check. Fails
    OPEN on any error — a database hiccup must not lock everyone out of every
    connection, and the identity_mode dispatch below is still the real wall.
    """
    import os
    import time

    # This runs on EVERY wrapper call, from many threads at once (a
    # dashboard refresh alone once resolved one credential 42 times
    # in a few seconds from 8 threads). Previously, each call loaded
    # EVERY app record with its shares and owners (``list_specs``: 1 + 3N
    # SQLite connections) to answer a question about one slug — the
    # 600k-context-switch convoy that stalled the web app's event loop at boot and
    # every five minutes after. One record now, and a short memo collapses
    # the burst; a share or visibility change is honoured within the window.
    key = (canon, app)
    ttl = float(setting("APP_HIDDEN_MEMO_SECS", "5"))
    hit = _hidden_memo.get(key)
    now = time.monotonic()
    if hit is not None and now - hit[0] < ttl:
        return hit[1]
    try:
        from neo.domain import org_apps  # noqa: WPS433 — lazy; avoids an import cycle

        facts = org_apps.visibility_facts(app)
        if facts is None:
            reason = None  # built-in, or no such record: not our business
        else:
            owner = facts["owner"] or ""
            shared = {str(e).strip().lower() for e in facts["shares"]}
            in_group = False
            if canon and facts["group_shares"]:
                try:
                    from neo.core import org_groups  # noqa: WPS433
                    mine = set(org_groups.group_ids_of(canon.strip().lower()))
                    in_group = bool(mine & set(facts["group_shares"]))
                except Exception:  # noqa: BLE001 — groups never lock anyone out
                    in_group = False
            if org_apps.visible_to(canon, owner=owner or None,
                                   visibility=facts["visibility"],
                                   shares=sorted(shared),
                                   in_shared_group=in_group,
                                   co_owners=facts.get("co_owners") or ()):
                reason = None
            else:
                reason = (f"'{app}' is a private app owned by "
                          f"{owner or 'someone else'} and isn't shared with you")
    except Exception:  # noqa: BLE001 — fail open; identity_mode still gates
        return None  # never memoised: a hiccup must not stick for the window
    _hidden_memo[key] = (now, reason)
    return reason


def _canon_requester(person: str | None) -> str | None:
    """Canonical email for whoever is asking, or None when unresolvable.

    Factored out of credentials_for so the fail-open telemetry wrapper and
    the resolver itself agree on the answer and pay for it once.
    """
    if person is not None and not str(person).strip():
        return None      # blank is not a person
    return canonical_user(email=person) if person and "@" in str(person) else (
        None if person is None
        else (canonical_user(slack_uid=person) or canonical_user(email=person))
    )


def _known_principal(canon: str | None) -> bool:
    """Is ``canon`` somebody this Neo knows: the primary user, a row in the
    users table, or a person in the identity registry? An address that merely
    LOOKS like an email proves nothing (canonical_user returns unregistered
    input unchanged)."""
    if not canon:
        return False
    if canon == _primary():
        return True
    if _user_role(canon) is not None:
        return True
    try:
        return canon in _load_identity()
    except Exception:  # noqa: BLE001
        return False


_UNRESOLVED_REASON = (
    "requester identity unresolved: refusing to assume the primary user. "
    "Sign in as a Neo member (or have the org run this step) to use this "
    "connection.")
_REMOVED_REASON = (
    "this person was removed from this Neo, so no sign-in is used for them. "
    "An admin has to invite them back.")
_UNKNOWN_REASON = (
    "this requester is not a Neo member, so there is no account to act for. "
    "Ask a member of the org to run this step.")


def _was_removed(canon: str) -> bool:
    """Removed by an admin and not invited back? Their saved sign-ins stay on
    disk and are used for nobody. Unreadable database = yes: no sign-in."""
    from neo.core import removed_members
    try:
        return removed_members.refused(_state_db(), canon)
    except Exception:  # noqa: BLE001
        logging.getLogger("neo.core.connections").warning(
            "removed-member check failed; no sign-in used", exc_info=True)
        return True


def _unknown_requester_denial(person: str | None, canon: str | None) -> str | None:
    """Plain reason an unresolved or unknown requester gets nothing, else None.

    Unresolved (None, blank, "unverified:<name>") means we do not know who is
    asking. Unknown means the name is not a Neo account: not the primary, not
    in the users table, not in the identity registry, and with no vault of
    their own. A person who has their own vault but no row still keeps their
    own personal credential; the ORG leg additionally requires a known principal
    (see _credentials_for).
    """
    if canon is None or str(canon).startswith("unverified:"):
        return _UNRESOLVED_REASON
    if _was_removed(canon):
        return _REMOVED_REASON
    if _known_principal(canon):
        return None
    try:
        if user_creds_dir(canon).is_dir():
            return None
    except Exception:  # noqa: BLE001
        pass
    return _UNKNOWN_REASON


def credentials_for(
    person: str | None,
    app: str,
    *,
    action: str | None = None,
    task_number: int | None = None,
    account: str | None = None,
) -> CredentialGrant:
    """THE credential choke point — see :func:`_credentials_for` for the
    resolution rules.

    This wrapper exists for ONE reason (Phase I-0, docs/IDENTITY_V2_PLAN.md):
    an unresolvable requester currently resolves to the PRIMARY user's
    credentials, and before that can be made to resolve to NOTHING we have to
    know which callers actually depend on it. Behaviour is unchanged; the
    call site is recorded. It is also the single place the flip (and its
    ``ECHO_PRINCIPAL_FAILOPEN`` rollback switch) will land.
    """
    canon = _canon_requester(person)
    if failopen_enabled():
        # Rollback switch (default OFF). Loud on purpose: every use is a
        # WARNING and an inventory row.
        if canon is None or not _known_principal(canon):
            log_principal_failopen("credentials_for", person=person, app=app,
                                   task_number=task_number)
            logging.getLogger("neo.core.connections").warning(
                "PRINCIPAL_FAILOPEN is ON: %r resolved as the primary user "
                "for %s (unset NEO_PRINCIPAL_FAILOPEN to fail closed)",
                person, app)
        if canon is None:
            with _failopen_scope():
                return _credentials_for(person, app, canon=canon, action=action,
                                        task_number=task_number, account=account)
        return _credentials_for(person, app, canon=canon, action=action,
                                task_number=task_number, account=account)
    denial = _unknown_requester_denial(person, canon)
    if denial:
        # Recorded so the inventory shows which caller hit the closed door.
        log_principal_failopen("credentials_for", person=person, app=app,
                               task_number=task_number)
        return CredentialGrant(app, None, None, None, identity_mode(app),
                               "none", deny_reason=denial)
    return _credentials_for(person, app, canon=canon, action=action,
                            task_number=task_number, account=account)


def _stat_state(p: Path | None) -> str:
    """``"ok"`` / ``"absent"`` / ``"unreadable"`` for a vault path.

    ``Path.exists`` raises PermissionError when a parent directory is not
    traversable by the calling process. For a grant the caller has no right
    to anyway that is equivalent to absent — but for the REQUESTER'S OWN
    credential it is an infrastructure fault (a broken vault ACL), and
    reporting it as "not connected" sent Avery chasing the Integrations page
    while the real defect was a filesystem permission.
    Callers decide which way to treat ``"unreadable"``."""
    if p is None:
        return "absent"
    try:
        return "ok" if p.exists() else "absent"
    except PermissionError:
        return "unreadable"
    except OSError:
        return "absent"


def _exists_quietly(p: Path | None) -> bool:
    """``p.exists()`` that answers False instead of raising.

    A grant this process cannot even stat is a grant it does not have: fail
    closed to "absent", never crash the caller with a traceback.
    Prefer :func:`_stat_state` where an unreadable OWN
    credential must be reported honestly."""
    return _stat_state(p) == "ok"


def _vault_fault_reason(app: str, canon: str | None, path: Path) -> str:
    """The deny_reason for a vault path the process cannot stat."""
    return (
        f"{app} credential vault for {canon or 'the primary user'} is "
        f"UNREADABLE from this process (permission denied traversing "
        f"{path.parent}) — an infrastructure fault, NOT a disconnect. Do not "
        "tell the person to (re)connect or report this as 'not connected'; "
        "say the vault ACL is broken and escalate to the super admin."
    )


def _browser_capture_fallback(named: Path | None, conn_slug: str) -> Path | None:
    """The file a browser_session credential ACTUALLY lives in.

    A browser_session record's registry row defaults ``token_file`` to
    ``<slug>_token.json`` (add_app's credential-kind convention), but the
    streamed/on-device sign-in capture writes ``<slug>_browser_cookies.json``
    (org_apps.browser_platforms pins that name). Resolving the grant through
    the token_file alone meant a captured browser session NEVER resolved —
    connection_use_log had no azure_portal rows at all while the dashboard
    showed Connected. The named file keeps first
    claim so nothing that works today moves; the capture file is only
    consulted when the named one is absent, in the SAME directory, so the
    per-user/org/account namespace the caller already resolved is preserved.
    """
    if named is None or _exists_quietly(named):
        return named
    ig = _registry().get_integration(conn_slug)
    if not ig or (getattr(ig, "kind", "") or "") != "browser_session":
        return named
    cand = named.parent / f"{conn_slug}_browser_cookies.json"
    return cand if _exists_quietly(cand) else named


def _borrow_refusal(app: str) -> str | None:
    """Why the app record ``app`` may not use the key it borrows, or None (see
    org_apps.borrowed_key_refusal). Says nothing about a built-in connection.
    An app whose record cannot be read gets no key."""
    from neo.domain import app_seed, org_apps  # noqa: WPS433 (lazy; import cycle)
    if any(i.slug == app for i in _registry().REGISTRY):
        return None
    try:
        return org_apps.borrowed_key_refusal(app)
    except Exception:  # noqa: BLE001
        if app in app_seed.seeds():
            return None         # Neo's own, which works without its record too
        import logging
        logging.getLogger("neo.core.connections").warning(
            "key check of %s failed", app, exc_info=True)
        return f"Neo could not check whether '{app}' may use its key. Try again in a minute."


def _credentials_for(
    person: str | None,
    app: str,
    *,
    canon: str | None,
    action: str | None = None,
    task_number: int | None = None,
    account: str | None = None,
) -> CredentialGrant:
    """Resolve the credential Neo may use when acting FOR ``person`` in
    ``app``. THE single choke point (Rule 2): personal-mode apps return the
    person's own vault credential or nothing; org-mode apps return the org
    credential under the sharing policy. Every usable grant is attributed in
    connection_use_log (requester, app, mode, action, task_number, ts).

    ``account`` picks WHICH of this person's accounts with ``app`` to use
    (the ACCOUNT dimension). It only ever narrows the PERSONAL leg — an org
    credential is one shared asset and has no per-person accounts — and an
    explicit account that this person does not hold resolves to no grant
    rather than quietly falling through to the org token.
    """
    # A RUNTIME app record this person cannot even SEE must not resolve a
    # credential for them. Visibility used to be enforced only on
    # the list surfaces, so a private app's org token would hand itself to
    # anyone who knew the slug. Built-in integrations are unaffected — they are
    # not owned by a person and _app_hidden_from only speaks about records.
    hidden = _app_hidden_from(canon, app)
    if hidden:
        return CredentialGrant(app, canon, None, None, identity_mode(app),
                               "none", deny_reason=hidden)
    waiting = _borrow_refusal(app)
    if waiting:
        return CredentialGrant(app, canon, None, None, identity_mode(app),
                               "none", deny_reason=waiting)

    mode = identity_mode(app)

    # --- personal leg (personal + split) ---------------------------------
    if mode in ("personal", "split"):
        try:
            want = resolve_account(canon, app, account)
        except ValueError as e:
            return CredentialGrant(app, canon, None, None, mode, "none",
                                   deny_reason=str(e))
        own = token_path(canon, app, account=want)
        own = _browser_capture_fallback(own, app)
        own_state = _stat_state(own)
        if own is not None and own_state == "ok":
            grant = CredentialGrant(app, canon, canon, own, mode, "own")
            log_connection_use(canon, app, mode, action=action,
                               task_number=task_number, source="own")
            return grant
        if own is not None and own_state == "unreadable":
            # The requester's OWN vault dir can't be traversed by this
            # process: a broken ACL, not a missing connection. Surfacing
            # this as "not connected" would hide the real fault.
            return CredentialGrant(
                app, canon, None, None, mode, "none",
                deny_reason=_vault_fault_reason(app, canon, own),
            )
        if account is not None:
            # An EXPLICIT account that is not connected is a miss, never a
            # fallback: asking to act as one address and silently acting as
            # the org (or another address) is the forgery this layer exists
            # to prevent.
            return CredentialGrant(
                app, canon, None, None, mode, "none",
                deny_reason=(
                    f"no connected '{account}' account for {app} — connect "
                    "that account, or drop the account to use the default."
                ),
            )
        if mode == "personal":
            # NO fallback, NO borrow: missing personal credential means the
            # caller emits a CONNECT_CARD for THIS person, never another
            # person's token (the forgery class this layer exists to kill).
            return CredentialGrant(app, canon, None, None, mode, "none")

    # --- org leg (org + split fallback) -----------------------------------
    policy = _sharing_policy(app)
    if _user_role(canon) == "guest":
        # Guests are NEVER granted org credentials — regardless of policy.
        return CredentialGrant(
            app, canon, None, None, mode, "none",
            deny_reason=(
                "This connection is shared with this org's members only. "
                f"You have guest access, so {_brand()} can't use it on your behalf — "
                "ask your contact in the org to run this step, or to upgrade "
                "your access."
            ),
        )
    if canon is not None and not failopen_enabled() and not _known_principal(canon):
        # An unregistered name never borrows the org's credential, whatever
        # the sharing policy says.
        return CredentialGrant(app, canon, None, None, mode, "none",
                               deny_reason=_UNKNOWN_REASON)
    org_tp = org_credential_file(app)
    org_state = _stat_state(org_tp)
    if org_state == "unreadable":
        return CredentialGrant(
            app, canon, None, None, mode, "none",
            deny_reason=_vault_fault_reason(app, canon, org_tp),
        )
    if org_state != "ok":
        return CredentialGrant(app, canon, None, None, mode, "none")
    is_requester_primary = canon is None or canon == _primary()
    if is_requester_primary or policy == "org":
        grant = CredentialGrant(app, canon, "org", org_tp, mode, "org")
        log_connection_use(canon, app, mode, action=action,
                           task_number=task_number, source="org")
        return grant
    if policy == "personal":
        # The owner marked this connection not shareable at all.
        return CredentialGrant(
            app, canon, None, None, mode, "none",
            deny_reason=(
                "This connection isn't shared — its owner keeps it personal. "
                "Connect your own, or ask the owner to share it."
            ),
        )
    # policy == "approve": an owner uses their own connection; anyone else needs
    # an owner's yes, given as a tap on the request (access_requests, kind
    # "connection") and read again here on every use.
    if canon in connection_approvers(app) or shared_use_approved(canon, app):
        log_connection_use(canon, app, mode, action=action,
                           task_number=task_number, source="org")
        return CredentialGrant(app, canon, "org", org_tp, mode, "org")
    return CredentialGrant(
        app, canon, "org", None, mode, "org", requires_approval=True,
    )


def org_key_files(app: str) -> list[Path]:
    """Where the org's one shared credential for ``app`` lies: what a sharing policy is about."""
    return [_base() / (_legacy_filename(app) or f"{app}.json"), _base() / f"{app}_browser_cookies.json"]


def own_token_path(person: str | None, *apps: str,
                   action: str | None = None) -> Path | None:
    """The token file of ``person``'s OWN connection to the first of ``apps``
    they have connected, else None. Never anyone else's.

    THE rule for every personal read a surface does on a viewer's behalf
    (their mail history, their correspondents, their calendar, their Drive):
    the viewer's own credential or nothing. The primary user is not a special
    case — their legacy flat files ARE their own grant here, so they resolve
    exactly like anyone else's vault (the same rule everywhere).

    Stricter than ``credentials_for(...).source == "own"`` on two points, both
    of which have leaked before:
      * a falsy person is refused outright — ``credentials_for(None, ...)``
        resolves to the primary's flat file and still calls it "own";
      * the grant's owner must BE the canonical requester, so an email that
        fails to canonicalise cannot ride the primary's flat path either.
    Any resolution error is "no grant" (fail closed), never an exception.
    """
    if not (person or "").strip():
        return None
    for app in apps:
        try:
            g = credentials_for(person, app, action=action)
        except Exception:  # noqa: BLE001 — unresolvable == not theirs
            import logging
            logging.getLogger("neo.core.connections").warning(
                "own_token_path: resolving %s failed", app, exc_info=True)
            continue
        if (g.source == "own" and g.token_path is not None
                and g.requester and g.owner == g.requester):
            return Path(g.token_path)
    return None


def _who_can_approve(app: str) -> str:
    """"Alex Kim (alex@...) can approve it. ", or "" when that is unknown."""
    try:
        people = [_person_label(e) for e in connection_approvers(app)]
    except Exception:  # noqa: BLE001 - the refusal stands without a name
        return ""
    return f"{' or '.join(people)} can approve it. " if people else ""


def _person_label(email: str) -> str:
    """Their name and address; the address alone when no name is stored."""
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{_state_db()}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT name FROM users WHERE email = ?",
                               (email,)).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - an older database has no names
        row = None
    name = str((row or [""])[0] or "").strip()
    return f"{name} ({email})" if name and name.lower() != email else email


def needs_owner_yes(app: str) -> str:
    """What somebody without an owner's yes is told, and how to ask for it."""
    return (f"{app}'s shared connection needs its owner's yes before "
            f"{_brand()} can use it for you. {_who_can_approve(app)}"
            "Ask on the Integrations page, or "
            "file an access request (resource \"connection\", id "
            f"\"{app}\"). Connecting your own account works too, where the app "
            "offers it.")


def shared_session_denial(person: str | None, app: str) -> str | None:
    """May ``person`` act through the ORG's shared session for ``app``?

    Returns None when allowed, else the reason it is refused. A pure code
    rule, never a judgement call: a borrowed account is used only
    if it was shared with them in Neo, checked deterministically. The shared
    browser-session files are the primary user's own capture, so a teammate
    falling back to them is acting AS the primary unless the connection was
    explicitly shared org-wide. Same rule as the org leg of credentials_for:

      * the primary (or no declared requester) owns it            -> allowed
      * the app record is hidden from them                         -> refused
      * identity_mode "personal" (the fail-closed default)         -> refused
      * a guest                                                    -> refused
      * sharing policy "personal"                                  -> refused
      * sharing policy "approve"           -> its owners, and whoever they approved
    """
    canon = _canon_requester(person)
    if not failopen_enabled():
        denial = _unknown_requester_denial(person, canon)
        if denial:
            return denial
    waiting = _borrow_refusal(app)
    if waiting:
        return waiting
    if canon is None or canon == _primary():
        return None
    hidden = _app_hidden_from(canon, app)
    if hidden:
        return hidden
    if identity_mode(app) == "personal":
        return (f"{app} is a personal connection: each person connects their "
                "own, and nobody acts through someone else's.")
    if _user_role(canon) == "guest":
        return f"{app}'s shared connection is for org members only, not guests."
    policy = _sharing_policy(app)
    if policy == "approve":
        if canon in connection_approvers(app) or shared_use_approved(canon, app):
            return None
        return needs_owner_yes(app)
    if policy != "org":
        return (f"{app}'s shared connection isn't shared with you in "
                f"{_brand()}. Connect your own, or ask its owner to share it.")
    return None


def named_person(app: str, user: str | None = None) -> str:
    """Whom this use of ``app`` is for: ``user``, else the turn's person.
    Nobody is a refusal, never the organization by default; a system job names
    AUTOMATION_PRINCIPAL()."""
    who = (user if user is not None else current_principal()) or ""
    try:
        who = require_person(who)
    except CredentialDenied:
        who = ""
    if not who:
        raise CredentialDenied(
            f"{app}'s shared connection was asked for without saying who it "
            "is for, so it was not used.")
    return who


def shared_file_denial(app: str, user: str | None = None) -> str | None:
    """May this wrapper open ``app``'s one shared sign-in? None when it may.

    For a wrapper that keeps a single file and no per-person ones. It is for
    ``user``, else for the person whose turn this is. Nobody named is a no: a
    system job says so with AUTOMATION_PRINCIPAL(). Not being able to check is
    a no too."""
    try:
        who = named_person(app, user)
    except CredentialDenied as e:
        return str(e)
    try:
        return None if _acts_as_org(who) else shared_session_denial(who, app)
    except Exception:  # noqa: BLE001
        log_resolver_fault(app)
        return (f"{_brand()} could not check who may use {app}'s sign-in. "
                "Try again in a moment.")


def shared_use_denial(app: str, person: str | None) -> str | None:
    """May ``person`` act through ``app`` now? None when they connected their
    own account, or the shared one is theirs to use."""
    if (person or "").strip():
        try:
            grant = credentials_for(person, app, action="send")
            if grant.source == "own" and grant.available and grant.token_path:
                return None
        except Exception:  # noqa: BLE001 - then the shared one decides
            log_resolver_fault(app)
    return shared_file_denial(app, person or "")


def command_line_person() -> str:
    """Whom a wrapper run as a command is for: the turn's person inside a turn
    ("" when that is unknown, which is refused), else the organization."""
    if os.environ.get("NEO_TURN_TOKEN"):
        return current_principal() or ""
    return current_principal() or AUTOMATION_PRINCIPAL()


# --- the turn's principal, and the resolver every wrapper uses -------------
#
# WHY AN ENV VAR. Neo's wrappers are reached two ways: a handful of Python
# call sites (background jobs, web app routes) and — far more often — a bash
# snippet the MODEL writes inside a turn ("from clickup import list_tasks").
# There is no call site to thread a requester through in the second case, so
# the requester travels the same way the task number already does: in the
# environment of the spawned turn (engine/runner set NEO_REQUESTER beside
# NEO_TASK_NUMBER, each with its legacy ECHO_ twin). A wrapper constructed with no explicit user picks it up,
# so `ClickUpClient()` inside a member's turn uses a member's key with no change to
# the snippet, the prompt, or the call site.

NEO_REQUESTER_ENV = "NEO_REQUESTER"
ECHO_REQUESTER_ENV = "ECHO_REQUESTER"  # legacy twin; read as a fallback


def current_principal() -> str | None:
    """The canonical email this turn is acting FOR, or None.

    None means "no requester was declared" — single-tenant automation, a
    timer, a test. It is NOT a claim that the primary user asked.
    """
    return (env_get(NEO_REQUESTER_ENV) or "").strip().lower() or None


class CredentialDenied(Exception):
    """A requester was positively REFUSED this credential (guest, or an
    owner who keeps it private). Distinct from "not configured": callers
    surface the reason instead of falling back to the shared file."""


def resolve_token_file(
    conn_slug: str,
    *,
    user: str | None = None,
    account: str | None = None,
    default: Path | None = None,
    action: str | None = None,
) -> Path | None:
    """The token file a WRAPPER should read for this turn.

    The conservative first step of individualizing the org integrations.
    Ladder:

      1. the requester's OWN credential, when they have connected one;
      2. a positive REFUSAL (guest, policy="personal", or policy="approve"
         without an owner's yes) raises CredentialDenied. "Ask me first" used to
         fall through to step 3 here, so the shared file was handed over with
         nobody asked;
      3. otherwise the shared/legacy file.
    """
    who = user if user is not None else current_principal()
    if not (who or "").strip():
        if os.environ.get("NEO_TURN_TOKEN") or user is not None:
            # A blank requester inside a turn, or handed over by the caller
            # (a sender nobody could name), is a FAILED lookup, not a timer:
            # it must never become the owner. credentials_for(None) refuses.
            who = None
        else:
            # No requester declared and no turn = a timer or other system job.
            # It acts as the org, and says so by name (Phase I-1).
            who = AUTOMATION_PRINCIPAL()
    try:
        grant = credentials_for(who, conn_slug, action=action, account=account)
    except Exception as exc:  # noqa: BLE001
        log_resolver_fault(conn_slug)
        if _acts_as_org(who):
            return default
        # Not knowing whether they may is a no: the shared file is not theirs.
        raise CredentialDenied(
            f"{_brand()} could not check who may use {conn_slug}'s sign-in. "
            "Try again in a moment.") from exc
    if grant.source == "own" and grant.token_path is not None:
        return grant.token_path
    if grant.deny_reason:
        raise CredentialDenied(grant.deny_reason)
    if grant.requires_approval:
        raise CredentialDenied(needs_owner_yes(conn_slug))
    if grant.token_path is not None and grant.available:
        return grant.token_path
    if default is not None and not _acts_as_org(who) and _stat_state(default) != "absent":
        # The wrapper knows a shared file the resolver does not (an older name).
        # It is still the shared sign-in, so the same rule decides.
        no = shared_session_denial(who, conn_slug) if who else "No requester."
        if no:
            raise CredentialDenied(no)
    return default


def browser_session_files(
    conn_slug: str, session: str, flag: str, *,
    user: str | None = None, account: str | None = None,
) -> tuple[Path, Path]:
    """(session, flag) of a saved browser sign-in, for the person this is for.

    Both sit beside the credential ``resolve_token_file`` allows them, so the
    owner's sign-in is never opened for somebody else. CredentialDenied when
    they may not."""
    found = resolve_token_file(
        conn_slug, user=user, account=account, default=_base() / session)
    folder = found.parent if found is not None else _base()
    return folder / session, folder / flag


def _acts_as_org(who: str | None) -> bool:
    """The primary user, or a system job with nobody behind it."""
    w = (who or "").strip()
    return bool(w) and (w == AUTOMATION_PRINCIPAL() or _canon_requester(w) == _primary())


def log_resolver_fault(conn_slug: str) -> None:
    """Record that credential resolution itself failed for ``conn_slug``.

    Separate from the audit log so a resolver bug is visible. The person is
    refused; only the organization's own jobs go on."""
    import logging
    logging.getLogger("neo.core.connections").warning(
        "credential resolution faulted for %s", conn_slug, exc_info=True,
    )


def log_connection_use(
    requester: str | None,
    app: str,
    mode: str,
    *,
    action: str | None = None,
    task_number: int | None = None,
    source: str | None = None,
) -> bool:
    """Attribution audit line: WHO used WHICH connection, HOW. Additive
    schema (CREATE TABLE IF NOT EXISTS — same discipline as user_aliases);
    best-effort and never raises: an audit hiccup must not break the action
    itself. Returns True when a row landed."""
    import sqlite3
    import time as _t
    try:
        conn = _db_connect(str(_state_db()), timeout=5)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS connection_use_log ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " ts INTEGER NOT NULL,"
            " requester TEXT,"
            " app TEXT NOT NULL,"
            " mode TEXT,"
            " source TEXT,"
            " action TEXT,"
            " task_number INTEGER)"
        )
        conn.execute(
            "INSERT INTO connection_use_log "
            "(ts, requester, app, mode, source, action, task_number) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (int(_t.time()), _norm(requester), app, mode, source, action,
             task_number),
        )
        conn.commit()
        conn.close()
        return True
    except Exception:  # noqa: BLE001 — audit is best-effort by design
        return False


def _user_role(email: str | None) -> str | None:
    """Read a user's role from state.db (read-only, best-effort). None when
    the user/table/db is unknown — callers must treat None as 'not proven to
    be anything', not as a grant."""
    import sqlite3
    e = (email or "").strip().lower()
    if not e:
        return None
    try:
        conn = sqlite3.connect(f"file:{_state_db()}?mode=ro", uri=True, timeout=5)
        row = conn.execute(
            "SELECT role FROM users WHERE email = ?", (e,)
        ).fetchone()
        conn.close()
        return (row[0] or "").strip().lower() or None if row else None
    except Exception:  # noqa: BLE001 — table may not exist yet
        return None


# --- Phase I-0: principal fail-open telemetry -------------------------------
#
# WHY THIS EXISTS. `credentials_for()` is THE identity choke point, and today
# it fails OPEN on identity: an UNRESOLVABLE requester (canon is None) is
# treated as the PRIMARY USER and handed the org/flat credential. Whoever Neo
# could not identify gets the super admin's token rather than none.
#
# That branch is load-bearing RIGHT NOW: background automation (triage,
# meeting sync, meeting scan, email poll) calls these resolvers
# with no requester, and None->primary is what keeps those timers working. So
# the fix is not a one-line flip — flipping it blind is how a timer goes dark.
#
# This is step I-0 of docs/IDENTITY_V2_PLAN.md Phase I: ZERO behaviour change,
# pure observation. Every time a None->primary branch is actually taken we
# record the call site. After a day of real traffic the recorded inventory —
# not a grep — tells us which callers must be given an explicit
# AUTOMATION_PRINCIPAL() before the flip (step I-1).
#
# Read the inventory with:
#     "$NEO_HOME/.venv/bin/python" -m neo.core.connections --failopen-report

PRINCIPAL_FAILOPEN_ENV = "NEO_PRINCIPAL_FAILOPEN"
PRINCIPAL_TELEMETRY_ENV = "NEO_PRINCIPAL_TELEMETRY"

# How long a repeated (site, caller) key is held in memory before its
# accumulated hits are flushed to the table. Bounds write volume on a hot
# path (a UI poll) without losing the count.
_FAILOPEN_FLUSH_SECS = 10.0

_failopen_pending: dict[tuple, list] = {}   # key -> [pending_hits, last_flush]
_failopen_seen: set[tuple] = set()          # keys already warned in this process
_failopen_lock = None                       # lazily created threading.Lock
_failopen_depth = None                      # lazily created threading.local


def AUTOMATION_PRINCIPAL() -> str:
    """The principal that single-tenant BACKGROUND AUTOMATION acts as.

    Automation is an explicit principal, not an absence. A timer that needs
    the org's credentials says so BY NAME — `credentials_for(
    AUTOMATION_PRINCIPAL(), "ms_graph")` — instead of passing None and
    relying on the fail-open branch to mean "the super admin".

    Today it resolves to the primary user, so threading it through a call
    site is behaviour-identical; the point is that the intent becomes
    explicit and auditable BEFORE Phase I-1 makes None mean nothing. A
    dedicated service-account principal can replace the return value later
    without touching a single call site.
    """
    return _primary()


def failopen_enabled() -> bool:
    """Is the Phase-I rollback switch (``ECHO_PRINCIPAL_FAILOPEN=1``) set?

    Default OFF = fail CLOSED: an unresolved or unknown requester gets no
    credential. ON restores the legacy None->primary behaviour for the whole
    process and logs a WARNING on every such resolution. Temporary; delete
    after the prod soak."""
    return (env_get(PRINCIPAL_FAILOPEN_ENV) or "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _telemetry_on() -> bool:
    return (env_get(PRINCIPAL_TELEMETRY_ENV) or "1").strip().lower() not in (
        "0", "false", "no", "off",
    )


def _person_kind(person: Any) -> str:
    """Classify WHY there is no principal — the two cases need different fixes.

    "absent"     — the caller passed None. Expected for automation; the fix is
                   an explicit AUTOMATION_PRINCIPAL() at that call site.
    "blank"      — an empty/whitespace string arrived where an identity was
                   meant to be. That is a corruption signal, not automation.
    "unresolved" — a non-empty value that the identity layer could not map.
    """
    if person is None:
        return "absent"
    if not str(person).strip():
        return "blank"
    return "unresolved"


def _caller_chain(depth: int = 5) -> str:
    """Compact "who called the instrumented function" fingerprint.

    Frames belonging to the instrumented function's OWN module are skipped
    (so devices.pick_device -> devices.visible_devices reports the external
    origin, not itself), but every other module is kept — draft_send calling
    credentials_for must still point at draft_send.
    """
    try:
        frame = sys._getframe(2)  # 0 _caller_chain, 1 recorder, 2 the site
    except Exception:  # noqa: BLE001 — no frame support: fingerprint unknown
        return "<unknown>"
    home = frame.f_code.co_filename
    parts: list[str] = []
    frame = frame.f_back
    while frame is not None and len(parts) < depth:
        fn = frame.f_code.co_filename
        if fn != home:
            parts.append(
                f"{os.path.basename(fn)}:{frame.f_lineno}:{frame.f_code.co_name}"
            )
        frame = frame.f_back
    return (" <- ".join(parts) or "<unknown>")[:500]


def _proc_tag() -> str:
    """Best available "which process/unit is this" discriminator."""
    try:
        name = os.path.basename(sys.argv[0] or "") or "python"
    except Exception:  # noqa: BLE001
        name = "python"
    return name[:80]


def _failopen_suppressed() -> bool:
    """True while an OUTER resolver in this module already recorded this call.

    credentials_for() calls token_path() internally; without this the one
    external event would land as two inventory rows and the caller reading
    the report would double-count their call sites.
    """
    global _failopen_depth
    if _failopen_depth is None:
        import threading
        _failopen_depth = threading.local()
    return bool(getattr(_failopen_depth, "active", False))


class _failopen_scope:
    """Mark the dynamic extent of one recorded fail-open (see above)."""

    def __enter__(self):
        _failopen_suppressed()  # ensure the thread-local exists
        self._prev = getattr(_failopen_depth, "active", False)
        _failopen_depth.active = True
        return self

    def __exit__(self, *exc):
        _failopen_depth.active = self._prev
        return False


def log_principal_failopen(
    site: str,
    *,
    person: Any = None,
    app: str | None = None,
    task_number: int | None = None,
) -> bool:
    """Record that a None->primary identity branch was taken at ``site``.

    Best-effort and NEVER raises: telemetry must not be able to break the
    action it is observing (the log_connection_use discipline). Returns True
    when a row was written or updated this call.
    """
    if not _telemetry_on() or _failopen_suppressed():
        return False
    import time as _t
    try:
        key = (site, app or "", _person_kind(person), _caller_chain(), _proc_tag())
    except Exception:  # noqa: BLE001
        return False

    # Journal line: WARNING the first time this process sees a key (so it is
    # visible in `journalctl` without reading the DB), DEBUG for the repeats
    # so a polling caller cannot flood the log.
    try:
        import logging
        log = logging.getLogger("neo.core.connections")
        msg = ("principal_failopen site=%s app=%s person=%s caller=%s proc=%s "
               "env_principal=%s failopen_flag=%s")
        args = (site, key[1] or "-", key[2], key[3], key[4],
                current_principal() or "-", int(failopen_enabled()))
        if key in _failopen_seen:
            log.debug(msg, *args)
        else:
            _failopen_seen.add(key)
            log.warning(msg, *args)
    except Exception:  # noqa: BLE001
        pass

    global _failopen_lock
    if _failopen_lock is None:
        import threading
        _failopen_lock = threading.Lock()
    now = _t.monotonic()
    with _failopen_lock:
        slot = _failopen_pending.get(key)
        if slot is None:
            slot = [0, 0.0]
            _failopen_pending[key] = slot
        slot[0] += 1
        if slot[1] and (now - slot[1]) < _FAILOPEN_FLUSH_SECS:
            return False      # coalesce; the next flush carries these hits
        delta, slot[0], slot[1] = slot[0], 0, now
    return _flush_failopen(key, delta, task_number=task_number)


def _flush_failopen(key: tuple, hits: int, *, task_number: int | None = None) -> bool:
    import sqlite3
    import time as _t
    site, app, person_kind, caller, proc = key
    ts = int(_t.time())
    try:
        conn = _db_connect(str(_state_db()), timeout=5)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS principal_failopen_log ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " site TEXT NOT NULL,"
            " app TEXT NOT NULL DEFAULT '',"
            " person_kind TEXT NOT NULL DEFAULT '',"
            " caller TEXT NOT NULL DEFAULT '',"
            " proc TEXT NOT NULL DEFAULT '',"
            " env_principal TEXT,"
            " failopen_flag INTEGER NOT NULL DEFAULT 0,"
            " last_task INTEGER,"
            " hits INTEGER NOT NULL DEFAULT 0,"
            " first_seen INTEGER NOT NULL,"
            " last_seen INTEGER NOT NULL)"
        )
        # Key columns are never NULL: NULLs compare distinct in a UNIQUE
        # index, so a nullable key would append a new row forever instead of
        # counting hits against the one call site.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS principal_failopen_key"
            " ON principal_failopen_log (site, app, person_kind, caller, proc)"
        )
        conn.execute(
            "INSERT INTO principal_failopen_log"
            " (site, app, person_kind, caller, proc, env_principal,"
            "  failopen_flag, last_task, hits, first_seen, last_seen)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT (site, app, person_kind, caller, proc) DO UPDATE SET"
            "  hits = hits + excluded.hits,"
            "  last_seen = excluded.last_seen,"
            "  env_principal = COALESCE(excluded.env_principal, env_principal),"
            "  failopen_flag = excluded.failopen_flag,"
            "  last_task = COALESCE(excluded.last_task, last_task)",
            (site, app, person_kind, caller, proc, current_principal(),
             int(failopen_enabled()), task_number, hits, ts, ts),
        )
        conn.commit()
        conn.close()
        return True
    except Exception:  # noqa: BLE001 — telemetry is best-effort by design
        return False


def flush_principal_failopen() -> int:
    """Write out every coalesced hit still held in memory. Returns rows
    touched. Called by tests and by the report so a short-lived process does
    not drop its last few seconds of observations."""
    global _failopen_lock
    if _failopen_lock is None:
        import threading
        _failopen_lock = threading.Lock()
    with _failopen_lock:
        drain = [(k, v[0]) for k, v in _failopen_pending.items() if v[0]]
        for k, _ in drain:
            _failopen_pending[k][0] = 0
    return sum(1 for k, n in drain if _flush_failopen(k, n))


def principal_failopen_rows() -> list[dict[str, Any]]:
    """The recorded call-site inventory, busiest first."""
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{_state_db()}?mode=ro", uri=True, timeout=5)
        cur = conn.execute(
            "SELECT site, app, person_kind, caller, proc, env_principal,"
            " failopen_flag, last_task, hits, first_seen, last_seen"
            " FROM principal_failopen_log ORDER BY hits DESC, last_seen DESC"
        )
        cols = [c[0] for c in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        conn.close()
        return rows
    except Exception:  # noqa: BLE001 — table may not exist yet
        return []


def _failopen_report(argv: list[str]) -> int:
    """`python -m neo.core.connections --failopen-report [--json]`

    The Phase I-0 readout: every call site that actually took a
    None->primary branch, busiest first. This is the inventory the flip
    is gated on — each row is either an automation call site that must be
    given an explicit AUTOMATION_PRINCIPAL(), or a real identity bug.
    """
    import json as _json
    import time as _t
    flush_principal_failopen()
    rows = principal_failopen_rows()
    if "--json" in argv:
        print(_json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("no principal fail-opens recorded yet "
              f"(db: {_state_db()}) — telemetry on: {_telemetry_on()}")
        return 0
    now = int(_t.time())
    print(f"{len(rows)} fail-open call site(s), busiest first  (db: {_state_db()})\n")
    for r in rows:
        age_h = (now - int(r["last_seen"] or now)) / 3600.0
        print(f"  {r['hits']:>7} hits  {r['site']}"
              f"  app={r['app'] or '-'}  person={r['person_kind']}"
              f"  proc={r['proc']}")
        print(f"            last {age_h:.1f}h ago"
              f"  env_principal={r['env_principal'] or '-'}"
              f"  task={r['last_task'] or '-'}"
              f"  failopen_flag={r['failopen_flag']}")
        print(f"            from {r['caller']}\n")
    print("Each row needs a verdict before the Phase I-1 flip:")
    print("  automation  -> pass connections.AUTOMATION_PRINCIPAL() by name")
    print("  a real user -> thread the resolved requester through")
    print("  neither     -> it is the bug this phase exists to close")
    return 0


if __name__ == "__main__":  # pragma: no cover — operator entry point
    import sys as _sys
    if "--failopen-report" in _sys.argv[1:]:
        raise SystemExit(_failopen_report(_sys.argv[1:]))
    print(__doc__)
    print("usage: python connections.py --failopen-report [--json]")
