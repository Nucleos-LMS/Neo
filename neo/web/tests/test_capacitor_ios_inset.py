"""The iOS shell must not let UIKit inset the WKWebView.

contentInset 'always' shrank the page by both safe areas (96pt on an iPhone
with a Dynamic Island) and left a white band where the composer should be.
The page is laid out edge to edge (viewport-fit=cover) and clears the notch
and home indicator itself in CSS with env(safe-area-inset-*).
"""
from __future__ import annotations

import re
from pathlib import Path

_WEB = Path(__file__).resolve().parents[3] / "web"


def _ios_block() -> str:
    cfg = (_WEB / "capacitor.config.ts").read_text()
    m = re.search(r"\n  ios:\s*\{(.*?)\n  \}", cfg, re.S)
    assert m, "capacitor.config.ts must have an ios block"
    return m.group(1)


def test_viewport_covers_the_whole_screen():
    html = (_WEB / "index.html").read_text()
    m = re.search(r'<meta name="viewport" content="([^"]+)"', html)
    assert m and "viewport-fit=cover" in m.group(1)


def test_css_clears_the_notch_and_home_indicator():
    src = _WEB / "src" / "components"
    assert "pt-[env(safe-area-inset-top)]" in (src / "TopBar.tsx").read_text()
    assert "env(safe-area-inset-top)" in (src / "TaskHeader.tsx").read_text()
    assert "env(safe-area-inset-bottom)" in (src / "Composer.tsx").read_text()
