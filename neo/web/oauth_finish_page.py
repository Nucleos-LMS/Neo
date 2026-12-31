"""Shared "finish page" renderer for every OAuth/connect popup.

The three near-copies this replaces (``neo/web/routes/auth.py``,
``neo/web/routes/app_auth.py``, an app plugin's ``connect.py``) each built
their own inline ``<style>`` + ``<script>`` HTML. The web app's
Content-Security-Policy (``style-src 'self'; script-src 'self'`` —
no ``'unsafe-inline'``) blocks BOTH of those: the page
renders as unstyled black-on-white serif text, and the ``postMessage`` /
``window.close()`` script never runs, so a ConnectCard never flips to
connected and the popup never closes itself.

The fix: style comes from ``/static/oauth-finish.css`` (served from
``'self'``, CSP-legal) and behaviour from ``/static/js/oauth-finish.js``,
driven entirely by ``data-*`` attributes on the page root — no inline
script, no inline style, anywhere.
"""
from __future__ import annotations

import html

from fastapi.responses import HTMLResponse

_PAGE = """<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{title}</title>
<link rel="stylesheet" href="/static/oauth-finish.css">
</head>
<body>
<main class="finish-card" data-finish-root
      data-ok="{ok_attr}"
      data-slug="{slug_attr}"
      data-autoclose="{autoclose_attr}">
  <div class="finish-icon {icon_class}" aria-hidden="true">{icon_glyph}</div>
  <h1 class="finish-heading {heading_class}">{heading}</h1>
  <div class="finish-body">{body_html}</div>
  <p class="finish-closing" data-finish-closing hidden></p>
  <div class="finish-actions">{actions_html}</div>
</main>
<script src="/static/js/oauth-finish.js" defer></script>
</body></html>"""


def provider_error(reply: object) -> str:
    """What a sign-in service said went wrong, safe to show on a page.

    Its whole reply is not: a reply that lacks one field can still carry the
    keys to the account."""
    reply = reply if isinstance(reply, dict) else {}
    said = [str(reply[k]) for k in ("error", "error_description") if reply.get(k)]
    return ": ".join(said) or "The service's reply was not complete."


def _btn(href: str, label: str, *, secondary: bool = False) -> str:
    cls = "finish-btn finish-btn-secondary" if secondary else "finish-btn"
    return f'<a class="{cls}" href="{html.escape(href, quote=True)}">{html.escape(label)}</a>'


def render_finish_page(
    *,
    ok: bool,
    title: str,
    heading: str,
    body_html: str,
    slug: str | None = None,
    back_href: str = "/app",
    back_label: str = "Back to Neo",
    retry_href: str | None = None,
    retry_label: str = "Try again",
    autoclose: bool | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """Render one of the finish-page family (success or error).

    ``body_html`` is a caller-assembled HTML fragment (already escaped by the
    caller where it carries untrusted data) — this function only supplies the
    chrome around it. ``slug`` triggers the ``postMessage`` to a ConnectCard
    opener when set; ``autoclose`` defaults to True for success pages (so the
    popup closes itself) and False for error pages (the user needs to read
    the message and act, not watch the window vanish).
    """
    if autoclose is None:
        autoclose = ok
    actions = []
    if retry_href:
        actions.append(_btn(retry_href, retry_label))
    actions.append(_btn(back_href, back_label, secondary=bool(retry_href)))
    return HTMLResponse(
        _PAGE.format(
            # title/heading land as TEXT CONTENT, never inside an attribute,
            # so quote=False: html.escape's default quote=True also turns
            # "'" into "&#x27;", which is correct for attributes but mangles
            # plain copy like "Connection didn't finish" for no reason.
            title=html.escape(title, quote=False),
            ok_attr="1" if ok else "0",
            slug_attr=html.escape(slug or "", quote=True),
            autoclose_attr="1" if autoclose else "0",
            icon_class="finish-icon-ok" if ok else "finish-icon-err",
            icon_glyph="✓" if ok else "✕",
            heading_class="finish-heading-ok" if ok else "finish-heading-err",
            heading=html.escape(heading, quote=False),
            body_html=body_html,
            actions_html="".join(actions),
        ),
        status_code=status_code,
    )
