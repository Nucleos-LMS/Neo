"""What a pinned release holds, and what a pinned person therefore gets.

A release keeps the app's record, script and page files as they were when it was
published, with a fingerprint over all of it. A pin keeps the fingerprint too.
``resolve`` is the ONE place that answers "which version does this person get":
every way of running an app asks it, and it either returns exactly the release
that was accepted or raises ``PinBroken``. Without a pin it returns None and the
app runs as it is now.

Who may do what is never taken from a release: those fields are read from the
app as it is today (``LIVE_FIELDS``, and the stricter ``who`` of an action).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

from neo.domain import org_apps

# Read from the app as it is now, never from a release: whose key is used, who
# may read or write which data, and the port Neo gave the service.
LIVE_FIELDS = ("port", "data_acl", "identity_mode", "per_user_only", "token_file", "flag_file")


class PinBroken(ValueError):
    """The pinned version cannot be used, so nothing runs in its place."""

    def __init__(self, slug: str, version: str, why: str):
        self.slug, self.version = slug, version
        super().__init__(
            f"'{slug}' is fixed to version {version} for this person, and {why}. Nothing was run. "
            "In the App Store, update to a newer version, or unpin the app to use it as it is now.")


NO_CONTENT = "that version was published before Neo kept what a version contains"
MOVED = "what is stored for that version is not what was accepted"
OTHER_APP = "an app with the same name has been registered since"


def ensure(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_release_content ("
        " slug TEXT NOT NULL, version TEXT NOT NULL, spec TEXT NOT NULL,"
        " script TEXT, kind TEXT, script_version INTEGER, files TEXT NOT NULL,"
        " stamp TEXT NOT NULL, fingerprint TEXT NOT NULL, created_at INTEGER NOT NULL,"
        " PRIMARY KEY (slug, version))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_release_blobs ("
        " slug TEXT NOT NULL, sha256 TEXT NOT NULL, content BLOB NOT NULL,"
        " PRIMARY KEY (slug, sha256))")
    conn.execute(                     # what the app's one service was last started with
        "CREATE TABLE IF NOT EXISTS app_service_content ("
        " slug TEXT PRIMARY KEY, digest TEXT NOT NULL)")


def _bytes(content: Any) -> bytes:
    return content.encode() if isinstance(content, str) else bytes(content or b"")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(slug: str, body: dict) -> str:
    """Over everything a release decides. ``body``: spec, script, kind,
    script_version, files, stamp."""
    return _sha(json.dumps(
        [slug, list(body["stamp"]), body["spec"], body["script"], body["kind"],
         body["script_version"], body["files"]], sort_keys=True).encode())


def access_of(spec: dict) -> dict:
    """What a record lets the app do, in the terms a person accepts."""
    from neo.domain import app_runner  # noqa: WPS433 - heavy, and only needed here
    return {"permissions": sorted(org_apps.declared_permissions(str(spec.get("slug")), spec)),
            "egress": sorted(app_runner.egress_domains(spec))}


# --- taking the content of an app --------------------------------------------

def snapshot(conn: sqlite3.Connection, slug: str) -> tuple[dict, dict[str, bytes]]:
    """The app as it is now: (body, {sha256: bytes}). The caller holds a
    transaction, so record, script and files belong together."""
    from neo.domain import app_ui  # noqa: WPS433
    row = conn.execute("SELECT spec_json FROM org_apps WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        raise ValueError(f"no app '{slug}'")
    spec = {k: v for k, v in json.loads(row[0]).items() if not k.startswith("_") and k != "port"}
    auto = conn.execute("SELECT source, kind, version FROM app_automations WHERE slug = ?",
                        (slug,)).fetchone()
    files, blobs = {}, {}
    for r in conn.execute("SELECT path, content, content_type FROM app_ui_files"
                          " WHERE slug = ? ORDER BY path", (slug,)):
        if not app_ui._is_stored_form(r["path"]):
            continue
        data = _bytes(r["content"])
        blobs[_sha(data)] = data
        files[r["path"]] = [_sha(data), r["content_type"], len(data)]
    return ({"spec": spec, "script": auto["source"] if auto else None,
             "kind": auto["kind"] if auto else None,
             "script_version": auto["version"] if auto else None, "files": files,
             "stamp": list(org_apps.record_stamp(slug, conn) or ())}, blobs)


def tables() -> sqlite3.Connection:
    """A connection on which every table ``snapshot`` reads exists."""
    from neo.domain import app_automations, app_ui  # noqa: WPS433
    app_automations._conn().close()
    return app_ui._conn()


def read_now(slug: str) -> tuple[dict, dict[str, bytes]]:
    conn = tables()
    try:
        conn.execute("BEGIN")
        return snapshot(conn, slug)
    finally:
        conn.close()


def store(conn: sqlite3.Connection, slug: str, version: str, body: dict,
          blobs: dict[str, bytes]) -> str:
    """Keep ``body`` as the content of a release. The caller commits."""
    fp = fingerprint(slug, body)
    conn.execute(
        "INSERT INTO app_release_content (slug, version, spec, script, kind, script_version,"
        " files, stamp, fingerprint, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (slug, version, json.dumps(body["spec"], sort_keys=True), body["script"], body["kind"],
         body["script_version"], json.dumps(body["files"], sort_keys=True),
         json.dumps(body["stamp"]), fp, int(time.time())))
    conn.executemany("INSERT OR IGNORE INTO app_release_blobs (slug, sha256, content)"
                     " VALUES (?,?,?)", [(slug, s, b) for s, b in blobs.items()])
    return fp


# --- reading it back -----------------------------------------------------------

@dataclass(frozen=True)
class Pin:
    slug: str
    version: str
    spec: dict
    auto: dict | None
    files: dict[str, list] = field(repr=False)
    fingerprint: str

    @property
    def entry(self) -> str | None:
        from neo.domain import app_ui  # noqa: WPS433
        return app_ui._entry_from_paths(sorted(self.files))

    def read(self, path: str, conn: sqlite3.Connection | None = None) -> dict | None:
        """One page file of this version as ``app_ui.get_file`` returns it, or
        None when the version has no such file."""
        from neo.domain import app_ui  # noqa: WPS433
        try:
            stored = app_ui.normalize_path(path)
        except ValueError:
            return None
        if stored not in self.files:
            return None
        sha, ctype, size = self.files[stored]
        own = conn is None
        conn = conn or org_apps._conn()
        try:
            row = conn.execute("SELECT content FROM app_release_blobs WHERE slug = ? AND sha256 = ?",
                               (self.slug, sha)).fetchone()
        finally:
            if own:
                conn.close()
        data = _bytes(row[0]) if row else None
        if data is None or _sha(data) != sha:
            raise PinBroken(self.slug, self.version, MOVED)
        return {"path": stored, "content": data, "content_type": ctype, "sha256": sha,
                "bytes": size, "version": 0, "updated_at": 0}

    def contents(self) -> dict[str, bytes]:
        conn = org_apps._conn()
        try:
            return {p: self.read(p, conn)["content"] for p in sorted(self.files)}
        finally:
            conn.close()


def _body(row: sqlite3.Row) -> dict:
    return {"spec": json.loads(row["spec"]), "script": row["script"], "kind": row["kind"],
            "script_version": row["script_version"], "files": json.loads(row["files"]),
            "stamp": json.loads(row["stamp"])}


def content(slug: str, version: str) -> dict | None:
    """A release's content with its fingerprint recomputed (key
    ``fingerprint``), or None when it has none."""
    conn = org_apps._conn()
    try:
        ensure(conn)
        row = conn.execute("SELECT * FROM app_release_content WHERE slug = ? AND version = ?",
                           (slug, version)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    body = _body(row)
    return {**body, "fingerprint": fingerprint(slug, body), "stored_as": row["fingerprint"]}


def _canon(person: str) -> str:
    from neo.core import connections  # noqa: WPS433
    return (connections.canonical_user(email=person) or person).strip().lower()


def pins_of(conn: sqlite3.Connection, slug: str, person: str | None) -> list[dict]:
    """The person's pins on this app, best first: one under the address asked
    for, then one under another address of the same person."""
    who = (person or "").strip().lower()
    if not who:
        return []
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM app_store_installs WHERE slug = ? ORDER BY updated_at DESC", (slug,))]
    except sqlite3.OperationalError as e:
        if "no such table" in str(e):     # nothing was ever installed here
            return []
        raise
    if not rows:
        return []
    me = _canon(who)
    mine = [r for r in rows if r["installer"] == who or _canon(r["installer"]) == me]
    return sorted(mine, key=lambda r: r["installer"] != who)


def _live_rules(pinned: dict, live: dict) -> dict:
    """The pinned record under today's rules about who may do what."""
    spec = {k: v for k, v in pinned.items() if k not in LIVE_FIELDS}
    spec.update({k: live[k] for k in LIVE_FIELDS if k in live})
    acts, now = spec.get("app_actions"), live.get("app_actions")
    if isinstance(acts, dict) and isinstance(now, dict):
        spec["app_actions"] = {
            n: {**a, "who": "managers"}
            if isinstance(a, dict) and (now.get(n) or {}).get("who") == "managers" else a
            for n, a in acts.items()}
    return spec


def resolve(slug: str, person: str | None) -> Pin | None:
    """The version ``person`` is fixed to, checked, or None without a pin.

    Raises ``PinBroken`` rather than ever falling back to the app as it is."""
    conn = org_apps._conn()
    try:
        mine = pins_of(conn, slug, person)
        if not mine:
            return None
        version, accepted = mine[0]["pinned_version"], mine[0].get("fingerprint")
        ensure(conn)
        conn.commit()
        conn.execute("BEGIN")
        live = conn.execute("SELECT spec_json FROM org_apps WHERE slug = ?", (slug,)).fetchone()
        if live is None:
            return None                   # no app at all: every caller says so
        rel = conn.execute("SELECT 1 FROM app_releases WHERE slug = ? AND version = ?",
                           (slug, version)).fetchone()
        row = conn.execute("SELECT * FROM app_release_content WHERE slug = ? AND version = ?",
                           (slug, version)).fetchone()
        stamp = list(org_apps.record_stamp(slug, conn) or ())
    finally:
        conn.close()
    if rel is None or row is None or not accepted:
        raise PinBroken(slug, version, NO_CONTENT if rel is not None else MOVED)
    try:
        body = _body(row)
        fp = fingerprint(slug, body)
        good = fp == accepted
    except (ValueError, TypeError, KeyError):
        good = False
    if not good:
        raise PinBroken(slug, version, MOVED)
    if body["stamp"] != stamp:
        raise PinBroken(slug, version, OTHER_APP)
    auto = None
    if body["script"] is not None:
        auto = {"slug": slug, "source": body["script"], "kind": body["kind"],
                "version": body["script_version"], "sha256": _sha(body["script"].encode()),
                "updated_by": "", "updated_at": 0, "note": ""}
    try:
        now = json.loads(live[0])
    except ValueError:
        return None                       # get_spec calls this "no record" too
    return Pin(slug, version, _live_rules(body["spec"], now), auto, body["files"], fp)


def effective(slug: str, person: str | None) -> tuple[dict | None, dict | None, Pin | None]:
    """(record, script, pin) that ``person`` gets: the pinned ones, or the
    app's own when there is no pin."""
    from neo.domain import app_automations  # noqa: WPS433
    pin = resolve(slug, person)
    if pin is not None:
        return pin.spec, pin.auto, pin
    return org_apps.get_spec(slug), app_automations.get_automation(slug), None


# --- one service for everyone ----------------------------------------------------

def _served(spec: dict, files: dict[str, str]) -> str:
    """``files``: {path: sha256}. What a service is made of, in one value."""
    drop = org_apps._HARMLESS_FIELDS | set(LIVE_FIELDS)
    return _sha(json.dumps([{k: v for k, v in spec.items()
                             if k not in drop and not k.startswith("_")}, files],
                           sort_keys=True).encode())


def note_service(slug: str, spec: dict | None, contents: dict[str, bytes] | None = None) -> None:
    """The service was started with exactly this. ``spec`` None: not known (a
    change is under way), so nobody with a pin is let through to it."""
    conn = org_apps._conn()
    try:
        ensure(conn)
        if spec is None:
            conn.execute("DELETE FROM app_service_content WHERE slug = ?", (slug,))
        else:
            conn.execute("INSERT OR REPLACE INTO app_service_content (slug, digest) VALUES (?,?)",
                         (slug, _served(spec, {p: _sha(c) for p, c in (contents or {}).items()})))
        conn.commit()
    finally:
        conn.close()


def service_runs(pin: Pin) -> bool:
    """Does the app's single service, which runs its owner's version, run the
    version this person accepted?"""
    conn = org_apps._conn()
    try:
        ensure(conn)
        row = conn.execute("SELECT digest FROM app_service_content WHERE slug = ?",
                           (pin.slug,)).fetchone()
    finally:
        conn.close()
    return row is not None and row[0] == _served(pin.spec, {p: f[0] for p, f in pin.files.items()})
