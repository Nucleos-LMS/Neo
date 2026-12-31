"""The UI an APP brings with it — files on the record, served from its own origin.

An app should be something you can open, choose as your
start page, share, and update. A first-class citizen, not a task attachment
that happens to be HTML.

The closest thing before this was a review deck in one task: real
HTML, real JavaScript, handed out by the attachment route. That worked, and it
was the wrong shape twice over:

* it lived inside ONE task's workspace, so it could not be listed, shared with
  a named person, or chosen as anyone's start page — it was reachable only by
  whoever had the link to that task;
* it was served SAME-ORIGIN with Neo, so an app's JavaScript ran inside the
  origin that holds Neo's session cookie and its entire authenticated API.
  Nothing stopped an app from reading the mailbox of the person who opened it.

This module is the record half of the fix: an app's UI files stored beside its
script — versioned, attributed, owner-gated — so "update the app" is a write
rather than a deploy. The serving half is ``neo/web/routes/app_ui.py``, which
hands these bytes out from the app's OWN hostname against a capability token
instead of Neo's cookie.

App UI is UNTRUSTED CODE by construction: any org member may write one, and
nobody reviews it. So the caps below are not housekeeping, they are the blast
radius. A 24 MB ceiling is a promise that an app cannot fill the state DB, and
a path that cannot escape its own prefix is a promise that one app cannot read
another's files.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import time

from neo.domain import org_apps

# What an app may ship. An allowlist, not a denylist: the serving side sends
# these Content-Types verbatim, so a type nobody vetted must never be storable.
CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".map": "application/json; charset=utf-8",
}

# What a `service` app may ship IN ADDITION, and what the web will never hand
# out. A native addon is a dependency of the app's own process — it exists to
# be exported into the release tree and dlopen'd by the service, not fetched
# by a browser. Both halves are load-bearing: storage admits these only for
# kind="service", and ``servable_over_http`` refuses them for every kind, so
# there is no app shape at all in which one reaches a viewer.
SERVICE_FILE_TYPES: dict[str, str] = {
    ".node": "application/octet-stream",
}

# The union: every extension that may EXIST in the store, servable or not.
# Resolving an already-stored path uses this; admitting new bytes does not.
ALL_FILE_TYPES: dict[str, str] = {**CONTENT_TYPES, **SERVICE_FILE_TYPES}

MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_FILES = 80
MAX_TOTAL_BYTES = 24 * 1024 * 1024
MAX_PATH_LEN = 180
MAX_PATH_SEGMENTS = 6
ENTRY_CANDIDATES = ("index.html", "index.htm")

# The per-viewer key/value store an app gets so it can remember something
# (which card you already reviewed, which filter you left on). Deliberately
# small and dumb: an app that needs a database is an app that needs a script.
MAX_DATA_VALUE_BYTES = 256 * 1024
MAX_DATA_KEYS = 200
DATA_SCOPES = ("user", "shared")

# One path segment. Leading dot is out (no .htaccess, no dotfile tricks) and so
# is a leading underscore, which the serving side reserves for its own routes
# under the token prefix — an app file named ``_echo/data`` must not be able to
# shadow the data API the app itself calls.
_SEG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


# Database files whose app_ui tables this process has already created, keyed
# like org_apps._schema_ready (path, st_dev, st_ino). Previously, every
# _conn() re-ran the three CREATE TABLE IF NOT EXISTS below, and each one queued
# on state.db's write lock: a cold Home boot's 37 /icon requests (each opening
# this several times) serialized at 260-414 ms per open and stalled every other
# handler 2-5 s. The tables only ever get created,
# so once per process per file is enough; a replaced or fresh file (new inode,
# or empty) is bootstrapped again.
_schema_ready: set[tuple[str, int, int]] = set()


def _conn() -> sqlite3.Connection:
    # Stat BEFORE org_apps._conn(): it creates and fills a missing file, and a
    # replacement can land on the old inode, so a key read after it could
    # match a memo from the file that was deleted.
    path = str(org_apps._db_path())
    key = org_apps._schema_key(path)
    conn = org_apps._conn()
    if key is not None and key in _schema_ready:
        return conn
    try:
        _ensure_schema(conn)
    except BaseException:
        conn.close()
        raise
    key = org_apps._schema_key(path)
    if key is not None:
        with org_apps._schema_ready_lock:
            _schema_ready.add(key)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_ui_files ("
        " slug TEXT NOT NULL,"
        " path TEXT NOT NULL,"
        " content BLOB NOT NULL,"
        " content_type TEXT NOT NULL,"
        " sha256 TEXT NOT NULL,"
        " bytes INTEGER NOT NULL,"
        " version INTEGER NOT NULL,"
        " updated_by TEXT NOT NULL,"
        " updated_at INTEGER NOT NULL,"
        " PRIMARY KEY (slug, path))"
    )
    conn.execute(
        # The change log. One row per file per release, so "what did this app
        # look like last Tuesday, and who changed it" is answerable from the
        # data — the same reason app_automation_versions exists.
        "CREATE TABLE IF NOT EXISTS app_ui_versions ("
        " slug TEXT NOT NULL, version INTEGER NOT NULL, path TEXT NOT NULL,"
        " content BLOB, content_type TEXT, sha256 TEXT, bytes INTEGER,"
        " action TEXT NOT NULL, updated_by TEXT NOT NULL, updated_at INTEGER NOT NULL,"
        " PRIMARY KEY (slug, version, path))"
    )
    conn.execute(
        # Scope + owner_email are part of the key, not a filter applied later:
        # a 'user' row belongs to the one person who wrote it, and no query
        # shape can accidentally hand it to somebody else.
        "CREATE TABLE IF NOT EXISTS app_ui_data ("
        " slug TEXT NOT NULL,"
        " scope TEXT NOT NULL,"
        " owner_email TEXT NOT NULL,"
        " key TEXT NOT NULL,"
        " value TEXT NOT NULL,"
        " updated_at INTEGER NOT NULL,"
        " PRIMARY KEY (slug, scope, owner_email, key))"
    )


def types_for_kind(kind: str | None) -> dict[str, str]:
    """Which extensions this record may ADMIT.

    ``kind=None`` means the caller is resolving a path that is already in the
    store (a read, a delete), not admitting new bytes — so it gets the union.
    Those callers do not load the record, and they do not need to: nothing
    can be in the table that ``put_file`` did not admit, and refusing to
    resolve a name we ourselves stored would make a file undeletable.
    """
    if kind is None:
        return ALL_FILE_TYPES
    return ALL_FILE_TYPES if kind == "service" else CONTENT_TYPES


def normalize_path(path: str, *, kind: str | None = None) -> str:
    """The stored form of ``path``, or ValueError with the reason.

    Refuses rather than sanitises. Quietly rewriting ``../../etc/passwd`` into
    something harmless teaches the author nothing and leaves the next reader
    guessing which of the two layers was the boundary.

    Pass the record's ``kind`` on a write; leave it off to resolve a path that
    is already stored (see ``types_for_kind``).
    """
    raw = str(path or "").strip().replace("\\", "/")
    while raw.startswith("/"):
        raw = raw[1:]
    if not raw:
        raise ValueError("a file needs a path")
    if len(raw) > MAX_PATH_LEN:
        raise ValueError(f"path is longer than {MAX_PATH_LEN} characters")
    segs = [s for s in raw.split("/") if s != ""]
    if not segs:
        raise ValueError("a file needs a path")
    if len(segs) > MAX_PATH_SEGMENTS:
        raise ValueError(f"path is more than {MAX_PATH_SEGMENTS} folders deep")
    for seg in segs:
        if seg in (".", ".."):
            raise ValueError("path may not contain . or ..")
        if seg.startswith("_"):
            raise ValueError("a leading underscore is reserved for Neo's own routes")
        if not _SEG_RE.match(seg):
            raise ValueError(f"{seg!r} is not a usable file or folder name")
    out = "/".join(segs)
    ext = "." + out.rsplit(".", 1)[-1].lower() if "." in segs[-1] else ""
    allowed = types_for_kind(kind)
    if ext not in allowed:
        if ext in SERVICE_FILE_TYPES:
            raise ValueError(
                f"{ext} files may only be shipped by a kind='service' app — "
                "they are a dependency of the app's own process and are never "
                "served over HTTP"
            )
        raise ValueError(
            f"{ext or 'that'} files can't be part of an app UI — allowed: "
            + ", ".join(sorted(allowed))
        )
    return out


def content_type_for(path: str) -> str:
    ext = "." + path.rsplit(".", 1)[-1].lower() if "." in path else ""
    return ALL_FILE_TYPES.get(ext, "application/octet-stream")


def servable_over_http(path: str) -> bool:
    """May this stored file be handed to a browser?

    False for anything in ``SERVICE_FILE_TYPES``. The storage gate already
    keeps a native addon off every non-service record; this keeps it off the
    wire even for the record that is allowed to ship one, so "it's in the
    bundle" and "it's reachable from the internet" stay separate questions.
    """
    ext = "." + path.rsplit(".", 1)[-1].lower() if "." in path else ""
    return ext in CONTENT_TYPES


def _next_version(conn: sqlite3.Connection, slug: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(version), 0) AS v FROM app_ui_versions WHERE slug = ?",
        (slug,),
    ).fetchone()
    return int((row["v"] if row else 0) or 0) + 1


def _hold(conn, slug: str, stamp) -> None:
    """Take the write lock and refuse if ``slug`` is not the app it was at
    ``stamp`` (org_apps.record_stamp): it can have been deleted and registered
    by someone else since the caller was let in."""
    conn.execute("BEGIN IMMEDIATE")
    if stamp is None or org_apps.record_stamp(slug, conn) != stamp:
        raise ValueError(f"'{slug}' was deleted meanwhile")


def put_file(slug: str, path: str, content: bytes, *, actor: str) -> dict:
    """Write one UI file. Owner or super admin only — same gate as the script.

    An app's UI is code that runs in a viewer's browser under the app's name,
    so who may change it is the same question as who may change what it does.
    """
    actor = (actor or "").strip().lower()
    stamp = org_apps.record_stamp(slug)     # before the question it answers
    if not org_apps.can_manage(slug, actor):
        raise PermissionError("owner_only")
    org_apps.require_may_steer(slug, actor)
    spec = org_apps.get_spec(slug)
    if spec is None:
        raise ValueError(f"no app {slug!r}")
    if spec.get("kind") not in org_apps.UI_KINDS:
        # A connection is a credential to an external service; a page is a
        # user-generated app. Keeping them on separate records is what lets
        # the gallery, launcher and start-page picker trust `kind` alone.
        raise ValueError(
            f"{slug!r} is a {spec.get('kind')} connection, not an app — "
            "register a kind='app' record for the page instead"
        )
    stored = normalize_path(path, kind=spec.get("kind"))
    body = bytes(content or b"")
    if not body:
        raise ValueError("an empty file is not a file — delete it instead")
    if len(body) > MAX_FILE_BYTES:
        raise ValueError(
            f"{stored} is {len(body) // 1024} KB, over the "
            f"{MAX_FILE_BYTES // 1024 // 1024} MB per-file limit"
        )
    conn = _conn()
    try:
        _hold(conn, slug, stamp)
        rows = conn.execute(
            "SELECT path, bytes FROM app_ui_files WHERE slug = ?", (slug,)
        ).fetchall()
        others = [r for r in rows if r["path"] != stored]
        if len(others) + 1 > MAX_FILES:
            raise ValueError(f"an app UI is capped at {MAX_FILES} files")
        total = sum(int(r["bytes"] or 0) for r in others) + len(body)
        if total > MAX_TOTAL_BYTES:
            raise ValueError(
                f"that would put the app over the {MAX_TOTAL_BYTES // 1024 // 1024} MB total"
            )
        version = _next_version(conn, slug)
        now = int(time.time())
        sha = hashlib.sha256(body).hexdigest()
        ctype = content_type_for(stored)
        conn.execute(
            "INSERT INTO app_ui_files (slug, path, content, content_type, sha256,"
            " bytes, version, updated_by, updated_at) VALUES (?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(slug, path) DO UPDATE SET content=excluded.content,"
            " content_type=excluded.content_type, sha256=excluded.sha256,"
            " bytes=excluded.bytes, version=excluded.version,"
            " updated_by=excluded.updated_by, updated_at=excluded.updated_at",
            (slug, stored, body, ctype, sha, len(body), version, actor, now),
        )
        conn.execute(
            "INSERT OR REPLACE INTO app_ui_versions (slug, version, path, content,"
            " content_type, sha256, bytes, action, updated_by, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (slug, version, stored, body, ctype, sha, len(body), "put", actor, now),
        )
        org_apps.note_turn_change(conn, slug, "files")
        conn.commit()
    finally:
        conn.close()
    return {"slug": slug, "path": stored, "bytes": len(body), "sha256": sha,
            "content_type": ctype, "version": version, "updated_by": actor,
            "updated_at": now}


def delete_file(slug: str, path: str, *, actor: str) -> bool:
    actor = (actor or "").strip().lower()
    if not org_apps.can_manage(slug, actor):
        raise PermissionError("owner_only")
    org_apps.require_may_steer(slug, actor)
    stored = normalize_path(path)
    conn = _conn()
    try:
        n = conn.execute(
            "DELETE FROM app_ui_files WHERE slug = ? AND path = ?", (slug, stored)
        ).rowcount
        if n:
            version = _next_version(conn, slug)
            conn.execute(
                "INSERT OR REPLACE INTO app_ui_versions (slug, version, path,"
                " action, updated_by, updated_at) VALUES (?,?,?,?,?,?)",
                (slug, version, stored, "delete", actor, int(time.time())),
            )
            org_apps.note_turn_change(conn, slug, "files")
        conn.commit()
        return bool(n)
    finally:
        conn.close()


def get_file(slug: str, path: str, *, conn=None) -> dict | None:
    """The bytes, with NO visibility check — the caller owns that decision.

    Kept deliberately dumb so the one place that answers "may this person see
    this app?" is the request handler, re-asked on every single request.
    ``conn``: an open connection from :func:`_conn` to read on (not closed
    here), so a batch of reads pays for one connection.
    """
    try:
        stored = normalize_path(path)
    except ValueError:
        return None
    own = conn is None
    if own:
        conn = _conn()
    try:
        row = conn.execute(
            "SELECT path, content, content_type, sha256, bytes, version, updated_at"
            " FROM app_ui_files WHERE slug = ? AND path = ?", (slug, stored)
        ).fetchone()
    finally:
        if own:
            conn.close()
    return dict(row) if row else None


def manifests_for(slugs=None) -> dict[str, list[tuple[str, str]]]:
    """slug -> [(path, sha256), ...] sorted by path, for every app with UI
    files (or just ``slugs``), in one connection and one metadata-only
    statement. The batched form of ``list_files`` for the Apps list's icon
    resolution, which used to open a connection per app."""
    conn = _conn()
    try:
        out: dict[str, list[tuple[str, str]]] = {}
        if slugs is None:
            cur = conn.execute(
                "SELECT slug, path, sha256 FROM app_ui_files ORDER BY slug, path")
            rows = cur.fetchall()
        else:
            want = list(dict.fromkeys(str(s) for s in slugs if s))
            rows = []
            for i in range(0, len(want), 500):
                chunk = want[i:i + 500]
                rows += conn.execute(
                    "SELECT slug, path, sha256 FROM app_ui_files WHERE slug IN"
                    f" ({','.join('?' * len(chunk))}) ORDER BY slug, path",
                    chunk).fetchall()
        for r in rows:
            out.setdefault(r["slug"], []).append((r["path"], r["sha256"] or ""))
        return out
    finally:
        conn.close()


def _is_stored_form(path: str) -> bool:
    try:
        return normalize_path(path) == path
    except ValueError:
        return False


def list_files(slug: str) -> list[dict]:
    """Metadata only — the bytes are big and the callers want the manifest.

    A row whose path is not in the stored form (only a direct write to the
    database makes one, such as ``/etc/x``) is left out: callers build file
    names from these paths."""
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT path, content_type, sha256, bytes, version, updated_by,"
            " updated_at FROM app_ui_files WHERE slug = ? ORDER BY path", (slug,)
        ) if _is_stored_form(r["path"])]
    finally:
        conn.close()


def list_versions(slug: str, limit: int = 40) -> list[dict]:
    conn = _conn()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT version, path, action, sha256, bytes, updated_by, updated_at"
            " FROM app_ui_versions WHERE slug = ? ORDER BY version DESC, path"
            " LIMIT ?", (slug, int(limit))
        )]
    finally:
        conn.close()


def restore_version(slug: str, version: int, *, actor: str) -> dict:
    """Put the bytes from ``version`` back as a NEW version.

    Forward-only: a restore is another release, so the log still reads as what
    happened rather than being rewritten. An app UI you can roll back is the
    difference between iterating in place and being afraid to touch it.
    """
    actor = (actor or "").strip().lower()
    if not org_apps.can_manage(slug, actor):
        raise PermissionError("owner_only")
    org_apps.require_may_steer(slug, actor)
    conn = _conn()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT path, content, content_type, action FROM app_ui_versions"
            " WHERE slug = ? AND version = ?", (slug, int(version))
        )]
    finally:
        conn.close()
    if not rows:
        raise ValueError(f"app {slug!r} has no version {version}")
    restored = []
    for r in rows:
        if r["action"] == "delete":
            delete_file(slug, r["path"], actor=actor)
        else:
            put_file(slug, r["path"], r["content"], actor=actor)
        restored.append(r["path"])
    return {"slug": slug, "restored": restored, "from_version": int(version)}


def entry_for(slug: str) -> str | None:
    """The file a bare app URL opens. index.html, or the only HTML there is."""
    return _entry_from_paths([r["path"] for r in list_files(slug)])


def entries_for_all() -> dict[str, str]:
    """slug -> entry file for EVERY app that has one, in one connection and
    one metadata-only statement. The Apps list used to call has_ui() per row
    (a connection, three CREATE TABLE IF NOT EXISTS and a query each: 0.3-0.7s
    for 104 apps). Same rule as entry_for, applied per slug."""
    conn = _conn()
    try:
        by_slug: dict[str, list[str]] = {}
        for r in conn.execute(
                "SELECT slug, path FROM app_ui_files ORDER BY slug, path"):
            by_slug.setdefault(r["slug"], []).append(r["path"])
    finally:
        conn.close()
    out: dict[str, str] = {}
    for slug, paths in by_slug.items():
        e = _entry_from_paths(paths)
        if e is not None:
            out[slug] = e
    return out


def _entry_from_paths(paths: list[str]) -> str | None:
    for cand in ENTRY_CANDIDATES:
        if cand in paths:
            return cand
    html = [p for p in paths if p.endswith((".html", ".htm")) and "/" not in p]
    return html[0] if len(html) == 1 else None


def has_ui(slug: str) -> bool:
    return entry_for(slug) is not None


def ui_summary(slug: str) -> dict:
    files = list_files(slug)
    return {"files": len(files), "bytes": sum(int(f["bytes"] or 0) for f in files),
            "entry": entry_for(slug),
            "version": max([int(f["version"] or 0) for f in files], default=0)}


def remove_ui(slug: str) -> None:
    """Drop an app's UI, its history and its data.

    Called when the RECORD goes away. A slug can be re-registered by anyone,
    and inheriting the previous app's pages and stored data is the same class
    of mistake as inheriting its permission grants (see org_apps.remove_app).
    """
    conn = _conn()
    try:
        conn.execute("DELETE FROM app_ui_files WHERE slug = ?", (slug,))
        conn.execute("DELETE FROM app_ui_versions WHERE slug = ?", (slug,))
        conn.execute("DELETE FROM app_ui_data WHERE slug = ?", (slug,))
        conn.commit()
    finally:
        conn.close()


# --- the app's own little store --------------------------------------------
#
# Scope is the whole design. 'user' rows are keyed by the viewer, so what you
# did in an app is yours; 'shared' rows are keyed to the app, so a deck two
# people review together agrees with itself. An app that wants one must say
# which, every call — there is no default that quietly picks the wrong one.


def _data_owner(scope: str, viewer: str) -> str:
    if scope not in DATA_SCOPES:
        raise ValueError(f"scope must be one of {DATA_SCOPES}")
    v = (viewer or "").strip().lower()
    if not v:
        raise ValueError("data needs a viewer")
    return v if scope == "user" else "*"


def _data_key(key: str) -> str:
    k = str(key or "").strip()
    if not k or len(k) > 120 or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$", k):
        raise ValueError(f"{key!r} is not a usable data key")
    return k


# --- who may read / write a SHARED key (record field ``data_acl``) -----------
#
# 'shared' means "anybody who can see the app can read and write it". That is
# right for a deck two people swipe together and wrong for a key an app's own
# server-side job publishes for its MANAGERS: another organisation's security
# findings, the list of who installed the app, an auto-send opt-in only a super
# admin may flip. In shared keys any org viewer could read all three, and any viewer
# could write the opt-in. A record narrows
# that with data, never code:
#
#   "data_acl": [{"prefix": "tenant_", "read": "managers", "write": "managers"},
#                {"key": "installs",   "read": "managers", "write": "managers"}]
#
# The most specific rule wins (an exact key beats any prefix, a longer prefix
# beats a shorter one); a key no rule names keeps today's behaviour. A rule can
# only NARROW: there is no level wider than "viewers", so a record can never
# use this to reach data it couldn't already. 'user' scope is untouched — a
# viewer's own row is theirs. Server-side writers (the app's nightly job, the
# install mirror) call data_put directly and are not routed through this.

DATA_ACL_LEVELS = ("viewers", "managers")
MAX_DATA_ACL_RULES = 32


def validate_data_acl(acl) -> list[str]:
    if not isinstance(acl, list):
        return ["data_acl must be a list of rules"]
    if len(acl) > MAX_DATA_ACL_RULES:
        return [f"data_acl is capped at {MAX_DATA_ACL_RULES} rules"]
    errs: list[str] = []
    seen: set[tuple[str, str]] = set()
    for i, r in enumerate(acl):
        if not isinstance(r, dict):
            errs.append(f"data_acl[{i}] must be an object")
            continue
        extra = set(r) - {"key", "prefix", "read", "write"}
        if extra:
            errs.append(f"data_acl[{i}] unknown fields {sorted(extra)}")
        has_k, has_p = "key" in r, "prefix" in r
        if has_k == has_p:
            errs.append(f"data_acl[{i}] needs exactly one of key / prefix")
            continue
        kind = "key" if has_k else "prefix"
        val = r[kind]
        if not isinstance(val, str) or not val or len(val) > 120 or not re.match(
                r"^[A-Za-z0-9][A-Za-z0-9._:-]*$", val):
            errs.append(f"data_acl[{i}] {kind} {val!r} is not a usable data key")
            continue
        if (kind, val) in seen:
            errs.append(f"data_acl[{i}] repeats {kind} {val!r}")
        seen.add((kind, val))
        if "read" not in r and "write" not in r:
            errs.append(f"data_acl[{i}] must set read and/or write")
        for op in ("read", "write"):
            if op in r and r[op] not in DATA_ACL_LEVELS:
                errs.append(f"data_acl[{i}] {op} must be one of {DATA_ACL_LEVELS}")
    return errs


def data_acl_rule(spec: dict | None, key: str) -> dict | None:
    """The rule that governs ``key``: exact key first, then the longest
    matching prefix, else None (default: any viewer)."""
    acl = (spec or {}).get("data_acl")
    if not isinstance(acl, list):
        return None
    best, best_len = None, -1
    for r in acl:
        if not isinstance(r, dict):
            continue
        if r.get("key") == key:
            return r
        p = r.get("prefix")
        if isinstance(p, str) and p and key.startswith(p) and len(p) > best_len:
            best, best_len = r, len(p)
    return best


def data_allowed(spec: dict | None, key: str, op: str, *, scope: str,
                 is_manager) -> bool:
    """May this viewer ``op`` ('read' | 'write') ``key`` in ``scope``?

    ``is_manager`` is a zero-arg callable so the (DB-backed) manager check
    only runs when a rule actually asks for it. Anything a rule names that is
    not "viewers" is treated as managers-only: an unreadable rule fails
    CLOSED.
    """
    if op not in ("read", "write"):
        raise ValueError("op must be read or write")
    if scope != "shared":
        return True
    rule = data_acl_rule(spec, key)
    if rule is None or op not in rule:
        return True
    if rule.get(op) == "viewers":
        return True
    return bool(is_manager())


def data_get(slug: str, key: str, *, scope: str = "user", viewer: str) -> str | None:
    owner = _data_owner(scope, viewer)
    conn = _conn()
    try:
        row = conn.execute(
            "SELECT value FROM app_ui_data WHERE slug = ? AND scope = ?"
            " AND owner_email = ? AND key = ?",
            (slug, scope, owner, _data_key(key)),
        ).fetchone()
        return row["value"] if row else None
    finally:
        conn.close()


_ANY = object()


def data_put(slug: str, key: str, value: str, *, scope: str = "user",
             viewer: str, stamp=_ANY) -> dict:
    """``stamp``: the app the viewer was let into (see ``_hold``)."""
    owner = _data_owner(scope, viewer)
    k = _data_key(key)
    body = "" if value is None else str(value)
    if len(body.encode("utf-8", "replace")) > MAX_DATA_VALUE_BYTES:
        raise ValueError(f"a value is capped at {MAX_DATA_VALUE_BYTES // 1024} KB")
    conn = _conn()
    try:
        if stamp is not _ANY:
            _hold(conn, slug, stamp)
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM app_ui_data WHERE slug = ? AND scope = ?"
            " AND owner_email = ? AND key != ?", (slug, scope, owner, k)
        ).fetchone()["n"]
        if int(n) + 1 > MAX_DATA_KEYS:
            raise ValueError(f"that scope is capped at {MAX_DATA_KEYS} keys")
        now = int(time.time())
        conn.execute(
            "INSERT OR REPLACE INTO app_ui_data (slug, scope, owner_email, key,"
            " value, updated_at) VALUES (?,?,?,?,?,?)",
            (slug, scope, owner, k, body, now),
        )
        conn.commit()
        return {"key": k, "scope": scope, "bytes": len(body), "updated_at": now}
    finally:
        conn.close()


def data_delete(slug: str, key: str, *, scope: str = "user", viewer: str) -> bool:
    owner = _data_owner(scope, viewer)
    conn = _conn()
    try:
        n = conn.execute(
            "DELETE FROM app_ui_data WHERE slug = ? AND scope = ? AND"
            " owner_email = ? AND key = ?", (slug, scope, owner, _data_key(key))
        ).rowcount
        conn.commit()
        return bool(n)
    finally:
        conn.close()


def data_keys(slug: str, *, scope: str = "user", viewer: str) -> list[str]:
    owner = _data_owner(scope, viewer)
    conn = _conn()
    try:
        return [r["key"] for r in conn.execute(
            "SELECT key FROM app_ui_data WHERE slug = ? AND scope = ? AND"
            " owner_email = ? ORDER BY key", (slug, scope, owner)
        )]
    finally:
        conn.close()
