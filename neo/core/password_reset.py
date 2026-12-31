"""Self-service "Forgot password?" for password sign-in.

A sole administrator who signs in with a password and forgets it had no way
back in: ``/api/me/password`` needs a session, and the admin reset only works
on OTHER users. This module is the credential half of the normal flow; the
routes are in ``neo/web/routes/password_auth.py``.

  * ``mint``     a single-use reset token (``secrets.token_urlsafe(32)``, 256
                 bits) for an email that has BOTH a users row and a password
                 row. Only its sha256 is stored, one row per email, so a newer
                 token voids every older one. Expires in 30 minutes.
  * ``consume``  checks the password policy FIRST (a typo never burns the
                 link), then deletes the row in one statement (single use, no
                 race), then sets the password with ``must_change`` off.
  * ``deliver``  the instance's EXISTING outbound mail, same order as the
                 setup link: ``NEO_SMTP_URL`` when set, else the publisher
                 relay (on the publisher itself, the relay's own system
                 sender, in-process). The relay is signed with the instance key, which the
                 email installer keeps root-only, so the web process cannot
                 sign it: it drops the message in a spool directory and the
                 root ``neo-password-mail.path`` unit relays it (the same
                 pattern as the setup page's "email me a new link"). That unit
                 empties the spool and reads the settings as the service
                 user; root only signs (``drain_spool``). The spool
                 directory only exists where the installer created it next to
                 that unit; anywhere else there is simply no delivery.
  * ``render``   FIXED templates; the only caller text is the link, and only
                 when it matches ``valid_link``.

The link is built from the instance's configured public origin
(``org_config.public_base_url``, i.e. ``VULCAN_PUBLIC_URL``), never from the
request: a Host header must not decide where a reset link points.

Nothing here logs a token, a link or a clear address (``mask_email`` only).

Root fallback when mail is broken: ``sudo neo-setup reset-password <email>``
prints a fresh link in the terminal (``main`` below, ``link`` subcommand).
"""
from __future__ import annotations

import hashlib
import html as _html
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
from pathlib import Path
from typing import Optional

log = logging.getLogger("neo.password_reset")

TOKEN_TTL_SECS = 30 * 60
KINDS = ("reset", "changed")
SPOOL_DIRNAME = "password-mail"
SPOOL_MAX = 50                       # a flood cannot fill the data disk
SUBJECTS = {"reset": "Reset your Neo password",
            "changed": "Your Neo password was changed"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS password_reset_tokens (
    email       TEXT PRIMARY KEY,      -- one live token per email: newest wins
    token_sha   TEXT NOT NULL,         -- sha256 hex of the raw token
    expires_at  INTEGER NOT NULL,
    created_at  INTEGER NOT NULL
);
"""

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = rf"(?:{_LABEL}\.)+[a-z]{{2,63}}"
_PORT = r"(?::[0-9]{1,5})?"
_BASE = rf"(?:https://{_HOST}{_PORT}|http://(?:localhost|127\.0\.0\.1){_PORT})"
_BASE_RE = re.compile(rf"^{_BASE}$")
_LINK_RE = re.compile(rf"^{_BASE}/reset\?token=[A-Za-z0-9_-]{{43}}$")


class ResetError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ---------------------------------------------------------------------------
# tokens
# ---------------------------------------------------------------------------

def _norm(email: str) -> str:
    return (email or "").strip().lower()


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _connect(db) -> sqlite3.Connection:
    from neo.core import passwords
    c = passwords._connect(db)          # creates user_passwords too
    c.executescript(SCHEMA)
    return c


def eligible(email: str, *, db=None) -> bool:
    """A member (users row) who signs in with a password (password row)."""
    e = _norm(email)
    if not e or "@" not in e:
        return False
    try:
        with _connect(db) as c:
            return c.execute(
                "SELECT 1 FROM user_passwords p JOIN users u ON lower(u.email) = p.email"
                " WHERE p.email = ?", (e,)).fetchone() is not None
    except sqlite3.Error:
        return False


def mint(email: str, *, db=None, now: Optional[int] = None) -> Optional[str]:
    """A fresh raw token for ``email``, or None when it is not eligible.
    Replaces any older token for that email (the old link dies)."""
    e = _norm(email)
    if not eligible(e, db=db):
        return None
    now = int(now if now is not None else time.time())
    raw = secrets.token_urlsafe(32)
    with _connect(db) as c:
        c.execute("DELETE FROM password_reset_tokens WHERE expires_at <= ?", (now,))
        c.execute(
            "INSERT INTO password_reset_tokens (email, token_sha, expires_at, created_at)"
            " VALUES (?, ?, ?, ?) ON CONFLICT(email) DO UPDATE SET"
            " token_sha=excluded.token_sha, expires_at=excluded.expires_at,"
            " created_at=excluded.created_at",
            (e, _sha(raw), now + TOKEN_TTL_SECS, now))
    return raw


def lookup(raw: Optional[str], *, db=None, now: Optional[int] = None) -> Optional[str]:
    """The email a live token belongs to, else None. Does not consume it."""
    if not isinstance(raw, str) or not _TOKEN_RE.match(raw):
        return None
    now = int(now if now is not None else time.time())
    try:
        with _connect(db) as c:
            row = c.execute("SELECT email FROM password_reset_tokens"
                            " WHERE token_sha = ? AND expires_at > ?",
                            (_sha(raw), now)).fetchone()
    except sqlite3.Error:
        return None
    if not row or not eligible(row[0], db=db):
        return None
    return row[0]


def consume(raw: Optional[str], new_password: str, *, db=None,
            now: Optional[int] = None) -> str:
    """Set the new password with a live token; returns the email.

    Raises ``passwords.PasswordError`` for a password that fails policy (the
    token survives, so the user can retry) or ``ResetError("invalid_token")``.
    """
    from neo.core import passwords
    passwords.check_policy(new_password)
    if not isinstance(raw, str) or not _TOKEN_RE.match(raw):
        raise ResetError("invalid_token")
    now = int(now if now is not None else time.time())
    with _connect(db) as c:
        # One statement: two requests racing the same link cannot both win.
        row = c.execute("DELETE FROM password_reset_tokens"
                        " WHERE token_sha = ? AND expires_at > ? RETURNING email",
                        (_sha(raw), now)).fetchone()
    if not row:
        raise ResetError("invalid_token")
    email = row[0]
    if not eligible(email, db=db):          # removed from the org since the mail
        raise ResetError("invalid_token")
    passwords.set_password(email, new_password, by="password-reset",
                           must_change=False, db=db)
    return email


# ---------------------------------------------------------------------------
# links + templates
# ---------------------------------------------------------------------------

def valid_base(base: str) -> bool:
    return isinstance(base, str) and len(base) <= 260 and bool(_BASE_RE.match(base))


def valid_link(link: str) -> bool:
    return isinstance(link, str) and len(link) <= 400 and bool(_LINK_RE.match(link))


def public_base(*, db=None) -> str:
    """The instance's configured public origin, '' when unset or unusable."""
    try:
        from neo.core import org_config
        base = org_config.public_base_url(db=db)
    except Exception:  # noqa: BLE001
        return ""
    return base if valid_base(base) else ""


def link_for(base: str, raw: str) -> str:
    return f"{base.rstrip('/')}/reset?token={raw}"


def render(kind: str, link: Optional[str] = None) -> tuple[str, str, str]:
    """(subject, text, html): the ONLY messages this feature sends."""
    if kind == "reset":
        if not valid_link(link or ""):
            raise ResetError("bad_link")
        a = _html.escape(link, quote=True)
        text = ("Someone asked to reset the password for your Neo account. "
                "Choose a new password here:\n\n"
                f"{link}\n\n"
                "This link works once and expires in 30 minutes.\n\n"
                "If you didn't ask for this, ignore this email. Your password "
                "stays the same.\n")
        html = ("<p>Someone asked to reset the password for your Neo account.</p>"
                f"<p><a href=\"{a}\">Choose a new password</a></p>"
                "<p>This link works once and expires in 30 minutes.</p>"
                "<p style=\"color:#6b7280;font-size:12px\">If you didn't ask for this, "
                "ignore this email. Your password stays the same.</p>")
        return SUBJECTS["reset"], text, html
    if kind == "changed":
        text = ("The password for your Neo account was just changed.\n\n"
                "If this was you, there's nothing to do. If it wasn't, contact "
                "your Neo administrator right away.\n")
        html = ("<p>The password for your Neo account was just changed.</p>"
                "<p>If this was you, there's nothing to do. If it wasn't, contact "
                "your Neo administrator right away.</p>")
        return SUBJECTS["changed"], text, html
    raise ResetError("bad_kind")


# ---------------------------------------------------------------------------
# delivery: the setup link's path (SMTP, else the publisher relay)
# ---------------------------------------------------------------------------

def spool_dir() -> Path:
    from neo.core import paths
    return paths.data() / SPOOL_DIRNAME


def _valid_rcpt(to) -> bool:
    from neo.core import setup_code
    return (isinstance(to, str) and to == to.strip() and to.count("@") == 1
            and not any(ch in to for ch in "\r\n\t\x00 ")
            and setup_code.valid_email(to))


def send_relay(to: str, kind: str, link: Optional[str], *, client=None) -> None:
    from neo.core import setup_mail
    from neo.core.neo_feed_client import FeedClient, FeedClientError
    cl = client or FeedClient()
    if not setup_mail.relay_enrolled(cl):
        raise setup_mail.MailDeliveryError("relay_not_enrolled")
    body = {"to": to, "kind": kind}
    if kind == "reset":
        body["link"] = link
    try:
        cl._call(cl._signed("POST", cl._url(RELAY_PATH), json.dumps(body).encode()))
    except FeedClientError as e:
        if e.status == 429:
            raise setup_mail.MailDeliveryError("relay_rate_limited") from None
        if e.status == 403:
            raise setup_mail.MailDeliveryError("relay_refused") from None
        raise setup_mail.MailDeliveryError("relay_failed", f"status {e.status}") from None


RELAY_PATH = "/api/neo/feed/v1/password-mail"


def _spool(to: str, kind: str, link: Optional[str]) -> None:
    from neo.core import setup_mail
    d = spool_dir()
    try:
        if len([p for p in d.iterdir() if p.suffix == ".json"]) >= SPOOL_MAX:
            raise setup_mail.MailDeliveryError("spool_full")
    except OSError:
        raise setup_mail.MailDeliveryError("no_mail_delivery") from None
    name = f"{int(time.time())}-{secrets.token_hex(8)}"
    tmp = d / f".{name}.tmp"                 # the unit's glob is *.json
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"to": to, "kind": kind, "link": link, "at": int(time.time())}, f)
    os.replace(tmp, d / f"{name}.json")


def _is_publisher() -> bool:
    try:
        from neo.core import org_config
        return bool(org_config.get("publisher_enabled", False))
    except Exception:  # noqa: BLE001
        return False


def deliver(to: str, kind: str, link: Optional[str] = None, *,
            allow_spool: bool = True) -> str:
    """Send one fixed-template message; returns "smtp", "relay" or "spool".
    Raises ``setup_mail.MailDeliveryError``."""
    from neo.core import setup_mail
    subject, text, html = render(kind, link)
    if (os.environ.get("NEO_SMTP_URL") or "").strip():
        try:
            setup_mail.send_smtp_message(to, subject, text, html,
                                         payload_ref=f"neo-password-{kind}")
        except RuntimeError as e:          # env_guard: VULCAN_ENV is not prod
            if isinstance(e, setup_mail.MailDeliveryError):
                raise
            raise setup_mail.MailDeliveryError("send_blocked") from None
        return "smtp"
    if _is_publisher():
        # This instance IS the publisher (Neo's own deployment): the relay's
        # sender is local, so use it in-process rather than relaying to self.
        from neo.web.routes.neo_setup_relay import send_system_mail
        send_system_mail(to, subject, html, payload_ref=f"neo-password-{kind}")
        return "relay"
    if setup_mail.relay_enrolled():
        send_relay(to, kind, link)
        return "relay"
    if allow_spool and spool_dir().is_dir():
        _spool(to, kind, link)
        return "spool"
    raise setup_mail.MailDeliveryError("no_mail_delivery")


def _publisher_or_error() -> bool:
    """Is this the publisher? Unlike ``_is_publisher`` a database that cannot be
    read is an error here, not a no: nothing is sent on a guess."""
    from neo.core import org_config
    if not org_config.readable():
        raise ResetError("settings_unreadable")
    return bool(org_config.get("publisher_enabled", False))


def _sendable(msg, now: int) -> bool:
    return (isinstance(msg, dict) and msg.get("kind") in KINDS
            and _valid_rcpt(msg.get("to"))
            and type(msg.get("at")) is int and 0 <= now - msg["at"] < TOKEN_TTL_SECS
            and (msg["kind"] != "reset" or (isinstance(msg.get("link"), str)
                                            and valid_link(msg["link"]))))


def _attempt(msg: dict, send) -> str:
    """"sent" or "failed", with a line in the log."""
    from neo.core import setup_code
    masked = setup_code.mask_email(msg["to"])
    try:
        how = send(msg["to"], msg["kind"], msg.get("link"))
        log.info("password-mail: %s -> %s via %s", msg["kind"], masked, how)
        return "sent"
    except Exception as e:  # noqa: BLE001
        log.warning("password-mail: %s -> %s failed (%s)", msg["kind"], masked,
                    getattr(e, "code", type(e).__name__))
        return "failed"


def take_spool(*, now: Optional[int] = None) -> dict:
    """The service user's half of ``drain_spool``: empties the spool folder, reads
    the settings, sends what this server can send itself (SMTP, or the publisher's
    own sender). What needs the root-only instance key comes back in ``relay``.
    Every file is removed BEFORE anything is sent, so a bad one cannot retrigger
    the path unit; anything stale or malformed is dropped unsent."""
    now = int(now if now is not None else time.time())
    out = {"sent": 0, "dropped": 0, "failed": 0, "relay": []}
    from neo.core import safe_files
    try:
        files = sorted(p for p in spool_dir().iterdir() if p.suffix == ".json")
    except OSError:
        return out
    good = []
    for p in files:
        try:
            msg = json.loads(safe_files.plain_text(p, SPOOL_FILE_MAX))
        except (OSError, ValueError, RecursionError):
            msg = None
        try:
            p.unlink()
        except OSError:
            pass
        if _sendable(msg, now):
            good.append({k: msg.get(k) for k in ("to", "kind", "link", "at")})
        else:
            out["dropped"] += 1
    out["dropped"] += len(good[SPOOL_MAX:])
    good = good[:SPOOL_MAX]
    if not good:
        return out
    try:
        here = bool((os.environ.get("NEO_SMTP_URL") or "").strip()) or _publisher_or_error()
    except Exception as e:  # noqa: BLE001
        log.warning("password-mail: %d not sent, the settings cannot be read (%s)",
                    len(good), getattr(e, "code", type(e).__name__))
        out["failed"] += len(good)
        return out
    if not here:
        out["relay"] = good
        return out
    for msg in good:
        out[_attempt(msg, lambda *a: deliver(*a, allow_spool=False))] += 1
    return out


_TAKE = ("import json, logging, sys; sys.path.insert(0, sys.argv[1]); "
         "from neo.core import password_reset as p; "
         "logging.basicConfig(level=logging.INFO, format='%(message)s'); "
         "print(json.dumps(p.take_spool()))")
TAKE_LIMIT_S = 90                    # the unit has 120
SPOOL_FILE_MAX = 16 * 1024


def _take_as_owner() -> dict:
    """Root: ``take_spool`` as the user who owns the data folder. That user can swap
    any name in there (the database, the spool folder) for a link or a made-up
    file, so root opens none of them. No answer, or an odd one, is a ``ResetError``."""
    import pwd
    import subprocess
    import tempfile

    from neo.core import paths
    own = os.stat(paths.data())
    if own.st_uid == 0:
        raise ResetError("data_folder_is_roots")
    env = dict(os.environ)
    try:
        env["HOME"] = pwd.getpwuid(own.st_uid).pw_dir      # root's is closed to it
    except KeyError:
        env.pop("HOME", None)
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            # Files, not pipes, and a session of its own: nothing it leaves behind
            # keeps root waiting, and it has no terminal of root's.
            rc = subprocess.run(
                [sys.executable, "-I", "-c", _TAKE, str(Path(__file__).resolve().parents[2])],
                user=own.st_uid, group=own.st_gid, extra_groups=[], start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=out, stderr=err, cwd="/", env=env,
                timeout=TAKE_LIMIT_S).returncode
        except (OSError, subprocess.SubprocessError) as e:
            raise ResetError(f"take_{type(e).__name__}") from None
        err.seek(0)
        for line in err.read(20_000).decode("utf-8", "replace").splitlines()[:200]:
            log.info("%s", "".join(c if c.isprintable() else "?" for c in line)[:300])
        out.seek(0)
        raw = out.read(1_000_001)
    if rc != 0 or len(raw) > 1_000_000:
        raise ResetError("take_failed")
    try:
        got = json.loads(raw)
        if (all(type(got[k]) is int and 0 <= got[k] < 10**6 for k in ("sent", "dropped", "failed"))
                and isinstance(got["relay"], list)):
            return got
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    raise ResetError("take_failed")


def drain_spool(*, now: Optional[int] = None) -> dict:
    """Root (``neo-password-mail.service``): send every spooled message. Everything
    but the signed relay call is done as the service user (``take_spool``); the
    messages that come back are checked again here, that user could write them."""
    if os.geteuid() == 0:
        try:
            got = _take_as_owner()
        except (ResetError, OSError) as e:
            log.warning("password-mail: nothing sent (%s)", getattr(e, "code", type(e).__name__))
            return {"sent": 0, "dropped": 0, "failed": 1}
    else:
        got = take_spool(now=now)
    now = int(now if now is not None else time.time())
    out = {k: got[k] for k in ("sent", "dropped", "failed")}

    def relay(to, kind, link):
        send_relay(to, kind, link)
        return "relay"
    for i, msg in enumerate(got["relay"]):
        if i >= SPOOL_MAX or not _sendable(msg, now):
            out["dropped"] += 1
        else:
            out[_attempt(msg, relay)] += 1
    return out


# ---------------------------------------------------------------------------
# CLI: sudo neo-setup reset-password <email> | neo-setup password-mail (root)
# ---------------------------------------------------------------------------

def main(argv: Optional[list] = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="neo-setup", description="Neo password reset")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("link", help="print a fresh reset link (no mail)")
    s.add_argument("email")
    sub.add_parser("drain", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if os.geteuid() != 0 and os.environ.get("NEO_SETUP_ALLOW_NONROOT") != "1":
        print("neo-setup: run as root (sudo neo-setup ...)", file=sys.stderr)
        return 3
    if a.cmd == "drain":
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        r = drain_spool()
        print(f"password-mail: sent={r['sent']} dropped={r['dropped']} failed={r['failed']}")
        return 0 if not r["failed"] else 2
    from neo.core import org_config
    try:
        enabled = bool(org_config.get("auth_password_enabled"))
    except Exception:  # noqa: BLE001
        enabled = False
    if not enabled:
        print("neo-setup: password sign-in is turned off on this instance.", file=sys.stderr)
        return 3
    email = _norm(a.email)
    raw = mint(email)
    if raw is None:
        print(f"neo-setup: {email} has no password sign-in on this instance "
              "(no member with a password).", file=sys.stderr)
        return 3
    base = public_base()
    if base:
        print("One-time password reset link (works once, expires in 30 minutes):")
        print(f"  {link_for(base, raw)}")
    else:
        print("No public address is configured (VULCAN_PUBLIC_URL). Open this path "
              "on the address you use for Neo (works once, expires in 30 minutes):")
        print(f"  /reset?token={raw}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
