"""Publisher side of the invite-gated Neo update feed (P3).

Any Neo whose org setting ``publisher_enabled`` is ON serves a feed; nothing
here is specific to one org. Two tables, in the instance's state.db:

``neo_invites``        one-time invites a super admin hands to a new install.
                       Either a CODE (only its SHA-256 is stored; the
                       plaintext is returned once, at creation, and never
                       again) or an EMAIL: the box's admin types that address
                       into the one-liner and the feed redeems the pending
                       invite for it (``redeem_by_email``). An email invite has
                       no usable code at all.
``neo_installations``  one row per redeemed invite: the instance's ed25519
                       public key (every later request is signed with it),
                       its channel, revocation, and the admin ``email`` it
                       bound at redeem (the ONLY address the setup-link
                       relay will mail for it). ``version`` / ``health`` /
                       ``last_update_result`` / ``last_seen`` are written ONLY
                       by an opted-in report — an update check alone records
                       nothing about the instance (decision 2).

The routes in ``neo/web/routes/neo_feed.py`` are thin wrappers over this.
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import time
from pathlib import Path
from typing import Any, Optional

from neo.core import neo_feed_proto as proto

# Default invite lifetime: 7 days (was 14). An unredeemed code is a bearer
# credential sitting in someone's chat history; the shorter the better. The admin
# picks one of INVITE_TTL_CHOICES per invite; the env var moves the default.
INVITE_TTL_SECS = int(os.environ.get("NEO_FEED_INVITE_TTL_SECS", str(7 * 86400)))
INVITE_TTL_CHOICES = (24 * 3600, 7 * 86400, 14 * 86400)
# An instance that has not reported within this window counts as "not sharing"
# in the fleet view (it may have switched sharing off; it can never tell us).
SHARING_WINDOW_SECS = int(os.environ.get("NEO_FEED_SHARING_WINDOW_SECS", str(30 * 86400)))

REPORT_KEYS = frozenset({"shared", "version", "health", "update_result"})
HEALTH_VALUES = ("ok", "degraded", "failing", "unknown")
UPDATE_RESULTS = ("none", "success", "rolled_back", "failed", "paused_conflict")
# Replay window: a signed request is accepted only within ±SKEW_SECS of its
# timestamp, so remembering accepted nonces a little longer than 2×skew covers
# every request that could still validate. Persisted, so a restart does not
# reopen the window.
REPLAY_TTL_SECS = 2 * proto.SKEW_SECS + 60
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,39}$")


class FeedError(Exception):
    def __init__(self, status: int, code: str, detail: str = ""):
        super().__init__(code)
        self.status = status
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------------------
# paths + DB
# ---------------------------------------------------------------------------

def feed_dir() -> Path:
    from neo.core import paths  # noqa: WPS433 — lazy
    return Path(os.environ.get("NEO_FEED_DIR") or (paths.data() / "feed"))


def _db_path() -> str:
    from neo.core.storage import default_state_db  # noqa: WPS433 — lazy

    return default_state_db()


def _conn(db_path: Optional[str] = None) -> sqlite3.Connection:
    c = _db_connect(db_path or _db_path(), timeout=15)
    c.execute("PRAGMA busy_timeout=15000")
    c.row_factory = sqlite3.Row
    ensure_tables(c)
    return c


def ensure_tables(c: sqlite3.Connection) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS neo_invites ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " code_hash TEXT NOT NULL UNIQUE,"
        " channel TEXT NOT NULL,"
        " created_by TEXT NOT NULL,"
        " created_at INTEGER NOT NULL,"
        " expires_at INTEGER,"
        " redeemed_at INTEGER,"
        " instance_id TEXT,"
        " revoked INTEGER NOT NULL DEFAULT 0)")
    c.execute(
        "CREATE TABLE IF NOT EXISTS neo_installations ("
        " instance_id TEXT PRIMARY KEY,"
        " instance_pubkey TEXT NOT NULL UNIQUE,"
        " channel TEXT NOT NULL,"
        " invite_id INTEGER,"
        " created_at INTEGER NOT NULL,"
        " revoked INTEGER NOT NULL DEFAULT 0,"
        " last_seen INTEGER,"
        " version TEXT,"
        " health TEXT,"
        " last_update_result TEXT)")
    c.execute(
        "CREATE TABLE IF NOT EXISTS neo_feed_replay ("
        " key TEXT PRIMARY KEY,"
        " expires_at INTEGER NOT NULL)")
    c.execute(
        "CREATE TABLE IF NOT EXISTS neo_feed_rate ("
        " bucket TEXT NOT NULL,"
        " at REAL NOT NULL)")
    c.execute("CREATE INDEX IF NOT EXISTS neo_feed_rate_bucket ON neo_feed_rate(bucket, at)")
    _add_column(c, "neo_invites", "email", "TEXT")
    _add_column(c, "neo_installations", "email", "TEXT")


def _add_column(c: sqlite3.Connection, table: str, col: str, decl: str) -> None:
    cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
    if col not in cols:
        try:
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        except sqlite3.OperationalError as e:   # a concurrent migrator won
            if "duplicate column" not in str(e).lower():
                raise


_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@"
                       r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                       r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")


def normalize_email(email: Any) -> str:
    """The canonical (lower-cased, trimmed) address, or "" when it is not one
    plain address. Lists, display names and header characters never match."""
    if not isinstance(email, str):
        return ""
    e = email.strip().lower()
    if len(e) > 254 or not _EMAIL_RE.match(e):
        return ""
    return e


def email_bucket(email: str) -> str:
    """Rate-limit bucket for an address; the address itself is never stored."""
    return "redeem-email:" + hashlib.sha256(email.encode("utf-8")).hexdigest()[:32]


def _hash(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# invites (super admin)
# ---------------------------------------------------------------------------

def create_invite(channel: str, *, by: str, db_path: Optional[str] = None,
                  now: Optional[int] = None, ttl: Optional[int] = None,
                  email: Optional[str] = None) -> dict:
    """A code invite, or with ``email`` an email-bound one.

    An email invite stores the hash of a random value nobody ever sees, so
    it can only be redeemed through ``redeem_by_email`` and returns no code.
    """
    if channel not in proto.CHANNELS:
        raise FeedError(400, "bad_channel", f"channel must be one of {proto.CHANNELS}")
    bound = None
    if email is not None and str(email).strip():
        bound = normalize_email(email)
        if not bound:
            raise FeedError(400, "bad_email", "one plain email address")
    now = int(now if now is not None else time.time())
    code = "neo-inv-" + secrets.token_urlsafe(24)
    ttl = INVITE_TTL_SECS if ttl is None else ttl
    with _conn(db_path) as c:
        cur = c.execute(
            "INSERT INTO neo_invites (code_hash, channel, created_by, created_at, expires_at,"
            " email) VALUES (?,?,?,?,?,?)",
            (_hash(code), channel, by, now, now + ttl if ttl else None, bound))
        inv_id = cur.lastrowid
    if bound:
        code = ""   # dropped: the hash above can never be matched by anyone
        return {"id": inv_id, "code": None, "email": bound, "channel": channel,
                "expires_at": now + ttl if ttl else None}
    # The ONLY time the plaintext code exists outside the admin's screen.
    return {"id": inv_id, "code": code, "email": None, "channel": channel,
            "expires_at": now + ttl if ttl else None}


def list_invites(db_path: Optional[str] = None, now: Optional[int] = None) -> list[dict]:
    now = int(now if now is not None else time.time())
    with _conn(db_path) as c:
        rows = c.execute(
            "SELECT id, channel, email, created_by, created_at, expires_at, redeemed_at,"
            " instance_id, revoked FROM neo_invites ORDER BY id DESC").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["revoked"] = bool(d["revoked"])
        d["status"] = ("revoked" if d["revoked"] else "redeemed" if d["redeemed_at"]
                       else "expired" if d["expires_at"] and d["expires_at"] <= now
                       else "open")
        out.append(d)
    return out


def revoke_invite(invite_id: int, db_path: Optional[str] = None) -> bool:
    with _conn(db_path) as c:
        cur = c.execute("UPDATE neo_invites SET revoked = 1 WHERE id = ? AND redeemed_at IS NULL",
                        (int(invite_id),))
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# redeem + request auth (instances)
# ---------------------------------------------------------------------------

def _check_pubkey(instance_pubkey: str) -> None:
    try:
        proto.parse_public(instance_pubkey or "")
    except Exception:  # noqa: BLE001
        raise FeedError(400, "bad_pubkey") from None


def _enroll(c: sqlite3.Connection, row: sqlite3.Row, instance_pubkey: str,
            email: Optional[str], now: int) -> dict:
    if c.execute("SELECT 1 FROM neo_installations WHERE instance_pubkey = ?",
                 (instance_pubkey,)).fetchone():
        raise FeedError(409, "pubkey_in_use")
    instance_id = "inst_" + secrets.token_hex(12)
    c.execute("UPDATE neo_invites SET redeemed_at = ?, instance_id = ? WHERE id = ?",
              (now, instance_id, row["id"]))
    c.execute(
        "INSERT INTO neo_installations (instance_id, instance_pubkey, channel, invite_id,"
        " created_at, email) VALUES (?,?,?,?,?,?)",
        (instance_id, instance_pubkey, row["channel"], row["id"], now, email or None))
    return {"instance_id": instance_id, "channel": row["channel"]}


def redeem(invite: str, instance_pubkey: str, proof: str, *, email: Optional[str] = None,
           db_path: Optional[str] = None, now: Optional[int] = None) -> dict:
    """Redeem a CODE invite. With ``email`` the proof also covers that address
    and the installation is bound to it (the setup-link relay's recipient)."""
    invite = (invite or "").strip()
    if not invite or len(invite) > 200:
        raise FeedError(400, "bad_invite")
    bound = ""
    if email is not None and str(email).strip():
        bound = normalize_email(email)
        if not bound:
            raise FeedError(400, "bad_email")
    _check_pubkey(instance_pubkey)
    if not proto.verify(instance_pubkey, proto.redeem_message(invite, bound), proof or ""):
        raise FeedError(400, "bad_proof", "proof must sign the invite with the registered key")
    now = int(now if now is not None else time.time())
    with _conn(db_path) as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT id, channel FROM neo_invites WHERE code_hash = ? AND revoked = 0"
            " AND redeemed_at IS NULL AND (expires_at IS NULL OR expires_at > ?)",
            (_hash(invite), now)).fetchone()
        if row is None:
            # One answer for unknown / used / revoked / expired: no oracle.
            raise FeedError(403, "invite_invalid")
        return _enroll(c, row, instance_pubkey, bound, now)


def redeem_by_email(email: str, instance_pubkey: str, proof: str, *,
                    db_path: Optional[str] = None, now: Optional[int] = None) -> dict:
    """Redeem the oldest OPEN invite bound to ``email``.

    The proof signs ``proto.redeem_email_message(email)`` with the new key.
    No pending invite, a used, revoked or expired one: the same 403 as an
    unknown code. What this proves is only "someone typed this address";
    the setup link that actually opens the box is mailed TO that address,
    so possession of the mailbox is the factor (see the setup-link relay).
    """
    bound = normalize_email(email)
    if not bound:
        raise FeedError(400, "bad_email")
    _check_pubkey(instance_pubkey)
    if not proto.verify(instance_pubkey, proto.redeem_email_message(bound), proof or ""):
        raise FeedError(400, "bad_proof", "proof must sign the email with the registered key")
    now = int(now if now is not None else time.time())
    with _conn(db_path) as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT id, channel FROM neo_invites WHERE email = ? AND revoked = 0"
            " AND redeemed_at IS NULL AND (expires_at IS NULL OR expires_at > ?)"
            " ORDER BY id LIMIT 1", (bound, now)).fetchone()
        if row is None:
            raise FeedError(403, "invite_invalid")
        return _enroll(c, row, instance_pubkey, bound, now)


def authenticate(headers: Any, method: str, path: str, body: bytes, *,
                 db_path: Optional[str] = None, now: Optional[int] = None) -> dict:
    """The installation row for a correctly signed request, else FeedError.

    Revoked => 403 even with a valid signature: revocation is the off switch.
    """
    iid = (headers.get(proto.HDR_INSTANCE) or "").strip()
    ts = (headers.get(proto.HDR_TS) or "").strip()
    sig = (headers.get(proto.HDR_SIG) or "").strip()
    nonce = (headers.get(proto.HDR_NONCE) or "").strip()
    if nonce and not proto.NONCE_RE.match(nonce):
        raise FeedError(401, "bad_nonce")
    if not iid or not ts or not sig or not proto.INSTANCE_ID_RE.match(iid):
        raise FeedError(401, "unsigned")
    try:
        ts_i = int(ts)
    except ValueError:
        raise FeedError(401, "bad_timestamp") from None
    now = int(now if now is not None else time.time())
    if abs(now - ts_i) > proto.SKEW_SECS:
        raise FeedError(401, "stale_timestamp")
    with _conn(db_path) as c:
        row = c.execute("SELECT * FROM neo_installations WHERE instance_id = ?",
                        (iid,)).fetchone()
    if row is None:
        raise FeedError(401, "unknown_instance")
    if not proto.verify(row["instance_pubkey"], proto.canonical(method, path, ts, body, nonce),
                        sig):
        raise FeedError(401, "bad_signature")
    if row["revoked"]:
        raise FeedError(403, "revoked")
    # Only a correctly signed request reaches the cache, so junk cannot fill it.
    if not _first_use(iid, nonce or ("sig:" + sig), now=now, db_path=db_path):
        raise FeedError(401, "replayed")
    return dict(row)


def _first_use(instance_id: str, token: str, *, now: int,
               db_path: Optional[str] = None) -> bool:
    """Record (instance, nonce); False when it was already used in-window."""
    key = hashlib.sha256(f"{instance_id}\n{token}".encode("utf-8")).hexdigest()
    with _conn(db_path) as c:
        c.execute("DELETE FROM neo_feed_replay WHERE expires_at <= ?", (now,))
        cur = c.execute("INSERT OR IGNORE INTO neo_feed_replay (key, expires_at) VALUES (?, ?)",
                        (key, now + REPLAY_TTL_SECS))
        return cur.rowcount == 1


def rate_ok(bucket: str, limit: int, window: float, *, db_path: Optional[str] = None,
            now: Optional[float] = None) -> bool:
    """Sliding-window limiter persisted in the state DB, so a restart (or a
    second worker process) does not hand out a fresh allowance. Records the
    attempt only when it is allowed."""
    now = float(now if now is not None else time.time())
    with _conn(db_path) as c:
        c.execute("DELETE FROM neo_feed_rate WHERE at <= ?", (now - window,))
        n = c.execute("SELECT COUNT(*) FROM neo_feed_rate WHERE bucket = ?",
                      (bucket,)).fetchone()[0]
        if n >= limit:
            return False
        c.execute("INSERT INTO neo_feed_rate (bucket, at) VALUES (?, ?)", (bucket, now))
        return True


# ---------------------------------------------------------------------------
# telemetry (opt-in only)
# ---------------------------------------------------------------------------

def validate_report(body: Any) -> dict:
    """The exact, closed shape of a report. Anything else is refused whole, so
    nothing beyond version/health/update_result can ever be stored."""
    if not isinstance(body, dict):
        raise FeedError(400, "bad_report")
    if body.get("shared") is not True:
        raise FeedError(403, "not_shared",
                        "reports are accepted only from instances with share_usage_stats on")
    extra = set(body) - REPORT_KEYS
    if extra:
        raise FeedError(400, "unexpected_fields", ",".join(sorted(extra)))
    version = body.get("version")
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        raise FeedError(400, "bad_version")
    health = body.get("health")
    if health not in HEALTH_VALUES:
        raise FeedError(400, "bad_health")
    ur = body.get("update_result")
    if ur is not None and ur not in UPDATE_RESULTS:
        raise FeedError(400, "bad_update_result")
    return {"version": version, "health": health, "update_result": ur}


def record_report(instance_id: str, report: dict, *, db_path: Optional[str] = None,
                  now: Optional[int] = None) -> None:
    now = int(now if now is not None else time.time())
    with _conn(db_path) as c:
        c.execute(
            "UPDATE neo_installations SET version = ?, health = ?, last_update_result ="
            " COALESCE(?, last_update_result), last_seen = ? WHERE instance_id = ?",
            (report["version"], report["health"], report["update_result"], now, instance_id))


# ---------------------------------------------------------------------------
# fleet (super admin)
# ---------------------------------------------------------------------------

def fleet(db_path: Optional[str] = None, now: Optional[int] = None) -> dict:
    """Opted-in instances in full; everyone else only as a count."""
    now = int(now if now is not None else time.time())
    with _conn(db_path) as c:
        rows = [dict(r) for r in c.execute(
            "SELECT instance_id, channel, created_at, revoked, last_seen, version, health,"
            " last_update_result FROM neo_installations ORDER BY created_at")]
    sharing, not_sharing, revoked = [], 0, 0
    for r in rows:
        r["revoked"] = bool(r["revoked"])
        if r["revoked"]:
            revoked += 1
        if r["last_seen"] and now - r["last_seen"] <= SHARING_WINDOW_SECS:
            sharing.append(r)
        else:
            not_sharing += 1
    # Revoke controls need the ids of non-sharing installs too, but nothing
    # about them beyond what the publisher created itself (id, channel, when).
    ids = [{"instance_id": r["instance_id"], "channel": r["channel"],
            "created_at": r["created_at"], "revoked": r["revoked"]} for r in rows]
    return {"sharing": sharing, "not_sharing_count": not_sharing,
            "revoked_count": revoked, "total": len(rows), "installations": ids}


def revoke_installation(instance_id: str, revoked: bool = True,
                        db_path: Optional[str] = None) -> bool:
    with _conn(db_path) as c:
        cur = c.execute("UPDATE neo_installations SET revoked = ? WHERE instance_id = ?",
                        (1 if revoked else 0, instance_id))
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# feed files (written by tools/neo_release.py publish)
# ---------------------------------------------------------------------------

def channel_pointer(channel: str) -> tuple[bytes, Optional[str]]:
    if channel not in proto.CHANNELS:
        raise FeedError(404, "unknown_channel")
    p = feed_dir() / "v1" / "channels" / f"{channel}.json"
    if not p.is_file():
        raise FeedError(404, "no_release", f"nothing published to {channel} yet")
    sig_p = p.with_name(p.name + ".sig")
    sig = sig_p.read_text().strip() if sig_p.is_file() else None
    return p.read_bytes(), sig


BOOTSTRAP_FILES = ("install.sh", "install.sh.sig", "install.sh.sha256",
                   "install-open.sh", "install-open.sh.sig", "install-open.sh.sha256")


def channel_pointer_sig(channel: str) -> bytes:
    """The pointer's .sig sidecar, for the open channel (a static host has no
    header to carry it). 404 when the pointer was published unsigned."""
    if channel not in proto.CHANNELS:
        raise FeedError(404, "unknown_channel")
    p = feed_dir() / "v1" / "channels" / f"{channel}.json.sig"
    if not p.is_file():
        raise FeedError(404, "not_found")
    return p.read_bytes()


def bootstrap_path(name: str) -> Path:
    """The release job's emitted one-line installer (and its .sig / .sha256)."""
    if name not in BOOTSTRAP_FILES:
        raise FeedError(404, "not_found")
    p = feed_dir() / name
    if not p.is_file():
        raise FeedError(404, "not_found")
    return p


def desktop_path(sha256: str) -> Path:
    """One desktop app file, stored under its own checksum."""
    if not re.fullmatch(r"[0-9a-f]{64}", sha256 or ""):
        raise FeedError(404, "not_found")
    base = (feed_dir() / "v1" / "desktop").resolve()
    p = (base / sha256).resolve()
    if p.parent != base or not p.is_file():
        raise FeedError(404, "not_found")
    return p


def artifact_path(name: str) -> Path:
    if not proto.ARTIFACT_RE.match(name or ""):
        raise FeedError(404, "not_found")
    base = (feed_dir() / "artifacts").resolve()
    p = (base / name).resolve()
    if p.parent != base or not p.is_file():
        raise FeedError(404, "not_found")
    return p
