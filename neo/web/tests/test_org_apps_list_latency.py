"""The Apps list rebuild is cheap, and one viewer's rebuild never blocks
another viewer.

Diagnosis (prod journal 01:51:47): GET /api/org/apps took 8.3s and five
Home endpoints finished in the same 40ms window. They were all queued on ONE
global RLock held across a 1-1.5s rebuild that opened 521 SQLite
connections for 104 apps (list_owners x2, list_shares, list_group_shares
and _role_of per row, each its own connection).

Pinned here, each with its mutation:
  * the batched rebuild returns exactly what the per-row rebuild returned,
    for every kind of viewer (put the old loop back and nothing changes;
    break the bulk ordering and the equality fails);
  * a rebuild opens a constant number of connections, not one per app
    (revert to per-row helpers and the count scales with N);
  * a TTL-expired entry is served at once while ONE background thread
    refreshes (drop the stale branch and the call blocks on the slow fill);
  * a write never lets a stale entry be served (drop the gen/version check
    and the archived flag reads the old value);
  * two viewers rebuild concurrently (go back to one global lock and the
    second viewer waits for the first's fill);
  * app_ui.entries_for_all agrees with has_ui per slug.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT), str(_ROOT / "neo" / "domain")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

SUPER = "owner@example.com"
ALEX = "alex@example.com"
GRAY = "gray@example.com"
GUEST = "guest@outside.example"
NOBODY = "nobody@example.com"


def _seed_users(db: str) -> None:
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, email TEXT"
        " NOT NULL UNIQUE, name TEXT, provider TEXT, role TEXT NOT NULL"
        " DEFAULT 'member', is_primary INTEGER NOT NULL DEFAULT 0,"
        " created_at INTEGER NOT NULL, last_seen_at INTEGER)")
    for email, role, prim in ((SUPER, "super_admin", 0), (ALEX, "member", 0),
                              (GRAY, "member", 0), (GUEST, "guest", 0)):
        conn.execute(
            "INSERT OR REPLACE INTO users (id, email, role, is_primary,"
            " created_at) VALUES (?,?,?,?,?)",
            (uuid.uuid4().hex, email, role, prim, int(time.time())))
    conn.commit()
    conn.close()


@pytest.fixture()
def oa(monkeypatch, tmp_path):
    db = str(tmp_path / "state.db")
    monkeypatch.setenv("NEO_STATE_DB", db)
    from neo.domain import org_apps
    org_apps._bump_registry_cache()
    _seed_users(db)
    base = {"identity_mode": "org", "category": "Finance"}
    specs = [
        ("a_private", "api_key", ALEX, "private"),
        ("b_org", "api_key", ALEX, "org"),
        ("c_guests", "api_key", GRAY, "org_guests"),
        ("d_shared", "api_key", GRAY, "private"),
        ("e_coowned", "api_key", GRAY, "private"),
        ("f_group", "api_key", GRAY, "private"),
        ("g_archived", "api_key", ALEX, "org"),
        ("h_plain", "api_key", GRAY, "private"),
    ]
    for slug, kind, owner, vis in specs:
        org_apps.add_app({**base, "slug": slug, "display_name": slug.upper(),
                          "kind": kind, "icon": slug}, created_by=owner)
        if vis != "private":
            org_apps.set_visibility(slug, vis, actor=owner)
    org_apps.share_app("d_shared", ALEX, actor=GRAY)
    org_apps.share_app("d_shared", "zed@example.com", actor=GRAY)
    org_apps.share_app("d_shared", "amy@example.com", actor=GRAY)
    org_apps.add_owner("e_coowned", ALEX, actor=GRAY)
    org_apps.add_owner("e_coowned", "bea@example.com", actor=GRAY)
    from neo.core import org_groups
    g1 = org_groups.create_group("Finance", actor=SUPER)["id"]
    g2 = org_groups.create_group("Ops", actor=SUPER)["id"]
    org_groups.add_member(g1, ALEX, actor=SUPER)
    org_apps.share_app_group("f_group", g2, actor=GRAY)
    org_apps.share_app_group("f_group", g1, actor=GRAY)
    conn = org_apps._conn()
    try:
        conn.execute("UPDATE org_apps SET archived_at = 1 WHERE slug = 'g_archived'")
        # A system-owned record is visible to everyone.
        conn.execute(
            "INSERT INTO org_apps (slug, org, spec_json, enabled, created_by,"
            " created_at, owner_email, visibility) VALUES (?,?,?,?,?,?,?,?)",
            ("i_system", "default", json.dumps({**base, "slug": "i_system",
             "display_name": "Sys", "kind": "api_key"}), 0, "system",
             int(time.time()), "system", "private"))
        # A corrupt row is skipped, by both implementations.
        conn.execute(
            "INSERT INTO org_apps (slug, org, spec_json, enabled, created_by,"
            " created_at) VALUES ('j_corrupt', 'default', '{not json', 1, ?, ?)",
            (ALEX, int(time.time())))
        conn.commit()
    finally:
        conn.close()
    org_apps._bump_registry_cache()
    return org_apps


def _old_list_specs_uncached(oa, org="default", *, viewer=None):
    """The pre-4262 rebuild, verbatim: per-row helpers, a connection each."""
    conn = oa._conn()
    try:
        rows = conn.execute(
            "SELECT slug, spec_json, enabled, created_by, created_at,"
            " owner_email, visibility, archived_at FROM org_apps WHERE org = ?"
            " ORDER BY slug", (org,)).fetchall()
    finally:
        conn.close()
    viewer_gids: set[int] = set()
    if viewer:
        from neo.core import org_groups
        viewer_gids = org_groups.group_ids_of(viewer.strip().lower())
    out = []
    for r in rows:
        try:
            spec = json.loads(r["spec_json"])
        except Exception:  # noqa: BLE001
            continue
        owner = (r["owner_email"] or r["created_by"] or "").strip().lower() or None
        visibility = r["visibility"] or "private"
        shares = oa.list_shares(r["slug"])
        group_shares = oa.list_group_shares(r["slug"])
        if not oa.visible_to(viewer, owner=owner, visibility=visibility,
                             shares=shares,
                             in_shared_group=bool(viewer_gids & set(group_shares)),
                             co_owners=oa.list_owners(r["slug"])):
            continue
        spec["_enabled"] = bool(r["enabled"])
        spec["_owner"] = owner
        spec["_visibility"] = visibility
        spec["_shared_with"] = shares
        spec["_owners"] = oa.list_owners(r["slug"])
        spec["_group_shares"] = group_shares
        spec["_archived"] = bool(r["archived_at"])
        out.append(spec)
    return out


@pytest.mark.parametrize("viewer", [None, SUPER, ALEX, GRAY, GUEST, NOBODY,
                                    "  Alex@Example.com ", ""])
def test_batched_rebuild_is_byte_identical_to_the_per_row_one(oa, viewer):
    old = _old_list_specs_uncached(oa, viewer=viewer)
    new = oa._list_specs_uncached(viewer=viewer)
    assert json.dumps(new, sort_keys=False) == json.dumps(old, sort_keys=False)
    # And through the cache, too.
    assert json.dumps(oa.list_specs(viewer=viewer)) == json.dumps(old)


def test_the_fixture_exercises_every_visibility_path(oa):
    """Guard the equivalence test against a fixture that proves nothing."""
    alex = {r["slug"] for r in oa._list_specs_uncached(viewer=ALEX)}
    assert alex == {"a_private", "b_org", "c_guests", "d_shared",
                    "e_coowned", "f_group", "g_archived", "i_system"}
    guest = {r["slug"] for r in oa._list_specs_uncached(viewer=GUEST)}
    assert guest == {"c_guests", "i_system"}
    assert len(oa._list_specs_uncached(viewer=SUPER)) == 9
    d = next(r for r in oa._list_specs_uncached() if r["slug"] == "d_shared")
    assert d["_shared_with"] == ["alex@example.com", "amy@example.com",
                                 "zed@example.com"]
    f = next(r for r in oa._list_specs_uncached() if r["slug"] == "f_group")
    assert f["_group_shares"] == sorted(f["_group_shares"]) and len(f["_group_shares"]) == 2


def test_a_rebuild_opens_a_constant_number_of_connections(oa, monkeypatch):
    def count_for(n_extra):
        for i in range(n_extra):
            oa.add_app({"slug": f"x{i:03d}", "display_name": "X", "kind": "api_key",
                        "identity_mode": "org", "category": "Finance", "icon": "x"},
                       created_by=GRAY)
        opens = {"n": 0}
        real = oa._conn

        def counted():
            opens["n"] += 1
            return real()
        monkeypatch.setattr(oa, "_conn", counted)
        try:
            oa._list_specs_uncached(viewer=ALEX)
        finally:
            monkeypatch.setattr(oa, "_conn", real)
        return opens["n"]

    small = count_for(0)
    big = count_for(30)
    assert big == small, f"connections scale with apps: {small} -> {big}"
    assert small <= 3


def test_role_is_looked_up_once_per_rebuild(oa, monkeypatch):
    calls = {"n": 0}
    real = oa._role_of

    def counted(e):
        calls["n"] += 1
        return real(e)
    monkeypatch.setattr(oa, "_role_of", counted)
    oa._list_specs_uncached(viewer=NOBODY)
    assert calls["n"] <= 2  # once in the rebuild (+ at most org_groups' own)


def test_an_expired_entry_is_served_while_one_thread_refreshes(oa, monkeypatch):
    first = oa.list_specs(viewer=ALEX)
    key = (str(oa._db_path()), "default", ALEX)
    exp, gen, rows, ver = oa._registry_cache[key]
    oa._registry_cache[key] = (time.monotonic() - 1.0, gen, rows, ver)  # TTL gone

    gate = threading.Event()
    started = threading.Event()
    real = oa._list_specs_uncached
    fills = {"n": 0}

    def slow(*a, **kw):
        fills["n"] += 1
        started.set()
        gate.wait(10)
        return real(*a, **kw)
    monkeypatch.setattr(oa, "_list_specs_uncached", slow)

    t0 = time.monotonic()
    got = [oa.list_specs(viewer=ALEX) for _ in range(5)]
    assert time.monotonic() - t0 < 2.0, "callers waited on the refresh"
    assert all(g == first for g in got)
    assert started.wait(5)
    assert fills["n"] == 1, "more than one background refresh started"
    gate.set()
    for _ in range(100):
        if key not in oa._registry_refreshing:
            break
        time.sleep(0.02)
    assert oa._registry_cache[key][0] > time.monotonic()  # fresh again


def test_a_write_is_never_answered_from_a_stale_entry(oa, monkeypatch):
    assert next(r for r in oa.list_specs() if r["slug"] == "a_private")["_archived"] is False
    key = (str(oa._db_path()), "default", None)
    exp, gen, rows, ver = oa._registry_cache[key]
    oa._registry_cache[key] = (time.monotonic() - 1.0, gen, rows, ver)
    # Another process archives and touches the sentinel.
    conn = oa._conn()
    try:
        conn.execute("UPDATE org_apps SET archived_at = 1 WHERE slug = 'a_private'")
        conn.commit()
    finally:
        conn.close()
    p = oa._registry_version_path()
    p.touch()
    import os
    os.utime(p, ns=(ver + 5_000_000_000, ver + 5_000_000_000))
    assert next(r for r in oa.list_specs() if r["slug"] == "a_private")["_archived"] is True


def test_an_entry_expired_long_ago_is_rebuilt_in_line(oa, monkeypatch):
    oa.list_specs(viewer=GRAY)
    key = (str(oa._db_path()), "default", GRAY)
    exp, gen, rows, ver = oa._registry_cache[key]
    oa._registry_cache[key] = (time.monotonic() - oa._REGISTRY_STALE_MAX_S - 5,
                               gen, [], ver)
    assert oa.list_specs(viewer=GRAY) != []  # not the stale (empty) rows


def test_two_viewers_rebuild_concurrently(oa, monkeypatch):
    real = oa._list_specs_uncached
    inside = threading.Event()
    release = threading.Event()

    def slow(org="default", *, viewer=None, **kw):
        if viewer == ALEX:
            inside.set()
            release.wait(10)
        return real(org, viewer=viewer, **kw)
    monkeypatch.setattr(oa, "_list_specs_uncached", slow)
    t = threading.Thread(target=lambda: oa.list_specs(viewer=ALEX))
    t.start()
    assert inside.wait(5)
    t0 = time.monotonic()
    gray = oa.list_specs(viewer=GRAY)  # must not queue behind ALEX's fill
    waited = time.monotonic() - t0
    release.set()
    t.join(10)
    assert waited < 2.0, f"GRAY waited {waited:.1f}s on ALEX's rebuild"
    assert gray


def test_custom_integrations_does_not_wait_on_a_list_specs_fill(oa, monkeypatch):
    real = oa._list_specs_uncached
    inside = threading.Event()
    release = threading.Event()

    def slow(org="default", *, viewer=None, **kw):
        if viewer == ALEX:
            inside.set()
            release.wait(10)
        return real(org, viewer=viewer, **kw)
    monkeypatch.setattr(oa, "_list_specs_uncached", slow)
    t = threading.Thread(target=lambda: oa.list_specs(viewer=ALEX))
    t.start()
    assert inside.wait(5)
    t0 = time.monotonic()
    oa.custom_integrations(viewer=GRAY)
    waited = time.monotonic() - t0
    release.set()
    t.join(10)
    assert waited < 2.0


def test_entries_for_all_matches_has_ui(oa):
    from neo.domain import app_ui
    conn = app_ui._conn()
    try:
        now = int(time.time())
        for slug, path in (("a_private", "index.html"), ("a_private", "app.js"),
                           ("b_org", "page.html"), ("c_guests", "one.html"),
                           ("c_guests", "two.html"), ("d_shared", "sub/index.htm"),
                           ("e_coowned", "README.md"), ("f_group", "index.htm")):
            conn.execute(
                "INSERT INTO app_ui_files (slug, path, content, content_type,"
                " sha256, bytes, version, updated_by, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (slug, path, b"x", "text/plain", "0", 1, 1, ALEX, now))
        conn.commit()
    finally:
        conn.close()
    entries = app_ui.entries_for_all()
    for slug in ("a_private", "b_org", "c_guests", "d_shared", "e_coowned",
                 "f_group", "g_archived", "zz_missing"):
        assert (slug in entries) == app_ui.has_ui(slug), slug
        assert entries.get(slug) == app_ui.entry_for(slug), slug
    assert entries == {"a_private": "index.html", "b_org": "page.html",
                       "f_group": "index.htm"}
