"""The signed-out landing page shows a REAL robot, not a blank square.

Origin: the live landing at ``/`` pointed every logo
slot (nav, favicon, chat avatars, the icon grid, the footer) at
``/static/icons/echo-192.png``. That file is a 192x192 PNG of ONE colour,
#0E1116, so on the dark-ish nav it rendered as an empty square and Avery saw
"the robot image does not load". Every request returned 200, so no link
checker would have caught it: the file loaded, it just had nothing in it.

What this pins, for every image the landing references under ``/static/``:

* it is served (200) with an image content type,
* a PNG decodes and is NOT a single solid colour (pure-python decode; the
  app venv has no Pillow),
* the logo slots use the designed robot (``web/public/echo-icon.png``),
  byte for byte, never the flat redraws (banned by content hash),
* every committed app/manifest/apple-touch/favicon icon is neither the flat
  redraw nor a blank square.
"""
from __future__ import annotations

import hashlib
import os
import re
import struct
import sys
import zlib
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from starlette.testclient import TestClient  # noqa: E402

DESIGNED_ROBOT = _ROOT / "web" / "public" / "echo-icon.png"
# The flat redraws, by CONTENT. Previously, these were the
# files neo-icon-192/512/maskable-512.png and echo-icon.svg; those names now
# hold the traced designed robot, so a filename ban would forbid the fix and
# miss the flat art under any new name. sha256 of the old bytes instead.
FLAT_REDRAW_SHA256 = {
    "6fc1ae7a37199bc4f931c334d4d83f2cc7cfb9dddc0a28345bfb35dbeca504d4": "flat neo-icon-192.png",
    "0f4b26c3ec5a235c9d5c470874e7381f4723aa199165f207f271ef63bdf9baca": "flat neo-icon-512.png",
    "417fe2023ab58cf7925e13a1c6af6be968251a4afb36f58edf4573ce297fd052": "flat neo-icon-maskable-512.png",
    "76376aa753b1b2514a078105cc0ee082c0542549b0d96d530f64c1695420cf12": "flat echo-icon.svg",
}
# Every committed home of an app icon / favicon / apple-touch / manifest icon.
ICON_FILES = [
    *(_ROOT / "web" / "public" / n for n in (
        "echo-icon.svg", "neo-icon-192.png", "neo-icon-512.png", "neo-icon-maskable-512.png",
        "apple-touch-icon-180.png", "favicon-16.png", "favicon-32.png")),
    *(_ROOT / "neo" / "web" / "static" / "icons" / n for n in (
        "echo-192.png", "echo-512.png", "echo-maskable-512.png",
        "apple-touch-icon-180.png", "favicon-16.png", "favicon-32.png", "neo-robot.png")),
]


def _flat(data: bytes) -> str | None:
    return FLAT_REDRAW_SHA256.get(hashlib.sha256(data).hexdigest())


def _png_distinct_pixels(data: bytes, cap: int = 64) -> int:
    """Count distinct pixels (up to ``cap``) in an 8-bit non-interlaced PNG."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
    pos, idat, ihdr = 8, b"", None
    while pos < len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        chunk = data[pos + 8:pos + 8 + length]
        if ctype == b"IHDR":
            ihdr = struct.unpack(">IIBBBBB", chunk)
        elif ctype == b"IDAT":
            idat += chunk
        elif ctype == b"IEND":
            break
        pos += 12 + length
    w, h, depth, color, _c, _f, interlace = ihdr
    assert depth == 8 and interlace == 0, f"unsupported PNG depth={depth} interlace={interlace}"
    bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    raw = zlib.decompress(idat)
    stride = w * bpp
    prev = bytearray(stride)
    seen: set[bytes] = set()
    i = 0
    for _ in range(h):
        ftype, line = raw[i], bytearray(raw[i + 1:i + 1 + stride])
        i += 1 + stride
        for x in range(stride):
            a = line[x - bpp] if x >= bpp else 0
            b = prev[x]
            c = prev[x - bpp] if x >= bpp else 0
            if ftype == 1:
                line[x] = (line[x] + a) & 0xFF
            elif ftype == 2:
                line[x] = (line[x] + b) & 0xFF
            elif ftype == 3:
                line[x] = (line[x] + ((a + b) >> 1)) & 0xFF
            elif ftype == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[x] = (line[x] + pred) & 0xFF
        for x in range(0, stride, bpp):
            seen.add(bytes(line[x:x + bpp]))
            if len(seen) >= cap:
                return len(seen)
        prev = line
    return len(seen)


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "landing.db"))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-for-landing-logo")
    from neo.core import org_config
    org_config._clear_cache()
    from neo.web.app import create_app
    return TestClient(create_app(), base_url="https://echo.test")


def _landing_static_images(html: str) -> list[str]:
    urls = set(re.findall(r'<img[^>]+src="(/static/[^"]+)"', html))
    urls |= set(re.findall(r'<link[^>]+rel="(?:icon|apple-touch-icon)"[^>]+href="(/static/[^"]+)"', html))
    return sorted(urls)


def _solid_png(w: int = 8, h: int = 8) -> bytes:
    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    raw = b"".join(b"\x00" + b"\x0e\x11\x16\xff" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def test_decoder_flags_a_solid_square():
    # Guard on the guard: a one-colour square (what echo-192.png used to be,
    # #0E1116 throughout) decodes as ONE colour; the designed robot does not.
    assert _png_distinct_pixels(_solid_png()) == 1
    assert _png_distinct_pixels(DESIGNED_ROBOT.read_bytes()) > 16


def test_no_icon_file_is_the_flat_redraw_or_blank():
    # Every app/manifest/apple-touch/favicon icon is the traced
    # designed robot. A file whose bytes are the old flat redraw, or a PNG of
    # one colour, fails here whatever it is called.
    for path in ICON_FILES:
        assert path.is_file(), f"{path.relative_to(_ROOT)} is missing"
        data = path.read_bytes()
        assert not _flat(data), f"{path.relative_to(_ROOT)} is the {_flat(data)}"
        if path.suffix == ".png":
            assert _png_distinct_pixels(data) > 16, f"{path.relative_to(_ROOT)} is blank/solid"


def test_flat_guard_catches_the_old_art(monkeypatch):
    # Mutation check on the guard above: bytes on the list are caught, and a
    # single changed byte is not. The old art itself is not kept in the tree.
    assert all(re.fullmatch(r"[0-9a-f]{64}", k) for k in FLAT_REDRAW_SHA256)
    art = DESIGNED_ROBOT.read_bytes()
    assert _flat(art) is None
    monkeypatch.setitem(
        FLAT_REDRAW_SHA256, hashlib.sha256(art).hexdigest(), "listed art")
    assert _flat(art) == "listed art"
    assert _flat(art + b"\0") is None


def test_manifests_point_at_real_icons():
    import json
    spa = json.loads((_ROOT / "web" / "public" / "manifest.webmanifest").read_text())
    for icon in spa["icons"]:
        f = _ROOT / "web" / "public" / icon["src"].removeprefix("/app/")
        assert f.is_file(), icon["src"]
        assert not _flat(f.read_bytes()), icon["src"]
    legacy = json.loads((_ROOT / "neo" / "web" / "static" / "manifest.json").read_text())
    for icon in legacy["icons"]:
        f = _ROOT / "neo" / "web" / icon["src"].lstrip("/")
        assert f.is_file(), icon["src"]
        assert _png_distinct_pixels(f.read_bytes()) > 16, icon["src"]


def test_every_landing_image_is_real_and_not_blank(client):
    if not (Path(__file__).resolve().parents[3] / "neo" / "web" / "static" / "echo-landing").is_dir():
        pytest.skip("landing assets are not in the source export")
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 200
    urls = _landing_static_images(r.text)
    assert urls, "landing references no /static images; the logo slots are gone"
    for url in urls:
        img = client.get(url)
        assert img.status_code == 200, url
        ctype = img.headers.get("content-type", "")
        assert ctype.startswith("image/"), (url, ctype)
        if ctype == "image/png":
            assert _png_distinct_pixels(img.content) > 16, f"{url} is a blank/solid image"


def test_landing_logo_is_the_designed_robot(client):
    html = client.get("/").text
    nav = re.search(r'<img[^>]+src="(/static/[^"]+)"[^>]+class="nav-logo"', html)
    assert nav, "nav logo missing"
    icon = re.search(r'<link[^>]+rel="icon"[^>]+href="([^"]+)"', html)
    assert icon, "favicon link missing"
    want = DESIGNED_ROBOT.read_bytes()
    for url in (nav.group(1), icon.group(1)):
        assert client.get(url).content == want, f"{url} is not the designed robot"
    for url in _landing_static_images(html):
        assert not _flat(client.get(url).content), f"landing uses a flat redraw: {url}"
