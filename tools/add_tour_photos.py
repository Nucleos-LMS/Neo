#!/usr/bin/env python3
"""Add photos to a world-tour APP (an org app record, not the repo tree).

Usage:
    .venv/bin/python tools/add_tour_photos.py --app <slug> --as <owner email> \
        <place-key> <photo> [<photo> ...]

The world-tour engine ships in the product (neo/web/static/world-tour/) with
neutral sample data; an org's own tour (places, captions, photos) is an app
whose files live in app_ui. This puts each photo there.

<place-key> is a short slug for the stop (lisbon, cape-town, ...). Each photo
is EXIF-rotated, resized to max 1600px and stored as JPEG q85 at
img/ours/<place-key>/NN.jpg, numbered after whatever the app already has, so
re-runs append instead of clobbering. A file goes into the app itself, or, if
the app is at its size caps, into the first of its overflow apps (org key
``apps_public``) that has room.

It prints the paths to paste into that place's ``ours: [...]`` list in the
app's data.js; it deliberately does NOT edit data.js.
"""
import argparse
import io
import json
import re
import sys
from pathlib import Path

from PIL import Image, ImageOps

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
MAX_EDGE = 1600


def stores(slug: str) -> list[str]:
    """The app, then its overflow apps, from the ``apps_public`` org key."""
    try:
        from neo.core import org_config
        extra = json.loads(org_config.get("apps_public") or "{}").get(slug) or []
    except Exception:  # noqa: BLE001 — no overflow configured
        extra = []
    return [slug] + [s for s in extra if isinstance(s, str) and s != slug]


def put(slug: str, path: str, body: bytes, owner: str) -> str:
    from neo.domain import app_ui
    last = None
    for store in stores(slug):
        try:
            app_ui.put_file(store, path, body, actor=owner)
            return store
        except ValueError as e:     # caps: try the next overflow app
            last = e
    raise SystemExit(f"no room for {path}: {last}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--app", required=True, help="the tour app's slug")
    ap.add_argument("--as", dest="owner", required=True, help="owner email")
    ap.add_argument("place")
    ap.add_argument("photos", nargs="+")
    a = ap.parse_args()
    from neo.domain import app_ui
    key = a.place.strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,40}", key):
        raise SystemExit("place-key must be a short slug: a-z 0-9 _ -")
    prefix = f"img/ours/{key}/"
    have = sorted({r["path"] for s in stores(a.app) for r in app_ui.list_files(s)
                   if r["path"].startswith(prefix)})
    n = len(have)
    for arg in a.photos:
        src = Path(arg)
        im = ImageOps.exif_transpose(Image.open(src))
        im.thumbnail((MAX_EDGE, MAX_EDGE))
        n += 1
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=85, optimize=True)
        path = f"{prefix}{n:02d}.jpg"
        store = put(a.app, path, buf.getvalue(), a.owner.strip().lower())
        have.append(path)
        print(f"{src.name} -> {store}:{path} ({im.width}x{im.height})")
    print("\npaste into that place's entry in the app's data.js:")
    print("    ours: [")
    for p in have:
        print(f'      "{p}",')
    print("    ],")


if __name__ == "__main__":
    main()
