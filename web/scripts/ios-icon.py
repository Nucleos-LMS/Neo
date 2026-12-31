#!/usr/bin/env python3
"""Derive Neo's native app icons from the APPROVED 1024 master.

Master: ios-assets/AppIcon.appiconset/AppIcon-512@2x.png, 1024x1024 opaque
RGB. It is "icon v2", the approved artwork:
a trace of the designed robot (public/echo-icon.png, 183x198) with
the garbled-pixel artifact next to the teal button repaired and crisp edges,
robot's longest side at 74% of the canvas on the art's own white.

v1 of this script Lanczos-upscaled echo-icon.png ~4x. That copied the
source artifact and came out soft, so it is gone:
do NOT regenerate the master from echo-icon.png, and NEVER from
public/echo-icon.svg (the flat redraw, which is not the approved mark).

What this writes, from the master:
  * the iOS AppIcon is the master itself (Xcode 14+ single-size set; Xcode
    derives every device size from the 1024);
  * --desktop: desktop/build/icon.png (1024 RGBA) and icon.icns, the
    master on a macOS-style rounded white tile (824px on a 1024 canvas, the
    Big Sur grid) with a soft drop shadow, transparent outside.

  * desktop/build/icon.ico (Windows), the robot cropped from the same master
    onto a white rounded tile that fills the canvas, so it stays readable on a
    dark taskbar. Every size is one downscale of the master. The small sizes
    get less padding and nothing else.

    python3 scripts/ios-icon.py --desktop
"""
import argparse
import io
import struct
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

HERE = Path(__file__).resolve().parent.parent
MASTER = HERE / "ios-assets" / "AppIcon.appiconset" / "AppIcon-512@2x.png"
DESKTOP = HERE.parent / "desktop" / "build"
SIZE = 1024
TILE = 824            # macOS app-icon grid: 824px tile on a 1024 canvas
RADIUS = 185


def master(path: Path = MASTER) -> Image.Image:
    im = Image.open(path)
    if im.size != (SIZE, SIZE) or im.mode != "RGB":
        raise ValueError(f"{path}: master must be {SIZE}x{SIZE} opaque RGB, got {im.size} {im.mode}")
    return im


def mac_tile(src: Image.Image) -> Image.Image:
    ss = 4
    mask = Image.new("L", (TILE * ss, TILE * ss), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, TILE * ss - 1, TILE * ss - 1), RADIUS * ss, fill=255)
    mask = mask.resize((TILE, TILE), Image.LANCZOS)
    art = src.resize((TILE, TILE), Image.LANCZOS).convert("RGBA")
    art.putalpha(mask)
    off = (SIZE - TILE) // 2
    shadow = Image.new("L", (SIZE, SIZE), 0)
    shadow.paste(mask.point(lambda a: a * 90 // 255), (off, off + 12))
    shadow = shadow.filter(ImageFilter.GaussianBlur(18))
    canvas = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    canvas.putalpha(shadow)
    canvas.alpha_composite(art, (off, off))
    return canvas


def robot(src: Image.Image) -> Image.Image:
    """The robot alone, cropped out of the master's white."""
    return src.crop(ImageChops.difference(src, Image.new("RGB", src.size, "white")).getbbox())


def win_tile(art: Image.Image, n: int) -> Image.Image:
    """The master's robot, scaled down once, at n x n."""
    ss = 8
    mask = Image.new("L", (n * ss, n * ss), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, n * ss - 1, n * ss - 1), n * ss // 5, fill=255)
    h = round(n * (0.84 if n > 32 else 0.92))
    w = round(h * art.width / art.height)
    tile = Image.new("RGB", (n, n), "white")
    tile.paste(art.resize((w, h), Image.LANCZOS), ((n - w) // 2, (n - h) // 2))
    tile.putalpha(mask.resize((n, n), Image.LANCZOS))
    return tile


def write_win_ico(src: Image.Image, path: Path, sizes=(16, 24, 32, 48, 64, 128, 256)) -> None:
    """Bitmaps up to 128px and PNG at 256px, the mix every Windows reads."""
    art = robot(src)
    entries, blobs, offset = b"", b"", 6 + 16 * len(sizes)
    for n in sizes:
        buf = io.BytesIO()
        win_tile(art, n).save(buf, "ICO", sizes=[(n, n)], bitmap_format="png" if n == 256 else "bmp")
        blob = buf.getvalue()[22:]
        entries += struct.pack("<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(blob), offset)
        blobs += blob
        offset += len(blob)
    path.write_bytes(struct.pack("<HHH", 0, 1, len(sizes)) + entries + blobs)


def write_desktop(src: Image.Image, out: Path = DESKTOP) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    icon = mac_tile(src)
    png, icns, ico = out / "icon.png", out / "icon.icns", out / "icon.ico"
    icon.save(png, optimize=True)
    icon.save(icns)   # Pillow writes the 16..1024 (@1x/@2x) family
    write_win_ico(src, ico)
    return [png, icns, ico]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--desktop", action="store_true", help="rewrite desktop/build icon.png/.icns/.ico")
    a = ap.parse_args()
    m = master()
    print(MASTER)
    if a.desktop:
        for p in write_desktop(m):
            print(p)
