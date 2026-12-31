"""Guest links: open ONE shared task on this instance with no account.

Cross-instance sharing step 1. When a task
owner shares a task with an email address and the org setting
``guest_links_enabled`` is on, the invite email carries a signed link. The
invitee opens it, confirms a one-time code mailed to the INVITED address, and
reads that one task, read-only, in a guest session. Nothing is copied off this
instance and no user row is created by the guest flow itself.

THE TOKEN
  itsdangerous ``URLSafeTimedSerializer`` over ``[task, email, generation,
  jti]`` with this module's own salt, keyed by the instance's existing signing
  secret (``ECHO_APPROVAL_SECRET`` or ``VULCAN_SESSION_SECRET``; no new env
  var). ``generation`` is the share row's ``created_at``, the same binding the
  attachment links use: unsharing deletes the row, and a later re-share gets a
  new row, so an old link never comes back to life. ``jti`` is a random id
  whose SHA-256 is the only thing persisted (``guest_links`` table), so a
  single link can be revoked without unsharing. Default lifetime 14 days.

  Every guest request re-verifies all of it: setting on, share row present
  with the same generation, link row present and not revoked, token age.

NEW DEVICE = EMAIL CODE (v1 design choice)
  The brief allows "always require the email code on a new device". That is
  what this ships: opening the link starts a PENDING guest session; the task
  is readable only after a 6-digit code sent to the invited address is
  entered. The signed session cookie is the device binding — a forwarded link
  opened anywhere else starts over at the code step, and the code only ever
  goes to the invited mailbox. Codes are stored as an HMAC, live 10 minutes,
  allow 5 attempts, and sending is rate-limited (60 s apart, 5 per hour per
  link).

READ ONLY
  v1 ships read-only guest access. No per-share reply flag: a guest turn would
  run the owner's agent on an unauthenticated stranger's words, which is the
  risk the brief allowed us to skip. The deny-by-default middleware in
  ``neo/web/app.py`` refuses every /api route outside the guest allowlist.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import html as _html
import logging
import os
from neo.core.config import setting
import secrets
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional

log = logging.getLogger("neo.guest_links")

SETTING = "guest_links_enabled"
SESSION_KEY = "guest_link"
SALT = "neo-guest-link-v1"

DEFAULT_TTL = 14 * 24 * 3600
CODE_TTL = 10 * 60
CODE_MAX_ATTEMPTS = 5
CODE_MIN_INTERVAL = 60
CODE_MAX_PER_HOUR = 5
CODE_MAX_PER_DAY = 10
# A verified guest session is good for at most this long before the code step
# repeats (still bounded by the link's own expiry).
SESSION_TTL = 7 * 24 * 3600

_DDL = (
    "CREATE TABLE IF NOT EXISTS guest_links ("
    "  jti_sha TEXT PRIMARY KEY,"
    "  task_number INTEGER NOT NULL,"
    "  email TEXT NOT NULL,"
    "  generation INTEGER NOT NULL,"
    "  issued_by TEXT,"
    "  issued_at INTEGER NOT NULL,"
    "  expires_at INTEGER NOT NULL,"
    "  revoked_at INTEGER,"
    "  last_opened_at INTEGER"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_guest_links_task ON guest_links(task_number, email)",
    "CREATE TABLE IF NOT EXISTS guest_link_codes ("
    "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
    "  jti_sha TEXT NOT NULL,"
    "  code_mac TEXT NOT NULL,"
    "  sent_at INTEGER NOT NULL,"
    "  expires_at INTEGER NOT NULL,"
    "  attempts INTEGER NOT NULL DEFAULT 0,"
    "  used_at INTEGER"
    ")",
    "CREATE INDEX IF NOT EXISTS idx_guest_link_codes_jti ON guest_link_codes(jti_sha)",
)


class GuestLinkError(Exception):
    """A refusal with a stable machine code (``code``) for the API layer."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------------------
# setting + secret
# ---------------------------------------------------------------------------
def enabled(db: Any = None) -> bool:
    """The org setting. Anything unreadable is OFF (fail closed)."""
    try:
        from neo.core import org_config
        return bool(org_config.get(SETTING, False, db=db))
    except Exception:  # noqa: BLE001
        return False


def _secret() -> str:
    """The instance's existing signing secret, read at call time. Refuses
    rather than signing with a well-known fallback."""
    s = (setting("APPROVAL_SECRET")
         or os.environ.get("VULCAN_SESSION_SECRET") or "").strip()
    if not s:
        raise GuestLinkError("no_signing_secret",
                             "no signing secret configured on this instance")
    return s


def _serializer():
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(_secret(), salt=SALT)


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _code_mac(jti_sha: str, code: str) -> str:
    return hmac.new(_secret().encode(), f"{SALT}|code|{jti_sha}|{code}".encode(),
                    hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------
def _db_path(store: Any) -> str:
    base = getattr(store, "_base", None) or store
    p = getattr(base, "db_path", None)
    if not p:
        raise GuestLinkError("no_store")
    return str(p)


@contextlib.contextmanager
def _connect(store: Any) -> Iterator[sqlite3.Connection]:
    """Commit on success, roll back on error, ALWAYS close (a bare
    ``with sqlite3.connect()`` neither closes nor keeps writes made before
    an exception)."""
    c = _db_connect(_db_path(store), timeout=10)
    try:
        for stmt in _DDL:
            c.execute(stmt)
        yield c
        c.commit()
    except BaseException:
        c.rollback()
        raise
    finally:
        c.close()


def _share_row(store: Any, task_number: int, email: str) -> Optional[dict]:
    base = getattr(store, "_base", None) or store
    for row in base.list_task_shares(int(task_number)) or []:
        if (row.get("email") or "").strip().lower() == email:
            return row
    return None


def _norm(email: str) -> str:
    return (email or "").strip().lower()


# ---------------------------------------------------------------------------
# mint / verify / revoke
# ---------------------------------------------------------------------------
def mint(store: Any, task_number: int, email: str, *, issued_by: str | None = None,
         ttl: int = DEFAULT_TTL, now: int | None = None) -> str:
    """A signed guest token for an EXISTING share row. Raises GuestLinkError."""
    e = _norm(email)
    row = _share_row(store, task_number, e)
    if not row:
        raise GuestLinkError("not_shared")
    gen = int(row.get("created_at") or 0)
    jti = secrets.token_urlsafe(18)
    ts = int(now if now is not None else time.time())
    token = _serializer().dumps([int(task_number), e, gen, jti, int(ttl)])
    with _connect(store) as c:
        c.execute(
            "INSERT INTO guest_links (jti_sha, task_number, email, generation, "
            "issued_by, issued_at, expires_at) VALUES (?,?,?,?,?,?,?)",
            (_sha(jti), int(task_number), e, gen, _norm(issued_by or "") or None,
             ts, ts + int(ttl)),
        )
    return token


def _decode(token: str) -> tuple[int, str, int, str, int]:
    from itsdangerous import BadSignature, SignatureExpired
    if not isinstance(token, str) or not token or len(token) > 2048:
        raise GuestLinkError("invalid")
    s = _serializer()
    try:
        data = s.loads(token, max_age=None)
        tn, e, gen, jti, ttl = int(data[0]), str(data[1]), int(data[2]), str(data[3]), int(data[4])
        s.loads(token, max_age=max(1, ttl))  # enforce the link's own lifetime
    except SignatureExpired:
        raise GuestLinkError("expired") from None
    except (BadSignature, ValueError, TypeError, IndexError, KeyError):
        raise GuestLinkError("invalid") from None
    return tn, e, gen, jti, ttl


def _is_removed(store: Any, e: str) -> bool:
    """An admin removed this person: no link lets them in, also one sent
    afterwards, until an admin invites them back. Unreadable counts as removed."""
    from neo.core import removed_members
    try:
        return removed_members.refused(_db_path(store), e)
    except Exception:  # noqa: BLE001 - a guess would let them in
        log.warning("guest link refused: the list of removed people cannot be read", exc_info=True)
        return True


def _check_live(store: Any, tn: int, e: str, gen: int, jti_sha: str,
                now: int) -> None:
    if _is_removed(store, e):
        raise GuestLinkError("revoked")
    row = _share_row(store, tn, e)
    if not row or int(row.get("created_at") or 0) != gen:
        raise GuestLinkError("revoked")
    with _connect(store) as c:
        r = c.execute(
            "SELECT task_number, email, generation, expires_at, revoked_at, issued_by "
            "FROM guest_links WHERE jti_sha = ?", (jti_sha,)).fetchone()
    if not r or int(r[0]) != tn or r[1] != e or int(r[2]) != gen:
        raise GuestLinkError("revoked")
    if r[4] or (r[5] and _is_removed(store, r[5])):     # or who sent it was removed
        raise GuestLinkError("revoked")
    if int(r[3]) < now:
        raise GuestLinkError("expired")


def verify(store: Any, token: str, *, now: int | None = None) -> dict:
    """Validate a guest token end to end. Returns the link identity
    ``{task_number, email, generation, jti_sha}`` or raises GuestLinkError
    (``disabled`` | ``invalid`` | ``expired`` | ``revoked``)."""
    if not enabled(store):
        raise GuestLinkError("disabled")
    tn, e, gen, jti, _ttl = _decode(token)
    ts = int(now if now is not None else time.time())
    jsha = _sha(jti)
    _check_live(store, tn, e, gen, jsha, ts)
    return {"task_number": tn, "email": e, "generation": gen, "jti_sha": jsha}


def revoke(store: Any, task_number: int, email: str, *, now: int | None = None) -> int:
    """Revoke every guest link for (task, email). Returns rows revoked. The
    share itself stays; only the no-account way in is closed."""
    ts = int(now if now is not None else time.time())
    with _connect(store) as c:
        cur = c.execute(
            "UPDATE guest_links SET revoked_at = ? WHERE task_number = ? "
            "AND email = ? AND revoked_at IS NULL",
            (ts, int(task_number), _norm(email)))
        return cur.rowcount


def revoke_all(store: Any, emails: Iterable[str], *, now: int | None = None) -> int:
    """Revoke every guest link these addresses hold or gave out, for any thread."""
    ts = int(now if now is not None else time.time())
    with _connect(store) as c:
        return sum(c.execute(
            "UPDATE guest_links SET revoked_at = ? WHERE (email = ? OR issued_by = ?) "
            "AND revoked_at IS NULL", (ts, _norm(e), _norm(e))).rowcount for e in emails)


def status(store: Any, task_number: int, *, now: int | None = None) -> dict[str, dict]:
    """{email: {state, issued_at, expires_at, last_opened_at}} for the owner's
    Shared-with list. ``state``: active | revoked | expired. Only links whose
    share row is still the same generation count."""
    ts = int(now if now is not None else time.time())
    base = getattr(store, "_base", None) or store
    gens = {(_norm(r.get("email") or "")): int(r.get("created_at") or 0)
            for r in (base.list_task_shares(int(task_number)) or [])}
    out: dict[str, dict] = {}
    with _connect(store) as c:
        rows = c.execute(
            "SELECT email, generation, issued_at, expires_at, revoked_at, "
            "last_opened_at FROM guest_links WHERE task_number = ? "
            "ORDER BY issued_at", (int(task_number),)).fetchall()
    for email, gen, issued, exp, revoked, opened in rows:
        if gens.get(email) != int(gen):
            continue
        state = "revoked" if revoked else ("expired" if int(exp) < ts else "active")
        prev = out.get(email)
        # The newest link wins; an active link anywhere beats a dead one.
        if prev and prev["state"] == "active" and state != "active":
            continue
        out[email] = {"state": state, "issued_at": issued, "expires_at": exp,
                      "last_opened_at": opened}
    return out


# ---------------------------------------------------------------------------
# guest session (lives in the signed session cookie under SESSION_KEY)
# ---------------------------------------------------------------------------
def start_session(session: Any, ident: dict, *, now: int | None = None) -> dict:
    """Bind a verified LINK to this browser as a PENDING guest session. A
    session already verified for the same link stays verified (same device)."""
    ts = int(now if now is not None else time.time())
    cur = session.get(SESSION_KEY)
    if (isinstance(cur, dict) and cur.get("j") == ident["jti_sha"]
            and cur.get("v") and ts - int(cur.get("v") or 0) < SESSION_TTL):
        return cur
    val = {"t": ident["task_number"], "e": ident["email"], "g": ident["generation"],
           "j": ident["jti_sha"], "v": 0, "s": ts}
    session[SESSION_KEY] = val  # top-level assignment marks the cookie modified
    return val


def session_ident(store: Any, session: Any, *, require_verified: bool = True,
                  now: int | None = None) -> dict:
    """The live link behind this session, re-verified against the DB on every
    call. Raises GuestLinkError."""
    if not enabled(store):
        raise GuestLinkError("disabled")
    cur = session.get(SESSION_KEY) if session is not None else None
    if not isinstance(cur, dict):
        raise GuestLinkError("no_guest_session")
    ts = int(now if now is not None else time.time())
    try:
        tn, e, gen, jsha = int(cur["t"]), str(cur["e"]), int(cur["g"]), str(cur["j"])
    except (KeyError, TypeError, ValueError):
        raise GuestLinkError("no_guest_session") from None
    _check_live(store, tn, e, gen, jsha, ts)
    if require_verified:
        v = int(cur.get("v") or 0)
        if not v:
            raise GuestLinkError("code_required")
        if ts - v >= SESSION_TTL:
            raise GuestLinkError("code_required")
    return {"task_number": tn, "email": e, "generation": gen, "jti_sha": jsha,
            "verified": bool(cur.get("v"))}


def end_session(session: Any) -> None:
    if session is not None and SESSION_KEY in session:
        del session[SESSION_KEY]


def mark_opened(store: Any, jti_sha: str, *, now: int | None = None) -> None:
    ts = int(now if now is not None else time.time())
    try:
        with _connect(store) as c:
            c.execute("UPDATE guest_links SET last_opened_at = ? WHERE jti_sha = ?",
                      (ts, jti_sha))
    except Exception:  # noqa: BLE001 -- bookkeeping only
        pass


# ---------------------------------------------------------------------------
# email code
# ---------------------------------------------------------------------------
def mask_email(email: str) -> str:
    local, _, dom = (email or "").partition("@")
    if not dom:
        return "***"
    keep = local[:1] if len(local) <= 2 else local[:2]
    return f"{keep}{'*' * max(1, len(local) - len(keep))}@{dom}"


def render_code_mail(code: str) -> tuple[str, str, str]:
    """(subject, text, html). Fixed template, neutral copy."""
    subject = "Your access code"
    text = (f"Your code to open the shared conversation is {code}.\n\n"
            "It expires in 10 minutes. If you did not try to open a shared "
            "link, you can ignore this email.\n")
    html = (f"<p>Your code to open the shared conversation is "
            f"<b style=\"font-size:18px;letter-spacing:2px\">{_html.escape(code)}</b>.</p>"
            "<p>It expires in 10 minutes. If you did not try to open a shared "
            "link, you can ignore this email.</p>")
    return subject, text, html


def _default_mailer(to: str, subject: str, text: str, html: str) -> None:
    """SMTP when the instance has its own (NEO_SMTP_URL), else the system
    mailbox over the app-only Graph client. Both cross ``transmit()``; the
    single recipient is the invited address, fixed server-side."""
    if (os.environ.get("NEO_SMTP_URL") or "").strip():
        from neo.core import setup_mail
        setup_mail.send_smtp_message(to, subject, text, html,
                                     payload_ref="guest-link-code")
        return
    from neo.core.transmit import transmit
    from neo.domain import email_app
    transmit(channel="email", armed_by=to, recipients=[to],
             payload_ref="guest-link-code",
             send=lambda: email_app.AppOnlyGraphClient().send_mail(
                 to=[to], subject=subject, body_html=html, save_to_sent=False))


# Tests replace this; production uses _default_mailer.
mailer: Callable[[str, str, str, str], None] = _default_mailer


def send_code(store: Any, ident: dict, *, now: int | None = None) -> str:
    """Mint + mail a 6-digit code to the INVITED address. Returns the masked
    address. Raises GuestLinkError(rate_limited | send_failed)."""
    ts = int(now if now is not None else time.time())
    jsha = ident["jti_sha"]
    with _connect(store) as c:
        c.execute("BEGIN IMMEDIATE")        # look and write as one, or parallel asks all pass
        today = [int(r[0]) for r in c.execute(
            "SELECT sent_at FROM guest_link_codes WHERE jti_sha = ? AND sent_at > ?",
            (jsha, ts - 86400)).fetchall()]
        sent = [t for t in today if t > ts - 3600]
        if sent and ts - max(sent) < CODE_MIN_INTERVAL:
            raise GuestLinkError("rate_limited", str(CODE_MIN_INTERVAL - (ts - max(sent))))
        if len(sent) >= CODE_MAX_PER_HOUR:
            raise GuestLinkError("rate_limited", "hour")
        if len(today) >= CODE_MAX_PER_DAY:
            raise GuestLinkError("rate_limited", "day")
        code = f"{secrets.randbelow(10**6):06d}"
        # A new code supersedes any earlier unused one.
        c.execute("UPDATE guest_link_codes SET used_at = ? WHERE jti_sha = ? "
                  "AND used_at IS NULL", (ts, jsha))
        c.execute("INSERT INTO guest_link_codes (jti_sha, code_mac, sent_at, expires_at) "
                  "VALUES (?,?,?,?)", (jsha, _code_mac(jsha, code), ts, ts + CODE_TTL))
    subject, text, html = render_code_mail(code)
    try:
        mailer(ident["email"], subject, text, html)
    except Exception as e:  # noqa: BLE001
        log.warning("guest link code mail failed task=%s err=%s",
                    ident.get("task_number"), type(e).__name__)
        raise GuestLinkError("send_failed") from None
    return mask_email(ident["email"])


def check_code(store: Any, ident: dict, code: str, *, now: int | None = None) -> None:
    """Burn a correct code; raises GuestLinkError(no_code | expired_code |
    too_many_attempts | wrong_code)."""
    ts = int(now if now is not None else time.time())
    jsha = ident["jti_sha"]
    code = (code or "").strip()
    failure: Optional[str] = None
    with _connect(store) as c:
        c.execute("BEGIN IMMEDIATE")        # parallel guesses must not all read the same count
        r = c.execute(
            "SELECT id, code_mac, expires_at, attempts FROM guest_link_codes "
            "WHERE jti_sha = ? AND used_at IS NULL ORDER BY id DESC LIMIT 1",
            (jsha,)).fetchone()
        if not r:
            raise GuestLinkError("no_code")
        cid, mac, exp, attempts = r
        if int(exp) < ts:
            raise GuestLinkError("expired_code")
        if int(attempts) >= CODE_MAX_ATTEMPTS:
            raise GuestLinkError("too_many_attempts")
        ok = (len(code) == 6 and code.isascii() and code.isdigit()
              and hmac.compare_digest(mac, _code_mac(jsha, code)))
        if ok:
            c.execute("UPDATE guest_link_codes SET used_at = ? WHERE id = ?", (ts, cid))
        else:
            # Record the failed attempt and let the block COMMIT it; raising
            # inside would roll the counter back and void the attempt cap.
            c.execute("UPDATE guest_link_codes SET attempts = attempts + 1 WHERE id = ?",
                      (cid,))
            if int(attempts) + 1 >= CODE_MAX_ATTEMPTS:
                c.execute("UPDATE guest_link_codes SET used_at = ? WHERE id = ?", (ts, cid))
                failure = "too_many_attempts"
            else:
                failure = "wrong_code"
    if failure:
        raise GuestLinkError(failure)


def mark_verified(session: Any, *, now: int | None = None) -> None:
    ts = int(now if now is not None else time.time())
    cur = dict(session.get(SESSION_KEY) or {})
    cur["v"] = ts
    session[SESSION_KEY] = cur


# ---------------------------------------------------------------------------
# invite email helpers
# ---------------------------------------------------------------------------
def link_url(base_url: str, token: str) -> str:
    """The URL an invitee clicks. The token rides in the FRAGMENT so it never
    reaches server logs or a Referer header."""
    return f"{(base_url or '').rstrip('/')}/app/guest#t={token}"


def invite_paragraph_html(url: str) -> str:
    u = _html.escape(url, quote=True)
    return (f"<p>No account? Open it directly: <a href=\"{u}\">view the conversation</a>. "
            "We'll email a one-time code to this address to confirm it's you. "
            "The link works for 14 days.</p>")


def link_for_invite(store: Any, task_number: int, email: str, *,
                    issued_by: str | None, base_url: str) -> Optional[str]:
    """Mint a link for an invite email, or None when the setting is off or
    anything is missing. Never raises: the share stands either way."""
    try:
        if not enabled(store) or not base_url:
            return None
        return link_url(base_url, mint(store, task_number, email, issued_by=issued_by))
    except Exception as e:  # noqa: BLE001
        log.warning("guest link mint failed task=%s err=%s", task_number, e)
        return None


