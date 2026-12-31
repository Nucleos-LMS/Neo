"""GET /api/org/apps icon URLs: batched, and never refilled inline while fresh-ish.

app_icons.icon_ref's 60 s memo refilled INLINE, so
any Apps list more than a minute after the last one re-resolved every
internal icon: a connection per app for its file manifest, two more for the
generated-logo lookup (one of them a CREATE TABLE IF NOT EXISTS), and a
sha256 of the bytes. 115 connections / ~0.5 s idle, 184 / ~2 s after a
restart. Now the list resolves in one batch (icon_refs_for) and an expired
entry is served stale while ONE background thread refreshes it.
"""
from __future__ import annotations

import hashlib
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import pytest  # noqa: E402

from neo.web import app_icons  # noqa: E402

SVG_A = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
         b'<rect width="512" height="512" fill="#36c"/><circle cx="256" cy="256" r="90" fill="#fff"/></svg>')
SVG_B = SVG_A.replace(b"#36c", b"#c63")
SVG_C = SVG_A.replace(b"#36c", b"#3c6")
SVG_GEN = SVG_A.replace(b"#36c", b"#639")


class _Store:
    """Just what app_icons needs: db_path + _conn() over a real file."""

    def __init__(self, path):
        self.db_path = Path(path)
        self.opened = 0

    @contextmanager
    def _conn(self):
        self.opened += 1
        c = sqlite3.connect(str(self.db_path))
        try:
            yield c
            c.commit()
        finally:
            c.close()


@pytest.fixture
def env(monkeypatch, tmp_path):
    db = tmp_path / "icons.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    from neo.domain import app_ui
    app_icons.forget_ref()
    app_icons._OWN_CACHE.clear()
    app_icons._DIGEST.clear()
    monkeypatch.setattr(app_icons, "ICON_REF_TTL_SECS", 60.0)
    monkeypatch.setattr(app_icons, "ICON_REF_STALE_SECS", 600.0)
    store = _Store(db)

    def put(slug, path, content, ctype="image/svg+xml"):
        c = app_ui._conn()
        try:
            c.execute(
                "INSERT OR REPLACE INTO app_ui_files (slug, path, content, content_type,"
                " sha256, bytes, version, updated_by, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (slug, path, content, ctype, hashlib.sha256(content).hexdigest(),
                 len(content), 1, "tester@example.org", 0))
            c.commit()
        finally:
            c.close()

    def gen(spec, svg, ok=1, name_key=None):
        app_icons._ensure_table(store)
        with store._conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO app_icon_gen (slug, name_key, svg, ok, error, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (spec["slug"], name_key or app_icons._name_key(spec), svg, ok, None, 0))

    specs = [
        {"slug": "own_conv", "kind": "app", "display_name": "Conventional"},
        {"slug": "own_decl", "kind": "app", "display_name": "Declared"},
        {"slug": "own_explicit", "kind": "service", "display_name": "Explicit",
         "icon_file": "/art/mark.svg"},
        {"slug": "files_no_icon", "kind": "app", "display_name": "Files, no icon"},
        {"slug": "gen_only", "kind": "service", "display_name": "Generated"},
        {"slug": "gen_renamed", "kind": "app", "display_name": "Renamed since"},
        {"slug": "gen_failed", "kind": "app", "display_name": "Failed draw"},
        {"slug": "nothing", "kind": "app", "display_name": "Nothing yet"},
        {"slug": "external", "kind": "browser_session", "display_name": "External"},
        {"slug": "", "kind": "app"},
    ]
    put("own_conv", "index.html", b"<html><body>hi</body></html>", "text/html")
    put("own_conv", "icon.svg", SVG_A)
    put("own_decl", "index.html",
        b'<html><head><link rel="apple-touch-icon" href="./img/brand.svg"></head></html>',
        "text/html")
    put("own_decl", "img/brand.svg", SVG_B)
    put("own_decl", "icon.svg", SVG_A)  # the declared one wins
    put("own_explicit", "art/mark.svg", SVG_C)
    put("own_explicit", "logo.svg", SVG_A)
    put("files_no_icon", "index.html", b"<html></html>", "text/html")
    put("external", "icon.svg", SVG_A)  # external kinds never get an icon
    gen(specs[3], SVG_GEN)
    gen(specs[4], SVG_GEN)
    gen(specs[5], SVG_GEN, name_key="stale-name-key")
    gen(specs[6], None, ok=0)
    return store, specs, put


def _old_way(store, specs):
    """The pre-4262 per-row resolution, from a cold own-icon cache."""
    app_icons._OWN_CACHE.clear()
    return {str(s.get("slug") or ""): app_icons._icon_ref_uncached(store, s) for s in specs}


def test_batch_equals_per_row_resolution(env):
    store, specs, _put = env
    want = _old_way(store, specs)
    assert want["own_conv"] and want["own_decl"] and want["own_explicit"]
    assert want["files_no_icon"] and want["gen_only"]
    assert want["gen_renamed"] is None and want["gen_failed"] is None
    assert want["nothing"] is None and want["external"] is None
    assert len({want["own_conv"], want["own_decl"], want["own_explicit"]}) == 3
    # cold own-icon cache, cold memo
    app_icons._OWN_CACHE.clear()
    app_icons.forget_ref()
    assert app_icons.icon_refs_for(store, specs) == want
    # warm own-icon cache, cold memo (the steady state after the TTL)
    app_icons.forget_ref()
    assert app_icons.icon_refs_for(store, specs) == want
    # and the single-row API agrees, from the memo the batch filled
    for s in specs:
        assert app_icons.icon_ref(store, s) == want[str(s.get("slug") or "")]


def test_batch_uses_a_constant_number_of_connections(env, monkeypatch):
    store, specs, put = env
    for i in range(30):
        put(f"bulk{i}", "icon.svg", SVG_A.replace(b"#36c", f"#{i:03d}".encode()))
    many = specs + [{"slug": f"bulk{i}", "kind": "app"} for i in range(30)]
    from neo.domain import app_ui
    real = app_ui._conn
    opened = {"n": 0}

    def counting():
        opened["n"] += 1
        return real()
    monkeypatch.setattr(app_ui, "_conn", counting)
    app_icons._ensure_table(store)
    app_icons._icon_refs_batch(store, many)  # warm the own-icon cache
    app_icons.forget_ref()
    opened["n"] = 0
    store.opened = 0
    refs = app_icons.icon_refs_for(store, many)
    assert sum(1 for v in refs.values() if v) == 35
    # one manifest read + one generated-logo read; the old path opened one
    # per app for files and two per app for the generated lookup.
    assert opened["n"] + store.opened <= 2, (opened["n"], store.opened)
    # cold own-icon cache (first list after a restart): BLOB reads share one
    app_icons._OWN_CACHE.clear()
    app_icons.forget_ref()
    opened["n"] = 0
    store.opened = 0
    assert app_icons.icon_refs_for(store, many) == refs
    assert opened["n"] + store.opened <= 3, (opened["n"], store.opened)


def test_an_expired_entry_is_served_stale_and_refreshed_in_the_background(env, monkeypatch):
    store, specs, put = env
    spec = specs[0]
    first = app_icons.icon_refs_for(store, [spec])["own_conv"]
    # New art lands WITHOUT a forget (another process uploaded it).
    put("own_conv", "icon.svg", SVG_B)
    # Age the entry past the TTL but inside the stale bound.
    with app_icons._REF_LOCK:
        t, ref = app_icons._REF_MEMO["own_conv"]
        app_icons._REF_MEMO["own_conv"] = (t - 120, ref)
    gate = threading.Event()
    real_batch = app_icons._icon_refs_batch
    threads = []

    def slow_batch(st, ss):
        threads.append(threading.current_thread().name)
        gate.wait(5)
        return real_batch(st, ss)
    monkeypatch.setattr(app_icons, "_icon_refs_batch", slow_batch)
    t0 = time.monotonic()
    assert app_icons.icon_refs_for(store, [spec])["own_conv"] == first  # stale, at once
    assert app_icons.icon_ref(store, spec) == first
    assert time.monotonic() - t0 < 1.0
    gate.set()
    for _ in range(200):
        if app_icons._REFILL_STATE["thread"] is None:
            break
        time.sleep(0.01)
    assert threads and all(n == "app-icon-ref-refill" for n in threads)
    newer = app_icons.icon_refs_for(store, [spec])["own_conv"]
    assert newer != first and newer == _old_way(store, [spec])["own_conv"]


def test_past_the_stale_bound_it_resolves_inline(env):
    store, specs, put = env
    spec = specs[0]
    first = app_icons.icon_refs_for(store, [spec])["own_conv"]
    put("own_conv", "icon.svg", SVG_B)
    with app_icons._REF_LOCK:
        t, ref = app_icons._REF_MEMO["own_conv"]
        app_icons._REF_MEMO["own_conv"] = (t - 601, ref)
    assert app_icons.icon_refs_for(store, [spec])["own_conv"] != first


def test_a_forget_during_a_background_refresh_is_not_overwritten(env, monkeypatch):
    store, specs, _put = env
    spec = specs[0]
    app_icons.icon_refs_for(store, [spec])
    with app_icons._REF_LOCK:
        t, ref = app_icons._REF_MEMO["own_conv"]
        app_icons._REF_MEMO["own_conv"] = (t - 120, ref)
    gate = threading.Event()
    real_batch = app_icons._icon_refs_batch

    def slow_batch(st, ss):
        gate.wait(5)
        return {**real_batch(st, ss), "own_conv": "/stale-result"}
    monkeypatch.setattr(app_icons, "_icon_refs_batch", slow_batch)
    app_icons.icon_refs_for(store, [spec])  # queues the refresh
    app_icons.forget_ref("own_conv")         # new art announced mid-refresh
    gate.set()
    for _ in range(200):
        if app_icons._REFILL_STATE["thread"] is None:
            break
        time.sleep(0.01)
    with app_icons._REF_LOCK:
        assert app_icons._REF_MEMO.get("own_conv", (0, None))[1] != "/stale-result"


def test_the_generated_table_is_created_once_per_db(env):
    store, _specs, _put = env
    app_icons._TABLE_READY.clear()
    store.opened = 0
    app_icons._ensure_table(store)
    app_icons._ensure_table(store)
    app_icons.generated_icon(store, {"slug": "gen_only", "kind": "service",
                                     "display_name": "Generated"})
    assert store.opened == 2  # one CREATE, one SELECT; was two per lookup
