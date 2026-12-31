"""The public engineering blog: what renders, what never does.

Pins: drafts and the template never render (index, post URL, feeds); raw HTML
and off-site images in a post cannot reach the page; the empty state renders;
no inline style/script anywhere (the app CSP is style-src 'self'); feeds parse;
the landing links to the blog.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import jinja2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi.templating import Jinja2Templates

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.web import blog  # noqa: E402
from neo.web.routes import blog as blog_routes  # noqa: E402

TEMPLATES = _ROOT / "neo" / "web" / "templates"

PUBLISHED = """---
title: How cards work
date: 2026-12-14
author: Test Author
summary: Why every outward action is a card.
cover: /static/blog/cover.webp
cover_alt: A card
---

Intro paragraph with a [link](https://example.com/x) and `code`.

## First section

```python
print("<b>not html</b>")
```

![ok](/static/blog/fig.webp)

![tracker](https://evil.example/pixel.gif)

<script>alert(1)</script>

<div style="color:red">raw</div>

[bad](javascript:alert(1))
"""

DRAFT = "---\ntitle: Secret draft\ndate: 2026-12-15\nauthor: A\ndraft: true\n---\n\nTOP SECRET BODY\n"


def _app(posts_dir: Path, **kw) -> TestClient:
    app = FastAPI()
    templates = Jinja2Templates(directory=str(TEMPLATES))
    templates.env.globals["brand"] = lambda *a, **k: "Neo"
    app.state.templates = templates
    app.include_router(blog_routes.make_router(posts_dir, **kw))
    return TestClient(app)


@pytest.fixture()
def posts(tmp_path):
    (tmp_path / "how-cards-work.md").write_text(PUBLISHED)
    (tmp_path / "secret-draft.md").write_text(DRAFT)
    (tmp_path / "_template.md").write_text(DRAFT.replace("Secret draft", "Template"))
    (tmp_path / "Bad Name.md").write_text(PUBLISHED)
    (tmp_path / "broken.md").write_text("no front matter here")
    return tmp_path


def test_empty_state_reads_well(tmp_path):
    r = _app(tmp_path).get("/blog")
    assert r.status_code == 200
    flat = " ".join(r.text.split())
    assert "on its way" in flat and "Nothing is here yet" in flat
    assert "post-card" not in r.text.replace("post-card-", "")  # no cards
    assert "/blog/feed.xml" in r.text


def test_the_repo_ships_zero_public_posts_and_a_draft_template():
    assert blog.load_posts() == []
    tpl = blog.POSTS_DIR / "_template.md"
    assert tpl.is_file() and "draft: true" in tpl.read_text()
    p = blog.parse_post(tpl)
    assert p is None  # underscore files are never posts


def test_published_post_renders_and_drafts_never_do(posts):
    c = _app(posts)
    idx = c.get("/blog").text
    assert "How cards work" in idx and "/blog/how-cards-work" in idx
    for leaked in ("Secret draft", "TOP SECRET", "Template", "Bad Name"):
        assert leaked not in idx
    assert c.get("/blog/secret-draft").status_code == 404
    assert "TOP SECRET" not in c.get("/blog/secret-draft").text
    assert c.get("/blog/_template").status_code == 404
    assert c.get("/blog/broken").status_code == 404
    assert c.get("/blog/..%2Fetc").status_code == 404
    for feed in ("/blog/feed.xml", "/blog/rss.xml"):
        assert "Secret draft" not in c.get(feed).text


def test_include_drafts_is_opt_in_only(posts):
    assert [p.slug for p in blog.load_posts(posts)] == ["how-cards-work"]
    assert "secret-draft" in [p.slug for p in blog.load_posts(posts, include_drafts=True)]
    assert _app(posts, include_drafts=True).get("/blog/secret-draft").status_code == 200


def test_post_html_is_safe(posts):
    html = _app(posts).get("/blog/how-cards-work").text
    assert "<script>alert" not in html and "&lt;script&gt;" in html
    assert 'style="color:red"' not in html
    assert 'href="javascript:' not in html  # refused by the parser: shown as plain text
    assert "evil.example" not in html.split('<div class="prose">')[1].split("</article>")[0]
    assert 'src="/static/blog/fig.webp"' in html
    assert 'rel="noopener noreferrer"' in html
    assert 'id="first-section"' in html
    assert '&lt;b&gt;not html&lt;/b&gt;' in html  # code block escapes


def test_no_inline_style_or_script_and_meta_tags(posts):
    c = _app(posts)
    for url in ("/blog", "/blog/how-cards-work"):
        html = c.get(url).text
        assert "<style" not in html and "<script" not in html.replace("&lt;script", "")
        assert not re.search(r"<[^>]*\s(style|on\w+)=", html)  # no inline style/handler attributes
        assert 'rel="canonical"' in html and 'property="og:title"' in html
        assert 'application/atom+xml' in html and 'application/rss+xml' in html
    post = c.get("/blog/how-cards-work").text
    assert 'property="og:type" content="article"' in post
    assert 'property="og:image" content="http://testserver/static/blog/cover.webp"' in post
    assert '<meta name="description" content="Why every outward action is a card.">' in post
    assert 'name="twitter:card" content="summary_large_image"' in post


def test_feeds_parse_with_absolute_urls(posts):
    c = _app(posts)
    atom = ET.fromstring(c.get("/blog/feed.xml").content)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    entries = atom.findall("a:entry", ns)
    assert len(entries) == 1
    assert entries[0].find("a:link", ns).get("href") == "http://testserver/blog/how-cards-work"
    assert entries[0].find("a:author/a:name", ns).text == "Test Author"
    rss = ET.fromstring(c.get("/blog/rss.xml").content)
    items = rss.findall("./channel/item")
    assert len(items) == 1 and items[0].find("link").text == "http://testserver/blog/how-cards-work"
    assert c.get("/blog/feed.xml").headers["content-type"].startswith("application/atom+xml")


def test_empty_feeds_are_valid(tmp_path):
    c = _app(tmp_path)
    assert ET.fromstring(c.get("/blog/feed.xml").content).find("{http://www.w3.org/2005/Atom}updated") is not None
    assert ET.fromstring(c.get("/blog/rss.xml").content).find("channel") is not None


def test_unknown_post_is_a_404_that_still_helps(tmp_path):
    r = _app(tmp_path).get("/blog/nope")
    assert r.status_code == 404 and "isn&rsquo;t here" in r.text.replace("’", "&rsquo;")


def test_landing_links_to_the_blog():
    html = (TEMPLATES / "landing.html").read_text()
    assert html.count('href="/blog"') >= 2


def test_the_real_app_serves_the_blog_without_a_session():
    from neo.web import app as web_app
    paths = {getattr(r, "path", "") for r in web_app.create_app().routes} if hasattr(web_app, "create_app") else None
    if paths is None:
        pytest.skip("no create_app factory")
    assert {"/blog", "/blog/{slug}", "/blog/feed.xml", "/blog/rss.xml"} <= paths


def test_renderer_is_stdlib_only():
    # The prod venv (.venv) has no markdown library; an import of one
    # would stop the whole app booting.
    src = (_ROOT / "neo" / "web" / "blog.py").read_text()
    assert "markdown_it" not in src and "import markdown" not in src


def test_renderer_basics():
    h = blog.render_markdown(
        "# Title\n\nA *em* and **strong** and `a<b` and [x](https://e.com).\n\n"
        "- one\n  - nested\n- two\n\n1. a\n2. b\n\n> quote\n\n---\n\n"
        "| h1 | h2 |\n| --- | --- |\n| c1 | c2 |\n")
    assert '<h2 id="title">Title</h2>' in h
    assert "<em>em</em>" in h and "<strong>strong</strong>" in h and "<code>a&lt;b</code>" in h
    assert '<a href="https://e.com" rel="noopener noreferrer">x</a>' in h
    assert "<li>one<ul><li>nested</li></ul></li>" in h and "<li>two</li>" in h
    assert "<ol><li>a</li><li>b</li></ol>" in h and "<blockquote>" in h and "<hr>" in h
    assert "<th>h1</th>" in h and "<td>c2</td>" in h


def test_renderer_cannot_emit_attacker_markup():
    h = blog.render_markdown('<img src=x onerror=alert(1)>\n\n[a](javascript:alert(1))\n\n'
                             '![p](https://evil.example/p.gif)\n\n[q](/x" onmouseover="y)\n')
    assert "<img" not in h and 'href="javascript' not in h and "evil.example" not in h
    assert "&lt;img" in h and not re.search(r"<[^>]*onmouseover", h)


def _org(monkeypatch, **vals):
    from neo.core import org_config
    monkeypatch.setattr(org_config, "get", lambda key, *a, **k: vals.get(key, ""))


def test_publisher_names_come_from_org_settings(tmp_path, monkeypatch):
    _org(monkeypatch, org_name="Harbor Lights", org_legal_name="Harbor Lights Holdings Ltd")
    flat = " ".join(_app(tmp_path).get("/blog").text.split())
    assert "Built and used every day at Harbor Lights." in flat
    assert "&copy; Harbor Lights Holdings Ltd" in flat
    assert "used every day at Harbor Lights. This is where" in flat


def test_legal_line_falls_back_to_org_name(tmp_path, monkeypatch):
    _org(monkeypatch, org_name="Harbor Lights")
    assert "&copy; Harbor Lights</p>" in _app(tmp_path).get("/blog").text


def test_no_org_settings_means_no_company_named(tmp_path, monkeypatch):
    _org(monkeypatch)
    text = _app(tmp_path).get("/blog").text
    assert "footer-legal" not in text and "Built and used every day at" not in text
    assert "every day at " not in " ".join(text.split())


def test_templates_carry_no_company_literal():
    # the publisher is a setting: nothing in the blog templates names one
    for name in ("blog_base.html", "blog_index.html", "blog_post.html"):
        src = (TEMPLATES / name).read_text()
        assert "&copy; {{ legal_name }}" in src or name != "blog_base.html"
        assert " at {{ org_name }}" in src or name == "blog_post.html"
