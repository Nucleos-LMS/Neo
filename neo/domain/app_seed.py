"""Shipped app RECORDS: data files that become org_apps rows on every box.

Some connections every deployment offers (such as Slack) used to be
committed ``Integration(...)`` rows in ``neo/core/integrations_registry.py``.
They are now records like any org's own apps, seeded from
``neo/domain/app_records/<slug>.json``::

    {"visibility": "org_guests", "spec": {<an org_apps spec>},
     "catalog": {<optional: its card in the app catalog, see app_catalog>}}

``ensure()`` is the idempotent migration. Per seeded slug:

  * no record, never seeded here  -> create it, owner ``system``
  * no record, seeded before      -> an admin REMOVED it; leave it removed
  * record still exactly what we last seeded -> refresh to the shipped spec
  * record edited since (or owned by a person) -> keep the local edit

The marker lives in ``org_app_seeds`` (same state.db as org_apps), holding
the sha of the spec as last written by the seeder — that is how "edited by
a human" is told apart from "older shipped version".

Connections already granted keep working with no file move: the shipped
spec names the same token_file / flag_file / identity rules the registry
row did, and ``connections`` resolves paths from whichever one answers.

``resolve_missing()`` is the safety net behind
``integrations_registry.get_integration``: a seeded slug the merged list
can't find gets seeded on the spot, and a process that cannot read state.db
at all (an isolated turn user) still resolves the shipped spec — removing a
committed row must never make a connection's token path unresolvable.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("neo.app_seed")

SEED_DIR = Path(__file__).resolve().parent / "app_records"
from neo.domain.org_apps import SYSTEM_OWNER  # noqa: E402,F401

_lock = threading.Lock()
_busy = threading.local()  # re-entry guard: seeding resolves slugs itself
_seeds_cache: dict[str, dict] | None = None
# slug@db -> monotonic time of the last miss-path seed attempt.
_attempted: dict[str, float] = {}
_RETRY_S = 60.0


def seeds() -> dict[str, dict]:
    """slug -> {"visibility", "spec", "catalog"} for every shipped record
    file. ``catalog`` is display text only and never part of the seeded row
    (so editing it does not read as a changed spec)."""
    global _seeds_cache
    if _seeds_cache is None:
        out: dict[str, dict] = {}
        for f in sorted(SEED_DIR.glob("*.json")):
            try:
                entry = json.loads(f.read_text())
                spec = entry["spec"]
                out[spec["slug"]] = {
                    "visibility": entry.get("visibility", "org_guests"),
                    "spec": spec,
                    "catalog": dict(entry.get("catalog") or {}),
                }
            except Exception:  # noqa: BLE001
                log.warning("app_seed: unreadable seed %s", f.name, exc_info=True)
        _seeds_cache = out
    return _seeds_cache


def catalog_values(field: str) -> dict[str, str]:
    """slug -> one ``catalog`` text (``open_url``: the app's own home page,
    ``domain``: whose logo it shows) for the shipped records that have it."""
    return {slug: str(e["catalog"][field]) for slug, e in seeds().items()
            if (e.get("catalog") or {}).get(field)}


def _sha(spec: dict) -> str:
    clean = {k: v for k, v in spec.items() if not k.startswith("_")}
    return hashlib.sha256(
        json.dumps(clean, sort_keys=True).encode()).hexdigest()


def _marker_conn():
    from neo.domain import org_apps  # noqa: WPS433
    conn = org_apps._conn()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS org_app_seeds ("
        " slug TEXT PRIMARY KEY, spec_sha TEXT NOT NULL,"
        " seeded_at INTEGER NOT NULL)")
    return conn


def _marker(slug: str) -> str | None:
    conn = _marker_conn()
    try:
        row = conn.execute("SELECT spec_sha FROM org_app_seeds WHERE slug = ?",
                           (slug,)).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def _set_marker(slug: str, sha: str) -> None:
    conn = _marker_conn()
    try:
        conn.execute(
            "INSERT INTO org_app_seeds (slug, spec_sha, seeded_at) VALUES (?,?,?)"
            " ON CONFLICT(slug) DO UPDATE SET spec_sha = excluded.spec_sha,"
            " seeded_at = excluded.seeded_at",
            (slug, sha, int(time.time())))
        conn.commit()
    finally:
        conn.close()


def is_unedited(slug: str, spec: dict) -> bool:
    """The record is one Neo seeded and nobody has changed since."""
    return _marker(slug) == _sha(spec)


def _create(slug: str, entry: dict) -> str:
    from neo.domain import org_apps  # noqa: WPS433

    org_apps.add_app(dict(entry["spec"]), created_by=SYSTEM_OWNER,
                     visibility=entry["visibility"])
    _set_marker(slug, _sha(org_apps.get_spec(slug) or {}))
    log.info("app_seed: created %s", slug)
    return "created"


def was_removed(slug: str) -> bool:
    """True when ``slug`` ships with Neo and somebody removed it here."""
    from neo.domain import org_apps  # noqa: WPS433
    return (slug in seeds() and org_apps.get_spec(slug) is None
            and _marker(slug) is not None)


def restore(slug: str) -> str:
    """Add a removed shipped app back, exactly as a fresh install gets it:
    same record, owner and visibility. The ONE way a removed app returns, and
    only a person's own action calls it (the seeder never does). An app that
    is there already is left alone: "present"."""
    from neo.domain import org_apps  # noqa: WPS433
    entry = seeds().get(slug)
    if entry is None:
        raise LookupError(slug)
    with _lock:
        _busy.on = True
        try:
            if org_apps.get_spec(slug) is not None:
                return "present"
            return _create(slug, entry)
        finally:
            _busy.on = False


def _ensure_one(slug: str, entry: dict) -> str:
    from neo.domain import org_apps  # noqa: WPS433

    existing = org_apps.get_spec(slug)
    marker = _marker(slug)
    if existing is None:
        if marker is not None:
            return "removed"  # an admin deleted it; a seed never resurrects
        return _create(slug, entry)
    if org_apps._owner_of(slug) != SYSTEM_OWNER:
        return "foreign"
    cur = _sha(existing)
    if marker is not None and marker != cur:
        return "edited"  # a human changed the seeded record; keep it
    org_apps.add_app(dict(entry["spec"]), created_by=SYSTEM_OWNER,
                     visibility=entry["visibility"])
    new = _sha(org_apps.get_spec(slug) or {})
    _set_marker(slug, new)
    if new != cur:
        log.info("app_seed: updated %s", slug)
        return "updated"
    return "unchanged"


def ensure(slug: str | None = None) -> dict[str, str]:
    """Idempotently create/refresh shipped records. Never raises."""
    out: dict[str, str] = {}
    if getattr(_busy, "on", False):
        return out
    with _lock:
        _busy.on = True
        try:
            for s, entry in seeds().items():
                if slug is not None and s != slug:
                    continue
                try:
                    out[s] = _ensure_one(s, entry)
                except Exception as e:  # noqa: BLE001
                    log.warning("app_seed: %s not seeded: %s", s, e)
                    out[s] = f"error: {e}"
        finally:
            _busy.on = False
    return out


_ensured: dict[str, float] = {}  # db path -> when ensure() last ran clean


def ensure_once() -> None:
    """``ensure()`` at most once per database per process (retried after
    _RETRY_S only when it failed). Cheap enough for the registry's hot path:
    after the first call it is one dict lookup."""
    if getattr(_busy, "on", False):
        return
    try:
        from neo.domain import org_apps  # noqa: WPS433
        db = str(org_apps._db_path())
    except Exception:  # noqa: BLE001
        return
    last = _ensured.get(db)
    if last is not None and (last == float("inf")
                             or time.monotonic() - last < _RETRY_S):
        return
    res = ensure()
    ok = all(not str(v).startswith("error") for v in res.values())
    _ensured[db] = float("inf") if ok else time.monotonic()


def resolve_missing(slug: str, viewer: str | None = None) -> Any:
    """The Integration for a SEEDED slug the merged registry did not return,
    or None. See the module docstring."""
    entry = seeds().get(slug)
    if entry is None:
        return None
    from neo.domain import org_apps  # noqa: WPS433
    try:
        now = time.monotonic()
        result = ""
        key = f"{slug}@{org_apps._db_path()}"  # per database, not per process
        if now - _attempted.get(key, -_RETRY_S) >= _RETRY_S:
            _attempted[key] = now
            result = ensure(slug).get(slug, "")
        stamp = org_apps.record_stamp(slug)
        spec = org_apps.get_spec(slug)
        if spec is not None:
            spec = {**spec, "_stamp": stamp}
        else:
            if not result.startswith("error"):
                return None  # removed on purpose
            spec = entry["spec"]  # could not write the record: ship the spec
        if viewer is not None and not org_apps.can_view(slug, viewer):
            return None
    except Exception:  # noqa: BLE001 — state.db unreadable in this process
        spec = entry["spec"]
    try:
        return org_apps.spec_to_integration(spec)
    except Exception:  # noqa: BLE001
        log.warning("app_seed: %s not loadable", slug, exc_info=True)
        return None
