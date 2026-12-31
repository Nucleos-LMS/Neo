#!/usr/bin/env python3
"""Fetch the satellite patches a world-tour APP's data.js asks for.

Usage:
    .venv/bin/python tools/fetch_tour_patches.py --app <slug> --as <owner email>

Reads ``window.TOUR_PATCHES`` from the app's own data.js (each entry has a
``file`` and a lon/lat ``bbox: [w, s, e, n]``), fetches every patch the app
doesn't already hold from the ESRI World Imagery export, resizes it to a
2048x2048 power-of-two square for WebGL mipmapping, and stores it in the app
(or the first overflow app with room). The list of places is the org's data,
so it lives in the app, never in this script.
"""
import argparse
import io
import re
import sys
import time
import urllib.request
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

URL = ("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/"
       "MapServer/export?bbox={w},{s},{e},{n}&bboxSR=4326&imageSR=4326"
       "&size={pw},{ph}&format=jpg&f=image")
_ENTRY = re.compile(r'file:\s*"([^"]+\.jpg)"\s*,\s*bbox:\s*\[\s*([-0-9.]+)\s*,\s*'
                    r'([-0-9.]+)\s*,\s*([-0-9.]+)\s*,\s*([-0-9.]+)\s*\]')


def patches(data_js: str) -> list[tuple[str, float, float, float, float]]:
    """(file, w, s, e, n) for each entry in window.TOUR_PATCHES."""
    i = data_js.find("TOUR_PATCHES")
    if i < 0:
        return []
    return [(m.group(1), *map(float, m.group(2, 3, 4, 5)))
            for m in _ENTRY.finditer(data_js[i:])]


def fetch(w, s, e, n) -> bytes:
    aspect = (n - s) / (e - w)
    pw, ph = 3072, int(3072 * aspect)
    if ph > 4096:
        ph, pw = 4096, int(4096 / aspect)
    url = URL.format(w=w, s=s, e=e, n=n, pw=pw, ph=ph)
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            data = urllib.request.urlopen(req, timeout=120).read()
            if data[:3] != b"\xff\xd8\xff":
                raise ValueError("not jpeg: " + data[:120].decode("utf-8", "replace"))
            im = Image.open(io.BytesIO(data)).convert("RGB").resize((2048, 2048), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=82)
            return buf.getvalue()
        except Exception as ex:  # noqa: BLE001 — retried, then reported
            last = ex
            print("retry", attempt, ex, file=sys.stderr)
            time.sleep(3 + attempt * 4)
    raise RuntimeError(str(last))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--app", required=True)
    ap.add_argument("--as", dest="owner", required=True)
    a = ap.parse_args()
    from neo.domain import app_ui
    from add_tour_photos import put, stores
    row = app_ui.get_file(a.app, "data.js")
    if not row:
        raise SystemExit(f"{a.app} has no data.js")
    have = {r["path"] for s in stores(a.app) for r in app_ui.list_files(s)}
    fails = []
    for path, w, s, e, n in patches(bytes(row["content"]).decode("utf-8")):
        if path in have:
            print("skip", path)
            continue
        try:
            body = fetch(w, s, e, n)
        except RuntimeError:
            fails.append(path)
            continue
        print("ok", path, len(body), "->", put(a.app, path, body, a.owner.strip().lower()))
        time.sleep(1.2)
    print("DONE fails=" + ",".join(fails) if fails else "DONE all ok")


if __name__ == "__main__":
    main()
