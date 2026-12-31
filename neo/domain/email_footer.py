"""Per-user, per-provider EMAIL FOOTERS.

"can we add a footer in system settings which can be set against email
providers for user plus provider combos?"

The setting is ``email_footers`` on the user's settings row: a dict
``{provider_key: footer_html}`` where ``provider_key`` is

  * ``"m365"``           the user's Microsoft 365 / Outlook mailbox (ms_graph)
  * ``"google_<slug>"``  a connected Google account, by its connection slug

Mail sent AS NEO (``send_as == "echo"``) never gets a personal footer: an
Neo-voiced message signs as Neo (hard rule), so ``provider_for_meta`` returns
None for it and every caller skips.

Three things live here so every path agrees:

  sanitize_footer(html)      the save-time cleaner (storage calls it)
  get_footer(email, provider) the read (store if handed one, else a read-only
                              sqlite peek, like email_addressing.cc_echo_enabled)
  apply_footer(html, footer)  IDEMPOTENT append. The live draft mirror
                              round-trips provider bodies back into cards, so a
                              footer added at draft time comes back as card
                              text; it must never be added a second time.

Import-light on purpose (stdlib only): storage imports sanitize_footer.
"""
from __future__ import annotations

import html as _html
import json
import os
import re
from html.parser import HTMLParser

FOOTER_MARKER = "data-neo-footer"
MAX_FOOTER_BYTES = 20 * 1024
PROVIDER_KEY_RE = re.compile(r"^(m365|google_[a-z0-9_]+)$")

# Tags a signature legitimately uses. Anything else is dropped (its TEXT is
# kept) except the _DROP_WITH_CONTENT set, whose content is dropped too.
_ALLOWED_TAGS = {
    "a", "b", "strong", "i", "em", "u", "s", "br", "p", "div", "span", "img",
    "table", "thead", "tbody", "tfoot", "tr", "td", "th", "font", "small",
    "big", "hr", "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6",
    "blockquote", "center", "sub", "sup", "wbr",
}
_VOID_TAGS = {"br", "img", "hr", "wbr"}
_DROP_WITH_CONTENT = {
    "script", "style", "iframe", "object", "embed", "applet", "noscript",
    "template", "svg", "math", "frame", "frameset", "head", "title", "meta",
    "link", "base", "form", "textarea", "select", "button", "input",
}
_ALLOWED_ATTRS = {
    "href", "src", "alt", "title", "style", "width", "height", "align",
    "valign", "color", "size", "face", "target", "rel", "colspan", "rowspan",
    "border", "cellpadding", "cellspacing", "dir", "bgcolor",
}
_SAFE_HREF_RE = re.compile(r"^(https?:|mailto:|tel:)", re.I)
_SAFE_SRC_RE = re.compile(r"^(https?:|data:image/(png|gif|jpe?g|webp);)", re.I)
_BAD_STYLE_RE = re.compile(r"(expression\s*\(|javascript:|vbscript:|url\s*\(|@import|behavior\s*:)", re.I)


class _Sanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.out: list[str] = []
        self._skip = 0  # depth inside a _DROP_WITH_CONTENT element

    def _attrs(self, tag: str, attrs) -> str:
        kept = []
        for name, value in attrs:
            name = (name or "").lower()
            if name not in _ALLOWED_ATTRS:
                continue  # drops on*, data-*, id, class
            v = (value or "").strip()
            # Strip control chars / whitespace an attacker hides "java\nscript:" in.
            probe = re.sub(r"[\x00-\x20]", "", v)
            if name == "href" and not _SAFE_HREF_RE.match(probe):
                continue
            if name == "src" and not _SAFE_SRC_RE.match(probe):
                continue
            if name == "style" and _BAD_STYLE_RE.search(v):
                continue
            kept.append(f' {name}="{_html.escape(v, quote=True)}"')
        if tag == "a" and any(k.startswith(" target=") for k in kept):
            kept = [k for k in kept if not k.startswith(" rel=")]
            kept.append(' rel="noopener noreferrer"')
        return "".join(kept)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _DROP_WITH_CONTENT:
            if tag not in _VOID_TAGS and tag not in {"meta", "link", "base", "input"}:
                self._skip += 1
            return
        if self._skip or tag not in _ALLOWED_TAGS:
            return
        self.out.append(f"<{tag}{self._attrs(tag, attrs)}>")

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if self._skip or tag in _DROP_WITH_CONTENT or tag not in _ALLOWED_TAGS:
            return
        self.out.append(f"<{tag}{self._attrs(tag, attrs)}>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _DROP_WITH_CONTENT:
            if self._skip:
                self._skip -= 1
            return
        if self._skip or tag not in _ALLOWED_TAGS or tag in _VOID_TAGS:
            return
        self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if not self._skip:
            self.out.append(_html.escape(data, quote=False))

    def handle_entityref(self, name):
        if not self._skip:
            self.out.append(f"&{name};")

    def handle_charref(self, name):
        if not self._skip:
            self.out.append(f"&#{name};")

    # comments, doctypes, processing instructions: dropped (no handler output)


def _looks_like_html(s: str) -> bool:
    return bool(re.search(r"<\s*/?\s*[a-zA-Z][^>]*>", s or ""))


def _plain_to_html(text: str) -> str:
    """Plain text footer -> HTML: escape, linkify bare URLs, newlines -> <br>."""
    escaped = _html.escape(text or "")
    linked = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', escaped)
    return linked.replace("\r\n", "\n").replace("\n", "<br>")


def sanitize_footer(value) -> str | None:
    """Clean a footer for storage. Returns "" for empty (= delete), the cleaned
    HTML otherwise, or None when it is unusable (too large) — the caller then
    keeps the prior value rather than storing something half-cut."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw.encode("utf-8")) > MAX_FOOTER_BYTES * 4:
        return None  # don't even parse something absurd
    src = raw if _looks_like_html(raw) else _plain_to_html(raw)
    p = _Sanitizer()
    try:
        p.feed(src)
        p.close()
    except Exception:  # noqa: BLE001 — malformed beyond repair
        return None
    out = "".join(p.out).strip()
    if not footer_text(out) and "<img" not in out:
        return ""  # nothing visible survived
    if len(out.encode("utf-8")) > MAX_FOOTER_BYTES:
        return None
    return out


def footer_text(html_or_text: str) -> str:
    """Visible text of a footer/body, unescaped, tags removed."""
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", str(html_or_text or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    return _html.unescape(s)


def _norm(s: str) -> str:
    """Comparison key: letters and digits only. Survives every lossy hop the
    live mirror makes (tags stripped, <div> joined without a space, <br> turned
    into newlines, Outlook's <wbr> inside a link)."""
    return re.sub(r"[^a-z0-9]", "", footer_text(s).lower())


def already_has_footer(body: str, footer: str) -> bool:
    if FOOTER_MARKER in (body or ""):
        return True
    fn = _norm(footer)
    return bool(fn) and _norm(body).endswith(fn)


def apply_footer(body_html: str, footer: str | None) -> str:
    """Append ``footer`` to an HTML body exactly once."""
    if not footer or not str(footer).strip():
        return body_html
    body_html = body_html or ""
    if already_has_footer(body_html, footer):
        return body_html
    return (f'{body_html}<br><br><div {FOOTER_MARKER}="1">{footer}</div>')


def apply_footer_text(body_text: str, footer: str | None) -> str:
    """Plain-text twin for a text/plain alternative part."""
    if not footer or not str(footer).strip():
        return body_text
    if already_has_footer(body_text or "", footer):
        return body_text
    s = re.sub(r"(?i)<\s*br\s*/?>", "\n", str(footer))
    s = re.sub(r"(?i)</\s*(p|div|tr|li|h[1-6])\s*>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = _html.unescape(s)
    s = "\n".join(line.strip() for line in s.splitlines())
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    if not s:
        return body_text
    return f"{(body_text or '').rstrip()}\n\n{s}"


def provider_for_meta(meta: dict) -> str | None:
    """Which provider footer an email card would carry. None for Neo-voiced."""
    if (meta or {}).get("send_as") == "echo":
        return None
    via = str((meta or {}).get("send_via") or "").strip().lower()
    if via.startswith("google"):
        return via
    return "m365"


def _footers_from_settings(settings) -> dict:
    v = (settings or {}).get("email_footers") if isinstance(settings, dict) else None
    return v if isinstance(v, dict) else {}


def get_footers(user_email: str | None, *, store=None) -> dict:
    email = (user_email or "").strip().lower()
    if not email:
        return {}
    if store is not None:
        base = getattr(store, "_base", store)
        try:
            return _footers_from_settings(base.get_user_settings(email))
        except Exception:  # noqa: BLE001 — never block a send on a settings read
            return {}
    import sqlite3
    from neo.core.paths import state_db_path
    db = state_db_path()
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute(
                "SELECT settings_json FROM user_settings WHERE user_email = ?",
                (email,),
            ).fetchone()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — table/db may not exist
        return {}
    if not row or not row[0]:
        return {}
    try:
        return _footers_from_settings(json.loads(row[0]))
    except (ValueError, TypeError):
        return {}


def get_footer(user_email: str | None, provider: str | None, *, store=None) -> str:
    """This user's footer for this provider, or "" (also "" for Neo-voiced)."""
    if not provider:
        return ""
    v = get_footers(user_email, store=store).get(str(provider).strip().lower())
    return str(v or "").strip()


def footer_for_meta(meta: dict, *, store=None) -> str:
    """The footer an email card's send should carry (sender = who tapped Send)."""
    return get_footer((meta or {}).get("_sender_email"), provider_for_meta(meta),
                      store=store)
