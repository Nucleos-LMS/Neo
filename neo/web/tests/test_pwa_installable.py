"""The web app must be a real install on Android, from the sign-in page too.

Android 15 VM first-install loop: a signed-out visitor to
/app/ is sent to /login. That page had no manifest, so Chrome offered only a
Chrome-badged shortcut named "Sign in - Neo" that opened /login with the URL bar
showing. The manifest's only PNG was 183x198, and Chrome on Android needs square
192 and 512 PNGs before it will mint a real app (WebAPK) at all.
"""
import json
import re
from pathlib import Path
from urllib.parse import urlparse

import struct


def _png_size(path):
    # Read width/height from the PNG IHDR chunk; the venv the
    # promotion gate runs has no Pillow.
    with open(path, "rb") as fh:
        head = fh.read(24)
    assert head[:8] == b"\x89PNG\r\n\x1a\n", f"{path} is not a PNG"
    return struct.unpack(">II", head[16:24])

REPO = Path(__file__).resolve().parents[3]
PUBLIC = REPO / "web" / "public"
MANIFEST = json.loads((PUBLIC / "manifest.webmanifest").read_text())
LOGIN = (REPO / "neo" / "web" / "templates" / "login.html").read_text()


def _public_file(src: str) -> Path:
    path = urlparse(src).path
    assert path.startswith("/app/"), src
    return PUBLIC / path[len("/app/"):]


def test_manifest_has_square_png_icons_chrome_accepts():
    sizes = {}
    for icon in MANIFEST["icons"]:
        if icon.get("type") != "image/png":
            continue
        f = _public_file(icon["src"])
        w, h = _png_size(f)
        assert f"{w}x{h}" == icon["sizes"], (icon, (w, h))
        for purpose in icon.get("purpose", "any").split():
            sizes.setdefault(purpose, set()).add(w if w == h else 0)
    assert {192, 512} <= sizes.get("any", set())
    assert 512 in sizes.get("maskable", set())


def test_login_page_links_the_manifest_and_is_in_scope():
    m = re.search(r'<link rel="manifest" href="([^"]+)"', LOGIN)
    assert m and m.group(1) == "/app/manifest.webmanifest"
    scope = MANIFEST["scope"]
    assert "/login".startswith(scope)
    assert MANIFEST["start_url"].startswith(scope)
    assert MANIFEST["id"] == "/app/"   # existing installs keep their identity
