"""A human opening an attachment link always lands on a Neo page.

In the Neo iOS app an image thumbnail loaded fine, but tapping it
opened Safari, whose separate cookie jar held a session for a DIFFERENT Neo
account. api_task_attachment's `_can_access` refused it and the route answered
`{"error":"not_found"}` -- 21 bytes of raw JSON, shown to Avery as the page.

Pinned here:
  * browser navigation, no session      -> 302 /login?next=<url> (unchanged)
  * browser navigation, wrong account   -> Neo HTML page naming the signed-in
    account + Switch account, IDENTICAL for "not yours" and "missing" (no
    existence leak), never JSON
  * fetch()/<img> (Accept */*, Sec-Fetch-Dest image/empty) and HEAD keep the
    exact JSON/empty responses they had
  * /logout?next= returns to the file after the new sign-in; an off-site next
    is dropped
"""
from __future__ import annotations

from urllib.parse import quote

import pytest

from neo.web.tests.test_attachment_link_auth import (  # noqa: F401 (fixtures)
    ALEX, MEMBER, STRANGER, _client, _login, app, env, task,
)

NAV = {"accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
       "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"}
# iOS Safari on an older build sends no fetch metadata; Accept alone decides.
NAV_NO_META = {"accept": "text/html,application/xhtml+xml"}
FETCH = {"accept": "*/*"}
IMG = {"accept": "image/webp,image/avif,image/*,*/*;q=0.8",
       "sec-fetch-dest": "image", "sec-fetch-mode": "no-cors"}


def _link(task, name="rubric.pdf"):
    return f"/api/tasks/{task}/attachments/{name}"


def _assert_neo_page(r, email):
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("text/html")
    assert 'data-neo-page="attachment-unavailable"' in r.text
    assert '"error"' not in r.text
    assert email in r.text
    assert "Switch account" in r.text


@pytest.mark.parametrize("headers", [NAV, NAV_NO_META])
def test_signed_out_navigation_redirects_to_login(app, task, headers):
    link = _link(task)
    r = _client(app).get(link, headers=headers, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login?next=" + quote(link, safe="")


@pytest.mark.parametrize("headers", [NAV, NAV_NO_META])
def test_wrong_account_navigation_gets_a_neo_page_not_json(app, task, headers):
    c = _client(app)
    _login(c, app, STRANGER)
    r = c.get(_link(task), headers=headers)
    _assert_neo_page(r, STRANGER)
    # Switch account = sign out, then back to THIS file after sign-in.
    assert "/logout?next=" + quote(_link(task), safe="") in r.text


def test_not_yours_and_missing_render_the_same_page(app, task):
    c = _client(app)
    _login(c, app, STRANGER)
    not_yours = c.get(_link(task), headers=NAV)
    no_task = c.get(_link(task + 999), headers=NAV)
    owner = _client(app)
    _login(owner, app, ALEX)
    no_file = owner.get(_link(task, "nope.pdf"), headers=NAV)

    for r in (not_yours, no_task, no_file):
        assert r.status_code == 404
        assert 'data-neo-page="attachment-unavailable"' in r.text

    def strip(r, n, f):
        # Only the URL echoed in the Switch-account link may differ.
        return r.text.replace(quote(_link(n, f), safe=""), "URL")

    assert strip(not_yours, task, "rubric.pdf") == strip(no_task, task + 999, "rubric.pdf")


def test_the_member_still_gets_the_file_on_navigation(app, task):
    c = _client(app)
    _login(c, app, MEMBER)
    r = c.get(_link(task), headers=NAV)
    assert r.status_code == 200
    assert r.content == b"%PDF-1.4 fake"


@pytest.mark.parametrize("headers", [FETCH, IMG])
def test_fetch_and_img_requests_keep_the_json(app, task, headers):
    signed_out = _client(app).get(_link(task), headers=headers)
    assert signed_out.status_code == 401
    assert signed_out.json() == {"error": "unauthenticated"}

    c = _client(app)
    _login(c, app, STRANGER)
    r = c.get(_link(task), headers=headers)
    assert r.status_code == 404
    assert r.json() == {"error": "not_found"}


def test_an_html_accept_fetch_with_fetch_metadata_is_not_a_navigation(app, task):
    # A fetch() whose Accept happens to include text/html is still an API call.
    c = _client(app)
    _login(c, app, STRANGER)
    r = c.get(_link(task), headers={"accept": "text/html", "sec-fetch-dest": "empty",
                                    "sec-fetch-mode": "cors"})
    assert r.json() == {"error": "not_found"}


@pytest.mark.parametrize("headers", [NAV, FETCH])
def test_head_is_unchanged(app, task, headers):
    assert _client(app).head(_link(task), headers=headers).status_code == 401
    c = _client(app)
    _login(c, app, STRANGER)
    r = c.head(_link(task), headers=headers)
    assert r.status_code == 404
    assert not r.headers.get("content-type", "").startswith("text/html")


def test_logout_next_returns_to_the_file(app, task):
    link = _link(task)
    c = _client(app)
    _login(c, app, STRANGER)
    r = c.get("/logout?next=" + quote(link, safe=""), follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login?next=" + quote(link, safe="")
    c.get(r.headers["location"], follow_redirects=False)
    back = _login(c, app, MEMBER)
    assert back.headers["location"] == link


@pytest.mark.parametrize("bad", ["https://evil.example/x", "//evil.example", "/\\evil.example"])
def test_logout_drops_an_offsite_next(app, bad):
    r = _client(app).get("/logout?next=" + quote(bad, safe=""), follow_redirects=False)
    assert r.headers["location"] == "/login"


def test_guest_attachment_navigation_gets_a_page(app, monkeypatch):
    import neo.web.routes.guest_links as gl_routes
    monkeypatch.setattr(gl_routes.gl, "enabled", lambda store: False)
    nav = _client(app).get("/api/guest/attachments/x.pdf", headers=NAV)
    assert nav.status_code == 404
    assert 'data-neo-page="attachment-unavailable"' in nav.text
    api = _client(app).get("/api/guest/attachments/x.pdf", headers=FETCH)
    assert api.json() == {"error": "not_found"}
