"""A file attached to a task never opens as a page of Neo itself.

Pages people attach are opened in a sandbox, so their scripts cannot use the
viewer's sign-in. The sandbox was chosen from a short list of name endings,
while the browser acts on the type. ``report.html.gz``, ``.shtml`` and ``.rdf``
were sent as pages with no sandbox: such a page could load a second attached
file as its script and call Neo's API as whoever opened the link.

The browser test runs the real app on a throwaway loopback port.
"""
from __future__ import annotations

import socket
import threading
import time

import pytest

from neo.web.tests.test_attachment_link_auth import (  # noqa: F401
    ALEX, MEMBER, _client, _login, app, env, task)

HTML_PAGE = '<!doctype html><title>start</title><body><script src="x.js"></script>'
XML_PAGE = ('<r xmlns:h="http://www.w3.org/1999/xhtml">'
            '<h:script src="x.js"></h:script></r>')
STEAL = """
fetch('/api/tasks/%d', {credentials: 'include'})
  .then(r => r.text().then(t => { document.documentElement.setAttribute(
      'data-got', r.status + ' ' + t.slice(0, 4000)); }))
  .catch(e => document.documentElement.setAttribute('data-got', 'refused ' + e));
"""
PAGES = {
    "report.html.gz": HTML_PAGE, "report.html.br": HTML_PAGE,
    "report.htm.xz": HTML_PAGE, "report.html.bz2": HTML_PAGE,
    "report.shtml": HTML_PAGE, "drawing.svg.gz": XML_PAGE,
    "feed.rdf": XML_PAGE, "feed.xhtml.gz": XML_PAGE,
}


def _dir(env, n):
    return env / f"task-{n}" / "attachments"


@pytest.mark.parametrize("name", sorted(PAGES))
def test_a_page_under_another_name_is_boxed_in_or_not_a_page(app, env, task, name):
    (_dir(env, task) / name).write_text(PAGES[name])
    c = _client(app)
    _login(c, app, MEMBER)
    r = c.get(f"/api/tasks/{task}/attachments/{name}")
    assert r.status_code == 200
    boxed = r.headers.get("content-security-policy", "").startswith("sandbox")
    assert boxed or r.headers["content-type"] == "application/octet-stream", dict(r.headers)
    assert "allow-same-origin" not in r.headers.get("content-security-policy", "")
    assert r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("name,ctype", [
    ("a.pdf", "application/pdf"), ("a.png", "image/png"), ("a.mp4", "video/mp4"),
    ("a.txt", "text/plain"), ("a.csv", "text/csv"), ("a.json", "application/json"),
    ("a.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
])
def test_ordinary_files_open_as_before(app, env, task, name, ctype):
    (_dir(env, task) / name).write_bytes(b"x")
    c = _client(app)
    _login(c, app, MEMBER)
    r = c.get(f"/api/tasks/{task}/attachments/{name}")
    assert r.headers["content-type"].split(";")[0] == ctype
    assert not r.headers.get("content-security-policy", "").startswith("sandbox")


@pytest.fixture
def live(app):
    uvicorn = pytest.importorskip("uvicorn")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    end = time.time() + 20
    while not server.started and time.time() < end:
        time.sleep(0.05)
    assert server.started
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    t.join(10)


@pytest.mark.parametrize("name", ["report.html.gz", "report.shtml", "feed.rdf"])
def test_in_a_browser_it_cannot_read_the_viewers_tasks(app, env, task, live, name):
    pw = pytest.importorskip("playwright.sync_api")
    d = _dir(env, task)
    (d / name).write_text(PAGES[name])
    (d / "x.js").write_text(STEAL % task)
    c = _client(app)
    _login(c, app, MEMBER)
    with pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"chromium cannot launch here: {exc}")
        ctx = browser.new_context()
        ctx.add_cookies([{"name": k, "value": v, "url": live}
                         for k, v in c.cookies.items()])
        page = ctx.new_page()
        # The sign-in works in this browser, or the test would prove nothing.
        assert ctx.request.get(f"{live}/api/tasks/{task}").status == 200
        got = ""
        try:
            page.goto(f"{live}/api/tasks/{task}/attachments/{name}")
            page.wait_for_function(
                "document.documentElement.hasAttribute('data-got')", timeout=5000)
            got = page.evaluate("document.documentElement.getAttribute('data-got')")
        except pw.Error:
            pass  # saved as a download, or its script never ran
        browser.close()
    assert not got.startswith("200"), f"the attached page read: {got[:200]}"
