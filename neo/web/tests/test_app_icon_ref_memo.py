"""The apps list does not re-resolve every tile's icon on every call.

With the registry itself served from memory, icon_ref was the
rest of /api/org/apps — a files query and a generated-icon lookup per app,
83 sqlite opens and a quarter second across 72 apps, on every list. The
URL carries the content hash, so a memoised entry can only name the
previous art for a short window, and new art forgets it on the way out.
"""
from __future__ import annotations

import pytest

from neo.web import app_icons


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    app_icons.forget_ref()
    monkeypatch.setattr(app_icons, "ICON_REF_TTL_SECS", 60.0)
    yield
    app_icons.forget_ref()


def test_a_tile_url_is_resolved_once_per_window(monkeypatch):
    calls = {"n": 0}

    def fake_resolve(store, spec):
        calls["n"] += 1
        return b"<svg/>", "image/svg+xml", "own"

    monkeypatch.setattr(app_icons, "resolve", fake_resolve)
    spec = {"slug": "opsboard", "kind": "service"}
    a = app_icons.icon_ref(None, spec)
    b = app_icons.icon_ref(None, spec)
    assert a == b and a.startswith("/api/org/apps/opsboard/icon?v=")
    assert calls["n"] == 1
    # A different app is its own entry; "nothing yet" is memoised too.
    monkeypatch.setattr(app_icons, "resolve", lambda store, spec: None)
    assert app_icons.icon_ref(None, {"slug": "blank", "kind": "service"}) is None
    assert app_icons.icon_ref(None, {"slug": "blank", "kind": "service"}) is None
    assert app_icons.icon_ref(None, spec) == a


def test_new_art_forgets_the_memoised_url(monkeypatch):
    art = {"bytes": b"<svg>1</svg>"}
    monkeypatch.setattr(app_icons, "resolve", lambda store, spec: (art["bytes"], "image/svg+xml", "own"))
    spec = {"slug": "opsboard", "kind": "service"}
    first = app_icons.icon_ref(None, spec)
    art["bytes"] = b"<svg>2</svg>"
    assert app_icons.icon_ref(None, spec) == first  # within the window: the old hash
    app_icons.forget_ref("opsboard")
    assert app_icons.icon_ref(None, spec) != first  # new art, new hash


def test_the_window_expires(monkeypatch):
    n = {"v": 0}
    monkeypatch.setattr(app_icons, "resolve", lambda store, spec: (b"x", "image/svg+xml", "own"))
    monkeypatch.setattr(app_icons, "ICON_REF_TTL_SECS", 0.0)
    monkeypatch.setattr(app_icons, "ICON_REF_STALE_SECS", 0.0)
    spec = {"slug": "opsboard", "kind": "service"}
    calls = {"n": 0}
    real = app_icons._icon_ref_uncached

    def counted(store, s):
        calls["n"] += 1
        return real(store, s)

    monkeypatch.setattr(app_icons, "_icon_ref_uncached", counted)
    app_icons.icon_ref(None, spec)
    app_icons.icon_ref(None, spec)
    assert calls["n"] == 2
    del n


def test_a_finished_draw_and_a_new_upload_both_forget_the_url():
    import inspect
    src = inspect.getsource(app_icons.generate)
    assert "forget_ref(" in src
    src = inspect.getsource(app_icons.own_icon)
    assert "forget_ref(slug)" in src
