"""A logo is only served once it has been JUDGED a real mark.

Read.AI and others wore a letter placeholder because the logo pipeline took the
first thing any source returned: icon.horse's generated placeholder (flagged
only by an `X-Icon-Fallback: true` header), 16px favicons, and wide wordmarks
all counted as "found". The gate below is what stops that; every rule here was
mutation-checked by breaking it and watching its test fail.
"""
import base64
import os
import sqlite3
import struct
import sys
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

import pytest
from neo.web import org_logos


def _png(w: int, h: int, pad: int = 400) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
            + struct.pack(">II", w, h) + b"\x08\x06\x00\x00\x00" + b"\x00" * pad)


def _ico(entries) -> bytes:
    """ICO with (w, h) entries; a w/h of 0 means 256."""
    head = b"\x00\x00\x01\x00" + struct.pack("<H", len(entries))
    body_off = 6 + 16 * len(entries)
    dirs, blobs = b"", b""
    for w, h in entries:
        blob = b"\x00" * 300
        dirs += bytes([w, h, 0, 0]) + struct.pack("<HHII", 1, 32, len(blob), body_off + len(blobs))
        blobs += blob
    return head + dirs + blobs


class _Store:
    def __init__(self):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)

    @contextmanager
    def _conn(self):
        yield self.db
        self.db.commit()


# --- image_size ---------------------------------------------------------

def test_image_size_png():
    assert org_logos.image_size(_png(180, 180)) == (180, 180)


def test_image_size_ico_takes_largest_entry():
    assert org_logos.image_size(_ico([(16, 16), (48, 48), (32, 32)])) == (48, 48)
    assert org_logos.image_size(_ico([(16, 16), (0, 0)])) == (256, 256)


def test_image_size_unreadable():
    assert org_logos.image_size(b"not an image at all" * 20) is None


# --- judge --------------------------------------------------------------

def test_judge_accepts_square_mark():
    ok, score, _ = org_logos.judge(_png(256, 256), "image/png")
    assert ok and score == 256


def test_judge_refuses_placeholder_header():
    ok, _, why = org_logos.judge(_png(256, 256), "image/png", {"X-Icon-Fallback": "true"})
    assert not ok and "placeholder" in why


def test_judge_refuses_tiny_favicon():
    ok, _, why = org_logos.judge(_png(16, 16), "image/png")
    assert not ok and "small" in why


def test_judge_refuses_wordmark():
    ok, _, why = org_logos.judge(_png(400, 100), "image/png")
    assert not ok and "wordmark" in why


def test_judge_refuses_svg():
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'><script>x</script></svg>" + b" " * 300
    # The reason matters: an SVG must be refused AS an SVG (it would run
    # script on Neo's origin), not merely fail to parse as a raster.
    assert org_logos.judge(svg, "image/svg+xml")[2] == "svg refused"
    assert org_logos.judge(svg, "")[2] == "svg refused"


def test_judge_refuses_too_few_bytes():
    assert not org_logos.judge(_png(64, 64, pad=0)[:30], "image/png")[0]


# --- search picks the best passing candidate ----------------------------

def test_search_skips_bad_candidates_and_keeps_best(monkeypatch):
    cands = {
        "a": (_png(256, 256), "image/png", {"X-Icon-Fallback": "true"}),   # placeholder
        "b": (_png(16, 16), "image/png", {}),                               # speck
        "c": (_png(64, 64), "image/png", {}),                               # passes
        "d": (_png(96, 96), "image/png", {}),                               # passes, better
    }
    monkeypatch.setattr(org_logos, "_sources", lambda d: [(k, k) for k in "abcd"])
    monkeypatch.setattr(org_logos, "_fetch_full", lambda url, **kw: cands[url])
    uri, src, trail = org_logos.search("read.ai")
    assert src == "d"
    assert uri.startswith("data:image/png;base64,")
    assert [s for s, _ in trail] == ["a", "b", "c", "d"]


def test_search_stops_once_good_enough(monkeypatch):
    seen = []

    def fetch(url, **kw):
        seen.append(url)
        return _png(256, 256), "image/png", {}
    monkeypatch.setattr(org_logos, "_sources", lambda d: [("x", "x"), ("y", "y")])
    monkeypatch.setattr(org_logos, "_fetch_full", fetch)
    assert org_logos.search("x.com")[1] == "x"
    assert seen == ["x"]


def test_search_all_refused_is_a_miss(monkeypatch):
    monkeypatch.setattr(org_logos, "_sources", lambda d: [("b", "b")])
    monkeypatch.setattr(org_logos, "_fetch_full", lambda url, **kw: (_png(16, 16), "image/png", {}))
    uri, src, trail = org_logos.search("x.com")
    assert uri is None and src is None and trail


# --- the cache is re-judged, not trusted ---------------------------------

def test_cached_placeholder_from_old_gate_is_not_served(monkeypatch):
    s = _Store()
    bad = "data:image/png;base64," + base64.b64encode(_png(16, 16)).decode()
    org_logos._ensure_table(s)
    import time
    now = int(time.time())
    s.db.execute("INSERT INTO org_logos (domain, data_uri, source, ok, fetched_at) VALUES (?,?,?,?,?)",
                 ("read.ai", bad, "favicon", 1, now))
    org_logos._JUDGED.clear()
    assert org_logos.resolve(s, "read.ai", fetch=False) is None
    good = (_png(128, 128), "image/png", {})
    monkeypatch.setattr(org_logos, "_sources", lambda d: [("site", "u")])
    monkeypatch.setattr(org_logos, "_fetch_full", lambda url, **kw: good)
    uri = org_logos.resolve(s, "read.ai", fetch=True)
    assert uri and uri != bad
    assert org_logos.resolve(s, "read.ai", fetch=False) == uri


def test_logo_ref_is_versioned():
    # Logos are served immutable for 7 days; a gate change must change the URL.
    assert org_logos.logo_ref("read.ai") == f"/api/logo/read.ai?v={org_logos.LOGO_REV}"


# --- the catalog only advertises verified logos --------------------------

def test_catalog_icon_url_only_for_verified_logo():
    import time
    from neo.web.routes import api
    s = _Store()
    org_logos._ensure_table(s)
    now = int(time.time())
    good = "data:image/png;base64," + base64.b64encode(_png(128, 128)).decode()
    bad = "data:image/png;base64," + base64.b64encode(_png(16, 16)).decode()
    for d, uri in (("good.com", good), ("bad.com", bad)):
        s.db.execute("INSERT INTO org_logos (domain, data_uri, source, ok, fetched_at) VALUES (?,?,?,?,?)",
                     (d, uri, "site", 1, now))
    org_logos._JUDGED.clear()
    pending: list = []
    assert api._verified_logo_ref(s, "good.com", pending) == org_logos.logo_ref("good.com")
    assert api._verified_logo_ref(s, "bad.com", pending) is None
    assert api._verified_logo_ref(s, "unknown.com", pending) is None
    assert api._verified_logo_ref(s, None, pending) is None
    assert pending == ["bad.com", "unknown.com"]
