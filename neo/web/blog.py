"""The Neo engineering blog: markdown files in, safe HTML out.

Posts are ``*.md`` files with YAML front matter in ``neo/blog/posts/`` (one
directory, in the repo, so a post is a reviewable commit). This module only
READS them; ``neo/web/routes/blog.py`` serves them.

Front matter::

    ---
    title: Why every outward action is a card     # required
    date: 2026-12-14                              # required, YYYY-MM-DD
    author: Name                                  # required
    summary: One or two sentences for the index, the feed and link previews.
    cover: /static/blog/some-image.webp           # optional, same-origin only
    cover_alt: What the image shows               # optional
    draft: true                                   # optional; true = never public
    ---

Rules this file enforces, so a bad post cannot leak or break the page:

* ``draft: true`` is never listed, never served, never in the feed.
* A file whose name starts with ``_`` (the template) is never a post.
* The slug is the file name; only ``[a-z0-9-]`` slugs are served.
* Raw HTML in markdown is NOT rendered (it is escaped), so a post cannot
  inject script or style. The page CSP is ``style-src 'self'`` anyway.
* Images must live under ``/static/blog/``; anything else is dropped to its
  alt text (the CSP would block it, and a hotlink is a tracker).
* Links other than http(s)/mailto/relative/#anchor stay inert text.
* Markdown is rendered by the small stdlib renderer below, not a library:
  the production venv has none, and a missing import must not stop the app.
"""
from __future__ import annotations

import datetime as _dt
import html
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

log = logging.getLogger("neo.blog")

POSTS_DIR = Path(__file__).resolve().parent.parent / "blog" / "posts"
IMAGE_PREFIX = "/static/blog/"
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,80}")
_FRONT = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)


@dataclass
class Post:
    slug: str
    title: str
    date: _dt.date
    author: str
    summary: str
    cover: str
    cover_alt: str
    draft: bool
    html: str = field(repr=False)
    words: int = 0

    @property
    def minutes(self) -> int:
        return max(1, round(self.words / 220))

    @property
    def date_label(self) -> str:
        return f"{self.date.strftime('%B')} {self.date.day}, {self.date.year}"

    @property
    def iso_date(self) -> str:
        return self.date.isoformat()


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s or "section"


# --- a small, safe markdown renderer (stdlib only) --------------------------
# Deliberately not a dependency: the production venv (the app venv) has no
# markdown library, and a missing import would stop the whole app booting.
# Everything is HTML-escaped FIRST; tags are only ever emitted by this code.
_SAFE_HREF = re.compile(r"(https?://|mailto:|/|#)[^\s<>\"']*\Z", re.I)
_FENCE = re.compile(r"^```\s*([A-Za-z0-9_+.-]*)\s*$")
_HEAD = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
_HR = re.compile(r"^(\*\s*){3,}$|^(-\s*){3,}$|^(_\s*){3,}$")
_UL = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_OL = re.compile(r"^(\s*)\d+[.)]\s+(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def _inline(text: str) -> str:
    codes: list[str] = []

    def stash(m):
        codes.append(f"<code>{html.escape(m.group(2), quote=False)}</code>")
        return f"\x00{len(codes) - 1}\x00"

    text = re.sub(r"(`+)(.+?)\1", stash, text)
    text = html.escape(text, quote=True)

    def image(m):
        alt, src = m.group(1), html.unescape(m.group(2))
        if not src.startswith(IMAGE_PREFIX) or ".." in src:
            return alt  # off-site or odd path: alt text only
        return f'<img src="{html.escape(src)}" alt="{alt}" loading="lazy">'

    def link(m):
        label, href = m.group(1), html.unescape(m.group(2))
        if not _SAFE_HREF.match(href):
            return m.group(0)  # refused scheme: stays inert text
        rel = ' rel="noopener noreferrer"' if href.lower().startswith("http") else ""
        return f'<a href="{html.escape(href)}"{rel}>{label}</a>'

    text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", image, text)
    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", text)
    text = re.sub(r"(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])", r"<em>\1</em>", text)
    text = re.sub(r"~~(.+?)~~", r"<del>\1</del>", text)
    return re.sub(r"\x00(\d+)\x00", lambda m: codes[int(m.group(1))], text)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _render_blocks(lines: list[str], seen: dict[str, int]) -> str:
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        m = _FENCE.match(line.strip())
        if m:
            j = i + 1
            while j < n and not lines[j].strip().startswith("```"):
                j += 1
            code = html.escape("\n".join(lines[i + 1:j]), quote=False)
            lang = m.group(1)
            cls = f' class="language-{html.escape(lang)}"' if lang else ""
            out.append(f"<pre><code{cls}>{code}\n</code></pre>")
            i = j + 1
            continue
        m = _HEAD.match(line)
        if m:
            level = max(2, len(m.group(1)))  # one h1 per page: the post title
            base = _slugify(re.sub(r"[`*_]", "", m.group(2)))
            k = seen.get(base, 0)
            seen[base] = k + 1
            hid = base if k == 0 else f"{base}-{k}"
            out.append(f'<h{level} id="{hid}">{_inline(m.group(2))}</h{level}>')
            i += 1
            continue
        if _HR.match(line.strip()):
            out.append("<hr>")
            i += 1
            continue
        if line.lstrip().startswith(">"):
            j = i
            while j < n and lines[j].lstrip().startswith(">"):
                j += 1
            inner = [re.sub(r"^\s*>\s?", "", x) for x in lines[i:j]]
            out.append(f"<blockquote>{_render_blocks(inner, seen)}</blockquote>")
            i = j
            continue
        if "|" in line and i + 1 < n and _TABLE_SEP.match(lines[i + 1]) and "|" in lines[i + 1]:
            head = _cells(line)
            j = i + 2
            rows = []
            while j < n and lines[j].strip() and "|" in lines[j]:
                rows.append(_cells(lines[j]))
                j += 1
            t = "<table><thead><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head) + "</tr></thead><tbody>"
            for r in rows:
                t += "<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>"
            out.append(t + "</tbody></table>")
            i = j
            continue
        lm = _UL.match(line) or _OL.match(line)
        if lm:
            ordered = bool(_OL.match(line)) and not _UL.match(line)
            base = len(lm.group(1).expandtabs(4))
            items: list[list[str]] = []
            j = i
            while j < n:
                cur = lines[j]
                cm = _UL.match(cur) or _OL.match(cur)
                if cm and len(cm.group(1).expandtabs(4)) == base:
                    items.append([cm.group(2)])
                    j += 1
                elif items and cur.strip() and len(cur) - len(cur.lstrip()) > base:
                    items[-1].append(cur[base + 2:] if len(cur) > base + 2 else cur.strip())
                    j += 1
                elif cm and len(cm.group(1).expandtabs(4)) > base and items:
                    items[-1].append(cur[base + 2:])
                    j += 1
                else:
                    break
            tag = "ol" if ordered else "ul"
            body = ""
            for it in items:
                first, rest = it[0], it[1:]
                sub = _render_blocks(rest, seen) if rest else ""
                body += f"<li>{_inline(first)}{sub}</li>"
            out.append(f"<{tag}>{body}</{tag}>")
            i = j
            continue
        j = i
        para = []
        while j < n and lines[j].strip() and not (
            _FENCE.match(lines[j].strip()) or _HEAD.match(lines[j]) or lines[j].lstrip().startswith(">")
            or _UL.match(lines[j]) or _OL.match(lines[j]) or _HR.match(lines[j].strip())
        ):
            para.append(lines[j].strip())
            j += 1
        if not para:  # defensive: never loop forever on an odd line
            para, j = [line.strip()], i + 1
        out.append(f"<p>{_inline(' '.join(para))}</p>")
        i = j
    return "\n".join(out)


def render_markdown(text: str) -> str:
    return _render_blocks(text.replace("\r\n", "\n").split("\n"), {})


def _as_date(v) -> _dt.date | None:
    if isinstance(v, _dt.datetime):
        return v.date()
    if isinstance(v, _dt.date):
        return v
    try:
        return _dt.date.fromisoformat(str(v).strip())
    except (TypeError, ValueError):
        return None


def _clean_cover(v) -> str:
    v = str(v or "").strip()
    return v if v.startswith(IMAGE_PREFIX) and ".." not in v else ""


def parse_post(path: Path) -> Post | None:
    """One file -> a Post, or None when it is unusable (logged, never raised:
    one bad file must not take the whole blog down)."""
    slug = path.stem
    if slug.startswith("_") or not _SLUG.fullmatch(slug):
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        m = _FRONT.match(raw)
        if not m:
            raise ValueError("no front matter")
        meta = yaml.safe_load(m.group(1)) or {}
        if not isinstance(meta, dict):
            raise ValueError("front matter is not a mapping")
        title = str(meta.get("title") or "").strip()
        author = str(meta.get("author") or "").strip()
        date = _as_date(meta.get("date"))
        if not (title and author and date):
            raise ValueError("title, date and author are required")
        body = raw[m.end():]
    except Exception as e:  # noqa: BLE001
        log.warning("blog: skipping %s: %s", path.name, e)
        return None
    return Post(
        slug=slug, title=title, date=date, author=author,
        summary=str(meta.get("summary") or "").strip(),
        cover=_clean_cover(meta.get("cover")),
        cover_alt=str(meta.get("cover_alt") or "").strip(),
        draft=meta.get("draft") is True or str(meta.get("draft")).lower() == "true",
        html=render_markdown(body), words=len(re.findall(r"\w+", body)),
    )


def load_posts(posts_dir: Path = POSTS_DIR, *, include_drafts: bool = False) -> list[Post]:
    """Published posts, newest first. Drafts only when explicitly asked (the
    production routes never ask)."""
    try:
        files = sorted(posts_dir.glob("*.md"))
    except OSError:
        return []
    posts = [p for p in (parse_post(f) for f in files) if p and (include_drafts or not p.draft)]
    posts.sort(key=lambda p: (p.date, p.slug), reverse=True)
    return posts


def get_post(slug: str, posts_dir: Path = POSTS_DIR, *, include_drafts: bool = False) -> Post | None:
    if not _SLUG.fullmatch(slug or ""):
        return None
    p = parse_post(posts_dir / f"{slug}.md")
    if p is None or (p.draft and not include_drafts):
        return None
    return p
