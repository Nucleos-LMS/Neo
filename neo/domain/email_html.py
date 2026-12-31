"""Rich (HTML) bodies on email draft cards — sanitize, pin, decide.

An email card's ``body`` is PLAIN TEXT: it is what the card's editor edits and
what every send path falls back to. Some emails need structure plain text
cannot carry (a table of numbers), so the brain may also put the rich version
in ``body_html``. Two promises make that safe:

1. WHAT THE CARD SHOWS IS WHAT SENDS. The card renders ``body_html`` and Send
   transmits it, instead of flattening it through ``_text_to_html(body)``.
2. A HUMAN EDIT IS NEVER LOST. ``body_html`` is pinned to the exact plain
   ``body`` it was emitted with (``body_html_basis`` = fingerprint of that
   body, stamped once at ingest). The moment the plain body differs from the
   basis -- the person edited it on the card, a viewer-voice rewrite, a
   mirror from the provider draft -- the rich body is stale and IGNORED:
   their text wins, exactly as before this existed. An unstamped
   ``body_html`` (no basis) is ignored too: fail toward plain text.

The sanitizer is an allowlist (tags, attributes, URL schemes, inline CSS
properties). The SPA runs its own copy (``web/src/lib/emailHtml.ts``)
on render; this one runs at ingest and again at send, so mail never carries
script, event handlers or ``javascript:`` URLs whatever the marker held.
"""

from __future__ import annotations

import hashlib
import html as _html
import re
from html.parser import HTMLParser

ALLOWED_TAGS = frozenset({
    "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption",
    "colgroup", "col",
    "p", "br", "hr", "b", "strong", "i", "em", "u", "s", "small", "sub", "sup",
    "ul", "ol", "li", "a", "span", "div", "blockquote", "pre", "code",
    "h1", "h2", "h3", "h4", "h5", "h6",
})
VOID_TAGS = frozenset({"br", "hr", "col"})
# Content dropped WHOLE (not just the tag): a stripped <script> must not leave
# its source text behind as visible body copy.
DROP_CONTENT_TAGS = frozenset({
    "script", "style", "iframe", "object", "embed", "noscript", "template",
    "head", "title", "svg", "math", "textarea", "select", "button", "form",
})
ALLOWED_ATTRS = {
    "*": frozenset({"style", "title", "align", "dir"}),
    "a": frozenset({"href"}),
    "table": frozenset({"border", "cellpadding", "cellspacing", "width"}),
    "th": frozenset({"colspan", "rowspan", "valign", "width", "scope"}),
    "td": frozenset({"colspan", "rowspan", "valign", "width"}),
    "col": frozenset({"span", "width"}),
    "colgroup": frozenset({"span", "width"}),
    "ol": frozenset({"start", "type"}),
}
SAFE_URL = re.compile(r"^(https?:|mailto:)", re.I)
ALLOWED_CSS = frozenset({
    "border", "border-top", "border-right", "border-bottom", "border-left",
    "border-collapse", "border-color", "border-style", "border-width",
    "border-spacing",
    "padding", "padding-top", "padding-right", "padding-bottom", "padding-left",
    "margin", "margin-top", "margin-right", "margin-bottom", "margin-left",
    "text-align", "vertical-align", "font-weight", "font-style", "font-size",
    "text-decoration", "color", "background-color", "background", "width",
    "min-width", "max-width", "white-space", "line-height",
})
# Anything that can fetch or execute from inside a CSS value.
_CSS_BAD = re.compile(r"url\s*\(|expression|javascript:|@import|behavior|\\", re.I)


def _clean_style(value: str) -> str:
    out = []
    for decl in (value or "").split(";"):
        if ":" not in decl:
            continue
        prop, val = decl.split(":", 1)
        prop, val = prop.strip().lower(), val.strip()
        if prop in ALLOWED_CSS and val and not _CSS_BAD.search(val):
            out.append(f"{prop}: {val}")
    return "; ".join(out)


class _Sanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.drop_depth = 0
        self.open: list[str] = []

    def _attrs(self, tag: str, attrs) -> str:
        allowed = ALLOWED_ATTRS["*"] | ALLOWED_ATTRS.get(tag, frozenset())
        parts = []
        for name, value in attrs:
            name = (name or "").lower()
            if name not in allowed or name.startswith("on"):
                continue
            value = value or ""
            if name == "href":
                if not SAFE_URL.match(value.strip()):
                    continue
                value = value.strip()
            elif name == "style":
                value = _clean_style(value)
                if not value:
                    continue
            parts.append(f' {name}="{_html.escape(value, quote=True)}"')
        if tag == "a" and any(p.startswith(" href=") for p in parts):
            parts.append(' target="_blank" rel="noopener noreferrer"')
        return "".join(parts)

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in DROP_CONTENT_TAGS:
            if tag not in VOID_TAGS:
                self.drop_depth += 1
            return
        if self.drop_depth or tag not in ALLOWED_TAGS:
            return
        self.out.append(f"<{tag}{self._attrs(tag, attrs)}>")
        if tag not in VOID_TAGS:
            self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if self.drop_depth or tag not in ALLOWED_TAGS or tag in DROP_CONTENT_TAGS:
            return
        if tag in VOID_TAGS:
            self.out.append(f"<{tag}{self._attrs(tag, attrs)}>")
        else:
            self.out.append(f"<{tag}{self._attrs(tag, attrs)}></{tag}>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in DROP_CONTENT_TAGS:
            if self.drop_depth:
                self.drop_depth -= 1
            return
        if self.drop_depth or tag not in ALLOWED_TAGS or tag in VOID_TAGS:
            return
        if tag in self.open:
            # Close anything left open inside it, so output is well-formed.
            while self.open:
                t = self.open.pop()
                self.out.append(f"</{t}>")
                if t == tag:
                    break

    def handle_data(self, data):
        if not self.drop_depth:
            self.out.append(_html.escape(data, quote=False))

    def result(self) -> str:
        while self.open:
            self.out.append(f"</{self.open.pop()}>")
        return "".join(self.out)


def sanitize_html(raw: str) -> str:
    """Allowlist-sanitize an email HTML fragment. Never raises."""
    if not raw or not isinstance(raw, str):
        return ""
    p = _Sanitizer()
    try:
        p.feed(raw)
        p.close()
    except Exception:  # noqa: BLE001 — malformed input: keep what parsed
        pass
    return p.result().strip()


def html_to_text(raw: str) -> str:
    """A plain-text rendering of an HTML body (the fallback ``body`` when a
    marker carried only ``body_html``). Table rows become lines, cells are
    separated by ' | '."""
    s = str(raw or "")
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1\s*>", "", s)
    s = re.sub(r"(?i)</t[hd]\s*>\s*<t[hd][^>]*>", " | ", s)
    s = re.sub(r"(?i)<\s*br\s*/?>|</\s*(tr|div|li|h[1-6])\s*>", "\n", s)
    s = re.sub(r"(?i)</\s*(p|table|ul|ol)\s*>", "\n\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = _html.unescape(s)
    s = re.sub(r"[ \t]+\n", "\n", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


# --- does a formatted mail say what its plain text says? ---------------------------
#
# Mail programs differ in what they make of formatting, so nothing here works
# out how a mail will look. A few plain tags and harmless looks are understood;
# anything else is a no, and the person sends that mail from Neo, which shows it.

_INLINE = frozenset({"b", "strong", "i", "em", "span", "a", "br"})
_BLOCKS = frozenset({"p", "div", "h1", "h2", "h3", "ul", "ol", "table"})
#: Which tags may stand directly in which. "" is the mail itself.
_HOLDS = {
    **dict.fromkeys(("", "div", "li"), _BLOCKS | _INLINE),
    **dict.fromkeys(("p", "h1", "h2", "h3", "td", "th", "b", "strong", "i", "em", "span"), _INLINE),
    "a": _INLINE - {"a"}, "ul": {"li"}, "ol": {"li"},
    "table": {"thead", "tbody", "tr"}, "thead": {"tr"}, "tbody": {"tr"}, "tr": {"td", "th"},
}
_NO_TEXT = frozenset({"ul", "ol", "table", "thead", "tbody", "tr"})
_CELLS = frozenset({"td", "th"})
_PX = r"(?:0|(?:[0-9]|[1-3][0-9]|40)px)"
_APART = r"(?:[4-9]|[1-3][0-9]|40)px"          # keeps "10" and "5" from reading 105
_SIDE = r"left|center|right"
_WIDTH = r"100%|(?:[4-9][0-9]{2}|1000)px"
_STYLES = {
    # Any tag: nothing here can hide a word or lay it over another.
    "": {"font-weight": r"normal|bold|[1-9]00", "font-style": r"normal|italic", "text-decoration": r"none",
         "font-size": r"(?:1[1-9]|2[0-4])px|(?:9|1[0-8])pt", "line-height": r"1\.[2-9]|2"},
    "block": {"margin": rf"{_PX}(?: {_PX}){{0,3}}", "margin-top": _PX, "margin-bottom": _PX, "margin-left": _PX,
              "padding-left": _PX,
              "padding": rf"{_PX}(?: {_PX}){{0,3}}", "text-align": _SIDE},
    "table": {"margin": rf"{_PX}(?: {_PX}){{0,3}}", "border-collapse": r"collapse|separate", "width": _WIDTH,
              "border": r"1px solid #[0-9a-f]{3,6}"},
    "cell": {"padding": rf"{_APART}(?: {_APART})?", "text-align": _SIDE, "vertical-align": r"top|middle|bottom",
             "border": r"1px solid #[0-9a-f]{3,6}", "border-bottom": r"[12]px solid #[0-9a-f]{3,6}"},
}
_ATTRS = {
    "a": {"href": r"(?i:https?://|mailto:)[!#-&(-;=?-~]{1,2000}", "target": r"_blank", "rel": r"[a-z ]{0,40}"},
    "table": {"border": r"[01]", "cellpadding": r"[4-9]|1[0-9]|20", "cellspacing": r"[0-9]", "width": r"100%"},
    **dict.fromkeys(("td", "th"), {"align": _SIDE, "valign": r"top|middle|bottom", "scope": r"col|row"}),
    **dict.fromkeys(("p", "div", "h1", "h2", "h3"), {"align": _SIDE}),
}
_DARK = frozenset({"black", "navy", "blue", "green", "red", "maroon", "purple", "teal", "gray",
                   "windowtext", "inherit"})


def _shade(colour: str) -> float | None:
    """How light a colour is, 0 to 255; None for what is not plainly one."""
    m = re.fullmatch(r"#([0-9a-f]{3}|[0-9a-f]{6})", colour)
    if m:
        h = "".join(x * 2 for x in m[1]) if len(m[1]) == 3 else m[1]
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    else:
        m = re.fullmatch(r"rgb\(([0-9]{1,3}), ?([0-9]{1,3}), ?([0-9]{1,3})\)", colour)
        if not m:
            return None
        r, g, b = (min(int(x), 255) for x in m.groups())
    return .3 * r + .59 * g + .11 * b


def _plain_look(tag: str, prop: str, val: str) -> bool:
    """Whether this look is one of the few known here. All text is dark and
    all that is behind it light, so none has to be compared with another."""
    if prop == "color":
        shade = _shade(val)
        return val in _DARK or shade is not None and shade <= 140
    kind = "cell" if tag in _CELLS else "table" if tag == "table" else "block" if tag in _BLOCKS | {"li"} else ""
    if prop in ("background", "background-color"):
        return kind in ("cell", "block") and (_shade(val) or 0.0) >= 225
    if prop == "text-decoration" and tag == "a":
        return val in ("none", "underline")    # elsewhere it makes "less" read "at most"
    if prop in ("width", "max-width") and tag == "div":
        return bool(re.fullmatch(_WIDTH, val))
    known = _STYLES[""].get(prop) or _STYLES[kind].get(prop)
    return bool(known and re.fullmatch(known, val))


class _Read(HTMLParser):
    """The text of a plainly formatted mail, written the way a plain mail
    writes it. ``unsure`` once anything in it is not known here."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text, self.links, self.unsure = [], [], False
        self.open: list[list] = [["", 0, 0, ""]]     # tag, tags seen in it, where its text begins, link
        self.touch = False                           # may the cells of this table touch?

    def handle_starttag(self, tag, attrs):
        parent, given = self.open[-1], {k: v or "" for k, v in attrs}
        if (self.unsure or tag not in _HOLDS[parent[0]] or len(given) != len(attrs) or len(self.open) > 12
                or tag == "a" and ("href" not in given or any(o[0] == "a" for o in self.open))
                or tag == "thead" and parent[1]):
            self.unsure = True
            return
        parent[1] += 1
        css = {}
        for decl in given.pop("style", "").split(";"):
            if decl.strip(" "):
                prop, _, val = (x.strip(" ").lower() for x in decl.partition(":"))
                if prop in css or not decl.isascii() or not _plain_look(tag, prop, val):
                    self.unsure = True
                    return
                css[prop] = val
        if any(not re.fullmatch(_ATTRS.get(tag, {}).get(k, r"(?!)"), v) for k, v in given.items()) \
                or {"background", "background-color"} <= set(css):
            self.unsure = True
            return
        if tag == "table":
            self.touch = "cellpadding" not in given and ("cellspacing" in given or "border-collapse" in css)
        elif tag in _CELLS:
            self.unsure |= self.touch and "padding" not in css
            self.text.append("| ")
        elif tag not in _INLINE or tag == "br":
            self.text.append("\n")
            if tag == "li":
                self.text.append("\u2022 " if parent[0] == "ul" else f"{parent[1]}. ")
        if tag != "br":
            self.open.append([tag, 0, len(self.text), given.get("href", "")])

    def handle_endtag(self, tag):
        if tag == "br" or self.unsure:
            return
        if len(self.open) < 2 or self.open[-1][0] != tag:
            self.unsure = True
            return
        _tag, _seen, begin, link = self.open.pop()
        if tag in _CELLS:
            self.text.append(" ")
        elif tag == "tr":
            self.text.append("|\n")
        elif tag not in _INLINE:
            self.text.append("\n")
            # A point with nothing in it would still show its number.
            self.unsure |= tag == "li" and not "".join(self.text[begin:]).strip()
        elif tag == "a":
            label = "".join(self.text[begin:])
            del self.text[begin:]
            self.links.append(link)
            mark = f"\0{len(self.links) - 1}\0"
            if label in (link, link.removeprefix("mailto:")):
                self.text.append(mark)         # glued to what stands beside it, as shown
            else:
                # A label nobody sees, or one that names an address of its own.
                self.unsure |= not label.strip() or bool(re.search(r"[\0@]|://|\w\.\w", label))
                self.text.append(f"{label} {mark}")

    def handle_data(self, data):
        self.unsure |= not _usual(data) or bool(data.strip()) and self.open[-1][0] in _NO_TEXT
        self.text.append(re.sub(r"[ \t\r\n\xa0]+", " ", data))

    def handle_comment(self, data):
        self.unsure = True                     # some mail programs act on these

    handle_decl = handle_pi = unknown_decl = handle_comment


def _usual(text: str) -> bool:
    """No odd spaces, nothing invisible, nothing that turns the text around."""
    return text.translate(dict.fromkeys(b"\t\r\n\xa0", " ")).isprintable()


def _same(text: str, links: list[str]) -> str:
    """A text in the form in which two are compared. Both sides go through
    this, so nothing is dropped from one and not from the other."""
    def address(m):
        core = m[0].strip("*`()[].,;:!?")
        link = core if SAFE_URL.match(core) else f"mailto:{core}" if re.fullmatch(
            r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,8}", core) else ""
        if not link:
            return m[0]
        links.append(link)
        return m[0].replace(core, f"\0{len(links) - 1}\0", 1)

    parts = re.split(r"(\0\d+\0)", text)
    parts[::2] = [re.sub(r"[^\s<>\"'|]+", address, p) for p in parts[::2]]
    lines = []
    for line in "".join(parts).split("\n"):
        line = " ".join(line.split())
        if line.startswith("|") and line.endswith("|"):
            line = line[1:-1]
        if "|" in line:
            line += " \1"                      # which row a cell is in counts
        # A point of a list. Before an amount a "-" may be its sign: left as it is.
        lines.append(re.sub(r"^[-*\u00b7] (?=[*_]{0,3}[^\W\d_])(?![*_]{0,3}(?:[A-Z]{1,3}|kr|Rs)"
                            r"[.$\u20ac\u00a3]{0,2} ?[-+]?\d)", "\u2022 ", line))
    s = " ".join(" ".join(lines).split())
    s = s.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"'})
    s = re.sub(r" \((\0\d+\0)\)", r" \1", s)       # the doc (https://...)
    return s


def _filled(text: str, links: list[str]) -> str:
    return re.sub(r"\0(\d+)\0", lambda m: f"\0{links[int(m[1])].rstrip('/')}\0", text)


def _plain(body: str) -> str:
    """The plain text, without the Markdown that only gives it its looks."""
    links: list[str] = []

    def link(m):
        links.append(m[2])
        mark = f"\0{len(links) - 1}\0"
        return mark if m[1] in (m[2], m[2].removeprefix("mailto:")) else f"{m[1]} {mark}"

    s = re.sub(r"\[([^\[\]\n]{1,300})\]\(((?:https?://|mailto:)[^\s()<>]{1,2000})\)", link, body)
    s = re.sub(r"(?m)^\|(?=[^\n]*--)[ :|-]*\|[ \t]*$", "", s)
    s = re.sub(r"(?m)^#{1,3} (?=[^\W\d_])", "", s)
    s = _same(s, links)
    for _ in range(2):                         # bold in italics
        s = re.sub(r"(?<![\w*_])(\*{1,3}|_{1,3})(?=[^\s*_])([^*_]{1,300})(?<=\S)\1(?![\w*_])", r"\2", s)
    return _filled(s, links)


def says_the_same(raw: str, body: str) -> bool:
    """Does a formatted body say what the plain one says, word for word, with
    the same links in the same places? Only for plain formatting; see above."""
    if len(raw) > 200_000 or len(body) > 100_000 or not _usual(body):
        return False
    seen = _Read()
    seen.feed(raw)
    seen.close()
    if seen.unsure or len(seen.open) > 1:
        return False
    return _filled(_same("".join(seen.text), seen.links), seen.links) == _plain(body)


def fingerprint(body) -> str:
    """Identity of a plain body for the pin, insensitive to whitespace-only
    differences (a client trimming or re-wrapping blank lines is not an
    edit; a changed word is)."""
    norm = re.sub(r"\s+", " ", str(body or "")).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def stamp(meta: dict) -> dict:
    """Ingest-time: sanitize ``body_html`` and pin it to this ``body``.

    Call on a card as the BRAIN emitted it (marker ingest), never on a
    human edit. Mutates and returns ``meta``. Without ``body_html`` it clears
    any basis so a re-emit with plain text only cannot revive a stale one.
    """
    if not isinstance(meta, dict):
        return meta
    if (str(meta.get("type") or "email").lower()) not in ("email", "email_reply"):
        return meta
    raw = meta.get("body_html")
    if not isinstance(raw, str) or not raw.strip():
        meta.pop("body_html", None)
        meta.pop("body_html_basis", None)
        return meta
    clean = sanitize_html(raw)
    if not clean:
        meta.pop("body_html", None)
        meta.pop("body_html_basis", None)
        return meta
    meta["body_html"] = clean
    if not str(meta.get("body") or "").strip():
        meta["body"] = html_to_text(clean)
    meta["body_html_basis"] = fingerprint(meta.get("body"))
    return meta


def rich_html(meta: dict, body=None) -> str | None:
    """The sanitized rich body to SHOW/SEND, or None to use plain ``body``.

    ``body`` overrides ``meta['body']`` (the projected/viewer body). Valid only
    when the pin matches: the plain text is exactly what came with the HTML.
    """
    if not isinstance(meta, dict):
        return None
    raw = meta.get("body_html")
    basis = meta.get("body_html_basis")
    if not (isinstance(raw, str) and raw.strip() and isinstance(basis, str) and basis):
        return None
    cur = meta.get("body") if body is None else body
    if fingerprint(cur) != basis:
        return None
    return sanitize_html(raw) or None


def drop(meta: dict) -> dict:
    """Forget the rich body (the human's plain edit superseded it)."""
    meta.pop("body_html", None)
    meta.pop("body_html_basis", None)
    return meta


def repin_to_sent(meta: dict, html: str | None, text: str) -> dict:
    """A sent card shows what WENT OUT. When the card's plain ``body`` is
    replaced by the provider's sent copy, the old ``body_html`` pin no longer
    matches and the card falls back to flattened plain text (table cells run
    together). Re-pin the sent message's own sanitized HTML to the sent text,
    or drop the rich body when there is none. Mutates and returns ``meta``."""
    clean = sanitize_html(html) if html else ""
    if clean:
        meta["body_html"] = clean
        meta["body_html_basis"] = fingerprint(text)
    else:
        drop(meta)
    return meta


def _epoch(v) -> float | None:
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str) and v.strip():
        from datetime import datetime
        try:
            return datetime.fromisoformat(v.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def backfill_from_sent(meta: dict, message: dict, to_text, tolerance: int = 120) -> bool:
    """Give a card that was sent BEFORE sent cards kept their rich body its
    tables back, from the real sent message. Returns True when ``meta``
    changed (persist it); runs at most once per card (``sent_rich_checked``).

    The message is trusted only when its text IS the card's body, or when it
    was sent within ``tolerance`` seconds of the card's ``sent_at`` (the same
    send, re-flowed by the provider). A message id resolved from the
    conversation can be a LATER reply; that one is refused, never pinned."""
    if not isinstance(meta, dict) or not isinstance(message, dict):
        return False
    if meta.get("sent_rich_checked") or rich_html(meta):
        return False
    meta["sent_rich_checked"] = True
    body = message.get("body") or {}
    content = body.get("content") or ""
    if str(body.get("contentType") or "").lower() != "html" or not content.strip():
        return True
    text = to_text(content)
    if fingerprint(text) != fingerprint(meta.get("body")):
        a, b = _epoch(message.get("sentDateTime")), _epoch(meta.get("sent_at"))
        if a is None or b is None or abs(a - b) > tolerance or not text.strip():
            return True
        meta.setdefault("body_at_compose", meta.get("body"))
        meta["body"] = text
        meta["body_source"] = "outlook_sent_items"
    repin_to_sent(meta, content, meta["body"])
    return True
