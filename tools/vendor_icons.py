#!/usr/bin/env python3
"""Vendor integration icons from Iconify / Simple Icons.

Why this exists: hand-curating SVGs in neo/web/static/icons/ produced an
inconsistent mishmash — half the integrations fell back to the letter
avatar, the SVGs that did exist varied wildly in style. The 2026
solved-problem answer for brand logos is Iconify (https://iconify.design),
which serves SVGs from 150+ icon sets via one URL shape:
    https://api.iconify.design/{prefix}/{name}.svg

We prefer the `logos:` set (full-color, includes Microsoft / Salesforce
which Simple Icons excludes for trademark reasons), falling back to
`simple-icons:` for everything else. UI icons (kebab, refresh) come
from `lucide:`.

Re-run after adding an integration:
    python3 tools/vendor_icons.py
"""
from __future__ import annotations

import sys
import urllib.request
from pathlib import Path

# Filename → Iconify reference. The filename matches the `icon` field
# in neo/core/integrations_registry.py so no registry edits are needed
# when we vendor a new logo.
ICONS = {
    # Brand logos — /integrations page
    "google.svg":       "logos:google-icon",
    "gmail.svg":        "logos:google-gmail",
    "google-drive.svg": "logos:google-drive",
    "microsoft.svg":    "logos:microsoft-icon",
    "notion.svg":       "logos:notion-icon",
    "clickup.svg":      "simple-icons:clickup",
    "hubspot.svg":      "logos:hubspot",
    "brex.svg":         "simple-icons:brex",
    "salesforce.svg":   "logos:salesforce",
    "dropbox-sign.svg": "logos:dropbox",
    "slack.svg":        "logos:slack-icon",
    # An icon that is in no set keeps its hand-rolled SVG.

    # UI icons — used inline in templates. Lucide for everything UI.
    "ui-more.svg":      "lucide:more-horizontal",
    "ui-refresh.svg":   "lucide:refresh-cw",
    "ui-check.svg":     "lucide:check",
    "ui-x.svg":         "lucide:x",
}

OUT_DIR = Path(__file__).resolve().parent.parent / "neo" / "web" / "static" / "icons"


def fetch(ref: str) -> bytes:
    prefix, name = ref.split(":", 1)
    url = f"https://api.iconify.design/{prefix}/{name}.svg"
    # Iconify rejects the default Python urllib UA with 403. Any
    # browser-shaped UA works; we identify ourselves honestly.
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "neo-vendor-icons/1.0"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        if resp.status != 200:
            raise RuntimeError(f"{ref}: HTTP {resp.status}")
        return resp.read()


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []
    for filename, ref in ICONS.items():
        try:
            data = fetch(ref)
        except Exception as e:
            failures.append(f"{filename} ({ref}): {e}")
            print(f"  ✗ {filename:24s}  {ref}  — {e}", file=sys.stderr)
            continue
        (OUT_DIR / filename).write_bytes(data)
        print(f"  ✓ {filename:24s}  {ref}  ({len(data)} bytes)")
    if failures:
        print(f"\n{len(failures)} failure(s):", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        return 1
    print(f"\nVendored {len(ICONS)} icons to {OUT_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
