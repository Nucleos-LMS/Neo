"""Free personal Neo accounts.

Anyone can sign up with an email address or a phone number, proven with a
one-time code, and NO organization. What such an account may do:

  * sign in and see the app (its own threads, nothing of the org's);
  * run a model turn ONLY on its own credential: a Claude seat it connected
    (the existing per-person seat flow) or its own provider key (BYOK);
  * accept an invitation to join this instance's workspace, matched on the
    invite's email or phone number.

THE PAYER RULE (Avery): inside the org the org's ai_billing_policy decides;
outside any org only the person's own seat or key pays. An org key NEVER pays
for a personal account's turn. That rule is enforced in the one router
(spawn_options.auth_env) and in providers._api_key / payer_for; this module
only answers "is this person a personal account" and "what key did they add".

THE MARKER. A row in ``personal_accounts`` means "this users row has no org
membership". The users row itself carries role ``guest``, so every existing
guest restriction (org data, connections, sends, vault import) applies
unchanged; the only guest rule a personal account relaxes is opening its own
threads. Accepting an invite deletes the marker and sets the invite's role.

Everything is OFF until the org setting ``personal_signup_enabled`` is on:
with it off the signup pages 404 and no account can become personal.

Storage is the instance state DB (the same file as users / user_phones),
resolved the org_config way so tests and packaged installs both work.
"""
from __future__ import annotations

import hashlib
import json
import hmac
import logging
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("neo.personal_accounts")

__all__ = [
    "SETTING", "signup_enabled", "is_personal", "mark_personal",
    "start_code", "verify_code", "SignupError", "Throttled", "SendFailed",
    "set_byok_key", "byok_key", "byok_providers", "clear_byok_key",
    "create_invite", "pending_invites_for", "accept_invite", "list_invites",
    "onboarding_state", "PHONE_EMAIL_DOMAIN",
]

SETTING = "personal_signup_enabled"

CODE_TTL_SECS = 600
MAX_ATTEMPTS = 5
RESEND_MIN_SECS = 60
INVITE_TTL_SECS = 30 * 86400
MAX_SENDS_PER_DAY = 5
_DAY = 86400

# A phone-only account still needs a users.email (the primary key of every
# per-person table). ``.invalid`` is reserved (RFC 2606): nothing can ever be
# mailed to it, and no org can own the domain.
PHONE_EMAIL_DOMAIN = "phone.neo.invalid"

# Roles a one-time code may NEVER sign in (multi-workspace report, fork 1):
# possession of a phone or inbox is not enough for an admin.
_NO_CODE_ROLES = ("super_admin", "owner", "admin")
_INVITE_ROLES = ("member", "guest")

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Provider key shapes. Format only: no live call is made when a key is added
# (no spend, no outbound traffic from a form post).
_KEY_SHAPES = {
    "openai": re.compile(r"^sk-[A-Za-z0-9_\-]{20,}$"),
    "gemini": re.compile(r"^[A-Za-z0-9_\-]{30,}$"),
    "openrouter": re.compile(r"^sk-or-[A-Za-z0-9_\-]{20,}$"),
    "groq": re.compile(r"^gsk_[A-Za-z0-9]{20,}$"),
}


class SignupError(ValueError):
    """A refusal whose message is safe to show the person."""


class Throttled(SignupError):
    def __init__(self, msg: str, retry_after: int = 0):
        super().__init__(msg)
        self.retry_after = retry_after


class SendFailed(SignupError):
    """The code could not be delivered (no mail/SMS transport configured)."""


# --------------------------------------------------------------------- db

def _db_path(db: Any = None) -> Path:
    from neo.core import org_config
    if db is not None and not isinstance(db, (str, os.PathLike)):
        base = getattr(db, "_base", None) or db
        if not isinstance(getattr(base, "db_path", None), (str, os.PathLike)):
            # A store-shaped object with no real db_path (a test double whose
            # __getattr__ answers everything): org_config's own rule, the
            # default DB. Path(<lambda>) used to raise here, and the router
            # read that as "marker unreadable" and refused EVERY requester.
            db = None
    return org_config._db_path(db)


def _conn(db: Any = None) -> sqlite3.Connection:
    from neo.core.db_telemetry import connect as _db_connect
    path = _db_path(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    c = _db_connect(str(path), timeout=15)
    c.execute("PRAGMA busy_timeout=15000")
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS personal_accounts (
            email TEXT PRIMARY KEY, created_at INTEGER NOT NULL,
            channel TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS personal_signup_codes (
            identifier TEXT PRIMARY KEY, kind TEXT NOT NULL,
            code_hash TEXT NOT NULL, salt TEXT NOT NULL,
            created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS personal_signup_sends (
            identifier TEXT NOT NULL, sent_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS personal_ai_keys (
            email TEXT NOT NULL, provider TEXT NOT NULL,
            key_sealed TEXT NOT NULL, added_at INTEGER NOT NULL,
            PRIMARY KEY (email, provider));
        CREATE TABLE IF NOT EXISTS org_invites (
            id TEXT PRIMARY KEY, email TEXT, phone TEXT,
            role TEXT NOT NULL, invited_by TEXT NOT NULL,
            created_at INTEGER NOT NULL, accepted_at INTEGER,
            accepted_by TEXT);
        """
    )
    return c


def _norm(email: Optional[str]) -> str:
    return (email or "").strip().lower()


def _now() -> int:
    return int(time.time())


def signup_enabled(db: Any = None) -> bool:
    try:
        from neo.core import org_config
        return bool(org_config.get(SETTING, db=db))
    except Exception:  # noqa: BLE001 — unreadable setting = off
        return False


def is_personal(email: Optional[str], db: Any = None) -> bool:
    """Is ``email`` a personal (no-org) account?

    A missing DB file or table answers False: no personal account can exist
    there. Any OTHER failure raises sqlite3.Error so the router can refuse
    rather than guess (an unreadable marker must never let the org pay)."""
    e = _norm(email)
    if not e:
        return False
    path = _db_path(db)
    if not path.exists():
        return False
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            row = conn.execute(
                "SELECT 1 FROM personal_accounts WHERE email=?", (e,)).fetchone()
        except sqlite3.OperationalError as err:
            if "no such table" in str(err):
                return False
            raise
        return row is not None
    finally:
        conn.close()


def mark_personal(email: str, channel: str, db: Any = None) -> None:
    with _conn(db) as c:
        c.execute("INSERT OR IGNORE INTO personal_accounts (email, created_at, "
                  "channel) VALUES (?, ?, ?)", (_norm(email), _now(), channel))


# ------------------------------------------------------------ identifiers

def _identifier(raw: str) -> tuple[str, str]:
    """``(kind, canonical)`` for an email or a phone number."""
    raw = (raw or "").strip()
    if "@" in raw:
        e = raw.lower()
        if not _EMAIL.match(e) or e.endswith("@" + PHONE_EMAIL_DOMAIN):
            raise SignupError("That doesn't look like an email address.")
        return "email", e
    from neo.channels.voice import phone_auth
    canon = phone_auth.normalize(raw)
    if not canon:
        raise SignupError("Enter an email address or a phone number.")
    return "phone", canon


def phone_email(number: str) -> str:
    return "phone-" + re.sub(r"\D", "", number) + "@" + PHONE_EMAIL_DOMAIN


def _hash(salt: str, ident: str, code: str) -> str:
    return hashlib.sha256(f"{salt}|{ident}|{code}".encode()).hexdigest()


def _send_email_code(email: str, code: str) -> None:
    """The ONE place a signup code leaves by mail. Tests monkeypatch this."""
    import os
    from neo.core import password_reset, setup_mail
    subject = "Your Neo sign-in code"
    text = (f"Your Neo code is {code}. It expires in 10 minutes. "
            "If you didn't ask for it, ignore this message.")
    html = f"<p>Your Neo code is <b>{code}</b>.</p><p>It expires in 10 minutes. " \
           "If you didn't ask for it, ignore this message.</p>"
    if (os.environ.get("NEO_SMTP_URL") or "").strip():
        setup_mail.send_smtp_message(email, subject, text, html,
                                     payload_ref="neo-signup-code")
        return
    if password_reset._is_publisher():
        from neo.web.routes.neo_setup_relay import send_system_mail
        send_system_mail(email, subject, html, payload_ref="neo-signup-code")
        return
    raise SendFailed("This instance can't send email yet. Sign up with a "
                     "phone number instead.")


def _send_sms_code(number: str, code: str) -> None:
    """The ONE place a signup code leaves by SMS. Tests monkeypatch this."""
    from neo.channels.voice import sms_verify
    ok = sms_verify._send_sms(number, f"Your Neo code is {code}. It expires "
                                      "in 10 minutes.")
    if not ok:
        raise SendFailed("The text message could not be sent.")


def _linked_to(conn: sqlite3.Connection, email: str) -> str:
    """The address of the person ``email`` belongs to; itself when nobody's."""
    e = email
    for _ in range(5):
        try:
            row = conn.execute("SELECT canonical FROM user_aliases WHERE alias=?",
                               (e,)).fetchone()
        except sqlite3.OperationalError as err:
            if "no such table" not in str(err):
                raise
            row = None
        if not row or _norm(row[0]) == e:
            break
        e = _norm(row[0])
    from neo.core import connections
    try:        # the read inside canonical_user takes a damaged file for an empty one
        if not isinstance(json.loads(connections._identity_file().read_text()), dict):
            raise ValueError("not a list of links")
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as err:
        raise SignupError("Sign-up is not working right now. Ask an admin.") from err
    return _norm(connections.canonical_user(email=e)) or e


def _existing_account(conn: sqlite3.Connection, kind: str, ident: str) -> Optional[str]:
    if kind == "email":
        # An address linked to a person IS that person: their connections and
        # saved logins open for it. Unreadable links refuse, they never pass.
        real = _linked_to(conn, ident)
        if real != ident:
            return real
        row = conn.execute("SELECT email FROM users WHERE lower(email)=?",
                           (ident,)).fetchone()
        return row[0].strip().lower() if row else None
    try:
        row = conn.execute("SELECT email FROM user_phones WHERE number=? AND "
                           "verified_at IS NOT NULL", (ident,)).fetchone()
    except sqlite3.OperationalError:
        row = None
    row = row or conn.execute("SELECT email FROM users WHERE lower(email)=?",
                              (phone_email(ident),)).fetchone()
    return _linked_to(conn, row[0].strip().lower()) if row else None


def _check_may_use_code(conn: sqlite3.Connection, kind: str, ident: str,
                        db: Any) -> Optional[str]:
    """The account a code would sign in, or None for a new signup. Raises
    SignupError for an identifier a code must not touch."""
    existing = _existing_account(conn, kind, ident)
    if existing:
        if not is_personal(existing, db):
            # An org account signs in the org's way (SSO / password), never
            # with a code from this page; admins never with a code at all.
            raise SignupError("This address already has an account here. "
                              "Use your usual sign-in.")
        row = conn.execute("SELECT role FROM users WHERE lower(email)=?",
                           (existing,)).fetchone()
        if row and (row[0] or "").strip().lower() in _NO_CODE_ROLES:
            raise SignupError("Use your usual sign-in.")
        return existing
    if kind == "email":
        from neo.core import org_config
        domain = ident.rsplit("@", 1)[-1]
        if domain in org_config.allowed_email_domains(db=db):
            raise SignupError("That address belongs to this organization. "
                              "Use your work sign-in.")
    return None


def start_code(raw: str, *, db: Any = None, now: Optional[int] = None) -> dict:
    """Send a one-time code to an email or phone. Returns ``{kind, identifier,
    expires_at}`` (never the code). Raises SignupError / Throttled /
    SendFailed."""
    if not signup_enabled(db):
        raise SignupError("Sign-up is not open on this instance.")
    kind, ident = _identifier(raw)
    now = int(now if now is not None else _now())
    with _conn(db) as c:
        _check_may_use_code(c, kind, ident, db)
        last = c.execute("SELECT MAX(sent_at), COUNT(*) FROM personal_signup_sends "
                         "WHERE identifier=? AND sent_at>?",
                         (ident, now - _DAY)).fetchone()
        if last and last[1] >= MAX_SENDS_PER_DAY:
            raise Throttled("Too many codes today. Try again tomorrow.", _DAY)
        if last and last[0] and now - int(last[0]) < RESEND_MIN_SECS:
            wait = RESEND_MIN_SECS - (now - int(last[0]))
            raise Throttled(f"Wait {wait} seconds before asking again.", wait)
        code = f"{secrets.randbelow(10**6):06d}"
        salt = secrets.token_hex(8)
        c.execute("INSERT OR REPLACE INTO personal_signup_codes (identifier, "
                  "kind, code_hash, salt, created_at, expires_at, attempts) "
                  "VALUES (?,?,?,?,?,?,0)",
                  (ident, kind, _hash(salt, ident, code), salt, now,
                   now + CODE_TTL_SECS))
        c.execute("INSERT INTO personal_signup_sends (identifier, sent_at) "
                  "VALUES (?,?)", (ident, now))
    try:
        if kind == "email":
            _send_email_code(ident, code)
        else:
            _send_sms_code(ident, code)
    except SignupError:
        _discard(ident, db)
        raise
    except Exception as e:  # noqa: BLE001
        _discard(ident, db)
        log.warning("signup code delivery failed kind=%s: %s", kind,
                    type(e).__name__)
        raise SendFailed("The code could not be sent. Try again later.") from None
    return {"kind": kind, "identifier": ident, "expires_at": now + CODE_TTL_SECS}


def _discard(ident: str, db: Any) -> None:
    with _conn(db) as c:
        c.execute("DELETE FROM personal_signup_codes WHERE identifier=?", (ident,))


def verify_code(raw: str, code: str, *, store: Any, db: Any = None,
                now: Optional[int] = None) -> dict:
    """Check a code. On success returns ``{email, created}``: the existing
    personal account it signs in, or a NEW personal account (users row with
    role guest + the marker). Raises SignupError on any failure."""
    if not signup_enabled(db if db is not None else store):
        raise SignupError("Sign-up is not open on this instance.")
    db = db if db is not None else store
    kind, ident = _identifier(raw)
    code = re.sub(r"\D", "", code or "")
    now = int(now if now is not None else _now())
    # The failure is decided INSIDE the transaction and raised AFTER it
    # commits: raising inside `with conn` rolls back, which would undo the
    # attempt count and lift the brute-force cap.
    failure = None
    with _conn(db) as c:
        row = c.execute("SELECT code_hash, salt, expires_at, attempts FROM "
                        "personal_signup_codes WHERE identifier=?",
                        (ident,)).fetchone()
        if not row:
            failure = "Ask for a new code."
        else:
            code_hash, salt, expires_at, attempts = row
            if now > int(expires_at) or int(attempts) >= MAX_ATTEMPTS:
                c.execute("DELETE FROM personal_signup_codes WHERE identifier=?", (ident,))
                failure = "That code has expired. Ask for a new one."
            elif len(code) != 6 or not hmac.compare_digest(
                    _hash(salt, ident, code), code_hash):
                c.execute("UPDATE personal_signup_codes SET attempts=attempts+1 "
                          "WHERE identifier=?", (ident,))
                failure = "That code is not right."
            else:
                c.execute("DELETE FROM personal_signup_codes WHERE identifier=?", (ident,))
    if failure:
        raise SignupError(failure)
    with _conn(db) as c:
        existing = _check_may_use_code(c, kind, ident, db)
    if existing:
        return {"email": existing, "created": False}
    email = ident if kind == "email" else phone_email(ident)
    from neo.core import removed_members
    if removed_members.refused(store, email):
        raise SignupError(str(removed_members.MemberRemoved()))
    from neo.core import deleted_accounts
    if deleted_accounts.pending(store, email):
        raise SignupError("Your old account is still being deleted. Try again in a few minutes.")
    store.upsert_user(email, None, "signup")
    store.set_user_role(email, "guest")
    mark_personal(email, kind, db)
    if kind == "phone":
        from neo.channels.voice import phone_auth
        phone_auth.register(email, ident, email)
        phone_auth.mark_verified(ident, email)
    log.info("personal account created via %s", kind)
    return {"email": email, "created": True}


# ------------------------------------------------------------------- BYOK

def key_providers() -> list[str]:
    """Providers a personal key can be added for: a known key shape AND at
    least one catalog model a turn can run on (a key with no model would show
    'ready' and then refuse every turn)."""
    try:
        from neo.core import providers as _pv
        return sorted(p for p in _KEY_SHAPES if _pv.MODEL_CATALOG.get(p))
    except Exception:  # noqa: BLE001
        return []


def _clean_key(provider: str, key: str) -> str:
    allowed = key_providers()
    if provider not in allowed:
        raise SignupError("Pick one of: %s." % ", ".join(allowed))
    k = (key or "").strip()
    if not _KEY_SHAPES[provider].match(k):
        raise SignupError("That key doesn't look like a %s key." % provider)
    return k


def set_byok_key(email: str, provider: str, key: str, *, db: Any = None) -> None:
    """Store a personal account's own provider key, sealed with the vault key
    (the seat-token cipher). Only a personal account has one: an org member's
    provider keys come from the org's connections, unchanged."""
    from neo.core import seat_token
    e = _norm(email)
    if not is_personal(e, db):
        raise SignupError("Only a personal account adds its own key here.")
    k = _clean_key(provider, key)
    with _conn(db) as c:
        c.execute("INSERT OR REPLACE INTO personal_ai_keys (email, provider, "
                  "key_sealed, added_at) VALUES (?,?,?,?)",
                  (e, provider, seat_token.seal(k), _now()))


def clear_byok_key(email: str, provider: str, *, db: Any = None) -> bool:
    with _conn(db) as c:
        return c.execute("DELETE FROM personal_ai_keys WHERE email=? AND "
                         "provider=?", (_norm(email), provider)).rowcount > 0


def byok_key(email: Optional[str], provider: str, *, db: Any = None) -> str:
    """The personal account's own key for ``provider``, or ""."""
    e = _norm(email)
    if not e:
        return ""
    path = _db_path(db)
    if not path.exists():
        return ""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT key_sealed FROM personal_ai_keys WHERE "
                               "email=? AND provider=?", (e, provider)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return ""
    if not row:
        return ""
    from neo.core import seat_token
    return (seat_token.unseal(row[0]) or "").strip()


def byok_providers(email: Optional[str], *, db: Any = None) -> list[str]:
    """Providers this personal account added a key for (names only)."""
    e = _norm(email)
    path = _db_path(db)
    if not e or not path.exists():
        return []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute("SELECT provider FROM personal_ai_keys WHERE "
                                "email=? ORDER BY provider", (e,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    return [r[0] for r in rows if byok_key(e, r[0], db=db)]


# ---------------------------------------------------------------- invites

def create_invite(*, by: str, role: str = "member", email: str = "",
                  phone: str = "", store: Any, db: Any = None) -> dict:
    """An admin invites a person (by email and/or phone) into this workspace.
    Nothing is sent from here: the invite waits until that person signs in
    (or up) and accepts it. An external address or a phone joining as a
    MEMBER needs a super admin, the same rule as add_invited_user."""
    db = db if db is not None else store
    actor = _norm(by)
    who = store.get_user(actor) or {}
    actor_role = (who.get("role") or "").strip().lower()
    if actor_role not in _NO_CODE_ROLES:
        raise PermissionError("only an admin can invite people")
    role = (role or "member").strip().lower()
    if role not in _INVITE_ROLES:
        raise SignupError("An invite is for a member or a guest.")
    e = _norm(email)
    if e and not _EMAIL.match(e):
        raise SignupError("That doesn't look like an email address.")
    p = ""
    if phone:
        from neo.channels.voice import phone_auth
        p = phone_auth.normalize(phone) or ""
        if not p:
            raise SignupError("That doesn't look like a phone number.")
    if not e and not p:
        raise SignupError("An invite needs an email or a phone number.")
    if actor_role not in ("super_admin", "owner"):
        with _conn(db) as c:
            if _needs_super(role, e, p, c):
                raise PermissionError("inviting an outside person as a member "
                                      "needs a super admin")
    inv = {"id": "inv_" + secrets.token_hex(8), "email": e or None,
           "phone": p or None, "role": role, "invited_by": actor,
           "created_at": _now()}
    with _conn(db) as c:
        c.execute("INSERT INTO org_invites (id, email, phone, role, invited_by, "
                  "created_at) VALUES (:id, :email, :phone, :role, :invited_by, "
                  ":created_at)", inv)
        from neo.core import removed_members
        for back in filter(None, (e, p and phone_email(p))):
            removed_members.lift(c, back)   # an admin asked them back
    return inv


def _needs_super(role: str, email: Optional[str], phone: Optional[str],
                 conn: sqlite3.Connection) -> bool:
    """A member from outside is a super admin's to invite."""
    if role != "member":
        return False
    try:
        ours = {_norm(r[0]) for r in conn.execute("SELECT domain FROM org_domains")}
    except sqlite3.OperationalError:
        ours = set()
    return bool(phone) or _norm(email).rsplit("@", 1)[-1] not in ours


def _identities(email: str, conn: sqlite3.Connection) -> tuple[set, set]:
    """Emails (incl. aliases) and VERIFIED phone numbers this person holds."""
    emails = {email}
    try:
        from neo.core import connections
        canon = connections.canonical_user(email=email)
        if canon:
            emails.add(canon)
    except Exception:  # noqa: BLE001
        pass
    try:
        rows = conn.execute("SELECT alias FROM user_aliases WHERE "
                            "lower(canonical)=?", (email,)).fetchall()
        emails.update(r[0].strip().lower() for r in rows if r[0])
    except sqlite3.OperationalError:
        pass
    phones: set = set()
    try:
        rows = conn.execute("SELECT number FROM user_phones WHERE lower(email)=? "
                            "AND verified_at IS NOT NULL", (email,)).fetchall()
        phones = {r[0] for r in rows}
    except sqlite3.OperationalError:
        pass
    return emails, phones


def pending_invites_for(email: str, *, db: Any = None) -> list[dict]:
    """Open invites that match this person's email (or an alias) or one of
    their VERIFIED phone numbers. An unverified number matches nothing. An
    invite ends after 30 days, with the admin rights of who sent it, and when
    the person it names is removed."""
    e = _norm(email)
    if not e:
        return []
    with _conn(db) as c:
        emails, phones = _identities(e, c)
        rows = c.execute("SELECT i.id, i.email, i.phone, i.role, i.invited_by, "
                         "i.created_at, lower(u.role) FROM org_invites i JOIN users u "
                         "ON lower(u.email) = lower(i.invited_by) "
                         "WHERE i.accepted_at IS NULL AND i.created_at > ? "
                         "ORDER BY i.created_at", (_now() - INVITE_TTL_SECS,)).fetchall()
        from neo.core.removed_members import listed
        rows = [r for r in rows if r[6] in _NO_CODE_ROLES
                and (r[6] in ("super_admin", "owner") or not _needs_super(r[3], r[1], r[2], c))
                and not any(listed(c, w) for w in (r[1], r[2] and phone_email(r[2])) if w)]
    out = []
    for r in rows:
        inv = dict(zip(("id", "email", "phone", "role", "invited_by",
                        "created_at"), r))
        if (inv["email"] and inv["email"] in emails) or (
                inv["phone"] and inv["phone"] in phones):
            out.append(inv)
    return out


def list_invites(*, db: Any = None) -> list[dict]:
    with _conn(db) as c:
        rows = c.execute("SELECT id, email, phone, role, invited_by, created_at, "
                         "accepted_at, accepted_by FROM org_invites "
                         "ORDER BY created_at DESC").fetchall()
    keys = ("id", "email", "phone", "role", "invited_by", "created_at",
            "accepted_at", "accepted_by")
    return [dict(zip(keys, r)) for r in rows]


def accept_invite(email: str, invite_id: str, *, store: Any,
                  db: Any = None) -> dict:
    """Join the workspace through an invite that matches this person. Sets
    the invite's role and removes the personal marker, so from the next turn
    the org's billing policy applies. Raises SignupError when the invite is
    not theirs or already used."""
    db = db if db is not None else store
    e = _norm(email)
    mine = {i["id"]: i for i in pending_invites_for(e, db=db)}
    inv = mine.get(invite_id)
    if not inv:
        raise SignupError("That invite isn't open for you.")
    row = store.get_user(e) or {}
    current = (row.get("role") or "").strip().lower()
    if current in _NO_CODE_ROLES or (current == "member" and inv["role"] == "guest"):
        new_role = current               # an invite never lowers a role
    else:
        new_role = inv["role"]
    with _conn(db) as c:
        n = c.execute("UPDATE org_invites SET accepted_at=?, accepted_by=? "
                      "WHERE id=? AND accepted_at IS NULL",
                      (_now(), e, invite_id)).rowcount
        if n != 1:
            raise SignupError("That invite was already used.")
        c.execute("DELETE FROM personal_accounts WHERE email=?", (e,))
    if new_role != current:
        store.set_user_role(e, new_role)
    return {"email": e, "role": new_role, "invite": invite_id}


# -------------------------------------------------------------- onboarding

def onboarding_state(email: str, *, store: Any) -> dict:
    """What the SPA shows a signed-in person: whether they are personal, how
    their turns would be paid, and the invites waiting for them."""
    e = _norm(email)
    personal = is_personal(e, store)
    seat = False
    try:
        from neo.core import spawn_options
        seat = spawn_options.seat_ready(e, store)
    except Exception:  # noqa: BLE001
        seat = False
    keys = byok_providers(e, db=store) if personal else []
    if not personal:
        state = "member"
    elif seat:
        state = "ready_seat"
    elif keys:
        state = "ready_key"
    else:
        state = "needs_credential"
    invites = [{k: i[k] for k in ("id", "role", "invited_by", "created_at")}
               for i in pending_invites_for(e, db=store)]
    return {"personal": personal, "state": state, "seat_connected": seat,
            "byok_providers": keys, "invites": invites,
            "key_providers": key_providers()}
