"""Internal app logos: the app's own icon first, else a generated one.

Regression: Device Lab ships its own icon.svg and the Apps grid showed a
generic glyph; every internal app should show a real logo.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import struct
import sys
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

import pytest
from neo.web import app_icons

GOOD_SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
            b'<defs><linearGradient id="g"><stop offset="0" stop-color="#36c"/></linearGradient></defs>'
            b'<rect width="512" height="512" fill="url(#g)"/>'
            b'<path d="M100 400 L256 100 L412 400 Z" fill="#fff"/></svg>')


def _png(w: int, h: int, pad: int = 400) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
            + struct.pack(">II", w, h) + b"\x08\x06\x00\x00\x00" + b"\x00" * pad)


class _Store:
    def __init__(self):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)

    @contextmanager
    def _conn(self):
        yield self.db
        self.db.commit()


@pytest.fixture
def files(monkeypatch):
    """A fake app_ui: {slug: {path: (bytes, ctype)}}."""
    from neo.domain import app_ui
    store: dict[str, dict[str, tuple[bytes, str]]] = {}

    def list_files(slug):
        return [{"path": p, "content_type": ct, "sha256": hashlib.sha256(b).hexdigest()}
                for p, (b, ct) in sorted(store.get(slug, {}).items())]

    def get_file(slug, path):
        got = store.get(slug, {}).get(path)
        return {"path": path, "content": got[0], "content_type": got[1]} if got else None

    def entry_for(slug):
        return "index.html" if "index.html" in store.get(slug, {}) else None

    monkeypatch.setattr(app_ui, "list_files", list_files)
    monkeypatch.setattr(app_ui, "get_file", get_file)
    monkeypatch.setattr(app_ui, "entry_for", entry_for)
    app_icons._OWN_CACHE.clear()
    app_icons._WARMING.clear()
    return store


# --- sanitizer ----------------------------------------------------------

def test_clean_svg_survives():
    out = app_icons.sanitize_svg(GOOD_SVG)
    assert out and b"<path" in out and b"url(#g)" in out


def test_script_and_handlers_are_dropped():
    bad = (b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)">'
           b'<script>alert(1)</script><rect width="5" height="5" onclick="x()"/>'
           b'<foreignObject><div/></foreignObject></svg>')
    out = app_icons.sanitize_svg(bad)
    assert out is not None
    low = out.lower()
    assert b"script" not in low and b"onload" not in low and b"onclick" not in low
    assert b"foreignobject" not in low and b"<rect" in low


def test_external_refs_are_dropped():
    bad = (b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
           b'<use xlink:href="https://evil.example/x.svg#a"/><use href="#ok"/>'
           b'<rect width="1" height="1" fill="url(https://evil.example/p)"/>'
           b'<rect width="1" height="1" style="background:url(javascript:alert(1))"/></svg>')
    out = app_icons.sanitize_svg(bad)
    assert b"evil.example" not in out and b"javascript" not in out
    assert b'href="#ok"' in out


def test_doctype_and_non_svg_rejected():
    assert app_icons.sanitize_svg(b'<!DOCTYPE svg [<!ENTITY a "x">]><svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>') is None
    assert app_icons.sanitize_svg(b'<!DOCTYPE svg><svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>') is None
    assert app_icons.sanitize_svg(b"<html><body/></html>") is None
    assert app_icons.sanitize_svg(b"not xml") is None


# --- own icon -----------------------------------------------------------

def test_fleet_style_icon_svg_is_found(files):
    files["device_lab"] = {"index.html": (b"<html></html>", "text/html"),
                           "icon.svg": (GOOD_SVG, "image/svg+xml")}
    got = app_icons.own_icon("device_lab")
    assert got and got[1] == "image/svg+xml"


def test_declared_apple_touch_icon_beats_conventional(files):
    html = (b'<html><head><link rel="icon" href="favicon.png">'
            b'<link rel="apple-touch-icon" href="img/brand/icon-180.png"></head></html>')
    files["academy"] = {"index.html": (html, "text/html"),
                        "img/brand/icon-180.png": (_png(180, 180), "image/png"),
                        "icon.svg": (GOOD_SVG, "image/svg+xml")}
    got = app_icons.own_icon("academy")
    assert got and got[1] == "image/png"


def test_tiny_favicon_is_not_a_logo(files):
    files["tiny"] = {"index.html": (b"<html></html>", "text/html"),
                     "favicon.png": (_png(16, 16), "image/png")}
    assert app_icons.own_icon("tiny") is None


def test_new_upload_busts_the_memo(files):
    files["a"] = {"index.html": (b"<html></html>", "text/html")}
    assert app_icons.own_icon("a") is None
    files["a"]["icon.svg"] = (GOOD_SVG, "image/svg+xml")
    assert app_icons.own_icon("a") is not None


# --- generated ----------------------------------------------------------

def _spec(**kw):
    base = {"slug": "qa_runner", "kind": "app", "display_name": "QA Runner",
            "category": "QA", "description": "Runs regression sweeps"}
    base.update(kw)
    return base


def test_generate_stores_and_resolves(files):
    store = _Store()
    calls = []

    def fake(prompt, **kw):
        calls.append((prompt, kw))
        return "Here you go:\n" + GOOD_SVG.decode() + "\nEnjoy"

    assert app_icons.generate(store, _spec(), complete=fake)
    assert "QA Runner" in calls[0][0] and calls[0][1]["purpose"] == "app_logo"
    got = app_icons.resolve(store, _spec())
    assert got and got[2] == "generated"
    ref = app_icons.icon_ref(store, _spec())
    assert ref.startswith("/api/org/apps/qa_runner/icon?v=")


def test_rename_redraws(files):
    store = _Store()
    app_icons.generate(store, _spec(), complete=lambda p, **k: GOOD_SVG.decode())
    assert not app_icons._needs_generation(store, _spec(), 0)
    assert app_icons.generated_icon(store, _spec(display_name="Runner 2")) is None
    assert app_icons._needs_generation(store, _spec(display_name="Runner 2"), 0)


def test_failed_draw_is_negative_cached(files):
    store = _Store()
    assert app_icons.generate(store, _spec(), complete=lambda p, **k: None) is None
    import time
    now = time.time()
    assert not app_icons._needs_generation(store, _spec(), now)
    assert app_icons._needs_generation(store, _spec(), now + app_icons._GEN_RETRY_SECS + 5)


def test_own_icon_beats_generated(files):
    store = _Store()
    app_icons.generate(store, _spec(slug="device_lab"), complete=lambda p, **k: GOOD_SVG.decode())
    files["device_lab"] = {"index.html": (b"<html></html>", "text/html"),
                           "icon.png": (_png(256, 256), "image/png")}
    got = app_icons.resolve(store, _spec(slug="device_lab"))
    assert got[2] == "own" and got[1] == "image/png"


def test_external_kinds_are_left_to_domain_logos(files):
    store = _Store()
    assert app_icons.resolve(store, _spec(kind="browser_session")) is None
    assert app_icons.warm_async(store, [_spec(kind="browser_session")]) == []


def test_warm_skips_apps_with_own_icon_and_debounces(files):
    store = _Store()
    files["device_lab"] = {"icon.svg": (GOOD_SVG, "image/svg+xml")}
    drawn = []
    fake = lambda p, **k: (drawn.append(p), GOOD_SVG.decode())[1]  # noqa: E731
    queued = app_icons.warm_async(store, [_spec(slug="device_lab"), _spec()], complete=fake)
    assert queued == ["qa_runner"]
    assert app_icons.warm_async(store, [_spec()], complete=fake) == []


# ── glass variant ────────────────────

_DRAWN = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><defs>'
          '<linearGradient id="bg"><stop offset="0" stop-color="#2B1BA8" /></linearGradient></defs>'
          '<rect x="0" y="0" width="512" height="512" fill="url(#bg)" />'
          '<rect x="156" y="120" width="200" height="260" fill="#FFFFFF" /></svg>')


def test_glass_makes_only_the_background_see_through():
    out = app_icons.glassify(_DRAWN.encode(), "image/svg+xml").decode()
    bg, mark = out.split("<rect")[1], out.split("<rect")[2]
    assert f'opacity="{app_icons.GLASS_BG_OPACITY}"' in bg
    assert "opacity" not in mark                      # the mark stays solid
    assert app_icons.sanitize_svg(out.encode())       # still a clean SVG


def test_glass_leaves_other_shapes_and_rasters_alone():
    no_bg = _DRAWN.replace('width="512" height="512" fill="url(#bg)"', 'width="80" height="80" fill="url(#bg)"')
    assert app_icons.glassify(no_bg.encode(), "image/svg+xml") == no_bg.encode()
    png = b"\x89PNG\r\n\x1a\nxxxx"
    assert app_icons.glassify(png, "image/png") == png
    already = _DRAWN.replace('fill="url(#bg)" />', 'fill="url(#bg)" opacity="0.5" />', 1)
    assert app_icons.glassify(already.encode(), "image/svg+xml") == already.encode()


def test_glass_works_without_defs():
    plain = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" fill="#123" /><circle cx="1" cy="1" r="1" /></svg>'
    out = app_icons.glassify(plain.encode(), "image/svg+xml").decode()
    assert '<rect width="512" height="512" fill="#123" opacity="0.3" />' in out
