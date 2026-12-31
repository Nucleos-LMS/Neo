"""Pin that every web template ships zero inline <script> blocks.

Why this matters: ``script-src 'self' https://unpkg.com`` (no
``'unsafe-inline'``) means any inline ``<script>...</script>`` block in
a Jinja template would be blocked at render time and silently break
that page. Once we've extracted all the inline JS to /static/js/*.js
(the CSP / UX tech-debt cleanup, #3), a regression that
re-introduces an inline block is the easiest way to break the page
without breaking any test — so this pins it.

Pure text walk: no FastAPI, no Jinja render. We just check that every
``.html`` file under ``neo/web/templates/`` contains zero ``<script>``
tags lacking a ``src=`` attribute.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]


TEMPLATES_DIR = _REPO_ROOT / "neo" / "web" / "templates"


def _template_files() -> list[Path]:
    return sorted(TEMPLATES_DIR.rglob("*.html"))


# Match <script ...> opening tags (not </script>) so we can inspect each
# one for a src= attribute. DOTALL so multiline tags still match.
_SCRIPT_OPEN_RE = re.compile(r"<script\b([^>]*)>", re.IGNORECASE | re.DOTALL)
_INLINE_STYLE_BLOCK_RE = re.compile(r"<style\b[^>]*>", re.IGNORECASE)

# Jinja {# … #} and HTML <!-- … --> comments never reach the browser, so a
# "<script>" written inside one is prose, not markup. chat.html's own CSP
# note says "No inline <script> ... is allowed" and the scanner was failing
# on that sentence. Blank comments out with spaces (rather than deleting) so
# the byte offsets in the failure message still point at the real source.
_COMMENT_RE = re.compile(r"\{#.*?#\}|<!--.*?-->", re.DOTALL)


def _strip_comments(text: str) -> str:
    return _COMMENT_RE.sub(lambda m: " " * len(m.group(0)), text)


@pytest.mark.parametrize("template", _template_files(), ids=lambda p: p.name)
def test_template_has_no_inline_script_blocks(template: Path):
    """Every <script> tag in a template must carry a src= attribute.

    An inline block (``<script>...</script>`` with no src) would require
    'unsafe-inline' in the CSP to execute.
    """
    text = _strip_comments(template.read_text())
    for match in _SCRIPT_OPEN_RE.finditer(text):
        attrs = match.group(1)
        assert "src=" in attrs.lower(), (
            f"{template.name}: inline <script> block at offset {match.start()} "
            f"— extract to neo/web/static/js/*.js and reference via src=. "
            f"Inline blocks need 'unsafe-inline' in CSP."
        )


@pytest.mark.parametrize("template", _template_files(), ids=lambda p: p.name)
def test_template_has_no_inline_style_blocks(template: Path):
    """A ``<style>...</style>`` block needs 'unsafe-inline' in style-src,
    which we also strip in the strict CSP. Inline CSS moves to
    ``neo/web/static/style.css``."""
    text = template.read_text()
    matches = list(_INLINE_STYLE_BLOCK_RE.finditer(text))
    assert not matches, (
        f"{template.name}: {len(matches)} inline <style> block(s) found "
        f"at offsets {[m.start() for m in matches]}. Move CSS to "
        f"neo/web/static/style.css — inline <style> needs 'unsafe-inline'."
    )
