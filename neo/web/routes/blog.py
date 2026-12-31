"""Public Neo engineering blog: /blog, /blog/<slug>, /blog/feed.xml, /blog/rss.xml.

No session needed (a crawler and a feed reader are signed out). Posts are
markdown files read by ``neo.web.blog``; drafts are never served here.
``make_router`` takes a posts directory so tests and the local preview can
point at their own; production uses the repo's ``neo/blog/posts``.
"""
from __future__ import annotations

import datetime as _dt
from email.utils import format_datetime
from pathlib import Path
from xml.etree import ElementTree as ET

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response

from .. import blog as blogmod

TAGLINE = "How Neo is built, from the people who build it and use it every day."
FEED_TYPES = {"atom": "application/atom+xml", "rss": "application/rss+xml"}


def _origin(request: Request) -> str:
    try:
        from .desktop_install import _origin as o
        return o(request).rstrip("/")
    except Exception:  # noqa: BLE001 - no configured base: use what we were asked on
        return str(request.base_url).rstrip("/")


def _brand() -> str:
    try:
        from neo.core.branding import assistant_name
        return assistant_name()
    except Exception:  # noqa: BLE001
        return "Neo"


def _publisher() -> tuple[str, str]:
    """(org display name, legal name) from org settings; ("", "") when unset.
    The blog names its publisher from Settings, never a literal in the tree."""
    try:
        from neo.core import org_config
        name = (org_config.get("org_name") or "").strip()
        legal = (org_config.get("org_legal_name") or "").strip()
    except Exception:  # noqa: BLE001 - a footer must never 500 a page
        return "", ""
    return name, legal or name


def _utc(d: _dt.date) -> _dt.datetime:
    return _dt.datetime(d.year, d.month, d.day, 12, 0, tzinfo=_dt.timezone.utc)


def _abs(origin: str, url: str) -> str:
    return url if url.startswith("http") else origin + url


def _xml(root: ET.Element) -> bytes:
    return b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="utf-8")


def atom_feed(posts, origin: str, brand: str) -> bytes:
    ns = "http://www.w3.org/2005/Atom"
    ET.register_namespace("", ns)
    root = ET.Element(f"{{{ns}}}feed")
    def sub(parent, tag, text=None, **attrs):
        e = ET.SubElement(parent, f"{{{ns}}}{tag}", attrs)
        if text is not None:
            e.text = text
        return e
    sub(root, "title", f"{brand} Engineering Blog")
    sub(root, "subtitle", TAGLINE)
    sub(root, "id", f"{origin}/blog")
    sub(root, "link", href=f"{origin}/blog")
    sub(root, "link", rel="self", type=FEED_TYPES["atom"], href=f"{origin}/blog/feed.xml")
    updated = _utc(posts[0].date) if posts else _dt.datetime.now(_dt.timezone.utc)
    sub(root, "updated", updated.strftime("%Y-%m-%dT%H:%M:%SZ"))
    for p in posts:
        url = f"{origin}/blog/{p.slug}"
        e = sub(root, "entry")
        sub(e, "title", p.title)
        sub(e, "id", url)
        sub(e, "link", href=url)
        sub(e, "updated", _utc(p.date).strftime("%Y-%m-%dT%H:%M:%SZ"))
        sub(sub(e, "author"), "name", p.author)
        if p.summary:
            sub(e, "summary", p.summary)
        sub(e, "content", p.html, type="html")
    return _xml(root)


def rss_feed(posts, origin: str, brand: str) -> bytes:
    root = ET.Element("rss", {"version": "2.0"})
    ch = ET.SubElement(root, "channel")
    for tag, text in (("title", f"{brand} Engineering Blog"), ("link", f"{origin}/blog"),
                      ("description", TAGLINE), ("language", "en")):
        ET.SubElement(ch, tag).text = text
    if posts:
        ET.SubElement(ch, "lastBuildDate").text = format_datetime(_utc(posts[0].date))
    for p in posts:
        url = f"{origin}/blog/{p.slug}"
        it = ET.SubElement(ch, "item")
        ET.SubElement(it, "title").text = p.title
        ET.SubElement(it, "link").text = url
        ET.SubElement(it, "guid", {"isPermaLink": "true"}).text = url
        ET.SubElement(it, "pubDate").text = format_datetime(_utc(p.date))
        ET.SubElement(it, "author").text = p.author
        ET.SubElement(it, "description").text = p.summary or p.title
    return _xml(root)


def make_router(posts_dir: Path = blogmod.POSTS_DIR, *, include_drafts: bool = False) -> APIRouter:
    router = APIRouter()

    def ctx(request: Request, **extra) -> dict:
        origin = _origin(request)
        org_name, legal_name = _publisher()
        base = {"origin": origin, "tagline": TAGLINE, "feed_url": f"{origin}/blog/feed.xml",
                "org_name": org_name, "legal_name": legal_name}
        base.update(extra)
        return base

    # Handlers are plain `def`: FastAPI runs them in the threadpool, so the
    # file reads never sit on the event loop.
    @router.get("/blog", response_class=HTMLResponse)
    def blog_index(request: Request):
        posts = blogmod.load_posts(posts_dir, include_drafts=include_drafts)
        return request.app.state.templates.TemplateResponse(
            request, "blog_index.html", ctx(request, posts=posts))

    @router.get("/blog/feed.xml")
    def blog_atom(request: Request):
        posts = blogmod.load_posts(posts_dir, include_drafts=include_drafts)
        return Response(atom_feed(posts, _origin(request), _brand()), media_type=FEED_TYPES["atom"])

    @router.get("/blog/rss.xml")
    def blog_rss(request: Request):
        posts = blogmod.load_posts(posts_dir, include_drafts=include_drafts)
        return Response(rss_feed(posts, _origin(request), _brand()), media_type=FEED_TYPES["rss"])

    @router.get("/blog/{slug}", response_class=HTMLResponse)
    def blog_post(request: Request, slug: str):
        post = blogmod.get_post(slug, posts_dir, include_drafts=include_drafts)
        if post is None:
            return request.app.state.templates.TemplateResponse(
                request, "blog_index.html", ctx(request, posts=[], not_found=True), status_code=404)
        return request.app.state.templates.TemplateResponse(
            request, "blog_post.html", ctx(request, post=post))

    return router


def register_router(app) -> None:
    """Mount the public blog (house-style callable registration)."""
    app.include_router(make_router())
