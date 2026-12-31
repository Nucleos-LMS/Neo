"""Thread attachments are login-gated; a signature works ONLY while shared.

A signature only works when the thread's sharing setting is "anyone with the
link". Otherwise the link is login-gated and restricted by default to thread
members: a logged-out member gets a redirect to login with a return param,
signs in, and lands back on the working link.

Previously every projected attachment link was auto-signed with a 30-day
?sig= that opened the file for ANYONE, and a signed .html also minted a cookie
unlocking the task's other files. These tests pin the replacement:

  * a thread member who is logged out is bounced to /login?next=<link> and,
    after sign-in, lands back on the link and gets the file;
  * a signed-in NON-member gets a 404;
  * a sig verifies only while an "anyone with the link" share row exists and
    is of the same generation — unshare revokes, re-share does not revive;
  * links signed under the old salts are dead;
  * chat projections and outbound publicizing sign ONLY shared files;
  * only the owner (or a super admin) can share; a sharee cannot.

Hermetic: throwaway state DB, fake-OAuth login, no network.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

JSON = {"accept": "application/json"}
HTML = {"accept": "text/html,application/xhtml+xml"}
ALEX = "alex@example.com"      # primary + task owner
MEMBER = "member@example.com"  # the thread is shared with them
STRANGER = "stranger@example.com"  # signed in, not on the thread
SECRET = "test-secret-do-not-use-in-prod"


class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "attach-auth.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{MEMBER},{STRANGER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", SECRET)
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://echo.example.test")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    return tmp_path


@pytest.fixture
def app(env):
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


def _client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email):
    app.state.oauth = _FakeOAuth({"email": email, "name": email.split("@")[0]})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return r


@pytest.fixture
def task(app, env, monkeypatch):
    """Alex's task, shared with MEMBER, holding a pdf + an html page + its js."""
    import neo.web.routes.api as api_mod
    import neo.web.routes.tasks as tasks_mod

    ws = lambda t: env / f"task-{t['task_number']}"  # noqa: E731
    monkeypatch.setattr(api_mod, "_resolve_workspace", ws)
    monkeypatch.setattr(tasks_mod, "_resolve_workspace", ws)
    store = app.state.store
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}", session_uuid="s", conversation_id="c",
        local_task_id="1", user_message="deck", now=now,
        task_kind="dm_claude", owner_email=ALEX,
    )
    store.share_task(n, MEMBER, shared_by=ALEX, via="manual")
    d = env / f"task-{n}" / "attachments"
    d.mkdir(parents=True)
    (d / "rubric.pdf").write_bytes(b"%PDF-1.4 fake")
    (d / "page.html").write_text("<html><script src=app.js></script></html>")
    (d / "app.js").write_text("console.log('hi')")
    # Seed the users the role checks read.
    for who in (ALEX, MEMBER, STRANGER):
        _login(_client(app), app, who)
    return n


def _sig_for(app, n, fname):
    import neo.web.routes.api as api_mod
    row = app.state.store.attachment_public_share(n, fname)
    assert row, "file must be shared before it can be signed"
    return api_mod._sign_attach(n, fname, row["created_at"])


# --- login-gated by default -------------------------------------------------


def test_member_is_redirected_to_login_then_lands_on_the_working_link(app, task):
    link = f"/api/tasks/{task}/attachments/rubric.pdf"
    c = _client(app)
    r = c.get(link, headers=HTML, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login?next=" + quote(link, safe="")

    # Follow it: /login stashes ?next=, sign-in bounces back to the link.
    c.get(r.headers["location"], follow_redirects=False)
    back = _login(c, app, MEMBER)
    assert back.headers["location"] == link
    got = c.get(link)
    assert got.status_code == 200
    assert got.content == b"%PDF-1.4 fake"


def test_a_logged_out_fetch_without_html_accept_is_a_plain_401(app, task):
    r = _client(app).get(f"/api/tasks/{task}/attachments/rubric.pdf", headers=JSON)
    assert r.status_code == 401


def test_a_signed_in_non_member_gets_404(app, task):
    c = _client(app)
    _login(c, app, STRANGER)
    r = c.get(f"/api/tasks/{task}/attachments/rubric.pdf", headers=JSON)
    assert r.status_code == 404


# --- signatures: only while shared --------------------------------------------


def test_an_unshared_files_sig_is_rejected(app, task):
    import neo.web.routes.api as api_mod
    # A well-formed, correctly-keyed sig for a file with NO share row.
    sig = api_mod._sign_attach(task, "rubric.pdf", int(time.time()))
    r = _client(app).get(
        f"/api/tasks/{task}/attachments/rubric.pdf?sig={sig}", headers=JSON)
    assert r.status_code == 401


def test_a_shared_files_sig_works_without_a_session(app, task):
    app.state.store.share_attachment_public(task, "rubric.pdf", created_by=ALEX)
    sig = _sig_for(app, task, "rubric.pdf")
    r = _client(app).get(
        f"/api/tasks/{task}/attachments/rubric.pdf?sig={sig}", headers=JSON)
    assert r.status_code == 200
    # The sig binds the file: it does not open a sibling.
    r = _client(app).get(
        f"/api/tasks/{task}/attachments/app.js?sig={sig}", headers=JSON)
    assert r.status_code == 401


def test_unsharing_revokes_and_resharing_does_not_revive(app, task):
    store = app.state.store
    store.share_attachment_public(task, "rubric.pdf", created_by=ALEX, now=1000)
    old = _sig_for(app, task, "rubric.pdf")
    url = f"/api/tasks/{task}/attachments/rubric.pdf?sig="
    assert _client(app).get(url + old, headers=JSON).status_code == 200

    assert store.unshare_attachment_public(task, "rubric.pdf")
    assert _client(app).get(url + old, headers=JSON).status_code == 401

    store.share_attachment_public(task, "rubric.pdf", created_by=ALEX, now=2000)
    assert _client(app).get(url + old, headers=JSON).status_code == 401, \
        "a re-share is a new generation; links from the old one stay dead"
    assert _client(app).get(
        url + _sig_for(app, task, "rubric.pdf"), headers=JSON).status_code == 200


def test_an_expired_share_stops_verifying(app, task):
    store = app.state.store
    store.share_attachment_public(
        task, "rubric.pdf", created_by=ALEX, expires_at=int(time.time()) + 3600)
    sig = _sig_for(app, task, "rubric.pdf")
    url = f"/api/tasks/{task}/attachments/rubric.pdf?sig={sig}"
    assert _client(app).get(url, headers=JSON).status_code == 200
    with store._conn() as c:
        c.execute("UPDATE attachment_public_shares SET expires_at = ?",
                  (int(time.time()) - 1,))
    assert _client(app).get(url, headers=JSON).status_code == 401


def test_old_salt_sigs_are_rejected_even_for_a_shared_file(app, task):
    """Every link minted under the public-by-default rule is revoked by the
    salt bump — including for a file that is shared today."""
    from itsdangerous import URLSafeTimedSerializer
    store = app.state.store
    gen = store.share_attachment_public(
        task, "rubric.pdf", created_by=ALEX)["created_at"]
    pgen = store.share_attachment_public(
        task, "page.html", created_by=ALEX)["created_at"]
    old_s = URLSafeTimedSerializer(SECRET, salt="echo-attach")
    old_p = URLSafeTimedSerializer(SECRET, salt="echo-attach-page")
    url = f"/api/tasks/{task}/attachments/rubric.pdf?sig="
    # The legacy shape actually in circulation...
    assert _client(app).get(url + old_s.dumps([task, "rubric.pdf"]),
                            headers=JSON).status_code == 401
    # ...and the CURRENT shape under the old salt, so the salt itself is what
    # refuses it (not just the payload shape).
    assert _client(app).get(url + old_s.dumps([task, "rubric.pdf", gen]),
                            headers=JSON).status_code == 401
    for cookie in (old_p.dumps([task]), old_p.dumps([task, "page.html", pgen])):
        r = _client(app).get(
            f"/api/tasks/{task}/attachments/app.js", headers=JSON,
            cookies={f"echo_att_{task}": cookie})
        assert r.status_code == 401
    # Control: the same payloads under the CURRENT salts do verify.
    import neo.web.routes.api as api_mod
    assert _client(app).get(url + api_mod._sign_attach(task, "rubric.pdf", gen),
                            headers=JSON).status_code == 200


def test_unsharing_the_page_kills_its_subresource_cookie(app, task):
    store = app.state.store
    store.share_attachment_public(task, "page.html", created_by=ALEX)
    c = _client(app)
    r = c.get(f"/api/tasks/{task}/attachments/page.html?sig="
              f"{_sig_for(app, task, 'page.html')}")
    assert r.status_code == 200
    assert c.get(f"/api/tasks/{task}/attachments/app.js",
                 headers=JSON).status_code == 200
    store.unshare_attachment_public(task, "page.html")
    assert c.get(f"/api/tasks/{task}/attachments/app.js",
                 headers=JSON).status_code == 401


# --- projections + outbound --------------------------------------------------


def _post_echo_message(app, n, body):
    app.state.store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", body=body,
        now=int(time.time()))


def test_projection_is_unsigned_unless_shared(app, task):
    _post_echo_message(
        app, task,
        f"[the rubric](/api/tasks/{task}/attachments/rubric.pdf) and "
        f"[the page](/api/tasks/{task}/attachments/page.html)")
    app.state.store.share_attachment_public(task, "page.html", created_by=ALEX)
    c = _client(app)
    _login(c, app, ALEX)
    body = next(m["body"] for m in c.get(f"/api/tasks/{task}", headers=JSON)
                .json()["messages"] if "rubric" in (m.get("body") or ""))
    assert f"/api/tasks/{task}/attachments/rubric.pdf)" in body, body
    assert "rubric.pdf?sig=" not in body
    assert "page.html?sig=" in body
    # The since-poll projects the same way.
    polled = c.get(f"/api/tasks/{task}/messages?since=0", headers=JSON).json()
    pbody = next(m["body"] for m in polled["messages"]
                 if "rubric" in (m.get("body") or ""))
    assert "rubric.pdf?sig=" not in pbody and "page.html?sig=" in pbody


def test_publicize_absolutizes_but_signs_only_shared(app, task):
    from neo.web.routes.tasks import _publicize_attachment_links
    text = (f"see /api/tasks/{task}/attachments/rubric.pdf and "
            f"/api/tasks/{task}/attachments/page.html")
    store = app.state.store
    out = _publicize_attachment_links(text, store)
    assert f"https://echo.example.test/api/tasks/{task}/attachments/rubric.pdf" in out
    assert "sig=" not in out
    store.share_attachment_public(task, "page.html", created_by=ALEX)
    out = _publicize_attachment_links(text, store)
    assert "page.html?sig=" in out and "rubric.pdf?sig=" not in out
    # No store → fail closed: nothing signed.
    assert "sig=" not in _publicize_attachment_links(text)


def test_buffer_fetcher_path_shares_only_that_file(app, task):
    from neo.web.routes.tasks import _publish_attachment_for_fetcher
    store = app.state.store
    t = store.get_task(task)
    url = _publish_attachment_for_fetcher(
        store, t, f"/api/tasks/{task}/attachments/rubric.pdf", approved_by=ALEX)
    assert url.startswith(
        f"https://echo.example.test/api/tasks/{task}/attachments/rubric.pdf?sig=")
    assert store.attachment_public_share(task, "rubric.pdf")["created_by"] == ALEX
    assert store.attachment_public_share(task, "page.html") is None
    # And the fetcher (no session, Buffer HEADs first) can read it.
    path = url.split("echo.example.test", 1)[1]
    assert _client(app).head(path).status_code == 200
    # An external URL is untouched; another task's file is never shared.
    assert _publish_attachment_for_fetcher(
        store, t, "https://cdn.example/x.png", approved_by=ALEX) == "https://cdn.example/x.png"
    other = f"/api/tasks/{task + 999}/attachments/rubric.pdf"
    assert _publish_attachment_for_fetcher(store, t, other, approved_by=ALEX) == other


# --- the share endpoints -------------------------------------------------------


def test_owner_shares_and_unshares_through_the_api(app, task):
    c = _client(app)
    _login(c, app, ALEX)
    r = c.post(f"/api/tasks/{task}/attachment-shares",
               json={"filename": "rubric.pdf"}, headers=JSON)
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    assert "?sig=" in url
    path = url.split("echo.example.test", 1)[1]
    assert _client(app).get(path, headers=JSON).status_code == 200

    listed = c.get(f"/api/tasks/{task}/attachment-shares", headers=JSON).json()
    assert [s["filename"] for s in listed["shares"]] == ["rubric.pdf"]
    assert listed["can_manage"] is True

    r = c.delete(f"/api/tasks/{task}/attachment-shares/rubric.pdf", headers=JSON)
    assert r.status_code == 200 and r.json()["removed"] is True
    assert _client(app).get(path, headers=JSON).status_code == 401


def test_a_sharee_cannot_make_a_file_public(app, task):
    c = _client(app)
    _login(c, app, MEMBER)
    r = c.post(f"/api/tasks/{task}/attachment-shares",
               json={"filename": "rubric.pdf"}, headers=JSON)
    assert r.status_code == 403
    assert app.state.store.attachment_public_share(task, "rubric.pdf") is None
    listed = c.get(f"/api/tasks/{task}/attachment-shares", headers=JSON).json()
    assert listed["can_manage"] is False


def test_a_sharee_cannot_unshare_either(app, task):
    app.state.store.share_attachment_public(task, "rubric.pdf", created_by=ALEX)
    c = _client(app)
    _login(c, app, MEMBER)
    r = c.delete(f"/api/tasks/{task}/attachment-shares/rubric.pdf", headers=JSON)
    assert r.status_code == 403
    assert app.state.store.attachment_public_share(task, "rubric.pdf")


def test_a_non_member_cannot_see_or_share(app, task):
    c = _client(app)
    _login(c, app, STRANGER)
    assert c.post(f"/api/tasks/{task}/attachment-shares",
                  json={"filename": "rubric.pdf"},
                  headers=JSON).status_code == 404
    assert c.get(f"/api/tasks/{task}/attachment-shares",
                 headers=JSON).status_code == 404


def test_a_super_admin_may_share_a_task_they_do_not_own(app, task):
    app.state.store.set_user_role(STRANGER, "super_admin")
    app.state.store.share_task(task, STRANGER, shared_by=ALEX, via="manual")
    c = _client(app)
    _login(c, app, STRANGER)
    r = c.post(f"/api/tasks/{task}/attachment-shares",
               json={"filename": "rubric.pdf"}, headers=JSON)
    assert r.status_code == 200, r.text


def test_sharing_a_missing_or_traversal_file_404s(app, task):
    c = _client(app)
    _login(c, app, ALEX)
    for bad in ("nope.pdf", "../attach-auth.db", "..", ""):
        r = c.post(f"/api/tasks/{task}/attachment-shares",
                   json={"filename": bad}, headers=JSON)
        assert r.status_code == 404, (bad, r.text)


def test_an_spa_deep_link_with_a_hash_survives_sign_in(app, task):
    """/app/apps/sample_app#/issues opened signed out
    landed on Home after sign-in. The SPA now sends ?next=<path+hash>; the
    server must stash it and hand back the hash intact."""
    deep = "/app/apps/sample_app#/issues"
    c = _client(app)
    c.get("/login?next=" + quote(deep, safe=""), follow_redirects=False)
    back = _login(c, app, MEMBER)
    assert back.headers["location"] == deep
