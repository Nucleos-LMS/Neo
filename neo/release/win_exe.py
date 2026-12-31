"""Check that a packaged Neo.exe carries Neo's icon and file details.

    python3 -m neo.release.win_exe Neo.exe --icon icon.ico --version 1.2.3

Exits 1 with the reasons when it does not, i.e. when it still looks like
plain Electron in Explorer. Standard library only: publish_desktop.sh runs it
with the system python3.
"""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

WANT = {"ProductName": "Neo", "CompanyName": "Neo", "FileDescription": "Neo"}


def ico_images(ico: bytes) -> dict[int, bytes]:
    """{width: image bytes}. A .exe stores these same bytes, unchanged."""
    reserved, kind, count = struct.unpack_from("<HHH", ico, 0)
    if (reserved, kind) != (0, 1):
        raise ValueError("not an .ico file")
    out = {}
    for i in range(count):
        w, *_, size, offset = struct.unpack_from("<BBBBHHII", ico, 6 + 16 * i)
        out[w or 256] = ico[offset:offset + size]
    return out


def version_string(exe: bytes, key: str) -> str | None:
    """One StringFileInfo value: its header, the key, padding, the value."""
    raw = key.encode("utf-16le") + b"\0\0"
    at = exe.find(raw)
    while at != -1:
        # String struct: wLength, wValueLength (in characters), wType == 1.
        length, chars, kind = struct.unpack_from("<HHH", exe, at - 6) if at >= 6 else (0, 0, 0)
        head = 6 + len(raw)
        if kind == 1 and head < length <= 2048 and 0 < chars * 2 <= length - head + 2:
            start = at - 6 + (head + 3) // 4 * 4
            return exe[start:start + chars * 2].decode("utf-16le", "replace").split("\0")[0]
        at = exe.find(raw, at + 2)
    return None


def problems(exe: bytes, ico: bytes, version: str) -> list[str]:
    out = []
    for key, want in {**WANT, "FileVersion": version, "ProductVersion": version}.items():
        got = version_string(exe, key)
        if got != want:
            out.append(f"{key} is {got!r}, expected {want!r}")
    missing = [w for w, img in ico_images(ico).items() if img not in exe]
    if missing:
        out.append(f"icon sizes missing: {sorted(missing)}")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("exe", type=Path)
    ap.add_argument("--icon", type=Path, required=True)
    ap.add_argument("--version", required=True)
    a = ap.parse_args(argv)
    try:
        bad = problems(a.exe.read_bytes(), a.icon.read_bytes(), a.version)
    except (OSError, ValueError, struct.error) as e:
        bad = [str(e)]
    for b in bad:
        print(f"win_exe: {b}", file=sys.stderr)
    if not bad:
        print(f"win_exe: {a.exe.name} carries Neo's icon and details ({a.version})")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
