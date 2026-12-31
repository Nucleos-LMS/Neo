"""An answer is sent even when a stored value in it cannot be.

JSON has no word for "not a number" and UTF-8 none for half a letter. Starlette
raises on both, so one such value in one person's record took a whole list away
from everybody. The value itself is replaced; the rest of the answer stays."""
from __future__ import annotations

import json
import logging

from starlette.responses import JSONResponse, Response

log = logging.getLogger(__name__)


def install() -> None:
    plain = JSONResponse.render
    if getattr(plain, "_answers_anyway", False):
        return

    def render(self, content) -> bytes:
        try:
            return plain(self, content)
        except ValueError:           # UnicodeEncodeError is one too
            log.warning("an answer held a value JSON cannot carry; it was replaced")
            shown = json.loads(json.dumps(content), parse_constant=lambda _c: None)
            return json.dumps(shown, ensure_ascii=False, allow_nan=False,
                              separators=(",", ":")).encode("utf-8", "replace")

    render._answers_anyway = True
    JSONResponse.render = render
    page = Response.render

    def render_page(self, content) -> bytes:
        try:
            return page(self, content)
        except UnicodeEncodeError:
            log.warning("a page held half a letter; it was replaced")
            return content.encode(self.charset, "replace")

    Response.render = render_page
