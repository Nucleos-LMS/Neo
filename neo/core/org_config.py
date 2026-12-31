"""Org settings as a typed key-value store — ONE place for every per-org knob.

Neo distribution contract (decision 1): nothing
org-specific lives in code or in env-per-customer. Every per-org need is an
ORG SETTING, stored in the DB and edited in Settings / the first-run wizard.

Why a key-value table and not more columns on ``org_settings``: five
workstreams add settings at once, and every ALTER on the single-row table is a
merge conflict. ``org_kv`` grows by adding a REGISTRY row, nothing else.

API (shared by every workstream; the integrator merges REGISTRY rows):

    get(key, default=<registry default>, *, db=None)
    set(key, value, by=None, *, db=None)     -> the stored (coerced) value
    all(*, db=None, include_admin_only=True) -> {key: value} for every REGISTRY key
    REGISTRY = {key: (type, default, description, admin_only)}

``type`` is ``bool``, ``str``, or a TUPLE of allowed strings (an enum).
``admin_only`` keys are never served by the unauthenticated public endpoint
(``GET /api/org/config/public``, which the login page and the first-run
wizard read).

``db`` may be a path, a ``Store`` (anything with ``db_path`` / ``_base``), or
None — None resolves, in order: ``configure(db_path)`` (the web app calls it
at boot with its own store), ``paths.state_db_path()`` (NEO_STATE_DB, else ``<data>/state.db``).

READS NEVER CREATE A DATABASE and never raise: an absent/unreadable DB (an
isolated turn user, CI) returns the default. Writes create the table.

EXISTING INSTALLS KEEP THEIR BEHAVIOUR. The first time the table is created on
a DB that already has users, ``_migrate_existing_install`` records what that
install did before org_kv existed (self-modification ON, password sign-in OFF,
its primary user / mailbox / domains from env, when set) and
stamps ``_install_kind = "migrated"``. A DB with no users yet is a FRESH
install (``_install_kind = "fresh"``) and gets the registry defaults; the
first-run wizard (/setup) fills the rest. ``legacy_fallback()`` exposes the
difference to callers that still carry a pre-Neo constant: on a fresh
install they must not fall back to it.
"""
from __future__ import annotations

import json
import os
import re
from neo.core.config import env_get, setting
import sqlite3
from neo.core.db_telemetry import connect as _db_connect  # writer-lock telemetry
import threading
import time
from pathlib import Path
from typing import Any

_MISSING = object()

# ---------------------------------------------------------------------------
# REGISTRY — {key: (type, default, description, admin_only)}
# ---------------------------------------------------------------------------
BILLING_POLICIES = ("seat_only", "seat_then_api_key", "api_key_only")

REGISTRY: dict[str, tuple[Any, Any, str, bool]] = {
    # -- identity of the org ------------------------------------------------
    "org_name": (str, "", "Display name of this organization.", False),
    "org_legal_name": (str, "", "Legal entity name for copyright lines (the public "
                       "blog footer); org_name is used when this is empty.", False),
    "org_kind": (("organization", "personal"), "organization",
                 "An organization (many members) or a personal instance.", False),
    "public_base_url": (str, "", "Public origin of this instance, e.g. "
                        "https://neo.example.org (no trailing slash).", False),
    "public_origin_aliases": (str, "", "Comma-separated OTHER origins that also "
                              "serve this instance (e.g. the old https://echo.* host "
                              "during the Echo->Neo rename). App cards may be framed "
                              "from any of them.", False),
    "access_mode": (("tailscale", "domain"), "domain",
                    "How members reach the instance.", True),
    "primary_user_email": (str, "", "The instance's primary user (first super "
                           "admin). Prompts address them by name.", True),
    "assistant_mailbox": (str, "", "The assistant's own mailbox address, if the "
                          "org gave it one (Neo's echo@ equivalent).", True),
    "assistant_mailbox_aliases": (str, "", "Comma-separated OTHER addresses that "
                                  "deliver to the assistant's mailbox (e.g. the old "
                                  "echo@ during the Echo->Neo rename). Mail to any of "
                                  "them counts as mail to the assistant.", True),
    "allowed_email_domains": (str, "", "Comma-separated email domains whose "
                              "members may sign in (multi-user).", True),
    # -- sign-in methods ------------------------------------------------------
    "auth_password_enabled": (bool, True, "Email + password sign-in.", False),
    # None = follow configuration (shown iff the org's OAuth client is set up)
    "auth_google_enabled": (bool, None, "Google sign-in with the org's OWN "
                            "OAuth client.", False),
    "auth_microsoft_enabled": (bool, None, "Microsoft sign-in with the org's "
                               "OWN app registration.", False),
    "personal_signup_enabled": (bool, False, "Anyone may create a free personal "
                                "account with an email or phone code. Personal "
                                "accounts see no org data and run only on their "
                                "own Claude seat or provider key.", True),
    # -- AI billing -----------------------------------------------------------
    "ai_billing_policy": (BILLING_POLICIES, "seat_then_api_key",
                          "seat_only: never bill an API key; seat_then_api_key: "
                          "seat first, org key when no seat; api_key_only.", True),
    # -- distribution / updates ----------------------------------------------
    "share_usage_stats": (bool, False, "Report version/health to the publisher.", True),
    "allow_neo_mods": (bool, False, "Allow self-modification of Neo's own code "
                       "on this instance (super admins only).", True),
    "publisher_enabled": (bool, False, "This instance can cut releases.", True),
    "feed_open_channel": (bool, False, "Serve the open install channel: anyone can "
                          "install the signed releases with install-open.sh, no invite. "
                          "Signatures are still checked.", True),
    "update_mode": (("auto", "manual"), "manual", "Apply updates automatically "
                    "inside the window, or only when an admin taps.", True),
    "update_channel": (("stable", "beta"), "stable", "Release channel.", True),
    "update_window": (str, "02:00-05:00", "Local HH:MM-HH:MM auto-update window.", True),
    # -- first-run --------------------------------------------------------------
    "setup_completed": (bool, False, "The first-run wizard has finished.", False),
}

# Internal bookkeeping keys (not settings; never served, never PATCHable).
_INTERNAL = ("_install_kind", "_owner_handover")

# Every org_keys/*.py module adds its KEYS here (one file per workstream, so
# adding a setting is never a merge conflict on this dict).
def _merge_org_keys() -> None:
    try:
        from neo.core import org_keys as _ok
    except Exception:  # noqa: BLE001 -- a broken package must not break reads
        return
    for _k, _spec in _ok.load_all().items():
        REGISTRY.setdefault(_k, _spec)
    try:
        for _k, _n in _ok.load_max_len().items():
            _MAX_LEN.setdefault(_k, min(int(_n), STR_MAX_CEILING))
    except Exception:  # noqa: BLE001
        pass


# A string setting is capped at STR_MAX chars. An org_keys module may lift that
# for one of its own keys (MAX_LEN), never past STR_MAX_CEILING: a JSON map of
# org data (a redirect table) can legitimately be several KB.
STR_MAX = 2000
STR_MAX_CEILING = 65536
_MAX_LEN: dict[str, int] = {}


_merge_org_keys()

# No per-org value lives in code (decision 1). An install's
# primary user, mailbox, domains and public URL come from env or org_kv; with
# neither they resolve to "" -- never another org's value. The original
# deployment's values are applied from its seed bundle (tools/org_seed.py).

_DDL = (
    "CREATE TABLE IF NOT EXISTS org_kv ("
    "  key TEXT PRIMARY KEY,"
    "  value TEXT,"
    "  updated_at INTEGER,"
    "  updated_by TEXT"
    ")"
)

_lock = threading.Lock()
_configured_db: Path | None = None
_CACHE_TTL = 5.0
_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}


class OrgConfigError(ValueError):
    """A bad key or a value that does not fit the key's type."""


# ---------------------------------------------------------------------------
# DB resolution
# ---------------------------------------------------------------------------
def configure(db: Any) -> None:
    """Pin the default DB for this process (the web app passes its store)."""
    global _configured_db
    _configured_db = _db_path(db) if db is not None else None
    _cache.clear()


def _db_path(db: Any = None) -> Path:
    if db is None:
        if _configured_db is not None:
            return _configured_db
        from neo.core.paths import state_db_path
        return Path(state_db_path())
    if isinstance(db, (str, os.PathLike)):
        return Path(db)
    base = getattr(db, "_base", None) or db
    p = getattr(base, "db_path", None)
    if p:
        return Path(p)
    # A store-shaped object with no db_path (a test double): use the default.
    return _db_path(None)


# ---------------------------------------------------------------------------
# Coercion
# ---------------------------------------------------------------------------
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def coerce(key: str, value: Any) -> Any:
    """Validate + normalise ``value`` for ``key``; raises OrgConfigError."""
    if key not in REGISTRY:
        raise OrgConfigError(f"unknown org setting {key!r}")
    typ, default, _desc, _admin = REGISTRY[key]
    if value is None:
        if default is None:
            return None  # tri-state key: back to "follow configuration"
        raise OrgConfigError(f"{key} may not be null")
    if typ is bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
            return value.strip().lower() in _TRUE
        raise OrgConfigError(f"{key} must be a boolean")
    if isinstance(typ, tuple):
        if not isinstance(value, str) or value.strip().lower() not in typ:
            raise OrgConfigError(f"{key} must be one of {', '.join(typ)}")
        return value.strip().lower()
    if typ is str:
        if not isinstance(value, str):
            raise OrgConfigError(f"{key} must be a string")
        v = value.strip()
        if len(v) > _MAX_LEN.get(key, STR_MAX):
            raise OrgConfigError(f"{key} is too long")
        if key == "update_window" and v:
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d", v):
                raise OrgConfigError("update_window must look like 02:00-05:00")
        if key in ("primary_user_email", "assistant_mailbox") and v:
            v = v.lower()
            if "@" not in v or " " in v:
                raise OrgConfigError(f"{key} must be an email address")
        if key == "public_base_url" and v:
            if not (v.startswith("https://") or v.startswith("http://")):
                raise OrgConfigError("public_base_url must start with https://")
            v = v.rstrip("/")
        if key == "public_origin_aliases" and v:
            parts = [x.strip().rstrip("/") for x in v.split(",") if x.strip()]
            for x in parts:
                if not re.fullmatch(r"https?://[a-z0-9.-]+(:\d+)?", x.lower()):
                    raise OrgConfigError(
                        "public_origin_aliases must be comma-separated origins "
                        "like https://echo.example.org")
            v = ",".join(x.lower() for x in parts)
        if key == "allowed_email_domains":
            v = ",".join(d.strip().lower().lstrip("@")
                         for d in v.split(",") if d.strip())
        return v
    raise OrgConfigError(f"{key}: unsupported type")  # pragma: no cover


# Back-compat name: the feed/updates routes validate with ``_coerce``.
_coerce = coerce


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
def _connect(path: Path, *, write: bool) -> sqlite3.Connection | None:
    if not write:
        if not path.exists():
            return None
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            conn.execute("PRAGMA busy_timeout=5000")
            return conn
        except sqlite3.Error:
            return None
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = _db_connect(path, timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _users_exist(c: sqlite3.Connection) -> bool:
    try:
        return c.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return False


def _put(c, key: str, value: Any, by: str | None) -> None:
    c.execute(
        "INSERT INTO org_kv (key, value, updated_at, updated_by) VALUES (?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
        (key, json.dumps(value), int(time.time()), by),
    )


def _migrate_existing_install(c) -> dict[str, Any]:
    """What an install did BEFORE org_kv existed, written down once.

    Identity values are taken from the install's env only; one the env does
    not carry is left unset (the seed bundle or Settings fills it)."""
    env = os.environ
    out: dict[str, Any] = {
        # Self-modification has always been allowed for super admins there.
        "allow_neo_mods": True,
        # There was no password sign-in; Google/Microsoft stay "follow config".
        "auth_password_enabled": False,
        "ai_billing_policy": "seat_then_api_key",
        "setup_completed": True,
    }
    primary = (env_get("NEO_PRIMARY_USER", None, env) or "").strip().lower()
    mailbox = (env_get("NEO_EMAIL_ADDRESSES", None, env) or "").split(",")[0].strip().lower()
    domains = (env.get("VULCAN_ALLOWED_DOMAINS") or "").strip()
    base = (env.get("VULCAN_PUBLIC_URL") or "").strip().rstrip("/")
    if primary:
        out["primary_user_email"] = primary
    if mailbox:
        out["assistant_mailbox"] = mailbox
    if domains:
        out["allowed_email_domains"] = domains
    if base:
        out["public_base_url"] = base
    return out


def ensure_table(db: Any = None) -> Path:
    """Create org_kv (and run the one-time install classification). Idempotent."""
    path = _db_path(db)
    with _lock:
        conn = _connect(path, write=True)
        try:
            with conn:
                conn.execute(_DDL)
                row = conn.execute(
                    "SELECT value FROM org_kv WHERE key='_install_kind'").fetchone()
                if row is None:
                    if _users_exist(conn):
                        for k, v in _migrate_existing_install(conn).items():
                            _put(conn, k, coerce(k, v), "migration")
                        _put(conn, "_install_kind", "migrated", "migration")
                    else:
                        _put(conn, "_install_kind", "fresh", "migration")
        finally:
            conn.close()
    _cache.pop(str(path), None)
    return path


def _load(path: Path) -> dict[str, Any] | None:
    """Raw stored values, or None when there is no readable org_kv."""
    key = str(path)
    hit = _cache.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]
    data: dict[str, Any] | None = None
    conn = _connect(path, write=False)
    if conn is not None:
        try:
            rows = conn.execute("SELECT key, value FROM org_kv").fetchall()
            data = {}
            for k, v in rows:
                try:
                    data[k] = json.loads(v) if v is not None else None
                except ValueError:
                    continue
        except sqlite3.Error:
            data = None
        finally:
            conn.close()
    _cache[key] = (now, data)
    return data


def _stored(db: Any = None) -> dict[str, Any] | None:
    path = _db_path(db)
    data = _load(path)
    # Explicit = the web app pinned a DB, or the caller named one that is not
    # the implicit default (a test double without db_path resolves to the
    # default and must NOT get write powers through it).
    explicit = _configured_db is not None or (db is not None and path != _db_path(None))
    if (data is None or "_install_kind" not in data) and explicit:
        # First touch of an EXPLICITLY named, writable DB: create + classify,
        # then re-read. The implicit default path is never written by a read
        # (a test or a stray tool must not migrate a live database); the web
        # app classifies it at boot via configure() + ensure_table().
        if path.exists() and os.access(path, os.W_OK):
            try:
                ensure_table(path)
                data = _load(path)
            except sqlite3.Error:
                pass
    return data


def readable(db: Any = None) -> bool:
    """Can the stored settings be read? ``get`` answers the default either way."""
    try:
        return _stored(db) is not None
    except Exception:  # noqa: BLE001
        return False


def get(key: str, default: Any = _MISSING, *, db: Any = None) -> Any:
    """The value for ``key``; the registry default (or ``default``) when unset
    or unreadable. Never raises for a registered key."""
    if key not in REGISTRY and key not in _INTERNAL:
        raise OrgConfigError(f"unknown org setting {key!r}")
    fallback = (REGISTRY[key][1] if key in REGISTRY else None) if default is _MISSING else default
    try:
        data = _stored(db)
    except Exception:  # noqa: BLE001 — a settings read must never break a caller
        return fallback
    if not data or key not in data:
        return fallback
    return data[key]


def is_set(key: str, *, db: Any = None) -> bool:
    try:
        data = _stored(db)
    except Exception:  # noqa: BLE001
        return False
    return bool(data) and key in data


def set(key: str, value: Any, by: str | None = None, *, db: Any = None) -> Any:  # noqa: A001
    """Validate and store ``value``; returns the coerced value."""
    v = coerce(key, value)
    path = ensure_table(db)
    with _lock:
        conn = _connect(path, write=True)
        try:
            with conn:
                _put(conn, key, v, (by or "").strip().lower() or None)
        finally:
            conn.close()
    _cache.pop(str(path), None)
    return v


def set_many(values: dict, by: str | None = None, *, db: Any = None) -> dict:
    """Validate EVERY value first, then write them in one transaction."""
    coerced = {k: coerce(k, v) for k, v in (values or {}).items()}
    path = ensure_table(db)
    with _lock:
        conn = _connect(path, write=True)
        try:
            with conn:
                for k, v in coerced.items():
                    _put(conn, k, v, (by or "").strip().lower() or None)
        finally:
            conn.close()
    _cache.pop(str(path), None)
    return coerced


def all(*, db: Any = None, include_admin_only: bool = True) -> dict[str, Any]:  # noqa: A001
    """Every REGISTRY key with its effective value."""
    try:
        data = _stored(db) or {}
    except Exception:  # noqa: BLE001
        data = {}
    out = {}
    for k, (_t, default, _d, admin_only) in REGISTRY.items():
        if admin_only and not include_admin_only:
            continue
        out[k] = data.get(k, default)
    return out


def describe() -> list[dict]:
    """The registry as JSON-able rows (for the Settings UI)."""
    rows = []
    for k, (typ, default, desc, admin_only) in REGISTRY.items():
        rows.append({
            "key": k,
            "type": ("enum" if isinstance(typ, tuple) else typ.__name__),
            "choices": list(typ) if isinstance(typ, tuple) else None,
            "default": default,
            "description": desc,
            "admin_only": admin_only,
        })
    return rows


def install_kind(*, db: Any = None) -> str | None:
    """'fresh' | 'migrated' | None (no readable org_kv)."""
    try:
        data = _stored(db)
    except Exception:  # noqa: BLE001
        return None
    return (data or {}).get("_install_kind")


def legacy_fallback(*, db: Any = None) -> bool:
    """May a caller fall back to a pre-Neo hardcoded constant?

    True on a migrated install AND when org_kv cannot be read at all (an
    isolated turn user, a box whose DB this process can't see) — the latter
    keeps an install's pre-Neo behaviour. False ONLY on a known fresh
    install. No caller may use it to reach a per-org constant: there are none
    in code any more."""
    return install_kind(db=db) != "fresh"


def _clear_cache() -> None:
    _cache.clear()


# ---------------------------------------------------------------------------
# Convenience resolvers for the de-hardcoded identity values
# ---------------------------------------------------------------------------
def primary_user_email(*, db: Any = None) -> str:
    """env NEO_PRIMARY_USER / ECHO_PRIMARY_USER → org_kv → ''."""
    env = (os.environ.get("NEO_PRIMARY_USER") or setting("PRIMARY_USER")
           or "").strip().lower()
    if env:
        return env
    return (get("primary_user_email", db=db) or "").strip().lower()


def primary_user_is_pinned() -> bool:
    """Set in the server's environment, which wins over anything saved here."""
    return bool((os.environ.get("NEO_PRIMARY_USER") or setting("PRIMARY_USER") or "").strip())


def assistant_mailbox(*, db: Any = None) -> str:
    """env NEO_EMAIL_ADDRESSES / ECHO_EMAIL_ADDRESSES [0] → org_kv → ''."""
    env = (os.environ.get("NEO_EMAIL_ADDRESSES") or setting("EMAIL_ADDRESSES")
           or "").split(",")[0].strip().lower()
    if env:
        return env
    return (get("assistant_mailbox", db=db) or "").strip().lower()


def allowed_email_domains(*, db: Any = None) -> set[str]:
    raw = os.environ.get("VULCAN_ALLOWED_DOMAINS")
    if raw is None or not raw.strip():
        raw = get("allowed_email_domains", db=db) or ""
    return {d.strip().lower().lstrip("@") for d in raw.split(",") if d.strip()}


def public_base_url(*, db: Any = None) -> str:
    env = (os.environ.get("VULCAN_PUBLIC_URL") or "").strip().rstrip("/")
    if env:
        return env
    return (get("public_base_url", db=db) or "").strip().rstrip("/")


def public_origins(*, db: Any = None) -> list[str]:
    """Every origin that serves this instance: public_base_url() first, then
    the aliases (VULCAN_PUBLIC_URL_ALIASES, else the ``public_origin_aliases``
    setting). A rename leaves members on BOTH hosts for a while, and anything
    that pins one origin (an app card's frame-ancestors) blanks on the other.
    Empty when no base is configured."""
    base = public_base_url(db=db)
    if not base:
        return []
    raw = (os.environ.get("VULCAN_PUBLIC_URL_ALIASES") or "").strip()
    if not raw:
        raw = (get("public_origin_aliases", db=db) or "").strip()
    out = [base]
    for x in raw.split(","):
        x = x.strip().rstrip("/").lower()
        if re.fullmatch(r"https?://[a-z0-9.-]+(:\d+)?", x) and x not in out:
            out.append(x)
    return out


def internal_email_domains(*, db: Any = None) -> set[str]:
    """The org's own mail domains (who counts as staff / an allowed email
    requester): allowed_email_domains() plus ``domain_internal_extra``.
    Empty with nothing configured -- never another org's domains."""
    import builtins
    out = builtins.set(allowed_email_domains(db=db))
    extra = get("domain_internal_extra", db=db) or ""
    out |= {d.strip().lower().lstrip("@") for d in extra.split(",") if d.strip()}
    return out


def public_url(path: str = "", *, db: Any = None) -> str:
    """public_base_url() + path. With no base configured this is the bare
    path (relative): a broken absolute link is better than another org's host."""
    base = public_base_url(db=db)
    if path and not path.startswith("/"):
        path = "/" + path
    return f"{base}{path}"


def neo_mods_allowed(*, db: Any = None) -> bool:
    """allow_neo_mods, with the install's history honoured: an install whose
    org_kv cannot be read at all (unknown) keeps the pre-Neo behaviour
    (allowed), exactly like legacy_fallback(). A FRESH install defaults OFF."""
    if install_kind(db=db) is None:
        return True
    return bool(get("allow_neo_mods", db=db))


def caller_id_required(*, db: Any = None) -> bool:
    """Must the phone company vouch for a caller's number? The environment
    can only make this stricter than what a super admin chose, or say no on
    an install where nobody has chosen."""
    env = (os.environ.get("VOICE_STIR_REQUIRED") or "").strip().lower()
    if env in ("true", "1", "yes", "on"):
        return True
    v = get("caller_id_required", db=db)
    if v is not None:
        return bool(v)
    if env in ("false", "0", "no", "off"):
        return False
    return install_kind(db=db) != "migrated"


def update_record_days(*, db: Any = None) -> int:
    """Days until a signed update record expires; 0 = never."""
    env = (os.environ.get("NEO_POINTER_TTL_DAYS") or "").strip()
    if env:
        return int(env)
    v = get("update_record_days", db=db)
    if v is not None:
        return int(v)
    return 0 if legacy_fallback(db=db) else 90


def safe_defaults(*, db: Any = None) -> dict[str, Any]:
    """The answers in force now, for the Settings card."""
    try:
        days = str(update_record_days(db=db))
    except ValueError:  # NEO_POINTER_TTL_DAYS is not a number: publishing refuses it
        days = ""
    return {"caller_id_required": caller_id_required(db=db),
            "update_record_days": days}


def env_or(key: str, *env_names: str, db: Any = None) -> str:
    """First non-empty env var in ``env_names``, else org_kv ``key``, else "".

    The one lookup for per-org values that also have a historical env var
    (phone numbers, Slack ids): never raises, never returns another org's
    value."""
    for n in env_names:
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    try:
        return str(get(key, db=db) or "").strip()
    except Exception:  # noqa: BLE001
        return ""
